# SOPS による secrets hardening

default の `.env` は gitignored / mode `0600` です。長期運用する DB / API
credential には SOPS を推奨します。

## ルール

decrypt は child process の環境だけに行います。

```bash
sops exec-env secrets.enc.yaml '.venv/bin/hippocampus doctor'
```

編集は `sops edit`。decrypted YAML の表示、text tool への pipe、plaintext 中間
file の作成は行いません。

## 最小 setup

```bash
age-keygen -o ~/.config/sops/age/keys.txt
```

表示された **public** recipient を `.sops.yaml` に設定し:

```bash
cp secrets.template.yaml secrets.enc.yaml
sops edit secrets.enc.yaml
```

age private key は repository 外に置き、別系統で backup します。

## Service 実行

```bash
sops exec-env secrets.enc.yaml \
  '.venv/bin/hippocampus ingest claude-code'
```

systemd / cron は final process を `sops exec-env` 内で起動する小さな wrapper を
使います。wrapper には path / variable name だけを書き、値を書きません。

## 注意点

- argv は process listing / shell history から見える。
- subprocess error が DSN を再掲する場合がある。redaction helper / doctor を使う。
- transcript に混入した secret は runtime secret file を暗号化しても leak のまま。
  provider で rotate する。
- SOPS は at-rest file を守るが、compromised process / account は守らない。
- `.env`、age private key、decrypted file、service token を commit しない。
