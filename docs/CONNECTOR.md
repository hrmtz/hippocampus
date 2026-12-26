# claude.ai and ChatGPT OAuth connector

The connector lets supported claude.ai and ChatGPT clients search a bounded
subset of hippocampus. It is a separate read-only service, not the stdio MCP
server published on the internet.

## Surface

The connector uses an explicit tool allowlist for bounded conversation,
recency, library, and diary search. Diary tools (`get_diary`, `search_diary`)
are a deliberate opt-in. The allowlist excludes ghost rules, extracted facts,
full transcripts, and write tools.

Diary can contain especially sensitive first-person reflection. Operators who
do not want it on the remote surface must remove both diary tools from
`CONNECTOR_TOOL_ALLOWLIST` and rerun the allowlist tests before deployment.
Changing this allowlist is a security change and requires review.

## Security boundary

- single-owner OAuth client;
- issuer and resource/audience binding;
- short-lived access and longer refresh tokens;
- authenticated TLS tunnel;
- request-chain call budget;
- bounded tool outputs;
- connector read audit;
- least-privilege database role.

Audit is operational evidence, not authorization. Token and SQL checks enforce
authorization before a tool runs.

## Deployment outline

1. Create a dedicated read-only PostgreSQL role.
2. Generate connector client credentials in a secret store.
3. Configure issuer/resource URLs to the final HTTPS origin.
4. Start `hippocampus-mcp-connector-oauth` on localhost.
5. Expose it only through an authenticated TLS tunnel.
6. Register the OAuth connector in claude.ai or ChatGPT.
7. Test allowed and denied tools from a non-admin client.

ChatGPT Pro can attach the read-only surface through Developer mode. Use the
same `/mcp` resource URL, choose OAuth, and configure the static client
credentials in Advanced settings. The authorization-server metadata advertises
`offline_access` so ChatGPT can retain the rotating refresh grant.

ChatGPT is opt-in. Until `HIPPOCAMPUS_CONNECTOR_CHATGPT_CALLBACK` is set the
redirect allowlist holds the claude.ai callback alone, so a deployment that
never registers a ChatGPT app carries no chatgpt.com origin at all.

New developer-mode apps receive an exact callback URL shaped like
`https://chatgpt.com/connector/oauth/{callback_id}`. Copy the URL shown by
ChatGPT into `HIPPOCAMPUS_CONNECTOR_CHATGPT_CALLBACK` and restart the connector.
The server validates that exact ChatGPT origin/path and does not accept a
redirect wildcard. An app still on the legacy shared callback sets that URL in
the same variable.


## Operational checks

- issuer metadata and resource URL agree with the public origin;
- tokens for another audience are rejected;
- expired/invalid refresh tokens fail;
- budget exhaustion stops additional calls;
- tool output remains bounded;
- denied tools are absent, not merely documented as forbidden;
- audit failures are visible without leaking arguments or credentials.

## Failure behavior

- missing secret or malformed URL: refuse startup;
- invalid token/audience: reject request;
- database unavailable: return bounded failure;
- budget exceeded: stop the chain;
- tunnel unavailable: local service remains unexposed.

Do not weaken the connector by pointing it at an administrator DSN.
