# Syragent Quickstart: nhúng Chat Widget (Mức 1)

> Dịch vụ: `__SERVICE_CODE__` · Máy chủ Syragent (tải Widget): `__API_BASE__` · Website được phép (whitelist): `__SERVICE_URL__`

Mức 1 cho trợ lý AI trả lời từ Kho tri thức (RAG). Không cần viết code backend.

## 1. Điều kiện
- Đã tạo dịch vụ trên Syragent Dashboard và nạp ít nhất 1 tài liệu ở **Kho Tri thức & RAG**.
- Domain website trùng với whitelist `__SERVICE_URL__` (khác port vẫn được, khác domain sẽ bị chặn 403).

## 2. Nhúng widget
Dán đoạn sau ngay trước thẻ `</body>` của layout chung (mọi trang đều dùng):

```html
<script src="__API_BASE__/widget.js" data-service="__SERVICE_CODE__" defer></script>
```

Theo framework:
- **HTML / PHP / Laravel Blade / Django template:** dán vào file layout gốc (`layouts/app.blade.php`, `base.html`...).
- **React (Vite/CRA):** dán vào `index.html`.
- **Next.js (App Router):** trong `app/layout.tsx`:
  ```tsx
  import Script from "next/script";
  // trong <body>:
  <Script src="__API_BASE__/widget.js" data-service="__SERVICE_CODE__" strategy="afterInteractive" />
  ```

## 3. Kiểm tra
1. Mở website, thấy nút chat ở góc màn hình.
2. Trên Dashboard → chọn dịch vụ `__SERVICE_CODE__` → **Tổng quan dịch vụ**, bước "Nhúng Chat Widget lên website" tự động chuyển xanh (cập nhật tối đa 10 phút một lần).
3. Gửi thử một câu hỏi có trong tài liệu và kiểm tra phản hồi tại tab **Cuộc trò chuyện**.

Muốn trợ lý nhận diện khách đã đăng nhập và gọi API nghiệp vụ của bạn (đơn hàng, hợp đồng...): xem tiếp `identity-verification.md` rồi `tools-zero-trust.md`.
