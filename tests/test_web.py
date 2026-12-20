"""看板与日历：登录、CSRF、转义、反馈、群分级、邮件设置、ICS token。"""

import re
import secrets
from pathlib import Path

import httpx
import pytest
from icalendar import Calendar

from note_cue.api import dashboard_routes
from note_cue.api.app import create_app
from note_cue.api.deps import usd
from note_cue.api.security import CooldownLimiter
from note_cue.app_context import MissingConfigError, build_context
from note_cue.clock import now_millis
from note_cue.config import Settings
from note_cue.consts.app_consts import APP_ENV_LABEL, APP_ENV_NAME
from note_cue.consts.group_consts import GroupTier
from note_cue.consts.item_consts import FeedbackVerdict, ItemCategory, ItemStatus, Urgency
from note_cue.consts.notify_consts import NotifyChannel, NotifyKind, NotifyResult, SmtpSecurity
from note_cue.consts.setting_consts import SecretSource
from note_cue.consts.time_consts import MILLIS_PER_DAY
from note_cue.consts.web_consts import HomePage, ItemSortField, SettingsTab, TimeTone, UiLayout
from note_cue.labels import KIND_LABELS, LABELS, SORT_LABELS, kind_label, label, sort_label
from note_cue.model.orm import Base, Feedback, GroupInfo, ItemSource, NoticeItem, RawMessage
from note_cue.service.settings_service import UiPreferences
from tests.fakes import ScriptedCompleter
from tests.test_notify_service import RecordingNotifier

SECRET_BYTES = 24
"""测试用随机口令 / token 的字节数；运行时生成，仓库里不出现像凭据的字面量。"""
PASSWORD = secrets.token_urlsafe(SECRET_BYTES)
CALENDAR_TOKEN = secrets.token_urlsafe(SECRET_BYTES)
SESSION_SECRET = secrets.token_urlsafe(SECRET_BYTES)
CSRF_PATTERN = re.compile(r'name="csrf_token" value="([^"]+)"')
XSS_TEXT = "<script>alert(1)</script> 周五晚7点直播"
INLINE_SCRIPT_PATTERN = re.compile(r"<script(?![^>]*\bsrc=)[^>]*>")
TEXTAREA_PATTERN = re.compile(r"<textarea.*?</textarea>", re.S)
INLINE_STYLE_PATTERN = re.compile(r"<style|\sstyle=|\son[a-z]+=")
LIST_PAGES = ("/today", "/inbox", "/items", "/archive")
SETTINGS_PAGES = tuple(f"/settings?tab={tab.value}" for tab in SettingsTab)
PAGES = (*LIST_PAGES, "/calendar", "/search?q=直播", "/groups", "/qq", *SETTINGS_PAGES)
STATIC_ASSETS = (
    "css/app-tokens.css",
    "css/shell.css",
    "css/components.css",
    "css/focus.css",
    "css/triage.css",
    "css/calendar.css",
    "css/detail.css",
    "css/settings.css",
    "css/groups.css",
    "js/triage.js",
    "js/groups.js",
    "app.js",
    "theme-init.js",
    "protokit/tokens.css",
    "protokit/components.css",
)
SMTP_USER = "sender@example.com"
EXTERNAL_RESOURCE_PATTERN = re.compile(r"""(?:src|href|action)=["']?(?:https?:)?//""")


def _settings(tmp_path: Path, **overrides) -> Settings:
    values = dict(
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'web.db'}",
        profile_path=tmp_path / "missing-profile.yaml",
        groups_path=tmp_path / "missing-groups.yaml",
        dashboard_password=PASSWORD,
        session_secret=SESSION_SECRET,
        calendar_token=CALENDAR_TOKEN,
    )
    return Settings(_env_file=None, **{**values, **overrides})


@pytest.fixture
def mail_notifier() -> RecordingNotifier:
    return RecordingNotifier(channel=NotifyChannel.EMAIL)


@pytest.fixture
async def web(tmp_path: Path, mail_notifier: RecordingNotifier, monkeypatch: pytest.MonkeyPatch):
    for name in ("test_mail_limiter", "test_bark_limiter", "test_llm_limiter"):
        monkeypatch.setattr(dashboard_routes, name, CooldownLimiter(60))
    settings = _settings(tmp_path, mail_to="env@example.com", smtp_host="smtp.example.com", smtp_user=SMTP_USER)
    context = build_context(settings, completer=ScriptedCompleter(["{}"]), notifiers=[mail_notifier])
    async with context.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    now = now_millis()
    async with context.session_factory() as session:
        session.add(
            GroupInfo(group_id=900000001, name="虚构群", note="班级群", tier="full", gmt_create=now, gmt_modified=now)
        )
        raw = RawMessage(
            group_id=900000001,
            message_id="1",
            sender_id=800000011,
            sent_at=now,
            segments=[],
            plain_text=XSS_TEXT,
            prefilter_result="candidate",
            gmt_create=now,
            gmt_modified=now,
        )
        item = NoticeItem(
            title="<b>直播</b>",
            category="activity",
            urgency=Urgency.DIGEST,
            fingerprint="f",
            group_id=900000001,
            confidence=0.9,
            start_at=now + MILLIS_PER_DAY,
            source_text=XSS_TEXT,
            gmt_create=now,
            gmt_modified=now,
        )
        session.add_all([raw, item])
        await session.flush()
        session.add(ItemSource(item_id=item.id, raw_message_id=raw.id, gmt_create=now))
        await session.commit()
    app = create_app(context)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield client, context, item.id
    await context.close()


async def _csrf(client: httpx.AsyncClient, path: str) -> str:
    match = CSRF_PATTERN.search((await client.get(path)).text)
    assert match, path
    return match.group(1)


async def _login(client: httpx.AsyncClient) -> None:
    token = await _csrf(client, "/login")
    response = await client.post("/login", data={"csrf_token": token, "password": PASSWORD})
    assert response.status_code == 303


async def test_requires_login_and_rejects_bad_password(web) -> None:
    client, _, item_id = web
    assert (await client.get("/")).headers["location"] == "/login"
    assert (await client.get(f"/items/{item_id}")).status_code == 303
    token = await _csrf(client, "/login")
    assert (await client.post("/login", data={"csrf_token": token, "password": "wrong"})).status_code == 401
    assert (await client.post("/login", data={"csrf_token": "bad", "password": PASSWORD})).status_code == 403
    response = await client.get("/healthz")
    assert response.json()["status"] == "ok"
    assert response.headers["x-frame-options"] == "DENY"


async def test_escaping_and_feedback(web) -> None:
    client, context, item_id = web
    await _login(client)
    home = await client.get("/")
    assert home.status_code == 303 and home.headers["location"] == "/today"
    page = (await client.get("/items")).text
    assert "<b>直播</b>" not in page and "&lt;b&gt;直播&lt;/b&gt;" in page
    detail = (await client.get(f"/items/{item_id}")).text
    view = (await context.dashboard.item_detail(item_id)).view
    assert view.item.id == item_id and view.anchor_at is not None and not view.is_deadline_anchor
    assert view.tone == TimeTone.ACCENT and view.relative_text == "明天" and not view.is_overdue
    assert view.group_label == "班级群"
    week = (await context.dashboard.item_detail(item_id)).week
    assert len(week) == 7 and sum(cell.is_anchor for cell in week) == 1
    assert week[0].day.weekday() == 0 and not any(cell.is_previous for cell in week)
    # 紧急度与推送类型的取值重名（digest），标签不能串
    assert ">摘要</span>" in detail and "每日摘要" not in detail
    assert "<script>alert(1)</script>" not in detail and "&lt;script&gt;" in detail
    assert "800000011" not in detail and "*0011" in detail

    # 缺 CSRF token 的提交被拒绝
    rejected = await client.post(f"/items/{item_id}/feedback", data={"verdict": "irrelevant", "csrf_token": "x"})
    assert rejected.status_code == 403
    token = await _csrf(client, f"/items/{item_id}")
    response = await client.post(f"/items/{item_id}/feedback", data={"verdict": "irrelevant", "csrf_token": token})
    assert response.status_code == 303
    async with context.session_factory() as session:
        item = await session.get(NoticeItem, item_id)
        feedback = (await session.execute(Feedback.__table__.select())).first()
    assert item.status == ItemStatus.IGNORED and feedback.expected["is_relevant"] is False


async def test_correction_validation_and_paging_limits(web) -> None:
    client, context, item_id = web
    await _login(client)
    token = await _csrf(client, f"/items/{item_id}")
    bad = await client.post(
        f"/items/{item_id}/feedback", data={"verdict": "corrected", "csrf_token": token, "title": "", "start_time": "x"}
    )
    assert bad.status_code == 400
    good = await client.post(
        f"/items/{item_id}/feedback",
        data={
            "verdict": "corrected",
            "csrf_token": token,
            "title": "期末答疑",
            "start_time": "2027-01-05T19:00",
            "location": "C105",
        },
    )
    assert good.status_code == 303
    async with context.session_factory() as session:
        item = await session.get(NoticeItem, item_id)
    assert item.title == "期末答疑" and item.location == "C105" and item.status == ItemStatus.CONFIRMED
    assert (await client.get("/items?page_size=1000")).status_code == 422
    assert (await client.get("/items?sort=gmt_create;drop")).status_code == 422
    assert (await client.get("/archive?page=0")).status_code == 422


def test_usd_filter() -> None:
    assert usd(12300) == "$0.0123"
    assert usd(0) == "$0.0000"
    assert usd(1_234_567) == "$1.2346"
    assert usd(50) == "$0.0001" and usd(49) == "$0.0000"
    assert usd(None) == "—"


async def test_group_tier_update(web) -> None:
    client, context, _ = web
    await _login(client)
    page = await client.get("/groups")
    assert page.status_code == 200 and "虚构群" in page.text
    token = await _csrf(client, "/groups")
    response = await client.post("/groups/900000001/tier", data={"tier": "ignore", "csrf_token": token})
    assert response.status_code == 303
    async with context.session_factory() as session:
        assert (await session.get(GroupInfo, 900000001)).tier == "ignore"
    missing = await client.post("/groups/900000009/tier", data={"tier": "ignore", "csrf_token": token})
    assert missing.status_code == 404


async def test_calendar_feed(web) -> None:
    client, context, item_id = web
    assert (await client.get("/calendar/wrong-token.ics")).status_code == 404
    response = await client.get(f"/calendar/{CALENDAR_TOKEN}.ics")
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/calendar")
    events = Calendar.from_ical(response.content).events
    assert [str(event["summary"]) for event in events] == ["<b>直播</b>"]
    # 被忽略后不再出现在日历中
    async with context.session_factory() as session:
        (await session.get(NoticeItem, item_id)).status = ItemStatus.IGNORED
        await session.commit()
    assert Calendar.from_ical((await client.get(f"/calendar/{CALENDAR_TOKEN}.ics")).content).events == []


async def test_weak_secrets_rejected(tmp_path: Path) -> None:
    context = build_context(
        _settings(tmp_path, dashboard_password="short"), completer=ScriptedCompleter(["{}"]), notifiers=[]
    )
    with pytest.raises(MissingConfigError):
        create_app(context)
    await context.close()


def test_label_tables_have_no_colliding_values() -> None:
    # StrEnum 的值相同就是同一个字典键：同一张表里出现重名会悄悄互相覆盖
    general = [GroupTier, ItemStatus, Urgency, ItemCategory, FeedbackVerdict, NotifyResult, SecretSource, SmtpSecurity]
    values = [member.value for enum in general for member in enum]
    assert len(values) == len(set(values)) == len(LABELS)
    assert set(KIND_LABELS) == set(NotifyKind) and set(SORT_LABELS) == set(ItemSortField)
    assert label("deadline") == "截止" and sort_label("deadline") == "截止时间"
    assert label("digest") == "摘要" and kind_label("digest") == "每日摘要"


async def test_pages_follow_strict_csp(web) -> None:
    client, context, item_id = web
    login_page = await client.get("/login")
    policy = login_page.headers["content-security-policy"]
    assert "script-src 'self'" in policy and "style-src 'self'" in policy and "unsafe" not in policy
    await _login(client)
    # 两种板式渲染的是不同模板，都要检查
    for layout in UiLayout:
        await context.app_settings.update_ui_preferences(UiPreferences(layout, HomePage.TODAY, False))
        for path in (*PAGES, f"/items/{item_id}", f"/today?item={item_id}", "/login"):
            response = await client.get(path)
            assert response.status_code == 200, (layout, path)
            # 邮件模板编辑框里是转义后的模板源码（文本，不是标记），检查前去掉
            page = TEXTAREA_PATTERN.sub("", response.text)
            # 策略不允许内联脚本、内联样式和事件属性，页面里也不能出现
            assert INLINE_SCRIPT_PATTERN.search(page) is None, (layout, path)
            assert INLINE_STYLE_PATTERN.search(page) is None, (layout, path)
            assert EXTERNAL_RESOURCE_PATTERN.search(page) is None, (layout, path)
            assert f'data-layout="{layout.value}"' in page, (layout, path)
    # 侧栏的排列密度开关：三档各一个按钮；无 JS 时 <html> 按适中显示
    page = (await client.get("/today")).text
    choices = re.findall(r'data-density-choice="([a-z]+)"', page)
    assert choices == ["compact", "comfortable", "spacious"] and 'data-density="comfortable"' in page
    for asset in STATIC_ASSETS:
        assert (await client.get(f"/static/{asset}")).status_code == 200, asset
    assert (await client.get("/static/app.css")).status_code == 404
    # 密度的存储键、取值与 token 在脚本和样式里都在
    init_script = (await client.get("/static/theme-init.js")).text
    app_script = (await client.get("/static/app.js")).text
    tokens = (await client.get("/static/css/app-tokens.css")).text
    assert "note-cue-density" in init_script and "note-cue-density" in app_script
    assert "data-density-choice" in app_script
    for density in ("compact", "comfortable", "spacious"):
        assert density in init_script and f'[data-density="{density}"]' in tokens
    for token in ("--space-row", "--space-gap", "--space-section", "--space-card"):
        assert tokens.count(f"{token}:") == 3, token


async def test_mail_settings_validation_and_save(web) -> None:
    client, context, _ = web
    assert (await client.get("/settings")).headers["location"] == "/login"
    await _login(client)
    page = (await client.get("/settings?tab=mail")).text
    assert 'value="env@example.com"' in page and "可用" in page and SMTP_USER in page
    rejected = await client.post("/settings/mail", data={"csrf_token": "x", "mail_to": "a@example.com"})
    assert rejected.status_code == 403
    token = await _csrf(client, "/settings?tab=mail")
    for bad in ("not-an-email", "a@example.com\nBcc: b@example.com", "a b@example.com", "<x>@example.com"):
        response = await client.post("/settings/mail", data={"csrf_token": token, "mail_to": bad, "enabled": "on"})
        assert response.headers["location"] == "/settings?tab=mail&notice=invalid", bad
    assert await context.app_settings.current_recipient() == "env@example.com"
    too_long = "a" * 250 + "@example.com"
    assert (await client.post("/settings/mail", data={"csrf_token": token, "mail_to": too_long})).status_code == 422

    saved = await client.post(
        "/settings/mail", data={"csrf_token": token, "mail_to": " reader@example.com ", "enabled": "on"}
    )
    assert saved.headers["location"] == "/settings?tab=mail&notice=saved"
    assert await context.app_settings.current_recipient() == "reader@example.com"
    assert 'value="reader@example.com"' in (await client.get("/settings?tab=mail&notice=saved")).text
    # 不勾选开关即关闭
    await client.post("/settings/mail", data={"csrf_token": token, "mail_to": "reader@example.com"})
    assert await context.app_settings.current_recipient() is None
    assert (await client.get("/settings?notice=bogus")).status_code == 422
    assert (await client.get("/settings?tab=bogus")).status_code == 422
    # 各表单只在自己的标签下渲染：其它标签看不到邮件收件地址
    assert 'value="reader@example.com"' not in (await client.get("/settings?tab=llm")).text


async def test_test_mail_is_rate_limited(web, mail_notifier: RecordingNotifier) -> None:
    client, _, _ = web
    await _login(client)
    token = await _csrf(client, "/settings?tab=mail")
    assert (await client.post("/settings/mail/test", data={"csrf_token": "x"})).status_code == 403
    first = await client.post("/settings/mail/test", data={"csrf_token": token})
    assert first.headers["location"] == "/settings?tab=mail&notice=mail_test_sent"
    second = await client.post("/settings/mail/test", data={"csrf_token": token})
    assert second.headers["location"] == "/settings?tab=mail&notice=cooldown"
    assert [message.kind for message in mail_notifier.messages] == [NotifyKind.TEST]
    page = (await client.get("/settings?tab=mail")).text
    assert "测试邮件" in page and "成功" in page


async def test_test_mail_skipped_without_recipient(web, mail_notifier: RecordingNotifier) -> None:
    client, context, _ = web
    await _login(client)
    await context.app_settings.update_mail_settings("", True)
    token = await _csrf(client, "/settings?tab=mail")
    response = await client.post("/settings/mail/test", data={"csrf_token": token})
    assert (
        response.headers["location"] == "/settings?tab=mail&notice=mail_test_skipped" and mail_notifier.messages == []
    )


async def test_mail_template_edit_preview_and_reset(web) -> None:
    client, context, _ = web
    await _login(client)
    page = (await client.get("/settings?tab=mail")).text
    assert "邮件模板" in page and "&lt;!DOCTYPE html&gt;" in page
    token = await _csrf(client, "/settings?tab=mail")
    assert (await client.post("/settings/mail/template", data={"csrf_token": "x", "template": "a"})).status_code == 403

    # 出错或试图越出沙箱的模板不保存，错误与草稿留在页面上
    for bad in ("{% for item in items %}", "{{ heading.__class__.__mro__ }}"):
        response = await client.post("/settings/mail/template", data={"csrf_token": token, "template": bad})
        assert response.status_code == 200 and "模板错误" in response.text, bad
        assert await context.app_settings.get_mail_template() == ""

    custom = "<p>{{ heading }}</p>{% for item in items %}<h1>{{ item.title }}</h1>{% endfor %}"
    saved = await client.post("/settings/mail/template", data={"csrf_token": token, "template": custom})
    assert saved.headers["location"] == "/settings?tab=mail&notice=saved"
    assert await context.app_settings.get_mail_template() == custom

    preview = await client.post(
        "/settings/mail/template/preview", data={"csrf_token": token, "template": custom + "<script>x</script>"}
    )
    assert preview.status_code == 200 and "<h1>" in preview.text
    # 预览与真实发送一样：旧模板没引用色条时自动补上，默认模板自带色条
    banner = f"{APP_ENV_LABEL[context.settings.app_env]} · {APP_ENV_NAME[context.settings.app_env]}"
    assert preview.text.startswith("<table") and banner in preview.text
    default_preview = await client.post("/settings/mail/template/preview", data={"csrf_token": token, "template": ""})
    assert default_preview.text.count(banner) == 1
    assert "env_label" in page and "env_banner" in page
    policy = preview.headers["content-security-policy"]
    assert "sandbox" in policy and "default-src 'none'" in policy and "script-src" not in policy

    reset = await client.post("/settings/mail/template/reset", data={"csrf_token": token})
    assert reset.headers["location"] == "/settings?tab=mail&notice=template_reset"
    assert await context.app_settings.get_mail_template() == ""


async def test_pages_survive_absurd_stored_times(web) -> None:
    # 报告 M-3：旧版本可能把 0001-01-01 这样的时间存进库，页面要显示占位符而不是 500
    client, context, item_id = web
    async with context.session_factory() as session:
        item = await session.get(NoticeItem, item_id)
        item.start_at = -62135625943000
        item.deadline_at = 10**15
        item.previous_start_at = -62135625943000
        await session.commit()
    await _login(client)
    for path in (*PAGES, f"/items/{item_id}", "/items?status=expired", "/archive", f"/today?item={item_id}"):
        response = await client.get(path)
        assert response.status_code == 200, path
