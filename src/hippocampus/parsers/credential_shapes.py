"""Credential shapes used by the ingest scrubber.

This repo owns this copy. Offsets refer to the original text; callers can
count or redact without logging it.
"""
from __future__ import annotations

import re
from typing import Iterator, NamedTuple


class Hit(NamedTuple):
    kind: str
    start: int
    end: int
    value_start: int
    value_end: int


# Cheap literal guards avoid running every regex over every message. If the
# guard is empty, a separator or other dedicated guard is checked below.
def _rule(kind: str, needle: str, expression: str):
    return kind, needle, re.compile(expression, re.ASCII)


_RULES = (
    _rule("anthropic-key", "sk-ant-", r"(?:(?<=\\[nrt])|(?<=\\u[0-9a-fA-F]{4})|(?<![A-Za-z0-9]))sk-ant-[A-Za-z0-9_-]{20,}"),
    _rule("openrouter-key", "sk-or-", r"(?:(?<=\\[nrt])|(?<=\\u[0-9a-fA-F]{4})|(?<![A-Za-z0-9]))sk-or-[A-Za-z0-9_-]{20,}"),
    _rule("openai-proj-key", "sk-proj-", r"(?:(?<=\\[nrt])|(?<=\\u[0-9a-fA-F]{4})|(?<![A-Za-z0-9]))sk-proj-[A-Za-z0-9_-]{20,}"),
    _rule("openai-key", "sk-", r"(?:(?<=\\[nrt])|(?<=\\u[0-9a-fA-F]{4})|(?<![A-Za-z0-9]))sk-[A-Za-z0-9]{32,}"),
    _rule("google-key", "AIza", r"AIza[A-Za-z0-9_-]{35}"),
    _rule("github-finegrained", "github_pat_", r"github_pat_[A-Za-z0-9_]{50,}"),
    _rule("github-refresh", "ghr_", r"ghr_[A-Za-z0-9]{36,}"),
    _rule("github-pat", "gh", r"gh[posu]_[A-Za-z0-9]{30,}"),
    _rule("aws-akid", "A", r"(?:AKIA|ASIA)[0-9A-Z]{16}"),
    _rule("cloudflare-user", "cfut_", r"cfut_[A-Za-z0-9_-]{20,}"),
    _rule("cloudflare-api", "cfat_", r"cfat_[A-Za-z0-9]{20,}"),
    _rule("stripe", "k_live_", r"[sr]k_live_[A-Za-z0-9]{20,}"),
    _rule("tailscale", "tskey-", r"tskey-[A-Za-z0-9_-]{20,}"),
    _rule("huggingface", "hf_", r"(?:(?<=\\[nrt])|(?<=\\u[0-9a-fA-F]{4})|\b)hf_[A-Za-z0-9]{30,}"),
    _rule("age-secret", "AGE-SECRET-KEY-1", r"AGE-SECRET-KEY-1[0-9A-Z]{50,}"),
    _rule("slack", "x", r"(?:xoxe[.-](?:xox[bp]-|xapp-)?|xox[abcdposr]-|xapp-|xwfp-)[A-Za-z0-9._%-]{10,}"),
    _rule("supabase", "-auth-token", r"sb-[a-z0-9]{8,}-auth-token"),
    _rule("jwt", "eyJ", r"eyJ[A-Za-z0-9_=-]{10,}\.(?:eyJ[A-Za-z0-9_=-]{10,}|[A-Za-z0-9_-]{20,})\.[A-Za-z0-9_=-]{10,}"),
    _rule("discord-webhook", "/api/webhooks/", r"https?://(?:ptb\.|canary\.)?discord(?:app)?\.com/api/webhooks/\d+/(?P<value>[A-Za-z0-9_-]{40,})"),
    _rule("discord-bot", ".", r"(?:(?<=\\[nrt])|(?<=\\u[0-9a-fA-F]{4})|\b)[MNO][A-Za-z0-9_-]{22,27}\.[A-Za-z0-9_-]{6}\.[A-Za-z0-9_-]{27,}"),
    _rule("telegram-bot", ":", r"(?:(?<=/bot)|(?<=\\[nrt])|(?<=\\u[0-9a-fA-F]{4})|(?<!\w))\d{6,12}:AA[A-Za-z0-9_-]{33}(?![A-Za-z0-9_-])"),
    _rule("private-key-block", "PRIVATE KEY-----", r"-----BEGIN (?:RSA |EC |OPENSSH |DSA |ENCRYPTED )?PRIVATE KEY-----[\s\S]*?-----END (?:RSA |EC |OPENSSH |DSA |ENCRYPTED )?PRIVATE KEY-----"),
    _rule("bearer-token", "", r"(?i:bearer)\s+(?P<value>[A-Za-z0-9_.+/=-]{20,})"),
    _rule("url-creds", "://", r"(?i:https?|postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis|amqp|ftp|libsql)://[^:/@\s<>]+:(?P<value>[^@\s]+)@"),
    _rule("url-creds-path", "", r"(?i:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis|amqp|libsql)[-:_]{2,3}[^:/@\s<>]+:(?P<value>[^@/\s<>]+)@"),
)
_ASSIGN_KINDS = ("env-secret-assign", "hex-secret-assign", "line-channel-assign",
                 "password-assign", "api-key-assign")
KINDS = tuple(kind for kind, _, _ in _RULES) + _ASSIGN_KINDS
# Match a whole identifier once, including prefixes/suffixes and optional
# quotes around keys in JSON/YAML. A word boundary avoids quadratic retries
# on long opaque strings (logs routinely contain base64-encoded attachments).
_ASSIGN = re.compile(
    # An escape (\n, \u0026, \x26) ends the previous token. Other text after a
    # backslash can still be a label (\password=), but a \u or \x escape cannot.
    r"""(?:(?<=\\u[0-9a-fA-F]{4})|(?<=\\x[0-9a-fA-F]{2})|(?<=\\[nrtbf])"""
    r"""|(?<![\w-])(?:(?<!\\)|(?!u[0-9a-fA-F]{4}|x[0-9a-fA-F]{2})))"""
    r"""(?P<option>--?)?(?P<label>[a-zA-Z_][\w-]*)(?:\\?["'])?"""
    r"""(?:\s*[=:]\s*|(?(option)[ \t]+|(?!)))""", re.ASCII
)
_YAML_CHILD = re.compile(r"""(?:[\w.-]+|"[^"\r\n]+"|'[^'\r\n]+')[ \t]*:(?:\s|$)""", re.ASCII)
_MYSQL_COMMAND = re.compile(r"\bmysql(?:dump)?(?=[ \t])[^;&|\r\n]*")
_MYSQL_SHORT = re.compile(r"""[ \t]-p["']?(?P<value>[^\s'";|&]{6,})""")
# Allow commas inside a value, stopping before a comma-delimited next assignment.
_VALUE_PART = r"""[^\s\x27";<>,`]"""
_VALUE = re.compile(_VALUE_PART + r"*(?:,(?![\w-]+[=:])" + _VALUE_PART + r"*)*", re.ASCII)
_PASSWORD_VALUE = re.compile(r"""[^\s\x27"]+""")
# After a YAML/JSON colon, a semicolon is part of the plain scalar, not a shell separator.
_COLON_PART = r"""[^\s\x27"<>,`]"""
_COLON_VALUE = re.compile(_COLON_PART + r"*(?:,(?![\w-]+[=:])" + _COLON_PART + r"*)*", re.ASCII)
_BLOCK_HEADER = re.compile(r"[|>](?:[1-9][-+]?|[-+][1-9]?)?[ \t]*(?:#[^\r\n]*)?\r?\n")
# Where a digest ends: whitespace, quotes, non-ASCII text, prose punctuation not
# followed by more token characters, or the next query parameter.
_DIGEST_END = re.compile(r"""[\s'"`]|[^\x00-\x7f]|\\(?:[nrt"]|u(?!00[0-7])[0-9a-fA-F]{4}|u00(?:0[9aAdD]|2[027]))"""
                         r"""|(?:&|\\u0026)(?=[\s&]|\\u0026|[\w.-]+=|$)"""
                         r"""|[.,:;!?)\]}*~]{1,8}(?=[\s'"`]|[^\x00-\x7f]|\\(?:[nrt"]|u(?!00[0-7])[0-9a-fA-F]{4}|u00(?:0[9aAdD]|2[027]))|$)""")
_SECRET_SUFFIX = re.compile(r"_?(?:TOKEN|SECRET|PASSWORD|PASSWD|PWD|API_KEY|SECRET_KEY|ACCESS_KEY|PRIVATE_KEY)"
                            r"(?:_SH)?(?:_(?:PROD|STAGING|STG|DEV|OLD|NEW|TEST|LIVE|V?\d+))?$")
# Labels whose short values are not secrets: shell working directories and model special tokens.
_SHORT_EXEMPT = re.compile(r"(?:OLD)?PWD|(?:EOS|BOS|PAD|UNK|SEP|CLS|MASK)_TOKEN")
_PROSE_SLUG = re.compile(r"[a-z]+(?:[-_][a-z]+)+")
_LIST_PREFIX = re.compile(r"[ \t]*(?:-[ \t]+)*")
_FLAG_WORDS = {"true", "false", "yes", "no", "on", "off", "none", "null", "required", "optional",
               "enabled", "disabled", "undefined", "unset", "empty", "default", "auto", "inherit"}
# A digest-named object (e.g. <md5>.png) is a name, not a secret.
# Known-benign text after a digest under a bare key label: a file extension,
# an object path, or a multi-part platform/cache suffix. Anything else is secret.
_QUERY_END = re.compile(r"[&#]|\\u00(?:26|23)")
_FILE_EXT = (r"\.(?i:png|jpe?g|gif|webp|svg|ico|bmp|tiff?|pdf|txt|md|json|jsonl|ya?ml|xml|csv|tsv"
             r"|parquet|arrow|avro|orc|sqlite3?|db|gz|tgz|zip|tar|bz2|xz|zst|7z|bin|dat|log|html?"
             r"|css|m?js|map|wasm|mp[34]|wav|ogg|webm|mov|sha256|sha1|md5|sig|npy|npz|pt|pth"
             r"|safetensors|onnx|pkl)(?![A-Za-z0-9])")
_DIGEST_BENIGN = re.compile(rf"(?:{_FILE_EXT}){{1,2}}|/[\w./-]*{_FILE_EXT}|(?:-[a-z][a-z0-9_]*){{2,}}")
# A heading, prose word or type name under a bare label: "Overview", "identifier", "TEXT".
# shortcut: a random lowercase run under a bare unquoted YAML label is missed too (#308).
_HEADING_WORD = re.compile(r"[A-Za-z][a-z]*|[A-Z]+")
_VARIABLE = re.compile(r"\$(?:[A-Za-z_]\w*|\{[A-Za-z_]\w*(?::[-+?=][^}]*)?\})")
_CODE = re.compile(
    r"(?:process\.env\.[A-Za-z_]\w*|(?:os\.(?:environ|getenv)|process\.env)(?:\[[^\]]*\]?)?"
    r"|[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*\([^()\n]*\))"
)
_PATH = re.compile(r"(?:\.{0,2}/|~/|[A-Za-z]:[\\/])[^\s]+")
_URL = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s]+")
_PUBLIC_LABEL = re.compile(r"(?:tokenizer|(?:total|input|output|cached|completion|prompt)_tokens)$", re.I)
_TYPE_WORDS = {"string", "str", "bool", "boolean", "none", "null", "undefined", "assistant",
               "text", "varchar", "char", "int", "integer", "bytea", "uuid"}
_GENERIC = re.compile(r"token|secret|passw(?:or)?d|api[_-]?key|private[_-]?key|access[_-]?key", re.I | re.ASCII)
_LEGACY_LABEL = re.compile(r"[A-Z_]+")
_LEGACY_WORDS = ("KEY", "CREDENTIAL", "PWD", "AUTH", "CERT", "PRIVATE")
_LINE = re.compile(r"(?:line[_-]?)?channel[_-]?(?:access[_-]?token|secret)$", re.I | re.ASCII)
_HEX = re.compile(r"[a-fA-F0-9]{32,}")
_PLACEHOLDER = re.compile(r"(?i:your[_-].*[_-]here|x{4,}|\*{4,}|replace[_-]?me|changeme|placeholder|dummy|example|test-token)")
_ASSIGN_WORDS = ("token", "secret", "passw", "key", "credential", "pwd", "auth", "cert", "private")


_END_QUOTE = {q: re.compile(f"[{q}\\r\\n]") for q in ('"', "'")}


def _quoted_end(text: str, start: int, quote: str, escaped: bool) -> int:
    # Binary quotes in serialized JSON have one extra escaping layer.
    position = start
    while True:
        match = _END_QUOTE[quote].search(text, position)
        if not match:
            return len(text)
        stop = match.start()
        if text[stop] != quote:
            return stop
        before = stop
        while before > start and text[before - 1] == "\\":
            before -= 1
        if (stop - before) % (4 if escaped else 2) == (1 if escaped else 0):
            # A doubled single quote is YAML's escape (and shell concatenation): keep reading.
            if quote == "'" and not escaped and text.startswith("''", stop):
                position = stop + 2
                continue
            return stop - int(escaped)
        position = stop + 1


def _hex_secret(value: str) -> bool:
    """A value starting with a digest, unless what follows is a known-benign name part."""
    digest = _HEX.match(value)
    return bool(digest) and not _DIGEST_BENIGN.fullmatch(value, digest.end())


def _block_scalar(text: str, key_start: int, header_start: int) -> tuple[int, int] | None:
    """Span of a YAML block scalar made only of opaque single-token lines."""
    header = _BLOCK_HEADER.match(text, header_start)
    if not header:
        return None
    line_start = text.rfind("\n", 0, key_start) + 1
    # A list item's "- " markers count as indentation of its keys.
    key_indent = _LIST_PREFIX.match(text, line_start, key_start).end() - line_start
    first = last = None
    position = header.end()
    while position < len(text):
        newline = text.find("\n", position)
        line_end = len(text) if newline < 0 else newline
        line = text[position:line_end].rstrip("\r")
        stripped = line.lstrip(" \t")
        if stripped:
            if len(line) - len(stripped) <= key_indent:
                break  # a sibling or parent key ends the block
            if len(stripped.split()) != 1:
                return None  # prose, not an opaque token
            if first is None:
                first = position + len(line) - len(stripped)
            last = position + len(line.rstrip())
        position = line_end + 1
    if first is None or _PROSE_SLUG.fullmatch(text[first:last]):
        return None
    return first, last


def _secret_label(label: str) -> bool:
    lower = label.lower()
    return bool(label) and (lower in {"key", "token", "secret", "password"} or bool(_GENERIC.search(label))
                            or (bool(_LEGACY_LABEL.fullmatch(label)) and any(w in label for w in _LEGACY_WORDS))
                            or lower.endswith("pwd"))


def _assignment_hits(text: str) -> Iterator[Hit]:
    cursor = 0
    while match := _ASSIGN.search(text, cursor):
        cursor = match.end()
        label = match["label"]
        if (not match["option"] and match.start() > 0 and text[match.start() - 1] == "\\"
                and label[0] in "nrtbf" and _secret_label(label[1:])):
            label = label[1:]
        lower = label.lower()
        is_hex_key = lower in {"key", "token", "secret", "password"}
        legacy = _LEGACY_LABEL.fullmatch(label) and any(w in label for w in _LEGACY_WORDS)
        if (lower == "nopasswd" or _PUBLIC_LABEL.fullmatch(label)
                or not (is_hex_key or _GENERIC.search(label) or legacy or lower.endswith("pwd"))):
            continue
        if text[max(0, match.start() - 5):match.start()] == "/etc/" and lower == "passwd":
            continue
        start = match.end()
        if ("\n" in match[0] or "\r" in match[0]) and _YAML_CHILD.match(text, start):
            continue
        if start == len(text):
            continue
        is_password = lower.endswith(("password", "passwd", "pwd"))
        is_api_key = lower.replace("-", "").replace("_", "") in {"apikey", "secretkey", "accesstoken", "authtoken"}
        escaped = text.startswith(('\\"', "\\'"), start)
        quote = text[start + int(escaped)]
        colon = ":" in match[0] and "=" not in match[0]
        block = _block_scalar(text, match.start(), start) if colon and quote not in "\"'" else None
        if not (_LINE.fullmatch(label) or is_password or is_api_key or _GENERIC.search(label) or legacy):
            # Only a digest can make this label a secret. Peek without parsing the
            # scalar, so a nested assignment inside it is still scanned and long
            # repeated labels stay linear.
            peek = block[0] if block else start + (1 + int(escaped) if quote in "\"'" else 0)
            if not _HEX.match(text, peek):
                continue
        digest = None
        if is_hex_key and not is_password and quote not in "\"'" and not block:
            # A digest followed by prose punctuation or the next query parameter
            # ends there; decide from a bounded lookahead, not the whole run.
            digest = _HEX.match(text, start)
            in_query = (match.start() > 0 and text[match.start() - 1] in "?&"
                        or text.endswith("\\u0026", 0, match.start()))
            benign = digest and lower == "key" and _DIGEST_BENIGN.match(text, digest.end())
            stop = benign.end() if benign else digest.end() if digest else start
            if digest and not (stop == len(text) or _DIGEST_END.match(text, stop)
                               or (in_query and _QUERY_END.match(text, stop))):
                digest = benign = None
            if benign:
                cursor = stop
                continue
        if quote in "\"'":
            start += 1 + int(escaped)
            end = _quoted_end(text, start, quote, escaped)
        elif block:
            start, end = block
        elif digest:
            end = digest.end()
        else:
            pattern = _PASSWORD_VALUE if is_password else _COLON_VALUE if colon else _VALUE
            value = pattern.match(text, start)
            if value is None:
                continue
            end = value.end()
        # Consume the parsed scalar once, even when it contains many embedded
        # assignment delimiters. Rescanning its suffix at each label is quadratic.
        cursor = max(cursor, end)
        value = text[start:end]
        if lower == "key" and (named := _HEX.match(value)) and _DIGEST_BENIGN.fullmatch(value, named.end()):
            continue  # a digest-named file, e.g. {"KEY": "<md5>.png"}
        if (value.startswith(("[REDACTED", "<REDACTED", "ENC[")) or
                _PLACEHOLDER.fullmatch(value) or _VARIABLE.fullmatch(value)):
            continue
        # A reference or type is context, not the contents of the referenced secret.
        # Only discard complete expressions; a substitution prefix can be part of a password.
        public_field = lower.endswith(("_path", "_file", "_url", "_endpoint"))
        if (public_field or label in {"PWD", "OLDPWD"}) and (_PATH.fullmatch(value) or _URL.fullmatch(value)):
            continue
        if (lower.endswith("_name") or lower in {"secretname", "token_type"}) and re.fullmatch(r"[a-z]+(?:[-_][a-z]+)+", value):
            continue
        if quote not in "\"'" and not block and _CODE.fullmatch(value.rstrip(";,")):
            continue
        if _LINE.fullmatch(label):
            kind = "line-channel-assign"
        elif is_hex_key and _hex_secret(value):
            kind = "hex-secret-assign"
        elif is_password and lower != "nopasswd":
            kind = "password-assign"
        elif is_api_key:
            kind = "api-key-assign"
        elif _GENERIC.search(label) or legacy:
            kind = "env-secret-assign"
        else:
            continue
        # Retain short mixed-character passwords from env exports. Bare words
        # after a colon are usually type annotations or prose, e.g. password: string.
        if (kind == "password-assign" and value.rstrip(";,").lower() in _TYPE_WORDS
                and quote not in "\"'" and ":" in text[match.start():match.end()]):
            continue
        # An uppercase label ending in a secret word is deliberate configuration;
        # accept shorter values there, but not flags or bare numbers.
        bare = value.rstrip(".;,}])")
        if bare.lower() in _FLAG_WORDS:
            continue
        suffix = _SECRET_SUFFIX.search(label)
        if not (suffix and _LEGACY_LABEL.fullmatch(label)) or _SHORT_EXEMPT.fullmatch(label):
            short_ok = False
        else:
            heading = ("=" not in match[0] and suffix.start() == 0 and quote not in "\"'"
                       and _HEADING_WORD.fullmatch(bare))
            short_ok = not heading and (kind == "password-assign" or not bare.isdigit())
        minimum = (4 if short_ok else 6) if kind == "password-assign" else (8 if short_ok else 16)
        if len(value) >= minimum:
            yield Hit(kind, match.start(), end, start, end)

def iter_hits(text: str | None) -> Iterator[Hit]:
    """Yield non-overlapping secret spans in source order, with context spans."""
    if not text:
        return
    hits = []
    folded = text.lower()
    for kind, needle, pattern in _RULES:
        if needle and needle not in text:
            continue
        if kind == "url-creds-path" and "@" not in text:
            continue
        if kind == "bearer-token" and "bearer" not in folded:
            continue
        for match in pattern.finditer(text):
            start, end = match.span("value") if "value" in pattern.groupindex else match.span()
            value = text[start:end]
            if kind == "aws-akid" and value == "AKIA" + "IOSFODNN7EXAMPLE":
                continue
            if value.startswith(("[REDACTED", "<REDACTED")) or _PLACEHOLDER.fullmatch(value):
                continue
            hits.append(Hit(kind, match.start(), match.end(), start, end))
    if "-p" in text and "mysql" in text:
        for command in _MYSQL_COMMAND.finditer(text):
            for opt in _MYSQL_SHORT.finditer(text, command.start(), command.end()):
                start, end = opt.span("value")
                value = text[start:end]
                if value.startswith(("[REDACTED", "<REDACTED")) or _PLACEHOLDER.fullmatch(value) or _VARIABLE.fullmatch(value):
                    continue
                hits.append(Hit("password-assign", opt.start() + 1, end, start, end))
    if ("=" in text or ":" in text or "-" in text) and any(word in folded for word in _ASSIGN_WORDS):
        hits.extend(_assignment_hits(text))
    # Providers precede assignments for equal spans. Merge partial overlaps
    # so a wider quoted assignment or multiline PEM can never leak a suffix.
    pending = None
    for hit in sorted(hits, key=lambda h: (h.value_start, -h.value_end)):
        if pending and hit.value_start < pending.value_end:
            if hit.value_end > pending.value_end:
                pending = Hit(pending.kind, min(pending.start, hit.start), max(pending.end, hit.end),
                              pending.value_start, hit.value_end)
            continue
        if pending:
            yield pending
        pending = hit
    if pending:
        yield pending


def scrub_text(text: str | None) -> str | None:
    if not text:
        return text
    chunks = []
    pos = 0
    for hit in iter_hits(text):
        chunks.extend((text[pos:hit.value_start], f"[REDACTED:{hit.kind}]"))
        pos = hit.value_end
    return "".join(chunks) + text[pos:] if chunks else text


def has_credential(text: str | None) -> bool:
    return next(iter_hits(text), None) is not None
