# mafutsu-embed release runbook

4 手で 1 release。tag ⇔ version 不一致は build script が拒否する。

```bash
# 1. version bump (packages/mafutsu-embed/pyproject.toml の version)
# 2. tag (annotated、tag 名 = embed-kit/v<version>)
git tag -a embed-kit/v0.1.0 -m "embed-kit v0.1.0"
# 3. wheel build + sha256 manifest (tag/version 一致検証込み)
bash packages/mafutsu-embed/build_wheel.sh   # → dist/ に whl + requirements-kit.txt
# 4. 消費 repo の vendor/ に whl + requirements-kit.txt を入替え commit
#    rebuild the image after replacing the wheel
```

消費側 Dockerfile の install は hash 検証必須:

```dockerfile
COPY vendor/ ./vendor/
RUN pip install --require-hashes -r vendor/requirements-kit.txt
```

- vendor/ に wheel が 2 つ以上あれば build_wheel.sh / CI が拒否
- 稼働版の照合: `/health` の `kit_version` == vendor wheel の version
- set `BGE_EMBED_TOKEN` in the deploy's own secret file
