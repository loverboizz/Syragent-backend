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
    ("quickstart", "Quickstart: nhúng Chat Widget", "Nhúng widget trả lời từ Kho tri thức, không cần backend"),
    ("identity-verification", "Xác thực người dùng doanh nghiệp", "Ký JWT HS256, identify / onTokenExpired / logout, Strict mode"),
    ("tools-zero-trust", "Tool cá nhân hóa Zero-Trust", "{{$user_id}}, header X-Syragent-*, xác minh chữ ký tại API"),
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


def render_llms_txt(api_base: str) -> str:
    base = api_base.rstrip("/")
    lines = [
        "# Syragent",
        "",
        "> Nền tảng SaaS trợ lý AI nhúng (Chat Widget) cho doanh nghiệp: RAG trên tài liệu riêng, "
        "tool gọi API doanh nghiệp, xác thực người dùng cuối bằng JWT HS256 và Action Gateway Zero-Trust.",
        "",
        "Thêm `?service_code=<mã dịch vụ>` vào URL bất kỳ trang bên dưới để nhận code mẫu điền sẵn mã dịch vụ.",
        "",
        "## Docs",
        "",
    ]
    lines += [f"- [{title}]({base}/docs/{slug}.md): {summary}" for slug, title, summary in DOC_PAGES]
    lines += ["", "## Optional", "", f"- [Toàn bộ tài liệu trong 1 file]({base}/llms-full.txt)", ""]
    return "\n".join(lines)


def render_llms_full(api_base: str, service_code: str | None = None, service_url: str | None = None) -> str:
    parts = [render_llms_txt(api_base)]
    for slug, _, _ in DOC_PAGES:
        parts.append("\n---\n")
        parts.append(render_doc(slug, api_base=api_base, service_code=service_code, service_url=service_url))
    return "\n".join(parts)


_LEVEL2_STEPS = """3. **Backend token route** (e.g. `GET /api/syragent-token`): require login, sign HS256 JWT with
   `sub` (string user id), `exp` (now + 30 min), optional `name`, `email`, `role`, using
   `SYRAGENT_IDENTITY_SECRET`. Return `{ "identity_token": "<jwt>" }`. Framework examples:
   `__API_BASE__/docs/identity-verification.md`.
4. **Frontend wiring** (runs on every page load while logged in):
   - wait until `window.SyragentWidget` exists (poll every 200 ms),
   - set `window.SyragentWidget.onTokenExpired = async () => <fetch token route, return identity_token>`,
   - fetch a token and call `window.SyragentWidget.identify({ identity_token })`,
   - in the existing logout flow call `window.SyragentWidget?.logout()`.
5. **(Recommended) Verify Syragent tool calls** on APIs exposed to Syragent tools: middleware checking
   `X-Syragent-Signature` = `sha256=` + HMAC-SHA256(secret, `"{X-Syragent-Timestamp}.{X-Syragent-User-Id}." + raw_body`),
   timestamp within ±300 s, constant-time compare; then use `X-Syragent-User-Id` as the user and reject (403)
   any request param that asks for a different user. Examples: `__API_BASE__/docs/tools-zero-trust.md`.
6. **Tell the user** to configure tools in Syragent Dashboard with `{{$user_id}}` in the URL
   (e.g. `https://<public-api>/orders?customer_id={{$user_id}}`) and NOT to declare `user_id` as a tool parameter.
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
