"""上传业务逻辑:WeKnora 调用 + SQLite 双写。"""
import contextlib
import hashlib

from fastapi import UploadFile
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.weknora import WeknoraError, upload_file as weknora_upload_file
from app.models.upload import Upload
from app.services.kb_service import find_kb, is_kb_allowed
from app.services.sync_service import sync_one


class UploadError(Exception):
    """上传业务错误,带 status_code。"""

    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.message = message


class UploadExists(Exception):
    """文件已在知识库中;``record`` 是 RAGPortal 已保存的那条上传记录。"""

    def __init__(self, record: Upload):
        super().__init__("文件已存在")
        self.record = record


def _file_extension(filename: str) -> str:
    """提取扩展名(小写无点)。"""
    return filename.rsplit(".", 1)[-1].lower() if "." in filename else ""


async def handle_upload(
    *,
    session: AsyncSession,
    kb_id: str,
    file: UploadFile,
    uploader_user_id: str,
    uploader_username: str,
    uploader_organization: str,
    workspace_slug: str = "",
    research_project_id: str = "",
    chain_node_id: str = "",
    org_unit_id: str = "",
    org_unit_name: str = "",
    chain_id: str = "",
    file_sha256: str = "",
    max_size_bytes: int,
    allowed_types: set[str],
) -> Upload:
    """处理一次上传:校验 → 调 WeKnora → 写 SQLite。

    Raises:
        UploadError: 业务校验失败(权限/大小/类型/重复/上游错误)。
        UploadExists: 文件已在知识库中,且 RAGPortal 保存有它的上传记录。
    """
    try:
        if not await is_kb_allowed(kb_id):
            raise UploadError(403, "无权上传到此知识库")
        kb = await find_kb(kb_id)
    except WeknoraError as exc:
        if exc.status == 401:
            raise UploadError(401, "WeKnora 认证失败，请检查 API Key") from exc
        raise UploadError(exc.status, exc.message) from exc

    file_bytes = await file.read()
    if len(file_bytes) > max_size_bytes:
        raise UploadError(413, f"文件超出大小限制({max_size_bytes // (1024 * 1024)}MB)")

    ext = _file_extension(file.filename or "")
    if ext not in allowed_types:
        raise UploadError(400, f"不支持的文件类型:{ext}")

    actual_sha256 = hashlib.sha256(file_bytes).hexdigest()
    if file_sha256 and file_sha256.lower() != actual_sha256:
        raise UploadError(400, "文件 sha256 与 metadata 不一致")

    try:
        weknora_resp = await weknora_upload_file(
            kb_id=kb_id,
            file_bytes=file_bytes,
            file_name=file.filename or "untitled",
            file_size=len(file_bytes),
            uploader_user_id=uploader_user_id,
            uploader_username=uploader_username,
            uploader_organization=uploader_organization,
            custom_filename=file.filename or "",
            research_metadata={
                "workspace_slug": workspace_slug,
                "research_project_id": research_project_id,
                "chain_node_id": chain_node_id,
                "org_unit_id": org_unit_id,
                "org_unit_name": org_unit_name,
                "chain_id": chain_id,
            },
        )
    except WeknoraError as e:
        if e.status == 409:
            raise await _duplicate_upload_error(session, kb_id=kb_id, payload=e.payload) from e
        raise UploadError(e.status, e.message) from e

    knowledge_id = weknora_resp.get("id")
    if not knowledge_id:
        raise UploadError(502, "WeKnora 响应缺少 knowledge id")

    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat()
    record = Upload(
        knowledge_id=knowledge_id,
        kb_id=kb_id,
        kb_name=kb["name"] if kb else "",
        uploader_user_id=uploader_user_id,
        uploader_username=uploader_username,
        uploader_organization=uploader_organization,
        workspace_slug=workspace_slug,
        research_project_id=research_project_id,
        chain_node_id=chain_node_id,
        org_unit_id=org_unit_id,
        org_unit_name=org_unit_name,
        chain_id=chain_id,
        file_name=file.filename or "untitled",
        file_type=ext,
        file_size=len(file_bytes),
        file_hash=str(weknora_resp.get("file_hash") or actual_sha256).strip(),
        parse_status="pending",
        parse_error="",
        weknora_task_id=weknora_resp.get("task_id", ""),
        uploaded_at=now,
        last_synced_at=now,
    )
    session.add(record)
    await session.commit()
    await session.refresh(record)
    return record


async def _duplicate_upload_error(session: AsyncSession, *, kb_id: str, payload: dict):
    """解析 WeKnora 判定重复时对应的既有上传记录。

    Args:
        session: 异步 DB 会话。
        kb_id: 本次上传的目标知识库。
        payload: WeKnora 409 响应体,其中 data 为已存在的文档。

    Returns:
        找到记录时返回携带该记录的 UploadExists,调用方可按已入库处理;
        RAGPortal 没有对应记录(文档不是经 RAGPortal 上传的)时退回普通的 UploadError。
    """
    data = payload.get("data") if isinstance(payload, dict) else None
    knowledge_id = str(data.get("id") or "").strip() if isinstance(data, dict) else ""
    record = None
    if knowledge_id:
        stmt = select(Upload).where(Upload.knowledge_id == knowledge_id, Upload.kb_id == kb_id)
        record = (await session.execute(stmt)).scalars().first()
    if record is None:
        return UploadError(409, "文件已存在")
    with contextlib.suppress(Exception):
        # 状态刷新只是尽力而为:刷新失败时库内状态仍是一份可用的回执。
        await sync_one(session, record)
    return UploadExists(record)
