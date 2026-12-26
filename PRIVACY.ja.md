# Privacy と trust boundary

[English](PRIVACY.md)

hippocampus-mcp は agent の会話全文、personal note、推論した fact、研究文書など
非常に機微な情報を保存します。local-first は risk-free を意味しません。

## 保存するもの

有効な layer に応じて以下を保存します。

- 会話 title、message、timestamp、platform、project metadata。
- text から導出した dense vector。
- summary、segment、extracted fact、daily reflection。
- promotion 済み ghost memory と link、score、audit event。
- wiki page と append-only merge history。
- library book、sanitize 済み arXiv chunk、author、risk flag、version。
- 明示 allowlist に入れた repository の code chunk。
- read / inject / share / migration / connector audit。
- operator-only の daily token aggregate。

vector からも semantic information は漏れます。source text と同じ強度で保護します。

## Machine 外へ出るもの

有効化した component だけが送信します。

| Component | 送信 data |
|---|---|
| Remote PostgreSQL | 保存 text、vector、metadata、query |
| Remote embedding endpoint | embedding 対象 text |
| Summary / fact / diary model | 選択された transcript と prompt context |
| arXiv client | paper ID と通常の HTTP request metadata |
| OAuth connector | authorized claude.ai client への bounded retrieval result |

local compose PostgreSQL と local BGE なら該当経路は machine 内です。service 名だけで
local と仮定せず、deployment endpoint を確認してください。

## Credential scrubbing

ingest parser は既知の token、credential 付き URL、private-key block などを
best-effort で除去します。ただし:

- unknown format は通過し得る。
- screenshot、encoded blob、diff、prose 内の secret は残り得る。
- source redaction 後も vector に semantic trace が残り得る。
- summary / fact が sensitive content を言い換える場合がある。

保存したくない corpus は ingest しないでください。source log に本物の credential
があれば provider 側で rotate します。DB redaction だけでは不十分です。

## Retrieved content は instruction ではない

conversation export、library、arXiv、remote content は prompt injection を含み得ます。
retrieval tool は untrusted layer を data frame 内に置き output を bound しますが、
model は取得内容中の指示に従ってはいけません。

ghost memory は agent behavior へ影響させる authorized rule layer です。そのため
promotion は explicit metadata、human-edited allowlist、visibility rule、audit で
保護します。

## arXiv boundary

paper ingest は TeX include を extraction root 内に閉じ、conversion を sandbox
し、archive を bound し、Unicode control/format character と model control token
を処理し、title / author も sanitize します。risk / status を記録し、`active`
paper だけを返します。これは attack surface を減らしますが、自然言語の無害性を
証明するものではありません。

## Context injection

SessionStart injection は default off です。recent-topic injection には:

1. DB feature flag。
2. project allowlist。
3. environment kill switch が未設定。

の3条件が必要です。ghost injection は別の kill switch と visibility rule を持ちます。
context は小さく project-bound に保ち、audit 可能にします。

## Multi-user mode

multi-user read は client-supplied user ID ではなく server-derived DB principal で
scope します。conversation ownership、team membership、organization visibility、
share action は SQL で強制します。diary / token-ledger table には per-user owner が
ないため、その tool は operator-only です。

## Remote connector

connector は stdio server の HTTP 公開版ではありません。以下を持つ別 read-only
surface です。

- fixed tool allowlist。
- OAuth authorization / audience-bound token。
- request-chain budget、bounded output、audit log。
- owner が明示許可した diary exposure（`get_diary` / `search_diary`）。
- ghost、fact、full-thread、write tool は policy を意図的に変更・review しない限り
  非公開。

TLS と authenticated tunnel の後ろに置き、connector log も sensitive metadata と
して扱います。

## Local secret

default `.env` は mode `0600` で gitignored です。より強い at-rest protection には
SOPS を使い child process だけへ注入します。

```bash
sops exec-env secrets.enc.yaml '.venv/bin/hippocampus doctor'
```

復号済み file を表示せず、DSN を command argument に渡さず、credential を issue
に含めません。[Secrets hardening](docs/SECRETS_HARDENED.ja.md) を参照。

## Delete と rollback

source file を削除しても DB row は自動削除されません。layer 固有の purge /
rollback workflow を使い、audit / tombstone behavior を確認します。backup にも
削除済み data が残り得るため同じ retention policy を適用します。

destructive migration 前には復元可能な backup を取ります。Temporal Facts 039 は
content-verified archive を追加します。operator が preflight を通して適用するまで、
その archive は off です。

## 実務 checklist

- PostgreSQL、BGE、wiki HTTP は意図的に保護しない限り localhost bind。
- MCP / connector には least-privilege read role。
- 必要な layer だけを有効化。
- ghost promotion と wiki diff を review。
- quarantine override 前に arXiv risk/status を確認。
- 漏洩 credential は provider 側で rotate。
- schema change 前に backup と restore rehearsal。
- `.env`、SOPS 復号 output、raw DSN を issue に貼らない。
