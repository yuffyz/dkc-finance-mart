"""Tie-out arithmetic and report parsing. No network, no credentials."""

from __future__ import annotations

import pytest

from dkc_finance_mart.analytics.over_under import (
    AspireSide,
    TieOut,
    month_bounds,
    prior_day,
    sum_journal_lines,
    summarize_aspire,
)
from dkc_finance_mart.connectors.qbo.reports import account_balance, iter_data_rows


# -- period maths ----------------------------------------------------------


@pytest.mark.parametrize(
    "period,expected",
    [
        ("2026-01", ("2026-01-01", "2026-01-31")),
        ("2026-02", ("2026-02-01", "2026-02-28")),
        ("2024-02", ("2024-02-01", "2024-02-29")),  # leap year
        ("2026-06", ("2026-06-01", "2026-06-30")),
    ],
)
def test_month_bounds(period, expected):
    assert month_bounds(period) == expected


def test_month_bounds_rejects_bad_input():
    with pytest.raises(ValueError):
        month_bounds("2026")
    with pytest.raises(ValueError):
        month_bounds("2026-13")


def test_prior_day_crosses_year_boundary():
    assert prior_day("2026-01-01") == "2025-12-31"
    assert prior_day("2026-03-01") == "2026-02-28"


# -- report flattening -----------------------------------------------------


def _balance_sheet_fixture() -> dict:
    """Mirrors the raw QBO BalanceSheet shape: nested sections, Data leaves."""
    return {
        "Header": {"ReportName": "BalanceSheet"},
        "Rows": {
            "Row": [
                {
                    "type": "Section",
                    "Header": {"ColData": [{"value": "Liabilities"}]},
                    "Rows": {
                        "Row": [
                            {
                                "type": "Section",
                                "Header": {"ColData": [{"value": "Other Current Liabilities"}]},
                                "Rows": {
                                    "Row": [
                                        {
                                            "type": "Data",
                                            "ColData": [
                                                {"value": "Over/Under Aspire", "id": "184"},
                                                {"value": "-57916.66"},
                                            ],
                                        },
                                        {
                                            "type": "Data",
                                            "ColData": [
                                                {"value": "Sales Tax Payable", "id": "92"},
                                                {"value": "22199.98"},
                                            ],
                                        },
                                    ]
                                },
                                "Summary": {
                                    "ColData": [
                                        {"value": "Total Other Current Liabilities"},
                                        {"value": "682650.62"},
                                    ]
                                },
                            }
                        ]
                    },
                }
            ]
        },
    }


def test_iter_data_rows_skips_summary_rows():
    rows = list(iter_data_rows(_balance_sheet_fixture()))
    names = [r.account_name for r in rows]
    assert names == ["Over/Under Aspire", "Sales Tax Payable"]
    # A summary row would double count the section it totals.
    assert "Total Other Current Liabilities" not in names


def test_account_balance_parses_negative():
    assert account_balance(_balance_sheet_fixture(), "Over/Under Aspire") == -57916.66


def test_account_balance_raises_on_missing_account():
    # A renamed account must fail loudly, never read as zero and quietly tie.
    with pytest.raises(KeyError):
        account_balance(_balance_sheet_fixture(), "Over/Under Aspyre")


def test_parenthesised_amounts_are_negative():
    report = {
        "Rows": {
            "Row": [
                {
                    "type": "Data",
                    "ColData": [{"value": "Over/Under Aspire", "id": "184"},
                                {"value": "(1,345.00)"}],
                }
            ]
        }
    }
    assert account_balance(report, "Over/Under Aspire") == -1345.00


# -- journal entry attribution --------------------------------------------


def _journal_entries() -> list[dict]:
    return [
        {
            "Id": "5001",
            "Line": [
                {
                    "Amount": 10000.00,
                    "JournalEntryLineDetail": {
                        "PostingType": "Credit",
                        "AccountRef": {"value": "184", "name": "Over/Under Aspire"},
                    },
                },
                {
                    "Amount": 2500.00,
                    "JournalEntryLineDetail": {
                        "PostingType": "Debit",
                        "AccountRef": {"value": "184", "name": "Over/Under Aspire"},
                    },
                },
                {   # different account, must be ignored
                    "Amount": 7500.00,
                    "JournalEntryLineDetail": {
                        "PostingType": "Debit",
                        "AccountRef": {"value": "92", "name": "Sales Tax Payable"},
                    },
                },
            ],
        }
    ]


def test_sum_journal_lines_nets_credits_against_debits():
    total, count = sum_journal_lines(_journal_entries(), "184")
    assert total == 7500.00   # 10000 credit - 2500 debit
    assert count == 2


def test_sum_journal_lines_ignores_other_accounts():
    total, count = sum_journal_lines(_journal_entries(), "92")
    assert total == -7500.00
    assert count == 1


def test_sum_journal_lines_handles_no_lines():
    assert sum_journal_lines([{"Id": "1"}], "184") == (0.0, 0)


# -- aspire aggregation ----------------------------------------------------


def test_summarize_aspire_groups_by_division():
    rows = [
        {"Adjustment": 1000.0, "EarnedRevenue": 5000.0,
         "InvoiceRevenue": 4000.0, "DivisionName": "Snow"},
        {"Adjustment": -250.0, "EarnedRevenue": 750.0,
         "InvoiceRevenue": 1000.0, "DivisionName": "Snow"},
        {"Adjustment": 500.0, "EarnedRevenue": 2000.0,
         "InvoiceRevenue": 1500.0, "DivisionName": "Enhancement"},
    ]
    side = summarize_aspire(rows)
    assert side.adjustment_raw == 1250.0
    assert side.earned_revenue == 7750.0
    assert side.invoice_revenue == 6500.0
    assert side.implied_adjustment == 1250.0
    assert side.by_division == {"Enhancement": 500.0, "Snow": 750.0}
    assert side.row_count == 3


def test_summarize_aspire_tolerates_missing_fields():
    side = summarize_aspire([{}, {"Adjustment": None}])
    assert side.adjustment_raw == 0.0
    assert side.by_division == {"Unknown": 0.0}


# -- tie-out verdicts ------------------------------------------------------


def _tie(aspire_adjustment: float, qb_open: float, qb_close: float,
         je_movement: float | None = None, sign: int = 1) -> TieOut:
    movement = qb_close - qb_open
    return TieOut(
        period="2026-01",
        start_date="2026-01-01",
        end_date="2026-01-31",
        account_name="Over/Under Aspire",
        account_id="184",
        aspire=AspireSide(
            adjustment_raw=aspire_adjustment,
            earned_revenue=0.0,
            invoice_revenue=0.0,
            row_count=1,
        ),
        aspire_sign=sign,
        qb_balance_open=qb_open,
        qb_balance_close=qb_close,
        qb_journal_movement=movement if je_movement is None else je_movement,
        qb_journal_lines=1,
        journal_entry_count=1,
    )


def test_clean_tie_passes():
    tie = _tie(aspire_adjustment=5000.0, qb_open=-60000.0, qb_close=-55000.0)
    assert tie.qb_movement == 5000.0
    assert tie.variance == 0.0
    assert tie.passes
    assert not tie.sign_convention_suspect


def test_variance_within_tolerance_still_passes():
    tie = _tie(aspire_adjustment=5000.0, qb_open=-60000.0, qb_close=-54999.50)
    assert tie.variance == 0.50
    assert tie.passes


def test_real_variance_fails():
    # The shape of the January 2026 finding: a 1,345.00 unexplained gap.
    tie = _tie(aspire_adjustment=5000.0, qb_open=-60000.0, qb_close=-53655.0)
    assert tie.variance == 1345.0
    assert not tie.passes


def test_flipped_sign_convention_is_detected():
    # Aspire says +5000, QB moved -5000: equal and opposite, so the multiplier
    # is backwards rather than the subledger being wrong.
    tie = _tie(aspire_adjustment=5000.0, qb_open=-55000.0, qb_close=-60000.0)
    assert tie.variance == -10000.0
    assert not tie.passes
    assert tie.sign_convention_suspect


def test_correcting_the_sign_resolves_it():
    tie = _tie(aspire_adjustment=5000.0, qb_open=-55000.0, qb_close=-60000.0, sign=-1)
    assert tie.variance == 0.0
    assert tie.passes
    assert not tie.sign_convention_suspect


def test_zero_activity_is_not_flagged_as_sign_problem():
    tie = _tie(aspire_adjustment=0.0, qb_open=-57916.66, qb_close=-57916.66)
    assert tie.passes
    assert not tie.sign_convention_suspect


def test_detail_gap_localises_a_non_aspire_posting():
    # Balance moved 5,000 but journal entries only explain 4,000: something
    # other than the Aspire posting touched the account.
    tie = _tie(aspire_adjustment=5000.0, qb_open=-60000.0, qb_close=-55000.0,
               je_movement=4000.0)
    assert tie.passes            # subledger still agrees with the balance
    assert tie.detail_gap == 1000.0   # but the detail does not
