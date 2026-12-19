"""QQ 账号密码登录（iPad / iPhone / 鸿蒙 Pad / 鸿蒙手机设备类型）：经 LLBot 发起登录、提交滑块与新设备验证。

QQ 密码只在发起登录的那一次请求里转交给 LLBot：不入库、不记日志、不进异常信息、不回填表单、不进跳转地址。
滑块验证不在本站加载腾讯脚本：页面给出 LLBot 插件自带的中转页链接，用户在新标签页完成后 LLBot 自行轮询结果；
也可以把中转页显示的 ticket 与 randstr 贴回来手动提交。连续输错密码会让 QQ 账号被风控，所以发起登录有频控。
"""

import logging
import math
import time
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import Any
from urllib.parse import quote, urlsplit

from note_cue.consts.llbot_consts import QQ_UIN_PATTERN, QRCODE_DATA_URL_PATTERN
from note_cue.consts.qq_device_consts import (
    CAPTCHA_RELAY_ORIGIN,
    CAPTCHA_RELAY_QUERY_KEY,
    HTTPS_SCHEME,
    MAX_CAPTCHA_FIELD_LENGTH,
    MAX_EXTERNAL_URL_LENGTH,
    MAX_LLBOT_MESSAGE_LENGTH,
    MAX_NEW_DEVICE_QRCODE_LENGTH,
    MAX_NEW_DEVICE_SIG_LENGTH,
    MAX_QQ_PASSWORD_LENGTH,
    PASSWORD_LOGIN_MAX_ATTEMPTS,
    PASSWORD_LOGIN_TRACKED_ACCOUNTS,
    PASSWORD_LOGIN_WINDOW_SECONDS,
    PRINTABLE_VALUE_PATTERN,
    TRUSTED_LINK_HOST_SUFFIX,
    DeviceLoginMethod,
    NtqqLoginMode,
    PasswordLoginPhase,
)
from note_cue.manager.llbot_client import LlbotClient, LlbotError, LlbotRequestError
from note_cue.service.errors import InvalidInputError, ServiceError
from note_cue.service.qq_device_service import login_method_of, parse_login_state
from note_cue.service.sanitizer import mask_id

logger = logging.getLogger(__name__)

GLOBAL_LIMIT_KEY = ""
"""全局频控的键；QQ 号至少 5 位，不会与它冲突。"""


class PasswordLoginNotAllowedError(ServiceError):
    """当前状态不能发起或继续密码登录（已登录、非纯协议、当前设备类型走扫码或读不到状态）。"""


class PasswordLoginRateLimitedError(ServiceError):
    """发起密码登录过于频繁。``retry_after_seconds`` 为最早可以再试的秒数。"""

    def __init__(self, retry_after_seconds: int) -> None:
        super().__init__(f"password login rate limited, retry after {retry_after_seconds}s")
        self.retry_after_seconds = retry_after_seconds


class SlidingWindowLimiter:
    """滑动窗口频控：每个键在 ``window_seconds`` 内最多 ``max_attempts`` 次。跟踪的键数有上限，超出时淘汰最早的。"""

    def __init__(
        self,
        max_attempts: int,
        window_seconds: int,
        capacity: int,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """
        Args:
            max_attempts: 窗口内允许的次数。
            window_seconds: 窗口长度。
            capacity: 最多跟踪的键数。
            clock: 单调时钟，便于测试注入。
        """
        self._max_attempts = max_attempts
        self._window_seconds = window_seconds
        self._capacity = capacity
        self._clock = clock
        self._attempts: OrderedDict[str, deque[float]] = OrderedDict()

    def retry_after(self, key: str) -> int:
        """该键还要等几秒才能再试；0 表示现在就可以。"""
        now = self._clock()
        history = self._attempts.get(key)
        if history is None:
            return 0
        while history and now - history[0] >= self._window_seconds:
            history.popleft()
        if len(history) < self._max_attempts:
            return 0
        return max(1, math.ceil(history[0] + self._window_seconds - now))

    def record(self, key: str) -> None:
        """记一次尝试。"""
        history = self._attempts.pop(key, None) or deque(maxlen=self._max_attempts)
        history.append(self._clock())
        self._attempts[key] = history
        while len(self._attempts) > self._capacity:
            self._attempts.popitem(last=False)


@dataclass(frozen=True, slots=True)
class PasswordLoginView:
    """密码登录进度的展示数据；LLBot 给的内容都已做类型检查、限长与链接白名单。

    Attributes:
        phase: 阶段；LLBot 返回未知阶段时视为空闲。
        message: LLBot 的进度提示。
        error: LLBot 给出的失败原因。
        captcha_relay_url: 滑块中转页链接（在新标签页打开）；不需要滑块时为空串。
        new_device_qrcode: 新设备验证二维码（PNG data URL），用登录过这个号的手机 QQ 扫。
        new_device_link: 新设备验证链接（腾讯域名）。
        is_new_device_manual: LLBot 拿不到二维码，需要手动打开链接并提交验证凭证。
    """

    phase: PasswordLoginPhase = PasswordLoginPhase.IDLE
    message: str = ""
    error: str = ""
    captcha_relay_url: str = ""
    new_device_qrcode: str = ""
    new_device_link: str = ""
    is_new_device_manual: bool = False


def _text(value: object) -> str:
    return value[:MAX_LLBOT_MESSAGE_LENGTH] if isinstance(value, str) else ""


def trusted_link(value: object) -> str:
    """只放行 https 且主机属于 qq.com 的链接，其余返回空串。"""
    if not isinstance(value, str) or not value or len(value) > MAX_EXTERNAL_URL_LENGTH:
        return ""
    try:
        parts = urlsplit(value)
    except ValueError:
        return ""
    host = (parts.hostname or "").lower()
    is_trusted = parts.scheme == HTTPS_SCHEME and host.endswith(TRUSTED_LINK_HOST_SUFFIX)
    return value if is_trusted else ""


def _relay_url(captcha: object) -> str:
    if not isinstance(captcha, dict):
        return ""
    verify_url = trusted_link(captcha.get("url"))
    if not verify_url:
        return ""
    return f"{CAPTCHA_RELAY_ORIGIN}/?{CAPTCHA_RELAY_QUERY_KEY}={quote(verify_url, safe='')}"


def _parse_view(data: dict[str, Any]) -> PasswordLoginView:
    raw_phase = data.get("phase")
    try:
        phase = PasswordLoginPhase(raw_phase) if isinstance(raw_phase, str) else PasswordLoginPhase.IDLE
    except ValueError:
        phase = PasswordLoginPhase.IDLE
    new_device = data.get("newDevice") if isinstance(data.get("newDevice"), dict) else {}
    qrcode = new_device.get("qrPng")
    is_qrcode_valid = (
        isinstance(qrcode, str)
        and len(qrcode) <= MAX_NEW_DEVICE_QRCODE_LENGTH
        and QRCODE_DATA_URL_PATTERN.fullmatch(qrcode) is not None
    )
    link = trusted_link(new_device.get("qrUrl")) or trusted_link(new_device.get("jumpUrl"))
    return PasswordLoginView(
        phase=phase,
        message=_text(data.get("message")),
        error=_text(data.get("error")),
        captcha_relay_url=_relay_url(data.get("captcha")) if phase == PasswordLoginPhase.CAPTCHA else "",
        new_device_qrcode=qrcode if is_qrcode_valid and isinstance(qrcode, str) else "",
        new_device_link=link,
        is_new_device_manual=new_device.get("manualFallback") is True,
    )


def _check_printable(value: str, max_length: int, name: str) -> str:
    value = value.strip()
    if not value or len(value) > max_length or PRINTABLE_VALUE_PATTERN.fullmatch(value) is None:
        raise InvalidInputError(f"invalid {name}")
    return value


class QqPasswordLoginService:
    """QQ 账号密码登录服务。"""

    def __init__(self, client: LlbotClient, limiter: SlidingWindowLimiter | None = None) -> None:
        """
        Args:
            client: LLBot WebUI 客户端（与 QQ 接入共用同一套鉴权）。
            limiter: 发起登录的频控；缺省为每个 QQ 号与全局各自 10 分钟 5 次。
        """
        self._client = client
        self._last_error = ""
        self._limiter = limiter or SlidingWindowLimiter(
            PASSWORD_LOGIN_MAX_ATTEMPTS, PASSWORD_LOGIN_WINDOW_SECONDS, PASSWORD_LOGIN_TRACKED_ACCOUNTS
        )

    async def view(self) -> PasswordLoginView:
        """当前密码登录进度；读不到时按空闲处理。LLBot 直接拒绝请求时的原因也放进 ``error``。"""
        try:
            data = await self._client.get_password_login_state()
        except LlbotError as e:
            logger.info("llbot password login state unavailable: %s", type(e).__name__)
            return PasswordLoginView(error=self._last_error)
        parsed = _parse_view(data)
        return parsed if parsed.error or not self._last_error else replace(parsed, error=self._last_error)

    async def start(self, uin: str, password: str) -> PasswordLoginView:
        """发起账号密码登录。

        Args:
            uin: QQ 号。
            password: QQ 密码，只转交给 LLBot，本方法不保存、不记录它。

        Returns:
            LLBot 返回的登录进度（可能已进入滑块或新设备验证）。

        Raises:
            InvalidInputError: QQ 号或密码格式不对。
            PasswordLoginRateLimitedError: 该号或全局发起过于频繁。
            PasswordLoginNotAllowedError: 已登录、非纯协议或当前设备类型走扫码。
            LlbotError: LLBot 不可达或拒绝，``LlbotRequestError.message`` 为它给出的原因。
        """
        uin = uin.strip()
        if QQ_UIN_PATTERN.fullmatch(uin) is None:
            raise InvalidInputError("invalid qq uin")
        if not password or len(password) > MAX_QQ_PASSWORD_LENGTH:
            raise InvalidInputError("invalid qq password length")
        retry_after = max(self._limiter.retry_after(uin), self._limiter.retry_after(GLOBAL_LIMIT_KEY))
        if retry_after:
            logger.warning("password login rate limited, uin=%s, retry_after=%d", mask_id(uin), retry_after)
            raise PasswordLoginRateLimitedError(retry_after)
        await self._ensure_password_device()
        self._limiter.record(uin)
        self._limiter.record(GLOBAL_LIMIT_KEY)
        logger.info("password login requested, uin=%s", mask_id(uin))
        return await self._forward(self._client.password_login(uin, password))

    async def submit_captcha(self, ticket: str, randstr: str) -> PasswordLoginView:
        """手动提交滑块结果（中转页显示的 ticket 与 randstr）。

        Raises:
            InvalidInputError: 内容为空、过长或含空白。
            LlbotError: LLBot 不可达或拒绝。
        """
        ticket = _check_printable(ticket, MAX_CAPTCHA_FIELD_LENGTH, "captcha ticket")
        randstr = _check_printable(randstr, MAX_CAPTCHA_FIELD_LENGTH, "captcha randstr")
        logger.info("password login captcha submitted")
        return await self._forward(self._client.submit_login_captcha(ticket, randstr))

    async def submit_new_device(self, sig: str) -> PasswordLoginView:
        """手动提交新设备验证凭证。

        Raises:
            InvalidInputError: 内容为空、过长或含空白。
            LlbotError: LLBot 不可达或拒绝。
        """
        sig = _check_printable(sig, MAX_NEW_DEVICE_SIG_LENGTH, "new device sig")
        logger.info("password login new device sig submitted")
        return await self._forward(self._client.submit_new_device_sig(sig))

    async def cancel(self) -> None:
        """取消进行中的密码登录。

        Raises:
            LlbotError: LLBot 不可达或拒绝。
        """
        await self._client.cancel_password_login()
        self._last_error = ""
        logger.info("password login cancelled")

    async def _forward(self, request: Awaitable[dict[str, Any]]) -> PasswordLoginView:
        """调用 LLBot 并记下它拒绝时给出的原因（不含密码：LLBot 的提示只描述失败原因）。"""
        try:
            data = await request
        except LlbotRequestError as e:
            self._last_error = e.message[:MAX_LLBOT_MESSAGE_LENGTH]
            raise
        self._last_error = ""
        return _parse_view(data)

    async def _ensure_password_device(self) -> None:
        try:
            info = await self._client.get_login_info()
        except LlbotError as e:
            raise PasswordLoginNotAllowedError("llbot login info unavailable") from e
        state = parse_login_state(info)
        is_allowed = (
            state is not None
            and state.mode == NtqqLoginMode.DIRECT
            and not state.is_online
            and state.current is not None
            and login_method_of(state.current) == DeviceLoginMethod.PASSWORD
        )
        if not is_allowed:
            raise PasswordLoginNotAllowedError("current device type does not use password login")
