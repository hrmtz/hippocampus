# claude.ai / ChatGPT OAuth connector

connector は対応する claude.ai / ChatGPT client から hippocampus の bounded
subset を検索できるようにします。stdio MCP server を internet 公開するのでは
なく、別の read-only service です。

## Surface

bounded conversation / recency / library / diary search の explicit allowlist
だけを公開します。diary tool (`get_diary`, `search_diary`) は deliberate opt-in
です。ghost rule、fact、full transcript、write tool は除外します。

diary は特に機微な first-person reflection を含みます。remote surface に出したく
ない operator は `CONNECTOR_TOOL_ALLOWLIST` から diary 2 tool を除外し、
allowlist test を再実行してから deploy してください。allowlist change は
security change です。

## Security boundary

- single-owner OAuth client。
- issuer / resource audience binding。
- short-lived access / refresh token。
- authenticated TLS tunnel。
- request-chain call budget。
- bounded output。
- connector read audit。
- least-privilege DB role。

audit は evidence であり authorization ではありません。token / SQL check が tool
実行前に authorization を強制します。

## Deployment

1. dedicated read-only PG role。
2. secret store で client credential 作成。
3. final HTTPS origin に issuer/resource URL を設定。
4. localhost で `hippocampus-mcp-connector-oauth` 起動。
5. authenticated TLS tunnel だけで公開。
6. claude.ai または ChatGPT に OAuth connector 登録。
7. non-admin client で allow / deny を test。

ChatGPT Pro は Developer mode から read-only surface を接続できます。同じ
`/mcp` resource URL を指定し、OAuth を選択して Advanced settings に static
client credential を設定します。authorization-server metadata は rotating
refresh grant を維持できるよう `offline_access` を advertise します。

ChatGPT は opt-in です。`HIPPOCAMPUS_CONNECTOR_CHATGPT_CALLBACK` を設定する
までは redirect allowlist に claude.ai の callback しか入りません。ChatGPT app
を登録しない deployment は chatgpt.com origin を一切持ちません。

新規 developer-mode app には
`https://chatgpt.com/connector/oauth/{callback_id}` 形式の固有 callback が
発行されます。ChatGPT が表示した URL をそのまま
`HIPPOCAMPUS_CONNECTOR_CHATGPT_CALLBACK` に設定し、connector を再起動します。
server は ChatGPT の正確な origin/path を検証し、redirect wildcard は許可
しません。legacy の共有 callback を使う app は、その URL を同じ変数に設定
します。


## Check

audience mismatch / expiry を拒否し、budget exhaustion で chain を停止し、output を
bound し、denied tool は surface に存在しないことを確認します。admin DSN を
connector に渡して境界を弱めないでください。
