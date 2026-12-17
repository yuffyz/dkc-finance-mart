"""QBO-specific quality SQL for the qbo-quality job (JE balance, header vs lines)."""

from __future__ import annotations


def unbalanced_journal_entries(line_target: str, tolerance: str = "0.005") -> str:
    return (
        "SELECT `txn_id`, "
        "sum(CASE WHEN `posting_type` = 'Debit' THEN `amount` ELSE 0 END) AS debits, "
        "sum(CASE WHEN `posting_type` = 'Credit' THEN `amount` ELSE 0 END) AS credits "
        f"FROM {line_target} WHERE NOT coalesce(`is_deleted`, false) GROUP BY `txn_id` "
        f"HAVING abs(debits - credits) > {tolerance}"
    )


def header_vs_lines(header_target: str, line_target: str, tolerance: str = "0.005") -> str:
    return (
        "SELECT h.`id`, h.`total_amt`, coalesce(l.total, 0) AS line_total "
        f"FROM {header_target} h LEFT JOIN ("
        f"SELECT `txn_id`, sum(`amount`) AS total FROM {line_target} "
        "WHERE NOT coalesce(`is_deleted`, false) GROUP BY `txn_id`) l ON h.`id` = l.`txn_id` "
        "WHERE NOT coalesce(h.`is_deleted`, false) "
        f"AND abs(coalesce(h.`total_amt`, 0) - coalesce(l.total, 0)) > {tolerance}"
    )
