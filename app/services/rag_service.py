"""
RAG Service: Semantic Search & LLM Response Generation.

Handles:
  - Vector similarity search with pgvector (cosine distance on HNSW index)
  - Strict tenant isolation (filtering by agent_id)
  - Prompt construction with retrieved context & sources
  - Multi-provider LLM response generation via Syragent Managed Infrastructure
"""

import json
import time
import uuid
from typing import Any, AsyncIterator
import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.agent import Agent
from app.models.agent_tool import AgentTool
from app.models.knowledge_chunk import KnowledgeChunk
from app.models.usage import UsageOperationType
from app.services.embedding import get_embedding
from app.services.agent_runner import TraceCollector, run_react_agent_gemini
from app.services.usage_service import estimate_tokens, record_usage


# ---------------------------------------------------------------------------
# 1. Vector Retrieval (Semantic Search)
# ---------------------------------------------------------------------------
async def search_relevant_chunks(
    db: AsyncSession,
    agent_id: uuid.UUID,
    query_text: str,
    top_k: int = 4,
) -> list[KnowledgeChunk]:
    """
    Search for the most semantically relevant knowledge chunks for a given query:
      1. Converts `query_text` into a 768-d vector embedding via Gemini.
      2. Runs approximate nearest neighbor (ANN) vector search on pgvector
         using cosine distance on the HNSW index.
      3. Strictly filters by `agent_id` for multi-tenant data isolation.
    """
    # Generate query embedding
    query_vector = await get_embedding(query_text)

    # Perform cosine similarity search filtered by agent_id
    stmt = (
        select(KnowledgeChunk)
        .where(
            KnowledgeChunk.agent_id == agent_id,
            KnowledgeChunk.embedding.is_not(None),
        )
        .order_by(KnowledgeChunk.embedding.cosine_distance(query_vector))
        .limit(top_k)
    )

    result = await db.execute(stmt)
    return list(result.scalars().all())


# ---------------------------------------------------------------------------
# 2. LLM Call Helpers (Gemini & OpenAI)
# ---------------------------------------------------------------------------
async def _call_gemini_generate(
    api_key: str,
    model_name: str,
    prompt: str,
) -> tuple[str, dict[str, Any]]:
    """Call Google Gemini generateContent API and extract token usage metadata."""
    target_model = model_name or "gemini-3.6-flash"
    if target_model.startswith("models/"):
        target_model = target_model[len("models/"):]
    
    # Automatically map legacy or generic flash models to modern available version
    if target_model in ["gemini-1.5-flash", "gemini-2.5-flash", "gemini-flash"]:
        target_model = "gemini-3.6-flash"
    elif target_model in ["gemini-1.5-pro", "gemini-2.5-pro", "gemini-pro"]:
        target_model = "gemini-3.1-pro-preview"

    url = f"https://generativelanguage.googleapis.com/v1beta/models/{target_model}:generateContent?key={api_key}"

    payload = {
        "contents": [
            {
                "parts": [{"text": prompt}]
            }
        ],
        "generationConfig": {
            "temperature": 0.3,
            "maxOutputTokens": 4096,
        }
    }

    async with httpx.AsyncClient(timeout=45.0) as client:
        res = await client.post(url, json=payload)
        if res.status_code != 200:
            raise RuntimeError(f"Gemini API Error ({res.status_code}): {res.text}")
        data = res.json()
        usage_meta = data.get("usageMetadata") or {}
        p_tok = int(usage_meta.get("promptTokenCount") or 0)
        c_tok = int(usage_meta.get("candidatesTokenCount") or 0)

        candidates = data.get("candidates", [])
        if not candidates:
            answer = "Xin lỗi, hiện tại tôi không thể sinh câu trả lời. Vui lòng thử lại sau."
        else:
            parts = candidates[0].get("content", {}).get("parts", [])
            answer = "".join(p.get("text", "") for p in parts).strip()

        if p_tok > 0 or c_tok > 0:
            usage = {"prompt_tokens": p_tok, "completion_tokens": c_tok, "is_estimated": False}
        else:
            usage = {
                "prompt_tokens": estimate_tokens(prompt),
                "completion_tokens": estimate_tokens(answer),
                "is_estimated": True,
            }
        return answer, usage


async def _call_openai_generate(
    api_key: str,
    model_name: str,
    prompt: str,
    base_url: str = "https://api.openai.com/v1/chat/completions",
) -> tuple[str, dict[str, Any]]:
    """Call OpenAI or OpenAI-compatible (OpenRouter / DeepSeek / Groq) Chat Completions API."""
    target_model = model_name if model_name else "gpt-4o-mini"
    url = base_url

    payload = {
        "model": target_model,
        "messages": [
            {"role": "user", "content": prompt}
        ],
        "temperature": 0.3,
        "max_tokens": 2048,
    }

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    async with httpx.AsyncClient(timeout=45.0) as client:
        res = await client.post(url, json=payload, headers=headers)
        if res.status_code != 200:
            raise RuntimeError(f"LLM API Error ({res.status_code}): {res.text}")
        data = res.json()
        usage_raw = data.get("usage") or {}
        p_tok = int(usage_raw.get("prompt_tokens") or 0)
        c_tok = int(usage_raw.get("completion_tokens") or 0)

        choices = data.get("choices", [])
        if not choices:
            answer = "Xin lỗi, hiện tại không thể kết nối tới mô hình AI."
        else:
            answer = choices[0].get("message", {}).get("content", "").strip()

        if p_tok > 0 or c_tok > 0:
            usage = {"prompt_tokens": p_tok, "completion_tokens": c_tok, "is_estimated": False}
        else:
            usage = {
                "prompt_tokens": estimate_tokens(prompt),
                "completion_tokens": estimate_tokens(answer),
                "is_estimated": True,
            }
        return answer, usage


async def _call_anthropic_generate(
    api_key: str,
    model_name: str,
    prompt: str,
) -> tuple[str, dict[str, Any]]:
    """Call Anthropic Claude Messages API and extract token usage."""
    target_model = model_name if model_name else "claude-3-5-sonnet-latest"
    url = "https://api.anthropic.com/v1/messages"

    payload = {
        "model": target_model,
        "max_tokens": 2048,
        "temperature": 0.3,
        "messages": [
            {"role": "user", "content": prompt}
        ],
    }

    headers = {
        "x-api-key": api_key,
        "anthropic-version": "2023-06-01",
        "Content-Type": "application/json",
    }

    async with httpx.AsyncClient(timeout=45.0) as client:
        res = await client.post(url, json=payload, headers=headers)
        if res.status_code != 200:
            raise RuntimeError(f"Anthropic API Error ({res.status_code}): {res.text}")
        data = res.json()
        usage_raw = data.get("usage") or {}
        p_tok = int(usage_raw.get("input_tokens") or 0)
        c_tok = int(usage_raw.get("output_tokens") or 0)

        content_blocks = data.get("content", [])
        answer = "".join(b.get("text", "") for b in content_blocks if b.get("type") == "text").strip()

        if p_tok > 0 or c_tok > 0:
            usage = {"prompt_tokens": p_tok, "completion_tokens": c_tok, "is_estimated": False}
        else:
            usage = {
                "prompt_tokens": estimate_tokens(prompt),
                "completion_tokens": estimate_tokens(answer),
                "is_estimated": True,
            }
        return answer, usage


async def _call_gemini_stream(
    api_key: str,
    model_name: str,
    prompt: str,
    usage_out: dict[str, Any] | None = None,
) -> AsyncIterator[str]:
    """Call Google Gemini streamGenerateContent API via SSE."""
    target_model = model_name or "gemini-3.6-flash"
    if target_model.startswith("models/"):
        target_model = target_model[len("models/"):]

    # Automatically map legacy or generic flash models to modern available version
    if target_model in ["gemini-1.5-flash", "gemini-2.5-flash", "gemini-flash"]:
        target_model = "gemini-3.6-flash"
    elif target_model in ["gemini-1.5-pro", "gemini-2.5-pro", "gemini-pro"]:
        target_model = "gemini-3.1-pro-preview"

    url = f"https://generativelanguage.googleapis.com/v1beta/models/{target_model}:streamGenerateContent?alt=sse&key={api_key}"

    payload = {
        "contents": [
            {
                "parts": [{"text": prompt}]
            }
        ],
        "generationConfig": {
            "temperature": 0.3,
            "maxOutputTokens": 4096,
        },
    }

    async with httpx.AsyncClient(timeout=60.0) as client:
        async with client.stream("POST", url, json=payload) as response:
            if response.status_code != 200:
                err_body = await response.aread()
                raise RuntimeError(
                    f"Gemini Streaming Error ({response.status_code}): {err_body.decode('utf-8', errors='ignore')}"
                )

            async for line in response.aiter_lines():
                line = line.strip()
                if not line or not line.startswith("data: "):
                    continue
                json_str = line[6:].strip()
                if not json_str:
                    continue
                try:
                    chunk = json.loads(json_str)
                    if usage_out is not None and isinstance(chunk.get("usageMetadata"), dict):
                        um = chunk["usageMetadata"]
                        p_tok = int(um.get("promptTokenCount") or 0)
                        c_tok = int(um.get("candidatesTokenCount") or 0)
                        if p_tok > 0 or c_tok > 0:
                            usage_out["prompt_tokens"] = p_tok
                            usage_out["completion_tokens"] = c_tok
                            usage_out["is_estimated"] = False
                    candidates = chunk.get("candidates", [])
                    if candidates:
                        parts = candidates[0].get("content", {}).get("parts", [])
                        for part in parts:
                            text = part.get("text", "")
                            if text:
                                yield text
                except json.JSONDecodeError:
                    continue


async def _call_openai_stream(
    api_key: str,
    model_name: str,
    prompt: str,
    base_url: str = "https://api.openai.com/v1/chat/completions",
    usage_out: dict[str, Any] | None = None,
) -> AsyncIterator[str]:
    """Call OpenAI or OpenAI-compatible (OpenRouter / DeepSeek / Groq) API with streaming enabled."""
    target_model = model_name if model_name else "gpt-4o-mini"
    url = base_url

    payload = {
        "model": target_model,
        "messages": [
            {"role": "user", "content": prompt}
        ],
        "temperature": 0.3,
        "max_tokens": 2048,
        "stream": True,
        "stream_options": {"include_usage": True},
    }

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    async with httpx.AsyncClient(timeout=60.0) as client:
        async with client.stream("POST", url, json=payload, headers=headers) as response:
            if response.status_code != 200:
                err_body = await response.aread()
                raise RuntimeError(
                    f"LLM Streaming Error ({response.status_code}): {err_body.decode('utf-8', errors='ignore')}"
                )

            async for line in response.aiter_lines():
                line = line.strip()
                if not line or not line.startswith("data: "):
                    continue
                data_str = line[6:].strip()
                if data_str == "[DONE]":
                    break
                try:
                    chunk = json.loads(data_str)
                    # Final usage chunk may have empty choices array, so inspect usage first
                    if usage_out is not None and isinstance(chunk.get("usage"), dict):
                        u = chunk["usage"]
                        p_tok = int(u.get("prompt_tokens") or 0)
                        c_tok = int(u.get("completion_tokens") or 0)
                        if p_tok > 0 or c_tok > 0:
                            usage_out["prompt_tokens"] = p_tok
                            usage_out["completion_tokens"] = c_tok
                            usage_out["is_estimated"] = False
                    choices = chunk.get("choices", [])
                    if choices:
                        delta = choices[0].get("delta", {})
                        content = delta.get("content", "")
                        if content:
                            yield content
                except json.JSONDecodeError:
                    continue


async def _call_anthropic_stream(
    api_key: str,
    model_name: str,
    prompt: str,
    usage_out: dict[str, Any] | None = None,
) -> AsyncIterator[str]:
    """Call Anthropic Claude Messages API with SSE streaming."""
    target_model = model_name if model_name else "claude-3-5-sonnet-latest"
    url = "https://api.anthropic.com/v1/messages"

    payload = {
        "model": target_model,
        "max_tokens": 2048,
        "temperature": 0.3,
        "stream": True,
        "messages": [
            {"role": "user", "content": prompt}
        ],
    }

    headers = {
        "x-api-key": api_key,
        "anthropic-version": "2023-06-01",
        "Content-Type": "application/json",
    }

    async with httpx.AsyncClient(timeout=60.0) as client:
        async with client.stream("POST", url, json=payload, headers=headers) as response:
            if response.status_code != 200:
                err_body = await response.aread()
                raise RuntimeError(
                    f"Anthropic Streaming Error ({response.status_code}): {err_body.decode('utf-8', errors='ignore')}"
                )

            async for line in response.aiter_lines():
                line = line.strip()
                if not line or not line.startswith("data: "):
                    continue
                data_str = line[6:].strip()
                try:
                    chunk = json.loads(data_str)
                    event_type = chunk.get("type")
                    if usage_out is not None:
                        if event_type == "message_start":
                            in_tok = int(chunk.get("message", {}).get("usage", {}).get("input_tokens") or 0)
                            if in_tok > 0:
                                usage_out["prompt_tokens"] = in_tok
                                usage_out["is_estimated"] = False
                        elif event_type == "message_delta":
                            out_tok = int(chunk.get("usage", {}).get("output_tokens") or 0)
                            if out_tok > 0:
                                usage_out["completion_tokens"] = out_tok
                                usage_out["is_estimated"] = False
                    if event_type == "content_block_delta":
                        delta = chunk.get("delta", {})
                        text = delta.get("text", "")
                        if text:
                            yield text
                except json.JSONDecodeError:
                    continue


OPENROUTER_MODEL_MAP: dict[str, str] = {
    "deepseek-chat": "deepseek/deepseek-chat",
    "gpt-4o-mini": "openai/gpt-4o-mini",
    "gpt-4o": "openai/gpt-4o",
    "claude-3-5-sonnet-latest": "anthropic/claude-sonnet-5.5",
    "claude-3-5-haiku-latest": "anthropic/claude-haiku-5.5",
    "models/gemini-3.6-flash": "google/gemini-2.5-flash",
    "gemini-3.6-flash": "google/gemini-2.5-flash",
    "models/gemini-3.1-pro-preview": "google/gemini-2.5-pro",
    "gemini-3.1-pro-preview": "google/gemini-2.5-pro",
}


def _find_openrouter_fallback_key() -> str:
    """Return any configured OpenRouter key (sk-or-v1-...) across env vars."""
    for candidate in (
        settings.OPENROUTER_API_KEY,
        settings.DEEPSEEK_API_KEY,
        settings.OPENAI_API_KEY,
        settings.ANTHROPIC_API_KEY,
    ):
        if candidate and candidate.startswith("sk-or-v1-"):
            return candidate
    return ""


def _resolve_managed_provider_and_key(agent: Agent) -> tuple[str, str, str]:
    """
    Resolve the centralized platform API key, provider, and model_name
    from Syragent's managed configuration (.env).
    Automatically detects OpenRouter keys (sk-or-v1-...) and normalizes model IDs.
    """
    provider = (agent.llm_provider or "google").lower().strip()
    model_name = (agent.model_name or "models/gemini-3.6-flash").strip()
    openrouter_fallback = _find_openrouter_fallback_key()

    if provider == "openai":
        api_key = settings.OPENAI_API_KEY or openrouter_fallback
        if not api_key:
            raise ValueError("Hạ tầng Syragent chưa cấu hình OPENAI_API_KEY trong .env.")
    elif provider == "anthropic":
        api_key = settings.ANTHROPIC_API_KEY or openrouter_fallback
        if not api_key:
            raise ValueError("Hạ tầng Syragent chưa cấu hình ANTHROPIC_API_KEY trong .env.")
    elif provider == "deepseek":
        api_key = settings.DEEPSEEK_API_KEY or openrouter_fallback
        if not api_key:
            raise ValueError("Hạ tầng Syragent chưa cấu hình DEEPSEEK_API_KEY trong .env.")
    elif provider == "groq":
        api_key = settings.GROQ_API_KEY or openrouter_fallback
        if not api_key:
            raise ValueError("Hạ tầng Syragent chưa cấu hình GROQ_API_KEY trong .env.")
    elif provider == "openrouter":
        api_key = settings.OPENROUTER_API_KEY or openrouter_fallback
        if not api_key:
            raise ValueError("Hạ tầng Syragent chưa cấu hình OPENROUTER_API_KEY trong .env.")
    else:
        provider = "google"
        api_key = settings.GOOGLE_API_KEY or openrouter_fallback
        if not api_key:
            raise ValueError("Hạ tầng Syragent chưa cấu hình GOOGLE_API_KEY trong .env.")

    # Auto-detect OpenRouter key prefix (sk-or-v1-...)
    if api_key.startswith("sk-or-v1-"):
        provider = "openrouter"
        model_name = OPENROUTER_MODEL_MAP.get(model_name, model_name)

    return provider, model_name, api_key


# ---------------------------------------------------------------------------
# 3. Prompt Construction & Full RAG Pipeline
# ---------------------------------------------------------------------------
def build_rag_prompt(
    service_name: str,
    query: str,
    chunks: list[KnowledgeChunk],
    chat_history: list[dict] | None = None,
) -> str:
    """Construct a grounding prompt with system instructions, conversation history, and retrieved context."""
    if chunks:
        context_sections = []
        for i, chunk in enumerate(chunks, 1):
            src = f" [Nguồn: {chunk.source}]" if chunk.source else ""
            context_sections.append(f"--- Đoạn {i}{src} ---\n{chunk.content}")
        context_text = "\n\n".join(context_sections)
    else:
        context_text = "(Chưa có tài liệu nội bộ nào được cung cấp cho dịch vụ này)"

    history_text = ""
    if chat_history:
        history_lines = []
        for msg in chat_history:
            speaker = "Khách hàng" if msg.get("role") == "user" else "Trợ lý AI"
            history_lines.append(f"- {speaker}: {msg.get('content', '').strip()}")
        if history_lines:
            history_text = "\n\nLỊCH SỬ TRÒ CHUYỆN GẦN ĐÂY:\n" + "\n".join(history_lines)

    prompt = f"""Bạn là Trợ lý AI chuyên nghiệp đại diện cho dịch vụ "{service_name}".
Hãy sử dụng LỊCH SỬ TRÒ CHUYỆN và NGỮ CẢNH TÀI LIỆU DƯỚI ĐÂY để trả lời câu hỏi của khách hàng một cách lịch sự, chính xác và súc tích.

QUY TẮC BẮT BUỘC:
1. Chỉ trả lời dựa trên thông tin có trong NGỮ CẢNH TÀI LIỆU và diễn biến câu chuyện trước đó.
2. Nếu ngữ cảnh không có thông tin để trả lời, hãy thông báo lịch sự rằng hiện bạn chưa có thông tin về vấn đề này và đề xuất khách hàng liên hệ đội ngũ hỗ trợ, TUYỆT ĐỐI KHÔNG TỰ BỊA ĐẶT THÔNG TIN.
3. Nếu khách hàng hỏi nối tiếp câu trước (ví dụ: "giá bao nhiêu", "cái đó có bảo hành không", "ưu điểm của nó"), hãy kết hợp với LỊCH SỬ TRÒ CHUYỆN để hiểu đúng đối tượng khách đang đề cập.
4. Giữ giọng văn thân thiện, hỗ trợ và chuyên nghiệp.{history_text}

NGỮ CẢNH TÀI LIỆU:
{context_text}

CÂU HỎI CỦA KHÁCH HÀNG:
{query}

CÂU TRẢ LỜI:"""
    return prompt


async def answer_rag_query(
    db: AsyncSession,
    agent: Agent,
    service_name: str,
    query: str,
    top_k: int = 4,
    chat_history: list[dict] | None = None,
    company_id: uuid.UUID | None = None,
    service_id: uuid.UUID | None = None,
    operation_type: str = UsageOperationType.CHAT_SYNC.value,
) -> tuple[str, list[str], dict[str, Any]]:
    """
    Execute full ReAct / RAG pipeline on Syragent Managed AI:
      1. Vector retrieval of top_k relevant chunks
      2. Fetch active tools configured for the Agent
      3. Format grounding prompt with chat history
      4. Execute ReAct reasoning loop (with tool execution & tracing if tools exist)
      5. Persist token & cost telemetry to `usage_logs`
      6. Returns (answer, list_of_cited_sources, trace_dict)
    """
    start_ts = time.perf_counter()

    # 1. Retrieve relevant chunks
    chunks = await search_relevant_chunks(
        db=db,
        agent_id=agent.id,
        query_text=query,
        top_k=top_k,
    )

    sources: list[str] = []
    for c in chunks:
        if c.source and c.source not in sources:
            sources.append(c.source)

    # 2. Retrieve active tools for this agent
    tool_stmt = select(AgentTool).where(
        AgentTool.agent_id == agent.id,
        AgentTool.is_active.is_(True),
    )
    tools = list((await db.execute(tool_stmt)).scalars().all())

    # 3. Build Prompt
    prompt = build_rag_prompt(
        service_name=service_name,
        query=query,
        chunks=chunks,
        chat_history=chat_history,
    )

    trace = TraceCollector(query=query)

    # 4. Resolve Managed API Key & Provider
    provider, model_name, api_key = _resolve_managed_provider_and_key(agent)

    # 5. Execute ReAct Loop if tools exist
    if tools:
        gemini_key = settings.GOOGLE_API_KEY or api_key
        react_model = model_name if provider == "google" else "models/gemini-3.6-flash"
        try:
            answer, trace_dict = await run_react_agent_gemini(
                api_key=gemini_key,
                model_name=react_model,
                system_instruction=prompt,
                query=query,
                tools=tools,
                trace=trace,
            )
        except Exception:
            if company_id is not None:
                await record_usage(
                    company_id=company_id,
                    service_id=service_id,
                    agent_id=agent.id,
                    operation_type=operation_type,
                    llm_provider="google",
                    model_name=react_model,
                    prompt_tokens=estimate_tokens(prompt),
                    completion_tokens=0,
                    latency_ms=(time.perf_counter() - start_ts) * 1000,
                    is_estimated=True,
                    status="error",
                )
            raise

        if company_id is not None:
            usage_info = trace_dict.get("usage") or {}
            effective_op = (
                operation_type
                if operation_type == UsageOperationType.PLAYGROUND.value
                else (
                    UsageOperationType.REACT_AGENT.value
                    if trace_dict.get("tool_calls_count", 0) > 0
                    else operation_type
                )
            )
            await record_usage(
                company_id=company_id,
                service_id=service_id,
                agent_id=agent.id,
                operation_type=effective_op,
                llm_provider="google",
                model_name=react_model,
                prompt_tokens=usage_info.get("prompt_tokens", estimate_tokens(prompt)),
                completion_tokens=usage_info.get("completion_tokens", estimate_tokens(answer)),
                latency_ms=trace_dict.get("total_latency_ms") or ((time.perf_counter() - start_ts) * 1000),
                is_estimated=usage_info.get("is_estimated", True),
                status="success",
            )
        return answer, sources, trace_dict

    # 6. Standard Generation by Managed Provider
    try:
        if provider == "openai":
            answer, usage_info = await _call_openai_generate(
                api_key=api_key,
                model_name=model_name,
                prompt=prompt,
            )
        elif provider == "openrouter":
            answer, usage_info = await _call_openai_generate(
                api_key=api_key,
                model_name=model_name,
                prompt=prompt,
                base_url="https://openrouter.ai/api/v1/chat/completions",
            )
        elif provider == "deepseek":
            answer, usage_info = await _call_openai_generate(
                api_key=api_key,
                model_name=model_name,
                prompt=prompt,
                base_url="https://api.deepseek.com/v1/chat/completions",
            )
        elif provider == "groq":
            answer, usage_info = await _call_openai_generate(
                api_key=api_key,
                model_name=model_name,
                prompt=prompt,
                base_url="https://api.groq.com/openai/v1/chat/completions",
            )
        elif provider == "anthropic":
            answer, usage_info = await _call_anthropic_generate(
                api_key=api_key,
                model_name=model_name,
                prompt=prompt,
            )
        else:
            answer, usage_info = await _call_gemini_generate(
                api_key=api_key,
                model_name=model_name,
                prompt=prompt,
            )
    except Exception:
        if company_id is not None:
            await record_usage(
                company_id=company_id,
                service_id=service_id,
                agent_id=agent.id,
                operation_type=operation_type,
                llm_provider=provider,
                model_name=model_name,
                prompt_tokens=estimate_tokens(prompt),
                completion_tokens=0,
                latency_ms=(time.perf_counter() - start_ts) * 1000,
                is_estimated=True,
                status="error",
            )
        raise

    total_latency_ms = round((time.perf_counter() - start_ts) * 1000, 2)
    trace.add_synthesis(model_name, total_latency_ms, answer)
    trace.set_usage(
        prompt_tokens=usage_info["prompt_tokens"],
        completion_tokens=usage_info["completion_tokens"],
        is_estimated=usage_info["is_estimated"],
        model_name=model_name,
    )

    if company_id is not None:
        await record_usage(
            company_id=company_id,
            service_id=service_id,
            agent_id=agent.id,
            operation_type=operation_type,
            llm_provider=provider,
            model_name=model_name,
            prompt_tokens=usage_info["prompt_tokens"],
            completion_tokens=usage_info["completion_tokens"],
            latency_ms=total_latency_ms,
            is_estimated=usage_info["is_estimated"],
            status="success",
        )

    return answer, sources, trace.to_dict()


async def stream_rag_query(
    db: AsyncSession,
    agent: Agent,
    service_name: str,
    query: str,
    top_k: int = 4,
    chat_history: list[dict] | None = None,
    on_complete: Any = None,
    company_id: uuid.UUID | None = None,
    service_id: uuid.UUID | None = None,
    operation_type: str = UsageOperationType.CHAT_STREAM.value,
) -> AsyncIterator[str]:
    """
    Execute RAG / ReAct pipeline with real-time SSE streaming via Syragent Managed AI.
    If Agent uses custom tools, executes ReAct loop and streams the synthesized response.
    """
    start_ts = time.perf_counter()
    resolved_provider = (agent.llm_provider or "google").lower().strip()
    resolved_model = (agent.model_name or "models/gemini-3.6-flash").strip()
    prompt_for_fallback = query

    try:
        # 1. Retrieve relevant chunks
        chunks = await search_relevant_chunks(
            db=db,
            agent_id=agent.id,
            query_text=query,
            top_k=top_k,
        )

        sources: list[str] = []
        for c in chunks:
            if c.source and c.source not in sources:
                sources.append(c.source)

        # 2. Yield sources first so the UI knows citations early
        yield f"data: {json.dumps({'type': 'sources', 'sources': sources}, ensure_ascii=False)}\n\n"

        # 3. Retrieve active tools
        tool_stmt = select(AgentTool).where(
            AgentTool.agent_id == agent.id,
            AgentTool.is_active.is_(True),
        )
        tools = list((await db.execute(tool_stmt)).scalars().all())

        # If tools are configured, run ReAct loop to allow tool execution (metering handled inside answer_rag_query)
        if tools:
            answer, sources, trace_dict = await answer_rag_query(
                db=db,
                agent=agent,
                service_name=service_name,
                query=query,
                top_k=top_k,
                chat_history=chat_history,
                company_id=company_id,
                service_id=service_id,
                operation_type=operation_type,
            )

            words = answer.split(" ")
            for i, word in enumerate(words):
                token = word if i == len(words) - 1 else word + " "
                yield f"data: {json.dumps({'type': 'token', 'token': token}, ensure_ascii=False)}\n\n"

            if on_complete and callable(on_complete):
                try:
                    await on_complete(answer, sources, trace_dict)
                except Exception as save_err:
                    print(f"[CHAT_SAVE_ERROR] Failed to save conversation message: {save_err}")

            yield f"data: {json.dumps({'type': 'done'}, ensure_ascii=False)}\n\n"
            return

        # 4. Standard Streaming if no tools
        prompt = build_rag_prompt(
            service_name=service_name,
            query=query,
            chunks=chunks,
            chat_history=chat_history,
        )
        prompt_for_fallback = prompt

        provider, model_name, api_key = _resolve_managed_provider_and_key(agent)
        resolved_provider = provider
        resolved_model = model_name

        full_answer_parts: list[str] = []
        usage_out: dict[str, Any] = {}

        if provider == "openai":
            stream_iter = _call_openai_stream(
                api_key=api_key,
                model_name=model_name,
                prompt=prompt,
                usage_out=usage_out,
            )
        elif provider == "openrouter":
            stream_iter = _call_openai_stream(
                api_key=api_key,
                model_name=model_name,
                prompt=prompt,
                base_url="https://openrouter.ai/api/v1/chat/completions",
                usage_out=usage_out,
            )
        elif provider == "deepseek":
            stream_iter = _call_openai_stream(
                api_key=api_key,
                model_name=model_name,
                prompt=prompt,
                base_url="https://api.deepseek.com/v1/chat/completions",
                usage_out=usage_out,
            )
        elif provider == "groq":
            stream_iter = _call_openai_stream(
                api_key=api_key,
                model_name=model_name,
                prompt=prompt,
                base_url="https://api.groq.com/openai/v1/chat/completions",
                usage_out=usage_out,
            )
        elif provider == "anthropic":
            stream_iter = _call_anthropic_stream(
                api_key=api_key,
                model_name=model_name,
                prompt=prompt,
                usage_out=usage_out,
            )
        else:
            stream_iter = _call_gemini_stream(
                api_key=api_key,
                model_name=model_name,
                prompt=prompt,
                usage_out=usage_out,
            )

        async for token in stream_iter:
            full_answer_parts.append(token)
            yield f"data: {json.dumps({'type': 'token', 'token': token}, ensure_ascii=False)}\n\n"

        completed_answer = "".join(full_answer_parts).strip()
        total_latency_ms = round((time.perf_counter() - start_ts) * 1000, 2)

        if company_id is not None:
            p_tok = int(usage_out.get("prompt_tokens") or 0)
            c_tok = int(usage_out.get("completion_tokens") or 0)
            if p_tok > 0 or c_tok > 0:
                is_est = bool(usage_out.get("is_estimated", False))
            else:
                p_tok = estimate_tokens(prompt)
                c_tok = estimate_tokens(completed_answer)
                is_est = True

            await record_usage(
                company_id=company_id,
                service_id=service_id,
                agent_id=agent.id,
                operation_type=operation_type,
                llm_provider=resolved_provider,
                model_name=resolved_model,
                prompt_tokens=p_tok,
                completion_tokens=c_tok,
                latency_ms=total_latency_ms,
                is_estimated=is_est,
                status="success",
            )

        if on_complete and callable(on_complete):
            try:
                await on_complete(completed_answer, sources, None)
            except Exception as save_err:
                print(f"[CHAT_SAVE_ERROR] Failed to save conversation message: {save_err}")

        yield f"data: {json.dumps({'type': 'done'}, ensure_ascii=False)}\n\n"

    except Exception as exc:
        if company_id is not None:
            await record_usage(
                company_id=company_id,
                service_id=service_id,
                agent_id=agent.id,
                operation_type=operation_type,
                llm_provider=resolved_provider,
                model_name=resolved_model,
                prompt_tokens=estimate_tokens(prompt_for_fallback),
                completion_tokens=0,
                latency_ms=(time.perf_counter() - start_ts) * 1000,
                is_estimated=True,
                status="error",
            )
        yield f"data: {json.dumps({'type': 'error', 'error': str(exc)}, ensure_ascii=False)}\n\n"


