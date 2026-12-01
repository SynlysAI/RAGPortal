"""文件已在知识库中时,上传按“已入库”返回既有记录。"""

from datetime import datetime, timezone
from io import BytesIO
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.datastructures import UploadFile

from app.api.v1 import uploads as uploads_api
from app.api.v1.auth import UserInfo, get_current_user
from app.core.db import get_session
from app.core.weknora import WeknoraError
from app.main import app
from app.models.upload import Base, Upload
from app.services import upload_service


def _stored_upload(*, knowledge_id="wk-1", uploader_user_id="plane-research-bff"):
    """构造一条别的账号留下的上传记录。"""
    now = datetime.now(timezone.utc).isoformat()
    return Upload(
        knowledge_id=knowledge_id,
        kb_id="kb-1",
        kb_name="器件",
        uploader_user_id=uploader_user_id,
        uploader_username=uploader_user_id,
        file_name="论文.pdf",
        file_type="pdf",
        file_size=4,
        file_hash="a" * 64,
        parse_status="processing",
        uploaded_at=now,
        last_synced_at=now,
    )


def _pdf():
    """构造一个已读完内容的 PDF 上传对象。"""
    return UploadFile(file=BytesIO(b"pdf!"), filename="paper.pdf", headers=None)


@pytest.fixture
async def session():
    """提供仅包含上传表的内存数据库会话。"""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield factory
    await engine.dispose()


@pytest.fixture
def duplicate_upstream(monkeypatch):
    """知识库校验放行,WeKnora 对上传回答 409 并指出已存在的文档。"""

    async def allowed_kb(_kb_id: str) -> bool:
        """测试中允许任意 KB。"""
        return True

    async def find_kb(_kb_id: str):
        """测试中不需要 KB 名称。"""
        return {}

    def duplicate(**_kwargs):
        """模拟 WeKnora 的重复文件应答。"""
        raise WeknoraError(409, "File already exists: 论文.pdf", {"data": {"id": "wk-1"}})

    monkeypatch.setattr(upload_service, "is_kb_allowed", allowed_kb)
    monkeypatch.setattr(upload_service, "find_kb", find_kb)
    monkeypatch.setattr(upload_service, "weknora_upload_file", duplicate)
    sync_mock = AsyncMock(return_value=None)
    monkeypatch.setattr(upload_service, "sync_one", sync_mock)
    return sync_mock


async def _upload(session):
    """以个人账号向 kb-1 上传一份 PDF。"""
    return await upload_service.handle_upload(
        session=session,
        kb_id="kb-1",
        file=_pdf(),
        uploader_user_id="student-1",
        uploader_username="student",
        uploader_organization="",
        file_sha256="",
        max_size_bytes=1024,
        allowed_types={"pdf"},
    )


async def test_duplicate_upload_carries_the_existing_record(session, duplicate_upstream):
    """RAGPortal 有这份文档的上传记录时,把它随“文件已存在”一起交给调用方。"""
    async with session() as database:
        existing = _stored_upload()
        database.add(existing)
        await database.commit()
        with pytest.raises(upload_service.UploadExists) as exc:
            await _upload(database)

    assert exc.value.record.knowledge_id == "wk-1"
    duplicate_upstream.assert_awaited_once()


async def test_duplicate_upload_without_record_keeps_plain_conflict(session, duplicate_upstream):
    """文档不是经 RAGPortal 上传的时,仍然只是普通的 409。"""
    async with session() as database:
        with pytest.raises(upload_service.UploadError) as exc:
            await _upload(database)

    assert exc.value.status_code == 409
    assert exc.value.message == "文件已存在"
    duplicate_upstream.assert_not_awaited()


async def test_status_refresh_failure_does_not_hide_the_record(session, duplicate_upstream, monkeypatch):
    """同步解析状态失败不影响返回既有记录。"""
    monkeypatch.setattr(upload_service, "sync_one", AsyncMock(side_effect=RuntimeError("weknora down")))
    async with session() as database:
        database.add(_stored_upload())
        await database.commit()
        with pytest.raises(upload_service.UploadExists) as exc:
            await _upload(database)

    assert exc.value.record.knowledge_id == "wk-1"


def test_upload_route_answers_409_with_the_existing_record(monkeypatch):
    """接口保持 409 和原提示文案,并在 existing 字段带回既有记录。"""
    record = _stored_upload()
    record.id = 4321

    async def conflicting_upload(**_kwargs):
        """模拟服务层判定文件已存在。"""
        raise upload_service.UploadExists(record)

    async def empty_session():
        """接口层测试不需要数据库。"""
        yield None

    monkeypatch.setattr(uploads_api, "handle_upload", conflicting_upload)
    app.dependency_overrides[get_current_user] = lambda: UserInfo(
        user_id="student-1", username="student", role="user"
    )
    app.dependency_overrides[get_session] = empty_session
    try:
        with TestClient(app) as client:
            response = client.post(
                "/api/uploads",
                data={"kb_id": "kb-1"},
                files={"file": ("paper.pdf", b"pdf!", "application/pdf")},
            )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 409
    payload = response.json()
    assert payload["detail"] == "文件已存在"
    assert payload["existing"]["id"] == 4321
    assert payload["existing"]["knowledge_id"] == "wk-1"
