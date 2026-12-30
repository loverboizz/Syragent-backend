"""
Agent Runner Service (Multi-Model ReAct Orchestrator & Tracing).

Implements:
  1. Multi-Model ReAct Loop (Google Gemini native + OpenAI-compatible: DeepSeek, GPT-4o, OpenRouter, Groq)
  2. Native systemInstruction / system role separation (anti prompt-injection, no duplicate query)
  3. Parallel multi-tool-call execution in a single reasoning step
  4. Guaranteed Final Synthesis when `max_loops` is reached (never returns empty answer)
  5. Pre-execution JSON Schema Validation & Action Gateway integration (6.0s timeout, 4KB cap)
  6. Real token metering accumulation & execution tracing
"""

import asyncio
import json
import time
import uuid
from typing import Any

import httpx

from app.core.config import settings
from app.models.agent_tool import AgentTool
from app.services.tool_executor import execute_tool
from app.services.tool_validator import validate_arguments
from app.services.usage_service import estimate_tokens


class GeminiGeoBlockedError(RuntimeError):
    """Raised when Google Gemini direct endpoint rejects the server IP with geo-restriction."""


def is_gemini_geo_blocked(status_code: int, body_text: str) -> bool:
    """Detect Google Gemini 400 FAILED_PRECONDITION location restriction."""
    if status_code != 400:
        return False
    lower = (body_text or "").lower()
    return "user location is not supported" in lower or "failed_precondition" in lower


# ---------------------------------------------------------------------------
# Tracing & Observability Collector
# ---------------------------------------------------------------------------
class TraceCollector:
    """Collects real-time execution steps of an Agent run."""

    def __init__(self, query: str):
        self.trace_id = f"tr_{uuid.uuid4().hex[:8]}"
        self.query = query
        self.start_time = time.perf_counter()
        self.steps: list[dict[str, Any]] = []
        self.usage: dict[str, Any] | None = None

    def set_usage(
        self,
        prompt_tokens: int,
        completion_tokens: int,
        is_estimated: bool = False,
        model_name: str | None = None,
    ):
        p_tok = max(0, int(prompt_tokens or 0))
        c_tok = max(0, int(completion_tokens or 0))
        self.usage = {
            "prompt_tokens": p_tok,
            "completion_tokens": c_tok,
            "total_tokens": p_tok + c_tok,
            "is_estimated": bool(is_estimated),
            "model_name": model_name,
        }

    def add_thought(self, model: str, decision: str, thought: str, latency_ms: float):
        self.steps.append({
            "step_index": len(self.steps) + 1,
            "phase": "REASONING",
            "model": model,
            "decision": decision,
            "thought": thought,
            "latency_ms": latency_ms,
        })

    def add_validation(self, tool_name: str, passed: bool, error: str | None = None):
        self.steps.append({
            "step_index": len(self.steps) + 1,
            "phase": "VALIDATION",
            "tool_name": tool_name,
            "passed": passed,
            "error": error,
        })

    def add_tool_call(
        self,
        tool_name: str,
        endpoint: str,
        method: str,
        status_code: int | None,
        latency_ms: float,
        payload: Any,
        error: str | None = None,
    ):
        self.steps.append({
            "step_index": len(self.steps) + 1,
            "phase": "TOOL_EXECUTION",
            "tool_name": tool_name,
            "endpoint": endpoint,
            "method": method,
            "http_status": status_code,
            "latency_ms": latency_ms,
            "response_data": payload,
            "error": error,
        })

    def add_synthesis(self, model: str, latency_ms: float, text_snippet: str):
        self.steps.append({
            "step_index": len(self.steps) + 1,
            "phase": "RESPONSE_SYNTHESIS",
            "model": model,
            "latency_ms": latency_ms,
            "text_snippet": text_snippet[:150],
        })

    def to_dict(self) -> dict[str, Any]:
        total_latency = round((time.perf_counter() - self.start_time) * 1000, 2)
        tool_count = sum(1 for s in self.steps if s["phase"] == "TOOL_EXECUTION")
        result: dict[str, Any] = {
            "trace_id": self.trace_id,
            "query": self.query,
            "total_latency_ms": total_latency,
            "tool_calls_count": tool_count,
            "steps": self.steps,
        }
        if self.usage is not None:
            result["usage"] = self.usage
        return result

    def print_console_summary(self):
        """Prints a human-readable ladder trace to the backend console for developer debugging."""
        total_latency = round((time.perf_counter() - self.start_time) * 1000, 2)
        print("\n" + "=" * 65)
        print(f"[AGENT TRACE: {self.trace_id}] Total Latency: {total_latency}ms")
        print(f"User Query: \"{self.query}\"")
        print("-" * 65)
        for s in self.steps:
            phase = s["phase"]
            idx = s["step_index"]
            if phase == "REASONING":
                print(f" ├─ [{idx}. THOUGHT]: {s.get('decision')} | {str(s.get('thought', ''))[:80]} ({s.get('latency_ms')}ms)")
            elif phase == "VALIDATION":
                status_str = "PASSED" if s.get("passed") else f"FAILED ({s.get('error')})"
                print(f" ├─ [{idx}. VALIDATION]: Tool '{s.get('tool_name')}' -> {status_str}")
            elif phase == "TOOL_EXECUTION":
                print(f" ├─ [{idx}. ACTION GATEWAY]: {s.get('method')} {s.get('endpoint')} -> HTTP {s.get('http_status')} ({s.get('latency_ms')}ms)")
                if s.get("error"):
                    print(f" │    └─ [ERROR]: {s.get('error')}")
            elif phase == "RESPONSE_SYNTHESIS":
                print(f" └─ [{idx}. SYNTHESIS]: Generated answer via {s.get('model')} ({s.get('latency_ms')}ms)")
        print("=" * 65 + "\n")


# ---------------------------------------------------------------------------
# Format Tool Declarations for LLMs
# ---------------------------------------------------------------------------
def format_tools_for_gemini(tools: list[AgentTool]) -> list[dict[str, Any]]:
    """Format tools into Gemini functionDeclarations format."""
    declarations = []
    for t in tools:
        declarations.append({
            "name": t.name,
            "description": t.description,
            "parameters": t.parameters_schema if t.parameters_schema else {"type": "object", "properties": {}},
        })
    return [{"functionDeclarations": declarations}] if declarations else []


def format_tools_for_openai(tools: list[AgentTool]) -> list[dict[str, Any]]:
    """Format tools into OpenAI-compatible tools parameter format."""
    openai_tools = []
    for t in tools:
        openai_tools.append({
            "type": "function",
            "function": {
                "name": t.name,
                "description": t.description,
                "parameters": t.parameters_schema if t.parameters_schema else {"type": "object", "properties": {}},
            },
        })
    return openai_tools


async def _run_single_tool(
    tool_name: str,
    arguments: dict[str, Any],
    tool_map: dict[str, AgentTool],
    trace: TraceCollector,
    *,
    verified_user: Any = None,
    identity_secret: str | None = None,
    service_code: str | None = None,
    company_id: Any = None,
) -> Any:
    """Validate arguments and execute a single tool through the Action Gateway."""
    tool = tool_map.get(tool_name)
    if not tool:
        trace.add_validation(tool_name, False, "Tool not in registry")
        return {"error": f"Công cụ '{tool_name}' không tồn tại hoặc đã bị vô hiệu hóa."}

    valid, val_err = validate_arguments(tool.parameters_schema, arguments)
    trace.add_validation(tool_name, valid, val_err)
    if not valid:
        return {"error": f"Lỗi tham số: {val_err}. Vui lòng tự sửa lại tham số hoặc hỏi lại khách."}

    exec_res = await execute_tool(
        tool,
        arguments,
        timeout=6.0,
        verified_user=verified_user,
        identity_secret=identity_secret,
        service_code=service_code,
        company_id=company_id,
    )
    trace.add_tool_call(
        tool_name=tool.name,
        endpoint=tool.endpoint_url,
        method=tool.http_method.value if hasattr(tool.http_method, "value") else str(tool.http_method),
        status_code=exec_res["status_code"],
        latency_ms=exec_res["latency_ms"],
        payload=exec_res["data"],
        error=exec_res["error"],
    )
    return exec_res["data"] if exec_res["success"] else {"error": exec_res["error"]}


# ---------------------------------------------------------------------------
# ReAct Execution Core 1: Google Gemini Native API
# ---------------------------------------------------------------------------
async def run_react_agent_gemini(
    api_key: str,
    model_name: str,
    system_instruction: str,
    query: str,
    tools: list[AgentTool],
    trace: TraceCollector | None = None,
    max_loops: int = 3,
    messages: list[dict[str, str]] | None = None,
    temperature: float = 0.3,
    timeout_seconds: float = 45.0,
    verified_user: Any = None,
    identity_secret: str | None = None,
    service_code: str | None = None,
    company_id: Any = None,
) -> tuple[str, dict[str, Any]]:
    """
    Executes ReAct reasoning loop with Google Gemini API using native systemInstruction:
      - Supports multi-turn conversation history (`messages`)
      - Executes ALL parallel functionCall parts returned in a turn
      - Guarantees a final synthesis call if `max_loops` is reached
      - Raises `GeminiGeoBlockedError` on 400 location restriction for automatic fallback
    """
    if trace is None:
        trace = TraceCollector(query=query)

    target_model = model_name or "gemini-3.6-flash"
    if target_model.startswith("models/"):
        target_model = target_model[len("models/"):]
    if target_model in ["gemini-1.5-flash", "gemini-2.5-flash", "gemini-flash"]:
        target_model = "gemini-3.6-flash"
    elif target_model in ["gemini-1.5-pro", "gemini-2.5-pro", "gemini-pro"]:
        target_model = "gemini-3.1-pro-preview"

    url = f"https://generativelanguage.googleapis.com/v1beta/models/{target_model}:generateContent"
    gemini_headers = {
        "x-goog-api-key": api_key,
        "Content-Type": "application/json",
    }

    tool_map = {t.name: t for t in tools}
    gemini_tools = format_tools_for_gemini(tools)
    safe_temp = max(0.0, min(1.0, float(temperature if temperature is not None else 0.3)))

    # Build clean multi-turn contents (system instruction sent natively via systemInstruction)
    contents: list[dict[str, Any]] = []
    if messages:
        for m in messages:
            role = "model" if m.get("role") == "assistant" else "user"
            text_val = (m.get("content") or "").strip()
            if text_val:
                contents.append({"role": role, "parts": [{"text": text_val}]})
    if not contents:
        contents.append({"role": "user", "parts": [{"text": query}]})

    final_text = ""
    ended_on_tool_call = False
    loops = 0
    total_prompt_tokens = 0
    total_completion_tokens = 0
    has_real_usage = False

    def _accumulate_usage(res_data: dict[str, Any]):
        nonlocal total_prompt_tokens, total_completion_tokens, has_real_usage
        usage_meta = res_data.get("usageMetadata") or {}
        p_tok = int(usage_meta.get("promptTokenCount") or 0)
        c_tok = int(usage_meta.get("candidatesTokenCount") or 0)
        if p_tok > 0 or c_tok > 0:
            total_prompt_tokens += p_tok
            total_completion_tokens += c_tok
            has_real_usage = True

    def _finalize_usage(answer_text: str):
        if has_real_usage:
            trace.set_usage(
                prompt_tokens=total_prompt_tokens,
                completion_tokens=total_completion_tokens,
                is_estimated=False,
                model_name=target_model,
            )
        else:
            trace.set_usage(
                prompt_tokens=estimate_tokens(f"{system_instruction}\n{query}"),
                completion_tokens=estimate_tokens(answer_text),
                is_estimated=True,
                model_name=target_model,
            )

    def _build_payload(include_tools: bool) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "systemInstruction": {"parts": [{"text": system_instruction}]},
            "contents": contents,
            "generationConfig": {
                "temperature": safe_temp,
                "maxOutputTokens": 2048,
            },
        }
        if include_tools and gemini_tools:
            payload["tools"] = gemini_tools
        return payload

    async with httpx.AsyncClient(timeout=timeout_seconds) as client:
        while loops < max_loops:
            loops += 1
            call_start = time.perf_counter()
            res = await client.post(url, json=_build_payload(include_tools=True), headers=gemini_headers)
            call_latency = round((time.perf_counter() - call_start) * 1000, 2)

            if res.status_code != 200:
                if is_gemini_geo_blocked(res.status_code, res.text):
                    raise GeminiGeoBlockedError(f"Gemini Geo-Blocked ({res.status_code}): {res.text}")
                trace.add_thought(target_model, "ERROR", f"Gemini API error {res.status_code}", call_latency)
                err_msg = f"Xin lỗi, hệ thống AI tạm thời gặp sự cố ({res.status_code})."
                _finalize_usage(err_msg)
                return err_msg, trace.to_dict()

            res_data = res.json()
            _accumulate_usage(res_data)

            candidates = res_data.get("candidates", [])
            if not candidates:
                trace.add_thought(target_model, "NO_OUTPUT", "Không nhận được phản hồi từ AI", call_latency)
                no_out_msg = "Xin lỗi, hiện tại tôi không thể sinh câu trả lời."
                _finalize_usage(no_out_msg)
                return no_out_msg, trace.to_dict()

            content = candidates[0].get("content", {})
            parts = content.get("parts", [])

            # Collect ALL parallel functionCalls in this turn
            function_calls: list[dict[str, Any]] = []
            text_parts: list[str] = []
            for p in parts:
                if "functionCall" in p and isinstance(p["functionCall"], dict):
                    function_calls.append(p["functionCall"])
                if "text" in p and p["text"]:
                    text_parts.append(p["text"])

            text_response = "".join(text_parts).strip()

            if function_calls:
                ended_on_tool_call = True
                contents.append(content)

                prepared_calls: list[tuple[dict[str, Any], str, dict[str, Any]]] = []
                for fc in function_calls:
                    tool_name = fc.get("name") or ""
                    raw_args = fc.get("args")
                    arguments = raw_args if isinstance(raw_args, dict) else {}
                    trace.add_thought(
                        target_model,
                        "CALL_TOOL",
                        f"Kích hoạt công cụ '{tool_name}' với tham số: {json.dumps(arguments, ensure_ascii=False)}",
                        call_latency,
                    )
                    prepared_calls.append((fc, tool_name, arguments))

                observations = await asyncio.gather(
                    *(
                        _run_single_tool(
                            tool_name,
                            arguments,
                            tool_map,
                            trace,
                            verified_user=verified_user,
                            identity_secret=identity_secret,
                            service_code=service_code,
                            company_id=company_id,
                        )
                        for _, tool_name, arguments in prepared_calls
                    )
                )

                response_parts: list[dict[str, Any]] = []
                for (fc, tool_name, _), observation in zip(prepared_calls, observations):
                    fn_response_payload: dict[str, Any] = {
                        "name": tool_name,
                        "response": {"output": observation},
                    }
                    if "id" in fc:
                        fn_response_payload["id"] = fc["id"]
                    response_parts.append({"functionResponse": fn_response_payload})

                # Gemini 3.x requires role='user' for functionResponse parts
                contents.append({"role": "user", "parts": response_parts})
                continue

            # Final answer produced
            ended_on_tool_call = False
            final_text = text_response
            trace.add_synthesis(target_model, call_latency, final_text)
            break

        # Guaranteed Final Synthesis if max_loops ended on a tool call
        if not final_text and ended_on_tool_call:
            call_start = time.perf_counter()
            res = await client.post(url, json=_build_payload(include_tools=False), headers=gemini_headers)
            call_latency = round((time.perf_counter() - call_start) * 1000, 2)
            if res.status_code == 200:
                res_data = res.json()
                _accumulate_usage(res_data)
                candidates = res_data.get("candidates", [])
                if candidates:
                    parts = candidates[0].get("content", {}).get("parts", [])
                    final_text = "".join(p.get("text", "") for p in parts if p.get("text")).strip()
                    trace.add_synthesis(target_model, call_latency, final_text)

    if not final_text:
        final_text = "Xin lỗi, tôi đã thu thập dữ liệu nhưng chưa thể tổng hợp câu trả lời hoàn chỉnh. Vui lòng thử hỏi lại cụ thể hơn."

    _finalize_usage(final_text)
    if settings.is_development:
        trace.print_console_summary()
    return final_text, trace.to_dict()


# ---------------------------------------------------------------------------
# ReAct Execution Core 2: OpenAI-Compatible (OpenAI, OpenRouter, DeepSeek, Groq)
# ---------------------------------------------------------------------------
async def run_react_agent_openai(
    api_key: str,
    model_name: str,
    system_instruction: str,
    query: str,
    tools: list[AgentTool],
    base_url: str = "https://api.openai.com/v1/chat/completions",
    trace: TraceCollector | None = None,
    max_loops: int = 3,
    messages: list[dict[str, str]] | None = None,
    temperature: float = 0.3,
    timeout_seconds: float = 45.0,
    verified_user: Any = None,
    identity_secret: str | None = None,
    service_code: str | None = None,
    company_id: Any = None,
) -> tuple[str, dict[str, Any]]:
    """
    Executes ReAct reasoning loop on any OpenAI-compatible Chat Completions endpoint
    (OpenAI, DeepSeek, OpenRouter, Groq — including Claude & Gemini routed via OpenRouter):
      - Uses native `role: "system"` + multi-turn message array
      - Supports parallel `tool_calls` in a single turn
      - Guarantees a final synthesis pass if `max_loops` is reached
      - Accumulates exact `usage.prompt_tokens` & `usage.completion_tokens`
    """
    if trace is None:
        trace = TraceCollector(query=query)

    target_model = model_name or "gpt-4o-mini"
    tool_map = {t.name: t for t in tools}
    openai_tools = format_tools_for_openai(tools)
    safe_temp = max(0.0, min(1.0, float(temperature if temperature is not None else 0.3)))

    chat_messages: list[dict[str, Any]] = [
        {"role": "system", "content": system_instruction}
    ]
    if messages:
        for m in messages:
            role = "assistant" if m.get("role") == "assistant" else "user"
            text_val = (m.get("content") or "").strip()
            if text_val:
                chat_messages.append({"role": role, "content": text_val})
    else:
        chat_messages.append({"role": "user", "content": query})

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    final_text = ""
    ended_on_tool_call = False
    loops = 0
    total_prompt_tokens = 0
    total_completion_tokens = 0
    has_real_usage = False

    def _accumulate_usage(res_data: dict[str, Any]):
        nonlocal total_prompt_tokens, total_completion_tokens, has_real_usage
        u = res_data.get("usage") or {}
        p_tok = int(u.get("prompt_tokens") or 0)
        c_tok = int(u.get("completion_tokens") or 0)
        if p_tok > 0 or c_tok > 0:
            total_prompt_tokens += p_tok
            total_completion_tokens += c_tok
            has_real_usage = True

    def _finalize_usage(answer_text: str):
        if has_real_usage:
            trace.set_usage(
                prompt_tokens=total_prompt_tokens,
                completion_tokens=total_completion_tokens,
                is_estimated=False,
                model_name=target_model,
            )
        else:
            trace.set_usage(
                prompt_tokens=estimate_tokens(f"{system_instruction}\n{query}"),
                completion_tokens=estimate_tokens(answer_text),
                is_estimated=True,
                model_name=target_model,
            )

    def _build_payload(include_tools: bool) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": target_model,
            "messages": chat_messages,
            "temperature": safe_temp,
            "max_tokens": 2048,
        }
        if include_tools and openai_tools:
            payload["tools"] = openai_tools
            payload["tool_choice"] = "auto"
        return payload

    async with httpx.AsyncClient(timeout=timeout_seconds) as client:
        while loops < max_loops:
            loops += 1
            call_start = time.perf_counter()
            res = await client.post(base_url, json=_build_payload(include_tools=True), headers=headers)
            call_latency = round((time.perf_counter() - call_start) * 1000, 2)

            if res.status_code != 200:
                short_err = (res.text or "").strip()[:200]
                print(f"[REACT_OPENAI_ERROR] model={target_model} status={res.status_code}: {short_err}")
                trace.add_thought(
                    target_model,
                    "ERROR",
                    f"LLM API error {res.status_code}: {short_err}",
                    call_latency,
                )
                err_msg = f"Xin lỗi, hệ thống AI tạm thời gặp sự cố ({res.status_code})."
                _finalize_usage(err_msg)
                return err_msg, trace.to_dict()

            res_data = res.json()
            _accumulate_usage(res_data)

            choices = res_data.get("choices", [])
            if not choices:
                trace.add_thought(target_model, "NO_OUTPUT", "Không nhận được phản hồi từ AI", call_latency)
                no_out_msg = "Xin lỗi, hiện tại tôi không thể sinh câu trả lời."
                _finalize_usage(no_out_msg)
                return no_out_msg, trace.to_dict()

            assistant_msg = choices[0].get("message", {}) or {}
            tool_calls = assistant_msg.get("tool_calls") or []
            content_text = (assistant_msg.get("content") or "").strip()

            if tool_calls:
                ended_on_tool_call = True
                # Preserve exact assistant message with tool_calls for conversation continuity
                chat_messages.append({
                    "role": "assistant",
                    "content": assistant_msg.get("content"),
                    "tool_calls": tool_calls,
                })

                prepared_openai_calls: list[tuple[str, str, dict[str, Any], str | None]] = []
                for tc in tool_calls:
                    tc_id = tc.get("id") or f"call_{uuid.uuid4().hex[:8]}"
                    fn = tc.get("function") or {}
                    tool_name = fn.get("name") or ""
                    raw_args = fn.get("arguments")

                    if isinstance(raw_args, dict):
                        arguments = raw_args
                        parse_err = None
                    else:
                        try:
                            parsed = json.loads(raw_args) if raw_args else {}
                            if isinstance(parsed, dict):
                                arguments = parsed
                                parse_err = None
                            else:
                                arguments = {}
                                parse_err = "JSON tham số phải là một object hợp lệ."
                        except Exception as je:
                            arguments = {}
                            parse_err = f"JSON tham số không hợp lệ: {je}"

                    trace.add_thought(
                        target_model,
                        "CALL_TOOL",
                        f"Kích hoạt công cụ '{tool_name}' với tham số: {json.dumps(arguments, ensure_ascii=False)}",
                        call_latency,
                    )
                    prepared_openai_calls.append((tc_id, tool_name, arguments, parse_err))

                async def _exec_prepared(item: tuple[str, str, dict[str, Any], str | None]) -> Any:
                    _, t_name, t_args, p_err = item
                    if p_err:
                        trace.add_validation(t_name, False, p_err)
                        return {"error": p_err}
                    return await _run_single_tool(
                        t_name,
                        t_args,
                        tool_map,
                        trace,
                        verified_user=verified_user,
                        identity_secret=identity_secret,
                        service_code=service_code,
                        company_id=company_id,
                    )

                observations = await asyncio.gather(*(_exec_prepared(item) for item in prepared_openai_calls))

                for (tc_id, tool_name, _, _), observation in zip(prepared_openai_calls, observations):
                    chat_messages.append({
                        "role": "tool",
                        "tool_call_id": tc_id,
                        "name": tool_name,
                        "content": json.dumps(observation, ensure_ascii=False),
                    })
                continue

            # Final natural-language answer produced
            ended_on_tool_call = False
            final_text = content_text
            trace.add_synthesis(target_model, call_latency, final_text)
            break

        # Guaranteed Final Synthesis if max_loops ended on a tool call
        if not final_text and ended_on_tool_call:
            call_start = time.perf_counter()
            res = await client.post(base_url, json=_build_payload(include_tools=False), headers=headers)
            call_latency = round((time.perf_counter() - call_start) * 1000, 2)
            if res.status_code == 200:
                res_data = res.json()
                _accumulate_usage(res_data)
                choices = res_data.get("choices", [])
                if choices:
                    final_text = (choices[0].get("message", {}).get("content") or "").strip()
                    trace.add_synthesis(target_model, call_latency, final_text)

    if not final_text:
        final_text = "Xin lỗi, tôi đã thu thập dữ liệu nhưng chưa thể tổng hợp câu trả lời hoàn chỉnh. Vui lòng thử hỏi lại cụ thể hơn."

    _finalize_usage(final_text)
    if settings.is_development:
        trace.print_console_summary()
    return final_text, trace.to_dict()
