"""QQ 登录设备类型（LLBot NTQQ 协议插件的 ``protocol`` 设置）相关常量。

取值与接口在 linyuchen/llbot:9.0.13 与 @luckylillia-dev/plugin-nt-protocol 1.1.9 的源码中核对（2026-12-18）：
插件配置 schema 见 ``createNTProtocolSchema``，可扫码的协议见 ``supportsQrLogin``，
签名服务允许的协议见 ``GET /api/direct/supported-protocols``，插件配置读写见核心的 ``/api/plugins`` 路由。
"""

import re
from enum import StrEnum

from note_cue.consts.llbot_consts import QqLoginStage

NT_PROTOCOL_PACKAGE = "@luckylillia-dev/plugin-nt-protocol"
PLUGINS_PATH = "/plugins"
PLUGIN_SCHEMA_PATH = "/plugins/{plugin_id}/schema"
PLUGIN_CONFIG_PATH = "/plugins/{plugin_id}/config"
SUPPORTED_PROTOCOLS_PATH = "/direct/supported-protocols"
PROTOCOL_CONFIG_KEY = "protocol"
HTTP_CONFLICT = 409

PLUGIN_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,64}")
"""插件 id 会拼进请求路径：只接受字母、数字、下划线与连字符，防止路径穿越。"""
MAX_PLUGINS = 200
MAX_PLUGIN_NAME_LENGTH = 214
"""npm 包名长度上限。"""
MAX_PLUGIN_REV_LENGTH = 128
MAX_PLUGIN_CONFIG_BYTES = 16_384
"""带回给 LLBot 的插件配置（JSON 序列化后）大小上限。"""
MAX_SUPPORTED_PROTOCOLS = 32
MAX_PROTOCOL_VALUE_LENGTH = 32


class NtqqProtocol(StrEnum):
    """纯协议模式下模拟的 QQ 客户端类型。"""

    LINUX = "linux"
    MACOS = "macos"
    WINDOWS = "windows"
    WATCH = "watch"
    IPAD = "ipad"
    IPHONE = "iphone"
    HARMONY_PAD = "harmonypad"
    HARMONY = "harmony"


class NtqqLoginMode(StrEnum):
    """NTQQ 协议插件的登录方式：纯协议，或桥接官方 QQ 客户端（后者忽略设备类型）。"""

    DIRECT = "direct"
    NATIVE = "native"


class SupportedProtocolsSource(StrEnum):
    """``supported-protocols`` 结果的来源；只有 ``sign-server`` 时协议列表可信。"""

    SIGN_SERVER = "sign-server"
    NO_TOKEN = "no-token"
    UNAUTHORIZED = "unauthorized"
    ERROR = "error"


class DeviceUnavailableReason(StrEnum):
    """某个设备类型在页面上不可选的原因。"""

    TOKEN_UNSUPPORTED = "token_unsupported"


class DeviceLoginMethod(StrEnum):
    """设备类型决定的登录方式。"""

    QR = "qr"
    PASSWORD = "password"


QR_LOGIN_PROTOCOLS = frozenset({NtqqProtocol.LINUX, NtqqProtocol.MACOS, NtqqProtocol.WINDOWS, NtqqProtocol.WATCH})
"""能扫码登录的类型；其余只能账号密码登录（插件 ``supportsQrLogin``）。"""
PHONE_KICK_PROTOCOLS = frozenset({NtqqProtocol.IPHONE, NtqqProtocol.HARMONY})
"""上游标注「会与手机 QQ 互踢」的类型。"""

PROTOCOL_LABELS: dict[NtqqProtocol, str] = {
    NtqqProtocol.LINUX: "Linux 电脑",
    NtqqProtocol.MACOS: "macOS 电脑",
    NtqqProtocol.WINDOWS: "Windows 电脑",
    NtqqProtocol.WATCH: "Android 手表",
    NtqqProtocol.IPAD: "iPad",
    NtqqProtocol.IPHONE: "iPhone",
    NtqqProtocol.HARMONY_PAD: "鸿蒙 Pad",
    NtqqProtocol.HARMONY: "鸿蒙手机",
}


class QqDeviceNotice(StrEnum):
    """切换设备类型后的提示（经查询参数 ``device_notice`` 传递，取值走白名单）。"""

    CHANGED = "changed"
    UNCHANGED = "unchanged"
    CONFIRM_REQUIRED = "confirm_required"
    INVALID = "invalid"
    ONLINE = "online"
    NOT_DIRECT = "not_direct"
    TOKEN_UNSUPPORTED = "token_unsupported"
    CONFLICT = "conflict"
    LLBOT_FAILED = "llbot_failed"


DEVICE_NOTICE_QUERY_KEY = "device_notice"
DEVICE_CHANGE_PATH = "/qq/device"
DEVICE_CONFIRM_VALUE = "yes"
DEVICE_HIDDEN_STAGES = frozenset(
    {
        QqLoginStage.UNREACHABLE,
        QqLoginStage.WEBUI_PASSWORD_REJECTED,
        QqLoginStage.WEBUI_PASSWORD_REQUIRED,
        QqLoginStage.WEBUI_LOCKED,
    }
)
"""这些阶段下不读取、不展示设备类型（LLBot 不可用）。"""

# ---------------- 账号密码登录（iPad / iPhone / 鸿蒙 Pad / 鸿蒙手机） ----------------
# 接口见插件 createLoginRoutes：密码以明文字段 ``password`` 提交，LLBot 在内存里取 MD5 后参与登录，不落盘。
LOGIN_STATE_PATH = "/login-state"
PASSWORD_LOGIN_PATH = "/password-login"
LOGIN_CAPTCHA_PATH = "/login-captcha"
LOGIN_NEW_DEVICE_PATH = "/login-new-device"
LOGIN_CANCEL_PATH = "/login-cancel"

PASSWORD_LOGIN_ROUTE = "/qq/password-login"
PASSWORD_CAPTCHA_ROUTE = "/qq/password-login/captcha"
PASSWORD_NEW_DEVICE_ROUTE = "/qq/password-login/new-device"
PASSWORD_CANCEL_ROUTE = "/qq/password-login/cancel"

MAX_QQ_PASSWORD_LENGTH = 64
MAX_CAPTCHA_FIELD_LENGTH = 2048
MAX_NEW_DEVICE_SIG_LENGTH = 2048
MAX_LLBOT_MESSAGE_LENGTH = 200
MAX_EXTERNAL_URL_LENGTH = 2048
MAX_NEW_DEVICE_QRCODE_LENGTH = 200_000
PRINTABLE_VALUE_PATTERN = re.compile(r"[\x21-\x7e]+")
"""ticket、randstr、新设备凭证：可见 ASCII，不含空白与换行。"""

PASSWORD_LOGIN_MAX_ATTEMPTS = 5
PASSWORD_LOGIN_WINDOW_SECONDS = 600
"""同一 QQ 号、以及全局，各自在这段时间内最多发起几次密码登录；连续输错密码会让 QQ 账号被风控。"""
PASSWORD_LOGIN_TRACKED_ACCOUNTS = 64

CAPTCHA_RELAY_ORIGIN = "https://captcha.luckylillia.com"
"""LLBot 插件自带的滑块中转页（``buildCaptchaRelayUrl``）：在新标签页完成滑块后，LLBot 自己轮询结果并继续登录。"""
CAPTCHA_RELAY_QUERY_KEY = "verify_url"
TRUSTED_LINK_HOST_SUFFIX = ".qq.com"
"""LLBot 给出的腾讯验证链接只接受 https 且主机属于 qq.com，其他一律不展示。"""
HTTPS_SCHEME = "https"


class PasswordLoginPhase(StrEnum):
    """LLBot 账号密码登录状态机的阶段（``getPasswordLoginState().phase``）。"""

    IDLE = "idle"
    LOGGING_IN = "logging_in"
    CAPTCHA = "captcha"
    NEW_DEVICE_QR = "new_device_qr"
    ONLINE = "online"
    ERROR = "error"


ACTIVE_PASSWORD_PHASES = frozenset(
    {PasswordLoginPhase.LOGGING_IN, PasswordLoginPhase.CAPTCHA, PasswordLoginPhase.NEW_DEVICE_QR}
)


class PasswordLoginNotice(StrEnum):
    """密码登录各步骤后的提示（经查询参数 ``password_notice`` 传递，取值走白名单）。"""

    SUBMITTED = "submitted"
    CAPTCHA_SUBMITTED = "captcha_submitted"
    NEW_DEVICE_SUBMITTED = "new_device_submitted"
    CANCELLED = "cancelled"
    INVALID = "invalid"
    RATE_LIMITED = "rate_limited"
    NOT_ALLOWED = "not_allowed"
    LLBOT_FAILED = "llbot_failed"


PASSWORD_NOTICE_QUERY_KEY = "password_notice"
RETRY_AFTER_QUERY_KEY = "retry_after"

# ---------------- 扫码二维码取不到时的退避 ----------------
QRCODE_RETRY_BASE_SECONDS = 10
QRCODE_RETRY_MAX_SECONDS = 300
"""取码失败后，页面自动加载在这段时间内不再向 LLBot 取码（指数退避）；用户点「换一张」不受限制。"""
QRCODE_MIN_EXPIRE_SECONDS = 5
"""LLBot 在缓存的码已过期时仍返回剩余 1 秒；剩余不足这个数的码当作取码失败，避免页面每秒重载。"""
SIGN_REJECTED_HINT_FAILURES = 2
"""Auth Token 校验通过但连续这么多次取不到码时，提示可能是签名服务拒绝。"""
QRCODE_STALE_MESSAGE = "LLBot 给出的二维码已经过期，也没能换到新的"

PASSWORD_STATUS_ROUTE = "/qq/password-login/status"
MAX_UIN_FIELD_LENGTH = 16
