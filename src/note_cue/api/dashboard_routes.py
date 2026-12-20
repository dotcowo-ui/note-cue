"""看板页面：登录、群分级管理、运行设置、QQ 接入。事务相关页面在 ``item_routes``。全部页面服务端渲染。"""

from typing import Annotated

from fastapi import APIRouter, Depends, Form, Path, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from pydantic import ValidationError

from note_cue.api.client_ip import client_key
from note_cue.api.deps import get_context
from note_cue.api.forms import (
    BarkSettingsForm,
    LlmSettingsForm,
    MailSettingsForm,
    SecretTokenForm,
    SmtpSettingsForm,
)
from note_cue.api.qq_device_routes import load_qq_page
from note_cue.api.render import (
    HTTP_BAD_REQUEST,
    HTTP_NOT_FOUND,
    HTTP_TOO_MANY_REQUESTS,
    HTTP_UNAUTHORIZED,
    CsrfField,
    redirect,
    render_page,
)
from note_cue.api.security import (
    CooldownLimiter,
    LoginRateLimiter,
    require_login,
    start_session,
    verify_csrf,
)
from note_cue.consts.calendar_consts import CALENDAR_FEED_PATH
from note_cue.consts.group_consts import GroupTier
from note_cue.consts.llbot_consts import MAX_AUTH_TOKEN_LENGTH, MAX_QUICK_LOGIN_ACCOUNTS, QQ_STATUS_POLL_SECONDS
from note_cue.consts.notify_consts import NotifyChannel, SmtpSecurity
from note_cue.consts.qq_device_consts import (
    DEVICE_CONFIRM_VALUE,
    MAX_CAPTCHA_FIELD_LENGTH,
    MAX_NEW_DEVICE_SIG_LENGTH,
    MAX_QQ_PASSWORD_LENGTH,
    PASSWORD_LOGIN_WINDOW_SECONDS,
    PasswordLoginNotice,
    QqDeviceNotice,
)
from note_cue.consts.qq_wizard_consts import QqWizardStep
from note_cue.consts.setting_consts import (
    MAX_EMAIL_LENGTH,
    MAX_HOSTNAME_LENGTH,
    MAX_MAIL_TEMPLATE_LENGTH,
    MAX_MODEL_NAME_LENGTH,
    MAX_SECRET_LENGTH,
    MAX_URL_LENGTH,
)
from note_cue.consts.web_consts import (
    CHECKBOX_ON,
    CSP_HEADER,
    MAIL_PREVIEW_CSP,
    MAX_PASSWORD_LENGTH,
    MIN_DASHBOARD_PASSWORD_LENGTH,
    TEST_ACTION_COOLDOWN_SECONDS,
    HomePage,
    NavKey,
    QqNotice,
    SettingsNotice,
    SettingsTab,
    UiLayout,
)
from note_cue.labels import TOKEN_VALIDATION_LABELS, WEBUI_PASSWORD_SOURCE_LABELS
from note_cue.manager.llbot_client import LlbotError
from note_cue.model.schemas import MAX_GROUP_ID, MIN_GROUP_ID
from note_cue.service.classify_service import LlmCheckResult
from note_cue.service.dashboard_auth_service import WeakPasswordError, WrongPasswordError
from note_cue.service.errors import InvalidInputError
from note_cue.service.mail_template_service import (
    MailTemplateError,
    default_template,
    normalize_template_async,
    render_mail_async,
)
from note_cue.service.qq_login_service import ReplaceConfirmationRequiredError, build_wizard
from note_cue.service.settings_service import SecretReentryRequiredError, UiPreferences

router = APIRouter()
protected = APIRouter(dependencies=[Depends(require_login)])
login_limiter = LoginRateLimiter()
test_mail_limiter = CooldownLimiter(TEST_ACTION_COOLDOWN_SECONDS)
test_bark_limiter = CooldownLimiter(TEST_ACTION_COOLDOWN_SECONDS)
test_llm_limiter = CooldownLimiter(TEST_ACTION_COOLDOWN_SECONDS)
CHECKBOX_LENGTH = len(CHECKBOX_ON)
NUMBER_FIELD_LENGTH = 16
LLM_CHECK_NOTICES = {
    LlmCheckResult.OK: SettingsNotice.LLM_TEST_OK,
    LlmCheckResult.NOT_CONFIGURED: SettingsNotice.LLM_TEST_SKIPPED,
    LlmCheckResult.FAILED: SettingsNotice.LLM_TEST_FAILED,
}

HTTP_OK = 200
HTTPS_SCHEME = "https"
REENTER_MESSAGE = "地址变了，请重新填写密钥"
"""服务地址换了而密钥栏留空时的提示：旧密钥不会跟着发往新地址。"""


@router.get("/login", response_class=HTMLResponse)
async def login_page(request: Request) -> HTMLResponse:
    """登录页。"""
    return await render_page(request, "login.html")


@router.post("/login", response_class=HTMLResponse)
async def login(
    request: Request,
    csrf: CsrfField,
    password: Annotated[str, Form(max_length=MAX_PASSWORD_LENGTH)],
) -> Response:
    """校验口令；同一来源连续失败过多会被暂时锁定。

    库里还没有口令哈希时用 .env 的口令校验，首次登录成功即写入哈希，之后只认库里的。
    """
    verify_csrf(request, csrf)
    client = client_key(request)
    if login_limiter.is_locked(client):
        return await render_page(request, "login.html", {"error": "失败次数过多，请稍后再试"}, HTTP_TOO_MANY_REQUESTS)
    if not await get_context(request).dashboard_auth.verify_login(password):
        login_limiter.record_failure(client)
        return await render_page(request, "login.html", {"error": "口令错误"}, HTTP_UNAUTHORIZED)
    login_limiter.reset(client)
    start_session(request, await get_context(request).app_settings.get_session_version())
    return redirect("/")


@protected.post("/logout")
async def logout(request: Request, csrf: CsrfField) -> RedirectResponse:
    """退出登录：会话版本号加一，登出前复制走的 Cookie 也一并失效（所有设备都需要重新登录）。"""
    verify_csrf(request, csrf)
    await get_context(request).app_settings.bump_session_version()
    request.session.clear()
    return redirect("/login")


@protected.get("/groups", response_class=HTMLResponse)
async def group_list(request: Request) -> HTMLResponse:
    """群分级管理页：各群分级与近几天消息量，另带今日模型用量与每日预算。"""
    context = get_context(request)
    page_settings = await context.app_settings.get_groups_page_settings()
    values = {
        "groups": await context.dashboard.list_groups(),
        "tiers": list(GroupTier),
        "stats": await context.dashboard.stats(),
        "daily_budget_usd": page_settings.daily_budget_usd,
        "nav": NavKey.GROUPS,
    }
    return await render_page(request, "groups.html", values, ui=page_settings.ui)


@protected.post("/groups/{group_id}/tier")
async def update_group_tier(
    request: Request,
    group_id: Annotated[int, Path(ge=MIN_GROUP_ID, le=MAX_GROUP_ID)],
    csrf: CsrfField,
    tier: Annotated[GroupTier, Form()],
) -> Response:
    """修改群分级。"""
    verify_csrf(request, csrf)
    try:
        await get_context(request).dashboard.update_group_tier(group_id, tier)
    except InvalidInputError:
        return await render_page(request, "error.html", {"message": "群不存在"}, HTTP_NOT_FOUND)
    return redirect("/groups")


def _settings_redirect(notice: SettingsNotice, tab: SettingsTab) -> RedirectResponse:
    return redirect(f"/settings?tab={tab.value}&notice={notice.value}")


@protected.get("/settings", response_class=HTMLResponse)
async def settings_page(
    request: Request,
    tab: Annotated[SettingsTab, Query()] = SettingsTab.APPEARANCE,
    notice: Annotated[SettingsNotice | None, Query()] = None,
) -> HTMLResponse:
    """设置页：外观、模型、邮件、Bark、安全五个标签。密钥只显示来源，不回显内容（日历订阅链接例外）。"""
    return await _render_settings(request, tab, notice)


async def _render_settings(
    request: Request,
    tab: SettingsTab,
    notice: SettingsNotice | None,
    template_draft: str | None = None,
    template_error: str = "",
    *,
    secret_error: str = "",
    status_code: int = HTTP_OK,
) -> HTMLResponse:
    """渲染设置页。设置项（含外观偏好、邮件模板）一次查询读出。

    Args:
        template_draft: 保存失败时留在编辑框里的模板草稿。
        template_error: 模板错误说明。
        secret_error: 需要重新填写密钥时的提示。
        status_code: HTTP 状态码。
    """
    context = get_context(request)
    overview = await context.app_settings.overview()
    saved_template = overview.mail_template
    security = await _security_values(request) if tab == SettingsTab.SECURITY else {}
    return await render_page(
        request,
        "settings.html",
        {
            "mail_template": template_draft if template_draft is not None else saved_template or default_template(),
            "is_custom_template": bool(saved_template.strip()),
            "template_error": template_error,
            "secret_error": secret_error,
            "overview": overview,
            "mail_logs": await context.app_settings.list_recent_mail_logs(),
            "smtp_securities": list(SmtpSecurity),
            "notice": notice,
            "tab": tab,
            "tabs": list(SettingsTab),
            "layouts": list(UiLayout),
            "homes": list(HomePage),
            "limits": {
                "email": MAX_EMAIL_LENGTH,
                "url": MAX_URL_LENGTH,
                "hostname": MAX_HOSTNAME_LENGTH,
                "model": MAX_MODEL_NAME_LENGTH,
                "secret": MAX_SECRET_LENGTH,
                "template": MAX_MAIL_TEMPLATE_LENGTH,
            },
            "nav": NavKey.SETTINGS,
            "min_password_length": MIN_DASHBOARD_PASSWORD_LENGTH,
            **security,
        },
        status_code,
        ui=overview.ui,
    )


async def _security_values(request: Request) -> dict[str, object]:
    """「安全」标签的数据：口令是否已入库、日历订阅状态与链接。只有这个标签才解密日历 token。"""
    context = get_context(request)
    stored = await context.app_settings.stored_credential_state()
    feed = await context.app_settings.get_calendar_feed()
    return {
        "is_password_stored": stored.has_password_hash,
        "calendar_source": feed.source,
        "calendar_url": _calendar_url(request, feed.token) if feed.token else "",
    }


def _calendar_url(request: Request, token: str) -> str:
    """完整的订阅地址。开启 ``WEB_HTTPS_ONLY`` 时一律写 https：反向代理到容器这一跳通常是 http。"""
    base = request.base_url
    if get_context(request).settings.web_https_only:
        base = base.replace(scheme=HTTPS_SCHEME)
    return f"{str(base).rstrip('/')}{CALENDAR_FEED_PATH.format(token=token)}"


async def _reenter_secret_page(request: Request, tab: SettingsTab) -> HTMLResponse:
    return await _render_settings(request, tab, None, secret_error=REENTER_MESSAGE, status_code=HTTP_BAD_REQUEST)


CheckboxField = Annotated[str, Form(max_length=CHECKBOX_LENGTH)]
SecretField = Annotated[str, Form(max_length=MAX_SECRET_LENGTH)]


@protected.post("/settings/appearance")
async def update_appearance(
    request: Request,
    csrf: CsrfField,
    layout: Annotated[UiLayout, Form()],
    default_home: Annotated[HomePage, Form()],
    calendar_show_ignored: CheckboxField = "",
) -> RedirectResponse:
    """保存外观偏好：板式、默认首页、日历是否显示已忽略的事务。主题与强调色存在浏览器本地，不经过这里。"""
    verify_csrf(request, csrf)
    preferences = UiPreferences(layout, default_home, calendar_show_ignored == CHECKBOX_ON)
    await get_context(request).app_settings.update_ui_preferences(preferences)
    return _settings_redirect(SettingsNotice.SAVED, SettingsTab.APPEARANCE)


@protected.post("/settings/llm")
async def update_llm_settings(
    request: Request,
    csrf: CsrfField,
    base_url: Annotated[str, Form(max_length=MAX_URL_LENGTH)],
    model: Annotated[str, Form(max_length=MAX_MODEL_NAME_LENGTH)],
    daily_budget_usd: Annotated[str, Form(max_length=NUMBER_FIELD_LENGTH)],
    api_key: SecretField = "",
    clear_api_key: CheckboxField = "",
) -> Response:
    """保存模型设置。API Key 留空保持不变，勾选清除则删除看板上保存的 Key。"""
    verify_csrf(request, csrf)
    try:
        form = LlmSettingsForm(
            base_url=base_url,
            model=model,
            daily_budget_usd=daily_budget_usd,
            api_key=api_key,
            should_clear_api_key=clear_api_key == CHECKBOX_ON,
        )
    except ValidationError:
        return _settings_redirect(SettingsNotice.INVALID, SettingsTab.LLM)
    try:
        await get_context(request).app_settings.update_llm_settings(form.to_update())
    except SecretReentryRequiredError:
        return await _reenter_secret_page(request, SettingsTab.LLM)
    return _settings_redirect(SettingsNotice.SAVED, SettingsTab.LLM)


@protected.post("/settings/llm/test")
async def test_llm(request: Request, csrf: CsrfField) -> RedirectResponse:
    """用当前设置发一个极短的模型请求；有冷却时间。"""
    verify_csrf(request, csrf)
    if not test_llm_limiter.try_acquire():
        return _settings_redirect(SettingsNotice.COOLDOWN, SettingsTab.LLM)
    result = await get_context(request).classify.check_connection()
    return _settings_redirect(LLM_CHECK_NOTICES[result], SettingsTab.LLM)


@protected.post("/settings/mail")
async def update_mail_settings(
    request: Request,
    csrf: CsrfField,
    mail_to: Annotated[str, Form(max_length=MAX_EMAIL_LENGTH)] = "",
    enabled: CheckboxField = "",
) -> RedirectResponse:
    """保存邮件收件地址与开关。"""
    verify_csrf(request, csrf)
    try:
        form = MailSettingsForm(mail_to=mail_to, is_enabled=enabled == CHECKBOX_ON)
    except ValidationError:
        return _settings_redirect(SettingsNotice.INVALID, SettingsTab.MAIL)
    await get_context(request).app_settings.update_mail_settings(form.mail_to, form.is_enabled)
    return _settings_redirect(SettingsNotice.SAVED, SettingsTab.MAIL)


@protected.post("/settings/smtp")
async def update_smtp_settings(
    request: Request,
    csrf: CsrfField,
    smtp_host: Annotated[str, Form(max_length=MAX_HOSTNAME_LENGTH)] = "",
    smtp_port: Annotated[str, Form(max_length=NUMBER_FIELD_LENGTH)] = "",
    smtp_security: Annotated[str, Form(max_length=MAX_HOSTNAME_LENGTH)] = "",
    smtp_user: Annotated[str, Form(max_length=MAX_EMAIL_LENGTH)] = "",
    smtp_password: SecretField = "",
    clear_smtp_password: CheckboxField = "",
) -> Response:
    """保存 SMTP 设置。授权码留空保持不变。"""
    verify_csrf(request, csrf)
    try:
        form = SmtpSettingsForm(
            host=smtp_host,
            port=smtp_port,
            security=smtp_security,
            user=smtp_user,
            password=smtp_password,
            should_clear_password=clear_smtp_password == CHECKBOX_ON,
        )
    except ValidationError:
        return _settings_redirect(SettingsNotice.INVALID, SettingsTab.MAIL)
    try:
        await get_context(request).app_settings.update_smtp_settings(form.to_update())
    except SecretReentryRequiredError:
        return await _reenter_secret_page(request, SettingsTab.MAIL)
    return _settings_redirect(SettingsNotice.SAVED, SettingsTab.MAIL)


@protected.post("/settings/mail/test")
async def send_test_mail(request: Request, csrf: CsrfField) -> RedirectResponse:
    """给当前收件地址发一封测试邮件；有冷却时间，不能连续触发。"""
    verify_csrf(request, csrf)
    if not test_mail_limiter.try_acquire():
        return _settings_redirect(SettingsNotice.COOLDOWN, SettingsTab.MAIL)
    context = get_context(request)
    is_ready = await context.app_settings.get_smtp_config() is not None
    if not is_ready or await context.app_settings.current_recipient() is None:
        return _settings_redirect(SettingsNotice.MAIL_TEST_SKIPPED, SettingsTab.MAIL)
    is_sent = await context.notify.send_test(NotifyChannel.EMAIL)
    return _settings_redirect(
        SettingsNotice.MAIL_TEST_SENT if is_sent else SettingsNotice.MAIL_TEST_FAILED, SettingsTab.MAIL
    )


TemplateField = Annotated[str, Form(max_length=MAX_MAIL_TEMPLATE_LENGTH)]


@protected.post("/settings/mail/template", response_model=None)
async def update_mail_template(
    request: Request, csrf: CsrfField, template: TemplateField = ""
) -> RedirectResponse | HTMLResponse:
    """保存 HTML 邮件模板。先用示例数据在沙箱里渲染一遍，出错则不保存并把错误和草稿留在页面上。"""
    verify_csrf(request, csrf)
    context = get_context(request)
    try:
        normalized = await normalize_template_async(template, context.settings.tz)
    except MailTemplateError as exc:
        return await _render_settings(request, SettingsTab.MAIL, SettingsNotice.TEMPLATE_INVALID, template, str(exc))
    await context.app_settings.update_mail_template(normalized)
    return _settings_redirect(SettingsNotice.SAVED, SettingsTab.MAIL)


@protected.post("/settings/mail/template/reset")
async def reset_mail_template(request: Request, csrf: CsrfField) -> RedirectResponse:
    """恢复默认 HTML 邮件模板。"""
    verify_csrf(request, csrf)
    await get_context(request).app_settings.update_mail_template("")
    return _settings_redirect(SettingsNotice.TEMPLATE_RESET, SettingsTab.MAIL)


@protected.post("/settings/mail/template/preview")
async def preview_mail_template(request: Request, csrf: CsrfField, template: TemplateField = "") -> HTMLResponse:
    """用最新一条事务（没有则用示例）渲染编辑框里的模板，在新标签页里预览，不保存。

    预览页是用户自己写的 HTML，单独下发更严的 CSP：禁止脚本、表单、外部资源，只放行内联样式。
    """
    verify_csrf(request, csrf)
    context = get_context(request)
    try:
        html = await render_mail_async(template or default_template(), await context.notify.preview_context())
    except MailTemplateError as exc:
        return await render_page(request, "error.html", {"message": f"模板无法渲染：{exc}"}, HTTP_BAD_REQUEST)
    return HTMLResponse(html, headers={CSP_HEADER: MAIL_PREVIEW_CSP})


@protected.post("/settings/bark")
async def update_bark_settings(
    request: Request,
    csrf: CsrfField,
    bark_server: Annotated[str, Form(max_length=MAX_URL_LENGTH)],
    bark_key: SecretField = "",
    clear_bark_key: CheckboxField = "",
) -> Response:
    """保存 Bark 设置。设备 key 留空保持不变。"""
    verify_csrf(request, csrf)
    try:
        form = BarkSettingsForm(
            server=bark_server, device_key=bark_key, should_clear_device_key=clear_bark_key == CHECKBOX_ON
        )
    except ValidationError:
        return _settings_redirect(SettingsNotice.INVALID, SettingsTab.BARK)
    try:
        await get_context(request).app_settings.update_bark_settings(form.to_update())
    except SecretReentryRequiredError:
        return await _reenter_secret_page(request, SettingsTab.BARK)
    return _settings_redirect(SettingsNotice.SAVED, SettingsTab.BARK)


@protected.post("/settings/bark/test")
async def send_test_bark(request: Request, csrf: CsrfField) -> RedirectResponse:
    """发一条 Bark 测试推送；有冷却时间。"""
    verify_csrf(request, csrf)
    if not test_bark_limiter.try_acquire():
        return _settings_redirect(SettingsNotice.COOLDOWN, SettingsTab.BARK)
    context = get_context(request)
    if await context.app_settings.get_bark_config() is None:
        return _settings_redirect(SettingsNotice.BARK_TEST_SKIPPED, SettingsTab.BARK)
    is_sent = await context.notify.send_test(NotifyChannel.BARK)
    return _settings_redirect(
        SettingsNotice.BARK_TEST_SENT if is_sent else SettingsNotice.BARK_TEST_FAILED, SettingsTab.BARK
    )


PasswordField = Annotated[str, Form(max_length=MAX_PASSWORD_LENGTH)]


@protected.post("/settings/security/password")
async def change_dashboard_password(
    request: Request,
    csrf: CsrfField,
    current_password: PasswordField = "",
    new_password: PasswordField = "",
    confirm_password: PasswordField = "",
) -> RedirectResponse:
    """修改看板口令。

    当前口令输错计入登录失败频控（与登录页同一个计数，按来源地址统计），防止有人借着一个没退出的会话无限次试口令。
    成功后所有浏览器的会话失效，当前浏览器用新版本号重新签发会话、保持登录。
    """
    verify_csrf(request, csrf)
    client = client_key(request)
    if login_limiter.is_locked(client):
        return _settings_redirect(SettingsNotice.PASSWORD_LOCKED, SettingsTab.SECURITY)
    if new_password != confirm_password:
        return _settings_redirect(SettingsNotice.PASSWORD_MISMATCH, SettingsTab.SECURITY)
    try:
        version = await get_context(request).dashboard_auth.change_password(current_password, new_password)
    except WeakPasswordError:
        return _settings_redirect(SettingsNotice.PASSWORD_TOO_SHORT, SettingsTab.SECURITY)
    except WrongPasswordError:
        login_limiter.record_failure(client)
        return _settings_redirect(SettingsNotice.PASSWORD_WRONG, SettingsTab.SECURITY)
    login_limiter.reset(client)
    start_session(request, version)
    return _settings_redirect(SettingsNotice.PASSWORD_CHANGED, SettingsTab.SECURITY)


@protected.post("/settings/security/calendar/regenerate")
async def regenerate_calendar_token(request: Request, csrf: CsrfField) -> RedirectResponse:
    """重新生成日历订阅 token，旧链接立即失效。"""
    verify_csrf(request, csrf)
    await get_context(request).app_settings.regenerate_calendar_token()
    return _settings_redirect(SettingsNotice.CALENDAR_REGENERATED, SettingsTab.SECURITY)


@protected.post("/settings/security/calendar/disable")
async def disable_calendar_token(request: Request, csrf: CsrfField) -> RedirectResponse:
    """关闭日历订阅；之后也不再回落 .env 的 token，重新生成即可再次开启。"""
    verify_csrf(request, csrf)
    await get_context(request).app_settings.disable_calendar_token()
    return _settings_redirect(SettingsNotice.CALENDAR_DISABLED, SettingsTab.SECURITY)


def _qq_redirect(notice: QqNotice) -> RedirectResponse:
    return redirect(f"/qq?notice={notice.value}")


@protected.get("/qq", response_class=HTMLResponse)
async def qq_page(
    request: Request,
    notice: Annotated[QqNotice | None, Query()] = None,
    device_notice: Annotated[QqDeviceNotice | None, Query()] = None,
    password_notice: Annotated[PasswordLoginNotice | None, Query()] = None,
    retry_after: Annotated[int, Query(ge=0, le=PASSWORD_LOGIN_WINDOW_SECONDS)] = 0,
    step: Annotated[str, Query()] = "",
) -> HTMLResponse:
    """QQ 接入页：按「连接 LLBot → Auth Token → 选择登录设备 → 登录 → 完成」引导，只展开当前这一步。

    ``step`` 用来回看已完成的某一步，只认枚举白名单里的取值；其他值（含超长的）一律忽略，不报错。
    带 ``device_notice`` 跳回时展开「选择登录设备」，好让用户看到切换结果。
    """
    context = get_context(request)
    page = await load_qq_page(context)
    requested = QqWizardStep(step) if step in QqWizardStep else None
    if requested is None and device_notice is not None:
        # 切换设备类型的结果显示在「选择登录设备」这一步里，跳回来时展开它
        requested = QqWizardStep.DEVICE
    wizard = build_wizard(page.login, page.device, requested)
    groups = await context.dashboard.list_groups() if wizard.current == QqWizardStep.DONE else []
    return await render_page(
        request,
        "qq.html",
        {
            "view": page.login,
            "wizard": wizard,
            "group_count": len(groups),
            "full_group_count": sum(1 for row in groups if row.group.tier == GroupTier.FULL),
            "password_source_label": WEBUI_PASSWORD_SOURCE_LABELS[page.login.password.source],
            "token_validation_label": TOKEN_VALIDATION_LABELS.get(page.login.token_validation, ""),
            "device": page.device,
            "password_login": page.password,
            "device_notice": device_notice,
            "password_notice": password_notice,
            "retry_after": retry_after,
            "device_confirm_value": DEVICE_CONFIRM_VALUE,
            "max_qq_password_length": MAX_QQ_PASSWORD_LENGTH,
            "max_captcha_length": MAX_CAPTCHA_FIELD_LENGTH,
            "max_new_device_sig_length": MAX_NEW_DEVICE_SIG_LENGTH,
            "notice": notice,
            "max_token_length": MAX_AUTH_TOKEN_LENGTH,
            "poll_seconds": QQ_STATUS_POLL_SECONDS,
            "nav": NavKey.QQ,
        },
    )


@protected.get("/qq/status")
async def qq_status(request: Request) -> JSONResponse:
    """当前阶段，供页面轮询：阶段变化（Token 校验完成、扫码成功等）时页面自动刷新。"""
    stage = await get_context(request).qq_login.current_stage()
    return JSONResponse({"stage": stage.value}, headers={"Cache-Control": "no-store"})


TokenField = Annotated[str, Form(max_length=MAX_AUTH_TOKEN_LENGTH)]


@protected.post("/qq/token")
async def submit_auth_token(
    request: Request, csrf: CsrfField, auth_token: TokenField = "", confirm_replace: CheckboxField = ""
) -> RedirectResponse:
    """把 Auth Token 交给 LLBot 保存并校验（首次填写或更换）；note-cue 不保存它。已登录时须勾选确认。"""
    verify_csrf(request, csrf)
    try:
        form = SecretTokenForm(value=auth_token)
    except ValidationError:
        return _qq_redirect(QqNotice.INVALID)
    try:
        await get_context(request).qq_login.submit_auth_token(form.value, confirm_replace == CHECKBOX_ON)
    except ReplaceConfirmationRequiredError:
        return _qq_redirect(QqNotice.CONFIRM_REQUIRED)
    except LlbotError:
        return _qq_redirect(QqNotice.LLBOT_FAILED)
    return _qq_redirect(QqNotice.TOKEN_SUBMITTED)


@protected.post("/qq/password")
async def update_llbot_password(request: Request, csrf: CsrfField, password: TokenField = "") -> RedirectResponse:
    """填写或更换 LLBot 管理口令，加密保存；优先于自动读取的口令文件。锁定期间也可保存，解锁后才发送。"""
    verify_csrf(request, csrf)
    try:
        form = SecretTokenForm(value=password)
    except ValidationError:
        return _qq_redirect(QqNotice.INVALID)
    await get_context(request).app_settings.update_llbot_password(form.value)
    return _qq_redirect(QqNotice.PASSWORD_SAVED)


@protected.post("/qq/password/clear")
async def clear_llbot_password(request: Request, csrf: CsrfField) -> RedirectResponse:
    """清除看板保存的管理口令（包括解不开的密文），改用自动读取 LLBot 的口令文件。"""
    verify_csrf(request, csrf)
    await get_context(request).app_settings.clear_llbot_password()
    return _qq_redirect(QqNotice.PASSWORD_CLEARED)


@protected.post("/qq/qrcode/refresh")
async def refresh_qrcode(request: Request, csrf: CsrfField) -> RedirectResponse:
    """换一张登录二维码。"""
    verify_csrf(request, csrf)
    try:
        await get_context(request).qq_login.refresh_qrcode()
    except LlbotError:
        return _qq_redirect(QqNotice.LLBOT_FAILED)
    return _qq_redirect(QqNotice.QRCODE_REFRESHED)


@protected.post("/qq/quick-login")
async def quick_login(
    request: Request,
    csrf: CsrfField,
    index: Annotated[int, Form(ge=0, lt=MAX_QUICK_LOGIN_ACCOUNTS)],
) -> RedirectResponse:
    """用登录过的账号免扫码登录。页面只提交序号，不提交 QQ 号。"""
    verify_csrf(request, csrf)
    try:
        await get_context(request).qq_login.quick_login(index)
    except InvalidInputError:
        return _qq_redirect(QqNotice.INVALID)
    except LlbotError:
        return _qq_redirect(QqNotice.LLBOT_FAILED)
    return _qq_redirect(QqNotice.QUICK_LOGIN_STARTED)


@protected.post("/qq/logout")
async def logout_qq(request: Request, csrf: CsrfField) -> RedirectResponse:
    """退出当前 QQ 账号，之后可以扫码登录其他账号。"""
    verify_csrf(request, csrf)
    try:
        await get_context(request).qq_login.logout()
    except LlbotError:
        return _qq_redirect(QqNotice.LLBOT_FAILED)
    return _qq_redirect(QqNotice.LOGGED_OUT)


router.include_router(protected)
