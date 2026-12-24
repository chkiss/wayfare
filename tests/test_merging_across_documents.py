"""Several extractors, several files: what each may say about the others."""

from datetime import date, datetime

from wayfare import batch, pipeline, store
from wayfare.extractors import barcode, icsevent
from wayfare.schema import (
    FlightRecord,
    Itinerary,
    LocalTime,
    Place,
    Provenance,
    TrainRecord,
)
from wayfare.validate import run_all


def bcbp(carrier, number, origin, destination, julian="090"):
    return (
        "M1" + "DOE/JOHN".ljust(20) + "E" + "ABC123 " + origin + destination
        + carrier.ljust(3) + number.rjust(4, "0") + " " + julian + "Y" + "012A"
        + "0001 " + "1" + "00"
    )


def flight(carrier, number, origin, destination, departs, arrives, source="a", **extra):
    return FlightRecord(
        carrier=carrier,
        number=number,
        origin=Place(iata=origin),
        destination=Place(iata=destination),
        departure=LocalTime(local=datetime.fromisoformat(departs)),
        arrival=LocalTime(local=datetime.fromisoformat(arrives)),
        provenance=Provenance(extractor="llm", source_file=source),
        extraction_confidence=0.85,
        **extra,
    )


def read(record, text, name):
    """One document, checked on its own the way the pipeline does it."""
    itinerary = Itinerary(records=[record])
    itinerary.source_text[name] = text
    return run_all(itinerary)


def codes(record):
    return [issue.code for issue in record.issues]


def test_a_carrier_code_with_a_digit_is_kept_whole():
    for carrier in ("B6", "U2", "S4", "BA"):
        (leg,) = barcode.parse(bcbp(carrier, "117", "JFK", "BOS"), date(2026, 3, 1))
        assert leg.carrier == carrier


def test_a_jetblue_pass_and_its_receipt_are_one_flight():
    passes = barcode.to_records(
        barcode.parse(bcbp("B6", "117", "JFK", "BOS"), date(2026, 3, 1)), "a"
    )
    receipt = flight("B6", "117", "JFK", "BOS", "2026-03-31T09:35", "2026-03-31T10:50")
    (merged,) = pipeline._merge([*passes, receipt], Itinerary())
    assert merged.flight_designator() == "B6117"
    assert merged.departure.local == datetime(2026, 3, 31, 9, 35)


def test_the_end_of_a_calendar_event_keeps_its_own_zone():
    text = "\n".join(
        [
            "BEGIN:VCALENDAR", "BEGIN:VEVENT",
            "SUMMARY:Your flight from FRA to JFK",
            "DESCRIPTION:Flight number: LH 400",
            "DTSTART;TZID=Europe/Berlin:20260704T100000",
            "DTEND;TZID=America/New_York:20260704T123000",
            "END:VEVENT", "END:VCALENDAR",
        ]
    )
    (record,) = icsevent.extract(text, "trip.ics")
    assert record.departure.timezone == "Europe/Berlin"
    assert record.arrival.timezone == "America/New_York"


def test_a_round_trip_in_two_files_is_not_held():
    """Each confirmation names its own flight only, and that is not a gap."""
    out = read(
        flight("DL", "100", "JFK", "LHR", "2026-03-04T19:00", "2026-03-05T07:00", "out"),
        "Flight DL 100 4 Mar 2026", "out",
    )
    back = read(
        flight("DL", "200", "LHR", "JFK", "2026-03-11T10:00", "2026-03-11T14:00", "back"),
        "Flight DL 200 11 Mar 2026", "back",
    )
    trip = batch.combine([out, back])
    assert [store.decide(r)[0] for r in trip.records] == ["promoted", "promoted"]


def test_a_leg_missing_from_one_file_still_holds_that_file():
    out = read(
        flight("DL", "100", "JFK", "LHR", "2026-03-04T19:00", "2026-03-05T07:00", "out"),
        "Flight DL 100 4 Mar 2026\nFlight DL 300 6 Mar 2026", "out",
    )
    back = read(
        flight("DL", "200", "LHR", "JFK", "2026-03-11T10:00", "2026-03-11T14:00", "back"),
        "Flight DL 200 11 Mar 2026", "back",
    )
    first, second = batch.combine([out, back]).records
    assert "itinerary.leg_possibly_missing" in codes(first)
    assert "itinerary.leg_possibly_missing" not in codes(second)


def test_a_merged_boarding_pass_still_outranks_an_email():
    (boarding,) = barcode.to_records(
        barcode.parse(bcbp("BA", "117", "LHR", "JFK"), date(2026, 3, 1)), "pass"
    )
    times = ("2026-03-31T08:20", "2026-03-31T11:20")
    (merged,) = pipeline._merge(
        [boarding, flight("BA", "117", "LHR", "JFK", *times)], Itinerary()
    )
    assert merged.provenance.extractor == "barcode+llm"

    email = flight("BA", "117", "LHR", "JFK", *times, "mail", seat="99Z", confirmation="WRONG1")
    (record,) = batch.combine([Itinerary(records=[merged]), Itinerary(records=[email])]).records
    assert record.seat == "12A"
    assert record.confirmation == "ABC123"
    assert "merge.source_conflict" in codes(record)
    assert record.provenance.also_in == ["a", "mail"]


def test_a_train_with_only_a_date_waits_for_a_time():
    train = TrainRecord(
        operator="ICE",
        number="954",
        origin=Place(name="Berlin Hbf", city="Berlin"),
        destination=Place(name="Frankfurt Hbf", city="Frankfurt"),
        departure=LocalTime(local=datetime(2026, 3, 4)),
        provenance=Provenance(extractor="llm", source_file="a"),
        extraction_confidence=0.85,
    )
    (record,) = pipeline._merge([train], Itinerary())
    assert "leg.no_departure_time" in codes(record)
    assert store.decide(record)[0] == "pending"
