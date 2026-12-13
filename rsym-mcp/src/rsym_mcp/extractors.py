"""Write-time extractors: deterministic zero-LLM default + optional local Ollama adapter."""

from __future__ import annotations

import json
import os
import re
import urllib.request

from .hashing import scrub_pii
from .prose import MAX_CANDIDATE_CHARS, observation_score, shorten, statements
from .types import ExtractedSummary, RsymStoreInput

# Store inputs with this domain are treated as source code: line-based extraction, no rejoining.
CODE_DOMAIN = "code"

# Bump when card content changes: rsym_ingest rewrites cards whose derived_by differs.
EXTRACTOR_VERSION = "deterministic-v4"
# Inferred constraints fill a card up to these totals. Labelled (`CONSTRAINT:`) and caller-supplied
# ones are never dropped, and whatever is left out is counted on the card (CONSTRAINTS_OMITTED).
MAX_DERIVED_CONSTRAINTS = 6
MAX_CARD_CONSTRAINTS = 8
MAX_CODE_CONSTRAINT_CHARS = 280
# Longer code lines are data (minified files, one-line JSON), not rules, so they are not counted.
MAX_COUNTED_CODE_LINE_CHARS = 1000

_EXPLICIT_CONSTRAINT_PREFIX = re.compile(
    r"^(?:[A-Z][A-Z0-9_-]*\s+){0,2}(?:CONSTRAINT|INVARIANT|EPISTEMIC BOUNDARY|BOUNDARY|WARNING|CAVEAT|SAFETY RULE|POLICY)\s*:\s*(.+)$",
    re.IGNORECASE,
)
_STRONG_CONSTRAINT_REGEX = re.compile(
    r"\b(?:never|must not|do not|cannot|forbid|prohibit|strictly|zero persistence)\b|(?:!=|<=|>=|\b(?:MUST|DO|SHALL|CAN)\s+NOT\b)",
    re.IGNORECASE,
)
_QUANTUM_NOT_GATE_REGEX = re.compile(r"(?:controlled[-\s]*|\b)NOT\s*(?:gates?|,?\s*Hadamard)", re.IGNORECASE)
_EXPLICIT_TASK_PREFIX = re.compile(
    r"^(?:OPEN[_\s-]?TASK|TODO|FIXME|NEXT[_\s-]?STEP|ACTION[_\s-]?ITEM)\s*:\s*(.+)$",
    re.IGNORECASE,
)
_COMMENT_OR_BULLET_PREFIX = re.compile(r"^(?://+|/\*+|\*+|#+|[-*•])\s*")
_SIGNAL_LINE_REGEX = re.compile(
    r"(<->|->|correlat|lemma|theorem|shell\s*\d|drift|spike|variance|latency|channel|ch\d|null control|mtu|sla|sha-?256|root cause|decision|p95|throughput|timeout|incident|rollback|invariant)",
    re.IGNORECASE,
)


def _dedupe_verbatim(items: list[str], max_items: int | None = None) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for raw in items:
        if max_items is not None and len(out) >= max_items:
            break
        clean = re.sub(r"\s+", " ", raw).strip()
        if len(clean) < 8:
            continue
        key = clean.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(clean)
    return out


def _is_constraint(text: str) -> bool:
    return bool(_STRONG_CONSTRAINT_REGEX.search(text)) and not _QUANTUM_NOT_GATE_REGEX.search(text)


def _constraint_candidates(cleaned_canonical_text: str, prose: bool) -> tuple[list[str], list[str], list[str]]:
    """Return every (labelled, inferred, too-long inferred) constraint in the text, uncapped."""
    explicit: list[str] = []
    inferred: list[str] = []
    too_long: list[str] = []

    for raw_line in cleaned_canonical_text.splitlines():
        stripped = raw_line.strip()
        if len(stripped) < 12:
            continue
        clean_bullet = _COMMENT_OR_BULLET_PREFIX.sub("", stripped).strip()
        m = _EXPLICIT_CONSTRAINT_PREFIX.match(clean_bullet)
        if m and len(m.group(1).strip()) >= 8:
            explicit.append(m.group(1).strip())
            continue
        if not prose and _is_constraint(clean_bullet):
            if len(clean_bullet) <= MAX_CODE_CONSTRAINT_CHARS:
                inferred.append(clean_bullet)
            elif len(clean_bullet) <= MAX_COUNTED_CODE_LINE_CHARS:
                too_long.append(clean_bullet)

    if prose:
        for st in statements(cleaned_canonical_text):
            if _EXPLICIT_CONSTRAINT_PREFIX.match(st.text):
                continue
            if _is_constraint(st.text):
                (inferred if len(st.text) <= MAX_CANDIDATE_CHARS else too_long).append(st.text)

    return explicit, inferred, too_long


def extract_constraints_from_canonical(
    cleaned_canonical_text: str, max_items: int = MAX_DERIVED_CONSTRAINTS, *, prose: bool = True
) -> list[str]:
    """Deterministically extract constraints from PII-scrubbed canonical text.

    Explicit `CONSTRAINT:` / `INVARIANT:` lines are taken line by line and always kept, however
    many there are. Inferred constraints ("never", "must not", ...) come from whole statements in
    prose (wrapped lines rejoined, lead-ins carrying their list), or from single lines in code, and
    only fill the list up to `max_items`. `count_omitted_constraints` reports what was left out.
    """
    explicit, inferred, _too_long = _constraint_candidates(cleaned_canonical_text, prose)
    labelled = _dedupe_verbatim(explicit)
    return _dedupe_verbatim(labelled + inferred, max(max_items, len(labelled)))


def count_omitted_constraints(cleaned_canonical_text: str, kept: list[str], *, prose: bool = True) -> int:
    """Count the constraints found in the source text that are not in `kept`."""
    explicit, inferred, too_long = _constraint_candidates(cleaned_canonical_text, prose)
    kept_keys = [re.sub(r"\s+", " ", k).strip().lower() for k in kept]
    return sum(
        1
        for found in _dedupe_verbatim(explicit + inferred + too_long)
        if not any(found.lower() in k for k in kept_keys)
    )


def extract_observations(text: str, exclude: list[str], max_items: int = 3) -> list[str]:
    """Pick the best-scoring whole statements (kept in document order) that are not constraints."""
    taken = {e.lower() for e in exclude}
    scored: list[tuple[int, int, str]] = []
    seen: set[str] = set()
    for idx, st in enumerate(statements(text)):
        line = shorten(st.text, 200)
        key = re.sub(r"[^a-z0-9 ]", "", line.lower())[:64]
        # Constraint-like statements live only under CONSTRAINT, never as observations.
        if len(line) < 18 or key in seen or st.text.lower() in taken or _is_constraint(st.text):
            continue
        seen.add(key)
        scored.append((observation_score(st.text), idx, line))
    best: list[tuple[int, int, str]] = []
    for cand in sorted(scored, key=lambda t: (-t[0], t[1])):
        low = cand[2].lower().rstrip(".")
        if any(low in b[2].lower() or b[2].lower().rstrip(".") in low for b in best):
            continue  # same statement already taken (e.g. inside a lead-in)
        best.append(cand)
        if len(best) >= max_items:
            break
    return [line for _score, _idx, line in sorted(best, key=lambda t: t[1])]


def extract_open_tasks_from_canonical(cleaned_canonical_text: str, max_items: int = 4) -> list[str]:
    """Deterministically extract explicit TODO / OPEN_TASK lines while ignoring math prose."""
    tasks: list[str] = []
    for raw_line in cleaned_canonical_text.splitlines():
        clean_bullet = _COMMENT_OR_BULLET_PREFIX.sub("", raw_line.strip()).strip()
        if len(clean_bullet) < 10:
            continue
        m = _EXPLICIT_TASK_PREFIX.match(clean_bullet)
        if m and len(m.group(1).strip()) >= 8:
            tasks.append(m.group(1).strip())
    return _dedupe_verbatim(tasks, max_items)


class DeterministicExtractor:
    """Default zero-LLM extractor. Never trusts callers blindly; extracts and merges verbatim constraints."""

    @property
    def name(self) -> str:
        return EXTRACTOR_VERSION

    def extract(self, inp: RsymStoreInput, cleaned_canonical_text: str) -> ExtractedSummary:
        prose = (inp.domain or "").lower() != CODE_DOMAIN
        caller_constraints = [scrub_pii(c.strip())[0] for c in (inp.constraints or []) if c.strip()]
        labelled = extract_constraints_from_canonical(cleaned_canonical_text, max_items=0, prose=prose)
        derived_constraints = extract_constraints_from_canonical(cleaned_canonical_text, prose=prose)
        required = _dedupe_verbatim(caller_constraints + labelled)
        constraints = _dedupe_verbatim(required + derived_constraints, max(MAX_CARD_CONSTRAINTS, len(required)))

        if inp.observations:
            observations = [scrub_pii(o.strip())[0] for o in inp.observations if o.strip()]
        elif prose:
            observations = extract_observations(cleaned_canonical_text, exclude=constraints)
        else:
            observations = self._extract_signal_lines(cleaned_canonical_text)

        caller_tasks = [scrub_pii(t.strip())[0] for t in (inp.open_tasks or []) if t.strip()]
        derived_tasks = extract_open_tasks_from_canonical(cleaned_canonical_text)
        open_tasks = _dedupe_verbatim(caller_tasks + derived_tasks, 5)

        return ExtractedSummary(
            observations=observations,
            constraints=constraints,
            open_tasks=open_tasks,
            derived_by=self.name,
        )

    def _extract_signal_lines(self, text: str) -> list[str]:
        candidates: list[str] = []
        for raw in text.splitlines():
            clean = _COMMENT_OR_BULLET_PREFIX.sub("", raw.strip()).strip()
            if len(clean) < 16 or _EXPLICIT_CONSTRAINT_PREFIX.match(clean) or clean.startswith("=== FILE:"):
                continue
            candidates.append(clean)

        signal = [l for l in candidates if _SIGNAL_LINE_REGEX.search(l)]
        chosen = (signal or candidates)[:4]
        return [l if len(l) <= 160 else l[:157].rstrip() + "..." for l in chosen]


class OllamaExtractor:
    """Optional local-Ollama extractor that always preserves deterministic verbatim constraints."""

    def __init__(self, base_url: str | None = None, model: str | None = None) -> None:
        self._base_url = (base_url or os.environ.get("OLLAMA_HOST") or "http://127.0.0.1:11434").rstrip("/")
        self._model = model or os.environ.get("RSYM_EXTRACTOR_MODEL") or "qwen2.5:7b"
        self._fallback = DeterministicExtractor()

    @property
    def name(self) -> str:
        return f"ollama:{self._model}+{EXTRACTOR_VERSION}"

    def extract(self, inp: RsymStoreInput, cleaned_canonical_text: str) -> ExtractedSummary:
        if inp.observations:
            return self._fallback.extract(inp, cleaned_canonical_text)

        baseline = self._fallback.extract(inp, cleaned_canonical_text)
        prompt = "\n".join(
            [
                "Extract compact structured memory JSON from the canonical record below.",
                'Return ONLY valid JSON with keys: "observations" (max 4 short factual strings), "constraints", "openTasks".',
                "Never invent facts not present in the canonical text.",
                "",
                cleaned_canonical_text[:12000],
            ]
        )
        payload = json.dumps(
            {
                "model": self._model,
                "prompt": prompt,
                "format": "json",
                "stream": False,
                "options": {"temperature": 0},
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            f"{self._base_url}/api/generate",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            parsed = json.loads(data.get("response", "{}"))
            obs = [
                scrub_pii(s.strip())[0]
                for s in parsed.get("observations", [])
                if isinstance(s, str) and s.strip()
            ][:5]
            if not obs:
                return baseline
            extra_c = [
                scrub_pii(s.strip())[0]
                for s in parsed.get("constraints", [])
                if isinstance(s, str) and s.strip()
            ][:5]
            extra_t = [
                scrub_pii(s.strip())[0]
                for s in parsed.get("openTasks", [])
                if isinstance(s, str) and s.strip()
            ][:5]
            return ExtractedSummary(
                observations=obs,
                constraints=_dedupe_verbatim(
                    baseline.constraints + extra_c, max(MAX_CARD_CONSTRAINTS, len(baseline.constraints))
                ),
                open_tasks=_dedupe_verbatim(baseline.open_tasks + extra_t, 5),
                derived_by=self.name,
            )
        except Exception:
            return baseline
