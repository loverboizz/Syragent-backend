# Syragent AI Kit — dịch vụ `__SERVICE_CODE__`

Bộ file giúp AI coding agent (Antigravity, Claude Code, Cursor...) tự tích hợp Syragent vào dự án của bạn.
**Không chứa Identity Secret.** Bạn tự dán secret vào file `.env` của backend.

## Đặt file vào đâu

| Công cụ | Agent Skill | Rules |
| :--- | :--- | :--- |
| Antigravity | `skills/syragent-integration/` → `.agents/skills/syragent-integration/` | `AGENTS.md` → thư mục gốc dự án |
| Claude Code | `skills/syragent-integration/` → `.claude/skills/syragent-integration/` | Nội dung `AGENTS.md` → thêm vào `CLAUDE.md` |
| Cursor / Codex / khác | (không cần) | `AGENTS.md` → thư mục gốc dự án |

Sau đó copy `.env.example` sang `.env` của backend và dán Identity Secret
(Dashboard → Quản lý Dịch vụ → Lấy mã nhúng → Xác thực User doanh nghiệp → Copy).

## Câu lệnh gợi ý cho agent
> Tích hợp Syragent vào dự án này theo skill syragent-integration.

## Tham chiếu
- Tài liệu đầy đủ cho AI: `__API_BASE__/llms-full.txt`
- Lỗi thường gặp: `__API_BASE__/docs/troubleshooting.md`
