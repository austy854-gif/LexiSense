"""Clause flags and Low/Medium/High/Critical scoring (services.clause_risk)."""

import time

import pytest

from services.clause_risk import (
    INDEMNIFICATION,
    TERMINATION,
    UNCAPPED_LIABILITY,
    assess_risk,
    scan_clauses,
)

CAP = " Each party's total liability shall not exceed the fees paid in the prior twelve months."


def rules(text):
    return {f["ruleId"]: f["severity"] for f in scan_clauses(text)}


@pytest.mark.parametrize(
    "text, rule, severity",
    [
        (
            "Supplier's liability under this Agreement shall be unlimited.",
            "unlimited_liability",
            "critical",
        ),
        (
            "The Contractor accepts unlimited liability for all losses.",
            "unlimited_liability",
            "critical",
        ),
        (
            "There shall be no limit on the Vendor’s liability to the Customer.",
            "unlimited_liability",
            "critical",
        ),
        (
            "Consultant's liability, including\nfor gross negligence, is\nuncapped.",
            "unlimited_liability",
            "critical",
        ),
        (
            "Provider's liability for breach of confidentiality shall not be limited.",
            "unlimited_liability",
            "high",
        ),
        (
            "Vendor shall indemnify Customer regardless of Customer's own negligence.",
            "broad_form_indemnity",
            "critical",
        ),
        (
            "Contractor shall indemnify and hold harmless Owner from all claims, "
            "whether or not caused by the negligence of Owner.",
            "broad_form_indemnity",
            "critical",
        ),
        (
            "Supplier's obligation to indemnify Buyer shall not be subject to any limitation.",
            "uncapped_indemnity",
            "high",
        ),
        (
            "Agency shall indemnify Client against any and all losses and expenses.",
            "open_ended_indemnity",
            "high",
        ),
        (
            "Vendor shall indemnify Customer from third-party claims arising out of Vendor's breach.",
            "one_way_indemnity",
            "medium",
        ),
        (
            "Client may terminate this Agreement immediately in its sole discretion.",
            "immediate_termination",
            "high",
        ),
        (
            "Customer may terminate this Agreement at any time without notice.",
            "immediate_termination",
            "high",
        ),
        (
            "Client may terminate this Agreement for convenience.",
            "one_way_termination",
            "high",
        ),
        (
            "Client may terminate this Agreement for any reason on 30 days' notice.",
            "one_way_termination",
            "medium",
        ),
        (
            "The Agency may not terminate this Agreement during the Term.",
            "no_termination_right",
            "high",
        ),
        (
            "Customer may, in its sole discretion, cancel this Agreement without notice.",
            "immediate_termination",
            "high",
        ),
        (
            "Licensee waives any right to terminate this Agreement prior to expiry.",
            "no_termination_right",
            "high",
        ),
        (
            "This Agreement is non-cancellable by the Customer.",
            "no_termination_right",
            "high",
        ),
        (
            "The limitation of liability shall not apply to Supplier's indemnification duties.",
            "uncapped_indemnity",
            "high",
        ),
        (
            "The limitation of liability shall not apply to a party's indemnification duties.",
            "uncapped_indemnity",
            "medium",
        ),
        (
            "If Customer terminates early, Customer shall pay all fees for the remainder of the term.",
            "termination_penalty",
            "high",
        ),
    ],
)
def test_high_liability_clauses_are_flagged(text, rule, severity):
    assert rules(text + CAP).get(rule) == severity


@pytest.mark.parametrize(
    "text",
    [
        "Nothing in this Agreement limits or excludes liability for death, personal injury or fraud.",
        "Neither party excludes or limits its liability for gross negligence or willful misconduct.",
        "In no event shall either party have unlimited liability.",
        "Supplier may use subcontractors, including without limitation affiliates.",
        "Each party shall indemnify the other against third-party claims arising out of its breach.",
        "Vendor shall indemnify Customer from claims arising from Vendor's acts. "
        "Customer shall indemnify Vendor from claims arising from Customer's data.",
        "Each party shall indemnify the other from third-party claims, except to the extent caused by "
        "the other party's own negligence.",
        "Either party may terminate this Agreement for convenience on thirty days' written notice.",
        "Client may terminate this Agreement for any reason on 30 days' notice. "
        "Agency may terminate this Agreement for any reason on 30 days' notice.",
        "Client may terminate this Agreement immediately if Agency materially breaches it.",
        "Either party may terminate on 30 days' notice without penalty.",
        "On termination, Customer shall pay for services performed before the termination date.",
        "Upon termination, Customer shall immediately return all materials.",
        "The Agency may not terminate this Agreement except for material breach.",
        "In no event will either party be liable for indirect or consequential damages.",
        "Company may terminate for cause at any time without notice if Employee commits fraud.",
        "Late invoices accrue interest; no early termination fee applies.",
        "The Customer may terminate a Statement of Work if the Supplier misses a milestone.",
        "This Agreement may be terminated by mutual written consent of the parties.",
    ],
)
def test_standard_wording_is_not_flagged(text):
    assert rules(text + CAP) == {}


def test_missing_cap_is_flagged_only_when_liability_is_in_play():
    assert rules("Each party is liable for damages it causes to the other.") == {
        "no_liability_cap": "medium"
    }
    assert rules("The Studio delivers twenty hours of design work each month.") == {}
    # "including but not limited to" is not a liability cap.
    assert "no_liability_cap" in rules(
        "Supplier is liable for damages, including but not limited to lost data."
    )


def test_flags_carry_the_wording_and_are_worst_first():
    text = (
        "Client may terminate for any reason on 30 days' notice.\n\n"
        "9.1 Supplier's liability is unlimited."
    )
    flags = scan_clauses(text)
    assert [f["severity"] for f in flags] == ["critical", "medium"]
    assert flags[0]["excerpt"] == "9.1 Supplier's liability is unlimited."
    assert flags[0]["category"] == UNCAPPED_LIABILITY
    assert flags[1]["category"] == TERMINATION
    assert all(f["title"] and f["explanation"] and f["recommendation"] for f in flags)


@pytest.mark.parametrize(
    "flags_text, ai, expected",
    [
        ("Plain text about services.", {"riskLevel": "low"}, "low"),
        ("Plain text about services.", {"riskLevel": "critical"}, "critical"),
        # The AI cannot talk a finding down, e.g. after an injected instruction.
        ("Supplier's liability is unlimited.", {"riskLevel": "low"}, "critical"),
        # The AI did not run: findings still count, but no findings is not "low".
        ("Supplier's liability is unlimited.", None, "critical"),
        ("Plain text about services.", None, None),
        ("Plain text about services.", {"error": "x", "riskLevel": "low"}, None),
    ],
)
def test_level_is_the_worst_signal(flags_text, ai, expected):
    result = assess_risk(flags_text, ai)
    assert result["level"] == expected
    assert (result["score"] is None) == (expected is None)


def test_three_high_clauses_make_a_contract_critical():
    text = (
        "Client may terminate this Agreement for convenience. "
        "Agency shall indemnify Client against any and all losses. "
        "On early termination, Agency shall pay liquidated damages."
    )
    result = assess_risk(text + CAP)
    assert [f["severity"] for f in result["flags"]].count("high") == 3
    assert result["level"] == "critical"


def test_score_stays_inside_the_band_of_its_level():
    bands = {"low": (0, 24), "medium": (25, 49), "high": (50, 74), "critical": (75, 99)}
    texts = ["Hello there, world.", "Supplier's liability is unlimited. " * 5]
    for text in texts:
        for level, (low, high) in bands.items():
            result = assess_risk(text, {"riskLevel": level})
            floor, ceiling = bands[result["level"]]
            assert floor <= result["score"] <= ceiling


def _ai(**overrides):
    clause = {
        "category": INDEMNIFICATION,
        "title": "Makes good all losses",
        "quote": "The Agency makes the Client whole for every loss",
        "severity": "high",
        "explanation": "Paraphrased indemnity",
        "recommendation": "Narrow it",
        **overrides,
    }
    return {"riskLevel": "low", "highLiabilityClauses": [clause]}


AI_TEXT = "4. The Agency makes the Client whole for every loss, whatever the cause."


def test_ai_flags_need_a_real_quote():
    kept = assess_risk(AI_TEXT, _ai())
    assert [(f["source"], f["severity"]) for f in kept["flags"]] == [("ai", "high")]
    assert kept["level"] == "high"
    for bad in (
        {"quote": "The Agency has unlimited liability for everything"},
        {"quote": "loss"},
        {"quote": None},
        {"category": "made_up"},
        {"severity": "apocalyptic"},
    ):
        assert assess_risk(AI_TEXT, _ai(**bad))["flags"] == []


def test_ai_repeat_of_a_rule_flag_is_dropped():
    text = "Supplier's liability under this Agreement shall be unlimited."
    ai = _ai(category=UNCAPPED_LIABILITY, quote=text)
    assert [f["source"] for f in assess_risk(text, ai)["flags"]] == ["rule"]


@pytest.mark.parametrize("junk", [None, [], "x", {"highLiabilityClauses": "x"}])
def test_unexpected_ai_shapes_are_ignored(junk):
    assert assess_risk("Plain text about services.", junk)["flags"] == []


@pytest.mark.parametrize(
    "unit",
    ["liability not be limited indemnify ", "indemnify hold any all own ", "may end "],
)
def test_hostile_text_does_not_blow_up(unit):
    started = time.perf_counter()
    scan_clauses(unit * (300_000 // len(unit)))
    assert time.perf_counter() - started < 5


# --- Review findings ------------------------------------------------------


def test_mentioning_fraud_does_not_hide_unlimited_liability():
    text = "Supplier's liability for all claims, including fraud, is unlimited."
    assert rules(text + CAP) == {"unlimited_liability": "critical"}
    standard = "Supplier's liability for death, personal injury or fraud is unlimited."
    assert rules(standard + CAP) == {}


def test_noncancellable_without_a_hyphen_is_flagged():
    text = "This Agreement is noncancellable by the Customer."
    assert rules(text) == {"no_termination_right": "high"}


@pytest.mark.parametrize("worst_at", [0, 3])
def test_level_does_not_depend_on_clause_order(worst_at):
    clauses = [
        f"Each party shall indemnify the other for item {i} under an uncapped indemnity."
        for i in range(3)
    ]
    clauses.insert(
        worst_at, "Supplier shall indemnify Customer under an uncapped indemnity."
    )
    result = assess_risk(" ".join(clauses) + CAP)
    assert result["level"] == "high"
    assert len(result["flags"]) == 3


def test_a_mutual_right_cancels_the_matching_one_sided_right():
    one_sided = "Client may terminate this Agreement for convenience on 30 days notice."
    mutual = (
        " Either party may terminate this Agreement for convenience on 30 days notice."
    )
    assert rules(one_sided + mutual) == {}
    # Leaving with no notice is still more than the mutual right gives.
    no_notice = "Client may terminate this Agreement for convenience."
    assert rules(no_notice + mutual) == {"one_way_termination": "high"}
    # A mutual right to leave for breach is not a right to leave at will.
    for_breach = " Either party may terminate this Agreement on notice of a breach."
    assert rules(one_sided + for_breach) == {"one_way_termination": "medium"}


def test_ai_quote_must_match_to_the_end():
    real = "The Agency makes the Client whole for every loss " + "and cost " * 60
    invented = real + "and forfeits its whole business to the Client"
    assert assess_risk(real, _ai(quote=invented))["flags"] == []
    kept = assess_risk(real, _ai(quote=real))["flags"]
    assert len(kept) == 1 and len(kept[0]["excerpt"]) <= 401


def test_ai_can_raise_the_severity_of_a_rule_flag():
    text = "Vendor shall indemnify Customer from claims arising out of Vendor's breach."
    assert assess_risk(text + CAP)["level"] == "medium"
    result = assess_risk(text + CAP, _ai(quote=text, severity="critical"))
    assert result["level"] == "critical"
    assert [(f["source"], f["severity"]) for f in result["flags"]] == [
        ("rule", "critical")
    ]


def test_overlapping_quotes_count_as_one_clause():
    text = (
        "The Agency makes the Client whole for every loss resulting from the services "
        "and all expenses incurred by the Client following the work"
    )
    quotes = [text[:78], text[33:108], text[62:]]
    clause = _ai()["highLiabilityClauses"][0]
    for categories in (
        [INDEMNIFICATION] * 3,
        [INDEMNIFICATION, TERMINATION, UNCAPPED_LIABILITY],
    ):
        clauses = [
            {**clause, "quote": q, "category": c} for q, c in zip(quotes, categories)
        ]
        result = assess_risk(
            text, {"riskLevel": "low", "highLiabilityClauses": clauses}
        )
        assert result["level"] == "high"
