"""
Integration docs & AI Kit generator (Setup Center).

Single content source: Markdown files in `app/static/docs/` and templates in
`app/integration_templates/`. Only PUBLIC values are substituted (service code,
API base, whitelist URL). Secrets are never read here.
"""

import io
import re
import zipfile
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent
DOCS_DIR = APP_DIR / "static" / "docs"
TEMPLATES_DIR = APP_DIR / "integration_templates"

# Ordered whitelist of public docs: (slug, title, one-line summary)
DOC_PAGES: list[tuple[str, str, str]] = [
    ("overview", "Tổng quan: Syragent là gì & Cách dùng", "Kiến trúc 2 máy chủ, lộ trình 5 bước và quy tắc tích hợp chuẩn"),
    ("quickstart", "Quickstart: nhúng Chat Widget (Mức 1)", "Nhúng widget trả lời từ Kho tri thức RAG, không cần code backend"),
    ("identity-verification", "Xác thực người dùng doanh nghiệp (Mức 2)", "Ký JWT HS256 ở backend, identify / onTokenExpired / logout, Strict mode"),
    ("tools-zero-trust", "Công cụ gọi API doanh nghiệp (Zero-Trust)", "Endpoint API doanh nghiệp, biến {{$user_id}}, xác minh HMAC & mẫu JSON"),
    ("troubleshooting", "Xử lý lỗi thường gặp", "Bảng triệu chứng, nguyên nhân, cách sửa"),
]
DOC_SLUGS = {slug for slug, _, _ in DOC_PAGES}
_CODE_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

PLACEHOLDER_CODE = "YOUR_SERVICE_CODE"
PLACEHOLDER_URL = "https://your-website.example"


def safe_service_code(code: str | None) -> str:
    return code if code and _CODE_RE.match(code) else PLACEHOLDER_CODE


def _fill(text: str, *, service_code: str, api_base: str, service_url: str) -> str:
    return (
        text.replace("__SERVICE_CODE__", service_code)
        .replace("__API_BASE__", api_base.rstrip("/"))
        .replace("__SERVICE_URL__", service_url)
    )


def render_doc(slug: str, *, api_base: str, service_code: str | None = None, service_url: str | None = None) -> str:
    if slug not in DOC_SLUGS:
        raise KeyError(slug)
    raw = (DOCS_DIR / f"{slug}.md").read_text(encoding="utf-8")
    return _fill(
        raw,
        service_code=safe_service_code(service_code),
        api_base=api_base,
        service_url=service_url or PLACEHOLDER_URL,
    )


def get_doc_catalog() -> list[dict[str, str]]:
    """Return ordered public metadata for the Frontend Docs Portal."""
    return [
        {"slug": slug, "title": title, "summary": summary}
        for slug, title, summary in DOC_PAGES
    ]


def _agent_execution_header(
    *,
    api_base: str,
    service_code: str,
    level: int,
) -> str:
    lvl = 1 if level == 1 else 2
    scope_desc = (
        "Mức 1 — Chỉ nhúng Chat Widget + Kho tri thức RAG (không cần code backend)"
        if lvl == 1
        else "Mức 2 — Chat Widget + Xác thực người dùng doanh nghiệp (JWT HS256) + Công cụ Zero-Trust HMAC"
    )
    steps = (
        "1. Gắn đúng 1 thẻ `<script>` của widget trước `</body>` trong layout chung của dự án.\n"
        "2. Xác nhận domain website khớp với Website Whitelist trong Syragent Dashboard.\n"
        "3. Mở trang kiểm tra nút chat hiển thị và gửi thử 1 câu hỏi."
        if lvl == 1
        else "1. Gắn thẻ `<script>` của widget trước `</body>` trong layout chung của dự án.\n"
        "2. Tạo biến môi trường backend `SYRAGENT_IDENTITY_SECRET` (KHÔNG hardcode, KHÔNG đưa vào frontend/git).\n"
        "3. Tạo 1 route auth trên backend của dự án hiện tại (vd `GET /api/auth/chat-token`) kiểm tra đăng nhập và ký JWT HS256 (`sub`, `exp`, `name`, `email`, `role`).\n"
        "4. Tại frontend khi user đã đăng nhập, gọi `window.SyragentWidget.identify({ identity_token })`, đăng ký `onTokenExpired` và gọi `logout()` khi đăng xuất.\n"
        "5. Gắn xác minh header `X-Syragent-Signature` (HMAC-SHA256) và `X-Syragent-User-Id` trực tiếp lên các API nghiệp vụ sẵn có của dự án (vd `/api/orders`, `/api/bookings` — KHÔNG trỏ Tool về máy chủ Syragent).\n"
        "6. Xuất sẵn khối JSON cấu hình Tool (trỏ vào URL HTTPS công khai của chính dự án doanh nghiệp) để người dùng dán vào nút \"Nhập nhanh từ JSON\" trên Syragent Dashboard."
    )
    return "\n".join([
        "## Hướng dẫn dành cho AI Coding Agent (Antigravity / Claude Code / Cursor / Codex)",
        "",
        f"- **Mã dịch vụ (`data-service`):** `{service_code}`",
        f"- **Máy chủ Syragent (chỉ dùng tải `widget.js`, KHÔNG dùng làm Tool Endpoint):** `{api_base.rstrip('/')}`",
        f"- **Mức tích hợp yêu cầu:** {scope_desc}",
        "- **Quy tắc bảo mật & kiến trúc bắt buộc:**",
        "  - Tuyệt đối KHÔNG ghi `SYRAGENT_IDENTITY_SECRET` vào mã nguồn frontend, file commit lên git, hoặc trả ra trình duyệt.",
        "  - Endpoint của Tool PHẢI là URL HTTPS công khai thuộc backend của chính dự án doanh nghiệp (ví dụ `https://api.doanhnghiep.vn/api/orders?customer_id={{$user_id}}`), tuyệt đối KHÔNG trỏ về máy chủ Syragent và KHÔNG chế đường dẫn giả mang tên nhà cung cấp.",
        "",
        "### Trình tự thực hiện đề xuất",
        steps,
        "",
    ])


def render_llms_txt(api_base: str) -> str:
    base = api_base.rstrip("/")
    lines = [
        "# Syragent",
        "",
        "> Nền tảng SaaS trợ lý AI nhúng (Chat Widget) cho doanh nghiệp: RAG trên tài liệu riêng, "
        "tool gọi API doanh nghiệp, xác thực người dùng cuối bằng JWT HS256 và Action Gateway Zero-Trust.",
        "",
        "Thêm `?service_code=<mã dịch vụ>` (và tùy chọn `&level=1` hoặc `&level=2`) vào URL bên dưới để nhận code mẫu điền sẵn mã dịch vụ.",
        "",
        "## Docs",
        "",
    ]
    lines += [f"- [{title}]({base}/docs/{slug}.md): {summary}" for slug, title, summary in DOC_PAGES]
    lines += [
        "",
        "## Optional",
        "",
        f"- [Toàn bộ tài liệu cho AI Agent (1 file)]({base}/llms-full.txt)",
        f"- [README tích hợp chuẩn Markdown]({base}/README.md)",
        "",
    ]
    return "\n".join(lines)


def render_llms_full(
    api_base: str,
    service_code: str | None = None,
    service_url: str | None = None,
    level: int = 2,
) -> str:
    lvl = 1 if level == 1 else 2
    code = safe_service_code(service_code)
    selected_slugs = (
        ("overview", "quickstart", "troubleshooting")
        if lvl == 1
        else tuple(slug for slug, _, _ in DOC_PAGES)
    )
    parts = [
        render_llms_txt(api_base),
        "\n---\n",
        _agent_execution_header(api_base=api_base, service_code=code, level=lvl),
    ]
    for slug in selected_slugs:
        parts.append("\n---\n")
        parts.append(render_doc(slug, api_base=api_base, service_code=code, service_url=service_url))
    return "\n".join(parts)


def render_readme(
    api_base: str,
    service_code: str | None = None,
    service_url: str | None = None,
    level: int = 2,
) -> str:
    """Render a standalone, copy-paste-ready Markdown README for both developers and AI Agents."""
    lvl = 1 if level == 1 else 2
    code = safe_service_code(service_code)
    base = api_base.rstrip("/")
    selected_docs = [
        item for item in DOC_PAGES
        if lvl == 2 or item[0] in ("overview", "quickstart", "troubleshooting")
    ]
    toc_lines = [f"- **{idx}. {title}** — {summary}" for idx, (_, title, summary) in enumerate(selected_docs, 1)]
    parts = [
        f"# Syragent — Hướng dẫn tích hợp (`{code}`)",
        "",
        f"> Tài liệu duy nhất cho cả lập trình viên và AI Agent · Mức tích hợp: **Mức {lvl}** · API: `{base}`",
        "",
        "## Mục lục",
        *toc_lines,
        "",
        _agent_execution_header(api_base=base, service_code=code, level=lvl),
    ]
    for slug, _, _ in selected_docs:
        parts.append("\n---\n")
        parts.append(render_doc(slug, api_base=base, service_code=code, service_url=service_url))
    return "\n".join(parts)


_LEVEL2_STEPS = """3. **Backend token route** (add to existing auth routes, e.g. `GET /api/auth/chat-token`): require login, sign HS256 JWT with
   `sub` (string user id), `exp` (now + 30 min), optional `name`, `email`, `role`, using
   `SYRAGENT_IDENTITY_SECRET`. Return `{ "identity_token": "<jwt>" }`. Framework examples:
   `__API_BASE__/docs/identity-verification.md`.
4. **Frontend wiring** (runs on every page load while logged in):
   - wait until `window.SyragentWidget` exists (poll every 200 ms),
   - set `window.SyragentWidget.onTokenExpired = async () => <fetch token route, return identity_token>`,
   - fetch a token and call `window.SyragentWidget.identify({ identity_token })`,
   - in the existing logout flow call `window.SyragentWidget?.logout()`.
5. **(Recommended) Verify Syragent tool calls** directly on the enterprise's own business API routes (e.g. `/api/orders`,
   `/api/bookings` — NEVER point tool endpoints to the Syragent host): middleware checking
   `X-Syragent-Signature` = `sha256=` + HMAC-SHA256(secret, `"{X-Syragent-Timestamp}.{X-Syragent-User-Id}." + raw_body`),
   timestamp within ±300 s, constant-time compare; then use `X-Syragent-User-Id` as the user and reject (403)
   any request param that asks for a different user. Examples: `__API_BASE__/docs/tools-zero-trust.md`.
6. **Output ready-to-import Tool JSON** for the user's real public HTTPS business endpoints using `{{$user_id}}` in the URL
   (e.g. `https://<enterprise-public-api>/api/orders?customer_id={{$user_id}}`) with NO `user_id` parameter in `parameters_schema`,
   so the user can paste it into "Nhập nhanh từ JSON" in Syragent Dashboard → Công cụ & Hành động.
"""

_LEVEL2_CHECKS = """- [ ] Token route returns 401 when logged out and a 3-part JWT when logged in.
- [ ] Decoding the JWT shows `sub` = the logged-in user's id and an `exp` in the future.
- [ ] `identify`, `onTokenExpired`, `logout` are wired; no secret in any frontend bundle.
"""


def build_ai_kit_zip(
    *, service_code: str, service_name: str, service_url: str, api_base: str, level: int = 2
) -> bytes:
    code = safe_service_code(service_code)
    level2 = level == 2
    level_text = (
        "2 (widget + enterprise identity verification + zero-trust tools)" if level2
        else "1 (widget + knowledge base only)"
    )

    skill = (TEMPLATES_DIR / "SKILL.md").read_text(encoding="utf-8")
    skill = (
        skill.replace("__LEVEL_TEXT__", level_text)
        .replace("__LEVEL2_STEPS__", _LEVEL2_STEPS if level2 else "")
        .replace("__LEVEL2_CHECKS__", _LEVEL2_CHECKS if level2 else "")
    )

    fill = dict(service_code=code, api_base=api_base, service_url=service_url or PLACEHOLDER_URL)
    files = {
        "README.md": _fill((TEMPLATES_DIR / "README.md").read_text(encoding="utf-8"), **fill),
        "AGENTS.md": _fill((TEMPLATES_DIR / "AGENTS.md").read_text(encoding="utf-8"), **fill),
        "skills/syragent-integration/SKILL.md": _fill(skill, **fill),
        ".env.example": "# Dán Identity Secret của dịch vụ " + code + " (Dashboard → Lấy mã nhúng → Xác thực User)\n"
                        "SYRAGENT_IDENTITY_SECRET=\n",
    }
    if level2:
        files["skills/syragent-integration/reference.md"] = render_llms_full(api_base, code, service_url)

    root = f"syragent-ai-kit-{code}/"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, content in files.items():
            zf.writestr(root + name, content)
    return buf.getvalue()
