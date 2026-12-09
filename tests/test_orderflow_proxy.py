# -*- coding: utf-8 -*-
"""
tests/test_orderflow_proxy.py
Pengujian deterministik Order Flow Proxy Engine (MT5 Tick Delta, Absorption,
Unidirectional Burst Guard, Volume Profile M5, Stage-2 Scale-In, dan Fallback Aman).
"""
from __future__ import annotations

import os
import tempfile
import unittest
from unittest.mock import patch

import pandas as pd

from modules.analisis_teknikal import tambah_indikator
from modules.config import get_auto_trading_config
from modules.execution_engine import MT5ExecutionEngine
from modules.execution_journal import ExecutionJournal
from modules.execution_monitor import AutoExecutionMonitor, format_adaptive_execution_panel, handle_auto_cli_command
from modules.execution_state import (
    ExecutionStateManager,
    STATE_ENTRY_READY,
    STATE_ORDER_PLACED,
    STATE_POSITION_ACTIVE,
    STATE_RADAR,
    STATE_WAIT_TRIGGER,
)
from modules.orderflow_proxy import (
    analyze_orderflow_proxy,
    clear_orderflow_tick_cache,
    compute_volume_profile_proxy,
    format_orderflow_summary,
)
from modules.trade_validator import validate_trade_candidate
from modules.zone_scanner import Zone
from tests.test_adaptive_auto_trading import MockMT5, _make_snapshot_and_scan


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


def _build_neutral_m5_touched_demand(zone_lo: float = 3638.0, zone_hi: float = 3642.0, bars: int = 80) -> pd.DataFrame:
    """
    Buat DataFrame M5 CLOSED di mana candle baru saja menyentuh tepi atas zona Demand (3638-3642)
    secara bearish lemah (tidak membentuk Rejection, Sweep+Reclaim, CHoCH, CISD, Displacement, atau MSS).
    """
    idx = pd.date_range(end=pd.Timestamp("2026-11-24 13:55:00"), periods=bars, freq="5min")
    rows = []
    for i in range(bars - 3):
        # Gerak tenang stabil di 3644.5 - 3646.5 tanpa swing low tajam yang di-sweep
        base = 3646.0 - (i / float(bars)) * 1.2
        rows.append((round(base + 0.1, 2), round(base + 0.3, 2), round(base - 0.3, 2), round(base - 0.05, 2), 100))
    # 3 bar terakhir turun masuk pelan ke tepi atas zona (bearish close di bawah 30% candle -> bukan bullish rejection, bukan reclaim)
    rows.append((3644.5, 3644.6, 3643.2, 3643.4, 110))
    rows.append((3643.4, 3643.5, 3642.1, 3642.3, 120))
    rows.append((3642.3, 3642.4, 3641.2, 3641.4, 130))

    df = pd.DataFrame(rows, columns=["Open", "High", "Low", "Close", "Volume"], index=idx)
    df.attrs["time_tz"] = "UTC"
    df.attrs["is_closed"] = True
    return tambah_indikator(df)


def _make_demand_zone(score: float = 84.0, grade: str = "A", timeframe: str = "H1") -> Zone:
    return Zone(
        zone_id=f"ZONE_{timeframe}_DEMAND_OF_01",
        symbol="XAUUSDc",
        timeframe=timeframe,
        zone_type="DEMAND",
        price_low=3638.0,
        price_high=3642.0,
        midpoint=3640.0,
        score=score,
        grade=grade,
        origin_bos={"tipe": "BOS", "arah": "bull", "level": 3648.0, "strength_atr": 0.8, "origin_valid": True},
        fvg_confirmation={"status": "UNTOUCHED", "price_low": 3642.0, "price_high": 3645.0, "size_atr": 0.9},
        displacement_strength=2.2,
        freshness="FRESH",
        touch_count=0,
        liquidity_sweep_status="CONFIRMED_SWEEP_LOW",
        invalidation_price=3638.0,
        is_valid=True,
        rejection_reason="",
        ob_candle_time=pd.Timestamp("2026-11-24 04:00:00"),
        bos_candle_time=pd.Timestamp("2026-11-24 08:00:00"),
        bos_timeframe=timeframe,
        sl_recommended=3636.5,
        tp1_recommended=3652.0,
        tp2_recommended=3660.0,
    )


def _make_ticks_absorption_demand(base_t: float = 1_796_000_000.0) -> list:
    """
    Buat stream tick 300s baseline lambat + 60s burst di zona Demand (3638-3642):
    - Paruh 1 (t+240..t+270): seller menekan ke 3639.20 (delta negatif)
    - Paruh 2 (t+270..t+300): buyer menyerap & mengangkat cepat dari 3639.20 ke 3641.20 (delta positif kuat)
    """
    ticks = []
    # Baseline 240 detik: 36 tick (0.15 tick/detik)
    for i in range(36):
        px = 3643.5 - (i * 0.04)
        ticks.append({"t": base_t + i * 6.5, "bid": round(px, 2), "ask": round(px + 0.2, 2)})
    # Paruh 1 recent (30 detik, 24 tick): turun ke 3639.20
    for i in range(24):
        px = 3641.8 - (i * 0.11)
        ticks.append({"t": base_t + 240.0 + i * 1.2, "bid": round(px, 2), "ask": round(px + 0.2, 2)})
    # Paruh 2 recent (30 detik, 34 tick): diserap & naik tajam ke 3641.30
    for i in range(34):
        px = 3639.15 + (i * 0.065)
        ticks.append({"t": base_t + 270.0 + i * 0.85, "bid": round(px, 2), "ask": round(px + 0.2, 2)})
    return ticks


def _make_ticks_opposing_burst_demand(base_t: float = 1_796_000_000.0) -> list:
    """
    Buat stream tick di mana seller menghantam lurus ke bawah tanpa penyerapan:
    - Velocity tinggi + price efficiency tinggi + delta negatif ekstrem.
    """
    ticks = []
    for i in range(30):
        px = 3648.0 - (i * 0.03)
        ticks.append({"t": base_t + i * 7.8, "bid": round(px, 2), "ask": round(px + 0.2, 2)})
    for i in range(55):
        px = 3647.0 - (i * 0.09)
        ticks.append({"t": base_t + 240.0 + i * 1.05, "bid": round(px, 2), "ask": round(px + 0.2, 2)})
    return ticks


class MockMT5WithTicks(MockMT5):
    def __init__(self, ticks_payload=None, **kwargs):
        super().__init__(**kwargs)
        self.ticks_payload = list(ticks_payload or [])
        self.copy_ticks_calls = 0

    def copy_ticks_range(self, symbol, date_from, date_to, flags):
        self.copy_ticks_calls += 1
        return list(self.ticks_payload)


class TestOrderFlowProxy(unittest.TestCase):
    def setUp(self):
        clear_orderflow_tick_cache()
        self.tmpdir = tempfile.TemporaryDirectory()
        self.state_file = os.path.join(self.tmpdir.name, "state_of.json")
        self.journal_file = os.path.join(self.tmpdir.name, "journal_of.csv")
        self.cfg = dict(
            get_auto_trading_config(),
            AUTO_LOOSE_MODE=False,
            EARLY_PENDING_ENABLED=True,
            ORDERFLOW_ENGINE_ENABLED=True,
            ORDERFLOW_TRIGGER_ENABLED=True,
            ORDERFLOW_EARLY_PENDING_GUARD_ENABLED=True,
            TP1_MODE="FIXED_RR",
            FORCE_FIXED_TP1=True,
            MIN_RR=1.0,
            TP1_RR=1.5,
            SL_JARAK_MAKS=12.0,
            RISK_EARLY_PENDING_PERCENT=2.5,
            RISK_ADAPTIVE_PERCENT=2.5,
            MAX_RISK_PER_TRADE_PERCENT=2.5,
            MAX_TOTAL_EXPOSURE_PERCENT=5.0,
            SNR_ZONE_MIN_STABLE_SECONDS=0.0,
        )
        self.news_ok = {"blackout": False, "status": "READY", "age_seconds": 10.0}
        self.df_m5_touched = _build_neutral_m5_touched_demand()

    def tearDown(self):
        clear_orderflow_tick_cache()
        self.tmpdir.cleanup()

    def test_01_absorption_tick_delta_shift_triggers_adaptive_entry_without_m5_close(self):
        zone = _make_demand_zone(score=84.0, grade="A", timeframe="H1")
        ticks = _make_ticks_absorption_demand()
        mt5 = MockMT5WithTicks(ticks_payload=ticks, balance=30_000_000.0, equity=30_000_000.0, bid=3641.2, ask=3641.4)
        sm = ExecutionStateManager(state_file=self.state_file, auto_load=False)
        sm.authorize_account(login=mt5.login, server=mt5.server, currency="IDC", account_mode="REAL", real_confirmed=True)
        sm.set_trading_mode("FULL_AUTO", auto_trading=True)

        snap, scan, dec = _make_snapshot_and_scan(
            zone, self.df_m5_touched, bid=3641.2, ask=3641.4,
            h4_bias="BULLISH", h1_bias="BULLISH", m30_status="CONFIRMED",
        )
        val = validate_trade_candidate(
            zone, mt5, sm, snapshot=snap, scan_result=scan, decision=dec,
            trading_mode="FULL_AUTO", news_override=self.news_ok, cfg=self.cfg,
        )
        self.assertEqual(val["state"], STATE_ENTRY_READY)
        self.assertTrue(val["can_execute"])
        self.assertEqual(val["entry_mode"], "ADAPTIVE_ENTRY")
        self.assertEqual(val["triggers"]["primary_trigger"], "VALID ORDERFLOW ABSORPTION")
        self.assertTrue(val["orderflow"]["absorption_confirmed"])
        self.assertEqual(val["orderflow"]["data_source"], "MT5_TICKS")
        self.assertIn("ABSORPTION", val["market_bias"]["ORDERFLOW"])

        panel = format_adaptive_execution_panel({"connected": True, "market_open": True, "auto_trading": True, "trading_mode": "FULL_AUTO", "account": val["account"], "best_evaluation": val}, state_mgr=sm)
        self.assertIn("ORDERFLOW    :", panel)

    def test_02_stage2_scale_in_triggered_by_orderflow_absorption_on_grade_a_zone(self):
        zone = _make_demand_zone(score=86.0, grade="A", timeframe="H1")
        ticks = _make_ticks_absorption_demand()
        mt5 = MockMT5WithTicks(ticks_payload=ticks, balance=30_000_000.0, equity=30_000_000.0, bid=3641.2, ask=3641.4)
        sm = ExecutionStateManager(state_file=self.state_file, auto_load=False)
        sm.authorize_account(login=mt5.login, server=mt5.server, currency="IDC", account_mode="REAL", real_confirmed=True)
        sm.set_trading_mode("FULL_AUTO", auto_trading=True)
        jrn = ExecutionJournal(journal_path=self.journal_file)
        cfg_s2 = dict(self.cfg, SCALE_IN_80PLUS_ENABLED=True, SCALE_IN_MIN_SCORE=80.0, LOT_MEDIUM=0.02, MAX_ACTIVE_POSITIONS=1)
        eng = MT5ExecutionEngine(mt5_api=mt5, state_mgr=sm, journal=jrn, cfg=cfg_s2)

        # Stage-1 posisi 0.01 lot sudah aktif dari EARLY_PENDING
        mt5.positions.append(type("Pos", (), {
            "ticket": 9001, "symbol": "XAUUSDc", "type": 0, "volume": 0.01,
            "price_open": 3641.0, "sl": 3636.5, "tp": 3652.0,
            "profit": 0.0, "swap": 0.0, "commission": 0.0, "magic": 20260991, "comment": "SMC_EP_STAGE1",
        })())
        sm.update_setup_state(
            "SETUP_STAGE1_OF",
            state=STATE_POSITION_ACTIVE,
            zone_id=zone.zone_id,
            direction="BUY",
            entry_mode="EARLY_PENDING",
            position_ticket=9001,
            final_lot=0.01,
            actual_lot=0.01,
            extra={"initial_lot": 0.01},
        )

        snap, scan, dec = _make_snapshot_and_scan(
            zone, self.df_m5_touched, bid=3641.2, ask=3641.4,
            h4_bias="BULLISH", h1_bias="BULLISH", m30_status="CONFIRMED",
        )
        val_s2 = validate_trade_candidate(
            zone, mt5, sm, snapshot=snap, scan_result=scan, decision=dec,
            trading_mode="FULL_AUTO", news_override=self.news_ok, cfg=cfg_s2,
        )
        self.assertTrue(val_s2["is_scale_in"])
        self.assertEqual(val_s2["state"], STATE_ENTRY_READY)
        self.assertEqual(val_s2["final_lot"], 0.02)
        ex = eng.execute_validated_setup(val_s2, trading_mode="FULL_AUTO")
        self.assertTrue(ex["executed"])
        self.assertEqual(len(mt5.positions), 2)

    def test_03_opposing_tick_burst_holds_blind_early_pending_limit(self):
        zone = _make_demand_zone(score=78.0, grade="A", timeframe="H1")
        df_above = self.df_m5_touched.iloc[:-5].copy()
        df_above.attrs["is_closed"] = True
        ticks_burst = _make_ticks_opposing_burst_demand()
        # Harga approaching (~3642.5, jarak 0.5 USD ke zone_hi 3642.0 -> masuk active distance <= 8.0 USD)
        mt5 = MockMT5WithTicks(ticks_payload=ticks_burst, balance=30_000_000.0, equity=30_000_000.0, bid=3642.4, ask=3642.6)
        sm = ExecutionStateManager(state_file=self.state_file, auto_load=False)
        sm.authorize_account(login=mt5.login, server=mt5.server, currency="IDC", account_mode="REAL", real_confirmed=True)
        sm.set_trading_mode("FULL_AUTO", auto_trading=True)

        snap, scan, dec = _make_snapshot_and_scan(
            zone, df_above, bid=3642.4, ask=3642.6,
            h4_bias="BULLISH", h1_bias="BULLISH", m30_status="CONFIRMED",
        )
        with patch("modules.adaptive_entry_engine._amd_early_pending_hold", return_value=None):
            val = validate_trade_candidate(
                zone, mt5, sm, snapshot=snap, scan_result=scan, decision=dec,
                trading_mode="FULL_AUTO", news_override=self.news_ok, cfg=self.cfg,
            )
        self.assertFalse(val["can_execute"])
        self.assertEqual(val["reason_code"], "ORDERFLOW_OPPOSING_BURST")
        self.assertIn("OrderFlow", val["reason_text"])
        self.assertTrue(val["orderflow"]["opposing_burst"])

    def test_04_volume_profile_proxy_and_tick_cache_ttl(self):
        df = _build_neutral_m5_touched_demand()
        vp = compute_volume_profile_proxy(df, lookback_bars=60, zone_low=3645.0, zone_high=3647.5, zone_type="DEMAND", atr_ref=1.5)
        self.assertTrue(vp["available"])
        self.assertGreater(vp["poc"], 0.0)
        self.assertGreaterEqual(vp["vah"], vp["poc"])
        self.assertLessEqual(vp["val"], vp["poc"])
        self.assertIn(vp["relation"], ("AT_POC", "AT_VALUE_EDGE", "INSIDE_VALUE", "LVN_REJECTION", "EXTENDED"))

        ticks = _make_ticks_absorption_demand()
        mt5 = MockMT5WithTicks(ticks_payload=ticks, bid=3641.2, ask=3641.4)
        zone = _make_demand_zone()
        r1 = analyze_orderflow_proxy(zone=zone, df_m5_closed=df, mt5_api=mt5, allow_mt5_fetch=True, cfg={"ORDERFLOW_TICK_CACHE_SECONDS": 5.0})
        r2 = analyze_orderflow_proxy(zone=zone, df_m5_closed=df, mt5_api=mt5, allow_mt5_fetch=True, cfg={"ORDERFLOW_TICK_CACHE_SECONDS": 5.0})
        self.assertTrue(r1["available"])
        self.assertTrue(r2["available"])
        self.assertEqual(mt5.copy_ticks_calls, 1)

    def test_05_safe_ohlc_fallback_when_mt5_has_no_tick_history_and_cli_command(self):
        mt5_plain = MockMT5(balance=30_000_000.0, equity=30_000_000.0, bid=3641.2, ask=3641.4)
        sm = ExecutionStateManager(state_file=self.state_file, auto_load=False)
        jrn = ExecutionJournal(journal_path=self.journal_file)
        mon = AutoExecutionMonitor(mt5_api=mt5_plain, state_mgr=sm, journal=jrn, cfg=self.cfg, connect_fn=lambda: True)

        of_fb = analyze_orderflow_proxy(zone=_make_demand_zone(), df_m5_closed=self.df_m5_touched, mt5_api=mt5_plain, allow_mt5_fetch=True, cfg=self.cfg)
        self.assertTrue(of_fb["available"])
        self.assertEqual(of_fb["data_source"], "OHLC_PROXY")
        self.assertFalse(of_fb["trigger_valid"])
        self.assertFalse(of_fb["hold_early_pending"])
        self.assertIn("(OHLC_PROXY)", format_orderflow_summary(of_fb))

        mon._cached_snapshot = {"frames": {"M5": self.df_m5_touched}}
        cli_res = handle_auto_cli_command("auto orderflow", monitor=mon)
        self.assertTrue(cli_res["ok"])
        self.assertEqual(cli_res["subcommand"], "orderflow")
        self.assertIn("ORDER FLOW PROXY SNAPSHOT", cli_res["output"])
        self.assertIn("OHLC_PROXY", cli_res["output"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
