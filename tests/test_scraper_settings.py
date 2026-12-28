import asyncio
import os
import time
import unittest
from datetime import date
from typing import Any, Dict, Iterable, List, Optional, Tuple
from unittest.mock import AsyncMock, patch

import aiohttp

from fares_scraper.airlines.easyjet import EasyJetScraper
from fares_scraper.airlines.transavia import TransaviaScraper
from fares_scraper.airlines.volotea import VoloteaScraper
from fares_scraper.base.config import ScraperSettings
from fares_scraper.base.scrapers.base_scraper import (
    AiohttpScraper,
    BaseScraper,
    CurlCffiScraper,
)
from fares_scraper.base.types import OneWayFare, RoundTripFare

FAKE_PROXY = "http://user:pass@proxy.example:8080"

_SCRAPER_ENV_KEYS = (
    "SCRAPER_CHUNK_DAYS",
    "SCRAPER_BACKOFF_BASE_S",
    "SCRAPER_BACKOFF_MAX_S",
    "SCRAPER_RATE_LIMIT_RPS",
    "SCRAPER_PROXY_COUNTRIES",
)


def _clean_scraper_env(testcase: unittest.TestCase) -> None:
    saved = {k: os.environ.pop(k) for k in _SCRAPER_ENV_KEYS if k in os.environ}

    def _restore() -> None:
        for k in _SCRAPER_ENV_KEYS:
            os.environ.pop(k, None)
        os.environ.update(saved)

    testcase.addCleanup(_restore)


class _NoOpAirlineMixin:
    async def update_active_airports(self) -> None:
        pass

    async def get_destination_codes(self, origin: str) -> Tuple[str, ...]:
        return tuple()

    async def get_available_dates(
        self, origin: str, destination: str
    ) -> Tuple[str, ...]:
        return tuple()

    async def search_one_way_fares(
        self,
        origin: str,
        from_date: date,
        to_date: Optional[date] = None,
        destinations: Iterable[str] = [],
    ) -> List[OneWayFare]:
        return []

    async def search_round_trip_fares(
        self,
        origin: str,
        min_days: int,
        max_days: int,
        from_date: date,
        to_date: Optional[date] = None,
        destinations: Iterable[str] = [],
    ) -> List[RoundTripFare]:
        return []


class _DummyBaseScraper(_NoOpAirlineMixin, BaseScraper):
    async def request(
        self,
        method: str,
        url: str,
        params: Optional[Dict] = None,
        stateless: bool = False,
        **kwargs: Any,
    ) -> Any:
        return None

    async def get(self, url: str, stateless: bool = False, **kwargs: Any) -> Any:
        return None

    async def post(self, url: str, stateless: bool = False, **kwargs: Any) -> Any:
        return None


class _DummyAiohttpScraper(_NoOpAirlineMixin, AiohttpScraper):
    pass


class _DummyCurlCffiScraper(_NoOpAirlineMixin, CurlCffiScraper):
    pass


class _FakeAiohttpResponse:
    def __init__(self, status: int = 200) -> None:
        self.status = status

    def raise_for_status(self) -> None:
        pass

    async def text(self) -> str:
        return ""

    async def release(self) -> None:
        pass


class _FakeAiohttpSession:
    def __init__(self, fail_times: int) -> None:
        self.calls = 0
        self._fail_times = fail_times

    async def request(self, **kwargs: Any) -> _FakeAiohttpResponse:
        self.calls += 1
        if self.calls <= self._fail_times:
            raise aiohttp.ClientError("transient error")
        return _FakeAiohttpResponse(status=200)


class _FakeCurlResponse:
    def __init__(self, status_code: int = 200, json_data: Any = None) -> None:
        self.status_code = status_code
        self.url = "https://example.test/ping"
        self._json_data = json_data if json_data is not None else {}
        self.text = ""
        self.content = b""
        self.headers: Dict[str, str] = {}

    def json(self) -> Any:
        return self._json_data

    def raise_for_status(self) -> None:
        pass


class _FakeCurlSession:
    def __init__(self, fail_times: int) -> None:
        self.calls = 0
        self._fail_times = fail_times

    async def request(self, **kwargs: Any) -> _FakeCurlResponse:
        self.calls += 1
        if self.calls <= self._fail_times:
            raise RuntimeError("transient error")
        return _FakeCurlResponse(status_code=200)


class _FakeVoloteaResponse:
    status = 200

    def raise_for_status(self) -> None:
        pass

    async def json(self) -> Any:
        return {"ok": True}

    async def __aenter__(self) -> "_FakeVoloteaResponse":
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None


class _FakeVoloteaSession:
    def __init__(self) -> None:
        self.get_urls: List[str] = []

    def get(self, url: str, **kwargs: Any) -> _FakeVoloteaResponse:
        self.get_urls.append(url)
        return _FakeVoloteaResponse()


class _FakeTransaviaSession:
    def __init__(self) -> None:
        self.cookies: Dict[str, str] = {}
        self.urls: List[str] = []
        self.closed = False

    async def request(self, **kwargs: Any) -> _FakeCurlResponse:
        url = kwargs["url"]
        self.urls.append(url)
        if "/book/en-eu/search-a-flight" in url:
            return _FakeCurlResponse(status_code=307)
        return _FakeCurlResponse(status_code=200, json_data={"data": []})

    async def close(self) -> None:
        self.closed = True


class TestScraperSettingsDefaults(unittest.TestCase):
    def setUp(self) -> None:
        _clean_scraper_env(self)

    def test_defaults_and_default_retry_backoff(self) -> None:
        cfg = ScraperSettings(_env_file=None)
        self.assertIsNone(cfg.proxy_countries)
        self.assertIsNone(cfg.chunk_days)
        self.assertEqual(cfg.backoff_base_s, 1.0)
        self.assertIsNone(cfg.backoff_max_s)
        self.assertIsNone(cfg.rate_limit_rps)

        scraper = _DummyBaseScraper(config=cfg)
        for attempt in range(1, 6):
            self.assertEqual(scraper._retry_backoff_s(attempt), 2 ** (attempt - 1))

    def test_backoff_base_and_cap(self) -> None:
        uncapped = _DummyBaseScraper(
            config=ScraperSettings(_env_file=None, backoff_base_s=2.0)
        )
        self.assertEqual(
            [uncapped._retry_backoff_s(a) for a in range(1, 6)],
            [2.0, 4.0, 8.0, 16.0, 32.0],
        )

        capped = _DummyBaseScraper(
            config=ScraperSettings(
                _env_file=None, backoff_base_s=2.0, backoff_max_s=5.0
            )
        )
        self.assertEqual(
            [capped._retry_backoff_s(a) for a in range(1, 6)],
            [2.0, 4.0, 5.0, 5.0, 5.0],
        )

    def test_env_prefix_loading(self) -> None:
        with patch.dict(
            os.environ,
            {
                "SCRAPER_CHUNK_DAYS": "4",
                "SCRAPER_BACKOFF_BASE_S": "2.5",
                "SCRAPER_BACKOFF_MAX_S": "12.0",
                "SCRAPER_RATE_LIMIT_RPS": "5.0",
            },
        ):
            cfg = ScraperSettings(_env_file=None)
        self.assertEqual(cfg.chunk_days, 4)
        self.assertEqual(cfg.backoff_base_s, 2.5)
        self.assertEqual(cfg.backoff_max_s, 12.0)
        self.assertEqual(cfg.rate_limit_rps, 5.0)
        self.assertIn("backoff_base_s", cfg.model_fields_set)
        self.assertIn("backoff_max_s", cfg.model_fields_set)


class TestRateLimiterAndRequestHooks(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        _clean_scraper_env(self)

    async def test_rate_limiter_off_by_default(self) -> None:
        scraper = _DummyBaseScraper(config=ScraperSettings(_env_file=None))
        self.assertIsNone(scraper._rate_limiter)

        t0 = time.monotonic()
        for _ in range(5):
            await scraper._throttle()
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 0.1)

        zero_scraper = _DummyBaseScraper(
            config=ScraperSettings(_env_file=None, rate_limit_rps=0.0)
        )
        self.assertIsNone(zero_scraper._rate_limiter)

    async def test_rate_limiter_enforces_min_interval(self) -> None:
        rps = 25.0
        n = 5
        scraper = _DummyBaseScraper(
            config=ScraperSettings(_env_file=None, rate_limit_rps=rps)
        )
        self.assertIsNotNone(scraper._rate_limiter)

        t0 = time.monotonic()
        for _ in range(n):
            await scraper._throttle()
        elapsed = time.monotonic() - t0
        expected = (n - 1) / rps
        self.assertGreaterEqual(elapsed, expected * 0.9)

    async def test_rate_limiter_concurrent_calls(self) -> None:
        rps = 25.0
        n = 5
        scraper = _DummyBaseScraper(
            config=ScraperSettings(_env_file=None, rate_limit_rps=rps)
        )

        t0 = time.monotonic()
        await asyncio.gather(*(scraper._throttle() for _ in range(n)))
        elapsed = time.monotonic() - t0
        expected = (n - 1) / rps
        self.assertGreaterEqual(elapsed, expected * 0.9)

    async def test_aiohttp_request_uses_backoff_and_throttle(self) -> None:
        cfg = ScraperSettings(
            _env_file=None, max_retries=4, backoff_base_s=2.0, backoff_max_s=5.0
        )
        scraper = _DummyAiohttpScraper(config=cfg, base_url="https://example.test")
        fake_session = _FakeAiohttpSession(fail_times=3)
        scraper.sm.get_session = AsyncMock(return_value=fake_session)
        throttle_spy = AsyncMock(wraps=scraper._throttle)
        scraper._throttle = throttle_spy

        with patch(
            "fares_scraper.base.scrapers.base_scraper.asyncio.sleep",
            new_callable=AsyncMock,
        ) as mock_sleep:
            resp = await scraper.request("GET", "/ping")

        self.assertEqual(resp.status, 200)
        self.assertEqual(fake_session.calls, 4)
        self.assertEqual(throttle_spy.await_count, 4)
        self.assertEqual(
            [c.args[0] for c in mock_sleep.await_args_list], [2.0, 4.0, 5.0]
        )

    async def test_curlcffi_request_uses_backoff_and_throttle(self) -> None:
        cfg = ScraperSettings(
            _env_file=None, max_retries=4, backoff_base_s=2.0, backoff_max_s=5.0
        )
        scraper = _DummyCurlCffiScraper(config=cfg, base_url="https://example.test")
        fake_session = _FakeCurlSession(fail_times=3)
        scraper.sm.get_session = AsyncMock(return_value=fake_session)
        throttle_spy = AsyncMock(wraps=scraper._throttle)
        scraper._throttle = throttle_spy

        with patch(
            "fares_scraper.base.scrapers.base_scraper.asyncio.sleep",
            new_callable=AsyncMock,
        ) as mock_sleep:
            resp = await scraper.request("GET", "https://example.test/ping")

        self.assertEqual(resp.status, 200)
        self.assertEqual(fake_session.calls, 4)
        self.assertEqual(throttle_spy.await_count, 4)
        self.assertEqual(
            [c.args[0] for c in mock_sleep.await_args_list], [2.0, 4.0, 5.0]
        )

    async def test_volotea_get_json_or_404_calls_throttle(self) -> None:
        cfg = ScraperSettings(_env_file=None, rate_limit_rps=50.0)
        scraper = VoloteaScraper(config=cfg)
        fake_session = _FakeVoloteaSession()
        scraper.sm.get_session = AsyncMock(return_value=fake_session)
        throttle_spy = AsyncMock(wraps=scraper._throttle)
        scraper._throttle = throttle_spy

        data = await scraper._get_json_or_404(
            "https://json.volotea.com/dist/schedule/BCN-VCE_schedule.json"
        )
        self.assertEqual(data, {"ok": True})
        self.assertEqual(throttle_spy.await_count, 1)
        self.assertEqual(len(fake_session.get_urls), 1)

    async def test_transavia_calls_throttle_for_warmup_and_api(self) -> None:
        cfg = ScraperSettings(
            _env_file=None,
            proxies=[FAKE_PROXY],
            rate_limit_rps=100.0,
            backoff_base_s=0.0,
        )
        scraper = TransaviaScraper(config=cfg)
        fake_session = _FakeTransaviaSession()
        scraper._create_async_session = lambda: fake_session
        throttle_spy = AsyncMock(wraps=scraper._throttle)
        scraper._throttle = throttle_spy

        try:
            fares = await scraper._fetch_flight_availability(
                "AMS", "BCN", date(2027, 1, 20)
            )
            self.assertEqual(fares, [])
            # 1 deep-link warm-up call + 1 flight-availability call
            self.assertEqual(len(fake_session.urls), 2)
            self.assertEqual(throttle_spy.await_count, 2)
        finally:
            await scraper.close()


class TestEasyJetChunking(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        _clean_scraper_env(self)

    async def test_default_config_yields_7_day_chunks(self) -> None:
        scraper = EasyJetScraper(config=ScraperSettings(_env_file=None))
        self.assertEqual(scraper.MAX_FARES_CHUNK_DAYS, 7)
        scraper._routes = {"LGW": ("BCN",), "BCN": ("LGW",)}

        recorded: List[Tuple[str, str, date, date]] = []

        async def fake_fetch(
            origin: str, dest: str, dfrom: date, dto: date
        ) -> List[Any]:
            recorded.append((origin, dest, dfrom, dto))
            return []

        scraper._fetch_fares = fake_fetch

        await scraper.search_one_way_fares(
            "LGW", date(2027, 1, 1), date(2027, 1, 15), destinations=["BCN"]
        )
        expected_windows = [
            (date(2027, 1, 1), date(2027, 1, 7)),
            (date(2027, 1, 8), date(2027, 1, 14)),
            (date(2027, 1, 15), date(2027, 1, 15)),
        ]
        self.assertEqual(
            [(dfrom, dto) for _, _, dfrom, dto in recorded], expected_windows
        )

        recorded.clear()
        await scraper.search_round_trip_fares(
            "LGW",
            min_days=2,
            max_days=5,
            from_date=date(2027, 1, 1),
            to_date=date(2027, 1, 15),
            destinations=["BCN"],
        )
        outbound = [(dfrom, dto) for o, d, dfrom, dto in recorded if o == "LGW"]
        inbound = [(dfrom, dto) for o, d, dfrom, dto in recorded if o == "BCN"]
        self.assertEqual(outbound, expected_windows)
        self.assertEqual(inbound, expected_windows)

    async def test_chunk_days_3_yields_3_day_chunks(self) -> None:
        scraper = EasyJetScraper(config=ScraperSettings(_env_file=None, chunk_days=3))
        self.assertEqual(scraper.MAX_FARES_CHUNK_DAYS, 7)
        scraper._routes = {"LGW": ("BCN",), "BCN": ("LGW",)}

        recorded: List[Tuple[str, str, date, date]] = []

        async def fake_fetch(
            origin: str, dest: str, dfrom: date, dto: date
        ) -> List[Any]:
            recorded.append((origin, dest, dfrom, dto))
            return []

        scraper._fetch_fares = fake_fetch

        await scraper.search_one_way_fares(
            "LGW", date(2027, 1, 1), date(2027, 1, 10), destinations=["BCN"]
        )
        expected_windows = [
            (date(2027, 1, 1), date(2027, 1, 3)),
            (date(2027, 1, 4), date(2027, 1, 6)),
            (date(2027, 1, 7), date(2027, 1, 9)),
            (date(2027, 1, 10), date(2027, 1, 10)),
        ]
        self.assertEqual(
            [(dfrom, dto) for _, _, dfrom, dto in recorded], expected_windows
        )

        recorded.clear()
        await scraper.search_round_trip_fares(
            "LGW",
            min_days=2,
            max_days=5,
            from_date=date(2027, 1, 1),
            to_date=date(2027, 1, 10),
            destinations=["BCN"],
        )
        outbound = [(dfrom, dto) for o, d, dfrom, dto in recorded if o == "LGW"]
        inbound = [(dfrom, dto) for o, d, dfrom, dto in recorded if o == "BCN"]
        self.assertEqual(outbound, expected_windows)
        self.assertEqual(inbound, expected_windows)


class TestTransaviaBackoffConfig(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        _clean_scraper_env(self)

    async def test_default_config_keeps_0_5_and_5_0(self) -> None:
        cfg = ScraperSettings(_env_file=None, proxies=[FAKE_PROXY])
        scraper = TransaviaScraper(config=cfg)
        self.assertEqual(scraper._backoff_base, 0.5)
        self.assertEqual(scraper._backoff_cap, 5.0)

        with (
            patch(
                "fares_scraper.airlines.transavia.transavia.random.uniform",
                return_value=0.1,
            ),
            patch(
                "fares_scraper.airlines.transavia.transavia.asyncio.sleep",
                new_callable=AsyncMock,
            ) as mock_sleep,
        ):
            await scraper._sleep_backoff(0)
            await scraper._sleep_backoff(10)

        self.assertAlmostEqual(mock_sleep.await_args_list[0].args[0], 0.6)
        self.assertAlmostEqual(mock_sleep.await_args_list[1].args[0], 5.1)

    def test_removed_kwargs_raise_type_error(self) -> None:
        cfg = ScraperSettings(
            _env_file=None,
            proxies=[FAKE_PROXY],
            backoff_base_s=2.0,
            backoff_max_s=9.0,
        )
        with self.assertRaises(TypeError):
            TransaviaScraper(config=cfg, backoff_base=0.75)
        with self.assertRaises(TypeError):
            TransaviaScraper(config=cfg, countries=("de",))

    async def test_config_backoff_base_and_max_used_when_set(self) -> None:
        cfg = ScraperSettings(
            _env_file=None,
            proxies=[FAKE_PROXY],
            backoff_base_s=2.0,
            backoff_max_s=9.0,
        )
        scraper = TransaviaScraper(config=cfg)
        self.assertEqual(scraper._backoff_base, 2.0)
        self.assertEqual(scraper._backoff_cap, 9.0)

        with (
            patch(
                "fares_scraper.airlines.transavia.transavia.random.uniform",
                return_value=0.1,
            ),
            patch(
                "fares_scraper.airlines.transavia.transavia.asyncio.sleep",
                new_callable=AsyncMock,
            ) as mock_sleep,
        ):
            await scraper._sleep_backoff(0)
            await scraper._sleep_backoff(10)

        self.assertAlmostEqual(mock_sleep.await_args_list[0].args[0], 2.1)
        self.assertAlmostEqual(mock_sleep.await_args_list[1].args[0], 9.1)

    def test_config_backoff_max_none_keeps_5_0_cap(self) -> None:
        cfg = ScraperSettings(
            _env_file=None, proxies=[FAKE_PROXY], backoff_max_s=None
        )
        scraper = TransaviaScraper(config=cfg)
        self.assertEqual(scraper._backoff_base, 0.5)
        self.assertEqual(scraper._backoff_cap, 5.0)


class TestTransaviaProxyCountriesConfig(unittest.TestCase):
    def setUp(self) -> None:
        _clean_scraper_env(self)

    def test_default_countries_when_unset_or_none(self) -> None:
        cfg_unset = ScraperSettings(_env_file=None, proxies=[FAKE_PROXY])
        self.assertIsNone(cfg_unset.proxy_countries)
        scraper_unset = TransaviaScraper(config=cfg_unset)
        self.assertEqual(scraper_unset._countries, ("fr", "it"))

        cfg_none = ScraperSettings(
            _env_file=None, proxies=[FAKE_PROXY], proxy_countries=None
        )
        scraper_none = TransaviaScraper(config=cfg_none)
        self.assertEqual(scraper_none._countries, ("fr", "it"))

    def test_proxy_countries_normalized_to_lowercase(self) -> None:
        cfg = ScraperSettings(
            _env_file=None,
            proxies=[FAKE_PROXY],
            proxy_countries=[" DE ", "ES", "nl", "123", "usa", ""],
        )
        scraper = TransaviaScraper(config=cfg)
        self.assertEqual(scraper._countries, ("de", "es", "nl"))

        proxies_1, country_1, _ = scraper._next_pinned_proxy()
        proxies_2, country_2, _ = scraper._next_pinned_proxy()
        proxies_3, country_3, _ = scraper._next_pinned_proxy()
        self.assertEqual((country_1, country_2, country_3), ("de", "es", "nl"))
        self.assertIn("-country-de-session-", proxies_1["https"])
        self.assertIn("-country-es-session-", proxies_2["https"])
        self.assertIn("-country-nl-session-", proxies_3["https"])

    def test_empty_proxy_countries_disables_country_targeting(self) -> None:
        cfg = ScraperSettings(
            _env_file=None, proxies=[FAKE_PROXY], proxy_countries=[]
        )
        scraper = TransaviaScraper(config=cfg)
        self.assertEqual(scraper._countries, ())

        proxies, country, _ = scraper._next_pinned_proxy()
        self.assertIsNone(country)
        self.assertNotIn("-country-", proxies["https"])
        self.assertIn("-session-", proxies["https"])


if __name__ == "__main__":
    unittest.main()
