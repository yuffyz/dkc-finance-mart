"""QBO entity JSON -> flat silver rows. Pure Python, no Spark, no network.

Every silver table is described here once, as an ordered list of
(column, spark type, getter). The same description produces the DDL the merge
job uses to create the Iceberg table and the row tuples it writes, so the two
cannot drift apart.

Conventions (design §4):
  XxxRef {value, name}   -> xxx_id, xxx_name
  MetaData times         -> created_at, updated_at (timestamp, UTC)
  money                  -> decimal(18,2); rates and quantities decimal(18,6)
  every table            -> audit columns, including _raw (the full record)
"""

from __future__ import annotations

import json
from datetime import date, datetime, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Callable

Getter = Callable[[dict], Any]
Column = tuple[str, str, Getter]

MONEY = "decimal(18,2)"
QTY = "decimal(18,6)"

_CENT = Decimal("0.01")
_MICRO = Decimal("0.000001")


# -- value helpers -----------------------------------------------------------

def dig(obj: Any, path: str) -> Any:
    """Follow a dotted path through dicts; None if any step is missing."""
    cur = obj
    for part in path.split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(part)
    return cur


def to_decimal(value: Any, quantum: Decimal) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value)).quantize(quantum, rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError):
        return None


def to_date(value: Any) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def to_timestamp(value: Any) -> datetime | None:
    """ISO-8601 with offset -> aware UTC datetime."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def to_bool(value: Any) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    return str(value).lower() == "true"


def to_str(value: Any) -> str | None:
    if value is None:
        return None
    return str(value)


# -- column builders -----------------------------------------------------------

def s(col: str, path: str) -> Column:
    return (col, "string", lambda r: to_str(dig(r, path)))


def money(col: str, path: str) -> Column:
    return (col, MONEY, lambda r: to_decimal(dig(r, path), _CENT))


def qty(col: str, path: str) -> Column:
    return (col, QTY, lambda r: to_decimal(dig(r, path), _MICRO))


def d(col: str, path: str) -> Column:
    return (col, "date", lambda r: to_date(dig(r, path)))


def ts(col: str, path: str) -> Column:
    return (col, "timestamp", lambda r: to_timestamp(dig(r, path)))


def b(col: str, path: str) -> Column:
    return (col, "boolean", lambda r: to_bool(dig(r, path)))


def ref(prefix: str, path: str, with_name: bool = True) -> list[Column]:
    cols = [s(f"{prefix}_id", f"{path}.value")]
    if with_name:
        cols.append(s(f"{prefix}_name", f"{path}.name"))
    return cols


def custom_field(col: str, name: str) -> Column:
    def get(r: dict) -> str | None:
        for field in r.get("CustomField") or []:
            if field.get("Name") == name:
                return to_str(field.get("StringValue"))
        return None

    return (col, "string", get)


# -- record identity -----------------------------------------------------------

def unwrap(entity: str, record: dict) -> dict:
    """RecurringTransaction rows arrive wrapped: {"JournalEntry": {...}}."""
    if entity == "RecurringTransaction" and "Id" not in record and len(record) == 1:
        inner = next(iter(record.values()))
        if isinstance(inner, dict):
            return {**inner, "_template_type": next(iter(record))}
    return record


def record_id(entity: str, record: dict) -> str:
    """Primary key of a QBO record. ExchangeRate has no Id; synthesize one."""
    record = unwrap(entity, record)
    if entity == "ExchangeRate":
        return "|".join(
            str(record.get(k) or "") for k in ("SourceCurrencyCode", "TargetCurrencyCode", "AsOfDate")
        )
    rid = record.get("Id")
    if rid is None:
        raise ValueError(f"{entity} record has no Id: keys={sorted(record)[:8]}")
    return str(rid)


def scrub(record: dict, drop_fields: tuple[str, ...]) -> dict:
    """Remove fields that must never be stored (e.g. Employee.SSN)."""
    if not drop_fields:
        return record
    return {k: v for k, v in record.items() if k not in drop_fields}


# -- table definitions ---------------------------------------------------------

AUDIT_COLUMNS: list[tuple[str, str]] = [
    ("realm_id", "string"),
    ("sync_token", "string"),
    ("is_deleted", "boolean"),
    ("deleted_at", "timestamp"),
    ("_run_id", "string"),
    ("_extracted_at", "timestamp"),
    ("_raw", "string"),
]

META = [ts("created_at", "MetaData.CreateTime"), ts("updated_at", "MetaData.LastUpdatedTime")]

TXN_CORE: list[Column] = [
    s("doc_number", "DocNumber"),
    d("txn_date", "TxnDate"),
    money("total_amt", "TotalAmt"),
    s("currency", "CurrencyRef.value"),
    s("private_note", "PrivateNote"),
]

NAMED_DIM: list[Column] = [
    s("name", "Name"),
    s("fully_qualified_name", "FullyQualifiedName"),
    b("active", "Active"),
]

# Header columns after "id" and before the audit columns.
HEADERS: dict[str, list[Column]] = {
    # transactions
    "JournalEntry": TXN_CORE + [b("adjustment", "Adjustment"), s("recur_data_id", "RecurDataRef.value")],
    "Bill": TXN_CORE + ref("vendor", "VendorRef") + ref("ap_account", "APAccountRef")
    + [d("due_date", "DueDate"), money("balance", "Balance"), s("sales_term_id", "SalesTermRef.value")],
    "BillPayment": TXN_CORE + ref("vendor", "VendorRef")
    + [s("pay_type", "PayType"), s("bank_account_id", "CheckPayment.BankAccountRef.value"),
       s("cc_account_id", "CreditCardPayment.CCAccountRef.value")],
    "Purchase": TXN_CORE + ref("account", "AccountRef")
    + [s("payment_type", "PaymentType"), s("entity_id", "EntityRef.value"),
       s("entity_name", "EntityRef.name"), s("entity_type", "EntityRef.type"), b("credit", "Credit")],
    "Invoice": TXN_CORE + ref("customer", "CustomerRef")
    + [d("due_date", "DueDate"), money("balance", "Balance"), money("total_tax", "TxnTaxDetail.TotalTax"),
       s("sales_term_id", "SalesTermRef.value"), custom_field("po_number", "P.O. Number"),
       custom_field("sales_rep", "Sales Rep"), custom_field("reference_code", "Reference Code")],
    "Payment": TXN_CORE + ref("customer", "CustomerRef")
    + [s("deposit_to_account_id", "DepositToAccountRef.value"),
       s("payment_method_id", "PaymentMethodRef.value"), money("unapplied_amt", "UnappliedAmt")],
    "Deposit": TXN_CORE + ref("deposit_to_account", "DepositToAccountRef"),
    "CreditMemo": TXN_CORE + ref("customer", "CustomerRef")
    + [money("balance", "Balance"), money("remaining_credit", "RemainingCredit"),
       money("total_tax", "TxnTaxDetail.TotalTax")],
    "SalesReceipt": TXN_CORE + ref("customer", "CustomerRef")
    + [money("balance", "Balance"), s("deposit_to_account_id", "DepositToAccountRef.value"),
       money("total_tax", "TxnTaxDetail.TotalTax")],
    "RefundReceipt": TXN_CORE + ref("customer", "CustomerRef")
    + [money("balance", "Balance"), s("deposit_to_account_id", "DepositToAccountRef.value")],
    "VendorCredit": TXN_CORE + ref("vendor", "VendorRef")
    + [s("ap_account_id", "APAccountRef.value"), money("balance", "Balance")],
    "Transfer": [d("txn_date", "TxnDate"), money("amount", "Amount"), s("currency", "CurrencyRef.value"),
                 s("private_note", "PrivateNote")]
    + ref("from_account", "FromAccountRef") + ref("to_account", "ToAccountRef"),
    "CreditCardPayment": [d("txn_date", "TxnDate"), money("amount", "Amount"),
                          s("currency", "CurrencyRef.value"), s("private_note", "PrivateNote"),
                          s("bank_account_id", "BankAccountRef.value"),
                          s("credit_card_account_id", "CreditCardAccountRef.value")],
    # dimensions
    "Account": NAMED_DIM + [s("account_type", "AccountType"), s("account_sub_type", "AccountSubType"),
                            s("classification", "Classification"), s("parent_id", "ParentRef.value"),
                            b("sub_account", "SubAccount"), money("current_balance", "CurrentBalance"),
                            money("current_balance_with_sub_accounts", "CurrentBalanceWithSubAccounts")],
    "Customer": [s("display_name", "DisplayName"), s("company_name", "CompanyName"),
                 s("fully_qualified_name", "FullyQualifiedName"), s("parent_id", "ParentRef.value"),
                 b("is_job", "Job"), b("is_project", "IsProject"), b("taxable", "Taxable"),
                 money("balance", "Balance"), money("balance_with_jobs", "BalanceWithJobs"), b("active", "Active"),
                 # PII (LF-tag pii=true in phase 4)
                 s("bill_addr_line1", "BillAddr.Line1"), s("bill_addr_city", "BillAddr.City"),
                 s("bill_addr_state", "BillAddr.CountrySubDivisionCode"),
                 s("bill_addr_postal_code", "BillAddr.PostalCode"),
                 s("primary_phone", "PrimaryPhone.FreeFormNumber"), s("primary_email", "PrimaryEmailAddr.Address")],
    "Vendor": [s("display_name", "DisplayName"), s("company_name", "CompanyName"),
               b("vendor_1099", "Vendor1099"), money("balance", "Balance"), b("active", "Active"),
               s("primary_phone", "PrimaryPhone.FreeFormNumber"), s("primary_email", "PrimaryEmailAddr.Address")],
    "Employee": [s("display_name", "DisplayName"), s("given_name", "GivenName"), s("family_name", "FamilyName"),
                 d("hired_date", "HiredDate"), d("released_date", "ReleasedDate"), b("active", "Active")],
    "Item": NAMED_DIM + [s("type", "Type"), s("description", "Description"), money("unit_price", "UnitPrice"),
                         money("purchase_cost", "PurchaseCost"), s("income_account_id", "IncomeAccountRef.value"),
                         s("expense_account_id", "ExpenseAccountRef.value"), b("taxable", "Taxable")],
    "Class": NAMED_DIM + [s("parent_id", "ParentRef.value")],
    "Department": NAMED_DIM + [s("parent_id", "ParentRef.value")],
    "Term": [s("name", "Name"), b("active", "Active"), s("type", "Type"), qty("due_days", "DueDays"),
             qty("discount_days", "DiscountDays"), qty("discount_percent", "DiscountPercent")],
    "PaymentMethod": [s("name", "Name"), s("type", "Type"), b("active", "Active")],
    "TaxAgency": [s("display_name", "DisplayName"), b("tax_tracked_on_sales", "TaxTrackedOnSales"),
                  b("tax_tracked_on_purchases", "TaxTrackedOnPurchases")],
    "TaxRate": [s("name", "Name"), s("description", "Description"), qty("rate_value", "RateValue"),
                s("agency_id", "AgencyRef.value"), b("active", "Active")],
    "TaxCode": [s("name", "Name"), s("description", "Description"), b("taxable", "Taxable"),
                b("tax_group", "TaxGroup"), b("active", "Active")],
    "ExchangeRate": [s("source_currency", "SourceCurrencyCode"), s("target_currency", "TargetCurrencyCode"),
                     d("as_of_date", "AsOfDate"), qty("rate", "Rate")],
    "Budget": [s("name", "Name"), d("start_date", "StartDate"), d("end_date", "EndDate"),
               s("budget_type", "BudgetType"), s("budget_entry_type", "BudgetEntryType"), b("active", "Active")],
    "RecurringTransaction": [s("template_type", "_template_type"), s("name", "RecurringInfo.Name"),
                             b("active", "RecurringInfo.Active"),
                             s("interval_type", "RecurringInfo.ScheduleInfo.IntervalType"),
                             d("next_date", "RecurringInfo.ScheduleInfo.NextDate")],
    "Preferences": [],
    "Attachable": [s("file_name", "FileName"), s("content_type", "ContentType"), qty("size", "Size"),
                   s("note", "Note"),
                   ("attachable_refs", "array<struct<entity_type:string,entity_id:string>>",
                    lambda r: [(to_str(dig(a, "EntityRef.type")), to_str(dig(a, "EntityRef.value")))
                               for a in (r.get("AttachableRef") or [])])],
}

LINE_COLUMNS: list[tuple[str, str]] = [
    ("txn_id", "string"),
    ("line_key", "string"),
    ("line_num", "int"),
    ("detail_type", "string"),
    ("description", "string"),
    ("amount", MONEY),
    ("posting_type", "string"),
    ("account_id", "string"),
    ("account_name", "string"),
    ("item_id", "string"),
    ("item_name", "string"),
    ("class_id", "string"),
    ("department_id", "string"),
    ("entity_id", "string"),
    ("entity_name", "string"),
    ("entity_type", "string"),
    ("billable_status", "string"),
    ("qty", QTY),
    ("unit_price", QTY),
    ("tax_code_id", "string"),
    ("check_num", "string"),
    ("linked_txn", "array<struct<txn_id:string,txn_type:string,txn_line_id:string>>"),
    ("txn_date", "date"),
    ("realm_id", "string"),
    ("is_deleted", "boolean"),
    ("_run_id", "string"),
]

DROPPED_LINE_TYPES = {"SubTotalLineDetail"}


def header_columns(entity: str) -> list[tuple[str, str]]:
    if entity not in HEADERS:
        raise KeyError(f"No flatten spec for {entity}")
    cols = [("id", "string")] + [(c, t) for c, t, _ in HEADERS[entity]] + META_COLUMNS + AUDIT_COLUMNS
    names = [c for c, _ in cols]
    dupes = {n for n in names if names.count(n) > 1}
    if dupes:
        raise ValueError(f"{entity}: duplicate columns {sorted(dupes)}")
    return cols


META_COLUMNS = [(c, t) for c, t, _ in META]


def ddl(columns: list[tuple[str, str]]) -> str:
    """Column list for CREATE TABLE and for spark.createDataFrame(schema=...)."""
    return ", ".join(f"`{c}` {t}" for c, t in columns)


# -- row builders ----------------------------------------------------------------

def header_row(entity: str, record: dict, envelope: dict, *, deleted: bool = False) -> tuple:
    """One silver header row, ordered as header_columns(entity)."""
    record = unwrap(entity, record)
    values: list[Any] = [record_id(entity, record)]
    values += [get(record) for _, _, get in HEADERS[entity]]
    values += [get(record) for _, _, get in META]
    values += [
        envelope.get("realm_id"),
        to_str(record.get("SyncToken")),
        deleted,
        to_timestamp(envelope.get("updated_at")) if deleted else None,
        envelope.get("run_id"),
        to_timestamp(envelope.get("extracted_at")),
        json.dumps(record, separators=(",", ":"), sort_keys=True),
    ]
    return tuple(values)


def line_rows(entity: str, record: dict, envelope: dict) -> list[tuple]:
    """Silver line rows for one transaction, ordered as LINE_COLUMNS."""
    record = unwrap(entity, record)
    txn_id = record_id(entity, record)
    txn_date = to_date(record.get("TxnDate"))
    rows: list[tuple] = []
    for ordinal, line in enumerate(record.get("Line") or []):
        detail_type = line.get("DetailType")
        if detail_type in DROPPED_LINE_TYPES:
            continue
        detail = line.get(detail_type) or {} if detail_type else {}
        account = detail.get("AccountRef") or detail.get("ItemAccountRef") or {}
        item = detail.get("ItemRef") or {}
        je_entity = detail.get("Entity") or {}
        entity_ref = je_entity.get("EntityRef") or detail.get("CustomerRef") or {}
        entity_type = je_entity.get("Type") or ("Customer" if detail.get("CustomerRef") else None)
        linked = [
            (to_str(lt.get("TxnId")), to_str(lt.get("TxnType")), to_str(lt.get("TxnLineId")))
            for lt in (line.get("LinkedTxn") or [])
        ]
        line_id = line.get("Id")
        rows.append((
            txn_id,
            str(line_id) if line_id is not None else f"#{ordinal}",
            line.get("LineNum") if isinstance(line.get("LineNum"), int) else None,
            detail_type,
            to_str(line.get("Description")),
            to_decimal(line.get("Amount"), _CENT),
            to_str(detail.get("PostingType")),
            to_str(account.get("value")),
            to_str(account.get("name")),
            to_str(item.get("value")),
            to_str(item.get("name")),
            to_str(dig(detail, "ClassRef.value")),
            to_str(dig(detail, "DepartmentRef.value")),
            to_str(entity_ref.get("value")),
            to_str(entity_ref.get("name")),
            to_str(entity_type),
            to_str(detail.get("BillableStatus")),
            to_decimal(detail.get("Qty"), _MICRO),
            to_decimal(detail.get("UnitPrice"), _MICRO),
            to_str(dig(detail, "TaxCodeRef.value")),
            to_str(detail.get("CheckNum")),
            linked,
            txn_date,
            envelope.get("realm_id"),
            False,
            envelope.get("run_id"),
        ))
    return rows


# -- bronze ----------------------------------------------------------------------

BRONZE_COLUMNS: list[tuple[str, str]] = [
    ("realm_id", "string"),
    ("entity", "string"),
    ("id", "string"),
    ("sync_token", "string"),
    ("updated_at", "timestamp"),
    ("op", "string"),
    ("payload", "string"),
    ("extracted_at", "timestamp"),
    ("run_id", "string"),
]


def bronze_row(envelope: dict) -> tuple:
    return (
        envelope.get("realm_id"),
        envelope.get("entity"),
        envelope.get("id"),
        envelope.get("sync_token"),
        to_timestamp(envelope.get("updated_at")),
        envelope.get("op"),
        json.dumps(envelope.get("payload"), separators=(",", ":"), sort_keys=True),
        to_timestamp(envelope.get("extracted_at")),
        envelope.get("run_id"),
    )


def envelope_order_key(envelope: dict) -> tuple:
    """Pick the newest version of a record when a run saw it twice."""
    try:
        sync = int(envelope.get("sync_token") or -1)
    except ValueError:
        sync = -1
    deleted_last = 1 if envelope.get("op") == "delete" else 0
    # Compare as UTC instants: QBO strings carry different offsets.
    when = to_timestamp(envelope.get("updated_at")) or datetime.min.replace(tzinfo=timezone.utc)
    return (when, sync, deleted_last)
