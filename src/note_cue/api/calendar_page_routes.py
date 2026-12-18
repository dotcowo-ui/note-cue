"""看板日历页（周时间线 / 日程）。ICS 订阅在 ``calendar_routes``，与这里无关。"""

from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse

from note_cue.api.deps import get_context
from note_cue.api.render import HTTP_BAD_REQUEST, render_page
from note_cue.api.security import require_login
from note_cue.consts.web_consts import ISO_DATE_LENGTH, CalendarView, NavKey

router = APIRouter(dependencies=[Depends(require_login)])


@router.get("/calendar", response_class=HTMLResponse)
async def calendar_page(
    request: Request,
    view: Annotated[CalendarView, Query()] = CalendarView.WEEK,
    day: Annotated[str, Query(alias="date", max_length=ISO_DATE_LENGTH)] = "",
) -> HTMLResponse:
    """日历页：``date`` 所在那一周的事务（缺省为本周），以及待确认面板。"""
    try:
        anchor = date.fromisoformat(day) if day else None
    except ValueError:
        return await render_page(request, "error.html", {"message": "日期格式不正确"}, HTTP_BAD_REQUEST)
    context = get_context(request)
    ui = await context.app_settings.get_ui_preferences()
    calendar = await context.calendar_view.page(view, anchor, is_showing_ignored=ui.is_calendar_showing_ignored)
    values = {"calendar": calendar, "views": list(CalendarView), "nav": NavKey.CALENDAR}
    return await render_page(request, "calendar.html", values, ui=ui)
