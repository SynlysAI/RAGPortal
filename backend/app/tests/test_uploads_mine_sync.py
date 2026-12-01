"""上传记录列表与详情：状态同步与访问权限。"""
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.v1.auth import UserInfo, get_current_user
from app.api.v1 import uploads as uploads_api
from app.core.db import get_session
from app.main import app
from app.models.upload import Base
from app.services.sync_service import _map_status


class _FakeScalarResult:
    """模拟 SQLAlchemy scalars() 返回值。"""

    def __init__(self, items):
        self._items = items

    def all(self):
        """返回查询结果列表。"""
        return self._items

    def first(self):
        """返回第一行，供单条上传详情查询复用。"""
        return self._items[0] if self._items else None


class _FakeResult:
    """模拟 SQLAlchemy execute() 的返回值。"""

    def __init__(self, items):
        self._items = items

    def scalars(self):
        """返回模拟的标量结果集。"""
        return _FakeScalarResult(self._items)


class _FakeSession:
    """模拟数据库会话。"""

    def __init__(self, items):
        self._items = items

    async def execute(self, stmt):
        """返回固定查询结果。"""
        return _FakeResult(self._items)


def test_my_uploads_list_triggers_status_sync(monkeypatch):
    """访问我的记录列表时应先刷新 pending/processing 状态。"""
    upload = uploads_api.Upload(
        id=1,
        knowledge_id="k-1",
        kb_id="kb-1",
        kb_name="测试知识库",
        uploader_user_id="u1",
        uploader_username="alice",
        uploader_organization="R&D",
        file_name="report.pdf",
        file_type="pdf",
        file_size=123,
        file_hash="",
        parse_status="pending",
        parse_error="",
        weknora_task_id="",
        uploaded_at="2026-08-03T00:00:00+08:00",
        last_synced_at="2026-08-03T00:00:00+08:00",
    )

    async def fake_sync_pending(session, limit=50):
        """模拟状态同步把记录推进到成功。"""
        upload.parse_status = "success"
        return 1

    async def fake_session_dep():
        """提供假的数据库会话。"""
        yield _FakeSession([upload])

    monkeypatch.setattr(uploads_api, "sync_pending", fake_sync_pending)
    app.dependency_overrides[get_current_user] = lambda: UserInfo(
        user_id="u1",
        username="alice",
        role="user",
        status="active",
        organization="R&D",
    )
    app.dependency_overrides[get_session] = fake_session_dep

    try:
        with TestClient(app) as client:
            resp = client.get("/api/uploads/mine")
        assert resp.status_code == 200
        assert resp.json()["items"][0]["parse_status"] == "success"
    finally:
        app.dependency_overrides.clear()


def test_upload_detail_reports_finalizing_as_reference_ready(monkeypatch):
    """基础解析完成的 finalizing 记录应通过上传详情返回 success。"""
    upload = uploads_api.Upload(
        id=743,
        knowledge_id="k-finalizing",
        kb_id="kb-1",
        kb_name="测试知识库",
        uploader_user_id="u1",
        uploader_username="alice",
        uploader_organization="R&D",
        file_name="paper.pdf",
        file_type="pdf",
        file_size=123,
        file_hash="",
        parse_status="processing",
        parse_error="",
        weknora_task_id="",
        uploaded_at="2026-11-04T18:16:00+08:00",
        last_synced_at="2026-11-04T18:16:00+08:00",
    )

    async def fake_sync_one(session, item):
        """模拟 WeKnora 已进入 finalizing 的懒同步。"""
        item.parse_status, item.parse_error = _map_status("finalizing")
        return item

    async def fake_session_dep():
        """提供假的数据库会话。"""
        yield _FakeSession([upload])

    monkeypatch.setattr(uploads_api, "sync_one", fake_sync_one)
    app.dependency_overrides[get_current_user] = lambda: UserInfo(
        user_id="u1",
        username="alice",
        role="user",
        status="active",
        organization="R&D",
    )
    app.dependency_overrides[get_session] = fake_session_dep

    try:
        with TestClient(app) as client:
            response = client.get("/api/uploads/743")
        assert response.status_code == 200
        assert response.json()["parse_status"] == "success"
    finally:
        app.dependency_overrides.clear()


def _owned_upload(uploader_user_id="u1"):
    """构造一条属于指定上传者的上传记录。"""
    now = datetime.now(timezone.utc).isoformat()
    return uploads_api.Upload(
        knowledge_id="k-1",
        kb_id="kb-1",
        kb_name="测试知识库",
        uploader_user_id=uploader_user_id,
        uploader_username=uploader_user_id,
        file_name="report.pdf",
        file_type="pdf",
        file_size=123,
        uploaded_at=now,
        last_synced_at=now,
    )


@pytest.fixture
async def session():
    """提供仅包含上传表的内存数据库会话。"""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield factory
    await engine.dispose()


@pytest.mark.parametrize(
    ("caller_id", "role", "knowledge_id", "allowed"),
    [
        pytest.param("u1", "user", None, True, id="owner"),
        pytest.param("u2", "user", None, False, id="other-user-without-knowledge-id"),
        pytest.param("u2", "user", "k-other", False, id="other-user-with-wrong-knowledge-id"),
        pytest.param("u2", "user", "k-1", True, id="other-user-with-knowledge-id"),
        pytest.param("admin-1", "admin", None, True, id="admin"),
    ],
)
async def test_upload_detail_requires_ownership_or_knowledge_id(
    monkeypatch, session, caller_id, role, knowledge_id, allowed
):
    """上传详情只对记录所有者、管理员，或出示该记录 knowledge_id 的登录用户开放。"""
    sync_mock = AsyncMock(return_value=None)
    monkeypatch.setattr(uploads_api, "sync_one", sync_mock)
    user = UserInfo(user_id=caller_id, username=caller_id, role=role)
    async with session() as database:
        database.add(_owned_upload())
        await database.commit()
        if not allowed:
            with pytest.raises(HTTPException) as exc:
                await uploads_api.get_upload(1, knowledge_id=knowledge_id, user=user, session=database)
            assert exc.value.status_code == 404
            sync_mock.assert_not_awaited()
            return
        payload = await uploads_api.get_upload(1, knowledge_id=knowledge_id, user=user, session=database)

    assert payload["knowledge_id"] == "k-1"
    sync_mock.assert_awaited_once()
