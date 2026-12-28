"""Unit tests for Volotea direct vs. connecting flight parsing (offline)."""

import unittest
from typing import Any, Dict

from fares_scraper.airlines.volotea import VoloteaScraper
from fares_scraper.airlines.volotea.models import (
    VoloteaScheduleFlight,
    parse_schedule_payload,
)
from fares_scraper.base.types import OneWayFare

CONNECTION_SEGMENTS = [
    {"Origin": "VCE", "Destination": "FCO", "SegmentNumber": 1},
    {"Origin": "FCO", "Destination": "NTE", "SegmentNumber": 2},
]


def _make_flight_row(
    connection_information: Any,
    flight_number: str = "2212",
    price: float = 55.99,
    price_with_fee: float = 57.56,
) -> Dict[str, Any]:
    return {
        "Departure": "202701011350",
        "Arrival": "202701011550",
        "FlightNumber": flight_number,
        "CarrierCode": "V7",
        "ConnectionInformation": connection_information,
        "Prices": [
            {
                "Price": price,
                "PriceWithFee": price_with_fee,
                "FareType": "R",
                "FareBasis": "EINET",
                "Currency": "EUR",
            }
        ],
    }


class TestVoloteaConnections(unittest.TestCase):
    def setUp(self) -> None:
        self.scraper = VoloteaScraper()

    def _assert_direct_fare(self, fare: OneWayFare) -> None:
        self.assertIsInstance(fare, OneWayFare)
        self.assertEqual(fare.origin, "VCE")
        self.assertEqual(fare.destination, "NTE")
        self.assertEqual(fare.fare, 57.56)
        self.assertEqual(fare.currency, "EUR")
        self.assertEqual(fare.operating_carrier, "V7")

    def test_direct_flight_with_none_connection_information(self) -> None:
        flight = VoloteaScheduleFlight.model_validate(_make_flight_row(None))
        self.assertFalse(flight.is_connection_itinerary())

        fare = self.scraper._flight_to_one_way(flight, "VCE", "NTE")
        self.assertIsNotNone(fare)
        assert fare is not None
        self._assert_direct_fare(fare)

    def test_direct_flight_with_empty_list_connection_information(self) -> None:
        flight = VoloteaScheduleFlight.model_validate(_make_flight_row([]))
        self.assertFalse(flight.is_connection_itinerary())

        fare = self.scraper._flight_to_one_way(flight, "VCE", "NTE")
        self.assertIsNotNone(fare)
        assert fare is not None
        self._assert_direct_fare(fare)

    def test_connection_flight_with_segments_is_dropped(self) -> None:
        flight = VoloteaScheduleFlight.model_validate(
            _make_flight_row(CONNECTION_SEGMENTS)
        )
        self.assertTrue(flight.is_connection_itinerary())

        fare = self.scraper._flight_to_one_way(flight, "VCE", "NTE")
        self.assertIsNone(fare)

    def test_connection_flight_with_non_empty_dict_is_dropped(self) -> None:
        flight = VoloteaScheduleFlight.model_validate(
            _make_flight_row({"Origin": "VCE", "Destination": "FCO"})
        )
        self.assertTrue(flight.is_connection_itinerary())

        fare = self.scraper._flight_to_one_way(flight, "VCE", "NTE")
        self.assertIsNone(fare)

    def test_parse_schedule_payload_keeps_direct_and_drops_connection(self) -> None:
        direct_row = _make_flight_row([], flight_number="2212")
        connection_row = _make_flight_row(
            CONNECTION_SEGMENTS,
            flight_number="2299",
            price=89.00,
            price_with_fee=92.50,
        )
        parsed = parse_schedule_payload({"VCE-NTE": [direct_row, connection_row]})

        self.assertIn("VCE-NTE", parsed)
        self.assertEqual(len(parsed["VCE-NTE"]), 2)

        fares = [
            ow
            for flight in parsed["VCE-NTE"]
            if (ow := self.scraper._flight_to_one_way(flight, "VCE", "NTE")) is not None
        ]
        self.assertEqual(len(fares), 1)
        self._assert_direct_fare(fares[0])
        self.assertEqual(fares[0].operating_flight_number, 2212)


if __name__ == "__main__":
    unittest.main()
