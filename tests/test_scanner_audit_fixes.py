# -*- coding: utf-8 -*-
"""
tests/test_scanner_audit_fixes.py
Unit & integration tests untuk seluruh perbaikan hasil audit scanner (8 komponen).
100% terisolasi menggunakan MockMT5 — tidak pernah menyentuh akun atau order MT5 live.
"""
from __future__ import annotations

import csv
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import numpy as np
import pandas as pd

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from modules.adaptive_entry_engine import (
    compute_midzone_scalp_levels,
    compute_setup_sl_tp_levels,
    evaluate_entry_paths_for_zone,
    validate_tp_against_structure,
)
from modules.analisis_teknikal import deteksi_institusi_dan_ranging
from modules.config import SCANNER_MAGIC_NUMBER, get_auto_trading_config
from modules.dynamic_lot_manager import select_target_lot
from modules.execution_journal import ExecutionJournal
from modules.execution_monitor import AutoExecutionMonitor, _extract_portfolio_blocker
from modules.execution_state import (
    ExecutionStateManager,
    REASON_PRICE_LEFT_ENTRY_RANGE,
    REASON_UNPROTECTED_POSITION_NO_SL,
    STATE_POSITION_ACTIVE,
)
from modules.mt5_conn import tambah_indikator
from modules.orderflow_proxy import format_orderflow_summary
from modules.probability_engine import format_probability_summary
from modules.risk_manager import compute_effective_risk_budget, evaluate_portfolio_risk_and_daily_limits
from modules.smart_monitor_report import format_smart_monitor_dashboard, format_smart_monitor_report
from modules.us_news_radar import _score_and_classify_article, news_risk
from modules.utils import (
    _ACTIVE_TRADE_PLAN_FOCUS,
    build_shared_trade_plan,
    evaluate_trade_plan_lifecycle,
    resolve_trade_plan_focus,
)
from modules.zone_scanner import Zone
from tests.test_adaptive_auto_trading import MockMT5


def _make_m5_df(rows: int = 40, base_price: float = 3770.0) -> pd.DataFrame:
    idx = pd.date_range("2026-12-09 05:00:00", periods=rows, freq="5min")
    c = np.linspace(base_price - 2.0, base_price, rows)
    df = pd.DataFrame(
        {
            "Open": c - 0.3,
            "High": c + 0.6,
            "Low": c - 0.7,
            "Close": c,
            "Volume": np.full(rows, 250.0),
        },
        index=idx,
    )
    return tambah_indikator(df)


class TestScannerAuditFixes(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.state_file = os.path.join(self.tmpdir.name, "state_auto.json")
        self.journal_file = os.path.join(self.tmpdir.name, "journal_auto.csv")

    def tearDown(self):
        self.tmpdir.cleanup()

    # 1. SL Buffer ATR + Asia High liquidity protection
    def test_01_midzone_sl_buffer_atr_and_asia_high_liquidity(self):
        cfg = {
            **get_auto_trading_config(),
            "CONFLICT_MIDZONE_SL_BUFFER": 1.50,
            "CONFLICT_MIDZONE_SL_ATR_MULT": 0.15,
            "CONFLICT_MIDZONE_LIQ_BUFFER": 1.50,
            "SL_JARAK_MAKS": 15.0,
            "MIN_RR": 1.0,
            "TP1_RR": 1.5,
            "VALIDATE_TP_AGAINST_STRUCTURE": False,
        }
        zone_asia = {
            "zone_id": "SNR_M30_RES_ASIA",
            "zone_type": "SUPPLY",
            "timeframe": "M30",
            "price_low": 3781.28,
            "price_high": 3784.57,
            "score": 82.4,
            "grade": "A",
            "invalidation_price": 3784.57,
            "ref_atr": 12.93,
        }
        lvls = compute_midzone_scalp_levels(
            zone_asia,
            spread=0.20,
            cfg=cfg,
            atr=12.93,
            liquidity_levels={"asia_high": 3785.00},
        )
        self.assertTrue(lvls["valid"], msg=str(lvls))
        self.assertGreaterEqual(lvls["buffer"], 1.94)
        # Harus melindungi di atas Asia High (3785.00 + >= 1.94), bukan hanya +0.60 dari 3784.57
        self.assertGreaterEqual(lvls["sl"], 3786.90)

        # Kompatibilitas mundur: bila config eksplisit 0.60 dan atr=0 tanpa liquidity_levels
        cfg_legacy = {**cfg, "CONFLICT_MIDZONE_SL_BUFFER": 0.60, "TP1_RR": 1.0}
        z_leg = {
            "zone_id": "SNR_M30_LEG",
            "zone_type": "SUPPLY",
            "timeframe": "M30",
            "price_low": 3625.18,
            "price_high": 3632.18,
            "score": 71.8,
            "grade": "B",
            "invalidation_price": 3632.18,
        }
        lvls_leg = compute_midzone_scalp_levels(z_leg, spread=0.20, cfg=cfg_legacy)
        self.assertTrue(lvls_leg["valid"])
        self.assertAlmostEqual(lvls_leg["sl"], 3632.78, places=2)

    # 2. Take Profit validated against opposing structure + TP2 populated
    def test_02_tp_validated_against_structure_and_tp2_populated(self):
        # Kasus A: penghalang SNR support di 3774.00 memangkas TP1 FIXED_RR 3772.00 tapi RR bersih >= 1.0 -> clamp ke 3774.30 & TP2=3772.00
        snr_ctx = {
            "supports": [
                {"zone_id": "SNR_SUP_1", "low": 3772.50, "high": 3774.00, "grade": "A", "score": 84.0, "lifecycle_status": "ACTIVE"},
                {"zone_id": "SNR_SUP_2", "low": 3765.00, "high": 3767.00, "grade": "B", "score": 75.0, "lifecycle_status": "ACTIVE"},
            ],
            "resistances": [],
        }
        v_clamp = validate_tp_against_structure(
            direction="SELL",
            entry_price=3780.00,
            sl_price=3785.00,
            tp1=3772.00,
            tp2=0.0,
            snr_context=snr_ctx,
            atr=4.0,
            min_rr=1.0,
        )
        self.assertFalse(v_clamp["barrier_blocked"])
        self.assertAlmostEqual(v_clamp["tp1"], 3774.30, places=2)
        self.assertEqual(v_clamp["tp_source"], "STRUCTURAL_CLAMPED")
        self.assertAlmostEqual(v_clamp["tp2"], 3772.00, places=2)

        # Kasus B: penghalang terlalu dekat (3778.00 -> clean RR = 0.34 < 1.0) -> blocked
        snr_near = {
            "supports": [
                {"zone_id": "SNR_SUP_NEAR", "low": 3777.00, "high": 3778.00, "grade": "A", "score": 85.0, "lifecycle_status": "ACTIVE"},
            ],
            "resistances": [],
        }
        v_blk = validate_tp_against_structure(
            direction="SELL",
            entry_price=3780.00,
            sl_price=3785.00,
            tp1=3772.00,
            snr_context=snr_near,
            atr=4.0,
            min_rr=1.0,
        )
        self.assertTrue(v_blk["barrier_blocked"])

        # Kasus C: compute_setup_sl_tp_levels dengan FORCE_FIXED_TP1=True tetap isi TP2 struktural
        z_sup = Zone(
            zone_id="Z_SUP_STRUCT",
            symbol="XAUUSDc",
            timeframe="M30",
            zone_type="SUPPLY",
            price_low=3780.0,
            price_high=3783.0,
            midpoint=3781.5,
            score=82.0,
            grade="A",
            origin_bos={"tipe": "BOS", "arah": "bear"},
            fvg_confirmation=None,
            displacement_strength=1.5,
            freshness="FRESH",
            touch_count=0,
            liquidity_sweep_status="NONE",
            invalidation_price=3783.0,
            is_valid=True,
            rejection_reason="",
            sl_recommended=3785.0,
        )
        lvls = compute_setup_sl_tp_levels(
            z_sup,
            entry_price=3780.0,
            frames={},
            snr_context=snr_ctx,
            cfg={**get_auto_trading_config(), "TP1_MODE": "FIXED_RR", "TP1_RR": 1.0, "FORCE_FIXED_TP1": True, "MIN_RR": 1.0, "VALIDATE_TP_AGAINST_STRUCTURE": True},
        )
        self.assertAlmostEqual(lvls["tp1"], 3776.0, places=2)
        self.assertAlmostEqual(lvls["tp2"], 3774.30, places=2)

    # 3. FOMC News Risk HIGH within 24h & Fed decision headline HIGH
    def test_03_fomc_news_risk_high_within_24h_and_headline(self):
        now = datetime(2026, 12, 9, 9, 0, tzinfo=timezone.utc)
        st_fomc = {
            "status": "READY",
            "events": [
                {
                    "id": "FOMC_STATEMENT|2026-12-09",
                    "key": "FOMC_STATEMENT",
                    "event_type": "FOMC_STATEMENT",
                    "name": "US FOMC Statement (SEP)",
                    "impact": "HIGH",
                    "dt_utc": (now + timedelta(hours=10)).isoformat(),
                    "verification": "VERIFIED",
                }
            ],
        }
        self.assertEqual(news_risk(st_fomc, now=now), "HIGH")

        # Non-FOMC HIGH event 10 jam ke depan tetap MEDIUM
        st_cpi = {
            "status": "READY",
            "events": [
                {
                    "id": "CPI|2026-12-10",
                    "key": "CPI",
                    "event_type": "CPI",
                    "name": "US CPI (YoY)",
                    "impact": "HIGH",
                    "dt_utc": (now + timedelta(hours=10)).isoformat(),
                    "verification": "VERIFIED",
                }
            ],
        }
        self.assertEqual(news_risk(st_cpi, now=now), "MEDIUM")

        art = {
            "headline": "Gold hangs near weekly low as traders await Fed policy decision",
            "summary": "US Dollar rises ahead of Federal Reserve policy decision.",
            "credibility_tier": 2,
            "integrity_status": "VERIFIED",
        }
        cls = _score_and_classify_article(art)
        self.assertIsNotNone(cls)
        self.assertEqual(cls["impact_level"], "HIGH")

    # 4. Lightweight reconciliation fetches deals & probability summary shows n/min_cal
    def test_04_lightweight_reconciliation_fetches_deals_and_prob_label(self):
        mt5 = MockMT5(
            trade_mode=MockMT5.ACCOUNT_TRADE_MODE_REAL,
            currency="IDC",
            balance=15_000_000.0,
            bid=3770.0,
            ask=3770.2,
        )
        sm = ExecutionStateManager(state_file=self.state_file, auto_load=False)
        sm.authorize_account(login=mt5.login, server=mt5.server, currency="IDC", account_mode="REAL", real_confirmed=True)
        jrn = ExecutionJournal(journal_path=self.journal_file)
        cfg = {**get_auto_trading_config(), "MONITOR_INTERVAL_SECONDS": 1.0}
        mon = AutoExecutionMonitor(mt5_api=mt5, state_mgr=sm, journal=jrn, symbol="XAUUSDc", cfg=cfg, connect_fn=lambda: True)

        # Siklus 1: posisi aktif 50001 terdaftar di state & MT5
        pos_open = SimpleNamespace(
            ticket=50001, symbol="XAUUSDc", type=MockMT5.ORDER_TYPE_SELL, volume=0.01,
            price_open=3780.0, sl=3786.0, tp=3771.0, magic=int(cfg["SCANNER_MAGIC_NUMBER"]), comment="SMC_AD_TEST1",
        )
        sm.update_setup_state(
            "SETUP_XAUUSDC_SELL_TEST1",
            STATE_POSITION_ACTIVE,
            reason_code="OK",
            symbol="XAUUSDc",
            direction="SELL",
            entry_mode="ADAPTIVE_ENTRY",
            zone_id="SNR_M30_RES_TEST",
            zone_timeframe="M30",
            zone_score=82.0,
            position_ticket=50001,
            actual_entry=3780.0,
            actual_lot=0.01,
            sl=3786.0,
            tp=3771.0,
        )
        mt5.positions = [pos_open]
        mon.reconcile_now()

        # Posisi ditutup TP di broker (tidak ada lagi di positions_get, ada deal OUT profit +450000 reason=5)
        mt5.positions = []
        mt5.deals = [
            SimpleNamespace(
                ticket=90001, position_id=50001, entry=MockMT5.DEAL_ENTRY_OUT,
                profit=450000.0, commission=0.0, swap=0.0, fee=0.0, reason=5,
            )
        ]
        df_m5 = _make_m5_df()
        snap = {"symbol": "XAUUSDc", "bid": 3770.0, "ask": 3770.2, "mid": 3770.1, "current_price": 3770.1, "spread": 0.2, "market_status": "OPEN", "data_freshness": "FRESH", "tick_age": 0.5, "frames": {"M5": df_m5}}
        scan = {"symbol": "XAUUSDc", "current_price": 3770.1, "bid": 3770.0, "ask": 3770.2, "spread": 0.2, "market_status": "OPEN", "data_freshness": "FRESH", "htf_bias": "BEARISH", "h1_structure": "BEARISH", "m30_status": "CONFIRMED", "active_zones": [], "radar_zones": []}
        mon.run_once(snapshot=snap, scan_result=scan, decision={}, news_override={"status": "READY", "blackout": False})

        with open(self.journal_file, "r", encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
        closed_rows = [r for r in rows if r.get("event_type") == "POSITION_CLOSED"]
        self.assertEqual(len(closed_rows), 1)
        self.assertEqual(closed_rows[0]["exit_reason"], "TP_HIT")
        self.assertAlmostEqual(float(closed_rows[0]["realized_pnl"]), 450000.0, places=2)

        # Probability summary menampilkan n=7/20 [LOW:LOW_SAMPLE]
        prob_txt = format_probability_summary({
            "available": True, "p_win": 0.42, "p_breakeven": 0.44, "ev_r": -0.05,
            "edge_pct": -2.0, "sample_size": 7, "min_calibrated_samples": 20,
            "is_calibrated": False, "confidence": "LOW",
        })
        self.assertIn("n=7/20 [LOW:LOW_SAMPLE]", prob_txt)

    # 5. Auto Exec aligns target with best_trade_plan when all candidates share BLOCKED state
    def test_05_auto_exec_aligns_target_with_best_trade_plan(self):
        mt5 = MockMT5(
            trade_mode=MockMT5.ACCOUNT_TRADE_MODE_REAL,
            currency="IDC",
            balance=15_000_000.0,
            bid=3772.0,
            ask=3772.2,
        )
        sm = ExecutionStateManager(state_file=self.state_file, auto_load=False)
        sm.authorize_account(login=mt5.login, server=mt5.server, currency="IDC", account_mode="REAL", real_confirmed=True)
        sm.state.setdefault("daily", {})["trades_count"] = 4  # Trigger MAX_TRADES_PER_DAY -> semua BLOCKED
        jrn = ExecutionJournal(journal_path=self.journal_file)
        cfg = {
            **get_auto_trading_config(),
            "MAX_TRADES_PER_DAY": 3,
            "SNR_ZONE_MIN_STABLE_SECONDS": 0.0,
            "CONFLICT_MIDZONE_LIMIT_ENABLED": True,
        }
        mon = AutoExecutionMonitor(mt5_api=mt5, state_mgr=sm, journal=jrn, symbol="XAUUSDc", cfg=cfg, connect_fn=lambda: True)

        df_m5 = _make_m5_df()
        snap = {"symbol": "XAUUSDc", "bid": 3772.0, "ask": 3772.2, "mid": 3772.1, "current_price": 3772.1, "spread": 0.2, "market_status": "OPEN", "data_freshness": "FRESH", "tick_age": 0.5, "frames": {"M5": df_m5}}
        scan = {"symbol": "XAUUSDc", "current_price": 3772.1, "bid": 3772.0, "ask": 3772.2, "spread": 0.2, "market_status": "OPEN", "data_freshness": "FRESH", "htf_bias": "NETRAL", "h1_structure": "BEARISH", "m30_status": "CONFLICT", "htf_context": {"H4": "NETRAL", "H1": "BEARISH", "m30_status": "CONFLICT", "has_conflict": True}, "active_zones": [], "radar_zones": []}
        snr_res = {
            "scan_result": {
                "symbol": "XAUUSDc",
                "ranked_zones": {
                    "active_supports": [{
                        "zone_id": "SNR_H1_SUP_BUY",
                        "timeframe": "H1",
                        "zone_type": "SUPPORT",
                        "low": 3736.34,
                        "high": 3744.32,
                        "score": 86.65,
                        "grade": "A",
                        "freshness": "FRESH",
                        "touch_count": 0,
                        "invalidation_price": 3736.34,
                        "is_active": True,
                    }],
                    "active_resistances": [{
                        "zone_id": "SNR_M30_RES_SELL",
                        "timeframe": "M30",
                        "zone_type": "RESISTANCE",
                        "low": 3781.28,
                        "high": 3784.57,
                        "score": 82.40,
                        "grade": "A",
                        "freshness": "FRESH",
                        "touch_count": 0,
                        "invalidation_price": 3784.57,
                        "is_active": True,
                    }],
                },
            },
            "decision": {"signal": "WAIT"},
        }
        dec = {
            "best_trade_plan": {
                "source": "SNR",
                "zone_id": "SNR_M30_RES_SELL",
                "direction": "SELL",
                "status": "READY",
            }
        }
        cyc = mon.run_once(snapshot=snap, scan_result=scan, decision=dec, snr_result=snr_res, news_override={"status": "READY", "blackout": False})
        self.assertIsNotNone(cyc["best_evaluation"])
        self.assertEqual(cyc["best_evaluation"]["zone_id"], "SNR_M30_RES_SELL")
        self.assertEqual(cyc["best_evaluation"]["trade_plan"]["direction"], "SELL")

    # 6 & 8. Entry Status vs Trade Plan consistency + Risk Status not AMAN on limits/news/DD
    def test_06_08_dashboard_entry_status_and_risk_status_consistency(self):
        lc = evaluate_trade_plan_lifecycle(
            direction="SELL",
            lo=3781.28,
            hi=3784.57,
            planned_entry=3782.93,
            setup_sl=3786.90,
            struct_inv=3784.57,
            tp1=3777.00,
            tp2=3771.00,
            live_price=3772.71,
            early_pending_ready=True,
            is_midzone_limit=True,
        )
        self.assertEqual(lc["status"], "READY")
        self.assertEqual(lc["setup_status"], "PENDING_READY")

        base_cycle = {
            "cycle": 1,
            "snapshot_time": "2026-12-09 15:42:15 WIB",
            "news_summary": "NEWS RISK : HIGH | NEXT EVENT : FOMC Statement (02:00 WIB, T-10h)",
            "snapshot": {
                "symbol": "XAUUSDc",
                "market_status": "OPEN",
                "data_freshness": "FRESH",
                "current_price": 3772.71,
                "bid": 3772.61,
                "ask": 3772.81,
                "spread": 0.20,
                "live": True,
                "data_ok": True,
            },
            "account": {
                "connected": True,
                "currency": "IDC",
                "open_positions": 0,
                "pending_orders": 0,
                "position_without_sl": 0,
                "pending_without_sl": 0,
                "floating_pnl": 0.0,
            },
            "smc": {
                "scan_result": {
                    "current_price": 3772.71,
                    "htf_context": {"H4": "NETRAL", "H1": "BEARISH", "m30_status": "CONFLICT", "has_conflict": True},
                },
                "decision": {
                    "signal": "WAIT",
                    "entry_signal": "WAIT",
                    "reason": "HTF_CONFLICT",
                    "trigger": "UNCONFIRMED",
                    "htf_conflict": True,
                    "best_trade_plan": {
                        "source": "SNR",
                        "zone_id": "SNR_M30_RES_2026",
                        "timeframe": "M30",
                        "zone_type": "RESISTANCE",
                        "direction": "SELL",
                        "grade": "A",
                        "score": 82.4,
                        "zone_low": 3781.28,
                        "zone_high": 3784.57,
                        "planned_entry": 3782.93,
                        "entry": 3782.93,
                        "setup_sl": 3786.90,
                        "sl": 3786.90,
                        "struct_inv": 3784.57,
                        "tp1": 3777.00,
                        "tp2": 0.0,
                        "rr1": 1.49,
                        "planned_rr1": 1.49,
                        "status": "READY",
                        "setup_status": "PENDING_READY",
                        "zone_status": "ACTIVE",
                        "entry_method": "PENDING_LIMIT",
                        "is_midzone_limit": True,
                    },
                },
            },
            "auto_execution": {
                "auto_trading": False,
                "trading_mode": "SCANNER_ONLY",
                "portfolio_risk": {
                    "daily_loss_pct": 2.52,
                    "max_daily_loss_pct": 5.0,
                    "trades_today": 4,
                    "daily_loss_limit_reached": False,
                    "max_trades_reached": True,
                },
                "portfolio_blocker": {
                    "code": "MAX_TRADES_PER_DAY",
                    "text": "Batas maksimal transaksi harian tercapai (4 / 3)",
                },
                "best_evaluation": {
                    "decision": "BLOCKED",
                    "reason_code": "MAX_TRADES_PER_DAY",
                    "execution_status": "BLOCKED",
                    "entry_mode": "EARLY_PENDING",
                    "zone_quality": "MEDIUM",
                    "target_lot": 0.01,
                    "final_lot": 0.0,
                    "trade_plan": {"direction": "SELL", "zone_timeframe": "M30"},
                },
            },
        }
        from unittest.mock import patch
        import modules.utils as _u_mod
        saved_focus = dict(_u_mod._ACTIVE_TRADE_PLAN_FOCUS)
        saved_prev = dict(_u_mod._PREVIOUS_TRADE_PLANS)
        _u_mod._ACTIVE_TRADE_PLAN_FOCUS.pop("UNIFIED", None)
        _u_mod._PREVIOUS_TRADE_PLANS.pop("UNIFIED", None)
        try:
            with patch.object(_u_mod, "_load_trade_plan_state_once", return_value=None), patch.object(_u_mod, "_save_trade_plan_state", return_value=None):
                dash = format_smart_monitor_dashboard(base_cycle)
                rep = format_smart_monitor_report(base_cycle)
                for out_txt in (dash, rep):
                    self.assertNotIn("AMAN |", out_txt)
                    self.assertIn("RISK BLOCKED:", out_txt)
                    self.assertIn("MAX_TRADES_PER_DAY", out_txt)
                    self.assertIn("EXEC_BLOCKED:MAX_TRADES_PER_DAY", out_txt)

                # Tanpa portfolio blocker, tetapi ada limit plan READY -> tampilkan LIMIT READY di ENTRY STATUS & WASPADA untuk News/DD
                cyc_unblk = dict(base_cycle)
                cyc_unblk["auto_execution"] = {
                    "auto_trading": False,
                    "trading_mode": "SCANNER_ONLY",
                    "portfolio_risk": {"daily_loss_pct": 2.52, "max_daily_loss_pct": 5.0, "trades_today": 1},
                    "portfolio_blocker": None,
                    "best_evaluation": base_cycle["auto_execution"]["best_evaluation"],
                }
                dash2 = format_smart_monitor_dashboard(cyc_unblk)
                self.assertIn("NO MARKET ENTRY", dash2)
                self.assertIn("LIMIT READY @ 3782.93", dash2)
                self.assertIn("WASPADA (", dash2)
                self.assertIn("NEWS:HIGH", dash2)
                self.assertIn("DailyDD:-2.52%", dash2)
        finally:
            _u_mod._ACTIVE_TRADE_PLAN_FOCUS.clear()
            _u_mod._ACTIVE_TRADE_PLAN_FOCUS.update(saved_focus)
            _u_mod._PREVIOUS_TRADE_PLANS.clear()
            _u_mod._PREVIOUS_TRADE_PLANS.update(saved_prev)

    # 7. Order Flow OHLC labeled as Proxy
    def test_07_orderflow_ohlc_labeled_proxy(self):
        s = format_orderflow_summary({
            "available": True,
            "data_source": "OHLC_PROXY",
            "bias": "NEUTRAL",
            "state_label": "BALANCED",
            "volume_profile": {"poc": 3770.0, "relation": "INSIDE_VALUE"},
        })
        self.assertIn("(OHLC_PROXY)", s)
        df = _make_m5_df(rows=30)
        res = deteksi_institusi_dan_ranging(df, df["ATR14"].values)
        self.assertIn("OHLC Proxy", str(res))

    # 8. Pending lot 0.02 + Midzone live_inside fall-through + Far stale focus release
    def test_08_pending_lot_002_midzone_fallthrough_and_far_focus_release(self):
        cfg_lot = {
            **get_auto_trading_config(),
            "LOT_STANDARD": 0.02,
            "EARLY_PENDING_MAX_LOT": 0.02,
            "MAX_LOT": 0.03,
        }
        z_ep = {
            "zone_id": "Z_EP_002",
            "zone_type": "DEMAND",
            "timeframe": "H1",
            "score": 80.0,
            "is_valid": True,
            "is_broken": False,
            "status": "ACTIVE",
        }
        self.assertEqual(select_target_lot(z_ep, "EARLY_PENDING", cfg=cfg_lot), 0.02)

        # Midzone: harga sedang di dalam zona melewati titik tengah (3725.13) -> jangan return PRICE_LEFT_ENTRY_RANGE saat live_inside
        z_mz = Zone(
            zone_id="SNR_H4_SUP_MZ_FALL",
            symbol="XAUUSDc",
            timeframe="H4",
            zone_type="DEMAND",
            price_low=3720.0,
            price_high=3730.0,
            midpoint=3725.0,
            score=76.6,
            grade="B",
            origin_bos={"tipe": "SNR_STRUCTURE", "arah": "bull"},
            fvg_confirmation=None,
            displacement_strength=1.5,
            freshness="FRESH",
            touch_count=0,
            liquidity_sweep_status="NONE",
            invalidation_price=3720.0,
            is_valid=True,
            rejection_reason="",
        )
        df_m5 = _make_m5_df(rows=40, base_price=3723.0)
        ep_res = evaluate_entry_paths_for_zone(
            z_mz,
            frames={"M5": df_m5},
            current_price=3723.0,
            bid=3722.9,
            ask=3723.1,
            spread=0.2,
            htf_bias="BULLISH",
            h1_bias="BEARISH",
            m30_status="CONFLICT",
            has_htf_conflict=True,
            cfg={**get_auto_trading_config(), "CONFLICT_MIDZONE_LIMIT_ENABLED": True, "SL_JARAK_MAKS": 15.0, "AMD_EARLY_PENDING_GUARD_ENABLED": False, "ORDERFLOW_EARLY_PENDING_GUARD_ENABLED": False},
        )
        self.assertNotEqual(ep_res.get("reason_code"), REASON_PRICE_LEFT_ENTRY_RANGE)
        self.assertEqual(ep_res.get("entry_mode"), "ADAPTIVE_ENTRY")

        # Stale focus > 43 USD jauh dari harga live -> otomatis dilepas
        scope_test = "TEST_FAR_SCOPE"
        _ACTIVE_TRADE_PLAN_FOCUS.pop(scope_test, None)
        far_plan = build_shared_trade_plan(
            source="SNR",
            zone_id="SNR_OLD_FAR_TEST",
            timeframe="M30",
            zone_type="RESISTANCE",
            direction="SELL",
            grade="A",
            score=82.4,
            lo=3781.28,
            hi=3784.57,
            struct_inv=3784.57,
            live_price=3772.0,
            bid=3771.9,
            ask=3772.1,
            spread=0.2,
            min_rr=1.0,
            early_pending_plan={"entry": 3782.93, "sl": 3786.50, "tp1": 3777.00, "tp2": 0.0, "ready": True, "is_midzone_limit": True},
        )
        _ACTIVE_TRADE_PLAN_FOCUS[scope_test] = far_plan
        try:
            res_far = resolve_trade_plan_focus([], scope=scope_test, live_price=3660.74, bid=3660.64, ask=3660.84)
            self.assertEqual(res_far.get("status"), "NO_ACTIVE_PLAN")
            self.assertEqual(res_far.get("reason"), "DISTANCE_FILTER (FAR_ZONE)")
        finally:
            _ACTIVE_TRADE_PLAN_FOCUS.pop(scope_test, None)

    # 9. Isolasi posisi manual dari risk gating auto trading (IGNORE_MANUAL_POSITIONS_IN_AUTO_RISK)
    def test_09_ignore_manual_positions_in_auto_risk(self):
        mt5 = MockMT5(
            trade_mode=MockMT5.ACCOUNT_TRADE_MODE_REAL,
            currency="IDC",
            balance=10_000_000.0,
            equity=10_000_000.0,
            bid=3670.0,
            ask=3670.2,
        )
        # 3 posisi manual tanpa SL dengan floating loss -4,200,000 IDC
        for i in range(3):
            mt5.positions.append(SimpleNamespace(
                ticket=70001 + i, symbol="XAUUSDc", type=MockMT5.ORDER_TYPE_BUY, volume=0.02,
                price_open=3740.0, sl=0.0, tp=0.0, profit=-1_400_000.0, swap=0.0, commission=0.0,
                magic=0, comment="Manual user trade",
            ))

        sm = ExecutionStateManager(state_file=self.state_file, auto_load=False)
        cfg_iso = {
            **get_auto_trading_config(),
            "IGNORE_MANUAL_POSITIONS_IN_AUTO_RISK": True,
            "MAX_DAILY_LOSS_PERCENT": 5.0,
            "MAX_TOTAL_EXPOSURE_PERCENT": 5.0,
            "SCANNER_MAGIC_NUMBER": SCANNER_MAGIC_NUMBER,
        }
        port_iso = evaluate_portfolio_risk_and_daily_limits(mt5, sm, symbol="XAUUSDc", cfg=cfg_iso)
        self.assertEqual(port_iso["manual_positions_count"], 3)
        self.assertEqual(port_iso["daily_loss_pct"], 0.0)
        self.assertFalse(port_iso["daily_loss_limit_reached"])
        self.assertEqual(port_iso["open_exposure_pct"], 0.0)
        self.assertIsNone(_extract_portfolio_blocker(port_iso, cfg_iso))
        bud_iso = compute_effective_risk_budget("EARLY_PENDING", port_iso, cfg=cfg_iso, is_pending_order=True)
        self.assertTrue(bud_iso["allowed"], msg=str(bud_iso))

        # Bila posisi SCANNER tidak punya SL -> WAJIB tetap blokir!
        mt5.positions.append(SimpleNamespace(
            ticket=80001, symbol="XAUUSDc", type=MockMT5.ORDER_TYPE_SELL, volume=0.02,
            price_open=3670.0, sl=0.0, tp=0.0, profit=0.0, swap=0.0, commission=0.0,
            magic=SCANNER_MAGIC_NUMBER, comment="SMC_TEST_NOSL",
        ))
        port_sc_nosl = evaluate_portfolio_risk_and_daily_limits(mt5, sm, symbol="XAUUSDc", cfg=cfg_iso)
        bud_sc_nosl = compute_effective_risk_budget("EARLY_PENDING", port_sc_nosl, cfg=cfg_iso, is_pending_order=True)
        self.assertFalse(bud_sc_nosl["allowed"])
        self.assertEqual(bud_sc_nosl["reason_code"], REASON_UNPROTECTED_POSITION_NO_SL)

        # Dengan mode default False -> posisi manual tanpa SL tetap memblokir
        mt5.positions.pop()
        cfg_strict = {**cfg_iso, "IGNORE_MANUAL_POSITIONS_IN_AUTO_RISK": False}
        port_strict = evaluate_portfolio_risk_and_daily_limits(mt5, sm, symbol="XAUUSDc", cfg=cfg_strict)
        bud_strict = compute_effective_risk_budget("EARLY_PENDING", port_strict, cfg=cfg_strict, is_pending_order=True)
        self.assertFalse(bud_strict["allowed"])
        self.assertEqual(bud_strict["reason_code"], REASON_UNPROTECTED_POSITION_NO_SL)


if __name__ == "__main__":
    unittest.main(verbosity=2)
