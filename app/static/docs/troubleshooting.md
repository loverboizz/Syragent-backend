# Syragent: Xử lý lỗi thường gặp

> Dịch vụ: `__SERVICE_CODE__` · API: `__API_BASE__`

| Triệu chứng | Nguyên nhân | Cách sửa |
| :--- | :--- | :--- |
| Không thấy nút chat | Thẻ `<script>` chưa nằm trong layout chung, hoặc sai URL widget | Kiểm tra `__API_BASE__/widget.js` mở được và thẻ có `data-service="__SERVICE_CODE__"` |
| `Service not found or is currently inactive/paused` | `data-service` sai mã, hoặc dịch vụ đang tắt | So mã với cột "Mã dịch vụ" trên Dashboard, bật lại dịch vụ |
| `Forbidden: Domain not whitelisted` (403) | Domain website khác whitelist `__SERVICE_URL__` | Sửa Website Whitelist của dịch vụ cho đúng domain |
| `identity_invalid` báo sai định dạng JWT | Truyền nhầm Identity Secret (`syr_id_...`) hoặc cả object JSON vào `identify()` | Chỉ truyền chuỗi `eyJ...` (3 phần ngăn cách bởi dấu chấm) do backend ký |
| `identity_invalid` / "Sai chữ ký" | `SYRAGENT_IDENTITY_SECRET` khác secret của dịch vụ, dính `< >`/khoảng trắng, đã xoay khóa, hoặc secret của dịch vụ khác | Copy lại secret đúng dịch vụ, khởi động lại backend sau khi đổi biến môi trường |
| `identity_expired`, widget báo "Phiên đăng nhập đã hết hạn" | Token quá `exp`, chưa gán `onTokenExpired` | Gán `window.SyragentWidget.onTokenExpired` trả token mới |
| `identity_required` | Bật Strict mode nhưng khách chưa có token | Gọi `identify()` trước khi chat, hoặc tắt Strict |
| AI chào đúng tên nhưng không tra được đơn | Tool chưa dùng `{{$user_id}}`, API lỗi, hoặc backend Syragent không gọi tới được API | Bấm Test tool với user giả lập, đọc HTTP status trả về |
| Tool trả "Không cho phép gọi địa chỉ localhost..." | Backend Syragent ở production không gọi được `localhost`/IP nội bộ | Dùng URL HTTPS công khai (deploy hoặc tunnel như ngrok/cloudflared) |
| API của bạn trả 401 với request từ Syragent | Xác minh chữ ký sai: quên tiền tố `sha256=`, ký body đã parse thay vì body thô, lệch đồng hồ > 300s | Ký đúng `"{ts}.{uid}." + raw_body`, so sánh cả tiền tố |
| Đăng xuất rồi vẫn thấy lịch sử chat cũ | Chưa gọi `logout()` | Gọi `window.SyragentWidget?.logout()` trong luồng đăng xuất |
