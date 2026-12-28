import asyncio
import json
import logging
import math
import random
import re
import secrets
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple
from urllib.parse import quote, urlencode, urlsplit, urlunsplit

from curl_cffi import requests as curl_requests

from ...base.config import ScraperSettings, settings
from ...base.exceptions import ProxyError, ScraperError
from ...base.scrapers.base_scraper import BaseScraper, CurlCffiResponseAdapter
from ...base.telemetry import (
    estimate_request_bytes,
    estimate_response_bytes,
    is_timeout_error,
)
from ...base.types import Airport, OneWayFare, RoundTripFare

logger = logging.getLogger("scraper.transavia")

ALLOWED_CARRIERS = frozenset({"HV", "TO"})

_FLIGHT_NUMBER_RE = re.compile(r"^([A-Z0-9]{2})\s*(\d+)$")
_NEXT_DATA_RE = re.compile(
    r'<script\s+id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S | re.IGNORECASE
)
_PROXY_PARAM_RE = re.compile(r"-(?:country|session)-[^-]+", re.IGNORECASE)
_CREDENTIAL_URL_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)[^/\s@]+@")


def _redact_credentials(text: str) -> str:
    return _CREDENTIAL_URL_RE.sub(r"\1***@", text)


def build_pinned_proxy_url(
    proxy_url: str, country: Optional[str], session_id: str
) -> str:
    """
    Build a pinned proxy URL by stripping any existing -country-<token> and
    -session-<token> suffixes from the username and appending the requested
    country (when truthy) and session_id suffixes.
    """
    if not isinstance(proxy_url, str) or not proxy_url.strip():
        raise ProxyError("Proxy URL must be a non-empty string.")

    parsed = urlsplit(proxy_url.strip())
    if not parsed.scheme or not parsed.hostname:
        raise ProxyError("Invalid proxy URL: missing scheme or host.")

    if parsed.username is None:
        return proxy_url.strip()

    base_user = _PROXY_PARAM_RE.sub("", parsed.username)
    cc = country.strip().lower() if isinstance(country, str) and country.strip() else ""

    suffix_parts: List[str] = []
    if cc:
        suffix_parts.append(f"-country-{cc}")
    if session_id:
        suffix_parts.append(f"-session-{session_id}")
    new_user = f"{base_user}{''.join(suffix_parts)}"

    if parsed.password is not None:
        userinfo = f"{new_user}:{parsed.password}"
    else:
        userinfo = new_user

    host = parsed.hostname
    if ":" in host:
        host = f"[{host}]"
    hostport = f"{host}:{parsed.port}" if parsed.port is not None else host
    new_netloc = f"{userinfo}@{hostport}"

    return urlunsplit(
        (parsed.scheme, new_netloc, parsed.path, parsed.query, parsed.fragment)
    )


def parse_route_information(
    route_info: Dict[str, Any],
) -> Tuple[Tuple[Airport, ...], Dict[str, Tuple[str, ...]]]:
    """
    Parse Transavia's routeInformation payload into active airports and direct
    routes (flag bit 1 set; excludes SmartConnect-only flag 4 routes).
    """
    airports: List[Airport] = []
    for raw_airport in route_info.get("airports") or []:
        if not isinstance(raw_airport, dict):
            continue
        code = raw_airport.get("code")
        if not isinstance(code, str) or not code.strip():
            continue
        name = raw_airport.get("officialName") or raw_airport.get("destinationName")
        airports.append(
            Airport(
                iata_code=code.strip().upper(),
                name=name,
            )
        )

    routes: Dict[str, Tuple[str, ...]] = {}
    raw_routes = route_info.get("routes") or {}
    if isinstance(raw_routes, dict):
        for origin, dest_map in raw_routes.items():
            if not isinstance(origin, str) or not origin.strip():
                continue
            if not isinstance(dest_map, dict):
                continue
            direct_dests: Set[str] = set()
            for dest, flag in dest_map.items():
                if not isinstance(dest, str) or not dest.strip():
                    continue
                try:
                    flag_int = int(flag)
                except (TypeError, ValueError):
                    continue
                if (flag_int & 1) != 0:
                    direct_dests.add(dest.strip().upper())
            if direct_dests:
                routes[origin.strip().upper()] = tuple(sorted(direct_dests))

    return tuple(airports), routes


def _parse_local_datetime(raw: Any) -> Optional[datetime]:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    if cleaned.endswith(("Z", "z")):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
    except ValueError:
        return None
    return dt.replace(tzinfo=None)


def _has_cf_mitigated(headers: Any) -> bool:
    if not headers:
        return False
    try:
        return any(str(k).lower() == "cf-mitigated" for k in headers.keys())
    except Exception:
        return False


def _estimate_request_bytes(
    method: str,
    url: str,
    params: Optional[Dict[str, Any]] = None,
    headers: Optional[Dict[str, str]] = None,
    data: Any = None,
    json_body: Any = None,
) -> int:
    total = len(method.encode("utf-8")) + 1 + len(url.encode("utf-8"))
    if params:
        qs = urlencode(params, doseq=True)
        if qs:
            total += 1 + len(qs.encode("utf-8"))
    if headers:
        for k, v in headers.items():
            total += len(str(k).encode("utf-8")) + 2 + len(str(v).encode("utf-8")) + 2
    # Count request body at most once
    if data is not None:
        if isinstance(data, (bytes, bytearray)):
            total += len(data)
        elif isinstance(data, str):
            total += len(data.encode("utf-8"))
        elif isinstance(data, dict):
            total += len(urlencode(data, doseq=True).encode("utf-8"))
        else:
            total += len(str(data).encode("utf-8"))
    elif json_body is not None:
        total += len(json.dumps(json_body, separators=(",", ":")).encode("utf-8"))
    return total


def _estimate_response_bytes(response: Any) -> int:
    total = 0
    content = getattr(response, "content", None)
    if isinstance(content, (bytes, bytearray)):
        total += len(content)
    else:
        text = getattr(response, "text", None)
        if isinstance(text, str):
            total += len(text.encode("utf-8"))
    headers = getattr(response, "headers", None)
    if headers:
        try:
            items = headers.items()
        except Exception:
            items = ()
        for k, v in items:
            total += len(str(k).encode("utf-8")) + 2 + len(str(v).encode("utf-8")) + 2
    return total


def _iter_months(from_date: date, to_date: date) -> List[str]:
    months: List[str] = []
    year, month = from_date.year, from_date.month
    end_year, end_month = to_date.year, to_date.month
    while (year, month) <= (end_year, end_month):
        months.append(f"{year:04d}-{month:02d}")
        if month == 12:
            year += 1
            month = 1
        else:
            month += 1
    return months


def _clear_cookie(cookies: Any, name: str) -> None:
    jar = getattr(cookies, "jar", None)
    if jar is not None:
        try:
            to_remove = [
                (c.domain, c.path, c.name)
                for c in list(jar)
                if getattr(c, "name", None) == name
            ]
            for domain, path, cname in to_remove:
                try:
                    jar.clear(domain, path, cname)
                except KeyError:
                    pass
        except Exception:
            pass

    delete_fn = getattr(cookies, "delete", None)
    if callable(delete_fn):
        for domain in ("www.transavia.com", ".transavia.com", ""):
            try:
                if domain:
                    delete_fn(name, domain=domain, path="/")
                else:
                    delete_fn(name)
            except (KeyError, TypeError):
                pass
    else:
        try:
            if name in cookies:
                del cookies[name]
        except Exception:
            pass


@dataclass(eq=False)
class _PinnedSession:
    session: Any
    proxies: Dict[str, str] = field(repr=False)
    country: Optional[str]
    session_id: str
    warmed_up: bool = False
    current_cookie_route: Optional[Tuple[str, str]] = None
    closed: bool = False

    async def close(self) -> None:
        if not self.closed:
            self.closed = True
            try:
                await self.session.close()
            except Exception:
                pass


class TransaviaScraper(BaseScraper):
    BASE_URL = "https://www.transavia.com"
    HOME_PATH = "/home/en-eu"
    DEEPLINK_PATH = "/book/en-eu/search-a-flight"
    CALENDAR_FARES_PATH = "/start/api/calendar-fares"
    FLIGHT_AVAILABILITY_PATH = "/start/api/flight-availability"
    SEARCH_REFERER = "https://www.transavia.com/book/en-eu/search-a-flight"
    SEARCH_COOKIE_NAME = "TransaviaFlightSearch"
    COOKIE_DOMAIN = "www.transavia.com"
    ALLOWED_CARRIERS = ALLOWED_CARRIERS

    def __init__(
        self,
        config: ScraperSettings = settings,
        currency: str = "EUR",
        max_exit_attempts: int = 20,
    ):
        super().__init__(config=config, base_url=self.BASE_URL)

        raw_proxies = [
            p.strip()
            for p in (config.proxies or [])
            if isinstance(p, str) and p.strip()
        ]
        if not raw_proxies:
            raise ProxyError(
                "TransaviaScraper requires at least one non-empty proxy URL in "
                "config.proxies; direct connections are not allowed."
            )

        fields_set = getattr(config, "model_fields_set", set())

        self._proxies: Tuple[str, ...] = tuple(raw_proxies)
        self._currency: str = currency
        if "proxy_countries" in fields_set and config.proxy_countries is not None:
            raw_countries: Iterable[str] = config.proxy_countries
        else:
            raw_countries = ("fr", "it")
        self._countries: Tuple[str, ...] = tuple(
            c.strip().lower()
            for c in raw_countries
            if isinstance(c, str) and len(c.strip()) == 2 and c.strip().isalpha()
        )
        self._max_exit_attempts: int = max(1, int(max_exit_attempts))

        if "backoff_base_s" in fields_set:
            resolved_backoff_base = float(config.backoff_base_s)
        else:
            resolved_backoff_base = 0.5

        if "backoff_max_s" in fields_set and config.backoff_max_s is not None:
            resolved_backoff_cap = float(config.backoff_max_s)
        else:
            resolved_backoff_cap = 5.0

        self._backoff_base: float = resolved_backoff_base
        self._backoff_cap: float = resolved_backoff_cap

        self._routes: Dict[str, Tuple[str, ...]] = {}
        self.failed_routes: Set[Tuple[str, str]] = set()

        self._proxy_index: int = 0
        self._country_index: int = 0
        self._pool_lock = asyncio.Lock()
        self._session_slots = asyncio.Semaphore(max(1, config.pool_size))
        self._idle_sessions: List[_PinnedSession] = []
        self._live_sessions: List[_PinnedSession] = []
        self._closed: bool = False

        self.stats: Dict[str, int] = {
            "calendar_calls": 0,
            "flight_availability_calls": 0,
            "deeplink_calls": 0,
            "home_calls": 0,
            "sessions_opened": 0,
            "sessions_rotated": 0,
            "status_403": 0,
            "request_errors": 0,
            "missing_arrival_rejections": 0,
            "carrier_rejections": 0,
            "bytes_rx": 0,
            "bytes_tx": 0,
        }

    def _next_pinned_proxy(self) -> Tuple[Dict[str, str], Optional[str], str]:
        if not self._proxies:
            raise ProxyError(
                "TransaviaScraper has no configured proxies; direct connections are not allowed."
            )
        base_proxy = self._proxies[self._proxy_index % len(self._proxies)]
        self._proxy_index += 1

        if self._countries:
            country: Optional[str] = self._countries[
                self._country_index % len(self._countries)
            ]
            self._country_index += 1
        else:
            country = None

        session_id = secrets.token_hex(6)
        pinned_url = build_pinned_proxy_url(base_proxy, country, session_id)
        return {"http": pinned_url, "https": pinned_url}, country, session_id

    def _create_async_session(self) -> curl_requests.AsyncSession:
        return curl_requests.AsyncSession(
            impersonate="chrome",
            timeout=self.config.timeout,
            verify=False,
        )

    async def _open_pinned_session(self) -> _PinnedSession:
        proxies, country, session_id = self._next_pinned_proxy()
        async_session = self._create_async_session()
        ps = _PinnedSession(
            session=async_session,
            proxies=proxies,
            country=country,
            session_id=session_id,
        )
        async with self._pool_lock:
            self._live_sessions.append(ps)
            self.stats["sessions_opened"] += 1
        return ps

    async def _discard_pinned_session(self, ps: _PinnedSession) -> None:
        async with self._pool_lock:
            try:
                self._live_sessions.remove(ps)
            except ValueError:
                pass
            try:
                self._idle_sessions.remove(ps)
            except ValueError:
                pass
        await ps.close()

    async def _acquire_pinned_session(
        self, preferred_route: Optional[Tuple[str, str]] = None
    ) -> _PinnedSession:
        await self._session_slots.acquire()
        try:
            async with self._pool_lock:
                if self._idle_sessions:
                    if preferred_route is not None:
                        for idx, candidate in enumerate(self._idle_sessions):
                            if (
                                candidate.warmed_up
                                and candidate.current_cookie_route == preferred_route
                            ):
                                return self._idle_sessions.pop(idx)
                        for idx, candidate in enumerate(self._idle_sessions):
                            if candidate.warmed_up:
                                return self._idle_sessions.pop(idx)
                    return self._idle_sessions.pop()
            return await self._open_pinned_session()
        except Exception:
            self._session_slots.release()
            raise

    async def _release_pinned_session(
        self, ps: Optional[_PinnedSession], healthy: bool
    ) -> None:
        try:
            if ps is not None:
                if healthy and not ps.closed and not self._closed:
                    async with self._pool_lock:
                        if not self._closed and not ps.closed:
                            self._idle_sessions.append(ps)
                            return
                await self._discard_pinned_session(ps)
        finally:
            self._session_slots.release()

    def _set_route_cookie(
        self, ps: _PinnedSession, origin: str, dest: str, flight_date: date
    ) -> None:
        origin_u = origin.upper()
        dest_u = dest.upper()
        payload = {
            "flightType": "one-way",
            "passengers": {
                "adults": 1,
                "children": 0,
                "infants": 0,
                "isValid": True,
            },
            "route": {
                "departure": origin_u,
                "arrival": dest_u,
                "isTransavia": True,
                "validRoute": True,
            },
            "secondRoute": {
                "validRoute": False,
                "departure": None,
                "arrival": None,
            },
            "flyingBlue": False,
            "dates": {
                "from": flight_date.isoformat(),
                "to": None,
            },
            "secondDates": None,
            "impartialDates": None,
        }
        encoded = quote(json.dumps(payload, separators=(",", ":")), safe="")
        _clear_cookie(ps.session.cookies, self.SEARCH_COOKIE_NAME)
        set_fn = getattr(ps.session.cookies, "set", None)
        if callable(set_fn):
            set_fn(
                self.SEARCH_COOKIE_NAME,
                encoded,
                domain=self.COOKIE_DOMAIN,
                path="/",
            )
        else:
            ps.session.cookies[self.SEARCH_COOKIE_NAME] = encoded
        ps.current_cookie_route = (origin_u, dest_u)

    async def _sleep_backoff(self, attempt: int) -> None:
        if self._backoff_base <= 0:
            return
        delay = min(
            self._backoff_base * (1.5 ** attempt), self._backoff_cap
        ) + random.uniform(0, 0.25)
        await asyncio.sleep(delay)

    async def _send_on_session(
        self,
        ps: _PinnedSession,
        method: str,
        url: str,
        params: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
        allow_redirects: bool = True,
        stat_counter: Optional[str] = None,
        **kwargs: Any,
    ) -> Any:
        await self._throttle()
        if stat_counter is not None:
            self.stats[stat_counter] += 1

        req_data = kwargs.get("data")
        req_json = kwargs.get("json")
        tx_bytes = estimate_request_bytes(
            method=method,
            url=url,
            params=params,
            headers=headers,
            data=req_data,
            json_body=req_json,
        )
        self.stats["bytes_tx"] += _estimate_request_bytes(
            method=method,
            url=url,
            params=params,
            headers=headers,
            data=req_data,
            json_body=req_json,
        )

        request_kwargs: Dict[str, Any] = {
            "method": method,
            "url": url,
            "params": params,
            "headers": headers,
            "proxies": ps.proxies,
            "allow_redirects": allow_redirects,
            "timeout": self.config.timeout,
            **kwargs,
        }
        try:
            response = await ps.session.request(**request_kwargs)
        except Exception as exc:
            if is_timeout_error(exc):
                self._telemetry.record_timeout(bytes_tx=tx_bytes)
            else:
                self._telemetry.record_error(bytes_tx=tx_bytes)
            raise

        self.stats["bytes_rx"] += _estimate_response_bytes(response)
        status_code = getattr(response, "status_code", 0)
        rx_bytes = estimate_response_bytes(response)
        self._telemetry.record_response(
            status_code,
            bytes_tx=tx_bytes,
            bytes_rx=rx_bytes,
        )
        return response

    @staticmethod
    def _is_cf_blocked(response: Any) -> bool:
        status = getattr(response, "status_code", 0)
        headers = getattr(response, "headers", None)
        return status == 403 or _has_cf_mitigated(headers)

    async def _warm_up_session(
        self, ps: _PinnedSession, origin: str, dest: str, day: date
    ) -> Any:
        origin_u = origin.upper()
        dest_u = dest.upper()
        deeplink_url = (
            f"{self.BASE_URL}{self.DEEPLINK_PATH}"
            f"?ds={origin_u}&as={dest_u}"
            f"&od={day.day}&om={day.month}&oy={day.year}"
            f"&ap=1&cp=0&ip=0&r=False"
        )
        response = await self._send_on_session(
            ps=ps,
            method="GET",
            url=deeplink_url,
            headers={"Accept": "text/html"},
            allow_redirects=False,
            stat_counter="deeplink_calls",
        )
        return response

    async def _execute_with_rotation(
        self,
        method: str,
        url: str,
        params: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
        allow_redirects: bool = True,
        stat_counter: Optional[str] = None,
        flight_route: Optional[Tuple[str, str, date]] = None,
        expect_json: bool = False,
        stateless: bool = False,
        **kwargs: Any,
    ) -> Tuple[Any, Optional[Any]]:
        preferred_route = (
            (flight_route[0].upper(), flight_route[1].upper())
            if flight_route is not None
            else None
        )
        ps: Optional[_PinnedSession] = await self._acquire_pinned_session(
            preferred_route=preferred_route
        )
        healthy = False
        last_error: Optional[Exception] = None
        last_was_cf = False
        non_retryable_error: Optional[ScraperError] = None

        try:
            for attempt in range(self._max_exit_attempts):
                if ps is None:
                    ps = await self._open_pinned_session()

                try:
                    if flight_route is not None:
                        r_origin, r_dest, r_day = flight_route
                        target_route = (r_origin.upper(), r_dest.upper())
                        if not ps.warmed_up:
                            warm_resp = await self._warm_up_session(
                                ps, target_route[0], target_route[1], r_day
                            )
                            if self._is_cf_blocked(warm_resp):
                                self.stats["status_403"] += 1
                                self.stats["sessions_rotated"] += 1
                                last_was_cf = True
                                last_error = ProxyError(
                                    f"Cloudflare blocked deep-link warm-up (HTTP {warm_resp.status_code})"
                                )
                                await self._discard_pinned_session(ps)
                                ps = None
                                if attempt + 1 < self._max_exit_attempts:
                                    await self._sleep_backoff(attempt)
                                continue
                            if warm_resp.status_code >= 400:
                                self.stats["request_errors"] += 1
                                self.stats["sessions_rotated"] += 1
                                last_was_cf = False
                                last_error = ScraperError(
                                    f"Deep-link warm-up failed with HTTP {warm_resp.status_code}"
                                )
                                await self._discard_pinned_session(ps)
                                ps = None
                                if attempt + 1 < self._max_exit_attempts:
                                    await self._sleep_backoff(attempt)
                                continue
                            ps.warmed_up = True
                            ps.current_cookie_route = target_route
                        elif ps.current_cookie_route != target_route:
                            self._set_route_cookie(
                                ps, target_route[0], target_route[1], r_day
                            )

                    response = await self._send_on_session(
                        ps=ps,
                        method=method,
                        url=url,
                        params=params,
                        headers=headers,
                        allow_redirects=allow_redirects,
                        stat_counter=stat_counter,
                        **kwargs,
                    )

                    if self._is_cf_blocked(response):
                        self.stats["status_403"] += 1
                        self.stats["sessions_rotated"] += 1
                        last_was_cf = True
                        last_error = ProxyError(
                            f"Cloudflare blocked {method} {url} (HTTP {response.status_code})"
                        )
                        await self._discard_pinned_session(ps)
                        ps = None
                        if attempt + 1 < self._max_exit_attempts:
                            await self._sleep_backoff(attempt)
                        continue

                    status = response.status_code
                    if status in (401, 407, 408, 429) or status >= 500:
                        self.stats["request_errors"] += 1
                        self.stats["sessions_rotated"] += 1
                        last_was_cf = False
                        last_error = ScraperError(
                            f"Retryable HTTP {status} for {method} {url}"
                        )
                        await self._discard_pinned_session(ps)
                        ps = None
                        if attempt + 1 < self._max_exit_attempts:
                            await self._sleep_backoff(attempt)
                        continue

                    if status >= 400:
                        self.stats["request_errors"] += 1
                        healthy = not stateless
                        non_retryable_error = ScraperError(
                            f"HTTP {status} for {method} {url}"
                        )
                        break

                    parsed_json = None
                    if expect_json:
                        parsed_json = response.json()

                    healthy = not stateless
                    return response, parsed_json

                except Exception as exc:
                    self.stats["request_errors"] += 1
                    self.stats["sessions_rotated"] += 1
                    last_was_cf = False
                    safe_msg = _redact_credentials(str(exc))
                    last_error = ScraperError(
                        f"Request error on {method} {url}: {safe_msg}"
                    )
                    logger.warning(
                        f"Transavia request error (attempt {attempt + 1}/{self._max_exit_attempts}): {safe_msg}"
                    )
                    if ps is not None:
                        await self._discard_pinned_session(ps)
                        ps = None
                    if attempt + 1 < self._max_exit_attempts:
                        await self._sleep_backoff(attempt)
                    continue

            if non_retryable_error is not None:
                raise non_retryable_error
            if last_was_cf and isinstance(last_error, ProxyError):
                raise last_error
            if last_error is not None:
                raise last_error
            raise ProxyError(
                f"Exhausted {self._max_exit_attempts} exit attempts for {method} {url}"
            )
        finally:
            await self._release_pinned_session(ps, healthy=healthy)

    async def request(
        self,
        method: str,
        url: str,
        params: Optional[Dict] = None,
        stateless: bool = False,
        **kwargs,
    ) -> CurlCffiResponseAdapter:
        full_url = url if "://" in url else f"{self.BASE_URL}{url}"
        clean_params = self._sanitize_params(params)
        headers = kwargs.pop("headers", None)
        allow_redirects = kwargs.pop("allow_redirects", True)
        response, _ = await self._execute_with_rotation(
            method=method,
            url=full_url,
            params=clean_params,
            headers=headers,
            allow_redirects=allow_redirects,
            stateless=stateless,
            **kwargs,
        )
        return CurlCffiResponseAdapter(response)

    async def get(
        self, url: str, stateless: bool = False, **kwargs
    ) -> CurlCffiResponseAdapter:
        return await self.request("GET", url, stateless=stateless, **kwargs)

    async def post(
        self, url: str, stateless: bool = False, **kwargs
    ) -> CurlCffiResponseAdapter:
        return await self.request("POST", url, stateless=stateless, **kwargs)

    async def update_active_airports(self) -> None:
        logger.info("Updating Transavia active airports from home page...")
        url = f"{self.BASE_URL}{self.HOME_PATH}"
        response, _ = await self._execute_with_rotation(
            method="GET",
            url=url,
            headers={"Accept": "text/html"},
            stat_counter="home_calls",
        )
        html = response.text or ""
        match = _NEXT_DATA_RE.search(html)
        if not match:
            logger.error("Could not find __NEXT_DATA__ JSON in Transavia home HTML")
            self.active_airports = tuple()
            self._routes = {}
            return

        try:
            next_data = json.loads(match.group(1))
        except json.JSONDecodeError as exc:
            logger.error(f"Failed to parse __NEXT_DATA__ JSON: {exc}")
            self.active_airports = tuple()
            self._routes = {}
            return

        props = next_data.get("props") if isinstance(next_data, dict) else None
        page_props = props.get("pageProps") if isinstance(props, dict) else None
        nested_page_props = (
            page_props.get("pageProps")
            if isinstance(page_props, dict)
            and isinstance(page_props.get("pageProps"), dict)
            else None
        )

        route_info = None
        if isinstance(nested_page_props, dict):
            route_info = nested_page_props.get("routeInformation")
        if route_info is None and isinstance(page_props, dict):
            route_info = page_props.get("routeInformation")

        if not isinstance(route_info, dict):
            logger.error("Could not find routeInformation in __NEXT_DATA__ payload")
            self.active_airports = tuple()
            self._routes = {}
            return

        self.active_airports, self._routes = parse_route_information(route_info)
        logger.info(
            f"Transavia active airports: {len(self.active_airports)}, "
            f"direct origins: {len(self._routes)}."
        )

    async def get_destination_codes(self, origin: str) -> Tuple[str, ...]:
        if not self._routes:
            await self.update_active_airports()
        return self._routes.get(origin.upper(), tuple())

    async def get_available_dates(
        self,
        origin: str,
        destination: str,
        from_date: Optional[date] = None,
        to_date: Optional[date] = None,
    ) -> Tuple[str, ...]:
        if from_date is None:
            from_date = date.today() + timedelta(days=1)
        if to_date is None:
            to_date = from_date + timedelta(days=180)
        if to_date < from_date:
            return tuple()

        origin_u = origin.upper()
        dest_u = destination.upper()
        from_iso = from_date.isoformat()
        to_iso = to_date.isoformat()
        url = f"{self.BASE_URL}{self.CALENDAR_FARES_PATH}"
        headers = {
            "Accept": "application/json",
            "Referer": self.SEARCH_REFERER,
        }

        available: Set[str] = set()
        for month_str in _iter_months(from_date, to_date):
            params = {
                "dr": month_str,
                "ac": "1",
                "cc": "0",
                "ic": "0",
                "ds": origin_u,
                "as": dest_u,
                "lf": "Monetary",
            }
            _, payload = await self._execute_with_rotation(
                method="GET",
                url=url,
                params=params,
                headers=headers,
                stat_counter="calendar_calls",
                expect_json=True,
            )
            items = payload.get("data") if isinstance(payload, dict) else None
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict):
                    continue
                if item.get("price") is None:
                    continue
                day_str = item.get("date")
                if isinstance(day_str, str) and from_iso <= day_str <= to_iso:
                    available.add(day_str)

        return tuple(sorted(available))

    def _infer_currency(self, formatted_price: Optional[str]) -> str:
        if isinstance(formatted_price, str):
            if "€" in formatted_price:
                return "EUR"
            if "$" in formatted_price:
                return "USD"
            if "£" in formatted_price:
                return "GBP"
        return self._currency

    def _parse_flight_item(
        self, item: Dict[str, Any], origin: str, destination: str
    ) -> Optional[OneWayFare]:
        if not isinstance(item, dict):
            return None

        raw_fn = item.get("flightNumber")
        if not isinstance(raw_fn, str):
            self.stats["carrier_rejections"] += 1
            logger.warning(
                f"Rejected Transavia flight on {origin}-{destination}: missing flightNumber"
            )
            return None

        match = _FLIGHT_NUMBER_RE.match(raw_fn.strip().upper())
        if not match:
            self.stats["carrier_rejections"] += 1
            logger.warning(
                f"Rejected Transavia flight on {origin}-{destination}: unparseable flightNumber={raw_fn!r}"
            )
            return None

        carrier, num_str = match.group(1), match.group(2)
        flight_num = int(num_str)
        if carrier not in self.ALLOWED_CARRIERS or flight_num <= 0:
            self.stats["carrier_rejections"] += 1
            logger.warning(
                f"Rejected Transavia flight on {origin}-{destination}: disallowed carrier/number {raw_fn!r}"
            )
            return None

        arr_dt = _parse_local_datetime(item.get("arrivalDateTime"))
        if arr_dt is None:
            self.stats["missing_arrival_rejections"] += 1
            logger.warning(
                f"Rejected Transavia flight {carrier}{flight_num} on {origin}-{destination}: missing or invalid arrivalDateTime"
            )
            return None

        dep_dt = _parse_local_datetime(item.get("departureDateTime"))
        if dep_dt is None:
            logger.warning(
                f"Rejected Transavia flight {carrier}{flight_num} on {origin}-{destination}: missing or invalid departureDateTime"
            )
            return None

        raw_price = item.get("price")
        if raw_price is None:
            return None
        try:
            price = float(raw_price)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(price) or price <= 0:
            return None

        currency = self._infer_currency(item.get("formattedPrice"))

        raw_left = item.get("availabilityCount")
        if raw_left is not None:
            try:
                left = int(raw_left)
            except (TypeError, ValueError):
                left = -1
        else:
            left = -1

        try:
            return OneWayFare(
                dep_time=dep_dt,
                arr_time=arr_dt,
                origin=origin.upper(),
                destination=destination.upper(),
                fare=price,
                currency=currency,
                left=left,
                operating_flight_number=flight_num,
                marketing_flight_number=flight_num,
                operating_carrier=carrier,
                marketing_carrier=carrier,
            )
        except Exception as exc:
            logger.warning(
                f"Failed to construct OneWayFare for {carrier}{flight_num} on {origin}-{destination}: {exc}"
            )
            return None

    def parse_flight_availability(
        self, payload: Any, origin: str, destination: str
    ) -> List[OneWayFare]:
        items = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(items, list):
            return []

        fares: List[OneWayFare] = []
        for item in items:
            fare = self._parse_flight_item(item, origin, destination)
            if fare is not None:
                fares.append(fare)
        return fares

    async def _fetch_flight_availability(
        self, origin: str, destination: str, day: date
    ) -> List[OneWayFare]:
        origin_u = origin.upper()
        dest_u = destination.upper()
        url = f"{self.BASE_URL}{self.FLIGHT_AVAILABILITY_PATH}"
        params = {
            "type": "flight",
            "flightDirection": "outbound",
            "date": day.isoformat(),
        }
        headers = {
            "Accept": "application/json",
            "Referer": self.SEARCH_REFERER,
        }
        _, payload = await self._execute_with_rotation(
            method="GET",
            url=url,
            params=params,
            headers=headers,
            stat_counter="flight_availability_calls",
            flight_route=(origin_u, dest_u, day),
            expect_json=True,
        )
        return self.parse_flight_availability(payload, origin_u, dest_u)

    async def _search_route_one_way_fares(
        self,
        origin: str,
        dest: str,
        from_date: date,
        to_date: date,
    ) -> List[OneWayFare]:
        try:
            avail_dates = await self.get_available_dates(
                origin, dest, from_date=from_date, to_date=to_date
            )
        except Exception as exc:
            logger.warning(
                f"Calendar fetch failed for {origin}-{dest}: {_redact_credentials(str(exc))}"
            )
            self.failed_routes.add((origin, dest))
            return []

        if not avail_dates:
            return []

        tasks = [
            self._fetch_flight_availability(origin, dest, date.fromisoformat(d_str))
            for d_str in avail_dates
        ]
        results = await self.run_concurrently(tasks)

        fares: List[OneWayFare] = []
        for res in results.results:
            if isinstance(res, Exception):
                self.failed_routes.add((origin, dest))
                continue
            if not res:
                continue
            for fare in res:
                dep_d = fare.dep_time.date()
                if from_date <= dep_d <= to_date:
                    fares.append(fare)

        return fares

    async def search_one_way_fares(
        self,
        origin: str,
        from_date: date,
        to_date: Optional[date] = None,
        destinations: Iterable[str] = [],
    ) -> List[OneWayFare]:
        if not self._routes:
            await self.update_active_airports()

        if to_date is None:
            to_date = from_date + timedelta(days=30)

        self.failed_routes = set()
        origin_u = origin.upper()
        route_dests = self._routes.get(origin_u, tuple())

        if destinations:
            dest_list = list(
                dict.fromkeys(
                    d.upper() for d in destinations if d.upper() in route_dests
                )
            )
        else:
            dest_list = list(route_dests)

        if not dest_list:
            return []

        fares: List[OneWayFare] = []
        for dest in dest_list:
            route_fares = await self._search_route_one_way_fares(
                origin_u, dest, from_date, to_date
            )
            fares.extend(route_fares)

        logger.info(f"Transavia one-way {origin_u}: {len(fares)} fares.")
        return fares

    async def search_round_trip_fares(
        self,
        origin: str,
        min_days: int,
        max_days: int,
        from_date: date,
        to_date: Optional[date] = None,
        destinations: Iterable[str] = [],
    ) -> List[RoundTripFare]:
        if not self._routes:
            await self.update_active_airports()

        if to_date is None:
            to_date = from_date + timedelta(days=30)

        self.failed_routes = set()
        origin_u = origin.upper()
        route_dests = self._routes.get(origin_u, tuple())

        if destinations:
            dest_list = list(
                dict.fromkeys(
                    d.upper() for d in destinations if d.upper() in route_dests
                )
            )
        else:
            dest_list = list(route_dests)

        if not dest_list:
            return []

        round_trips: List[RoundTripFare] = []
        for dest in dest_list:
            outbound_fares = await self._search_route_one_way_fares(
                origin_u, dest, from_date, to_date
            )
            if not outbound_fares:
                continue

            if origin_u not in self._routes.get(dest, tuple()):
                continue

            inbound_fares = await self._search_route_one_way_fares(
                dest, origin_u, from_date, to_date
            )
            if not inbound_fares:
                continue

            for out_f in outbound_fares:
                out_d = out_f.dep_time.date()
                for in_f in inbound_fares:
                    in_d = in_f.dep_time.date()
                    stay = (in_d - out_d).days
                    if min_days <= stay <= max_days:
                        round_trips.append(
                            RoundTripFare(outbound=out_f, inbound=in_f)
                        )

        logger.info(
            f"Transavia round-trip {origin_u}: {len(round_trips)} combinations."
        )
        return round_trips

    async def close(self) -> None:
        self._closed = True
        async with self._pool_lock:
            sessions_to_close = list(self._live_sessions)
            self._idle_sessions.clear()
            self._live_sessions.clear()
        for ps in sessions_to_close:
            await ps.close()

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        await self.close()
