"""看板口令哈希与日历订阅 token 的常量。

口令哈希用标准库 ``hashlib.scrypt``（内存困难型 KDF，不新增依赖）。存储格式把算法与参数一起写进去：
``scrypt$<n>$<r>$<p>$<salt>$<key>``（salt 与 key 为无填充的 URL 安全 base64），以后调参不影响已存的哈希。
"""

HASH_ALGORITHM_NAME = "scrypt"
HASH_FIELD_SEPARATOR = "$"
HASH_FIELD_COUNT = 6
"""算法、n、r、p、salt、key 六段。"""
SCRYPT_COST = 2**15
"""CPU / 内存开销参数 n。n=2^15、r=8 每次约占 32 MiB 内存，单核几十毫秒，单用户登录可以接受。"""
SCRYPT_BLOCK_SIZE = 8
SCRYPT_PARALLELISM = 1
SCRYPT_SALT_BYTES = 16
SCRYPT_KEY_BYTES = 32
SCRYPT_MEMORY_FACTOR = 128
"""scrypt 的内存占用约为 128 * n * r 字节。"""
SCRYPT_MAX_MEMORY_BYTES = 128 * 1024 * 1024
"""校验时允许的内存上限：OpenSSL 默认上限只有 32 MiB，按当前参数会被拒绝；同时防止库里被写入离谱参数拖垮进程。"""
MAX_SCRYPT_COST = 2**20
MAX_SCRYPT_BLOCK_SIZE = 32
MAX_SCRYPT_PARALLELISM = 16
"""解析库里哈希时参数的上限，超出视为格式非法、校验不通过。"""

CALENDAR_TOKEN_BYTES = 24
"""重新生成日历 token 时的随机字节数，编码后 32 个字符，远超 ``MIN_SECRET_LENGTH``。"""
