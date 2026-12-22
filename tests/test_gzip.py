"""Tests for gzip request/response support."""

from __future__ import annotations

import gzip
import json

import httpx2
import pytest

from getstream import AsyncStream, Stream
from getstream.exceptions import StreamTransportException


def _capture_transport():
    """A MockTransport that records every outgoing request and returns 200 {}."""
    captured: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        captured.append(request)
        return httpx2.Response(200, json={}, request=request)

    return httpx2.MockTransport(handler), captured


def _gzip_response_transport(payload: dict):
    """A MockTransport that returns the given payload gzip-encoded.

    Sets ``Content-Encoding: gzip`` so httpx2 transparently decompresses on read.
    """
    body = gzip.compress(json.dumps(payload).encode("utf-8"))

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200,
            content=body,
            headers={
                "Content-Encoding": "gzip",
                "Content-Type": "application/json",
            },
            request=request,
        )

    return httpx2.MockTransport(handler)


# ── Accept-Encoding request header ───────────────────────────────────


class TestAcceptEncodingHeaderSync:
    def test_sync_default_client_sends_accept_encoding_gzip(self):
        transport, captured = _capture_transport()
        client = Stream(
            api_key="k",
            api_secret="s",
            base_url="http://test",
            transport=transport,
        )
        client.get_app()

        assert len(captured) == 1
        accept_encoding = captured[0].headers.get("accept-encoding", "")
        assert "gzip" in accept_encoding.lower(), (
            f"expected 'gzip' in Accept-Encoding, got {accept_encoding!r}"
        )


@pytest.mark.asyncio
class TestAcceptEncodingHeaderAsync:
    async def test_async_default_client_sends_accept_encoding_gzip(self):
        transport, captured = _capture_transport()
        client = AsyncStream(
            api_key="k",
            api_secret="s",
            base_url="http://test",
            transport=transport,
        )
        await client.get_app()

        assert len(captured) == 1
        accept_encoding = captured[0].headers.get("accept-encoding", "")
        assert "gzip" in accept_encoding.lower(), (
            f"expected 'gzip' in Accept-Encoding, got {accept_encoding!r}"
        )


# ── Gzip response decoding (httpx2 transparently decompresses) ───────


class TestGzipResponseDecodingSync:
    def test_sync_client_decodes_gzip_response_body(self):
        expected = {"hello": "world", "n": 42}
        transport = _gzip_response_transport(expected)
        client = Stream(
            api_key="k",
            api_secret="s",
            base_url="http://test",
            transport=transport,
        )

        # Use the underlying httpx2 client directly so the assertion targets
        # response decoding rather than any specific dataclass-json model.
        resp = client.client.get("/api/v2/app")
        assert resp.status_code == 200
        assert resp.json() == expected


@pytest.mark.asyncio
class TestGzipResponseDecodingAsync:
    async def test_async_client_decodes_gzip_response_body(self):
        expected = {"hello": "world", "n": 42}
        transport = _gzip_response_transport(expected)
        client = AsyncStream(
            api_key="k",
            api_secret="s",
            base_url="http://test",
            transport=transport,
        )

        resp = await client.client.get("/api/v2/app")
        assert resp.status_code == 200
        assert resp.json() == expected


class TestStackedContentEncoding:
    """CVE-2026-142228: more than 5 stacked encodings must not be decoded."""

    @pytest.fixture
    def six_layer_transport(self) -> httpx2.MockTransport:
        body = json.dumps({"duration": "1ms"}).encode("utf-8")
        for _ in range(6):
            body = gzip.compress(body)

        def handler(request: httpx2.Request) -> httpx2.Response:
            return httpx2.Response(
                200,
                content=body,
                headers={
                    "Content-Encoding": ", ".join(["gzip"] * 6),
                    "Content-Type": "application/json",
                },
                request=request,
            )

        return httpx2.MockTransport(handler)

    def test_sync_rejects_six_encodings(
        self, six_layer_transport: httpx2.MockTransport
    ) -> None:
        client = Stream(
            api_key="k",
            api_secret="s",
            base_url="http://test",
            transport=six_layer_transport,
        )
        with pytest.raises(StreamTransportException) as exc_info:
            client.get_app()
        assert isinstance(exc_info.value.__cause__, httpx2.DecodingError)
        assert "more than 5 content encodings" in str(exc_info.value)

    async def test_async_rejects_six_encodings(
        self, six_layer_transport: httpx2.MockTransport
    ) -> None:
        client = AsyncStream(
            api_key="k",
            api_secret="s",
            base_url="http://test",
            transport=six_layer_transport,
        )
        with pytest.raises(StreamTransportException) as exc_info:
            await client.get_app()
        assert isinstance(exc_info.value.__cause__, httpx2.DecodingError)
        assert "more than 5 content encodings" in str(exc_info.value)


# ── Escape hatch is NOT modified by the SDK (regression guard) ───────


class TestEscapeHatchUntouched:
    def test_sync_user_provided_clients_accept_encoding_is_not_overwritten(self):
        """When the user passes their own httpx2.Client with an explicit
        Accept-Encoding, the SDK must not overwrite it. The user owns that
        client and its transport-level headers."""
        transport, captured = _capture_transport()
        # User explicitly opts out of gzip via identity encoding
        custom = httpx2.Client(
            transport=transport,
            headers={"Accept-Encoding": "identity"},
        )
        client = Stream(
            api_key="k",
            api_secret="s",
            base_url="http://test",
            http_client=custom,
        )
        client.get_app()

        assert len(captured) == 1
        accept_encoding = captured[0].headers.get("accept-encoding", "")
        # The SDK must not have replaced the user's choice with 'gzip' only.
        assert accept_encoding.lower() == "identity", (
            f"SDK overwrote a user-provided client's Accept-Encoding; "
            f"got {accept_encoding!r}, expected 'identity'"
        )
