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

from modules.adaptive_entry_engine import (
    evaluate_entry_paths_for_zone,
    evaluate_m5_triggers,
    evaluate_zone_touch_and_range,
)
from modules.config import SL_JARAK_MAKS, _apply_loose_overrides, _build_auto_trading_config, get_auto_trading_config
from modules.execution_journal import ExecutionJournal
from modules.execution_monitor import AutoExecutionMonitor
from modules.execution_state import (
    ExecutionStateManager,
    REASON_HTF_CONFLICT,
    REASON_MAX_ACTIVE_PENDING_ORDERS,
    REASON_PRICE_LEFT_ENTRY_RANGE,
    REASON_ZONE_TOO_FAR,
    STATE_BLOCKED,
    STATE_EXPIRED,
    STATE_ORDER_PLACED,
    make_setup_id,
)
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

        import modules.config as cfg_mod
        old_loose = os.environ.get("AUTO_LOOSE_MODE")
        old_max_p = os.environ.get("MAX_ACTIVE_PENDING_ORDERS")
        try:
            os.environ["AUTO_LOOSE_MODE"] = "false"
            os.environ.pop("MAX_ACTIVE_PENDING_ORDERS", None)
            with tempfile.TemporaryDirectory() as empty_dir, \
                 mock.patch.object(cfg_mod, "_DIR_SCRIPT", empty_dir), \
                 mock.patch.object(cfg_mod, "_ENV_PATH", os.path.join(empty_dir, ".env")):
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

    def test_10_flickering_snr_zone_blocked_until_min_stable_seconds_elapsed(self):
        # Brand-new SNR zone in snr_result["decision"]["target_zone"] must NOT bypass SNR_ZONE_MIN_STABLE_SECONDS=120
        bars = [(3655.0, 3656.0, 3654.0, 3655.0)] * 26 + [
            (3654.0, 3654.5, 3651.5, 3652.0),  # touches SNR 3646.19-3653.19
            (3652.0, 3654.2, 3651.8, 3654.0),  # displacement close inside/edge
        ]
        df5 = _build_m5_df_custom(bars, atr_val=1.5)
        snr_z = {
            "zone_id": "SNR_M30_SUP_NEW_FLICKER",
            "zone_type": "SUPPORT",
            "timeframe": "M30",
            "low": 3646.19,
            "high": 3653.19,
            "score": 78.0,
            "grade": "A",
            "lifecycle_status": "ACTIVE",
            "confirmed_time": "2026-11-30 06:30:00",
            "touch_count": 0,
        }
        snr_res = {
            "scan_result": {"symbol": "XAUUSDc", "supports": [snr_z]},
            "decision": {"target_zone": snr_z},
        }
        z_dummy = _make_supply_zone(score=0.0, is_valid=False, freshness="INVALIDATED")
        snap, scan, dec = _make_snapshot_and_scan(
            z_dummy, df5, bid=3653.0, ask=3653.1, h4_bias="BULLISH", h1_bias="BULLISH", m30_status="CONFIRMED"
        )
        scan["active_zones"] = []
        scan["radar_zones"] = []
        dec["zone"] = None
        dec["primary_zone"] = None

        with tempfile.TemporaryDirectory() as tmp:
            mt5_m = MockMT5(balance=30_000_000.0, equity=30_000_000.0, bid=3653.0, ask=3653.1)
            sm = ExecutionStateManager(state_file=os.path.join(tmp, "st.json"), auto_load=False)
            sm.authorize_account(login=mt5_m.login, server=mt5_m.server, currency="IDC", account_mode="REAL", real_confirmed=True)
            sm.set_trading_mode("FULL_AUTO", auto_trading=True)
            jrn = ExecutionJournal(journal_path=os.path.join(tmp, "jrn.csv"))
            cfg = dict(get_auto_trading_config(), SNR_ZONE_MIN_STABLE_SECONDS=120.0)
            mon = AutoExecutionMonitor(mt5_api=mt5_m, state_mgr=sm, journal=jrn, symbol="XAUUSDc", cfg=cfg, connect_fn=lambda: True)

            news_ok = {"blackout": False, "status": "READY", "age_seconds": 5.0}
            fake_mono = [1000.0]
            with mock.patch("modules.execution_monitor.time.monotonic", side_effect=lambda: fake_mono[0]):
                cyc1 = mon.run_once(snapshot=snap, scan_result=scan, decision=dec, snr_result=snr_res, news_override=news_ok)
                self.assertEqual(len(mt5_m.positions), 0)
                self.assertIsNone(cyc1["best_evaluation"])

                # Still < 120s (10s elapsed) -> still suppressed
                fake_mono[0] = 1010.0
                cyc2 = mon.run_once(snapshot=snap, scan_result=scan, decision=dec, snr_result=snr_res, news_override=news_ok)
                self.assertEqual(len(mt5_m.positions), 0)
                self.assertIsNone(cyc2["best_evaluation"])

                # After >= 120s continuous presence -> evaluated!
                fake_mono[0] = 1125.0
                cyc3 = mon.run_once(snapshot=snap, scan_result=scan, decision=dec, snr_result=snr_res, news_override=news_ok)
                self.assertIsNotNone(cyc3["best_evaluation"])
                self.assertEqual(cyc3["best_evaluation"]["zone_id"], "SNR_M30_SUP_NEW_FLICKER")

            # Existing active broker setup for an SNR zone remains locked/managed even on first monotonic call
            sm.update_setup_state(
                make_setup_id("SNR_M30_SUP_ACTIVE_LOCKED", "BUY", symbol="XAUUSDc"),
                state=STATE_ORDER_PLACED,
                reason_code="OK",
                reason_text="active",
                zone_id="SNR_M30_SUP_ACTIVE_LOCKED",
            )
            snr_locked = dict(snr_z, zone_id="SNR_M30_SUP_ACTIVE_LOCKED")
            snr_res_l = {"scan_result": {"symbol": "XAUUSDc", "supports": [snr_locked]}, "decision": {"target_zone": snr_locked}}
            with mock.patch("modules.execution_monitor.time.monotonic", return_value=2000.0):
                cyc_l = mon.run_once(snapshot=snap, scan_result=scan, decision=dec, snr_result=snr_res_l, news_override=news_ok)
            self.assertIsNotNone(cyc_l["best_evaluation"])
            self.assertEqual(cyc_l["best_evaluation"]["zone_id"], "SNR_M30_SUP_ACTIVE_LOCKED")

    def test_11_departed_touch_sets_left_entry_range_when_price_ran_away_then_pulled_back_outside(self):
        # DEMAND 3646.19-3653.19: touched at bar -3, ran away to 3657.5 (> 1.5 USD above 3653.19),
        # then pulled back to 3654.40 (just outside zone_high, live_inside=False)
        bars = [(3656.0, 3657.0, 3655.0, 3656.0)] * 25 + [
            (3654.0, 3654.5, 3652.0, 3653.5),  # touch bar (last_touch_k = -3)
            (3653.5, 3657.5, 3653.4, 3656.8),  # ran away +4.31 USD above hi=3653.19
            (3656.8, 3657.0, 3654.2, 3654.5),  # pulled back outside zone
        ]
        df5 = _build_m5_df_custom(bars, atr_val=1.5)
        z = Zone(
            zone_id="SNR_M30_SUP_DEPARTED",
            symbol="XAUUSDc",
            timeframe="M30",
            zone_type="DEMAND",
            price_low=3646.19,
            price_high=3653.19,
            midpoint=3649.69,
            score=75.0,
            grade="A",
            origin_bos={"tipe": "SNR_STRUCTURE", "arah": "bull", "origin_valid": True},
            fvg_confirmation=None,
            displacement_strength=1.5,
            freshness="FRESH",
            touch_count=0,
            liquidity_sweep_status="NONE",
            invalidation_price=3646.19,
            is_valid=True,
            rejection_reason="",
        )
        conf = dict(get_auto_trading_config(), CHASE_PRICE=False, EXECUTION_CHASE_MAX_POINTS=1.5, EXECUTION_CHASE_MAX_ATR_M5=0.35)
        touch_out = evaluate_zone_touch_and_range(z, df_m5_closed=df5, current_price=3654.40, bid=3654.30, ask=3654.50, cfg=conf)
        self.assertTrue(touch_out["touched"])
        self.assertFalse(touch_out["live_inside"])
        self.assertTrue(touch_out["left_entry_range"])
        self.assertFalse(touch_out["in_execution_range"])

        # When price genuinely re-enters inside the zone (3652.80), entry range is valid again
        touch_in = evaluate_zone_touch_and_range(z, df_m5_closed=df5, current_price=3652.80, bid=3652.70, ask=3652.90, cfg=conf)
        self.assertTrue(touch_in["live_inside"])
        self.assertFalse(touch_in["left_entry_range"])
        self.assertTrue(touch_in["in_execution_range"])

    def test_12_displacement_rejects_far_candle_and_live_price_below_open(self):
        z = Zone(
            zone_id="SNR_M30_SUP_DISP",
            symbol="XAUUSDc",
            timeframe="M30",
            zone_type="DEMAND",
            price_low=3646.19,
            price_high=3653.19,
            midpoint=3649.69,
            score=75.0,
            grade="A",
            origin_bos={"tipe": "SNR_STRUCTURE", "arah": "bull", "origin_valid": True},
            fvg_confirmation=None,
            displacement_strength=1.5,
            freshness="FRESH",
            touch_count=0,
            liquidity_sweep_status="NONE",
            invalidation_price=3646.19,
            is_valid=True,
            rejection_reason="",
        )
        # 12a) Touch happens, then a bullish displacement candle forms completely above hi + disp_tol
        # (atr5=2.0 -> disp_tol = max(1.0, 0.5*2.0) = 1.0 -> hi + disp_tol = 3654.19; candle low 3655.0 > 3654.19)
        bars_far = [(3655.0, 3656.0, 3654.5, 3655.2)] * 26 + [
            (3653.5, 3654.0, 3652.0, 3653.8),  # touch inside zone
            (3655.1, 3657.8, 3655.0, 3657.6),  # displacement far outside zone (Low 3655.0 > 3654.19)
        ]
        df_far = _build_m5_df_custom(bars_far, atr_val=2.0)
        touch_far = {"touched": True, "first_touch_k": 26, "exec_price": 3657.7}
        trig_far = evaluate_m5_triggers(z, df_m5_closed=df_far, touch_info=touch_far, cfg=get_auto_trading_config())
        self.assertFalse(trig_far["valid_displacement"])

        # 12b) Bullish displacement candle touches zone (O=3652.0, C=3656.5 > prev_high=3656.0),
        # but live price drops below O[k] (3651.5 < 3652.0)
        bars_fall = [(3655.0, 3656.0, 3654.5, 3655.2)] * 26 + [
            (3652.0, 3657.0, 3651.9, 3656.5),  # strong bull displacement touching zone & breaking prev_high
        ]
        df_fall = _build_m5_df_custom(bars_fall, atr_val=2.0)
        trig_fall = evaluate_m5_triggers(z, df_m5_closed=df_fall, touch_info={"touched": True, "first_touch_k": 26, "exec_price": 3651.5}, cfg=get_auto_trading_config())
        self.assertFalse(trig_fall["valid_displacement"])

        # Same bar with live price holding above O[k] (3656.6 >= 3652.0) -> valid displacement
        trig_hold = evaluate_m5_triggers(z, df_m5_closed=df_fall, touch_info={"touched": True, "first_touch_k": 26, "exec_price": 3656.6}, cfg=get_auto_trading_config())
        self.assertTrue(trig_hold["valid_displacement"])

    def test_13_m30_bearish_pullback_conflicts_buy_and_expired_setup_cannot_resurrect_outside_zone(self):
        bars = [(3655.0, 3656.0, 3654.0, 3655.0)] * 26 + [
            (3653.5, 3654.0, 3652.0, 3653.0),
            (3653.0, 3655.0, 3652.8, 3654.8),
        ]
        df5 = _build_m5_df_custom(bars, atr_val=1.5)
        z = Zone(
            zone_id="SNR_M30_SUP_RESURRECT",
            symbol="XAUUSDc",
            timeframe="M30",
            zone_type="DEMAND",
            price_low=3646.19,
            price_high=3653.19,
            midpoint=3649.69,
            score=75.0,
            grade="A",
            origin_bos={"tipe": "SNR_STRUCTURE", "arah": "bull", "origin_valid": True},
            fvg_confirmation=None,
            displacement_strength=1.5,
            freshness="FRESH",
            touch_count=0,
            liquidity_sweep_status="NONE",
            invalidation_price=3646.19,
            is_valid=True,
            rejection_reason="",
            sl_recommended=3644.50,
            tp1_recommended=3670.00,
        )
        conf_strict = dict(get_auto_trading_config(), AUTO_LOOSE_MODE=False, EARLY_PENDING_ENABLED=False)
        mt5_m = MockMT5(bid=3653.5, ask=3653.7)

        # 13a) H4=BULLISH, H1=BULLISH, M30=BEARISH (PULLBACK) -> BUY must be blocked with HTF_CONFLICT
        snap, scan, dec = _make_snapshot_and_scan(
            z, df5, bid=3653.5, ask=3653.7, h4_bias="BULLISH", h1_bias="BULLISH", m30_status="PULLBACK"
        )
        scan["htf_context"]["M30"] = "BEARISH"
        with tempfile.TemporaryDirectory() as tmp:
            sm = ExecutionStateManager(state_file=os.path.join(tmp, "st1.json"), auto_load=False)
            val_m30 = validate_trade_candidate(z, mt5_m, sm, snapshot=snap, scan_result=scan, decision=dec, cfg=conf_strict)
        self.assertEqual(val_m30["state"], STATE_BLOCKED)
        self.assertEqual(val_m30["reason_code"], REASON_HTF_CONFLICT)

        # 13b) M30 aligned, but setup already EXPIRED (PRICE_LEFT_ENTRY_RANGE) and live price is outside zone (3653.7 > 3653.19)
        # -> MUST NOT resurrect into market order outside zone
        snap2, scan2, dec2 = _make_snapshot_and_scan(
            z, df5, bid=3653.5, ask=3653.7, h4_bias="BULLISH", h1_bias="BULLISH", m30_status="CONFIRMED"
        )
        with tempfile.TemporaryDirectory() as tmp:
            sm2 = ExecutionStateManager(state_file=os.path.join(tmp, "st2.json"), auto_load=False)
            sid = make_setup_id(z.zone_id, "BUY", symbol="XAUUSDc")
            sm2.update_setup_state(
                sid,
                state=STATE_EXPIRED,
                reason_code=REASON_PRICE_LEFT_ENTRY_RANGE,
                reason_text="Left entry range",
                zone_id=z.zone_id,
            )
            val_res = validate_trade_candidate(z, mt5_m, sm2, snapshot=snap2, scan_result=scan2, decision=dec2, cfg=conf_strict)
        self.assertEqual(val_res["state"], STATE_BLOCKED)
        self.assertEqual(val_res["reason_code"], REASON_PRICE_LEFT_ENTRY_RANGE)
        self.assertFalse(val_res["can_execute"])

    def test_14_overnight_pending_fill_excluded_from_trades_today_and_heals_stale_count(self):
        from datetime import datetime, timezone
        from types import SimpleNamespace
        from modules.config import SCANNER_MAGIC_NUMBER
        from modules.execution_state import trading_day_start_epoch
        from modules.utils import WIB_TZ

        day_start = trading_day_start_epoch(reset_tz="WIB")
        yesterday_ts = int(day_start - 7200)   # 2h before 00:00 WIB
        today_fill_ts = int(day_start + 3600)  # 1h after 00:00 WIB
        today_order_ts = int(day_start + 5400)

        mt5_m = MockMT5(balance=14_712_767.46, equity=14_712_767.46, bid=3780.0, ask=3780.2)
        mt5_m.history_orders_get = lambda date_from=None, date_to=None: (
            SimpleNamespace(ticket=4613586379, time_setup=yesterday_ts),
            SimpleNamespace(ticket=4619999999, time_setup=today_order_ts),
        )
        mt5_m.deals = [
            # Overnight pending order from yesterday (history_orders_get) filled today + closed at loss today
            SimpleNamespace(
                ticket=4226000001, order=4613586379, position_id=4613586379,
                type=mt5_m.DEAL_TYPE_BUY, entry=mt5_m.DEAL_ENTRY_IN,
                magic=SCANNER_MAGIC_NUMBER, comment="SMC_EP_03ffd6c0eb72",
                time=today_fill_ts, profit=0.0, commission=0.0, swap=0.0, fee=0.0,
            ),
            SimpleNamespace(
                ticket=4226000002, order=4613586380, position_id=4613586379,
                type=mt5_m.DEAL_TYPE_SELL, entry=mt5_m.DEAL_ENTRY_OUT,
                magic=SCANNER_MAGIC_NUMBER, comment="sl",
                time=today_fill_ts + 600, profit=-150000.0, commission=0.0, swap=0.0, fee=0.0,
            ),
            # Overnight pending order from yesterday identified via state_mgr ORDER_PLACED history
            SimpleNamespace(
                ticket=4226000003, order=4614011411, position_id=4614011411,
                type=mt5_m.DEAL_TYPE_BUY, entry=mt5_m.DEAL_ENTRY_IN,
                magic=SCANNER_MAGIC_NUMBER, comment="SMC_EP_32dc02b68e28",
                time=today_fill_ts + 1200, profit=0.0, commission=0.0, swap=0.0, fee=0.0,
            ),
            # Order placed AND filled today -> MUST count toward trades_today
            SimpleNamespace(
                ticket=4226000004, order=4619999999, position_id=4619999999,
                type=mt5_m.DEAL_TYPE_BUY, entry=mt5_m.DEAL_ENTRY_IN,
                magic=SCANNER_MAGIC_NUMBER, comment="SMC_AD_newtoday",
                time=today_order_ts + 60, profit=0.0, commission=0.0, swap=0.0, fee=0.0,
            ),
        ]

        yest_wib_str = datetime.fromtimestamp(yesterday_ts, tz=timezone.utc).astimezone(WIB_TZ).strftime("%Y-%m-%d %H:%M:%S WIB")
        conf_strict = dict(get_auto_trading_config(), AUTO_LOOSE_MODE=False, MAX_TRADES_PER_DAY=3)

        with tempfile.TemporaryDirectory() as tmp:
            st_path = os.path.join(tmp, "state.json")
            sm = ExecutionStateManager(state_file=st_path, auto_load=False)
            sm.state["daily"]["trades_count"] = 4
            sm.state["daily"]["counted_tickets"] = []
            sm.state["setups"]["SETUP_YEST_2"] = {
                "setup_id": "SETUP_YEST_2",
                "order_ticket": 4614011411,
                "created_epoch": float(yesterday_ts),
                "history": [{"from": "EXECUTING", "to": "ORDER_PLACED", "at": yest_wib_str, "reason": "OK"}],
            }

            port = evaluate_portfolio_risk_and_daily_limits(mt5_m, state_mgr=sm, symbol="XAUUSDc", cfg=conf_strict)
            # Only the order placed today counts (1), not the 2 overnight fills; stale 4 auto-heals to 1
            self.assertEqual(port["trades_today"], 1)
            self.assertFalse(port["max_trades_reached"])
            # Realized loss from overnight position closing today MUST still count toward daily_loss
            self.assertAlmostEqual(port["realized_pnl_today"], -150000.0, places=2)
            self.assertGreater(port["daily_loss_pct"], 0.0)

            # Without authoritative history (deals empty), persisted trades_count is preserved conservatively
            mt5_empty = MockMT5(balance=14_712_767.46, equity=14_712_767.46, bid=3780.0, ask=3780.2)
            sm2 = ExecutionStateManager(state_file=os.path.join(tmp, "state2.json"), auto_load=False)
            sm2.state["daily"]["trades_count"] = 4
            sm2.state["daily"]["counted_tickets"] = ["4619001", "4619002", "4619003", "4619004"]
            port2 = evaluate_portfolio_risk_and_daily_limits(mt5_empty, state_mgr=sm2, symbol="XAUUSDc", cfg=conf_strict)
            self.assertEqual(port2["trades_today"], 4)
            self.assertTrue(port2["max_trades_reached"])

    def test_15_auto_exec_dashboard_surfaces_portfolio_blocker_over_radar(self):
        from modules.execution_monitor import _extract_portfolio_blocker
        from modules.execution_state import REASON_MAX_TRADES_PER_DAY

        conf_strict = dict(get_auto_trading_config(), AUTO_LOOSE_MODE=False, MAX_TRADES_PER_DAY=3)
        pb = _extract_portfolio_blocker(
            {"trades_today": 3, "max_trades_reached": True, "daily_loss_limit_reached": False},
            cfg=conf_strict,
        )
        self.assertIsNotNone(pb)
        self.assertEqual(pb["code"], REASON_MAX_TRADES_PER_DAY)

        cyc = {
            "symbol": "XAUUSDc",
            "snapshot": {"live": True, "bid": 3781.9, "ask": 3782.1, "current_price": 3782.0, "spread": 0.2, "frames": {}},
            "scan": {"symbol": "XAUUSDc", "bias": "BULLISH", "current_price": 3782.0, "htf_context": {"H4": "BULLISH", "H1": "BULLISH", "M30": "NETRAL"}, "zones": []},
            "decision": {"status": "WAIT", "arah": "BUY", "best_trade_plan": None},
            "auto_execution": {
                "auto_trading": True,
                "trading_mode": "FULL_AUTO",
                "portfolio_blocker": pb,
                "best_evaluation": {
                    "entry_mode": "ADAPTIVE_ENTRY",
                    "zone_quality": "STANDARD",
                    "final_lot": 0.0,
                    "target_lot": 0.0,
                    "decision": "RADAR",
                    "execution_status": "RADAR",
                    "reason_code": "WAIT_ZONE_TOUCH",
                    "zone": {
                        "zone_id": "SNR_M30_SUP_TEST",
                        "source": "SNR",
                        "timeframe": "M30",
                        "zone_type": "SUPPORT",
                        "price_low": 3766.23,
                        "price_high": 3772.55,
                        "grade": "B",
                        "score": 74.4,
                    },
                },
            },
        }
        dash_txt, _ = format_smart_monitor_dashboard_with_meta(cyc)
        self.assertIn("BLOCKED=MAX_TRADES_PER_DAY (Trades 3/3)", dash_txt)

    def test_16_trend_following_signal_status_entry_missed_defined(self):
        import modules.trend_following as tf_mod
        from modules.config import SIGNAL_STATUS_ENTRY_MISSED

        self.assertTrue(hasattr(tf_mod, "SIGNAL_STATUS_ENTRY_MISSED"))
        self.assertEqual(tf_mod.SIGNAL_STATUS_ENTRY_MISSED, SIGNAL_STATUS_ENTRY_MISSED)


if __name__ == "__main__":
    unittest.main()
