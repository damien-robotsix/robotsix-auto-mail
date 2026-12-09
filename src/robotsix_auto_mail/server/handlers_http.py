"""HTTP-infrastructure mixin for the board request handler.

Holds the response sinks (``_send_response``, ``_redirect``,
``_serve_json``, ``_problem``, ``_send_security_headers``), the 4xx
problem responders (``_not_found``, ``_bad_request``) and the access-log
hook (``log_message``).  Mixed into
:class:`~robotsix_auto_mail.server.handlers.BoardHandler`.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from typing import TYPE_CHECKING

from robotsix_auto_mail.server._security_headers import SECURITY_HEADERS

if TYPE_CHECKING:
    from http.server import BaseHTTPRequestHandler

    _HTTPMixinBase = BaseHTTPRequestHandler
else:
    _HTTPMixinBase = object


class HandlersHTTPMixin(_HTTPMixinBase):
    """HTTP-infrastructure methods for the board request handler.

    Mixed into :class:`~robotsix_auto_mail.server.handlers.BoardHandler`
    alongside the other handler mixins; ``_account_cookie`` is supplied by
    ``BoardHandler.__init__``.
    """

    _account_cookie: str | None

    def _send_security_headers(self) -> None:
        """Write the shared security-header suite, account cookie, and end headers.

        The single shared send path for both :meth:`_send_response` and
        :meth:`_redirect`: the header set itself is defined once in
        :data:`~robotsix_auto_mail.server._security_headers.SECURITY_HEADERS`
        (``secure`` BALANCED preset), so the two paths cannot drift.
        """
        for name, value in SECURITY_HEADERS:
            self.send_header(name, value)
        if self._account_cookie is not None:
            self.send_header("Set-Cookie", self._account_cookie)
        self.end_headers()

    def _send_response(
        self,
        body: bytes | str,
        status: int = 200,
        content_type: str = "text/plain; charset=utf-8",
    ) -> None:
        """Write a complete response (status line, headers, body).

        The single place that writes response headers + body — all
        handler methods delegate here (the only other writer is
        ``_redirect``, which emits a bodiless ``Location`` redirect).
        """
        encoded = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(encoded)))
        self._send_security_headers()
        self.wfile.write(encoded)

    def _redirect(self, location: str, code: int = 301) -> None:
        """Send a redirect to *location*.

        Defense-in-depth at the sink: if *location* carries any CR/LF
        or other ASCII control character (which could split the HTTP
        response and inject extra headers), fall back to ``/board`` so
        the ``Location`` header can never carry such a value.
        """
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in location):
            location = "/board"
        self.send_response(code)
        self.send_header("Location", location)
        self._send_security_headers()

    def _not_found(self) -> None:
        """Send a 404 Not Found as an RFC 7807 problem response."""
        self._problem(
            status=404,
            kind="not-found",
            title="Not Found",
            detail="The requested resource was not found.",
        )

    def _bad_request(self, message: str) -> None:
        """Send a 400 Bad Request as an RFC 7807 problem response."""
        self._problem(
            status=400,
            kind="bad-request",
            title="Bad Request",
            detail=message,
        )

    def _serve_json(self, payload: Mapping[str, object], status: int = 200) -> None:
        """Serialize *payload* as JSON and send it with *status*."""
        self._send_response(
            json.dumps(payload),
            status=status,
            content_type="application/json; charset=utf-8",
        )

    def _problem(
        self,
        status: int,
        kind: str,
        title: str,
        detail: str,
        instance: str | None = None,
    ) -> None:
        """Send an RFC 7807 problem-details JSON error response.

        Every API error response uses this single envelope so clients can
        parse one shape: ``{"type": "urn:robotsix:error:<kind>", "title",
        "detail", "instance": self.path}``.  *instance* defaults to the
        request path (as recommended by RFC 7807).
        """
        self._serve_json(
            {
                "type": f"urn:robotsix:error:{kind}",
                "title": title,
                "detail": detail,
                "instance": instance if instance is not None else self.path,
            },
            status=status,
        )

    def log_message(self, format: str, *args: object) -> None:
        """Log HTTP access via the structlog-enabled logger."""
        logging.getLogger("robotsix_auto_mail.http.access").info(
            "%s - %s",
            self.client_address[0],
            format % args,
        )
