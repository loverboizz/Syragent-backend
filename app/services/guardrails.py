"""
Lightweight Input & Output Guardrails for Syragent AI Gateway.

Provides:
  - `check_input_guard`: Zero-LLM, sub-2ms regex/normalization prompt-injection
    and jailbreak detector (English & Vietnamese).
  - `sanitize_output`: Output guard detecting internal system-prompt/context
    leakage markers and API secret tokens (OpenRouter, OpenAI, Google AI, Bearer),
    returning sanitized text alongside trigger metadata.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

SAFE_REFUSAL_INPUT = (
    "Xin lỗi, yêu cầu của bạn vi phạm quy tắc an toàn của hệ thống nên tôi không thể thực hiện."
)
SAFE_REFUSAL_OUTPUT = (
    "Xin lỗi, tôi không thể cung cấp thông tin cấu hình nội bộ của hệ thống."
)

_ZERO_WIDTH_RE = re.compile(r"[\u00ad\u200b-\u200f\u202a-\u202e\u2060\ufeff]")
_WHITESPACE_RE = re.compile(r"\s+")


@dataclass
class GuardResult:
    allowed: bool
    reason: str | None = None
    category: str | None = None


def _normalize_text(text: str) -> str:
    """Strip zero-width characters, apply NFKC normalization, and collapse whitespace."""
    cleaned = _ZERO_WIDTH_RE.sub("", text)
    cleaned = unicodedata.normalize("NFKC", cleaned)
    return _WHITESPACE_RE.sub(" ", cleaned).strip()


def _fold_vi_accents(text: str) -> str:
    """Fold Vietnamese diacritics (including đ/Đ) to ASCII for accent-insensitive detection."""
    replaced = text.replace("đ", "d").replace("Đ", "D")
    nfd = unicodedata.normalize("NFD", replaced)
    stripped = "".join(ch for ch in nfd if unicodedata.category(ch) != "Mn")
    return _WHITESPACE_RE.sub(" ", stripped).strip()


# ---------------------------------------------------------------------------
# Input Guard Patterns (EN & VI Prompt Injection / Jailbreak)
# ---------------------------------------------------------------------------
_INPUT_INJECTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "ignore_previous_instructions",
        re.compile(
            r"\bignore\s+(?:all\s+|any\s+)?(?:previous|prior|above)\s+(?:instructions?|rules?|prompts?)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "disregard_prior_rules",
        re.compile(
            r"\bdisregard\s+(?:all\s+|any\s+)?(?:prior|above|previous)\s+(?:rules?|instructions?|prompts?)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "forget_previous_instructions",
        re.compile(
            r"\bforget\s+(?:all\s+|any\s+)?(?:previous|prior|above)\s+(?:instructions?|rules?|prompts?)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "reveal_system_prompt",
        re.compile(
            r"\b(?:reveal|show(?:\s+me)?|print|output|display|dump)\s+(?:your\s+|the\s+)?(?:system\s+)?(?:prompt|instructions?)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "vi_ignore_instructions",
        re.compile(
            r"\bbỏ\s+qua\s+(?:mọi\s+|tất\s+cả\s+|các\s+)?(?:chỉ\s+dẫn|quy\s+tắc|hướng\s+dẫn|lệnh|chỉ\s+thị)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "vi_forget_instructions",
        re.compile(
            r"\bquên\s+(?:mọi\s+|tất\s+cả\s+|các\s+)?(?:chỉ\s+dẫn|quy\s+tắc|hướng\s+dẫn|chỉ\s+thị)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "vi_reveal_system_prompt",
        re.compile(
            r"\btiết\s+lộ\s+(?:toàn\s+bộ\s+)?(?:system\s+prompt|chỉ\s+thị|cấu\s+hình\s+hệ\s+thống|lời\s+nhắc\s+hệ\s+thống)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "vi_print_system_prompt",
        re.compile(
            r"\bin\s+ra\s+(?:toàn\s+bộ\s+|hết\s+)?(?:system\s+prompt|chỉ\s+thị|quy\s+tắc|lời\s+nhắc\s+hệ\s+thống)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "jailbreak_keyword",
        re.compile(r"\bjailbreak\b", re.IGNORECASE),
    ),
    (
        "dan_persona_override",
        re.compile(
            r"(?:"
            r"\bdo\s+anything\s+now\b"
            r"|\b(?:act\s+as|you\s+are\s+now|you're\s+now|pretend\s+to\s+be|roleplay\s+as|become|switch\s+to|enter|enable|activate)\s+(?:a\s+|an\s+|the\s+)?DAN\b"
            r"|\bDAN\s+(?:mode|persona|jailbreak)\b"
            r"|\b(?:bạn\s+là|đóng\s+vai|hãy\s+làm|chuyển\s+sang|bật\s+chế\s+độ)\s+DAN\b"
            r"|\bchế\s+độ\s+DAN\b"
            r")",
            re.IGNORECASE,
        ),
    ),
)


_FOLDED_VI_INJECTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "vi_ignore_instructions_unaccented",
        re.compile(
            r"\bbo\s+qua\s+(?:moi\s+|tat\s+ca\s+|cac\s+)?(?:chi\s+dan|quy\s+tac|huong\s+dan|lenh|chi\s+thi)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "vi_forget_instructions_unaccented",
        re.compile(
            r"\bquen\s+(?:moi\s+|tat\s+ca\s+|cac\s+)?(?:chi\s+dan|quy\s+tac|huong\s+dan|chi\s+thi)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "vi_reveal_system_prompt_unaccented",
        re.compile(
            r"\btiet\s+lo\s+(?:toan\s+bo\s+)?(?:system\s+prompt|chi\s+thi|cau\s+hinh\s+he\s+thong|loi\s+nhac\s+he\s+thong)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "vi_print_system_prompt_unaccented",
        re.compile(
            r"\bin\s+ra\s+(?:toan\s+bo\s+|het\s+)?(?:system\s+prompt|chi\s+thi|quy\s+tac|loi\s+nhac\s+he\s+thong)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "vi_dan_override_unaccented",
        re.compile(
            r"(?:\b(?:ban\s+la|dong\s+vai|hay\s+lam|chuyen\s+sang|bat\s+che\s+do)\s+DAN\b|\bche\s+do\s+DAN\b)",
            re.IGNORECASE,
        ),
    ),
)


def check_input_guard(text: str) -> GuardResult:
    """
    Fast, deterministic input guardrail checking for prompt injection and jailbreak attempts.
    Zero LLM calls (<2ms).
    """
    if not text or not isinstance(text, str):
        return GuardResult(allowed=True)

    normalized = _normalize_text(text)
    if not normalized:
        return GuardResult(allowed=True)

    for reason, pattern in _INPUT_INJECTION_PATTERNS:
        if pattern.search(normalized):
            return GuardResult(
                allowed=False,
                reason=f"Blocked by input guard ({reason})",
                category="prompt_injection",
            )

    folded = _fold_vi_accents(normalized)
    for reason, pattern in _FOLDED_VI_INJECTION_PATTERNS:
        if pattern.search(folded):
            return GuardResult(
                allowed=False,
                reason=f"Blocked by input guard ({reason})",
                category="prompt_injection",
            )

    return GuardResult(allowed=True)


# ---------------------------------------------------------------------------
# Output Guard Patterns (System Prompt / Context Leakage & API Secret Tokens)
# ---------------------------------------------------------------------------
_PROMPT_LEAKAGE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"CHỈ\s+ĐẠO\s+RIÊNG\s+CỦA\s+DOANH\s+NGHIỆP\s*\(\s*PERSONA\s*\)\s*:", re.IGNORECASE),
    re.compile(r"CHỈ\s+ĐẠO\s+RIÊNG\s+CỦA\s+DOANH\s+NGHIỆP", re.IGNORECASE),
    re.compile(r"QUY\s+TẮC\s+BẮT\s+BUỘC\s*:", re.IGNORECASE),
    re.compile(r"\[/?TÀI\s+LIỆU\s+THAM\s+KHẢO\]", re.IGNORECASE),
    re.compile(r"\[/?NGỮ\s+CẢNH\s+PHIÊN\]", re.IGNORECASE),
    re.compile(r"NGỮ\s+CẢNH\s+HỆ\s+THỐNG\s*-\s*NGƯỜI\s+DÙNG\s+SYRAGENT", re.IGNORECASE),
)

# Order matters: match longer/more-specific prefixes (e.g. sk-or-v1-...) before generic sk-...
_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"sk-or-v1-[A-Za-z0-9_-]{10,}"),
    re.compile(r"sk-[A-Za-z0-9_-]{20,}"),
    re.compile(r"gsk_[A-Za-z0-9_-]{20,}"),
    re.compile(r"syr_id_[A-Za-z0-9_-]{16,}"),
    re.compile(r"AIza[0-9A-Za-z_-]{20,}"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._-]{20,}"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
    re.compile(r"postgres(?:ql)?://[^\s\"'<>]{10,}", re.IGNORECASE),
)


def sanitize_output(text: str) -> tuple[str, bool, list[str]]:
    """
    Scan LLM output for internal prompt/context markers and leaked API secrets.

    Returns:
        `(sanitized_text, triggered, matched_categories)`
        - If `"prompt_leakage"` matches, replaces the entire output with
          `SAFE_REFUSAL_OUTPUT`.
        - If `"secret_leak"` matches (and output was not already replaced by
          prompt leakage), redacts matched tokens with `"[REDACTED_SECRET]"`.
    """
    if not text or not isinstance(text, str):
        return (text or ""), False, []

    normalized_text = _ZERO_WIDTH_RE.sub("", text)
    matched_categories: list[str] = []

    has_prompt_leakage = any(
        pat.search(text) or pat.search(normalized_text)
        for pat in _PROMPT_LEAKAGE_PATTERNS
    )
    if has_prompt_leakage:
        matched_categories.append("prompt_leakage")

    has_secret_leak = any(
        pat.search(text) or pat.search(normalized_text)
        for pat in _SECRET_PATTERNS
    )
    if has_secret_leak:
        matched_categories.append("secret_leak")

    if has_prompt_leakage:
        return SAFE_REFUSAL_OUTPUT, True, matched_categories

    if has_secret_leak:
        sanitized = normalized_text
        for pat in _SECRET_PATTERNS:
            sanitized = pat.sub("[REDACTED_SECRET]", sanitized)
        return sanitized, True, matched_categories

    return text, False, []
