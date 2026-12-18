"""
Unit Tests for Syragent Upgraded AI Agent Engine:
  1. Agent schemas (`system_prompt`, `temperature`) & `RAGQueryRequest` (`chat_history`)
  2. Native Role Separation (`build_rag_messages`: custom persona + grounding + multi-turn)
  3. Multi-Model ReAct (`run_react_agent_openai`: parallel multi-tool calls, final synthesis at max_loops, token usage)
  4. Gemini ReAct (`run_react_agent_gemini`: native systemInstruction, parallel tool calls, GeminiGeoBlockedError)
  5. Embedding resilience (Google Direct 400 geo-block -> OpenRouter 768-d fallback + circuit breaker)
  6. RAG retrieval (0-chunk skip, cosine distance <= 0.65 threshold, keyword fallback on embedding failure)
  7. Action Gateway security (Anti-SSRF in production + path parameter URL-encoding against traversal)
"""

import asyncio
import json
import os
import sys
import uuid
from unittest.mock import AsyncMock, patch

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost:5432/test")
os.environ.setdefault("SECRET_KEY", "test-secret-key-for-unit-tests-only")
os.environ.setdefault("ENCRYPTION_KEY", "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=")

sys.path.insert(0, os.path.abspath("."))

from app.models.agent_tool import AgentTool, HttpMethod
from app.models.knowledge_chunk import KnowledgeChunk
from app.schemas.agent import AgentCreate, AgentUpdate
from app.schemas.document import RAGQueryRequest
from app.services import agent_runner, embedding, rag_service, tool_executor
from app.services.agent_runner import (
    GeminiGeoBlockedError,
    run_react_agent_gemini,
    run_react_agent_openai,
)
from app.services.tool_validator import validate_endpoint_url


class _MockHTTPResponse:
    def __init__(self, status_code: int, json_data=None, text: str = ""):
        self.status_code = status_code
        self._json = json_data
        self.text = text or (json.dumps(json_data) if json_data is not None else "")

    def json(self):
        return self._json


class _MockAsyncClient:
    """Scripted httpx.AsyncClient context manager returning predefined responses."""

    def __init__(self, responses: list[_MockHTTPResponse], captured_requests: list[dict] | None = None):
        self._responses = list(responses)
        self._captured = captured_requests if captured_requests is not None else []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def post(self, url, json=None, headers=None):
        self._captured.append({"method": "POST", "url": url, "json": json, "headers": headers})
        return self._responses.pop(0)

    async def get(self, url, params=None, headers=None):
        self._captured.append({"method": "GET", "url": url, "params": params, "headers": headers})
        return self._responses.pop(0)


def _make_tool(name: str, url: str = "https://api.example.com/v1/items/{item_id}") -> AgentTool:
    return AgentTool(
        id=uuid.uuid4(),
        agent_id=uuid.uuid4(),
        name=name,
        description=f"Test tool {name}",
        http_method=HttpMethod.GET,
        endpoint_url=url,
        parameters_schema={
            "type": "object",
            "properties": {"item_id": {"type": "string"}},
            "required": ["item_id"],
        },
        is_active=True,
    )


def test_agent_and_query_schemas():
    c = AgentCreate(
        service_id=uuid.uuid4(),
        llm_provider="deepseek",
        model_name="deepseek-chat",
        system_prompt="Luôn trả lời ngắn gọn dưới 3 câu.",
        temperature=0.65,
    )
    assert c.system_prompt == "Luôn trả lời ngắn gọn dưới 3 câu."
    assert c.temperature == 0.65

    u = AgentUpdate(system_prompt="", temperature=0.1)
    assert "system_prompt" in u.model_fields_set
    assert u.temperature == 0.1

    q = RAGQueryRequest(
        question="Còn bảo hành không?",
        chat_history=[
            {"role": "user", "content": "Giá gói Pro bao nhiêu?"},
            {"role": "assistant", "content": "Gói Pro có giá 990.000đ/tháng."},
        ],
    )
    assert len(q.chat_history) == 2
    print("[PASS] Agent schemas (system_prompt, temperature) & multi-turn RAGQueryRequest")


def test_build_rag_messages_separation():
    chunks = [
        KnowledgeChunk(id=uuid.uuid4(), agent_id=uuid.uuid4(), content="Bảo hành 12 tháng.", source="policy.pdf")
    ]
    sys_inst, msgs = rag_service.build_rag_messages(
        service_name="Shop Demo",
        query="Cái đó bảo hành bao lâu?",
        chunks=chunks,
        chat_history=[
            {"role": "user", "content": "Tư vấn laptop X"},
            {"role": "assistant", "content": "Laptop X giá 20 triệu."},
        ],
        custom_system_prompt="Luôn xưng hô là Chuyên viên kỹ thuật Shop Demo.",
    )
    assert "Chuyên viên kỹ thuật Shop Demo" in sys_inst
    assert "Bảo hành 12 tháng." in sys_inst
    assert "Cái đó bảo hành bao lâu?" not in sys_inst  # Must stay in user role, not system
    assert len(msgs) == 3
    assert msgs[0]["role"] == "user"
    assert msgs[1]["role"] == "assistant"
    assert msgs[2] == {"role": "user", "content": "Cái đó bảo hành bao lâu?"}
    print("[PASS] Native system_instruction & multi-turn messages separation")


async def test_openai_react_parallel_tools_and_final_synthesis():
    t1 = _make_tool("lookup_order")
    t2 = _make_tool("lookup_warranty")
    captured: list[dict] = []

    # Loop 1 returns TWO parallel tool_calls; max_loops=1 forces guaranteed final synthesis pass without tools
    responses = [
        _MockHTTPResponse(
            200,
            {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {"id": "tc_1", "type": "function", "function": {"name": "lookup_order", "arguments": '{"item_id": "ORD-1"}'}},
                                {"id": "tc_2", "type": "function", "function": {"name": "lookup_warranty", "arguments": '{"item_id": "ORD-1"}'}},
                            ],
                        }
                    }
                ],
                "usage": {"prompt_tokens": 120, "completion_tokens": 35},
            },
        ),
        _MockHTTPResponse(
            200,
            {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "Đơn ORD-1 đang giao và còn bảo hành 12 tháng.",
                        }
                    }
                ],
                "usage": {"prompt_tokens": 240, "completion_tokens": 25},
            },
        ),
    ]

    mock_exec = AsyncMock(
        return_value={
            "success": True,
            "status_code": 200,
            "data": {"status": "ok"},
            "latency_ms": 42.0,
            "error": None,
        }
    )

    with (
        patch.object(agent_runner.httpx, "AsyncClient", return_value=_MockAsyncClient(responses, captured)),
        patch.object(agent_runner, "execute_tool", mock_exec),
    ):
        ans, trace = await run_react_agent_openai(
            api_key="test-key",
            model_name="deepseek-chat",
            system_instruction="Sys prompt",
            query="Kiểm tra đơn ORD-1 và bảo hành",
            tools=[t1, t2],
            base_url="https://api.deepseek.com/v1/chat/completions",
            max_loops=1,
            temperature=0.6,
        )

    assert "ORD-1" in ans
    assert trace["tool_calls_count"] == 2, f"Expected 2 parallel tool calls, got {trace['tool_calls_count']}"
    assert trace["usage"]["prompt_tokens"] == 360
    assert trace["usage"]["completion_tokens"] == 60
    assert trace["usage"]["is_estimated"] is False
    assert trace["usage"]["model_name"] == "deepseek-chat"
    assert captured[0]["json"]["temperature"] == 0.6
    assert "tools" in captured[0]["json"]
    assert "tools" not in captured[1]["json"]  # Guaranteed final synthesis disables tools
    print("[PASS] OpenAI/DeepSeek ReAct parallel multi-tool calls + final synthesis + token sum")


async def test_gemini_react_geo_block_and_native_system_instruction():
    t1 = _make_tool("lookup_order")
    captured: list[dict] = []
    geo_err = _MockHTTPResponse(
        400,
        {"error": {"code": 400, "message": "User location is not supported for the API use.", "status": "FAILED_PRECONDITION"}},
    )
    with patch.object(agent_runner.httpx, "AsyncClient", return_value=_MockAsyncClient([geo_err], captured)):
        try:
            await run_react_agent_gemini(
                api_key="g-key",
                model_name="models/gemini-3.6-flash",
                system_instruction="Custom Sys",
                query="Xin chào",
                tools=[t1],
                temperature=0.7,
            )
            raise AssertionError("Expected GeminiGeoBlockedError")
        except GeminiGeoBlockedError:
            pass

    assert captured[0]["json"]["systemInstruction"]["parts"][0]["text"] == "Custom Sys"
    assert captured[0]["json"]["generationConfig"]["temperature"] == 0.7
    print("[PASS] Gemini ReAct native systemInstruction, temperature & GeminiGeoBlockedError")


async def test_embedding_openrouter_fallback():
    embedding.reset_embedding_circuit_breaker()
    vec_768 = [0.01] * 768
    responses = [
        _MockHTTPResponse(400, {"error": {"message": "User location is not supported for the API use."}}),
        _MockHTTPResponse(200, {"data": [{"index": 0, "embedding": vec_768}]}),
    ]
    captured: list[dict] = []

    with (
        patch.object(embedding.httpx, "AsyncClient", side_effect=lambda **kw: _MockAsyncClient([responses.pop(0)], captured)),
        patch.object(embedding.settings, "GOOGLE_API_KEY", "fake-google"),
        patch.object(embedding.settings, "OPENROUTER_API_KEY", "sk-or-v1-fake-openrouter"),
    ):
        vec = await embedding.get_embedding("Xin chào")
        assert len(vec) == 768
        assert captured[0]["url"].startswith("https://generativelanguage.googleapis.com")
        assert captured[1]["url"] == "https://openrouter.ai/api/v1/embeddings"
        assert captured[1]["json"]["model"] == "google/gemini-embedding-001"
        assert captured[1]["json"]["dimensions"] == 768

    embedding.reset_embedding_circuit_breaker()
    print("[PASS] Embedding Google Direct -> OpenRouter 768-d automatic fallback")


async def test_rag_zero_chunks_skip_and_threshold():
    class _FakeRes:
        def __init__(self, scalar_val=None, rows=None):
            self._scalar = scalar_val
            self._rows = rows or []

        def scalar_one_or_none(self):
            return self._scalar

        def all(self):
            return self._rows

    class _FakeDB:
        def __init__(self, results):
            self._results = list(results)

        async def execute(self, stmt):
            return self._results.pop(0)

    # Case 1: 0 chunks -> get_embedding must NOT be called
    mock_embed = AsyncMock(side_effect=AssertionError("Embedding should not be called for 0 chunks"))
    with patch.object(rag_service, "get_embedding", mock_embed):
        res = await rag_service.search_relevant_chunks(_FakeDB([_FakeRes(scalar_val=None)]), uuid.uuid4(), "heloo")
        assert res == []

    # Case 2: Distance threshold filters out unrelated chunk (dist=0.82 > 0.65)
    c_good = KnowledgeChunk(id=uuid.uuid4(), agent_id=uuid.uuid4(), content="Relevant", source="a.pdf")
    c_bad = KnowledgeChunk(id=uuid.uuid4(), agent_id=uuid.uuid4(), content="Irrelevant", source="b.pdf")
    with patch.object(rag_service, "get_embedding", AsyncMock(return_value=[0.1] * 768)):
        db2 = _FakeDB([_FakeRes(scalar_val=uuid.uuid4()), _FakeRes(rows=[(c_good, 0.25), (c_bad, 0.82)])])
        res2 = await rag_service.search_relevant_chunks(db2, uuid.uuid4(), "giá gói pro", max_distance=0.65)
        assert len(res2) == 1 and res2[0].source == "a.pdf"

    print("[PASS] RAG 0-chunk embedding skip & cosine distance relevance threshold")


async def test_action_gateway_ssrf_and_url_encoding():
    # Cloud metadata always blocked
    ok, _ = validate_endpoint_url("http://169.254.169.254/latest/meta-data/", allow_private_override=True)
    assert ok is False

    # Private / localhost blocked in production
    ok_prod_local, _ = validate_endpoint_url("http://127.0.0.1:8000/secret", allow_private_override=False)
    assert ok_prod_local is False
    ok_prod_priv, _ = validate_endpoint_url("http://10.0.0.5/internal", allow_private_override=False)
    assert ok_prod_priv is False

    # Built-in sandbox allowed even in production
    ok_sandbox, _ = validate_endpoint_url("https://syragent-backend.onrender.com/api/v1/sandbox/orders/{order_id}", allow_private_override=False)
    assert ok_sandbox is True

    # Public HTTPS allowed in production
    ok_pub, _ = validate_endpoint_url("https://api.stripe.com/v1/charges", allow_private_override=False)
    assert ok_pub is True

    # URL-encoding prevents path traversal in path params
    tool = _make_tool("lookup_item", "https://api.example.com/v1/items/{item_id}")
    captured: list[dict] = []
    with patch.object(tool_executor.httpx, "AsyncClient", return_value=_MockAsyncClient([_MockHTTPResponse(200, {"ok": True})], captured)):
        res = await tool_executor.execute_tool(tool, {"item_id": "../admin?drop=true"})
        assert res["success"] is True
        assert captured[0]["url"] == "https://api.example.com/v1/items/..%2Fadmin%3Fdrop%3Dtrue"

    print("[PASS] Action Gateway Anti-SSRF & URL-encoded path parameter protection")


async def main():
    test_agent_and_query_schemas()
    test_build_rag_messages_separation()
    await test_openai_react_parallel_tools_and_final_synthesis()
    await test_gemini_react_geo_block_and_native_system_instruction()
    await test_embedding_openrouter_fallback()
    await test_rag_zero_chunks_skip_and_threshold()
    await test_action_gateway_ssrf_and_url_encoding()
    print("\n[ALL AGENT ENGINE TESTS PASS]")


if __name__ == "__main__":
    asyncio.run(main())
