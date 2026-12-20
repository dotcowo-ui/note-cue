"""看板口令哈希：标准库 ``hashlib.scrypt``，随机 salt，常量时间比较。

只存哈希、不存可逆密文：数据库连同 ``SESSION_SECRET`` 一起泄露也拿不到口令原文。
存储格式自带算法与参数（见 ``consts/auth_consts.py``），以后调大参数时旧哈希仍按自己的参数校验。
"""

import base64
import binascii
import hashlib
import hmac
import secrets

from note_cue.consts.auth_consts import (
    HASH_ALGORITHM_NAME,
    HASH_FIELD_COUNT,
    HASH_FIELD_SEPARATOR,
    MAX_SCRYPT_BLOCK_SIZE,
    MAX_SCRYPT_COST,
    MAX_SCRYPT_PARALLELISM,
    SCRYPT_BLOCK_SIZE,
    SCRYPT_COST,
    SCRYPT_KEY_BYTES,
    SCRYPT_MAX_MEMORY_BYTES,
    SCRYPT_PARALLELISM,
    SCRYPT_SALT_BYTES,
)

BASE64_BLOCK = 4
BASE64_PAD = "="


def _encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip(BASE64_PAD)


def _decode(text: str) -> bytes:
    """解码无填充的 URL 安全 base64。

    Raises:
        ValueError: 不是合法的 base64。
    """
    padding = BASE64_PAD * (-len(text) % BASE64_BLOCK)
    try:
        return base64.urlsafe_b64decode(text + padding)
    except binascii.Error as e:
        raise ValueError("invalid base64 in password hash") from e


def _derive(plain: str, salt: bytes, cost: int, block_size: int, parallelism: int, key_bytes: int) -> bytes:
    return hashlib.scrypt(
        plain.encode("utf-8"),
        salt=salt,
        n=cost,
        r=block_size,
        p=parallelism,
        maxmem=SCRYPT_MAX_MEMORY_BYTES,
        dklen=key_bytes,
    )


def hash_password(plain: str) -> str:
    """生成口令哈希（每次随机 salt，同一口令两次结果不同）。CPU 密集，异步代码里应放到线程池执行。

    Args:
        plain: 口令原文。

    Returns:
        ``scrypt$n$r$p$salt$key`` 格式的字符串，可直接入库。
    """
    salt = secrets.token_bytes(SCRYPT_SALT_BYTES)
    key = _derive(plain, salt, SCRYPT_COST, SCRYPT_BLOCK_SIZE, SCRYPT_PARALLELISM, SCRYPT_KEY_BYTES)
    parts = (
        HASH_ALGORITHM_NAME,
        str(SCRYPT_COST),
        str(SCRYPT_BLOCK_SIZE),
        str(SCRYPT_PARALLELISM),
        _encode(salt),
        _encode(key),
    )
    return HASH_FIELD_SEPARATOR.join(parts)


def _parse_parameter(text: str, upper_bound: int) -> int:
    """解析一个正整数参数。

    Raises:
        ValueError: 不是十进制正整数或超过上限。
    """
    if not text.isdigit():
        raise ValueError("invalid scrypt parameter")
    value = int(text)
    if not 0 < value <= upper_bound:
        raise ValueError("scrypt parameter out of range")
    return value


def verify_password(plain: str, encoded: str) -> bool:
    """校验口令与哈希是否匹配。CPU 密集，异步代码里应放到线程池执行。

    哈希格式非法（被改坏、算法不认识、参数离谱）一律按不匹配处理，不抛异常，也不在异常信息里带出任何内容。

    Args:
        plain: 用户输入的口令。
        encoded: ``hash_password`` 生成的字符串。
    """
    parts = encoded.split(HASH_FIELD_SEPARATOR)
    if len(parts) != HASH_FIELD_COUNT or parts[0] != HASH_ALGORITHM_NAME:
        return False
    try:
        cost = _parse_parameter(parts[1], MAX_SCRYPT_COST)
        block_size = _parse_parameter(parts[2], MAX_SCRYPT_BLOCK_SIZE)
        parallelism = _parse_parameter(parts[3], MAX_SCRYPT_PARALLELISM)
        salt = _decode(parts[4])
        expected = _decode(parts[5])
        if not salt or not expected:
            return False
        actual = _derive(plain, salt, cost, block_size, parallelism, len(expected))
    except ValueError:
        # 参数非法、n 不是 2 的幂、超出内存上限时 hashlib 都抛 ValueError：哈希本身坏了，按不匹配处理
        return False
    return hmac.compare_digest(actual, expected)
