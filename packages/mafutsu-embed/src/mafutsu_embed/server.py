"""Canonical BGE-M3 embed HTTP server (kit; requires the `server` +
`bge-local` extras).

POST /embed        {"query": str, "max_length": 512}   → {"dense": [float...]}
POST /embed_batch  {"texts": [str...], "max_length"}   → {"dense": [[float...]...]}
GET  /health  (unauthenticated monitoring; includes kit_version)
GET  /ready   (authenticated readiness)

Auth: Bearer via BGE_EMBED_TOKEN — fail-closed (500 when unset).
Input caps: batch ≤ 512 texts, each text truncated to 8192 chars.
Bind resolution + startup logging via config.resolve_bind()
(accepts legacy BGE_HOST/BGE_PORT names).
"""
import contextlib
import os
import sys
import threading
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel

from . import __version__ as KIT_VERSION
from .config import resolve_bind
from .norm import assert_batch_normalized, assert_normalized

EMBED_TOKEN = os.environ.get("BGE_EMBED_TOKEN", "")
MODEL = None
SERVER = None
ACTIVE_REQUESTS = 0
LAST_COMPLETED_AT = time.time()
_activity_lock = threading.Lock()
_bearer = HTTPBearer()

# Production caps — losing these would be a DoS-guard regression on a
# non-loopback bind.
MAX_BATCH_TEXTS = 512
MAX_TEXT_CHARS = 8192


@asynccontextmanager
async def lifespan(app: FastAPI):
    get_model()
    _start_idle_monitor()
    yield


app = FastAPI(docs_url=None, redoc_url=None, lifespan=lifespan)


def _auth(creds: HTTPAuthorizationCredentials = Security(_bearer)):
    if not EMBED_TOKEN:
        raise HTTPException(status_code=500, detail="BGE_EMBED_TOKEN not set")
    if creds.credentials != EMBED_TOKEN:
        raise HTTPException(status_code=401, detail="invalid token")


def get_model():
    global MODEL
    if MODEL is None:
        try:
            import torch
            if torch.cuda.is_available():
                device = "cuda"
            elif torch.backends.mps.is_available():
                device = "mps"
            else:
                device = "cpu"
        except Exception:
            device = "cpu"
        print(f"[embed_server] loading BGE-M3 on {device}...", flush=True)
        with contextlib.redirect_stdout(sys.stderr):
            from FlagEmbedding import BGEM3FlagModel
            MODEL = BGEM3FlagModel("BAAI/bge-m3", use_fp16=True, device=device)
        print("[embed_server] model ready", flush=True)
    return MODEL


def _idle_seconds() -> int:
    raw = os.environ.get("BGE_ONDEMAND_IDLE_SECONDS", "").strip()
    if not raw:
        return 0
    try:
        return max(0, int(raw))
    except ValueError:
        print("[embed_server] invalid BGE_ONDEMAND_IDLE_SECONDS; idle exit disabled",
              file=sys.stderr, flush=True)
        return 0


def _start_idle_monitor() -> None:
    idle = _idle_seconds()
    if idle <= 0:
        return

    def monitor() -> None:
        while True:
            time.sleep(min(30, max(1, idle // 3)))
            with _activity_lock:
                active = ACTIVE_REQUESTS
                last = LAST_COMPLETED_AT
            if active:
                continue
            if time.time() - last < idle:
                continue
            print(f"[embed_server] idle for {idle}s; shutting down",
                  file=sys.stderr, flush=True)
            server = SERVER
            if server is not None:
                server.should_exit = True
            return

    threading.Thread(target=monitor, name="bge-idle-monitor", daemon=True).start()


class _RequestActivity:
    def __enter__(self):
        global ACTIVE_REQUESTS
        with _activity_lock:
            ACTIVE_REQUESTS += 1
        return self

    def __exit__(self, exc_type, exc, tb):
        global ACTIVE_REQUESTS, LAST_COMPLETED_AT
        with _activity_lock:
            ACTIVE_REQUESTS -= 1
            LAST_COMPLETED_AT = time.time()
        return False


class EmbedRequest(BaseModel):
    query: str
    max_length: int = 512


class EmbedBatchRequest(BaseModel):
    texts: list[str]
    max_length: int = 512


def _status_body() -> dict:
    with _activity_lock:
        active = ACTIVE_REQUESTS
        last = LAST_COMPLETED_AT
    return {
        "ok": True,
        "model_loaded": MODEL is not None,
        "active_request_count": active,
        "last_completed_at": last,
        "idle_seconds": _idle_seconds(),
        # R1 C8: the only version observation point for host-python nodes.
        "kit_version": KIT_VERSION,
    }


@app.get("/health")
def health():
    # Unauthenticated monitoring IF (parity with the pre-package server).
    # Dub pre-flight (bge_health_ok) gates on ok + model_loaded.
    return _status_body()


@app.get("/ready")
def ready(creds: HTTPAuthorizationCredentials = Security(_bearer)):
    _auth(creds)
    return _status_body()


@app.post("/embed")
def embed(req: EmbedRequest, creds: HTTPAuthorizationCredentials = Security(_bearer)):
    _auth(creds)
    if not req.query.strip():
        raise HTTPException(400, "empty query")
    query = req.query[:MAX_TEXT_CHARS]
    with _RequestActivity():
        model = get_model()
        out = model.encode(
            [query], batch_size=1, max_length=req.max_length,
            return_dense=True, return_sparse=False, return_colbert_vecs=False,
        )
    vec = out["dense_vecs"][0].tolist()
    assert_normalized(vec, where="embed_server./embed")
    return {"dense": vec}


@app.post("/embed_batch")
def embed_batch(req: EmbedBatchRequest, creds: HTTPAuthorizationCredentials = Security(_bearer)):
    _auth(creds)
    if not req.texts:
        raise HTTPException(400, "empty texts")
    if len(req.texts) > MAX_BATCH_TEXTS:
        raise HTTPException(400, f"too many texts (max {MAX_BATCH_TEXTS})")
    if any(not t.strip() for t in req.texts):
        # No zero-vec substitution: a
        # non-unit placeholder silently corrupts ip_ops ranking downstream.
        raise HTTPException(400, "empty text in batch")
    texts = [t[:MAX_TEXT_CHARS] for t in req.texts]
    with _RequestActivity():
        model = get_model()
        out = model.encode(
            texts, batch_size=min(32, len(texts)), max_length=req.max_length,
            return_dense=True, return_sparse=False, return_colbert_vecs=False,
        )
    vecs = [v.tolist() for v in out["dense_vecs"]]
    assert_batch_normalized(vecs, where="embed_server./embed_batch")
    return {"dense": vecs}


def main() -> None:
    import uvicorn
    global SERVER
    cfg = resolve_bind()
    config = uvicorn.Config(app, host=cfg.host, port=cfg.port)
    SERVER = uvicorn.Server(config)
    SERVER.run()


if __name__ == "__main__":
    main()
