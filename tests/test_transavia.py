import json
import os
import unittest
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import unquote, urlsplit

from fares_scraper.airlines import TransaviaScraper
from fares_scraper.airlines.transavia import (
    ALLOWED_CARRIERS,
    build_pinned_proxy_url,
    parse_route_information,
)
from fares_scraper.base.config import ScraperSettings
from fares_scraper.base.exceptions import ProxyError

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures" / "transavia"
DUMMY_PROXY = "http://user:pass@proxy.example.test:8080"


def _load_fixture(name: str) -> Dict[str, Any]:
    with (FIXTURES_DIR / name).open("r", encoding="utf-8") as fh:
        return json.load(fh)


class FakeCookies:
    def __init__(self) -> None:
        self._store: Dict[Tuple[str, str, str], str] = {}
        self.set_history: List[Tuple[str, str, str, str]] = []
        self.delete_history: List[Tuple[str, str, str]] = []

    def set(
        self, name: str, value: str, domain: str = "", path: str = "/"
    ) -> None:
        self._store[(name, domain, path)] = value
        self.set_history.append((name, value, domain, path))

    def delete(self, name: str, domain: str = "", path: str = "/") -> None:
        self.delete_history.append((name, domain, path))
        if domain:
            key = (name, domain, path)
            if key in self._store:
                del self._store[key]
        else:
            to_del = [k for k in self._store if k[0] == name]
            for k in to_del:
                del self._store[k]

    def get(
        self, name: str, domain: str = "www.transavia.com", path: str = "/"
    ) -> Optional[str]:
        return self._store.get((name, domain, path))

    def matching_keys(self, name: str) -> List[Tuple[str, str, str]]:
        return [k for k in self._store if k[0] == name]


class FakeResponse:
    def __init__(
        self,
        status_code: int = 200,
        json_data: Any = None,
        text: Optional[str] = None,
        headers: Optional[Dict[str, str]] = None,
        url: str = "",
    ) -> None:
        self.status_code = status_code
        self._json_data = json_data
        self.headers = headers or {}
        self.url = url
        if text is not None:
            self.text = text
            self.content = text.encode("utf-8")
        elif json_data is not None:
            self.text = json.dumps(json_data)
            self.content = self.text.encode("utf-8")
        else:
            self.text = ""
            self.content = b""

    def json(self) -> Any:
        if self._json_data is not None:
            return self._json_data
        return json.loads(self.text)

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class FakeAsyncSession:
    def __init__(
        self,
        handler: Callable[["FakeAsyncSession", Dict[str, Any]], FakeResponse],
    ) -> None:
        self._handler = handler
        self.cookies = FakeCookies()
        self.calls: List[Dict[str, Any]] = []
        self.closed = False

    async def request(self, **kwargs: Any) -> FakeResponse:
        self.calls.append(kwargs)
        return self._handler(self, kwargs)

    async def close(self) -> None:
        self.closed = True


class TestTransaviaScraper(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        env_keys = (
            "SCRAPER_PROXY_COUNTRIES",
            "SCRAPER_BACKOFF_BASE_S",
            "SCRAPER_BACKOFF_MAX_S",
        )
        saved = {k: os.environ.pop(k) for k in env_keys if k in os.environ}

        def _restore() -> None:
            for k in env_keys:
                os.environ.pop(k, None)
            os.environ.update(saved)

        self.addCleanup(_restore)

    def _make_scraper(
        self,
        proxies: Optional[List[str]] = None,
        pool_size: int = 4,
        proxy_countries: Optional[List[str]] = None,
        max_exit_attempts: int = 5,
        backoff_base_s: float = 0.0,
    ) -> TransaviaScraper:
        cfg_kwargs: Dict[str, Any] = {
            "_env_file": None,
            "proxies": [DUMMY_PROXY] if proxies is None else proxies,
            "pool_size": pool_size,
            "timeout": 10,
            "backoff_base_s": backoff_base_s,
        }
        if proxy_countries is not None:
            cfg_kwargs["proxy_countries"] = proxy_countries
        cfg = ScraperSettings(**cfg_kwargs)
        return TransaviaScraper(
            config=cfg,
            currency="EUR",
            max_exit_attempts=max_exit_attempts,
        )

    def test_parse_hv_flights_from_fixtures(self) -> None:
        scraper = self._make_scraper()

        lpa_payload = _load_fixture("hv_fa_AMS_LPA_20270120.json")
        lpa_fares = scraper.parse_flight_availability(lpa_payload, "AMS", "LPA")
        self.assertEqual(len(lpa_fares), 1)
        f = lpa_fares[0]
        self.assertEqual(f.dep_time, datetime(2027, 1, 20, 13, 35, 0))
        self.assertEqual(f.arr_time, datetime(2027, 1, 20, 17, 15, 0))
        self.assertIsNone(f.dep_time.tzinfo)
        self.assertIsNone(f.arr_time.tzinfo)
        self.assertEqual(f.origin, "AMS")
        self.assertEqual(f.destination, "LPA")
        self.assertEqual(f.operating_carrier, "HV")
        self.assertEqual(f.marketing_carrier, "HV")
        self.assertEqual(f.operating_flight_number, 5663)
        self.assertEqual(f.marketing_flight_number, 5663)
        self.assertEqual(f.fare, 86.0)
        self.assertEqual(f.currency, "EUR")
        self.assertEqual(f.left, 10)

        bcn_payload = _load_fixture("hv_fa_AMS_BCN_20261230.json")
        bcn_fares = scraper.parse_flight_availability(bcn_payload, "AMS", "BCN")
        self.assertEqual(len(bcn_fares), 1)
        f2 = bcn_fares[0]
        self.assertEqual(f2.dep_time, datetime(2026, 12, 30, 6, 25, 0))
        self.assertEqual(f2.arr_time, datetime(2026, 12, 30, 8, 40, 0))
        self.assertIsNone(f2.dep_time.tzinfo)
        self.assertIsNone(f2.arr_time.tzinfo)
        self.assertEqual(f2.operating_carrier, "HV")
        self.assertEqual(f2.marketing_carrier, "HV")
        self.assertEqual(f2.operating_flight_number, 5131)
        self.assertEqual(f2.marketing_flight_number, 5131)
        self.assertEqual(f2.fare, 206.0)
        self.assertEqual(f2.currency, "EUR")
        self.assertEqual(f2.left, 3)

    def test_parse_to_flights_from_fixtures(self) -> None:
        scraper = self._make_scraper()

        rak_payload = _load_fixture("hv_fa_ORY_RAK_20270115.json")
        rak_fares = scraper.parse_flight_availability(rak_payload, "ORY", "RAK")
        self.assertEqual(len(rak_fares), 4)
        expected_rak = [
            (
                3014,
                datetime(2027, 1, 15, 7, 25, 0),
                datetime(2027, 1, 15, 9, 50, 0),
                91.0,
                7,
            ),
            (
                3010,
                datetime(2027, 1, 15, 10, 0, 0),
                datetime(2027, 1, 15, 12, 25, 0),
                102.0,
                4,
            ),
            (
                3018,
                datetime(2027, 1, 15, 14, 0, 0),
                datetime(2027, 1, 15, 16, 25, 0),
                82.0,
                11,
            ),
            (
                3012,
                datetime(2027, 1, 15, 14, 20, 0),
                datetime(2027, 1, 15, 16, 45, 0),
                82.0,
                6,
            ),
        ]
        for fare, (num, dep, arr, price, seats) in zip(rak_fares, expected_rak):
            self.assertEqual(fare.origin, "ORY")
            self.assertEqual(fare.destination, "RAK")
            self.assertEqual(fare.operating_carrier, "TO")
            self.assertEqual(fare.marketing_carrier, "TO")
            self.assertEqual(fare.operating_flight_number, num)
            self.assertEqual(fare.marketing_flight_number, num)
            self.assertEqual(fare.dep_time, dep)
            self.assertEqual(fare.arr_time, arr)
            self.assertIsNone(fare.dep_time.tzinfo)
            self.assertIsNone(fare.arr_time.tzinfo)
            self.assertEqual(fare.fare, price)
            self.assertEqual(fare.currency, "EUR")
            self.assertEqual(fare.left, seats)

        bcn_payload = _load_fixture("hv_fa_ORY_BCN_20270115.json")
        bcn_fares = scraper.parse_flight_availability(bcn_payload, "ORY", "BCN")
        self.assertEqual(len(bcn_fares), 2)
        self.assertEqual([f.operating_flight_number for f in bcn_fares], [4754, 4758])
        self.assertEqual([f.operating_carrier for f in bcn_fares], ["TO", "TO"])
        self.assertEqual([f.marketing_carrier for f in bcn_fares], ["TO", "TO"])
        self.assertEqual(bcn_fares[0].dep_time, datetime(2027, 1, 15, 11, 55, 0))
        self.assertEqual(bcn_fares[0].arr_time, datetime(2027, 1, 15, 13, 35, 0))
        self.assertEqual(bcn_fares[0].fare, 89.0)
        self.assertEqual(bcn_fares[0].left, 9)
        self.assertEqual(bcn_fares[1].dep_time, datetime(2027, 1, 15, 18, 25, 0))
        self.assertEqual(bcn_fares[1].arr_time, datetime(2027, 1, 15, 20, 5, 0))
        self.assertEqual(bcn_fares[1].fare, 100.0)
        self.assertEqual(bcn_fares[1].left, 9)

    def test_reject_non_hv_to_carriers(self) -> None:
        scraper = self._make_scraper()
        self.assertEqual(ALLOWED_CARRIERS, frozenset({"HV", "TO"}))
        base_item = {
            "departureDateTime": "2027-01-20T13:35:00+01:00",
            "arrivalDateTime": "2027-01-20T17:15:00+00:00",
            "formattedPrice": "€86",
            "price": 86,
            "availabilityCount": 5,
        }
        payload = {
            "data": [
                {**base_item, "flightNumber": "KL1234"},
                {**base_item, "flightNumber": "AF999"},
                {**base_item, "flightNumber": ""},
                {**base_item, "flightNumber": "1234"},
                {**base_item, "flightNumber": None},
                {**base_item, "flightNumber": "HV 5663"},
                {**base_item, "flightNumber": "to3014"},
            ]
        }
        fares = scraper.parse_flight_availability(payload, "AMS", "LPA")
        self.assertEqual(len(fares), 2)
        self.assertEqual(fares[0].operating_carrier, "HV")
        self.assertEqual(fares[0].operating_flight_number, 5663)
        self.assertEqual(fares[1].operating_carrier, "TO")
        self.assertEqual(fares[1].operating_flight_number, 3014)
        self.assertEqual(scraper.stats["carrier_rejections"], 5)

    def test_reject_missing_or_invalid_arrival_time(self) -> None:
        scraper = self._make_scraper()
        base_item = {
            "flightNumber": "HV5131",
            "departureDateTime": "2026-12-30T06:25:00+01:00",
            "formattedPrice": "€206",
            "price": 206,
            "availabilityCount": 3,
        }
        payload = {
            "data": [
                {**base_item},  # missing arrivalDateTime
                {**base_item, "arrivalDateTime": None},
                {**base_item, "arrivalDateTime": ""},
                {**base_item, "arrivalDateTime": "not-a-date"},
            ]
        }
        fares = scraper.parse_flight_availability(payload, "AMS", "BCN")
        self.assertEqual(fares, [])
        self.assertEqual(scraper.stats["missing_arrival_rejections"], 4)

    def test_keep_westbound_local_arrival_lte_departure(self) -> None:
        scraper = self._make_scraper()
        payload = {
            "data": [
                {
                    "flightNumber": "HV5663",
                    "departureDateTime": "2027-01-20T10:00:00+01:00",
                    "arrivalDateTime": "2027-01-20T09:50:00+00:00",
                    "formattedPrice": "€86",
                    "price": 86,
                    "availabilityCount": 4,
                },
                {
                    "flightNumber": "TO3014",
                    "departureDateTime": "2027-01-20T10:00:00+01:00",
                    "arrivalDateTime": "2027-01-20T10:00:00+00:00",
                    "formattedPrice": "$110",
                    "price": 110,
                },
                {
                    "flightNumber": "HV5131",
                    "departureDateTime": "2027-01-20T11:00:00+01:00",
                    "arrivalDateTime": "2027-01-20T12:00:00+00:00",
                    "formattedPrice": "£70",
                    "price": 70,
                },
                {
                    "flightNumber": "HV5132",
                    "departureDateTime": "2027-01-20T11:00:00+01:00",
                    "arrivalDateTime": "2027-01-20T12:00:00+00:00",
                    "formattedPrice": "€0",
                    "price": 0,
                },
            ]
        }
        fares = scraper.parse_flight_availability(payload, "AMS", "LPA")
        self.assertEqual(len(fares), 3)
        self.assertEqual(fares[0].dep_time, datetime(2027, 1, 20, 10, 0, 0))
        self.assertEqual(fares[0].arr_time, datetime(2027, 1, 20, 9, 50, 0))
        self.assertLess(fares[0].arr_time, fares[0].dep_time)
        self.assertEqual(fares[1].dep_time, fares[1].arr_time)
        self.assertEqual(fares[1].currency, "USD")
        self.assertEqual(fares[1].left, -1)
        self.assertEqual(fares[2].currency, "GBP")

    def test_parse_route_information_direct_only(self) -> None:
        route_info = _load_fixture("hv_routeInformation_sample.json")
        airports, routes = parse_route_information(route_info)

        self.assertEqual(len(airports), 9)
        airport_by_code = {a.iata_code: a for a in airports}
        self.assertEqual(airport_by_code["AMS"].name, "Amsterdam Airport Schiphol")
        self.assertEqual(airport_by_code["ORY"].name, "Paris-Orly Airport")

        # Direct routes only (flag 1), SmartConnect (flag 4) excluded
        self.assertEqual(routes["AMS"], ("AGP", "BCN", "LPA", "RAK"))
        self.assertNotIn("MRS", routes["AMS"])
        self.assertEqual(routes["ORY"], ("AGP", "BCN", "LPA", "MRS", "RAK"))
        self.assertNotIn("EIN", routes["ORY"])
        self.assertEqual(routes["EIN"], ("AGP", "BCN", "LPA", "RAK"))
        self.assertNotIn("MRS", routes["EIN"])
        self.assertNotIn("ORY", routes["EIN"])
        self.assertEqual(routes["AAE"], ("MRS",))
        self.assertNotIn("BCN", routes["AAE"])
        self.assertNotIn("RAK", routes["AAE"])

        # Bitmask check: flag 5 (1 | 4) should be included, flag 4 excluded
        _, bitmask_routes = parse_route_information(
            {"airports": [], "routes": {"AMS": {"BCN": 5, "MRS": 4, "LPA": 0}}}
        )
        self.assertEqual(bitmask_routes["AMS"], ("BCN",))

    async def test_update_active_airports_from_next_data(self) -> None:
        route_info = _load_fixture("hv_routeInformation_sample.json")
        next_data = {
            "props": {"pageProps": {"pageProps": {"routeInformation": route_info}}}
        }
        html = (
            '<html><body><script id="__NEXT_DATA__" type="application/json">'
            + json.dumps(next_data)
            + "</script></body></html>"
        )

        scraper = self._make_scraper()
        scraper._create_async_session = lambda: FakeAsyncSession(
            lambda _s, _kw: FakeResponse(status_code=200, text=html)
        )

        await scraper.update_active_airports()
        self.assertEqual(scraper.stats["home_calls"], 1)
        self.assertEqual(len(scraper.active_airports), 9)
        self.assertEqual(
            await scraper.get_destination_codes("ams"), ("AGP", "BCN", "LPA", "RAK")
        )
        await scraper.close()

    def test_build_pinned_proxy_url(self) -> None:
        self.assertEqual(
            build_pinned_proxy_url(
                "http://myuser:mypass@gate.proxy.test:7777", "fr", "sess01"
            ),
            "http://myuser-country-fr-session-sess01:mypass@gate.proxy.test:7777",
        )
        self.assertEqual(
            build_pinned_proxy_url(
                "socks5://myuser-country-de-session-old99:sec%40ret@gate.proxy.test:9000/p?x=1",
                "IT",
                "new42",
            ),
            "socks5://myuser-country-it-session-new42:sec%40ret@gate.proxy.test:9000/p?x=1",
        )
        self.assertEqual(
            build_pinned_proxy_url(
                "http://myuser-session-old-country-nl:pw@gate.proxy.test:8080",
                None,
                "abc123",
            ),
            "http://myuser-session-abc123:pw@gate.proxy.test:8080",
        )
        self.assertEqual(
            build_pinned_proxy_url(
                "http://myuser-country-nl:pw@gate.proxy.test:8080",
                "",
                "abc123",
            ),
            "http://myuser-session-abc123:pw@gate.proxy.test:8080",
        )
        self.assertEqual(
            build_pinned_proxy_url(
                "http://myuser@gate.proxy.test", "es", "s9"
            ),
            "http://myuser-country-es-session-s9@gate.proxy.test",
        )

    def test_proxy_only_enforcement(self) -> None:
        with self.assertRaises(ProxyError):
            self._make_scraper(proxies=[])
        with self.assertRaises(ProxyError):
            self._make_scraper(proxies=["", "   "])

    async def test_calendar_pruning_and_dr_param(self) -> None:
        calendar_fixture = _load_fixture("hv_calendar_AMS_BCN_202701.json")
        expected_dates = sorted(
            item["date"]
            for item in calendar_fixture["data"]
            if item.get("price") is not None
        )
        # Verify fixture actually has empty days in Jan 2027
        self.assertEqual(len(expected_dates), 27)
        for skipped in ("2027-01-19", "2027-01-23", "2027-01-26", "2027-01-30"):
            self.assertNotIn(skipped, expected_dates)

        calendar_params_seen: List[Dict[str, Any]] = []
        fa_dates_queried: List[str] = []

        def handler(_session: FakeAsyncSession, kw: Dict[str, Any]) -> FakeResponse:
            url = kw["url"]
            if "/start/api/calendar-fares" in url:
                calendar_params_seen.append(dict(kw.get("params") or {}))
                return FakeResponse(status_code=200, json_data=calendar_fixture)
            if "/book/en-eu/search-a-flight" in url:
                return FakeResponse(status_code=307, text="redirect")
            if "/start/api/flight-availability" in url:
                d_str = kw["params"]["date"]
                fa_dates_queried.append(d_str)
                return FakeResponse(
                    status_code=200,
                    json_data={
                        "data": [
                            {
                                "flightNumber": "HV5131",
                                "departureDateTime": f"{d_str}T06:25:00+01:00",
                                "arrivalDateTime": f"{d_str}T08:40:00+01:00",
                                "formattedPrice": "€95",
                                "price": 95,
                                "availabilityCount": 5,
                            }
                        ]
                    },
                )
            raise AssertionError(f"Unexpected URL: {url}")

        scraper = self._make_scraper(pool_size=2)
        scraper._routes = {"AMS": ("BCN",)}
        scraper._create_async_session = lambda: FakeAsyncSession(handler)

        fares = await scraper.search_one_way_fares(
            origin="AMS",
            from_date=date(2027, 1, 1),
            to_date=date(2027, 1, 31),
            destinations=["BCN"],
        )

        self.assertEqual(len(calendar_params_seen), 1)
        self.assertEqual(
            calendar_params_seen[0],
            {
                "dr": "2027-01",
                "ac": "1",
                "cc": "0",
                "ic": "0",
                "ds": "AMS",
                "as": "BCN",
                "lf": "Monetary",
            },
        )
        self.assertEqual(sorted(fa_dates_queried), expected_dates)
        self.assertEqual(len(fares), 27)
        self.assertEqual(scraper.stats["calendar_calls"], 1)
        self.assertEqual(scraper.stats["flight_availability_calls"], 27)
        self.assertEqual(scraper.failed_routes, set())
        await scraper.close()

    async def test_session_reuse_and_route_switching_via_cookie(self) -> None:
        bcn_fixture = _load_fixture("hv_fa_AMS_BCN_20261230.json")
        rak_fixture = _load_fixture("hv_fa_ORY_RAK_20270115.json")
        created_sessions: List[FakeAsyncSession] = []

        def handler(session: FakeAsyncSession, kw: Dict[str, Any]) -> FakeResponse:
            url = kw["url"]
            if "/book/en-eu/search-a-flight" in url:
                self.assertIs(kw["allow_redirects"], False)
                self.assertEqual(kw["headers"], {"Accept": "text/html"})
                session.cookies.set(
                    "TransaviaFlightSearch",
                    "initial-cookie",
                    domain="www.transavia.com",
                    path="/",
                )
                return FakeResponse(status_code=307, text="redirect")
            if "/start/api/flight-availability" in url:
                cookie_val = session.cookies.get(
                    "TransaviaFlightSearch",
                    domain="www.transavia.com",
                    path="/",
                )
                if cookie_val == "initial-cookie":
                    return FakeResponse(status_code=200, json_data=bcn_fixture)
                return FakeResponse(status_code=200, json_data=rak_fixture)
            raise AssertionError(f"Unexpected URL: {url}")

        def factory() -> FakeAsyncSession:
            s = FakeAsyncSession(handler)
            created_sessions.append(s)
            return s

        scraper = self._make_scraper(pool_size=1)
        scraper._create_async_session = factory

        # 1st date on AMS-BCN -> triggers 1 light 307 deep-link warm-up
        fares1 = await scraper._fetch_flight_availability(
            "AMS", "BCN", date(2026, 12, 30)
        )
        self.assertEqual(len(fares1), 1)
        self.assertEqual(scraper.stats["sessions_opened"], 1)
        self.assertEqual(scraper.stats["deeplink_calls"], 1)

        # 2nd date on SAME route AMS-BCN -> reuses warmed session, 0 extra deep-links, 0 cookie rewrites
        fares2 = await scraper._fetch_flight_availability(
            "AMS", "BCN", date(2026, 12, 31)
        )
        self.assertEqual(len(fares2), 1)
        self.assertEqual(scraper.stats["sessions_opened"], 1)
        self.assertEqual(scraper.stats["deeplink_calls"], 1)
        self.assertEqual(len(created_sessions), 1)
        session = created_sessions[0]
        self.assertEqual(len(session.cookies.set_history), 1)

        # Verify exact deep-link URL query parameters
        deeplink_call = session.calls[0]
        self.assertEqual(
            deeplink_call["url"],
            "https://www.transavia.com/book/en-eu/search-a-flight"
            "?ds=AMS&as=BCN&od=30&om=12&oy=2026&ap=1&cp=0&ip=0&r=False",
        )

        # Switch to ORY-RAK -> rewrites TransaviaFlightSearch cookie directly, 0 extra deep-links
        fares3 = await scraper._fetch_flight_availability(
            "ORY", "RAK", date(2027, 1, 15)
        )
        self.assertEqual(len(fares3), 4)
        self.assertEqual(scraper.stats["sessions_opened"], 1)
        self.assertEqual(scraper.stats["deeplink_calls"], 1)
        self.assertEqual(scraper.stats["flight_availability_calls"], 3)

        # Previous cookie was cleared before setting the new one
        self.assertTrue(
            any(name == "TransaviaFlightSearch" for name, _, _ in session.cookies.delete_history)
        )
        last_set = session.cookies.set_history[-1]
        self.assertEqual(last_set[0], "TransaviaFlightSearch")
        self.assertEqual(last_set[2], "www.transavia.com")
        self.assertEqual(last_set[3], "/")
        decoded = json.loads(unquote(last_set[1]))
        self.assertEqual(
            decoded,
            {
                "flightType": "one-way",
                "passengers": {
                    "adults": 1,
                    "children": 0,
                    "infants": 0,
                    "isValid": True,
                },
                "route": {
                    "departure": "ORY",
                    "arrival": "RAK",
                    "isTransavia": True,
                    "validRoute": True,
                },
                "secondRoute": {
                    "validRoute": False,
                    "departure": None,
                    "arrival": None,
                },
                "flyingBlue": False,
                "dates": {"from": "2027-01-15", "to": None},
                "secondDates": None,
                "impartialDates": None,
            },
        )
        await scraper.close()
        self.assertTrue(session.closed)

    async def test_cloudflare_403_rotation_and_country_cycling(self) -> None:
        lpa_fixture = _load_fixture("hv_fa_AMS_LPA_20270120.json")
        created_sessions: List[FakeAsyncSession] = []
        proxy_usernames_seen: List[str] = []
        attempt_counter = {"n": 0}

        def handler(_session: FakeAsyncSession, kw: Dict[str, Any]) -> FakeResponse:
            proxy_url = kw["proxies"]["https"]
            parsed = urlsplit(proxy_url)
            url = kw["url"]
            if "/book/en-eu/search-a-flight" in url:
                proxy_usernames_seen.append(parsed.username or "")
                attempt_counter["n"] += 1
                if attempt_counter["n"] == 1:
                    return FakeResponse(status_code=403, text="Forbidden")
                if attempt_counter["n"] == 2:
                    return FakeResponse(
                        status_code=200,
                        text="challenge",
                        headers={"cf-mitigated": "challenge"},
                    )
                return FakeResponse(status_code=307, text="ok")
            if "/start/api/flight-availability" in url:
                return FakeResponse(status_code=200, json_data=lpa_fixture)
            raise AssertionError(f"Unexpected URL: {url}")

        def factory() -> FakeAsyncSession:
            s = FakeAsyncSession(handler)
            created_sessions.append(s)
            return s

        scraper = self._make_scraper(
            pool_size=1,
            proxy_countries=["fr", "it"],
            max_exit_attempts=5,
            backoff_base_s=0.0,
        )
        scraper._create_async_session = factory

        fares = await scraper._fetch_flight_availability(
            "AMS", "LPA", date(2027, 1, 20)
        )
        self.assertEqual(len(fares), 1)
        self.assertEqual(fares[0].operating_flight_number, 5663)

        self.assertEqual(len(created_sessions), 3)
        self.assertTrue(created_sessions[0].closed)
        self.assertTrue(created_sessions[1].closed)
        self.assertFalse(created_sessions[2].closed)

        self.assertEqual(scraper.stats["sessions_opened"], 3)
        self.assertEqual(scraper.stats["sessions_rotated"], 2)
        self.assertEqual(scraper.stats["status_403"], 2)
        self.assertGreater(scraper.stats["bytes_tx"], 0)
        self.assertGreater(scraper.stats["bytes_rx"], 0)

        # Countries cycle fr -> it -> fr with distinct session IDs
        self.assertIn("-country-fr-session-", proxy_usernames_seen[0])
        self.assertIn("-country-it-session-", proxy_usernames_seen[1])
        self.assertIn("-country-fr-session-", proxy_usernames_seen[2])
        self.assertEqual(len(set(proxy_usernames_seen)), 3)

        await scraper.close()
        self.assertTrue(created_sessions[2].closed)

    async def test_failed_routes_recorded_when_retries_exhausted(self) -> None:
        created_sessions: List[FakeAsyncSession] = []

        def factory() -> FakeAsyncSession:
            s = FakeAsyncSession(
                lambda _s, _kw: FakeResponse(status_code=403, text="blocked")
            )
            created_sessions.append(s)
            return s

        scraper = self._make_scraper(
            pool_size=1,
            proxy_countries=["fr", "it"],
            max_exit_attempts=3,
            backoff_base_s=0.0,
        )
        scraper._routes = {"AMS": ("BCN",)}
        scraper._create_async_session = factory

        fares = await scraper.search_one_way_fares(
            origin="AMS",
            from_date=date(2027, 1, 1),
            to_date=date(2027, 1, 5),
            destinations=["BCN"],
        )
        self.assertEqual(fares, [])
        self.assertEqual(scraper.failed_routes, {("AMS", "BCN")})
        self.assertEqual(scraper.stats["sessions_opened"], 3)
        self.assertEqual(scraper.stats["sessions_rotated"], 3)
        self.assertEqual(scraper.stats["status_403"], 3)
        self.assertTrue(all(s.closed for s in created_sessions))
        await scraper.close()

    async def test_search_round_trip_fares(self) -> None:
        def handler(session: FakeAsyncSession, kw: Dict[str, Any]) -> FakeResponse:
            url = kw["url"]
            if "/start/api/calendar-fares" in url:
                ds = kw["params"]["ds"]
                if ds == "AMS":
                    return FakeResponse(
                        status_code=200,
                        json_data={"data": [{"date": "2027-01-10", "price": 80}]},
                    )
                return FakeResponse(
                    status_code=200,
                    json_data={
                        "data": [
                            {"date": "2027-01-11", "price": 70},
                            {"date": "2027-01-14", "price": 90},
                            {"date": "2027-01-25", "price": 60},
                        ]
                    },
                )
            if "/book/en-eu/search-a-flight" in url:
                return FakeResponse(status_code=307, text="redirect")
            if "/start/api/flight-availability" in url:
                d_str = kw["params"]["date"]
                return FakeResponse(
                    status_code=200,
                    json_data={
                        "data": [
                            {
                                "flightNumber": "HV5131",
                                "departureDateTime": f"{d_str}T09:00:00+01:00",
                                "arrivalDateTime": f"{d_str}T11:15:00+01:00",
                                "formattedPrice": "€85",
                                "price": 85,
                                "availabilityCount": 6,
                            }
                        ]
                    },
                )
            raise AssertionError(f"Unexpected URL: {url}")

        scraper = self._make_scraper(pool_size=2)
        scraper._routes = {"AMS": ("BCN",), "BCN": ("AMS",)}
        scraper._create_async_session = lambda: FakeAsyncSession(handler)

        rts = await scraper.search_round_trip_fares(
            origin="AMS",
            min_days=2,
            max_days=7,
            from_date=date(2027, 1, 10),
            to_date=date(2027, 1, 25),
            destinations=["BCN"],
        )
        # Only 2027-01-10 -> 2027-01-14 (stay = 4 days) is in [2, 7]
        self.assertEqual(len(rts), 1)
        self.assertEqual(rts[0].outbound.dep_time, datetime(2027, 1, 10, 9, 0, 0))
        self.assertEqual(rts[0].inbound.dep_time, datetime(2027, 1, 14, 9, 0, 0))
        self.assertEqual(rts[0].total_fare, 170.0)
        self.assertEqual(rts[0].currency, "EUR")
        await scraper.close()

    def test_proxy_countries_settings_and_removed_kwargs(self) -> None:
        default_cfg = ScraperSettings(_env_file=None, proxies=[DUMMY_PROXY])
        self.assertIsNone(default_cfg.proxy_countries)
        default_scraper = TransaviaScraper(config=default_cfg)
        self.assertEqual(default_scraper._countries, ("fr", "it"))
        self.assertEqual(default_scraper._backoff_base, 0.5)
        self.assertEqual(default_scraper._backoff_cap, 5.0)

        custom_cfg = ScraperSettings(
            _env_file=None,
            proxies=[DUMMY_PROXY],
            proxy_countries=[" DE ", "ES", "nl", "123", ""],
            backoff_base_s=1.25,
            backoff_max_s=8.0,
        )
        custom_scraper = TransaviaScraper(config=custom_cfg)
        self.assertEqual(custom_scraper._countries, ("de", "es", "nl"))
        self.assertEqual(custom_scraper._backoff_base, 1.25)
        self.assertEqual(custom_scraper._backoff_cap, 8.0)

        disabled_cfg = ScraperSettings(
            _env_file=None, proxies=[DUMMY_PROXY], proxy_countries=[]
        )
        disabled_scraper = TransaviaScraper(config=disabled_cfg)
        self.assertEqual(disabled_scraper._countries, ())
        proxies, country, _ = disabled_scraper._next_pinned_proxy()
        self.assertIsNone(country)
        self.assertNotIn("-country-", proxies["https"])
        self.assertIn("-session-", proxies["https"])

        with self.assertRaises(TypeError):
            TransaviaScraper(config=default_cfg, countries=("fr",))
        with self.assertRaises(TypeError):
            TransaviaScraper(config=default_cfg, backoff_base=0.0)


if __name__ == "__main__":
    unittest.main()
