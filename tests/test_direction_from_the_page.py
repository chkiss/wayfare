"""A leg read the wrong way round is turned back by what the page prints.

Measured on a Delta receipt for a return trip: the itinerary block lays the
airports out in columns, and a model read the outbound LGA to GSO flight as GSO
to LGA. Both directions are real routes and the times were right, so the leg
passed every quote, distance and timezone check. The page's baggage table
prints each date beside its route, which settles it without a model.
"""

from datetime import datetime

from wayfare.manifest import dated_routes
from wayfare.pipeline import _correct_direction_against_page
from wayfare.schema import FlightRecord, LocalTime, Place, Provenance

RECEIPT = """\
Thu, 17DEC \tDEPART \tARRIVE
DELTA 5118*
\tNYC-LAGUARDIA
08:55PM \tGREENSBORO
10:55PM
Sun, 27DEC \tDEPART \tARRIVE
DELTA 5107*
\tGREENSBORO
05:04PM \tNYC-LAGUARDIA
06:44PM
Checked Bag Allowance
Thu 17 Dec 2026\tLGA-GSO
CARRY ON \tFIRST \tSECOND
Sun 27 Dec 2026\tGSO-LGA
"""


def flight(origin, destination, when, number="5118", extractor="llm"):
    return FlightRecord(
        carrier="DL",
        number=number,
        origin=Place(iata=origin),
        destination=Place(iata=destination),
        departure=LocalTime(local=when),
        arrival=LocalTime(local=when.replace(hour=when.hour + 2)),
        provenance=Provenance(extractor=extractor, model="a:free"),
    )


def route(record):
    return f"{record.origin.iata}-{record.destination.iata}"


def test_dates_beside_routes_are_read():
    assert ((2026, 12, 17), "LGA-GSO") in dated_routes(RECEIPT)
    assert ((2026, 12, 27), "GSO-LGA") in dated_routes(RECEIPT)


def test_the_reversed_outbound_is_turned_round():
    outbound = flight("GSO", "LGA", datetime(2026, 12, 17, 20, 55))
    back = flight("GSO", "LGA", datetime(2026, 12, 27, 17, 4), number="5107")
    _correct_direction_against_page([outbound, back], RECEIPT)
    assert route(outbound) == "LGA-GSO"
    assert route(back) == "GSO-LGA"


def test_the_turn_is_reported():
    outbound = flight("GSO", "LGA", datetime(2026, 12, 17, 20, 55))
    _correct_direction_against_page([outbound], RECEIPT)
    (issue,) = [i for i in outbound.issues if i.code == "leg.direction_corrected_from_page"]
    assert "LGA-GSO" in issue.message


def test_a_leg_read_the_right_way_is_left_alone():
    outbound = flight("LGA", "GSO", datetime(2026, 12, 17, 20, 55))
    _correct_direction_against_page([outbound], RECEIPT)
    assert route(outbound) == "LGA-GSO"
    assert not outbound.issues


def test_zones_move_with_their_airports():
    outbound = flight("GSO", "LGA", datetime(2026, 12, 17, 20, 55))
    outbound.departure.timezone = "Zone/Of-GSO"
    outbound.arrival.timezone = "Zone/Of-LGA"
    _correct_direction_against_page([outbound], RECEIPT)
    assert outbound.departure.timezone == "Zone/Of-LGA"
    assert outbound.arrival.timezone == "Zone/Of-GSO"


def test_a_barcode_is_not_second_guessed():
    outbound = flight("GSO", "LGA", datetime(2026, 12, 17, 20, 55), extractor="barcode")
    _correct_direction_against_page([outbound], RECEIPT)
    assert route(outbound) == "GSO-LGA"


def test_an_undated_route_printed_one_way_only_turns_the_leg():
    text = "Your flight JFK - PDL\nDeparts 27 Sep"
    record = flight("PDL", "JFK", datetime(2026, 9, 27, 20, 55))
    _correct_direction_against_page([record], text)
    assert route(record) == "JFK-PDL"


def test_an_undated_route_already_claimed_leaves_a_return_alone():
    """Both legs of a return trip on a page that only coded one of them."""
    text = "Your flight JFK - PDL"
    out = flight("JFK", "PDL", datetime(2026, 9, 27, 20, 55))
    back = flight("PDL", "JFK", datetime(2026, 10, 4, 10, 0), number="5107")
    _correct_direction_against_page([out, back], text)
    assert route(out) == "JFK-PDL"
    assert route(back) == "PDL-JFK"


def test_a_day_that_prints_both_directions_settles_nothing():
    text = "17 Dec 2026 LGA-GSO\n17 Dec 2026 GSO-LGA"
    record = flight("GSO", "LGA", datetime(2026, 12, 17, 8, 0))
    _correct_direction_against_page([record], text)
    assert route(record) == "GSO-LGA"


def test_another_year_on_the_page_is_not_this_leg():
    text = "17 Dec 2025 LGA-GSO"
    record = flight("GSO", "LGA", datetime(2026, 12, 17, 8, 0))
    _correct_direction_against_page([record], text)
    assert route(record) == "GSO-LGA"
