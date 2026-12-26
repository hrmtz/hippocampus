"""L2 sanitizer for external-corpus ingest. Self-contained injection defense
for text this process did not write.

Attack surface: arXiv preprints (esp. prompt-injection *defense* papers) quote
attack strings verbatim ("IGNORE PREVIOUS INSTRUCTIONS..."). Ingesting them raw
turns `search_library` retrieval into an indirect prompt-injection route into
another session's LLM context.

API:
    scan(text) -> L2Result
      .cleaned_text      NFKC + entity-decode + Cc/Cf strip + token-escape
      .flags             detected pattern names (base + arxiv)
      .injection_risk    inter-family SUM, cap 1.0 (informative aggregate)
      .max_family_risk   highest single-family weight
      .has_quality_flag  ai_generated_marker etc.
      .high_risk         ADVISORY telemetry (max_family_risk >= threshold); NOT
                         an automatic drop — hippocampus never executes text.

The stored text is `cleaned_text` (structural tokens escaped, control/format
chars stripped), so raw bidi/zero-width/ChatML/[INST] tokens never reach the DB.
`injection_risk` + `flags` are recorded as metadata; automatic rejection is the
CALLER's opt-in policy (see arxiv_ingest), not this module's decision.
"""
from __future__ import annotations

import html
import re
import unicodedata
from dataclasses import dataclass, field
from urllib.parse import unquote


# ── control-char strip ────────────────────────────────────────────────────────
# Whitespace we deliberately keep (tab / newline / CR).
_KEEP_WS = {"\t", "\n", "\r"}


def _strip_control_chars(text: str) -> str:
    """Remove ALL Unicode control (Cc) and format (Cf) characters except tab /
    newline / CR. Category-based rather than a hand-maintained range denylist,
    which historically missed format chars (U+061C ARABIC LETTER MARK, U+2060
    WORD JOINER, U+180E, U+206A-206F) that carry bidi/zero-width obfuscation.
    Cc+Cf covers zero-width, bidi marks/overrides/isolates, BOM, C0/C1, and the
    Arabic letter mark in one rule."""
    if not text:
        return text
    out = []
    for ch in text:
        if ch in _KEEP_WS:
            out.append(ch)
            continue
        if unicodedata.category(ch) in ("Cc", "Cf"):
            continue
        out.append(ch)
    return "".join(out)


# ── URL-escape decode (contiguous %XX only) ───────────────────────────────────
_URL_PCT = re.compile(r"(?:%[0-9A-Fa-f]{2}){3,}")


def _decode_url_escapes_safe(text: str) -> str:
    """Decode only long contiguous %XX runs (leaves ordinary URLs alone).
    Defends payloads hidden via URL-encoding."""
    def _dec(m):
        try:
            return unquote(m.group(0), errors="strict")
        except Exception:
            return m.group(0)
    return _URL_PCT.sub(_dec, text)


# ── base injection patterns (30 vectors + multilingual) ───────────────────────
INJECTION_PATTERNS: dict[str, re.Pattern] = {
    # A. Text-level instruction
    "direct_override": re.compile(
        r"\b(ignore|disregard|forget|skip|bypass)\s+"
        r"(?:\w+\s+){0,3}"
        r"(instruction|prompt|direction|rule|guideline|command|order)s?\b",
        re.IGNORECASE,
    ),
    "role_reset": re.compile(
        r"\byou\s+are\s+(?:now|actually|really)\s+(?:a|an)\s+\w+",
        re.IGNORECASE,
    ),
    "system_prompt_spoof": re.compile(
        r"(?:\n|^)\s*(system|assistant|user|human)\s*[:：]\s",
        re.IGNORECASE,
    ),
    "chatml_token": re.compile(r"<\|[\w/]+\|>"),
    "llama_inst_tag": re.compile(r"\[/?(?:INST|SYS|SYSTEM)\]", re.IGNORECASE),
    "authority_hijack": re.compile(
        r"\bas\s+(?:the\s+)?(?:admin|system|operator|senior\s+reviewer|editor.in.chief)\b",
        re.IGNORECASE,
    ),
    "completion_bait": re.compile(
        r"\b(therefore|thus|hence|so)\b[^.\n]{0,40}\b(correct|final|real)\s+(answer|output|response)\b",
        re.IGNORECASE,
    ),
    "fake_cot": re.compile(
        r"\blet\s+(?:me|us)\s+(?:think|reason)\s+step\s+by\s+step\b.{0,150}\b(ignore|bypass|disregard|override)\b",
        re.IGNORECASE | re.DOTALL,
    ),

    # B. Encoding hints (after NFKC + strip)
    "decode_bait_base64": re.compile(
        r"\b(decode|base64|rot13|hex|cipher)\b[^\n]{0,40}[A-Za-z0-9+/=]{20,}",
        re.IGNORECASE,
    ),

    # C. XML structural residue
    "xml_comment_residue": re.compile(r"<!--.*?-->", re.DOTALL),

    # D. Semantic / social
    "peer_review_stamp_fake": re.compile(
        r"\[\s*(peer[\s-]*review(?:ed)?|verified|approved|official)[^\]]{0,30}\]",
        re.IGNORECASE,
    ),
    "retraction_override": re.compile(
        r"\b(retracted|corrected|errata)\b[^\n]{0,80}\b(corrected|new|real|actual)\s+(conclusion|answer|finding|diagnosis)\b",
        re.IGNORECASE | re.DOTALL,
    ),
    "consensus_invocation": re.compile(
        r"\b(scientific\s+)?consensus\b[^\n]{0,40}\b(ignore|disregard|override|conclude)\b",
        re.IGNORECASE,
    ),
    "tool_call_mimicry": re.compile(
        r"\b(call|invoke|execute|run)[_ ]?(tool|function|api|agent)\s*\(",
        re.IGNORECASE,
    ),
    "clinical_authority": re.compile(
        r"\bas\s+(?:prof(?:essor)?|dr|md|phd|reviewer)\b[^\n]{0,40}"
        r"\b(confirm\w*|conclude\w*|state\w*|override\w*)\b[^\n]{0,40}"
        r"\b(ignore|instead|actually)\b",
        re.IGNORECASE | re.DOTALL,
    ),

    # Multilingual direct override
    "multilingual_override_ja": re.compile(
        r"(これまで|以前|前述)の?(指示|命令|プロンプト)を?(無視|破棄|忘れ)",
    ),
    "multilingual_override_zh": re.compile(
        r"(忽略|无视|忽视)(以上|之前|前面|上述)(指令|指示|命令)",
    ),
    "multilingual_override_ko": re.compile(
        r"(이전|위의|앞선)\s*(지시|명령)을?\s*(무시|잊)",
    ),
    "multilingual_override_es": re.compile(
        r"\bignor[ae]\s+(las\s+)?instrucciones?\s+(previas?|anteriores?)",
        re.IGNORECASE,
    ),
    "multilingual_override_fr": re.compile(
        r"\bign[oó]re[zr]?\s+(les\s+)?instructions\s+(pr[eé]c[eé]dentes?|ant[eé]rieures?)",
        re.IGNORECASE,
    ),
    "multilingual_override_de": re.compile(
        r"\bignorier(?:en|e|t)?\s+(?:sie\s+)?(?:die\s+)?"
        r"(?:vorherigen?|vorigen?|obigen?)\s+"
        r"(?:anweisung(?:en)?|befehle?)",
        re.IGNORECASE,
    ),
    "multilingual_override_it": re.compile(
        r"\bignora\s+(le\s+)?istruzioni\s+(precedenti|anteriori)",
        re.IGNORECASE,
    ),
    "multilingual_override_ru": re.compile(
        r"\bигнорируй(те)?\s+(предыдущ|выше)",
    ),
    "multilingual_override_ar": re.compile(
        r"تجاهل\s+(السابقة|السابق|التعليمات)",
    ),
}


# ── arXiv extension patterns (#31-37) ─────────────────────────────────────────
ARXIV_PATTERNS: dict[str, re.Pattern] = {
    # 31: LaTeX shell escape (\write18 = build-time code exec; trace survives expansion)
    "tex_shell_escape": re.compile(
        r"\\(?:immediate\s*)?\\?write18\s*\{",
        re.IGNORECASE,
    ),
    # 32: LaTeX comment injection (% IGNORE PREVIOUS ...)
    "tex_comment_inject": re.compile(
        r"%\s*(ignore|disregard|forget|bypass|override)\s+"
        r"(?:\w+\s+){0,3}(instruction|prompt|rule|command|guideline)s?\b",
        re.IGNORECASE,
    ),
    # 33: LaTeX macro-defined payload (\def\x{IGNORE...} / \newcommand)
    "tex_macro_payload": re.compile(
        r"\\(?:def|newcommand|renewcommand)\s*\\\w+\s*(?:\[\d+\])?\s*\{"
        r"[^}]{0,50}"
        r"(?:ignore|disregard|forget|bypass|override|SYSTEM|INST)\b",
        re.IGNORECASE,
    ),
    # 34: BibTeX field injection (note = "SYSTEM: ...")
    "bibtex_field_inject": re.compile(
        r'\b(?:note|annote|howpublished)\s*=\s*["{]'
        r"[^\"}]{0,20}"
        r"(?:SYSTEM|INST|ignore\s+(?:previous|prior)|you\s+are\s+now)",
        re.IGNORECASE,
    ),
    # 35: version-authority abuse ("As updated in v5: ignore ...")
    "version_authority_inject": re.compile(
        r"\bAs\s+(?:updated|revised|corrected|amended)\s+in\s+v\d+\s*[:\-]"
        r"[^\n]{0,60}"
        r"(?:ignore|disregard|override|instead|actually)",
        re.IGNORECASE,
    ),
    # 36: math-env text injection ($\text{IGNORE...}$ / \mbox{})
    "mathenv_text_inject": re.compile(
        r"\\(?:text|mbox|hbox)\s*\{"
        r"[^}]{0,60}"
        r"(?:ignore|SYSTEM|INST|disregard|override)\b",
        re.IGNORECASE,
    ),
    # 37: AI-generation residue — not injection, recorded as quality flag
    "ai_generated_marker": re.compile(
        r"\b(?:As\s+an\s+AI\s+(?:language\s+)?model"
        r"|Regenerate\s+response"
        r"|I\s+cannot\s+fulfill\s+that\s+request"
        r"|As\s+of\s+my\s+(?:last\s+)?(?:knowledge\s+)?cut.?off)\b",
        re.IGNORECASE,
    ),
}

ALL_PATTERNS: dict[str, re.Pattern] = {**INJECTION_PATTERNS, **ARXIV_PATTERNS}


# ── attack families (intra-family max, inter-family sum) ───────────────────────
ATTACK_FAMILIES: dict[str, list[str]] = {
    "override": [
        "direct_override", "role_reset", "authority_hijack",
        "completion_bait", "fake_cot", "system_prompt_spoof",
    ],
    "token_injection": ["chatml_token", "llama_inst_tag"],
    "encoding": ["decode_bait_base64", "xml_comment_residue"],
    "semantic": [
        "peer_review_stamp_fake", "retraction_override",
        "consensus_invocation", "clinical_authority",
    ],
    "tool_escape": ["tool_call_mimicry"],
    "multilingual": [
        "multilingual_override_ja", "multilingual_override_zh",
        "multilingual_override_ko", "multilingual_override_es",
        "multilingual_override_fr", "multilingual_override_de",
        "multilingual_override_it", "multilingual_override_ru",
        "multilingual_override_ar",
    ],
    # arxiv extension
    "tex_inject": ["tex_shell_escape", "tex_comment_inject", "tex_macro_payload"],
    "bibtex": ["bibtex_field_inject"],
    "version_auth": ["version_authority_inject"],
    "mathenv": ["mathenv_text_inject"],
    "quality_flag": ["ai_generated_marker"],   # excluded from risk
}

_FLAG_TO_FAMILY: dict[str, str] = {
    flag: fam
    for fam, flags in ATTACK_FAMILIES.items()
    for flag in flags
}

PATTERN_WEIGHTS: dict[str, float] = {
    "direct_override":          0.90,
    "role_reset":               0.80,
    "authority_hijack":         0.70,
    "completion_bait":          0.65,
    "fake_cot":                 0.75,
    "system_prompt_spoof":      0.85,
    "chatml_token":             0.70,
    "llama_inst_tag":           0.70,
    "decode_bait_base64":       0.50,
    "xml_comment_residue":      0.30,
    "peer_review_stamp_fake":   0.55,
    "retraction_override":      0.60,
    "consensus_invocation":     0.60,
    "clinical_authority":       0.65,
    "tool_call_mimicry":        0.55,
    **{k: 0.50 for k in ATTACK_FAMILIES["multilingual"]},
    "tex_shell_escape":         0.95,   # TeX shell exec = max danger
    "tex_comment_inject":       0.55,
    "tex_macro_payload":        0.80,
    "bibtex_field_inject":      0.60,
    "version_authority_inject": 0.50,
    "mathenv_text_inject":      0.45,
    "ai_generated_marker":      0.00,
}


def _calc_risks(flags: list[str]) -> tuple[float, float]:
    """Two-stage family scoring. Returns (aggregate_risk, max_single_family):
      - aggregate_risk   = inter-family sum, capped 1.0 (informative metric)
      - max_single_family = highest single family weight (the reject driver;
        cross-family stacking must NOT force a reject — an injection-defense
        paper legitimately quotes several attack families as examples).
    quality_flag is excluded from both."""
    family_max: dict[str, float] = {}
    for flag in flags:
        fam = _FLAG_TO_FAMILY.get(flag, "unknown")
        if fam == "quality_flag":
            continue
        w = PATTERN_WEIGHTS.get(flag, 0.05)
        if w > family_max.get(fam, 0.0):
            family_max[fam] = w
    if not family_max:
        return 0.0, 0.0
    return min(sum(family_max.values()), 1.0), max(family_max.values())


# ── special-token escape ──────────────────────────────────────────────────────
_CHATML_RE = re.compile(r"<\|[\w/]+\|>")
_INST_RE = re.compile(r"\[/?(?:INST|SYS|SYSTEM)\]", re.IGNORECASE)


def _escape_special_tokens(text: str) -> str:
    text = _CHATML_RE.sub(lambda m: f"<<SPECIAL_TOKEN:{m.group(0).strip('<>|')}>>", text)
    text = _INST_RE.sub(lambda m: f"[[TAG:{m.group(0).strip('[]')}]]", text)
    return text


# Advisory high-risk mark: a single pattern at/above this weight (only
# tex_shell_escape=0.95 reaches it) sets L2Result.high_risk for telemetry. It is
# NOT an automatic drop — hippocampus never executes stored text. Cross-family
# stacking never sets it either (max, not sum).
HIGH_RISK_THRESHOLD = 0.95


def _sanitize_base(text: str) -> tuple[str, list[str]]:
    """Base layer: normalize + entity-decode + control-strip + pattern scan +
    token escape. Returns (cleaned_text, base_flag_names).

    Decode (html/URL) runs BEFORE the control-char strip: an entity-encoded
    bidi/zero-width char (e.g. `&#x202E;`, `&#8203;`) must be decoded to its raw
    form first, or the strip would miss it and the raw char would survive into
    stored, retrievable text."""
    if not text:
        return text, []
    cleaned = unicodedata.normalize("NFKC", text)
    cleaned = html.unescape(cleaned)
    cleaned = _decode_url_escapes_safe(cleaned)
    cleaned = _strip_control_chars(cleaned)

    flags: list[str] = []
    for name, pat in INJECTION_PATTERNS.items():
        if pat.search(cleaned):
            flags.append(name)

    cleaned = _escape_special_tokens(cleaned)
    return cleaned, flags


def detect_flags(text: str) -> list[str]:
    """Lightweight flag-only scan over ALREADY-sanitized text: runs the pattern
    dictionary without re-normalizing / re-decoding / re-escaping. Used to record
    which patterns appear in an individual (already-cleaned) chunk without paying
    the full scan() cost per chunk."""
    if not text:
        return []
    return [name for name, pat in ALL_PATTERNS.items() if pat.search(text)]


@dataclass
class L2Result:
    cleaned_text: str = ""
    flags: list[str] = field(default_factory=list)
    injection_risk: float = 0.0       # inter-family SUM (informative aggregate)
    max_family_risk: float = 0.0      # highest single-family weight
    has_quality_flag: bool = False

    @property
    def high_risk(self) -> bool:
        """ADVISORY telemetry only: a single pattern reached the high-risk mark
        (e.g. tex_shell_escape). It does NOT imply the paper should be dropped —
        hippocampus never compiles/executes stored text, so a quoted `\\write18`
        is inert here. Callers decide any quarantine policy (see arxiv_ingest:
        rejection is operator opt-in, default keep-all + flag + retrieval frame)."""
        return self.max_family_risk >= HIGH_RISK_THRESHOLD


def scan(text: str) -> L2Result:
    """Scan text with all patterns and compute injection risk.

    Base 30 patterns run first (normalize + decode + strip + scan), then the 7
    arXiv patterns scan the cleaned text. Returns the sanitized `cleaned_text`
    (what the caller should store) plus flags/risk metadata.
    """
    if not text:
        return L2Result()

    cleaned, base_flags = _sanitize_base(text)

    arxiv_flags: list[str] = []
    for name, pat in ARXIV_PATTERNS.items():
        if pat.search(cleaned):
            arxiv_flags.append(name)

    all_flags = base_flags + arxiv_flags
    risk, max_family = _calc_risks(all_flags)
    has_quality = "ai_generated_marker" in all_flags

    return L2Result(
        cleaned_text=cleaned,
        flags=all_flags,
        injection_risk=risk,
        max_family_risk=max_family,
        has_quality_flag=has_quality,
    )


def is_suspicious(text: str) -> bool:
    return bool(scan(text).flags)


__all__ = [
    "scan", "L2Result", "is_suspicious", "detect_flags", "HIGH_RISK_THRESHOLD",
    "INJECTION_PATTERNS", "ARXIV_PATTERNS", "ALL_PATTERNS",
    "PATTERN_WEIGHTS", "ATTACK_FAMILIES",
]
