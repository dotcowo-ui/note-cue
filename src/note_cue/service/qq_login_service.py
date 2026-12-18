"""QQ 接入：经 LLBot 完成 Auth Token 录入、扫码登录、快速登录与退出，并汇总成看板可展示的状态。

QQ 号与 Auth Token 都不写进配置文件：Auth Token 由 LLBot 自己保存，登录会话也由 LLBot 持久化。
"""

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from note_cue.consts.llbot_consts import (
    MAX_QRCODE_DATA_URL_LENGTH,
    MAX_QUICK_LOGIN_ACCOUNTS,
    QQ_UIN_PATTERN,
    QRCODE_DATA_URL_PATTERN,
    AuthTokenValidation,
    QqLoginStage,
    WebuiAuthReason,
)
from note_cue.consts.qq_device_consts import (
    MAX_LLBOT_MESSAGE_LENGTH,
    QRCODE_MIN_EXPIRE_SECONDS,
    QRCODE_RETRY_BASE_SECONDS,
    QRCODE_RETRY_MAX_SECONDS,
    QRCODE_STALE_MESSAGE,
    SIGN_REJECTED_HINT_FAILURES,
)
from note_cue.manager.llbot_client import (
    LlbotClient,
    LlbotError,
    LlbotPasswordRejectedError,
    LlbotRequestError,
    LlbotUnreachableError,
)
from note_cue.service.errors import InvalidInputError

logger = logging.getLogger(__name__)

TOKEN_REJECTED_VALIDATIONS = frozenset({AuthTokenValidation.INVALID, AuthTokenValidation.ERROR})


@dataclass(frozen=True, slots=True)
class QuickLoginAccount:
    """登录过、可免扫码登录的账号。``uin`` 只在服务端使用，页面上打码展示。"""

    uin: str
    nick: str


@dataclass(frozen=True, slots=True)
class QqLoginView:
    """QQ 接入页的展示数据。

    Attributes:
        stage: 当前阶段。
        uin: 在线账号的 QQ 号（页面上打码展示）。
        nick: 在线账号的昵称。
        message: LLBot 给出的提示（Token 校验失败原因、登录错误等）。
        is_locked: WebUI 口令因连续错误被 LLBot 锁定。
        qrcode: 登录二维码的 PNG data URL；取不到时为空串。
        qrcode_expire_seconds: 二维码剩余有效秒数。
        quick_accounts: 登录过的账号。
        qrcode_error: 最近一次取码失败时 LLBot 给出的原因。
        is_sign_rejected_suspected: Auth Token 校验通过却连续取不到码，可能是签名服务拒绝。
        is_password_device: 当前设备类型走账号密码登录，不取二维码。
    """

    stage: QqLoginStage
    uin: str = ""
    nick: str = ""
    message: str = ""
    is_locked: bool = False
    qrcode: str = ""
    qrcode_expire_seconds: int = 0
    quick_accounts: tuple[QuickLoginAccount, ...] = field(default_factory=tuple)
    qrcode_error: str = ""
    is_sign_rejected_suspected: bool = False
    is_password_device: bool = False


class QqLoginService:
    """QQ 接入服务。"""

    def __init__(self, client: LlbotClient, clock: Callable[[], float] = time.monotonic) -> None:
        """
        Args:
            client: LLBot WebUI 客户端。
            clock: 单调时钟，用于取码失败退避，便于测试注入。
        """
        self._client = client
        self._clock = clock
        self._qrcode_failures = 0
        self._qrcode_retry_at = 0.0
        self._qrcode_error = ""

    async def current_stage(self) -> QqLoginStage:
        """只取阶段，供页面轮询；不拉二维码。"""
        return (await self.view(should_load_qrcode=False)).stage

    async def view(self, should_load_qrcode: bool = True, is_password_device: bool = False) -> QqLoginView:
        """汇总当前状态；处于待扫码阶段时附带二维码与登录过的账号。

        Args:
            should_load_qrcode: 是否加载二维码与登录过的账号（页面轮询只要阶段，传 False）。
            is_password_device: 当前设备类型走账号密码登录：不取二维码，只加载登录过的账号。
        """
        try:
            status = await self._client.get_auth_token_status()
        except LlbotUnreachableError:
            return QqLoginView(QqLoginStage.UNREACHABLE)
        except LlbotPasswordRejectedError as e:
            return QqLoginView(QqLoginStage.WEBUI_PASSWORD_REJECTED, is_locked=e.reason == WebuiAuthReason.LOCKED)
        except LlbotRequestError as e:
            logger.warning("llbot auth token status failed, status=%d", e.status_code)
            return QqLoginView(QqLoginStage.UNREACHABLE, message=e.message)
        message = str(status.get("loginError") or status.get("message") or "")
        if status.get("online"):
            return await self._online_view()
        validation = status.get("validation")
        if not status.get("hasToken") or validation in TOKEN_REJECTED_VALIDATIONS:
            return QqLoginView(QqLoginStage.NEED_AUTH_TOKEN, message=message)
        if validation != AuthTokenValidation.VALID:
            return QqLoginView(QqLoginStage.CHECKING_AUTH_TOKEN, message=message)
        if not should_load_qrcode:
            return QqLoginView(QqLoginStage.NEED_SCAN, message=message)
        if is_password_device:
            return QqLoginView(
                QqLoginStage.NEED_SCAN,
                message=message,
                quick_accounts=await self._load_quick_accounts(),
                is_password_device=True,
            )
        qrcode, expire_seconds = await self._load_qrcode_with_backoff()
        return QqLoginView(
            QqLoginStage.NEED_SCAN,
            message=message,
            qrcode=qrcode,
            qrcode_expire_seconds=expire_seconds,
            quick_accounts=await self._load_quick_accounts(),
            qrcode_error="" if qrcode else self._qrcode_error,
            is_sign_rejected_suspected=not qrcode and self._qrcode_failures >= SIGN_REJECTED_HINT_FAILURES,
        )

    async def submit_auth_token(self, token: str) -> None:
        """提交 Auth Token。

        Raises:
            LlbotError: LLBot 不可达或拒绝。
        """
        await self._client.set_auth_token(token)
        logger.info("llbot auth token submitted")

    async def refresh_qrcode(self) -> None:
        """要求 LLBot 换一张新的登录二维码（用户手动触发，不受失败退避限制）。

        Raises:
            LlbotError: LLBot 不可达或拉码失败。
        """
        try:
            await self._client.get_login_qrcode(should_refresh=True)
        except LlbotError as e:
            self._record_qrcode_failure(e)
            raise
        self._record_qrcode_success()

    async def quick_login(self, index: int) -> None:
        """用第 ``index`` 个登录过的账号免扫码登录。

        Raises:
            InvalidInputError: 序号超出范围。
            LlbotError: LLBot 不可达或登录失败。
        """
        accounts = await self._load_quick_accounts()
        if not 0 <= index < len(accounts):
            raise InvalidInputError(f"quick login index out of range: {index}")
        await self._client.quick_login(accounts[index].uin)
        logger.info("llbot quick login requested, index=%d", index)

    async def logout(self) -> None:
        """退出当前账号，之后可以扫码登录其他账号。

        Raises:
            LlbotError: LLBot 不可达或退出失败。
        """
        await self._client.logout()
        logger.info("llbot logout requested")

    async def _online_view(self) -> QqLoginView:
        try:
            info = await self._client.get_login_info()
        except LlbotError as e:
            logger.warning("llbot login info failed: %s", type(e).__name__)
            return QqLoginView(QqLoginStage.ONLINE)
        uin = str(info.get("uin") or "")
        return QqLoginView(
            QqLoginStage.ONLINE, uin=uin if QQ_UIN_PATTERN.fullmatch(uin) else "", nick=str(info.get("nick") or "")
        )

    async def _load_qrcode_with_backoff(self) -> tuple[str, int]:
        """页面加载时取码；上次失败后的退避期内不再请求 LLBot，避免失败时被反复重载放大成高频请求。"""
        if self._clock() < self._qrcode_retry_at:
            return "", 0
        try:
            data = await self._client.get_login_qrcode(False)
        except LlbotError as e:
            self._record_qrcode_failure(e)
            return "", 0
        image = str(data.get("pngBase64QrcodeData") or "")
        is_valid = len(image) <= MAX_QRCODE_DATA_URL_LENGTH and QRCODE_DATA_URL_PATTERN.fullmatch(image) is not None
        if not is_valid:
            logger.warning("llbot returned an unexpected qrcode payload, length=%d", len(image))
            return "", 0
        expire = data.get("expireTime")
        expire_seconds = expire if isinstance(expire, int) and not isinstance(expire, bool) and expire > 0 else 0
        if 0 < expire_seconds < QRCODE_MIN_EXPIRE_SECONDS:
            self._record_qrcode_failure(None)
            return "", 0
        self._record_qrcode_success()
        return image, expire_seconds

    def _record_qrcode_failure(self, error: LlbotError | None) -> None:
        self._qrcode_failures += 1
        backoff = QRCODE_RETRY_BASE_SECONDS * 2 ** (self._qrcode_failures - 1)
        self._qrcode_retry_at = self._clock() + min(backoff, QRCODE_RETRY_MAX_SECONDS)
        if error is None:
            self._qrcode_error = QRCODE_STALE_MESSAGE
        else:
            message = error.message if isinstance(error, LlbotRequestError) else ""
            self._qrcode_error = message[:MAX_LLBOT_MESSAGE_LENGTH]
        logger.warning(
            "llbot login qrcode unavailable: %s, failures=%d",
            type(error).__name__ if error else "stale",
            self._qrcode_failures,
        )

    def _record_qrcode_success(self) -> None:
        self._qrcode_failures = 0
        self._qrcode_retry_at = 0.0
        self._qrcode_error = ""

    async def _load_quick_accounts(self) -> tuple[QuickLoginAccount, ...]:
        try:
            data = await self._client.get_quick_login_list()
        except LlbotError as e:
            logger.info("llbot quick login list unavailable: %s", type(e).__name__)
            return ()
        raw = data.get("LocalLoginInfoList")
        if not isinstance(raw, list):
            return ()
        accounts = [
            QuickLoginAccount(str(entry.get("uin")), str(entry.get("nickName") or ""))
            for entry in raw[:MAX_QUICK_LOGIN_ACCOUNTS]
            if isinstance(entry, dict) and QQ_UIN_PATTERN.fullmatch(str(entry.get("uin") or ""))
        ]
        return tuple(accounts)
