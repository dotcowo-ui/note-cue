"""反向代理之后的客户端标识：登录与日历 token 频控按真实客户端 IP 统计。"""

import logging
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from pydantic import ValidationError
from starlette.requests import Request

from note_cue.api import calendar_routes, dashboard_routes
from note_cue.api.app import create_app
from note_cue.api.client_ip import client_key
from note_cue.api.security import LoginRateLimiter
from note_cue.app_context import AppContext, build_context
from note_cue.consts.web_consts import CALENDAR_MAX_FAILURES, LOGIN_MAX_FAILURES, MAX_CLIENT_IP_HEADER_LENGTH
from note_cue.model.orm import Base
from tests.fakes import ScriptedCompleter
from tests.test_web import CALENDAR_TOKEN, PASSWORD, SECRET_BYTES, _csrf, _settings

HEADER = "EO-Connecting-IP"
PROXY_SUBNET = "172.29.254.0/24"
PROXY_PEER = "172.29.254.1"
UNTRUSTED_PEER = "198.51.100.200"
CLIENT_A = "203.0.113.10"
CLIENT_B = "203.0.113.20"
IPV6_A1 = "2001:db8:1:2::1"
IPV6_A2 = "2001:db8:1:2:ffff::9"
IPV6_OTHER = "2001:db8:1:3::1"
PEER_PORT = 40000
HTTP_OK = 200
HTTP_REDIRECT = 303
HTTP_UNAUTHORIZED = 401
HTTP_NOT_FOUND = 404
HTTP_TOO_MANY_REQUESTS = 429
CLIENT_IP_LOGGER = "note_cue.api.client_ip"


def _wrong_secret() -> str:
    return secrets.token_urlsafe(SECRET_BYTES)


@pytest.fixture(autouse=True)
def _fresh_limiters(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dashboard_routes, "login_limiter", LoginRateLimiter())
    monkeypatch.setattr(calendar_routes, "calendar_limiter", LoginRateLimiter(max_failures=CALENDAR_MAX_FAILURES))


async def _context(tmp_path: Path, **overrides) -> AppContext:
    context = build_context(_settings(tmp_path, **overrides), completer=ScriptedCompleter(["{}"]))
    async with context.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    return context


def _factory(context: AppContext):
    """同一个应用，按不同 socket 对端地址与请求头建客户端。"""
    app = create_app(context)

    @asynccontextmanager
    async def make(peer: str, client_ip: str | None = None) -> AsyncIterator[httpx.AsyncClient]:
        headers = {HEADER: client_ip} if client_ip is not None else {}
        transport = httpx.ASGITransport(app=app, client=(peer, PEER_PORT))
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver", headers=headers) as client:
            yield client

    return make


@pytest.fixture
async def proxied(tmp_path: Path):
    """开启 CLIENT_IP_HEADER、信任 PROXY_SUBNET 的应用。"""
    context = await _context(tmp_path, client_ip_header=HEADER, trusted_proxy_cidrs=PROXY_SUBNET)
    yield _factory(context)
    await context.close()


@pytest.fixture
async def plain(tmp_path: Path):
    """未配置（默认）的应用。"""
    context = await _context(tmp_path)
    yield _factory(context)
    await context.close()


async def _post_login(client: httpx.AsyncClient, password: str) -> int:
    token = await _csrf(client, "/login")
    return (await client.post("/login", data={"csrf_token": token, "password": password})).status_code


async def _lock_out(client: httpx.AsyncClient) -> None:
    for _ in range(LOGIN_MAX_FAILURES):
        assert await _post_login(client, _wrong_secret()) == HTTP_UNAUTHORIZED
    assert await _post_login(client, PASSWORD) == HTTP_TOO_MANY_REQUESTS


# ---------- 配置 ----------


def test_settings_validation(tmp_path: Path) -> None:
    assert _settings(tmp_path).client_ip_header == ""
    assert _settings(tmp_path).trusted_proxy_networks == ()
    settings = _settings(tmp_path, client_ip_header=HEADER, trusted_proxy_cidrs=f" {PROXY_SUBNET} , ::1/128 ,")
    assert [str(n) for n in settings.trusted_proxy_networks] == [PROXY_SUBNET, "::1/128"]
    with pytest.raises(ValidationError):
        _settings(tmp_path, trusted_proxy_cidrs="172.16.0.1/12")
    with pytest.raises(ValidationError):
        _settings(tmp_path, trusted_proxy_cidrs="not-a-cidr")
    with pytest.raises(ValidationError):
        _settings(tmp_path, client_ip_header="Bad Header", trusted_proxy_cidrs=PROXY_SUBNET)
    with pytest.raises(ValidationError):
        _settings(tmp_path, client_ip_header=HEADER)


# ---------- 未配置：行为不变 ----------


async def test_unconfigured_ignores_header_and_counts_by_peer(plain) -> None:
    async with plain(PROXY_PEER, CLIENT_A) as a, plain(PROXY_PEER, CLIENT_B) as b:
        await _lock_out(a)
        # 头被忽略，两个客户端共用同一个对端地址，所以 B 也被锁
        assert await _post_login(b, PASSWORD) == HTTP_TOO_MANY_REQUESTS
    async with plain(UNTRUSTED_PEER) as other:
        assert await _post_login(other, PASSWORD) == HTTP_REDIRECT


# ---------- 受信来源 + 合法头 ----------


async def test_trusted_proxy_counts_by_header_ip(proxied) -> None:
    async with proxied(PROXY_PEER, CLIENT_A) as a, proxied(PROXY_PEER, CLIENT_B) as b:
        await _lock_out(a)
        assert await _post_login(b, PASSWORD) == HTTP_REDIRECT


async def test_untrusted_peer_header_is_ignored(proxied) -> None:
    async with proxied(UNTRUSTED_PEER, CLIENT_A) as forged, proxied(UNTRUSTED_PEER, CLIENT_B) as forged_again:
        await _lock_out(forged)
        # 换一个伪造的头也绕不过：按对端地址计数
        assert await _post_login(forged_again, PASSWORD) == HTTP_TOO_MANY_REQUESTS
    async with proxied(PROXY_PEER, CLIENT_A) as real_a:
        assert await _post_login(real_a, PASSWORD) == HTTP_REDIRECT


# ---------- 非法头：回退到对端地址并告警 ----------


@pytest.mark.parametrize(
    "value",
    [
        "",
        "not-an-ip",
        f"{CLIENT_A}, {CLIENT_B}",
        "1" * (MAX_CLIENT_IP_HEADER_LENGTH + 1),
        "999.1.1.1",
    ],
    ids=["empty", "garbage", "multi", "oversized", "out-of-range"],
)
async def test_invalid_header_falls_back_with_warning(proxied, value: str, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger=CLIENT_IP_LOGGER)
    async with proxied(PROXY_PEER, value) as bad, proxied(PROXY_PEER) as no_header, proxied(PROXY_PEER, CLIENT_B) as b:
        await _lock_out(bad)
        # 回退到对端地址：与同样回退的请求共用计数，但带合法头的客户端不受影响
        assert await _post_login(no_header, PASSWORD) == HTTP_TOO_MANY_REQUESTS
        assert await _post_login(b, PASSWORD) == HTTP_REDIRECT
    warnings = [r for r in caplog.records if r.name == CLIENT_IP_LOGGER and r.levelno == logging.WARNING]
    assert warnings
    if len(value) > 1:
        assert all(value not in r.getMessage() for r in warnings)


async def test_repeated_header_falls_back(proxied, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger=CLIENT_IP_LOGGER)
    async with proxied(PROXY_PEER) as client:
        token = await _csrf(client, "/login")
        request = client.build_request("POST", "/login", data={"csrf_token": token, "password": _wrong_secret()})
        request.headers = httpx.Headers([*request.headers.multi_items(), (HEADER, CLIENT_A), (HEADER, CLIENT_B)])
        assert (await client.send(request)).status_code == HTTP_UNAUTHORIZED
    assert any("expected exactly 1 value, got 2" in r.getMessage() for r in caplog.records)


# ---------- IPv6 归并 ----------


async def test_ipv6_grouped_by_64(proxied) -> None:
    async with (
        proxied(PROXY_PEER, IPV6_A1) as a1,
        proxied(PROXY_PEER, IPV6_A2) as a2,
        proxied(PROXY_PEER, IPV6_OTHER) as other,
    ):
        await _lock_out(a1)
        assert await _post_login(a2, PASSWORD) == HTTP_TOO_MANY_REQUESTS
        assert await _post_login(other, PASSWORD) == HTTP_REDIRECT


def _key(settings, peer: str, value: str) -> str:
    app = SimpleNamespace(state=SimpleNamespace(context=SimpleNamespace(settings=settings)))
    scope = {
        "type": "http",
        "headers": [(HEADER.lower().encode(), value.encode())],
        "client": (peer, PEER_PORT),
        "app": app,
    }
    return client_key(Request(scope))


def test_client_key_normalization(tmp_path: Path) -> None:
    settings = _settings(tmp_path, client_ip_header=HEADER, trusted_proxy_cidrs=f"{PROXY_SUBNET},::1/128")
    assert _key(settings, PROXY_PEER, IPV6_A1) == "2001:db8:1:2::/64"
    assert _key(settings, PROXY_PEER, f"::ffff:{CLIENT_A}") == CLIENT_A
    assert _key(settings, f"::ffff:{PROXY_PEER}", CLIENT_A) == CLIENT_A
    assert _key(settings, "::1", CLIENT_B) == CLIENT_B
    assert _key(settings, PROXY_PEER, f" {CLIENT_A} ") == CLIENT_A
    assert _key(settings, PROXY_PEER, "fe80::1%eth0") == "fe80::/64"
    assert _key(settings, UNTRUSTED_PEER, CLIENT_A) == UNTRUSTED_PEER
    assert _key(settings, "testclient", CLIENT_A) == "testclient"


# ---------- 日历 token 频控 ----------


async def test_calendar_limiter_counts_by_header_ip(proxied) -> None:
    async with proxied(PROXY_PEER, CLIENT_A) as a, proxied(PROXY_PEER, CLIENT_B) as b:
        for _ in range(CALENDAR_MAX_FAILURES):
            assert (await a.get(f"/calendar/{_wrong_secret()}.ics")).status_code == HTTP_NOT_FOUND
        assert (await a.get(f"/calendar/{CALENDAR_TOKEN}.ics")).status_code == HTTP_TOO_MANY_REQUESTS
        assert (await b.get(f"/calendar/{CALENDAR_TOKEN}.ics")).status_code == HTTP_OK
