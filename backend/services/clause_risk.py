"""Legal risk scoring: Low / Medium / High / Critical, plus clause flags.

Two independent signals feed the level stored on every contract:

1. **A rule scan of the full extracted text** (``scan_clauses``). It needs no
   network call, never skips part of a long document, and cannot be talked out
   of a finding by text planted in the contract.
2. **The AI analysis**, which catches paraphrased clauses. An AI clause flag is
   kept only when its quote really appears in the document.

The overall level is the worst of the two, so neither can hide what the other
found. When the AI did not run and no rule matched, the contract is
*unassessed* (``None``), never "low".

The rules target English contract wording. They are a prompt for human review,
not legal advice.

Contract text is untrusted. Each check runs on one bounded sentence with simple
bounded patterns, so a crafted document cannot trigger regex backtracking.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, NamedTuple, Optional, Tuple

from utils.contract_fields import RISK_RANK, coerce_risk_level

#: Bump when rules change, so stored assessments can be told apart.
RULES_VERSION = 1

UNCAPPED_LIABILITY = "uncapped_liability"
INDEMNIFICATION = "non_standard_indemnification"
TERMINATION = "rogue_termination"
CATEGORIES = (UNCAPPED_LIABILITY, INDEMNIFICATION, TERMINATION)

MAX_FLAGS = 30
MAX_FLAGS_PER_RULE = 3
MAX_EXCERPT_CHARS = 400
_MAX_SENTENCE_CHARS = 2000
_SENTENCE_OVERLAP = 200
#: This many separate high-severity clauses make the contract critical.
_HIGHS_FOR_CRITICAL = 3

_SCORE_BASE = {"low": 10, "medium": 35, "high": 60, "critical": 85}
_SCORE_STEP = {"low": 1, "medium": 2, "high": 4, "critical": 5}
_SCORE_HEADROOM = 14  # keeps a score inside its level's 25-point band


class _Rule(NamedTuple):
    category: str
    title: str
    explanation: str
    recommendation: str


RULES: Dict[str, _Rule] = {
    "unlimited_liability": _Rule(
        UNCAPPED_LIABILITY,
        "Uncapped liability",
        "This clause removes any ceiling on what a party could have to pay.",
        "Ask for a cap, for example the fees paid in the last 12 months, with a short list of exceptions.",
    ),
    "no_liability_cap": _Rule(
        UNCAPPED_LIABILITY,
        "No liability cap found",
        "The contract deals with liability or damages, but we did not find a clause that limits the amount.",
        "Check the full document and any master agreement. If there is no cap, ask for one.",
    ),
    "broad_form_indemnity": _Rule(
        INDEMNIFICATION,
        "Indemnity applies regardless of fault",
        "One party must cover losses even when the other party caused them.",
        "Limit the indemnity to losses caused by the party giving it.",
    ),
    "uncapped_indemnity": _Rule(
        INDEMNIFICATION,
        "Uncapped indemnity",
        "The indemnity sits outside any limit on liability.",
        "Bring the indemnity under the liability cap, or give it a separate higher cap.",
    ),
    "open_ended_indemnity": _Rule(
        INDEMNIFICATION,
        "Open-ended indemnity",
        "The indemnity covers any and all losses without tying them to a cause.",
        "Limit it to third-party claims that arise from specific events, such as a breach.",
    ),
    "one_way_indemnity": _Rule(
        INDEMNIFICATION,
        "One-way indemnity",
        "Only one party gives an indemnity. Check whether that party is you.",
        "Ask for a mutual indemnity, or narrow what the one-way indemnity covers.",
    ),
    "immediate_termination": _Rule(
        TERMINATION,
        "Termination without notice",
        "The contract can be ended at once, without a breach or a notice period.",
        "Ask for a written notice period, for example 30 days.",
    ),
    "one_way_termination": _Rule(
        TERMINATION,
        "One-sided right to terminate",
        "Only one party can end the contract without a reason. Check whether that party is you.",
        "Ask for the same right for both parties.",
    ),
    "no_termination_right": _Rule(
        TERMINATION,
        "No way to terminate",
        "This clause takes away a party's right to end the contract.",
        "Ask for a right to end the contract for a material breach, and on notice.",
    ),
    "termination_penalty": _Rule(
        TERMINATION,
        "Termination penalty",
        "Ending the contract early triggers a fee or the rest of the contract value.",
        "Remove the charge, or limit it to work already done and costs that cannot be recovered.",
    ),
}


# --------------------------------------------------------------------------
# Text handling
# --------------------------------------------------------------------------

_QUOTES = str.maketrans({"’": "'", "‘": "'", "“": '"', "”": '"', "\u00a0": " "})
_PARAGRAPH = re.compile(r"\n[ \t\r]*\n(?=[ \t]*[A-Z0-9(\"•*-])")
_SENTENCE_END = re.compile(r"(?<=[.;])\s(?=[A-Z0-9(\"])")
_WORD = re.compile(r"[a-z0-9]+")


def _sentences(text: str) -> List[str]:
    """Whitespace-normalised sentences, each at most ``_MAX_SENTENCE_CHARS``."""
    out: List[str] = []
    for paragraph in _PARAGRAPH.split((text or "").translate(_QUOTES)):
        flat = " ".join(paragraph.split())
        for sentence in _SENTENCE_END.split(flat):
            step = _MAX_SENTENCE_CHARS - _SENTENCE_OVERLAP
            for start in range(0, max(1, len(sentence) - _SENTENCE_OVERLAP), step):
                piece = sentence[start : start + _MAX_SENTENCE_CHARS].strip()
                if len(piece) > 12:  # skips bare clause numbers
                    out.append(piece)
    return out


def _excerpt(sentence: str, at: int) -> str:
    if len(sentence) <= MAX_EXCERPT_CHARS:
        return sentence
    start = max(0, min(at - 120, len(sentence) - MAX_EXCERPT_CHARS))
    body = sentence[start : start + MAX_EXCERPT_CHARS].strip()
    return (
        ("…" if start else "")
        + body
        + ("…" if start + MAX_EXCERPT_CHARS < len(sentence) else "")
    )


def _rx(pattern: str) -> "re.Pattern[str]":
    return re.compile(pattern, re.IGNORECASE)


# --------------------------------------------------------------------------
# Liability
# --------------------------------------------------------------------------

_UNLIMITED = (
    _rx(r"\b(?:unlimited|uncapped)\s+(?:[\w-]+\s+){0,3}(?:liabilit|damages|exposure)"),
    _rx(
        r"\bliabilit\w*\b.{0,200}?\b(?:be|is|are|remains?)\s+(?:unlimited|uncapped|without\s+(?:any\s+)?(?:limit|cap)\b)"
    ),
    _rx(
        r"\bliabilit\w*\b.{0,200}?\bnot\s+be\s+(?:limited|capped|subject\s+to\s+(?:any|a)\s+(?:\w+\s+)?(?:cap|limit|maximum))"
    ),
    _rx(
        r"\bno\s+(?:\w+\s+)?(?:limit|limitation|cap|maximum|ceiling)\b.{0,60}?\bliabilit"
    ),
    _rx(r"\bliable\b.{0,80}?\bwithout\s+(?:any\s+)?(?:limit|cap)\b"),
)
_NOT_UNLIMITED = _rx(
    r"\b(?:not|never)\s+(?:be\s+|have\s+)?(?:unlimited|uncapped)|\bin\s+no\s+event\b.{0,80}?\b(?:unlimited|uncapped)"
)
# "Nothing in this agreement limits liability for death or fraud" is standard.
_STATUTORY = r"(?:death|personal\s+injury|bodily\s+injury|fraud|gross\s+negligence|wil+ful|intentional|cannot\s+be\s+(?:limited|excluded))"
# "including fraud" widens a clause rather than limiting it, so it never counts.
_STANDARD_CARVE_OUT = _rx(
    r"(?:\bnothing\s+in\b|\bneither\s+party\b|\bnot\s+(?:exclude|limit)\b|\bliabilit\w*\s+for\s+(?!all\b))"
    r"(?:(?!\binclud).){0,200}?" + _STATUTORY
)
_SCOPED_LIABILITY = _rx(r"\bliabilit\w*\s+(?:for|under)\s+(?!any\b|all\b|this\b)")
_CAP = _rx(
    r"(?<!not )(?<!not be )\blimited\s+to\b|\bexceed|\bcapped\b|\bcap\s+(?:on|of)\b|\bmaximum\s+(?:\w+\s+){0,2}liabilit|\bin\s+excess\s+of\b"
)
_LIABILITY_TOPIC = _rx(r"\bliab(?:le|ilit)|\bdamages\b|\bindemnif|\bhold\s+harmless")

# --------------------------------------------------------------------------
# Indemnity
# --------------------------------------------------------------------------

_INDEMNITY = _rx(r"\bindemnif|\bhold\b.{0,60}?\bharmless")
_REGARDLESS = _rx(
    r"\bregardless\s+of\b.{0,60}?\b(?:fault|negligen|cause)"
    r"|\bwhether\s+or\s+not\b.{0,60}?\b(?:caused|negligen|fault)"
    r"|\beven\s+if\b.{0,80}?\b(?:caused|negligen|fault)"
    r"|\bincluding\b.{0,80}?\b(?:own|sole|concurrent|contributory)\s+(?:\w+\s+){0,2}negligen"
)
_EXCEPT_JUST_BEFORE = _rx(r"\b(?:except|excluding|other\s+than|not)\b[^,;]{0,40}$")
_UNCAPPED_INDEMNITY = _rx(
    r"\b(?:unlimited|uncapped)\b"
    r"|\bnot\s+(?:be\s+)?(?:subject\s+to|limited\s+by|capped)"
    r"|\b(?:limit\w*|cap)\b.{0,60}?\bnot\s+apply\b.{0,80}?\bindemnif"
)
_BOTH_SIDES = _rx(r"\b(?:a|each|either|neither|both)\s+part(?:y|ies)\b|\bmutual")
_ANY_AND_ALL = _rx(
    r"\b(?:any\s+and\s+all|all)\s+(?:\w+\s+)?(?:claims?|loss(?:es)?|liabilit\w*|damages?|costs?|expenses)"
)
_CAUSAL_LINK = _rx(
    r"\bthird[\s-]part|\bto\s+the\s+extent\b|\baris(?:e|es|ing)\b|\bresult(?:s|ing)?\s+from\b|\bcaused\s+by\b|\brelat(?:ed|ing)\s+to\b|\bdue\s+to\b|\bbased\s+on\b|\bin\s+connection\s+with\b"
)

# --------------------------------------------------------------------------
# Termination
# --------------------------------------------------------------------------

_END = r"(?:terminat\w*|cancel\b|end\s+(?:it|this|the)\b)"
_TERMINATE = _rx(r"\bterminat|\bcancel|\bend\s+(?:it|this|the)\b")
_MAY_TERMINATE = _rx(
    r"\b(?:may|can|right\s+to|entitled\s+to)\b(?!\s+not\b).{0,100}?\b" + _END
)
_AT_WILL = _rx(
    r"\bconvenience\b|\bany\s+(?:or\s+no\s+)?reason|\bno\s+reason\b|\bwithout\s+(?:giving\s+)?(?:any\s+)?(?:cause|reason)|\bsole\s+(?:and\s+absolute\s+)?discretion"
)
_CAUSE = _rx(
    r"\bbreach|\bdefault|\binsolven|\bbankrupt|\bfail|\bviolat|\bif\b|\bin\s+the\s+event\b|\bcure|\bmisconduct|\bunlawful|\bfor\s+cause\b|\bnon-?payment|\bforce\s+majeure|\bchange\s+(?:of|in)\s+control|\bwhere\b|\bwhen\b"
)
_NO_NOTICE = _rx(
    r"\bimmediate(?:ly)?\b|\bwithout\s+(?:any\s+)?(?:prior\s+|advance\s+|further\s+)?(?:written\s+)?notice"
)
_NOTICE = _rx(r"\bnotice\b")
_CANNOT_TERMINATE = _rx(
    r"\b(?:may\s+not|cannot|can\s+not|no\s+right\s+to|not\s+entitled\s+to|neither\s+party\s+may)\s+(?:\w+\s+){0,4}?"
    + _END
)
_WAIVES_EXIT = _rx(
    r"\bwaives?\b.{0,40}?\bright\s+to\s+(?:terminate|cancel)|\bnon-?\s?cancell?able\b"
)
_EXIT_EXCEPTION = _rx(
    r"\bexcept\b|\bunless\b|\bother\s+than\b|\buntil\b|\bprior\s+to\b|\bbefore\b|\bwithout\b"
)
_PENALTY = _rx(
    r"\b(?:early\s+)?(?:termination|cancell?ation)\s+(?:fee|charge|penalty)"
    r"|\bpenalt|\bliquidated\s+damages"
    r"|\b(?:remainder|balance)\s+of\s+the\s+(?:[\w-]+\s+){0,3}term\b"
    r"|\bremaining\s+(?:fees|payments|amounts|charges|balance)\b"
)
_NO_PENALTY = _rx(
    r"\bwithout\s+(?:any\s+)?(?:\w+\s+)?(?:penalt|liabilit|charge|cost)|\bno\s+(?:\w+\s+){0,2}(?:penalt|fee|charge)|\bnot\s+(?:be\s+)?(?:liable|required|obligated|subject)"
)

# --------------------------------------------------------------------------
# Who holds the right or duty
# --------------------------------------------------------------------------

_INDEMNITOR = _rx(
    r"(.{0,60}?)\b(?:shall|will|must|agrees?\s+to|agrees?\s+that\s+it\s+will)\s+(?!not\b).{0,60}?(?:\bindemnif|\bhold\b)"
)
_TERMINATOR = _rx(r"(.{0,60}?)\b(?:may|can|has\s+the\s+right|is\s+entitled|reserves)\b")
_MUTUAL = _rx(
    r"\b(?:either|each|both|neither|mutual\w*|parties)\b|\bparty\W*$|\bone\s+party\b"
)


def _holder(pattern: "re.Pattern[str]", sentence: str) -> Optional[str]:
    """``"mutual"``, the lower-cased party noun, or ``None`` when unclear."""
    match = pattern.search(sentence)
    if not match:
        return None
    subject = match.group(1)
    if _MUTUAL.search(subject):
        return "mutual"
    words = _WORD.findall(subject.lower())
    return words[-1] if words else None


Match = Tuple[str, str, int]  # rule id, severity, position in the sentence


def _check_liability(sentence: str) -> Optional[Match]:
    hit = next((m for p in _UNLIMITED if (m := p.search(sentence))), None)
    if not hit or _NOT_UNLIMITED.search(sentence):
        return None
    if _STANDARD_CARVE_OUT.search(sentence):
        return None
    severity = "high" if _SCOPED_LIABILITY.search(sentence) else "critical"
    return "unlimited_liability", severity, hit.start()


def _check_indemnity(sentence: str) -> Optional[Match]:
    if not _INDEMNITY.search(sentence):
        return None
    hit = _REGARDLESS.search(sentence)
    if hit and not _EXCEPT_JUST_BEFORE.search(sentence[: hit.start()]):
        return "broad_form_indemnity", "critical", hit.start()
    hit = _UNCAPPED_INDEMNITY.search(sentence)
    if hit:
        # Taking mutual indemnities out of the cap is common; still worth seeing.
        severity = "medium" if _BOTH_SIDES.search(sentence) else "high"
        return "uncapped_indemnity", severity, hit.start()
    hit = _ANY_AND_ALL.search(sentence)
    if (
        hit
        and _holder(_INDEMNITOR, sentence)
        and not _CAUSAL_LINK.search(sentence, hit.start())
    ):
        return "open_ended_indemnity", "high", hit.start()
    return None


def _check_termination(sentence: str) -> Optional[Match]:
    hit = _WAIVES_EXIT.search(sentence)
    if not hit and not _TERMINATE.search(sentence):
        return None
    penalty = _PENALTY.search(sentence)
    if penalty and not _NO_PENALTY.search(sentence):
        return "termination_penalty", "high", penalty.start()
    if not hit and not _EXIT_EXCEPTION.search(sentence):
        hit = _CANNOT_TERMINATE.search(sentence)
    if hit:
        return "no_termination_right", "high", hit.start()
    hit = _MAY_TERMINATE.search(sentence)
    if not hit:
        return None
    at_will = bool(_AT_WILL.search(sentence))
    if _CAUSE.search(sentence) and not at_will:
        return None
    mutual = _holder(_TERMINATOR, sentence) == "mutual"
    if _NO_NOTICE.search(sentence):
        return "immediate_termination", "medium" if mutual else "high", hit.start()
    if not mutual and (at_will or _NOTICE.search(sentence)):
        # A notice period softens a one-sided right; none makes it worse.
        severity = "medium" if _NOTICE.search(sentence) else "high"
        return "one_way_termination", severity, hit.start()
    return None


def _mutual_exit(sentence: str) -> Optional[str]:
    """The mildest one-sided right that a mutual right to leave cancels out.

    ``"high"`` when both sides may leave with no notice period, ``"medium"``
    when both must give notice, ``None`` when the sentence is not such a right.
    """
    if not _MAY_TERMINATE.search(sentence):
        return None
    if _holder(_TERMINATOR, sentence) != "mutual":
        return None
    at_will = bool(_AT_WILL.search(sentence))
    noticed = bool(_NOTICE.search(sentence))
    if not (at_will or noticed) or (_CAUSE.search(sentence) and not at_will):
        return None
    return "medium" if noticed else "high"


def _flag(rule_id: str, severity: str, excerpt: str) -> Dict[str, Any]:
    rule = RULES[rule_id]
    return {
        "ruleId": rule_id,
        "category": rule.category,
        "title": rule.title,
        "severity": severity,
        "explanation": rule.explanation,
        "recommendation": rule.recommendation,
        "excerpt": excerpt,
        "source": "rule",
    }


def scan_clauses(text: Optional[str]) -> List[Dict[str, Any]]:
    """Flag high-liability clauses in the full contract text, worst first."""
    found: List[Dict[str, Any]] = []
    seen = set()
    per_rule: Dict[str, List[Dict[str, Any]]] = {}

    def add(rule_id: str, severity: str, sentence: str, at: int = 0) -> None:
        excerpt = _excerpt(sentence, at) if sentence else ""
        key = (RULES[rule_id].category, excerpt.lower())
        if key in seen:
            return
        flag = _flag(rule_id, severity, excerpt)
        kept = per_rule.setdefault(rule_id, [])
        if len(kept) >= MAX_FLAGS_PER_RULE:
            # Keep the worst matches, so the level never depends on clause order.
            mildest = min(kept, key=lambda f: RISK_RANK[f["severity"]])
            if RISK_RANK[severity] <= RISK_RANK[mildest["severity"]]:
                return
            kept.remove(mildest)
            found.remove(mildest)
        seen.add(key)
        kept.append(flag)
        found.append(flag)

    has_cap = False
    has_liability_topic = False
    indemnitors: Dict[str, str] = {}
    at_will_holders = set()
    mutual_exits = set()
    one_way: List[Tuple[str, str, int, Optional[str]]] = []

    for sentence in _sentences(text or ""):
        lowered = sentence.lower()
        if _LIABILITY_TOPIC.search(lowered):
            has_liability_topic = True
            if "liab" in lowered and _CAP.search(sentence):
                has_cap = True
            for match in (_check_liability(sentence), _check_indemnity(sentence)):
                if match:
                    add(match[0], match[1], sentence, match[2])
            if _INDEMNITY.search(sentence):
                holder = _holder(_INDEMNITOR, sentence)
                if holder:
                    indemnitors.setdefault(holder, sentence)
        mutual_exit = _mutual_exit(sentence)
        if mutual_exit:
            mutual_exits.add(mutual_exit)
        match = _check_termination(sentence)
        if match and match[0] == "one_way_termination":
            holder = _holder(_TERMINATOR, sentence)
            at_will_holders.add(holder)
            one_way.append((match[1], sentence, match[2], holder))
        elif match:
            add(match[0], match[1], sentence, match[2])

    # Rights and duties are often mirrored in a separate sentence, so
    # "one-way" is decided only after the whole document has been read.
    if len(at_will_holders) == 1:
        for severity, sentence, at, _ in one_way:
            if "high" in mutual_exits or severity in mutual_exits:
                continue  # both sides already have the same right
            add("one_way_termination", severity, sentence, at)
    if len(indemnitors) == 1 and "mutual" not in indemnitors:
        add("one_way_indemnity", "medium", next(iter(indemnitors.values())))
    if (
        has_liability_topic
        and not has_cap
        and "unlimited_liability" not in per_rule  # already said, more strongly
    ):
        add("no_liability_cap", "medium", "")
    return _ordered(found)


# --------------------------------------------------------------------------
# AI flags and the combined assessment
# --------------------------------------------------------------------------


def _ordered(flags: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return sorted(flags, key=lambda f: -RISK_RANK[f["severity"]])[:MAX_FLAGS]


def _squash(text: str) -> str:
    return " ".join(_WORD.findall((text or "").translate(_QUOTES).lower()))


Span = Tuple[int, int]


def _span(document: str, excerpt: str) -> Optional[Span]:
    """Where ``excerpt`` sits in the squashed document, or ``None``."""
    squashed = _squash(excerpt)
    start = document.find(squashed) if squashed else -1
    return (start, start + len(squashed)) if start >= 0 else None


def _overlap(a: Optional[Span], b: Optional[Span]) -> bool:
    return bool(a and b and a[0] < b[1] and b[0] < a[1])


def _short(value: Any, limit: int) -> str:
    return " ".join(value.split())[:limit] if isinstance(value, str) else ""


def grounded_ai_flags(
    ai_analysis: Any, text: str, rule_flags: List[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    """AI clause flags whose quote is really in the document and not a repeat.

    A repeat of a known flag is not listed twice, but if the AI rates it worse
    the known flag takes the worse severity.
    """
    raw = (
        ai_analysis.get("highLiabilityClauses")
        if isinstance(ai_analysis, dict)
        else None
    )
    if not isinstance(raw, list) or not raw:
        return []
    document = _squash(text)
    known = [(_span(document, f["excerpt"]), f) for f in rule_flags if f["excerpt"]]
    kept: List[Dict[str, Any]] = []
    for item in raw[:MAX_FLAGS]:
        if not isinstance(item, dict) or item.get("category") not in CATEGORIES:
            continue
        severity = coerce_risk_level(item.get("severity"))
        raw_quote = item.get("quote")
        quote = " ".join(raw_quote.split()) if isinstance(raw_quote, str) else ""
        # The whole quote must be in the document, not just the part shown.
        span = _span(document, quote) if len(_squash(quote)) >= 20 else None
        if not severity or span is None:
            continue
        category = item["category"]
        repeat = next(
            (f for s, f in known if f["category"] == category and _overlap(s, span)),
            None,
        )
        if repeat is not None:
            if RISK_RANK[severity] > RISK_RANK[repeat["severity"]]:
                repeat["severity"] = severity
            continue
        flag = {
            "ruleId": None,
            "category": category,
            "title": _short(item.get("title"), 120)
            or category.replace("_", " ").capitalize(),
            "severity": severity,
            "explanation": _short(item.get("explanation"), 400),
            "recommendation": _short(item.get("recommendation"), 400),
            "excerpt": _excerpt(quote, 0),
            "source": "ai",
        }
        known.append((span, flag))
        kept.append(flag)
    return kept


def _level_from_flags(flags: List[Dict[str, Any]], text: str) -> Optional[str]:
    if not flags:
        return None
    # Overlapping quotes are one clause, whichever source or category they have.
    document = _squash(text)
    clauses: List[Optional[Span]] = []
    for flag in flags:
        if flag["severity"] == "high":
            span = _span(document, flag["excerpt"])
            if span and not any(_overlap(span, other) for other in clauses):
                clauses.append(span)
    if len(clauses) >= _HIGHS_FOR_CRITICAL:
        return "critical"
    return max((f["severity"] for f in flags), key=RISK_RANK.__getitem__)


def _score(level: Optional[str], flags: List[Dict[str, Any]]) -> Optional[int]:
    if level is None:
        return None
    extra = sum(_SCORE_STEP[f["severity"]] for f in flags)
    return _SCORE_BASE[level] + min(_SCORE_HEADROOM, extra)


def assess_risk(
    text: Optional[str], ai_analysis: Any = None, known_level: Any = None
) -> Dict[str, Any]:
    """The ``riskAssessment`` stored on a contract.

    ``known_level`` is a level already on record (older contracts); like the AI
    level it can raise the result but never lower what the rules found.
    """
    flags = scan_clauses(text)
    ai_level = None
    if isinstance(ai_analysis, dict) and not ai_analysis.get("error"):
        flags = _ordered(flags + grounded_ai_flags(ai_analysis, text or "", flags))
        ai_level = coerce_risk_level(ai_analysis.get("riskLevel"))
    levels = [
        level
        for level in (
            ai_level,
            coerce_risk_level(known_level),
            _level_from_flags(flags, text or ""),
        )
        if level
    ]
    level = max(levels, key=RISK_RANK.__getitem__) if levels else None
    return {
        "level": level,
        "score": _score(level, flags),
        "flags": flags,
        "aiReviewed": ai_level is not None,
        "rulesVersion": RULES_VERSION,
    }
