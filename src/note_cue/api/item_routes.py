"""事务页面：今天、收件箱、全部事务、已归档、详情与反馈、搜索。全部页面服务端渲染。

四个列表页共用一份数据（``ListPage``），按「设置 › 外观」里选的板式渲染成
``lists/focus.html``（聚焦）或 ``lists/triage.html``（分诊）。
"""

from datetime import date
from typing import Annotated, Any
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, Path, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import ValidationError

from note_cue.api.deps import get_context
from note_cue.api.forms import CorrectionForm
from note_cue.api.render import (
    HTTP_BAD_REQUEST,
    HTTP_NOT_FOUND,
    HTTP_UNPROCESSABLE_ENTITY,
    MAX_ITEM_ID,
    CsrfField,
    redirect,
    render_page,
)
from note_cue.api.security import require_login, verify_csrf
from note_cue.consts.item_consts import FeedbackVerdict, ItemStatus, Urgency
from note_cue.consts.web_consts import (
    DEFAULT_PAGE_SIZE,
    HOME_PATHS,
    ISO_DATE_LENGTH,
    MAX_PAGE_NUMBER,
    MAX_PAGE_SIZE,
    MAX_PASSWORD_LENGTH,
    MAX_SEARCH_LENGTH,
    RETURN_PATHS,
    CalendarView,
    ItemSortField,
    ListScope,
    NavKey,
    ReturnTo,
    UiLayout,
)
from note_cue.dao.item_dao import ItemQuery
from note_cue.service.dashboard_service import BoardSnapshot, ItemDetail, ListPage
from note_cue.service.errors import ItemNotFoundError

router = APIRouter(dependencies=[Depends(require_login)])

FOCUS_TEMPLATE = "lists/focus.html"
TRIAGE_TEMPLATE = "lists/triage.html"
SCOPE_NAV: dict[ListScope, NavKey] = {
    ListScope.TODAY: NavKey.TODAY,
    ListScope.INBOX: NavKey.INBOX,
    ListScope.ITEMS: NavKey.ITEMS,
    ListScope.ARCHIVE: NavKey.ARCHIVE,
}
SelectedItem = Annotated[int | None, Query(alias="item", ge=1, le=MAX_ITEM_ID)]
PageNumber = Annotated[int, Query(ge=1, le=MAX_PAGE_NUMBER)]
PageSize = Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)]
ItemId = Annotated[int, Path(ge=1, le=MAX_ITEM_ID)]
FeedbackText = Annotated[str, Form(max_length=MAX_PASSWORD_LENGTH)]


async def _selected_detail(request: Request, listing: ListPage, selected_id: int | None) -> ItemDetail | None:
    """分诊板式右栏要展开的事务：地址里点名的那条，否则是列表第一条；列表为空则没有。"""
    selected = listing.find(selected_id) or next(iter(listing.views), None)
    if selected is None:
        return None
    try:
        return await get_context(request).dashboard.item_detail(selected.item.id)
    except ItemNotFoundError:
        # 列表载入之后这条事务被删掉了：右栏留空，列表照常显示
        return None


async def _render_list(
    request: Request,
    listing: ListPage,
    snapshot: BoardSnapshot,
    selected_id: int | None,
    extra: dict[str, Any] | None = None,
) -> HTMLResponse:
    context = get_context(request)
    ui = await context.app_settings.get_ui_preferences()
    values: dict[str, Any] = {"listing": listing, "scope": listing.scope, "nav": SCOPE_NAV[listing.scope]}
    values.update(extra or {})
    if ui.layout == UiLayout.TRIAGE:
        values["detail"] = await _selected_detail(request, listing, selected_id)
        return await render_page(request, TRIAGE_TEMPLATE, values, ui=ui, snapshot=snapshot)
    values["rail"] = context.dashboard.rail(snapshot)
    values["stats"] = await context.dashboard.stats()
    return await render_page(request, FOCUS_TEMPLATE, values, ui=ui, snapshot=snapshot)


@router.get("/")
async def home(request: Request) -> RedirectResponse:
    """进入「设置 › 外观」里选的默认首页。"""
    preferences = await get_context(request).app_settings.get_ui_preferences()
    return redirect(HOME_PATHS[preferences.default_home])


@router.get("/today", response_class=HTMLResponse)
async def today_page(request: Request, selected: SelectedItem = None) -> HTMLResponse:
    """今天：全部活跃事务，按 已逾期 / 今天 / 明天 / 本周 / 之后 / 无日期 分组。"""
    dashboard = get_context(request).dashboard
    snapshot = await dashboard.snapshot()
    return await _render_list(request, dashboard.agenda(snapshot, ListScope.TODAY), snapshot, selected)


@router.get("/inbox", response_class=HTMLResponse)
async def inbox_page(
    request: Request,
    urgency: Annotated[Urgency | None, Query()] = None,
    selected: SelectedItem = None,
) -> HTMLResponse:
    """收件箱：待确认的事务，同样按时间分组；可按紧急度筛选。"""
    dashboard = get_context(request).dashboard
    snapshot = await dashboard.snapshot()
    listing = dashboard.agenda(snapshot, ListScope.INBOX, urgency)
    return await _render_list(request, listing, snapshot, selected, {"urgency": urgency, "urgencies": list(Urgency)})


@router.get("/items", response_class=HTMLResponse)
async def item_list(
    request: Request,
    status: Annotated[ItemStatus | None, Query()] = None,
    sort: Annotated[ItemSortField, Query()] = ItemSortField.CREATED,
    page: PageNumber = 1,
    page_size: PageSize = DEFAULT_PAGE_SIZE,
    selected: SelectedItem = None,
) -> HTMLResponse:
    """全部事务：按状态筛选、白名单字段排序、分页。"""
    dashboard = get_context(request).dashboard
    statuses = (status,) if status is not None else ()
    listing = await dashboard.paged(ListScope.ITEMS, ItemQuery(statuses, sort, page, page_size))
    extra = {"status": status, "sort": sort, "statuses": list(ItemStatus), "sorts": list(ItemSortField)}
    return await _render_list(request, listing, await dashboard.snapshot(), selected, extra)


@router.get("/archive", response_class=HTMLResponse)
async def archive_page(
    request: Request,
    page: PageNumber = 1,
    page_size: PageSize = DEFAULT_PAGE_SIZE,
    selected: SelectedItem = None,
) -> HTMLResponse:
    """已归档：已忽略与已过期的事务，分页。"""
    dashboard = get_context(request).dashboard
    listing = await dashboard.paged(ListScope.ARCHIVE, ItemQuery((), ItemSortField.CREATED, page, page_size))
    return await _render_list(request, listing, await dashboard.snapshot(), selected)


@router.get("/search", response_class=HTMLResponse)
async def search_page(
    request: Request,
    keyword: Annotated[str, Query(alias="q", max_length=MAX_SEARCH_LENGTH)] = "",
    page: PageNumber = 1,
    page_size: PageSize = DEFAULT_PAGE_SIZE,
) -> HTMLResponse:
    """按标题或摘要搜索事务。"""
    listing = await get_context(request).dashboard.search(keyword, page, page_size)
    return await render_page(request, "search.html", {"listing": listing, "keyword": keyword.strip()})


@router.get("/items/{item_id}", response_class=HTMLResponse)
async def item_detail(request: Request, item_id: ItemId) -> HTMLResponse:
    """事务详情：字段、来源消息溯源、反馈表单、推送记录。"""
    try:
        detail = await get_context(request).dashboard.item_detail(item_id)
    except ItemNotFoundError:
        return await render_page(request, "error.html", {"message": "事务不存在"}, HTTP_NOT_FOUND)
    return await render_page(request, "item_detail.html", {"detail": detail, "nav": NavKey.ITEMS})


@router.post("/items/{item_id}/feedback")
async def submit_feedback(
    request: Request,
    item_id: ItemId,
    csrf: CsrfField,
    verdict: Annotated[FeedbackVerdict, Form()],
    return_to: Annotated[ReturnTo, Form()] = ReturnTo.DETAIL,
    title: FeedbackText = "",
    start_time: FeedbackText = "",
    deadline: FeedbackText = "",
    location: FeedbackText = "",
    action_required: FeedbackText = "",
    return_view: Annotated[CalendarView | None, Form()] = None,
    return_date: Annotated[str, Form(max_length=ISO_DATE_LENGTH)] = "",
) -> Response:
    """提交反馈：相关 / 无关 / 纠正字段。完成后回到 ``return_to`` 指定的页面（白名单）。

    ``return_to`` 为日历时，可带 ``return_view``（日历视图）与 ``return_date``（ISO 日期，同 ``/calendar`` 的
    ``date`` 参数）回到原来那一周；其它去向忽略这两个字段。日期不合法返回 422。
    """
    verify_csrf(request, csrf)
    calendar_query: dict[str, str] = {}
    if return_to == ReturnTo.CALENDAR:
        if return_view is not None:
            calendar_query["view"] = return_view.value
        if return_date:
            try:
                # 用解析后的日期重新格式化，跳转地址里不出现用户原样输入的字符串
                calendar_query["date"] = date.fromisoformat(return_date).isoformat()
            except ValueError:
                return await render_page(
                    request, "error.html", {"message": "日期格式不正确"}, HTTP_UNPROCESSABLE_ENTITY
                )
    context = get_context(request)
    correction = None
    if verdict == FeedbackVerdict.CORRECTED:
        try:
            form = CorrectionForm(
                title=title,
                start_time=start_time,
                deadline=deadline,
                location=location,
                action_required=action_required,
            )
        except ValidationError:
            return await render_page(request, "error.html", {"message": "纠正内容不合法"}, HTTP_BAD_REQUEST)
        correction = form.to_correction(context.settings.tz)
    try:
        await context.feedback.submit(item_id, verdict, correction)
    except ItemNotFoundError:
        return await render_page(request, "error.html", {"message": "事务不存在"}, HTTP_NOT_FOUND)
    target = RETURN_PATHS.get(return_to, f"/items/{item_id}")
    return redirect(f"{target}?{urlencode(calendar_query)}" if calendar_query else target)
