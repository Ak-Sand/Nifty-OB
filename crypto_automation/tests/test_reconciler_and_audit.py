"""Tests for ExecutionAuditor mismatch detection, ghost auto-purge, untracked exposure & pending_actions."""

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from agents.execution_auditor import audit_spread_execution
from agents.principal import Principal
from config.settings import Settings
from dashboard.app import app
from execution.reconciler import auto_purge_ghost_spread, check_untracked_exchange_positions, reconcile_spread_with_exchange
from schemas.contracts import ActiveSpread, ExecutionAuditResult, OptionLeg, StrategyName
from storage.database import Database


def _sample_spread(*, age_seconds: float = 120.0) -> ActiveSpread:
    return ActiveSpread(
        id="spr-ghost-1",
        strategy=StrategyName.IRON_CONDOR,
        expiry="181226",
        dte_at_entry=14,
        size=1,
        entry_credit=0.45,
        max_loss=1.55,
        short_strike=63000.0,
        wing_strike=61000.0,
        spot_at_entry=66000.0,
        opened_at=datetime.now(timezone.utc) - timedelta(seconds=age_seconds),
        legs=[
            OptionLeg(product_id=1, symbol="P-BTC-61000-181226", side="buy", size=1, strike=61000.0, option_type="put", mark_price=180.0),
            OptionLeg(product_id=2, symbol="P-BTC-63000-181226", side="sell", size=1, strike=63000.0, option_type="put", mark_price=420.0),
            OptionLeg(product_id=3, symbol="C-BTC-71000-181226", side="buy", size=1, strike=71000.0, option_type="call", mark_price=190.0),
            OptionLeg(product_id=4, symbol="C-BTC-69000-181226", side="sell", size=1, strike=69000.0, option_type="call", mark_price=450.0),
        ],
    )


def test_execution_auditor_clamps_broken_legs():
    async def _run():
        s = Settings(dry_run=False, ollama_host="http://localhost:11434")
        sp = _sample_spread()

        class _BrokenClient:
            async def get_positions(self):
                # Only 2 of 4 legs exist live
                return [
                    {"product_symbol": "P-BTC-61000-181226", "size": 1},
                    {"product_symbol": "P-BTC-63000-181226", "size": -1},
                ]

            async def get_open_orders(self):
                return []

        # Even if LLM falsely claims HEDGED, deterministic clamp enforces NAKED_ALERT
        fake_llm = ExecutionAuditResult(
            verified=True,
            expected_legs=4,
            actual_live_legs=4,
            risk_status="HEDGED",
            audit_summary="looks fine",
        )
        with patch("akash_llm.client.OllamaClient.ask_json", return_value=fake_llm):
            res = await audit_spread_execution(sp, _BrokenClient(), s)

        assert res["verified"] is False
        assert res["risk_status"] == "NAKED_ALERT"
        assert res["actual_live_legs"] == 2
        assert "[CRITICAL: ORPHAN LEG DETECTED]" in res["badge"]

    asyncio.run(_run())


def test_ghost_purge_and_untracked_position_guard(tmp_path: Path):
    async def _run():
        s = Settings(dry_run=False)
        db = Database(tmp_path / "atm.db")
        await db.connect()
        sp = _sample_spread(age_seconds=90.0)
        await db.upsert_active_spread(sp.id, sp.model_dump(), "open")

        class _EmptyClient:
            async def get_positions(self):
                return []

            async def get_open_orders(self):
                return []

        recon = await reconcile_spread_with_exchange(sp, _EmptyClient(), s)
        assert recon["in_sync"] is False
        purged = await auto_purge_ghost_spread(sp, recon, db)
        assert purged is not None
        assert purged["in_sync"] is True
        assert await db.get_open_spread() is None

        # Untracked live exchange position while DB is FLAT must block new entries
        class _OrphanClient:
            async def get_positions(self):
                return [{"product_symbol": "C-BTC-69000-181226", "size": -1, "unrealized_pnl": -0.12}]

            async def get_open_orders(self):
                return []

        p = Principal(100.0)
        sync = await check_untracked_exchange_positions(db, _OrphanClient(), s, principal=p)
        assert sync["in_sync"] is False
        assert "CRITICAL: UNTRACKED EXCHANGE POSITION" in sync["mismatch_summary"]
        can, reason = p.can_enter()
        assert can is False and reason == "untracked_exchange_position"
        await db.close()

    asyncio.run(_run())


def test_pending_actions_approve_reject_and_reconcile_sync_api(tmp_path: Path):
    async def _setup():
        db = Database(tmp_path / "atm.db")
        await db.connect()
        sp = _sample_spread(age_seconds=100.0)
        await db.upsert_active_spread(sp.id, sp.model_dump(), "open")
        exp_future = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
        await db.enqueue_pending_action(
            "act-cancel-1",
            "CANCEL_ORDER",
            {"order_id": "999", "reason": "Test cancel"},
            expires_at=exp_future,
        )
        await db.enqueue_pending_action(
            "act-rej-1",
            "FLATTEN_SPREAD",
            {"reason": "Test reject"},
            expires_at=exp_future,
        )
        await db.close()

    asyncio.run(_setup())
    s = Settings(dry_run=False, dashboard_token="tok-1", delta_env="testnet")
    s_override = type("S", (), {k: getattr(s, k) for k in Settings.model_fields} | {"db_path": tmp_path / "atm.db", "rest_base": s.rest_base})()

    class _FakeDelta:
        def __init__(self, *_):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            pass

        async def cancel_order(self, oid, pid=None):
            return {"id": oid, "state": "cancelled"}

        async def get_positions(self):
            return []

        async def get_open_orders(self):
            return []

    with patch("dashboard.app.get_settings", return_value=s_override), patch("dashboard.app.DeltaClient", side_effect=_FakeDelta):
        tc = TestClient(app)
        # 1) Approve CANCEL_ORDER
        r1 = tc.post("/api/actions/act-cancel-1/approve", headers={"X-Dashboard-Token": "tok-1"})
        assert r1.status_code == 200
        assert r1.json()["status"] == "APPROVED"

        # 2) Reject FLATTEN_SPREAD
        r2 = tc.post("/api/actions/act-rej-1/reject", headers={"X-Dashboard-Token": "tok-1"})
        assert r2.status_code == 200
        assert r2.json()["status"] == "REJECTED"

        # 3) 1-tap Sync From Exchange auto-purges ghost spread
        r3 = tc.post("/api/reconcile/sync", headers={"X-Dashboard-Token": "tok-1"})
        assert r3.status_code == 200
        assert r3.json()["action"] == "purged_ghost_spread"


def test_wallet_sync_reconciles_manual_close_loss(tmp_path: Path):
    """Verify ghost purge & FLAT wallet sync capture real Delta wallet loss instead of phantom +$0.3205."""
    from execution.reconciler import sync_wallet_equity

    async def _run():
        s = Settings(dry_run=False, starting_capital=17.82)
        db = Database(tmp_path / "atm.db")
        await db.connect()
        await db.record_equity(18.1405, 0.0, note="tp_55")
        sp = _sample_spread(age_seconds=120.0)
        await db.upsert_active_spread(sp.id, sp.model_dump(), "open")

        class _WalletLossClient:
            async def get_positions(self):
                return []

            async def get_open_orders(self):
                return []

            async def get_wallet_balances(self):
                return [{"asset_symbol": "USD", "balance": "17.32837248", "available_balance": "17.32837248"}]

        p = Principal(18.1405)
        client = _WalletLossClient()
        recon = await reconcile_spread_with_exchange(sp, client, s)
        purged = await auto_purge_ghost_spread(sp, recon, db, client=client, settings=s, principal=p)
        assert purged is not None
        assert abs(purged["db_pnl"] - (-0.8121)) < 1e-4
        assert abs(p.state.equity - 17.328372) < 1e-4

        cur = await db.db.execute("SELECT payload FROM closed_trades WHERE id=?", (sp.id,))
        row = await cur.fetchone()
        import json as _j
        saved = _j.loads(row[0])
        assert abs(float(saved["pnl"]) - (-0.8121)) < 1e-4

        # Second scenario: trade was already closed at 0.0 -> sync_wallet_equity backfills it cleanly
        await db.upsert_active_spread(sp.id, sp.model_dump(), "open")
        await db.close_spread({**saved, "pnl": 0.0, "exit_reason": "reconciled_no_exchange_position"})
        await db.record_equity(18.1405, 0.0, note="reset")
        res = await sync_wallet_equity(db, client, s, principal=p)
        assert res is not None and res["changed"] is True
        cur2 = await db.db.execute("SELECT payload FROM closed_trades WHERE id=?", (sp.id,))
        saved2 = _j.loads((await cur2.fetchone())[0])
        assert abs(float(saved2["pnl"]) - (-0.8121)) < 1e-4
        await db.close()

    asyncio.run(_run())
