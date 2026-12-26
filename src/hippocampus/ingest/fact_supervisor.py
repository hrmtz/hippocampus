"""Credential-free process supervisor for the temporal-facts worker.

The database-specific timeout action is deliberately injected.  Production can
use it to mark ``fact_run_progress`` timed out and terminate the backend, while
offline tests can use a recorder without importing a database client.
"""

from __future__ import annotations

from dataclasses import dataclass
import os
import signal
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import IO
from uuid import UUID


# PostgreSQL stores application_name in a NAMEDATALEN (64 byte) identifier.
POSTGRES_APPLICATION_NAME_MAX_BYTES = 63


def application_name_for_run(run_id: UUID | str) -> str:
    """Return the exact PostgreSQL ``application_name`` for a facts run.

    The §5.10.1 contract is intentionally prefix-free: the worker publishes the
    canonical UUID text itself and the timeout callback selects the backend by
    equality with this exact value.  Canonical UUID text is 36 ASCII bytes, so
    it cannot be silently truncated by PostgreSQL's 63-byte limit.
    """

    try:
        application_name = str(UUID(str(run_id)))
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValueError("run_id must be a UUID or canonicalizable UUID string") from exc
    if len(application_name.encode("utf-8")) > POSTGRES_APPLICATION_NAME_MAX_BYTES:
        # Defensive assertion: currently unreachable for canonical UUID text.
        raise ValueError("run application_name exceeds PostgreSQL's 63-byte limit")
    return application_name


@dataclass(frozen=True)
class TimeoutEvent:
    """Information passed to the independent timeout and alert hooks."""

    run_id: UUID
    application_name: str
    pid: int
    timeout_seconds: float
    elapsed_seconds: float
    returncode: int
    sigterm_sent: bool
    sigkill_sent: bool


@dataclass(frozen=True)
class SupervisionResult:
    """Terminal state of one supervised worker process."""

    run_id: UUID
    application_name: str
    pid: int
    returncode: int
    timed_out: bool
    elapsed_seconds: float
    sigterm_sent: bool = False
    sigkill_sent: bool = False
    hook_errors: tuple[str, ...] = ()


TimeoutCallback = Callable[[TimeoutEvent], None]
AlertSink = Callable[[TimeoutEvent], None]


def _signal_process_group(process: subprocess.Popen[object], sig: signal.Signals) -> bool:
    """Signal the isolated worker process group, tolerating an exit race."""

    if process.poll() is not None:
        return False
    try:
        os.killpg(process.pid, sig)
    except ProcessLookupError:
        return False
    return True


def _terminate_process_group(
    process: subprocess.Popen[object], term_grace_seconds: float
) -> tuple[int, bool, bool]:
    """Boundedly terminate and reap an isolated worker process group."""

    sigterm_sent = _signal_process_group(process, signal.SIGTERM)
    sigkill_sent = False
    try:
        returncode = process.wait(timeout=term_grace_seconds)
    except subprocess.TimeoutExpired:
        sigkill_sent = _signal_process_group(process, signal.SIGKILL)
        while True:
            try:
                returncode = process.wait()
                break
            except KeyboardInterrupt:
                # Cleanup owns this short window: preserve the outer interrupt
                # only after the detached process has actually been reaped.
                continue
    except BaseException:
        sigkill_sent = _signal_process_group(process, signal.SIGKILL)
        while True:
            try:
                process.wait()
                break
            except KeyboardInterrupt:
                continue
        raise
    return returncode, sigterm_sent, sigkill_sent


def _run_hook(
    name: str,
    hook: Callable[[TimeoutEvent], None] | None,
    event: TimeoutEvent,
    errors: list[str],
) -> None:
    if hook is None:
        return
    try:
        hook(event)
    except Exception as exc:  # Cleanup is complete; report both hook failures.
        errors.append(f"{name}: {type(exc).__name__}: {exc}")


def run_supervised(
    argv: Sequence[str],
    *,
    run_id: UUID | str,
    timeout_seconds: float,
    term_grace_seconds: float = 30.0,
    timeout_callback: TimeoutCallback | None = None,
    alert_sink: AlertSink | None = None,
    cwd: str | os.PathLike[str] | None = None,
    env: Mapping[str, str] | None = None,
    stdin: int | IO[bytes] | None = None,
    stdout: int | IO[bytes] | None = None,
    stderr: int | IO[bytes] | None = None,
) -> SupervisionResult:
    """Run ``argv`` under a monotonic deadline and bounded TERM/KILL shutdown.

    The worker starts in a new session, so timeout signals cover descendants as
    well as the immediate process.  Timeout hooks run only after the process
    group has exited: a slow or broken hook can never postpone ``SIGKILL``.
    Hook exceptions are retained in ``hook_errors`` and do not suppress the
    other hook.
    """

    if isinstance(argv, (str, bytes)) or not argv:
        raise ValueError("argv must be a non-empty sequence of arguments")
    if timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be positive")
    if term_grace_seconds < 0:
        raise ValueError("term_grace_seconds must be non-negative")

    canonical_run_id = UUID(application_name_for_run(run_id))
    application_name = application_name_for_run(canonical_run_id)
    started = time.monotonic()
    process = subprocess.Popen(
        list(argv),
        cwd=Path(cwd) if cwd is not None else None,
        env=dict(env) if env is not None else None,
        stdin=stdin,
        stdout=stdout,
        stderr=stderr,
        start_new_session=True,
    )

    try:
        returncode = process.wait(timeout=timeout_seconds)
    except subprocess.TimeoutExpired:
        returncode, sigterm_sent, sigkill_sent = _terminate_process_group(
            process, term_grace_seconds
        )

        elapsed = time.monotonic() - started
        event = TimeoutEvent(
            run_id=canonical_run_id,
            application_name=application_name,
            pid=process.pid,
            timeout_seconds=float(timeout_seconds),
            elapsed_seconds=elapsed,
            returncode=returncode,
            sigterm_sent=sigterm_sent,
            sigkill_sent=sigkill_sent,
        )
        hook_errors: list[str] = []
        _run_hook("timeout_callback", timeout_callback, event, hook_errors)
        _run_hook("alert_sink", alert_sink, event, hook_errors)
        return SupervisionResult(
            run_id=canonical_run_id,
            application_name=application_name,
            pid=process.pid,
            returncode=returncode,
            timed_out=True,
            elapsed_seconds=elapsed,
            sigterm_sent=sigterm_sent,
            sigkill_sent=sigkill_sent,
            hook_errors=tuple(hook_errors),
        )
    except BaseException:
        # The worker is in a detached session and will otherwise survive a
        # supervisor cancellation/interrupt, outliving the caller's ingest lock.
        _terminate_process_group(process, term_grace_seconds)
        raise

    return SupervisionResult(
        run_id=canonical_run_id,
        application_name=application_name,
        pid=process.pid,
        returncode=returncode,
        timed_out=False,
        elapsed_seconds=time.monotonic() - started,
    )
