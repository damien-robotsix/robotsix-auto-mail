"""Request handler and factory for the board server.

``BoardHandler`` is a thin routing shell that inherits from
:class:`http.server.BaseHTTPRequestHandler` plus three mixins that carry the
HTTP-infrastructure, request-guard and local-endpoint methods moved out of
the handler class:

- :class:`~robotsix_auto_mail.server.handlers_http.HandlersHTTPMixin` — the
  response sinks (``_send_response``, ``_redirect``, ``_serve_json``,
  ``_problem``, ``_send_security_headers``), the 4xx problem responders
  (``_not_found``, ``_bad_request``) and ``log_message``.
- :class:`~robotsix_auto_mail.server.handlers_guards.HandlersGuardsMixin` —
  per-request account selection (``_select_account``) and the shared archive
  guards (``_effective_archive_root``, ``_require_imap_configured``,
  ``_validate_archive_path``) that the services reach through the request
  context.
- :class:`~robotsix_auto_mail.server.handlers_probes.HandlersProbesMixin` —
  the local non-service GET endpoints (``_serve_chat_skill``,
  ``_serve_accounts``, ``_serve_health``, ``_serve_llm_provider_status``,
  ``_serve_ready``, ``_serve_archive_log``, ``_serve_probe_health``).

The public API (``BoardHandler``, ``make_board_handler``) is unchanged.

Composition architecture
-------------------------
All endpoint logic lives in stateless *services*
(``server/_*_service.py``), each a
:class:`~robotsix_auto_mail.server._services.Service` subclass, held in a
:class:`~robotsix_auto_mail.server._services.ServiceContainer` that is built
once per :func:`make_board_handler` call and exposed as ``self._services``.
Every service method receives the running handler as a request *context*
(:class:`~robotsix_auto_mail.server._board_handler_protocol.RequestContext`)
and reads all per-request state (the resolved account, ``_aggregate``, the
transport, the response sinks) off it, never off the service instance — so a
single per-connection container is safe.  The routing tables dispatch each
path to ``self._services.get(SomeService).handle_...(ctx)``.  The shared
request helpers ``parse_request_body`` and ``handle_post_action`` live in
:mod:`robotsix_auto_mail.server._request_helpers`.
"""

from __future__ import annotations

import functools
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler
from typing import TYPE_CHECKING, cast
from urllib.parse import unquote, urlsplit

from robotsix_auto_mail.config import MailAccountsConfig, MailConfig
from robotsix_auto_mail.server._account_service import AccountService
from robotsix_auto_mail.server._action_service import ActionService
from robotsix_auto_mail.server._archive_service import ArchiveService
from robotsix_auto_mail.server._archive_view_service import ArchiveViewService
from robotsix_auto_mail.server._attachment_service import AttachmentService
from robotsix_auto_mail.server._auth_service import AuthService
from robotsix_auto_mail.server._batch_service import BatchService
from robotsix_auto_mail.server._compose_service import ComposeService
from robotsix_auto_mail.server._config_service import ConfigService
from robotsix_auto_mail.server._ingest_service import IngestService
from robotsix_auto_mail.server._mailbox_service import MailboxService
from robotsix_auto_mail.server._reconcile_service import ReconcileService
from robotsix_auto_mail.server._sent_service import SentService
from robotsix_auto_mail.server._services import ServiceContainer
from robotsix_auto_mail.server._settings_service import SettingsService
from robotsix_auto_mail.server._triage_service import TriageService
from robotsix_auto_mail.server._view_service import ViewService
from robotsix_auto_mail.server.handlers_guards import HandlersGuardsMixin
from robotsix_auto_mail.server.handlers_http import HandlersHTTPMixin
from robotsix_auto_mail.server.handlers_probes import HandlersProbesMixin

if TYPE_CHECKING:
    from robotsix_auto_mail.server._board_handler_protocol import RequestContext


class BoardHandler(
    HandlersHTTPMixin, HandlersGuardsMixin, HandlersProbesMixin, BaseHTTPRequestHandler
):
    """Request handler for the robotsix-auto-mail board server.

    Routes ``GET /`` to a 301 redirect to ``/board``, ``GET /board`` to
    the kanban board HTML page, and everything else to 404.  The target
    SQLite database is injected per-instance via ``db_path``.
    """

    def __init__(
        self,
        *args: object,
        db_path: str,
        mail_config: MailConfig | None = None,
        accounts: MailAccountsConfig | None = None,
        **kwargs: object,
    ) -> None:
        # Set attributes BEFORE calling ``super().__init__`` because
        # ``BaseHTTPRequestHandler.__init__`` invokes ``handle()``
        # synchronously, which dispatches to ``do_GET``/``do_POST``.
        self.db_path = db_path
        self.mail_config = mail_config
        self.accounts = accounts
        # ``Set-Cookie`` value emitted by the response sinks when a
        # request selected an account via ``?account=`` (set by
        # ``_select_account``); ``None`` means no cookie is written.
        self._account_cookie: str | None = None
        # Resolved current account id for the in-flight request (set by
        # ``_select_account``); ``None`` when ``_select_account`` is not
        # called (accounts is ``None``).
        self._current_account_id: str | None = None
        # Aggregate mode flag — set to ``True`` when the request resolves to
        # the global (all-accounts) board view.
        self._aggregate: bool = False
        # Composition-era service container, holding the stateless endpoint
        # services wired with the injected dependencies.  Built here — before
        # ``super().__init__`` synchronously dispatches ``do_GET``/``do_POST``
        # via ``handle()`` — so it is always available during request
        # dispatch.  Services read per-request state (the resolved account,
        # ``_aggregate``, the transport) off this handler, never off
        # themselves, so a per-connection container is safe.  See
        # ``_request_helpers`` for the mixin→service migration recipe.
        self._services = ServiceContainer(
            db_path=db_path,
            mail_config=mail_config,
            accounts=accounts,
        )
        super().__init__(*args, **kwargs)  # type: ignore[arg-type]

    def do_GET(self) -> None:
        """Route GET requests via an ordered (predicate → handler) table."""
        # Migrated endpoints are dispatched through ``self._services``; the
        # running handler is the request *context* (``RequestContext`` — the
        # same structural surface as ``BoardHandlerProtocol``).  The cast is a
        # no-op at runtime that lets the concrete handler be passed where the
        # narrow protocol is expected.
        ctx = cast("RequestContext", self)
        # /auth-status is cross-account by design — handle before
        # _select_account() so it works regardless of the session account.
        if self.path.split("?")[0] == "/auth-status":
            self._services.get(AuthService).handle_auth_status(ctx)
            return
        # /add-account is also cross-account — handle before
        # _select_account() so account creation works even with zero accounts.
        if self.path.split("?")[0] == "/add-account":
            self._services.get(AccountService).serve_add_account(ctx)
            return
        # /accounts is cross-account by design — list every configured
        # mailbox regardless of the session account.
        if urlsplit(self.path).path == "/accounts":
            self._serve_accounts()
            return
        # The config surface covers every account at once, so it must be
        # reachable before an account is selected (and with none configured).
        if urlsplit(self.path).path == "/config":
            self._services.get(SettingsService).handle_get_config(ctx)
            return
        if urlsplit(self.path).path == "/config/versions":
            self._services.get(SettingsService).handle_get_config_versions(ctx)
            return
        if self.accounts is not None and not self._select_account():
            return
        # Dispatch on the bare path so ``?account=<id>`` query strings do
        # not defeat route matching (``self.path`` retains the query for
        # the existing query parsing inside individual handlers).
        path = urlsplit(self.path).path
        routes: list[tuple[Callable[[str], bool], Callable[[], None]]] = [
            (lambda p: p == "/", lambda: self._redirect("/board")),
            (
                lambda p: p == "/board",
                lambda: self._services.get(ViewService).serve_board(ctx),
            ),
            (
                lambda p: p == "/board-content",
                lambda: self._services.get(ViewService).serve_board_content(ctx),
            ),
            (
                lambda p: p.startswith("/board-cards/") and p.endswith("/body"),
                lambda: self._services.get(ViewService).serve_board_card_body(ctx),
            ),
            (
                lambda p: p == "/board-cards",
                lambda: self._services.get(ViewService).serve_board_cards(ctx),
            ),
            (lambda p: p == "/chat-skill", self._serve_chat_skill),
            (lambda p: p == "/health", self._serve_health),
            (lambda p: p == "/healthz", self._serve_health),
            (lambda p: p == "/ready", self._serve_ready),
            (lambda p: p == "/readyz", self._serve_ready),
            (
                lambda p: p == "/settings-panel",
                lambda: self._services.get(SettingsService).serve_settings_panel(ctx),
            ),
            (
                lambda p: p == "/probe-health",
                self._serve_probe_health,
            ),
            (
                lambda p: p == "/llm/provider-status",
                self._serve_llm_provider_status,
            ),
            (
                lambda p: p == "/archive-folders",
                lambda: self._services.get(ArchiveViewService).serve_archive_folders(
                    ctx
                ),
            ),
            (lambda p: p == "/archive-log", self._serve_archive_log),
            (
                lambda p: p == "/archive/message",
                lambda: self._services.get(ArchiveViewService).serve_archive_message(
                    ctx
                ),
            ),
            (
                lambda p: p.startswith("/archive/") and p.endswith("/messages"),
                lambda: self._services.get(ArchiveViewService).serve_archive_messages(
                    ctx,
                    folder=unquote(
                        urlsplit(self.path).path[len("/archive/") : -len("/messages")]
                    ),
                ),
            ),
            (
                lambda p: p == "/sent/messages",
                lambda: self._services.get(SentService).serve_sent_messages(ctx),
            ),
            (
                lambda p: p == "/sent/message",
                lambda: self._services.get(SentService).serve_sent_message(ctx),
            ),
            (
                lambda p: p == "/message/body",
                lambda: self._services.get(MailboxService).serve_message_body(ctx),
            ),
            (
                lambda p: p == "/folders",
                lambda: self._services.get(MailboxService).serve_folders(ctx),
            ),
            (
                lambda p: p == "/search",
                lambda: self._services.get(MailboxService).serve_search(ctx),
            ),
            (
                lambda p: p.startswith("/static/"),
                lambda: self._services.get(ViewService).serve_static(ctx),
            ),
            (
                lambda p: p.startswith("/email/") and p.endswith("/status"),
                lambda: self._services.get(ViewService).serve_email_status(ctx),
            ),
            (
                lambda p: p.startswith("/email/"),
                lambda: self._services.get(ViewService).serve_email_detail(ctx),
            ),
            (
                lambda p: p.startswith("/archive-proposal/"),
                lambda: self._services.get(ArchiveViewService).serve_archive_proposal(
                    ctx
                ),
            ),
        ]
        for matches, handler in routes:
            if matches(path):
                handler()
                return
        self._not_found()

    def do_POST(self) -> None:
        """Route POST requests via an exact-match table."""
        # Migrated endpoints are dispatched through ``self._services``; the
        # running handler is the request *context* (``RequestContext`` — the
        # same structural surface as ``BoardHandlerProtocol``).  The cast is a
        # no-op at runtime that lets the concrete handler be passed where the
        # narrow protocol is expected.
        ctx = cast("RequestContext", self)
        # /auth-start is cross-account by design — handle before
        # _select_account() so it works regardless of the session account.
        if urlsplit(self.path).path == "/auth-start":
            self._services.get(AuthService).handle_auth_start(ctx)
            return
        # /add-account is also cross-account — handle before
        # _select_account() so account creation works even with zero accounts.
        if urlsplit(self.path).path == "/add-account":
            self._services.get(AccountService).handle_add_account(ctx)
            return
        # /delete-account is also cross-account — handle before
        # _select_account() so account deletion works even when the
        # deleted account is not the currently-selected one.
        if urlsplit(self.path).path == "/delete-account":
            self._services.get(SettingsService).handle_delete_account(ctx)
            return
        # Rollback covers every account at once — same reasoning as GET /config.
        if urlsplit(self.path).path == "/config/rollback":
            self._services.get(SettingsService).handle_config_rollback(ctx)
            return
        if self.accounts is not None and not self._select_account():
            return
        # Dispatch on the bare path so ``?account=<id>`` query strings do
        # not defeat exact-match routing.
        path = urlsplit(self.path).path

        # Prefix-based POST routes (before exact-match table).
        if path.startswith("/email/") and path.endswith("/attachments/to-file-hub"):
            # Extract message_id from /email/<message_id>/attachments/to-file-hub
            suffix = "/attachments/to-file-hub"
            message_id = unquote(path[len("/email/") : -len(suffix)])
            if message_id:
                self._services.get(AttachmentService).handle_push_to_file_hub(
                    ctx, message_id
                )
                return

        # Periodic-trigger decision — Option A (on-demand endpoint
        # only): no background/periodic runner is added.  The
        # deterministic ``check_config_sync.py`` remains the fast, free,
        # blocking CI gate; the LLM agent is an optional advisory tool,
        # so it does not need to run on a schedule.  The board server is
        # a single-threaded ``BaseHTTPRequestHandler``/``HTTPServer``
        # with no scheduler — adding a ``while True``/``time.sleep`` loop
        # would block request serving and is out of scope.  External
        # schedulers (cron, systemd timer) can simply POST to
        # ``/config-sync``, which fully satisfies optional periodic
        # invocation without new in-process machinery.  Option B (an
        # in-process periodic runner) is explicitly deferred.
        routes: dict[str, Callable[[], None]] = {
            "/move": lambda: self._services.get(ActionService).handle_move(ctx),
            "/delete": lambda: self._services.get(ActionService).handle_delete(ctx),
            "/archive": lambda: self._services.get(ArchiveService).handle_archive(ctx),
            "/archive-move": lambda: self._services.get(
                ArchiveService
            ).handle_archive_move(ctx),
            "/archive-delete": lambda: self._services.get(
                ArchiveService
            ).handle_archive_delete(ctx),
            "/archive-message-delete": lambda: self._services.get(
                ArchiveService
            ).handle_archive_message_delete(ctx),
            "/archive-rename": lambda: self._services.get(
                ArchiveService
            ).handle_archive_rename(ctx),
            "/archive-create": lambda: self._services.get(
                ArchiveService
            ).handle_archive_create(ctx),
            "/batch-delete": lambda: self._services.get(
                BatchService
            ).handle_batch_delete(ctx),
            "/batch-archive": lambda: self._services.get(
                BatchService
            ).handle_batch_archive(ctx),
            "/batch-archive-folder": lambda: self._services.get(
                BatchService
            ).handle_batch_archive_folder(ctx),
            "/config-sync": lambda: self._services.get(
                ConfigService
            ).handle_config_sync(ctx),
            "/run-triage": lambda: self._services.get(TriageService).handle_run_triage(
                ctx
            ),
            "/reconcile": lambda: self._services.get(ReconcileService).handle_reconcile(
                ctx
            ),
            "/force-fetch": lambda: self._services.get(
                IngestService
            ).handle_force_fetch(ctx),
            "/force-triage-column": lambda: self._services.get(
                TriageService
            ).handle_force_triage_column(ctx),
            "/archive-proposal": lambda: self._services.get(
                ConfigService
            ).handle_archive_proposal(ctx),
            "/save-notes": lambda: self._services.get(ActionService).handle_save_notes(
                ctx
            ),
            "/compose-draft": lambda: self._services.get(
                ComposeService
            ).handle_compose_draft(ctx),
        }
        # Dispatch on the bare path so ``?account=<id>`` query strings do
        # not defeat exact-match routing.
        handler = routes.get(urlsplit(self.path).path)
        if handler is None:
            self._not_found()
            return
        handler()

    def do_PUT(self) -> None:
        """Route PUT requests — the config surface is the only one."""
        ctx = cast("RequestContext", self)
        if urlsplit(self.path).path == "/config":
            self._services.get(SettingsService).handle_put_config(ctx)
            return
        self._not_found()


def make_board_handler(
    db_path: str,
    mail_config: MailConfig | None = None,
    *,
    accounts: MailAccountsConfig | None = None,
) -> functools.partial[BoardHandler]:
    """Return a callable that builds a ``BoardHandler`` wired to *db_path*.

    ``HTTPServer`` calls the result as ``handler(request, client_address,
    server)``; the returned ``functools.partial`` binds *db_path* and
    *mail_config* as keyword arguments so the standard three positional
    args still flow through to ``BoardHandler.__init__``.

    When *accounts* is provided, the handler additionally resolves the
    target account per request (query param / cookie / first account),
    and *db_path*/*mail_config* act as the pre-resolution defaults.  When
    *accounts* is ``None`` the partial binds only ``db_path`` and
    ``mail_config`` so existing callers and tests observe an unchanged
    keyword set.

    """
    if accounts is None:
        return functools.partial(
            BoardHandler,
            db_path=db_path,
            mail_config=mail_config,
        )
    return functools.partial(
        BoardHandler,
        db_path=db_path,
        mail_config=mail_config,
        accounts=accounts,
    )
