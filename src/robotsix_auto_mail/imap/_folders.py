"""Mailbox/folder-management IMAP primitives.

Extracted from :mod:`robotsix_auto_mail.imap.client` so ``ImapClient`` can
stay focused on connection lifecycle, message retrieval, and single-message
mutation.  The primitives here live in a mixin (:class:`FolderOpsMixin`)
whose methods operate only on ``self._imap`` (a raw ``imaplib.IMAP4``
connection) plus the shared parsing/encoding helpers — they hold no
dependency on ``ImapClient`` internals.  ``ImapClient`` inherits the mixin,
so every external ``client.list_folders()`` / ``client.select_folder()`` /
etc. call resolves unchanged.
"""

from __future__ import annotations

import contextlib
import imaplib

from ._parsing import _parse_appenduid
from .errors import ImapError
from .mailbox import MailboxInfo, _parse_list_line  # lgtm[py/unsafe-cyclic-import]
from .utils import _encode_mailbox


class FolderOpsMixin:
    """Mailbox/folder-management primitives operating on ``self._imap``.

    ``self._imap`` is the raw ``imaplib.IMAP4`` connection owned by
    ``ImapClient``; it is declared here (rather than in the client) so the
    mixin methods type-check independently of their host class.
    """

    _imap: imaplib.IMAP4 | None

    def list_folders(self) -> list[MailboxInfo]:
        """Issue ``LIST "" "*"`` and return parsed mailbox metadata.

        Returns:
            A list of ``MailboxInfo`` objects describing every mailbox
            visible to the authenticated user.

        Raises:
            ImapError: If the client is not connected or the server
                returns a non-OK response.
        """
        if self._imap is None:
            raise ImapError("Not connected")
        status, data = self._imap.list()
        if status != "OK":
            raise ImapError(f"LIST command failed: {status}")
        result: list[MailboxInfo] = []
        for line in data:
            if isinstance(line, bytes):
                result.append(_parse_list_line(line))
        return result

    def select_folder(self, name: str) -> int:
        """Select a mailbox and return the message count.

        Args:
            name: Mailbox name (e.g. ``"INBOX"``).

        Returns:
            The number of messages in the mailbox, or ``0`` when the
            server does not provide an EXISTS count in the response.

        Raises:
            ImapError: If the client is not connected or the server
                returns a non-OK response.
        """
        if self._imap is None:
            raise ImapError("Not connected")
        status, data = self._imap.select(_encode_mailbox(name))
        if status != "OK":
            raise ImapError(f"SELECT '{name}' failed: {status}")
        if data and data[0]:
            try:
                return int(data[0])
            except (ValueError, TypeError):  # fmt: skip
                return 0
        return 0

    def select_folder_and_uidvalidity(self, name: str) -> tuple[int, int | None]:
        """Select a mailbox and return ``(message_count, uidvalidity)``.

        ``UIDVALIDITY`` is the server's UID-namespace generation for the
        mailbox (RFC 3501 §2.3.1.1). It only changes when the server
        renumbers UIDs (mailbox recreated/restored, some server
        maintenance) — and when it does, any stored UID watermark from the
        old namespace is meaningless. Callers persist this value and reset
        their UID watermark on a mismatch so incremental fetch keeps working.

        Returns the ``UIDVALIDITY`` as an ``int`` when the server advertises
        it on ``SELECT`` (all RFC-3501 servers do), or ``None`` when it is
        absent or unparseable — in which case callers must leave their UID
        watermark untouched rather than guess.

        Args:
            name: Mailbox name (e.g. ``"INBOX"``).

        Raises:
            ImapError: If the client is not connected or the ``SELECT``
                returns a non-OK response.
        """
        count = self.select_folder(name)
        if self._imap is None:  # pragma: no cover - select_folder already guards
            raise ImapError("Not connected")
        _typ, data = self._imap.response("UIDVALIDITY")
        uidvalidity: int | None = None
        if data and data[0]:
            try:
                uidvalidity = int(data[0])
            except (ValueError, TypeError):  # fmt: skip
                uidvalidity = None
        return count, uidvalidity

    def status_folder(self, name: str) -> tuple[int | None, int | None]:
        """Return ``(messages, unseen)`` counts for *name* via IMAP ``STATUS``.

        Issues ``STATUS <name> (MESSAGES UNSEEN)`` — a read-only, non-selecting
        mailbox query that works for every folder without changing the
        currently-selected mailbox.  Servers that do not advertise ``STATUS``
        (or that reject it for a ``\\Noselect`` container) raise
        :class:`ImapError`, which callers should treat as "counts not cheaply
        available" and omit.

        Args:
            name: Mailbox name (e.g. ``"INBOX"``).

        Returns:
            A ``(messages, unseen)`` pair, either component ``None`` when the
            server did not supply it.

        Raises:
            ImapError: If not connected or the server returns a non-OK status.
        """
        if self._imap is None:
            raise ImapError("Not connected")
        status, data = self._imap.status(_encode_mailbox(name), "(MESSAGES UNSEEN)")
        if status != "OK":
            raise ImapError(f"STATUS '{name}' failed: {status}")

        messages: int | None = None
        unseen: int | None = None
        for line in data:
            if not isinstance(line, bytes):
                continue
            text = line.decode("utf-8", errors="replace")
            start = text.find("(")
            end = text.rfind(")")
            if start < 0 or end <= start:
                continue
            tokens = text[start + 1 : end].split()
            # tokens alternate KEY VALUE, e.g. ``MESSAGES 5 UNSEEN 2``.
            for i in range(0, len(tokens) - 1, 2):
                key = tokens[i].upper()
                if key == "MESSAGES":
                    with contextlib.suppress(ValueError):
                        messages = int(tokens[i + 1])
                elif key == "UNSEEN":
                    with contextlib.suppress(ValueError):
                        unseen = int(tokens[i + 1])
        return messages, unseen

    def create_folder(self, name: str) -> None:
        """Create a mailbox (folder) on the server, idempotently.

        Issues an IMAP ``CREATE``.  When the server responds with a
        non-OK status the folder may already exist (servers commonly
        reply ``NO`` with text containing ``ALREADYEXISTS`` /
        ``already exists``).  In that case the existing folder is
        treated as success: the folder list is re-fetched and, if a
        mailbox with the same name is present, the method returns
        silently.

        Args:
            name: Mailbox name to create (e.g.
                ``"robotsix-mail-archive/2026"``).

        Raises:
            ImapError: If the client is not connected, or the server
                returns a non-OK status and no mailbox with ``name``
                exists in the folder list.
        """
        if self._imap is None:
            raise ImapError("Not connected")
        status, _data = self._imap.create(_encode_mailbox(name))
        if status == "OK":
            self._subscribe(name)
            return
        # Inspect the response data for an ALREADYEXISTS signal (common on
        # Dovecot, Courier, etc.).  If the server tells us the folder
        # already exists we can return immediately without re-listing.
        response_text = b"".join(_data).decode("utf-8", errors="replace").strip()
        lowered = response_text.lower()
        if "alreadyexists" in lowered or "already exists" in lowered:
            self._subscribe(name)
            return
        # Non-OK without an ALREADYEXISTS signal: the folder may still
        # already exist despite a non-specific NO.  Re-list and check.
        for folder in self.list_folders():
            if folder.name == name:
                self._subscribe(name)
                return
        raise ImapError(f"CREATE '{name}' failed: {status} — {response_text}")

    def delete_folder(self, name: str) -> None:
        """Delete a mailbox (folder) on the server.

        Issues an IMAP ``DELETE``.  The folder must be empty (contain
        no messages and no sub-folders) — most servers reject deletion
        of non-empty folders.  Unsubscribes on success.

        Args:
            name: Mailbox name to delete (e.g.
                ``"robotsix-mail-archive/empty-folder"``).

        Raises:
            ImapError: If the client is not connected, or the server
                returns a non-OK status.
        """
        if self._imap is None:
            raise ImapError("Not connected")
        status, _data = self._imap.delete(_encode_mailbox(name))
        if status == "OK":
            self._unsubscribe(name)
            return
        response_text = b"".join(_data).decode("utf-8", errors="replace").strip()
        raise ImapError(f"DELETE '{name}' failed: {status} — {response_text}")

    def rename_folder(self, old_name: str, new_name: str) -> None:
        """Rename a mailbox (folder) on the server in place.

        Issues an IMAP ``RENAME``.  The operation is atomic and preserves
        all messages and sub-folders within the renamed mailbox.  If
        *new_name* already exists the server will typically reject the
        rename (RFC 3501 §6.3.5).

        Args:
            old_name: Current mailbox name (e.g.
                ``"robotsix-mail-archive/Orders"``).
            new_name: New mailbox name (e.g.
                ``"robotsix-mail-archive/Commandes"``).

        Raises:
            ImapError: If the client is not connected, or the server
                returns a non-OK status.
        """
        if self._imap is None:
            raise ImapError("Not connected")
        status, _data = self._imap.rename(
            _encode_mailbox(old_name), _encode_mailbox(new_name)
        )
        if status == "OK":
            self._unsubscribe(old_name)
            self._subscribe(new_name)
            return
        response_text = b"".join(_data).decode("utf-8", errors="replace").strip()
        raise ImapError(
            f"RENAME '{old_name}' -> '{new_name}' failed: {status} — {response_text}"
        )

    def append_message(
        self,
        mailbox: str,
        message_bytes: bytes,
        *,
        flags: str = "",
    ) -> int | None:
        """Append a raw MIME message to *mailbox*.

        Uses IMAP ``APPEND`` to write a complete RFC-5322 message into
        the target mailbox.  Typical use: saving a composed draft into
        the account's Drafts folder.

        Args:
            mailbox: Target mailbox name (e.g. ``"[Gmail]/Drafts"``).
            message_bytes: The raw RFC-5322 message as bytes.
            flags: Optional IMAP flags string (e.g. ``"(\\Draft)"``).

        Returns:
            The UID assigned by the server when the ``APPENDUID``
            response code is present (RFC 4315 / UIDPLUS), or
            ``None`` when the server does not advertise UIDPLUS or
            the response does not include an ``APPENDUID`` code.

        Raises:
            ImapError: If the client is not connected or the APPEND
                fails.
        """
        if self._imap is None:
            raise ImapError("Not connected")
        status, data = self._imap.append(
            _encode_mailbox(mailbox),
            flags or None,
            None,
            message_bytes,
        )
        if status != "OK":
            response_text = b"".join(data).decode("utf-8", errors="replace").strip()
            raise ImapError(f"APPEND to '{mailbox}' failed: {status} — {response_text}")
        return _parse_appenduid(data)

    def _subscribe(self, name: str) -> None:
        """Subscribe to *name*; ignore failure silently."""
        if self._imap is None:
            return
        with contextlib.suppress(Exception):
            self._imap.subscribe(_encode_mailbox(name))

    def _unsubscribe(self, name: str) -> None:
        """Unsubscribe from *name*; ignore failure silently."""
        if self._imap is None:
            return
        with contextlib.suppress(Exception):
            self._imap.unsubscribe(_encode_mailbox(name))
