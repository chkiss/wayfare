"""What is saved here must stay true of what is on the calendar."""

import json
import threading
from datetime import datetime

import pytest

import wayfare.config as config
from wayfare import store
from wayfare.calendar_api import CalendarClient, CalendarError, NotAuthorised
from wayfare.schema import FlightRecord, Itinerary, LocalTime, Place, Provenance
from wayfare.validate import run_all


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("WAYFARE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(config, "_config", None)


class GoogleError(Exception):
    def __init__(self, status):
        super().__init__(f"HTTP {status}")
        self.resp = type("Response", (), {"status": status})()


class Google(CalendarClient):
    """Two calendars in memory, with the real undo log on top."""

    service = None

    def __init__(self):
        super().__init__()
        self.calendars = {"pend": {}, "real": {}}
        self.count = 0
        self.refuse = {}

    def _check(self, action):
        if action in self.refuse:
            raise self.refuse[action]

    def calendar_timezone(self):
        return "America/New_York"

    def pending_calendar_id(self):
        self._check("connect")
        return "pend"

    def target_calendar_id(self):
        return "real"

    def create(self, body, calendar_id, colour_id=None):
        self._check("create")
        self.count += 1
        event = dict(body, id=f"e{self.count}")
        self.calendars[calendar_id][event["id"]] = event
        self._log({"action": "create", "calendar_id": calendar_id,
                   "event_id": event["id"], "summary": body["summary"]})
        return event

    def move(self, event_id, source, destination, undoes=None):
        self._check("move")
        event = self.calendars[source].pop(event_id)
        self.calendars[destination][event_id] = event
        self._log({"action": "move", "event_id": event_id, "from": source,
                   "to": destination, "summary": event["summary"],
                   **({"undoes": undoes} if undoes else {})})
        return event

    def get_event(self, event_id, calendar_id):
        return self.calendars[calendar_id][event_id]

    def patch(self, event_id, calendar_id, changes):
        self._check("patch")
        self.calendars[calendar_id][event_id].update(changes)
        return self.calendars[calendar_id][event_id]

    def delete(self, event_id, calendar_id):
        self._check("delete")
        if event_id not in self.calendars[calendar_id]:
            raise GoogleError(410)
        del self.calendars[calendar_id][event_id]
        self._log({"action": "delete", "calendar_id": calendar_id, "event_id": event_id})

    def where(self):
        return {name: sorted(events) for name, events in self.calendars.items()}


def to_frankfurt():
    return flight("902", "FRA", departs="2026-03-31T14:20", arrives="2026-03-31T17:00")


def flight(number="117", destination="JFK", departs="2026-03-31T08:20", arrives="2026-03-31T11:20"):
    return FlightRecord(
        carrier="BA",
        number=number,
        origin=Place(iata="LHR"),
        destination=Place(iata=destination),
        departure=LocalTime(local=datetime.fromisoformat(departs)),
        arrival=LocalTime(local=datetime.fromisoformat(arrives)),
        provenance=Provenance(extractor="llm", source_file="a"),
        extraction_confidence=0.85,
    )


def submit(google, *records, **kwargs):
    itinerary = run_all(Itinerary(records=list(records) or [flight()]))
    return store.commit(itinerary, "a", client=google, **kwargs)


def stored(submission, index=0):
    return store.load(submission.submission_id)["records"][index]


# --- undo ----------------------------------------------------------------


def test_undo_walks_back_and_then_stops():
    """It used to reverse its own reversal and put the event back."""
    google = Google()
    submission = submit(google)
    assert google.where() == {"pend": [], "real": ["e1"]}

    store.undo(1, google)
    assert google.where() == {"pend": ["e1"], "real": []}
    assert stored(submission)["status"] == "pending"

    store.undo(1, google)
    assert google.where() == {"pend": [], "real": []}
    assert stored(submission)["status"] == "discarded"
    assert stored(submission)["event_ids"] == []

    assert store.undo(1, google) == []
    assert google.where() == {"pend": [], "real": []}


def test_a_failed_undo_can_be_tried_again():
    google = Google()
    submission = submit(google)
    google.refuse["move"] = GoogleError(503)
    (message,) = store.undo(1, google)
    assert message.startswith("could not undo")
    assert stored(submission)["status"] == "promoted"

    google.refuse.clear()
    store.undo(1, google)
    assert google.where() == {"pend": ["e1"], "real": []}


def test_undoing_an_event_deleted_by_hand_moves_on():
    google = Google()
    submit(google, allow_promote=False)
    google.calendars["pend"].clear()
    store.undo(1, google)
    assert store.undo(1, google) == []


def test_a_log_from_before_ids_still_works():
    google = Google()
    google.cfg.ensure_dirs()
    old = [
        {"action": "create", "calendar_id": "pend", "event_id": "e1", "summary": "x"},
        {"action": "move", "event_id": "e1", "from": "pend", "to": "real", "summary": "x"},
        # An undo, as it was logged then: its own move, then the marker.
        {"action": "move", "event_id": "e1", "from": "real", "to": "pend", "summary": "x"},
        {"action": "undone", "event_id": "e1"},
    ]
    google.cfg.undo_log.write_text("".join(json.dumps(e) + "\n" for e in old))
    google.calendars["pend"]["e1"] = {"summary": "x"}

    assert [e["action"] for e in google.undoable()] == ["create"]
    store.undo(1, google)
    assert google.where() == {"pend": [], "real": []}


# --- discard and failed writes -------------------------------------------


def test_a_discard_that_failed_keeps_the_event():
    google = Google()
    submission = submit(google, allow_promote=False)
    google.refuse["delete"] = GoogleError(503)
    with pytest.raises(CalendarError):
        store.discard(submission.submission_id, 0, client=google)
    assert stored(submission)["event_ids"] == ["e1"]
    assert stored(submission)["status"] == "pending"

    google.refuse.clear()
    store.discard(submission.submission_id, 0, client=google)
    assert google.where() == {"pend": [], "real": []}


def test_an_event_already_deleted_counts_as_discarded():
    google = Google()
    submission = submit(google, allow_promote=False)
    google.calendars["pend"].clear()
    assert store.discard(submission.submission_id, 0, client=google)["status"] == "discarded"


def test_a_failed_move_leaves_the_record_waiting():
    google = Google()
    google.refuse["move"] = GoogleError(503)
    submission = submit(google)
    record = stored(submission)
    assert record["status"] == "pending"
    assert record["event_ids"] == ["e1"]
    assert "calendar.move_failed" in [i["code"] for i in record["issues"]]

    google.refuse.clear()
    assert store.promote(submission.submission_id, 0, client=google)["status"] == "promoted"
    assert google.where() == {"pend": [], "real": ["e1"]}


def test_no_credentials_is_not_a_rejection():
    google = Google()
    google.refuse["connect"] = NotAuthorised("not connected")
    with pytest.raises(NotAuthorised):
        submit(google)
    assert store.recent(5) == []


def test_a_refused_record_can_be_tried_again():
    google = Google()
    google.refuse["create"] = GoogleError(500)
    submission = submit(google)
    assert stored(submission)["status"] == "rejected"

    google.refuse.clear()
    record = store.retry(submission.submission_id, 0, client=google)
    assert record["status"] == "pending"
    assert record["issues"] == [i for i in record["issues"] if i["level"] != "error"]
    assert google.where() == {"pend": ["e1"], "real": []}


def test_a_discarded_record_cannot_be_promoted():
    google = Google()
    submission = submit(google, allow_promote=False)
    store.discard(submission.submission_id, 0, client=google)
    with pytest.raises(store.AmendError):
        store.promote(submission.submission_id, 0, client=google)


# --- corrections ---------------------------------------------------------


def test_a_corrected_start_leaves_a_later_end_alone():
    """Google answers in the calendar's zone, so clock times cannot be compared."""
    google = Google()
    submission = submit(google, to_frankfurt(), allow_promote=False)
    event = google.calendars["pend"]["e1"]
    event["start"] = {"dateTime": "2026-03-31T09:20:00-04:00", "timeZone": "Europe/London"}
    event["end"] = {"dateTime": "2026-03-31T11:00:00-04:00", "timeZone": "Europe/Berlin"}

    record = store.amend(submission.submission_id, 0, start="2026-03-31T14:25", client=google)
    assert event["end"]["dateTime"] == "2026-03-31T11:00:00-04:00"
    assert event["start"]["dateTime"].startswith("2026-03-31T14:25")
    assert record["record"]["departure"]["local"].startswith("2026-03-31T14:25")
    assert record["record"]["arrival"]["local"].startswith("2026-03-31T17:00")
    assert "20260331T142500" in record["ics"]
    assert "20260331T142000" not in record["ics"]


def test_a_start_after_the_end_still_moves_the_end():
    google = Google()
    submission = submit(google, to_frankfurt(), allow_promote=False)
    event = google.calendars["pend"]["e1"]
    event["end"] = {"dateTime": "2026-03-31T15:00:00Z", "timeZone": "Europe/Berlin"}
    store.amend(submission.submission_id, 0, start="2026-03-31T16:30", client=google)
    assert event["end"]["dateTime"].startswith("2026-03-31T16:30")


def test_choosing_an_airport_drops_what_was_known_of_the_other():
    google = Google()
    itinerary = run_all(Itinerary(records=[to_frankfurt()]))
    itinerary.records[0].disputes = [
        {"field": "destination.iata", "values": ["FRA", "JFK"], "chosen": None}
    ]
    submission = store.commit(itinerary, "a", client=google, allow_promote=False)
    record = store.resolve_dispute(
        submission.submission_id, 0, "destination.iata", "JFK", client=google
    )
    assert record["record"]["destination"]["timezone"] == "America/New_York"
    assert record["record"]["arrival"]["timezone"] == "America/New_York"
    assert "Frankfurt" not in json.dumps(record["record"])
    assert google.calendars["pend"]["e1"]["end"]["timeZone"] == "America/New_York"


# --- files ---------------------------------------------------------------


def test_state_is_readable_by_its_owner_only():
    google = Google()
    submission = submit(google)
    cfg = google.cfg
    path = cfg.records_dir / f"{submission.submission_id}.json"
    for private in (path, cfg.undo_log, cfg.state_dir, cfg.records_dir):
        assert private.stat().st_mode & 0o077 == 0, private


def test_an_open_directory_is_closed():
    cfg = config.get_config()
    cfg.records_dir.mkdir(parents=True)
    cfg.records_dir.chmod(0o755)
    cfg.ensure_dirs()
    assert cfg.records_dir.stat().st_mode & 0o077 == 0


def test_two_reviews_at_once_both_count():
    google = Google()
    submission = submit(google, flight("117"), to_frankfurt(),
                        allow_promote=False)
    start = threading.Barrier(2)

    def discard(index):
        start.wait()
        store.discard(submission.submission_id, index, client=google)

    threads = [threading.Thread(target=discard, args=(i,)) for i in (0, 1)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    records = store.load(submission.submission_id)["records"]
    assert [r["status"] for r in records] == ["discarded", "discarded"]
