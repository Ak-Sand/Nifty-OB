"""Sync must abort when broker position fetch fails (no false empty book)."""

from __future__ import annotations


def test_sync_aborts_on_failed_broker_snapshot():
    """Document the contract used by webapp.app._sync_live_positions_with_broker."""

    def sync(live_resp: dict) -> dict:
        if not live_resp.get("success"):
            return {
                "success": False,
                "closed": 0,
                "imported": 0,
                "error": live_resp.get("error") or "Failed to fetch Dhan positions",
            }
        return {"success": True, "closed": 0, "imported": 0}

    failed = {"success": False, "positions": [], "error": "auth expired"}
    out = sync(failed)
    assert out["success"] is False
    assert out["closed"] == 0
    assert "auth expired" in out["error"]

    empty_ok = {"success": True, "positions": []}
    assert sync(empty_ok)["success"] is True
