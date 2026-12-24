"""A faithful quote does not make the value beside it right."""

import pytest

from wayfare import store
from wayfare.extractors import llm, structured
from wayfare.extractors.kitinerary import _parse_time
from wayfare.schema import Itinerary
from wayfare.validate import run_all

PAGE = (
    "Flight BA117 London Heathrow LHR to New York JFK 4 Mar 2026 "
    "depart 09:35 arrive 12:35 Booking reference ABC123"
)


def read(page=PAGE, departs="2026-03-04T09:35", evidence=None, **values):
    entry = {
        "kind": "flight", "carrier": "BA", "number": "117",
        "origin_iata": "LHR", "destination_iata": "JFK",
        "departure_local": departs, "arrival_local": "2026-03-04T12:35",
        "confirmation": "ABC123",
        **values,
        "evidence": {
            "carrier": "BA117", "number": "BA117",
            "origin_iata": "London Heathrow LHR", "destination_iata": "New York JFK",
            "departure_local": "4 Mar 2026 depart 09:35", "arrival_local": "arrive 12:35",
            "confirmation": "Booking reference ABC123",
            **(evidence or {}),
        },
    }
    return llm._build_record(entry, page, "a", None, "m")


def warned(record):
    return [i.message for i in record.issues if i.code == "llm.value_differs_from_quote"]


def test_agreeing_values_raise_nothing():
    assert warned(read()) == []


@pytest.mark.parametrize(
    "change",
    [
        {"departs": "2026-03-04T10:35"},
        {"number": "118"},
        {"number": "17"},
        {"confirmation": "ABC128"},
        {"destination_iata": "BOS"},
    ],
)
def test_a_value_its_quote_contradicts_is_kept_and_held(change):
    record = read(**change)
    assert warned(record)
    if "number" in change:
        assert record.number == change["number"]
    if "departs" in change:
        assert record.departure.local.hour == 10
    assert store.decide(run_all(Itinerary(records=[record])).records[0])[0] == "pending"


@pytest.mark.parametrize(
    "printed, hour",
    [
        ("0935", 9), ("9h35", 9), ("9.35", 9), ("09:35:00", 9), ("9:35 am", 9),
        ("9:35 pm", 21), ("9:35PM", 21), ("9:35 p.m.", 21), ("935P", 21),
        ("5:10 - 9:35pm", 21),
    ],
)
def test_the_ways_a_time_is_printed(printed, hour):
    assert (hour, 35) in llm._clock_times(printed)
    assert (hour + 1, 35) not in llm._clock_times(printed)


def test_twelve_o_clock():
    assert llm._clock_times("12:05 am") == {(0, 5)}
    assert llm._clock_times("12:05 pm") == {(12, 5)}
    assert (18, 0) in llm._clock_times("6 pm")


@pytest.mark.parametrize(
    "number, quote, differs",
    [
        ("117", "B6117", False), ("117", "BA 0117", False), ("0117", "BA117", False),
        ("4246", "S4246", False), ("117", "1175", True), ("17", "BA117", True),
        ("EC 283", "EC 283", False),
    ],
)
def test_service_numbers(number, quote, differs):
    assert llm._differs_from_quote("number", number, quote) is differs


def test_an_airport_may_be_quoted_by_name():
    for quote in ("LONDON", "Heathrow Terminal 5", "(LHR)"):
        assert not llm._differs_from_quote("origin_iata", "LHR", quote)
    assert llm._differs_from_quote("origin_iata", "LHR", "Frankfurt")
    assert not llm._differs_from_quote("origin_iata", "YUL", "MONTREAL")


# --- times stated in UTC -------------------------------------------------


def markup(departs, arrives):
    return (
        '<script type="application/ld+json">{"@type":"FlightReservation","reservationFor":'
        '{"@type":"Flight","flightNumber":"100","airline":{"iataCode":"LH"},'
        '"departureAirport":{"iataCode":"FRA"},"arrivalAirport":{"iataCode":"BRU"},'
        f'"departureTime":"{departs}","arrivalTime":"{arrives}"}}}}</script>'
    )


def checked(*stamps):
    records = structured.extract(markup(*stamps), "a")
    return run_all(Itinerary(records=records)).records[0]


def test_a_utc_stamp_becomes_the_time_at_the_airport():
    record = checked("2026-07-04T08:35:00Z", "2026-07-04T09:35:00+00:00")
    assert record.departure.local.hour == 10
    assert record.departure.timezone == "Europe/Berlin"
    assert record.arrival.local.hour == 11
    assert "time.converted_from_utc" in [i.code for i in record.issues]
    assert store.decide(record)[0] == "pending"


def test_an_ordinary_offset_is_still_the_local_time():
    record = checked("2026-07-04T10:35:00+02:00", "2026-07-04T11:35:00+02:00")
    assert record.departure.local.hour == 10
    assert "time.converted_from_utc" not in [i.code for i in record.issues]


def test_kitinerary_utc_stamps_are_marked():
    assert _parse_time("2026-07-04T08:35:00Z").timezone == "UTC"
    assert _parse_time("2026-07-04T08:35:00+00:00").timezone == "UTC"
    assert _parse_time("2026-07-04T08:35:00+02:00").timezone is None
    named = {"@value": "2026-01-04T08:35:00+00:00", "timezone": "Europe/London"}
    assert _parse_time(named).timezone == "Europe/London"
