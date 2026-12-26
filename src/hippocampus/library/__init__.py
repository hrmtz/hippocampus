"""hippocampus.library — external reference corpus ingest helpers.

Currently hosts the arXiv paper source layer:
  - sanitize:      injection scan/scrub (self-contained)
  - extract:       TeX(pandoc) / PDF full-text extraction
  - arxiv_client:  arXiv API metadata + e-print source fetch
  - arxiv_ingest:  orchestration → library.books + library.chunks
"""
