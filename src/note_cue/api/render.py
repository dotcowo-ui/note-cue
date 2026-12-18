"""Web 层公共件：页面渲染（带导航计数与外观偏好）、重定向、表单字段类型、HTTP 状态码。"""

from typing import Annotated, Any

from fastapi import Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from note_cue.api.deps import get_context
from note_cue.consts.web_consts import CSRF_FORM_FIELD, MAX_PASSWORD_LENGTH, SESSION_USER_KEY
from note_cue.service.dashboard_service import BoardSnapshot
from note_cue.service.settings_service import UiPreferences

HTTP_SEE_OTHER = 303
HTTP_BAD_REQUEST = 400
HTTP_UNAUTHORIZED = 401
HTTP_NOT_FOUND = 404
HTTP_UNPROCESSABLE_ENTITY = 422
HTTP_TOO_MANY_REQUESTS = 429
MAX_ITEM_ID = 2**31 - 1
CsrfField = Annotated[str, Form(alias=CSRF_FORM_FIELD, max_length=MAX_PASSWORD_LENGTH)]


async def render_page(
    request: Request,
    name: str,
    context: dict[str, Any] | None = None,
    status_code: int = 200,
    *,
    ui: UiPreferences | None = None,
    snapshot: BoardSnapshot | None = None,
) -> HTMLResponse:
    """渲染页面。已登录时附带外壳要用的数据：外观偏好 ``ui`` 与导航计数 ``nav_counts``。

    Args:
        name: 模板名。
        context: 页面自己的模板变量。
        status_code: HTTP 状态码。
        ui: 调用方已经读过的外观偏好，传入可省一次查询。
        snapshot: 调用方已经载入的看板快照，导航计数直接取它的，省掉计数查询。

    Raises:
        DAOError: 读取外观偏好或导航计数失败。
    """
    app_context = get_context(request)
    values: dict[str, Any] = {"onebot_connected": app_context.sync.is_connected}
    if request.session.get(SESSION_USER_KEY) is True:
        values["ui"] = ui or await app_context.app_settings.get_ui_preferences()
        # 有快照时直接用它带的计数；没有时只跑几条 COUNT，不为侧栏两个数字载入事务列表
        values["nav_counts"] = snapshot.nav_counts() if snapshot else await app_context.dashboard.nav_counts()
    values.update(context or {})
    return request.app.state.templates.TemplateResponse(request, name, values, status_code=status_code)


def redirect(url: str) -> RedirectResponse:
    """303 重定向到站内地址。``url`` 必须是代码里写定的相对路径，不能来自用户输入。"""
    return RedirectResponse(url, status_code=HTTP_SEE_OTHER)
