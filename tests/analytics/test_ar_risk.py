"""Severity scoring and suggested actions. No network, no credentials."""

from __future__ import annotations

import pytest

from dkc_finance_mart.analytics.ar_aging import (
    B_1_30, B_31_60, B_61_90, B_91_PLUS, CREDIT, CURRENT, AgedInvoice, ArAging,
)
from dkc_finance_mart.analytics.ar_risk import (
    CRITICAL, CREDIT_TIER, CURRENT_TIER, HIGH, WATCH,
    age_tier, exposure_tier, score_customers, severity_for, summarize,
)
from dkc_finance_mart.analytics.ar_risk_html import render


def _inv(customer, amount, bucket, days, terms="Net 10", number="1"):
    return AgedInvoice(invoice_number=number, customer=customer,
                       invoice_date="2026-05-01", due_date="2026-06-01",
                       original=amount, open_amount=amount,
                       days_past_due=days, bucket=bucket, terms=terms)


def _aging(invoices, **kw):
    return ArAging(reference_date="2026-07-31", as_of="2026-07-31",
                   customer="Aspire System", invoices=invoices, **kw)


# -- the two axes ----------------------------------------------------------


@pytest.mark.parametrize("amount,tier", [
    (30_000, "A1"), (25_000, "A1"), (24_999, "A2"),
    (10_000, "A2"), (9_999, "A3"), (2_500, "A3"), (2_499, "A4"), (0, "A4"),
])
def test_exposure_tiers(amount, tier):
    assert exposure_tier(amount) == tier


@pytest.mark.parametrize("days,tier", [
    (400, "D1"), (90, "D1"), (89, "D2"), (60, "D2"),
    (59, "D3"), (30, "D3"), (29, "D4"), (0, "D4"),
])
def test_age_tiers(days, tier):
    assert age_tier(days) == tier


def test_big_and_aged_is_critical():
    assert severity_for(76_000, 120, 76_000) == CRITICAL


def test_big_and_recent_is_high_not_critical():
    # A1 exposure but under 30 days weighted: serious, not yet critical.
    assert severity_for(30_000, 12, 30_000) == HIGH


def test_small_and_very_aged_is_high():
    assert severity_for(3_000, 200, 3_000) == HIGH


def test_tiny_and_recent_is_watch():
    assert severity_for(400, 5, 400) == WATCH


def test_nothing_past_due_is_current():
    assert severity_for(0, 0, 50_000) == CURRENT_TIER


def test_negative_total_is_a_credit():
    assert severity_for(0, 0, -1944.87) == CREDIT_TIER


# -- weighted age ----------------------------------------------------------


def test_age_is_dollar_weighted_not_max():
    """One stale small invoice must not make a large current relationship look
    aged — that would misrank the whole worklist."""
    risks = score_customers(_aging([
        _inv("Big Co", 40_000, B_1_30, 10, number="1"),
        _inv("Big Co", 200, B_91_PLUS, 400, number="2"),
    ]))
    risk = risks[0]
    assert risk.oldest_days == 400            # reported separately
    assert risk.weighted_days < 15            # but does not dominate
    assert risk.severity == HIGH              # not critical


def test_current_invoices_excluded_from_weighted_age():
    risks = score_customers(_aging([
        _inv("C", 10_000, CURRENT, -5, number="1"),
        _inv("C", 10_000, B_61_90, 80, number="2"),
    ]))
    assert risks[0].weighted_days == pytest.approx(80.0, abs=0.1)
    assert risks[0].past_due == 10_000


# -- suggestions are shape-driven -----------------------------------------


def test_systemic_pattern_recommends_credit_hold():
    invoices = [
        _inv("Spread Co", 5_000, B_1_30, 20, number="1"),
        _inv("Spread Co", 5_000, B_31_60, 45, number="2"),
        _inv("Spread Co", 5_000, B_61_90, 75, number="3"),
        _inv("Spread Co", 5_000, B_91_PLUS, 120, number="4"),
    ]
    text = " ".join(score_customers(_aging(invoices))[0].suggestions)
    assert "payment-process failure" in text
    assert "Credit hold" in text


def test_single_recent_invoice_recommends_checking_the_po():
    text = " ".join(score_customers(_aging([
        _inv("One Co", 30_000, B_1_30, 15)]))[0].suggestions)
    assert "administrative" in text
    assert "PO" in text


def test_over_90_exceeding_the_allowance_is_called_out():
    text = " ".join(score_customers(_aging([
        _inv("Aged Co", 60_000, B_91_PLUS, 150)]))[0].suggestions)
    assert "over 90 days" in text
    assert "10,305" in text          # the CECL allowance for the whole book


def test_concentration_is_flagged():
    invoices = [_inv("Whale", 90_000, B_31_60, 45, number="1"),
                _inv("Minnow", 1_000, B_1_30, 10, number="2")]
    whale = next(r for r in score_customers(_aging(invoices))
                 if r.customer == "Whale")
    assert any("Concentration" in s for s in whale.suggestions)


def test_credit_suggestion_says_to_apply_it():
    text = " ".join(score_customers(_aging([
        _inv("Vento", -1944.87, CREDIT, 300)]))[0].suggestions)
    assert "Apply it" in text
    assert "understates real exposure" in text


def test_current_account_gets_no_action():
    assert score_customers(_aging([
        _inv("Fine Co", 5_000, CURRENT, -10)]))[0].suggestions == [
            "Nothing past due. No action."]


def test_every_account_gets_at_least_one_suggestion():
    risks = score_customers(_aging([
        _inv("A", 600, B_1_30, 5, number="1"),
        _inv("B", 3_000, B_31_60, 40, number="2"),
    ]))
    assert all(r.suggestions for r in risks)


# -- ranking and summary ---------------------------------------------------


def test_ranking_puts_critical_first_then_by_score():
    risks = score_customers(_aging([
        _inv("Watch Co", 500, B_1_30, 5, number="1"),
        _inv("Critical Co", 80_000, B_91_PLUS, 200, number="2"),
        _inv("High Co", 30_000, B_1_30, 10, number="3"),
    ]))
    assert [r.customer for r in risks] == ["Critical Co", "High Co", "Watch Co"]


def test_score_is_monotonic_in_both_axes():
    base = severity = None
    a = score_customers(_aging([_inv("X", 10_000, B_31_60, 45)]))[0].score
    more_money = score_customers(_aging([_inv("X", 20_000, B_31_60, 45)]))[0].score
    more_age = score_customers(_aging([_inv("X", 10_000, B_91_PLUS, 120)]))[0].score
    assert more_money > a and more_age > a


def test_summary_counts_and_amounts():
    stats = summarize(score_customers(_aging([
        _inv("Critical Co", 80_000, B_91_PLUS, 200, number="1"),
        _inv("Watch Co", 500, B_1_30, 5, number="2"),
    ])))
    assert stats["counts"][CRITICAL] == 1
    assert stats["actionable"] == 1
    assert stats["actionable_amount"] == 80_000


# -- html rendering --------------------------------------------------------


def test_html_is_theme_safe_and_escapes_names():
    aging = _aging([_inv("Bob & Sons <Ltd>", 40_000, B_91_PLUS, 150)])
    page = render(aging)
    assert "Bob &amp; Sons &lt;Ltd&gt;" in page
    assert "background:var(--ground)" in page
    # Every referenced token must exist on the bare :root, or one theme breaks.
    import re
    root = re.search(r":root\s*\{(.*?)\}", page, re.S).group(1)
    defined = set(re.findall(r"(--[a-z0-9-]+)\s*:", root))
    assert not set(re.findall(r"var\((--[a-z0-9-]+)\)", page)) - defined


def test_html_reports_a_deferred_control_tie():
    aging = _aging([_inv("A", 40_000, B_91_PLUS, 150)],
                   control_skip_reason="export has not posted")
    assert "Control tie deferred" in render(aging)


def test_html_reports_a_completed_control_tie():
    aging = _aging([_inv("A", 40_000, B_91_PLUS, 150)], control_total=40_000.0)
    page = render(aging)
    assert "QBO control" in page and "ties" in page
