"""频控用的客户端标识：反向代理之后按真实客户端 IP 统计，而不是按代理（docker 网桥网关）地址。

线上链路是 用户 → EdgeOne → nginx → docker 端口映射 → 容器，容器里看到的 socket 对端地址对所有用户都是
docker 网桥网关，直接用它计数会让一个人输错口令把所有人锁在外面。只有当对端地址落在
``TRUSTED_PROXY_CIDRS`` 内时，才相信 ``CLIENT_IP_HEADER`` 指定的请求头；其余情况一律用对端地址。
"""

import logging
from ipaddress import IPv4Address, IPv6Address, IPv6Network, ip_address

from fastapi import Request

from note_cue.api.deps import get_context
from note_cue.config import Settings
from note_cue.consts.web_consts import IPV6_CLIENT_PREFIX_LENGTH, MAX_CLIENT_IP_HEADER_LENGTH, UNKNOWN_CLIENT

logger = logging.getLogger(__name__)

HEADER_VALUE_SEPARATOR = ","


def client_key(request: Request) -> str:
    """返回登录 / 日历 token 失败频控使用的来源标识。

    未配置 ``CLIENT_IP_HEADER`` 时与过去完全一致：socket 对端地址，取不到则为 ``UNKNOWN_CLIENT``。
    配置后，仅当对端地址属于受信任代理网段才读取该请求头；头的取值缺失、为空、多值、超长或不是合法 IP 时
    记一条 WARNING 并回退到对端地址。头里的 IPv4 按单个地址计数，IPv6 按 /64 网段计数。

    Args:
        request: 当前请求。

    Returns:
        来源标识字符串。
    """
    peer = request.client.host if request.client else UNKNOWN_CLIENT
    settings = get_context(request).settings
    if not settings.client_ip_header or not _is_trusted_proxy(peer, settings):
        return peer
    forwarded = _header_ip(request, settings.client_ip_header)
    if forwarded is None:
        return peer
    return _rate_limit_key(forwarded)


def _is_trusted_proxy(peer: str, settings: Settings) -> bool:
    """对端地址是否属于受信任代理网段；对端不是合法 IP（如测试客户端）时不受信任。"""
    try:
        address = _unmap(ip_address(peer))
    except ValueError:
        return False
    return any(address in network for network in settings.trusted_proxy_networks)


def _header_ip(request: Request, header: str) -> IPv4Address | IPv6Address | None:
    """读取并校验客户端 IP 请求头；不合法时记 WARNING（只记长度，不记原值）并返回 None。"""
    values = request.headers.getlist(header)
    if len(values) != 1:
        logger.warning("client ip header %s: expected exactly 1 value, got %d; using peer address", header, len(values))
        return None
    value = values[0].strip()
    if not value or len(value) > MAX_CLIENT_IP_HEADER_LENGTH or HEADER_VALUE_SEPARATOR in value:
        logger.warning(
            "client ip header %s: empty, oversized or multi-valued (length=%d); using peer address", header, len(value)
        )
        return None
    try:
        return _unmap(ip_address(value))
    except ValueError:
        logger.warning("client ip header %s: not a valid IP (length=%d); using peer address", header, len(value))
        return None


def _unmap(address: IPv4Address | IPv6Address) -> IPv4Address | IPv6Address:
    """IPv4 映射的 IPv6 地址（``::ffff:a.b.c.d``）还原为 IPv4，避免同一客户端被当成两个来源。"""
    if isinstance(address, IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped
    return address


def _rate_limit_key(address: IPv4Address | IPv6Address) -> str:
    """IPv4 按单个地址；IPv6 归并到 /64 网段，理由见 ``IPV6_CLIENT_PREFIX_LENGTH``。"""
    if isinstance(address, IPv4Address):
        return str(address)
    # 按整数构造，顺带丢掉 scope id（fe80::1%eth0）
    return str(IPv6Network((int(address), IPV6_CLIENT_PREFIX_LENGTH), strict=False))
