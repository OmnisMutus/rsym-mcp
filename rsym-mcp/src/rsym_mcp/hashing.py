"""Deterministic SHA-256 hashing, symmetric PII scrubbing, and search term tokenization."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable

_REDACTED = "[SECRET_REDACTED]"
_KNOWN_KEY_FORMS = ("sk-ant-", "sk-proj-", "sk_live_", "sk_test_", "pk_live_", "pk_test_", "rk_live_")


def _prefixed_key(match: re.Match[str]) -> str:
    """Redact sk-/pk-/rk- keys, but leave snake_case identifiers (skip_unchanged_records) alone."""
    token = match.group(0)
    if token.lower().startswith(_KNOWN_KEY_FORMS):
        return _REDACTED
    tail = token[3:]
    if len(tail) >= 20 and any(ch.isdigit() for ch in tail):
        return _REDACTED
    return token


def _env_line(match: re.Match[str]) -> str:
    value = match.group("val")
    # Leave references, code and paths alone: `${X}`, `"$(cmd)"`, `frozenset(`, `r"C:\..."`.
    bare = value.lstrip("rRbBfF").strip("\"'")
    if (
        bare.startswith(("$", "%", "<", "[", "os.environ"))
        or any(ch in value for ch in "({\\")
        or value[:2].lower() in ('r"', "r'")
    ):
        return match.group(0)
    return f"{match.group('key')}{match.group('sep')}{_REDACTED}"


def _quoted_assignment(match: re.Match[str]) -> str:
    if match.group("val").startswith(("[", "$", "%", "<")):  # placeholder or a reference
        return match.group(0)
    return f"{match.group('key')}{match.group('mid')}{match.group('q')}{_REDACTED}{match.group('q')}"


def _plain_assignment(match: re.Match[str]) -> str:
    """`password: hunter2hunter2` in YAML/INI. Needs a digit, so types, words and calls are left alone."""
    value = match.group("val")
    if (
        not any(ch.isdigit() for ch in value)
        or re.fullmatch(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+", value)  # config.api_key_2
        or match.group("word").lower() in value.lower()  # token = token_12
    ):
        return match.group(0)
    return f"{match.group('key')}{match.group('sep')}{_REDACTED}{match.group('end')}"


# Order matters: multi-line blocks first, then specific token shapes, then generic assignments,
# then PII. Bare hex strings (SHA-256, git SHAs, UUIDs) are deliberately never matched.
_PII_PATTERNS: list[tuple[re.Pattern[str], str | Callable[[re.Match[str]], str]]] = [
    (
        re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.DOTALL),
        "[PRIVATE_KEY_REDACTED]",
    ),
    (re.compile(r"\b(?:sk|pk|rk)[-_][A-Za-z0-9_-]{16,}"), _prefixed_key),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}\b"), _REDACTED),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{22,}\b"), _REDACTED),
    (re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}\b"), _REDACTED),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b"), _REDACTED),
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), _REDACTED),
    (re.compile(r"\bhf_[A-Za-z0-9]{30,}\b"), _REDACTED),
    (re.compile(r"\bnpm_[A-Za-z0-9]{36}\b"), _REDACTED),
    (re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}"), _REDACTED),
    (re.compile(r"\bpypi-[A-Za-z0-9_-]{40,}"), _REDACTED),
    # scheme://user:password@host keeps everything but the password; ${VAR} and <placeholder> stay.
    (
        re.compile(r"(\b[a-z][a-z0-9+.-]{0,20}://[^\s/:@\"'`<>]*:)[^\s/@\"'`<>{}$\[\]]+(?=@)", re.IGNORECASE),
        rf"\g<1>{_REDACTED}",
    ),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"), _REDACTED),
    (re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{20,}", re.IGNORECASE), f"Bearer {_REDACTED}"),
    (
        re.compile(
            r"^(?P<key>[ \t]*(?:export[ \t]+)?(?=[A-Z])[A-Z0-9_]*"
            r"(?:TOKEN|SECRET|PASSWORD|PASSWD|API_KEY|ACCESS_KEY|PRIVATE_KEY)[A-Z0-9_]*)"
            r"(?P<sep>[ \t]*[=:][ \t]*)(?P<val>\S{8,})",
            re.MULTILINE,
        ),
        _env_line,
    ),
    (
        re.compile(
            r"(?P<key>password|passwd|secret|token|api_key|apikey|access_key|client_secret|auth_token)"
            r"(?P<mid>[\"']?\s*[:=]\s*)(?P<q>[\"'])(?P<val>[^\s\"']{8,})(?P=q)",
            re.IGNORECASE,
        ),
        _quoted_assignment,
    ),
    (
        re.compile(
            r"^(?P<key>[ \t]*(?:-[ \t]+)?[\w.-]*?"
            r"(?P<word>password|passwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key))"
            r"(?P<sep>[ \t]*[:=][ \t]*)(?P<val>[A-Za-z0-9!@#%^&*_+][A-Za-z0-9!@#%^&*_+/=.~-]{7,})"
            r"(?P<end>[ \t]*(?:[ \t]#.*)?)$",
            re.IGNORECASE | re.MULTILINE,
        ),
        _plain_assignment,
    ),
    # git@host:path is an SSH address, not a person.
    (re.compile(r"(?!git@)\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"), "[EMAIL_REDACTED]"),
    # A phone number needs a phone's punctuation, a +1, or a word like "phone" before it. Ten bare
    # digits are usually a timestamp or an id, and redacting those corrupts the stored text.
    (
        re.compile(
            r"(?<![\w.-])(?:\+?1[-. ]?)?(?:\(\d{3}\)[-. ]?|\d{3}[-. ])\d{3}[-. ]\d{4}(?![\w-]|\.\d)"
            r"|(?<![\w.])\+1\d{10}\b"
        ),
        "[PHONE_REDACTED]",
    ),
    (
        re.compile(
            r"((?:phone\w*|(?<![A-Za-z])(?:tel|mobile|fax|whatsapp|call))\b[^\w\n]{0,6}"
            r"(?:(?:number|no|us|me|at|is)\b[^\w\n]{0,3}){0,2})1?\d{10}\b",
            re.IGNORECASE,
        ),
        r"\g<1>[PHONE_REDACTED]",
    ),
    (re.compile(r"\b\d{3}-\d{2}-\d{4}\b"), "[SSN_REDACTED]"),
]

_STOP_WORDS = frozenset(
    {
        "the", "and", "for", "with", "that", "this", "from", "into", "what", "when",
        "where", "which", "about", "have", "been", "will", "were", "they", "their",
        "there", "would", "could", "should", "your", "our", "are", "was", "has",
        "had", "not", "but", "can", "how", "why", "who", "all", "any", "more", "need",
    }
)


def sha256_hex(text: str) -> str:
    """Compute a deterministic SHA-256 hex digest over UTF-8 text."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def scrub_pii(raw: str) -> tuple[str, int]:
    """Deterministically scrub secrets (keys, tokens, PEM blocks, credential assignments), emails, phones, SSNs."""
    cleaned = raw
    redactions = 0
    for pattern, replacement in _PII_PATTERNS:
        if callable(replacement):
            hits = 0

            def _sub(m: re.Match[str], _fn=replacement) -> str:
                nonlocal hits
                out = _fn(m)
                if out != m.group(0):
                    hits += 1
                return out

            cleaned = pattern.sub(_sub, cleaned)
            redactions += hits
        else:
            cleaned, count = pattern.subn(replacement, cleaned)
            redactions += count
    return cleaned, redactions


def tokenize_index_terms(text: str) -> list[str]:
    """Extract deduplicated lowercase alphanumeric index terms."""
    seen: set[str] = set()
    terms: list[str] = []
    for tok in re.split(r"[^a-z0-9_]+", text.lower()):
        if len(tok) >= 2 and tok not in _STOP_WORDS and tok not in seen:
            seen.add(tok)
            terms.append(tok)
    return terms


# Grammar words ignored in queries only. Index terms keep them, so stored cards do not change.
_QUERY_FILLER = frozenset(
    (
        "an as at be by did do does he her his if in is it its me my no of on one or own "
        "she so some than them then to up we you"
    ).split()
)


def tokenize_query_terms(text: str) -> list[str]:
    """Search terms of a query, without grammar words unless there is nothing else in it."""
    terms = tokenize_index_terms(text)
    return [t for t in terms if t not in _QUERY_FILLER] or terms


DEFINITION_BOOST = 3.0  # score multiplier for a record that defines an identifier the query names
_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*")


def query_identifiers(query: str) -> list[str]:
    """Code names in a query: snake_case, camelCase/PascalCase, or _private (`a.b.c` gives `c`)."""
    out: list[str] = []
    for tok in _IDENT.findall(query):
        name = tok.split(".")[-1]
        if "_" in name.strip("_") or re.search(r"[a-z][A-Z]", name) or (name.startswith("_") and len(name) > 3):
            if name not in out:
                out.append(name)
    return out


def defines_identifier(text: str, names: list[str]) -> bool:
    """Whether `text` defines one of `names` (def/class/function/const/... NAME, or NAME = ... at line start)."""
    for name in names:
        n = re.escape(name)
        if re.search(
            rf"(?m)^[ \t]*(?:export\s+)?(?:default\s+)?(?:async\s+)?"
            rf"(?:def|class|function|const|let|var|interface|type|enum|struct|fn|func)\s+{n}\b",
            text,
        ):
            return True
        if re.search(rf"(?m)^[ \t]*{n}\s*(?::[^=\n]*)?=(?!=)", text):
            return True
    return False
