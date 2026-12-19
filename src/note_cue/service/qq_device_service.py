"""QQ 登录设备类型：读取并切换 LLBot NTQQ 协议插件的 ``protocol`` 设置。

以 LLBot 的插件配置为唯一来源，note-cue 不另存一份。只允许在未登录、纯协议模式下切换到能扫码且当前
Auth Token 允许的类型；切换只改 ``protocol``，其余配置原样带回。LLBot 返回的内容一律当不可信数据检查。
"""

import json
import logging
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from note_cue.consts.qq_device_consts import (
    HTTP_CONFLICT,
    MAX_PLUGIN_CONFIG_BYTES,
    MAX_PLUGIN_NAME_LENGTH,
    MAX_PLUGIN_REV_LENGTH,
    MAX_PLUGINS,
    MAX_PROTOCOL_VALUE_LENGTH,
    MAX_SUPPORTED_PROTOCOLS,
    NT_PROTOCOL_PACKAGE,
    PLUGIN_ID_PATTERN,
    PROTOCOL_CONFIG_KEY,
    PROTOCOL_LABELS,
    QR_LOGIN_PROTOCOLS,
    DeviceLoginMethod,
    DeviceUnavailableReason,
    NtqqLoginMode,
    NtqqProtocol,
    SupportedProtocolsSource,
)
from note_cue.manager.llbot_client import LlbotClient, LlbotError, LlbotRequestError
from note_cue.service.errors import ServiceError

logger = logging.getLogger(__name__)

UNKNOWN_PROTOCOL_LABEL = "未知"


class DeviceChangeRefusal(StrEnum):
    """拒绝切换设备类型的原因。"""

    STATE_UNKNOWN = "state_unknown"
    NOT_DIRECT = "not_direct"
    ONLINE = "online"
    TOKEN_UNSUPPORTED = "token_unsupported"  # noqa: S105 -- 原因取值，不是口令
    PLUGIN_UNAVAILABLE = "plugin_unavailable"


class DeviceChangeRefusedError(ServiceError):
    """当前状态不允许切换到所选设备类型。"""

    def __init__(self, refusal: DeviceChangeRefusal) -> None:
        super().__init__(f"qq device change refused: {refusal.value}")
        self.refusal = refusal


class DeviceConfigConflictError(ServiceError):
    """LLBot 的插件配置在读取之后被别处修改过（409）。"""


@dataclass(frozen=True, slots=True)
class DeviceOption:
    """一个设备类型选项。

    Attributes:
        protocol: 类型。
        label: 展示名。
        is_current: 是否为当前类型。
        login_method: 登录方式：扫码或账号密码。
        is_selectable: 能否切换到它：Token 允许且未登录（当前类型本身不算可切换）。
        unavailable_reason: Token 不允许时的原因；否则为 None。
    """

    protocol: NtqqProtocol
    label: str
    is_current: bool
    login_method: DeviceLoginMethod
    is_selectable: bool
    unavailable_reason: DeviceUnavailableReason | None


@dataclass(frozen=True, slots=True)
class QqDeviceView:
    """「登录设备类型」卡片的展示数据。

    Attributes:
        is_available: 读到了 LLBot 的登录信息；为 False 时其余字段无意义。
        is_direct: 是否纯协议模式；非纯协议时不能选择设备类型。
        is_online: QQ 已登录；已登录时不能切换。
        current: 当前类型；LLBot 返回未知值时为 None。
        current_label: 当前类型的展示名，未知时为「未知」。
        current_login_method: 当前类型的登录方式；类型未知时为 None。
        is_token_scope_known: 是否确知 Auth Token 允许哪些类型（来源为签名服务器）。
        options: 全部类型选项。
    """

    is_available: bool
    is_direct: bool = False
    is_online: bool = False
    current: NtqqProtocol | None = None
    current_label: str = UNKNOWN_PROTOCOL_LABEL
    current_login_method: DeviceLoginMethod | None = None
    is_token_scope_known: bool = False
    options: tuple[DeviceOption, ...] = field(default_factory=tuple)

    @property
    def can_change(self) -> bool:
        """是否可以提交切换：纯协议、未登录、且至少有一个可选类型。"""
        is_idle = self.is_available and self.is_direct and not self.is_online
        return is_idle and any(option.is_selectable for option in self.options)

    @property
    def needs_choice(self) -> bool:
        """当前类型没法直接用来登录、必须先选一个：类型未知，或当前 Auth Token 不支持当前类型。

        读不到设置、非纯协议模式时没有可选的，不算需要选择。
        """
        if not (self.is_available and self.is_direct) or self.is_online:
            return False
        if self.current is None:
            return True
        return any(option.is_current and option.unavailable_reason is not None for option in self.options)


@dataclass(frozen=True, slots=True)
class LoginState:
    """LLBot ``login-info`` 里与设备类型有关的字段。"""

    mode: NtqqLoginMode
    is_online: bool
    current: NtqqProtocol | None


def _parse_protocol(value: object) -> NtqqProtocol | None:
    if not isinstance(value, str) or len(value) > MAX_PROTOCOL_VALUE_LENGTH:
        return None
    try:
        return NtqqProtocol(value)
    except ValueError:
        return None


def parse_login_state(info: dict[str, Any]) -> LoginState | None:
    """解析 ``login-info``；mode 或 online 的类型不对时返回 None（视为读不到状态）。"""
    mode, online = info.get("mode"), info.get("online")
    if not isinstance(mode, str) or not isinstance(online, bool):
        return None
    try:
        parsed_mode = NtqqLoginMode(mode)
    except ValueError:
        return None
    return LoginState(parsed_mode, online, _parse_protocol(info.get("protocol")))


def _parse_allowed(data: dict[str, Any]) -> frozenset[NtqqProtocol] | None:
    """签名服务器允许的类型；来源不是签名服务器或格式不对时返回 None（不过滤）。"""
    if data.get("source") != SupportedProtocolsSource.SIGN_SERVER:
        return None
    raw = data.get("protocols")
    if not isinstance(raw, list):
        return None
    parsed = (_parse_protocol(value) for value in raw[:MAX_SUPPORTED_PROTOCOLS])
    return frozenset(protocol for protocol in parsed if protocol is not None)


def login_method_of(protocol: NtqqProtocol) -> DeviceLoginMethod:
    """设备类型对应的登录方式：手表与电脑扫码，平板与手机账号密码。"""
    return DeviceLoginMethod.QR if protocol in QR_LOGIN_PROTOCOLS else DeviceLoginMethod.PASSWORD


def _unavailable_reason(
    protocol: NtqqProtocol, allowed: frozenset[NtqqProtocol] | None
) -> DeviceUnavailableReason | None:
    if allowed is not None and protocol not in allowed:
        return DeviceUnavailableReason.TOKEN_UNSUPPORTED
    return None


def _is_valid_rev(rev: object) -> bool:
    if isinstance(rev, bool):
        return False
    if isinstance(rev, int):
        return True
    return isinstance(rev, str) and 0 < len(rev) <= MAX_PLUGIN_REV_LENGTH


class QqDeviceService:
    """QQ 登录设备类型服务。"""

    def __init__(self, client: LlbotClient) -> None:
        """
        Args:
            client: LLBot WebUI 客户端（与 QQ 接入共用同一套鉴权）。
        """
        self._client = client

    async def view(self) -> QqDeviceView:
        """汇总当前设备类型与各类型的可选状态；读不到 LLBot 时返回 ``is_available=False``。"""
        state = await self._load_state()
        if state is None:
            return QqDeviceView(is_available=False)
        current_label = PROTOCOL_LABELS[state.current] if state.current else UNKNOWN_PROTOCOL_LABEL
        if state.mode != NtqqLoginMode.DIRECT:
            return QqDeviceView(
                is_available=True, is_online=state.is_online, current=state.current, current_label=current_label
            )
        current_method = login_method_of(state.current) if state.current else None
        allowed = await self._load_allowed()
        options = tuple(self._option(protocol, state, allowed) for protocol in NtqqProtocol)
        return QqDeviceView(
            is_available=True,
            is_direct=True,
            is_online=state.is_online,
            current=state.current,
            current_label=current_label,
            current_login_method=current_method,
            is_token_scope_known=allowed is not None,
            options=options,
        )

    async def change(self, protocol: NtqqProtocol) -> bool:
        """切换设备类型：只改插件配置里的 ``protocol``，LLBot 随即重启协议插件，之后需要重新扫码。

        Args:
            protocol: 目标类型（Web 层已按枚举白名单校验）。

        Returns:
            True 表示已提交修改；目标与当前相同时不调用 LLBot，返回 False。

        Raises:
            DeviceChangeRefusedError: 已登录、非纯协议、Token 不允许或读不到插件配置。
            DeviceConfigConflictError: 配置在读取后被别处修改。
            LlbotError: LLBot 不可达或拒绝。
        """
        state = await self._load_state()
        if state is None:
            raise DeviceChangeRefusedError(DeviceChangeRefusal.STATE_UNKNOWN)
        if state.mode != NtqqLoginMode.DIRECT:
            raise DeviceChangeRefusedError(DeviceChangeRefusal.NOT_DIRECT)
        if state.is_online:
            raise DeviceChangeRefusedError(DeviceChangeRefusal.ONLINE)
        if _unavailable_reason(protocol, await self._load_allowed()) is not None:
            raise DeviceChangeRefusedError(DeviceChangeRefusal.TOKEN_UNSUPPORTED)
        if protocol == state.current:
            return False
        plugin_id = await self._find_plugin_id()
        effective, rev = await self._load_plugin_config(plugin_id)
        try:
            await self._client.update_plugin_config(plugin_id, {**effective, PROTOCOL_CONFIG_KEY: protocol.value}, rev)
        except LlbotRequestError as e:
            if e.status_code == HTTP_CONFLICT:
                raise DeviceConfigConflictError("nt-protocol plugin config changed elsewhere") from e
            raise
        logger.info("qq device protocol changed, protocol=%s", protocol.value)
        return True

    def _option(
        self, protocol: NtqqProtocol, state: LoginState, allowed: frozenset[NtqqProtocol] | None
    ) -> DeviceOption:
        is_current = protocol == state.current
        reason = _unavailable_reason(protocol, allowed)
        return DeviceOption(
            protocol=protocol,
            label=PROTOCOL_LABELS[protocol],
            is_current=is_current,
            login_method=login_method_of(protocol),
            is_selectable=reason is None and not is_current and not state.is_online,
            unavailable_reason=reason,
        )

    async def _load_state(self) -> LoginState | None:
        try:
            info = await self._client.get_login_info()
        except LlbotError as e:
            logger.warning("llbot login info for device type failed: %s", type(e).__name__)
            return None
        state = parse_login_state(info)
        if state is None:
            logger.warning("llbot login info has unexpected mode or online fields")
        return state

    async def _load_allowed(self) -> frozenset[NtqqProtocol] | None:
        try:
            data = await self._client.get_supported_protocols()
        except LlbotError as e:
            logger.info("llbot supported protocols unavailable: %s", type(e).__name__)
            return None
        return _parse_allowed(data)

    async def _find_plugin_id(self) -> str:
        plugins = await self._client.list_plugins()
        for entry in plugins[:MAX_PLUGINS]:
            if not isinstance(entry, dict):
                continue
            name, plugin_id = entry.get("name"), entry.get("id")
            is_target = isinstance(name, str) and len(name) <= MAX_PLUGIN_NAME_LENGTH and name == NT_PROTOCOL_PACKAGE
            if is_target and isinstance(plugin_id, str) and PLUGIN_ID_PATTERN.fullmatch(plugin_id):
                return plugin_id
        logger.warning("llbot nt-protocol plugin not found in plugin list")
        raise DeviceChangeRefusedError(DeviceChangeRefusal.PLUGIN_UNAVAILABLE)

    async def _load_plugin_config(self, plugin_id: str) -> tuple[dict[str, Any], str | int]:
        data = await self._client.get_plugin_schema(plugin_id)
        effective, rev = data.get("effective"), data.get("rev")
        if not isinstance(effective, dict) or not _is_valid_rev(rev):
            logger.warning("llbot nt-protocol plugin config has unexpected shape")
            raise DeviceChangeRefusedError(DeviceChangeRefusal.PLUGIN_UNAVAILABLE)
        size = len(json.dumps(effective, ensure_ascii=False).encode("utf-8"))
        if size > MAX_PLUGIN_CONFIG_BYTES:
            logger.warning("llbot nt-protocol plugin config too large, bytes=%d", size)
            raise DeviceChangeRefusedError(DeviceChangeRefusal.PLUGIN_UNAVAILABLE)
        return effective, rev
