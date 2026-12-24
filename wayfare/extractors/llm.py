"""Interpreting extracted text with a free model, under supervision.

The model is never shown an image and never asked to read anything. It is
given text that a deterministic tool already produced, and asked to say which
parts of it are a flight, a train, a hotel or something else.

Two constraints make a weak free model safe enough to use here:

1. **Strict JSON, no prose.** The reply must parse as the declared schema or
   it is discarded outright. There is no "best effort" path.
2. **Evidence quoting.** For every field it fills in, the model must quote the
   exact substring of the source text it took the value from. Each quote is
   then checked against the source. A model that invents a departure time
   cannot produce a quote for it, and the invented field is dropped rather
   than believed.

The second rule is what makes this work with models that are individually
unreliable — including ones whose vision is known to be inconsistent. It turns
hallucination from a silent corruption into a detected, reported failure.
"""

from __future__ import annotations

import json
import re
import time
import unicodedata
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from difflib import SequenceMatcher

import httpx

from ..airports import get_airport_db
from ..config import get_config
from ..vendor import modelchain
from ..schema import (
    FlightRecord,
    IssueLevel,
    LocalTime,
    LodgingRecord,
    OtherRecord,
    Place,
    Provenance,
    Record,
    TrainRecord,
)

SOURCE = "llm"

SYSTEM_PROMPT = """\
You convert travel booking text into structured JSON. You are reading text that \
has already been extracted from a document; you are not interpreting an image.

Reply with ONE JSON object and nothing else. No prose, no markdown fence.

Schema:
{
  "records": [
    {
      "kind": "flight" | "train" | "bus" | "ferry" | "lodging" | "other",
      "carrier": string|null,          // flight: airline IATA code, e.g. "BA"
      "operator": string|null,         // train/bus/ferry: operator, e.g. "Amtrak"
      "number": string|null,           // service number, digits only
      "origin_iata": string|null,      // flight: 3-letter airport code
      "origin_name": string|null,      // SHORT station or airport name
      "origin_city": string|null,      // the town it is in, e.g. "Boston"
      "origin_detail": string|null,    // hall, terminal or concourse, if any
      "destination_iata": string|null,
      "destination_name": string|null,
      "destination_city": string|null,
      "destination_detail": string|null,
      "departure_local": string|null,  // "YYYY-MM-DDTHH:MM", local time at origin
      "arrival_local": string|null,    // "YYYY-MM-DDTHH:MM", local time at destination
      "property_name": string|null,    // lodging
      "address": string|null,
      "check_in_local": string|null,   // "YYYY-MM-DDTHH:MM"
      "check_out_local": string|null,
      "title": string|null,            // "other" only
      "start_local": string|null,      // "other" only
      "end_local": string|null,        // "other" only
      "seat": string|null,
      "cabin": string|null,
      "room": string|null,
      "confirmation": string|null,
      "traveller": string|null,
      "evidence": { "<field name>": "<exact substring copied from the source>" }
    }
  ]
}

Rules, in order of importance:
1. NEVER invent a value. If the source does not state something, use null.
   A null is always better than a guess. Omitting a field costs nothing;
   inventing one puts a wrong time in someone's calendar.
2. For every non-null field, put an entry in "evidence" whose value is copied
   CHARACTER FOR CHARACTER from the source text. Do not paraphrase, reformat
   or normalise the quote. Quotes are checked automatically.
3. Times are local wall-clock times as printed. Do not convert timezones.
   Do not adjust for anything.
4. If the year is not stated anywhere, use null rather than assuming one.
5. Return an empty "records" list if the text contains no travel booking.
5a. Return ONE RECORD PER LEG, and check before you finish that you have not
   missed one. A ticket receipt normally lists an outbound and a return, and
   often a connection as well; they may be laid out as separate blocks, as
   rows of a table, or as columns that the text extraction has jumbled. Every
   distinct flight or service number in the document is a separate record.
   Missing a leg is the worst thing you can do here: a wrong value gets
   noticed, an absent flight does not.
6. A station name is not a place name. "Back Bay Station" is in Boston and
   "Gare de Lyon" is in Paris, so fill in the *_city fields as well as the
   *_name fields. The city decides the timezone, which decides whether the
   hour on the calendar is right.
7. A city may be quoted from any part of the source, including a station code
   table, a header, or an address. If the city is genuinely not stated and you
   only know it from your own knowledge of the station, still fill it in and
   quote the station name it came from as the evidence.
8. ALWAYS fill in *_name, and never leave it null because the document prints
   an abbreviation. A ticket that says "BOS - NYP" names two stations: give
   "Back Bay Station" and "Penn Station", quoting the printed code as the
   evidence. The name is what appears on the calendar, and a code the reader
   has to decipher is worse than a name.
9. *_name is the SHORT name that identifies the station, and *_detail is the
   hall, terminal or concourse within it. "Moynihan Train Hall at Penn
   Station" is name "Penn Station", detail "Moynihan Train Hall". The name
   goes in the calendar title, where length costs the reader; the detail goes
   in the description, where it is what they need on arrival.
10. The source text may end with a block of barcode contents. That part is
   machine-written and exact, so where it disagrees with the rest of the
   document, which was read by OCR, the barcode is right.
"""


class LLMUnavailable(RuntimeError):
    """Raised when no model backend is configured."""


def available() -> bool:
    cfg = get_config()
    return bool(cfg.llm_api_key) and not cfg.llm_disabled


def _require_backend(cfg) -> None:
    """Refuse to reach the network unless a model is configured *and* wanted.

    Both reasons raise here rather than in the caller, because the caller that
    forgets to ask is exactly the bug this guards against: `available()` used
    to be the only place the off switch was read, and the default quorum of
    one skipped it entirely. `WAYFARE_DISABLE_LLM=1` then bought nothing, and
    a 50-document benchmark labelled "deterministic extractors only" spent the
    day's whole request budget proving it.
    """
    if cfg.llm_disabled:
        raise LLMUnavailable("The model is switched off (WAYFARE_DISABLE_LLM).")
    if not cfg.llm_api_key:
        raise LLMUnavailable(
            "No model API key. Set WAYFARE_LLM_API_KEY or write secrets/llm_api_key."
        )


# --- setup helpers -------------------------------------------------------


def save_api_key(key: str, cfg=None) -> None:
    """Store the model API key with owner-only permissions."""
    cfg = cfg or get_config()
    key = key.strip()
    if not key:
        raise LLMUnavailable("No key given.")
    if len(key) > 512 or "\n" in key:
        raise LLMUnavailable("That does not look like an API key.")

    cfg.secrets_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = cfg.secrets_dir / "llm_api_key"
    path.write_text(key + "\n", encoding="utf-8")
    path.chmod(0o600)


def save_model(model: str, cfg=None) -> None:
    """Store the chosen model name alongside the key."""
    cfg = cfg or get_config()
    model = model.strip()
    if not model:
        return
    cfg.secrets_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    (cfg.secrets_dir / "llm_model").write_text(model + "\n", encoding="utf-8")


def verify() -> tuple[bool, str]:
    """Make one small real request, so setup fails here rather than mid-trip.

    A key that is merely *present* proves nothing: it can be revoked, out of
    credit, or for the wrong provider. Better to find out on the setup page
    than when a boarding pass is being read at an airport.
    """
    cfg = get_config()
    if not cfg.llm_api_key:
        return False, "No key saved."

    try:
        response = httpx.post(
            f"{cfg.llm_base_url.rstrip('/')}/chat/completions",
            headers={
                "Authorization": f"Bearer {cfg.llm_api_key}",
                "Content-Type": "application/json",
            },
            json={
                "model": cfg.llm_model,
                "temperature": 0,
                "max_tokens": 5,
                "messages": [{"role": "user", "content": "Reply with the single word: ok"}],
            },
            timeout=45.0,
        )
    except Exception as exc:  # noqa: BLE001 - reported to the operator as text
        return False, f"Could not reach {cfg.llm_base_url} ({type(exc).__name__})."

    if response.status_code == 401:
        return False, "The provider rejected that key (401)."
    if response.status_code == 402:
        return False, "That key has no credit for this model (402)."
    if response.status_code == 404:
        return False, f"The provider does not offer '{cfg.llm_model}' (404). Try another model."
    if response.status_code == 429:
        # The provider answered, which means the key was accepted. A busy free
        # tier is not a broken key and must not be reported as one.
        spares = len([m for m in free_models(cfg) if m != cfg.llm_model])
        return True, (
            f"Key accepted. {cfg.llm_model} is rate-limited right now, which is normal "
            f"for a free model; {spares} other free models are available as fallbacks."
        )
    if response.status_code >= 400:
        return False, f"The provider returned {response.status_code}."

    try:
        reply = response.json()["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError, ValueError):
        return False, "The provider replied in a shape this tool does not understand."

    return True, f"{cfg.llm_model} answered: {reply.strip()[:40]!r}"


def record_check(ok: bool, detail: str, cfg=None) -> None:
    """Remember the last test, so the page can show it instead of a flash."""
    cfg = cfg or get_config()
    cfg.secrets_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    (cfg.secrets_dir / "llm_status.json").write_text(
        json.dumps(
            {
                "ok": ok,
                "detail": detail,
                "model": cfg.llm_model,
                "checked": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }
        ),
        encoding="utf-8",
    )


def last_check(cfg=None) -> dict | None:
    cfg = cfg or get_config()
    try:
        return json.loads((cfg.secrets_dir / "llm_status.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def status() -> dict:
    """What the setup page needs. Never returns the key itself."""
    cfg = get_config()
    key = cfg.llm_api_key
    check = last_check(cfg)
    # A result recorded against a different model says nothing about this one.
    if check and check.get("model") != cfg.llm_model:
        check = None
    return {
        "configured": bool(key),
        # Enough to tell two keys apart, not enough to use one.
        "hint": f"…{key[-4:]}" if key else None,
        "model": cfg.llm_model,
        "base_url": cfg.llm_base_url,
        "check": check,
    }


def build_prompt(
    text: str,
    only: list[str] | None = None,
    expect: list[str] | None = None,
    insist: bool = False,
) -> str:
    """The text as the model sees it: the document, plus any direction.

    Kept separate from the document itself, which stays the evidence the reply
    is checked against. Otherwise the model could quote my own instruction back
    at me and every field in a follow-up would verify itself.
    """
    prompt_text = text
    if expect and not only:
        prompt_text = (
            f"{text}\n\n--- checklist ---\n"
            f"A scan of this document found these service numbers: {', '.join(expect)}.\n"
            "Each one that is a real flight, train or coach service needs its own "
            "record, with that leg's own airports, dates and times. Ignore any that "
            "turn out to be a fare code, a phone number or a ticket number. Do not "
            "invent a record for one you cannot find the details of."
        )

    if insist:
        prompt_text = (
            f"{text}\n\n--- follow-up ---\n"
            "A first reading of this document found no booking at all, and that is "
            "wrong: it describes a journey. Find the service, the two places and the "
            "times, and return a record. If a date gives no year, take the year from "
            "elsewhere in the document, such as the issue date."
        )

    if only:
        prompt_text = (
            f"{text}\n\n--- follow-up ---\n"
            f"A first reading of this document missed these services: {', '.join(only)}.\n"
            "They ARE in the text above. Return a record for each of them and for "
            "nothing else. Look for the flight number, then read the row, block or "
            "column it belongs to for that leg's own airports, dates and times."
        )

    return prompt_text


def records_from(
    payload: dict, text: str, source_file: str, ocr_confidence: float | None, model: str
) -> list[Record]:
    """Turn a model's reply into records, verified against the document."""
    entries = payload.get("records")
    if not isinstance(entries, list):
        return []

    records: list[Record] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        record = _build_record(entry, text, source_file, ocr_confidence, model)
        if record is not None:
            records.append(record)
    return records


def extract(
    text: str,
    source_file: str,
    ocr_confidence: float | None = None,
    only: list[str] | None = None,
    expect: list[str] | None = None,
    insist: bool = False,
) -> list[Record]:
    """Ask the configured model to structure already-extracted text.

    ``expect`` names services found in the document by a deterministic scan
    before this was called. Handed over as a checklist, it turns open-ended
    reading into verification, which is a far easier thing to get right — and
    it prevents a dropped leg rather than detecting one afterwards.

    ``only`` is the same information used the other way round, after a leg was
    dropped despite that: read this service and nothing else.
    """
    cfg = get_config()
    _require_backend(cfg)

    prompt_text = build_prompt(text, only=only, expect=expect, insist=insist)
    payload, model = _call_model(prompt_text, cfg)
    return records_from(payload, text, source_file, ocr_confidence, model)


def extract_with(
    model: str,
    text: str,
    source_file: str,
    ocr_confidence: float | None = None,
    **prompt_options,
) -> list[Record]:
    """Ask one *named* model, with no fallback chain.

    The chain exists to get an answer from somebody. This exists to get an
    answer from a particular somebody, which is what reading a document twice
    and comparing requires: two answers from the same model prove nothing.
    """
    records, _ = read_with(model, text, source_file, ocr_confidence, **prompt_options)
    return records


def read_with(
    model: str,
    text: str,
    source_file: str,
    ocr_confidence: float | None = None,
    **prompt_options,
) -> tuple[list[Record], dict]:
    """As `extract_with`, but also handing back what the model actually replied.

    The reply is kept so a later question can be asked *in the same
    conversation* — the model that read the document is the one worth asking
    which of two readings of it is right, and it can only answer that usefully
    while it still has the document and its own answer in front of it.
    """
    cfg = get_config()
    _require_backend(cfg)
    prompt_text = build_prompt(text, **prompt_options)

    value, error = _attempt(model, prompt_text, cfg)
    if error is not None:
        raise LLMUnavailable(f"{model}: {error}")
    return (
        records_from(value, text, source_file, ocr_confidence, model),
        {"prompt": prompt_text, "reply": value},
    )


def adjudicate(
    model: str, conversation: dict, disputes: list[dict], source_text: str
) -> dict[str, str]:
    """Ask the model that read the document which of two readings of a field is right.

    Where two readings differ, one of them is right and the document says
    which. That is a reading question, and the model already holding the
    document is better placed to answer it than any rule I could write: a
    tie-break on string length would have preferred "Kissick Charles Mr (ADT)"
    over the traveller's actual name, and one on quote count would have
    preferred whichever reading was more talkative.

    The question is asked as a continuation of the original exchange, so the
    model answers with the document and its own first answer in view.

    Two things constrain the reply. It may only pick from the values it is
    offered, never supply a third, so this cannot become a fresh chance to
    invent. And every choice is returned for the caller to verify against the
    source exactly as any other value is. Anything else is ignored, which
    leaves the dispute standing for a person to settle.
    """
    if not disputes:
        return {}

    cfg = get_config()
    lines = []
    for dispute in disputes:
        options = " | ".join(f'"{option}"' for option in dispute["values"])
        lines.append(f'- {dispute["field"]}: {options}')

    question = (
        "Two independent readings of that same source text disagreed about the "
        "fields below. For each one, say which of the offered values the source "
        "text actually supports.\n\n"
        + "\n".join(lines)
        + '\n\nReply with JSON only: {"choices": {"<field>": "<the value you chose>", '
        '...}, "evidence": {"<field>": "<the exact substring of the source text '
        'that decides it>"}}\n'
        "Copy the chosen value character for character from the options offered. "
        "Do not offer a third value, do not merge two of them, and leave out any "
        "field the source text does not settle."
    )

    messages = _messages(conversation["prompt"]) + [
        {"role": "assistant", "content": json.dumps(conversation["reply"])},
        {"role": "user", "content": question},
    ]

    value, error = _attempt(model, "", cfg, messages=messages)
    if error is not None or not isinstance(value, dict):
        return {}

    choices = value.get("choices")
    evidence = value.get("evidence")
    if not isinstance(choices, dict):
        return {}

    offered = {dispute["field"]: dispute["values"] for dispute in disputes}
    picked: dict[str, str] = {}
    for field, chosen in choices.items():
        if not isinstance(chosen, str) or field not in offered:
            continue
        # Only ever one of the two readings already on the table.
        for option in offered[field]:
            if str(option).strip().casefold() == chosen.strip().casefold():
                picked[field] = option
                break

    # The adjudicator is held to the evidence rule like any other reading. A
    # ruling it cannot point to a line of the document for is an opinion, and
    # the dispute is better left to a person than settled by one.
    if not isinstance(evidence, dict):
        return {}

    haystack = _normalise(source_text)
    return {
        field: chosen
        for field, chosen in picked.items()
        if _quote_holds(evidence.get(field), haystack)
    }


def _quote_holds(quote, haystack: str) -> bool:
    """Is this quote actually on the page, allowing for OCR noise?"""
    if not isinstance(quote, str) or not quote.strip():
        return False
    needle = _normalise(quote)
    return needle in haystack or _fuzzy_in(needle, haystack) or _assembled_from(needle, haystack)


def usable_models(count: int) -> list[str]:
    """The first `count` models worth asking, skipping any currently benched.

    Searches the whole free pool rather than the short fallback chain. The
    chain is sized for "get me one answer", and stopping there found a single
    usable model on a day when three of the first four were benched — two on a
    provider data policy and one rate limited — which quietly turned a quorum
    of two back into a quorum of one.
    """
    cfg = get_config()
    bench = _bench(cfg)

    pool = [cfg.llm_model]
    for identifier in free_models(cfg):
        if identifier not in pool:
            pool.append(identifier)

    chosen = []
    for model in pool:
        if bench.usable(model):
            chosen.append(model)
        if len(chosen) >= count:
            break
    return chosen


#: Statuses that mean "this model, right now" rather than "your key". 403 is
#: here because on OpenRouter it is a per-model data policy; 401 and 402 are
#: about the key and would fail identically everywhere.
RETRYABLE = {403, 408, 429, 500, 502, 503, 504}


def _messages(text: str) -> list[dict]:
    """The opening exchange: the standing instructions, then the document."""
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": f"Source text:\n\n{text}"},
    ]


#: When the caller stops waiting, on the monotonic clock. Unset means never.
_deadline: ContextVar[float | None] = ContextVar("wayfare_model_deadline", default=None)


@contextmanager
def time_limit(seconds: float):
    """Give every model call in this block one shared allowance of time.

    One model may take minutes and several are tried in turn, while a caller
    behind a proxy is cut off at a fixed point. Past it nobody is listening.
    """
    token = _deadline.set(time.monotonic() + seconds)
    try:
        yield
    finally:
        _deadline.reset(token)


def _time_left(cfg) -> float:
    deadline = _deadline.get()
    if deadline is None:
        return cfg.llm_timeout
    left = min(cfg.llm_timeout, deadline - time.monotonic())
    if left < 1:
        raise LLMUnavailable("There was no time left to ask a model.")
    return left


def _post(model: str, text: str, cfg, messages: list[dict] | None = None) -> httpx.Response:
    """One request, to whichever endpoint this model belongs to.

    A model id may name its provider ("nous:tencent/hy3:free"); a bare one
    belongs to the default. The endpoint, the key and any required headers all
    follow from that, so adding a second provider does not mean a second code
    path through here.
    """
    providers = cfg.providers
    provider, name = providers.split(model)
    base = providers.base_url(model) or cfg.llm_base_url
    key = cfg.provider_key(provider)

    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"

    body: dict = {
        # The bare id: the prefix is how wayfare addresses the endpoint,
        # and the endpoint has never heard of it.
        "model": name,
        "temperature": 0,
        "messages": messages if messages is not None else _messages(text),
    }
    # Nous rejects an untagged request outright ("missing tags"), and wants
    # them in the body — as a header they are silently ignored, which looked
    # like the model refusing rather than the request being malformed. The
    # tags are attribution, not identity: nothing here names the person.
    tags = providers.tags(model)
    if tags:
        body["tags"] = tags

    return httpx.post(
        f"{base.rstrip('/')}/chat/completions",
        headers=headers,
        json=body,
        timeout=_time_left(cfg),
    )


#: Free models that are listed but cannot be used from here, so asking is a
#: wasted slot rather than a chance. The bench exists for models that are
#: temporarily unavailable; these are permanently unavailable to this kind of
#: client, and benching them for a day only means asking again tomorrow.
#:
#: Both inkling models answer every request with
#: "403 ... is only available on agentic harnesses". Measured: they occupied
#: two of the four models a quorum of two asks for, on every single upload.
#:
#: scaledown/toolcall only ever picks a tool: without a "tools" array it
#: answers 400, and it has no way to return the text this asks for.
UNUSABLE = {
    "thinkingmachines/inkling:free",
    "thinkingmachines/inkling-small:free",
    "scaledown/toolcall:free",
}


def free_models(cfg=None) -> list[str]:
    """Free models across every enabled endpoint, best first.

    Interleaved rather than one endpoint's whole catalogue and then the next,
    because the point of a second provider is that it is not having the same
    day as the first. Measured: an entire day's free budget was spent on one
    endpoint — every model answering "rate limited" and the document reported
    unreadable — while another answered in under a second.

    An endpoint that cannot be reached contributes nothing and costs nothing;
    discovery is a convenience and must never be why a call does not happen.
    """
    cfg = cfg or get_config()
    providers = cfg.providers

    catalogue: dict[str, list[str]] = {}
    for name in cfg.enabled_providers:
        base = providers.conf(name).get("api_base")
        if not base:
            continue

        # Named models win over discovery, and are the only option on a
        # gateway that lists what it sells beside what it gives away without
        # marking either.
        found = providers.models(name)
        if not found:
            try:
                found = modelchain.free_models(base)
            except Exception:  # noqa: BLE001 - one endpoint down is not a failure
                continue
        usable = [m for m in found if providers.qualify(name, m) not in UNUSABLE]
        if usable:
            catalogue[name] = usable

    return [m for m in providers.spread(catalogue) if m not in UNUSABLE]


def _bench(cfg=None):
    """Bench state on disk, so a withdrawn model is not retried every upload."""
    cfg = cfg or get_config()
    return modelchain.JsonFileBench(cfg.secrets_dir / "model_bench.json")


def _candidates(cfg) -> list[str]:
    """The configured model first, then free alternatives as fallbacks.

    Models already known to be unavailable are passed over while the chain is
    being filled, rather than filling it and being skipped afterwards. They
    are not the same thing: the chain is four long, and on a day when one
    provider's whole free tier was capped, its dead models took three of those
    four slots and the one working endpoint got the last one. When that
    endpoint returned a transient 500, the document was reported unreadable
    with several usable models never tried.

    The bench is still consulted at call time — this only decides who gets a
    place in the queue.
    """
    bench = _bench(cfg)
    chain: list[str] = []
    passed_over: list[str] = []

    for identifier in [cfg.llm_model, *free_models(cfg)]:
        if identifier in chain or identifier in passed_over:
            continue
        if bench.usable(identifier):
            chain.append(identifier)
        else:
            passed_over.append(identifier)
        if len(chain) >= cfg.llm_fallbacks + 1:
            break

    # Everything benched: try anyway rather than not calling at all. A bench
    # duration is an estimate, and one stale entry must not mean silence.
    return chain or passed_over[: cfg.llm_fallbacks + 1]


class _Failure(str):
    """An error string that also remembers its HTTP status.

    modelchain classifies on the status when it has one, and a status is a
    fact where a message is a guess.
    """

    def __new__(cls, status: int, text: str):
        failure = super().__new__(cls, text)
        failure.status = status
        return failure


def _attempt(model: str, text: str, cfg, messages: list[dict] | None = None):
    """One model, reported the way modelchain expects: (value, error)."""
    try:
        response = _post(model, text, cfg, messages=messages)
    except LLMUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001 - the next model may work
        _time_left(cfg)  # Cut off by the caller's limit: not the model's fault.
        return None, f"{type(exc).__name__}: {exc}"

    if response.status_code in RETRYABLE:
        # Carry the body: it is what distinguishes "slow down" from "your free
        # window is spent", and the two deserve different bench durations.
        detail = response.text[:200].replace("\n", " ")
        return None, _Failure(response.status_code, f"{response.status_code} {detail}")
    if response.status_code >= 400:
        # A key problem on the endpoint everything else also uses is worth
        # stopping for: walking the whole chain to fail identically each time
        # tells the user nothing. A refusal from *one* provider among several
        # is not that, and treating it as fatal was measured doing real harm —
        # OpenCode restricted its free tier to its own client, started
        # answering 400, and every document came back unreadable while
        # OpenRouter sat there answering in a second. One provider's policy
        # change must not take out the others.
        provider, _ = cfg.providers.split(model)
        fatal = response.status_code in {401, 402} and provider == cfg.default_provider
        if fatal:
            raise LLMUnavailable(f"{model}: provider returned {response.status_code}")
        # Benched as "gone" by the classifier, which is right: a refusal like
        # this does not clear on its own and needs a person to look.
        detail = getattr(response, "text", "")[:200].replace("\n", " ")
        return None, _Failure(response.status_code, f"{response.status_code} {detail}")

    try:
        content = response.json()["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError, ValueError):
        return None, "unexpected response shape"
    return _parse_json(content), None


def _call_model(text: str, cfg) -> tuple[dict, str]:
    """The parsed reply, and which model actually produced it.

    Not the configured model: the chain falls back whenever one is rate
    limited, so the name of the model that answered is the only one worth
    recording on the event.
    """
    result = modelchain.run(
        _candidates(cfg),
        lambda model: _attempt(model, text, cfg),
        bench=_bench(cfg),
        # A key problem fails the same way on every model.
        fatal=(LLMUnavailable,),
    )
    if result.ok:
        return result.value, result.model

    hint = (
        "Free models are shared and rate-limited in bursts; this usually clears in a "
        "minute."
    )
    if "403" in result.summary():
        hint = (
            "A 403 on free models usually means the provider's data policy has not been "
            "accepted — on OpenRouter, enable free model publication at "
            "openrouter.ai/settings/privacy."
        )
    raise LLMUnavailable(f"No model could be reached. {result.summary()}. {hint}")


def _parse_json(content: str) -> dict:
    """Pull the JSON object out of a reply, tolerating a stray code fence."""
    text = content.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\n?", "", text)
        text = re.sub(r"\n?```$", "", text).strip()
    try:
        parsed = json.loads(text)
    except ValueError:
        match = re.search(r"\{.*\}", text, re.DOTALL)
        if not match:
            return {}
        try:
            parsed = json.loads(match.group(0))
        except ValueError:
            return {}
    return parsed if isinstance(parsed, dict) else {}


def _normalise(value: str) -> str:
    """Collapse whitespace and case so quote checking survives OCR spacing."""
    return re.sub(r"\s+", " ", value).strip().casefold()


#: Fields where OCR noise is expected and a corrected quote is still evidence.
#: A station name read as "Moynitan Train Hall at Penn Sta" and returned as
#: "Moynihan Train Hall at Penn Station" plainly came from the page — demanding
#: the garbled spelling back verbatim discards a value that is *more* correct
#: than the source.
#:
#: Everything not listed here stays exact, deliberately. A time, a date, a
#: flight number, a booking reference and an airport code are precisely where
#: a one-character difference is the error being hunted, not noise to smooth
#: over: "BBDO3F" and "BBD03F" must never be treated as the same string.
FUZZY_FIELDS = {
    "origin_name",
    "destination_name",
    "origin_city",
    "destination_city",
    "origin_detail",
    "destination_detail",
    "property_name",
    "address",
    "operator",
    "traveller",
    "title",
}

#: Fields that are *derived*, not read, and so cannot be held to the evidence
#: rule. A boarding pass prints "PDL", never "Ponta Delgada"; the city is not
#: on the page and no honest model can quote it. Demanding a quote anyway
#: discarded the one value the timezone lookup depends on, and then reported
#: the model for inventing it — punishing it for answering the question we
#: asked. These are used, and named as inferences by `place.expanded_from_code`
#: so a reviewer sees which values were concluded rather than transcribed.
#:
#: Nothing else joins this set. A derived field is one whose absence from the
#: page is *expected*; for every other field, an unquotable value is exactly
#: the hallucination this extractor exists to catch.
DERIVED_FIELDS = {
    "origin_city",
    "destination_city",
}

#: How close a corrected quote must be to something on the page. High enough
#: that a different station never passes, low enough to absorb a few OCR
#: letters and an expanded abbreviation.
FUZZY_THRESHOLD = 0.82


#: A prefix must still be most of the value before it counts as having been
#: seen. Without a floor, "Penn" would vouch for "Pennsylvania Avenue".
MIN_PREFIX_SHARE = 0.6


def _close_to_a_window(needle: str, haystack: str) -> bool:
    """Is there a stretch of the source about this long and about this shape?

    Compared window by window rather than against the whole document, because
    a ratio over three thousand characters is swamped by everything else on
    the page.
    """
    matcher = SequenceMatcher(None, needle, "", autojunk=False)
    span = len(needle)
    step = max(1, span // 4)
    for start in range(0, max(1, len(haystack) - span + 1), step):
        matcher.set_seq2(haystack[start : start + span + step])
        # quick_ratio is an upper bound, so a cheap reject before the real one.
        if matcher.quick_ratio() < FUZZY_THRESHOLD:
            continue
        if matcher.ratio() >= FUZZY_THRESHOLD:
            return True
    return False


def _fuzzy_in(needle: str, haystack: str) -> bool:
    """Does the source contain something close enough to this quote?

    Two ways it can, because documents mangle names in two different ways.
    OCR misreads letters, which leaves a string of the same length and nearly
    the same shape. Tickets abbreviate, which leaves a prefix: the page says
    "Penn Sta" where the station is "Penn Station". Only checking for noise
    would reject the expansion, which is the more useful of the two.
    """
    if len(needle) < 6:
        return False  # Too short to tell a correction from a coincidence.

    if _close_to_a_window(needle, haystack):
        return True

    # Try the value cut ever shorter, in case the page prints an abbreviation
    # of it. Character by character rather than word by word, because the
    # truncation usually falls inside the last word: "Penn Sta" for "Penn
    # Station". The floor is what stops a prefix vouching for a longer name it
    # merely begins with.
    floor = max(6, int(len(needle) * MIN_PREFIX_SHARE))
    for end in range(len(needle) - 1, floor - 1, -1):
        if needle[:end] in haystack:
            return True

    # Garbled *and* abbreviated. Only word boundaries here: a fuzzy match on an
    # arbitrary cut is loose enough to be worth nothing.
    for cut in [i for i, char in enumerate(needle) if char == " " and i >= floor]:
        if _close_to_a_window(needle[:cut], haystack):
            return True
    return False


def _verify_evidence(entry: dict, source_text: str) -> tuple[set[str], set[str], set[str]]:
    """Split the entry's fields into supported, unsupported, and corrected.

    "Corrected" means the quote was not on the page character for character but
    was close enough to something that was. Those fields are used, and named,
    so a reviewer can see which values were cleaned up rather than read.
    """
    evidence = entry.get("evidence")
    if not isinstance(evidence, dict):
        evidence = {}

    haystack = _normalise(source_text)
    supported: set[str] = set()
    unsupported: set[str] = set()
    corrected: set[str] = set()

    for field, value in entry.items():
        if field in {"kind", "evidence"} or value in (None, "", []):
            continue

        quote = evidence.get(field)
        if not isinstance(quote, str) or not quote.strip():
            # A value printed on the page exactly as given is its own quote.
            # Measured: a model returned operator "Endeavor Air", correct and
            # verbatim on the receipt, with no evidence entry, and the value
            # was discarded and both legs held for it. Exact containment only,
            # and only for a value long and wordy enough not to turn up by
            # chance: "DL" or "08" proves nothing.
            if _self_evident(value, haystack):
                supported.add(field)
            else:
                unsupported.add(field)
            continue

        needle = _normalise(quote)
        if needle in haystack:
            supported.add(field)
        elif field in FUZZY_FIELDS and _fuzzy_in(needle, haystack):
            supported.add(field)
            corrected.add(field)
        elif _assembled_from(needle, haystack):
            supported.add(field)
        else:
            unsupported.add(field)
    return supported, unsupported, corrected


#: A clock time as documents write it: 9:35, 09.35, 9h35, 0935, 9:35 pm, 935P, 9pm.
_CLOCK = re.compile(
    r"(?<!\d)(?:(\d{1,2})\s?[:.h時]\s?(\d{2})|(\d{1,2})(\d{2})|(\d{1,2})(?=\s?(?:h|時|[ap]\.?m)))"
    r"(?!\d)(?:\s?([ap])(?:\.?\s?m\b|\b))?",
    re.I,
)
_AFTERNOON = re.compile(r"(?<![a-z])(?:pm|p\.m)|\dp\b", re.I)


def _clock_times(quote: str) -> set[tuple[int, int]]:
    """Every hour and minute the quote could be stating."""
    times = set()
    if re.search(r"\bnoon\b", quote, re.I):
        times.add((12, 0))
    if re.search(r"\bmidnight\b", quote, re.I):
        times.add((0, 0))
    # "5:30 - 8:40pm" says pm once for both.
    afternoon = bool(_AFTERNOON.search(quote))
    for match in _CLOCK.finditer(quote):
        hour = int(match[1] or match[3] or match[5])
        minute = int(match[2] or match[4] or 0)
        half = (match[6] or "").lower()
        if hour > 24 or minute > 59:
            continue
        if half:
            times.add((hour % 12 + (12 if half == "p" else 0), minute))
            continue
        times.add((hour % 24, minute))
        if afternoon and hour < 12:
            times.add((hour + 12, minute))
    return times


def _compact(value) -> str:
    return "".join(char for char in str(value).casefold() if char.isalnum())


def _names_airport(quote: str, code: str) -> bool:
    """Does the quote give this airport's code, or a name it or its city has?"""
    if re.search(rf"(?<![A-Za-z]){re.escape(code)}(?![A-Za-z])", quote, re.I):
        return True
    db = get_airport_db()
    if not db.available:
        return True  # No list of names to hold it to.
    airport = db.get(code)
    if airport is None:
        return False

    def words(text: str) -> set[str]:
        plain = unicodedata.normalize("NFKD", text.casefold())
        plain = "".join(char for char in plain if not unicodedata.combining(char))
        return set(re.findall(r"[^\W\d_]{3,}", plain))

    # Words that are in the name of half the airports in the world.
    common = {"airport", "international", "regional", "intl", "the", "city", "aeroport", "flughafen"}
    known = words(f"{airport.name} {airport.municipality} {airport.keywords}") - common
    return bool(known & words(quote))


def _differs_from_quote(field: str, value, quote: str) -> bool:
    """Is the value something other than what its own quote says?

    That the quote is on the page proves the quote. A model can copy "09:35"
    faithfully and still answer 10:35, so the fields where one character is a
    different booking are read out of the quote again and compared.
    """
    if field.endswith("_local"):
        when = _parse_local(value)
        if when is None or when.local.time() == datetime.min.time():
            return False  # No time was claimed.
        return (when.local.hour, when.local.minute) not in _clock_times(quote)
    if field == "confirmation":
        return _compact(value) not in _compact(quote)
    if field == "number":
        # "117" in "BA117", "BA 0117" and "B6117", but not in "1175" or "3117".
        return not all(
            re.search(rf"(?:^|\D|(?<![A-Za-z0-9])[A-Za-z]\d)0*{group}(?!\d)", quote)
            for group in (digits.lstrip("0") for digits in re.findall(r"\d+", str(value)))
            if group
        )
    if field in {"origin_iata", "destination_iata"}:
        code = _iata(value)
        return code is not None and not _names_airport(quote, code)
    return False


#: Shortest value accepted as its own quote. Long enough that a carrier
#: code, an hour or a seat letter cannot qualify by coincidence.
SELF_EVIDENT_MIN_LENGTH = 5


def _self_evident(value, haystack: str) -> bool:
    """Is this value, unquoted, printed verbatim on the page?"""
    if not isinstance(value, str):
        return False
    needle = _normalise(value)
    if len(needle.strip()) < SELF_EVIDENT_MIN_LENGTH:
        return False
    if sum(char.isalpha() for char in needle) < 3:
        return False
    return needle in haystack


def _assembled_from(needle: str, haystack: str) -> bool:
    """Is every part of this quote printed on the page, if not side by side?

    A departure is a time in one column and a date in another, so the quote
    "20:55 20Sep2026" is assembled rather than copied and appears nowhere as a
    single string. Demanding it verbatim discarded the departure time, and with
    no departure the record cannot be built at all — which is how a correctly
    read flight vanished from a two-column ticket.

    Each part must still appear exactly. This is not fuzzy matching: it relaxes
    where the characters are, never what they are, so an invented hour or a
    misread booking reference fails here exactly as before.
    """
    parts = [part for part in needle.split() if len(part) >= 2]
    if len(parts) < 2:
        return False  # A single token that is not present is simply absent.
    return all(part in haystack for part in parts)


def _parse_local(value) -> LocalTime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    cleaned = value.strip().replace(" ", "T")
    for fmt in ("%Y-%m-%dT%H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            return LocalTime(local=datetime.strptime(cleaned, fmt))
        except ValueError:
            continue
    return None


def _iata(value) -> str | None:
    if not isinstance(value, str):
        return None
    code = value.strip().upper()
    return code if len(code) == 3 and code.isalpha() else None


#: Scheduled surface transport the model may name, and the mode it becomes.
#: "coach" and "rail" appear because models use them interchangeably with
#: "bus" and "train", and rejecting the synonym would discard a real booking.
GROUND_MODES = {
    "train": "train",
    "rail": "train",
    "bus": "bus",
    "coach": "bus",
    "ferry": "ferry",
}


def _cities_from_airport_db(record) -> None:
    """Take the city from the airport database wherever a code names one.

    The city exists only to resolve a timezone, and "which city is PDL in" is
    a lookup, not a judgement. The offline database answers it the same way
    every time, so where there is an IATA code its answer replaces the model's
    — including when the model left the field empty, which is the honest thing
    for it to do on a page that never prints the city.

    Without a code there is nothing to look up, and the model's inference
    stands as the only available answer.
    """
    db = get_airport_db()
    if not db.available:
        return

    for name in ("origin", "destination"):
        place = getattr(record, name, None)
        if place is None or not getattr(place, "iata", None):
            continue
        airport = db.get(place.iata)
        if airport and airport.city:
            place.city = airport.city


def _flag_expanded_places(record, source_text: str) -> None:
    """Note place names and cities the model supplied that the document abbreviates.

    Places are where the model is allowed to expand rather than transcribe: a
    ticket reading "BOS - NYP" names two stations, and a calendar entry saying
    "NYP" is worse than one saying New York Penn Station. The city gets the
    same latitude for a different reason — a station name alone yields no
    timezone, and "Back Bay Station" says Boston to any reader.

    Both are still inferences, so both are recorded as such and the reviewer
    can check them against the source.
    """
    haystack = _normalise(source_text)
    expanded = []
    for place in (getattr(record, "origin", None), getattr(record, "destination", None)):
        if place is None:
            continue
        for value in (place.name, place.city):
            if value and _normalise(value) not in haystack:
                expanded.append(value)

    if expanded:
        record.add_issue(
            IssueLevel.INFO,
            "place.expanded_from_code",
            "The document abbreviates rather than prints "
            + ", ".join(sorted(set(expanded)))
            + ". Expanded from the codes on the ticket; check it against the source.",
            SOURCE,
        )


def _build_record(
    entry: dict,
    source_text: str,
    source_file: str,
    ocr_confidence: float | None,
    model: str | None = None,
) -> Record | None:
    kind = str(entry.get("kind") or "").strip().lower()
    supported, unsupported, corrected = _verify_evidence(entry, source_text)

    # A city the page never prints is a conclusion, not a quote. Keep it,
    # because the timezone depends on it, and take it out of the discard list
    # so an expected absence is not reported as an invention.
    derived = unsupported & DERIVED_FIELDS
    unsupported = unsupported - DERIVED_FIELDS

    # Anything the model could not quote from the source is discarded before
    # it is ever used to build a record.
    clean = {k: v for k, v in entry.items() if k in supported or k in derived}

    provenance = Provenance(
        extractor="llm",
        source_file=source_file,
        ocr_confidence=ocr_confidence,
        model=model or get_config().llm_model,
    )
    # Every field quoted and checked against the source is the strongest signal
    # this extractor can offer. Scoring it below the promotion threshold made
    # the threshold unreachable, so nothing read by a model could ever pass.
    confidence = 0.85 if not unsupported else 0.45

    common = {
        "confirmation": clean.get("confirmation"),
        "traveller": clean.get("traveller"),
        "extraction_confidence": confidence,
        "provenance": provenance,
    }

    record: Record | None = None

    if kind == "flight":
        departure = _parse_local(clean.get("departure_local"))
        if departure is None:
            return None
        record = FlightRecord(
            carrier=(clean.get("carrier") or "").strip().upper()[:3] or None,
            number=str(clean.get("number") or "").strip() or None,
            origin=Place(
                iata=_iata(clean.get("origin_iata")),
                name=clean.get("origin_name"),
                city=clean.get("origin_city"),
            ),
            destination=Place(
                iata=_iata(clean.get("destination_iata")),
                name=clean.get("destination_name"),
                city=clean.get("destination_city"),
            ),
            departure=departure,
            arrival=_parse_local(clean.get("arrival_local")),
            seat=clean.get("seat"),
            cabin=clean.get("cabin"),
            **common,
        )
    elif kind in GROUND_MODES:
        departure = _parse_local(clean.get("departure_local"))
        if departure is None:
            return None
        record = TrainRecord(
            mode=GROUND_MODES[kind],
            operator=clean.get("operator"),
            number=str(clean.get("number") or "").strip() or None,
            origin=Place(
                name=clean.get("origin_name"),
                city=clean.get("origin_city"),
                detail=clean.get("origin_detail"),
            ),
            destination=Place(
                name=clean.get("destination_name"),
                city=clean.get("destination_city"),
                detail=clean.get("destination_detail"),
            ),
            departure=departure,
            arrival=_parse_local(clean.get("arrival_local")),
            seat=clean.get("seat"),
            **common,
        )
    elif kind == "lodging":
        check_in = _parse_local(clean.get("check_in_local"))
        check_out = _parse_local(clean.get("check_out_local"))
        if check_in is None or check_out is None:
            return None
        record = LodgingRecord(
            property_name=clean.get("property_name"),
            location=Place(name=clean.get("property_name"), address=clean.get("address")),
            check_in=check_in,
            check_out=check_out,
            room=clean.get("room"),
            **common,
        )
    elif kind == "other":
        start = _parse_local(clean.get("start_local"))
        title = clean.get("title")
        if start is None or not title:
            return None
        record = OtherRecord(
            title=title,
            location=Place(name=clean.get("address")) if clean.get("address") else None,
            start=start,
            end=_parse_local(clean.get("end_local")),
            **common,
        )

    if record is None:
        return None

    _cities_from_airport_db(record)
    _flag_expanded_places(record, source_text)

    if corrected:
        record.add_issue(
            IssueLevel.INFO,
            "llm.corrected_from_source",
            "Read through OCR noise for: "
            + ", ".join(sorted(corrected))
            + ". The value is close to the page but not identical to it.",
            SOURCE,
        )

    evidence = entry.get("evidence") if isinstance(entry.get("evidence"), dict) else {}
    differing = [
        f"{field} is '{clean[field]}' but the document says '{evidence[field].strip()}'"
        for field in sorted(supported)
        if isinstance(evidence.get(field), str)
        and evidence[field].strip()
        and _differs_from_quote(field, clean[field], evidence[field])
    ]
    if differing:
        record.add_issue(
            IssueLevel.WARN,
            "llm.value_differs_from_quote",
            "Check against the document: " + "; ".join(differing) + ".",
            SOURCE,
        )

    if unsupported:
        record.add_issue(
            IssueLevel.WARN,
            "llm.unsupported_fields",
            "The model could not quote the source for: "
            + ", ".join(sorted(unsupported))
            + ". Those values were discarded rather than used.",
            SOURCE,
        )
    return record
