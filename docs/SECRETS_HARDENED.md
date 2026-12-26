# Hardened secrets with SOPS

The default `.env` is convenient, gitignored, and mode `0600`. SOPS is the
recommended stronger boundary for long-lived database and API credentials.

## Rule

Decrypt only into a child process:

```bash
sops exec-env secrets.enc.yaml '.venv/bin/hippocampus doctor'
```

Use `sops edit` to modify the encrypted file. Do not print decrypted YAML,
pipe it through text tools, or write a plaintext intermediate file.

## Minimal setup

```bash
age-keygen -o ~/.config/sops/age/keys.txt
```

Create `.sops.yaml` with the printed **public** recipient, then:

```bash
cp secrets.template.yaml secrets.enc.yaml
sops edit secrets.enc.yaml
```

Keep the age private key outside the repository and back it up separately.

## Running services

For manual commands:

```bash
sops exec-env secrets.enc.yaml \
  '.venv/bin/hippocampus ingest claude-code'
```

For systemd or cron, use a small wrapper that executes the final process inside
`sops exec-env`. The wrapper should contain paths and variable names, never
credential values.

## Sharp edges

- Command-line arguments are visible to process listings and shell history.
- Debug output from subprocesses can reproduce a DSN; use hippocampus redaction
  helpers and `doctor`.
- A secret embedded in an ingested transcript remains a leak even if runtime
  secrets are encrypted. Rotate it.
- SOPS protects files at rest, not a compromised process or unlocked account.
- Do not commit `.env`, age private keys, decrypted files, or service tokens.
