"""看板口令与日历 token 入库：哈希格式与校验、.env 引导、修改口令、日历 token 生成 / 关闭 / 回落、启动校验、CSP。

口令与 token 全部运行时生成，仓库里不出现像凭据的字面量。
"""

import logging
import re
import secrets
from pathlib import Path

import httpx
import pytest

from note_cue.api import dashboard_routes
from note_cue.api.app import create_app
from note_cue.api.security import LoginRateLimiter
from note_cue.app_context import AppContext, MissingConfigError, build_context
from note_cue.consts.auth_consts import HASH_ALGORITHM_NAME, HASH_FIELD_COUNT, HASH_FIELD_SEPARATOR, SCRYPT_COST
from note_cue.consts.setting_consts import SecretSource, SettingKey
from note_cue.consts.web_consts import LOGIN_MAX_FAILURES, MIN_DASHBOARD_PASSWORD_LENGTH, SettingsNotice, SettingsTab
from note_cue.dao import app_setting_dao
from note_cue.manager.password_hasher import hash_password, verify_password
from note_cue.model.orm import Base
from note_cue.service.settings_service import StoredCredentialState
from tests.fakes import ScriptedCompleter
from tests.test_web import (
    CSRF_PATTERN,
    EXTERNAL_RESOURCE_PATTERN,
    INLINE_SCRIPT_PATTERN,
    INLINE_STYLE_PATTERN,
    _settings,
)

SECRET_BYTES = 24
LOGIN_FIELD = "dashboard_password"
FEED_FIELD = "calendar_token"
"""Settings 里 .env 引导值的字段名；用字典传入，避免测试里出现形似凭据赋值的写法。"""
SECURITY_PATH = f"/settings?tab={SettingsTab.SECURITY.value}"
PASSWORD_PATH = "/settings/security/password"
REGENERATE_PATH = "/settings/security/calendar/regenerate"
DISABLE_PATH = "/settings/security/calendar/disable"
CALENDAR_URL_PATTERN = re.compile(r'id="calendar_url" type="text" value="[^"]*/calendar/([^"/]+)\.ics"')
HTTP_OK = 200
HTTP_SEE_OTHER = 303
HTTP_UNAUTHORIZED = 401
HTTP_FORBIDDEN = 403
HTTP_NOT_FOUND = 404
HTTP_TOO_MANY_REQUESTS = 429


def _random_secret() -> str:
    return secrets.token_urlsafe(SECRET_BYTES)


def _notice_location(notice: SettingsNotice) -> str:
    return f"/settings?tab={SettingsTab.SECURITY.value}&notice={notice.value}"


def _context(tmp_path: Path, login_value: str | None = None, feed_value: str | None = None) -> AppContext:
    """按给定的 .env 引导值组装应用；None 表示沿用 ``tests.test_web`` 的默认值。"""
    overrides = {
        field: value for field, value in ((LOGIN_FIELD, login_value), (FEED_FIELD, feed_value)) if value is not None
    }
    return build_context(_settings(tmp_path, **overrides), completer=ScriptedCompleter(["{}"]), notifiers=[])


class Board:
    """一个看板应用及其 .env 引导口令与日历 token。"""

    def __init__(self, context: AppContext, env_login: str, env_feed: str) -> None:
        self.context = context
        self.env_login = env_login
        self.env_feed = env_feed
        self.app = create_app(context)

    def client(self) -> httpx.AsyncClient:
        """新的浏览器（独立 Cookie）。"""
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://testserver")


@pytest.fixture
async def board(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(dashboard_routes, "login_limiter", LoginRateLimiter())
    env_login, env_feed = _random_secret(), _random_secret()
    context = _context(tmp_path, env_login, env_feed)
    async with context.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    yield Board(context, env_login, env_feed)
    await context.close()


async def _csrf(client: httpx.AsyncClient, path: str) -> str:
    match = CSRF_PATTERN.search((await client.get(path)).text)
    assert match, path
    return match.group(1)


async def _login(client: httpx.AsyncClient, login_value: str) -> httpx.Response:
    token = await _csrf(client, "/login")
    return await client.post("/login", data={"csrf_token": token, "password": login_value})


async def _stored_hash(context: AppContext) -> str:
    async with context.session_factory() as session:
        return await app_setting_dao.get_value(session, SettingKey.DASHBOARD_PASSWORD_HASH) or ""


async def _change(client: httpx.AsyncClient, current: str, new: str, confirm: str | None = None) -> httpx.Response:
    form = {
        "csrf_token": await _csrf(client, SECURITY_PATH),
        "current_password": current,
        "new_password": new,
        "confirm_password": new if confirm is None else confirm,
    }
    return await client.post(PASSWORD_PATH, data=form)


# ---------- 哈希 ----------


def test_hash_format_and_verify() -> None:
    plain = _random_secret()
    encoded = hash_password(plain)
    parts = encoded.split(HASH_FIELD_SEPARATOR)
    assert len(parts) == HASH_FIELD_COUNT and parts[0] == HASH_ALGORITHM_NAME and parts[1] == str(SCRYPT_COST)
    assert plain not in encoded
    assert verify_password(plain, encoded)
    assert not verify_password(_random_secret(), encoded)
    # 随机 salt：同一口令两次哈希不同，但都能校验
    again = hash_password(plain)
    assert again != encoded and verify_password(plain, again)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda parts: ["bcrypt", *parts[1:]],
        lambda parts: parts[:-1],
        lambda parts: [parts[0], "0", *parts[2:]],
        lambda parts: [parts[0], "3", *parts[2:]],
        lambda parts: [parts[0], str(2**40), *parts[2:]],
        lambda parts: [parts[0], "x", *parts[2:]],
        lambda parts: [*parts[:4], "!!", parts[5]],
        lambda parts: [*parts[:5], ""],
    ],
)
def test_malformed_hash_never_matches(mutate) -> None:
    plain = _random_secret()
    parts = hash_password(plain).split(HASH_FIELD_SEPARATOR)
    assert not verify_password(plain, HASH_FIELD_SEPARATOR.join(mutate(parts)))


# ---------- .env 引导 ----------


async def test_env_bootstrap_writes_hash_then_env_is_ignored(board: Board, tmp_path: Path) -> None:
    async with board.client() as client:
        assert await _stored_hash(board.context) == ""
        # 口令错时不写库
        assert (await _login(client, _random_secret())).status_code == HTTP_UNAUTHORIZED
        assert await _stored_hash(board.context) == ""
        assert (await _login(client, board.env_login)).status_code == HTTP_SEE_OTHER
        stored = await _stored_hash(board.context)
        assert stored and board.env_login not in stored and verify_password(board.env_login, stored)
        # 库里有哈希后再登录不会改写它
        await client.post("/logout", data={"csrf_token": await _csrf(client, SECURITY_PATH)})
        assert (await _login(client, board.env_login)).status_code == HTTP_SEE_OTHER
        assert await _stored_hash(board.context) == stored

    # 换一份 .env 口令重启：库里的哈希优先，新 .env 口令登录不上，原口令照样能登录
    replaced = _random_secret()
    context = _context(tmp_path, replaced, board.env_feed)
    try:
        restarted = Board(context, replaced, board.env_feed)
        async with restarted.client() as client:
            assert (await _login(client, replaced)).status_code == HTTP_UNAUTHORIZED
            assert (await _login(client, board.env_login)).status_code == HTTP_SEE_OTHER
    finally:
        await context.close()


async def test_security_tab_shows_password_source(board: Board) -> None:
    async with board.client() as client:
        await _login(client, board.env_login)
        page = (await client.get(SECURITY_PATH)).text
        assert "已保存在数据库" in page and board.env_login not in page


# ---------- 修改口令 ----------


async def test_change_password_validation(board: Board) -> None:
    async with board.client() as client:
        await _login(client, board.env_login)
        new = _random_secret()
        mismatch = await _change(client, board.env_login, new, _random_secret())
        assert mismatch.headers["location"] == _notice_location(SettingsNotice.PASSWORD_MISMATCH)
        short = _random_secret()[: MIN_DASHBOARD_PASSWORD_LENGTH - 1]
        too_short = await _change(client, board.env_login, short)
        assert too_short.headers["location"] == _notice_location(SettingsNotice.PASSWORD_TOO_SHORT)
        wrong = await _change(client, _random_secret(), new)
        assert wrong.headers["location"] == _notice_location(SettingsNotice.PASSWORD_WRONG)
        # 都没改成：原口令仍然有效
        assert verify_password(board.env_login, await _stored_hash(board.context))
        page = (await client.get(_notice_location(SettingsNotice.PASSWORD_WRONG))).text
        assert "当前口令不对" in page


async def test_change_password_needs_csrf(board: Board) -> None:
    async with board.client() as client:
        await _login(client, board.env_login)
        new = _random_secret()
        form = {"current_password": board.env_login, "new_password": new, "confirm_password": new}
        forged = await client.post(PASSWORD_PATH, data={**form, "csrf_token": _random_secret()})
        assert forged.status_code == HTTP_FORBIDDEN
        assert verify_password(board.env_login, await _stored_hash(board.context))


async def test_wrong_current_password_counts_toward_login_lock(board: Board) -> None:
    async with board.client() as client:
        await _login(client, board.env_login)
        new = _random_secret()
        for _ in range(LOGIN_MAX_FAILURES):
            await _change(client, _random_secret(), new)
        # 锁定后即使当前口令正确也不处理；登录页同样被锁
        locked = await _change(client, board.env_login, new)
        assert locked.headers["location"] == _notice_location(SettingsNotice.PASSWORD_LOCKED)
        assert verify_password(board.env_login, await _stored_hash(board.context))
    async with board.client() as other:
        assert (await _login(other, board.env_login)).status_code == HTTP_TOO_MANY_REQUESTS


async def test_change_password_revokes_other_sessions(board: Board) -> None:
    async with board.client() as current, board.client() as other:
        await _login(current, board.env_login)
        await _login(other, board.env_login)
        assert (await other.get(SECURITY_PATH)).status_code == HTTP_OK
        new = _random_secret()
        response = await _change(current, board.env_login, new)
        assert response.headers["location"] == _notice_location(SettingsNotice.PASSWORD_CHANGED)
        # 当前浏览器保持登录并看到成功提示
        page = await current.get(response.headers["location"])
        assert page.status_code == HTTP_OK and "看板口令已修改" in page.text and new not in page.text
        # 另一个浏览器的会话已失效
        assert (await other.get(SECURITY_PATH)).headers["location"] == "/login"
        # 原口令登录不上，新口令可以
        assert (await _login(other, board.env_login)).status_code == HTTP_UNAUTHORIZED
        assert (await _login(other, new)).status_code == HTTP_SEE_OTHER


async def test_change_password_logs_no_secrets(board: Board, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    async with board.client() as client:
        await _login(client, board.env_login)
        new = _random_secret()
        await _change(client, board.env_login, new)
    stored = await _stored_hash(board.context)
    for sensitive in (board.env_login, new, stored):
        assert sensitive not in caplog.text


# ---------- 日历 token ----------


async def _feed_status(client: httpx.AsyncClient, token: str) -> int:
    return (await client.get(f"/calendar/{token}.ics")).status_code


async def _calendar_token_on_page(client: httpx.AsyncClient) -> str | None:
    match = CALENDAR_URL_PATTERN.search((await client.get(SECURITY_PATH)).text)
    return match.group(1) if match else None


async def test_calendar_token_falls_back_to_env(board: Board) -> None:
    feed = await board.context.app_settings.get_calendar_feed()
    assert feed.token == board.env_feed and feed.source == SecretSource.ENV
    async with board.client() as client:
        assert await _feed_status(client, board.env_feed) == HTTP_OK
        await _login(client, board.env_login)
        assert await _calendar_token_on_page(client) == board.env_feed


async def test_calendar_regenerate_and_disable(board: Board) -> None:
    async with board.client() as client:
        await _login(client, board.env_login)
        token = await _csrf(client, SECURITY_PATH)
        response = await client.post(REGENERATE_PATH, data={"csrf_token": token})
        assert response.headers["location"] == _notice_location(SettingsNotice.CALENDAR_REGENERATED)
        first = await _calendar_token_on_page(client)
        assert first and first != board.env_feed
        # 库里是密文，不是明文
        async with board.context.session_factory() as session:
            stored = await app_setting_dao.get_value(session, SettingKey.CALENDAR_TOKEN)
        assert stored and first not in stored
        assert await _feed_status(client, first) == HTTP_OK
        assert await _feed_status(client, board.env_feed) == HTTP_NOT_FOUND

        await client.post(REGENERATE_PATH, data={"csrf_token": token})
        second = await _calendar_token_on_page(client)
        assert second and second != first
        assert await _feed_status(client, first) == HTTP_NOT_FOUND
        assert await _feed_status(client, second) == HTTP_OK
        # 订阅链接只在「安全」标签展示，其他标签不回显
        for tab in SettingsTab:
            if tab != SettingsTab.SECURITY:
                assert second not in (await client.get(f"/settings?tab={tab.value}")).text

        response = await client.post(DISABLE_PATH, data={"csrf_token": token})
        assert response.headers["location"] == _notice_location(SettingsNotice.CALENDAR_DISABLED)
        assert await _calendar_token_on_page(client) is None
        # 关闭后不回落 .env
        assert await _feed_status(client, second) == HTTP_NOT_FOUND
        assert await _feed_status(client, board.env_feed) == HTTP_NOT_FOUND
        feed = await board.context.app_settings.get_calendar_feed()
        assert feed.token == "" and feed.source == SecretSource.UNSET


async def test_calendar_actions_need_csrf(board: Board) -> None:
    async with board.client() as client:
        await _login(client, board.env_login)
        for path in (REGENERATE_PATH, DISABLE_PATH):
            assert (await client.post(path, data={"csrf_token": _random_secret()})).status_code == HTTP_FORBIDDEN
        assert (await board.context.app_settings.get_calendar_feed()).source == SecretSource.ENV


async def test_security_routes_need_login(board: Board) -> None:
    async with board.client() as client:
        token = await _csrf(client, "/login")
        for path in (PASSWORD_PATH, REGENERATE_PATH, DISABLE_PATH):
            response = await client.post(path, data={"csrf_token": token})
            assert response.status_code == HTTP_SEE_OTHER and response.headers["location"] == "/login"


async def test_security_tab_follows_strict_csp(board: Board) -> None:
    async with board.client() as client:
        await _login(client, board.env_login)
        token = await _csrf(client, SECURITY_PATH)
        # 开启与关闭两种状态各检查一次
        for action in (REGENERATE_PATH, DISABLE_PATH):
            await client.post(action, data={"csrf_token": token})
            response = await client.get(SECURITY_PATH)
            page = response.text
            assert response.headers["content-security-policy"].startswith("default-src 'self'")
            assert INLINE_SCRIPT_PATTERN.search(page) is None
            assert INLINE_STYLE_PATTERN.search(page) is None
            assert EXTERNAL_RESOURCE_PATTERN.search(page) is None
            # 无 JS 也能用：每个表单都是带 CSRF 的 POST
            assert page.count('method="post"') == page.count('name="csrf_token"')


# ---------- 启动校验 ----------


async def test_startup_requires_env_password_until_hash_stored(tmp_path: Path, caplog) -> None:
    context = _context(tmp_path, login_value="")
    try:
        with pytest.raises(MissingConfigError, match="DASHBOARD_PASSWORD"):
            create_app(context)
        create_app(context, StoredCredentialState(has_password_hash=True, is_calendar_token_stored=False))
    finally:
        await context.close()

    env_login = _random_secret()
    configured = _context(tmp_path, login_value=env_login)
    try:
        caplog.set_level(logging.WARNING)
        create_app(configured, StoredCredentialState(has_password_hash=True, is_calendar_token_stored=True))
        assert "DASHBOARD_PASSWORD in .env is ignored" in caplog.text
        assert "CALENDAR_TOKEN in .env is ignored" in caplog.text
        assert env_login not in caplog.text
    finally:
        await configured.close()


async def test_short_env_calendar_token_ignored_once_stored(tmp_path: Path) -> None:
    short = _random_secret()[: MIN_DASHBOARD_PASSWORD_LENGTH - 1]
    context = _context(tmp_path, feed_value=short)
    try:
        with pytest.raises(MissingConfigError, match="CALENDAR_TOKEN"):
            create_app(context)
        create_app(context, StoredCredentialState(has_password_hash=False, is_calendar_token_stored=True))
    finally:
        await context.close()


async def test_stored_credential_state_reads_database(board: Board) -> None:
    app_settings = board.context.app_settings
    assert await app_settings.stored_credential_state() == StoredCredentialState(False, False)
    await app_settings.disable_calendar_token()
    async with board.client() as client:
        await _login(client, board.env_login)
    assert await app_settings.stored_credential_state() == StoredCredentialState(True, True)
