# -*- coding: utf-8 -*-
"""
Unit tests for DEMAND/SUPPLY zone integrity:
- No DEMAND zone above price / no closed-breakdown breakout-retest zone
- No double-buffered invalidation_price on TF_BR_ / TF_PB_SNR_
- M5 touch & invalidation guards on validate_m5_entry_confirmation
- ZONE_TOO_FAR precedence over AMD_COUNTER_PHASE for far zones
- Zone-anchored planned_entry on untouched ADAPTIVE_ENTRY zones
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from unittest import mock

import numpy as np
import pandas as pd

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from modules.adaptive_entry_engine import evaluate_entry_paths_for_zone
from modules.config import SL_JARAK_MAKS, _apply_loose_overrides, _build_auto_trading_config, get_auto_trading_config
from modules.execution_state import ExecutionStateManager, REASON_MAX_ACTIVE_PENDING_ORDERS, REASON_ZONE_TOO_FAR
from modules.risk_manager import compute_effective_risk_budget, evaluate_portfolio_risk_and_daily_limits
from modules.smart_monitor_report import _format_auto_exec_target_tag, format_smart_monitor_dashboard_with_meta
from modules.trade_validator import select_candidate_zones, validate_trade_candidate
from modules.trend_following import (
    build_trend_following_candidates,
    evaluate_trend_following_setup,
    validate_m5_entry_confirmation,
)
import modules.zone_scanner as zs_mod
from modules.zone_scanner import Zone, compute_structural_sl
from tests.test_adaptive_auto_trading import MockMT5, _build_m5_df_with_bearish_rejection, _make_snapshot_and_scan, _make_supply_zone


def _build_h1_breakout_df(post_closes: list[float], atr_val: float = 25.0) -> pd.DataFrame:
    """Create H1 DataFrame with a swing high at 3685.34 (idx 15) and strong bull BOS at idx 24."""
    n = 25 + len(post_closes)
    idx = pd.date_range("2026-11-28 15:00:00", periods=n, freq="1h")
    opens = np.full(n, 3678.0)
    highs = np.full(n, 3681.0)
    lows = np.full(n, 3675.0)
    closes = np.full(n, 3679.0)

    # Clear swing high at bar 15 -> 3685.34 (strictly higher than neighbors 12..18)
    highs[15] = 3685.34
    closes[15] = 3683.0
    opens[15] = 3679.0

    # Bullish BOS at bar 24: strong close above 3685.34 (>= 0.20 * atr_val)
    bos_c = 3685.34 + max(6.0, 0.30 * atr_val)
    opens[24] = 3682.0
    lows[24] = 3681.5
    closes[24] = bos_c
    highs[24] = bos_c + 1.0

    for j, c_val in enumerate(post_closes):
        k = 25 + j
        opens[k] = c_val + 0.5
        closes[k] = c_val
        highs[k] = max(opens[k], closes[k]) + 1.0
        lows[k] = min(opens[k], closes[k]) - 1.0

    return pd.DataFrame(
        {
            "Open": opens,
            "High": highs,
            "Low": lows,
            "Close": closes,
            "Volume": np.full(n, 500.0),
            "ATR14": np.full(n, atr_val),
            "EMA20": np.full(n, 3675.0),
            "EMA50": np.full(n, 3665.0),
            "RSI14": np.full(n, 58.0),
        },
        index=idx,
    )


def _build_m30_df(atr_val: float = 14.0, close_val: float = 3685.0) -> pd.DataFrame:
    idx = pd.date_range("2026-11-29 10:00:00", periods=30, freq="30min")
    return pd.DataFrame(
        {
            "Open": np.full(30, close_val - 0.5),
            "High": np.full(30, close_val + 1.5),
            "Low": np.full(30, close_val - 1.5),
            "Close": np.full(30, close_val),
            "Volume": np.full(30, 300.0),
            "ATR14": np.full(30, atr_val),
            "EMA20": np.full(30, close_val - 2.0),
            "EMA50": np.full(30, close_val - 6.0),
            "RSI14": np.full(30, 60.0),
        },
        index=idx,
    )


def _build_m5_df_custom(bars: list[tuple[float, float, float, float]], atr_val: float = 1.5) -> pd.DataFrame:
    idx = pd.date_range("2026-11-30 05:00:00", periods=len(bars), freq="5min")
    df = pd.DataFrame(
        {
            "Open": [b[0] for b in bars],
            "High": [b[1] for b in bars],
            "Low": [b[2] for b in bars],
            "Close": [b[3] for b in bars],
            "Volume": np.full(len(bars), 100.0),
            "ATR14": np.full(len(bars), atr_val),
            "EMA20": np.full(len(bars), bars[-1][3]),
            "EMA50": np.full(len(bars), bars[-1][3] - 2.0),
            "RSI14": np.full(len(bars), 55.0),
        },
        index=idx,
    )
    df.attrs["is_closed"] = True
    df.attrs["time_tz"] = "WIB"
    return df


class TestDemandZoneIntegrity(unittest.TestCase):
    def test_1_tf_br_rejects_demand_above_price_and_closed_breakdown(self):
        # H1 ATR=25 -> z_lo=3684.14, z_hi=3686.54.
        # Case A: current_price < z_lo (3680.00 < 3684.14) -> MUST NOT emit DEMAND candidate above price.
        df_h1_hold = _build_h1_breakout_df([3686.0], atr_val=25.0)
        df_m30 = _build_m30_df(atr_val=14.0, close_val=3680.0)
        df_m5 = _build_m5_df_custom([(3680.0, 3681.0, 3679.0, 3680.0)] * 30, atr_val=1.5)
        frames = {"H1": df_h1_hold, "M30": df_m30, "M5": df_m5}
        h4_info = {"bias": "BULLISH", "ok": True}
        h1_info = {"status": "ALIGNED", "ok": True}
        m30_info = {"status": "CONFIRMED", "condition": "ALIGNED", "ok": True}

        cands_below = build_trend_following_candidates(frames, h4_info, h1_info, m30_info, 3680.0)
        tf_br_below = [c for c in cands_below if str(c.get("zone_id", "")).startswith("TF_BR_H1_")]
        self.assertEqual(tf_br_below, [], f"DEMAND above price must be rejected: {tf_br_below}")

        # Case B: post-breakout H1 candle closed at 3680.0 (< z_lo=3684.14) even with huge ATR=25,
        # and current price bounced to 3685.5 -> still MUST reject because H1 already broke z_lo.
        df_h1_broken = _build_h1_breakout_df([3680.0, 3685.5], atr_val=25.0)
        frames_broken = {"H1": df_h1_broken, "M30": df_m30, "M5": df_m5}
        cands_broken = build_trend_following_candidates(frames_broken, h4_info, h1_info, m30_info, 3685.5)
        tf_br_broken = [c for c in cands_broken if str(c.get("zone_id", "")).startswith("TF_BR_H1_")]
        self.assertEqual(tf_br_broken, [], f"Closed breakdown below z_lo must be rejected: {tf_br_broken}")

    def test_2_tf_br_valid_demand_uses_clean_distal_invalidation_and_sl_within_max(self):
        df_h1 = _build_h1_breakout_df([3687.0, 3685.5], atr_val=25.0)
        df_m30 = _build_m30_df(atr_val=14.0, close_val=3685.5)
        df_m5 = _build_m5_df_custom([(3685.0, 3686.5, 3684.5, 3685.5)] * 30, atr_val=1.5)
        frames = {"H1": df_h1, "M30": df_m30, "M5": df_m5}
        h4_info = {"bias": "BULLISH", "ok": True}
        h1_info = {"status": "ALIGNED", "ok": True}
        m30_info = {"status": "CONFIRMED", "condition": "ALIGNED", "ok": True}

        cands = build_trend_following_candidates(frames, h4_info, h1_info, m30_info, 3685.5)
        tf_br = [c for c in cands if str(c.get("zone_id", "")).startswith("TF_BR_H1_")]
        self.assertTrue(tf_br, "Valid H1 TF_BR_ candidate should be produced when price >= z_lo and closes hold")
        cand = tf_br[0]
        self.assertEqual(cand["invalidation_price"], cand["price_low"])

        z_obj = Zone(
            zone_id=cand["zone_id"],
            symbol="XAUUSDc",
            timeframe=cand["timeframe"],
            zone_type="DEMAND",
            price_low=cand["price_low"],
            price_high=cand["price_high"],
            midpoint=round((cand["price_low"] + cand["price_high"]) / 2.0, 2),
            score=cand["score"],
            grade=cand["grade"],
            origin_bos={"tipe": "BOS", "arah": "bull", "origin_valid": True},
            fvg_confirmation=None,
            displacement_strength=1.5,
            freshness="FRESH",
            touch_count=0,
            liquidity_sweep_status="NONE",
            invalidation_price=cand["invalidation_price"],
            is_valid=True,
            rejection_reason="",
            atr_value=2.0,
        )
        setup_sl = compute_structural_sl(z_obj, frames, spread=0.2)
        entry_ref = round((cand["price_low"] + cand["price_high"]) / 2.0, 2)
        self.assertLess(setup_sl, cand["price_low"])
        self.assertLessEqual(abs(entry_ref - setup_sl), SL_JARAK_MAKS)

    def test_3_validate_m5_entry_confirmation_rejects_wrong_side_and_breakdown_touch(self):
        lo, hi = 3684.14, 3686.54
        cand = {
            "zone_id": "TF_BR_H1_BUY_TEST",
            "setup_type": "BREAKOUT_RETEST",
            "timeframe": "H1",
            "zone_type": "DEMAND",
            "direction": "BUY",
            "price_low": lo,
            "price_high": hi,
            "invalidation_price": lo - 1.0,
            "grade": "A",
            "score": 80.0,
        }
        base_bars = [(3688.0, 3689.0, 3687.0, 3688.0)] * 26
        df_m30 = _build_m30_df(atr_val=3.0, close_val=3685.0)
        df_h1 = _build_m30_df(atr_val=5.0, close_val=3685.0)

        # 3a) Live price < lo (even if > inval) must be rejected as INVALID
        bars_3a = base_bars + [(3685.0, 3685.2, 3683.4, 3683.6)] * 4
        res_below = validate_m5_entry_confirmation(
            cand,
            {"M5": _build_m5_df_custom(bars_3a), "M30": df_m30, "H1": df_h1},
            price=3683.6,
        )
        self.assertEqual(res_below["status"], "INVALID")

        # 3b) Candle touches zone from below / closes below lo -> must NOT count as confirmed touch
        bars_3b = base_bars + [
            (3682.5, 3684.5, 3682.0, 3683.8),  # touches lo=3684.14 with wick, closes below lo!
            (3684.0, 3686.0, 3683.9, 3684.1),  # still closes < lo
        ]
        # Set current price just above hi? No, keep price=3686.8 above zone so live lo<=price<=hi isn't triggered
        res_bd = validate_m5_entry_confirmation(
            cand,
            {"M5": _build_m5_df_custom(bars_3b), "M30": df_m30, "H1": df_h1},
            price=3686.8,
        )
        self.assertEqual(res_bd["stages"]["zone_touch"]["status"], "WAIT")

        # 3c) Valid sweep-and-reclaim candle (Low < lo, Close >= lo) -> touch MUST confirm
        bars_3c = base_bars + [
            (3685.5, 3686.0, 3683.5, 3685.2),
        ]
        res_reclaim = validate_m5_entry_confirmation(
            cand,
            {"M5": _build_m5_df_custom(bars_3c), "M30": df_m30, "H1": df_h1},
            price=3685.2,
        )
        self.assertEqual(res_reclaim["stages"]["zone_touch"]["status"], "CONFIRMED")

    def test_4_far_zone_prioritizes_zone_too_far_over_amd_counter_phase(self):
        df5 = _build_m5_df_with_bearish_rejection()
        far_supply = _make_supply_zone(score=69.0, grade="B", timeframe="H4", lo=4133.21, hi=4148.65)
        far_supply.zone_relevance = "FAR_REFERENCE"
        conf = dict(get_auto_trading_config(), EARLY_PENDING_ENABLED=True, PENDING_MAX_DISTANCE_USD=40.0)
        hold = {"reason_code": "AMD_COUNTER_PHASE", "reason": "counter phase", "relation": "COUNTER_PHASE"}

        with mock.patch("modules.adaptive_entry_engine._amd_early_pending_hold", return_value=hold):
            res_far = evaluate_entry_paths_for_zone(
                far_supply,
                {"M5": df5},
                current_price=3685.0,
                bid=3684.9,
                ask=3685.1,
                spread=0.2,
                htf_bias="BULLISH",
                h1_bias="BULLISH",
                m30_status="CONFIRMED",
                cfg=conf,
            )
            self.assertEqual(res_far["reason_code"], REASON_ZONE_TOO_FAR)
            self.assertIsNone(res_far["amd_guard"])

            in_range_supply = _make_supply_zone(score=69.0, grade="B", timeframe="H1", lo=3700.0, hi=3704.0)
            res_near = evaluate_entry_paths_for_zone(
                in_range_supply,
                {"M5": df5},
                current_price=3685.0,
                bid=3684.9,
                ask=3685.1,
                spread=0.2,
                htf_bias="BEARISH",
                h1_bias="BEARISH",
                m30_status="CONFIRMED",
                cfg=conf,
            )
            self.assertEqual(res_near["reason_code"], "AMD_COUNTER_PHASE")

    def test_5_validate_trade_candidate_keeps_zone_anchored_planned_entry_for_untouched_zone(self):
        df5 = _build_m5_df_with_bearish_rejection()
        far_supply = _make_supply_zone(score=69.0, grade="B", timeframe="H4", lo=4133.21, hi=4148.65)
        far_supply.sl_recommended = 4155.43
        far_supply.tp1_recommended = 4100.35
        far_supply.tp2_recommended = 4080.00
        snap, scan, dec = _make_snapshot_and_scan(
            far_supply, df5, bid=3682.52, ask=3682.72, h4_bias="BEARISH", h1_bias="BEARISH", m30_status="CONFIRMED"
        )
        mt5_m = MockMT5(bid=3682.52, ask=3682.72)
        with tempfile.TemporaryDirectory() as tmp:
            sm = ExecutionStateManager(state_file=os.path.join(tmp, "st.json"), auto_load=False)
            conf = dict(get_auto_trading_config(), EARLY_PENDING_ENABLED=False)
            res = validate_trade_candidate(
                zone_in=far_supply,
                mt5_api=mt5_m,
                state_mgr=sm,
                snapshot=snap,
                scan_result=scan,
                decision=dec,
                cfg=conf,
            )
        tp = res["trade_plan"]
        self.assertGreaterEqual(tp["entry"], 4133.21)
        self.assertLessEqual(tp["entry"], 4148.65)
        self.assertGreater(tp["sl"], tp["entry"])
        self.assertLess(tp["tp"], tp["entry"])

    def test_6_evaluate_trend_following_setup_drops_persisted_and_m5_invalid_candidates(self):
        df_h1 = _build_h1_breakout_df([3687.0, 3685.5], atr_val=25.0)
        df_m30 = _build_m30_df(atr_val=14.0, close_val=3685.5)
        df_m5 = _build_m5_df_custom([(3685.0, 3686.5, 3684.5, 3685.5)] * 30, atr_val=1.5)
        frames = {"H4": df_h1, "H1": df_h1, "M30": df_m30, "M5": df_m5}
        scan_stub = {
            "market_status": "OPEN",
            "data_freshness": "FRESH",
            "htf_context": {"H4": "BULLISH", "H1": "BULLISH", "m30_status": "CONFIRMED", "has_conflict": False},
            "snr_context": {"available": False, "status": "UNAVAILABLE"},
            "active_zones": [],
        }

        class _MockTracker:
            def is_zone_invalidated(self, z):
                return (True, {"reason": "SETUP_INVALID_SL_BREACHED"})

        # 6a) Persisted invalid in tracker -> candidate dropped completely
        res_trk = evaluate_trend_following_setup(
            frames, 3685.5, scan=scan_stub, tracker=_MockTracker()
        )
        self.assertIsNone(res_trk["best_candidate"])
        self.assertEqual(res_trk["candidates"], [])

        # 6b) M5 validation returns INVALID -> never returned as best_candidate
        fake_cand = {
            "zone_id": "TF_BR_H1_BUY_FAKE",
            "setup_type": "BREAKOUT_RETEST",
            "timeframe": "H1",
            "zone_type": "DEMAND",
            "direction": "BUY",
            "price_low": 3684.14,
            "price_high": 3686.54,
            "invalidation_price": 3684.14,
            "grade": "A",
            "score": 80.0,
        }
        with mock.patch("modules.trend_following.build_trend_following_candidates", return_value=[fake_cand]), \
             mock.patch("modules.trend_following.validate_m5_entry_confirmation", return_value={"status": "INVALID", "reasons": ["Harga menembus distal"], "stages": {}}), \
             mock.patch("modules.trend_following.build_strict_reversal_candidate", return_value=None):
            res_inv = evaluate_trend_following_setup(frames, 3683.0, scan=scan_stub)
        self.assertIsNone(res_inv["best_candidate"])
        self.assertEqual(res_inv["candidates"], [])
        self.assertEqual(res_inv["setup_type"], "NONE")

    def test_7_select_candidate_zones_drops_invalid_broken_rejected_and_tracker_invalidated_smc_zones(self):
        z_bad_valid = _make_supply_zone(score=90.0, is_valid=False, freshness="INVALIDATED")
        z_bad_valid.zone_id = "Z_BAD_VALID"

        z_bad_broken = _make_supply_zone(score=88.0, lo=3650.0, hi=3654.0)
        z_bad_broken.zone_id = "Z_BAD_BROKEN"
        z_bad_broken.is_broken = True

        z_bad_status = _make_supply_zone(score=86.0, lo=3660.0, hi=3664.0)
        z_bad_status.zone_id = "Z_BAD_STATUS"
        z_bad_status.status = "INVALIDATED"

        z_in_rejected = _make_supply_zone(score=85.0, lo=3670.0, hi=3674.0)
        z_in_rejected.zone_id = "Z_IN_REJECTED"

        z_tracker_inv = _make_supply_zone(score=84.0, lo=3680.0, hi=3684.0)
        z_tracker_inv.zone_id = "Z_TRK_INV"

        z_good = _make_supply_zone(score=82.0, lo=3690.0, hi=3694.0)
        z_good.zone_id = "Z_GOOD_LIVE"

        class _TrkMock:
            def is_zone_invalidated(self, z):
                zid = z.get("zone_id") if isinstance(z, dict) else getattr(z, "zone_id", "")
                return (zid == "Z_TRK_INV", {"reason": "persisted"} if zid == "Z_TRK_INV" else None)

        scan_d = {
            "symbol": "XAUUSDc",
            "current_price": 3640.0,
            "active_zones": [z_bad_valid.to_dict(), z_bad_broken.to_dict(), z_tracker_inv.to_dict(), z_good.to_dict()],
            "radar_zones": [z_bad_status.to_dict(), z_in_rejected.to_dict()],
            "rejected_zones": [{"zone_id": "Z_IN_REJECTED", "status": "INVALIDATED", "is_valid": False}],
        }
        dec_d = {"zone": z_bad_valid.to_dict(), "primary_zone": z_in_rejected.to_dict()}

        with mock.patch.object(zs_mod, "_ZONE_TRACKER", _TrkMock()):
            cands = select_candidate_zones(scan_d, dec_d)

        self.assertEqual([c["zone_id"] for c in cands], ["Z_GOOD_LIVE"])

    def test_8_pantau_dashboard_suppresses_zone_persisted_invalid_in_tracker(self):
        df5 = _build_m5_df_with_bearish_rejection()
        z_inv = _make_supply_zone(score=82.0, timeframe="H1", lo=3684.14, hi=3686.54)
        z_inv.zone_id = "TF_BR_H1_BUY_PERSISTED_INV"
        snap, scan, dec = _make_snapshot_and_scan(z_inv, df5, bid=3680.0, ask=3680.2)
        cyc = {
            "cycle": 1,
            "mode": "unified",
            "snapshot": snap,
            "snapshot_time": "2026-11-30 08:15:00 WIB",
            "smc": {
                "scan_result": scan,
                "decision": dec,
                "summary": {"h4_bias": "BULLISH", "h1_bias": "BULLISH", "m30_bias": "CONFIRMED"},
            },
            "snr": {},
            "account": {},
        }

        class _TrkMock:
            def is_zone_invalidated(self, z):
                zid = z.get("zone_id") if isinstance(z, dict) else getattr(z, "zone_id", "")
                if zid == "TF_BR_H1_BUY_PERSISTED_INV":
                    return True, {"reason": "SETUP_INVALID_SL_BREACHED"}
                return False, None

        with mock.patch.object(zs_mod, "_ZONE_TRACKER", _TrkMock()):
            dash_txt, _ = format_smart_monitor_dashboard_with_meta(cyc)

        self.assertNotIn("3684.14-3686.54", dash_txt)

    def test_9_loose_off_default_max_pending_3_and_unambiguous_snr_support_label(self):
        from types import SimpleNamespace
        from modules.config import SCANNER_MAGIC_NUMBER

        old_loose = os.environ.get("AUTO_LOOSE_MODE")
        old_max_p = os.environ.get("MAX_ACTIVE_PENDING_ORDERS")
        try:
            os.environ["AUTO_LOOSE_MODE"] = "false"
            os.environ.pop("MAX_ACTIVE_PENDING_ORDERS", None)
            cfg_strict = _apply_loose_overrides(_build_auto_trading_config())
        finally:
            if old_loose is None:
                os.environ.pop("AUTO_LOOSE_MODE", None)
            else:
                os.environ["AUTO_LOOSE_MODE"] = old_loose
            if old_max_p is None:
                os.environ.pop("MAX_ACTIVE_PENDING_ORDERS", None)
            else:
                os.environ["MAX_ACTIVE_PENDING_ORDERS"] = old_max_p

        self.assertFalse(cfg_strict["AUTO_LOOSE_MODE"])
        self.assertEqual(cfg_strict["MAX_ACTIVE_PENDING_ORDERS"], 3)

        mt5_m = MockMT5(balance=30_000_000.0, equity=30_000_000.0, bid=3680.0, ask=3680.2)
        mt5_m.orders = [
            SimpleNamespace(ticket=60001 + i, magic=SCANNER_MAGIC_NUMBER, symbol="XAUUSDc", volume_current=0.01, price_open=3650.0 - i, sl=3640.0 - i, tp=3660.0 - i)
            for i in range(3)
        ]
        with tempfile.TemporaryDirectory() as tmp:
            sm = ExecutionStateManager(state_file=os.path.join(tmp, "st.json"), auto_load=False)
            port_risk = evaluate_portfolio_risk_and_daily_limits(
                mt5_m, state_mgr=sm, symbol="XAUUSDc", cfg=cfg_strict
            )
            self.assertTrue(port_risk["max_pending_reached"])
            budget = compute_effective_risk_budget(
                "EARLY_PENDING", port_risk, cfg=cfg_strict, is_pending_order=True
            )
            self.assertFalse(budget["allowed"])
            self.assertEqual(budget["reason_code"], REASON_MAX_ACTIVE_PENDING_ORDERS)

        ev_sup = {
            "zone_id": "SNR_H1_SUP_2026-11-29T10:00:00_361598",
            "zone": {
                "zone_id": "SNR_H1_SUP_2026-11-29T10:00:00_361598",
                "source": "SNR",
                "timeframe": "H1",
                "zone_type": "DEMAND",
                "price_low": 3615.98,
                "price_high": 3625.52,
                "grade": "A",
                "score": 82.2,
            },
        }
        tag = _format_auto_exec_target_tag(ev_sup)
        self.assertEqual(tag, "[SNR] H1 SUPPORT 3615.98-3625.52 (G:A/82.2)")


if __name__ == "__main__":
    unittest.main()
