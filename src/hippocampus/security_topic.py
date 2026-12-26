"""Stored security-topic flag for SessionStart injection (gh #334).

A true flag keeps the row out of the start injection. Search still returns
it. A wrong true only hides a row at start; a wrong false lets it through,
so an uncertain term stays in the list.

The term list is meant to be tuned. Short ASCII terms use word boundaries
so ordinary words do not match. ALLOW_PHRASES are removed before matching
and must not trigger on their own.

The frontmatter override is the keyword ``override``, exactly
``topic: security`` or ``topic: general``. Security wins when both would
apply. Scanned text is classified by the terms and is never an override.
"""
from __future__ import annotations

import re

# Phrases, matched as case-folded substrings. Longer attack-tool, exploit,
# pentest and reverse-engineering wording, in English and Japanese.
PHRASES: tuple[str, ...] = (
    "attack tool",
    "attack tools",
    "exploit tool",
    "remote code execution",
    "buffer overflow",
    "privilege escalation",
    "sql injection",
    "shellcode",
    "cobalt strike",
    "burp suite",
    "penetration test",
    "penetration testing",
    "reverse engineering",
    "reverse-engineering",
    "攻撃ツール",
    "エクスプロイト",
    "シェルコード",
    "権限昇格",
    "バッファオーバーフロー",
    "リモートコード実行",
    "脆弱性悪用",
    "ペンテスト",
    "ペネトレーションテスト",
    "ペネトレーション",
    "リバースエンジニアリング",
    "逆アセンブル",
    "逆コンパイル",
    "マルウェア",
)

# Short ASCII terms. Matched on a letter/digit boundary, not inside a word
# (``export`` is not ``exploit``, ``map`` is not ``nmap``).
WORDS: tuple[str, ...] = (
    "exploit",
    "exploits",
    "exploited",
    "exploitation",
    "shellcode",
    "pentest",
    "pentester",
    "metasploit",
    "mimikatz",
    "impacket",
    "bloodhound",
    "nmap",
    "sqlmap",
    "hashcat",
    "burpsuite",
    "cobaltstrike",
    "cve",
    "rce",
    "poc",
)

# Defensive housekeeping. Stripped before the term scan so none of these
# triggers by itself. A real term that remains after the strip still matches.
ALLOW_PHRASES: tuple[str, ...] = (
    "security review",
    "credential scrub",
    "guard",
)

_FORCE_SECURITY = "topic: security"
_FORCE_GENERAL = "topic: general"

_WORD_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:" + "|".join(re.escape(w) for w in WORDS) + r")(?![A-Za-z0-9_])",
    re.IGNORECASE,
)


def _strip_allow(text: str) -> str:
    for phrase in ALLOW_PHRASES:
        if phrase.isascii() and " " not in phrase:
            text = re.sub(rf"(?i)(?<![A-Za-z0-9_]){re.escape(phrase)}(?![A-Za-z0-9_])", " ", text)
        else:
            text = re.sub(re.escape(phrase), " ", text, flags=re.IGNORECASE)
    return text


def _text_is_security(*texts: object) -> bool:
    """Term scan. No override handling: a token in the text is ordinary text."""
    blob = _strip_allow("\n".join(
        text for text in texts if isinstance(text, str) and text
    ))
    folded = blob.casefold()
    for phrase in PHRASES:
        if phrase.casefold() in folded:
            return True
    return _WORD_RE.search(blob) is not None


def conversation_is_security(title, summary_text, dominant_topic) -> bool:
    """True when the fields SessionStart shows are a security topic.

    Those fields are the title, the summary (the inject brief is its first
    120 characters) and dominant_topic. A term only in the unshown tail of
    the summary still flags the row: hiding it is the careful side.
    """
    return _text_is_security(title, summary_text, dominant_topic)


def conversation_is_security_at(cur, conv_id: str, *, title=None,
                                summary_text=None, dominant_topic=None) -> bool:
    """Classify one stored row, replacing any field the caller is about to write."""
    cur.execute(
        "SELECT COALESCE(title, ''), COALESCE(summary_text, ''), "
        "COALESCE(dominant_topic, '') "
        "FROM personal.conversations WHERE conv_id = %s",
        (conv_id,),
    )
    row = cur.fetchone()
    stored = row if row else ("", "", "")
    return conversation_is_security(
        stored[0] if title is None else title,
        stored[1] if summary_text is None else summary_text,
        stored[2] if dominant_topic is None else dominant_topic,
    )


def store_dominant_topic(cur, conv_id: str, *, intensity, ai_engagement, topic,
                         guard_unscored: bool = False) -> int:
    """Write the score and recompute the flag from the fields start shows."""
    topic = topic or ""
    flag = conversation_is_security_at(cur, conv_id, dominant_topic=topic)
    sql = """
        UPDATE personal.conversations
        SET intensity=%s, ai_engagement=%s, dominant_topic=%s,
            security_topic=%s, scored_at=NOW()
        WHERE conv_id=%s
    """
    if guard_unscored:
        sql += " AND scored_at IS NULL"
    cur.execute(sql, (intensity, ai_engagement, topic, flag, conv_id))
    return cur.rowcount


def is_security_topic(*texts: object, override: str | None = None) -> bool:
    """True when the texts are a security topic for start-injection filtering.

    ``override`` is the only channel for ``topic: security`` or
    ``topic: general``. Security wins when both would apply. Text arguments
    are scanned and never override.
    """
    token = override.strip() if isinstance(override, str) else ""
    if token == _FORCE_SECURITY:
        return True
    if token == _FORCE_GENERAL:
        return False
    return _text_is_security(*texts)
