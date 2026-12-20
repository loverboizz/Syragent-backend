"""
Pydantic Schemas for Document Ingestion & RAG Queries.
"""

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field, field_validator


# ---------------------------------------------------------------------------
# Ingestion Schemas
# ---------------------------------------------------------------------------
class DocumentIngestTextRequest(BaseModel):
    """Payload for directly submitting raw text or Markdown as knowledge."""

    content: str = Field(
        ...,
        min_length=10,
        description="Full text or markdown content to be chunked and vectorized",
        examples=["Chính sách hoàn tiền: Khách hàng được hoàn 100% trong vòng 14 ngày..."],
    )
    source: str = Field(
        default="manual_input",
        max_length=2048,
        description="Identifier or title of the source document for citation",
        examples=["Chinh_sach_hoan_tien.pdf"],
    )
    replace_existing: bool = Field(
        default=False,
        description="Replace existing chunks with the same source before saving",
    )

    @field_validator("content")
    @classmethod
    def validate_non_empty_content(cls, v: str) -> str:
        if not v or not v.strip() or len(v.strip()) < 10:
            raise ValueError("Nội dung văn bản cần tối thiểu 10 ký tự hợp lệ.")
        return v

    @field_validator("source")
    @classmethod
    def normalize_source(cls, v: str) -> str:
        cleaned = (v or "").strip()
        return cleaned or "manual_input"


DocumentTextIngestRequest = DocumentIngestTextRequest


class DocumentQAIngestRequest(BaseModel):
    """Payload for ingesting a structured Question & Answer (Q&A) pair."""

    question: str = Field(
        ...,
        max_length=2000,
        description="Customer question or FAQ prompt",
    )
    answer: str = Field(
        ...,
        max_length=10000,
        description="Authoritative answer for the FAQ entry",
    )
    source: str | None = Field(
        default=None,
        max_length=2048,
        description="Optional custom source label for grouping Q&A entries",
    )

    @field_validator("question", "answer")
    @classmethod
    def validate_non_empty_text(cls, v: str) -> str:
        cleaned = (v or "").strip()
        if not cleaned:
            raise ValueError("Câu hỏi và câu trả lời không được để trống.")
        return cleaned

    @field_validator("source")
    @classmethod
    def normalize_optional_source(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip()
        return cleaned or None


class DocumentURLIngestRequest(BaseModel):
    """Payload for crawling and ingesting public webpage content by URL."""

    url: str = Field(
        ...,
        max_length=2048,
        description="Public http:// or https:// webpage URL to crawl",
    )
    source: str | None = Field(
        default=None,
        max_length=2048,
        description="Optional custom source label (defaults to URL)",
    )
    replace_existing: bool = Field(
        default=True,
        description="Replace existing chunks sharing the same source after embedding succeeds",
    )

    @field_validator("url")
    @classmethod
    def validate_non_empty_url(cls, v: str) -> str:
        cleaned = (v or "").strip()
        if not cleaned:
            raise ValueError("URL không được để trống.")
        return cleaned

    @field_validator("source")
    @classmethod
    def normalize_optional_source(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip()
        return cleaned or None


class IngestResponse(BaseModel):
    """Summary returned after ingesting and vectorizing a single document."""

    agent_id: uuid.UUID
    chunks_created: int
    source: str
    message: str


class FileIngestResult(BaseModel):
    """Result of processing an individual file in a batch upload."""

    filename: str
    chunks_created: int
    status: str = "success"
    error: str | None = None


class BatchIngestResponse(BaseModel):
    """Summary returned after batch uploading multiple documents."""

    agent_id: uuid.UUID
    total_chunks_created: int
    files_processed: list[FileIngestResult]
    message: str


# ---------------------------------------------------------------------------
# Knowledge Chunk & Management Schemas
# ---------------------------------------------------------------------------
class KnowledgeChunkResponse(BaseModel):
    """Schema for returning a vectorized knowledge chunk without the raw 768-d vector."""

    id: uuid.UUID
    agent_id: uuid.UUID
    content: str
    source: str | None = None
    chunk_index: int | None = None
    is_active: bool = True
    source_type: str = "file"
    created_at: datetime
    updated_at: datetime | None = None

    model_config = {"from_attributes": True}


class DocumentSourceSummary(BaseModel):
    """Aggregated summary of a document source in an Agent's knowledge base."""

    source: str
    source_type: str = "file"
    chunk_count: int
    active_chunk_count: int
    is_active: bool
    total_chars: int
    updated_at: datetime | None = None


class ChunkUpdateRequest(BaseModel):
    """Payload for editing a chunk's content and/or toggling its active status."""

    content: str | None = None
    is_active: bool | None = None

    @field_validator("content")
    @classmethod
    def validate_non_empty_content(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("Nội dung đoạn tri thức không được để trống.")
        return cleaned


class SourceToggleRequest(BaseModel):
    """Payload for bulk activating/deactivating all chunks of a source."""

    source: str = Field(..., min_length=1, max_length=2048)
    is_active: bool

    @field_validator("source")
    @classmethod
    def validate_non_empty_source(cls, v: str) -> str:
        cleaned = (v or "").strip()
        if not cleaned:
            raise ValueError("Tên nguồn tài liệu không được để trống.")
        return cleaned


class RetrievalTestRequest(BaseModel):
    """Payload for testing Hybrid RAG retrieval in the Knowledge Sandbox."""

    query: str = Field(..., max_length=2000)
    top_k: int = Field(default=4, ge=1, le=20)

    @field_validator("query")
    @classmethod
    def validate_non_empty_query(cls, v: str) -> str:
        cleaned = (v or "").strip()
        if not cleaned:
            raise ValueError("Câu truy vấn kiểm thử không được để trống.")
        return cleaned


class RetrievalTestChunkResult(BaseModel):
    """Single retrieved chunk result with normalized similarity score and match type."""

    id: uuid.UUID
    source: str | None = None
    source_type: str = "file"
    chunk_index: int | None = None
    content: str
    similarity_score: float
    match_type: str


class RetrievalTestResponse(BaseModel):
    """Response from the Knowledge Base Retrieval Test Sandbox."""

    query: str
    results: list[RetrievalTestChunkResult] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# RAG Query Schemas (Chat)
# ---------------------------------------------------------------------------
class ChatHistoryMessage(BaseModel):
    """Single message turn passed as conversation context."""

    role: str = Field(..., pattern="^(user|assistant)$")
    content: str = Field(..., min_length=1, max_length=4000)


class RAGQueryRequest(BaseModel):
    """User message / question submitted to the RAG chat agent."""

    question: str = Field(
        ...,
        min_length=1,
        max_length=2000,
        description="The customer's inquiry or prompt",
        examples=["Chính sách đổi trả hàng áp dụng trong bao lâu?"],
    )
    visitor_id: str | None = Field(
        default=None,
        max_length=100,
        description="Anonymous visitor identifier stored on client browser",
    )
    chat_history: list[ChatHistoryMessage] | None = Field(
        default=None,
        max_length=10,
        description="Optional recent conversation turns for multi-turn Playground/API context",
    )


class RAGQueryResponse(BaseModel):
    """AI Agent generated answer accompanied by citation sources."""

    answer: str
    sources: list[str] = Field(
        default_factory=list,
        description="List of document sources referenced to construct the answer",
    )
    traces: dict[str, Any] | None = Field(
        default=None,
        description="Detailed ReAct execution trace (Reasoning, Tool Calls, Latencies)",
    )

