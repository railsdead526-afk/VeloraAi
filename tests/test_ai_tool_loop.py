import asyncio
import json

import httpx
import pytest

from app.services import ai_tool_loop
from app.services.ai_tool_loop import generate_ai_reply_with_tools_async
from app.tools.base import ToolDefinition
from app.tools.bootstrap import get_registry
from app.tools.executor import ToolExecutionError, execute_tool
from app.tools.registry import ToolRegistry


def test_tool_registry_exposes_function_schemas():
    schemas = get_registry().schemas()
    names = {item["function"]["name"] for item in schemas}
    assert "github_list_repositories" in names
    assert "terminal_read_file" in names
    assert "terminal_exec" not in names


def test_terminal_write_requires_confirmation():
    registry = get_registry()
    tool = registry.get("terminal_write_file")
    assert tool.requires_confirmation is True


def test_terminal_is_not_available_to_free():
    registry = get_registry()
    plan = get_plan_policy("free")
    try:
        import asyncio

        asyncio.run(
            execute_tool(
                registry,
                name="terminal_read_file",
                arguments={"path": "README.md"},
                plan=plan.name,
                confirmed=True,
            )
        )
    except ToolExecutionError as exc:
        assert "not available" in str(exc).lower()


def test_tool_error_results_are_json_serializable():
    payload = {"error": "Tool execution failed"}
    assert json.dumps(payload)


def test_async_tool_loop_entrypoint_exists():
    assert callable(generate_ai_reply_with_tools_async)


class _FakeResponse:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload or {"choices": [{"message": {"content": "ok"}}]}

    def raise_for_status(self):
        if self.status_code >= 400:
            request = httpx.Request("POST", "https://example.test/chat/completions")
            response = httpx.Response(self.status_code, request=request)
            raise httpx.HTTPStatusError("http error", request=request, response=response)

    def json(self):
        return self._payload


def test_sync_tool_loop_sends_string_content_on_second_gemini_request(monkeypatch):
    monkeypatch.setattr(ai_tool_loop.settings, "ai_provider", "gemini")
    monkeypatch.setattr(ai_tool_loop.settings, "gemini_api_key", "test-key")
    monkeypatch.setattr(ai_tool_loop.settings, "gemini_base_url", "https://generativelanguage.googleapis.com/v1beta/openai")
    monkeypatch.setattr(ai_tool_loop.settings, "gemini_model", "gemini-1.5-flash")
    monkeypatch.setattr(ai_tool_loop.settings, "ai_max_retries", 0)

    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            name="echo",
            description="Echo",
            handler=lambda arguments: {"echo": arguments},
            allowed_plans=frozenset({"pro"}),
            parameters={"type": "object", "additionalProperties": True},
            timeout_seconds=5,
            max_calls_per_request=10,
        )
    )

    tool_call_payload = {
        "choices": [{
            "message": {
                "content": None,
                "tool_calls": [{
                    "id": "call-1",
                    "function": {"name": "echo", "arguments": json.dumps({})},
                }],
            }
        }],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1},
    }

    final_payload = {
        "choices": [{"message": {"content": "Done."}}],
        "usage": {"prompt_tokens": 2, "completion_tokens": 2},
    }

    captured_requests = []

    class FakeClient:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, *args, **kwargs):
            captured_requests.append(kwargs.get("json"))
            if len(captured_requests) == 1:
                return _FakeResponse(payload=tool_call_payload)
            return _FakeResponse(payload=final_payload)

    monkeypatch.setattr(ai_tool_loop.httpx, "Client", lambda *args, **kwargs: FakeClient())

    result = ai_tool_loop.generate_ai_reply_with_tools(
        [{"role": "user", "content": "use echo"}],
        plan="pro",
        registry=registry,
    )
    assert result.content == "Done."

    assert len(captured_requests) == 2
    second_payload = captured_requests[1]
    assistant_messages = [m for m in second_payload["messages"] if m.get("role") == "assistant"]
    for msg in assistant_messages:
        if msg.get("tool_calls"):
            assert msg.get("content") is not None
            assert isinstance(msg.get("content"), str)


@pytest.mark.asyncio
async def test_async_tool_loop_sends_string_content_on_second_gemini_request(monkeypatch):
    monkeypatch.setattr(ai_tool_loop.settings, "ai_provider", "gemini")
    monkeypatch.setattr(ai_tool_loop.settings, "gemini_api_key", "test-key")
    monkeypatch.setattr(ai_tool_loop.settings, "gemini_base_url", "https://generativelanguage.googleapis.com/v1beta/openai")
    monkeypatch.setattr(ai_tool_loop.settings, "gemini_model", "gemini-1.5-flash")
    monkeypatch.setattr(ai_tool_loop.settings, "ai_max_retries", 0)

    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            name="echo",
            description="Echo",
            handler=lambda arguments: {"echo": arguments},
            allowed_plans=frozenset({"pro"}),
            parameters={"type": "object", "additionalProperties": True},
            timeout_seconds=5,
            max_calls_per_request=10,
        )
    )

    tool_call_payload = {
        "choices": [{
            "message": {
                "content": None,
                "tool_calls": [{
                    "id": "call-1",
                    "function": {"name": "echo", "arguments": json.dumps({})},
                }],
            }
        }],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1},
    }

    final_payload = {
        "choices": [{"message": {"content": "Done."}}],
        "usage": {"prompt_tokens": 2, "completion_tokens": 2},
    }

    captured_requests = []

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def post(self, *args, **kwargs):
            captured_requests.append(kwargs.get("json"))
            if len(captured_requests) == 1:
                return _FakeResponse(payload=tool_call_payload)
            return _FakeResponse(payload=final_payload)

    monkeypatch.setattr(ai_tool_loop.httpx, "AsyncClient", lambda *args, **kwargs: FakeAsyncClient())

    result = await ai_tool_loop.generate_ai_reply_with_tools_async(
        [{"role": "user", "content": "use echo"}],
        plan="pro",
        registry=registry,
    )
    assert result.content == "Done."

    assert len(captured_requests) == 2
    second_payload = captured_requests[1]
    assistant_messages = [m for m in second_payload["messages"] if m.get("role") == "assistant"]
    for msg in assistant_messages:
        if msg.get("tool_calls"):
            assert msg.get("content") is not None
            assert isinstance(msg.get("content"), str)
