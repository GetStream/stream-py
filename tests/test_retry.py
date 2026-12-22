from datetime import timedelta

import httpx2
import pytest

from getstream import AsyncStream, RetryConfig, Stream
from getstream.base import _retry_delay, _retry_eligible
from getstream.exceptions import (
    StreamRateLimitException,
    StreamTransportException,
)


def rate_limited_body(unrecoverable=False):
    """A fully-populated APIError envelope (all required fields present) so
    the exception layer parses it instead of falling back to the generic
    "failed to parse error response" path."""
    return {
        "code": 9,
        "duration": "0ms",
        "message": "too many requests",
        "more_info": "",
        "StatusCode": 429,
        "details": [],
        "unrecoverable": unrecoverable,
    }


class Counter:
    def __init__(self, responses):
        self.responses = responses
        self.calls = 0

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        step = self.responses[self.calls]
        self.calls += 1
        if isinstance(step, Exception):
            raise step
        return step


def sync_client(counter, retry=None, monkeypatch=None):
    if monkeypatch is not None:
        monkeypatch.setattr("time.sleep", lambda _s: None)
    return Stream(
        api_key="key",
        api_secret="secret",
        transport=httpx2.MockTransport(counter),
        retry=retry,
    )


def async_client(counter, retry=None, monkeypatch=None):
    if monkeypatch is not None:

        async def no_sleep(_s):
            return None

        monkeypatch.setattr("asyncio.sleep", no_sleep)
    return AsyncStream(
        api_key="key",
        api_secret="secret",
        transport=httpx2.MockTransport(counter),
        retry=retry,
    )


ENABLED = RetryConfig(enabled=True, max_attempts=3, max_backoff=0.001)


# ── sync ────────────────────────────────────────────────────────────


def test_disabled_by_default_single_attempt(monkeypatch, caplog):
    import logging

    caplog.set_level(logging.DEBUG, logger="getstream")
    counter = Counter(
        [httpx2.Response(429, headers={"Retry-After": "1"}, json=rate_limited_body())]
    )
    client = sync_client(counter, monkeypatch=monkeypatch)
    with pytest.raises(StreamRateLimitException):
        client.get("/api/v2/app")
    assert counter.calls == 1
    # A single, non-retried 429 is logged via http.response.received only;
    # http.request.failed is never emitted for it.
    failed = [r for r in caplog.records if r.getMessage() == "http.request.failed"]
    assert len(failed) == 0


def test_enabled_get_retries_429_then_succeeds(monkeypatch, caplog):
    import logging

    logger = logging.getLogger("test.retry.sync")
    caplog.set_level(logging.DEBUG, logger="test.retry.sync")
    counter = Counter(
        [
            httpx2.Response(429, json=rate_limited_body()),
            httpx2.Response(200, json={}),
        ]
    )
    client = Stream(
        api_key="key",
        api_secret="secret",
        transport=httpx2.MockTransport(counter),
        retry=ENABLED,
        logger=logger,
    )
    monkeypatch.setattr("time.sleep", lambda _s: None)
    client.get("/api/v2/app")
    assert counter.calls == 2
    failed = [r for r in caplog.records if r.getMessage() == "http.request.failed"]
    assert len(failed) == 1
    assert failed[0].levelno == logging.DEBUG
    # Cross-SDK rule: a retried 429 must not carry error.type (transport-only enum).
    assert not hasattr(failed[0], "error.type")
    assert getattr(failed[0], "retry.attempt") == 1


def test_enabled_post_never_retried(monkeypatch):
    counter = Counter([httpx2.Response(429, json=rate_limited_body())])
    client = sync_client(counter, retry=ENABLED, monkeypatch=monkeypatch)
    with pytest.raises(StreamRateLimitException):
        client.post("/api/v2/x", json={})
    assert counter.calls == 1


def test_unrecoverable_never_retried(monkeypatch, caplog):
    import logging

    caplog.set_level(logging.DEBUG, logger="getstream")
    counter = Counter(
        [httpx2.Response(429, json=rate_limited_body(unrecoverable=True))]
    )
    client = sync_client(counter, retry=ENABLED, monkeypatch=monkeypatch)
    with pytest.raises(StreamRateLimitException):
        client.get("/api/v2/app")
    assert counter.calls == 1
    # unrecoverable 429 is never retried, so http.request.failed never fires.
    failed = [r for r in caplog.records if r.getMessage() == "http.request.failed"]
    assert len(failed) == 0


def test_transport_error_retried(monkeypatch, caplog):
    import logging

    logger = logging.getLogger("test.retry.sync.transport")
    caplog.set_level(logging.DEBUG, logger="test.retry.sync.transport")
    counter = Counter(
        [
            httpx2.ConnectError("reset"),
            httpx2.Response(200, json={}),
        ]
    )
    client = Stream(
        api_key="key",
        api_secret="secret",
        transport=httpx2.MockTransport(counter),
        retry=ENABLED,
        logger=logger,
    )
    monkeypatch.setattr("time.sleep", lambda _s: None)
    client.get("/api/v2/app")
    assert counter.calls == 2
    failed = [r for r in caplog.records if r.getMessage() == "http.request.failed"]
    assert len(failed) == 1
    assert failed[0].levelno == logging.DEBUG
    # Transport failures DO carry error.type (the closed transport-only enum).
    assert hasattr(failed[0], "error.type")


def test_exhaustion_surfaces_last_error(monkeypatch, caplog):
    import logging

    caplog.set_level(logging.DEBUG, logger="getstream")
    counter = Counter([httpx2.Response(429, json=rate_limited_body())] * 3)
    client = sync_client(counter, retry=ENABLED, monkeypatch=monkeypatch)
    with pytest.raises(StreamRateLimitException):
        client.get("/api/v2/app")
    assert counter.calls == 3
    # The 2 retried attempts log at DEBUG; the terminal (exhausting) 429 is
    # never logged as http.request.failed at all (unlike transport
    # exhaustion, see test_transport_exhaustion_logs_final_error) since its
    # response was already captured via http.response.received.
    failed = [r for r in caplog.records if r.getMessage() == "http.request.failed"]
    assert len(failed) == 2
    assert not any(r.levelno == logging.ERROR for r in failed)


def test_transport_exhaustion_logs_final_error(monkeypatch, caplog):
    import logging

    logger = logging.getLogger("test.retry.sync.exhaust")
    caplog.set_level(logging.DEBUG, logger="test.retry.sync.exhaust")
    counter = Counter([httpx2.ConnectError("reset")] * 3)
    client = Stream(
        api_key="key",
        api_secret="secret",
        transport=httpx2.MockTransport(counter),
        retry=ENABLED,
        logger=logger,
    )
    monkeypatch.setattr("time.sleep", lambda _s: None)
    with pytest.raises(StreamTransportException):
        client.get("/api/v2/app")
    assert counter.calls == 3
    failed = [r for r in caplog.records if r.getMessage() == "http.request.failed"]
    # 2 retried attempts at DEBUG, 1 final at ERROR.
    assert len(failed) == 3
    assert [r.levelno for r in failed] == [logging.DEBUG, logging.DEBUG, logging.ERROR]
    assert all(hasattr(r, "error.type") for r in failed)


def test_disabled_transport_failure_logs_identical_to_today(monkeypatch, caplog):
    """With retry disabled (default), logging must be unchanged: exactly one
    ERROR http.request.failed, no DEBUG retry-log noise."""
    import logging

    logger = logging.getLogger("test.retry.sync.disabled")
    caplog.set_level(logging.DEBUG, logger="test.retry.sync.disabled")
    counter = Counter([httpx2.ConnectError("reset")])
    client = Stream(
        api_key="key",
        api_secret="secret",
        transport=httpx2.MockTransport(counter),
        logger=logger,
    )
    with pytest.raises(StreamTransportException):
        client.get("/api/v2/app")
    failed = [r for r in caplog.records if r.getMessage() == "http.request.failed"]
    assert len(failed) == 1
    assert failed[0].levelno == logging.ERROR
    # Field content must match the pre-retry per-attempt failed log exactly
    # (this is the logging-fidelity regression the retry loop must not
    # reintroduce): method, path, non-empty endpoint name, error type/message,
    # and duration are all present.
    record = failed[0]
    assert record.getMessage() == "http.request.failed"
    assert getattr(record, "http.request.method") == "GET"
    assert getattr(record, "url.path") == "/api/v2/app"
    assert getattr(record, "stream.endpoint_name")
    assert getattr(record, "error.type")
    assert getattr(record, "error.message")
    assert isinstance(getattr(record, "duration_ms"), int)


def test_retry_after_honored(monkeypatch):
    """retry_after is honored end-to-end via client.get, and clamped to
    max_backoff (sync mirror of test_async_retry_after_honored)."""
    slept = []
    monkeypatch.setattr("time.sleep", slept.append)
    counter = Counter(
        [
            httpx2.Response(
                429, headers={"Retry-After": "5"}, json=rate_limited_body()
            ),
            httpx2.Response(200, json={}),
        ]
    )
    retry = RetryConfig(enabled=True, max_attempts=3, max_backoff=1.0)
    client = Stream(
        api_key="key",
        api_secret="secret",
        transport=httpx2.MockTransport(counter),
        retry=retry,
    )
    client.get("/api/v2/app")
    assert counter.calls == 2
    assert slept == [1.0]  # clamped from 5s to max_backoff=1.0


def test_delay_clamp_and_jitter_bounds():
    retry = RetryConfig(enabled=True, max_attempts=3, max_backoff=30.0)
    exc = StreamRateLimitException(status_code=429, retry_after=timedelta(seconds=600))
    assert _retry_delay(retry, exc, 0) == 30.0
    transport = StreamTransportException("timeout")
    for attempt in range(3):
        ceil = min(30.0, 2.0**attempt)
        for _ in range(50):
            assert 0 <= _retry_delay(retry, transport, attempt) <= ceil


def test_eligibility_matrix():
    retry = RetryConfig(enabled=True, max_attempts=3)
    transport = StreamTransportException("timeout")
    assert _retry_eligible(retry, transport, "GET", 0)
    assert _retry_eligible(retry, transport, "HEAD", 1)
    assert not _retry_eligible(retry, transport, "POST", 0)
    assert not _retry_eligible(retry, transport, "GET", 2)
    assert not _retry_eligible(None, transport, "GET", 0)
    assert not _retry_eligible(RetryConfig(), transport, "GET", 0)


def test_unrecoverable_not_eligible():
    retry = RetryConfig(enabled=True, max_attempts=3)
    rate_limited = StreamRateLimitException(status_code=429, unrecoverable=True)
    assert not _retry_eligible(retry, rate_limited, "GET", 0)


def test_retry_config_validation():
    with pytest.raises(ValueError):
        RetryConfig(max_attempts=0)
    with pytest.raises(ValueError):
        RetryConfig(max_backoff=-1.0)


# ── async ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_async_disabled_by_default_single_attempt(caplog):
    import logging

    caplog.set_level(logging.DEBUG, logger="getstream")
    counter = Counter([httpx2.Response(429, json=rate_limited_body())])
    client = async_client(counter)
    with pytest.raises(StreamRateLimitException):
        await client.get("/api/v2/app")
    assert counter.calls == 1
    # A single, non-retried 429 is never logged as http.request.failed.
    failed = [r for r in caplog.records if r.getMessage() == "http.request.failed"]
    assert len(failed) == 0
    await client.aclose()


@pytest.mark.asyncio
async def test_async_enabled_get_retries(monkeypatch, caplog):
    import logging

    logger = logging.getLogger("test.retry.async.enabled")
    caplog.set_level(logging.DEBUG, logger="test.retry.async.enabled")
    counter = Counter(
        [
            httpx2.Response(429, json=rate_limited_body()),
            httpx2.Response(200, json={}),
        ]
    )
    client = AsyncStream(
        api_key="key",
        api_secret="secret",
        transport=httpx2.MockTransport(counter),
        retry=ENABLED,
        logger=logger,
    )

    async def no_sleep(_s):
        return None

    monkeypatch.setattr("asyncio.sleep", no_sleep)
    await client.get("/api/v2/app")
    assert counter.calls == 2
    failed = [r for r in caplog.records if r.getMessage() == "http.request.failed"]
    assert len(failed) == 1
    assert failed[0].levelno == logging.DEBUG
    # Cross-SDK rule: a retried 429 must not carry error.type (transport-only enum).
    assert not hasattr(failed[0], "error.type")
    await client.aclose()


@pytest.mark.asyncio
async def test_async_post_never_retried(monkeypatch):
    counter = Counter([httpx2.Response(429, json=rate_limited_body())])
    client = async_client(counter, retry=ENABLED, monkeypatch=monkeypatch)
    with pytest.raises(StreamRateLimitException):
        await client.post("/api/v2/x", json={})
    assert counter.calls == 1
    await client.aclose()


@pytest.mark.asyncio
async def test_async_unrecoverable_never_retried(monkeypatch, caplog):
    import logging

    caplog.set_level(logging.DEBUG, logger="getstream")
    counter = Counter(
        [httpx2.Response(429, json=rate_limited_body(unrecoverable=True))]
    )
    client = async_client(counter, retry=ENABLED, monkeypatch=monkeypatch)
    with pytest.raises(StreamRateLimitException):
        await client.get("/api/v2/app")
    assert counter.calls == 1
    # unrecoverable 429 is never retried, so http.request.failed never fires.
    failed = [r for r in caplog.records if r.getMessage() == "http.request.failed"]
    assert len(failed) == 0
    await client.aclose()


@pytest.mark.asyncio
async def test_async_transport_error_retried(monkeypatch, caplog):
    import logging

    logger = logging.getLogger("test.retry.async.transport")
    caplog.set_level(logging.DEBUG, logger="test.retry.async.transport")
    counter = Counter(
        [
            httpx2.ConnectError("reset"),
            httpx2.Response(200, json={}),
        ]
    )
    client = AsyncStream(
        api_key="key",
        api_secret="secret",
        transport=httpx2.MockTransport(counter),
        retry=ENABLED,
        logger=logger,
    )

    async def no_sleep(_s):
        return None

    monkeypatch.setattr("asyncio.sleep", no_sleep)
    await client.get("/api/v2/app")
    assert counter.calls == 2
    failed = [r for r in caplog.records if r.getMessage() == "http.request.failed"]
    assert len(failed) == 1
    assert failed[0].levelno == logging.DEBUG
    # Transport failures DO carry error.type (the closed transport-only enum).
    assert hasattr(failed[0], "error.type")
    assert getattr(failed[0], "error.type") != "rate_limited"
    await client.aclose()


@pytest.mark.asyncio
async def test_async_exhaustion_surfaces_last_error(monkeypatch, caplog):
    import logging

    caplog.set_level(logging.DEBUG, logger="getstream")
    counter = Counter([httpx2.Response(429, json=rate_limited_body())] * 3)
    client = async_client(counter, retry=ENABLED, monkeypatch=monkeypatch)
    with pytest.raises(StreamRateLimitException):
        await client.get("/api/v2/app")
    assert counter.calls == 3
    # The 2 retried attempts log at DEBUG; the terminal (exhausting) 429 is
    # never logged as http.request.failed (its response was already
    # captured via http.response.received).
    failed = [r for r in caplog.records if r.getMessage() == "http.request.failed"]
    assert len(failed) == 2
    assert not any(r.levelno == logging.ERROR for r in failed)
    await client.aclose()


@pytest.mark.asyncio
async def test_async_retry_after_honored(monkeypatch):
    """retry_after honored on the async path too, and clamped to max_backoff."""
    slept = []

    async def capture_sleep(seconds):
        slept.append(seconds)

    monkeypatch.setattr("asyncio.sleep", capture_sleep)
    counter = Counter(
        [
            httpx2.Response(
                429, headers={"Retry-After": "5"}, json=rate_limited_body()
            ),
            httpx2.Response(200, json={}),
        ]
    )
    retry = RetryConfig(enabled=True, max_attempts=3, max_backoff=1.0)
    client = AsyncStream(
        api_key="key",
        api_secret="secret",
        transport=httpx2.MockTransport(counter),
        retry=retry,
    )
    await client.get("/api/v2/app")
    assert counter.calls == 2
    assert slept == [1.0]  # clamped from 5s to max_backoff=1.0
    await client.aclose()


# ── path parameters ─────────────────────────────────────────────────


class PathRecorder(Counter):
    def __init__(self, responses):
        super().__init__(responses)
        self.raw_paths = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.raw_paths.append(request.url.raw_path.decode().split("?")[0])
        return super().__call__(request)


def test_retry_does_not_re_encode_path_params(monkeypatch):
    """A retried GET sends the same URL path as the first attempt."""
    counter = PathRecorder(
        [
            httpx2.Response(429, json=rate_limited_body()),
            httpx2.Response(200, json={}),
        ]
    )
    client = sync_client(counter, retry=ENABLED, monkeypatch=monkeypatch)
    client.get("/api/v2/things/{thing_id}", path_params={"thing_id": "a b:c"})
    assert counter.raw_paths == [
        "/api/v2/things/a%20b%3Ac",
        "/api/v2/things/a%20b%3Ac",
    ]


@pytest.mark.asyncio
async def test_async_retry_does_not_re_encode_path_params(monkeypatch):
    counter = PathRecorder(
        [
            httpx2.Response(429, json=rate_limited_body()),
            httpx2.Response(200, json={}),
        ]
    )
    client = async_client(counter, retry=ENABLED, monkeypatch=monkeypatch)
    await client.get("/api/v2/things/{thing_id}", path_params={"thing_id": "a b:c"})
    assert counter.raw_paths == [
        "/api/v2/things/a%20b%3Ac",
        "/api/v2/things/a%20b%3Ac",
    ]
    await client.aclose()
