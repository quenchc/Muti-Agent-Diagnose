import asyncio
import json
import random
import re
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import AsyncExitStack
from dataclasses import dataclass
from typing import Literal, Protocol

import httpx2
from pydantic import BaseModel, ValidationError

from app.modules.models.ledger import MODEL_ID, CallScope, DispatchBlocked, PostgresLedger, Usage

API_URL = "https://api.deepseek.com"
BACKOFF = (2, 8)
RESPONSE_TIMEOUT = 120
STREAM_FIRST_TIMEOUT = 30
STREAM_IDLE_TIMEOUT = 60
HTTP_ERRORS = {
    400: "bad_request",
    401: "authentication",
    402: "insufficient_balance",
    403: "permission",
    404: "model_configuration",
    422: "invalid_parameters",
    429: "rate_limit",
    500: "server_error",
    502: "server_error",
    503: "server_error",
    504: "timeout",
}
PROVIDER_ERRORS = {
    "content_filter": "content_safety",
    "content_policy_violation": "content_safety",
    "safety_check_failed": "content_safety",
    "insufficient_balance": "insufficient_balance",
    "model_not_found": "model_configuration",
    "permission_denied": "permission",
    "server_error": "server_error",
    "rate_limit_exceeded": "rate_limit",
    "timeout": "timeout",
    "request_timeout": "timeout",
}
RETRYABLE = {"connection", "timeout", "rate_limit", "server_error", "structured_output"}
TERMINAL_EVENTS = {"response.completed", "response.incomplete", "response.failed"}


class AttemptLedger(Protocol):
    def dispatch(self, scope: CallScope, attempt: int, input_ceiling: int, output_ceiling: int): ...

    def record(
        self,
        scope: CallScope,
        attempt: int,
        *,
        usage: Usage | None,
        response_id: str | None,
        error_kind: str | None,
        retryable: bool,
    ): ...


class GatewayError(RuntimeError):
    def __init__(self, kind: str, http_status: int | None = None):
        super().__init__(kind if http_status is None else f"{kind} (HTTP {http_status})")
        self.kind = kind
        self.http_status = http_status
        self.retryable = kind in RETRYABLE


@dataclass(frozen=True)
class Message:
    role: Literal["system", "developer", "user", "assistant"]
    text: str

    def as_input(self):
        return {"type": "message", "role": self.role, "content": self.text}


@dataclass(frozen=True)
class FunctionTool:
    name: str
    description: str
    parameters: type[BaseModel]

    def as_tool(self):
        return {
            "type": "function",
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters.model_json_schema(),
        }


@dataclass(frozen=True)
class ToolCall:
    name: str
    call_id: str
    arguments: BaseModel
    raw_arguments: str | dict

    def as_input(self):
        return {
            "type": "function_call",
            "name": self.name,
            "call_id": self.call_id,
            "arguments": self.raw_arguments,
        }


@dataclass(frozen=True)
class ToolOutput:
    call_id: str
    output: str

    def as_input(self):
        return {"type": "function_call_output", "call_id": self.call_id, "output": self.output}


@dataclass(frozen=True)
class ModelResponse:
    response_id: str
    text: str
    tool_calls: tuple[ToolCall, ...]
    structured: BaseModel | None
    usage: Usage | None


@dataclass
class Receipt:
    response_id: str | None = None
    usage: Usage | None = None

    def update(self, response: dict):
        response_id = response.get("id")
        if isinstance(response_id, str) and response_id:
            self.response_id = response_id
        usage = response.get("usage")
        if not isinstance(usage, dict):
            return
        details = usage.get("input_tokens_details")
        cached = details.get("cached_tokens") if isinstance(details, dict) else None
        input_tokens = usage.get("input_tokens")
        output_tokens = usage.get("output_tokens")
        if (
            type(input_tokens) is int
            and type(cached) is int
            and type(output_tokens) is int
            and 0 <= cached <= input_tokens
            and output_tokens >= 0
        ):
            self.usage = Usage(input_tokens, cached, output_tokens)


def _object(value) -> dict:
    if not isinstance(value, dict):
        raise GatewayError("protocol")
    return value


def _objects(value) -> list[dict]:
    if not isinstance(value, list):
        raise GatewayError("protocol")
    return [_object(item) for item in value]


def _provider_kind(data, default: str) -> str:
    code = data.get("code") if isinstance(data, dict) else None
    return PROVIDER_ERRORS.get(code, default) if isinstance(code, str) else default


def _checked_body(response: httpx2.Response) -> dict:
    if not response.is_success:
        status = response.status_code
        kind = HTTP_ERRORS.get(status, "http_error")
        try:
            error = response.json()
        except ValueError:
            error = None
        if isinstance(error, dict) and _provider_kind(error.get("error"), kind) == "content_safety":
            kind = "content_safety"
        raise GatewayError(kind, status)
    try:
        return _object(response.json())
    except ValueError:
        raise GatewayError("protocol") from None


def _parse_tool(item: dict, tools: dict[str, FunctionTool]) -> ToolCall:
    name, call_id, arguments = item.get("name"), item.get("call_id"), item.get("arguments")
    if not isinstance(name, str) or name not in tools:
        raise GatewayError("structured_output")
    if not isinstance(call_id, str) or not call_id or not isinstance(arguments, (str, dict)):
        raise GatewayError("structured_output")
    parameters = tools[name].parameters
    try:
        if isinstance(arguments, str):
            validated = parameters.model_validate_json(arguments, strict=True, extra="forbid")
        else:
            validated = parameters.model_validate(arguments, strict=True, extra="forbid")
    except ValidationError:
        raise GatewayError("structured_output") from None
    return ToolCall(name, call_id, validated, arguments)


def _parse_response(
    response: dict,
    receipt: Receipt,
    tools: dict[str, FunctionTool],
    schema: type[BaseModel] | None,
) -> ModelResponse:
    if response.get("model") != MODEL_ID:
        raise GatewayError("model_configuration")
    status = response.get("status")
    if status == "failed":
        raise GatewayError(_provider_kind(response.get("error"), "provider_failure"))
    if status == "incomplete":
        details = response.get("incomplete_details") or {}
        if _object(details).get("reason") == "content_filter":
            raise GatewayError("content_safety")
        raise GatewayError("output_incomplete")
    if status != "completed" or receipt.response_id is None:
        raise GatewayError("protocol")

    text = []
    calls = []
    for item in _objects(response.get("output")):
        if item.get("type") == "message":
            for part in _objects(item.get("content")):
                if part.get("type") == "refusal":
                    raise GatewayError("content_safety")
                if part.get("type") == "output_text" and isinstance(part.get("text"), str):
                    text.append(part["text"])
        elif item.get("type") == "function_call":
            calls.append(_parse_tool(item, tools))
    if len({call.call_id for call in calls}) != len(calls):
        raise GatewayError("structured_output")
    content = "".join(text)
    structured = None
    if schema is not None and not calls:
        try:
            structured = schema.model_validate_json(content, strict=True, extra="forbid")
        except ValidationError:
            raise GatewayError("structured_output") from None
    elif not content and not calls:
        raise GatewayError("protocol")
    return ModelResponse(receipt.response_id, content, tuple(calls), structured, receipt.usage)


async def _sse_data(response: httpx2.Response) -> AsyncIterator[dict]:
    parts = []
    async for line in response.aiter_lines():
        if line.startswith("data:"):
            parts.append(line[5:].removeprefix(" "))
        elif not line and parts:
            try:
                yield _object(json.loads("\n".join(parts)))
            except ValueError:
                raise GatewayError("protocol") from None
            parts.clear()


class DeepSeekGateway:
    def __init__(self, api_key: str, ledger: AttemptLedger, client: httpx2.AsyncClient):
        if not api_key.strip() or not api_key.isascii() or any(ch.isspace() for ch in api_key):
            raise GatewayError("authentication")
        self._headers = {"Authorization": f"Bearer {api_key}"}
        self._ledger = ledger
        self._client = client

    async def list_models(self) -> list[dict]:
        try:
            async with asyncio.timeout(30):
                response = await self._client.get(
                    f"{API_URL}/models",
                    headers=self._headers,
                    follow_redirects=False,
                    timeout=None,
                )
        except (httpx2.TimeoutException, TimeoutError):
            raise GatewayError("timeout") from None
        except httpx2.TransportError:
            raise GatewayError("connection") from None
        return _objects(_checked_body(response).get("data"))

    async def respond(
        self,
        scope: CallScope,
        input: str | Sequence[Message | ToolCall | ToolOutput],
        *,
        max_output_tokens: int,
        tools: Sequence[FunctionTool] = (),
        tool_choice: str | None = None,
        schema: type[BaseModel] | None = None,
        on_delta: Callable[[int, str], None] | None = None,
        durable: bool = False,
        on_retry: Callable[[int, str], None] | None = None,
    ) -> ModelResponse:
        """Use a stable scope in durable mode to resume a structured call across workers."""
        ledger = self._ledger
        if durable and (not isinstance(ledger, PostgresLedger) or schema is None or tools):
            raise GatewayError("model_configuration")
        tools_by_name = {tool.name: tool for tool in tools}
        if len(tools_by_name) != len(tools) or any(
            not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", name) for name in tools_by_name
        ):
            raise GatewayError("model_configuration")
        if not 1 <= max_output_tokens <= 393_216:
            raise GatewayError("model_configuration")
        payload = {
            "model": MODEL_ID,
            "input": input if isinstance(input, str) else [item.as_input() for item in input],
            "reasoning": {"effort": "none"},
            "max_output_tokens": max_output_tokens,
            "stream": on_delta is not None,
        }
        if tools:
            payload["tools"] = [tool.as_tool() for tool in tools]
        if tool_choice is not None:
            if tool_choice not in tools_by_name:
                raise GatewayError("model_configuration")
            payload["tool_choice"] = {"type": "function", "name": tool_choice}
        if schema is not None:
            payload["text"] = {
                "format": {
                    "type": "json_schema",
                    "name": schema.__name__,
                    "schema": schema.model_json_schema(),
                }
            }
        input_ceiling = len(json.dumps(payload, ensure_ascii=False).encode("utf-8")) + 1024
        if input_ceiling + max_output_tokens > 1_048_576:
            raise GatewayError("model_configuration")

        first_attempt = 1
        max_attempts = len(BACKOFF) + 1
        retry_delay = None
        retry_reason = None
        if durable:
            previous = await asyncio.to_thread(ledger.latest_attempt, scope)
            if previous is not None:
                if previous.outcome == "success" and previous.structured_result is not None:
                    text = json.dumps(previous.structured_result, ensure_ascii=False)
                    try:
                        structured = schema.model_validate_json(text, strict=True, extra="forbid")
                    except ValidationError:
                        raise GatewayError("structured_output") from None
                    return ModelResponse(previous.response_id, text, (), structured, previous.usage)
                if previous.status == "unknown" or previous.outcome in {None, "success"}:
                    raise DispatchBlocked(f"attempt_already_registered:{previous.status}")
                if not previous.retryable or previous.attempt >= max_attempts:
                    raise GatewayError(previous.outcome)
                first_attempt = previous.attempt + 1
                retry_delay = previous.retry_delay
                retry_reason = previous.outcome

        options = {"durable": True} if durable else {}
        for attempt in range(first_attempt, max_attempts + 1):
            if retry_reason is not None:
                if on_retry is not None:
                    on_retry(attempt, retry_reason)
                if retry_delay is None:
                    retry_delay = BACKOFF[attempt - 2] + random.uniform(0, 1)
                await asyncio.sleep(retry_delay)
            await asyncio.to_thread(
                ledger.dispatch,
                scope,
                attempt,
                input_ceiling,
                max_output_tokens,
                **options,
            )
            receipt = Receipt()
            try:
                response = await self._request(payload, receipt, attempt, on_delta)
                result = _parse_response(response, receipt, tools_by_name, schema)
            except GatewayError as error:
                will_retry = error.retryable and attempt < max_attempts
                retry_delay = BACKOFF[attempt - 1] + random.uniform(0, 1) if will_retry else None
                await self._record(
                    scope,
                    attempt,
                    receipt,
                    error,
                    durable=durable,
                    retry_after=retry_delay,
                )
                if not will_retry:
                    raise
                retry_reason = error.kind
            else:
                await self._record(
                    scope,
                    attempt,
                    receipt,
                    None,
                    durable=durable,
                    structured=result.structured,
                )
                return result
        raise AssertionError("retry loop must return or raise")

    async def _record(
        self,
        scope: CallScope,
        attempt: int,
        receipt: Receipt,
        error: GatewayError | None,
        *,
        durable: bool,
        retry_after: float | None = None,
        structured: BaseModel | None = None,
    ):
        options = {}
        if durable:
            options = {
                "durable": True,
                "retry_after": retry_after,
                "structured_result": (
                    structured.model_dump(mode="json", by_alias=True, round_trip=True)
                    if structured is not None
                    else None
                ),
            }
        await asyncio.to_thread(
            self._ledger.record,
            scope,
            attempt,
            usage=receipt.usage,
            response_id=receipt.response_id,
            error_kind=error.kind if error else None,
            retryable=error.retryable if error else False,
            **options,
        )

    async def _request(self, payload: dict, receipt: Receipt, attempt: int, on_delta):
        try:
            if on_delta is not None:
                return await self._stream(payload, receipt, attempt, on_delta)
            async with asyncio.timeout(RESPONSE_TIMEOUT):
                response = await self._client.post(
                    f"{API_URL}/responses",
                    json=payload,
                    headers=self._headers,
                    follow_redirects=False,
                    timeout=None,
                )
            body = _checked_body(response)
            receipt.update(body)
            return body
        except (httpx2.TimeoutException, TimeoutError):
            raise GatewayError("timeout") from None
        except httpx2.TransportError:
            raise GatewayError("connection") from None

    async def _stream(self, payload: dict, receipt: Receipt, attempt: int, on_delta):
        async with AsyncExitStack() as stack:
            async with asyncio.timeout(STREAM_FIRST_TIMEOUT):
                response = await stack.enter_async_context(
                    self._client.stream(
                        "POST",
                        f"{API_URL}/responses",
                        json=payload,
                        headers=self._headers,
                        follow_redirects=False,
                        timeout=None,
                    )
                )
                if not response.is_success:
                    await response.aread()
                    _checked_body(response)
                if response.headers.get("Content-Type", "").split(";")[0] != "text/event-stream":
                    raise GatewayError("protocol")
                events = _sse_data(response)
                stack.push_async_callback(events.aclose)
                event = await anext(events, None)
            while event is not None:
                kind = event.get("type")
                if isinstance(kind, str) and kind in TERMINAL_EVENTS:
                    body = _object(event.get("response"))
                    receipt.update(body)
                    if kind != f"response.{body.get('status')}":
                        raise GatewayError("protocol")
                    return body
                if kind == "response.created":
                    response_id = _object(event.get("response")).get("id")
                    if isinstance(response_id, str) and response_id:
                        receipt.response_id = response_id
                if kind == "response.output_text.delta" and isinstance(event.get("delta"), str):
                    try:
                        on_delta(attempt, event["delta"])
                    except Exception:
                        raise GatewayError("stream_consumer") from None
                async with asyncio.timeout(STREAM_IDLE_TIMEOUT):
                    event = await anext(events, None)
        raise GatewayError("connection")
