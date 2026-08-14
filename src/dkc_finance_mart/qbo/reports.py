"""Flatten QBO report JSON.

The report endpoints return a recursive section/row tree, not records. Shape:

    {"Header": {...},
     "Columns": {"Column": [...]},
     "Rows": {"Row": [
        {"type": "Section",
         "Header":  {"ColData": [{"value": "ASSETS"}]},
         "Rows":    {"Row": [ ...nested... ]},
         "Summary": {"ColData": [{"value": "Total ..."}, {"value": "123.45"}]}},
        {"type": "Data",
         "ColData": [{"value": "Over/Under Aspire", "id": "184"},
                     {"value": "-57916.66"}]}
     ]}}

Only "Data" rows carry account balances. ColData[0] is the account (with its
QBO id when it is a real account), and the last cell is the amount for a
single-column report. Kept separate from the HTTP client so it can be tested
against fixtures with no network.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterator


@dataclass(frozen=True)
class ReportRow:
    account_id: str | None
    account_name: str
    amount: float


def _to_float(raw: str | None) -> float:
    """Report amounts arrive as strings, blank for zero, sometimes parenthesised."""
    if raw is None:
        return 0.0
    text = raw.strip().replace(",", "").replace("$", "")
    if not text:
        return 0.0
    negative = text.startswith("(") and text.endswith(")")
    if negative:
        text = text[1:-1]
    try:
        value = float(text)
    except ValueError:
        return 0.0
    return -value if negative else value


def iter_data_rows(report: dict, amount_column: int = -1) -> Iterator[ReportRow]:
    """Yield every Data row in the tree, depth first."""

    def walk(node) -> Iterator[ReportRow]:
        if isinstance(node, list):
            for item in node:
                yield from walk(item)
            return
        if not isinstance(node, dict):
            return

        col_data = node.get("ColData")
        if col_data:
            first = col_data[0] if col_data else {}
            name = (first.get("value") or "").strip()
            # Data rows are either tagged "Data" or carry NO type at all — the
            # top-level customer rows on CustomerBalance and AgedReceivables omit
            # it, and requiring the tag silently found 2 rows out of 52.
            #
            # Summary and Header blocks are never reached: the walk descends only
            # into "Rows"/"Row", so "Total Assets" style rows cannot be double
            # counted. Sections themselves carry no ColData.
            if name and node.get("type") in (None, "Data"):
                amount_cell = col_data[amount_column] if len(col_data) > 1 else {}
                yield ReportRow(
                    account_id=first.get("id"),
                    account_name=name,
                    amount=_to_float(amount_cell.get("value")),
                )

        for key in ("Rows", "Row"):
            if key in node:
                yield from walk(node[key])

    yield from walk(report.get("Rows", {}))


def row_total(report: dict, label: str) -> float:
    """Total for one report row by exact label.

    Works for any Data-row report: the label is an account name on a
    BalanceSheet, a customer name on AgedReceivables.

    Raises if the label is absent rather than returning 0.0 — a renamed account
    or customer must not read as a zero balance and quietly tie.
    """
    matches = [r for r in iter_data_rows(report) if r.account_name == label]
    if not matches:
        available = sorted({r.account_name for r in iter_data_rows(report)})
        raise KeyError(
            f"{label!r} not present in report. {len(available)} rows returned; "
            f"check config/accounts.yml against the current chart of accounts "
            f"and customer list."
        )
    # Sub-accounts can repeat a display name under different parents; sum them
    # and let the caller notice via the returned row count if that matters.
    return round(sum(r.amount for r in matches), 2)


# Kept for readability at call sites that are genuinely reading account balances.
account_balance = row_total
