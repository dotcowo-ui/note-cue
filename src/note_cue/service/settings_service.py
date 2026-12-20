"""看板可修改的运行设置：模型、邮件、Bark。

每个设置项的生效值：看板上保存过的值优先，否则用环境变量（``.env``）里的初始值。
密钥类设置项加密后入库，读取时解密；页面只显示来源，不显示内容。
"""

import hashlib
import hmac
import logging
import secrets
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from urllib.parse import urlsplit

from note_cue.clock import now_millis
from note_cue.config import Settings
from note_cue.consts.auth_consts import CALENDAR_TOKEN_BYTES
from note_cue.consts.llbot_consts import WEBUI_PASSWORD_FINGERPRINT_CONTEXT, WebuiPasswordSlot, WebuiPasswordSource
from note_cue.consts.notify_consts import MAIL_LOG_LIMIT, NotifyChannel, SmtpSecurity
from note_cue.consts.setting_consts import (
    BARK_SETTING_KEYS,
    CREDENTIAL_SETTING_KEYS,
    INITIAL_SESSION_VERSION,
    LLBOT_SETTING_KEYS,
    LLM_SETTING_KEYS,
    MAIL_SETTING_KEYS,
    SETTING_FALSE,
    SETTING_TRUE,
    SMTP_SETTING_KEYS,
    UI_SETTING_KEYS,
    SecretSource,
    SettingKey,
)
from note_cue.consts.web_consts import DEFAULT_HOME_PAGE, DEFAULT_UI_LAYOUT, HomePage, UiLayout
from note_cue.dao import app_setting_dao, notification_dao
from note_cue.dao.database import SessionFactory
from note_cue.manager.llbot_client import StoredWebuiPassword
from note_cue.manager.llm_client import LlmConfig
from note_cue.manager.notifier import BarkConfig, SmtpConfig
from note_cue.manager.secret_box import SecretBox, SecretDecryptError
from note_cue.model.orm import NotificationLog
from note_cue.service.errors import InvalidInputError

logger = logging.getLogger(__name__)

PAGE_SETTING_KEYS = frozenset(SettingKey) - LLBOT_SETTING_KEYS - CREDENTIAL_SETTING_KEYS - {SettingKey.SESSION_VERSION}
"""设置页一次读出的设置项：页面要展示的全部内容，不含 LLBot 口令相关项、看板口令哈希、日历 token 和会话版本号。"""
GROUPS_PAGE_SETTING_KEYS = UI_SETTING_KEYS | {SettingKey.LLM_DAILY_BUDGET_USD}
STORED_LLBOT_PASSWORD_KEY = SettingKey.LLBOT_WEBUI_PASSWORD
LLBOT_REJECTION_KEYS: dict[WebuiPasswordSlot, SettingKey] = {
    WebuiPasswordSlot.STORED: SettingKey.LLBOT_REJECTED_STORED_FINGERPRINT,
    WebuiPasswordSlot.FILE: SettingKey.LLBOT_REJECTED_FILE_FINGERPRINT,
}
"""各来源位置的被拒指纹存在哪个设置项。"""


class SecretReentryRequiredError(InvalidInputError):
    """服务地址变了而密钥栏留空：旧密钥不能跟着发往新地址，需要重新填写。"""


def _origin(url: str) -> tuple[str, str]:
    """地址的协议与主机端口部分；同源换路径不算换地址。"""
    parts = urlsplit(url)
    return parts.scheme.lower(), parts.netloc.lower()


def _require_reentry(is_endpoint_changed: bool, current_secret: str, update: "SecretUpdate") -> None:
    """地址变了、原来有密钥、这次既没填新密钥也没勾选清除时拒绝保存。

    Raises:
        SecretReentryRequiredError: 需要重新填写密钥。
    """
    if is_endpoint_changed and current_secret and not update.value and not update.should_clear:
        raise SecretReentryRequiredError("endpoint changed, secret must be re-entered")


@dataclass(frozen=True, slots=True)
class MailSettings:
    """邮件收件设置。"""

    mail_to: str
    is_enabled: bool


@dataclass(frozen=True, slots=True)
class UiPreferences:
    """看板外观偏好。主题与强调色只影响浏览器显示，存在浏览器本地，不在这里。"""

    layout: UiLayout = DEFAULT_UI_LAYOUT
    default_home: HomePage = DEFAULT_HOME_PAGE
    is_calendar_showing_ignored: bool = False
    """日历页是否也显示已忽略的事务。"""


@dataclass(frozen=True, slots=True)
class SecretUpdate:
    """密钥类字段的修改。

    ``should_clear`` 为真则清空，之后也不再回退到环境变量；否则 ``value`` 非空时替换，为空时保持不变。
    """

    value: str = ""
    should_clear: bool = False


@dataclass(frozen=True, slots=True)
class LlmSettingsUpdate:
    """模型设置的修改（已由 Web 层校验）。"""

    base_url: str
    model: str
    daily_budget_usd: Decimal
    api_key: SecretUpdate


@dataclass(frozen=True, slots=True)
class SmtpSettingsUpdate:
    """SMTP 设置的修改（已由 Web 层校验）。主机为空表示不发邮件。"""

    host: str
    port: int
    security: SmtpSecurity
    user: str
    password: SecretUpdate


@dataclass(frozen=True, slots=True)
class BarkSettingsUpdate:
    """Bark 设置的修改（已由 Web 层校验）。"""

    server: str
    device_key: SecretUpdate


@dataclass(frozen=True, slots=True)
class SettingsOverview:
    """设置页展示用的数据：普通字段给生效值，密钥字段只给来源。"""

    llm_base_url: str
    llm_model: str
    llm_daily_budget_usd: Decimal
    llm_api_key_source: SecretSource
    smtp_host: str
    smtp_port: int
    smtp_security: SmtpSecurity
    smtp_user: str
    smtp_auth_code_origin: SecretSource
    is_smtp_ready: bool
    mail: MailSettings
    bark_server: str
    bark_key_source: SecretSource
    ui: UiPreferences
    """外观偏好，随设置页一起读出，省一次查询。"""
    mail_template: str
    """看板上保存的 HTML 邮件模板；空串表示使用默认模板。"""


@dataclass(frozen=True, slots=True)
class CalendarFeedState:
    """日历订阅的生效 token 与来源。``token`` 为空串表示订阅关闭。"""

    token: str
    source: SecretSource


@dataclass(frozen=True, slots=True)
class StoredCredentialState:
    """库里是否已经接管了看板口令与日历 token；接管后 .env 里的对应值不再使用。"""

    has_password_hash: bool
    is_calendar_token_stored: bool
    """库里有日历 token 这一项（包括在看板上关闭订阅后存的空串）。"""


@dataclass(frozen=True, slots=True)
class GroupsPageSettings:
    """群分级页要用的设置：外观偏好与每日模型预算，一次读出。"""

    ui: UiPreferences
    daily_budget_usd: Decimal


class _ResolvedSettings:
    """一次读库得到的全部设置项，按「看板优先、环境变量兜底」解析。"""

    def __init__(self, stored: dict[str, str], env: Settings, box: SecretBox) -> None:
        self._stored = stored
        self._env = env
        self._box = box

    def text(self, key: SettingKey, default: str) -> str:
        """普通设置项的生效值；看板上没保存过时用 ``default``（环境变量值）。"""
        return self._stored.get(key, default)

    def secret(self, key: SettingKey, default: str) -> tuple[str, SecretSource]:
        """密钥类设置项的明文与来源；库里的密文解不开时按未设置处理并记警告。"""
        if key not in self._stored:
            return (default, SecretSource.ENV) if default else ("", SecretSource.UNSET)
        token = self._stored[key]
        if not token:
            return "", SecretSource.UNSET
        try:
            return self._box.decrypt(token), SecretSource.DASHBOARD
        except SecretDecryptError:
            logger.warning("stored secret cannot be decrypted, key=%s; re-enter it on the settings page", key)
            return "", SecretSource.UNREADABLE

    def port(self) -> int:
        """SMTP 端口；库里的值无效时回落环境变量。"""
        value = self._stored.get(SettingKey.SMTP_PORT)
        if value is None:
            return self._env.smtp_port
        try:
            return int(value)
        except ValueError:
            logger.warning("invalid stored smtp port, falling back to environment value")
            return self._env.smtp_port

    def security(self) -> SmtpSecurity:
        """SMTP 加密方式；库里的值无效时回落环境变量。"""
        value = self._stored.get(SettingKey.SMTP_SECURITY)
        if value is None:
            return self._env.smtp_security
        try:
            return SmtpSecurity(value)
        except ValueError:
            logger.warning("invalid stored smtp security, falling back to environment value")
            return self._env.smtp_security

    def budget(self) -> Decimal:
        """每日模型费用上限（美元）；库里的值无效时回落环境变量。"""
        value = self._stored.get(SettingKey.LLM_DAILY_BUDGET_USD)
        if value is None:
            return self._env.llm_daily_budget_usd
        try:
            return Decimal(value)
        except InvalidOperation:
            logger.warning("invalid stored llm budget, falling back to environment value")
            return self._env.llm_daily_budget_usd

    def layout(self) -> UiLayout:
        """列表板式；没保存过或无效时用默认板式。"""
        value = self._stored.get(SettingKey.UI_LAYOUT)
        if value is None:
            return DEFAULT_UI_LAYOUT
        try:
            return UiLayout(value)
        except ValueError:
            logger.warning("invalid stored ui layout, falling back to default")
            return DEFAULT_UI_LAYOUT

    def default_home(self) -> HomePage:
        """默认首页；没保存过或无效时用默认值。"""
        value = self._stored.get(SettingKey.UI_DEFAULT_HOME)
        if value is None:
            return DEFAULT_HOME_PAGE
        try:
            return HomePage(value)
        except ValueError:
            logger.warning("invalid stored default home, falling back to default")
            return DEFAULT_HOME_PAGE

    def ui(self) -> UiPreferences:
        """外观偏好。"""
        return UiPreferences(
            layout=self.layout(),
            default_home=self.default_home(),
            is_calendar_showing_ignored=self._stored.get(SettingKey.CALENDAR_SHOW_IGNORED) == SETTING_TRUE,
        )

    def mail(self) -> MailSettings:
        """邮件收件设置。"""
        return MailSettings(
            mail_to=self.text(SettingKey.MAIL_TO, self._env.mail_to),
            is_enabled=self._stored.get(SettingKey.MAIL_ENABLED) != SETTING_FALSE,
        )


class SettingsService:
    """运行设置服务。读取方法每次都查库，看板上的修改无需重启即生效。"""

    def __init__(self, session_factory: SessionFactory, env: Settings, box: SecretBox) -> None:
        """
        Args:
            session_factory: 数据库会话工厂。
            env: 环境变量配置，作为各设置项的初始值。
            box: 密钥加解密器。
        """
        self._session_factory = session_factory
        self._env = env
        self._box = box
        self._session_version: int | None = None

    async def _resolve(self, keys: Collection[SettingKey]) -> _ResolvedSettings:
        """读出指定设置项。没读的键在返回对象里按「没保存过」处理，调用方只能取 ``keys`` 里的项。"""
        async with self._session_factory() as session:
            stored = await app_setting_dao.list_values(session, keys)
        return _ResolvedSettings(stored, self._env, self._box)

    async def get_llm_config(self) -> LlmConfig:
        """当前模型配置；API Key 可能为空串（未配置）。"""
        resolved = await self._resolve(LLM_SETTING_KEYS)
        api_key, _ = resolved.secret(SettingKey.LLM_API_KEY, self._env.deepseek_api_key.get_secret_value())
        return LlmConfig(
            api_key=api_key,
            base_url=resolved.text(SettingKey.LLM_BASE_URL, self._env.deepseek_base_url),
            model=resolved.text(SettingKey.LLM_MODEL, self._env.deepseek_model),
        )

    async def get_daily_budget(self) -> Decimal:
        """当前每日模型费用上限（美元）。"""
        return (await self._resolve({SettingKey.LLM_DAILY_BUDGET_USD})).budget()

    async def get_smtp_config(self) -> SmtpConfig | None:
        """当前 SMTP 配置；主机或发件账号为空时返回 None。"""
        return self._smtp_config(await self._resolve(SMTP_SETTING_KEYS))

    def _smtp_config(self, resolved: _ResolvedSettings) -> SmtpConfig | None:
        host = resolved.text(SettingKey.SMTP_HOST, self._env.smtp_host)
        user = resolved.text(SettingKey.SMTP_USER, self._env.smtp_user)
        if not host or not user:
            return None
        password, _ = resolved.secret(SettingKey.SMTP_PASSWORD, self._env.smtp_password.get_secret_value())
        return SmtpConfig(host=host, port=resolved.port(), user=user, password=password, security=resolved.security())

    async def get_bark_config(self) -> BarkConfig | None:
        """当前 Bark 配置；未配置设备 key 时返回 None。"""
        resolved = await self._resolve(BARK_SETTING_KEYS)
        device_key, _ = resolved.secret(SettingKey.BARK_KEY, self._env.bark_key.get_secret_value())
        if not device_key:
            return None
        return BarkConfig(server=resolved.text(SettingKey.BARK_SERVER, self._env.bark_server), device_key=device_key)

    async def get_mail_settings(self) -> MailSettings:
        """当前邮件收件设置。"""
        return (await self._resolve(MAIL_SETTING_KEYS)).mail()

    async def current_recipient(self) -> str | None:
        """当前应发往的收件地址；未配置或已关闭时返回 None。"""
        mail = await self.get_mail_settings()
        if not mail.is_enabled or not mail.mail_to:
            return None
        return mail.mail_to

    async def overview(self) -> SettingsOverview:
        """设置页展示数据（含外观偏好与邮件模板，一次查询读出），不含任何密钥明文。"""
        resolved = await self._resolve(PAGE_SETTING_KEYS)
        env = self._env
        _, llm_key_source = resolved.secret(SettingKey.LLM_API_KEY, env.deepseek_api_key.get_secret_value())
        _, smtp_auth_code_origin = resolved.secret(SettingKey.SMTP_PASSWORD, env.smtp_password.get_secret_value())
        _, bark_key_source = resolved.secret(SettingKey.BARK_KEY, env.bark_key.get_secret_value())
        return SettingsOverview(
            llm_base_url=resolved.text(SettingKey.LLM_BASE_URL, env.deepseek_base_url),
            llm_model=resolved.text(SettingKey.LLM_MODEL, env.deepseek_model),
            llm_daily_budget_usd=resolved.budget(),
            llm_api_key_source=llm_key_source,
            smtp_host=resolved.text(SettingKey.SMTP_HOST, env.smtp_host),
            smtp_port=resolved.port(),
            smtp_security=resolved.security(),
            smtp_user=resolved.text(SettingKey.SMTP_USER, env.smtp_user),
            smtp_auth_code_origin=smtp_auth_code_origin,
            is_smtp_ready=self._smtp_config(resolved) is not None,
            mail=resolved.mail(),
            bark_server=resolved.text(SettingKey.BARK_SERVER, env.bark_server),
            bark_key_source=bark_key_source,
            ui=resolved.ui(),
            mail_template=resolved.text(SettingKey.MAIL_HTML_TEMPLATE, ""),
        )

    async def get_groups_page_settings(self) -> GroupsPageSettings:
        """群分级页要用的外观偏好与每日预算，一次查询读出。"""
        resolved = await self._resolve(GROUPS_PAGE_SETTING_KEYS)
        return GroupsPageSettings(ui=resolved.ui(), daily_budget_usd=resolved.budget())

    async def update_mail_settings(self, mail_to: str, is_enabled: bool) -> None:
        """保存收件设置。

        Args:
            mail_to: 已由 Web 层校验过格式的收件地址，空串表示清空。
            is_enabled: 是否发送邮件。
        """
        await self._save(
            {SettingKey.MAIL_TO: mail_to, SettingKey.MAIL_ENABLED: SETTING_TRUE if is_enabled else SETTING_FALSE},
            {},
        )

    async def get_ui_preferences(self) -> UiPreferences:
        """看板外观偏好；没保存过或存的值无效时用默认值。"""
        return (await self._resolve(UI_SETTING_KEYS)).ui()

    async def update_ui_preferences(self, preferences: UiPreferences) -> None:
        """保存看板外观偏好（已由 Web 层校验为合法枚举值）。"""
        is_showing = preferences.is_calendar_showing_ignored
        await self._save(
            {
                SettingKey.UI_LAYOUT: preferences.layout.value,
                SettingKey.UI_DEFAULT_HOME: preferences.default_home.value,
                SettingKey.CALENDAR_SHOW_IGNORED: SETTING_TRUE if is_showing else SETTING_FALSE,
            },
            {},
        )

    async def update_llm_settings(self, update: LlmSettingsUpdate) -> None:
        """保存模型设置。

        Raises:
            SecretReentryRequiredError: 接口地址换了源而 API Key 留空（旧 Key 不能跟着发往新地址）。
        """
        current = await self._resolve(LLM_SETTING_KEYS)
        current_key, _ = current.secret(SettingKey.LLM_API_KEY, self._env.deepseek_api_key.get_secret_value())
        current_url = current.text(SettingKey.LLM_BASE_URL, self._env.deepseek_base_url)
        _require_reentry(_origin(current_url) != _origin(update.base_url), current_key, update.api_key)
        values = {
            SettingKey.LLM_BASE_URL: update.base_url,
            SettingKey.LLM_MODEL: update.model,
            SettingKey.LLM_DAILY_BUDGET_USD: str(update.daily_budget_usd),
        }
        await self._save(values, {SettingKey.LLM_API_KEY: update.api_key})

    async def update_smtp_settings(self, update: SmtpSettingsUpdate) -> None:
        """保存 SMTP 设置。

        Raises:
            SecretReentryRequiredError: 主机、端口变了或加密方式降为明文，而授权码留空。
        """
        current = await self._resolve(SMTP_SETTING_KEYS)
        current_password, _ = current.secret(SettingKey.SMTP_PASSWORD, self._env.smtp_password.get_secret_value())
        current_host = current.text(SettingKey.SMTP_HOST, self._env.smtp_host)
        is_downgraded = update.security == SmtpSecurity.PLAIN and current.security() != SmtpSecurity.PLAIN
        is_changed = update.host.lower() != current_host.lower() or update.port != current.port() or is_downgraded
        _require_reentry(is_changed, current_password, update.password)
        values = {
            SettingKey.SMTP_HOST: update.host,
            SettingKey.SMTP_PORT: str(update.port),
            SettingKey.SMTP_SECURITY: update.security.value,
            SettingKey.SMTP_USER: update.user,
        }
        await self._save(values, {SettingKey.SMTP_PASSWORD: update.password})

    async def get_mail_template(self) -> str:
        """看板上保存的 HTML 邮件模板；空串表示使用默认模板。"""
        return (await self._resolve({SettingKey.MAIL_HTML_TEMPLATE})).text(SettingKey.MAIL_HTML_TEMPLATE, "")

    async def update_mail_template(self, source: str) -> None:
        """保存 HTML 邮件模板（调用方已校验能渲染），空串表示恢复默认。"""
        await self._save({SettingKey.MAIL_HTML_TEMPLATE: source}, {})

    async def load_llbot_password(self) -> StoredWebuiPassword:
        """库里的 LLBot 管理口令、来历与被拒指纹。

        密文解不开（``SESSION_SECRET`` 换过）时 ``is_unreadable`` 为真、``value`` 为空串；密文原样保留，
        只有用户在看板上重新填写才会覆盖。早期版本没有记录来历的口令按 note-cue 生成处理。
        """
        resolved = await self._resolve(LLBOT_SETTING_KEYS)
        plain, origin = resolved.secret(STORED_LLBOT_PASSWORD_KEY, "")
        rejected = {slot: value for slot, key in LLBOT_REJECTION_KEYS.items() if (value := resolved.text(key, ""))}
        if not plain:
            return StoredWebuiPassword(is_unreadable=origin == SecretSource.UNREADABLE, rejected=rejected)
        marker = resolved.text(SettingKey.LLBOT_WEBUI_PASSWORD_ORIGIN, "")
        is_dashboard = marker == WebuiPasswordSource.DASHBOARD
        source = WebuiPasswordSource.DASHBOARD if is_dashboard else WebuiPasswordSource.GENERATED
        return StoredWebuiPassword(value=plain, source=source, rejected=rejected)

    def fingerprint_llbot_password(self, plain: str) -> str:
        """被拒口令的指纹：以会话密钥为键的 HMAC-SHA256。

        不能直接存 SHA-256(口令)——那正是发给 LLBot 的认证凭据；HMAC 没有会话密钥就既不能认证也不能离线比对。
        """
        key = self._env.session_secret.get_secret_value().encode("utf-8")
        message = WEBUI_PASSWORD_FINGERPRINT_CONTEXT + plain.encode("utf-8")
        return hmac.new(key, message, hashlib.sha256).hexdigest()

    async def save_generated_llbot_password(self, plain: str) -> bool:
        """保存 note-cue 生成的口令（LLBot 尚未设置口令时）；库里已有密文（包括解不开的）时不覆盖，返回 False。"""
        async with self._session_factory() as session:
            existing = await app_setting_dao.get_value(session, STORED_LLBOT_PASSWORD_KEY)
        if existing:
            logger.warning("llbot webui password already stored; generated password discarded")
            return False
        await self._save(
            {SettingKey.LLBOT_WEBUI_PASSWORD_ORIGIN: WebuiPasswordSource.GENERATED.value},
            {STORED_LLBOT_PASSWORD_KEY: SecretUpdate(plain)},
        )
        return True

    async def save_llbot_rejections(self, rejected: Mapping[WebuiPasswordSlot, str]) -> None:
        """覆盖保存各来源位置的被拒口令指纹；位置不在映射里表示清除。"""
        await self._save({key: rejected.get(slot, "") for slot, key in LLBOT_REJECTION_KEYS.items()}, {})

    async def update_llbot_password(self, plain: str) -> None:
        """改用用户在看板上填写的 LLBot 管理口令（覆盖库里原有的，包括解不开的密文）。

        用户重新填写就是要求再试一次，所以同时清除库里口令的被拒记录。
        """
        await self._save(
            {
                SettingKey.LLBOT_WEBUI_PASSWORD_ORIGIN: WebuiPasswordSource.DASHBOARD.value,
                SettingKey.LLBOT_REJECTED_STORED_FINGERPRINT: "",
            },
            {STORED_LLBOT_PASSWORD_KEY: SecretUpdate(plain)},
        )

    async def clear_llbot_password(self) -> None:
        """清除看板保存的口令（包括解不开的密文），改用自动读取的口令文件。"""
        await self._save(
            {SettingKey.LLBOT_WEBUI_PASSWORD_ORIGIN: "", SettingKey.LLBOT_REJECTED_STORED_FINGERPRINT: ""},
            {STORED_LLBOT_PASSWORD_KEY: SecretUpdate(should_clear=True)},
        )

    async def update_bark_settings(self, update: BarkSettingsUpdate) -> None:
        """保存 Bark 设置。

        Raises:
            SecretReentryRequiredError: 服务地址换了源而设备 key 留空。
        """
        current = await self._resolve(BARK_SETTING_KEYS)
        current_key, _ = current.secret(SettingKey.BARK_KEY, self._env.bark_key.get_secret_value())
        current_server = current.text(SettingKey.BARK_SERVER, self._env.bark_server)
        _require_reentry(_origin(current_server) != _origin(update.server), current_key, update.device_key)
        await self._save({SettingKey.BARK_SERVER: update.server}, {SettingKey.BARK_KEY: update.device_key})

    async def get_session_version(self) -> int:
        """当前看板会话版本号。进程内缓存（看板只跑一个进程），首次读库，之后只在递增时更新。"""
        if self._session_version is None:
            resolved = await self._resolve({SettingKey.SESSION_VERSION})
            value = resolved.text(SettingKey.SESSION_VERSION, "")
            self._session_version = int(value) if value.isdigit() else INITIAL_SESSION_VERSION
        return self._session_version

    async def bump_session_version(self) -> int:
        """会话版本号加一并入库，之前签发的所有登录 Cookie 随之失效。返回新的版本号。"""
        version = await self.get_session_version() + 1
        await self._save({SettingKey.SESSION_VERSION: str(version)}, {})
        self._session_version = version
        return version

    async def get_dashboard_password_hash(self) -> str:
        """库里的看板口令哈希；空串表示还没有（仍用 .env 引导）。"""
        async with self._session_factory() as session:
            return await app_setting_dao.get_value(session, SettingKey.DASHBOARD_PASSWORD_HASH) or ""

    async def save_dashboard_password_hash(self, encoded: str, *, is_bootstrap: bool) -> bool:
        """保存看板口令哈希。

        Args:
            encoded: ``password_hasher.hash_password`` 生成的哈希。
            is_bootstrap: 首次用 .env 口令登录时写入；此时库里若已有哈希（并发登录或刚在别处改过口令）则不覆盖。

        Returns:
            是否写入。
        """
        now = now_millis()
        async with self._session_factory() as session:
            if is_bootstrap and await app_setting_dao.get_value(session, SettingKey.DASHBOARD_PASSWORD_HASH):
                return False
            await app_setting_dao.upsert_value(session, SettingKey.DASHBOARD_PASSWORD_HASH, encoded, now)
            await session.commit()
        # 只记录事件，不记录哈希
        logger.info("dashboard password hash stored, bootstrap=%s", is_bootstrap)
        return True

    async def stored_credential_state(self) -> StoredCredentialState:
        """库里是否已有看板口令哈希、日历 token，供启动校验决定是否还需要 .env 里的值。"""
        async with self._session_factory() as session:
            stored = await app_setting_dao.list_values(session, CREDENTIAL_SETTING_KEYS)
        return StoredCredentialState(
            has_password_hash=bool(stored.get(SettingKey.DASHBOARD_PASSWORD_HASH)),
            is_calendar_token_stored=SettingKey.CALENDAR_TOKEN in stored,
        )

    async def get_calendar_feed(self) -> CalendarFeedState:
        """日历订阅当前生效的 token：看板上生成过的优先，否则回落 .env 的 ``CALENDAR_TOKEN``。

        库里的密文解不开（``SESSION_SECRET`` 换过）时按关闭处理，需要在看板上重新生成。
        """
        resolved = await self._resolve({SettingKey.CALENDAR_TOKEN})
        token, source = resolved.secret(SettingKey.CALENDAR_TOKEN, self._env.calendar_token.get_secret_value())
        return CalendarFeedState(token=token, source=source)

    async def regenerate_calendar_token(self) -> None:
        """生成新的日历订阅 token 并加密保存，旧链接（含 .env 里的）立即失效。"""
        token = secrets.token_urlsafe(CALENDAR_TOKEN_BYTES)
        await self._save({}, {SettingKey.CALENDAR_TOKEN: SecretUpdate(token)})

    async def disable_calendar_token(self) -> None:
        """关闭日历订阅：库里存空串，之后也不再回落 .env 的 token。"""
        await self._save({}, {SettingKey.CALENDAR_TOKEN: SecretUpdate(should_clear=True)})

    async def _save(self, values: dict[SettingKey, str], secrets: dict[SettingKey, SecretUpdate]) -> None:
        now = now_millis()
        changed_secrets: list[str] = []
        async with self._session_factory() as session:
            for key, value in values.items():
                await app_setting_dao.upsert_value(session, key, value, now)
            for key, secret in secrets.items():
                if secret.should_clear:
                    await app_setting_dao.upsert_value(session, key, "", now)
                elif secret.value:
                    await app_setting_dao.upsert_value(session, key, self._box.encrypt(secret.value), now)
                else:
                    continue
                changed_secrets.append(key)
            await session.commit()
        # 只记录改了哪些项，不记录任何值
        logger.info("settings updated, keys=%s, secrets_changed=%s", [str(key) for key in values], changed_secrets)

    async def list_recent_mail_logs(self) -> list[NotificationLog]:
        """最近的邮件发送记录，新的在前。"""
        async with self._session_factory() as session:
            return await notification_dao.list_recent_by_channel(session, NotifyChannel.EMAIL, MAIL_LOG_LIMIT)
