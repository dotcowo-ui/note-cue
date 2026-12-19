"""应用级常量：运行环境。"""

from enum import StrEnum


class AppEnv(StrEnum):
    """运行环境，由环境变量 ``APP_ENV`` 指定。"""

    DEV = "dev"
    PROD = "prod"


DEFAULT_APP_ENV = AppEnv.DEV
APP_ENV_VAR = "APP_ENV"
APP_ENV_LABEL = {
    AppEnv.DEV: "DEV",
    AppEnv.PROD: "PROD",
}
"""邮件主题与正文里显示的环境标记，让收件人一眼分清邮件来自开发环境还是正式环境。"""
APP_ENV_NAME = {
    AppEnv.DEV: "开发环境",
    AppEnv.PROD: "生产环境",
}
"""邮件色条与纯文本首行里环境标记后面的中文说明。"""
ENV_BANNER_COLORS = {
    AppEnv.DEV: ("#ffb020", "#1f2329"),
    AppEnv.PROD: ("#1f2329", "#ffffff"),
}
"""HTML 邮件顶部色条的（底色, 文字色）：开发环境用警示的琥珀色，生产环境用沉稳的深色；对比度均高于 WCAG AA。"""
