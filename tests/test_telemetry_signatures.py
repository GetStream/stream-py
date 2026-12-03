"""The telemetry decorators must not erase the signatures of the methods they wrap.

Without functools.wraps every decorated method reports (*args, **kwargs), which breaks
help(), IDE parameter hints, and anything doing runtime signature introspection.
"""

import inspect

import pytest

from getstream.chat.channel import Channel
from getstream.chat.rest_client import ChatRestClient
from getstream.common.telemetry import (
    attach_call_cid,
    attach_call_cid_async,
    attach_channel_cid,
    attach_channel_cid_async,
    operation_name,
    with_span,
)
from getstream.video.async_call import Call


@pytest.mark.parametrize(
    "method,name,param",
    [
        (ChatRestClient.query_channels, "query_channels", "filter_conditions"),
        (Channel.delete, "delete", "hard_delete"),
        (Call.get, "get", "members_limit"),
    ],
)
def test_decorated_methods_keep_their_signature(method, name, param):
    assert method.__name__ == name
    assert param in inspect.signature(method).parameters


@pytest.mark.parametrize(
    "decorator",
    [
        attach_call_cid,
        attach_call_cid_async,
        attach_channel_cid,
        attach_channel_cid_async,
        with_span("span"),
        operation_name("op"),
    ],
)
def test_decorators_preserve_metadata(decorator):
    def target(self, limit: int = 0) -> str:
        """Docstring."""
        return ""

    wrapped = decorator(target)
    assert wrapped.__name__ == "target"
    assert wrapped.__doc__ == "Docstring."
    assert list(inspect.signature(wrapped).parameters) == ["self", "limit"]
