"""Setup Center: docs/llms.txt routes, AI Kit contents (no secrets), setup-status, widget-seen tracking."""
import asyncio
import io
import uuid
import zipfile
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import httpx

from app.main import app
from app.services.integration_docs import DOC_SLUGS, build_ai_kit_zip, render_llms_txt

SECRET_LIKE = "super-secret-identity-value-123"


async def test_public_docs_routes():
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        r = await c.get("/llms.txt")
        assert r.status_code == 200 and "text/markdown" in r.headers["content-type"]
        for slug in DOC_SLUGS:
            assert f"http://test/docs/{slug}.md" in r.text

        r = await c.get("/docs/identity-verification.md", params={"service_code": "shop-pee"})
        assert r.status_code == 200
        assert 'data-service="shop-pee"' in r.text and "__SERVICE_CODE__" not in r.text
        assert "http://test/widget.js" in r.text

        # Invalid code falls back to placeholder (no HTML/script injection into docs)
        r = await c.get("/docs/quickstart.md", params={"service_code": '"><script>'})
        assert "<script>" not in r.text.split("```html")[1].split("```")[0].replace("<script src", "")
        assert "YOUR_SERVICE_CODE" in r.text

        for bad in ["/docs/secret.md", "/docs/..%2F..%2F.env.md", "/docs/%2e%2e.md"]:
            assert (await c.get(bad)).status_code == 404, bad

        r = await c.get("/llms-full.txt")
        assert r.status_code == 200 and "Xử lý lỗi thường gặp" in r.text
        assert "Hướng dẫn dành cho AI Coding Agent" in r.text
        assert "Syragent là gì & Cách hoạt động" in r.text
        assert "/api/syragent" not in r.text.lower()

        # Level 1 llms-full.txt should stay concise without Level 2 JWT/HMAC chapters
        r1 = await c.get("/llms-full.txt", params={"service_code": "shop-pee", "level": 1})
        assert r1.status_code == 200
        assert 'data-service="shop-pee"' in r1.text
        assert "Syragent là gì & Cách hoạt động" in r1.text
        assert "# Syragent: Xác thực người dùng doanh nghiệp" not in r1.text
        assert "# Syragent: Kết nối Công cụ gọi API doanh nghiệp" not in r1.text

        # /README.md standalone & downloadable
        r_readme = await c.get("/README.md", params={"service_code": "shop-pee", "level": 2, "download": "true"})
        assert r_readme.status_code == 200
        assert "text/markdown" in r_readme.headers["content-type"]
        assert "SYRAGENT_README_shop-pee.md" in r_readme.headers.get("content-disposition", "")
        assert "## Mục lục" in r_readme.text and 'data-service="shop-pee"' in r_readme.text
        assert "/api/syragent" not in r_readme.text.lower()

        # Public docs catalog JSON (overview must be chapter #1)
        r_cat = await c.get("/api/v1/public/docs")
        assert r_cat.status_code == 200
        cat_data = r_cat.json()
        assert len(cat_data["docs"]) == len(DOC_SLUGS)
        assert cat_data["docs"][0]["slug"] == "overview"
        assert cat_data["readme_md"] == "http://test/README.md"

        # Every single doc slug must avoid misleading /api/syragent examples
        for slug in DOC_SLUGS:
            r_slug = await c.get(f"/docs/{slug}.md", params={"service_code": "shop-pee"})
            assert r_slug.status_code == 200
            assert "/api/syragent" not in r_slug.text.lower(), slug
    print("[PASS] /llms.txt, /llms-full.txt (L1/L2), /README.md, /docs/*.md, /api/v1/public/docs")


def test_ai_kit_zip():
    for level in (1, 2):
        data = build_ai_kit_zip(
            service_code="shop-pee", service_name="abcShop",
            service_url="http://127.0.0.1:9000/", api_base="https://api.syragent.test", level=level,
        )
        zf = zipfile.ZipFile(io.BytesIO(data))
        names = set(zf.namelist())
        root = "syragent-ai-kit-shop-pee/"
        assert {root + "README.md", root + "AGENTS.md", root + ".env.example",
                root + "skills/syragent-integration/SKILL.md"} <= names, names
        all_text = "".join(zf.read(n).decode("utf-8") for n in names)
        assert SECRET_LIKE not in all_text
        assert "__SERVICE_CODE__" not in all_text and "__API_BASE__" not in all_text and "__LEVEL" not in all_text
        env = zf.read(root + ".env.example").decode()
        assert env.strip().endswith("SYRAGENT_IDENTITY_SECRET="), env
        skill = zf.read(root + "skills/syragent-integration/SKILL.md").decode()
        assert skill.startswith("---\nname: syragent-integration\n")
        assert 'data-service="shop-pee"' in skill
        assert ("onTokenExpired" in skill) == (level == 2)
    print("[PASS] AI Kit zip: SKILL.md frontmatter, filled params, empty .env, no secret, level 1/2")


class _Res:
    def __init__(self, v):
        self.v = v

    def scalar_one_or_none(self):
        return self.v

    def scalar_one(self):
        return self.v

    def scalars(self):
        return SimpleNamespace(all=lambda: self.v)


class _FakeDB:
    def __init__(self, values):
        self.values = list(values)
        self.commits = 0

    async def execute(self, _stmt):
        return _Res(self.values.pop(0))

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        pass


async def test_setup_status():
    from app.api.v1 import services as svc_api

    svc = SimpleNamespace(
        id=uuid.uuid4(), code="shop-pee", service_url="http://127.0.0.1:9000/", is_active=True,
        require_verified_identity=False, widget_last_seen_at=None, widget_last_seen_origin=None,
    )
    agent = SimpleNamespace(id=uuid.uuid4())
    tool = SimpleNamespace(name="get_my_orders", endpoint_url="https://x/orders?customer_id={{$user_id}}")

    async def _fake_access(*_a, **_k):
        return svc

    # agent, chunk count, tools, sessions, verified sessions, tool successes
    db = _FakeDB([agent, 5, [tool], 3, 0, 0])
    with patch.object(svc_api, "verify_service_access", _fake_access):
        res = await svc_api.get_service_setup_status(svc.id, current_user=None, db=db)
    done = {s["key"]: s["done"] for s in res["steps"]}
    assert done == {"knowledge": True, "widget": False, "first_chat": True, "identity": False, "identity_tool": False}
    assert any("{{$user_id}}" in w for w in res["warnings"]), res["warnings"]

    svc.widget_last_seen_at = datetime.now(timezone.utc)
    svc.widget_last_seen_origin = "http://127.0.0.1:9000"
    db = _FakeDB([agent, 5, [tool], 3, 2, 4])
    with patch.object(svc_api, "verify_service_access", _fake_access):
        res = await svc_api.get_service_setup_status(svc.id, current_user=None, db=db)
    assert all(s["done"] for s in res["steps"]) and res["warnings"] == []
    print("[PASS] setup-status: auto-detected steps + {{$user_id}} warning")


async def test_widget_seen_throttle():
    from app.api.v1.chat import _record_widget_seen

    svc = SimpleNamespace(widget_last_seen_at=None, widget_last_seen_origin=None)
    db = _FakeDB([])
    await _record_widget_seen(db, svc, "http://127.0.0.1:9000/some/page?x=1")
    assert svc.widget_last_seen_origin == "http://127.0.0.1:9000" and db.commits == 1
    await _record_widget_seen(db, svc, "http://127.0.0.1:9000/")
    assert db.commits == 1  # throttled
    svc.widget_last_seen_at -= timedelta(minutes=11)
    await _record_widget_seen(db, svc, "http://127.0.0.1:9000/")
    assert db.commits == 2
    await _record_widget_seen(db, svc, None)
    await _record_widget_seen(db, svc, "file:///C:/x.html")
    assert db.commits == 2
    print("[PASS] widget install detection: origin normalized, 10-min throttle, ignores file:// and missing origin")


if __name__ == "__main__":
    asyncio.run(test_public_docs_routes())
    test_ai_kit_zip()
    asyncio.run(test_setup_status())
    asyncio.run(test_widget_seen_throttle())
    print("[ALL SETUP CENTER TESTS PASS]")
