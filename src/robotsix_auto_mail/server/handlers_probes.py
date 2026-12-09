"""Local non-service GET endpoint mixin for the board request handler.

Holds the GET endpoints that are served directly off the handler rather
than through a ``server/_*_service.py`` service (``_serve_chat_skill``,
``_serve_accounts``, ``_serve_health``, ``_serve_llm_provider_status``,
``_serve_ready``, ``_serve_archive_log``, ``_serve_probe_health``).
Mixed into :class:`~robotsix_auto_mail.server.handlers.BoardHandler`.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, urlsplit

from robotsix_auto_mail.server._constants import _STATIC_CHAT_SKILL_MD, _with_db

if TYPE_CHECKING:
    from robotsix_auto_mail.config import MailAccountsConfig

    class _ProbesHost(BaseHTTPRequestHandler):
        """Type-checking surface: attributes/methods this mixin reads off ``self``.

        ``BaseHTTPRequestHandler`` supplies ``path``; the remaining members
        come from ``BoardHandler.__init__`` and the ``HandlersHTTPMixin``
        sibling, all present on the concrete class.
        """

        db_path: str
        accounts: MailAccountsConfig | None

        def _send_response(
            self,
            body: bytes | str,
            status: int = 200,
            content_type: str = "text/plain; charset=utf-8",
        ) -> None: ...

        def _serve_json(
            self, payload: Mapping[str, object], status: int = 200
        ) -> None: ...

        def _bad_request(self, message: str) -> None: ...

    _ProbesMixinBase = _ProbesHost
else:
    _ProbesMixinBase = object

logger = logging.getLogger(__name__)


class HandlersProbesMixin(_ProbesMixinBase):
    """Local non-service GET endpoints for the board request handler.

    Mixed into :class:`~robotsix_auto_mail.server.handlers.BoardHandler`
    alongside the other handler mixins; the ``db_path`` / ``accounts``
    attributes are supplied by ``BoardHandler.__init__``.
    """

    def _serve_chat_skill(self) -> None:
        """Serve GET /chat-skill — Claude SKILL.md for the chat-access standard."""
        self._send_response(
            _STATIC_CHAT_SKILL_MD,
            content_type="text/markdown; charset=utf-8",
        )

    def _serve_accounts(self) -> None:
        """Serve GET /accounts — list configured mail accounts as JSON.

        Returns ``{"accounts": [{"id": …, "address": …, "label": …,
        "healthy": …}, …]}``.  Read-only — no side effects.
        """
        from robotsix_auto_mail.db.queries import get_account_health

        if self.accounts is None:
            self._serve_json({"accounts": []})
            return

        result: list[dict[str, object]] = []
        for account in self.accounts.accounts:
            healthy: bool | None = None
            try:
                with _with_db(account.config.db_path, skip_migrations=True) as conn:
                    health = get_account_health(conn)
                if health is not None:
                    healthy = health.get("status") == "ok"
            except Exception:
                logger.debug(
                    "Could not check health for account %s",
                    account.account_id,
                    exc_info=True,
                )
            result.append(
                {
                    "id": account.account_id,
                    "address": account.config.username,
                    "label": account.label,
                    "healthy": healthy,
                }
            )

        self._serve_json({"accounts": result})

    def _serve_health(self) -> None:
        """Serve GET /health — liveness check."""
        self._serve_json({"status": "ok"}, status=200)

    def _serve_llm_provider_status(self) -> None:
        """Serve GET /llm/provider-status — llmio provider-failover state.

        Surfaces which provider slot (default Anthropic / fallback
        OpenRouter) is serving LLM calls and, while failover is armed,
        when the default slot returns.
        """
        from robotsix_llmio.core import get_failover_status

        self._serve_json(get_failover_status().model_dump(mode="json"), status=200)

    def _serve_ready(self) -> None:
        """Serve GET /readyz — readiness check (verifies the SQLite store)."""
        try:
            with _with_db(self.db_path) as conn:
                conn.execute("SELECT 1")
        except Exception as exc:  # datastore unreachable
            self._serve_json({"status": "unavailable", "error": str(exc)}, status=503)
            return
        self._serve_json({"status": "ready"}, status=200)

    def _serve_archive_log(self) -> None:
        """Serve GET /archive-log — read-only archive audit trail.

        Query params:
        - ``limit`` (int, default 100): max entries to return.
        - ``since`` (ISO 8601): only entries archived at or after this time.
        - ``folder`` (str): only entries whose ``dest_folder`` equals this value.
        """
        from robotsix_auto_mail.db import list_archive_audit_entries

        params = parse_qs(urlsplit(self.path).query)
        limit_str = params.get("limit", ["100"])[0]
        since = params.get("since", [None])[0]
        folder = params.get("folder", [None])[0]

        try:
            limit = int(limit_str)
        except ValueError, TypeError:
            self._bad_request("limit must be an integer")
            return

        if limit < 1 or limit > 1000:
            self._bad_request("limit must be between 1 and 1000")
            return

        with _with_db(self.db_path) as conn:
            entries = list_archive_audit_entries(
                conn, limit=limit, since=since, folder=folder
            )
        self._serve_json({"entries": entries}, status=200)

    def _serve_probe_health(self) -> None:
        """Serve GET /probe-health — on-demand IMAP + SMTP connectivity probe.

        Iterates all configured accounts, probes each one, persists the result
        in each account's ``account_health`` watermark, and returns a JSON
        summary.
        """
        from robotsix_auto_mail.core.health import probe_account, utcnow
        from robotsix_auto_mail.db.queries import write_account_health

        accounts = self.accounts
        if accounts is None:
            self._serve_json({"accounts": {}}, status=200)
            return

        result: dict[str, dict[str, str | None]] = {}
        for account in accounts.accounts:
            status, error = probe_account(account.config)
            with _with_db(account.config.db_path) as conn:
                write_account_health(
                    conn,
                    status=status,
                    error=error,
                    checked_at=utcnow(),
                )
            result[account.account_id] = {"status": status, "error": error}

        self._serve_json({"accounts": result}, status=200)
