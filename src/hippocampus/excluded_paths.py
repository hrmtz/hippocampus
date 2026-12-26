"""The one rule for personal.conversation_inject_excluded_paths (#316).

Ingest and SessionStart injection both import this module, so it must stay
free of package imports: stdlib only, no database, no filesystem.
"""
from __future__ import annotations

import unicodedata
from typing import Iterable

EXCLUDED = "excluded"
NOT_EXCLUDED = "not_excluded"
# The folder could not be established, so nobody can say it is not excluded.
UNDETERMINED = "undetermined"


class Unread:
    """Marker in a list of directories: part of the session could not be read,
    so the list may be incomplete. See classify_cwds()."""

    def __init__(self, reason: str) -> None:
        self.reason = reason


UNREAD_LINE = Unread("unparsed top-level line")
UNREAD_ARGS = Unread("unparsed tool arguments")
UNREAD_DEPTH = Unread("depth limit")


def _components(path, *, clamp: bool = False) -> list[str] | None:
    """Lexical components of an absolute path: no symlinks, no filesystem.

    Duplicate and trailing slashes and ``.`` vanish; ``..`` removes the
    component before it. None for a path that is not an absolute string, or
    that climbs above the root (unless ``clamp``, which stops at the root).
    """
    if not isinstance(path, str) or not path.startswith("/"):
        return None
    parts: list[str] = []
    for part in path.split("/"):
        if part in ("", "."):
            continue
        if part != "..":
            parts.append(part)
        elif parts:
            parts.pop()
        elif not clamp:
            return None
    return parts


def _is_users(parts: list[str]) -> bool:
    return bool(parts) and parts[0].casefold() == "users"


def _fold(parts: list[str]) -> list[str]:
    return [unicodedata.normalize("NFC", part.casefold()) for part in parts]


def _with_mirror(row: list[str]) -> list[list[str]]:
    # The same owner works on Linux hosts (/home/<user>) and macOS hosts
    # (/Users/<user>). A folder excluded on one is the same folder on the
    # other, so one stored row covers both, in either direction.
    if len(row) >= 2 and row[0] == "home":
        return [row, ["Users", *row[1:]]]
    if len(row) >= 2 and _is_users(row):
        return [row, ["home", *row[1:]]]
    return [row]


def classify_cwd(cwd, prefixes: Iterable[str]) -> str:
    """EXCLUDED, NOT_EXCLUDED or UNDETERMINED for one working directory.

    - The comparison is by path component, after collapsing ``.``, ``..`` and
      repeated slashes on both sides: ``/home/u/clients`` excludes itself and
      ``/home/u/clients/x``, not ``/home/u/clients2``.
    - Case: macOS file systems are case-insensitive by default, so a
      comparison is case-insensitive when either side is a /Users path and
      case-sensitive otherwise (Linux).
    - UNDETERMINED: a cwd that is missing, empty, not a string, relative, or
      that climbs above the root. The caller must not treat it as allowed.
    - With no stored row nothing can be excluded, so every cwd, even a
      missing one, is NOT_EXCLUDED.

    A stored row is absolute by the table's CHECK; one that is not is ignored,
    and one that climbs above the root is read as the root (excludes all).
    """
    rows = [row for prefix in prefixes
            if (row := _components(prefix, clamp=True)) is not None]
    if not rows:
        return NOT_EXCLUDED
    path = _components(cwd)
    if path is None:
        return UNDETERMINED
    for row in rows:
        for candidate in _with_mirror(row):
            here, there = path, candidate
            if _is_users(path) or _is_users(candidate):
                here, there = _fold(path), _fold(candidate)
            if here[:len(there)] == there:
                return EXCLUDED
    return NOT_EXCLUDED


def classify_cwds(cwds: Iterable, prefixes: Iterable[str]) -> str:
    """One verdict for a session that names several directories.

    The precedence holds over every element: EXCLUDED if any is excluded;
    otherwise UNDETERMINED if any cannot be placed (relative, climbing above
    the root, None, an Unread marker); NOT_EXCLUDED only if all are. One
    placeable directory never clears another that is not.

    None stands for "the place that should name the directory has nothing"
    and counts as unplaceable. An empty string is a field that is present but
    empty: it says nothing and is ignored. A list with no value left is
    UNDETERMINED. With no stored row everything is NOT_EXCLUDED.
    """
    prefixes = tuple(prefixes)
    nothing = classify_cwd(None, prefixes)
    if nothing == NOT_EXCLUDED:  # no rows
        return NOT_EXCLUDED
    results = {UNDETERMINED if isinstance(cwd, Unread) else classify_cwd(cwd, prefixes)
               for cwd in cwds if not (isinstance(cwd, str) and not cwd)}
    for verdict in (EXCLUDED, UNDETERMINED):
        if verdict in results:
            return verdict
    return NOT_EXCLUDED if results else UNDETERMINED


def cwd_excluded(cwd, prefixes: Iterable[str]) -> bool:
    """True only for EXCLUDED. Callers that must not act on an unknown folder use classify_cwd()."""
    return classify_cwd(cwd, prefixes) == EXCLUDED
