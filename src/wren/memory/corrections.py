"""Owner speech-correction memory loop (VAAC Hermes learning-loop pattern).

Structured, inspectable corrections — never opaque weights. Each correction
carries a cause class from a fixed taxonomy, applies at transcription-parse
time, can re-enter interpretation after a correction, and feeds a weekly
correction-recall metric. Credential material is rejected by the shared
redactor before persistence (MemoryStore.add_correction fails closed).
"""
from __future__ import annotations

import difflib
import re
import time
from collections.abc import Callable
from typing import Any

from wren.core.audit_md import redact_text
from wren.stt.correct import load_corrections

CAUSE_CLASSES = ("homophone", "name", "number", "domain-term", "cadence")

_NUMBER_WORDS = {
    "zero", "one", "two", "three", "four", "five", "six", "seven", "eight",
    "nine", "ten", "eleven", "twelve", "thirteen", "fourteen", "fifteen",
    "sixteen", "seventeen", "eighteen", "nineteen", "twenty", "thirty",
    "forty", "fifty", "sixty", "seventy", "eighty", "ninety", "hundred",
    "thousand", "million", "billion",
}
_PATH_RE = re.compile(
    r"(?:~|\.{1,2})?/[\w.\-/]+|\b[\w\-]+\.(?:py|md|json|kt|txt|sh|ya?ml|toml)\b"
)
_NUMBER_RE = re.compile(r"\b\d+(?:[.,:/\-]\d+)*\b")
_QUOTED_RE = re.compile(r"[\"']([^\"']{2,})[\"']")
_PROPER_NOUN_RE = re.compile(r"(?<![.!?]\s)(?<!^)\b[A-Z][a-z]{2,}\b")


def normalize_cause(cause: str) -> str:
    value = (cause or "").strip().lower().replace("_", "-")
    if value not in CAUSE_CLASSES:
        raise ValueError(f"unknown correction cause: {cause}")
    return value


def classify_correction(heard: str, intended: str, *, context: str = "") -> str:
    """Assign one deterministic cause class from the fixed taxonomy."""
    h = (heard or "").strip().lower()
    i = (intended or "").strip()
    tokens = set(re.split(r"[^a-z0-9]+", h)) | set(re.split(r"[^a-z0-9]+", i.lower()))
    if _NUMBER_RE.search(h) or _NUMBER_RE.search(i) or tokens & _NUMBER_WORDS:
        return "number"
    if _PATH_RE.search(h) or _PATH_RE.search(i) or any(ch in i for ch in "-_./"):
        return "domain-term"
    if any(ch.isupper() for ch in i[1:]) or (i[:1].isupper() and h[:1].islower()):
        return "name"
    if difflib.SequenceMatcher(None, h, i.lower()).ratio() >= 0.5:
        return "homophone"
    return "cadence"


def _scan(value: str, field: str) -> str:
    raw = (value or "").strip()
    if not raw:
        raise ValueError(f"correction requires non-empty {field}")
    redacted = redact_text(raw)
    if "[REDACTED]" in redacted:
        raise ValueError(f"correction {field} contains credential material")
    return redacted


def infer_word_correction(transcript: str, intended: str) -> tuple[str, str]:
    """Find the word span in a transcript that an intended phrase corrects."""
    words = list(re.finditer(r"\S+", (transcript or "").strip()))
    intended_clean = (intended or "").strip()
    if not words or not intended_clean:
        return (transcript or "").strip(), intended_clean
    target = intended_clean.lower()
    target_count = len(target.split())
    best: tuple[float, str] | None = None
    max_size = min(len(words), max(target_count + 1, 2))
    for size in range(1, max_size + 1):
        for start in range(0, len(words) - size + 1):
            span = " ".join(m.group(0) for m in words[start:start + size])
            span_clean = span.strip(".,!?;:\"'")
            ratio = difflib.SequenceMatcher(None, span_clean.lower(), target).ratio()
            ratio -= 0.05 * abs(size - target_count)
            if best is None or ratio > best[0]:
                best = (ratio, span_clean)
    heard = best[1] if best is not None and best[0] > 0.2 else words[-1].group(0)
    return heard.strip(".,!?;:\"'").lower(), intended_clean


def capture_correction(
    memory: Any,
    heard: str,
    intended: str,
    *,
    cause: str | None = None,
    context: str = "",
    owner: str = "local",
) -> dict:
    """Persist one owner correction with a validated cause class."""
    heard_clean = _scan(heard, "heard").lower()
    intended_clean = _scan(intended, "intended")
    cause_clean = (
        normalize_cause(cause)
        if cause is not None
        else classify_correction(heard_clean, intended_clean, context=context)
    )
    return memory.add_correction(
        heard_clean,
        intended_clean,
        cause_clean,
        context=context,
        owner=owner,
    )


def apply_memory_corrections(
    memory: Any,
    text: str,
    *,
    owner: str = "local",
    record: bool = True,
) -> str:
    """Apply built-in + memory corrections at transcription-parse time."""
    if not text:
        return text
    table = load_corrections()
    memory_table = {
        heard.lower(): intended
        for heard, intended in memory.correction_table(owner=owner).items()
    }
    table.update(memory_table)
    if not table:
        return text
    pattern = re.compile(
        r"(?<!\w)(" + "|".join(re.escape(k) for k in sorted(table, key=len, reverse=True)) + r")(?!\w)(?!\.)",
        re.IGNORECASE,
    )

    def _replace(match: re.Match[str]) -> str:
        key = match.group(1).lower()
        if record and key in memory_table:
            row = memory.lookup_correction(key, owner=owner)
            if row is not None:
                memory.record_correction_event(row["id"], "applied", outcome=key, owner=owner)
        return table[key]

    return pattern.sub(_replace, text)


def reparse_with_correction(
    memory: Any,
    raw_text: str,
    parse: Callable[[str], Any],
    *,
    owner: str = "local",
) -> dict:
    """Re-enter a failed/corrected utterance with corrections applied."""
    corrected = apply_memory_corrections(memory, raw_text, owner=owner)
    parsed: Any = None
    try:
        parsed = parse(corrected)
        outcome = "ok"
    except Exception as exc:  # noqa: BLE001 - outcome is recorded, not swallowed
        outcome = f"failed:{type(exc).__name__}"
    if corrected != raw_text:
        memory.record_correction_event(None, "reparse", outcome=outcome, owner=owner)
    return {
        "raw": raw_text,
        "text": corrected,
        "changed": corrected != raw_text,
        "parsed": parsed,
        "outcome": outcome,
    }


def weekly_recall_rate(memory: Any, *, now: float | None = None, owner: str = "local") -> dict:
    """Trailing 7-day correction-recall rate (applied / (applied + captures))."""
    end = time.time() if now is None else float(now)
    return memory.correction_metrics(since=end - 7 * 86400, until=end, owner=owner)


def extract_critical_terms(text: str) -> list[str]:
    """Names, numbers, quoted strings, and file paths that need confirmation."""
    raw = text or ""
    terms: set[str] = set()
    for match in _PATH_RE.finditer(raw):
        terms.add(match.group(0))
    for match in _NUMBER_RE.finditer(raw):
        terms.add(match.group(0))
    for match in _QUOTED_RE.finditer(raw):
        terms.add(match.group(1).strip())
    for match in _PROPER_NOUN_RE.finditer(raw):
        terms.add(match.group(0))
    return sorted(t for t in terms if t)


def pre_action_confidence(
    memory: Any,
    text: str,
    *,
    owner: str = "local",
    threshold: float = 0.8,
) -> dict:
    """Memory-backed confidence gate for irreversible actions (fail closed)."""
    terms = extract_critical_terms(text)
    scores = {term: memory.confidence_for(term, owner=owner) for term in terms}
    unknown = [term for term, score in scores.items() if score < threshold]
    return {
        "terms": scores,
        "unknown": unknown,
        "needs_confirmation": bool(unknown),
        "min_confidence": min(scores.values(), default=1.0),
    }
