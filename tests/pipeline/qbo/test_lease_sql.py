import pytest

from dkc_finance_mart.connectors.qbo import lease
from dkc_finance_mart.pipeline import sql
from dkc_finance_mart.pipeline.qbo.flatten import LINE_COLUMNS


class CondFail(Exception):
    pass


class FakeDynamo:
    """Just enough of the DynamoDB client for the lease's conditional writes."""

    class exceptions:
        ConditionalCheckFailedException = CondFail

    def __init__(self):
        self.item = None

    def put_item(self, TableName, Item, ConditionExpression, ExpressionAttributeNames, ExpressionAttributeValues):
        now = int(ExpressionAttributeValues[":now"]["N"])
        me = ExpressionAttributeValues[":me"]["S"]
        if self.item and int(self.item["expires_at"]["N"]) >= now and self.item["holder"]["S"] != me:
            raise CondFail()
        self.item = Item

    def get_item(self, TableName, Key, ConsistentRead):
        return {"Item": self.item} if self.item else {}

    def update_item(self, TableName, Key, UpdateExpression, ConditionExpression, ExpressionAttributeValues):
        if not self.item or self.item["holder"]["S"] != ExpressionAttributeValues[":me"]["S"]:
            raise CondFail()
        self.item["expires_at"] = ExpressionAttributeValues[":exp"]

    def delete_item(self, TableName, Key, ConditionExpression, ExpressionAttributeValues):
        if not self.item or self.item["holder"]["S"] != ExpressionAttributeValues[":me"]["S"]:
            raise CondFail()
        self.item = None


class Clock:
    def __init__(self):
        self.t = 1_000_000.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


def make(ddb, clock, holder):
    return lease.ApiLease("qbo-api-lease", holder, client=ddb, clock=clock, sleep=clock.sleep,
                          ttl_seconds=1800, poll_seconds=20)


def test_second_holder_waits_then_gives_up():
    ddb, clock = FakeDynamo(), Clock()
    prod, dev = make(ddb, clock, "prod/r1"), make(ddb, clock, "dev/r9")
    assert prod.try_acquire()
    with pytest.raises(lease.LeaseBusy):
        dev.acquire(wait_seconds=60)
    assert ddb.item["holder"]["S"] == "prod/r1"


def test_expired_lease_can_be_taken_over_and_release_is_owner_only():
    ddb, clock = FakeDynamo(), Clock()
    prod, dev = make(ddb, clock, "prod/r1"), make(ddb, clock, "dev/r9")
    assert prod.try_acquire()
    clock.t += 1801
    assert dev.try_acquire()
    prod.release()  # not ours any more: logged, not raised
    assert ddb.item["holder"]["S"] == "dev/r9"


def test_hold_marks_process_and_releases():
    ddb, clock = FakeDynamo(), Clock()
    with make(ddb, clock, "prod/r1").hold(wait_seconds=0, renew=False):
        assert lease.held_here()
        assert ddb.item is not None
    assert not lease.held_here()
    assert ddb.item is None


def test_lease_enabled_only_with_aws_backend(monkeypatch):
    monkeypatch.setenv("QBO_API_LEASE_TABLE", "qbo-api-lease")
    monkeypatch.setenv("SECRET_BACKEND", "file")
    assert not lease.lease_enabled()
    monkeypatch.setenv("SECRET_BACKEND", "aws")
    assert lease.lease_enabled()
    monkeypatch.delenv("QBO_API_LEASE_TABLE")
    assert not lease.lease_enabled()


def test_sql_builders():
    t = sql.fq("qbo_silver", "bill")
    assert t == "glue_catalog.qbo_silver.bill"
    create = sql.create_table(t, [("id", "string"), ("txn_date", "date")], "years(txn_date)")
    assert "PARTITIONED BY (years(txn_date))" in create and "'format-version'='2'" in create
    assert "PARTITIONED BY (entity, days(extracted_at))" in sql.create_table(
        t, [("entity", "string")], ["entity", "days(extracted_at)"])
    assert sql.add_columns(t, {"id"}, [("id", "string"), ("new_col", "int")]) == (
        "ALTER TABLE glue_catalog.qbo_silver.bill ADD COLUMNS (`new_col` int)")
    assert sql.add_columns(t, {"ID", "TXN_DATE"}, [("id", "string"), ("txn_date", "date")]) is None
    merge = sql.merge_by_key(t, "src", ["id"], [("id", "string"), ("total_amt", "decimal(18,2)")])
    assert "ON t.`id` = s.`id`" in merge and "t.`total_amt` = s.`total_amt`" in merge
    assert "t.`id` = s.`id`," not in merge  # key not in SET list
    assert "WHEN MATCHED THEN DELETE" in sql.delete_lines_for(t + "_line", "changed")
    assert sql.overwrite(t, "src", LINE_COLUMNS[:2]) == (
        "INSERT OVERWRITE glue_catalog.qbo_silver.bill SELECT `txn_id`, `line_key` FROM src")


def test_sql_rejects_unsafe_names():
    with pytest.raises(ValueError):
        sql.fq("qbo_silver", "bill; DROP TABLE x")
    with pytest.raises(ValueError):
        sql.partition_clause("bucket(16, id)")
    with pytest.raises(ValueError):
        sql.maintenance("glue_catalog.a.b", "yesterday")
    stmts = sql.maintenance("glue_catalog.qbo_silver.bill", "2026-12-08 00:00:00")
    assert "table => 'qbo_silver.bill'" in stmts[0] and "TIMESTAMP '2026-12-08 00:00:00'" in stmts[1]
