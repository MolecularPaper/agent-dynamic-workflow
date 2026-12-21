"""Access guard of the dashboard: the checks every request passes before its handler runs.

There is no authentication: the server listens on the loopback address only and refuses requests whose
``Host`` is not a loopback name (DNS rebinding). Actions require a JSON body, which browsers only send
cross-origin after a CORS preflight that this server never answers. Reads have a side effect too (the first
request for a run this process has not loaded fetches its history), so every ``/api/`` request a browser
marks as coming from another site (``Sec-Fetch-Site: cross-site`` or ``same-site``, which a ``no-cors`` GET
carries even though it has no ``Origin`` header) is refused with 403; the page's own requests are
``same-origin`` and non-browser clients send no such header.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from aiohttp import web

from src.dashboard.context import DashboardContext

_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "[::1]"})
_SAME_SITE = frozenset({"", "same-origin", "none"})  # Sec-Fetch-Site values of the page's own requests and of curl


class AccessGuard:
    """Answers a request itself, before its handler runs, for the first of these that applies: a ``Host`` that
    is not a loopback name (421), an ``/api/`` request from another site (403), an action without a JSON body
    (415), a path that needs a runtime while none is attached (409)."""

    def __init__(self, context: DashboardContext, *, needs_runtime: tuple[str, ...]):
        self._context = context
        self._needs_runtime = needs_runtime  # path prefixes of the routes that call the runtime

    @web.middleware
    async def middleware(self, request: web.Request, handler: Callable[[web.Request], Awaitable[web.StreamResponse]]):
        hostname = (request.url.host or "").lower()
        if hostname not in _LOOPBACK_HOSTS:
            return web.json_response({"error": "대시보드는 이 PC에서만 열 수 있습니다. http://127.0.0.1 또는 "
                                               "http://localhost로 시작하는 주소로 여세요."}, status=421)
        site = request.headers.get("Sec-Fetch-Site", "").lower()
        if request.path.startswith("/api/") and site not in _SAME_SITE:
            return web.json_response({"error": "다른 사이트에서 보낸 요청이어서 처리하지 않았습니다"
                                               f"(Sec-Fetch-Site: {site})."}, status=403)
        if request.method == "POST" and request.content_type != "application/json":
            return web.json_response({"error": "조작 요청의 내용은 JSON 형식이어야 합니다"
                                               "(Content-Type: application/json)."}, status=415)
        if self._context.rt is None and request.path.startswith(self._needs_runtime):
            return web.json_response({"error": "런타임이 실행 중이 아닙니다. 프로젝트를 열고 런타임을 시작한 뒤 다시 "
                                               "시도하세요.", "runtime_stopped": True}, status=409)
        return await handler(request)
