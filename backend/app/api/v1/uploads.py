"""上传与个人历史路由。"""
from typing import Optional
from uuid import UUID

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import JSONResponse
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.auth import get_current_user, UserInfo
from app.core.config import get_settings
from app.core.db import get_session
from app.models.upload import Upload
from app.services.ai4ms_user_service import find_ai4ms_user
from app.services.sync_service import sync_one, sync_pending
from app.services.upload_service import UploadError, UploadExists, handle_upload

router = APIRouter(prefix="/api/uploads", tags=["uploads"])


def _to_dict(u: Upload) -> dict:
    """序列化 Upload 为前端可读字典。"""
    return {
        "id": u.id,
        "knowledge_id": u.knowledge_id,
        "kb_id": u.kb_id,
        "kb_name": u.kb_name,
        "uploader_user_id": u.uploader_user_id,
        "uploader_username": u.uploader_username,
        "uploader_organization": u.uploader_organization,
        "workspace_slug": u.workspace_slug,
        "research_project_id": u.research_project_id,
        "chain_node_id": u.chain_node_id,
        "org_unit_id": u.org_unit_id,
        "org_unit_name": u.org_unit_name,
        "chain_id": u.chain_id,
        "file_name": u.file_name,
        "file_type": u.file_type,
        "file_size": u.file_size,
        "file_hash": u.file_hash,
        "parse_status": u.parse_status,
        "parse_error": u.parse_error,
        "task_id": u.weknora_task_id,
        "uploaded_at": u.uploaded_at,
    }


async def _resolve_upload_user(
    *,
    request: Request,
    current_user: UserInfo,
    uploader_user_id: Optional[str],
) -> UserInfo:
    """解析本次上传应归属的用户。

    Args:
        request: 当前请求对象，用于透传 Authorization。
        current_user: 当前登录用户。
        uploader_user_id: 管理员指定的上传者 user_id。

    Returns:
        本次上传记录应使用的上传者信息。

    Raises:
        HTTPException: 非管理员指定上传者，或目标用户不存在。
    """
    target_user_id = (uploader_user_id or "").strip()
    if not target_user_id:
        return current_user
    if target_user_id == current_user.user_id:
        return current_user
    if current_user.role != "admin":
        raise HTTPException(status_code=403, detail="仅管理员可以指定上传者")

    target_user = await find_ai4ms_user(
        request.headers.get("Authorization", ""),
        target_user_id,
    )
    if target_user is None:
        raise HTTPException(status_code=400, detail="指定上传者不存在")
    return target_user


@router.post("")
async def upload(
    request: Request,
    file: UploadFile = File(...),
    kb_id: str = Form(...),
    uploader_user_id: Optional[str] = Form(None),
    workspace_slug: Optional[str] = Form(None),
    research_project_id: Optional[str] = Form(None),
    chain_node_id: Optional[str] = Form(None),
    org_unit_id: Optional[str] = Form(None),
    org_unit_name: Optional[str] = Form(None),
    chain_id: Optional[str] = Form(None),
    file_sha256: Optional[str] = Form(None),
    user: UserInfo = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """上传单个文件到指定 KB。

    文件已在 KB 中时返回 409:detail 仍是提示文案,existing 是 RAGPortal 已保存的上传记录。
    """
    settings = get_settings()
    upload_user = await _resolve_upload_user(
        request=request,
        current_user=user,
        uploader_user_id=uploader_user_id,
    )
    research_metadata = _validate_research_metadata(
        workspace_slug=workspace_slug,
        research_project_id=research_project_id,
        chain_node_id=chain_node_id,
    )
    group_metadata = _validate_group_metadata(
        org_unit_id=org_unit_id,
        org_unit_name=org_unit_name,
        chain_id=chain_id,
    )
    max_size_mb = (
        settings.research_upload_max_size_mb
        if research_metadata["workspace_slug"]
        else settings.upload_max_size_mb
    )
    try:
        record = await handle_upload(
            session=session,
            kb_id=kb_id,
            file=file,
            uploader_user_id=upload_user.user_id,
            uploader_username=upload_user.username,
            uploader_organization=upload_user.organization,
            workspace_slug=research_metadata["workspace_slug"],
            research_project_id=research_metadata["research_project_id"],
            chain_node_id=research_metadata["chain_node_id"],
            org_unit_id=group_metadata["org_unit_id"],
            org_unit_name=group_metadata["org_unit_name"],
            chain_id=group_metadata["chain_id"],
            file_sha256=(file_sha256 or "").strip(),
            max_size_bytes=max_size_mb * 1024 * 1024,
            allowed_types=settings.allowed_file_types_set,
        )
    except UploadExists as e:
        # 文件已在知识库中:保持 409 和原有提示文案,并把既有记录带回,调用方可按已入库处理。
        return JSONResponse(
            status_code=409,
            content={"detail": "文件已存在", "existing": _to_dict(e.record)},
        )
    except UploadError as e:
        raise HTTPException(status_code=e.status_code, detail=e.message)
    return _to_dict(record)


def _validate_research_metadata(
    *,
    workspace_slug: Optional[str],
    research_project_id: Optional[str],
    chain_node_id: Optional[str],
) -> dict[str, str]:
    """校验 Plane 传入的课题 metadata；全部缺省兼容旧客户端。

    Args:
        workspace_slug: Plane Workspace slug。
        research_project_id: Plane 课题 ID。
        chain_node_id: Plane Chain Node ID。

    Returns:
        规范化后的三项 metadata。

    Raises:
        HTTPException: 任一项存在但三项不完整，或格式不合法。
    """
    values = (workspace_slug or "").strip(), (research_project_id or "").strip(), (chain_node_id or "").strip()
    if not any(values):
        return {"workspace_slug": "", "research_project_id": "", "chain_node_id": ""}
    workspace, project_id, node_id = values
    if not all(values):
        raise HTTPException(status_code=422, detail="research metadata must contain workspace_slug, research_project_id and chain_node_id")
    if not 1 <= len(workspace) <= 64 or not all(char.isalnum() or char in "-_" for char in workspace):
        raise HTTPException(status_code=422, detail="workspace_slug is invalid")
    try:
        UUID(project_id)
        UUID(node_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="research IDs must be UUIDs") from exc
    return {"workspace_slug": workspace, "research_project_id": project_id, "chain_node_id": node_id}


def _validate_group_metadata(
    *,
    org_unit_id: Optional[str],
    org_unit_name: Optional[str],
    chain_id: Optional[str],
) -> dict[str, str]:
    """校验小组知识库追溯字段；全部缺省时兼容旧客户端。

    Args:
        org_unit_id: 小组组织节点 ID。
        org_unit_name: 小组名称。
        chain_id: 研究链 ID。

    Returns:
        规范化后的小组 metadata。

    Raises:
        HTTPException: 任一项存在但三项不完整，或格式不合法。
    """
    values = (org_unit_id or "").strip(), (org_unit_name or "").strip(), (chain_id or "").strip()
    if not any(values):
        return {"org_unit_id": "", "org_unit_name": "", "chain_id": ""}
    unit_id, unit_name, chain = values
    if not all(values):
        raise HTTPException(status_code=422, detail="group metadata must contain org_unit_id, org_unit_name and chain_id")
    if not 1 <= len(unit_name) <= 255:
        raise HTTPException(status_code=422, detail="org_unit_name is invalid")
    try:
        UUID(unit_id)
        UUID(chain)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="group IDs must be UUIDs") from exc
    return {"org_unit_id": unit_id, "org_unit_name": unit_name, "chain_id": chain}


@router.get("/mine")
async def list_my_uploads(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    user: UserInfo = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """当前用户上传记录(按上传时间倒序)。

    每次拉取列表前先懒同步最近的 pending/processing 记录，
    让页面尽量展示 WeKnora 的最新解析状态。
    """
    await sync_pending(session)
    offset = (page - 1) * page_size
    stmt = (
        select(Upload)
        .where(Upload.uploader_user_id == user.user_id)
        .order_by(Upload.uploaded_at.desc())
        .offset(offset)
        .limit(page_size)
    )
    result = await session.execute(stmt)
    items = [_to_dict(u) for u in result.scalars().all()]
    return {"items": items, "page": page, "page_size": page_size}


@router.get("/{upload_id}")
async def get_upload(
    upload_id: int,
    knowledge_id: Optional[str] = Query(None, max_length=36),
    user: UserInfo = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """单条记录详情(同时触发该记录的状态懒同步)。

    普通用户只能查自己的记录;admin 可查任何记录。
    非所有者同时给出该记录的 knowledge_id 时也可以查:Plane 持有上传回执,
    但记录可能属于另一个账号,例如早期统一由 Plane 服务身份上传的那批。

    Args:
        upload_id: 上传记录 ID。
        knowledge_id: 可选的 WeKnora 文档 ID;非所有者凭它读取记录状态。
        user: 当前登录用户。
        session: 异步数据库会话。

    Returns:
        上传记录详情。

    Raises:
        HTTPException: 记录不存在,或调用方无权查看。
    """
    stmt = select(Upload).where(Upload.id == upload_id)
    if user.role != "admin":
        presented = (knowledge_id or "").strip()
        if presented:
            stmt = stmt.where(or_(Upload.uploader_user_id == user.user_id, Upload.knowledge_id == presented))
        else:
            stmt = stmt.where(Upload.uploader_user_id == user.user_id)
    result = await session.execute(stmt)
    upload = result.scalars().first()
    if upload is None:
        raise HTTPException(status_code=404, detail="记录不存在")
    await sync_one(session, upload)
    return _to_dict(upload)
