# Syragent: Xác thực người dùng doanh nghiệp (Mức 2)

> Dịch vụ: `__SERVICE_CODE__` · API: `__API_BASE__`

Website của bạn ký một **JWT HS256** cho người dùng đang đăng nhập rồi đưa cho widget. Syragent kiểm tra chữ ký bằng **Identity Secret** của dịch vụ, từ đó biết chính xác khách là ai. Đây là cùng mô hình "Identity Verification" của Intercom/Zendesk.

## Hai chuỗi hay bị nhầm

| | Identity Secret | identity_token |
| :--- | :--- | :--- |
| Là gì | Khóa bí mật của dịch vụ | JWT cấp cho từng khách |
| Lấy ở đâu | Dashboard → chọn dịch vụ → Cài đặt dịch vụ → Xác thực người dùng → Copy | Backend của bạn ký ra |
| Dạng | Chuỗi ngẫu nhiên, không có dấu chấm | `eyJ...`.`eyJ...`.`...` (3 phần) |
| Để ở đâu | Chỉ biến môi trường backend `SYRAGENT_IDENTITY_SECRET` | Gửi xuống frontend, truyền vào `identify()` |

**Tuyệt đối không** đặt Identity Secret trong code frontend, file commit lên git hoặc gửi qua chat.

## 1. Biến môi trường (backend)

**Cách lấy Identity Secret trên Syragent Dashboard:**
1. Đăng nhập **Syragent Dashboard** → chọn dịch vụ `__SERVICE_CODE__` ở danh sách dịch vụ.
2. Trong thanh điều hướng bên trái, vào **Cài đặt dịch vụ** → mục **Xác thực người dùng doanh nghiệp (Mức 2)**.
3. Bấm **Copy** ở ô **Identity Secret** (chuỗi bắt đầu bằng `syr_id_...`; yêu cầu tài khoản có quyền `service:update`).
4. Dán vào file `.env` (hoặc mục **Environment Variables** trên server) ở **Backend của doanh nghiệp**, sau đó khởi động lại backend:

```env
SYRAGENT_IDENTITY_SECRET=syr_id_...   # dán Identity Secret vừa copy, không kèm dấu < > hay ngoặc kép thừa
```

## 2. Route ký token (backend)
Yêu cầu: route chỉ trả token cho người **đã đăng nhập**, `sub` lấy từ session phía server (không nhận từ client).

Claims:
| Claim | Bắt buộc | Ghi chú |
| :--- | :--- | :--- |
| `sub` | Có | ID người dùng thật trong DB của bạn, dạng chuỗi |
| `exp` | Có | UNIX timestamp. Khuyến nghị 30–60 phút |
| `name`, `email`, `role` | Không | Hiển thị cho nhân viên CSKH, dùng cho `{{$user_email}}`, `{{$user_role}}` |

**Express (Node.js)** — `npm i jsonwebtoken`
```js
import jwt from "jsonwebtoken";

app.get("/api/syragent-token", requireAuth, (req, res) => {
  const identity_token = jwt.sign(
    { sub: String(req.user.id), name: req.user.name, email: req.user.email, role: req.user.role },
    process.env.SYRAGENT_IDENTITY_SECRET,
    { algorithm: "HS256", expiresIn: "30m" }
  );
  res.json({ identity_token });
});
```

**Next.js (App Router)** — `app/api/syragent-token/route.ts`
```ts
import jwt from "jsonwebtoken";
import { auth } from "@/auth"; // cơ chế đăng nhập sẵn có của dự án

export async function GET() {
  const session = await auth();
  if (!session?.user) return new Response("Unauthorized", { status: 401 });
  const identity_token = jwt.sign(
    { sub: String(session.user.id), name: session.user.name, email: session.user.email },
    process.env.SYRAGENT_IDENTITY_SECRET!,
    { algorithm: "HS256", expiresIn: "30m" }
  );
  return Response.json({ identity_token });
}
```

**FastAPI (Python)** — `pip install pyjwt`
```python
import os, time, jwt
from fastapi import Depends

@app.get("/api/syragent-token")
def syragent_token(user = Depends(get_current_user)):
    token = jwt.encode(
        {"sub": str(user.id), "name": user.name, "email": user.email, "role": user.role,
         "exp": int(time.time()) + 1800},
        os.environ["SYRAGENT_IDENTITY_SECRET"],
        algorithm="HS256",
    )
    return {"identity_token": token}
```

**Django** — `pip install pyjwt`
```python
import os, time, jwt
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse

@login_required
def syragent_token(request):
    u = request.user
    token = jwt.encode(
        {"sub": str(u.pk), "name": u.get_full_name(), "email": u.email, "exp": int(time.time()) + 1800},
        os.environ["SYRAGENT_IDENTITY_SECRET"], algorithm="HS256",
    )
    return JsonResponse({"identity_token": token})
```

**Laravel (PHP)** — `composer require firebase/php-jwt`
```php
use Firebase\JWT\JWT;

Route::middleware('auth')->get('/api/syragent-token', function () {
    $u = auth()->user();
    $token = JWT::encode([
        'sub' => (string) $u->id, 'name' => $u->name, 'email' => $u->email,
        'exp' => time() + 1800,
    ], env('SYRAGENT_IDENTITY_SECRET'), 'HS256');
    return ['identity_token' => $token];
});
```

## 3. Frontend: gắn token vào widget
Widget đã nhúng theo `quickstart.md`. Sau khi người dùng đăng nhập (và mỗi lần tải trang khi đang đăng nhập):

```js
async function fetchSyragentToken() {
  const r = await fetch("/api/syragent-token", { credentials: "same-origin" });
  return r.ok ? (await r.json()).identity_token : "";
}

function whenSyragentReady(cb) {
  if (window.SyragentWidget) return cb(window.SyragentWidget);
  const t = setInterval(() => window.SyragentWidget && (clearInterval(t), cb(window.SyragentWidget)), 200);
}

whenSyragentReady(async (w) => {
  w.onTokenExpired = fetchSyragentToken;          // token hết hạn giữa phiên: widget tự xin token mới và gửi lại tin nhắn
  const token = await fetchSyragentToken();
  if (token) await w.identify({ identity_token: token });
});

// Khi người dùng đăng xuất:
window.SyragentWidget?.logout();
```

Trang render phía server có thể truyền thẳng: `<script src="__API_BASE__/widget.js" data-service="__SERVICE_CODE__" data-identity-token="{{ token }}" defer></script>`.

## 4. Chế độ Hybrid và Strict
- **Hybrid (mặc định):** khách chưa đăng nhập vẫn hỏi đáp tri thức. Tool có `{{$user_id}}` từ chối khách ẩn danh.
- **Strict:** mọi request không có JWT hợp lệ bị từ chối 401. Dùng cho hệ thống nội bộ/ERP.

## 5. Mã lỗi
Lỗi 401 trả `detail = { "code": ..., "message": ... }`:
- `identity_expired`: token hết hạn → gán `onTokenExpired`.
- `identity_invalid`: sai chữ ký / thiếu `sub`, `exp` / sai định dạng.
- `identity_required`: Strict mode nhưng không gửi token.

## 6. Kiểm tra
1. Đăng nhập trên website của bạn và gửi thử 1 tin nhắn qua Chat Widget.
2. Mở Syragent Dashboard → chọn dịch vụ `__SERVICE_CODE__` → tab **Cuộc trò chuyện**: phiên chat mới phải hiển thị tên/email thật của người dùng và nhãn **"Đã xác thực"**.
3. Thử đăng xuất trên website: khung chat tự động xóa phiên cũ và không còn thấy lịch sử của tài khoản trước.
