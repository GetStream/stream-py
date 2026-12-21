# Migration Guide: v8 → v9

v9 replaces the HTTP library httpx with httpx2. httpx up to 0.29.0 is affected by CVE-2026-142228, and no fixed httpx release exists. httpx2 is a fork of httpx with the same API under a different module name. This guide lists the changes that can break code written for stream-py 8.x.

```bash
pip install "getstream==9.*"
```

## Your own HTTP client or transport

Set `http_client=` to an `httpx2.Client` (`httpx2.AsyncClient` for `AsyncStream`). Set `transport=` to an httpx2 transport. If you set `http_client=` to an `httpx.Client`, the SDK raises `TypeError`.

```python
# v8
import httpx
client = Stream(api_key, api_secret, http_client=httpx.Client())

# v9
import httpx2
client = Stream(api_key, api_secret, http_client=httpx2.Client())
```

Tests that set a mock transport must use `httpx2.MockTransport`, `httpx2.Request` and `httpx2.Response`.

## Responses and exceptions

`StreamResponse` and the SDK exceptions contain an `httpx2.Response`. The `__cause__` of `StreamTransportException` is an httpx2 exception, for example `httpx2.ConnectError`. Change `isinstance` checks and type annotations from `httpx` to `httpx2`.

## Tools for httpx

Tools that patch or instrument httpx do not see the requests of the SDK. Examples are respx, pytest-httpx and opentelemetry-instrumentation-httpx. Use a tool that supports httpx2, or give the SDK an `httpx2.MockTransport` in tests.

## Logger name

httpx2 writes its log records to the logger `httpx2`. It does not write to the logger `httpx`. If you set the level of the `httpx` logger, set it for `httpx2` too.

```python
logging.getLogger("httpx2").setLevel(logging.WARNING)
```

## TLS certificates

httpx2 verifies TLS certificates with the certificate store of the operating system. httpx used the `certifi` bundle. Make sure that your system has a certificate store. For example, install the `ca-certificates` package in a container image.

To use the `certifi` bundle, set your own client as `http_client=`. The SDK then does not apply the settings for the connection pool and the connect timeout to the client. It sets the timeout of the client to `request_timeout` (30 seconds by default). `certifi` is not a dependency of `getstream`. Install `certifi` with this command: `pip install certifi`.

```python
import ssl

import certifi
import httpx2

verify = ssl.create_default_context(cafile=certifi.where())
client = Stream(api_key, api_secret, http_client=httpx2.Client(verify=verify))
```

## Python version

v9 requires Python 3.11 or later. httpx2 does not support Python 3.10.

## OpenAI Realtime extra

`getstream[openai-realtime]` requires `openai` 3.0.0 or later, because openai 3.x uses httpx2.
