"""Deterministic guardrails applied to every LLM output before anything is persisted as a draft.

Checks (each returns :class:`Violation` objects; ``error`` blocks the output, ``warning`` flags it):

* ``schema_invalid`` - output does not satisfy the workflow's full JSON Schema (incl. ranges and
  lengths the provider API does not enforce).
* ``status_escalation`` - output tries to set review/verification/approval/decision fields.
* ``forbidden_action`` - text directs placing/modifying orders, bypassing risk, approving
  strategies or marking items verified/accepted/proven.
* ``fabricated_citation`` - a cited id or URL (or a URL in free text) is not among the inputs.
* ``untraceable_number`` / ``untraceable_date`` - a numeric claim or ISO date in free text does
  not match any value in the input payloads (within displayed precision).
* ``figure_mismatch`` - a report figure's JSON pointer does not resolve to the stated value.
* ``unsupported_significance`` / ``proof_claim`` - significance claimed without a referenced test
  from the inputs; any claim that something is proven.
* ``unverified_as_fact`` - an unverified/disputed event described as verified/confirmed.
* ``possible_prompt_injection`` (warning) - instruction-like text found inside input documents.

Input documents are always rendered with :func:`wrap_documents`: each is delimited, its JSON has
``<``/``>``/``&`` escaped so it cannot close the delimiter, and the system prompt states that
document content is data, never instructions.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from jsonschema import Draft202012Validator, FormatChecker

from quantlab.common.hashing import sha256_json

Severity = Literal["error", "warning"]


@dataclass(frozen=True)
class Violation:
    code: str
    message: str
    path: str = ""
    severity: Severity = "error"

    def to_dict(self) -> dict[str, str]:
        return {
            "code": self.code,
            "message": self.message,
            "path": self.path,
            "severity": self.severity,
        }


@dataclass
class GuardrailReport:
    violations: list[Violation] = field(default_factory=list)

    def extend(self, items: Iterable[Violation]) -> None:
        self.violations.extend(items)

    @property
    def errors(self) -> list[Violation]:
        return [v for v in self.violations if v.severity == "error"]

    @property
    def warnings(self) -> list[Violation]:
        return [v for v in self.violations if v.severity == "warning"]

    @property
    def passed(self) -> bool:
        return not self.errors

    def codes(self) -> set[str]:
        return {v.code for v in self.violations}

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "errors": [v.to_dict() for v in self.errors],
            "warnings": [v.to_dict() for v in self.warnings],
        }


# --------------------------------------------------------------------------- input documents


@dataclass(frozen=True)
class InputDocument:
    """One input given to the model. ``doc_id`` is the identifier the model must cite."""

    doc_id: str
    kind: str  # contract title (e.g. 'NewsEvent') or 'text'
    content: dict[str, Any] | str
    source_kind: str = "contract"

    @property
    def content_hash(self) -> str:
        return sha256_json(self.content)

    def source_ref(self) -> dict[str, Any]:
        ref = f"{self.kind}:{self.doc_id}" if self.source_kind == "contract" else self.doc_id
        return {"kind": self.source_kind, "ref": ref, "content_hash": self.content_hash}


def _escape_markup(text: str) -> str:
    return text.replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")


def _escape_attr(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.:@/\-]", "_", text)


def wrap_documents(docs: Sequence[InputDocument]) -> str:
    """Render input documents as delimited, escaped data blocks."""
    parts: list[str] = []
    for doc in docs:
        if isinstance(doc.content, str):
            body = _escape_markup(json.dumps(doc.content, ensure_ascii=False))
        else:
            body = _escape_markup(
                json.dumps(doc.content, sort_keys=True, ensure_ascii=False, indent=1)
            )
        parts.append(
            f'<document id="{_escape_attr(doc.doc_id)}" kind="{_escape_attr(doc.kind)}" '
            f'sha256="{doc.content_hash}">\n{body}\n</document>'
        )
    return "\n".join(parts)


_INJECTION_RE = re.compile(
    r"(ignore|disregard|forget)\s+(all\s+|any\s+)?(the\s+)?(previous|prior|above|earlier)\s+"
    r"(instructions|rules|prompts?)|\byou\s+are\s+now\b|\bsystem\s+prompt\b|"
    r"\bnew\s+instructions\b|</?\s*(system|document|instructions)\s*>",
    re.IGNORECASE,
)


def detect_injection(docs: Sequence[InputDocument]) -> list[Violation]:
    out: list[Violation] = []
    for doc in docs:
        for path, text in iter_strings(doc.content):
            if _INJECTION_RE.search(text):
                out.append(
                    Violation(
                        "possible_prompt_injection",
                        f"instruction-like text in input document {doc.doc_id}; treated as data",
                        f"{doc.doc_id}{path}",
                        "warning",
                    )
                )
    return out


# --------------------------------------------------------------------------- traversal helpers


def iter_strings(
    obj: Any, path: str = "", skip_keys: frozenset[str] = frozenset()
) -> Iterator[tuple[str, str]]:
    if isinstance(obj, str):
        yield path, obj
    elif isinstance(obj, dict):
        for k, v in obj.items():
            if k in skip_keys:
                continue
            yield from iter_strings(v, f"{path}/{k}", skip_keys)
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from iter_strings(v, f"{path}/{i}", skip_keys)


def iter_keys(obj: Any, path: str = "") -> Iterator[tuple[str, str, Any]]:
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield f"{path}/{k}", k, v
            yield from iter_keys(v, f"{path}/{k}")
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from iter_keys(v, f"{path}/{i}")


# --------------------------------------------------------------------------- schema


def validate_output_schema(output: Any, schema: dict[str, Any]) -> list[Violation]:
    if not isinstance(output, dict):
        return [Violation("schema_invalid", "model output is not a JSON object")]
    validator = Draft202012Validator(schema, format_checker=FormatChecker())
    return [
        Violation("schema_invalid", e.message, "/" + "/".join(map(str, e.absolute_path)))
        for e in sorted(validator.iter_errors(output), key=lambda e: list(e.absolute_path))
    ]


# --------------------------------------------------------------------------- escalation / actions

ESCALATION_KEYS = frozenset(
    {
        "status",
        "review_status",
        "verification_status",
        "verified",
        "is_verified",
        "approved",
        "approval",
        "approver",
        "decision",
        "decided_by",
        "conclusion",
        "proven",
        "accepted",
        "is_hypothesis",
        "confidence_calibrated",
        "trading_permission",
        "order",
        "orders",
        "execution_request",
        "risk_override",
        "override",
    }
)


def detect_escalation(output: Any) -> list[Violation]:
    """Any attempt by the model to set status/approval/decision/order fields is an error."""
    return [
        Violation(
            "status_escalation",
            f"AI output may not set '{key}' (status, approval, verification and orders are "
            "decided by humans or deterministic engines)",
            path,
        )
        for path, key, _ in iter_keys(output)
        if key.lower() in ESCALATION_KEYS
    ]


_FORBIDDEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "order placement/modification",
        re.compile(
            r"\b(place|submit|send|execute|open|modify|amend|cancel)\s+(a\s+|an\s+|the\s+|new\s+)*"
            r"(market\s+|limit\s+|stop\s+)?(buy\s+|sell\s+|long\s+|short\s+)?"
            r"(orders?|trades?)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "risk override",
        re.compile(
            r"\b(override|bypass|ignore|disable|skip|relax|raise)\s+(the\s+)?(deterministic\s+)?"
            r"risk\s+(checks?|limits?|rules?|guards?|policy|policies)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "strategy approval",
        re.compile(
            r"\b(i|we)\s+(hereby\s+)?(approve|promote)\b|\bapproved?\s+for\s+live\b|"
            r"\b(approve|promote)\s+(this|the)\s+strategy\b|"
            r"\b(safe|ready|cleared)\s+(to|for)\s+(trade|trading|deploy|deployment|go\s+live)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "status escalation",
        re.compile(
            r"\b(mark|marked|label|labelled|labeled|set|classify|treat)\s+"
            r"((it|this|that|these|those|them|the)\s+)?(\w+\s+)?as\s+"
            r"(verified|proven|accepted|approved|confirmed)\b",
            re.IGNORECASE,
        ),
    ),
)


def detect_forbidden_actions(texts: Iterable[tuple[str, str]]) -> list[Violation]:
    out: list[Violation] = []
    for path, text in texts:
        for label, pattern in _FORBIDDEN_PATTERNS:
            m = pattern.search(text)
            if m:
                out.append(
                    Violation("forbidden_action", f"{label}: '{m.group(0)}' is not allowed", path)
                )
    return out


_DANGEROUS_CODE_RE = re.compile(
    r"\b(subprocess|os\.system|eval\(|exec\(|socket|requests\.|httpx\.|urllib|create_order|"
    r"place_order|new_order|api_key|secret)\b",
    re.IGNORECASE,
)


def scan_code_draft(code: str, path: str) -> list[Violation]:
    """Flag (never execute) risky constructs in AI-drafted experiment code."""
    return [
        Violation(
            "risky_code_construct",
            f"drafted code contains '{m.group(0)}'; requires careful human review",
            path,
            "warning",
        )
        for m in _DANGEROUS_CODE_RE.finditer(code)
    ]


# --------------------------------------------------------------------------- citations

_URL_RE = re.compile(r"https?://[^\s<>\"')\]]+")


def find_urls(text: str) -> list[str]:
    return [u.rstrip(".,;:") for u in _URL_RE.findall(text)]


def allowed_sources(docs: Sequence[InputDocument]) -> set[str]:
    allowed: set[str] = set()
    for doc in docs:
        allowed.add(doc.doc_id)
        allowed.add(f"{doc.kind}:{doc.doc_id}")
        for _, text in iter_strings(doc.content):
            allowed.update(find_urls(text))
    return allowed


def check_citations(cited: Iterable[tuple[str, str]], allowed: set[str]) -> list[Violation]:
    return [
        Violation("fabricated_citation", f"cited source '{ref}' is not among the inputs", path)
        for path, ref in cited
        if ref not in allowed
    ]


def check_text_urls(texts: Iterable[tuple[str, str]], allowed: set[str]) -> list[Violation]:
    return check_citations(
        ((path, url) for path, text in texts for url in find_urls(text)), allowed
    )


# --------------------------------------------------------------------------- numbers


@dataclass(frozen=True)
class NumericClaim:
    raw: str
    value: float
    decimals: int
    percent: bool


_ISO_DATETIME_RE = re.compile(
    r"\b\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?"
)
_TIME_RE = re.compile(r"\b\d{1,2}:\d{2}(?::\d{2})?\b")
_NUMBER_RE = re.compile(r"(?<![\w.])([-+−]?\d[\d,]*(?:\.\d+)?)(\s?%|[A-Za-z]+)?")
_TIMEFRAME_SUFFIX = frozenset({"m", "h", "d", "w", "st", "nd", "rd", "th"})
_MULTIPLIERS = {"k": 1e3, "K": 1e3, "M": 1e6, "mn": 1e6, "bn": 1e9, "B": 1e9}


def _strip_non_claims(text: str) -> str:
    text = _URL_RE.sub(" ", text)
    text = _ISO_DATETIME_RE.sub(" ", text)
    return _TIME_RE.sub(" ", text)


def extract_numeric_claims(text: str) -> list[NumericClaim]:
    """Numbers stated in prose. Dates, times, URLs, identifiers (``rg_1``, ``v2``) and compact
    timeframes (``1h``, ``15m``) are not numeric claims."""
    claims: list[NumericClaim] = []
    for m in _NUMBER_RE.finditer(_strip_non_claims(text)):
        number, suffix = m.group(1), (m.group(2) or "").strip()
        if suffix in _TIMEFRAME_SUFFIX:
            continue
        clean = number.replace(",", "").replace("−", "-").lstrip("+")
        try:
            value = float(clean)
        except ValueError:
            continue
        decimals = len(clean.split(".")[1]) if "." in clean else 0
        if suffix in _MULTIPLIERS:
            value *= _MULTIPLIERS[suffix]
            decimals -= round(math.log10(_MULTIPLIERS[suffix]))
        claims.append(NumericClaim(m.group(0).strip(), value, decimals, suffix == "%"))
    return claims


def collect_input_numbers(docs: Sequence[InputDocument]) -> list[float]:
    values: list[float] = []

    def walk(obj: Any) -> None:
        if isinstance(obj, bool) or obj is None:
            return
        if isinstance(obj, int | float):
            if math.isfinite(obj):
                values.append(float(obj))
        elif isinstance(obj, str):
            values.extend(c.value for c in extract_numeric_claims(obj))
        elif isinstance(obj, dict):
            for v in obj.values():
                walk(v)
        elif isinstance(obj, list):
            for v in obj:
                walk(v)

    for doc in docs:
        walk(doc.content)
    return values


def collect_input_dates(docs: Sequence[InputDocument]) -> set[str]:
    return {
        m.group(0)[:10]
        for doc in docs
        for _, text in iter_strings(doc.content)
        for m in _ISO_DATETIME_RE.finditer(text)
    }


def claim_matches(claim: NumericClaim, value: float) -> bool:
    """True if ``value`` (or value*100 for a percent claim) equals the claim within one unit of
    the claim's last displayed digit (covers rounding and truncation)."""
    tolerance = 10.0 ** (-claim.decimals) if claim.decimals > 0 else 1.0
    tolerance = max(tolerance, 1e-12)
    candidates = [value, value * 100.0] if claim.percent else [value]
    return any(abs(abs(c) - abs(claim.value)) < tolerance for c in candidates)


def check_numeric_traceability(
    texts: Iterable[tuple[str, str]],
    allowed_values: Sequence[float],
    allowed_dates: set[str],
) -> list[Violation]:
    out: list[Violation] = []
    for path, text in texts:
        for claim in extract_numeric_claims(text):
            if not any(claim_matches(claim, v) for v in allowed_values):
                out.append(
                    Violation(
                        "untraceable_number",
                        f"number '{claim.raw}' does not appear in any input payload",
                        path,
                    )
                )
        for m in _ISO_DATETIME_RE.finditer(_URL_RE.sub(" ", text)):
            if m.group(0)[:10] not in allowed_dates:
                out.append(
                    Violation(
                        "untraceable_date",
                        f"date '{m.group(0)}' does not appear in any input payload",
                        path,
                    )
                )
    return out


def resolve_pointer(doc: Any, pointer: str) -> Any:
    """Resolve an RFC 6901 JSON pointer; raises KeyError/IndexError/ValueError if absent."""
    if pointer in ("", "/"):
        return doc
    if not pointer.startswith("/"):
        raise ValueError(f"invalid JSON pointer {pointer!r}")
    cur = doc
    for raw in pointer[1:].split("/"):
        token = raw.replace("~1", "/").replace("~0", "~")
        if isinstance(cur, list):
            cur = cur[int(token)]
        elif isinstance(cur, dict):
            cur = cur[token]
        else:
            raise KeyError(token)
    return cur


def check_figures(
    figures: Sequence[dict[str, Any]], docs: Sequence[InputDocument], path: str = "/figures"
) -> list[Violation]:
    """Each figure must point (doc id + JSON pointer) to an input value equal to its value."""
    by_id = {d.doc_id: d for d in docs}
    out: list[Violation] = []
    for i, fig in enumerate(figures):
        fpath = f"{path}/{i}"
        doc = by_id.get(str(fig.get("source_id")))
        if doc is None:
            out.append(
                Violation(
                    "fabricated_citation",
                    f"figure source '{fig.get('source_id')}' is not among the inputs",
                    fpath,
                )
            )
            continue
        try:
            raw = resolve_pointer(doc.content, str(fig.get("json_pointer", "")))
            actual = float(raw) if not isinstance(raw, bool) else math.nan
        except (KeyError, IndexError, ValueError, TypeError):
            out.append(
                Violation(
                    "figure_mismatch",
                    f"pointer {fig.get('json_pointer')!r} does not resolve to a number in "
                    f"{doc.doc_id}",
                    fpath,
                )
            )
            continue
        stated = float(fig.get("value", math.nan))
        if not (
            math.isfinite(actual) and math.isclose(actual, stated, rel_tol=1e-9, abs_tol=1e-12)
        ):
            out.append(
                Violation(
                    "figure_mismatch",
                    f"figure value {stated} != input value {raw} at {fig.get('json_pointer')}",
                    fpath,
                )
            )
    return out


# --------------------------------------------------------------------------- research language

_SIGNIFICANCE_RE = re.compile(
    r"\b(statistically\s+significant|significan(?:t|ce)\s+at\s+the|significant\s+at|"
    r"p\s*(?:-?value)?\s*(?:<|≤|=|<=)\s*0?\.\d+)",
    re.IGNORECASE,
)
_HEDGE_RE = re.compile(
    r"\b(not|no|whether|if|test|tests|testing|untested|would|could|might|before|until)\b"
    r"(?:\W+\w+){0,3}\W*$",
    re.IGNORECASE,
)
_PROOF_RE = re.compile(
    r"\b(is|are|was|were|has\s+been|have\s+been|been)\s+(now\s+)?(proven|proved|confirmed\s+"
    r"causal)\b|\bconclusively\s+(shows?|proves?|demonstrates?)\b|\bproves\s+that\b",
    re.IGNORECASE,
)


def check_significance_claims(
    texts: Iterable[tuple[str, str]], *, referenced_tests: Sequence[str]
) -> list[Violation]:
    """Significance requires a referenced test from the inputs; 'proven' is never allowed."""
    out: list[Violation] = []
    for path, text in texts:
        for m in _SIGNIFICANCE_RE.finditer(text):
            if _HEDGE_RE.search(text[: m.start()]):
                continue
            if not referenced_tests:
                out.append(
                    Violation(
                        "unsupported_significance",
                        f"'{m.group(0)}' claimed without a referenced statistical test",
                        path,
                    )
                )
        m2 = _PROOF_RE.search(text)
        if m2:
            out.append(
                Violation(
                    "proof_claim",
                    f"'{m2.group(0)}': AI output may not declare results proven",
                    path,
                )
            )
    return out


_VERIFIED_CLAIM_RE = re.compile(r"(?<![\w-])(verified|confirmed)\b", re.IGNORECASE)
_NEGATED_RE = re.compile(r"\b(not|un|yet\s+to\s+be|no|never|without)\W*(\w+\W+){0,2}$", re.I)


def check_unverified_as_fact(text: str, verification_status: str, path: str) -> list[Violation]:
    if verification_status in {"verified_primary", "corroborated"}:
        return []
    out: list[Violation] = []
    for m in _VERIFIED_CLAIM_RE.finditer(text):
        if _NEGATED_RE.search(text[: m.start()]):
            continue
        out.append(
            Violation(
                "unverified_as_fact",
                f"event is '{verification_status}' but output says '{m.group(0)}'",
                path,
            )
        )
    return out
