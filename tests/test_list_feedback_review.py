"""评审问题回归：改期对比、排序、截断、反馈一致性、返回列表参数、页码越界、过期扫描、非法选中项、侧栏计数。"""

import re
import secrets
from pathlib import Path

import httpx
import pytest

from note_cue.api.app import create_app
from note_cue.app_context import build_context
from note_cue.clock import now_millis, to_local
from note_cue.consts.item_consts import ItemStatus, UpsertChange, Urgency
from note_cue.consts.time_consts import MILLIS_PER_DAY, MILLIS_PER_HOUR
from note_cue.consts.web_consts import ItemSortField
from note_cue.dao import item_dao
from note_cue.dao.item_dao import ItemQuery
from note_cue.model.orm import Base, NoticeItem
from note_cue.service.agenda import build_view, detail_week, format_moment
from note_cue.service.item_service import ItemService
from tests.test_item_service import TZ, _candidate, _outcome, _seed_raw, _when
from tests.test_web import _login, _settings

GROUP_ID = 900000041
FINGERPRINT_BYTES = 8
PAGE_SIZE = 20


def _item(title: str, now: int, **fields) -> NoticeItem:
    values = dict(
        category="meeting",
        urgency=Urgency.DIGEST,
        status=ItemStatus.PENDING,
        fingerprint=secrets.token_hex(FINGERPRINT_BYTES),
        group_id=GROUP_ID,
        gmt_create=now,
        gmt_modified=now,
    )
    return NoticeItem(title=title, **{**values, **fields})


@pytest.fixture
async def web(tmp_path: Path):
    context = build_context(_settings(tmp_path), completer=None, notifiers=[])
    async with context.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    transport = httpx.ASGITransport(app=create_app(context))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await _login(client)
        yield client, context
    await context.close()


async def _add(context, *items: NoticeItem) -> list[int]:
    async with context.session_factory() as session:
        session.add_all(items)
        await session.commit()
        return [item.id for item in items]


# ---- C-1 改期只记录真正变了的字段 ----


async def test_reschedule_only_records_changed_field(session_factory) -> None:
    await _seed_raw(session_factory, 2)
    service = ItemService(session_factory, TZ)
    start, deadline, new_deadline = _when(5 * MILLIS_PER_DAY), _when(6 * MILLIS_PER_DAY), _when(7 * MILLIS_PER_DAY)
    created = await service.upsert(
        _candidate("A", raw_ids=[1]), _outcome(title="班会：寒假实践分组", start_time=start, deadline=deadline)
    )
    moved = await service.upsert(
        _candidate("B", raw_ids=[2]),
        _outcome(title="班会改期", category="schedule_change", start_time=start, deadline=new_deadline),
    )
    assert moved.change == UpsertChange.RESCHEDULED and moved.item_id == created.item_id
    async with session_factory() as session:
        item = await session.get(NoticeItem, created.item_id)
    # 开始时间没变：不写原定开始时间；截止变了：写原定截止
    assert item.previous_start_at is None
    assert item.previous_deadline_at is not None and item.previous_deadline_at != item.deadline_at


async def test_reschedule_compare_skips_unchanged_field(web) -> None:
    client, context = web
    now = now_millis()
    start, deadline = now + 3 * MILLIS_PER_DAY, now + 5 * MILLIS_PER_DAY
    # 旧数据：两个原定时间都写了，但开始时间其实没变
    (item_id,) = await _add(
        context,
        _item(
            "只改截止",
            now,
            start_at=start,
            deadline_at=deadline,
            previous_start_at=start,
            previous_deadline_at=deadline - MILLIS_PER_DAY,
            reschedule_count=1,
        ),
    )
    page = (await client.get(f"/items/{item_id}")).text
    compare = re.search(r'<span class="reschedule-compare numeric">(.*?)</span>\s*</span>', page, re.S)
    assert compare, page
    struck = re.findall(r"<s>([^<]*)</s>", compare.group(1))
    # 只有截止一组对比；开始时间两边相同，不渲染
    assert struck == [format_moment(deadline - MILLIS_PER_DAY, now, TZ)]


def test_detail_week_marks_only_changed_previous_day() -> None:
    now = now_millis()
    # 开始时间已过（今天早些时候），锚点落在截止；开始时间没改过，只改了截止
    start, deadline = now - MILLIS_PER_HOUR, now + 2 * MILLIS_PER_DAY
    item = _item(
        "只改截止",
        now,
        start_at=start,
        deadline_at=deadline,
        previous_start_at=start,
        previous_deadline_at=deadline - MILLIS_PER_DAY,
    )
    week = detail_week(build_view(item, now, TZ, {}), now, TZ)
    marked = {cell.day for cell in week if cell.is_previous}
    assert to_local(start, TZ).date() not in marked
    expected = {to_local(deadline - MILLIS_PER_DAY, TZ).date()} & {cell.day for cell in week}
    assert marked == expected


# ---- C-2 按开始 / 截止时间排序时，无时间的排最后 ----


@pytest.mark.parametrize(
    ("sort", "field"), [(ItemSortField.START, "start_at"), (ItemSortField.DEADLINE, "deadline_at")]
)
async def test_sort_by_time_puts_untimed_last(session_factory, sort: ItemSortField, field: str) -> None:
    now = now_millis()
    async with session_factory() as session:
        session.add_all(
            [
                _item("无时间甲", now),
                _item("后", now, **{field: now + 2 * MILLIS_PER_DAY}),
                _item("无时间乙", now),
                _item("先", now, **{field: now + MILLIS_PER_DAY}),
            ]
        )
        await session.commit()
        items, total = await item_dao.list_page(session, ItemQuery((), sort, 1, PAGE_SIZE))
    assert total == 4
    assert [item.title for item in items] == ["先", "后", "无时间乙", "无时间甲"]
