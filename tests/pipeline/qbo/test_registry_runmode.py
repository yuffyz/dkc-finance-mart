import pytest

from dkc_finance_mart.connectors.config import ConfigError
from dkc_finance_mart.pipeline.qbo import flatten
from dkc_finance_mart.pipeline.qbo.registry import EntitySpec, load_registry, select
from dkc_finance_mart.pipeline.qbo.runmode import (
    BACKFILL,
    FULL,
    INCREMENTAL,
    next_watermark,
    plan_entity,
)

T0 = "2026-12-15T05:00:10.123-08:00"


def test_registry_loads_and_every_enabled_entity_has_a_flatten_spec():
    specs = load_registry()
    enabled = [s for s in specs.values() if s.enabled]
    assert len(enabled) >= 25
    for spec in enabled:
        assert spec.name in flatten.HEADERS, spec.name
        flatten.header_columns(spec.name)  # no duplicate columns


def test_registry_flags_name_lists_for_inactive_rows_and_drops_ssn():
    specs = load_registry()
    assert specs["Account"].include_inactive and specs["Customer"].include_inactive
    assert not specs["Bill"].include_inactive
    assert "SSN" in specs["Employee"].drop_fields
    assert specs["Bill"].line_table == "bill_line"
    assert specs["Account"].line_table is None


def test_select_rejects_unknown_and_disabled_names():
    specs = load_registry()
    assert [s.name for s in select(specs, ["Account", "Class"])] == ["Account", "Class"]
    with pytest.raises(ConfigError):
        select(specs, ["Nope"])
    with pytest.raises(ConfigError):
        select(specs, ["Estimate"])


def test_registry_rejects_duplicate_tables(tmp_path):
    p = tmp_path / "r.yml"
    p.write_text("entities:\n  A: {table: x}\n  B: {table: x}\n")
    with pytest.raises(ConfigError):
        load_registry(p)


BILL = EntitySpec(name="Bill", table="bill", cdc_deletes=True, lines=True)


def test_no_state_means_backfill():
    plan = plan_entity(BILL, None, requested_mode="auto", server_time=T0)
    assert plan.path == BACKFILL and plan.since is None and plan.cdc_since is None


def test_pending_status_still_backfills_after_failed_first_batch():
    plan = plan_entity(BILL, {"status": "pending"}, requested_mode="auto", server_time=T0)
    assert plan.path == BACKFILL


def test_incremental_after_first_batch_committed():
    state = {"status": "incremental", "watermark": "2026-12-14T04:45:00-08:00",
             "cdc_watermark": "2026-12-14T04:45:00-08:00"}
    plan = plan_entity(BILL, state, requested_mode="auto", server_time=T0)
    assert plan.path == INCREMENTAL
    assert plan.since == "2026-12-14T04:45:00-08:00"
    assert plan.cdc_since == "2026-12-14T04:45:00-08:00"
    assert plan.id_sweep is False


def test_requested_full_forces_backfill():
    state = {"status": "incremental", "watermark": "2026-12-14T04:45:00-08:00"}
    assert plan_entity(BILL, state, requested_mode="full", server_time=T0).path == BACKFILL


def test_registry_full_mode_always_reloads():
    spec = EntitySpec(name="TaxCode", table="tax_code", mode="full")
    assert plan_entity(spec, {"status": "incremental", "watermark": T0},
                       requested_mode="auto", server_time=T0).path == FULL


def test_stale_cdc_watermark_falls_back_to_id_sweep():
    state = {"status": "incremental", "watermark": "2026-11-01T00:00:00-08:00",
             "cdc_watermark": "2026-11-01T00:00:00-08:00"}
    plan = plan_entity(BILL, state, requested_mode="auto", server_time=T0)
    assert plan.path == INCREMENTAL and plan.cdc_since is None and plan.id_sweep is True


def test_bad_mode_rejected():
    with pytest.raises(ValueError):
        plan_entity(BILL, None, requested_mode="incremental", server_time=T0)


def test_watermark_is_server_time_minus_overlap():
    assert next_watermark(T0) == "2026-12-15T04:45:10-08:00"
