"""Security headers on every HTTP response (pure ASGI middleware).

The frontend is plain same-origin scripts and a stylesheet: no inline
``<script>``/``<style>``, no ``style=""`` attributes, no ``innerHTML``
with data, no third-party assets. So a strict same-origin CSP fits
with no ``'unsafe-inline'``. It is also the compensating control for the
JWT the app keeps in ``localStorage``: with script limited to our own
files, injected markup cannot run code that reads the token.

FastAPI's ``/docs`` and ``/redoc`` load Swagger UI / ReDoc from a CDN
with an inline bootstrap script, so those two pages get every header
except the CSP (they are developer pages, not the app).
"""

from __future__ import annotations

CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self'; "
    "img-src 'self' data:; "
    "connect-src 'self'; "  # REST + same-origin WebSocket (CSP3 'self' covers ws/wss)
    "object-src 'none'; "
    "base-uri 'none'; "
    "form-action 'self'; "
    "frame-ancestors 'none'"
)

SECURITY_HEADERS: tuple[tuple[bytes, bytes], ...] = (
    (b"x-content-type-options", b"nosniff"),
    (b"x-frame-options", b"DENY"),
    (b"referrer-policy", b"no-referrer"),
    (b"cross-origin-opener-policy", b"same-origin"),
    (b"permissions-policy", b"camera=(), microphone=(), geolocation=(), payment=()"),
)

# Responses that carry a token or private board data must not be cached
# by the browser or a shared proxy.
NO_STORE_PREFIXES = ("/auth/", "/boards")
DOCS_PREFIXES = ("/docs", "/redoc")


class SecurityHeadersMiddleware:
    """Adds the headers above to every HTTP response, errors included.

    A header the endpoint already set is left alone. WebSocket scopes
    pass straight through (the handshake response is not a page).
    """

    def __init__(self, app, csp: str = CSP) -> None:
        self.app = app
        self.csp = csp.encode("latin-1")

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path: str = scope.get("path", "")
        add_csp = not path.startswith(DOCS_PREFIXES)
        no_store = path.startswith(NO_STORE_PREFIXES)

        async def _send(message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                present = {name.lower() for name, _ in headers}
                headers += [h for h in SECURITY_HEADERS if h[0] not in present]
                if add_csp and b"content-security-policy" not in present:
                    headers.append((b"content-security-policy", self.csp))
                if no_store and b"cache-control" not in present:
                    headers.append((b"cache-control", b"no-store"))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, _send)
