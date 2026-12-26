# BGE on-demand

`bge-ondemand` は semantic operation が必要になるまで BGE-M3 を停止し、必要時に
compose service を1回だけ起動し、idle interval 後に終了させます。

resident time は減りますが peak memory は減りません。load 中は約6 GB 必要です。

## Configure

```bash
hippocampus init --embed bge-ondemand
```

`EMBED_PROVIDER=bge-ondemand` と idle seconds、checkout-scoped state / endpoint
が設定されます。`hippocampus doctor` は model を起動せず cold / starting / hot /
failed を報告します。

## Startup algorithm

1. checkout-scoped state directory を解決。
2. inter-process startup lock。
3. endpoint health を再確認。
4. compose `bge` service だけを起動。
5. bounded deadline で health poll。
6. endpoint を返すか明示失敗。

concurrent caller は lock / service を共有します。BGE 起動で DB service を recreate
しません。

## Idle exit

request ごとに last-use を更新し、idle 後に embed server が終了します。次の
semantic request が再起動します。long ingest は自然に active を維持し、doctor は
semantic use に数えません。

## Port と endpoint

default は loopback port 8086 です。使用中で `BGE_ONDEMAND_URL` と
`BGE_ONDEMAND_PORT` のどちらも固定していなければ、supervisor は空いている
loopback port で一度だけ再試行し、checkout-scoped state に endpoint を記録します。
固定 endpoint / port が必要ならいずれかの変数を設定します。HTTP が healthy な
だけでなく embedding contract を満たす必要があります。

## Failure recovery

```bash
docker compose --profile bge logs --tail=200 bge
docker compose --profile bge up -d bge
hippocampus doctor
```

初回 download が壊れた場合は model-cache volume だけを修復し、`pg_data` を削除
しません。

主な failure は RAM 不足、cache corruption、port collision、token mismatch、
first-download deadline、Docker unavailable。semantic operation は unembedded
write に degrade しません。

## 他 mode を選ぶ場合

常時高負荷 / shared service は `bge-http`、lexical-only は `none`、model lifecycle
を MCP process 内に置ける場合だけ `bge-inprocess`。
