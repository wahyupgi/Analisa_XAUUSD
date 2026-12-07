# -*- coding: utf-8 -*-
"""
tests/test_probability_engine.py
Pengujian deterministik Probability & Expected Value (EV) Engine serta keamanan LOT_STANDARD=0.02.
"""
from __future__ import annotations

import csv
import os
import tempfile
import unittest

from modules.config import get_auto_trading_config
from modules.execution_journal import AUTO_JOURNAL_COLUMNS, ExecutionJournal
from modules.execution_monitor import AutoExecutionMonitor, format_adaptive_execution_panel, handle_auto_cli_command
from modules.execution_state import ExecutionStateManager, STATE_BLOCKED, STATE_ENTRY_READY
from modules.probability_engine import (
    clear_probability_cache,
    compute_losing_streak_metrics,
    evaluate_setup_probability,
    load_empirical_journal_stats,
)
from modules.trade_validator import validate_trade_candidate
from tests.test_adaptive_auto_trading import (
    MockMT5,
    _build_m5_df_with_bearish_rejection,
    _make_snapshot_and_scan,
    _make_supply_zone,
)


_ENV_BACKUP = {}


def setUpModule():
    _ENV_BACKUP["AUTO_LOOSE_MODE"] = os.environ.get("AUTO_LOOSE_MODE")
    os.environ["AUTO_LOOSE_MODE"] = "false"


def tearDownModule():
    old = _ENV_BACKUP.get("AUTO_LOOSE_MODE")
    if old is None:
        os.environ.pop("AUTO_LOOSE_MODE", None)
    else:
        os.environ["AUTO_LOOSE_MODE"] = old


def _write_closed_trades_csv(path: str, wins: int, losses: int, entry_mode: str = "ADAPTIVE_ENTRY", tf: str = "H1", score: float = 82.0) -> None:
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=AUTO_JOURNAL_COLUMNS)
        writer.writeheader()
        # Tambahkan juga 2 baris CLOSED_RECONCILED PnL=0 yang wajib diabaikan oleh kalibrasi
        for k in range(2):
            writer.writerow({
                "timestamp": "2026-12-01 10:00:00 WIB",
                "event_type": "POSITION_CLOSED",
                "entry_mode": entry_mode,
                "zone_timeframe": tf,
                "zone_score": str(score),
                "trigger": "VALID REJECTION",
                "realized_pnl": "0.00",
                "exit_reason": "CLOSED_RECONCILED",
            })
        for i in range(wins):
            writer.writerow({
                "timestamp": f"2026-12-02 10:{i % 60:02d}:00 WIB",
                "event_type": "POSITION_CLOSED",
                "entry_mode": entry_mode,
                "zone_timeframe": tf,
                "zone_score": str(score),
                "trigger": "VALID REJECTION",
                "realized_pnl": "150000.00",
                "exit_reason": "TP_HIT",
            })
        for j in range(losses):
            writer.writerow({
                "timestamp": f"2026-12-03 10:{j % 60:02d}:00 WIB",
                "event_type": "POSITION_CLOSED",
                "entry_mode": entry_mode,
                "zone_timeframe": tf,
                "zone_score": str(score),
                "trigger": "VALID REJECTION",
                "realized_pnl": "-100000.00",
                "exit_reason": "SL_HIT",
            })


class TestProbabilityEngine(unittest.TestCase):
    def setUp(self):
        clear_probability_cache()
        self.tmpdir = tempfile.TemporaryDirectory()
        self.state_file = os.path.join(self.tmpdir.name, "state_prob.json")
        self.journal_file = os.path.join(self.tmpdir.name, "journal_prob.csv")
        self.df_m5 = _build_m5_df_with_bearish_rejection()
        self.news_ok = {"blackout": False, "status": "READY", "age_seconds": 10.0}
        self.cfg = dict(
            get_auto_trading_config(),
            AUTO_LOOSE_MODE=False,
            PROBABILITY_ENGINE_ENABLED=True,
            PROBABILITY_EV_GATE_ENABLED=False,
            PROBABILITY_EV_LOT_CAP_ENABLED=True,
            PROBABILITY_MIN_CALIBRATED_SAMPLES=20,
            PROBABILITY_JOURNAL_PATH=self.journal_file,
            TP1_MODE="FIXED_RR",
            FORCE_FIXED_TP1=True,
            MIN_RR=1.0,
            TP1_RR=1.5,
            SL_JARAK_MAKS=12.0,
            RISK_EARLY_PENDING_PERCENT=2.5,
            RISK_ADAPTIVE_PERCENT=2.5,
            MAX_RISK_PER_TRADE_PERCENT=2.5,
            MAX_TOTAL_EXPOSURE_PERCENT=5.0,
            LOT_STANDARD=0.02,
            LOT_MEDIUM=0.02,
            LOT_STRONG=0.03,
            MAX_LOT=0.03,
            EARLY_PENDING_MAX_LOT=0.01,
        )

    def tearDown(self):
        clear_probability_cache()
        self.tmpdir.cleanup()

    def test_01_cost_adjusted_ev_breakeven_kelly_and_streak_math(self):
        # Entry 3644.0, SL 3650.0 (risk=6.0), TP 3635.0 (reward=9.0 -> gross_rr=1.5)
        res = evaluate_setup_probability(
            zone=_make_supply_zone(score=82.0, grade="A", timeframe="H1"),
            entry_mode="ADAPTIVE_ENTRY",
            entry_price=3644.0,
            sl_price=3650.0,
            tp_price=3635.0,
            spread=0.20,
            htf_aligned=True,
            trigger_name="VALID REJECTION",
            journal_path=self.journal_file,  # belum ada file -> PRIOR_ONLY
            cfg=self.cfg,
        )
        self.assertTrue(res["available"])
        self.assertEqual(res["confidence"], "PRIOR_ONLY")
        self.assertEqual(res["sample_size"], 0)
        self.assertEqual(res["gross_rr"], 1.5)
        self.assertGreater(res["cost_r"], 0.0)
        self.assertLess(res["net_rr"], 1.5)
        # BE winrate untuk 1.5R + biaya harus sedikit di atas 40%
        self.assertGreater(res["p_breakeven"], 0.40)
        self.assertLess(res["p_breakeven"], 0.45)
        # Tidak boleh mengeluarkan angka probabilitas palsu tinggi saat n=0
        self.assertLessEqual(res["p_win"], 0.62)

        st = compute_losing_streak_metrics(0.50, risk_pct_per_trade=2.5)
        self.assertAlmostEqual(st["prob_3_losses"], 0.125, places=3)
        self.assertAlmostEqual(st["prob_5_losses"], 0.0312, places=3)
        self.assertGreater(st["dd_3_losses_pct"], 7.0)
        self.assertGreater(st["dd_5_losses_pct"], 11.0)

    def test_02_bayesian_shrinkage_from_few_trades_vs_calibrated_journal(self):
        # 2 kemenangan saja -> shrinkage menahan p_win jauh di bawah 100%
        _write_closed_trades_csv(self.journal_file, wins=2, losses=0)
        clear_probability_cache()
        emp2 = load_empirical_journal_stats(self.journal_file)
        self.assertEqual(emp2["global"]["total"], 2)  # 2 CLOSED_RECONCILED=0 diabaikan!

        r_small = evaluate_setup_probability(
            zone=_make_supply_zone(score=82.0, grade="A", timeframe="H1"),
            entry_mode="ADAPTIVE_ENTRY",
            entry_price=3644.0,
            sl_price=3650.0,
            tp_price=3635.0,
            spread=0.20,
            journal_path=self.journal_file,
            cfg=self.cfg,
        )
        self.assertEqual(r_small["confidence"], "LOW")
        self.assertFalse(r_small["is_calibrated"])
        self.assertLess(r_small["p_win"], 0.65)

        # 30 trade (21W / 9L = 70%) -> CALIBRATED dan konvergen ke ~62-70% dengan EV positif kuat
        _write_closed_trades_csv(self.journal_file, wins=21, losses=9)
        clear_probability_cache()
        r_cal = evaluate_setup_probability(
            zone=_make_supply_zone(score=82.0, grade="A", timeframe="H1"),
            entry_mode="ADAPTIVE_ENTRY",
            entry_price=3644.0,
            sl_price=3650.0,
            tp_price=3635.0,
            spread=0.20,
            journal_path=self.journal_file,
            cfg=self.cfg,
        )
        self.assertEqual(r_cal["confidence"], "CALIBRATED")
        self.assertTrue(r_cal["is_calibrated"])
        self.assertGreater(r_cal["p_win"], 0.60)
        self.assertGreater(r_cal["ev_r"], 0.40)

    def test_03_ev_gate_and_ev_lot_cap_only_activate_when_calibrated(self):
        zone = _make_supply_zone(score=82.0, grade="A", timeframe="H1")
        snap, scan, dec = _make_snapshot_and_scan(zone, self.df_m5)
        mt5 = MockMT5(balance=14_672_253.0, equity=14_672_253.0, bid=3644.0, ask=3644.2, fx_idc_per_usd=16600.0)
        sm = ExecutionStateManager(state_file=self.state_file, auto_load=False)
        sm.authorize_account(login=mt5.login, server=mt5.server, currency="IDC", account_mode="REAL", real_confirmed=True)
        sm.set_trading_mode("FULL_AUTO", auto_trading=True)

        # 1) Belum terkalibrasi (5 loss) + PROBABILITY_EV_GATE_ENABLED=True -> JANGAN memblokir prematur
        _write_closed_trades_csv(self.journal_file, wins=0, losses=5)
        clear_probability_cache()
        cfg_gate = dict(self.cfg, PROBABILITY_EV_GATE_ENABLED=True, PROBABILITY_EV_LOT_CAP_ENABLED=True)
        v_uncal = validate_trade_candidate(zone, mt5, sm, snapshot=snap, scan_result=scan, decision=dec, trading_mode="FULL_AUTO", news_override=self.news_ok, cfg=cfg_gate)
        self.assertEqual(v_uncal["state"], STATE_ENTRY_READY)

        # 2) Sudah terkalibrasi (4W / 26L -> EV negatif) -> EV Lot Cap membatasi ke 0.01 saat gate OFF,
        #    dan EV Gate memblokir (NEGATIVE_EXPECTED_VALUE) saat gate ON!
        _write_closed_trades_csv(self.journal_file, wins=4, losses=26)
        clear_probability_cache()
        cfg_cap_only = dict(self.cfg, PROBABILITY_EV_GATE_ENABLED=False, PROBABILITY_EV_LOT_CAP_ENABLED=True)
        v_cap = validate_trade_candidate(zone, mt5, sm, snapshot=snap, scan_result=scan, decision=dec, trading_mode="FULL_AUTO", news_override=self.news_ok, cfg=cfg_cap_only)
        self.assertEqual(v_cap["state"], STATE_ENTRY_READY)
        self.assertEqual(v_cap["final_lot"], 0.01)
        self.assertTrue(v_cap["probability"]["ev_lot_cap_active"])

        v_blk = validate_trade_candidate(zone, mt5, sm, snapshot=snap, scan_result=scan, decision=dec, trading_mode="FULL_AUTO", news_override=self.news_ok, cfg=cfg_gate)
        self.assertEqual(v_blk["state"], STATE_BLOCKED)
        self.assertEqual(v_blk["reason_code"], "NEGATIVE_EXPECTED_VALUE")

    def test_04_lot_standard_002_respects_risk_budget_and_downgrades_to_001_safely(self):
        # Akun Real IDC 14.67 juta IDC, budget 2.5% = ~366,800 IDC
        # 1) SL sempit (zone 3643-3645, SL ~3645.7 -> jarak ~1.5 USD): 0.02 lot muat di budget!
        z_narrow = _make_supply_zone(score=73.0, grade="B", timeframe="M30", lo=3643.0, hi=3645.0)
        z_narrow.sl_recommended = 3645.7
        z_narrow.invalidation_price = 3645.0
        mt5 = MockMT5(balance=14_672_253.0, equity=14_672_253.0, bid=3644.0, ask=3644.2, fx_idc_per_usd=16600.0)
        sm = ExecutionStateManager(state_file=self.state_file, auto_load=False)
        sm.authorize_account(login=mt5.login, server=mt5.server, currency="IDC", account_mode="REAL", real_confirmed=True)
        sm.set_trading_mode("FULL_AUTO", auto_trading=True)
        snap_n, scan_n, dec_n = _make_snapshot_and_scan(z_narrow, self.df_m5)
        dec_n["plan"]["sl"] = 3645.7
        v_narrow = validate_trade_candidate(z_narrow, mt5, sm, snapshot=snap_n, scan_result=scan_n, decision=dec_n, trading_mode="FULL_AUTO", news_override=self.news_ok, cfg=self.cfg)
        self.assertEqual(v_narrow["state"], STATE_ENTRY_READY)
        self.assertEqual(v_narrow["target_lot"], 0.02)
        self.assertEqual(v_narrow["final_lot"], 0.02)

        # 2) SL lebih lebar (SL=3655.0 -> jarak 11.0 USD): 0.02 lot > 2.5% budget (~372k > 366k), wajib downgrade ke 0.01 lot!
        z_wide = _make_supply_zone(score=73.0, grade="B", timeframe="M30", lo=3643.0, hi=3654.0)
        z_wide.sl_recommended = 3655.0
        z_wide.invalidation_price = 3654.0
        snap_w, scan_w, dec_w = _make_snapshot_and_scan(z_wide, self.df_m5)
        dec_w["plan"]["sl"] = 3655.0
        v_wide = validate_trade_candidate(z_wide, mt5, sm, snapshot=snap_w, scan_result=scan_w, decision=dec_w, trading_mode="FULL_AUTO", news_override=self.news_ok, cfg=self.cfg)
        self.assertEqual(v_wide["state"], STATE_ENTRY_READY)
        self.assertEqual(v_wide["target_lot"], 0.02)
        self.assertEqual(v_wide["final_lot"], 0.01)

        # 3) EARLY_PENDING tetap maksimal 0.01 lot meski LOT_STANDARD=0.02!
        import pandas as pd
        from modules.analisis_teknikal import tambah_indikator
        idx_ep = pd.date_range(end=pd.Timestamp("2026-11-24 13:55:00"), periods=60, freq="5min")
        cls_ep = [round(3632.0 + i * 0.10, 2) for i in range(60)]
        df_before = tambah_indikator(pd.DataFrame({
            "Open": [round(c - 0.1, 2) for c in cls_ep],
            "High": [round(c + 0.3, 2) for c in cls_ep],
            "Low": [round(c - 0.3, 2) for c in cls_ep],
            "Close": cls_ep,
            "Volume": [120] * 60,
        }, index=idx_ep))
        df_before.attrs["time_tz"] = "UTC"
        df_before.attrs["is_closed"] = True
        z_ep = _make_supply_zone(score=78.0, grade="A", timeframe="H1", lo=3643.0, hi=3647.0)
        z_ep.sl_recommended = 3648.0
        from unittest.mock import patch
        mt5_ep = MockMT5(balance=14_672_253.0, equity=14_672_253.0, bid=3638.0, ask=3638.2, fx_idc_per_usd=16600.0)
        snap_ep, scan_ep, dec_ep = _make_snapshot_and_scan(z_ep, df_before, bid=3638.0, ask=3638.2)
        with patch("modules.adaptive_entry_engine._amd_early_pending_hold", return_value=None):
            v_ep = validate_trade_candidate(z_ep, mt5_ep, sm, snapshot=snap_ep, scan_result=scan_ep, decision=dec_ep, trading_mode="FULL_AUTO", news_override=self.news_ok, cfg=self.cfg)
        self.assertEqual(v_ep["entry_mode"], "EARLY_PENDING")
        self.assertEqual(v_ep["state"], STATE_ENTRY_READY)
        self.assertEqual(v_ep["final_lot"], 0.01)

    def test_05_panel_and_cli_prob_risk_journal_outputs(self):
        _write_closed_trades_csv(self.journal_file, wins=15, losses=10)
        clear_probability_cache()
        mt5 = MockMT5(balance=14_672_253.0, equity=14_672_253.0, bid=3644.0, ask=3644.2, fx_idc_per_usd=16600.0)
        sm = ExecutionStateManager(state_file=self.state_file, auto_load=False)
        jrn = ExecutionJournal(journal_path=self.journal_file)
        mon = AutoExecutionMonitor(mt5_api=mt5, state_mgr=sm, journal=jrn, cfg=self.cfg, connect_fn=lambda: True)

        zone = _make_supply_zone(score=82.0, grade="A", timeframe="H1")
        snap, scan, dec = _make_snapshot_and_scan(zone, self.df_m5)
        val = validate_trade_candidate(zone, mt5, sm, snapshot=snap, scan_result=scan, decision=dec, trading_mode="FULL_AUTO", news_override=self.news_ok, cfg=self.cfg)
        panel = format_adaptive_execution_panel({"connected": True, "market_open": True, "auto_trading": True, "trading_mode": "FULL_AUTO", "account": val["account"], "best_evaluation": val}, state_mgr=sm)
        self.assertIn("PROB / EV    :", panel)
        self.assertIn("[CALIBRATED]", panel)

        r_prob = handle_auto_cli_command("auto prob", monitor=mon)
        self.assertTrue(r_prob["ok"])
        self.assertIn("PROBABILITY & EXPECTED VALUE", r_prob["output"])
        self.assertIn("Losing Streak Risk", r_prob["output"])

        r_risk = handle_auto_cli_command("auto risk", monitor=mon)
        self.assertTrue(r_risk["ok"])
        self.assertIn("Probability & Streak", r_risk["output"])

        r_jrn = handle_auto_cli_command("auto journal", monitor=mon)
        self.assertTrue(r_jrn["ok"])
        self.assertIn("Break-Even / Streak", r_jrn["output"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
