import asyncio
import inspect
import json
from dataclasses import dataclass
from typing import Any, Dict, Optional
from unittest.mock import AsyncMock
from urllib.parse import urlencode


@dataclass
class RequestTelemetry:
    """Lightweight per-scraper HTTP request telemetry counters."""

    requests_total: int = 0
    status_2xx: int = 0
    status_403: int = 0
    status_429: int = 0
    timeouts: int = 0
    other_errors: int = 0
    bytes_rx: int = 0
    bytes_tx: int = 0

    def to_dict(self) -> Dict[str, int]:
        return {
            "requests_total": self.requests_total,
            "status_2xx": self.status_2xx,
            "status_403": self.status_403,
            "status_429": self.status_429,
            "timeouts": self.timeouts,
            "other_errors": self.other_errors,
            "bytes_rx": self.bytes_rx,
            "bytes_tx": self.bytes_tx,
        }

    def snapshot(self) -> "RequestTelemetry":
        return RequestTelemetry(
            requests_total=self.requests_total,
            status_2xx=self.status_2xx,
            status_403=self.status_403,
            status_429=self.status_429,
            timeouts=self.timeouts,
            other_errors=self.other_errors,
            bytes_rx=self.bytes_rx,
            bytes_tx=self.bytes_tx,
        )

    def reset(self) -> None:
        self.requests_total = 0
        self.status_2xx = 0
        self.status_403 = 0
        self.status_429 = 0
        self.timeouts = 0
        self.other_errors = 0
        self.bytes_rx = 0
        self.bytes_tx = 0

    def record_response(
        self,
        status_code: int,
        bytes_tx: int = 0,
        bytes_rx: int = 0,
    ) -> None:
        self.requests_total += 1
        self.bytes_tx += max(0, int(bytes_tx))
        self.bytes_rx += max(0, int(bytes_rx))
        if 200 <= status_code < 300:
            self.status_2xx += 1
        elif status_code == 403:
            self.status_403 += 1
        elif status_code == 429:
            self.status_429 += 1
        elif status_code >= 400:
            self.other_errors += 1

    def record_timeout(self, bytes_tx: int = 0) -> None:
        self.requests_total += 1
        self.timeouts += 1
        self.bytes_tx += max(0, int(bytes_tx))

    def record_error(self, bytes_tx: int = 0) -> None:
        self.requests_total += 1
        self.other_errors += 1
        self.bytes_tx += max(0, int(bytes_tx))


def is_timeout_error(exc: BaseException) -> bool:
    """Return True if *exc* represents a timeout error."""
    seen = set()
    current: Optional[BaseException] = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, (asyncio.TimeoutError, TimeoutError)):
            return True
        for cls in type(current).__mro__:
            if "timeout" in cls.__name__.lower():
                return True
        msg = str(current).lower()
        if "timeout" in msg or "timed out" in msg or "timedout" in msg:
            return True
        current = getattr(current, "__cause__", None)
    return False


def estimate_request_bytes(
    method: str,
    url: str,
    params: Optional[Any] = None,
    headers: Optional[Any] = None,
    data: Any = None,
    json_body: Any = None,
) -> int:
    """Conservative estimate of HTTP request line + query string + headers + body bytes."""
    total = len(str(method).encode("utf-8")) + 1 + len(str(url).encode("utf-8"))
    if params:
        try:
            qs = urlencode(params, doseq=True)
            if qs:
                total += 1 + len(qs.encode("utf-8"))
        except Exception:
            total += 1 + len(str(params).encode("utf-8"))
    if headers:
        try:
            items = headers.items()
        except Exception:
            items = ()
        for k, v in items:
            total += len(str(k).encode("utf-8")) + 2 + len(str(v).encode("utf-8")) + 2
    if data is not None:
        if isinstance(data, (bytes, bytearray, memoryview)):
            total += len(data)
        elif isinstance(data, str):
            total += len(data.encode("utf-8"))
        elif isinstance(data, dict):
            try:
                total += len(urlencode(data, doseq=True).encode("utf-8"))
            except Exception:
                total += len(str(data).encode("utf-8"))
        else:
            total += len(str(data).encode("utf-8"))
    elif json_body is not None:
        try:
            total += len(json.dumps(json_body, separators=(",", ":")).encode("utf-8"))
        except Exception:
            total += len(str(json_body).encode("utf-8"))
    return total


def _get_content_length(response: Any) -> Optional[int]:
    if response is None:
        return None
    try:
        headers = getattr(response, "headers", None)
    except Exception:
        return None
    if headers is None:
        return None

    raw_cl: Any = None
    try:
        items_fn = getattr(headers, "items", None)
        if callable(items_fn):
            for k, v in items_fn():
                if isinstance(k, str) and k.lower() == "content-length":
                    raw_cl = v
                    break
    except Exception:
        raw_cl = None

    if raw_cl is None:
        try:
            get_fn = getattr(headers, "get", None)
            if callable(get_fn):
                candidate = get_fn("Content-Length")
                if candidate is None:
                    candidate = get_fn("content-length")
                if isinstance(candidate, (int, str)) and not isinstance(candidate, bool):
                    raw_cl = candidate
        except Exception:
            raw_cl = None

    if isinstance(raw_cl, bool):
        return None
    if isinstance(raw_cl, int):
        return max(0, raw_cl)
    if isinstance(raw_cl, str):
        cleaned = raw_cl.strip()
        if cleaned:
            try:
                return max(0, int(cleaned))
            except ValueError:
                return None
    return None


def estimate_response_bytes(response: Any, body: Optional[bytes] = None) -> int:
    """
    Estimate received bytes for an HTTP response.

    Prefers an integer Content-Length header when present; otherwise uses *body*
    if provided, or falls back to response.content (bytes/bytearray) or
    response.text (str, UTF-8 encoded). Safely handles mocks and missing attributes.
    """
    content_length = _get_content_length(response)
    if content_length is not None:
        return content_length

    if body is not None:
        if isinstance(body, (bytes, bytearray, memoryview)):
            return len(body)
        if isinstance(body, str):
            return len(body.encode("utf-8"))

    if response is None:
        return 0

    try:
        content = getattr(response, "content", None)
        if isinstance(content, (bytes, bytearray, memoryview)):
            return len(content)
    except Exception:
        pass

    try:
        text = getattr(response, "text", None)
        if isinstance(text, str):
            return len(text.encode("utf-8"))
    except Exception:
        pass

    return 0


def _is_async_callable(fn: Any) -> bool:
    return inspect.iscoroutinefunction(fn) or isinstance(fn, AsyncMock)


async def estimate_aiohttp_response_bytes(response: Any) -> int:
    """
    Determine received bytes for an aiohttp response.

    Uses Content-Length when present as a valid integer; otherwise awaits
    response.read() if available as an async method to buffer and measure body bytes.
    """
    content_length = _get_content_length(response)
    if content_length is not None:
        return content_length

    body: Optional[bytes] = None
    try:
        read_fn = getattr(response, "read", None)
        if read_fn is not None and _is_async_callable(read_fn):
            raw_body = await read_fn()
            if isinstance(raw_body, (bytes, bytearray, memoryview)):
                body = bytes(raw_body)
    except Exception:
        body = None

    return estimate_response_bytes(response, body=body)


__all__ = [
    "RequestTelemetry",
    "is_timeout_error",
    "estimate_request_bytes",
    "estimate_response_bytes",
    "estimate_aiohttp_response_bytes",
]
