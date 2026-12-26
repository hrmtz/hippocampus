"""`hippocampus deja doctor` — hook canary + tracked-index blind-spot audit.

A **zero-eligible / excessive-timeout
canary** with **no overnight paging** — a one-shot health summary (human-read or
``--json``) that makes a silently-degraded advisory surface visible before
activation. It is pure + read-only over the same rotated ``pretool_completion.jsonl``
generations as the stats aggregator; it never touches the Stop surface.

Checks (per source, ``pretooluse`` / ``posttooluse``):
- **zero_eligible** — fraction of invocations that found no eligible chunk. Near
  1.0 over a meaningful window means the surface never has anything to compare:
  either healthy-idle or a chunker/allowlist regression. Canary, not an SLO.
- **timeout** — any ``timed_out`` invocation, or a p95 latency approaching the
  inner budget, means fail-open kills are eating invocations.
- **unparseable** — a high ``unparseable`` share (esp. pretooluse apply_patch)
  flags a parser gap that silently suppresses all advisories.
- **search_unavailable** — embed/PG outcomes mean the cross-repo query never ran.

Thresholds are deliberately conservative heuristics (documented inline), tuned to
avoid paging; the window guard suppresses noise on tiny samples.

The untracked audit is visibility-only: it asks git for untracked, non-ignored
paths and applies the same path policy as the tracked-only indexer.  It never
opens those files or adds them to the index.
"""
from __future__ import annotations

import os
import stat
import subprocess

from .policy import (ALLOWLIST_PATH, MAX_FILE_BYTES, load_allowlist,
                     path_allowed, path_safety_allowed)
from .pretool_stats import COMPLETION_BASE, DEFAULT_STATE_DIR, read_records

# Below this per-source invocation count, checks report `insufficient_data`
# rather than warn/crit — a canary must not page on 3 events.
MIN_WINDOW = 20

# Heuristic thresholds (fractions of a source's invocations, unless _MS).
ZERO_ELIGIBLE_WARN = 0.95        # ~all invocations find nothing eligible
TIMEOUT_WARN = 0.02              # >2% fail-open kills
LATENCY_P95_WARN_MS = 8000       # approaching the 9s inner budget
UNPARSEABLE_WARN = 0.50          # half of invocations un-parseable → parser gap

# outcome_reason values that mean the cross-repo search could not run.
_SEARCH_UNAVAILABLE = {"embed_error", "hnsw_unhealthy", "pg_error",
                       "search_unavailable"}

_ORDER = {"ok": 0, "insufficient_data": 1, "warn": 2, "crit": 3}

PROJECTS_ROOT = (os.environ.get("HIPPOCAMPUS_DEJA_PROJECTS_ROOT")
                 or os.path.expanduser("~/projects"))
UNTRACKED_SAMPLE_LIMIT = 100


def _worst(*levels: str) -> str:
    return max(levels, key=lambda lv: _ORDER.get(lv, 0))


def _check(level_if_over: str, value: float, threshold: float, n: int,
           detail: str) -> dict:
    if n < MIN_WINDOW:
        status = "insufficient_data"
    elif value > threshold:
        status = level_if_over
    else:
        status = "ok"
    return {"status": status, "value": round(value, 4),
            "threshold": threshold, "n": n, "detail": detail}


def diagnose_source(stats: dict) -> dict:
    """Run the canaries for one source's SourceStats.to_dict() payload."""
    n = stats["invocations"]
    outcomes = stats["outcomes"]
    unparseable = outcomes.get("unparseable", 0)
    search_unavail = sum(outcomes.get(k, 0) for k in _SEARCH_UNAVAILABLE)
    latency = stats["latency"]

    zero_elig = _check("warn", stats["zero_eligible"] / n if n else 0.0,
                       ZERO_ELIGIBLE_WARN, n,
                       f"{stats['zero_eligible']}/{n} invocations found no "
                       "eligible chunk")
    timeout_frac = stats["timed_out"] / n if n else 0.0
    p95 = latency["p95_ms"]
    timeout_status = "crit" if (n >= MIN_WINDOW and timeout_frac > TIMEOUT_WARN) \
        else ("warn" if (n >= MIN_WINDOW and p95 > LATENCY_P95_WARN_MS)
              else ("insufficient_data" if n < MIN_WINDOW else "ok"))
    timeout = {"status": timeout_status, "timed_out": stats["timed_out"],
               "timed_out_frac": round(timeout_frac, 4), "p95_ms": p95, "n": n,
               "detail": f"{stats['timed_out']} hard-timeout kills; "
                         f"p95={p95}ms vs {LATENCY_P95_WARN_MS}ms warn"}
    unparse = _check("warn", unparseable / n if n else 0.0, UNPARSEABLE_WARN, n,
                     f"{unparseable}/{n} invocations un-parseable")
    search = _check("warn", search_unavail / n if n else 0.0, 0.0, n,
                    f"{search_unavail}/{n} invocations could not reach embed/PG")

    checks = {"zero_eligible": zero_elig, "timeout": timeout,
              "unparseable": unparse, "search_unavailable": search}
    overall = _worst(*(c["status"] for c in checks.values()))
    return {"invocations": n, "overall": overall, "checks": checks}


def _repo_location(projects_root: str, repo_id: str) -> tuple[str | None, str | None]:
    """Resolve an allowlist entry without permitting a projects-root escape.

    The lexical check rejects ``..`` and absolute-name escapes; the realpath
    check separately rejects a repo directory symlinked outside the root.
    """
    root_abs = os.path.abspath(projects_root)
    candidate = os.path.abspath(os.path.join(root_abs, repo_id))
    try:
        if os.path.commonpath((root_abs, candidate)) != root_abs:
            return None, "outside_projects_root"
    except ValueError:
        return None, "outside_projects_root"

    root_real = os.path.realpath(root_abs)
    candidate_real = os.path.realpath(candidate)
    try:
        if os.path.commonpath((root_real, candidate_real)) != root_real:
            return None, "symlink_outside_projects_root"
    except ValueError:
        return None, "symlink_outside_projects_root"
    if not os.path.isdir(candidate):
        return None, "missing_repo"
    return candidate, None


def scan_untracked(
    allowlist_path: str = ALLOWLIST_PATH,
    projects_root: str = PROJECTS_ROOT,
    sample_limit: int = UNTRACKED_SAMPLE_LIMIT,
) -> dict:
    """Inventory eligible untracked paths without reading their contents.

    ``total`` is deliberately null when any repo could not be scanned: zero in
    that situation would falsely claim that the tracked-index blind spot is
    empty. ``observed_total`` remains useful as a lower bound.
    """
    sample_limit = max(0, sample_limit)
    repos = []
    observed_total = 0
    complete = True
    # Preserve allowlist order for operators, but never double-count duplicates.
    try:
        repo_ids = list(dict.fromkeys(
            load_allowlist(allowlist_path, raise_on_error=True),
        ))
    except (OSError, UnicodeError):
        return {
            "status": "warn",
            "complete": False,
            "total": None,
            "observed_total": 0,
            "sample_limit_per_repo": sample_limit,
            "allowlist": {"status": "unreadable"},
            "repos": [],
        }
    for repo_id in repo_ids:
        repo_root, location_error = _repo_location(projects_root, repo_id)
        if location_error:
            complete = False
            repos.append({
                "repo": repo_id,
                "status": location_error,
                "count": None,
                "paths": [],
                "truncated": 0,
            })
            continue
        try:
            proc = subprocess.run(
                ["git", "-C", repo_root, "ls-files", "--others",
                 "--exclude-standard", "-z"],
                capture_output=True,
                timeout=60,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            complete = False
            repos.append({
                "repo": repo_id,
                "status": ("git_timeout"
                           if isinstance(exc, subprocess.TimeoutExpired)
                           else "git_error"),
                "count": None,
                "paths": [],
                "truncated": 0,
            })
            continue
        if proc.returncode != 0:
            # Do not echo git stderr: it may contain an untrusted path. The
            # stable status + return code are sufficient for an operator.
            complete = False
            repos.append({
                "repo": repo_id,
                "status": "git_error",
                "git_returncode": proc.returncode,
                "count": None,
                "paths": [],
                "truncated": 0,
            })
            continue

        discoveries = []
        for raw in proc.stdout.split(b"\0"):
            if not raw:
                continue
            rel_path = os.fsdecode(raw)
            kind = _untracked_discovery_kind(repo_root, rel_path)
            if kind:
                discoveries.append({
                    "path": rel_path,
                    "discovery_kind": kind,
                })
        discoveries.sort(key=lambda item: item["path"])
        count = len(discoveries)
        observed_total += count
        repos.append({
            "repo": repo_id,
            "status": "ok",
            "count": count,
            "paths": discoveries[:sample_limit],
            "truncated": max(0, count - sample_limit),
        })

    status = "warn" if observed_total or not complete else "ok"
    return {
        "status": status,
        "complete": complete,
        "total": observed_total if complete else None,
        "observed_total": observed_total,
        "sample_limit_per_repo": sample_limit,
        "allowlist": {"status": "ok"},
        "repos": repos,
    }


def _untracked_discovery_kind(
    repo_root: str,
    rel_path: str,
) -> str | None:
    """Classify a visible path using metadata only; never open its contents."""
    if path_allowed(rel_path):
        return "known_extension"
    if not path_safety_allowed(rel_path):
        return None

    name = rel_path.replace("\\", "/").rsplit("/", 1)[-1]
    if "." in name:
        return None
    abs_path = os.path.join(repo_root, rel_path)
    try:
        metadata = os.lstat(abs_path)
    except OSError:
        return None
    if not stat.S_ISREG(metadata.st_mode):
        return None
    if not metadata.st_mode & 0o111:
        return None
    if metadata.st_size > MAX_FILE_BYTES:
        return None

    repo_real = os.path.realpath(repo_root)
    path_real = os.path.realpath(abs_path)
    try:
        if os.path.commonpath((repo_real, path_real)) != repo_real:
            return None
    except ValueError:
        return None
    return "extensionless_executable"


def run(
    state_dir: str = DEFAULT_STATE_DIR,
    *,
    allowlist_path: str = ALLOWLIST_PATH,
    projects_root: str = PROJECTS_ROOT,
    untracked_sample_limit: int = UNTRACKED_SAMPLE_LIMIT,
) -> dict:
    """Full read-only report across hook logs and the allowlisted repo set."""
    from .pretool_stats import aggregate_completions

    records = read_records(state_dir, COMPLETION_BASE)
    by_source = aggregate_completions(records)
    per_source = {src: diagnose_source(st.to_dict())
                  for src, st in sorted(by_source.items())}
    hook_overall = _worst("ok", *(v["overall"] for v in per_source.values())) \
        if per_source else "insufficient_data"
    untracked = scan_untracked(
        allowlist_path=allowlist_path,
        projects_root=projects_root,
        sample_limit=untracked_sample_limit,
    )
    overall = _worst(hook_overall, untracked["status"])
    return {"state_dir": state_dir, "completion_total": len(records),
            "overall": overall, "hook_overall": hook_overall,
            "sources": per_source, "untracked": untracked}
