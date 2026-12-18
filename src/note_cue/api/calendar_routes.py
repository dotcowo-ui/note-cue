"""ICS 日历订阅：凭 token 访问，token 不对一律 404；同一来源猜错过多会被暂时锁定（429）。"""

from typing import Annotated

from fastapi import APIRouter, HTTPException, Path, Request, Response

from note_cue.api.deps import get_context
from note_cue.api.security import LoginRateLimiter, secret_equals
from note_cue.consts.calendar_consts import ICS_MEDIA_TYPE
from note_cue.consts.web_consts import CALENDAR_MAX_FAILURES

router = APIRouter()

MAX_TOKEN_LENGTH = 256
HTTP_NOT_FOUND = 404
HTTP_TOO_MANY_REQUESTS = 429
UNKNOWN_CLIENT = "unknown"
calendar_limiter = LoginRateLimiter(max_failures=CALENDAR_MAX_FAILURES)
"""与登录频控同一套实现：按来源地址统计猜错次数。"""


@router.get("/calendar/{token}.ics")
async def calendar_feed(request: Request, token: Annotated[str, Path(max_length=MAX_TOKEN_LENGTH)]) -> Response:
    """返回 ICS 文件。

    Raises:
        HTTPException: token 不对（404）；该来源猜错过多、暂时锁定（429）。
    """
    context = get_context(request)
    client = request.client.host if request.client else UNKNOWN_CLIENT
    if calendar_limiter.is_locked(client):
        raise HTTPException(status_code=HTTP_TOO_MANY_REQUESTS)
    if not secret_equals(token, context.settings.calendar_token.get_secret_value()):
        calendar_limiter.record_failure(client)
        raise HTTPException(status_code=HTTP_NOT_FOUND)
    calendar_limiter.reset(client)
    return Response(content=await context.calendar.build_ics(), media_type=ICS_MEDIA_TYPE)
