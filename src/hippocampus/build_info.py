"""What revision is this process actually running?

A deployment that cannot answer that question cannot be rolled back, reviewed,
or even described during an incident. Every long-running entrypoint
prints this line at startup so the answer lives in the journal instead of in
someone's memory of what they deployed.

Resolution order, most to least trustworthy:

1. ``HIPPOCAMPUS_BUILD_REVISION`` — set by whatever built the artifact. The
   only source that survives being installed as a wheel.
2. The git checkout the package is imported from, when there is one.
3. The installed distribution version, which identifies a release but not a
   commit.

The revision is reported with the tree state, because a dirty checkout is a
different thing from the commit it claims to be.
"""
from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from . import __version__

UNKNOWN = "unknown"
_GIT_TIMEOUT_S = 5


@dataclass(frozen=True)
class BuildInfo:
    """Where this process came from. Never raises; unknown is a valid answer."""

    version: str
    revision: str
    dirty: bool | None
    source: str

    def line(self, service: str) -> str:
        """One-line startup banner, stable enough to grep out of a journal."""
        rev = self.revision
        if self.dirty:
            rev += "-dirty"
        return (f"[{service}] build version={self.version} revision={rev} "
                f"source={self.source}")


def _git(repo: Path, *args: str) -> str | None:
    git = shutil.which("git")
    if git is None:
        return None
    try:
        cp = subprocess.run(
            [git, "-C", str(repo), *args],
            capture_output=True, text=True, timeout=_GIT_TIMEOUT_S,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if cp.returncode != 0:
        return None
    return cp.stdout.strip()


def _from_checkout() -> tuple[str, bool] | None:
    """Revision of the checkout this module was imported from, if any.

    Resolves symlinks first: a systemd unit pointing at a symlinked path would
    otherwise report the link's directory rather than the real worktree.
    """
    repo = Path(__file__).resolve().parent
    if _git(repo, "rev-parse", "--is-inside-work-tree") != "true":
        return None
    revision = _git(repo, "rev-parse", "HEAD")
    if not revision:
        return None
    # Dirty means the *tracked* files differ from the commit — that is when the
    # running code is not what the revision names. Untracked files are excluded
    # deliberately: a deploy host accumulates stray logs, backups, and editor
    # droppings that change nothing about what runs, and counting them would
    # pin every host to dirty forever. An always-on alarm is not an alarm.
    #
    # A failed probe is reported as dirty rather than clean, so a broken check
    # cannot claim the tree is pristine.
    status = _git(repo, "status", "--porcelain", "--untracked-files=no")
    return revision, bool(status) if status is not None else True


def build_info() -> BuildInfo:
    """Resolve the running revision. Safe to call during startup."""
    stamped = os.environ.get("HIPPOCAMPUS_BUILD_REVISION", "").strip()
    if stamped:
        return BuildInfo(version=__version__, revision=stamped,
                         dirty=None, source="env")
    checkout = _from_checkout()
    if checkout is not None:
        revision, dirty = checkout
        return BuildInfo(version=__version__, revision=revision,
                         dirty=dirty, source="git")
    return BuildInfo(version=__version__, revision=UNKNOWN,
                     dirty=None, source="metadata")


def log_build_info(service: str) -> BuildInfo:
    """Print the startup banner to stderr and return what was reported."""
    import sys

    info = build_info()
    print(info.line(service), file=sys.stderr, flush=True)
    return info
