---
name: syragent-integration
description: Integrate the Syragent AI chat widget into this project, including enterprise end-user identity verification (HS256 JWT) and zero-trust tools. Use when the user asks to install, set up, embed, or fix Syragent, the Syragent widget, or Syragent identity/JWT.
---

# Syragent integration

## Fixed parameters for this project
- SERVICE_CODE: `__SERVICE_CODE__`
- WIDGET_URL: `__API_BASE__/widget.js`
- SYRAGENT_HOST (widget & chat platform only — NEVER use as a Tool endpoint): `__API_BASE__`
- Whitelisted website: `__SERVICE_URL__`
- Integration level: __LEVEL_TEXT__

Full reference (read when unsure): `__API_BASE__/llms-full.txt`

## Hard rules
1. NEVER put the Identity Secret in frontend code, in committed files, or in chat. Read it only from the backend environment variable `SYRAGENT_IDENTITY_SECRET`. If it is missing, add it to `.env.example` empty and ask the user to fill `.env`.
2. The JWT `sub` MUST come from the server-side authenticated session (never from request params/body).
3. Every token MUST have `exp` (30–60 minutes). Algorithm is HS256.
4. Do not change the project's existing auth system; reuse its "current user" mechanism.
5. Keep changes minimal and follow the project's existing code style.
6. Tool endpoints MUST point to this enterprise project's own public HTTPS business APIs (e.g. `https://<your-api>/api/orders?customer_id={{$user_id}}`) — NEVER point tools to Syragent's host and NEVER invent vendor-prefixed wrapper paths for business APIs.

## Workflow
1. **Inspect the project**: detect frontend (plain HTML / React / Next.js / Vue / server templates) and backend (Express, Next.js route handlers, FastAPI, Django, Laravel, ...). Find the shared layout and the existing login/logout flow and "current user" helper.
2. **Embed the widget** in the shared layout, before `</body>`:
   `<script src="__API_BASE__/widget.js" data-service="__SERVICE_CODE__" defer></script>`
   (Next.js App Router: use `next/script` with `strategy="afterInteractive"` in `app/layout.tsx`.)
__LEVEL2_STEPS__
## Self-check before finishing
- [ ] Widget script appears exactly once in the rendered HTML with `data-service="__SERVICE_CODE__"`.
__LEVEL2_CHECKS__- [ ] `git diff` contains no secret values.

Then tell the user to open Syragent Dashboard → choose service `__SERVICE_CODE__` → "Tổng quan dịch vụ" to confirm the setup steps turn green, and check the "Cuộc trò chuyện" tab for the "Đã xác thực" badge. Common errors: `__API_BASE__/docs/troubleshooting.md`.
