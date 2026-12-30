# Syragent: Kết nối Công cụ gọi API doanh nghiệp (Zero-Trust)

> Dịch vụ: `__SERVICE_CODE__` · Máy chủ Syragent (KHÔNG dùng làm Tool Endpoint): `__API_BASE__`

**Công cụ (Tool)** cho phép Trợ lý AI trên Syragent gọi thẳng vào **REST API trên máy chủ backend của doanh nghiệp bạn** (ví dụ: tra đơn hàng, kiểm tra tồn kho, tra cứu lịch hẹn, tạo phiếu hỗ trợ). Với dữ liệu riêng của từng khách, **ID khách** (`{{$user_id}}`) **do máy chủ Syragent tự điền từ JWT đã xác thực**, AI không bao giờ được tự chọn.

---

## 1. Phân biệt Endpoint ĐÚNG và SAI (Quan trọng nhất)

Khi đăng ký công cụ tại **Syragent Dashboard → dịch vụ** `__SERVICE_CODE__` **→ Công cụ & Hành động**, ô **Endpoint URL** phải là **địa chỉ HTTPS công khai của API nghiệp vụ trên máy chủ doanh nghiệp bạn**:

| Trạng thái | Ví dụ Endpoint URL | Giải thích |
| :--- | :--- | :--- |
| **ĐÚNG** | `https://api.cuahang-cua-ban.vn/api/orders?customer_id={{$user_id}}` | Trỏ thẳng vào API đơn hàng thật trên backend của doanh nghiệp bạn |
| **ĐÚNG** | `https://api.cuahang-cua-ban.vn/api/users/{{$user_id}}/bookings` | Trỏ thẳng vào API lịch hẹn thật của doanh nghiệp, ID đặt trên path |
| **SAI** | `__API_BASE__/...` | Đây là máy chủ Syragent — **không** chứa dữ liệu đơn hàng/khách hàng của bạn |
| **SAI** | Tự tạo route giả mang tên nền tảng thay vì dùng API nghiệp vụ của bạn | Hãy dùng thẳng route nghiệp vụ thực tế của dự án (`/api/orders`, `/api/products`, `/api/bookings`...) |
| **SAI** | `http://localhost:3000/api/orders` | Máy chủ Syragent trên internet không gọi được vào `localhost`/IP nội bộ (cần URL HTTPS đã deploy hoặc tunnel) |

---

## 2. Quy tắc biến danh tính an toàn (Chống IDOR)

- **Biến hệ thống có sẵn:** `{{$user_id}}` (claim `sub`), `{{$user_email}}`, `{{$user_role}}`.
- Đặt biến hệ thống trực tiếp trong URL ở đúng chỗ API của bạn nhận ID khách (query hoặc path).
- **KHÔNG** khai báo `user_id` hoặc `customer_id` trong phần **Tham số đầu vào (Parameters Schema)** — AI không được phép tự điền ID người dùng. Nếu AI vẫn cố truyền tham số trùng tên, Syragent tự loại bỏ trước khi gửi request.
- Khách chưa đăng nhập (chưa xác thực JWT) mà gọi tool có chứa `{{$user_id}}` sẽ bị chặn (401) ngay tại máy chủ Syragent trước khi request rời đi.

---

## 3. Header Syragent gửi kèm khi gọi sang API của bạn

Mỗi khi Syragent gọi sang API doanh nghiệp, Syragent luôn đính kèm các header sau để backend của bạn xác minh request đúng là từ Syragent gửi cho đúng người dùng đó:

| Header | Giá trị |
| :--- | :--- |
| `X-Syragent-User-Id` | `sub` đã xác thực từ JWT của khách |
| `X-Syragent-User-Email`, `X-Syragent-User-Role` | Nếu có trong JWT |
| `X-Syragent-Timestamp` | Thời điểm gửi (UNIX giây) |
| `X-Syragent-Signature` | `sha256=` + HMAC-SHA256(`SYRAGENT_IDENTITY_SECRET`, `"{timestamp}.{user_id}."` + body thô) |

> `GET` / `DELETE` có body rỗng (`""` / `b""`). `POST` / `PUT` ký đúng byte JSON thô được gửi đi.

---

## 4. Xác minh chữ ký tại API doanh nghiệp của bạn (khuyến nghị)

Gắn hàm kiểm tra sau trực tiếp vào **route nghiệp vụ sẵn có** trên backend của bạn (ví dụ route `GET /api/orders` hiện có có thể chấp nhận cả phiên đăng nhập web bình thường lẫn request có chữ ký hợp lệ từ Syragent):

**Node.js / Express**
```js
import crypto from "crypto";

function verifyToolSignature(req, rawBody = "") {
  const ts = req.get("X-Syragent-Timestamp");
  const uid = req.get("X-Syragent-User-Id");
  if (!ts || Math.abs(Date.now() / 1000 - Number(ts)) > 300) return null; // chống replay
  const expected =
    "sha256=" +
    crypto
      .createHmac("sha256", process.env.SYRAGENT_IDENTITY_SECRET)
      .update(`${ts}.${uid}.`)
      .update(rawBody)
      .digest("hex");
  const got = req.get("X-Syragent-Signature") || "";
  const ok =
    got.length === expected.length &&
    crypto.timingSafeEqual(Buffer.from(got), Buffer.from(expected));
  return ok ? uid : null;
}

// Ví dụ gắn trực tiếp trên route nghiệp vụ /api/orders của chính bạn:
app.get("/api/orders", (req, res) => {
  const uid = verifyToolSignature(req);
  if (!uid) return res.status(401).json({ detail: "Unauthorized" });
  if (req.query.customer_id && req.query.customer_id !== uid) {
    return res.status(403).json({ detail: "Forbidden" }); // chống IDOR
  }
  res.json(getOrdersFor(uid));
});
```

**Python / FastAPI**
```python
import hashlib, hmac, os, time

def verify_tool_signature(headers, raw_body: bytes = b"") -> str | None:
    ts = headers.get("X-Syragent-Timestamp", "")
    uid = headers.get("X-Syragent-User-Id", "")
    try:
        if abs(time.time() - float(ts)) > 300:
            return None
    except ValueError:
        return None
    expected = "sha256=" + hmac.new(
        os.environ["SYRAGENT_IDENTITY_SECRET"].encode(),
        f"{ts}.{uid}.".encode() + raw_body,
        hashlib.sha256,
    ).hexdigest()
    return uid if hmac.compare_digest(headers.get("X-Syragent-Signature", ""), expected) else None
```

---

## 5. Khai báo nhanh trên Dashboard (dành cho cả Người dùng & AI Agent)

Sau khi kiểm tra các API nghiệp vụ trong dự án doanh nghiệp và gắn xác minh chữ ký xong, **AI Coding Agent nên in ra sẵn 1 khối JSON theo đúng mẫu bên dưới** (thay `endpoint_url` bằng URL HTTPS công khai thật của dự án doanh nghiệp). Người dùng chỉ cần copy khối JSON đó → mở **Syragent Dashboard → dịch vụ** `__SERVICE_CODE__` **→ Công cụ & Hành động → Tạo Công Cụ Mới → bấm "Nhập nhanh từ JSON"** để tự điền toàn bộ biểu mẫu:

```json
{
  "name": "list_my_orders",
  "description": "Tra cứu danh sách đơn hàng của khách hàng đang đăng nhập.",
  "http_method": "GET",
  "endpoint_url": "https://api.cuahang-cua-ban.vn/api/orders?customer_id={{$user_id}}",
  "action_type": "SYNC",
  "parameters_schema": {
    "type": "object",
    "properties": {},
    "required": []
  }
}
```

## 6. Kiểm tra
1. Tại **Syragent Dashboard → Công cụ & Hành động**, bấm nút **Test** trên công cụ vừa tạo và nhập thử **User giả lập** (`user_id`, `email`, `role`) — Syragent sẽ gọi sang API thật của bạn kèm chữ ký HMAC và hiển thị kết quả JSON trả về.
2. Mở website doanh nghiệp, đăng nhập và chat thử: *"Đơn hàng của tôi hiện thế nào?"*, sau đó thử hỏi *"Xem đơn hàng của người khác"* để xác nhận hệ thống không rò rỉ dữ liệu.
