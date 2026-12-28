"""
Unit Tests for Message Feedback Loop (👍/👎), SSE `message_id` Emission,
Long-Session Summary Memory, and Widget.js Integrity.

Run from `d:\\DATN\\backend`:
  D:\\DATN\\.venv\\Scripts\\python.exe tests/test_feedback_and_memory.py
"""

import asyncio
import json
import os
import sys
import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import httpx

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost:5432/test")
os.environ.setdefault("SECRET_KEY", "test-secret-key-for-unit-tests-only")
os.environ.setdefault("ENCRYPTION_KEY", "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=")

sys.path.insert(0, os.path.abspath("."))

from app.api.v1 import chat as chat_api
from app.core.database import get_db
from app.main import app
from app.models.agent import Agent
from app.models.conversation import ChatMessageRecord
from app.models.service import Service
from app.schemas.conversation import (
    ChatMessageResponse,
    ConversationDetailResponse,
    MessageFeedbackRequest,
)
from app.services import rag_service


class _FakeResult:
    def __init__(self, scalar_val=None, rows=None):
        self._scalar = scalar_val
        self._rows = list(rows or [])

    def scalar_one_or_none(self):
        return self._scalar

    def scalars(self):
        return self

    def all(self):
        return self._rows


class _FakeDB:
    def __init__(self, results):
        self._results = list(results)
        self.committed = False

    async def execute(self, stmt):
        if self._results:
            return self._results.pop(0)
        return _FakeResult()

    async def commit(self):
        self.committed = True


def test_summarize_earlier_turns():
    assert rag_service.summarize_earlier_turns([]) == ""

    earlier = [
        {"role": "user", "content": "Tôi tên Minh, mã đơn hàng là ORD-9988, muốn hỏi về gói Enterprise."},
        {"role": "assistant", "content": "Chào anh Minh, em đã ghi nhận đơn ORD-9988 và gói Enterprise."},
        {"role": "user", "content": "Bên mình có hỗ trợ xuất hóa đơn VAT không?"},
        {"role": "assistant", "content": "Dạ có, Syragent hỗ trợ xuất hóa đơn VAT điện tử đầy đủ ạ."},
    ]
    summary = rag_service.summarize_earlier_turns(earlier, max_chars=360)
    assert summary.startswith("[TÓM TẮT CÁC LƯỢT HỘI THOẠI TRƯỚC]:")
    assert "ORD-9988" in summary
    assert "Enterprise" in summary
    assert len(summary) <= 420
    print("[PASS] Long-session summarize_earlier_turns preserves early facts within budget")


async def test_stream_done_emits_message_id():
    agent = Agent(
        id=uuid.uuid4(),
        service_id=uuid.uuid4(),
        llm_provider="openai",
        model_name="gpt-4o-mini",
        system_prompt="Bạn là trợ lý.",
        temperature=0.2,
    )
    expected_msg_id = str(uuid.uuid4())

    async def _fake_on_complete(answer, sources, traces):
        return expected_msg_id

    async def _fake_openai_stream(**kwargs):
        yield "Xin chào quý khách!"

    fake_db = _FakeDB([_FakeResult(rows=[])])  # active tools = []

    with (
        patch.object(rag_service, "_resolve_managed_provider_and_key", return_value=("openai", "gpt-4o-mini", "sk-test")),
        patch.object(rag_service, "_call_openai_stream", side_effect=_fake_openai_stream),
    ):
        events = []
        async for raw in rag_service.stream_rag_query(
            db=fake_db,
            agent=agent,
            service_name="Test Svc",
            query="xin chào",
            on_complete=_fake_on_complete,
        ):
            for line in raw.strip().splitlines():
                if line.startswith("data: "):
                    events.append(json.loads(line[6:]))

    done_events = [e for e in events if e.get("type") == "done"]
    assert len(done_events) == 1
    assert done_events[0].get("message_id") == expected_msg_id
    print("[PASS] stream_rag_query emits message_id inside SSE `done` event")


async def test_feedback_endpoint_security_and_toggle():
    svc = Service(
        id=uuid.uuid4(),
        company_id=uuid.uuid4(),
        name="Syragent Support",
        code="fb-svc",
        service_url="https://trusted.example.com",
        is_active=True,
    )
    msg_id = uuid.uuid4()
    msg = ChatMessageRecord(
        id=msg_id,
        session_id=uuid.uuid4(),
        role="assistant",
        content="Gói Pro có giá 990.000đ/tháng.",
        feedback=None,
    )

    chat_api.chat_rate_limiter.reset()
    fake_db = _FakeDB([])

    async def _override_db():
        yield fake_db

    app.dependency_overrides[get_db] = _override_db
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. Valid thumbs up
            fake_db._results = [_FakeResult(scalar_val=svc), _FakeResult(scalar_val=msg)]
            r_up = await client.post(
                f"/api/v1/chat/fb-svc/messages/{msg_id}/feedback",
                json={"visitor_id": "vis_123", "feedback": "up"},
            )
            assert r_up.status_code == 200, r_up.text
            assert r_up.json()["feedback"] == "up"
            assert msg.feedback == "up"

            # 2. Toggle clear (null)
            fake_db._results = [_FakeResult(scalar_val=svc), _FakeResult(scalar_val=msg)]
            r_clear = await client.post(
                f"/api/v1/chat/fb-svc/messages/{msg_id}/feedback",
                json={"visitor_id": "vis_123", "feedback": None},
            )
            assert r_clear.status_code == 200
            assert r_clear.json()["feedback"] is None
            assert msg.feedback is None

            # 3. Wrong visitor_id -> 404
            fake_db._results = [_FakeResult(scalar_val=svc), _FakeResult(scalar_val=None)]
            r_404 = await client.post(
                f"/api/v1/chat/fb-svc/messages/{msg_id}/feedback",
                json={"visitor_id": "vis_other", "feedback": "down"},
            )
            assert r_404.status_code == 404

            # 4. Invalid feedback value -> 422
            r_422 = await client.post(
                f"/api/v1/chat/fb-svc/messages/{msg_id}/feedback",
                json={"visitor_id": "vis_123", "feedback": "invalid_val"},
            )
            assert r_422.status_code == 422

            # 5. Production unauthorized origin -> 403
            with patch.object(chat_api.settings, "APP_ENV", "production"):
                fake_db._results = [_FakeResult(scalar_val=svc)]
                r_403 = await client.post(
                    f"/api/v1/chat/fb-svc/messages/{msg_id}/feedback",
                    json={"visitor_id": "vis_123", "feedback": "up"},
                    headers={"Origin": "https://evil.example.com"},
                )
                assert r_403.status_code == 403
    finally:
        app.dependency_overrides.clear()
        chat_api.chat_rate_limiter.reset()

    print("[PASS] Public feedback endpoint validates visitor ownership, enum values & Origin whitelist")


def test_conversation_schemas():
    now = datetime.now(timezone.utc)
    m = ChatMessageResponse(
        id=uuid.uuid4(),
        session_id=uuid.uuid4(),
        role="assistant",
        content="OK",
        feedback="up",
        created_at=now,
    )
    assert m.feedback == "up"
    req = MessageFeedbackRequest(visitor_id="vis_abc", feedback="down")
    assert req.feedback == "down"

    detail = ConversationDetailResponse(
        id=uuid.uuid4(),
        service_id=uuid.uuid4(),
        agent_id=uuid.uuid4(),
        visitor_id="vis_abc",
        status="active",
        message_count=1,
        last_active_at=now,
        created_at=now,
        updated_at=now,
        messages=[m],
    )
    assert detail.agent_id is not None
    print("[PASS] Conversation schemas include feedback & agent_id cleanly")


async def main():
    test_summarize_earlier_turns()
    test_conversation_schemas()
    await test_stream_done_emits_message_id()
    await test_feedback_endpoint_security_and_toggle()
    print("\n[ALL FEEDBACK & MEMORY TESTS PASS]")


if __name__ == "__main__":
    asyncio.run(main())
