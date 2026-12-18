"""测试网络隔离：没有注入 LLBot HTTP 客户端的 context 不产生真实网络连接。"""

from pathlib import Path

import httpx
import pytest

from note_cue.api.app import create_app
from note_cue.app_context import build_context
from note_cue.model.orm import Base
from tests.test_web import _login, _settings

UNUSED_LLBOT_URL = "http://127.0.0.1:1"


async def test_default_context_never_opens_llbot_connection(tmp_path: Path, network_guard, unreachable_llbot) -> None:
    context = build_context(_settings(tmp_path, llbot_webui_url=UNUSED_LLBOT_URL), notifiers=[])
    async with context.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    transport = httpx.ASGITransport(app=create_app(context))
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            await _login(client)
            assert (await client.get("/qq/status")).json() == {"stage": "unreachable"}
            assert "连不上 LLBot" in (await client.get("/qq")).text
    finally:
        await context.close()
    # 默认 LLBot 客户端走测试里的「连不上」传输层，连 socket 都不会建
    assert network_guard.blocked == []
    assert unreachable_llbot.requests


async def test_guard_refuses_unbound_loopback_port(network_guard) -> None:
    async with httpx.AsyncClient() as client:
        with pytest.raises(httpx.ConnectError):
            await client.get(UNUSED_LLBOT_URL)
    assert network_guard.blocked == [("127.0.0.1", 1)]
