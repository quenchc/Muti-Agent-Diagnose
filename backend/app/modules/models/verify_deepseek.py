import argparse
import asyncio
import getpass
import os
import sys
from contextlib import nullcontext
from uuid import uuid4

import httpx2
import psycopg
from pydantic import BaseModel, ConfigDict

from app.modules.models.deepseek import (
    DeepSeekGateway,
    FunctionTool,
    Message,
    ToolOutput,
)
from app.modules.models.ledger import MODEL_ID, CallScope, PostgresLedger
from app.modules.operations.maintenance import require_writer


class SampleCode(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: str


def _scope() -> CallScope:
    call_id = uuid4()
    return CallScope(call_id, f"m01-b2-probe:{call_id}", "question")


async def _verify(api_key: str, live: bool):
    async with httpx2.AsyncClient(trust_env=False) as client:
        gateway = DeepSeekGateway(api_key, PostgresLedger(), client)
        models = await gateway.list_models()
        if not any(model.get("id") == MODEL_ID for model in models):
            raise RuntimeError("Canonical model ID missing from GET /models")
        print(f"GET /models advertised {MODEL_ID}")
        if not live:
            return

        prompt = Message("user", "Call sample_code with code A01, then report the tool result.")
        tools = (FunctionTool("sample_code", "Look up a synthetic sample code", SampleCode),)
        first = await gateway.respond(
            _scope(),
            [prompt],
            max_output_tokens=128,
            tools=tools,
            tool_choice="sample_code",
        )
        if len(first.tool_calls) != 1 or first.tool_calls[0].arguments != SampleCode(code="A01"):
            raise RuntimeError("Unexpected synthetic tool call")
        call = first.tool_calls[0]
        continuation = [prompt, call, ToolOutput(call.call_id, "Sample exists")]
        next_turn = await gateway.respond(
            _scope(), continuation, max_output_tokens=128, tools=tools
        )
        if not next_turn.text or next_turn.tool_calls:
            raise RuntimeError("Tool continuation did not return final text")
        print("Function tool and stateless continuation verified")

        result = await gateway.respond(
            _scope(),
            "Return code A01 in the requested schema.",
            max_output_tokens=128,
            schema=SampleCode,
        )
        if result.structured != SampleCode(code="A01"):
            raise RuntimeError("Unexpected structured output")
        print("JSON Schema output verified")

        updates: list[tuple[int, str]] = []
        response = await gateway.respond(
            _scope(),
            "Reply with the single word hello.",
            max_output_tokens=64,
            on_delta=lambda attempt, text: updates.append((attempt, text)),
        )
        if not updates or not response.text or response.usage is None:
            raise RuntimeError("Stream omitted text deltas, final text or usage")
        print("SSE deltas, terminal response and usage verified")


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify DeepSeek's canonical API model")
    parser.add_argument("--live", action="store_true", help="also send billable synthetic requests")
    options = parser.parse_args()
    api_key = os.getenv("DEEPSEEK_API_KEY")
    if not api_key and sys.stdin.isatty():
        api_key = getpass.getpass("DeepSeek API key: ")
    if not api_key:
        print("DEEPSEEK_API_KEY is required", file=sys.stderr)
        return 2
    try:
        guard = require_writer("local:deepseek-verification") if options.live else nullcontext()
        with guard:
            asyncio.run(_verify(api_key, options.live))
    except RuntimeError as error:
        print(f"DeepSeek verification failed: {error}", file=sys.stderr)
        return 1
    except (psycopg.Error, KeyError):
        print("DeepSeek verification failed: check PostgreSQL configuration and migration")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
