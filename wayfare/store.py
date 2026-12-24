"""Submissions on disk, and the promotion decision.

A submission is one upload and everything that came of it: the records, their
issues, and the calendar events that were written. It is kept as a single JSON
file so the review screen, the CLI and the agent API all see the same state,
with no database to run.
"""

from __future__ import annotations

import json
import re
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .calendar_api import CalendarClient, CalendarError, NotAuthorised, is_gone
from .config import get_config
from .files import locked, write_private
from .icswrite import record_to_ics
from .render import (
    end_local,
    event_description,
    event_summary,
    load_conventions,
    start_local,
    to_google_events,
)
from .schema import Itinerary, LocalTime, Record, RecordAdapter


@dataclass
class RecordOutcome:
    """What happened to one record."""

    summary: str
    confidence: float
    #: "promoted" (on the real calendar), "pending" (quarantined), "rejected".
    status: str
    reason: str
    event_ids: list[str] = field(default_factory=list)
    #: Which of those are on the real calendar. The rest are in pending.
    on_calendar: list[str] = field(default_factory=list)
    issues:list[dict] = field(default_factory=list)
    #: The whole event as iCalendar text. Every value the tool concluded, in
    #: the one place a reviewer can read it end to end and paste elsewhere —
    #: the summary line alone hides the times, zones, location and reminders.
    ics: str = ""
    #: Values two readings disagreed about that nothing could settle, offered
    #: to the reviewer as a choice rather than only as a warning.
    disputes: list[dict] = field(default_factory=list)
    #: The record as the pipeline concluded it. Kept so a correction made
    #: later is re-rendered by the code that rendered it first, instead of
    #: being patched into the finished strings.
    record: dict = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "summary": self.summary,
            "confidence": self.confidence,
            "status": self.status,
            "reason": self.reason,
            "event_ids": self.event_ids,
            "on_calendar": self.on_calendar,
            "issues": self.issues,
            "ics": self.ics,
            "disputes": self.disputes,
            "record": self.record,
        }


@dataclass
class Submission:
    submission_id: str
    created: str
    source_file: str
    outcomes: list[RecordOutcome] = field(default_factory=list)
    itinerary_issues: list[dict] = field(default_factory=list)
    #: What the extractors were given, per document. The uploaded file itself
    #: is never kept; this is what makes a wrong field diagnosable.
    source_text: dict[str, str] = field(default_factory=dict)
    #: "owner" or "agent". An agent may only read back its own.
    submitted_by: str = "owner"
    #: Digest of everything that was sent, so the same batch sent twice is known.
    input_sha256: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "submission_id": self.submission_id,
            "created": self.created,
            "source_file": self.source_file,
            "submitted_by": self.submitted_by,
            "input_sha256": self.input_sha256,
            "itinerary_issues": self.itinerary_issues,
            "source_text": self.source_text,
            "records": [o.to_dict() for o in self.outcomes],
            "summary": {
                "promoted": sum(1 for o in self.outcomes if o.status == "promoted"),
                "pending": sum(1 for o in self.outcomes if o.status == "pending"),
                "rejected": sum(1 for o in self.outcomes if o.status == "rejected"),
            },
        }


def decide(record: Record, allow_promote: bool = True) -> tuple[str, str]:
    """Should this record reach the real calendar? Returns (status, reason)."""
    cfg = get_config()
    confidence = record.confidence()

    if record.errors:
        return "rejected", record.errors[0].message

    if not allow_promote or not cfg.auto_promote:
        return "pending", "Automatic promotion is disabled; held for review."

    if record.warnings:
        # The warnings are listed in full directly underneath this line, so
        # quoting the first one here just printed the same sentence twice.
        count = len(record.warnings)
        return "pending", f"Held for review — {count} thing{'s' if count > 1 else ''} to check:"

    if confidence < cfg.promote_threshold:
        return (
            "pending",
            f"Confidence {confidence:.0%} is below the {cfg.promote_threshold:.0%} "
            "threshold; held for review.",
        )

    return "promoted", f"All checks passed (confidence {confidence:.0%})."


def _terse(exc: Exception) -> str:
    """A provider error reduced to the sentence a person can act on.

    A googleapiclient HttpError stringifies to the full request URL and a JSON
    error body; the useful part is the message inside it.
    """
    text = str(exc)
    match = re.search(r'returned "([^"]+)"', text)
    if match:
        return match.group(1)
    return text[:160]


def commit(
    itinerary: Itinerary,
    source_file: str,
    client: CalendarClient | None = None,
    allow_promote: bool = True,
    dry_run: bool = False,
    submitted_by: str = "owner",
    input_sha256: str = "",
) -> Submission:
    """Write an itinerary to the calendar under the promotion policy.

    Raises NotAuthorised before anything is written when Google cannot be used
    at all: that is a fact about the setup, not a verdict on the documents.
    """
    cfg = get_config()
    cfg.ensure_dirs()
    conventions = load_conventions()

    submission = Submission(
        submission_id=uuid.uuid4().hex[:12],
        created=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        source_file=source_file,
        itinerary_issues=[i.model_dump(mode="json") for i in itinerary.issues],
        source_text=dict(itinerary.source_text),
        submitted_by=submitted_by,
        input_sha256=input_sha256,
    )

    client = client or (None if dry_run else CalendarClient())
    decisions = [decide(record, allow_promote) for record in itinerary.records]

    if client is not None and not dry_run and any(s != "rejected" for s, _ in decisions):
        try:
            client.pending_calendar_id()
        except NotAuthorised:
            raise
        except Exception:  # noqa: BLE001 - reported on each record below
            pass

    # A record whose own zone could not be resolved is written in the
    # calendar's zone rather than the server's, which is a fact about where the
    # box is hosted and nothing to do with the person reading the event.
    _use_calendar_zone(conventions, client)

    for position, (record, (status, reason)) in enumerate(zip(itinerary.records, decisions)):
        outcome = RecordOutcome(
            summary=event_summary(record, conventions),
            confidence=record.confidence(),
            status=status,
            reason=reason,
            issues=[i.model_dump(mode="json") for i in record.issues],
            # Seeded per record: the event index restarts at zero for each one,
            # so a submission-wide seed gave every leg of a booking the same
            # UID and importing the second file replaced the first.
            ics=record_to_ics(
                record, conventions, uid_seed=f"{submission.submission_id}-{position}"
            ),
            disputes=[dict(d) for d in record.disputes],
            record=record.model_dump(mode="json"),
        )

        if status != "rejected" and not dry_run and client is not None:
            # A submission is a whole trip. One record Google will not accept
            # must not discard the legs either side of it, and the user has to
            # be told which one failed and why.
            written = _write_events(record, client, conventions, status == "promoted")
            outcome.event_ids = written["event_ids"]
            outcome.on_calendar = written["on_calendar"]
            if written["issue"]:
                outcome.status = written["status"]
                outcome.reason = written["issue"]["message"]
                outcome.issues.append(written["issue"])

        submission.outcomes.append(outcome)

    if not dry_run:
        _save(submission.to_dict())
    return submission


def _use_calendar_zone(conventions: dict, client) -> None:
    if client is not None and not conventions.get("default_timezone"):
        zone = getattr(client, "calendar_timezone", lambda: None)()
        if zone:
            conventions["default_timezone"] = zone


def _write_events(record: Record, client, conventions: dict, promote: bool) -> dict:
    """Write one record's events, and account for every one that got written.

    Whatever fails, the ids of events that exist are in the result: an event
    nobody has the id of can be neither reviewed nor removed from here.
    """
    result = {"event_ids": [], "on_calendar": [], "status": "pending", "issue": None}

    def failed(level: str, code: str, message: str) -> dict:
        result["issue"] = {"level": level, "code": code, "message": message, "source": "store"}
        return result

    try:
        pending_id = client.pending_calendar_id()
        for body in to_google_events(record, conventions):
            event = client.create(body, pending_id, colour_id=conventions.get("pending_color_id"))
            result["event_ids"].append(event["id"])
    except Exception as exc:  # noqa: BLE001 - one record's write, not the batch's
        # Half a stay is no use. Take back what was written, where that works.
        for event_id in list(result["event_ids"]):
            try:
                client.delete(event_id, pending_id)
            except Exception as problem:  # noqa: BLE001 - the id is kept
                if not is_gone(problem):
                    continue
            result["event_ids"].remove(event_id)
        result["status"] = "rejected"
        return failed(
            "error", "calendar.write_failed", f"Google rejected this event: {_terse(exc)}"
        )

    if promote:
        try:
            target_id = client.target_calendar_id()
            for event_id in result["event_ids"]:
                client.move(event_id, pending_id, target_id)
                result["on_calendar"].append(event_id)
        except Exception as exc:  # noqa: BLE001 - it is still in pending, and says so
            return failed(
                "warn",
                "calendar.move_failed",
                "This passed every check but could not be moved to your calendar "
                f"({_terse(exc)}). It is waiting in pending.",
            )
    return result


def _save(data: dict) -> Path:
    cfg = get_config()
    cfg.ensure_dirs()
    path = cfg.records_dir / f"{data['submission_id']}.json"
    write_private(path, json.dumps(data, indent=2))
    return path


@contextmanager
def _editing(submission_id: str, index: int):
    """One stored record, held against every other change until this is done."""
    if load(submission_id) is None:
        raise KeyError(f"No such submission: {submission_id}")
    with locked(f"submission-{submission_id}"):
        data = load(submission_id)
        try:
            record = data["records"][index]
        except (IndexError, KeyError, TypeError) as exc:
            raise KeyError(f"No record {index} in submission {submission_id}") from exc
        yield data, record


@contextmanager
def _asking_google():
    """Turn whatever Google objected to into one sentence for the page."""
    try:
        yield
    except CalendarError:
        raise
    except Exception as exc:  # noqa: BLE001 - reported, with the record left as it was
        raise CalendarError(f"Google Calendar could not do that: {_terse(exc)}") from exc


def _on_calendar(record: dict) -> list[str]:
    """Which of a record's events are on the real calendar."""
    if "on_calendar" in record:
        return list(record["on_calendar"])
    # Saved before this was tracked: all of them or none.
    return list(record.get("event_ids", [])) if record["status"] == "promoted" else []


def _calendar_of(event_id: str, record: dict, client) -> str:
    if event_id in _on_calendar(record):
        return client.target_calendar_id()
    return client.pending_calendar_id()


def load(submission_id: str) -> dict | None:
    path = get_config().records_dir / f"{submission_id}.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def note_duration(submission_id: str, seconds: float) -> None:
    """Record how long this submission took to read.

    Kept so the waiting page can be told what a normal wait looks like here,
    measured on this machine with these models, rather than working from a
    number somebody guessed.
    """
    if load(submission_id) is None:
        return
    with locked(f"submission-{submission_id}"):
        data = load(submission_id)
        data["duration_seconds"] = round(seconds, 1)
        _save(data)


#: How long a batch counts as already sent. Covers a client that gave up
#: waiting and tried again, not somebody returning to a trip next week.
RESUBMIT_WINDOW = timedelta(hours=24)


def find_identical(input_sha256: str, submitted_by: str) -> dict | None:
    """The submission this exact batch already produced, if it still stands.

    Not one with a discarded record: throwing it away and sending it again
    means it is wanted again. Nor one that found nothing, or that Google
    refused part of: there, sending it again is the way to get it written.
    """
    cfg = get_config()
    if not input_sha256 or not cfg.records_dir.exists():
        return None
    now = datetime.now(timezone.utc)
    paths = sorted(cfg.records_dir.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    for path in paths:
        # Written no earlier than it was created, so the rest are older still.
        if now.timestamp() - path.stat().st_mtime > RESUBMIT_WINDOW.total_seconds():
            break
        data = load(path.stem)
        if not data or data.get("input_sha256") != input_sha256:
            continue
        if data.get("submitted_by") != submitted_by:
            continue
        if now - datetime.fromisoformat(data["created"]) > RESUBMIT_WINDOW:
            continue
        records = data.get("records", [])
        refused = any(
            i.get("code") == "calendar.write_failed" for r in records for i in r["issues"]
        )
        if records and not refused and all(r["status"] != "discarded" for r in records):
            return data
    return None


def add_issues(submission_id: str, found: dict[int, list[dict]]) -> None:
    """Add findings to records already saved, by their position."""
    for index, issues in found.items():
        with _editing(submission_id, index) as (data, record):
            record["issues"].extend(issues)
            _save(data)


#: Used until enough submissions have been timed to say anything. Deliberately
#: short: it is how long a page waits before deciding a result is not coming.
DEFAULT_WAIT_SECONDS = 5.0


def typical_duration(sample: int = 20) -> float:
    """How long a submission usually takes, from the ones actually measured.

    The slowest of the recent ones rather than the average: this number is a
    deadline for waiting, and a deadline set at the average is missed half the
    time. Bounded at both ends, because one 40-second outlier should not make
    every future page wait 40 seconds.
    """
    cfg = get_config()
    if not cfg.records_dir.exists():
        return DEFAULT_WAIT_SECONDS

    paths = sorted(cfg.records_dir.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    seen: list[float] = []
    for path in paths[: sample * 2]:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data.get("duration_seconds"), (int, float)):
            seen.append(float(data["duration_seconds"]))
        if len(seen) >= sample:
            break

    if len(seen) < 3:
        return DEFAULT_WAIT_SECONDS
    seen.sort()
    ninetieth = seen[min(len(seen) - 1, int(len(seen) * 0.9))]
    return max(3.0, min(30.0, ninetieth))


def latest_submission(since: str | None = None) -> dict | None:
    """The newest submission, optionally only if it is newer than `since`.

    What answers "did the batch I lost track of actually finish?".
    """
    cfg = get_config()
    if not cfg.records_dir.exists():
        return None
    paths = sorted(cfg.records_dir.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    for path in paths[:5]:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if since and str(data.get("created", "")) < since:
            continue
        return data
    return None


def recent(limit: int = 25, include_discarded: bool = False) -> list[dict]:
    """Recent submissions, without the records you have already dealt with.

    Discarding is the answer to "this is wrong, take it away". Leaving the card
    on screen afterwards means the review list only ever grows, and the one
    thing the user asked for — for it to go — is the one thing that did not
    happen. The record stays on disk either way, so nothing is lost.
    """
    cfg = get_config()
    if not cfg.records_dir.exists():
        return []
    paths = sorted(cfg.records_dir.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)

    out: list[dict] = []
    for path in paths:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            continue

        # The position in the stored list is what promote and discard address,
        # so it has to survive any filtering of that list.
        for position, record in enumerate(data.get("records", [])):
            record["index"] = position

        if not include_discarded:
            data["records"] = [r for r in data.get("records", []) if r.get("status") != "discarded"]
            # A submission whose every record was discarded has nothing left
            # to show, and its heading alone would be a row of noise.
            if not data["records"]:
                continue

        out.append(data)
        if len(out) >= limit:
            break
    return out


def promote(submission_id: str, index: int, client: CalendarClient | None = None) -> dict:
    """Move a held record's events onto the real calendar after human review."""
    with _editing(submission_id, index) as (data, record):
        if record["status"] == "promoted":
            return record
        if record["status"] != "pending" or not record.get("event_ids"):
            raise AmendError("Only a record waiting in pending can be added to the calendar.")

        client = client or CalendarClient()
        moved = _on_calendar(record)
        try:
            with _asking_google():
                for event_id in record["event_ids"]:
                    if event_id not in moved:
                        client.move(
                            event_id, client.pending_calendar_id(), client.target_calendar_id()
                        )
                        moved.append(event_id)
        finally:
            # Saved even when a later one fails, so trying again carries on
            # from there instead of moving the first event twice.
            record["on_calendar"] = moved
            _save(data)

        record["status"] = "promoted"
        record["reason"] = "Promoted manually after review."
        _save(data)
        return record


def retry(submission_id: str, index: int, client: CalendarClient | None = None) -> dict:
    """Write a record again after Google refused it. It waits in pending."""
    with _editing(submission_id, index) as (data, stored):
        refused = [i for i in stored["issues"] if i.get("code") == "calendar.write_failed"]
        if stored["status"] != "rejected" or not refused or not stored.get("record"):
            raise AmendError("Only a record Google refused can be tried again.")

        client = client or CalendarClient()
        with _asking_google():
            client.pending_calendar_id()
        _delete_events(data, stored, client)

        conventions = load_conventions()
        _use_calendar_zone(conventions, client)
        record = RecordAdapter.validate_python(stored["record"])
        written = _write_events(record, client, conventions, promote=False)

        stored["event_ids"] = written["event_ids"]
        stored["issues"] = [i for i in stored["issues"] if i not in refused]
        stored["status"] = written["status"]
        stored["reason"] = "Written on a second try; held for review."
        if written["issue"]:
            stored["reason"] = written["issue"]["message"]
            stored["issues"].append(written["issue"])
        _save(data)
        return stored


def undo(count: int = 1, client: CalendarClient | None = None) -> list[str]:
    """Reverse the most recent writes, and make the stored records say so."""
    client = client or CalendarClient()
    messages = []
    with locked("undo"):
        for entry, error in client.undo_entries(count):
            title = entry.get("summary") or entry.get("event_id")
            if error:
                messages.append(f"could not undo '{title}': {error}")
                continue
            deleted = entry["action"] == "create"
            _after_undo(entry["event_id"], deleted)
            messages.append(
                f"deleted '{title}'" if deleted else f"moved '{title}' back to pending"
            )
    return messages


def _after_undo(event_id: str, deleted: bool) -> None:
    for path in get_config().records_dir.glob("*.json"):
        data = load(path.stem) or {}
        for index, record in enumerate(data.get("records", [])):
            if event_id not in record.get("event_ids", []):
                continue
            with _editing(path.stem, index) as (current, stored):
                stored["on_calendar"] = [e for e in _on_calendar(stored) if e != event_id]
                if deleted:
                    stored["event_ids"] = [e for e in stored["event_ids"] if e != event_id]
                if stored["event_ids"]:
                    stored["status"] = "pending"
                    stored["reason"] = "Moved back to pending by undo."
                else:
                    stored["status"] = "discarded"
                    stored["reason"] = "Removed by undo."
                _save(current)
            return


class AmendError(RuntimeError):
    """Raised when a record cannot be corrected in place."""


def _instant(payload: dict | None) -> datetime | None:
    """A Google event time as a moment, whatever zone it is written in.

    Google answers in the calendar's zone, not the one the event was given, so
    two of these can only be compared as instants.
    """
    stamp = (payload or {}).get("dateTime")
    if not stamp:
        return None
    try:
        when = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        if when.tzinfo is None:
            when = when.replace(tzinfo=ZoneInfo(payload["timeZone"]))
    except (KeyError, ValueError, OSError):  # an unknown zone name is a KeyError
        return None
    return when


def _retime(record: Record, changes: dict, end_followed: bool) -> None:
    """Put corrected times on the stored record, so it re-renders with them."""
    for payload, held, names in (
        (changes.get("start"), start_local(record), ("departure", "check_in", "start")),
        (changes.get("end"), end_local(record), ("arrival", "check_out", "end")),
    ):
        if payload is None:
            continue
        local = datetime.fromisoformat(payload["dateTime"])
        if held is not None:
            held.local = local
            if end_followed and names[0] == "arrival":
                held.timezone = payload.get("timeZone") or held.timezone
        elif not end_followed:
            name = next(n for n in names if n in type(record).model_fields)
            setattr(record, name, LocalTime(local=local, timezone=payload.get("timeZone")))


def amend(
    submission_id: str,
    index: int,
    summary: str | None = None,
    start: str | None = None,
    end: str | None = None,
    client: CalendarClient | None = None,
) -> dict:
    """Correct a held record's title or times before it is promoted.

    This is what makes "held for review" a decision rather than a dead end.
    A boarding-pass barcode gives a route and a date but no time, and telling
    someone to fix that in Google Calendar and then come back would defeat the
    point of reviewing it here.

    Times are supplied as naive local strings ("2026-03-04T09:35"); the zone
    already on the event is kept, because that zone came from the airport
    database and is more likely right than anything retyped by hand.
    """
    with _editing(submission_id, index) as (data, record):
        return _amend(data, record, index, summary, start, end, client)


def _amend(data, record, index, summary, start, end, client) -> dict:
    event_ids = record.get("event_ids", [])
    if not event_ids:
        raise AmendError("This record has no calendar event to correct.")
    if len(event_ids) > 1:
        raise AmendError(
            "This record was written as two events (check-in and check-out). "
            "Edit those directly in your calendar."
        )

    client = client or CalendarClient()
    with _asking_google():
        calendar_id = _calendar_of(event_ids[0], record, client)
        existing = client.get_event(event_ids[0], calendar_id)
    changes: dict = {}
    changed: list[str] = []

    if summary and summary.strip() and summary.strip() != record.get("summary"):
        changes["summary"] = summary.strip()
        changed.append("title")

    for field, value in (("start", start), ("end", end)):
        if not value or not value.strip():
            continue
        stamp = _normalise_local(value)
        if stamp is None:
            raise AmendError(f"'{value}' is not a date and time I can read.")
        existing_field = existing.get(field, {})
        payload = {"dateTime": stamp}
        # Keep the zone the validators resolved rather than the browser's.
        if existing_field.get("timeZone"):
            payload["timeZone"] = existing_field["timeZone"]
        changes[field] = payload
        changed.append(field)

    if not changes:
        return record

    end_followed = False
    if "start" in changes and "end" not in changes:
        # Google rejects a start that lands after the existing end.
        new_start, old_end = _instant(changes["start"]), _instant(existing.get("end"))
        if new_start and old_end and old_end < new_start:
            changes["end"] = dict(changes["start"])
            changed.append("end")
            end_followed = True

    # The warnings that asked for exactly this edit no longer apply.
    spent = {"flight.no_departure_time", "leg.no_departure_time", "leg.no_arrival"}
    corrected = None
    if record.get("record"):
        corrected = RecordAdapter.validate_python(record["record"])
        corrected.issues = [i for i in corrected.issues if i.code not in spent]
        _retime(corrected, changes, end_followed)
        conventions = load_conventions()
        _use_calendar_zone(conventions, client)
        changes["description"] = event_description(corrected, conventions)

    with _asking_google():
        updated = client.patch(event_ids[0], calendar_id, changes)

    record["summary"] = updated.get("summary", record["summary"])
    if "title" in changed:
        record["title"] = record["summary"]
    if corrected is not None:
        record["record"] = corrected.model_dump(mode="json")
        record["ics"] = record_to_ics(
            corrected,
            conventions,
            uid_seed=f"{data['submission_id']}-{index}",
            title=record.get("title"),
        )
        record["times_kept"] = True
    record["reason"] = "Corrected by hand (" + ", ".join(changed) + ")."
    record["issues"] = [i for i in record.get("issues", []) if i.get("code") not in spent]
    record["edited"] = True
    _save(data)
    return record


def resolve_dispute(
    submission_id: str,
    index: int,
    field_name: str,
    value: str,
    client: CalendarClient | None = None,
) -> dict:
    """Settle a disagreement the readings and the model both left open.

    The last resort, and the only one with a person in it. Two readings
    differed, the model that read the document could not point to a line that
    decided it, so the question goes to whoever is holding the ticket — who
    can simply look.

    The choice is restricted to the values that were actually offered. This is
    a tie-break between two readings of a document, not a free text field, and
    a value neither reading produced would have no evidence behind it at all.
    """
    with _editing(submission_id, index) as (data, stored):
        return _resolve_dispute(data, stored, index, field_name, value, client)


def _forget_airport(record: Record, place_name: str, disputes: list[dict]) -> None:
    """Drop what was known about the airport the old code named."""
    place = getattr(record, place_name)
    chosen = {d["field"] for d in disputes if d.get("chosen")}
    for name in ("name", "city", "address", "latitude", "longitude", "timezone"):
        if f"{place_name}.{name}" not in chosen:
            setattr(place, name, None)
    when = getattr(record, {"origin": "departure", "destination": "arrival"}[place_name], None)
    if when is not None:
        when.timezone = None


#: The checks that depend on which airport it is, and need no network.
_AIRPORT_CHECKS = {"resolve", "repair", "geo"}


def _recheck_airport(record: Record, stored: dict) -> None:
    from .validate import geo, repair, resolve

    record.issues = [i for i in record.issues if i.source not in _AIRPORT_CHECKS]
    before = len(record.issues)
    trip = Itinerary(records=[record])
    for check in (resolve, repair, geo):
        check.run(trip)
    record.issues = trip.records[0].issues
    stored["issues"] = [
        i for i in stored.get("issues", []) if i.get("source") not in _AIRPORT_CHECKS
    ] + [i.model_dump(mode="json") for i in record.issues[before:]]
    stored["confidence"] = record.confidence()


def _resolve_dispute(data, stored, index, field_name, value, client) -> dict:
    dispute = next(
        (d for d in stored.get("disputes", []) if d.get("field") == field_name), None
    )
    if dispute is None:
        raise AmendError(f"Nothing was disputed about {field_name}.")
    if value not in dispute.get("values", []):
        raise AmendError("That was not one of the readings on offer.")
    if not stored.get("record"):
        raise AmendError("This record was saved before choices could be applied.")

    record = RecordAdapter.validate_python(stored["record"])
    holder = record
    *path, attribute = field_name.split(".")
    for step in path:
        holder = getattr(holder, step, None)
        if holder is None:
            raise AmendError(f"{field_name} is not part of this record any more.")
    new_airport = attribute == "iata" and getattr(holder, attribute) != value
    setattr(holder, attribute, value)
    if new_airport and path in (["origin"], ["destination"]):
        _forget_airport(record, path[0], stored.get("disputes", []))
        _recheck_airport(record, stored)

    # Re-rendered rather than patched: the title, the location and the
    # description are all derived from this field, and editing the finished
    # strings would leave them disagreeing with each other. A title the user
    # typed is theirs, and stays.
    event_ids = stored.get("event_ids", [])
    if event_ids:
        client = client or CalendarClient()
    conventions = load_conventions()
    _use_calendar_zone(conventions, client)
    title = stored.get("title")
    stored["summary"] = title or event_summary(record, conventions)
    stored["ics"] = record_to_ics(
        record, conventions, uid_seed=f"{data['submission_id']}-{index}", title=title
    )
    stored["record"] = record.model_dump(mode="json")
    dispute["chosen"] = value

    if all(d.get("chosen") for d in stored.get("disputes", [])):
        # Every open question answered; the warning that asked them is spent.
        stored["issues"] = [
            issue
            for issue in stored.get("issues", [])
            if issue.get("code") != "consensus.models_disagree"
        ]
    stored["edited"] = True

    if event_ids:
        keys = ["location", "description"]
        if not title:
            keys.append("summary")
        # Another airport is another zone, so the same clock time is another
        # moment. Skipped for times corrected before the record kept them.
        kept = stored.get("times_kept") or not str(stored.get("reason")).startswith("Corrected")
        if new_airport and kept:
            keys += ["start", "end"]
        with _asking_google():
            for event_id, body in zip(event_ids, to_google_events(record, conventions)):
                client.patch(
                    event_id,
                    _calendar_of(event_id, stored, client),
                    {key: body[key] for key in keys if key in body},
                )

    _save(data)
    return stored


def _normalise_local(value: str) -> str | None:
    """Accept what a browser's datetime-local input sends, and a bit more."""
    text = value.strip().replace(" ", "T")
    for fmt in ("%Y-%m-%dT%H:%M", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(text, fmt).isoformat(timespec="seconds")
        except ValueError:
            continue
    return None


def discard(submission_id: str, index: int, client: CalendarClient | None = None) -> dict:
    """Delete a held record's events entirely."""
    with _editing(submission_id, index) as (data, record):
        _delete_events(data, record, client)
        record["status"] = "discarded"
        record["reason"] = "Discarded after review."
        _save(data)
        return record


def _delete_events(data: dict, record: dict, client: CalendarClient | None) -> None:
    """Delete a record's events, keeping the id of any that could not be."""
    if not record.get("event_ids"):
        return
    client = client or CalendarClient()
    for event_id in list(record["event_ids"]):
        try:
            client.delete(event_id, _calendar_of(event_id, record, client))
        except CalendarError:
            raise
        except Exception as exc:  # noqa: BLE001 - already gone is fine, the rest is not
            if not is_gone(exc):
                raise CalendarError(
                    f"The event is still on the calendar, because deleting it failed: {_terse(exc)}"
                ) from exc
        record["on_calendar"] = [e for e in _on_calendar(record) if e != event_id]
        record["event_ids"].remove(event_id)
        _save(data)
