"""
Document Ingestion & Knowledge Base Management Endpoints.

Handles:
  - GET    /api/v1/agents/{agent_id}/documents/sources         : List document source summaries
  - GET    /api/v1/agents/{agent_id}/documents                 : List knowledge chunks (filterable by source, search, active)
  - POST   /api/v1/agents/{agent_id}/documents/text            : Ingest raw text/markdown
  - POST   /api/v1/agents/{agent_id}/documents/upload          : Upload document files (.pdf, .docx, .xlsx, .html, .txt, etc.)
  - POST   /api/v1/agents/{agent_id}/documents/qa              : Ingest structured Q&A pair
  - POST   /api/v1/agents/{agent_id}/documents/url             : Crawl & ingest public webpage URL (Anti-SSRF protected)
  - POST   /api/v1/agents/{agent_id}/documents/search-test     : Retrieval Test Sandbox (Hybrid RAG)
  - PATCH  /api/v1/agents/{agent_id}/documents/sources/toggle  : Bulk activate/deactivate all chunks of a source
  - PATCH  /api/v1/agents/{agent_id}/documents/{chunk_id}      : Edit chunk content (with conditional re-embed) or toggle is_active
  - DELETE /api/v1/agents/{agent_id}/documents/{chunk_id}      : Delete a single chunk
  - DELETE /api/v1/agents/{agent_id}/documents                 : Wipe all chunks or delete by source
"""

import asyncio
import ipaddress
import socket
import time
import uuid
from datetime import datetime, timezone
from typing import Annotated, Any
from urllib.parse import unquote, urlparse

import httpx
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile, status
from sqlalchemy import case, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.deps import require_permissions, verify_agent_access
from app.core.permissions import PermissionCode
from app.models.knowledge_chunk import KnowledgeChunk
from app.models.usage import UsageOperationType
from app.models.user import User
from app.schemas.document import (
    BatchIngestResponse,
    ChunkUpdateRequest,
    DocumentIngestTextRequest,
    DocumentQAIngestRequest,
    DocumentSourceSummary,
    DocumentURLIngestRequest,
    FileIngestResult,
    IngestResponse,
    KnowledgeChunkResponse,
    RetrievalTestChunkResult,
    RetrievalTestRequest,
    RetrievalTestResponse,
    SourceToggleRequest,
)
from app.services import rag_service
from app.services.document_processor import (
    clean_text,
    extract_text_from_file,
    extract_text_from_html,
    split_text,
)
from app.services.embedding import get_embedding, get_embeddings_batch
from app.services.tool_validator import validate_endpoint_url
from app.services.usage_service import check_quota_allowed, estimate_tokens, record_usage

router = APIRouter(prefix="/agents/{agent_id}/documents", tags=["Knowledge Base"])

UNKNOWN_SOURCE_LABEL = "(Không rõ nguồn)"
MAX_URL_CONTENT_BYTES = 2 * 1024 * 1024  # 2 MB


# ---------------------------------------------------------------------------
# Internal Helpers
# ---------------------------------------------------------------------------
def _source_filter_clause(source: str):
    """Build SQL filter matching a source name, including legacy NULL sources."""
    if source == UNKNOWN_SOURCE_LABEL:
        return or_(
            KnowledgeChunk.source.is_(None),
            KnowledgeChunk.source == UNKNOWN_SOURCE_LABEL,
        )
    return KnowledgeChunk.source == source


async def _enforce_embedding_quota(
    db: AsyncSession,
    service: Any,
    agent_id: uuid.UUID,
) -> None:
    """Verify tenant & service quota before running embedding calls."""
    allowed, quota_reason, _ = await check_quota_allowed(db, service.company_id, service.id)
    if not allowed:
        await record_usage(
            company_id=service.company_id,
            service_id=service.id,
            agent_id=agent_id,
            operation_type=UsageOperationType.EMBEDDING.value,
            llm_provider="google",
            model_name="gemini-embedding-001",
            status="quota_exceeded",
        )
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=quota_reason or "Doanh nghiệp đã vượt hạn mức sử dụng AI trong tháng này.",
        )


async def _embed_batch_with_metering(
    service: Any,
    agent_id: uuid.UUID,
    texts: list[str],
) -> list[list[float]]:
    """Compute batch embeddings and record usage telemetry (success or error)."""
    embed_start = time.perf_counter()
    estimated_prompt_tokens = sum(estimate_tokens(t) for t in texts)
    try:
        embeddings = await get_embeddings_batch(texts)
    except Exception:
        await record_usage(
            company_id=service.company_id,
            service_id=service.id,
            agent_id=agent_id,
            operation_type=UsageOperationType.EMBEDDING.value,
            llm_provider="google",
            model_name="gemini-embedding-001",
            prompt_tokens=estimated_prompt_tokens,
            completion_tokens=0,
            latency_ms=(time.perf_counter() - embed_start) * 1000,
            is_estimated=True,
            status="error",
        )
        raise

    await record_usage(
        company_id=service.company_id,
        service_id=service.id,
        agent_id=agent_id,
        operation_type=UsageOperationType.EMBEDDING.value,
        llm_provider="google",
        model_name="gemini-embedding-001",
        prompt_tokens=estimated_prompt_tokens,
        completion_tokens=0,
        latency_ms=(time.perf_counter() - embed_start) * 1000,
        is_estimated=True,
        status="success",
    )
    return embeddings


async def _embed_single_with_metering(
    service: Any,
    agent_id: uuid.UUID,
    text: str,
) -> list[float]:
    """Compute a single text embedding and record usage telemetry."""
    embed_start = time.perf_counter()
    estimated_prompt_tokens = estimate_tokens(text)
    try:
        vector = await get_embedding(text)
    except Exception:
        await record_usage(
            company_id=service.company_id,
            service_id=service.id,
            agent_id=agent_id,
            operation_type=UsageOperationType.EMBEDDING.value,
            llm_provider="google",
            model_name="gemini-embedding-001",
            prompt_tokens=estimated_prompt_tokens,
            completion_tokens=0,
            latency_ms=(time.perf_counter() - embed_start) * 1000,
            is_estimated=True,
            status="error",
        )
        raise

    await record_usage(
        company_id=service.company_id,
        service_id=service.id,
        agent_id=agent_id,
        operation_type=UsageOperationType.EMBEDDING.value,
        llm_provider="google",
        model_name="gemini-embedding-001",
        prompt_tokens=estimated_prompt_tokens,
        completion_tokens=0,
        latency_ms=(time.perf_counter() - embed_start) * 1000,
        is_estimated=True,
        status="success",
    )
    return vector


def _is_public_ip_address(ip_str: str) -> bool:
    """Return True strictly for globally routable public IPv4/IPv6 addresses."""
    clean_ip = (ip_str or "").split("%", 1)[0].strip()
    if not clean_ip:
        return False
    try:
        ip_obj = ipaddress.ip_address(clean_ip)
    except ValueError:
        return False

    def _is_globally_routable(obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
        return not (
            obj.is_private
            or obj.is_loopback
            or obj.is_link_local
            or obj.is_multicast
            or obj.is_reserved
            or obj.is_unspecified
            or not obj.is_global
        )

    if not _is_globally_routable(ip_obj):
        return False
    mapped = getattr(ip_obj, "ipv4_mapped", None)
    if mapped is not None and not _is_globally_routable(mapped):
        return False
    return True


async def _validate_public_crawl_url(raw_url: str) -> str:
    """
    Enforce strict Anti-SSRF guardrails before fetching any external webpage URL:
      1. Reject Syragent's internal /api/v1/sandbox/ path (prevents sandbox fast-path bypass).
      2. Run validate_endpoint_url(url, allow_private_override=False).
      3. Resolve DNS via socket.getaddrinfo and verify EVERY resolved IP is public.
    """
    url = (raw_url or "").strip()
    parsed = urlparse(url)
    decoded_path = unquote(parsed.path or "").lower()
    if "/api/v1/sandbox/" in decoded_path or "/api/v1/sandbox/" in (parsed.path or "").lower():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="URL nội bộ /api/v1/sandbox/ không được phép thu thập làm tài liệu.",
        )

    ok, err = validate_endpoint_url(url, allow_private_override=False)
    if not ok:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=err or "URL không hợp lệ hoặc bị chặn bởi chính sách bảo mật Anti-SSRF.",
        )

    hostname = (parsed.hostname or "").strip()
    if not hostname:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="URL thiếu tên miền (hostname) hợp lệ.",
        )

    port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
    try:
        addr_info = await asyncio.to_thread(socket.getaddrinfo, hostname, port)
    except (socket.gaierror, OSError) as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Không thể phân giải tên miền '{hostname}': {exc}",
        )

    if not addr_info:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Không tìm thấy địa chỉ IP hợp lệ cho tên miền '{hostname}'.",
        )

    for entry in addr_info:
        sockaddr = entry[4] if len(entry) >= 5 else None
        ip_str = sockaddr[0] if sockaddr else ""
        if not _is_public_ip_address(ip_str):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Địa chỉ IP '{ip_str}' thuộc mạng nội bộ/riêng tư, bị chặn bởi Anti-SSRF.",
            )

    return url


# ---------------------------------------------------------------------------
# Endpoints (Static paths registered before dynamic /{chunk_id} paths)
# ---------------------------------------------------------------------------
@router.get(
    "/sources",
    response_model=list[DocumentSourceSummary],
    summary="List document source summaries for an Agent",
)
async def list_document_sources(
    agent_id: uuid.UUID,
    current_user: Annotated[User, Depends(require_permissions(PermissionCode.KNOWLEDGE_READ))],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """Aggregate knowledge chunks by document source (handles legacy NULL sources)."""
    await verify_agent_access(agent_id, current_user, db)

    coalesced_source = func.coalesce(KnowledgeChunk.source, UNKNOWN_SOURCE_LABEL)
    latest_updated = func.max(func.coalesce(KnowledgeChunk.updated_at, KnowledgeChunk.created_at))

    stmt = (
        select(
            coalesced_source.label("source"),
            func.coalesce(func.max(KnowledgeChunk.source_type), "file").label("source_type"),
            func.count(KnowledgeChunk.id).label("chunk_count"),
            func.coalesce(
                func.sum(case((KnowledgeChunk.is_active.is_(True), 1), else_=0)),
                0,
            ).label("active_chunk_count"),
            func.coalesce(func.sum(func.length(KnowledgeChunk.content)), 0).label("total_chars"),
            latest_updated.label("updated_at"),
        )
        .where(KnowledgeChunk.agent_id == agent_id)
        .group_by(coalesced_source)
        .order_by(latest_updated.desc().nulls_last(), coalesced_source.asc())
    )

    rows = (await db.execute(stmt)).all()
    summaries: list[DocumentSourceSummary] = []
    for row in rows:
        chunk_count = int(row.chunk_count or 0)
        active_count = int(row.active_chunk_count or 0)
        summaries.append(
            DocumentSourceSummary(
                source=row.source,
                source_type=row.source_type or "file",
                chunk_count=chunk_count,
                active_chunk_count=active_count,
                is_active=active_count > 0,
                total_chars=int(row.total_chars or 0),
                updated_at=row.updated_at,
            )
        )
    return summaries


@router.get(
    "",
    response_model=list[KnowledgeChunkResponse],
    summary="List knowledge chunks for an Agent",
)
async def list_agent_chunks(
    agent_id: uuid.UUID,
    current_user: Annotated[User, Depends(require_permissions(PermissionCode.KNOWLEDGE_READ))],
    db: Annotated[AsyncSession, Depends(get_db)],
    source: str | None = Query(default=None, description="Filter chunks by exact source name"),
    search: str | None = Query(default=None, description="Case-insensitive substring search on chunk content"),
    only_active: bool | None = Query(default=None, description="Filter by chunk active status"),
    limit: int = Query(default=200, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
):
    """Retrieve chunks belonging to the agent (multi-tenant & service-scope isolated)."""
    await verify_agent_access(agent_id, current_user, db)

    stmt = select(KnowledgeChunk).where(KnowledgeChunk.agent_id == agent_id)

    has_source = source is not None and source.strip() != ""
    if has_source:
        stmt = stmt.where(_source_filter_clause(source.strip()))

    if search is not None and search.strip() != "":
        escaped_search = (
            search.strip()
            .replace("\\", "\\\\")
            .replace("%", "\\%")
            .replace("_", "\\_")
        )
        stmt = stmt.where(KnowledgeChunk.content.ilike(f"%{escaped_search}%", escape="\\"))

    if only_active is True:
        stmt = stmt.where(KnowledgeChunk.is_active.is_(True))
    elif only_active is False:
        stmt = stmt.where(KnowledgeChunk.is_active.is_(False))

    if has_source:
        stmt = stmt.order_by(
            KnowledgeChunk.chunk_index.asc().nulls_last(),
            KnowledgeChunk.created_at.asc(),
        )
    else:
        stmt = stmt.order_by(KnowledgeChunk.created_at.desc())

    stmt = stmt.offset(offset).limit(limit)
    result = await db.execute(stmt)
    return result.scalars().all()


@router.post(
    "/text",
    response_model=IngestResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Ingest raw text or markdown into Agent's knowledge base",
)
async def ingest_text(
    agent_id: uuid.UUID,
    payload: DocumentIngestTextRequest,
    current_user: Annotated[User, Depends(require_permissions(PermissionCode.KNOWLEDGE_WRITE))],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """
    Ingest plaintext/markdown:
      1. Chunks content semantically.
      2. Generates 768-d vector embeddings via Gemini/OpenRouter.
      3. Optionally replaces existing chunks for the same source only after embedding succeeds.
    """
    service, _ = await verify_agent_access(agent_id, current_user, db)
    await _enforce_embedding_quota(db, service, agent_id)

    chunks = split_text(payload.content)
    if not chunks:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Text content is empty or contains only whitespace.",
        )

    embeddings = await _embed_batch_with_metering(service, agent_id, chunks)

    target_source = (payload.source or "").strip() or "manual_input"
    if payload.replace_existing and target_source:
        await db.execute(
            delete(KnowledgeChunk).where(
                KnowledgeChunk.agent_id == agent_id,
                KnowledgeChunk.source == target_source,
            )
        )

    for idx, (chunk_text, vector) in enumerate(zip(chunks, embeddings)):
        db.add(
            KnowledgeChunk(
                agent_id=agent_id,
                content=chunk_text,
                source=target_source,
                source_type="text",
                chunk_index=idx,
                is_active=True,
                embedding=vector,
            )
        )

    await db.flush()

    return IngestResponse(
        agent_id=agent_id,
        chunks_created=len(chunks),
        source=target_source,
        message=f"Successfully vectorized and stored {len(chunks)} chunks.",
    )


@router.post(
    "/upload",
    response_model=BatchIngestResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Upload one or more files (.pdf, .docx, .xlsx, .html, .txt) to Agent's knowledge base",
)
async def upload_documents(
    agent_id: uuid.UUID,
    current_user: Annotated[User, Depends(require_permissions(PermissionCode.KNOWLEDGE_WRITE))],
    db: Annotated[AsyncSession, Depends(get_db)],
    files: list[UploadFile] = File(None),
    file: UploadFile | None = File(None),
    replace_existing: bool = Form(True),
):
    """
    Upload and parse one or multiple files in batch:
      - Parses and chunks all files first, then runs batch embeddings.
      - Only after embedding succeeds, if replace_existing=True, replaces old chunks
        for succeeded sources in the same DB transaction so failures never wipe live data.
    """
    service, _ = await verify_agent_access(agent_id, current_user, db)
    await _enforce_embedding_quota(db, service, agent_id)

    target_files: list[UploadFile] = []
    if files:
        target_files.extend(files)
    if file:
        target_files.append(file)

    if not target_files:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No files were provided for upload.",
        )

    MAX_FILES_PER_BATCH = 10
    MAX_UPLOAD_FILE_BYTES = 10 * 1024 * 1024  # 10 MB per file
    ALLOWED_UPLOAD_EXTENSIONS = {"pdf", "docx", "xlsx", "xlsm", "html", "htm", "txt", "md", "markdown", "csv", "json"}

    if len(target_files) > MAX_FILES_PER_BATCH:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Tối đa {MAX_FILES_PER_BATCH} tệp cho mỗi lần tải lên.",
        )

    import asyncio as _asyncio

    files_processed: list[FileIngestResult] = []
    all_chunks_to_embed: list[str] = []
    chunk_metadata: list[tuple[str, int]] = []  # (filename, chunk_index)
    succeeded_sources: list[str] = []

    for upload_file in target_files:
        fname = upload_file.filename or "unknown"
        ext = fname.lower().rsplit(".", 1)[-1] if "." in fname else ""
        if ext not in ALLOWED_UPLOAD_EXTENSIONS:
            files_processed.append(
                FileIngestResult(
                    filename=fname,
                    chunks_created=0,
                    status="error",
                    error=f"Định dạng '.{ext or 'unknown'}' không được hỗ trợ. Chỉ chấp nhận: {', '.join(sorted(ALLOWED_UPLOAD_EXTENSIONS))}.",
                )
            )
            continue
        try:
            content = await upload_file.read(MAX_UPLOAD_FILE_BYTES + 1)
            if len(content) > MAX_UPLOAD_FILE_BYTES:
                files_processed.append(
                    FileIngestResult(
                        filename=fname,
                        chunks_created=0,
                        status="error",
                        error="Tệp vượt quá giới hạn dung lượng 10MB.",
                    )
                )
                continue
            if not content:
                files_processed.append(
                    FileIngestResult(
                        filename=fname,
                        chunks_created=0,
                        status="error",
                        error="File is empty",
                    )
                )
                continue

            raw_text = await _asyncio.to_thread(extract_text_from_file, fname, content)
            if not raw_text:
                files_processed.append(
                    FileIngestResult(
                        filename=fname,
                        chunks_created=0,
                        status="error",
                        error="No readable text extracted",
                    )
                )
                continue

            chunks = await _asyncio.to_thread(split_text, raw_text)
            if not chunks:
                files_processed.append(
                    FileIngestResult(
                        filename=fname,
                        chunks_created=0,
                        status="error",
                        error="File produced no valid chunks",
                    )
                )
                continue

            for idx, c in enumerate(chunks):
                all_chunks_to_embed.append(c)
                chunk_metadata.append((fname, idx))

            if fname not in succeeded_sources:
                succeeded_sources.append(fname)

            files_processed.append(
                FileIngestResult(
                    filename=fname,
                    chunks_created=len(chunks),
                    status="success",
                )
            )
        except Exception as e:
            files_processed.append(
                FileIngestResult(
                    filename=fname,
                    chunks_created=0,
                    status="error",
                    error=str(e),
                )
            )

    if not all_chunks_to_embed:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="None of the uploaded files could be parsed or chunked.",
        )

    embeddings = await _embed_batch_with_metering(service, agent_id, all_chunks_to_embed)

    if replace_existing and succeeded_sources:
        await db.execute(
            delete(KnowledgeChunk).where(
                KnowledgeChunk.agent_id == agent_id,
                KnowledgeChunk.source.in_(succeeded_sources),
            )
        )

    for chunk_text, vector, (filename, chunk_idx) in zip(
        all_chunks_to_embed, embeddings, chunk_metadata
    ):
        db.add(
            KnowledgeChunk(
                agent_id=agent_id,
                content=chunk_text,
                source=filename,
                source_type="file",
                chunk_index=chunk_idx,
                is_active=True,
                embedding=vector,
            )
        )

    await db.flush()

    total_chunks = len(all_chunks_to_embed)
    success_count = sum(1 for f in files_processed if f.status == "success")

    return BatchIngestResponse(
        agent_id=agent_id,
        total_chunks_created=total_chunks,
        files_processed=files_processed,
        message=f"Đã vector hóa thành công {total_chunks} đoạn tri thức từ {success_count}/{len(target_files)} file.",
    )


@router.post(
    "/qa",
    response_model=IngestResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Ingest a structured Question & Answer (Q&A) pair",
)
async def ingest_qa(
    agent_id: uuid.UUID,
    payload: DocumentQAIngestRequest,
    current_user: Annotated[User, Depends(require_permissions(PermissionCode.KNOWLEDGE_WRITE))],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """Embed and store a single structured Q&A pair (`source_type='qa'`, `chunk_index=0`)."""
    service, _ = await verify_agent_access(agent_id, current_user, db)
    await _enforce_embedding_quota(db, service, agent_id)

    question = payload.question.strip()
    answer = payload.answer.strip()
    combined_content = f"Câu hỏi: {question}\nTrả lời: {answer}"
    target_source = (payload.source or "").strip() or f"Q&A: {question[:60]}"

    vector = await _embed_single_with_metering(service, agent_id, combined_content)

    db.add(
        KnowledgeChunk(
            agent_id=agent_id,
            content=combined_content,
            source=target_source,
            source_type="qa",
            chunk_index=0,
            is_active=True,
            embedding=vector,
        )
    )
    await db.flush()

    return IngestResponse(
        agent_id=agent_id,
        chunks_created=1,
        source=target_source,
        message="Đã lưu và vector hóa cặp Hỏi–Đáp (Q&A) thành công.",
    )


@router.post(
    "/url",
    response_model=IngestResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Crawl and ingest public webpage content from URL (Anti-SSRF protected)",
)
async def ingest_url(
    agent_id: uuid.UUID,
    payload: DocumentURLIngestRequest,
    current_user: Annotated[User, Depends(require_permissions(PermissionCode.KNOWLEDGE_WRITE))],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """
    Fetch public webpage content, extract clean readable text, chunk, embed,
    and persist to knowledge_chunks with strict Anti-SSRF protections.
    """
    service, _ = await verify_agent_access(agent_id, current_user, db)

    target_url = await _validate_public_crawl_url(payload.url)
    await _enforce_embedding_quota(db, service, agent_id)

    raw_bytes = bytearray()
    mime_type = ""
    try:
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=False) as client:
            async with client.stream(
                "GET",
                target_url,
                headers={"User-Agent": "Syragent-Knowledge-Crawler/1.0"},
            ) as resp:
                if 300 <= resp.status_code < 400:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="Không hỗ trợ chuyển hướng (HTTP 3xx redirect) vì lý do bảo mật Anti-SSRF.",
                    )
                if resp.status_code >= 400:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=f"Không thể truy cập trang web (HTTP {resp.status_code}).",
                    )

                raw_ct = resp.headers.get("content-type") or ""
                mime_type = raw_ct.split(";", 1)[0].strip().lower()
                if not (
                    mime_type.startswith("text/html")
                    or mime_type.startswith("application/xhtml+xml")
                    or mime_type.startswith("text/plain")
                ):
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=(
                            f"Định dạng nội dung '{mime_type or 'unknown'}' không được hỗ trợ. "
                            "Chỉ chấp nhận text/html, application/xhtml+xml hoặc text/plain."
                        ),
                    )

                async for chunk in resp.aiter_bytes():
                    if not chunk:
                        continue
                    if len(raw_bytes) + len(chunk) > MAX_URL_CONTENT_BYTES:
                        raise HTTPException(
                            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                            detail="Nội dung trang web vượt quá giới hạn tối đa 2MB.",
                        )
                    raw_bytes.extend(chunk)
    except HTTPException:
        raise
    except httpx.HTTPError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Không thể tải nội dung từ URL: {exc}",
        )

    raw_bytes_final = bytes(raw_bytes)
    if mime_type.startswith("text/plain"):
        extracted_text = clean_text(raw_bytes_final.decode("utf-8", errors="replace"))
    else:
        extracted_text = extract_text_from_html(raw_bytes_final)

    if not extracted_text:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Không trích xuất được nội dung văn bản hợp lệ từ URL.",
        )

    chunks = split_text(extracted_text)
    if not chunks:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Nội dung từ URL không tạo được đoạn tri thức hợp lệ.",
        )

    embeddings = await _embed_batch_with_metering(service, agent_id, chunks)

    target_source = (payload.source or "").strip() or target_url
    if payload.replace_existing:
        await db.execute(
            delete(KnowledgeChunk).where(
                KnowledgeChunk.agent_id == agent_id,
                KnowledgeChunk.source == target_source,
            )
        )

    for idx, (chunk_text, vector) in enumerate(zip(chunks, embeddings)):
        db.add(
            KnowledgeChunk(
                agent_id=agent_id,
                content=chunk_text,
                source=target_source,
                source_type="url",
                chunk_index=idx,
                is_active=True,
                embedding=vector,
            )
        )

    await db.flush()

    return IngestResponse(
        agent_id=agent_id,
        chunks_created=len(chunks),
        source=target_source,
        message=f"Đã thu thập và vector hóa thành công {len(chunks)} đoạn tri thức từ URL.",
    )


@router.post(
    "/search-test",
    response_model=RetrievalTestResponse,
    summary="Test Hybrid RAG retrieval quality without calling LLM",
)
async def search_test(
    agent_id: uuid.UUID,
    payload: RetrievalTestRequest,
    current_user: Annotated[User, Depends(require_permissions(PermissionCode.KNOWLEDGE_READ))],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """Run Hybrid Search (Vector + Keyword + RRF) and return ranked chunks & match scores."""
    await verify_agent_access(agent_id, current_user, db)

    clean_query = payload.query.strip()
    detailed = await rag_service.search_relevant_chunks_detailed(
        db=db,
        agent_id=agent_id,
        query_text=clean_query,
        top_k=payload.top_k,
    )

    results: list[RetrievalTestChunkResult] = []
    for item in detailed:
        chunk = item["chunk"]
        results.append(
            RetrievalTestChunkResult(
                id=chunk.id,
                source=chunk.source,
                source_type=getattr(chunk, "source_type", None) or "file",
                chunk_index=chunk.chunk_index,
                content=chunk.content,
                similarity_score=float(item.get("similarity_score", 0.0)),
                match_type=str(item.get("match_type", "vector")),
            )
        )

    return RetrievalTestResponse(query=clean_query, results=results)


@router.patch(
    "/sources/toggle",
    summary="Bulk activate or deactivate all chunks of a document source",
)
async def toggle_source_active(
    agent_id: uuid.UUID,
    payload: SourceToggleRequest,
    current_user: Annotated[User, Depends(require_permissions(PermissionCode.KNOWLEDGE_WRITE))],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """Bulk update is_active and updated_at for all chunks belonging to (agent_id, source)."""
    await verify_agent_access(agent_id, current_user, db)

    target_source = payload.source.strip()
    stmt = (
        update(KnowledgeChunk)
        .where(
            KnowledgeChunk.agent_id == agent_id,
            _source_filter_clause(target_source),
        )
        .values(
            is_active=payload.is_active,
            updated_at=datetime.now(timezone.utc),
        )
    )
    res = await db.execute(stmt)
    if res.rowcount == 0:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Không tìm thấy nguồn tài liệu cần cập nhật.",
        )

    await db.flush()
    return {
        "source": target_source,
        "is_active": payload.is_active,
        "updated_count": res.rowcount,
    }


@router.patch(
    "/{chunk_id}",
    response_model=KnowledgeChunkResponse,
    summary="Update a single knowledge chunk's content and/or active status",
)
async def update_chunk(
    agent_id: uuid.UUID,
    chunk_id: uuid.UUID,
    payload: ChunkUpdateRequest,
    current_user: Annotated[User, Depends(require_permissions(PermissionCode.KNOWLEDGE_WRITE))],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """
    Update chunk content or is_active flag:
      - Re-embeds ONLY when `content` is provided and actually changed.
      - Toggling `is_active` or saving identical content skips `get_embedding` and `record_usage`.
    """
    service, _ = await verify_agent_access(agent_id, current_user, db)

    res = await db.execute(
        select(KnowledgeChunk).where(
            KnowledgeChunk.id == chunk_id,
            KnowledgeChunk.agent_id == agent_id,
        )
    )
    chunk = res.scalar_one_or_none()
    if chunk is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Chunk not found.",
        )

    if payload.content is not None:
        new_content = payload.content.strip()
        if not new_content:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Nội dung đoạn tri thức không được để trống.",
            )
        if new_content != chunk.content:
            await _enforce_embedding_quota(db, service, agent_id)
            new_vector = await _embed_single_with_metering(service, agent_id, new_content)
            chunk.content = new_content
            chunk.embedding = new_vector

    if payload.is_active is not None:
        chunk.is_active = payload.is_active

    chunk.updated_at = datetime.now(timezone.utc)
    await db.flush()
    return chunk


@router.delete(
    "/{chunk_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a single knowledge chunk",
)
async def delete_chunk(
    agent_id: uuid.UUID,
    chunk_id: uuid.UUID,
    current_user: Annotated[User, Depends(require_permissions(PermissionCode.KNOWLEDGE_DELETE))],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """Delete a specific chunk belonging to the agent."""
    await verify_agent_access(agent_id, current_user, db)

    stmt = delete(KnowledgeChunk).where(
        KnowledgeChunk.id == chunk_id,
        KnowledgeChunk.agent_id == agent_id,
    )
    res = await db.execute(stmt)
    if res.rowcount == 0:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Chunk not found.",
        )
    return None


@router.delete(
    "",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Wipe all knowledge chunks or delete by source document",
)
async def delete_all_chunks(
    agent_id: uuid.UUID,
    current_user: Annotated[User, Depends(require_permissions(PermissionCode.KNOWLEDGE_DELETE))],
    db: Annotated[AsyncSession, Depends(get_db)],
    source: str | None = Query(default=None, description="Optional: delete only chunks from this source document"),
):
    """Delete all chunks belonging to an agent or filter by source."""
    await verify_agent_access(agent_id, current_user, db)

    stmt = delete(KnowledgeChunk).where(KnowledgeChunk.agent_id == agent_id)
    if source is not None and source.strip() != "":
        stmt = stmt.where(_source_filter_clause(source.strip()))

    await db.execute(stmt)
    return None
