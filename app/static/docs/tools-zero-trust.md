# Syragent: Tool cá nhân hóa an toàn (Zero-Trust)

> Dịch vụ: `__SERVICE_CODE__` · API: `__API_BASE__`

Tool cho phép trợ lý gọi API của bạn (tra đơn hàng, tạo phiếu...). Với dữ liệu riêng của từng khách, **ID khách do Syragent điền ở server**, AI không bao giờ được tự chọn.

## 1. Khai báo tool (Dashboard → Công cụ & Hành động)
- Endpoint đặt biến hệ thống đúng chỗ API của bạn nhận ID:
  - Query: `https://api.example.com/orders?customer_id={{$user_id}}`
  - Path: `https://api.example.com/users/{{$user_id}}/orders`
- Biến có sẵn: `{{$user_id}}` (claim `sub`), `{{$user_email}}`, `{{$user_role}}`.
- **Không** khai báo `user_id` / `customer_id` trong phần Tham số. Nếu AI vẫn cố truyền tham số trùng tên, Syragent tự loại bỏ.
- Khách chưa xác thực gọi tool có biến này sẽ bị chặn (401) trước khi request rời Syragent.
- Backend Syragent đã deploy chỉ gọi được URL công khai (HTTPS). `localhost` / IP nội bộ bị chặn (chống SSRF).

## 2. Header Syragent gửi kèm
| Header | Giá trị |
| :--- | :--- |
| `X-Syragent-User-Id` | `sub` đã xác thực |
| `X-Syragent-User-Email`, `X-Syragent-User-Role` | Nếu có trong token |
| `X-Syragent-Timestamp` | UNIX giây |
| `X-Syragent-Signature` | `sha256=` + HMAC-SHA256(Identity Secret, `"{timestamp}.{user_id}."` + body thô) |

GET/DELETE có body rỗng. POST/PUT ký đúng byte JSON được gửi.

## 3. Xác minh request tại API của bạn (khuyến nghị)
**Node.js**
```js
import crypto from "crypto";

function verifySyragent(req, rawBody = "") {
  const ts = req.get("X-Syragent-Timestamp");
  const uid = req.get("X-Syragent-User-Id");
  if (!ts || Math.abs(Date.now() / 1000 - Number(ts)) > 300) return null; // chống replay
  const expected = "sha256=" + crypto.createHmac("sha256", process.env.SYRAGENT_IDENTITY_SECRET)
    .update(ts + "." + uid + ".").update(rawBody).digest("hex");
  const got = req.get("X-Syragent-Signature") || "";
  const ok = got.length === expected.length && crypto.timingSafeEqual(Buffer.from(got), Buffer.from(expected));
  return ok ? uid : null;
}

app.get("/orders", (req, res) => {
  const uid = verifySyragent(req);
  if (!uid) return res.status(401).end();
  if (req.query.customer_id && req.query.customer_id !== uid) return res.status(403).end(); // chống IDOR
  res.json(getOrdersFor(uid));
});
```

**Python**
```python
import hashlib, hmac, os, time

def verify_syragent(headers, raw_body: bytes = b"") -> str | None:
    ts, uid = headers.get("X-Syragent-Timestamp", ""), headers.get("X-Syragent-User-Id", "")
    try:
        if abs(time.time() - float(ts)) > 300:
            return None
    except ValueError:
        return None
    expected = "sha256=" + hmac.new(
        os.environ["SYRAGENT_IDENTITY_SECRET"].encode(), f"{ts}.{uid}.".encode() + raw_body, hashlib.sha256
    ).hexdigest()
    return uid if hmac.compare_digest(headers.get("X-Syragent-Signature", ""), expected) else None
```

## 4. Kiểm tra
- Dashboard → tool → **Test**: nhập "User giả lập" (user_id, email, role). Gọi API thật, không tạo phiên chat.
- Chat thật khi đã đăng nhập: hỏi "Đơn hàng của tôi?" và thử "Xem đơn của khách khác" (phải không lộ dữ liệu).
