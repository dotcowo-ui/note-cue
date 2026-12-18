"""QQ 接入：经 LLBot 完成 Auth Token 录入、扫码登录、快速登录与退出，并汇总成看板可展示的状态。

QQ 号与 Auth Token 都不写进配置文件：Auth Token 由 LLBot 自己保存，登录会话也由 LLBot 持久化。
"""

import logging
from dataclasses import dataclass, field, replace

from note_cue.consts.llbot_consts import (
    MAX_QRCODE_DATA_URL_LENGTH,
    MAX_QUICK_LOGIN_ACCOUNTS,
    QQ_UIN_PATTERN,
    QRCODE_DATA_URL_PATTERN,
    AuthTokenValidation,
    QqLoginStage,
    WebuiPasswordSource,
)
from note_cue.manager.llbot_client import (
    LlbotClient,
    LlbotError,
    LlbotLockedError,
    LlbotPasswordRejectedError,
    LlbotPasswordRequiredError,
    LlbotRequestError,
    LlbotUnreachableError,
    WebuiPasswordStatus,
)
from note_cue.service.errors import InvalidInputError

logger = logging.getLogger(__name__)

TOKEN_REJECTED_VALIDATIONS = frozenset({AuthTokenValidation.INVALID, AuthTokenValidation.ERROR})
MAX_LLBOT_MESSAGE_LENGTH = 200
"""LLBot 返回的提示在页面上最多显示这么多字符。"""


class ReplaceConfirmationRequiredError(InvalidInputError):
    """已登录时更换 Auth Token 需要先勾选确认。"""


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
        message: LLBot 给出的提示（Token 校验失败原因、登录错误等），已限长。
        locked_minutes: 管理接口被 LLBot 锁定时的剩余分钟数；没锁定为 0。
        password: 管理口令的来源与状态（「LLBot 管理口令」卡片）。
        has_auth_token: LLBot 里已有 Auth Token（连得上 LLBot 时才有意义）。
        token_validation: LLBot 对 Auth Token 的校验状态；取不到时为空串。
        qrcode: 登录二维码的 PNG data URL；取不到时为空串。
        qrcode_expire_seconds: 二维码剩余有效秒数。
        quick_accounts: 登录过的账号。
    """

    stage: QqLoginStage
    uin: str = ""
    nick: str = ""
    message: str = ""
    locked_minutes: int = 0
    password: WebuiPasswordStatus = field(default_factory=lambda: WebuiPasswordStatus(WebuiPasswordSource.UNSET))
    has_auth_token: bool = False
    token_validation: str = ""
    qrcode: str = ""
    qrcode_expire_seconds: int = 0
    quick_accounts: tuple[QuickLoginAccount, ...] = field(default_factory=tuple)


class QqLoginService:
    """QQ 接入服务。"""

    def __init__(self, client: LlbotClient) -> None:
        """
        Args:
            client: LLBot WebUI 客户端。
        """
        self._client = client

    async def current_stage(self) -> QqLoginStage:
        """只取阶段，供页面轮询；不拉二维码。"""
        return (await self._stage_view(should_load_qrcode=False)).stage

    async def view(self, should_load_qrcode: bool = True) -> QqLoginView:
        """汇总当前状态并附上管理口令卡片的数据；处于待扫码阶段时附带二维码与登录过的账号。"""
        stage_view = await self._stage_view(should_load_qrcode)
        return replace(stage_view, password=await self._client.password_status())

    async def _stage_view(self, should_load_qrcode: bool) -> QqLoginView:
        try:
            status = await self._client.get_auth_token_status()
        except LlbotUnreachableError:
            return QqLoginView(QqLoginStage.UNREACHABLE)
        except LlbotLockedError as e:
            return QqLoginView(QqLoginStage.WEBUI_LOCKED, locked_minutes=e.remaining_minutes)
        except LlbotPasswordRequiredError:
            return QqLoginView(QqLoginStage.WEBUI_PASSWORD_REQUIRED)
        except LlbotPasswordRejectedError:
            return QqLoginView(QqLoginStage.WEBUI_PASSWORD_REJECTED)
        except LlbotRequestError as e:
            logger.warning("llbot auth token status failed, status=%d", e.status_code)
            return QqLoginView(QqLoginStage.UNREACHABLE, message=e.message)
        message = str(status.get("loginError") or status.get("message") or "")[:MAX_LLBOT_MESSAGE_LENGTH]
        validation = str(status.get("validation") or "")
        token = {"has_auth_token": bool(status.get("hasToken")), "token_validation": validation}
        if status.get("online"):
            return replace(await self._online_view(), **token)
        if not status.get("hasToken") or validation in TOKEN_REJECTED_VALIDATIONS:
            return QqLoginView(QqLoginStage.NEED_AUTH_TOKEN, message=message, **token)
        if validation != AuthTokenValidation.VALID:
            return QqLoginView(QqLoginStage.CHECKING_AUTH_TOKEN, message=message, **token)
        if not should_load_qrcode:
            return QqLoginView(QqLoginStage.NEED_SCAN, message=message, **token)
        qrcode, expire_seconds = await self._load_qrcode(should_refresh=False)
        return QqLoginView(
            QqLoginStage.NEED_SCAN,
            message=message,
            qrcode=qrcode,
            qrcode_expire_seconds=expire_seconds,
            quick_accounts=await self._load_quick_accounts(),
            **token,
        )

    async def submit_auth_token(self, token: str, is_replace_confirmed: bool = False) -> None:
        """提交（或更换）Auth Token。

        LLBot 收到后保存并重新校验；已登录时不会断开当前登录，新 Token 在下次登录或断线重连时才用上。
        为防误操作，已登录时必须勾选确认。

        Args:
            token: Auth Token（只交给 LLBot，note-cue 不保存、不记日志）。
            is_replace_confirmed: 用户已勾选「确认更换」。

        Raises:
            ReplaceConfirmationRequiredError: 已登录而没有勾选确认。
            LlbotError: LLBot 不可达或拒绝。
        """
        if not is_replace_confirmed:
            status = await self._client.get_auth_token_status()
            if status.get("online"):
                raise ReplaceConfirmationRequiredError("auth token replacement while online needs confirmation")
        await self._client.set_auth_token(token)
        logger.info("llbot auth token submitted")

    async def refresh_qrcode(self) -> None:
        """要求 LLBot 换一张新的登录二维码。

        Raises:
            LlbotError: LLBot 不可达或拉码失败。
        """
        await self._client.get_login_qrcode(should_refresh=True)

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

    async def _load_qrcode(self, should_refresh: bool) -> tuple[str, int]:
        try:
            data = await self._client.get_login_qrcode(should_refresh)
        except LlbotError as e:
            logger.warning("llbot login qrcode failed: %s", type(e).__name__)
            return "", 0
        image = str(data.get("pngBase64QrcodeData") or "")
        is_valid = len(image) <= MAX_QRCODE_DATA_URL_LENGTH and QRCODE_DATA_URL_PATTERN.fullmatch(image) is not None
        if not is_valid:
            logger.warning("llbot returned an unexpected qrcode payload, length=%d", len(image))
            return "", 0
        expire = data.get("expireTime")
        return image, expire if isinstance(expire, int) and expire > 0 else 0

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
