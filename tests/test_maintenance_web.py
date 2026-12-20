"""维护页与确认页：需要登录、确认页展示影响范围、表单 CSRF、严格 CSP（无内联脚本 / 样式 / 事件属性、无第三方资源）。"""

import re
from pathlib import Path

import httpx
import pytest

from note_cue.api.app import create_app
from note_cue.app_context import build_context
from note_cue.clock import now_millis
from note_cue.consts.item_consts import ItemStatus, Urgency
from note_cue.consts.maintenance_consts import MaintenanceNotice, MaintenanceStatus
from note_cue.consts.message_consts import PrefilterResult
from note_cue.consts.time_consts import MILLIS_PER_DAY
from note_cue.model.orm import Base, ItemSource, MaintenanceJob, NoticeItem, RawMessage
from tests.conftest import CLASS_GROUP
from tests.fakes import DEFAULT_JUDGEMENT, RuleCompleter
from tests.test_notify_service import RecordingNotifier
from tests.test_web import (
    CSRF_PATTERN,
    EXTERNAL_RESOURCE_PATTERN,
    INLINE_SCRIPT_PATTERN,
    INLINE_STYLE_PATTERN,
    _login,
    _settings,
)

PAGES = ("/maintenance", "/maintenance/reorganize", "/maintenance/tidy")
HTTP_OK = 200
HTTP_SEE_OTHER = 303
HTTP_FORBIDDEN = 403
HTTP_UNPROCESSABLE_ENTITY = 422
STAT_PATTERN = re.compile(r"<dt>([^<]+)</dt><dd>([^<]+)</dd>")


@pytest.fixture
async def board(tmp_path: Path):
    notifier = RecordingNotifier()
    completer = RuleCompleter({"班会": {**DEFAULT_JUDGEMENT, "title": "重判班会"}})
    context = build_context(_settings(tmp_path), completer=completer, notifiers=[notifier])
    async with context.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    now = now_millis()
    future = now + MILLIS_PER_DAY
    async with context.session_factory() as session:
        raw = RawMessage(
            group_id=CLASS_GROUP,
            message_id="1",
            sender_id=800000011,
            sent_at=now - MILLIS_PER_DAY,
            segments=[],
            plain_text="@全体成员 明天开班会",
            is_at_all=True,
            prefilter_result=PrefilterResult.DIRECT,
            is_processed=True,
            gmt_create=now - MILLIS_PER_DAY,
            gmt_modified=now,
        )
        auto = NoticeItem(
            title="班会",
            category="meeting",
            urgency=Urgency.DIGEST,
            fingerprint="f",
            group_id=CLASS_GROUP,
            start_at=future,
            gmt_create=now,
            gmt_modified=now,
        )
        duplicate = NoticeItem(
            title="班会！",
            category="meeting",
            urgency=Urgency.DIGEST,
            fingerprint="g",
            group_id=CLASS_GROUP,
            start_at=future,
            gmt_create=now,
            gmt_modified=now,
        )
        confirmed = NoticeItem(
            title="考试",
            category="exam",
            urgency=Urgency.DIGEST,
            status=ItemStatus.CONFIRMED,
            fingerprint="h",
            group_id=CLASS_GROUP,
            gmt_create=now,
            gmt_modified=now,
        )
        session.add_all([raw, auto, duplicate, confirmed])
        await session.flush()
        session.add(ItemSource(item_id=auto.id, raw_message_id=raw.id, gmt_create=now))
        await session.commit()
    app = create_app(context)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        yield client, context, notifier
    await context.close()


def _stats(page: str) -> dict[str, str]:
    return dict(STAT_PATTERN.findall(page))


async def test_requires_login(board) -> None:
    client, _, _ = board
    for path in PAGES:
        response = await client.get(path)
        assert response.status_code == HTTP_SEE_OTHER and response.headers["location"] == "/login", path
    response = await client.post("/maintenance/tidy", data={})
    assert response.status_code == HTTP_SEE_OTHER and response.headers["location"] == "/login"


async def test_pages_follow_strict_csp(board) -> None:
    client, _, _ = board
    await _login(client)
    for path in PAGES:
        response = await client.get(path)
        assert response.status_code == HTTP_OK, path
        assert "unsafe" not in response.headers["content-security-policy"]
        page = response.text
        assert INLINE_SCRIPT_PATTERN.search(page) is None, path
        assert INLINE_STYLE_PATTERN.search(page) is None, path
        assert EXTERNAL_RESOURCE_PATTERN.search(page) is None, path
    assert (await client.get("/static/js/maintenance.js")).status_code == HTTP_OK
    assert (await client.get("/static/css/maintenance.css")).status_code == HTTP_OK
    # 设置页标签行里有维护入口
    assert 'href="/maintenance"' in (await client.get("/settings")).text


async def test_reorganize_confirm_page_shows_scope(board) -> None:
    client, _, _ = board
    await _login(client)
    page = (await client.get("/maintenance/reorganize")).text
    stats = _stats(page)
    # 有来源消息的自动事务 1 条；没有来源的重复项无法重判；人工确认的保留
    assert stats["将清除的自动事务"] == "1"
    assert stats["保留（人工处理过）"] == "1"
    assert stats["保留（无法重判）"] == "1"
    assert stats["将重判的消息"] == "1"
    assert stats["预计模型调用"] == "约 1 次"
    assert "今日剩余预算" in stats
    assert 'action="/maintenance/reorganize"' in page and "confirm(" not in page


async def test_posts_require_csrf(board) -> None:
    client, context, _ = board
    await _login(client)
    for path in ("/maintenance/reorganize", "/maintenance/reorganize/resume", "/maintenance/tidy"):
        response = await client.post(path, data={"csrf_token": "wrong"})
        assert response.status_code == HTTP_FORBIDDEN, path
        response = await client.post(path, data={})
        assert response.status_code == HTTP_UNPROCESSABLE_ENTITY, path
    async with context.session_factory() as session:
        assert (await session.get(MaintenanceJob, 1)) is None


async def test_tidy_flow_reports_result(board) -> None:
    client, _, notifier = board
    await _login(client)
    confirm = (await client.get("/maintenance/tidy")).text
    assert _stats(confirm)["将合并掉的重复事务"] == "1"
    token = CSRF_PATTERN.search(confirm).group(1)
    response = await client.post("/maintenance/tidy", data={"csrf_token": token})
    assert response.status_code == HTTP_SEE_OTHER
    location = response.headers["location"]
    assert re.fullmatch(r"/maintenance\?result=\d+", location)
    page = (await client.get(location)).text
    assert "整理完成" in page and "合并掉 1 条重复事务" in page
    assert notifier.messages == []
    # 查询参数校验：非法 id 不接受
    assert (await client.get("/maintenance?result=0")).status_code == HTTP_UNPROCESSABLE_ENTITY
    assert (await client.get("/maintenance?notice=evil")).status_code == HTTP_UNPROCESSABLE_ENTITY


async def test_reorganize_flow_runs_in_background(board) -> None:
    client, context, notifier = board
    await _login(client)
    token = CSRF_PATTERN.search((await client.get("/maintenance/reorganize")).text).group(1)
    response = await client.post("/maintenance/reorganize", data={"csrf_token": token})
    assert response.headers["location"] == f"/maintenance?notice={MaintenanceNotice.STARTED.value}"
    await context.maintenance.join()
    page = (await client.get("/maintenance")).text
    assert "已完成" in page and "1 / 1" in page
    async with context.session_factory() as session:
        job = await session.get(MaintenanceJob, 1)
    assert job.status == MaintenanceStatus.DONE and job.created_items == 1
    assert notifier.messages == []
    # 完成后再点一次：没有可以继续的；重新确认页照常显示
    response = await client.post("/maintenance/reorganize/resume", data={"csrf_token": token})
    assert response.headers["location"] == f"/maintenance?notice={MaintenanceNotice.NOT_PAUSED.value}"
