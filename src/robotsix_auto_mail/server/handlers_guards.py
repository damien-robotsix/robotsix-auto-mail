"""Request-guard / per-request-state mixin for the board request handler.

Holds the per-request account resolution (``_select_account``,
``_build_account_cookie``), the background-worker launcher
(``_launch_background_worker``) and the shared archive guards
(``_effective_archive_root``, ``_require_imap_configured``,
``_validate_archive_path``).  Mixed into
:class:`~robotsix_auto_mail.server.handlers.BoardHandler`.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import parse_qs, urlsplit

from robotsix_auto_mail.config import (
    DEFAULT_ARCHIVE_ROOT,
    ConfigurationError,
)
from robotsix_auto_mail.server._constants import GLOBAL_VIEW_ACCOUNT_ID
from robotsix_auto_mail.server._request_helpers import launch_background_worker

if TYPE_CHECKING:
    from robotsix_auto_mail.config import MailAccountsConfig, MailConfig
    from robotsix_auto_mail.server._board_handler_protocol import RequestContext

    class _GuardsHost(BaseHTTPRequestHandler):
        """Type-checking surface: attributes/methods this mixin reads off ``self``.

        ``BaseHTTPRequestHandler`` supplies ``path`` / ``headers`` / the send
        sinks; the remaining members come from ``BoardHandler.__init__`` and
        the ``HandlersHTTPMixin`` sibling, all present on the concrete class.
        """

        db_path: str
        mail_config: MailConfig | None
        accounts: MailAccountsConfig | None
        _aggregate: bool
        _account_cookie: str | None
        _current_account_id: str | None

        def _not_found(self) -> None: ...

        def _bad_request(self, message: str) -> None: ...

        def _serve_json(
            self, payload: Mapping[str, object], status: int = 200
        ) -> None: ...

    _GuardsMixinBase = _GuardsHost
else:
    _GuardsMixinBase = object


class HandlersGuardsMixin(_GuardsMixinBase):
    """Request-guard and per-request-state methods for the board request handler.

    Mixed into :class:`~robotsix_auto_mail.server.handlers.BoardHandler`
    alongside the other handler mixins; the ``db_path`` / ``mail_config`` /
    ``accounts`` / ``_aggregate`` / ``_current_account_id`` attributes are
    supplied by ``BoardHandler.__init__``.
    """

    def _select_account(self) -> bool:
        """Resolve the per-request account and bind its DB / mail config.

        Only invoked when ``self.accounts is not None``.  Resolution
        precedence: ``?account=`` query param → ``account`` request
        cookie → first account in configured order (initial view).

        The reserved sentinel ``GLOBAL_VIEW_ACCOUNT_ID`` (``"__all__"``)
        selects the aggregate view instead of a single account.  The
        aggregate view is only entered when explicitly requested via
        ``?account=__all__`` or a pre-existing ``account=__all__`` cookie.

        When there is no ``?account=``, no cookie, and at least one account
        is configured, the handler defaults to the first account in
        configured order and sets the ``account`` cookie so the selection
        persists across subsequent requests.

        An explicit ``?account=<id>`` that is unknown is a hard 404
        (returns ``False`` so the caller skips dispatch).  A stale id
        coming only from the cookie is ignored — cookies must never
        hard-fail a request.  On success, ``self.db_path`` and
        ``self.mail_config`` are rebound to the selected account for the
        duration of the request and a ``Set-Cookie`` is armed when the id
        arrived via the query param.  Returns ``True`` on success.
        """
        accounts = self.accounts
        if accounts is None:  # pragma: no cover - guarded by the caller
            return True
        # Zero configured accounts → nothing to resolve; serve the request
        # account-less so endpoints like /health keep working at startup.
        if not accounts.ids():
            return True
        query = parse_qs(urlsplit(self.path).query)
        query_values = query.get("account")
        query_id = query_values[0] if query_values else None

        cookie_id: str | None = None
        cookie_header = self.headers.get("Cookie")
        if cookie_header:
            morsel = SimpleCookie(cookie_header).get("account")
            if morsel is not None:
                cookie_id = morsel.value

        # -- aggregate-mode resolution -----------------------------------
        if query_id == GLOBAL_VIEW_ACCOUNT_ID:
            self._aggregate = True
            self._account_cookie = self._build_account_cookie(GLOBAL_VIEW_ACCOUNT_ID)
            self._current_account_id = GLOBAL_VIEW_ACCOUNT_ID
            return True

        if cookie_id == GLOBAL_VIEW_ACCOUNT_ID and not query_id:
            self._aggregate = True
            self._current_account_id = GLOBAL_VIEW_ACCOUNT_ID
            return True

        # -- explicit account resolution via query param -----------------
        if query_id is not None:
            try:
                account = accounts.get(query_id)
            except ConfigurationError:
                # Explicit, unknown account → hard 404.
                self._not_found()
                return False
            self.db_path = account.config.db_path
            self.mail_config = account.config
            self._current_account_id = account.account_id
            self._account_cookie = self._build_account_cookie(account.account_id)
            return True

        # -- cookie-based resolution ------------------------------------
        if cookie_id is not None:
            try:
                account = accounts.get(cookie_id)
            except ConfigurationError:
                # Stale/unknown cookie id → fall through to first account.
                pass
            else:
                self.db_path = account.config.db_path
                self.mail_config = account.config
                self._current_account_id = account.account_id
                return True

        # -- fallback: first account in configured order -----------------
        first_account = accounts.accounts[0]
        self.db_path = first_account.config.db_path
        self.mail_config = first_account.config
        self._current_account_id = first_account.account_id
        return True

    def _build_account_cookie(self, account_id: str) -> str:
        """Return a ``Set-Cookie`` value for *account_id*.

        Always includes ``HttpOnly`` (block JavaScript access) and
        ``SameSite=Lax`` (prevent CSRF on state-changing requests).
        ``Secure`` is added when the request arrived via a TLS-terminating
        reverse proxy that sets ``X-Forwarded-Proto: https``.
        """
        suffix = "; Path=/; HttpOnly; SameSite=Lax"
        if self.headers.get("X-Forwarded-Proto") == "https":
            suffix += "; Secure"
        return f"account={account_id}{suffix}"

    def _launch_background_worker(
        self,
        watermark_key: str,
        target: Callable[..., None] | None = None,
        args: tuple[Any, ...] = (),
        *,
        running_check: Callable[[str | None], bool] | None = None,
        precheck: Callable[[Any], bool] | None = None,
        db_path: str | None = None,
        redirect: bool = True,
    ) -> bool:
        """Delegate to the shared ``launch_background_worker`` helper.

        Kept as a handler method so the composition-era services (batch,
        ingest, reconcile, triage) can guard their background work through
        ``ctx._launch_background_worker`` — the shared single-flight watermark
        implementation now lives in :mod:`._request_helpers`.
        """
        return launch_background_worker(
            cast("RequestContext", self),
            watermark_key,
            target,
            args,
            running_check=running_check,
            precheck=precheck,
            db_path=db_path,
            redirect=redirect,
        )

    @property
    def _effective_archive_root(self) -> str:
        """The configured archive root, or the default when no config is set."""
        return (
            self.mail_config.archive_root
            if self.mail_config is not None
            else DEFAULT_ARCHIVE_ROOT
        )

    def _require_imap_configured(self) -> bool:
        """Guard: emit 503 when ``mail_config`` is unset.

        Returns ``True`` when IMAP is configured and the caller may
        proceed; ``False`` when a 503 response has already been sent
        and the caller must ``return`` immediately.
        """
        if self.mail_config is None:
            self._serve_json(
                {"error": "IMAP not configured for this account"},
                status=503,
            )
            return False
        return True

    def _validate_archive_path(self, *folders: str) -> tuple[bool, str]:
        """Guard: reject ``..`` segments in archive folder paths.

        Returns ``(True, archive_root)`` when all *folders* are safe.
        Returns ``(False, "")`` after sending a 400 response when any
        path contains a ``..`` segment.
        """
        archive_root = self._effective_archive_root
        for folder in folders:
            if ".." in folder.split("/"):
                self._bad_request(f"'{folder}' escapes archive root")
                return False, ""
        return True, archive_root
