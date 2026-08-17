"""The stop is one editable line: /api/set-position-risk contract."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def client(app_module, temp_db):
    # raise_server_exceptions=False keeps HTTPException detail readable in tests.
    return TestClient(app_module.app, raise_server_exceptions=False)


def _set_risk(client, position_id, **body):
    return client.post("/api/set-position-risk", json={"position_id": position_id, **body})


def test_protective_stop_below_entry_is_accepted(client, app_module, open_position):
    pos_id = open_position(entry_ltp=100.0, current_ltp=100.0)
    res = _set_risk(client, pos_id, sl=88.0)
    assert res.status_code == 200
    risk = res.json()["risk"]
    assert risk["sl"] == 88.0
    assert "trailing_sl" not in risk        # single canonical stop


def test_profit_lock_above_entry_is_allowed_with_a_live_premium(client, app_module, open_position):
    """The whole point of one line: drag it above entry to bank profit."""
    pos_id = open_position(entry_ltp=100.0, current_ltp=140.0, security_id=222222)
    app_module._record_option_tick("222222", 140.0)

    res = _set_risk(client, pos_id, sl=115.0)
    assert res.status_code == 200, res.text
    risk = res.json()["risk"]
    assert risk["sl"] == 115.0             # above entry, below premium
    assert risk["sl_source"] == "manual"
    assert risk["trail_armed"] is True


def test_stop_at_or_above_current_premium_is_rejected(client, app_module, open_position):
    pos_id = open_position(entry_ltp=100.0, current_ltp=140.0, security_id=333333)
    app_module._record_option_tick("333333", 140.0)

    res = _set_risk(client, pos_id, sl=145.0)
    assert res.status_code == 400
    assert "current premium" in res.json()["detail"]


def test_non_positive_stop_is_rejected(client, open_position):
    pos_id = open_position()
    assert _set_risk(client, pos_id, sl=0).status_code == 400
    assert _set_risk(client, pos_id, sl=-5).status_code == 400


def test_manual_stop_resets_trail_state_so_worker_cannot_overwrite_it(client, app_module, open_position):
    pos_id = open_position(entry_ltp=100.0, current_ltp=150.0, security_id=444444)
    app_module._record_option_tick("444444", 150.0)
    app_module._POSITION_RISK[pos_id] = {
        "sl": 90.0,
        "trail_high": 400.0,      # stale peak from earlier in the day
        "high_streak": 2,
        "first_step_done": True,
    }

    res = _set_risk(client, pos_id, sl=120.0)
    assert res.status_code == 200
    risk = app_module._POSITION_RISK[pos_id]
    assert risk["sl"] == 120.0
    assert risk["trail_high"] == 150.0     # re-anchored to live premium
    assert risk["high_streak"] == 0
    assert risk["first_step_done"] is False


def test_profit_lock_needs_a_price_reference(client, app_module, open_position):
    """Without any premium we cannot prove the lock is not already hit."""
    pos_id = open_position(entry_ltp=100.0, current_ltp=0.0, security_id=555555)
    res = _set_risk(client, pos_id, sl=110.0)
    assert res.status_code == 400
    assert "No live premium" in res.json()["detail"]
    # A protective stop below entry still works without a live feed.
    assert _set_risk(client, pos_id, sl=88.0).status_code == 200


def test_legacy_trailing_sl_state_migrates_into_the_canonical_stop(app_module, temp_db, tmp_path, open_position):
    pos_id = open_position()
    app_module._POSITION_RISK_FILE.write_text(
        json.dumps({str(pos_id): {"sl": 90.0, "trailing_sl": 118.0, "target": 160.0}}),
        encoding="utf-8",
    )

    app_module._load_position_risk_state()

    risk = app_module._POSITION_RISK[pos_id]
    assert risk["sl"] == 118.0             # the level the old worker exited on
    assert "trailing_sl" not in risk
    assert risk["target"] == 160.0
    assert risk["first_step_done"] is True
    # Migrated shape is persisted, not recomputed on every boot.
    assert "trailing_sl" not in app_module._POSITION_RISK_FILE.read_text(encoding="utf-8")


def test_risk_status_reports_feed_health(client, app_module, open_position):
    pos_id = open_position(security_id=666666)
    app_module._POSITION_RISK[pos_id] = {"sl": 88.0, "trail_high": 100.0}
    app_module._record_option_tick("666666", 101.0)

    body = client.get("/api/risk-status").json()
    feed = body["position_feed"][str(pos_id)]
    assert feed["ltp"] == 101.0
    assert feed["fresh"] is True
    assert feed["exit_in_flight"] is False
    assert body["trail_confirm_ticks"] == app_module._TRAIL_CONFIRM_TICKS
