# Documentation map

This directory contains three different kinds of material. Do not treat them as
equally current.

## Start here

| Need | Document |
|---|---|
| Install or upgrade | [INSTALL.md](../INSTALL.md) |
| Understand the system | [ARCHITECTURE.md](ARCHITECTURE.md) |
| Review privacy and trust boundaries | [PRIVACY.md](../PRIVACY.md) |
| Diagnose embedding | [BGE_ONDEMAND.md](BGE_ONDEMAND.md), [EMBED_CONTRACT.md](EMBED_CONTRACT.md) |

## Memory and knowledge layers

| Layer | Guide | Status |
|---|---|---|
| Extracted facts | [EXTRACTED_FACTS.md](EXTRACTED_FACTS.md) | Available |
| Temporal Facts migration 039 | [TEMPORAL_FACTS.md](TEMPORAL_FACTS.md) | Release candidate; off until an operator applies it |
| Ghost memory | [GHOST_LAYER_USER.md](GHOST_LAYER_USER.md) | Available, opt-in |
| Diary | [DIARY.md](DIARY.md) | Available, opt-in |
| Diary reflections import + retrieval | [DIARY_REFLECTIONS.md](DIARY_REFLECTIONS.md) | Release candidate; off until an operator enables the flags |
| Wiki | [WIKI_LAYER.md](WIKI_LAYER.md) | Available, feature-flagged |
| arXiv library and grinder | [ARXIV.md](ARXIV.md) | Manual ingest available; grinder Phase 0S candidate |
| claude.com/blog library | [CLAUDE_BLOG.md](CLAUDE_BLOG.md) | Manual ingest available; automation off until an operator enables it |
| Cross-repository code memory | [DEJA_CODE.md](DEJA_CODE.md) | Available, code tier |

## Access and operations

- [CONNECTOR.md](CONNECTOR.md) — read-only OAuth connector for claude.ai.
- [SECRETS_HARDENED.md](SECRETS_HARDENED.md) — optional SOPS-based secret
  handling.

## Status vocabulary

- **Available** — present in this tree and covered by the normal test suite.
- **Opt-in** — available, but inactive until configured or scheduled.
- **Feature-flagged** — schema may exist while reads/writes remain disabled.
- **Release candidate** — implemented and tested. Off by default until an
  operator releases, activates, or applies it.
- **Design** — proposal or historical rationale; not an operator contract.

## Historical material

Design history, operator handoffs, and review evidence are not included in this public snapshot.
