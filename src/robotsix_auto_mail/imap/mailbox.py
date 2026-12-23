"""Mailbox model and parsing / resolution helpers.

Contains the ``MailboxInfo`` dataclass, special-use detection, LIST-line
parsing, and the cross-folder / fallback UID resolution helpers.  These
type their ``client`` argument against a small :class:`typing.Protocol`
(``_FolderOps``) instead of importing ``ImapClient``, so the module stays
a leaf in the import graph (``utils`` ← ``mailbox`` ← ``client``) with no
``mailbox -> client`` edge (which previously formed the import cycle
``_folders -> mailbox -> client -> _folders``).
"""

from __future__ import annotations

import dataclasses
import logging
import shlex
from typing import Protocol

from .errors import ImapMessageNotFoundError
from .utils import imap_utf7_decode

_logger = logging.getLogger(__name__)


class _FolderOps(Protocol):
    """Structural protocol for the subset of ``ImapClient`` the resolve
    helpers rely on.

    Declared as a :class:`typing.Protocol` rather than importing
    ``ImapClient`` so ``mailbox`` stays a leaf module — the helpers call
    only ``select_folder`` / ``search_uids`` / ``list_folders``, so a
    structural type keeps the runtime import graph acyclic.
    """

    def select_folder(self, name: str) -> int: ...

    def search_uids(
        self, criteria: str = "ALL", charset: str | None = None
    ) -> list[int]: ...

    def list_folders(self) -> list[MailboxInfo]: ...


# ---------------------------------------------------------------------------
# MailboxInfo
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class MailboxInfo:
    """Describes a single mailbox (folder) on the IMAP server.

    Attributes:
        name: Decoded mailbox name (e.g. ``"INBOX"``,
            ``"[Gmail]/Sent Mail"``).
        attributes: Tuple of flag strings from the LIST response
            (e.g. ``('\\\\HasNoChildren',)`` for a leaf folder,
            ``('\\\\HasChildren', '\\\\Noselect')`` for a namespace node).
        delimiter: Hierarchy delimiter character (e.g. ``"/"``, or ``""``
            when the server uses a flat namespace).
    """

    name: str
    attributes: tuple[str, ...]
    delimiter: str


#: SPECIAL-USE mailbox attributes (RFC 6154), plus Gmail's non-standard
#: ``\Important`` and the ``\Noselect`` container flag.  A mailbox carrying
#: any of these is a system folder — Gmail surfaces ``[Gmail]/All Mail``,
#: ``[Gmail]/Sent Mail``, ``[Gmail]/Trash`` … (and the ``\Noselect``
#: ``[Gmail]`` parent node) this way — not an archive-topic folder.  Stored
#: lower-cased for case-insensitive matching.
_SPECIAL_USE_ATTRIBUTES = frozenset(
    {
        "\\all",
        "\\archive",
        "\\drafts",
        "\\flagged",
        "\\junk",
        "\\sent",
        "\\trash",
        "\\important",
        "\\noselect",
    }
)


def is_special_use(info: MailboxInfo) -> bool:
    """Return ``True`` when *info* is a system / special-use mailbox.

    Recognises RFC 6154 SPECIAL-USE attributes (``\\All``, ``\\Sent``,
    ``\\Drafts``, ``\\Trash``, ``\\Junk``, ``\\Flagged``, ``\\Archive``),
    Gmail's non-standard ``\\Important``, and ``\\Noselect`` container nodes
    such as Gmail's ``[Gmail]`` parent.  Matching is case-insensitive.
    """
    return any(attr.lower() in _SPECIAL_USE_ATTRIBUTES for attr in info.attributes)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _parse_list_line(line: bytes) -> MailboxInfo:
    """Parse a single IMAP ``LIST`` response line into a ``MailboxInfo``.

    Expected format (RFC 3501)::

        (FLAGS) DELIMITER NAME

    Examples::

        (\\HasNoChildren) "/" "INBOX"
        (\\HasChildren \\Noselect) "/" "[Gmail]"
        () "/" "Sent Mail"
        (\\HasNoChildren) NIL "INBOX"
    """
    text = line.decode("utf-8", errors="replace")

    # Flags are always in the first parenthesised group.
    if not text.startswith("("):
        raise ValueError(f"Invalid LIST response: {text!r}")
    end = text.find(")")
    if end < 0:
        raise ValueError(f"Invalid LIST response: {text!r}")

    flags_str = text[1:end]
    rest = text[end + 1 :].strip()

    # The remaining tokens (delimiter + name) may be quoted or NIL.
    try:
        tokens = shlex.split(rest)
    except ValueError as exc:
        raise ValueError(f"Invalid LIST response: {text!r}") from exc

    if len(tokens) < 2:
        raise ValueError(f"Invalid LIST response: {text!r}")

    # -- flags -----------------------------------------------------------
    if flags_str.strip():
        attributes: tuple[str, ...] = tuple(f.strip() for f in flags_str.split())
    else:
        attributes = ()

    # -- delimiter -------------------------------------------------------
    delimiter = "" if tokens[0].upper() == "NIL" else tokens[0]

    # -- name ------------------------------------------------------------
    name = imap_utf7_decode(tokens[1])

    return MailboxInfo(name=name, attributes=attributes, delimiter=delimiter)


def resolve_uid_with_fallback(
    client: _FolderOps,
    source_folder: str,
    uid: int,
    message_id: str,
) -> int:
    """Return a confirmed UID for *message_id* in *source_folder*.

    First tries the stored *uid*.  If that UID is not found in
    *source_folder*, falls back to a ``HEADER Message-ID`` search
    (UIDs can shift when servers renumber).  Raises
    ``ImapMessageNotFoundError`` if neither approach finds the
    message.

    The caller must have already selected a folder or be prepared
    for this function to select *source_folder*.
    """
    client.select_folder(source_folder)
    if client.search_uids(f"UID {uid}"):
        return uid
    # Fallback: UID may have shifted — search by Message-ID header.
    found = client.search_uids(f'HEADER Message-ID "{message_id}"')
    if found:
        return found[0]
    raise ImapMessageNotFoundError(
        f"UID {uid} not found in {source_folder!r} (Message-ID fallback also failed)"
    )


_WASTE_FOLDER_PATTERNS: frozenset[str] = frozenset(
    {
        "trash",
        "deleted items",
        "deleted messages",
        "bin",
        "papierkorb",
        "gelöschte objekte",
        "éléments supprimés",
        "elementi eliminati",
        "junk",
        "spam",
        "bulk mail",
        "junk e-mail",
        "courrier indésirable",
    }
)


def _is_waste_folder(name: str) -> bool:
    """Return ``True`` when *name* is a Trash or Junk folder.

    Case-insensitive substring match against a frozen set of known
    patterns covering English, German, French, and Italian.
    """
    lowered = name.lower()
    return any(pattern in lowered for pattern in _WASTE_FOLDER_PATTERNS)


def cross_folder_resolve(
    client: _FolderOps,
    message_id: str,
    source_folder: str | None = None,
) -> tuple[str, int] | None:
    """Search all non-waste folders for *message_id* via its header.

    When *source_folder* is given, it is checked first:
    - If the message is found there (possibly under a new UID after a
      ``UIDVALIDITY`` change), return ``(source_folder, uid)`` immediately.
    - If *source_folder* cannot be selected (``ImapError``, e.g. folder was
      deleted), fall through to the full-folder search.
    - If *source_folder* is selectable but the message is absent, fall
      through to the full-folder search (skipping *source_folder* to avoid
      a duplicate ``SELECT``).

    Calls ``list_folders()``, skips folders where
    ``_is_waste_folder(name)`` is ``True``, selects each remaining folder
    and runs ``UID SEARCH HEADER Message-ID``.  Returns ``(folder_name,
    uid)`` for the first match, or ``None`` when no non-waste folder
    contains the message.

    Non-selectable container nodes (those carrying ``\\Noselect``, e.g.
    Gmail's ``[Gmail]`` namespace parent) are skipped — ``SELECT``-ing them
    fails with ``NO`` and is not a real resolution target.

    Propagates ``ImapError`` (and subclasses) on connection/auth/protocol
    failures — it never swallows transient errors.
    """
    # -- Optional same-folder first check ---------------------------------
    if source_folder is not None:
        try:
            client.select_folder(source_folder)
            uids = client.search_uids(f'HEADER Message-ID "{message_id}"')
            if uids:
                return (source_folder, uids[0])
        except Exception:
            # ImapError (or other unexpected failure) on the explicit
            # source-folder SELECT / SEARCH — fall through to the
            # full-folder search below.
            _logger.debug(
                "Source-folder search failed, falling back to"
                " full-folder search source_folder=%s message_id=%s",
                source_folder,
                message_id,
                exc_info=True,
            )

    # -- Full-folder search -----------------------------------------------
    for folder in client.list_folders():
        if _is_waste_folder(folder.name):
            continue
        if any(attr.lower() == "\\noselect" for attr in folder.attributes):
            continue
        # Skip source_folder when it was already checked above.
        if source_folder is not None and folder.name == source_folder:
            continue
        client.select_folder(folder.name)
        uids = client.search_uids(f'HEADER Message-ID "{message_id}"')
        if uids:
            return (folder.name, uids[0])
    return None
