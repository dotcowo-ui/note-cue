"""看板「维护」页：全量重新整理与整理现有事务。

两个操作都先进一个确认页（服务端渲染，不依赖 ``confirm()``），确认页上说明影响范围，提交按钮在确认页里；
入口页只放指向确认页的链接，误点不会改任何数据。
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from note_cue.api.deps import get_context
from note_cue.api.render import CsrfField, redirect, render_page
from note_cue.api.security import require_login, verify_csrf
from note_cue.consts.maintenance_consts import (
    MAINTENANCE_REFRESH_SECONDS,
    MAX_JOB_ID,
    TIDY_UNTIMED_WINDOW_MILLIS,
    MaintenanceKind,
    MaintenanceNotice,
    MaintenanceStatus,
)
from note_cue.consts.time_consts import MILLIS_PER_HOUR
from note_cue.consts.web_consts import NavKey, SettingsTab

router = APIRouter()
protected = APIRouter(dependencies=[Depends(require_login)])

MAINTENANCE_PATH = "/maintenance"


def _redirect(notice: MaintenanceNotice) -> RedirectResponse:
    return redirect(f"{MAINTENANCE_PATH}?notice={notice.value}")


@protected.get(MAINTENANCE_PATH, response_class=HTMLResponse)
async def maintenance_page(
    request: Request,
    notice: Annotated[MaintenanceNotice | None, Query()] = None,
    result: Annotated[int | None, Query(ge=1, le=MAX_JOB_ID)] = None,
) -> HTMLResponse:
    """维护页：重新整理的进度（进行中时有 JS 会定时刷新，无 JS 手动刷新可见）、两个操作的入口、最近的任务。"""
    service = get_context(request).maintenance
    overview = await service.overview()
    tidy_result = await service.get_job(result) if result is not None else None
    if tidy_result is not None and tidy_result.kind != MaintenanceKind.TIDY:
        tidy_result = None
    return await render_page(
        request,
        "maintenance.html",
        {
            "overview": overview,
            "notice": notice,
            "tidy_result": tidy_result,
            "refresh_seconds": MAINTENANCE_REFRESH_SECONDS if overview.is_reorganize_running else 0,
            "statuses": MaintenanceStatus,
            "tabs": list(SettingsTab),
            "nav": NavKey.SETTINGS,
        },
    )


@protected.get(f"{MAINTENANCE_PATH}/reorganize", response_class=HTMLResponse)
async def reorganize_confirm(request: Request) -> HTMLResponse:
    """重新整理确认页：将清除的事务数、将重判的消息数、预计模型调用次数与今日剩余预算；有暂停中的任务时改为「继续」。"""
    service = get_context(request).maintenance
    overview = await service.overview()
    job = overview.reorganize_job
    is_resumable = job is not None and job.status != MaintenanceStatus.DONE and not overview.is_reorganize_running
    preview = None if is_resumable or overview.is_reorganize_running else await service.preview_reorganize()
    return await render_page(
        request,
        "maintenance_confirm.html",
        {
            "kind": MaintenanceKind.REORGANIZE,
            "overview": overview,
            "preview": preview,
            "is_resumable": is_resumable,
            "tabs": list(SettingsTab),
            "nav": NavKey.SETTINGS,
        },
    )


@protected.post(f"{MAINTENANCE_PATH}/reorganize")
async def start_reorganize(request: Request, csrf: CsrfField) -> RedirectResponse:
    """开始重新整理（后台执行，不阻塞请求）。"""
    verify_csrf(request, csrf)
    return _redirect(await get_context(request).maintenance.start_reorganize())


@protected.post(f"{MAINTENANCE_PATH}/reorganize/resume")
async def resume_reorganize(request: Request, csrf: CsrfField) -> RedirectResponse:
    """继续暂停中的重新整理。"""
    verify_csrf(request, csrf)
    return _redirect(await get_context(request).maintenance.resume_reorganize())


@protected.get(f"{MAINTENANCE_PATH}/tidy", response_class=HTMLResponse)
async def tidy_confirm(request: Request) -> HTMLResponse:
    """整理现有事务确认页：试跑后回滚，给出将合并与将归档的数量。"""
    service = get_context(request).maintenance
    overview = await service.overview()
    preview = None if overview.is_reorganize_running else await service.preview_tidy()
    return await render_page(
        request,
        "maintenance_confirm.html",
        {
            "kind": MaintenanceKind.TIDY,
            "overview": overview,
            "tidy_preview": preview,
            "untimed_window_hours": TIDY_UNTIMED_WINDOW_MILLIS // MILLIS_PER_HOUR,
            "tabs": list(SettingsTab),
            "nav": NavKey.SETTINGS,
        },
    )


@protected.post(f"{MAINTENANCE_PATH}/tidy")
async def run_tidy(request: Request, csrf: CsrfField) -> RedirectResponse:
    """整理现有事务（不调模型，很快，直接在请求里完成），完成后跳回维护页显示结果。"""
    verify_csrf(request, csrf)
    notice, job_id = await get_context(request).maintenance.tidy()
    if job_id is None:
        return _redirect(notice)
    return redirect(f"{MAINTENANCE_PATH}?result={job_id:d}")


router.include_router(protected)
