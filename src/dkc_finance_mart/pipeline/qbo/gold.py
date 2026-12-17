"""Gold layer: Athena views over silver, applied from pipeline/qbo/gold/views/*.sql.

Views, not tables: they always show the latest merged silver data, with no job
to schedule and nothing to refresh. Each file is one CREATE OR REPLACE VIEW,
applied in file-name order (gl_detail first; later views read it).

Placeholders in the SQL, filled in by render():

  ${silver} ${gold}        database names for the environment (dev_ prefix in dev)
  ${over_under_account}    SQL string literal, config/accounts.yml accounts.over_under
  ${bank_accounts}         comma list of literals, accounts.bank
  ${ap_exclusions}         comma list of literals, exclusions.ap_subaccounts

Run by the deploy workflow after terraform apply, or by hand:

  python -m dkc_finance_mart.pipeline.qbo.gold --env prod            # apply all views
  python -m dkc_finance_mart.pipeline.qbo.gold --env dev --allow-missing   # skip views whose tables are absent
  python -m dkc_finance_mart.pipeline.qbo.gold --env prod --check    # TB tie: exit 1 on any mismatch
"""

from __future__ import annotations

import argparse
import logging
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from string import Template

import yaml

from ...connectors.config import REPO_ROOT, ConfigError

log = logging.getLogger(__name__)

VIEWS_DIR = REPO_ROOT / "pipeline" / "qbo" / "gold" / "views"
ACCOUNTS_FILE = REPO_ROOT / "config" / "accounts.yml"
REGION = "us-east-2"
_VIEW_NAME = re.compile(r"CREATE\s+OR\s+REPLACE\s+VIEW\s+\S+?\.(\w+)\s+AS", re.IGNORECASE)


@dataclass(frozen=True)
class Env:
    name: str
    silver: str
    gold: str
    workgroup: str

    @classmethod
    def of(cls, env: str) -> Env:
        if env not in {"dev", "prod"}:
            raise ConfigError(f"env must be dev or prod, got {env!r}")
        prefix = "dev_" if env == "dev" else ""
        return cls(env, f"{prefix}qbo_silver", f"{prefix}qbo_gold", f"dkc-finance-{env}")


def sql_literal(value: str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def sql_list(values: list[str]) -> str:
    if not values:
        return "NULL"          # `x IN (NULL)` matches nothing, and is valid SQL
    return ", ".join(sql_literal(v) for v in values)


def template_values(env: Env, accounts_file: Path = ACCOUNTS_FILE) -> dict[str, str]:
    raw = yaml.safe_load(Path(accounts_file).read_text()) or {}
    accounts = raw.get("accounts") or {}
    exclusions = raw.get("exclusions") or {}
    if not accounts.get("over_under"):
        raise ConfigError(f"accounts.over_under missing from {accounts_file}")
    return {
        "silver": env.silver,
        "gold": env.gold,
        "over_under_account": sql_literal(accounts["over_under"]),
        "bank_accounts": sql_list(list(accounts.get("bank") or [])),
        "ap_exclusions": sql_list(list(exclusions.get("ap_subaccounts") or [])),
    }


@dataclass(frozen=True)
class View:
    file: str
    name: str
    sql: str


def render(env: Env, views_dir: Path = VIEWS_DIR, accounts_file: Path = ACCOUNTS_FILE) -> list[View]:
    """Every view, in apply order, with placeholders filled. Unknown placeholders are errors."""
    values = template_values(env, accounts_file)
    views = []
    for path in sorted(Path(views_dir).glob("*.sql")):
        text = path.read_text()
        try:
            sql = Template(text).substitute(values)
        except (KeyError, ValueError) as exc:
            raise ConfigError(f"{path.name}: bad placeholder {exc}") from exc
        match = _VIEW_NAME.search(sql)
        if not match:
            raise ConfigError(f"{path.name}: expected exactly one CREATE OR REPLACE VIEW <db>.<name> AS")
        # Athena runs one statement per call; drop a trailing semicolon if present.
        views.append(View(path.name, match.group(1), sql.strip().rstrip(";")))
    names = [v.name for v in views]
    if len(names) != len(set(names)):
        raise ConfigError(f"duplicate view names in {views_dir}: {names}")
    return views


# -- Athena IO ---------------------------------------------------------------------


class AthenaError(RuntimeError):
    pass


def run_query(athena, sql: str, workgroup: str, poll: float = 1.0) -> str:
    qid = athena.start_query_execution(QueryString=sql, WorkGroup=workgroup)["QueryExecutionId"]
    while True:
        status = athena.get_query_execution(QueryExecutionId=qid)["QueryExecution"]["Status"]
        if status["State"] in {"SUCCEEDED", "FAILED", "CANCELLED"}:
            break
        time.sleep(poll)
    if status["State"] != "SUCCEEDED":
        raise AthenaError(f"{status['State']}: {status.get('StateChangeReason', '')}")
    return qid


def is_missing_table(exc: Exception) -> bool:
    text = str(exc)
    return "TABLE_NOT_FOUND" in text or "does not exist" in text


def apply_views(env: Env, athena=None, allow_missing: bool = False) -> tuple[list[str], list[str]]:
    """Apply every view. Returns (applied, skipped).

    allow_missing: a view whose silver tables do not exist yet is skipped with a
    warning instead of failing (dev, whose silver holds only the smoke entities).
    Views that depend on a skipped view are skipped the same way.
    """
    if athena is None:
        import boto3

        athena = boto3.client("athena", region_name=REGION)
    applied, skipped = [], []
    for view in render(env):
        log.info("Applying %s.%s (%s)", env.gold, view.name, view.file)
        try:
            run_query(athena, view.sql, env.workgroup)
        except AthenaError as exc:
            if allow_missing and is_missing_table(exc):
                log.warning("Skipped %s: %s", view.name, exc)
                skipped.append(view.name)
                continue
            raise AthenaError(f"{view.file}: {exc}") from exc
        applied.append(view.name)
    return applied, skipped


def tie_check(env: Env, athena=None) -> list[list[str]]:
    """Rows of gold.tb_tie_check (latest snapshot); empty means the mart ties to QBO."""
    if athena is None:
        import boto3

        athena = boto3.client("athena", region_name=REGION)
    qid = run_query(athena, f"SELECT * FROM {env.gold}.tb_tie_check ORDER BY abs(diff) DESC", env.workgroup)
    rows = athena.get_query_results(QueryExecutionId=qid, MaxResults=100)["ResultSet"]["Rows"]
    return [[c.get("VarCharValue", "") for c in r["Data"]] for r in rows[1:]]


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--env", required=True, choices=["dev", "prod"])
    parser.add_argument("--check", action="store_true", help="run the TB tie check instead of applying views")
    parser.add_argument("--print", dest="print_only", action="store_true", help="print rendered SQL, touch nothing")
    parser.add_argument("--allow-missing", action="store_true",
                        help="skip views whose source tables do not exist (dev)")
    args = parser.parse_args(argv)
    env = Env.of(args.env)

    if args.print_only:
        for view in render(env):
            print(f"-- {view.file}\n{view.sql};\n")
        return 0
    if args.check:
        rows = tie_check(env)
        if rows:
            print(f"TB tie FAILED: {len(rows)} account(s) differ from QBO's TrialBalance")
            for row in rows:
                print("  ", " | ".join(row))
            return 1
        print("TB tie OK: every account matches QBO's TrialBalance")
        return 0
    applied, skipped = apply_views(env, allow_missing=args.allow_missing)
    print(f"Applied {len(applied)} views to {env.gold}: {', '.join(applied) or '-'}")
    if skipped:
        print(f"Skipped {len(skipped)} (source tables missing): {', '.join(skipped)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
