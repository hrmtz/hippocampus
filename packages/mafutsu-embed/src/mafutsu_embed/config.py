"""Single code-level SoT for embed endpoint/bind resolution.

Port/env names historically split three ways
(`BGE_PORT`/`BGE_HOST`, `BGE_EMBED_PORT`/`BGE_EMBED_HOST`,
`BGE_ONDEMAND_PORT` for the compose profile) and the URL env two ways
(`TEXTBOOK_EMBED_URL`, `BGE_EMBED_URL`). This module accepts every legacy
name, resolves one canonical answer, and logs it — a silent wrong-server
bind is the failure mode this exists to kill.

Port modes are intentionally TWO, not one:
- always-on servers: default port 8082
- on-demand compose profile: default port 8086 (ondemand.py owns it)
Do not collapse them.
"""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass

ALWAYS_ON_DEFAULT_PORT = 8082
DEFAULT_BIND_HOST = "127.0.0.1"


@dataclass(frozen=True)
class BindConfig:
    host: str
    port: int
    host_source: str
    port_source: str


def resolve_embed_endpoint() -> str:
    """Client-side URL resolution: TEXTBOOK_EMBED_URL → BGE_EMBED_URL → ''."""
    return (
        os.environ.get("TEXTBOOK_EMBED_URL")
        or os.environ.get("BGE_EMBED_URL")
        or ""
    ).rstrip("/")


def resolve_bind(*, log: bool = True) -> BindConfig:
    """Server-side bind resolution with legacy alias acceptance.

    Precedence: BGE_EMBED_HOST → BGE_HOST → 127.0.0.1 (loopback default;
    an 0.0.0.0 bind must be an explicit operator decision), and
    BGE_EMBED_PORT → BGE_PORT → 8082. The resolved bind is always logged
    to stderr so a loopback-vs-LAN mistake is visible at startup, and a
    loopback bind gets an explicit WARN (a node other machines must reach
    sets 0.0.0.0 deliberately).
    """
    for host_var in ("BGE_EMBED_HOST", "BGE_HOST"):
        raw = os.environ.get(host_var, "").strip()
        if raw:
            host, host_source = raw, host_var
            break
    else:
        host, host_source = DEFAULT_BIND_HOST, "default"

    for port_var in ("BGE_EMBED_PORT", "BGE_PORT"):
        raw = os.environ.get(port_var, "").strip()
        if raw:
            port, port_source = int(raw), port_var
            break
    else:
        port, port_source = ALWAYS_ON_DEFAULT_PORT, "default"

    cfg = BindConfig(host=host, port=port, host_source=host_source, port_source=port_source)
    if log:
        print(
            f"[mafutsu_embed.server] bind {cfg.host}:{cfg.port} "
            f"(host from {cfg.host_source}, port from {cfg.port_source})",
            file=sys.stderr, flush=True,
        )
        if cfg.host in ("127.0.0.1", "localhost"):
            print(
                "[mafutsu_embed.server] WARN: loopback bind — remote nodes "
                "cannot reach this server; set BGE_EMBED_HOST=0.0.0.0 if this "
                "node must be reached from other machines",
                file=sys.stderr, flush=True,
            )
    return cfg


__all__ = ["ALWAYS_ON_DEFAULT_PORT", "BindConfig", "resolve_bind", "resolve_embed_endpoint"]
