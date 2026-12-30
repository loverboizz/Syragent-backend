# Syragent là gì & Cách hoạt động

> Dịch vụ: `__SERVICE_CODE__` · Máy chủ Syragent (chỉ dùng tải Widget & xử lý chat): `__API_BASE__`

## 1. Syragent dùng để làm gì?
**Syragent** là nền tảng cung cấp **Trợ lý AI nhúng (Chat Widget)** cho website hoặc ứng dụng doanh nghiệp. Bạn không cần tự xây hạ tầng AI, vector database hay gọi LLM thủ công — Syragent đảm nhiệm toàn bộ phần AI và kết nối an toàn với hệ thống sẵn có của bạn:

1. **Hỏi đáp từ tài liệu riêng (RAG):** Trợ lý tự động trả lời câu hỏi dựa trên file PDF, Word, Excel, văn bản hoặc trang web bạn tải lên trong **Kho Tri thức & RAG**.
2. **Nhận diện khách đã đăng nhập (Mức 2 — tùy chọn):** Biết chính xác khách đang chat là ai thông qua chữ ký JWT HS256 do backend của bạn cấp.
3. **Gọi API nghiệp vụ thật của doanh nghiệp (Tools Zero-Trust — tùy chọn):** Khi khách hỏi thông tin cá nhân (tra đơn hàng, kiểm tra tồn kho, đặt lịch...), Syragent gọi sang **API trên máy chủ của bạn** để lấy dữ liệu thời gian thực.

---

## 2. Kiến trúc 2 máy chủ tách biệt (Đọc kỹ trước khi tích hợp)

Hệ thống luôn gồm **2 máy chủ hoàn toàn độc lập**:

| Thành phần | Thuộc về ai? | Vai trò | Ví dụ URL |
| :--- | :--- | :--- | :--- |
| **Máy chủ Syragent** | Nền tảng Syragent | Lưu tài liệu RAG, chạy LLM, cung cấp file `widget.js`, lưu lịch sử chat | `__API_BASE__` |
| **Website & Backend doanh nghiệp** | **Dự án hiện tại của bạn** | Chứa giao diện web, phiên đăng nhập người dùng, database đơn hàng / khách hàng / sản phẩm | `https://api.ten-mien-cua-ban.vn` |

### Hai chiều kết nối
- **Chiều 1 (Website của bạn → Syragent):** Trình duyệt tải `__API_BASE__/widget.js` với `data-service="__SERVICE_CODE__"` để hiển thị khung chat. Ở Mức 2, frontend gọi API auth của chính bạn để lấy `identity_token` rồi truyền vào `window.SyragentWidget.identify(...)`.
- **Chiều 2 (Syragent → Backend của bạn):** Khi AI cần dữ liệu thật (ví dụ tra đơn hàng của khách), Syragent gửi HTTP request đến **API nghiệp vụ sẵn có trên Backend của bạn** (ví dụ `GET https://api.ten-mien-cua-ban.vn/orders?customer_id={{$user_id}}`) kèm chữ ký HMAC `X-Syragent-Signature`.

### Quy tắc chống hiểu nhầm (bắt buộc cho cả Lập trình viên & AI Agent)
- **KHÔNG** điền URL của Syragent (`__API_BASE__`) vào ô Endpoint khi đăng ký Công cụ (Tool) — máy chủ Syragent không chứa dữ liệu nghiệp vụ của doanh nghiệp bạn.
- **KHÔNG** tạo route giả đặt tên theo nhà cung cấp cho API nghiệp vụ. Hãy dùng thẳng các route nghiệp vụ thực tế sẵn có trong dự án của bạn (ví dụ `/api/orders`, `/api/bookings`, `/api/customers/me`...) và gắn middleware xác minh chữ ký `X-Syragent-Signature`.
- **KHÔNG** đưa `SYRAGENT_IDENTITY_SECRET` vào mã nguồn frontend, file commit lên Git hay trình duyệt.

---

## 3. Lộ trình triển khai theo đúng thứ tự

### Giai đoạn A — Chạy ngay trợ lý hỏi đáp tài liệu (Mức 1 · 5 phút, không cần sửa backend)
1. **Bước 1 — Nạp Kho Tri thức (RAG):** Vào dịch vụ `__SERVICE_CODE__` → **Kho Tri thức & RAG**, tải lên tài liệu giới thiệu, bảng giá hoặc câu hỏi thường gặp.
2. **Bước 2 — Nhúng Chat Widget:** Dán đúng 1 dòng `<script>` trong tài liệu `quickstart.md` vào layout gốc của website (đảm bảo domain khớp Website Whitelist).
3. **Bước 3 — Kiểm tra hội thoại đầu tiên:** Mở website, hỏi thử 1 câu có trong tài liệu và kiểm tra kết quả tại tab **Cuộc trò chuyện**.

> Nếu website của bạn chỉ cần AI tư vấn sản phẩm/chính sách công khai, bạn **có thể dừng ở đây** — hệ thống đã hoàn chỉnh!

### Giai đoạn B — Cá nhân hóa theo từng người dùng & tra cứu dữ liệu thật (Mức 2 · tùy chọn)
4. **Bước 4 — Xác thực người dùng doanh nghiệp:** Xem `identity-verification.md` — đặt `SYRAGENT_IDENTITY_SECRET` vào `.env` backend của bạn, tạo 1 route auth ký JWT HS256 (ví dụ `GET /api/auth/chat-token`) và gắn `identify` / `onTokenExpired` / `logout` ở frontend.
5. **Bước 5 — Kết nối Công cụ gọi API doanh nghiệp:** Xem `tools-zero-trust.md` — bảo vệ API nghiệp vụ trên backend của bạn bằng HMAC `X-Syragent-Signature`, sau đó đăng ký URL công khai (HTTPS) của chính API đó vào tab **Công cụ & Hành động** trên Syragent Dashboard.
