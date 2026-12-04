"""Access guard of the dashboard: the checks every request passes before its handler runs.

There is no authentication: the server binds to the loopback address by default and refuses
requests whose ``Host`` is neither a loopback name, the bind address nor one of
``dashboard.allowed_hosts`` (DNS rebinding); a wildcard bind (0.0.0.0, ::) therefore needs
``allowed_hosts``. Actions require a JSON body, which browsers only send cross-origin after a CORS
preflight that this server never answers. Reads have a side effect too (the first request for a run
this process has not loaded fetches its history), so every ``/api/`` request a browser marks as coming
from another site (``Sec-Fetch-Site: cross-site`` or ``same-site``, which a ``no-cors`` GET carries even
though it has no ``Origin`` header) is refused with 403; the page's own requests are ``same-origin`` and
non-browser clients send no such header. On a bind address other than the loopback one, actions also need
the token of ``dashboard.token_env``.
"""

from __future__ import annotations

import hmac
import os
from collections.abc import Awaitable, Callable

from aiohttp import web
from yarl import URL

from adw.config import LOOPBACK_HOSTS
from adw.dashboard.context import DashboardContext

_SAME_SITE = frozenset({"", "same-origin", "none"})  # Sec-Fetch-Site values of the page's own requests and of curl


def host_of(entry: str) -> str | None:
    """The host name of an ``allowed_hosts`` entry, as ``request.url.host`` reports it: lowercase, without
    scheme, port, path or IPv6 brackets. ``192.168.1.5:8765``, ``http://adw.example/`` and ``[::1]:8765``
    are accepted; anything without a host is ``None``."""
    text = entry.strip()
    candidates = [text if "://" in text else f"//{text}"]
    if "://" not in text and text.count(":") > 1 and not text.startswith("["):
        candidates.append(f"//[{text}]")  # a bare IPv6 address, as `ip addr` prints it and dashboard.host takes it
    for candidate in candidates:
        try:
            url = URL(candidate)
        except ValueError:
            continue
        if url.host:
            return url.host.lower()
    return None


class AccessGuard:
    """Answers a request itself, before its handler runs, for the first of these that applies: a ``Host`` the
    server does not expect (421), an ``/api/`` request from another site (403), an action without a JSON body
    (415), an action from the network without the token (403), a path that needs a runtime while none is
    attached (409)."""

    def __init__(self, context: DashboardContext, *, needs_runtime: tuple[str, ...]):
        self._context = context
        self._needs_runtime = needs_runtime  # path prefixes of the routes that call the runtime

    @web.middleware
    async def middleware(self, request: web.Request, handler: Callable[[web.Request], Awaitable[web.StreamResponse]]):
        hostname = (request.url.host or "").lower()
        if (hostname not in LOOPBACK_HOSTS and hostname != self._context.host
                and hostname not in self._context.allowed_hosts):
            return web.json_response({"error": f"unexpected Host {request.host!r}: add {hostname!r} to "
                                               "dashboard.allowed_hosts"}, status=421)
        site = request.headers.get("Sec-Fetch-Site", "").lower()
        if request.path.startswith("/api/") and site not in _SAME_SITE:
            return web.json_response({"error": f"cross-site request refused (Sec-Fetch-Site: {site})"}, status=403)
        if request.method == "POST" and request.content_type != "application/json":
            return web.json_response({"error": "actions need a JSON body (Content-Type: application/json)"},
                                     status=415)
        if request.method == "POST" and (denied := self._network_action_denied(request)) is not None:
            return denied
        if self._context.rt is None and request.path.startswith(self._needs_runtime):
            return web.json_response({"error": "the runtime is not running: choose a project and start it in the "
                                               "app panel", "runtime_stopped": True}, status=409)
        return await handler(request)

    def _network_action_denied(self, request: web.Request) -> web.Response | None:
        """On a dashboard bound to the network (no authentication otherwise) every action needs the token of
        ``dashboard.token_env`` in ``X-ADW-Token``; without the variable the dashboard is read-only there. Runs
        cost money (each may spend ``budget_usd``), ``answer`` can raise a budget and ``cancel`` stops work, so
        an unauthenticated network client must not reach them. The loopback address and the desktop app are
        the operator's own machine and need nothing."""
        if self._context.host in LOOPBACK_HOSTS:
            return None
        token_env = self._context.token_env
        expected = os.environ.get(token_env, "")
        if not expected:
            return web.json_response({"error": f"actions are read-only on a dashboard reachable from the network: set "
                                               f"{token_env} on the host and send its value in X-ADW-Token, or "
                                               "use the messenger", "token_required": True}, status=403)
        given = request.headers.get("X-ADW-Token", "")
        if not hmac.compare_digest(given.encode(), expected.encode()):
            return web.json_response({"error": "X-ADW-Token is missing or wrong", "token_required": True}, status=403)
        return None
