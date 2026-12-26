"""Unified embed client — canonical single boundary for dim + L2-norm invariants.

Normative API contract: docs/EMBED_CONTRACT.md. Preserved capabilities:

- env resolution `TEXTBOOK_EMBED_URL` → `BGE_EMBED_URL` + `promote_legacy_token_env`
- HTTP batch slicing by `batch_size`
- `/embed_batch` → per-text `/embed` degrade on 400/408/413/404/405;
  permanent capability cache on 404/405 only
- model-aware dim validation via `model=` — see norm.py
- `EMBED_PROVIDER` 3-way backend selection with explicit error when
  unconfigured — NO silent in-process fallback / surprise 6GB download
- on-demand compose backend
- public `retries=` / `timeout=` on encode paths — SessionStart hooks
  depend on `retries=1, timeout=3.0` staying under their 5s budget
- `model_path=` / `device=` constructor overrides

Backend selection:
- `url` ctor arg or `TEXTBOOK_EMBED_URL`/`BGE_EMBED_URL` set → HTTP path
- else provider == "bge-ondemand" → start/reuse local compose BGE service
- else provider == "bge-inprocess" → in-process BGE-M3 (lazy singleton,
  requires the `bge-local` extra)
- else → EmbedClientError (explicit; see docs/EMBED_CONTRACT.md)

`provider` is read from the `EMBED_PROVIDER` env var, or passed explicitly
to the constructor (in-process callers pass `provider="bge-inprocess"`).

See docs/EMBED_CONTRACT.md for the wire contract.
"""
from __future__ import annotations

import contextlib
import json
import os
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from typing import Sequence

from .norm import (
    DEFAULT_MODEL,
    EXPECTED_DIM,
    EmbeddingNotNormalizedError,
    assert_batch_normalized,
    assert_normalized,
)

DEFAULT_MAX_LENGTH = 512
DEFAULT_BATCH_SIZE = 64
DEFAULT_TIMEOUT_SINGLE = 10.0
DEFAULT_TIMEOUT_BATCH = 60.0
# Retry policy: 3 attempts, exponential backoff 1s/2s/4s.
# 5xx + transport error → retry; 4xx → raise immediately.
# retries=1 → single attempt, no backoff (SessionStart hook ≤5s budget).
DEFAULT_RETRIES = 3
DEFAULT_BACKOFF_BASE = 1.0


class EmbedClientError(RuntimeError):
    """Configuration / transport failure (distinct from norm violation)."""


def _pick_device(explicit: str | None = None) -> str:
    """Resolve torch device. Honors caller's explicit value, else auto-detect."""
    if explicit:
        return explicit
    try:
        import torch  # noqa: PLC0415
        if torch.cuda.is_available():
            return "cuda"
        if torch.backends.mps.is_available():
            return "mps"
    except Exception:
        pass
    return "cpu"


def promote_legacy_token_env() -> bool:
    """Promote `TEXTBOOK_EMBED_TOKEN` → `BGE_EMBED_TOKEN` in os.environ.

    EBC-7 F7/F8 (gh #217): consumer scripts historically used either env
    name interchangeably. The client reads only `BGE_EMBED_TOKEN`; call
    this once (idempotent) BEFORE constructing any EmbedClient instance.
    Returns True if a promotion happened.
    """
    if not os.environ.get("BGE_EMBED_TOKEN") and os.environ.get("TEXTBOOK_EMBED_TOKEN"):
        os.environ["BGE_EMBED_TOKEN"] = os.environ["TEXTBOOK_EMBED_TOKEN"]
        return True
    return False


def _resolve_url(url: str | None) -> str:
    if url is not None:
        return url.rstrip("/")
    # Single SoT for env precedence lives in config.resolve_embed_endpoint
    # (no duplicated precedence logic to drift).
    from .config import resolve_embed_endpoint  # noqa: PLC0415
    return resolve_embed_endpoint()


class EmbedClient:
    """Single embed boundary for this package.

    Use the module-level `encode()` / `encode_batch()` for the process-wide
    singleton, or instantiate directly for per-script configuration.
    """

    def __init__(
        self,
        url: str | None = None,
        token: str | None = None,
        model: str = DEFAULT_MODEL,
        use_fp16: bool = True,
        max_length: int = DEFAULT_MAX_LENGTH,
        model_path: str = "BAAI/bge-m3",
        device: str | None = None,
        provider: str | None = None,
    ) -> None:
        self.url = _resolve_url(url)
        self.token = (
            token if token is not None else os.environ.get("BGE_EMBED_TOKEN", "")
        )
        self.model = model
        self.provider = (
            provider if provider is not None
            else os.environ.get("EMBED_PROVIDER", "")
        ).strip().lower()
        self.use_fp16 = use_fp16
        self.max_length = max_length
        self.model_path = model_path
        self.device = device
        self._model = None
        self._lock = threading.Lock()
        # /embed_batch capability per endpoint URL: the
        # on-demand path can talk to a different server than self.url, so a
        # single tri-state would leak one server's 404/405 verdict onto
        # another. False (unsupported) is permanent/monotonic per endpoint.
        self._batch_supported: dict[str, bool] = {}

    @property
    def is_remote(self) -> bool:
        return bool(self.url)

    def _load_model(self):
        if self.provider != "bge-inprocess":
            raise EmbedClientError(
                "no embed backend configured: set TEXTBOOK_EMBED_URL/BGE_EMBED_URL "
                "(HTTP backend) or EMBED_PROVIDER=bge-ondemand (local compose "
                "backend) or EMBED_PROVIDER=bge-inprocess (local model, requires "
                "the 'bge-local' extra)"
            )
        if self._model is None:
            with self._lock:
                if self._model is None:
                    from FlagEmbedding import BGEM3FlagModel  # noqa: PLC0415
                    device = _pick_device(self.device)
                    with contextlib.redirect_stdout(sys.stderr):
                        self._model = BGEM3FlagModel(
                            self.model_path,
                            use_fp16=self.use_fp16,
                            device=device,
                        )
        return self._model

    def _ondemand_endpoint(self):
        from .ondemand import OnDemandError, ensure_endpoint  # noqa: PLC0415

        try:
            return ensure_endpoint()
        except OnDemandError as exc:
            raise EmbedClientError(str(exc)) from exc

    def encode(
        self,
        text: str,
        *,
        where: str = "embed_client.encode",
        max_length: int | None = None,
        retries: int | None = None,
        timeout: float | None = None,
    ) -> list[float]:
        ml = max_length or self.max_length
        if self.is_remote:
            vec = self._post_embed(text, max_length=ml, retries=retries, timeout=timeout)
        elif self.provider == "bge-ondemand":
            endpoint = self._ondemand_endpoint()
            vec = self._post_embed(
                text, max_length=ml, retries=retries, timeout=timeout,
                url=endpoint.url, token=endpoint.token,
            )
        else:
            model = self._load_model()
            out = model.encode(
                [text],
                batch_size=1,
                max_length=ml,
                return_dense=True,
                return_sparse=False,
                return_colbert_vecs=False,
            )
            vec = out["dense_vecs"][0].tolist()
        assert_normalized(vec, where=where, model=self.model)
        return vec

    def encode_batch(
        self,
        texts: Sequence[str],
        *,
        where: str = "embed_client.encode_batch",
        batch_size: int = DEFAULT_BATCH_SIZE,
        max_length: int | None = None,
        retries: int | None = None,
        timeout: float | None = None,
    ) -> list[list[float]]:
        if not texts:
            return []
        ml = max_length or self.max_length
        if self.is_remote or self.provider == "bge-ondemand":
            if self.is_remote:
                url = token = None
            else:
                endpoint = self._ondemand_endpoint()
                url, token = endpoint.url, endpoint.token
            # EBC-7 F6 (gh #217): honor batch_size in the HTTP path. A single
            # unbounded POST hits 413 / proxy timeouts with thousands of texts;
            # slice into batch_size chunks and concatenate.
            texts_list = list(texts)
            vecs: list[list[float]] = []
            for i in range(0, len(texts_list), batch_size):
                slice_ = texts_list[i : i + batch_size]
                vecs.extend(
                    self._post_embed_batch_with_fallback(
                        slice_, max_length=ml, retries=retries, timeout=timeout,
                        url=url, token=token,
                    )
                )
        else:
            model = self._load_model()
            out = model.encode(
                list(texts),
                batch_size=batch_size,
                max_length=ml,
                return_dense=True,
                return_sparse=False,
                return_colbert_vecs=False,
            )
            vecs = out["dense_vecs"].tolist()
        if len(vecs) != len(texts):
            raise EmbedClientError(
                f"encode_batch cardinality mismatch: {len(texts)} texts → "
                f"{len(vecs)} vectors"
            )
        assert_batch_normalized(vecs, where=where, model=self.model)
        return vecs

    def _post(
        self,
        path: str,
        payload_obj: dict,
        *,
        timeout: float,
        url: str | None = None,
        token: str | None = None,
        retries: int | None = None,
        backoff_base: float = DEFAULT_BACKOFF_BASE,
    ) -> dict:
        if retries is None:
            retries = DEFAULT_RETRIES
        post_url = (url if url is not None else self.url).rstrip("/")
        post_token = token if token is not None else self.token
        if not post_url:
            raise EmbedClientError(
                f"TEXTBOOK_EMBED_URL/BGE_EMBED_URL required for remote {path}"
            )
        if not post_token:
            raise EmbedClientError(
                f"BGE_EMBED_TOKEN required for remote {path}"
            )
        payload = json.dumps(payload_obj).encode("utf-8")
        headers = {
            "Authorization": f"Bearer {post_token}",
            "Content-Type": "application/json",
        }
        last_err: Exception | None = None
        for attempt in range(retries):
            req = urllib.request.Request(
                f"{post_url}{path}",
                data=payload,
                headers=headers,
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                # 4xx = permanent (retry pointless); 5xx = transient.
                # NOTE: the "HTTP {code}" message shape is load-bearing —
                # _post_embed_batch_with_fallback matches on it.
                if 400 <= e.code < 500:
                    raise EmbedClientError(f"BGE {path}: HTTP {e.code}") from e
                last_err = e
            except (urllib.error.URLError, TimeoutError, socket.timeout, ConnectionError) as e:
                # urlopen/read timeouts surface as raw
                # TimeoutError (or socket.timeout pre-3.10 alias) outside
                # URLError — they are transport errors and must retry.
                last_err = e
            if attempt < retries - 1:
                time.sleep(backoff_base * (2 ** attempt))
        raise EmbedClientError(
            f"BGE {path} failed after {retries} attempts: {last_err}"
        )

    def _post_embed(
        self, text: str, *, max_length: int, retries: int | None = None,
        timeout: float | None = None, url: str | None = None,
        token: str | None = None,
    ) -> list[float]:
        body = self._post(
            "/embed",
            {"query": text, "max_length": max_length},
            timeout=timeout if timeout is not None else DEFAULT_TIMEOUT_SINGLE,
            retries=retries,
            url=url,
            token=token,
        )
        return body["dense"]

    # EBC-7 F9 (gh #217): per-text fallback trigger set.
    # 404/405 = server lacks /embed_batch (permanent capability gap → cached)
    # 413 = payload too large; 408 = request timeout; 400 = payload edge case
    # (per-call conditions — degrade this call, do NOT cache).
    _FALLBACK_HTTP_CODES = ("HTTP 404", "HTTP 405", "HTTP 413", "HTTP 408", "HTTP 400")

    def _post_embed_batch_with_fallback(
        self, texts: list[str], *, max_length: int, retries: int | None = None,
        timeout: float | None = None, url: str | None = None,
        token: str | None = None,
    ) -> list[list[float]]:
        endpoint = (url if url is not None else self.url).rstrip("/")
        if self._batch_supported.get(endpoint) is False:
            return [
                self._post_embed(
                    t, max_length=max_length, retries=retries, timeout=timeout,
                    url=url, token=token,
                )
                for t in texts
            ]
        try:
            body = self._post(
                "/embed_batch",
                {"texts": texts, "max_length": max_length},
                timeout=timeout if timeout is not None else DEFAULT_TIMEOUT_BATCH,
                retries=retries,
                url=url,
                token=token,
            )
            vecs = body["dense"]
            # a short/long response would silently mis-associate
            # embeddings with records downstream — fail loud instead.
            if len(vecs) != len(texts):
                raise EmbedClientError(
                    f"BGE /embed_batch cardinality mismatch: sent {len(texts)} "
                    f"texts, got {len(vecs)} vectors"
                )
            with self._lock:
                # False is permanent — never resurrect capability from a
                # concurrent success that raced an earlier 404/405.
                if self._batch_supported.get(endpoint) is not False:
                    self._batch_supported[endpoint] = True
            return vecs
        except EmbedClientError as e:
            msg = str(e)
            if any(code in msg for code in self._FALLBACK_HTTP_CODES):
                if "HTTP 404" in msg or "HTTP 405" in msg:
                    with self._lock:
                        self._batch_supported[endpoint] = False
                # #90: bound the per-text fallback to the caller's batch budget so
                # a fallback response cannot serialize N full-timeout calls (deja
                # Stop-hook budget regression). Single attempt per text (no retry
                # amplification); fail loud if the budget is exhausted mid-batch.
                budget = timeout if timeout is not None else DEFAULT_TIMEOUT_BATCH
                deadline = time.monotonic() + budget
                out: list = []
                for i, t in enumerate(texts):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0.0:
                        raise EmbedClientError(
                            f"BGE /embed_batch fallback exceeded {budget:.1f}s "
                            f"budget after {i}/{len(texts)} texts"
                        ) from e
                    out.append(
                        self._post_embed(
                            t, max_length=max_length, retries=1,
                            timeout=min(budget, remaining),
                            url=url, token=token,
                        )
                    )
                return out
            raise


_default_client: EmbedClient | None = None
_default_lock = threading.Lock()


def get_default_client() -> EmbedClient:
    """Process-wide singleton — same env-derived config across all importers."""
    global _default_client
    if _default_client is None:
        with _default_lock:
            if _default_client is None:
                _default_client = EmbedClient()
    return _default_client


def encode(
    text: str,
    *,
    where: str = "embed_client.encode",
    max_length: int = DEFAULT_MAX_LENGTH,
) -> list[float]:
    return get_default_client().encode(text, where=where, max_length=max_length)


def encode_batch(
    texts: Sequence[str],
    *,
    where: str = "embed_client.encode_batch",
    batch_size: int = DEFAULT_BATCH_SIZE,
    max_length: int = DEFAULT_MAX_LENGTH,
) -> list[list[float]]:
    return get_default_client().encode_batch(
        texts,
        where=where,
        batch_size=batch_size,
        max_length=max_length,
    )


__all__ = [
    "DEFAULT_BATCH_SIZE",
    "DEFAULT_MAX_LENGTH",
    "EXPECTED_DIM",
    "EmbedClient",
    "EmbedClientError",
    "EmbeddingNotNormalizedError",
    "encode",
    "encode_batch",
    "get_default_client",
    "promote_legacy_token_env",
]
