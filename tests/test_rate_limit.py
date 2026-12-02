import httpx
import pytest

from getstream.rate_limit import extract_rate_limit


def _response(limit="10", remaining="5", reset="1700000000"):
    return httpx.Response(
        200,
        headers={
            "x-ratelimit-limit": limit,
            "x-ratelimit-remaining": remaining,
            "x-ratelimit-reset": reset,
        },
    )


class TestExtractRateLimit:
    def test_parses_valid_headers(self):
        info = extract_rate_limit(_response(limit="10, 10", remaining="0"))
        assert info is not None
        assert (info.limit, info.remaining) == (10, 0)
        assert int(info.reset.timestamp()) == 1700000000

    @pytest.mark.parametrize(
        "headers",
        [
            {"limit": ","},
            {"remaining": "abc"},
            {"reset": ", ,"},
            {"reset": "inf"},
            {"reset": "1e400"},
            {"reset": "99999999999999999"},
        ],
    )
    def test_malformed_headers_return_none(self, headers):
        assert extract_rate_limit(_response(**headers)) is None
