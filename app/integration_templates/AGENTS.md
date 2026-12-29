# Syragent (AI chat widget)

This project embeds the Syragent widget for service `__SERVICE_CODE__` (`__API_BASE__/widget.js`).

- Identity Secret lives ONLY in backend env `SYRAGENT_IDENTITY_SECRET`. Never in frontend, never committed.
- Identity tokens: HS256 JWT signed by our backend, `sub` = server-side user id, `exp` required (30–60 min).
- Frontend: `SyragentWidget.identify({ identity_token })` after login, `SyragentWidget.onTokenExpired = <fn returning new token>`, `SyragentWidget.logout()` on logout.
- APIs called by Syragent tools should verify `X-Syragent-Signature` = `sha256=` + HMAC-SHA256(secret, `"{X-Syragent-Timestamp}.{X-Syragent-User-Id}." + raw_body`) within ±300s, and must use the signed user id, not request params.
- Detailed instructions: `skills/syragent-integration/SKILL.md` · Reference: `__API_BASE__/llms-full.txt`
