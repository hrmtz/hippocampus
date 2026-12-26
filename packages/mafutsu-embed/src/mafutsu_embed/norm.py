"""Embed boundary invariant assertions — dim + L2-norm.

The module accepts both `model=` and `expected_dim=`.

Load-bearing invariants:

1. **dim** — multi-model coexistence rail. A wrong-dim vector fails loud
   at the boundary with a per-callsite trace, before the DB rejects it.

2. **L2-norm** — one caller stores under `halfvec_ip_ops` (inner product
   on unit vectors) where non-unit input silently corrupts ranking;
   another caller uses `halfvec_cosine_ops` (scale-invariant) where this
   is a future-proof rail. Keeping the assertion symmetric means an ip_ops
   swap never regresses either caller.

Exception hierarchy note: `EmbeddingDimMismatchError` subclasses
`EmbeddingNotNormalizedError` so callers that historically caught
`EmbeddingNotNormalizedError` for dim violations keep catching them,
while callers catching the narrower type are unaffected.
"""
from __future__ import annotations

import math
from typing import Iterable, Sequence

EXPECTED_DIM_BY_MODEL: dict[str, int] = {
    "bge-m3": 1024,
    "qwen-3-embed": 2048,   # future; reserved
    "voyage-3": 1024,       # future; reserved
}
DEFAULT_MODEL = "bge-m3"
EXPECTED_DIM = EXPECTED_DIM_BY_MODEL[DEFAULT_MODEL]  # back-compat alias
DEFAULT_TOL = 1e-3  # comfortably above BGE-M3 fp16 numeric drift (~1e-4)


class EmbeddingNotNormalizedError(ValueError):
    """Raised when an embed backend returns a non-unit-norm vector."""


class EmbeddingDimMismatchError(EmbeddingNotNormalizedError):
    """Raised when an embed backend returns a wrong-dim vector for the named model."""


def _resolve_expected_dim(model: str, expected_dim: int | None) -> int | None:
    # Explicit expected_dim wins;
    # expected_dim=None with a model name resolves via the table.
    if expected_dim is not None:
        return expected_dim
    try:
        return EXPECTED_DIM_BY_MODEL[model]
    except KeyError as e:
        raise EmbeddingDimMismatchError(
            f"unknown model {model!r}; add it to EXPECTED_DIM_BY_MODEL "
            f"(known: {sorted(EXPECTED_DIM_BY_MODEL)})"
        ) from e


def _l2_norm(vec: Sequence[float]) -> float:
    # numpy fast path — ~15x speedup on the search hot path, plus
    # pairwise summation has better fp32 accumulation behavior than the
    # naive Python loop. Falls back transparently for plain lists.
    if hasattr(vec, "__array__"):
        try:
            import numpy as np  # noqa: PLC0415
            return float(np.linalg.norm(np.asarray(vec, dtype=np.float32)))
        except Exception:
            pass
    s = 0.0
    for x in vec:
        s += float(x) * float(x)
    return math.sqrt(s)


def assert_dim(
    vec: Sequence[float],
    *,
    where: str,
    model: str = DEFAULT_MODEL,
    expected_dim: int | None = None,
) -> Sequence[float]:
    """Validate vec has the expected dim (explicit expected_dim or model table)."""
    if vec is None:
        raise EmbeddingDimMismatchError(f"{where}: vec is None")
    expected = _resolve_expected_dim(model, expected_dim)
    if expected is not None and len(vec) != expected:
        raise EmbeddingDimMismatchError(
            f"{where}: dim mismatch — got {len(vec)}, expected {expected} "
            f"for model {model!r}"
        )
    return vec


def assert_normalized(
    vec: Sequence[float],
    *,
    where: str,
    model: str = DEFAULT_MODEL,
    tol: float = DEFAULT_TOL,
    expected_dim: int | None = None,
) -> Sequence[float]:
    """Validate vec is L2-unit (||vec||₂ ≈ 1) and of expected dim.

    Returns vec unchanged on success. Raises with the call-site label so
    the trap is locatable across producers (vast.ai job, the production
    server, a second host) and consumers (retriever, ingest, hooks).
    """
    assert_dim(vec, where=where, model=model, expected_dim=expected_dim)
    norm = _l2_norm(vec)
    # NaN guard: abs(nan - 1.0) > tol is False, so a NaN-laden
    # vector would otherwise sail through the boundary this module exists for.
    if not math.isfinite(norm):
        raise EmbeddingNotNormalizedError(
            f"{where}: ||vec||_2={norm} is non-finite; embed backend returned "
            f"NaN/inf components"
        )
    if abs(norm - 1.0) > tol:
        raise EmbeddingNotNormalizedError(
            f"{where}: ||vec||_2={norm:.6f} (tol={tol}); "
            f"embed backend must L2-normalize before returning — "
            f"see docs/EMBED_CONTRACT.md"
        )
    return vec


def assert_batch_normalized(
    vecs: Iterable[Sequence[float]],
    *,
    where: str,
    model: str = DEFAULT_MODEL,
    tol: float = DEFAULT_TOL,
    expected_dim: int | None = None,
) -> list[Sequence[float]]:
    """Batch-mode assert. Returns the materialized list on success."""
    out: list[Sequence[float]] = []
    for i, v in enumerate(vecs):
        assert_normalized(
            v, where=f"{where}[{i}]", model=model, tol=tol, expected_dim=expected_dim,
        )
        out.append(v)
    return out


__all__ = [
    "DEFAULT_MODEL",
    "DEFAULT_TOL",
    "EXPECTED_DIM",
    "EXPECTED_DIM_BY_MODEL",
    "EmbeddingDimMismatchError",
    "EmbeddingNotNormalizedError",
    "assert_batch_normalized",
    "assert_dim",
    "assert_normalized",
]
