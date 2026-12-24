"""Who may ask for what, how often, and what happens when it is asked twice."""

import threading
import time

import pytest
from fastapi.testclient import TestClient

import wayfare.config as config
import wayfare.web.app as web
from wayfare import store
from wayfare.calendar_api import CalendarError, NotAuthorised
from wayfare.schema import IssueLevel, Itinerary

from test_store_and_calendar_agree import Google, flight

OWNER = {"authorization": "Bearer owner-secret"}
AGENT = {"authorization": "Bearer agent-secret"}
HTML = {"accept": "text/html"}


@pytest.fixture
def google(monkeypatch, tmp_path):
    monkeypatch.setenv("WAYFARE_OWNER_TOKEN", "owner-secret")
    monkeypatch.setenv("WAYFARE_AGENT_TOKEN", "agent-secret")
    monkeypatch.setenv("WAYFARE_SECRETS_DIR", str(tmp_path / "secrets"))
    monkeypatch.setenv("WAYFARE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(config, "_config", None)
    google = Google()
    google.context_window = lambda records: []
    monkeypatch.setattr(store, "CalendarClient", lambda: google)
    monkeypatch.setattr(web, "CalendarClient", lambda: google)
    google.read = []

    def read(path, name):
        google.read.append((name, path.read_bytes()))
        itinerary = Itinerary(records=[flight()])
        itinerary.source_text[name] = path.read_text()
        return itinerary

    monkeypatch.setattr(web, "_read_one", read)
    return google


@pytest.fixture
def anyone(google):
    return TestClient(web.app, raise_server_exceptions=False)


@pytest.fixture
def browser(google):
    client = TestClient(web.app, raise_server_exceptions=False)
    client.cookies.set("wayfare_token", "owner-secret")
    return client


def files(*bodies, name="image.txt"):
    return [("upload", (name, body, "text/plain")) for body in bodies]


def ingest(client, headers=OWNER, body=b"BA117", **data):
    return client.post("/api/v1/ingest", files=files(body), data=data, headers=headers)


# --- the same thing twice ------------------------------------------------


def test_the_same_batch_again_returns_the_first(anyone, google):
    first, second = ingest(anyone).json(), ingest(anyone).json()
    assert first["already_submitted"] is False
    assert second["already_submitted"] is True
    assert second["submission_id"] == first["submission_id"]
    assert google.count == 1


def test_again_reads_it_afresh(anyone, google):
    first = ingest(anyone).json()
    second = ingest(anyone, again="1").json()
    assert second["submission_id"] != first["submission_id"]
    assert second["already_submitted"] is False


def test_a_discarded_batch_can_be_sent_again(anyone, google):
    first = ingest(anyone).json()
    store.discard(first["submission_id"], 0, client=google)
    assert ingest(anyone).json()["submission_id"] != first["submission_id"]


def test_a_batch_google_refused_can_be_sent_again(anyone, google):
    google.refuse["create"] = RuntimeError("no")
    first = ingest(anyone).json()
    google.refuse.clear()
    second = ingest(anyone).json()
    assert second["submission_id"] != first["submission_id"]
    assert second["summary"]["rejected"] == 0


def test_the_agent_is_not_given_the_owners_copy(anyone, google):
    owners = ingest(anyone).json()
    agents = ingest(anyone, AGENT).json()
    assert agents["submission_id"] != owners["submission_id"]
    assert agents["summary"]["promoted"] == 0


def test_the_page_says_it_was_sent_before(browser, google):
    browser.post("/submit", files=files(b"BA117"), headers=HTML)
    page = browser.post("/submit", files=files(b"BA117"), headers=HTML).text
    assert "You already sent this" in page


def test_a_retry_waits_for_the_first_answer(anyone, google, monkeypatch):
    """A client that gave up while the first was still being read."""
    quick = web._read_one

    def slow(path, name):
        time.sleep(0.3)
        return quick(path, name)

    monkeypatch.setattr(web, "_read_one", slow)
    answers = []
    threads = [
        threading.Thread(target=lambda: answers.append(ingest(anyone).json())) for _ in range(2)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len({a["submission_id"] for a in answers}) == 1
    assert google.count == 1


# --- names ---------------------------------------------------------------


@pytest.mark.parametrize("background", ["", "1"])
def test_two_files_with_one_name_are_both_read(browser, google, background):
    response = browser.post(
        "/submit", files=files(b"first", b"second"), data={"background": background}
    )
    if background:
        job = response.json()["job"]
        for _ in range(200):
            if browser.get(f"/progress/{job}").json()["done"]:
                break
            time.sleep(0.02)
    assert [(n, b) for n, b in google.read] == [("image.txt", b"first"), ("image (2).txt", b"second")]


# --- being busy ----------------------------------------------------------


def test_the_site_answers_while_a_document_is_read(anyone, google, monkeypatch):
    started, finish = threading.Event(), threading.Event()

    def slow(path, name):
        started.set()
        finish.wait(5)
        return Itinerary(records=[flight()])

    monkeypatch.setattr(web, "_read_one", slow)
    with anyone:  # One event loop for every request, as in the real server.
        reading = [
            threading.Thread(target=ingest, args=(anyone, OWNER, body)) for body in (b"1", b"2")
        ]
        for thread in reading:
            thread.start()
        try:
            assert started.wait(5)
            for _ in range(200):
                if web._slots._value == 0:
                    break
                time.sleep(0.01)
            assert anyone.get("/healthz").status_code == 200
            assert not finish.is_set()

            busy = ingest(anyone, body=b"3")
            assert busy.status_code == 429
            assert int(busy.headers["retry-after"]) > 0
        finally:
            finish.set()
            for thread in reading:
                thread.join()
    assert ingest(anyone, body=b"3").status_code == 200


# --- other sites ---------------------------------------------------------


@pytest.mark.parametrize(
    "headers",
    [
        {"sec-fetch-site": "same-site", "origin": "https://mn.example.com"},
        {"sec-fetch-site": "cross-site"},
        {"origin": "https://mn.example.com"},
    ],
)
def test_another_site_cannot_use_the_cookie(browser, headers):
    for path in ("/submit", "/setup/model", "/api/v1/undo"):
        response = browser.post(path, data={"text": "x"}, headers=headers)
        assert response.status_code == 403, path


@pytest.mark.parametrize(
    "headers",
    [
        {"sec-fetch-site": "same-origin", "origin": "null"},
        {"origin": "http://testserver"},
        {"origin": "null"},
        {},
    ],
)
def test_this_site_still_can(browser, headers):
    assert browser.post("/api/v1/undo", headers=headers).status_code == 200


def test_a_bearer_token_needs_no_origin(anyone):
    headers = {**OWNER, "sec-fetch-site": "cross-site", "origin": "https://elsewhere.example"}
    assert anyone.post("/api/v1/undo", headers=headers).status_code == 200
    assert ingest(anyone, AGENT).status_code == 200


def test_another_site_cannot_sign_you_in(anyone):
    response = anyone.post(
        "/login", data={"token": "owner-secret"}, headers={"sec-fetch-site": "same-site"}
    )
    assert response.status_code == 403


# --- tokens and scope ----------------------------------------------------


def test_a_token_that_is_not_ascii_is_simply_wrong(anyone):
    assert anyone.post("/login", data={"token": "pässword"}).status_code == 401
    odd = {"cookie": "wayfare_token=p\u00e4ss".encode("latin-1")}
    assert anyone.get("/", headers=odd).status_code == 200
    assert anyone.get("/setup", headers=odd).status_code == 401


def test_an_agent_reads_back_its_own_only(anyone, google):
    owners = ingest(anyone).json()["submission_id"]
    agents = ingest(anyone, AGENT).json()["submission_id"]
    old = store.commit(Itinerary(records=[flight()]), "old", client=google).submission_id
    data = store.load(old)
    del data["submitted_by"]
    store._save(data)

    def status(submission, headers):
        return anyone.get(f"/api/v1/submissions/{submission}", headers=headers).status_code

    assert status(agents, AGENT) == 200
    assert status(owners, AGENT) == status(old, AGENT) == status("nothing", AGENT) == 404
    assert [status(s, OWNER) for s in (owners, agents, old)] == [200, 200, 200]


def test_an_agent_is_not_told_what_is_on_the_calendar(anyone, google, monkeypatch):
    def recheck(itinerary):
        for record in itinerary.records:
            record.add_issue(IssueLevel.WARN, "record.possible_duplicate", "Already there.", "x")
        return itinerary

    monkeypatch.setattr(web, "_recheck_with_calendar", recheck)
    answer = ingest(anyone, AGENT)
    plain = ingest(anyone, AGENT, b"another").json()
    assert "possible_duplicate" not in answer.text
    assert "Already there" not in answer.text
    assert answer.json()["records"][0]["confidence"] == plain["records"][0]["confidence"]

    path = f"/api/v1/submissions/{answer.json()['submission_id']}"
    assert "possible_duplicate" not in anyone.get(path, headers=AGENT).text
    assert "possible_duplicate" in anyone.get(path, headers=OWNER).text


# --- trouble with Google -------------------------------------------------


def test_no_calendar_is_a_503(anyone, google):
    google.refuse["connect"] = NotAuthorised("not connected")
    assert ingest(anyone).status_code == 503


def test_a_failed_discard_gets_a_page(browser, google):
    submission = ingest(browser).json()["submission_id"]
    google.refuse["delete"] = CalendarError("backend error")
    response = browser.post(f"/submissions/{submission}/records/0/discard", headers=HTML)
    assert response.status_code == 502
    assert "backend error" in response.text
    assert store.load(submission)["records"][0]["event_ids"] == ["e1"]


def test_try_again_is_offered_and_works(browser, google):
    google.refuse["create"] = RuntimeError("no")
    submission = ingest(browser).json()["submission_id"]
    google.refuse.clear()
    assert "Try again" in browser.get(f"/submissions/{submission}", headers=HTML).text
    browser.post(f"/submissions/{submission}/records/0/retry")
    assert store.load(submission)["records"][0]["status"] == "pending"


# --- headers -------------------------------------------------------------


def test_pages_are_not_kept_and_not_guessed_at(browser):
    for path in ("/setup", "/about", "/nothing"):
        headers = browser.get(path, headers=HTML).headers
        assert headers["cache-control"] == "no-store"
        assert headers["x-content-type-options"] == "nosniff"
        assert "default-src 'none'" in headers["content-security-policy"]
