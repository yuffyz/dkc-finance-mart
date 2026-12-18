import re

import pytest

from dkc_finance_mart.connectors.config import ConfigError
from dkc_finance_mart.pipeline.qbo import gold


def test_env_names():
    assert gold.Env.of("prod") == gold.Env("prod", "qbo_silver", "qbo_gold", "dkc-finance-prod", "aspire_silver")
    assert gold.Env.of("dev") == gold.Env("dev", "dev_qbo_silver", "dev_qbo_gold", "dkc-finance-dev",
                                          "dev_aspire_silver")
    with pytest.raises(ConfigError):
        gold.Env.of("staging")


def test_repo_views_render_cleanly_in_order():
    views = gold.render(gold.Env.of("prod"))
    names = [v.name for v in views]
    # gl_detail first: everything after it reads from it.
    assert names[0] == "gl_detail"
    assert names.index("trial_balance_monthly") < names.index("over_under_monthly")
    assert {"gl_detail_recent", "tb_tie_check", "ar_open_items", "ap_open_items", "cash_activity",
            "accounts", "vendors", "customers", "bills", "invoices", "payments", "deposits"} <= set(names)
    # Aspire tie-outs come from the second folder, after the QBO views they read.
    tieouts = ["tieout_over_under_monthly", "tieout_ar_rollforward_monthly", "tieout_receipt_bill",
               "tieout_deposit", "tieout_summary_monthly", "close_inventory_holding_monthly",
               "close_exceptions", "close_checklist_monthly"]
    assert names[-len(tieouts):] == tieouts
    assert names.index("over_under_monthly") < names.index("tieout_over_under_monthly")
    for v in views:
        assert "${" not in v.sql, v.file
        assert not v.sql.endswith(";")
        assert f"VIEW qbo_gold.{v.name} AS" in v.sql
        # No view reaches into another environment's databases.
        assert "dev_qbo" not in v.sql and "dev_aspire" not in v.sql
        # Literal JSON paths survive templating ($$ -> $).
        assert "'$$" not in v.sql


def test_dev_render_uses_dev_databases():
    for v in gold.render(gold.Env.of("dev")):
        refs = set(re.findall(r"\b(\w*(?:qbo|aspire)_(?:silver|gold))\.", v.sql))
        assert refs <= {"dev_qbo_silver", "dev_qbo_gold", "dev_aspire_silver"}, (v.file, refs)


def test_accounts_config_is_substituted_as_escaped_literals(tmp_path):
    views = tmp_path / "views"
    views.mkdir()
    (views / "01_x.sql").write_text(
        "CREATE OR REPLACE VIEW ${gold}.x AS SELECT * FROM ${silver}.account "
        "WHERE name = ${over_under_account} OR name IN (${bank_accounts}) OR name IN (${ap_exclusions});")
    accounts = tmp_path / "accounts.yml"
    accounts.write_text("accounts:\n  over_under: \"O'Brien Plug\"\n  bank: [A, B]\n")
    (view,) = gold.render(gold.Env.of("prod"), views, accounts)
    assert view.name == "x"
    assert "name = 'O''Brien Plug'" in view.sql
    assert "IN ('A', 'B')" in view.sql
    assert "IN (NULL)" in view.sql          # no exclusions configured
    assert not view.sql.endswith(";")


def test_render_rejects_unknown_placeholder_and_missing_view(tmp_path):
    accounts = tmp_path / "accounts.yml"
    accounts.write_text("accounts:\n  over_under: X\n")
    views = tmp_path / "views"
    views.mkdir()
    (views / "01.sql").write_text("CREATE OR REPLACE VIEW ${gold}.x AS SELECT ${nope}")
    with pytest.raises(ConfigError, match="placeholder"):
        gold.render(gold.Env.of("prod"), views, accounts)
    (views / "01.sql").write_text("SELECT 1")
    with pytest.raises(ConfigError, match="CREATE OR REPLACE VIEW"):
        gold.render(gold.Env.of("prod"), views, accounts)


class FakeAthena:
    """Fails any statement that mentions one of `missing`."""

    def __init__(self, missing=()):
        self.missing = missing
        self.sql = {}

    def start_query_execution(self, QueryString, WorkGroup):
        qid = str(len(self.sql))
        self.sql[qid] = QueryString
        return {"QueryExecutionId": qid}

    def get_query_execution(self, QueryExecutionId):
        bad = next((m for m in self.missing if m in self.sql[QueryExecutionId]), None)
        if bad:
            return {"QueryExecution": {"Status": {"State": "FAILED",
                    "StateChangeReason": f"TABLE_NOT_FOUND: Table 'awsdatacatalog.{bad}' does not exist"}}}
        return {"QueryExecution": {"Status": {"State": "SUCCEEDED"}}}

    def get_query_results(self, QueryExecutionId, MaxResults):
        return {"ResultSet": {"Rows": [{"Data": [{"VarCharValue": "snapshot_date"}]}]}}


def test_apply_all_views():
    applied, skipped = gold.apply_views(gold.Env.of("prod"), FakeAthena())
    assert applied[0] == "gl_detail" and not skipped


def test_dev_skips_views_over_missing_tables_but_prod_fails():
    athena = FakeAthena(missing=("dev_qbo_silver.bill",))
    applied, skipped = gold.apply_views(gold.Env.of("dev"), athena, allow_missing=True)
    assert "gl_detail" in skipped and "accounts" in applied
    with pytest.raises(gold.AthenaError, match="10_gl_detail.sql"):
        gold.apply_views(gold.Env.of("prod"), FakeAthena(missing=("qbo_silver.bill",)))


def test_tie_check_returns_data_rows_only():
    assert gold.tie_check(gold.Env.of("prod"), FakeAthena()) == []
