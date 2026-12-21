def test_operation_name_decorator_sets_span_name():
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
        InMemorySpanExporter,
    )
    from getstream.common.telemetry import operation_name
    from getstream.base import BaseClient
    import httpx2

    exporter = InMemorySpanExporter()
    provider = trace.get_tracer_provider()
    if hasattr(provider, "add_span_processor"):
        provider.add_span_processor(SimpleSpanProcessor(exporter))
    else:
        tp = TracerProvider()
        tp.add_span_processor(SimpleSpanProcessor(exporter))
        trace.set_tracer_provider(tp)

    class Dummy(BaseClient):
        @operation_name("common.dummy_op")
        def do(self):
            return self.get("/ping")

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json={}, request=request)

    transport = httpx2.MockTransport(handler)
    c = Dummy(api_key="k", base_url="http://t", token="t", timeout=1.0)
    c.client = httpx2.Client(base_url=c.base_url, transport=transport)
    c.do()

    spans = exporter.get_finished_spans()
    assert spans and spans[-1].name == "common.dummy_op"
