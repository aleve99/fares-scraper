import asyncio
import json
import unittest
from datetime import date
from typing import Any, Dict, Iterable, List, Optional, Tuple
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp

from fares_scraper.airlines.transavia.transavia import TransaviaScraper, _PinnedSession
from fares_scraper.airlines.volotea.volotea import VoloteaScraper
from fares_scraper.base import (
    AiohttpScraper,
    CurlCffiScraper,
    RequestTelemetry,
    ScraperSettings,
)
from fares_scraper.base.exceptions import ProxyError, RateLimitError, ScraperError
from fares_scraper.base.scrapers.base_scraper import (
    RequestTelemetry as BaseScraperRequestTelemetry,
)
from fares_scraper.base.telemetry import (
    estimate_aiohttp_response_bytes,
    estimate_request_bytes,
    estimate_response_bytes,
    is_timeout_error,
)

DUMMY_PROXY = "http://user:pass@proxy.example.test:8080"


class _DummyAiohttpScraper(AiohttpScraper):
    async def update_active_airports(self) -> None:
        return None

    async def get_destination_codes(self, origin: str) -> Tuple[str, ...]:
        return tuple()

    async def get_available_dates(self, origin: str, destination: str) -> Tuple[str, ...]:
        return tuple()

    async def search_one_way_fares(
        self,
        origin: str,
        from_date: date,
        to_date: Optional[date] = None,
        destinations: Iterable[str] = [],
    ) -> List[Any]:
        return []

    async def search_round_trip_fares(
        self,
        origin: str,
        min_days: int,
        max_days: int,
        from_date: date,
        to_date: Optional[date] = None,
        destinations: Iterable[str] = [],
    ) -> List[Any]:
        return []


class _DummyCurlCffiScraper(CurlCffiScraper):
    async def update_active_airports(self) -> None:
        return None

    async def get_destination_codes(self, origin: str) -> Tuple[str, ...]:
        return tuple()

    async def get_available_dates(self, origin: str, destination: str) -> Tuple[str, ...]:
        return tuple()

    async def search_one_way_fares(
        self,
        origin: str,
        from_date: date,
        to_date: Optional[date] = None,
        destinations: Iterable[str] = [],
    ) -> List[Any]:
        return []

    async def search_round_trip_fares(
        self,
        origin: str,
        min_days: int,
        max_days: int,
        from_date: date,
        to_date: Optional[date] = None,
        destinations: Iterable[str] = [],
    ) -> List[Any]:
        return []


class _FakeCookieJar:
    def __init__(self, cookies: Optional[Dict[str, str]] = None) -> None:
        self._cookies = cookies or {}

    def filter_cookies(self, _url: Any) -> Dict[str, Any]:
        result: Dict[str, Any] = {}
        for k, v in self._cookies.items():
            morsel = MagicMock()
            morsel.value = v
            result[k] = morsel
        return result


class _FakeAiohttpResponse:
    def __init__(
        self,
        status: int = 200,
        body: bytes = b"",
        headers: Optional[Dict[str, str]] = None,
        json_data: Any = None,
    ) -> None:
        self.status = status
        self.headers = headers or {}
        self._json_data = json_data
        if json_data is not None and not body:
            self._body = json.dumps(json_data).encode("utf-8")
        else:
            self._body = body
        self.released = False
        self.read_calls = 0

    async def read(self) -> bytes:
        self.read_calls += 1
        return self._body

    async def text(self) -> str:
        return self._body.decode("utf-8", errors="replace")

    async def json(self) -> Any:
        if self._json_data is not None:
            return self._json_data
        return json.loads(self._body.decode("utf-8"))

    def raise_for_status(self) -> None:
        if self.status >= 400:
            raise aiohttp.ClientResponseError(
                request_info=MagicMock(),
                history=(),
                status=self.status,
                message=f"HTTP {self.status}",
            )

    async def release(self) -> None:
        self.released = True

    async def __aenter__(self) -> "_FakeAiohttpResponse":
        return self

    async def __aexit__(self, _exc_type, _exc, _tb) -> bool:
        return False


class _AsyncContextOutcome:
    def __init__(self, outcome: Any) -> None:
        self._outcome = outcome

    async def __aenter__(self) -> Any:
        if isinstance(self._outcome, BaseException):
            raise self._outcome
        return self._outcome

    async def __aexit__(self, _exc_type, _exc, _tb) -> bool:
        return False


class _FakeAiohttpSession:
    def __init__(
        self,
        request_outcomes: Optional[List[Any]] = None,
        get_outcomes: Optional[List[Any]] = None,
        cookies: Optional[Dict[str, str]] = None,
    ) -> None:
        self._request_outcomes = list(request_outcomes or [])
        self._get_outcomes = list(get_outcomes or [])
        self.closed = False
        self.cookie_jar = _FakeCookieJar(cookies)

    async def request(self, **_kwargs: Any) -> Any:
        outcome = self._request_outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    def get(self, _url: str, **_kwargs: Any) -> _AsyncContextOutcome:
        outcome = self._get_outcomes.pop(0)
        return _AsyncContextOutcome(outcome)

    async def close(self) -> None:
        self.closed = True


class _FakeCurlResponse:
    def __init__(
        self,
        status_code: int = 200,
        content: Optional[bytes] = None,
        text: Optional[str] = None,
        headers: Optional[Dict[str, str]] = None,
        json_data: Any = None,
        url: str = "https://example.test/api",
    ) -> None:
        self.status_code = status_code
        self.headers = headers or {}
        self._json_data = json_data
        self.url = url
        if content is not None:
            self.content = content
            self.text = text if text is not None else content.decode("utf-8", errors="replace")
        elif text is not None:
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


class _FakeCurlSession:
    def __init__(
        self,
        request_outcomes: Optional[List[Any]] = None,
        get_outcomes: Optional[List[Any]] = None,
        cookies: Optional[Dict[str, str]] = None,
    ) -> None:
        self._request_outcomes = list(request_outcomes or [])
        self._get_outcomes = list(get_outcomes or [])
        self.cookies: Dict[str, str] = dict(cookies or {})
        self.closed = False

    async def request(self, **_kwargs: Any) -> Any:
        outcome = self._request_outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    async def get(self, _url: str, **_kwargs: Any) -> Any:
        outcome = self._get_outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    async def close(self) -> None:
        self.closed = True


class _FakeCurlTimeout(Exception):
    pass


class TestRequestTelemetryUnit(unittest.IsolatedAsyncioTestCase):
    def test_exports(self) -> None:
        self.assertIs(RequestTelemetry, BaseScraperRequestTelemetry)

    def test_counters_and_status_buckets(self) -> None:
        t = RequestTelemetry()
        self.assertEqual(
            t.to_dict(),
            {
                "requests_total": 0,
                "status_2xx": 0,
                "status_403": 0,
                "status_429": 0,
                "timeouts": 0,
                "other_errors": 0,
                "bytes_rx": 0,
                "bytes_tx": 0,
            },
        )

        # 2xx
        t.record_response(200, bytes_tx=100, bytes_rx=250)
        t.record_response(204, bytes_tx=50, bytes_rx=0)
        # 3xx redirect (counted in total + bytes only)
        t.record_response(302, bytes_tx=60, bytes_rx=20)
        # 403 and 429
        t.record_response(403, bytes_tx=70, bytes_rx=30)
        t.record_response(429, bytes_tx=80, bytes_rx=40)
        # Other 4xx / 5xx
        t.record_response(404, bytes_tx=90, bytes_rx=15)
        t.record_response(503, bytes_tx=95, bytes_rx=25)
        # Timeout and network error (also verify negative byte clamping)
        t.record_timeout(bytes_tx=45)
        t.record_error(bytes_tx=55)
        t.record_response(201, bytes_tx=-10, bytes_rx=-5)

        self.assertEqual(t.requests_total, 10)
        self.assertEqual(t.status_2xx, 3)
        self.assertEqual(t.status_403, 1)
        self.assertEqual(t.status_429, 1)
        self.assertEqual(t.timeouts, 1)
        self.assertEqual(t.other_errors, 3)  # 404 + 503 + record_error
        self.assertEqual(t.bytes_tx, 100 + 50 + 60 + 70 + 80 + 90 + 95 + 45 + 55)
        self.assertEqual(t.bytes_rx, 250 + 0 + 20 + 30 + 40 + 15 + 25)

        as_dict = t.to_dict()
        self.assertEqual(as_dict["requests_total"], 10)
        self.assertEqual(as_dict["bytes_rx"], t.bytes_rx)
        self.assertEqual(as_dict["bytes_tx"], t.bytes_tx)

    def test_snapshot_isolation_and_reset(self) -> None:
        t = RequestTelemetry()
        t.record_response(200, bytes_tx=10, bytes_rx=20)
        snap = t.snapshot()
        self.assertIsNot(snap, t)
        self.assertEqual(snap.to_dict(), t.to_dict())

        # Mutating original does not mutate snapshot
        t.record_response(403, bytes_tx=5, bytes_rx=5)
        self.assertEqual(snap.requests_total, 1)
        self.assertEqual(snap.status_403, 0)

        # Mutating snapshot does not mutate original
        snap.requests_total = 999
        self.assertEqual(t.requests_total, 2)

        # Reset clears all fields
        t.reset()
        self.assertEqual(t.to_dict(), RequestTelemetry().to_dict())

    async def test_helper_functions_and_mock_safety(self) -> None:
        self.assertTrue(is_timeout_error(asyncio.TimeoutError()))
        self.assertTrue(is_timeout_error(TimeoutError("read timed out")))
        self.assertTrue(is_timeout_error(_FakeCurlTimeout("boom")))
        self.assertTrue(
            is_timeout_error(RuntimeError("curl: (28) Operation timed out after 15000 ms"))
        )
        self.assertFalse(is_timeout_error(ConnectionResetError("reset by peer")))

        tx = estimate_request_bytes(
            "POST",
            "https://example.test/api",
            params={"a": "1"},
            headers={"Accept": "application/json"},
            json_body={"x": 1},
        )
        self.assertGreater(tx, 0)

        # Content-Length preferred over body
        resp_cl = _FakeCurlResponse(
            status_code=200,
            content=b"a" * 500,
            headers={"Content-Length": "123"},
        )
        self.assertEqual(estimate_response_bytes(resp_cl, body=b"b" * 999), 123)

        # Fallback to explicit body, then content, then text
        resp_no_cl = _FakeCurlResponse(status_code=200, content=b"abcdef")
        self.assertEqual(estimate_response_bytes(resp_no_cl, body=b"1234"), 4)
        self.assertEqual(estimate_response_bytes(resp_no_cl), 6)

        resp_text_only = MagicMock()
        resp_text_only.headers = {}
        resp_text_only.content = None
        resp_text_only.text = "café"
        self.assertEqual(estimate_response_bytes(resp_text_only), len("café".encode("utf-8")))

        # Pure MagicMock should never raise and return 0
        mock_resp = MagicMock()
        self.assertEqual(estimate_response_bytes(mock_resp), 0)
        self.assertEqual(await estimate_aiohttp_response_bytes(mock_resp), 0)

        # MagicMock with AsyncMock read()
        mock_resp_async = MagicMock()
        mock_resp_async.headers = {}
        mock_resp_async.read = AsyncMock(return_value=b"hello")
        self.assertEqual(await estimate_aiohttp_response_bytes(mock_resp_async), 5)


class TestAiohttpScraperTelemetry(unittest.IsolatedAsyncioTestCase):
    def _make_scraper(
        self,
        max_retries: int = 3,
        base_url: Optional[str] = None,
        warm_up_url: Optional[str] = None,
    ) -> _DummyAiohttpScraper:
        cfg = ScraperSettings(
            _env_file=None,
            max_retries=max_retries,
            backoff_base_s=0.0,
            timeout=5,
        )
        return _DummyAiohttpScraper(
            config=cfg,
            base_url=base_url,
            warm_up_url=warm_up_url,
        )

    async def test_2xx_and_reset_telemetry(self) -> None:
        scraper = self._make_scraper(max_retries=2)
        resp = _FakeAiohttpResponse(status=200, body=b'{"ok":true}')
        scraper.sm._session = _FakeAiohttpSession(request_outcomes=[resp])

        res = await scraper.get("https://example.test/data", params={"k": "v"})
        self.assertEqual(res.status, 200)
        self.assertEqual(resp.read_calls, 1)

        snap = scraper.get_telemetry()
        self.assertEqual(snap.requests_total, 1)
        self.assertEqual(snap.status_2xx, 1)
        self.assertEqual(snap.status_403, 0)
        self.assertEqual(snap.status_429, 0)
        self.assertEqual(snap.timeouts, 0)
        self.assertEqual(snap.other_errors, 0)
        self.assertEqual(snap.bytes_rx, len(b'{"ok":true}'))
        self.assertGreater(snap.bytes_tx, 0)

        scraper.reset_telemetry()
        self.assertEqual(scraper.get_telemetry().to_dict(), RequestTelemetry().to_dict())

    async def test_403_retry_and_fail_no_double_count(self) -> None:
        scraper = self._make_scraper(max_retries=2)
        r1 = _FakeAiohttpResponse(status=403, headers={"Content-Length": "12"})
        r2 = _FakeAiohttpResponse(status=403, headers={"Content-Length": "15"})
        scraper.sm._session = _FakeAiohttpSession(request_outcomes=[r1, r2])

        with self.assertRaises(ProxyError):
            await scraper.get("https://example.test/blocked")

        snap = scraper.get_telemetry()
        self.assertEqual(snap.requests_total, 2)
        self.assertEqual(snap.status_403, 2)
        self.assertEqual(snap.other_errors, 0)
        self.assertEqual(snap.timeouts, 0)
        self.assertEqual(snap.bytes_rx, 27)
        self.assertGreater(snap.bytes_tx, 0)
        self.assertTrue(r1.released)
        self.assertTrue(r2.released)

    async def test_429_retry_and_recover(self) -> None:
        scraper = self._make_scraper(max_retries=3)
        r1 = _FakeAiohttpResponse(status=429, body=b"slow down")
        r2 = _FakeAiohttpResponse(status=200, body=b"success!")
        scraper.sm._session = _FakeAiohttpSession(request_outcomes=[r1, r2])

        res = await scraper.get("https://example.test/rate")
        self.assertEqual(res.status, 200)

        snap = scraper.get_telemetry()
        self.assertEqual(snap.requests_total, 2)
        self.assertEqual(snap.status_429, 1)
        self.assertEqual(snap.status_2xx, 1)
        self.assertEqual(snap.other_errors, 0)
        self.assertEqual(snap.bytes_rx, len(b"slow down") + len(b"success!"))

    async def test_500_no_double_count(self) -> None:
        scraper = self._make_scraper(max_retries=2)
        r1 = _FakeAiohttpResponse(status=500, body=b"err1")
        r2 = _FakeAiohttpResponse(status=502, body=b"err2")
        scraper.sm._session = _FakeAiohttpSession(request_outcomes=[r1, r2])

        with self.assertRaises(ScraperError):
            await scraper.get("https://example.test/fail")

        snap = scraper.get_telemetry()
        self.assertEqual(snap.requests_total, 2)
        self.assertEqual(snap.other_errors, 2)
        self.assertEqual(snap.timeouts, 0)
        self.assertEqual(snap.bytes_rx, 8)

    async def test_timeout_and_connection_error(self) -> None:
        scraper = self._make_scraper(max_retries=2)
        scraper.sm._session = _FakeAiohttpSession(
            request_outcomes=[
                asyncio.TimeoutError("request timed out"),
                aiohttp.ClientConnectionError("connection refused"),
            ]
        )

        with self.assertRaises(ScraperError):
            await scraper.get("https://example.test/net")

        snap = scraper.get_telemetry()
        self.assertEqual(snap.requests_total, 2)
        self.assertEqual(snap.timeouts, 1)
        self.assertEqual(snap.other_errors, 1)
        self.assertEqual(snap.status_2xx, 0)
        self.assertEqual(snap.bytes_rx, 0)
        self.assertGreater(snap.bytes_tx, 0)

    async def test_warmup_telemetry_success_and_error(self) -> None:
        # Warm-up 200 followed by API 200
        scraper = self._make_scraper(
            max_retries=1,
            base_url="https://example.test",
            warm_up_url="https://example.test/warm",
        )
        fake_session = _FakeAiohttpSession(
            get_outcomes=[_FakeAiohttpResponse(status=200, body=b"<html>ok</html>")],
            request_outcomes=[_FakeAiohttpResponse(status=200, body=b'{"a":1}')],
            cookies={"sid": "abc"},
        )
        with patch(
            "fares_scraper.base.sessions.aiohttp.aiohttp.ClientSession",
            return_value=fake_session,
        ):
            res = await scraper.get("/api")
            self.assertEqual(res.status, 200)

        snap = scraper.get_telemetry()
        self.assertEqual(snap.requests_total, 2)
        self.assertEqual(snap.status_2xx, 2)
        self.assertEqual(snap.bytes_rx, len(b"<html>ok</html>") + len(b'{"a":1}'))
        self.assertGreater(snap.bytes_tx, 0)

        # Warm-up 403 (raise_for_status throws, must not double-count)
        scraper_403 = self._make_scraper(
            max_retries=1,
            base_url="https://example.test",
            warm_up_url="https://example.test/warm",
        )
        fake_session_403 = _FakeAiohttpSession(
            get_outcomes=[_FakeAiohttpResponse(status=403, body=b"forbidden")],
        )
        with patch(
            "fares_scraper.base.sessions.aiohttp.aiohttp.ClientSession",
            return_value=fake_session_403,
        ):
            await scraper_403.sm.get_session()

        snap_403 = scraper_403.get_telemetry()
        self.assertEqual(snap_403.requests_total, 1)
        self.assertEqual(snap_403.status_403, 1)
        self.assertEqual(snap_403.other_errors, 0)
        self.assertEqual(snap_403.bytes_rx, len(b"forbidden"))

        # Warm-up timeout
        scraper_to = self._make_scraper(
            max_retries=1,
            base_url="https://example.test",
            warm_up_url="https://example.test/warm",
        )
        fake_session_to = _FakeAiohttpSession(
            get_outcomes=[asyncio.TimeoutError("warm-up timeout")],
        )
        with patch(
            "fares_scraper.base.sessions.aiohttp.aiohttp.ClientSession",
            return_value=fake_session_to,
        ):
            await scraper_to.sm.get_session()

        snap_to = scraper_to.get_telemetry()
        self.assertEqual(snap_to.requests_total, 1)
        self.assertEqual(snap_to.timeouts, 1)
        self.assertEqual(snap_to.other_errors, 0)
        self.assertGreater(snap_to.bytes_tx, 0)


class TestCurlCffiScraperTelemetry(unittest.IsolatedAsyncioTestCase):
    def _make_scraper(
        self,
        max_retries: int = 3,
        base_url: Optional[str] = "https://example.test",
        warm_up_url: Optional[str] = None,
    ) -> _DummyCurlCffiScraper:
        cfg = ScraperSettings(
            _env_file=None,
            max_retries=max_retries,
            backoff_base_s=0.0,
            timeout=5,
        )
        return _DummyCurlCffiScraper(
            config=cfg,
            base_url=base_url,
            warm_up_url=warm_up_url,
        )

    async def test_2xx_403_429_timeout_and_other_error(self) -> None:
        scraper = self._make_scraper(max_retries=5)
        scraper.sm._session = _FakeCurlSession(
            request_outcomes=[
                _FakeCurlResponse(status_code=403, content=b"blocked"),
                _FakeCurlResponse(status_code=429, headers={"Content-Length": "42"}, content=b"x" * 100),
                _FakeCurlTimeout("Operation timed out"),
                RuntimeError("TLS handshake failed"),
                _FakeCurlResponse(status_code=200, json_data={"ok": True}),
            ]
        )

        res = await scraper.get("/items")
        self.assertEqual(res.status, 200)

        snap = scraper.get_telemetry()
        self.assertEqual(snap.requests_total, 5)
        self.assertEqual(snap.status_403, 1)
        self.assertEqual(snap.status_429, 1)
        self.assertEqual(snap.timeouts, 1)
        self.assertEqual(snap.other_errors, 1)
        self.assertEqual(snap.status_2xx, 1)
        expected_rx = len(b"blocked") + 42 + len(json.dumps({"ok": True}).encode("utf-8"))
        self.assertEqual(snap.bytes_rx, expected_rx)
        self.assertGreater(snap.bytes_tx, 0)

    async def test_curl_500_no_double_count(self) -> None:
        scraper = self._make_scraper(max_retries=2)
        scraper.sm._session = _FakeCurlSession(
            request_outcomes=[
                _FakeCurlResponse(status_code=500, content=b"oops"),
                _FakeCurlResponse(status_code=500, content=b"oops2"),
            ]
        )

        with self.assertRaises(ScraperError):
            await scraper.get("/broken")

        snap = scraper.get_telemetry()
        self.assertEqual(snap.requests_total, 2)
        self.assertEqual(snap.other_errors, 2)
        self.assertEqual(snap.bytes_rx, 9)

    async def test_curl_warmup_telemetry(self) -> None:
        # Warm-up 200
        scraper = self._make_scraper(
            max_retries=1,
            base_url="https://example.test",
            warm_up_url="https://example.test/en",
        )
        fake_session = _FakeCurlSession(
            get_outcomes=[_FakeCurlResponse(status_code=200, content=b"welcome")],
            cookies={"ak": "1"},
        )
        with patch(
            "fares_scraper.base.sessions.curlcffi.requests.AsyncSession",
            return_value=fake_session,
        ):
            await scraper.sm.get_session()

        snap = scraper.get_telemetry()
        self.assertEqual(snap.requests_total, 1)
        self.assertEqual(snap.status_2xx, 1)
        self.assertEqual(snap.bytes_rx, len(b"welcome"))
        self.assertGreater(snap.bytes_tx, 0)

        # Warm-up 403 (must not double-count on raise_for_status)
        scraper_403 = self._make_scraper(
            max_retries=1,
            base_url="https://example.test",
            warm_up_url="https://example.test/en",
        )
        fake_session_403 = _FakeCurlSession(
            get_outcomes=[_FakeCurlResponse(status_code=403, content=b"denied")],
        )
        with patch(
            "fares_scraper.base.sessions.curlcffi.requests.AsyncSession",
            return_value=fake_session_403,
        ):
            await scraper_403.sm.get_session()

        snap_403 = scraper_403.get_telemetry()
        self.assertEqual(snap_403.requests_total, 1)
        self.assertEqual(snap_403.status_403, 1)
        self.assertEqual(snap_403.other_errors, 0)

        # Warm-up timeout
        scraper_to = self._make_scraper(
            max_retries=1,
            base_url="https://example.test",
            warm_up_url="https://example.test/en",
        )
        fake_session_to = _FakeCurlSession(
            get_outcomes=[RuntimeError("curl: (28) Connection timed out")],
        )
        with patch(
            "fares_scraper.base.sessions.curlcffi.requests.AsyncSession",
            return_value=fake_session_to,
        ):
            await scraper_to.sm.get_session()

        snap_to = scraper_to.get_telemetry()
        self.assertEqual(snap_to.requests_total, 1)
        self.assertEqual(snap_to.timeouts, 1)
        self.assertEqual(snap_to.other_errors, 0)


class TestVoloteaTelemetry(unittest.IsolatedAsyncioTestCase):
    def _make_scraper_with_outcomes(self, outcomes: List[Any]) -> VoloteaScraper:
        cfg = ScraperSettings(_env_file=None, max_retries=1, backoff_base_s=0.0, timeout=5)
        scraper = VoloteaScraper(config=cfg)
        fake_session = _FakeAiohttpSession(get_outcomes=outcomes)
        scraper.sm._session = fake_session
        scraper.sm._stateless_session = fake_session
        return scraper

    async def test_get_json_or_404_200_404_500_timeout(self) -> None:
        payload = {"VCE-NAP": []}
        raw_payload = json.dumps(payload).encode("utf-8")
        scraper = self._make_scraper_with_outcomes(
            [
                _FakeAiohttpResponse(status=200, body=raw_payload, json_data=payload),
                _FakeAiohttpResponse(status=404, body=b"not found"),
                _FakeAiohttpResponse(status=500, body=b"server error"),
                asyncio.TimeoutError("schedule timeout"),
            ]
        )

        # 200
        res_200 = await scraper._get_json_or_404("https://json.volotea.com/dist/schedule/NAP-VCE_schedule.json")
        self.assertEqual(res_200, payload)

        # 404
        res_404 = await scraper._get_json_or_404("https://json.volotea.com/dist/schedule/AAA-BBB_schedule.json")
        self.assertIsNone(res_404)

        # 500 (raises ClientResponseError, must not double-count)
        with self.assertRaises(aiohttp.ClientResponseError):
            await scraper._get_json_or_404("https://json.volotea.com/dist/schedule/CCC-DDD_schedule.json")

        # Timeout (raises TimeoutError)
        with self.assertRaises(asyncio.TimeoutError):
            await scraper._get_json_or_404("https://json.volotea.com/dist/schedule/EEE-FFF_schedule.json")

        snap = scraper.get_telemetry()
        self.assertEqual(snap.requests_total, 4)
        self.assertEqual(snap.status_2xx, 1)
        self.assertEqual(snap.status_403, 0)
        self.assertEqual(snap.status_429, 0)
        self.assertEqual(snap.timeouts, 1)
        self.assertEqual(snap.other_errors, 2)  # 404 + 500
        self.assertEqual(
            snap.bytes_rx,
            len(raw_payload) + len(b"not found") + len(b"server error"),
        )
        self.assertGreater(snap.bytes_tx, 0)


class TestTransaviaTelemetry(unittest.IsolatedAsyncioTestCase):
    def _make_scraper(self) -> TransaviaScraper:
        cfg = ScraperSettings(
            _env_file=None,
            proxies=[DUMMY_PROXY],
            backoff_base_s=0.0,
            timeout=5,
        )
        return TransaviaScraper(config=cfg, max_exit_attempts=3)

    async def test_send_on_session_200_302_403_timeout_and_stats_compat(self) -> None:
        scraper = self._make_scraper()
        ok_body = json.dumps({"data": []}).encode("utf-8")
        fake_session = _FakeCurlSession(
            request_outcomes=[
                _FakeCurlResponse(status_code=200, content=ok_body),
                _FakeCurlResponse(status_code=302, content=b"redirecting"),
                _FakeCurlResponse(
                    status_code=403,
                    content=b"cf block",
                    headers={"cf-mitigated": "challenge"},
                ),
                RuntimeError("curl: (28) Operation timed out"),
            ]
        )
        ps = _PinnedSession(
            session=fake_session,
            proxies={"http": DUMMY_PROXY, "https": DUMMY_PROXY},
            country="fr",
            session_id="sess01",
        )

        # 200 calendar call
        r_200 = await scraper._send_on_session(
            ps,
            method="GET",
            url="https://www.transavia.com/start/api/calendar-fares",
            headers={"Accept": "application/json"},
            stat_counter="calendar_calls",
        )
        self.assertEqual(r_200.status_code, 200)

        # 302 deeplink warm-up
        r_302 = await scraper._send_on_session(
            ps,
            method="GET",
            url="https://www.transavia.com/book/en-eu/search-a-flight",
            headers={"Accept": "text/html"},
            allow_redirects=False,
            stat_counter="deeplink_calls",
        )
        self.assertEqual(r_302.status_code, 302)

        # 403 CF block
        r_403 = await scraper._send_on_session(
            ps,
            method="GET",
            url="https://www.transavia.com/start/api/flight-availability",
            headers={"Accept": "application/json"},
            stat_counter="flight_availability_calls",
        )
        self.assertEqual(r_403.status_code, 403)

        # Timeout
        with self.assertRaises(RuntimeError):
            await scraper._send_on_session(
                ps,
                method="GET",
                url="https://www.transavia.com/start/api/flight-availability",
                headers={"Accept": "application/json"},
                stat_counter="flight_availability_calls",
            )

        snap = scraper.get_telemetry()
        self.assertEqual(snap.requests_total, 4)
        self.assertEqual(snap.status_2xx, 1)
        self.assertEqual(snap.status_403, 1)
        self.assertEqual(snap.status_429, 0)
        self.assertEqual(snap.timeouts, 1)
        self.assertEqual(snap.other_errors, 0)
        self.assertEqual(
            snap.bytes_rx,
            len(ok_body) + len(b"redirecting") + len(b"cf block"),
        )
        self.assertGreater(snap.bytes_tx, 0)

        # Verify backward-compatible self.stats updates remain intact
        self.assertEqual(scraper.stats["calendar_calls"], 1)
        self.assertEqual(scraper.stats["deeplink_calls"], 1)
        self.assertEqual(scraper.stats["flight_availability_calls"], 2)
        self.assertEqual(scraper.stats["bytes_tx"], snap.bytes_tx)
        self.assertGreater(scraper.stats["bytes_rx"], 0)


if __name__ == "__main__":
    unittest.main()
