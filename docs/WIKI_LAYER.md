# Wiki knowledge layer

The wiki is for durable subject knowledge that a human is willing to review.
Unlike conversation memory, its page body is intentionally edited over time.

## Source of truth

`personal.wiki_pages.body_md` is authoritative. Claims and rendered HTML are
derived projections. Every accepted change has an append-only merge record.

## Workflow

```bash
hippocampus wiki status
hippocampus wiki show --page <slug>
hippocampus wiki propose --conv-id <conversation-id> --page <slug>
hippocampus wiki apply --merge-id <merge-id>
hippocampus wiki rollback --merge-id <merge-id>
```

`propose` stages a candidate body and prints a diff/checklist. Nothing changes
the live page until a human runs `apply`.

`rollback` is not a destructive history rewrite. It creates a new merge whose
body restores the prior revision.

## Trust boundary

- model output can draft but cannot self-approve;
- apply is one transaction and idempotent by merge ID;
- empty never-applied shells have an explicit discard command;
- feature flags separate installed schema from active behavior;
- the wiki writer uses a dedicated role;
- retrieved source conversations remain untrusted evidence.

## Read surface

```bash
hippocampus wiki serve
```

The HTTP renderer is read-only and binds localhost by default. Public access
must be through the operator’s authenticated tunnel. Rendering supports
Markdown, `[[wikilink]]`, numbering, and category navigation.

## What belongs here

Use wiki for reviewed explanations, models, and study notes. Keep:

- exact conversation history in conversation memory;
- agent rules in ghost memory;
- daily reflection in diary;
- machine-extracted claims in facts;
- research source text in library.

This separation prevents a model-generated summary from silently becoming
human-approved knowledge.
