"""
Black-Box Acceptance & Regression Tests for Phase B: Living Knowledge Base & Smart Hybrid RAG.

Verifies (100% offline with deterministic mocks & FastAPI ASGITransport):
  1. Markdown table & list preservation in `split_text` (defaults: chunk_size=800, chunk_overlap=120, `\n` join)
  2. `PATCH /{chunk_id}` conditional re-embedding, unchanged/toggle skip, empty content rejection
  3. `POST /upload` with `replace_existing=True` (atomic replace after embedding; failure preserves existing chunks)
  4. `POST /qa` & `POST /url` (strict Anti-SSRF: private/metadata IPs, `/api/v1/sandbox/` bypass, DNS-to-private, 3xx, non-text CT, >2MB, valid HTML re-sync)
  5. Active filtering (`is_active=True` in both legs) & Hybrid Search RRF (`0.0..1.0` normalization, keyword token-count ranking, embedding-failure degradation)
  6. `GET /sources` (coalesced NULL source, no 50-row cap), `GET ""` ordering (`chunk_index ASC NULLS LAST`), `PATCH /sources/toggle` routing & bulk update, `POST /search-test`
"""

import asyncio
import inspect
import os
import socket
import sys
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from sqlalchemy.dialects import postgresql

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost:5432/test")
os.environ.setdefault("SECRET_KEY", "test-secret-key-for-unit-tests-only")
os.environ.setdefault("ENCRYPTION_KEY", "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=")

sys.path.insert(0, os.path.abspath("."))

from app.api.v1 import documents as documents_api
from app.core.database import get_db
from app.core.deps import get_current_active_user
from app.main import app
from app.models.agent import Agent
from app.models.knowledge_chunk import KnowledgeChunk
from app.models.service import Service
from app.models.user import User, UserRole
from app.services import document_processor, rag_service


def _compile_sql(stmt) -> str:
    return str(stmt.compile(dialect=postgresql.dialect()))


class _FakeResult:
    def __init__(self, *, first_val=None, scalar_val=None, rows=None, rowcount: int = 0):
        self._first = first_val
        self._scalar = scalar_val
        self._rows = list(rows) if rows is not None else []
        self.rowcount = rowcount

    def first(self):
        return self._first

    def scalar_one_or_none(self):
        return self._scalar

    def scalars(self):
        return self

    def all(self):
        return self._rows


class _FakeDB:
    def __init__(self, results: list[_FakeResult] | None = None):
        self._results = list(results or [])
        self.statements: list[str] = []
        self.added: list[object] = []
        self.flushed = False

    async def execute(self, stmt):
        self.statements.append(_compile_sql(stmt))
        if self._results:
            return self._results.pop(0)
        return _FakeResult()

    def add(self, obj):
        self.added.append(obj)

    async def flush(self):
        self.flushed = True


class _MockStreamResponse:
    def __init__(self, status_code: int, headers: dict[str, str] | None = None, chunks: list[bytes] | None = None):
        self.status_code = status_code
        self.headers = headers or {}
        self._chunks = list(chunks or [])

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def aiter_bytes(self):
        for c in self._chunks:
            yield c


class _MockStreamAsyncClient:
    def __init__(self, response: _MockStreamResponse):
        self._response = response

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def stream(self, method: str, url: str, headers: dict | None = None):
        return self._response


def _make_context():
    now = datetime.now(timezone.utc)
    company_id = uuid.uuid4()
    service_id = uuid.uuid4()
    agent_id = uuid.uuid4()

    service = Service(
        id=service_id,
        company_id=company_id,
        name="Knowledge Test Service",
        code="kb-test",
        service_url="https://kb.example.com",
        is_active=True,
    )
    agent = Agent(
        id=agent_id,
        service_id=service_id,
        llm_provider="google",
        model_name="models/gemini-3.6-flash",
        temperature=0.3,
    )
    admin = User(
        id=uuid.uuid4(),
        company_id=company_id,
        full_name="KB Admin",
        email="kb-admin@acme.vn",
        hashed_password="x",
        role=UserRole.SUPER_ADMIN,
        is_active=True,
        service_scope_mode="ALL",
        token_version=1,
        created_at=now,
    )
    admin.user_permissions = []
    admin.service_scopes = []
    return agent, service, admin


def test_markdown_table_and_list_preservation_in_split_text():
    sig = inspect.signature(document_processor.split_text)
    assert sig.parameters["chunk_size"].default == 800
    assert sig.parameters["chunk_overlap"].default == 120

    table_rows = "\n".join(
        [
            "| Mã SP | Tên gói dịch vụ | Giá niêm yết | Bảo hành |",
            "| --- | --- | --- | --- |",
        ]
        + [
            f"| SKU-{i:03d} | Gói Doanh Nghiệp Hạng {i} | {i * 100}.000đ/tháng | 12 tháng |"
            for i in range(1, 30)
        ]
    )
    bullet_list = "\n".join(f"- Quyền lợi số {i}: Hỗ trợ kỹ thuật 24/7 cho gói {i}" for i in range(1, 15))
    doc = f"## Bảng giá chi tiết\n\n{table_rows}\n\n## Danh sách quyền lợi\n\n{bullet_list}"

    chunks = document_processor.split_text(doc)
    assert len(chunks) >= 2, f"Expected multi-chunk split, got {len(chunks)}"
    for idx, ch in enumerate(chunks):
        assert "\n" in ch, f"Chunk {idx} collapsed newlines"

    table_chunks = [c for c in chunks if "| SKU-" in c]
    assert table_chunks, "Expected Markdown table rows in split chunks"
    for tc in table_chunks:
        # Adjacent table rows must stay separated by '\n', never flattened with ' ' like '| |'
        assert "| |" not in tc, f"Table rows collapsed onto single line: {tc!r}"
        assert "\n| SKU-" in tc or tc.startswith("| ")

    list_chunks = [c for c in chunks if "- Quyền lợi số" in c]
    assert list_chunks and any("\n- Quyền lợi số" in lc for lc in list_chunks)
    print("[PASS] split_text defaults (800/120) & Markdown table/list newline preservation")


async def test_patch_chunk_conditional_reembed_and_validation():
    agent, service, admin = _make_context()
    now = datetime.now(timezone.utc)
    chunk_id = uuid.uuid4()
    initial_vec = [0.05] * 768
    new_vec = [0.99] * 768

    def _make_chunk(content: str = "Chính sách hoàn tiền trong 14 ngày.", is_active: bool = True):
        return KnowledgeChunk(
            id=chunk_id,
            agent_id=agent.id,
            content=content,
            source="policy.pdf",
            chunk_index=0,
            is_active=is_active,
            source_type="file",
            embedding=list(initial_vec),
            created_at=now,
            updated_at=now,
        )

    app.dependency_overrides[get_current_active_user] = lambda: admin
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. Editing content triggers get_embedding + record_usage + updates embedding & updated_at
            chunk_1 = _make_chunk()
            old_updated_at = chunk_1.updated_at
            db_1 = _FakeDB([_FakeResult(first_val=(agent, service)), _FakeResult(scalar_val=chunk_1)])
            app.dependency_overrides[get_db] = lambda: db_1

            mock_embed = AsyncMock(return_value=new_vec)
            mock_usage = AsyncMock()
            with (
                patch.object(documents_api, "check_quota_allowed", AsyncMock(return_value=(True, None, {}))),
                patch.object(documents_api, "get_embedding", mock_embed),
                patch.object(documents_api, "record_usage", mock_usage),
            ):
                resp1 = await client.patch(
                    f"/api/v1/agents/{agent.id}/documents/{chunk_id}",
                    json={"content": "Chính sách hoàn tiền trong 30 ngày."},
                )
            assert resp1.status_code == 200, resp1.text
            body1 = resp1.json()
            assert body1["content"] == "Chính sách hoàn tiền trong 30 ngày."
            assert chunk_1.embedding == new_vec
            assert chunk_1.updated_at >= old_updated_at
            assert mock_embed.await_count == 1
            assert mock_usage.await_count == 1
            assert mock_usage.call_args.kwargs["status"] == "success"

            # 2. Toggling is_active only skips get_embedding and record_usage
            chunk_2 = _make_chunk(is_active=True)
            db_2 = _FakeDB([_FakeResult(first_val=(agent, service)), _FakeResult(scalar_val=chunk_2)])
            app.dependency_overrides[get_db] = lambda: db_2

            mock_embed_fail = AsyncMock(side_effect=AssertionError("get_embedding must NOT be called on toggle"))
            mock_usage_fail = AsyncMock(side_effect=AssertionError("record_usage must NOT be called on toggle"))
            with (
                patch.object(documents_api, "get_embedding", mock_embed_fail),
                patch.object(documents_api, "record_usage", mock_usage_fail),
            ):
                resp2 = await client.patch(
                    f"/api/v1/agents/{agent.id}/documents/{chunk_id}",
                    json={"is_active": False},
                )
            assert resp2.status_code == 200, resp2.text
            assert resp2.json()["is_active"] is False
            assert chunk_2.is_active is False

            # 3. Supplying unchanged content (with outer whitespace) skips get_embedding & record_usage
            chunk_3 = _make_chunk(content="Nội dung giữ nguyên", is_active=True)
            db_3 = _FakeDB([_FakeResult(first_val=(agent, service)), _FakeResult(scalar_val=chunk_3)])
            app.dependency_overrides[get_db] = lambda: db_3
            with (
                patch.object(documents_api, "get_embedding", mock_embed_fail),
                patch.object(documents_api, "record_usage", mock_usage_fail),
            ):
                resp3 = await client.patch(
                    f"/api/v1/agents/{agent.id}/documents/{chunk_id}",
                    json={"content": "  Nội dung giữ nguyên  ", "is_active": False},
                )
            assert resp3.status_code == 200
            assert resp3.json()["is_active"] is False
            assert chunk_3.embedding == initial_vec

            # 4. Rejects empty / whitespace content (422 / 400)
            db_4 = _FakeDB([_FakeResult(first_val=(agent, service)), _FakeResult(scalar_val=_make_chunk())])
            app.dependency_overrides[get_db] = lambda: db_4
            for bad_content in ["", "   \n\t  "]:
                resp_bad = await client.patch(
                    f"/api/v1/agents/{agent.id}/documents/{chunk_id}",
                    json={"content": bad_content},
                )
                assert resp_bad.status_code in (400, 422), f"Expected 400/422, got {resp_bad.status_code}"
    finally:
        app.dependency_overrides.clear()

    print("[PASS] PATCH /{chunk_id} conditional re-embed, toggle/unchanged skip & empty rejection")


async def test_upload_replace_existing_and_failure_safety():
    agent, service, admin = _make_context()
    vec = [0.2] * 768
    long_md = "\n".join(f"- Mục sản phẩm {i}: Mô tả thông số kỹ thuật chi tiết cho dòng sản phẩm {i}." for i in range(1, 25))

    app.dependency_overrides[get_current_active_user] = lambda: admin
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. replace_existing=True deletes old chunks AFTER batch embedding succeeds and inserts new chunks
            db_ok = _FakeDB([_FakeResult(first_val=(agent, service))])
            app.dependency_overrides[get_db] = lambda: db_ok
            with (
                patch.object(documents_api, "check_quota_allowed", AsyncMock(return_value=(True, None, {}))),
                patch.object(documents_api, "get_embeddings_batch", AsyncMock(side_effect=lambda texts: [vec for _ in texts])),
                patch.object(documents_api, "record_usage", AsyncMock()),
            ):
                resp_ok = await client.post(
                    f"/api/v1/agents/{agent.id}/documents/upload",
                    data={"replace_existing": "true"},
                    files=[("files", ("guide.md", long_md.encode("utf-8"), "text/markdown"))],
                )
            assert resp_ok.status_code == 201, resp_ok.text
            body_ok = resp_ok.json()
            assert body_ok["total_chunks_created"] == len(db_ok.added) >= 2
            assert any("DELETE FROM knowledge_chunks" in s for s in db_ok.statements)
            assert all(isinstance(c, KnowledgeChunk) and c.source == "guide.md" and c.source_type == "file" for c in db_ok.added)
            assert [c.chunk_index for c in db_ok.added] == list(range(len(db_ok.added)))

            # 2. Failed parse (empty file) must NOT delete existing chunks
            db_empty = _FakeDB([_FakeResult(first_val=(agent, service))])
            app.dependency_overrides[get_db] = lambda: db_empty
            with patch.object(documents_api, "check_quota_allowed", AsyncMock(return_value=(True, None, {}))):
                resp_empty = await client.post(
                    f"/api/v1/agents/{agent.id}/documents/upload",
                    data={"replace_existing": "true"},
                    files=[("files", ("guide.md", b"", "text/markdown"))],
                )
            assert resp_empty.status_code == 400
            assert not any("DELETE FROM knowledge_chunks" in s for s in db_empty.statements)
            assert len(db_empty.added) == 0

            # 3. Failed embedding must NOT delete existing chunks
            db_emb_err = _FakeDB([_FakeResult(first_val=(agent, service))])
            app.dependency_overrides[get_db] = lambda: db_emb_err
            mock_usage_err = AsyncMock()
            with (
                patch.object(documents_api, "check_quota_allowed", AsyncMock(return_value=(True, None, {}))),
                patch.object(documents_api, "get_embeddings_batch", AsyncMock(side_effect=RuntimeError("Embedding provider down"))),
                patch.object(documents_api, "record_usage", mock_usage_err),
            ):
                try:
                    resp_err = await client.post(
                        f"/api/v1/agents/{agent.id}/documents/upload",
                        data={"replace_existing": "true"},
                        files=[("files", ("guide.md", long_md.encode("utf-8"), "text/markdown"))],
                    )
                    assert resp_err.status_code >= 500
                except RuntimeError:
                    pass
            assert not any("DELETE FROM knowledge_chunks" in s for s in db_emb_err.statements)
            assert len(db_emb_err.added) == 0
            assert mock_usage_err.await_count == 1
            assert mock_usage_err.call_args.kwargs["status"] == "error"
    finally:
        app.dependency_overrides.clear()

    print("[PASS] POST /upload replace_existing=True & failure preservation")


async def test_qa_and_url_ssrf_protections():
    agent, service, admin = _make_context()
    vec = [0.3] * 768
    public_dns = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
    private_dns = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", 443))]

    app.dependency_overrides[get_current_active_user] = lambda: admin
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. POST /qa stores single source_type="qa" chunk formatted "Câu hỏi: ...\nTrả lời: ..."
            db_qa = _FakeDB([_FakeResult(first_val=(agent, service))])
            app.dependency_overrides[get_db] = lambda: db_qa
            with (
                patch.object(documents_api, "check_quota_allowed", AsyncMock(return_value=(True, None, {}))),
                patch.object(documents_api, "get_embedding", AsyncMock(return_value=vec)),
                patch.object(documents_api, "record_usage", AsyncMock()),
            ):
                resp_qa = await client.post(
                    f"/api/v1/agents/{agent.id}/documents/qa",
                    json={"question": "Giờ làm việc?", "answer": "Từ 8h đến 17h30 hàng ngày.", "source": "FAQ Chung"},
                )
            assert resp_qa.status_code == 201, resp_qa.text
            assert resp_qa.json()["chunks_created"] == 1
            assert len(db_qa.added) == 1
            qa_chunk = db_qa.added[0]
            assert qa_chunk.source_type == "qa"
            assert qa_chunk.chunk_index == 0
            assert qa_chunk.source == "FAQ Chung"
            assert qa_chunk.content == "Câu hỏi: Giờ làm việc?\nTrả lời: Từ 8h đến 17h30 hàng ngày."

            # 2. POST /url Anti-SSRF blocks literal loopback, metadata, and /api/v1/sandbox/ bypass
            ssrf_urls = [
                "http://127.0.0.1:8000/internal",
                "http://169.254.169.254/latest/meta-data/iam/security-credentials/",
                "https://evil.example.com/api/v1/sandbox/orders/123",
                "https://evil.example.com/%2fapi%2fv1%2fsandbox%2f/orders/123",
            ]
            for bad_url in ssrf_urls:
                db_bad = _FakeDB([_FakeResult(first_val=(agent, service))])
                app.dependency_overrides[get_db] = lambda: db_bad
                resp_ssrf = await client.post(
                    f"/api/v1/agents/{agent.id}/documents/url",
                    json={"url": bad_url},
                )
                assert resp_ssrf.status_code == 400, f"Expected 400 for {bad_url}, got {resp_ssrf.status_code}"
                assert len(db_bad.added) == 0

            # 3. POST /url Anti-SSRF blocks DNS resolving to private IP
            db_dns = _FakeDB([_FakeResult(first_val=(agent, service))])
            app.dependency_overrides[get_db] = lambda: db_dns
            with patch.object(documents_api.socket, "getaddrinfo", return_value=private_dns):
                resp_dns = await client.post(
                    f"/api/v1/agents/{agent.id}/documents/url",
                    json={"url": "https://rebind.attacker.example/docs"},
                )
            assert resp_dns.status_code == 400
            assert len(db_dns.added) == 0

            # 4. POST /url rejects 3xx redirects, non-text Content-Type, and >2MB payload
            bad_http_cases = [
                (_MockStreamResponse(302, {"location": "http://169.254.169.254/latest"}), 400),
                (_MockStreamResponse(200, {"content-type": "application/pdf"}, [b"%PDF-1.4"]), 400),
                (_MockStreamResponse(200, {"content-type": "text/html"}, [b"a" * (2 * 1024 * 1024 + 64)]), 413),
            ]
            for mock_resp, expected_status in bad_http_cases:
                db_http_bad = _FakeDB([_FakeResult(first_val=(agent, service))])
                app.dependency_overrides[get_db] = lambda: db_http_bad
                with (
                    patch.object(documents_api.socket, "getaddrinfo", return_value=public_dns),
                    patch.object(documents_api, "check_quota_allowed", AsyncMock(return_value=(True, None, {}))),
                    patch.object(documents_api.httpx, "AsyncClient", return_value=_MockStreamAsyncClient(mock_resp)),
                ):
                    resp_http = await client.post(
                        f"/api/v1/agents/{agent.id}/documents/url",
                        json={"url": "https://docs.example.com/pricing"},
                    )
                assert resp_http.status_code == expected_status, f"Expected {expected_status}, got {resp_http.status_code}"
                assert len(db_http_bad.added) == 0

            # 5. Valid public HTML succeeds, sets source_type="url", and replaces old chunks on re-sync
            html_bytes = (
                "<html><head><style>.x{color:red}</style></head>"
                "<body><script>alert(1)</script><h1>Bảng giá Syragent</h1>"
                "<p>Gói Pro có giá 990.000đ/tháng và hỗ trợ Hybrid RAG.</p></body></html>"
            ).encode("utf-8")
            db_url_ok = _FakeDB([_FakeResult(first_val=(agent, service))])
            app.dependency_overrides[get_db] = lambda: db_url_ok
            with (
                patch.object(documents_api.socket, "getaddrinfo", return_value=public_dns),
                patch.object(documents_api, "check_quota_allowed", AsyncMock(return_value=(True, None, {}))),
                patch.object(
                    documents_api.httpx,
                    "AsyncClient",
                    return_value=_MockStreamAsyncClient(
                        _MockStreamResponse(200, {"content-type": "text/html; charset=utf-8"}, [html_bytes])
                    ),
                ),
                patch.object(documents_api, "get_embeddings_batch", AsyncMock(side_effect=lambda texts: [vec for _ in texts])),
                patch.object(documents_api, "record_usage", AsyncMock()),
            ):
                resp_url_ok = await client.post(
                    f"/api/v1/agents/{agent.id}/documents/url",
                    json={"url": "https://docs.example.com/pricing", "replace_existing": True},
                )
            assert resp_url_ok.status_code == 201, resp_url_ok.text
            assert resp_url_ok.json()["source"] == "https://docs.example.com/pricing"
            assert any("DELETE FROM knowledge_chunks" in s for s in db_url_ok.statements)
            assert len(db_url_ok.added) == 1
            url_chunk = db_url_ok.added[0]
            assert url_chunk.source_type == "url"
            assert "alert(1)" not in url_chunk.content
            assert "Gói Pro có giá 990.000đ/tháng" in url_chunk.content
    finally:
        app.dependency_overrides.clear()

    print("[PASS] POST /qa & POST /url Anti-SSRF + HTML re-sync")


async def test_hybrid_search_rrf_and_active_filtering():
    agent_id = uuid.uuid4()

    # 1. Inactive-only knowledge base: both pre-checks return None -> returns [] without calling get_embedding
    mock_embed_skip = AsyncMock(side_effect=AssertionError("get_embedding must not run when 0 active chunks exist"))
    db_inactive = _FakeDB([_FakeResult(scalar_val=None), _FakeResult(scalar_val=None)])
    with patch.object(rag_service, "get_embedding", mock_embed_skip):
        res_empty = await rag_service.search_relevant_chunks_detailed(db_inactive, agent_id, "gói pro")
        assert res_empty == []
    assert all("knowledge_chunks.is_active IS true" in s for s in db_inactive.statements)

    # 2. Hybrid RRF fusion: dual-match #1 -> 1.0, single-leg #1 -> 0.5 (NOT raw ~0.03), active filter in both legs
    c_both = KnowledgeChunk(id=uuid.uuid4(), agent_id=agent_id, content="Gói Pro giá 990k", source="a.pdf", chunk_index=0, is_active=True)
    c_vec_only = KnowledgeChunk(id=uuid.uuid4(), agent_id=agent_id, content="Gói Enterprise tùy chỉnh", source="b.pdf", chunk_index=1, is_active=True)
    c_kw_only = KnowledgeChunk(id=uuid.uuid4(), agent_id=agent_id, content="Khuyến mãi gói Pro tháng 12", source="c.pdf", chunk_index=2, is_active=True)

    # Vector leg ranks: [c_both (#1), c_vec_only (#2)]
    # Keyword leg (query "gói pro khuyến mãi"): c_kw_only matches 3 tokens (#1), c_both matches 2 tokens (#2)
    db_rrf = _FakeDB([
        _FakeResult(scalar_val=uuid.uuid4()),                             # has_embedded pre-check
        _FakeResult(rows=[(c_both, 0.12), (c_vec_only, 0.31)]),           # vector leg
        _FakeResult(rows=[c_both, c_kw_only]),                            # keyword leg (DB returns unordered candidates)
    ])
    with patch.object(rag_service, "get_embedding", AsyncMock(return_value=[0.1] * 768)):
        detailed = await rag_service.search_relevant_chunks_detailed(db_rrf, agent_id, "gói pro khuyến mãi", top_k=4)

    assert len(detailed) == 3
    assert all("knowledge_chunks.is_active IS true" in s for s in db_rrf.statements)
    by_id = {item["chunk"].id: item for item in detailed}
    assert by_id[c_both.id]["match_type"] == "hybrid"
    assert 0.9 < by_id[c_both.id]["similarity_score"] <= 1.0  # r_vec=1, r_kw=2 -> ~0.9918
    assert by_id[c_vec_only.id]["match_type"] == "vector"
    assert by_id[c_kw_only.id]["match_type"] == "keyword"
    assert by_id[c_kw_only.id]["similarity_score"] == 0.5000  # single-leg #1 -> exact 0.5

    # Exact dual-#1 match yields exact 1.0000
    c_top = KnowledgeChunk(id=uuid.uuid4(), agent_id=agent_id, content="Gói Pro 990k", source="top.pdf", chunk_index=0, is_active=True)
    db_top = _FakeDB([
        _FakeResult(scalar_val=uuid.uuid4()),
        _FakeResult(rows=[(c_top, 0.05)]),
        _FakeResult(rows=[c_top]),
    ])
    with patch.object(rag_service, "get_embedding", AsyncMock(return_value=[0.1] * 768)):
        top_res = await rag_service.search_relevant_chunks_detailed(db_top, agent_id, "gói pro", top_k=4)
    assert top_res[0]["similarity_score"] == 1.0
    assert top_res[0]["match_type"] == "hybrid"

    # 3. Graceful degradation when get_embedding raises -> keyword leg ranks by matched unique token count DESC
    k1 = KnowledgeChunk(id=uuid.uuid4(), agent_id=agent_id, content="Gói cơ bản", source="k.pdf", chunk_index=0, is_active=True)
    k3 = KnowledgeChunk(id=uuid.uuid4(), agent_id=agent_id, content="Gói pro bảo hành 12 tháng", source="k.pdf", chunk_index=5, is_active=True)
    k2 = KnowledgeChunk(id=uuid.uuid4(), agent_id=agent_id, content="Gói pro tiêu chuẩn", source="k.pdf", chunk_index=1, is_active=True)
    db_deg = _FakeDB([
        _FakeResult(scalar_val=uuid.uuid4()),
        _FakeResult(rows=[k1, k3, k2]),
    ])
    with patch.object(rag_service, "get_embedding", AsyncMock(side_effect=RuntimeError("API quota/timeout"))):
        deg_res = await rag_service.search_relevant_chunks_detailed(db_deg, agent_id, "gói pro bảo hành", top_k=4)

    assert [item["chunk"].id for item in deg_res] == [k3.id, k2.id, k1.id]
    assert deg_res[0]["similarity_score"] == 0.5
    assert all(item["match_type"] == "keyword" for item in deg_res)
    with patch.object(rag_service, "get_embedding", AsyncMock(return_value=[0.1] * 768)):
        plain_chunks = await rag_service.search_relevant_chunks(
            _FakeDB([_FakeResult(scalar_val=uuid.uuid4()), _FakeResult(rows=[(k3, 0.1)]), _FakeResult(rows=[k3])]),
            agent_id,
            "gói pro",
        )
    assert len(plain_chunks) == 1 and plain_chunks[0].id == k3.id

    print("[PASS] Active filtering & Hybrid Search RRF (0.0..1.0 scores, keyword ranking, fallback)")


async def test_sources_listing_ordering_toggle_and_search_test():
    agent, service, admin = _make_context()
    now = datetime.now(timezone.utc)

    app.dependency_overrides[get_current_active_user] = lambda: admin
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. GET /sources: coalesced NULL source, >50 rows (no 50-row cap), active flags
            source_rows = [
                SimpleNamespace(
                    source="(Không rõ nguồn)",
                    source_type="file",
                    chunk_count=3,
                    active_chunk_count=2,
                    total_chars=450,
                    updated_at=now,
                )
            ] + [
                SimpleNamespace(
                    source=f"doc_{i}.pdf",
                    source_type="file",
                    chunk_count=2,
                    active_chunk_count=0 if i % 2 == 0 else 2,
                    total_chars=300,
                    updated_at=now,
                )
                for i in range(1, 60)
            ]
            db_sources = _FakeDB([_FakeResult(first_val=(agent, service)), _FakeResult(rows=source_rows)])
            app.dependency_overrides[get_db] = lambda: db_sources
            resp_src = await client.get(f"/api/v1/agents/{agent.id}/documents/sources")
            assert resp_src.status_code == 200, resp_src.text
            src_body = resp_src.json()
            assert len(src_body) == 60
            assert src_body[0]["source"] == "(Không rõ nguồn)"
            assert src_body[0]["is_active"] is True
            assert src_body[2]["is_active"] is False
            src_sql = db_sources.statements[1]
            assert "coalesce(knowledge_chunks.source, " in src_sql.lower()
            assert "limit " not in src_sql.lower()

            # 2. GET "" with source filter orders by chunk_index ASC NULLS LAST
            c0 = KnowledgeChunk(id=uuid.uuid4(), agent_id=agent.id, content="Chunk 0", source="doc_1.pdf", chunk_index=0, is_active=True, source_type="file", created_at=now, updated_at=now)
            c1 = KnowledgeChunk(id=uuid.uuid4(), agent_id=agent.id, content="Chunk 1", source="doc_1.pdf", chunk_index=1, is_active=False, source_type="file", created_at=now, updated_at=now)
            db_list = _FakeDB([_FakeResult(first_val=(agent, service)), _FakeResult(rows=[c0, c1])])
            app.dependency_overrides[get_db] = lambda: db_list
            resp_list = await client.get(f"/api/v1/agents/{agent.id}/documents", params={"source": "doc_1.pdf"})
            assert resp_list.status_code == 200, resp_list.text
            list_sql = db_list.statements[1].lower()
            assert "knowledge_chunks.chunk_index asc nulls last" in list_sql
            assert resp_list.json()[1]["is_active"] is False

            # 3. PATCH /sources/toggle routed BEFORE PATCH /{chunk_id} and toggles all chunks of source
            db_toggle = _FakeDB([_FakeResult(first_val=(agent, service)), _FakeResult(rowcount=4)])
            app.dependency_overrides[get_db] = lambda: db_toggle
            resp_toggle = await client.patch(
                f"/api/v1/agents/{agent.id}/documents/sources/toggle",
                json={"source": "doc_1.pdf", "is_active": False},
            )
            assert resp_toggle.status_code == 200, resp_toggle.text
            assert resp_toggle.json() == {"source": "doc_1.pdf", "is_active": False, "updated_count": 4}
            assert "update knowledge_chunks" in db_toggle.statements[1].lower()

            # 4. POST /search-test returns RetrievalTestResponse with similarity_score & match_type
            db_test = _FakeDB([_FakeResult(first_val=(agent, service))])
            app.dependency_overrides[get_db] = lambda: db_test
            with patch.object(
                rag_service,
                "search_relevant_chunks_detailed",
                AsyncMock(return_value=[{"chunk": c0, "similarity_score": 1.0, "match_type": "hybrid"}]),
            ):
                resp_st = await client.post(
                    f"/api/v1/agents/{agent.id}/documents/search-test",
                    json={"query": "Chunk 0", "top_k": 4},
                )
            assert resp_st.status_code == 200, resp_st.text
            st_body = resp_st.json()
            assert st_body["query"] == "Chunk 0"
            assert len(st_body["results"]) == 1
            assert st_body["results"][0]["similarity_score"] == 1.0
            assert st_body["results"][0]["match_type"] == "hybrid"
    finally:
        app.dependency_overrides.clear()

    print("[PASS] GET /sources, GET '' ordering, PATCH /sources/toggle & POST /search-test")


async def main():
    test_markdown_table_and_list_preservation_in_split_text()
    await test_patch_chunk_conditional_reembed_and_validation()
    await test_upload_replace_existing_and_failure_safety()
    await test_qa_and_url_ssrf_protections()
    await test_hybrid_search_rrf_and_active_filtering()
    await test_sources_listing_ordering_toggle_and_search_test()
    print("\n[ALL KNOWLEDGE BASE TESTS PASS]")


if __name__ == "__main__":
    asyncio.run(main())
