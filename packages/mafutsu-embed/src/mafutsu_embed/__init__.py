"""mafutsu-embed — canonical BGE-M3 embed client, server, and norm.

Consumers vendor the built wheel — see RELEASE.md.
The wire contract is docs/EMBED_CONTRACT.md.
"""
__version__ = "0.1.0"

from .client import (
    DEFAULT_BATCH_SIZE,
    DEFAULT_MAX_LENGTH,
    EmbedClient,
    EmbedClientError,
    encode,
    encode_batch,
    get_default_client,
    promote_legacy_token_env,
)
from .config import resolve_bind, resolve_embed_endpoint
from .norm import (
    DEFAULT_MODEL,
    DEFAULT_TOL,
    EXPECTED_DIM,
    EXPECTED_DIM_BY_MODEL,
    EmbeddingDimMismatchError,
    EmbeddingNotNormalizedError,
    assert_batch_normalized,
    assert_dim,
    assert_normalized,
)

__all__ = [
    "DEFAULT_BATCH_SIZE",
    "DEFAULT_MAX_LENGTH",
    "DEFAULT_MODEL",
    "DEFAULT_TOL",
    "EXPECTED_DIM",
    "EXPECTED_DIM_BY_MODEL",
    "EmbedClient",
    "EmbedClientError",
    "EmbeddingDimMismatchError",
    "EmbeddingNotNormalizedError",
    "__version__",
    "assert_batch_normalized",
    "assert_dim",
    "assert_normalized",
    "encode",
    "encode_batch",
    "get_default_client",
    "promote_legacy_token_env",
    "resolve_bind",
    "resolve_embed_endpoint",
]
