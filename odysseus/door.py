"""The one port this program listens on, when it is on a server with a public address.

Telegram needs no door: the program fetches its messages. Two things do need one:

  /callback     where a person's browser lands after they approve a sign-in at a service with a server of its own
                (connect.py). Without a public address the browser lands on a page that does not load and the person
                copies its address into the chat; with one, they see "Connected" and nothing more is asked of them.
  /whatsapp     Meta's deliveries, if WhatsApp is switched on (whatsapp.py).
  /linq         Linq's deliveries, if iMessage is switched on (linq.py).
  /vobiz        Vobiz's deliveries, if WhatsApp through Vobiz is switched on (vobiz.py).
  /health       answers "ok" and nothing else, for the host's own check that the process is running and its loop is
                turning. It says nothing about who runs this or what is connected, and reads nothing that was sent.
  /p/<name>     a page the owner chose to publish at a link (pages_out.py), under a long random name.

What /callback will accept. Every sign-in begins with a long random mark (the standard's `state`) that the service
returns in the address. The connector tells the door which mark it is waiting for; an address carrying any other mark
gets a refusal and is otherwise ignored. A mark is good once. The page shown says the same thing whatever was sent,
and nothing from the address is put into it. The one-time code is handed to the waiting sign-in and is not logged.

What it cannot stop: a person who starts a sign-in and gives the link to someone else. If that someone approves, their
account is connected to the first person's assistant. Every program that signs in through a browser has this limit;
the service's own approval page, which names the program and the permissions, is the defence.
"""
from __future__ import annotations

import asyncio
from typing import Any, Awaitable, Callable

DONE = ("<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'><title>Connected</title>"
        "<body style='font:17px system-ui;margin:15vh auto;max-width:26em;padding:0 1em'><p>Connected.</p>"
        "<p>You can close this page and go back to the chat.</p>")
NOT_WAITING = ("<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'><title>Not connected</title>"
               "<body style='font:17px system-ui;margin:15vh auto;max-width:26em;padding:0 1em'><p>Nothing was connected.</p>"
               "<p>This sign-in is not waiting any more, or was not approved. Go back to the chat and send /connect again.</p>")
MOST_WAITING = 50      # sign-ins in progress at once; each lasts ten minutes at most


class Door:
    def __init__(self) -> None:
        self._waiting: dict[str, asyncio.Future] = {}
        self._routes: dict[tuple[str, str], Callable[[Any], Awaitable[Any]]] = {}
        self._under: list[tuple[str, str, Callable[[Any], Awaitable[Any]]]] = []
        self._runner: Any = None

    @property
    def listening(self) -> bool:
        return self._runner is not None

    # --- sign-ins -----------------------------------------------------------------------------------------
    def expect(self, state: str) -> asyncio.Future:
        """The (code, state, issuer) a browser will bring back for the sign-in that began with this mark."""
        if not state or state in self._waiting:
            raise RuntimeError("missing or duplicate sign-in state")
        if len(self._waiting) >= MOST_WAITING:
            raise RuntimeError("too many sign-ins are waiting")
        waiting = self._waiting[state] = asyncio.get_running_loop().create_future()
        return waiting

    def forget(self, state: str | None) -> None:
        self._waiting.pop(state or "", None)

    def came_back(self, query: dict[str, str]) -> bool:
        """A browser arrived at /callback with these values. Whether a sign-in was waiting for it."""
        waiting = self._waiting.pop(query.get("state") or "", None)
        if waiting is None or waiting.done():
            return False
        if not query.get("code"):
            waiting.set_exception(RuntimeError("the service sent no code: the sign-in was not approved"))
            return False
        waiting.set_result((query["code"], query.get("state"), query.get("iss")))
        return True

    # --- other things behind the same port ------------------------------------------------------------------
    def route(self, method: str, path: str, handler: Callable[[Any], Awaitable[Any]]) -> Callable[[], None]:
        """Answer `method path` with this handler from now on. Returns what takes it away again."""
        self._routes[(method.upper(), path)] = handler
        return lambda: self._routes.pop((method.upper(), path), None)

    def under(self, method: str, prefix: str, handler: Callable[[Any], Awaitable[Any]]) -> Callable[[], None]:
        """Offer every `method` path that begins with `prefix` to this handler. Returns what takes it away again.

        The handler answers None for a path that is not its own, and the door then answers as it does for any path it
        does not know. So what is and is not behind a prefix cannot be told apart from outside. Several may share one
        prefix (each person's published pages, pages_out.py): each is offered the path in turn. A path named exactly
        with route() is never offered here."""
        entry = (method.upper(), prefix, handler)
        self._under.append(entry)
        return lambda: self._under.remove(entry) if entry in self._under else None

    async def _handle(self, request: Any) -> Any:
        from aiohttp import web
        if request.method == "GET" and request.path == "/callback":
            ok = self.came_back({k: v for k, v in request.query.items() if k in ("code", "state", "iss")})
            return web.Response(status=200 if ok else 400, text=DONE if ok else NOT_WAITING, content_type="text/html",
                                headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'"})
        if request.method == "GET" and request.path == "/health":
            return web.Response(text="ok", headers={"Cache-Control": "no-store"})
        handler = self._routes.get((request.method, request.path))
        if handler is None:
            for method, prefix, offered in list(self._under):
                if request.method == method and request.path.startswith(prefix):
                    answer = await offered(request)
                    if answer is not None:
                        return answer
        return await handler(request) if handler is not None else web.Response(status=404)

    async def open(self, port: int) -> None:
        from aiohttp import web
        app = web.Application(client_max_size=1024 * 1024)
        app.router.add_route("*", "/{tail:.*}", self._handle)
        self._runner = web.AppRunner(app, access_log=None)      # no access log: the addresses carry one-time codes
        await self._runner.setup()
        await web.TCPSite(self._runner, "0.0.0.0", port).start()

    async def close(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
