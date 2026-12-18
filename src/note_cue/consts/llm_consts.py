"""DeepSeek 调用相关常量（参数已于 2026-12-11 对照 api-docs.deepseek.com 核对）。"""

from decimal import Decimal

DEFAULT_LLM_BASE_URL = "https://api.deepseek.com"
DEFAULT_LLM_MODEL = "deepseek-flash"
JSON_RESPONSE_FORMAT = {"type": "json_object"}
THINKING_DISABLED_BODY = {"thinking": {"type": "disabled"}}
"""分类任务关闭 thinking 以省钱提速；OpenAI SDK 需经 extra_body 传入。"""

MAX_OUTPUT_TOKENS = 800
MAX_CLASSIFY_ATTEMPTS = 3
"""一次判断里，模型返回空白内容或校验失败时的总尝试次数（DeepSeek 文档提示 JSON 模式偶发返回空白）。

请求本身失败（网络、限流、超时）不在这里重试：SDK 已按 ``SDK_MAX_RETRIES`` 重试过，
再失败就交给流水线在后面几轮带退避重来（见 ``LLM_REQUEST_RETRY_DELAYS_SECONDS``），不占着流水线锁。
"""
LLM_REQUEST_RETRY_DELAYS_SECONDS = (60, 300)
"""模型请求失败后，第 1、2 次失败分别隔多久再判断这批消息；用完仍失败就降级为待确认事务。"""
MAX_LLM_REQUEST_ROUNDS = len(LLM_REQUEST_RETRY_DELAYS_SECONDS) + 1
"""同一批消息最多发起模型请求的轮数（含第一次）。"""
REQUEST_TIMEOUT_SECONDS = 30.0
SDK_MAX_RETRIES = 2
FEW_SHOT_LIMIT = 6
FEW_SHOT_TEXT_MAX_LENGTH = 300
"""few-shot 样例里群消息原文的最大字数：原文压成单行、截断后再用 JSON 字符串编码写进 prompt。"""
TEMPERATURE = 0.0

TOKENS_PER_PRICE_UNIT = 1_000_000
# 按高峰价估算，宁可高估；单位：美元 / 百万 token
PRICE_INPUT_CACHE_HIT_USD = Decimal("0.006")
PRICE_INPUT_CACHE_MISS_USD = Decimal("0.3")
PRICE_OUTPUT_USD = Decimal("1.2")
MICRO_USD_PER_USD = 1_000_000
DEFAULT_DAILY_BUDGET_USD = Decimal("1.0")
