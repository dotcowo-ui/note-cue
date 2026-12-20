"""FastAPI 应用：会话、CSRF、安全响应头、异常处理与路由注册。"""

import logging
import traceback

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.middleware.body_limit import RequestBodyLimitMiddleware
from starlette.middleware.gzip import GZipMiddleware
from starlette.middleware.sessions import SessionMiddleware
from starlette.types import Scope

from note_cue.api import (
    calendar_page_routes,
    calendar_routes,
    dashboard_routes,
    health_routes,
    item_routes,
    maintenance_routes,
    qq_device_routes,
)
from note_cue.api.deps import STATIC_DIR, build_templates
from note_cue.api.security import CsrfError, LoginRequiredError, csrf_token
from note_cue.app_context import AppContext, MissingConfigError
from note_cue.consts.web_consts import (
    CACHE_CONTROL_HEADER,
    CSP_HEADER,
    GZIP_MINIMUM_BYTES,
    HSTS_HEADER,
    HSTS_VALUE,
    HTML_CACHE_CONTROL,
    HTML_MEDIA_TYPE,
    MAX_REQUEST_BODY_BYTES,
    MIN_SECRET_LENGTH,
    PERMISSIONS_POLICY,
    PERMISSIONS_POLICY_HEADER,
    SECURITY_HEADERS,
    SESSION_COOKIE_NAME,
    SESSION_MAX_AGE_SECONDS,
    STATIC_CACHE_CONTROL,
)
from note_cue.service.settings_service import StoredCredentialState

logger = logging.getLogger(__name__)

HTTP_SEE_OTHER = 303
HTTP_FORBIDDEN = 403
HTTP_INTERNAL_SERVER_ERROR = 500
APP_TITLE = "note-cue"
CONTENT_TYPE_HEADER = "content-type"
UNMATCHED_ROUTE = "<unmatched>"
INTERNAL_ERROR_MESSAGE = "服务器出了点问题，请稍后再试"


class CachedStaticFiles(StaticFiles):
    """静态资源：加一个保守的 ``Cache-Control``，过期后照常用 ETag / Last-Modified 条件请求重验证。"""

    def file_response(self, *args, **kwargs) -> Response:
        """在 Starlette 的文件响应（含 304）上加缓存头。"""
        response = super().file_response(*args, **kwargs)
        response.headers[CACHE_CONTROL_HEADER] = STATIC_CACHE_CONTROL
        return response


def apply_security_headers(response: Response, *, is_https_only: bool) -> None:
    """给响应加上安全头。路由自己指定的 CSP 保留（邮件预览页用更严的一份），其余一律覆盖。

    HTML 响应不允许缓存；开启 ``WEB_HTTPS_ONLY`` 时下发 HSTS。

    Args:
        response: 待发送的响应。
        is_https_only: 是否只走 HTTPS。
    """
    route_csp = response.headers.get(CSP_HEADER)
    response.headers.update(SECURITY_HEADERS)
    response.headers[PERMISSIONS_POLICY_HEADER] = PERMISSIONS_POLICY
    if route_csp is not None:
        response.headers[CSP_HEADER] = route_csp
    if response.headers.get(CONTENT_TYPE_HEADER, "").startswith(HTML_MEDIA_TYPE):
        response.headers[CACHE_CONTROL_HEADER] = HTML_CACHE_CONTROL
    if is_https_only:
        response.headers[HSTS_HEADER] = HSTS_VALUE


def _route_template(scope: Scope) -> str:
    """日志里用路由模板而不是实际路径：``/calendar/{token}.ics`` 的实际路径里有订阅 token。"""
    route = scope.get("route")
    return getattr(route, "path", UNMATCHED_ROUTE)


NO_STORED_CREDENTIALS = StoredCredentialState(has_password_hash=False, is_calendar_token_stored=False)
"""未读库时的保守假设：看板口令与日历 token 都还在用 .env，启动校验按最严格的要求来。"""


def validate_web_secrets(context: AppContext, stored: StoredCredentialState = NO_STORED_CREDENTIALS) -> None:
    """启动校验：会话密钥必须配置且足够长；看板口令与日历 token 只在库里还没接管时才检查 .env。

    - 会话密钥同时是加密主密钥，只能来自 .env。
    - 库里没有口令哈希时 .env 必须有足够长的 ``DASHBOARD_PASSWORD``（首次登录用它引导）；两者都没有则拒绝启动——
      看板在公网可达，不能开放「首次访问设置口令」。库里已有哈希时 .env 的值被忽略，还配着就记一条警告。
    - 日历 token 为空表示不开放订阅；库里没接管时 .env 的值一旦配置就必须足够长，否则能被在线猜出来。

    日志只提变量名，不记任何口令、token 或其长度。

    Args:
        stored: 库里已接管的凭据（由调用方读库得到）；缺省按都没有处理。

    Raises:
        MissingConfigError: 未配置或过短。
    """
    settings = context.settings
    if len(settings.session_secret.get_secret_value()) < MIN_SECRET_LENGTH:
        raise MissingConfigError(f"SESSION_SECRET must be at least {MIN_SECRET_LENGTH} characters")
    env_password = settings.dashboard_password.get_secret_value()
    if stored.has_password_hash:
        if env_password:
            logger.warning(
                "DASHBOARD_PASSWORD in .env is ignored: the dashboard password is stored in the database; "
                "it can be removed from .env"
            )
    elif len(env_password) < MIN_SECRET_LENGTH:
        raise MissingConfigError(
            f"DASHBOARD_PASSWORD must be at least {MIN_SECRET_LENGTH} characters "
            "(it bootstraps the first login; afterwards change it under Settings > Security)"
        )
    calendar_token = settings.calendar_token.get_secret_value()
    if stored.is_calendar_token_stored:
        if calendar_token:
            logger.warning(
                "CALENDAR_TOKEN in .env is ignored: the calendar token is managed in the dashboard; "
                "it can be removed from .env"
            )
        return
    if calendar_token and len(calendar_token) < MIN_SECRET_LENGTH:
        raise MissingConfigError(f"CALENDAR_TOKEN must be empty or at least {MIN_SECRET_LENGTH} characters")


def create_app(context: AppContext, stored: StoredCredentialState = NO_STORED_CREDENTIALS) -> FastAPI:
    """创建看板应用。

    Args:
        stored: 库里已接管的凭据，见 ``validate_web_secrets``；正式启动时由 ``main`` 读库后传入。

    Raises:
        MissingConfigError: 看板密钥未配置。
    """
    validate_web_secrets(context, stored)
    app = FastAPI(title=APP_TITLE, docs_url=None, redoc_url=None, openapi_url=None)
    is_https_only = context.settings.web_https_only
    app.state.context = context
    templates = build_templates(context)
    templates.env.globals["csrf_token"] = csrf_token
    app.state.templates = templates

    app.add_middleware(
        SessionMiddleware,
        secret_key=context.settings.session_secret.get_secret_value(),
        session_cookie=SESSION_COOKIE_NAME,
        max_age=SESSION_MAX_AGE_SECONDS,
        same_site="lax",
        https_only=context.settings.web_https_only,
    )

    # 请求体上限用 Starlette 自带的中间件：按 Content-Length 和实际读到的字节数双重限制，超出返回 413。
    # 放在安全头中间件里层，413 响应也带安全头（FastAPI 的 max_body_size 参数挂在最外层，413 不带安全头）
    app.add_middleware(RequestBodyLimitMiddleware, max_body_size=MAX_REQUEST_BODY_BYTES)

    @app.middleware("http")
    async def security_headers(request: Request, call_next) -> Response:
        """给每个响应加安全头，见 ``apply_security_headers``。"""
        response = await call_next(request)
        apply_security_headers(response, is_https_only=is_https_only)
        return response

    # 压缩放在安全头外层：先定好响应头再压缩正文；HTML、ICS、CSS / JS 都受益
    app.add_middleware(GZipMiddleware, minimum_size=GZIP_MINIMUM_BYTES)

    @app.exception_handler(LoginRequiredError)
    async def on_login_required(_request: Request, _exc: LoginRequiredError) -> RedirectResponse:
        """未登录或会话失效：跳到登录页。"""
        return RedirectResponse("/login", status_code=HTTP_SEE_OTHER)

    @app.exception_handler(CsrfError)
    async def on_csrf_error(request: Request, _exc: CsrfError) -> HTMLResponse:
        """CSRF 校验失败：403 友好错误页。"""
        logger.warning("csrf check failed, path=%s", request.url.path)
        return templates.TemplateResponse(
            request, "error.html", {"message": "页面已过期，请刷新后重试"}, status_code=HTTP_FORBIDDEN
        )

    @app.exception_handler(Exception)
    async def on_unhandled_error(request: Request, exc: Exception) -> HTMLResponse:
        """未处理异常：500 友好错误页。

        这个处理器在所有中间件外层执行，安全头要自己加。日志只记异常类型、路由模板和调用栈，
        不记异常消息和实际路径——消息里可能带 SQL 参数，路径里可能带日历 token。
        """
        stack = "".join(traceback.format_tb(exc.__traceback__))
        logger.error(
            "unhandled %s on %s %s\n%s", type(exc).__name__, request.method, _route_template(request.scope), stack
        )
        response = templates.TemplateResponse(
            request, "error.html", {"message": INTERNAL_ERROR_MESSAGE}, status_code=HTTP_INTERNAL_SERVER_ERROR
        )
        apply_security_headers(response, is_https_only=is_https_only)
        return response

    app.mount("/static", CachedStaticFiles(directory=str(STATIC_DIR)), name="static")
    app.include_router(health_routes.router)
    app.include_router(calendar_routes.router)
    app.include_router(dashboard_routes.router)
    app.include_router(qq_device_routes.router)
    app.include_router(item_routes.router)
    app.include_router(calendar_page_routes.router)
    app.include_router(maintenance_routes.router)
    return app
