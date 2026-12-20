"""看板可修改的运行设置（存 app_setting 表）。"""

from decimal import Decimal
from enum import StrEnum


class SettingKey(StrEnum):
    """设置项的键。"""

    MAIL_TO = "mail_to"
    MAIL_ENABLED = "mail_enabled"
    LLM_API_KEY = "llm_api_key"
    LLM_BASE_URL = "llm_base_url"
    LLM_MODEL = "llm_model"
    LLM_DAILY_BUDGET_USD = "llm_daily_budget_usd"
    SMTP_HOST = "smtp_host"
    SMTP_PORT = "smtp_port"
    SMTP_SECURITY = "smtp_security"
    SMTP_USER = "smtp_user"
    SMTP_PASSWORD = "smtp_password"  # noqa: S105 -- 设置项的键名，不是口令
    BARK_KEY = "bark_key"
    BARK_SERVER = "bark_server"
    LLBOT_WEBUI_PASSWORD = "llbot_webui_password"  # noqa: S105 -- 设置项的键名，不是口令
    LLBOT_WEBUI_PASSWORD_ORIGIN = "llbot_webui_password_origin"  # noqa: S105 -- 设置项的键名，不是口令
    """库里口令的来历：看板填写或 note-cue 生成。"""
    LLBOT_REJECTED_STORED_FINGERPRINT = "llbot_rejected_stored_fingerprint"
    """库里口令被 LLBot 判错后的指纹（以会话密钥为键的 HMAC），不是口令摘要。"""
    LLBOT_REJECTED_FILE_FINGERPRINT = "llbot_rejected_file_fingerprint"
    """口令文件里的口令被 LLBot 判错后的指纹。"""
    MAIL_HTML_TEMPLATE = "mail_html_template"
    UI_LAYOUT = "ui_layout"
    UI_DEFAULT_HOME = "ui_default_home"
    CALENDAR_SHOW_IGNORED = "calendar_show_ignored"
    SESSION_VERSION = "session_version"
    """看板会话版本号；登出、修改看板口令时递增，之前签发的 Cookie 随之失效。"""
    DASHBOARD_PASSWORD_HASH = "dashboard_password_hash"  # noqa: S105 -- 设置项的键名，不是口令
    """看板口令的 scrypt 哈希（不可逆，不走 SecretBox）；有值后 .env 里的看板口令不再使用。"""
    CALENDAR_TOKEN = "calendar_token"  # noqa: S105 -- 设置项的键名，不是 token
    """日历订阅 token，加密入库；空串表示在看板上关闭了订阅，之后也不再回落 .env。"""


SECRET_SETTING_KEYS = frozenset(
    {
        SettingKey.LLM_API_KEY,
        SettingKey.SMTP_PASSWORD,
        SettingKey.BARK_KEY,
        SettingKey.LLBOT_WEBUI_PASSWORD,
        SettingKey.CALENDAR_TOKEN,
    }
)
"""这些设置项加密后入库，页面上从不回显（日历订阅链接例外：用户要复制它，只在「安全」标签里展示）。"""
UI_SETTING_KEYS = frozenset({SettingKey.UI_LAYOUT, SettingKey.UI_DEFAULT_HOME, SettingKey.CALENDAR_SHOW_IGNORED})
"""读外观偏好只需要这几项，不必把邮件模板和密文一起读出来。"""
LLM_SETTING_KEYS = frozenset(
    {SettingKey.LLM_API_KEY, SettingKey.LLM_BASE_URL, SettingKey.LLM_MODEL, SettingKey.LLM_DAILY_BUDGET_USD}
)
SMTP_SETTING_KEYS = frozenset(
    {
        SettingKey.SMTP_HOST,
        SettingKey.SMTP_PORT,
        SettingKey.SMTP_SECURITY,
        SettingKey.SMTP_USER,
        SettingKey.SMTP_PASSWORD,
    }
)
BARK_SETTING_KEYS = frozenset({SettingKey.BARK_KEY, SettingKey.BARK_SERVER})
MAIL_SETTING_KEYS = frozenset({SettingKey.MAIL_TO, SettingKey.MAIL_ENABLED})
LLBOT_SETTING_KEYS = frozenset(
    {
        SettingKey.LLBOT_WEBUI_PASSWORD,
        SettingKey.LLBOT_WEBUI_PASSWORD_ORIGIN,
        SettingKey.LLBOT_REJECTED_STORED_FINGERPRINT,
        SettingKey.LLBOT_REJECTED_FILE_FINGERPRINT,
    }
)
"""LLBot 管理口令相关的设置项；看板设置页不读、不展示。"""
CREDENTIAL_SETTING_KEYS = frozenset({SettingKey.DASHBOARD_PASSWORD_HASH, SettingKey.CALENDAR_TOKEN})
"""看板口令哈希与日历 token：只在「安全」标签、登录和日历订阅时读取，其他设置页不读。"""
INITIAL_SESSION_VERSION = 0


class SecretSource(StrEnum):
    """密钥类设置当前生效值的来源。"""

    DASHBOARD = "dashboard"
    ENV = "env"
    UNSET = "unset"
    UNREADABLE = "unreadable"
    """库里有值但解不开（通常是 SESSION_SECRET 换过），按未设置处理。"""


SETTING_KEY_LENGTH = 64
MAX_EMAIL_LENGTH = 254
"""RFC 5321 规定的邮箱地址长度上限。"""
MAX_MAIL_TEMPLATE_LENGTH = 65536
MAX_URL_LENGTH = 200
MAX_HOSTNAME_LENGTH = 253
MAX_MODEL_NAME_LENGTH = 64
MAX_SECRET_LENGTH = 512
MAX_DAILY_BUDGET_USD = Decimal("1000")
SETTING_TRUE = "1"
SETTING_FALSE = "0"

SECRET_BOX_SALT = b"note-cue/app_setting/v1"
SECRET_BOX_INFO = b"note-cue settings encryption"
FERNET_KEY_BYTES = 32
