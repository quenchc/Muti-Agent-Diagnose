import asyncio
import json
from uuid import UUID

import httpx2
import pytest
from pydantic import BaseModel, ConfigDict

from app.modules.models import deepseek
from app.modules.models.deepseek import DeepSeekGateway, FunctionTool, GatewayError, ToolOutput
from app.modules.models.ledger import CallScope, Usage

SCOPE = CallScope(UUID(int=1), "test-diagnosis", "diagnosis")


class Code(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: str


class RecordingLedger:
    def __init__(self):
        self.dispatched = []
        self.receipts = []

    def dispatch(self, scope, attempt, input_ceiling, output_ceiling):
        self.dispatched.append(attempt)

    def record(self, scope, attempt, **receipt):
        self.receipts.append((attempt, receipt))


def completed(*items, status="completed", **fields):
    return {
        "id": "response-1",
        "model": "deepseek-flash",
        "status": status,
        "output": list(items),
        "usage": {
            "input_tokens": 17,
            "output_tokens": 6,
            "input_tokens_details": {"cached_tokens": 3},
        },
        **fields,
    }


def message(text):
    return {"type": "message", "content": [{"type": "output_text", "text": text}]}


def run_gateway(handler, ledger, *args, **kwargs):
    async def run():
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
            gateway = DeepSeekGateway("test-key", ledger, client)
            return await gateway.respond(SCOPE, *args, max_output_tokens=64, **kwargs)

    return asyncio.run(run())


def test_structured_output_uses_the_canonical_responses_format():
    ledger = RecordingLedger()

    def handler(request):
        data = json.loads(request.content)
        assert str(request.url) == "https://api.deepseek.com/responses"
        assert request.headers["Authorization"] == "Bearer test-key"
        assert data["model"] == "deepseek-flash"
        assert data["text"]["format"]["type"] == "json_schema"
        assert data["text"]["format"]["schema"]["required"] == ["code"]
        assert ledger.dispatched == [1]
        return httpx2.Response(200, json=completed(message('{"code":"A01"}')))

    result = run_gateway(handler, ledger, "Return a code", schema=Code)

    assert result.structured == Code(code="A01")
    assert ledger.receipts[0][1]["usage"] == Usage(17, 3, 6)


def test_tool_arguments_are_validated_and_can_be_paired_with_the_tool_output():
    tool_call = {
        "type": "function_call",
        "name": "sample_code",
        "call_id": "call-1",
        "arguments": '{"code":"A01"}',
    }

    def handler(request):
        body = json.loads(request.content)
        assert body["tools"][0]["name"] == "sample_code"
        assert body["tools"][0]["type"] == "function"
        if isinstance(body["input"], list):
            tool_request, tool_output = body["input"]
            assert tool_request["call_id"] == tool_output["call_id"] == "call-1"
            assert tool_output == {
                "type": "function_call_output",
                "call_id": "call-1",
                "output": "Synthetic result",
            }
            return httpx2.Response(200, json=completed(message("Received")))
        return httpx2.Response(200, json=completed(tool_call))

    tools = (FunctionTool("sample_code", "Return a sample code", Code),)
    first = run_gateway(handler, RecordingLedger(), "Check A01", tools=tools)
    assert first.tool_calls[0].arguments == Code(code="A01")
    continuation = [first.tool_calls[0], ToolOutput("call-1", "Synthetic result")]
    assert run_gateway(handler, RecordingLedger(), continuation, tools=tools).text == "Received"


def test_stream_delivers_text_and_records_only_terminal_usage():
    ledger = RecordingLedger()
    updates = []
    delta = {"type": "response.output_text.delta", "delta": "hello"}
    terminal = {"type": "response.completed", "response": completed(message("hello"))}
    body = ": keepalive\n\nevent: response.output_text.delta\n"
    body += f"data: {json.dumps(delta)}\n\nevent: response.completed\n"
    body += f"data: {json.dumps(terminal)}\n\n"

    def handler(request):
        assert json.loads(request.content)["stream"] is True
        return httpx2.Response(200, headers={"Content-Type": "text/event-stream"}, text=body)

    result = run_gateway(
        handler, ledger, "Say hello", on_delta=lambda *update: updates.append(update)
    )

    assert updates == [(1, "hello")]
    assert result.text == "hello"
    assert [(attempt, data["usage"]) for attempt, data in ledger.receipts] == [(1, Usage(17, 3, 6))]


@pytest.mark.parametrize("code", [400, 401, 402, 403, 404, 408, 422, 501])
def test_permanent_http_error_does_not_retry(code):
    ledger = RecordingLedger()
    with pytest.raises(GatewayError) as error:
        run_gateway(lambda _: httpx2.Response(code), ledger, "Synthetic request")
    assert error.value.http_status == code
    assert not error.value.retryable
    assert ledger.dispatched == [1]


@pytest.mark.parametrize("code", [429, 500, 502, 503, 504])
def test_transient_http_errors_share_the_three_attempt_limit(monkeypatch, code):
    monkeypatch.setattr(deepseek, "BACKOFF", (0, 0))
    monkeypatch.setattr(deepseek.random, "uniform", lambda *_: 0)
    ledger = RecordingLedger()
    with pytest.raises(GatewayError) as error:
        run_gateway(lambda _: httpx2.Response(code), ledger, "Synthetic request")
    assert error.value.retryable
    assert ledger.dispatched == [1, 2, 3]


def test_connection_timeout_and_structure_failure_share_the_same_retry_budget(monkeypatch):
    ledger = RecordingLedger()
    monkeypatch.setattr(deepseek, "BACKOFF", (0, 0))
    monkeypatch.setattr(deepseek.random, "uniform", lambda *_: 0)

    def handler(_):
        if ledger.dispatched == [1]:
            raise httpx2.ReadTimeout("timeout")
        return httpx2.Response(200, json=completed(message('{"code":17}')))

    with pytest.raises(GatewayError, match="structured_output"):
        run_gateway(handler, ledger, "Return a code", schema=Code)
    assert [data["error_kind"] for _, data in ledger.receipts] == [
        "timeout",
        "structured_output",
        "structured_output",
    ]
    assert ledger.receipts[1][1]["usage"] == Usage(17, 3, 6)


@pytest.mark.parametrize(
    "response",
    [
        completed(status="incomplete", incomplete_details={"reason": "content_filter"}),
        completed({"type": "message", "content": [{"type": "refusal", "refusal": "blocked"}]}),
    ],
)
def test_content_rejection_never_retries_and_retains_usage(response):
    ledger = RecordingLedger()
    with pytest.raises(GatewayError, match="content_safety"):
        run_gateway(lambda _: httpx2.Response(200, json=response), ledger, "Synthetic request")
    assert ledger.dispatched == [1]
    assert ledger.receipts[0][1]["usage"] == Usage(17, 3, 6)


def test_unexpected_model_does_not_fall_back():
    ledger = RecordingLedger()
    other_model = completed(message("Other")) | {"model": "deepseek-v4-pro"}
    with pytest.raises(GatewayError, match="model_configuration"):
        run_gateway(lambda _: httpx2.Response(200, json=other_model), ledger, "Synthetic request")
    assert ledger.dispatched == [1]


@pytest.mark.parametrize("phase", ["first", "idle"])
def test_keepalive_comments_do_not_reset_stream_deadlines(monkeypatch, phase):
    ledger = RecordingLedger()
    monkeypatch.setattr(deepseek, "BACKOFF", ())
    monkeypatch.setattr(deepseek, "STREAM_FIRST_TIMEOUT", 0.05 if phase == "first" else 1)
    monkeypatch.setattr(deepseek, "STREAM_IDLE_TIMEOUT", 0.05)

    class Keepalive(httpx2.AsyncByteStream):
        async def __aiter__(self):
            if phase == "idle":
                event = {"type": "response.created", "response": {"id": "pending-1"}}
                yield f"data: {json.dumps(event)}\n\n".encode()
            for _ in range(100):
                yield b": keepalive\n\n"
                await asyncio.sleep(0.01)

    response = httpx2.Response(
        200, headers={"Content-Type": "text/event-stream"}, stream=Keepalive()
    )
    with pytest.raises(GatewayError, match="timeout"):
        run_gateway(lambda _: response, ledger, "Synthetic request", on_delta=lambda *_: None)
    assert ledger.receipts[0][1]["response_id"] == ("pending-1" if phase == "idle" else None)


def test_interrupted_stream_labels_replayed_deltas_as_a_new_attempt(monkeypatch):
    ledger = RecordingLedger()
    updates = []
    monkeypatch.setattr(deepseek, "BACKOFF", (0, 0))
    monkeypatch.setattr(deepseek.random, "uniform", lambda *_: 0)

    def handler(_):
        first = ledger.dispatched == [1]
        delta = {"type": "response.output_text.delta", "delta": "fragment" if first else "complete"}
        terminal = {"type": "response.completed", "response": completed(message("complete"))}
        body = f"data: {json.dumps(delta)}\n\n"
        if not first:
            body += f"data: {json.dumps(terminal)}\n\n"
        return httpx2.Response(200, headers={"Content-Type": "text/event-stream"}, text=body)

    result = run_gateway(
        handler, ledger, "Synthetic request", on_delta=lambda *u: updates.append(u)
    )
    assert result.text == "complete"
    assert updates == [(1, "fragment"), (2, "complete")]
    assert [receipt["error_kind"] for _, receipt in ledger.receipts] == ["connection", None]
