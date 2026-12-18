"""LuckyLilliaBot（LLBot）WebUI 接口客户端：Auth Token 录入、扫码登录、快速登录与退出。

WebUI 口令由 note-cue 保管（加密存库），首次连接到尚未设置口令的 LLBot 时由本客户端设置；
同一个口令被拒绝后不再重试，避免触发 LLBot 的连续错误锁定。
"""

import hashlib
import logging
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from note_cue.consts.llbot_consts import (
    AUTH_TOKEN_PATH,
    AUTH_TOKEN_STATUS_PATH,
    INSTANCE_API_PREFIX,
    LLBOT_HTTP_TIMEOUT_SECONDS,
    LOGIN_INFO_PATH,
    LOGIN_QRCODE_PATH,
    LOGOUT_PATH,
    QRCODE_REFRESH_ON,
    QRCODE_REFRESH_PARAM,
    QUICK_LOGIN_LIST_PATH,
    QUICK_LOGIN_PATH,
    SET_PASSWORD_PATH,
    WEBUI_AUTH_REASON_HEADER,
    WEBUI_TOKEN_HEADER,
    WebuiAuthReason,
)
from note_cue.consts.qq_device_consts import (
    LOGIN_CANCEL_PATH,
    LOGIN_CAPTCHA_PATH,
    LOGIN_NEW_DEVICE_PATH,
    LOGIN_STATE_PATH,
    PASSWORD_LOGIN_PATH,
    PLUGIN_CONFIG_PATH,
    PLUGIN_SCHEMA_PATH,
    PLUGINS_PATH,
    SUPPORTED_PROTOCOLS_PATH,
)

logger = logging.getLogger(__name__)

PasswordProvider = Callable[[], Awaitable[str]]
MAX_ERROR_MESSAGE_LENGTH = 200


class LlbotError(Exception):
    """LLBot 接口调用失败的基类。"""


class LlbotUnreachableError(LlbotError):
    """连不上 LLBot WebUI。"""


class LlbotPasswordRejectedError(LlbotError):
    """LLBot 拒绝了 note-cue 保管的 WebUI 口令（口令不一致或已被锁定）。"""

    def __init__(self, reason: str) -> None:
        super().__init__(f"llbot webui password rejected, reason={reason}")
        self.reason = reason


class LlbotRequestError(LlbotError):
    """LLBot 处理请求失败；``message`` 为 LLBot 返回的提示，可展示给用户。"""

    def __init__(self, message: str, status_code: int) -> None:
        super().__init__(f"llbot request failed, status={status_code}")
        self.message = message[:MAX_ERROR_MESSAGE_LENGTH]
        self.status_code = status_code


def hash_webui_password(password: str) -> str:
    """LLBot 约定的口令摘要：SHA-256 十六进制。"""
    return hashlib.sha256(password.encode("utf-8")).hexdigest()


class LlbotClient:
    """LLBot WebUI 接口客户端。"""

    def __init__(
        self,
        base_url: str,
        instance: str,
        password: PasswordProvider,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        """
        Args:
            base_url: WebUI 地址，如 ``http://llbot:3080``。
            instance: LLBot 实例名。
            password: 返回 note-cue 保管的 WebUI 口令（每次调用现取，看板上修改后立即生效）。
            client: 可注入的 HTTP 客户端，便于测试。
        """
        self._base_url = base_url.rstrip("/")
        self._instance_prefix = INSTANCE_API_PREFIX.format(instance=instance)
        self._password = password
        self._client = client or httpx.AsyncClient(timeout=LLBOT_HTTP_TIMEOUT_SECONDS)
        self._rejected_digest: str | None = None

    async def get_auth_token_status(self) -> dict[str, Any]:
        """Auth Token 与在线状态：``online``、``hasToken``、``validation``、``message``、``loginError``。"""
        return await self._call("GET", AUTH_TOKEN_STATUS_PATH)

    async def set_auth_token(self, token: str) -> None:
        """提交 Auth Token；LLBot 保存后异步校验，校验通过即可扫码。"""
        await self._call("POST", AUTH_TOKEN_PATH, json={"token": token})

    async def get_login_info(self) -> dict[str, Any]:
        """当前账号：``uin``、``nick``、``online`` 等。"""
        return await self._call("GET", LOGIN_INFO_PATH)

    async def get_login_qrcode(self, should_refresh: bool = False) -> dict[str, Any]:
        """登录二维码：``pngBase64QrcodeData``（data URL）、``expireTime``（秒）。"""
        params = {QRCODE_REFRESH_PARAM: QRCODE_REFRESH_ON} if should_refresh else None
        return await self._call("GET", LOGIN_QRCODE_PATH, params=params)

    async def get_quick_login_list(self) -> dict[str, Any]:
        """登录过的账号：``LocalLoginInfoList`` 列表，元素含 ``uin``、``nickName``。"""
        return await self._call("GET", QUICK_LOGIN_LIST_PATH)

    async def quick_login(self, uin: str) -> None:
        """用登录过的账号免扫码登录。"""
        await self._call("POST", QUICK_LOGIN_PATH, json={"uin": uin})

    async def logout(self) -> None:
        """退出当前账号。"""
        await self._call("POST", LOGOUT_PATH)

    async def get_supported_protocols(self) -> dict[str, Any]:
        """签名服务允许当前 Auth Token 使用的纯协议：``protocols``、``quas``、``source``。"""
        return await self._call("GET", SUPPORTED_PROTOCOLS_PATH)

    async def list_plugins(self) -> list[Any]:
        """已安装的插件列表，元素含 ``id``、``name`` 等；内容不可信，由调用方检查。"""
        data = await self._call_data("GET", PLUGINS_PATH)
        return data if isinstance(data, list) else []

    async def get_plugin_schema(self, plugin_id: str) -> dict[str, Any]:
        """插件配置：``effective``（含默认值的生效配置）与 ``rev``（乐观锁版本）。

        Args:
            plugin_id: 插件 id，调用方须先按 ``PLUGIN_ID_PATTERN`` 校验。
        """
        return await self._call("GET", PLUGIN_SCHEMA_PATH.format(plugin_id=plugin_id))

    async def update_plugin_config(self, plugin_id: str, config: dict[str, Any], if_rev: str | int) -> None:
        """整体写入插件配置；``if_rev`` 与 LLBot 当前版本不一致时 LLBot 返回 409。

        Args:
            plugin_id: 插件 id，调用方须先按 ``PLUGIN_ID_PATTERN`` 校验。
            config: 完整配置。
            if_rev: 读取配置时拿到的 ``rev``。

        Raises:
            LlbotRequestError: LLBot 拒绝，冲突时 ``status_code`` 为 409。
        """
        await self._call(
            "PUT", PLUGIN_CONFIG_PATH.format(plugin_id=plugin_id), json={"config": config, "ifRev": if_rev}
        )

    async def get_password_login_state(self) -> dict[str, Any]:
        """账号密码登录的进度：``phase``、``message``、``error``、``captcha``、``newDevice`` 等。"""
        return await self._call("GET", LOGIN_STATE_PATH)

    async def password_login(self, uin: str, password: str) -> dict[str, Any]:
        """发起账号密码登录，返回登录进度。密码只放在这一次请求体里，不记日志、不进异常信息。

        Raises:
            LlbotRequestError: LLBot 拒绝，``message`` 为它给出的原因。
        """
        return await self._call("POST", PASSWORD_LOGIN_PATH, json={"uin": uin, "password": password})

    async def submit_login_captcha(self, ticket: str, randstr: str) -> dict[str, Any]:
        """提交滑块验证结果；sid 由 LLBot 沿用本次登录流程里记下的值。"""
        return await self._call("POST", LOGIN_CAPTCHA_PATH, json={"ticket": ticket, "randstr": randstr})

    async def submit_new_device_sig(self, sig: str) -> dict[str, Any]:
        """手动提交新设备验证凭证（``deviceCheckSucceedSig``）。"""
        return await self._call("POST", LOGIN_NEW_DEVICE_PATH, json={"sig": sig})

    async def cancel_password_login(self) -> None:
        """取消进行中的账号密码登录。"""
        await self._call("POST", LOGIN_CANCEL_PATH)

    async def close(self) -> None:
        """关闭 HTTP 客户端。"""
        await self._client.aclose()

    async def _call(
        self, method: str, path: str, *, json: dict[str, Any] | None = None, params: dict[str, str] | None = None
    ) -> dict[str, Any]:
        data = await self._call_data(method, path, json=json, params=params)
        return data if isinstance(data, dict) else {}

    async def _call_data(
        self, method: str, path: str, *, json: dict[str, Any] | None = None, params: dict[str, str] | None = None
    ) -> Any:
        """带鉴权调用 LLBot 并返回响应里原样的 ``data``（类型不可信，由调用方检查）。"""
        password = await self._password()
        digest = hash_webui_password(password)
        if digest == self._rejected_digest:
            raise LlbotPasswordRejectedError(WebuiAuthReason.INVALID)
        url = self._base_url + self._instance_prefix + path
        response = await self._send(method, url, digest, json=json, params=params)
        if response.headers.get(WEBUI_AUTH_REASON_HEADER) == WebuiAuthReason.UNSET:
            await self._set_password(password)
            response = await self._send(method, url, digest, json=json, params=params)
        reason = response.headers.get(WEBUI_AUTH_REASON_HEADER)
        if reason:
            if reason != WebuiAuthReason.LOCKED:
                self._rejected_digest = digest
            logger.warning("llbot rejected webui password, reason=%s", reason)
            raise LlbotPasswordRejectedError(reason)
        return self._unwrap(response)

    async def _send(
        self,
        method: str,
        url: str,
        digest: str,
        *,
        json: dict[str, Any] | None = None,
        params: dict[str, str] | None = None,
    ) -> httpx.Response:
        try:
            return await self._client.request(
                method, url, headers={WEBUI_TOKEN_HEADER: digest}, json=json, params=params
            )
        except httpx.HTTPError as e:
            raise LlbotUnreachableError(f"llbot request failed: {type(e).__name__}") from e

    async def _set_password(self, password: str) -> None:
        """LLBot 尚未设置 WebUI 口令时，设为 note-cue 保管的口令（只在未设置时被接受）。"""
        try:
            response = await self._client.post(self._base_url + SET_PASSWORD_PATH, json={"token": password})
        except httpx.HTTPError as e:
            raise LlbotUnreachableError(f"llbot set password failed: {type(e).__name__}") from e
        self._unwrap(response)
        logger.info("llbot webui password initialized by note-cue")

    @staticmethod
    def _unwrap(response: httpx.Response) -> Any:
        try:
            body = response.json()
        except ValueError as e:
            raise LlbotRequestError("", response.status_code) from e
        if not isinstance(body, dict) or not body.get("success"):
            message = body.get("message") if isinstance(body, dict) else ""
            raise LlbotRequestError(str(message or ""), response.status_code)
        return body.get("data")
