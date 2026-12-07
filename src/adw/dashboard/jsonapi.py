"""JSON conventions of the dashboard's API, shared by every route group: the body of an action is a JSON
object, and what a handler raises is answered as ``{"error": ...}`` with a status code.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from aiohttp import web

from adw.dashboard.settings import ConfigInvalid
from adw.errors import SetupError
from adw.gitops.service import GitError

log = logging.getLogger(__name__)


async def json_object(request: web.Request) -> dict[str, Any]:
    """The request body as a JSON object; anything else (an array, a string, invalid JSON) is a 400, not a 500
    with a Python exception name shown on the page."""
    try:
        body = await request.json()
    except ValueError as exc:
        raise web.HTTPBadRequest(text=json.dumps({"error": f"invalid JSON body: {exc}"}),
                                 content_type="application/json") from exc
    if not isinstance(body, dict):
        raise web.HTTPBadRequest(text='{"error": "the JSON body must be an object"}', content_type="application/json")
    return body


@web.middleware
async def errors_as_json(request: web.Request, handler: Callable[[web.Request], Awaitable[web.StreamResponse]]):
    """Answer what a handler raises: an ``HTTPException`` passes through, a configuration that fails validation
    is a 400 with its per-field ``errors``, and any other exception is a 400 or a 500 with a line in the log."""
    try:
        return await handler(request)
    except web.HTTPException:
        raise
    except ConfigInvalid as exc:
        return web.json_response({"error": str(exc), "errors": exc.errors}, status=400)
    except (GitError, ValueError, KeyError, SetupError) as exc:
        # Mostly a request that asked for what does not exist. A read of the run data that fails raises the same
        # types, and the response alone does not tell the two apart: the log line names the exception.
        log.warning("dashboard request %s %s answered 400 (%s): %s", request.method, request.path, type(exc).__name__, exc)
        return web.json_response({"error": str(exc)}, status=400)
    except Exception as exc:  # noqa: BLE001 - the page shows the error instead of a blank panel
        log.exception("dashboard request %s failed", request.path)
        return web.json_response({"error": f"{type(exc).__name__}: {exc}"}, status=500)
