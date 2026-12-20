"""看板口令：登录校验、首次登录时从 .env 引导入库、修改口令。

库里没有口令哈希时用 .env 的 ``DASHBOARD_PASSWORD`` 校验，首次登录成功即把哈希写库；
之后完全以库里的哈希为准，.env 里的值被忽略。不提供「首次访问设置口令」的入口：看板在公网可达，
谁先访问谁就能抢先设置。
"""

import asyncio
import hmac
import logging

from note_cue.config import Settings
from note_cue.consts.web_consts import MAX_PASSWORD_LENGTH, MIN_DASHBOARD_PASSWORD_LENGTH
from note_cue.manager.password_hasher import hash_password, verify_password
from note_cue.service.errors import InvalidInputError
from note_cue.service.settings_service import SettingsService

logger = logging.getLogger(__name__)


class WrongPasswordError(InvalidInputError):
    """当前口令不对。"""


class WeakPasswordError(InvalidInputError):
    """新口令长度不合要求。"""


def _env_password_equals(provided: str, expected: str) -> bool:
    """常量时间比较；.env 没配置口令时一律不通过。"""
    if not expected:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


class DashboardAuthService:
    """看板口令服务。哈希计算是 CPU 密集的，一律放到线程池里，不阻塞事件循环。"""

    def __init__(self, app_settings: SettingsService, env: Settings) -> None:
        """
        Args:
            app_settings: 设置服务，负责口令哈希与会话版本号的存取。
            env: 环境变量配置，提供引导用的 ``DASHBOARD_PASSWORD``。
        """
        self._app_settings = app_settings
        self._env = env

    async def _matches(self, password: str) -> tuple[bool, str]:
        """口令是否正确，以及当时库里的哈希（空串表示仍在用 .env 引导）。"""
        stored = await self._app_settings.get_dashboard_password_hash()
        if stored:
            return await asyncio.to_thread(verify_password, password, stored), stored
        return _env_password_equals(password, self._env.dashboard_password.get_secret_value()), stored

    async def verify_login(self, password: str) -> bool:
        """校验登录口令。库里还没有哈希而 .env 口令校验通过时，顺带把它的哈希写库（引导完成）。

        Raises:
            DAOError: 读写设置失败。
        """
        is_valid, stored = await self._matches(password)
        if is_valid and not stored:
            encoded = await asyncio.to_thread(hash_password, password)
            if await self._app_settings.save_dashboard_password_hash(encoded, is_bootstrap=True):
                logger.info("dashboard password bootstrapped from environment into database")
        return is_valid

    async def change_password(self, current: str, new: str) -> int:
        """修改看板口令，并递增会话版本号让所有已登录的浏览器失效。

        Args:
            current: 当前口令。
            new: 新口令（调用方已核对两次输入一致）。

        Returns:
            新的会话版本号，调用方用它给当前浏览器重新签发会话。

        Raises:
            WeakPasswordError: 新口令过短或过长。
            WrongPasswordError: 当前口令不对。
            DAOError: 读写设置失败。
        """
        if not MIN_DASHBOARD_PASSWORD_LENGTH <= len(new) <= MAX_PASSWORD_LENGTH:
            raise WeakPasswordError("new dashboard password length out of range")
        is_valid, _ = await self._matches(current)
        if not is_valid:
            raise WrongPasswordError("current dashboard password mismatch")
        encoded = await asyncio.to_thread(hash_password, new)
        await self._app_settings.save_dashboard_password_hash(encoded, is_bootstrap=False)
        version = await self._app_settings.bump_session_version()
        logger.info("dashboard password changed, all sessions revoked")
        return version
