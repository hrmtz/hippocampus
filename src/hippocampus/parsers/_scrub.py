"""Parser-facing API for the shared credential scrubber."""
from .credential_shapes import has_credential, scrub_text

# Backwards-compatible name used by older parsers.
_scrub = scrub_text

__all__ = ["has_credential", "scrub_text"]
