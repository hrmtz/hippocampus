"""Embed boundary package — alias shim over the canonical mafutsu-embed kit.

The implementation lives in `packages/mafutsu-embed`. This package
aliases the kit's module OBJECTS into `hippocampus.embed.*` so that:

1. every historical import path keeps working unchanged
   (`from hippocampus.embed.client import EmbedClient`,
   `from ..embed.ondemand import ensure_endpoint`, ...), and
2. `mock.patch("hippocampus.embed.ondemand._compose_up")` and friends
   patch the REAL module — a re-export shim would leave the kit's own
   globals untouched and silently bypass test doubles.

Entrypoint note: `python -m hippocampus.embed.server` does
NOT survive module aliasing (runpy cannot execute an aliased name) — the
runnable entrypoint is `python -m mafutsu_embed.server`.

Requires `mafutsu_embed` importable in the environment:
`pip install -e packages/mafutsu-embed` (dev) or the vendored wheel.
"""
import sys

try:
    import mafutsu_embed.client as client
    import mafutsu_embed.norm as norm
    import mafutsu_embed.ondemand as ondemand
except ModuleNotFoundError as _e:  # actionable install hint
    raise ModuleNotFoundError(
        "hippocampus.embed requires the mafutsu-embed kit — install it with "
        "`pip install -e packages/mafutsu-embed` (repo checkout) or the "
        "vendored wheel (see packages/mafutsu-embed/RELEASE.md)"
    ) from _e

sys.modules[__name__ + ".client"] = client
sys.modules[__name__ + ".norm"] = norm
sys.modules[__name__ + ".ondemand"] = ondemand

# server pulls in fastapi/pydantic (kit `server` extra); keep the alias
# lazy-tolerant so client-only installs (base kit) still import this package.
try:
    import mafutsu_embed.server as server
except ModuleNotFoundError:  # pragma: no cover - server extra not installed
    server = None
else:
    sys.modules[__name__ + ".server"] = server

__all__ = ["client", "norm", "ondemand", "server"]
