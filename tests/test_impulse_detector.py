# -*- coding: utf-8 -*-
"""
tests/test_impulse_detector.py
Unit & Integration tests untuk Detektor Impuls Orderflow, Atribusi Penyebab,
Pullback Auto-Follow (MockMT5), tampilan Pantau, dan Overlay MT5.
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Dict, List

import pandas as pd

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from modules.config import get_auto_trading_config
from modules.execution_engine import RETCODE_DONE, RETCODE_PLACED
from modules.execution_journal import ExecutionJournal
from modules.execution_monitor import AutoExecutionMonitor, format_adaptive_execution_panel
from modules.execution_state import (
    REASON_HTF_CONFLICT,
    REASON_NEWS_BLACKOUT,
    STATE_BLOCKED,
    ExecutionStateManager,
)
from modules.impulse_detector import detect_institutional_impulse
from modules.mt5_chart_overlay import build_overlay_rows_with_counts
from modules.smart_monitor_report import (
    format_smart_monitor_dashboard_with_meta,
    format_smart_monitor_report,
)


class _IsolatedMockMT5:
    ACCOUNT_TRADE_MODE_DEMO = 0
    ACCOUNT_TRADE_MODE_CONTEST = 1
    ACCOUNT_TRADE_MODE_REAL = 2
    SYMBOL_TRADE_MODE_FULL = 4
    ORDER_TYPE_BUY = 0
    ORDER_TYPE_SELL = 1
    ORDER_TYPE_BUY_LIMIT = 2
    ORDER_TYPE_SELL_LIMIT = 3
    TRADE_ACTION_DEAL = 1
    TRADE_ACTION_PENDING = 5
    TRADE_ACTION_SLTP = 6
    TRADE_ACTION_REMOVE = 8
    ORDER_TIME_GTC = 0
    ORDER_FILLING_IOC = 1
    ORDER_FILLING_RETURN = 2
    DEAL_TYPE_BUY = 0
    DEAL_TYPE_SELL = 1
    DEAL_ENTRY_IN = 0
    DEAL_ENTRY_OUT = 1

    def __init__(self, bid: float = 3732.50, ask: float = 3732.70):
        self.bid = bid
        self.ask = ask
        self.orders: List[Any] = []
        self.positions: List[Any] = []
        self._ticket = 90001
        self.sent_requests: List[Dict[str, Any]] = []

    def terminal_info(self):
        return SimpleNamespace(connected=True, trade_allowed=True)

    def account_info(self):
        return SimpleNamespace(
            login=99112233,
            server="Mock-Real",
            currency="USD",
            trade_mode=self.ACCOUNT_TRADE_MODE_REAL,
            balance=10000.0,
            equity=10000.0,
            margin_free=9500.0,
            trade_allowed=True,
        )

    def symbol_info(self, symbol: str):
        return SimpleNamespace(
            name=symbol,
            trade_mode=self.SYMBOL_TRADE_MODE_FULL,
            digits=2,
            point=0.01,
            trade_tick_size=0.01,
            trade_tick_value=1.0,
            trade_contract_size=100.0,
            volume_min=0.01,
            volume_max=10.0,
            volume_step=0.01,
            trade_stops_level=10,
            trade_freeze_level=0,
            filling_mode=2,
            margin_initial=0.0,
        )

    def symbol_info_tick(self, symbol: str):
        return SimpleNamespace(bid=self.bid, ask=self.ask, time=int(datetime.now(timezone.utc).timestamp()))

    def positions_get(self, symbol: str = None, ticket: int = None):
        return tuple(self.positions)

    def orders_get(self, symbol: str = None, ticket: int = None):
        return tuple(self.orders)

    def history_orders_get(self, *args, **kwargs):
        return ()

    def history_deals_get(self, *args, **kwargs):
        return ()

    def order_calc_margin(self, action, symbol, volume, price):
        return 50.0 * float(volume)

    def order_calc_profit(self, action, symbol, volume, price_open, price_close):
        diff = (price_close - price_open) if action in (self.ORDER_TYPE_BUY, self.ORDER_TYPE_BUY_LIMIT) else (price_open - price_close)
        return diff * 100.0 * float(volume)

    def order_check(self, req: Dict[str, Any]):
        return SimpleNamespace(retcode=0, balance=10000.0, equity=10000.0, margin=50.0, margin_free=9950.0, comment="OK")

    def order_send(self, req: Dict[str, Any]):
        self.sent_requests.append(dict(req))
        action = req.get("action")
        if action == self.TRADE_ACTION_PENDING:
            tkt = self._ticket
            self._ticket += 1
            self.orders.append(
                SimpleNamespace(
                    ticket=tkt,
                    symbol=req["symbol"],
                    type=req["type"],
                    volume_initial=req["volume"],
                    volume_current=req["volume"],
                    price_open=req["price"],
                    sl=req.get("sl", 0.0),
                    tp=req.get("tp", 0.0),
                    magic=req.get("magic", 0),
                    comment=req.get("comment", ""),
                    time_setup=int(datetime.now(timezone.utc).timestamp()),
                )
            )
            return SimpleNamespace(retcode=RETCODE_PLACED, order=tkt, deal=0, volume=req["volume"], price=req["price"], comment="Placed")
        if action == self.TRADE_ACTION_REMOVE:
            ord_tkt = int(req.get("order") or 0)
            self.orders = [o for o in self.orders if int(getattr(o, "ticket", 0) or 0) != ord_tkt]
            return SimpleNamespace(retcode=RETCODE_DONE, order=ord_tkt, deal=0, volume=0.0, price=0.0, comment="Removed")
        tkt = self._ticket
        self._ticket += 1
        return SimpleNamespace(retcode=RETCODE_DONE, order=tkt, deal=tkt, volume=req["volume"], price=req["price"], comment="Done")


def _make_calm_df(
    n_bars: int = 30,
    base_price: float = 3720.0,
    start_utc: datetime = datetime(2026, 12, 4, 5, 0, tzinfo=timezone.utc),
    step_minutes: int = 15,
) -> pd.DataFrame:
    rows = []
    idx = []
    px = base_price
    for i in range(n_bars):
        o = px + (0.2 if i % 2 == 0 else -0.2)
        c = o + (0.4 if i % 2 == 0 else -0.4)
        hi = max(o, c) + 0.5
        lo = min(o, c) - 0.5
        rows.append(
            {
                "Open": round(o, 2),
                "High": round(hi, 2),
                "Low": round(lo, 2),
                "Close": round(c, 2),
                "tick_volume": 100.0,
                "ATR14": 2.0,
            }
        )
        idx.append(start_utc + timedelta(minutes=step_minutes * i))
        px = c
    return pd.DataFrame(rows, index=pd.DatetimeIndex(idx))


class ImpulseDetectorTests(unittest.TestCase):
    def test_bullish_and_bearish_single_bar_impulse_and_no_repaint(self):
        # Bullish surge on closed bar iloc[-2], unclosed iloc[-1] calm
        df_bull = _make_calm_df(30, base_price=3720.0, start_utc=datetime(2026, 12, 4, 0, 0, tzinfo=timezone.utc))
        # Ensure clean FVG between iloc[-4].High and iloc[-2].Low
        df_bull.iloc[-4, df_bull.columns.get_loc("High")] = 3722.0
        df_bull.iloc[-3, df_bull.columns.get_loc("Open")] = 3721.0
        df_bull.iloc[-3, df_bull.columns.get_loc("High")] = 3722.2
        df_bull.iloc[-3, df_bull.columns.get_loc("Low")] = 3720.5
        df_bull.iloc[-3, df_bull.columns.get_loc("Close")] = 3721.8
        # Strong closed bullish candle at iloc[-2]: body=6.0 (3x ATR), FVG 3722.0-3724.5, BOS > 3722.2
        df_bull.iloc[-2, df_bull.columns.get_loc("Open")] = 3725.0
        df_bull.iloc[-2, df_bull.columns.get_loc("Low")] = 3724.5
        df_bull.iloc[-2, df_bull.columns.get_loc("Close")] = 3731.0
        df_bull.iloc[-2, df_bull.columns.get_loc("High")] = 3731.5
        df_bull.iloc[-2, df_bull.columns.get_loc("tick_volume")] = 250.0
        # Forming bar iloc[-1]
        df_bull.iloc[-1, df_bull.columns.get_loc("Open")] = 3731.0
        df_bull.iloc[-1, df_bull.columns.get_loc("Low")] = 3730.2
        df_bull.iloc[-1, df_bull.columns.get_loc("High")] = 3731.8
        df_bull.iloc[-1, df_bull.columns.get_loc("Close")] = 3731.2

        res = detect_institutional_impulse(
            frames={"M15": df_bull},
            current_price=3731.2,
            news_state={"status": "READY", "events": []},
            gold_news_state={"status": "UNAVAILABLE", "articles": []},
        )
        self.assertTrue(res["detected"])
        self.assertEqual(res["direction"], "BUY")
        self.assertEqual(res["timeframe"], "M15")
        self.assertTrue(res["has_fvg"])
        self.assertTrue(res["has_bos"])
        pb = res["pullback_zone"]
        self.assertIsNotNone(pb)
        self.assertEqual(pb["zone_type"], "DEMAND")
        self.assertEqual(pb["price_low"], 3722.0)
        self.assertEqual(pb["price_high"], 3724.5)
        self.assertLessEqual(pb["invalidation_price"], pb["price_low"])

        # Bearish surge on closed bar iloc[-2]
        df_bear = _make_calm_df(30, base_price=3750.0, start_utc=datetime(2026, 12, 4, 0, 0, tzinfo=timezone.utc))
        df_bear.iloc[-4, df_bear.columns.get_loc("Low")] = 3748.0
        df_bear.iloc[-3, df_bear.columns.get_loc("Open")] = 3748.8
        df_bear.iloc[-3, df_bear.columns.get_loc("Low")] = 3747.8
        df_bear.iloc[-3, df_bear.columns.get_loc("High")] = 3749.2
        df_bear.iloc[-3, df_bear.columns.get_loc("Close")] = 3748.2
        df_bear.iloc[-2, df_bear.columns.get_loc("Open")] = 3745.0
        df_bear.iloc[-2, df_bear.columns.get_loc("High")] = 3745.5
        df_bear.iloc[-2, df_bear.columns.get_loc("Close")] = 3738.5
        df_bear.iloc[-2, df_bear.columns.get_loc("Low")] = 3738.0
        df_bear.iloc[-2, df_bear.columns.get_loc("tick_volume")] = 260.0
        df_bear.iloc[-1, df_bear.columns.get_loc("Open")] = 3738.5
        df_bear.iloc[-1, df_bear.columns.get_loc("Low")] = 3738.0
        df_bear.iloc[-1, df_bear.columns.get_loc("High")] = 3739.2
        df_bear.iloc[-1, df_bear.columns.get_loc("Close")] = 3739.0

        res_bear = detect_institutional_impulse(
            frames={"M5": df_bear},
            current_price=3739.0,
            news_state={"status": "READY", "events": []},
            gold_news_state={"status": "UNAVAILABLE", "articles": []},
        )
        self.assertTrue(res_bear["detected"])
        self.assertEqual(res_bear["direction"], "SELL")
        self.assertEqual(res_bear["pullback_zone"]["zone_type"], "SUPPLY")
        self.assertGreaterEqual(res_bear["pullback_zone"]["invalidation_price"], res_bear["pullback_zone"]["price_high"])

        # No repaint / no look-ahead: spike ONLY on unclosed candle iloc[-1] must NOT trigger
        df_unclosed = _make_calm_df(30, base_price=3720.0)
        df_unclosed.iloc[-1, df_unclosed.columns.get_loc("Open")] = 3721.0
        df_unclosed.iloc[-1, df_unclosed.columns.get_loc("Low")] = 3721.0
        df_unclosed.iloc[-1, df_unclosed.columns.get_loc("Close")] = 3735.0
        df_unclosed.iloc[-1, df_unclosed.columns.get_loc("High")] = 3736.0
        df_unclosed.iloc[-1, df_unclosed.columns.get_loc("tick_volume")] = 500.0
        res_unclosed = detect_institutional_impulse(
            frames={"M15": df_unclosed},
            current_price=3735.0,
            news_state={"status": "READY", "events": []},
            gold_news_state={"status": "UNAVAILABLE", "articles": []},
        )
        self.assertFalse(res_unclosed["detected"])

    def test_multi_bar_consecutive_surge_and_calm_market(self):
        df_multi = _make_calm_df(30, base_price=3710.0)
        # 3 consecutive bullish closed bars ending at iloc[-2] -> net disp = 5.4 (>= 2.2x ATR=4.4)
        df_multi.iloc[-4, df_multi.columns.get_loc("Open")] = 3710.2
        df_multi.iloc[-4, df_multi.columns.get_loc("Low")] = 3710.0
        df_multi.iloc[-4, df_multi.columns.get_loc("Close")] = 3711.8
        df_multi.iloc[-4, df_multi.columns.get_loc("High")] = 3712.0
        df_multi.iloc[-4, df_multi.columns.get_loc("tick_volume")] = 160.0

        df_multi.iloc[-3, df_multi.columns.get_loc("Open")] = 3711.8
        df_multi.iloc[-3, df_multi.columns.get_loc("Low")] = 3711.6
        df_multi.iloc[-3, df_multi.columns.get_loc("Close")] = 3713.6
        df_multi.iloc[-3, df_multi.columns.get_loc("High")] = 3713.8
        df_multi.iloc[-3, df_multi.columns.get_loc("tick_volume")] = 180.0

        df_multi.iloc[-2, df_multi.columns.get_loc("Open")] = 3713.6
        df_multi.iloc[-2, df_multi.columns.get_loc("Low")] = 3713.4
        df_multi.iloc[-2, df_multi.columns.get_loc("Close")] = 3715.6
        df_multi.iloc[-2, df_multi.columns.get_loc("High")] = 3715.8
        df_multi.iloc[-2, df_multi.columns.get_loc("tick_volume")] = 210.0

        res = detect_institutional_impulse(
            frames={"M5": df_multi},
            current_price=3715.5,
            news_state={"status": "READY", "events": []},
            gold_news_state={"status": "UNAVAILABLE", "articles": []},
        )
        self.assertTrue(res["detected"])
        self.assertEqual(res["direction"], "BUY")
        self.assertIsNotNone(res["pullback_zone"])

        df_calm = _make_calm_df(30, base_price=3710.0)
        res_calm = detect_institutional_impulse(
            frames={"M15": df_calm, "M5": df_calm},
            current_price=3710.2,
            news_state={"status": "READY", "events": []},
            gold_news_state={"status": "UNAVAILABLE", "articles": []},
        )
        self.assertFalse(res_calm["detected"])
        self.assertIsNone(res_calm["pullback_zone"])

    def test_cause_attribution_news_sweep_session_and_fallback(self):
        def _surge_df(hour_utc: int, with_sweep: bool = False) -> pd.DataFrame:
            # Start 28 bars earlier so iloc[-2] lands at hour_utc
            end_dt = datetime(2026, 12, 4, hour_utc, 0, tzinfo=timezone.utc)
            start_dt = end_dt - timedelta(minutes=15 * 28)
            df = _make_calm_df(30, base_price=3720.0, start_utc=start_dt, step_minutes=15)
            df.iloc[-4, df.columns.get_loc("High")] = 3722.0
            df.iloc[-3, df.columns.get_loc("Open")] = 3721.0
            df.iloc[-3, df.columns.get_loc("High")] = 3722.2
            df.iloc[-3, df.columns.get_loc("Low")] = 3716.0 if with_sweep else 3720.5
            df.iloc[-3, df.columns.get_loc("Close")] = 3721.5
            df.iloc[-2, df.columns.get_loc("Open")] = 3724.5
            df.iloc[-2, df.columns.get_loc("Low")] = 3724.2
            df.iloc[-2, df.columns.get_loc("Close")] = 3731.0
            df.iloc[-2, df.columns.get_loc("High")] = 3731.5
            df.iloc[-2, df.columns.get_loc("tick_volume")] = 260.0
            return df

        # 1. HIGH_IMPACT_NEWS
        df_n = _surge_df(13, with_sweep=False)
        ev_time = df_n.index[-2].to_pydatetime() - timedelta(minutes=10)
        res_news = detect_institutional_impulse(
            frames={"M15": df_n},
            current_price=3731.0,
            news_state={
                "status": "READY",
                "events": [
                    {"name": "US Core CPI m/m", "impact": "HIGH", "verification": "VERIFIED", "dt_utc": ev_time.isoformat()}
                ],
            },
            gold_news_state={"status": "UNAVAILABLE", "articles": []},
        )
        self.assertEqual(res_news["cause_code"], "HIGH_IMPACT_NEWS")
        self.assertIn("US Core CPI", res_news["cause_text"])

        # 2. LIQUIDITY_SWEEP_BOS (hour=4 UTC outside session open)
        df_sw = _surge_df(4, with_sweep=True)
        res_sw = detect_institutional_impulse(
            frames={"M15": df_sw},
            current_price=3731.0,
            news_state={"status": "READY", "events": []},
            gold_news_state={"status": "UNAVAILABLE", "articles": []},
        )
        self.assertEqual(res_sw["cause_code"], "LIQUIDITY_SWEEP_BOS")

        # 3. SESSION_LIQUIDITY (hour=13 UTC London-NY overlap)
        df_sess = _surge_df(13, with_sweep=False)
        res_sess = detect_institutional_impulse(
            frames={"M15": df_sess},
            current_price=3731.0,
            news_state={"status": "READY", "events": []},
            gold_news_state={"status": "UNAVAILABLE", "articles": []},
        )
        self.assertEqual(res_sess["cause_code"], "SESSION_LIQUIDITY")
        self.assertIn("Overlap London-NY", res_sess["cause_text"])

        # 4. INSTITUTIONAL_DISPLACEMENT fallback (hour=5 UTC, no news, no sweep)
        df_fb = _surge_df(5, with_sweep=False)
        res_fb = detect_institutional_impulse(
            frames={"M15": df_fb},
            current_price=3731.0,
            news_state={"status": "READY", "events": []},
            gold_news_state={"status": "UNAVAILABLE", "articles": []},
        )
        self.assertEqual(res_fb["cause_code"], "INSTITUTIONAL_DISPLACEMENT")

    def test_pullback_zone_invalidated_when_live_price_broke_below(self):
        df = _make_calm_df(30, base_price=3720.0)
        df.iloc[-4, df.columns.get_loc("High")] = 3722.0
        df.iloc[-3, df.columns.get_loc("Open")] = 3721.0
        df.iloc[-3, df.columns.get_loc("High")] = 3722.2
        df.iloc[-3, df.columns.get_loc("Low")] = 3720.5
        df.iloc[-3, df.columns.get_loc("Close")] = 3721.8
        df.iloc[-2, df.columns.get_loc("Open")] = 3724.5
        df.iloc[-2, df.columns.get_loc("Low")] = 3724.2
        df.iloc[-2, df.columns.get_loc("Close")] = 3731.0
        df.iloc[-2, df.columns.get_loc("High")] = 3731.5
        df.iloc[-2, df.columns.get_loc("tick_volume")] = 260.0

        res_broken = detect_institutional_impulse(
            frames={"M15": df},
            current_price=3718.0,
            news_state={"status": "READY", "events": []},
            gold_news_state={"status": "UNAVAILABLE", "articles": []},
        )
        self.assertTrue(res_broken["detected"])
        self.assertIsNone(res_broken["pullback_zone"])

    def test_execution_monitor_impulse_follow_and_safety_gates(self):
        df = _make_calm_df(30, base_price=3720.0, start_utc=datetime(2026, 12, 4, 6, 0, tzinfo=timezone.utc))
        df.iloc[-4, df.columns.get_loc("High")] = 3722.0
        df.iloc[-3, df.columns.get_loc("Open")] = 3721.0
        df.iloc[-3, df.columns.get_loc("High")] = 3722.2
        df.iloc[-3, df.columns.get_loc("Low")] = 3720.5
        df.iloc[-3, df.columns.get_loc("Close")] = 3721.8
        df.iloc[-2, df.columns.get_loc("Open")] = 3724.5
        df.iloc[-2, df.columns.get_loc("Low")] = 3724.2
        df.iloc[-2, df.columns.get_loc("Close")] = 3731.0
        df.iloc[-2, df.columns.get_loc("High")] = 3731.5
        df.iloc[-2, df.columns.get_loc("tick_volume")] = 260.0

        base_cfg = dict(get_auto_trading_config())
        base_cfg.update({
            "AUTO_TRADING": True,
            "TRADING_MODE": "FULL_AUTO",
            "AUTO_LOOSE_MODE": False,
            "REQUIRE_REAL_ACCOUNT_CONFIRMATION": False,
            "AUTO_IMPULSE_DETECT_ENABLED": True,
            "AUTO_IMPULSE_FOLLOW_ENABLED": True,
            "MIN_ZONE_SCORE": 70.0,
            "EARLY_PENDING_MIN_SCORE": 70.0,
            "CONFLICT_MIDZONE_LIMIT_ENABLED": False,
        })

        with tempfile.TemporaryDirectory() as tmp:
            mt5_mock = _IsolatedMockMT5(bid=3731.20, ask=3731.40)
            sm = ExecutionStateManager(state_file=os.path.join(tmp, "state.json"))
            sm.set_trading_mode("FULL_AUTO", auto_trading=True, entry_mode="ADAPTIVE")
            sm.authorize_account(99112233, "Mock-Real", "USD", "REAL", real_confirmed=True, balance=10000.0, equity=10000.0)
            jnl = ExecutionJournal(journal_path=os.path.join(tmp, "journal.csv"))

            mon = AutoExecutionMonitor(
                mt5_api=mt5_mock,
                state_mgr=sm,
                journal=jnl,
                symbol="XAUUSDc",
                cfg=base_cfg,
                connect_fn=lambda: True,
            )

            snap = {
                "symbol": "XAUUSDc",
                "current_price": 3731.30,
                "bid": 3731.20,
                "ask": 3731.40,
                "spread": 0.20,
                "market_status": "OPEN",
                "live": True,
                "tick_age": 0.0,
                "frames": {"M15": df, "M5": df},
            }

            # Case A: HTF_CONFLICT (BEARISH HTF vs BUY impulse) -> BLOCKED, 0 orders
            scan_conflict = {
                "symbol": "XAUUSDc",
                "current_price": 3731.30,
                "htf_context": {"H4": "BEARISH", "H1": "BEARISH", "M30": "BEARISH", "has_conflict": True},
                "active_zones": [],
                "radar_zones": [],
            }
            cyc_a = mon.run_once(
                snapshot=snap,
                scan_result=scan_conflict,
                decision={"htf_context": scan_conflict["htf_context"]},
                news_override={"blackout": False, "status": "READY"},
            )
            self.assertTrue(cyc_a["impulse_orderflow"]["detected"])
            self.assertEqual(cyc_a["best_evaluation"]["decision"], STATE_BLOCKED)
            self.assertEqual(cyc_a["best_evaluation"]["reason_code"], REASON_HTF_CONFLICT)
            self.assertEqual(len(mt5_mock.orders), 0)

            # Case B: NEWS_BLACKOUT -> BLOCKED, 0 orders
            scan_aligned = {
                "symbol": "XAUUSDc",
                "current_price": 3731.30,
                "htf_context": {"H4": "BULLISH", "H1": "BULLISH", "M30": "BULLISH", "has_conflict": False},
                "active_zones": [],
                "radar_zones": [],
            }
            cyc_b = mon.run_once(
                snapshot=snap,
                scan_result=scan_aligned,
                decision={"htf_context": scan_aligned["htf_context"]},
                news_override={"blackout": True, "status": "READY", "reason": "US CPI Release"},
            )
            self.assertEqual(cyc_b["best_evaluation"]["decision"], STATE_BLOCKED)
            self.assertEqual(cyc_b["best_evaluation"]["reason_code"], REASON_NEWS_BLACKOUT)
            self.assertEqual(len(mt5_mock.orders), 0)

            # Case C: Aligned HTF + Clear News -> places 1 BUY LIMIT on impulse pullback zone, no duplicate on repeat
            cyc_c1 = mon.run_once(
                snapshot=snap,
                scan_result=scan_aligned,
                decision={"htf_context": scan_aligned["htf_context"]},
                news_override={"blackout": False, "status": "READY"},
            )
            self.assertEqual(len(mt5_mock.orders), 1)
            self.assertEqual(cyc_c1["best_evaluation"]["zone_id"], cyc_c1["impulse_orderflow"]["pullback_zone"]["zone_id"])

            cyc_c2 = mon.run_once(
                snapshot=snap,
                scan_result=scan_aligned,
                decision={"htf_context": scan_aligned["htf_context"]},
                news_override={"blackout": False, "status": "READY"},
            )
            self.assertEqual(len(mt5_mock.orders), 1)
            self.assertIsNotNone(cyc_c2["best_evaluation"])
            panel_txt = format_adaptive_execution_panel(cyc_c1, state_mgr=sm)
            self.assertIn("IMPULSE FLOW :", panel_txt)

    def test_pantau_dashboard_and_report_display_impulse_flow(self):
        base_cycle: Dict[str, Any] = {
            "cycle": 1,
            "symbol": "XAUUSDc",
            "snapshot_time": "2026-12-04 14:00:00 WIB",
            "snapshot": {"snapshot_price": 3731.3, "bid": 3731.2, "ask": 3731.4, "spread": 0.2, "live": True, "market_status": "OPEN"},
            "smc": {
                "scan_result": {"symbol": "XAUUSDc", "current_price": 3731.3, "htf_context": {"H4": "BULLISH", "H1": "BULLISH"}},
                "decision": {"signal": "WAIT", "summary": {"h4_bias": "BULLISH", "h1_bias": "BULLISH", "m30_bias": "BULLISH"}},
            },
            "snr": {},
            "impulse_orderflow": {
                "detected": True,
                "direction": "BUY",
                "summary_text": "BUYER SURGE (M15 3.0x ATR, Vol 2.5x) | Penyebab: Overlap London-NY / Awal Sesi NY | Pullback 3722.00-3724.50",
            },
        }
        dash_txt, _ = format_smart_monitor_dashboard_with_meta(base_cycle, recent_events=[])
        rep_txt = format_smart_monitor_report(base_cycle)
        self.assertIn("IMPULSE FLOW:", dash_txt)
        self.assertIn("BUYER SURGE", dash_txt)
        self.assertIn("IMPULSE FLOW :", rep_txt)
        self.assertIn("BUYER SURGE", rep_txt)

        base_cycle["impulse_orderflow"] = {"detected": False}
        dash_no, _ = format_smart_monitor_dashboard_with_meta(base_cycle, recent_events=[])
        rep_no = format_smart_monitor_report(base_cycle)
        self.assertNotIn("IMPULSE FLOW:", dash_no)
        self.assertNotIn("IMPULSE FLOW :", rep_no)

    def test_overlay_exports_impulse_pullback_zone(self):
        impulse_info = {
            "detected": True,
            "direction": "BUY",
            "pullback_zone": {
                "zone_id": "IMP_M15_BUY_20261204_0630",
                "timeframe": "M15",
                "zone_type": "DEMAND",
                "price_low": 3722.0,
                "price_high": 3724.5,
                "midpoint": 3723.25,
                "score": 80.0,
                "grade": "A",
                "freshness": "FRESH",
                "zone_relevance": "ACTIVE",
                "is_valid": True,
                "is_broken": False,
                "source": "IMPULSE",
                "is_impulse_follow": True,
            },
        }
        rows, counts = build_overlay_rows_with_counts(
            scan_result={"symbol": "XAUUSDc", "current_price": 3731.3, "htf_context": {"H4": "BULLISH", "H1": "BULLISH"}},
            symbol="XAUUSDc",
            impulse_info=impulse_info,
        )
        self.assertEqual(counts["smc"], 1)
        body = "\n".join(rows)
        self.assertIn("IMP_M15_BUY_20261204_0630", body)
        self.assertIn("[IMP M15]", body)

    def test_impulse_pending_order_not_cancelled_and_replaced_with_other_active_zones(self):
        """Pastikan pending order dari zona dinamis (IMP_...) tidak dibatalkan & dipasang ulang tiap siklus saat scan_result berisi zona SMC lain."""
        df = _make_calm_df(30, base_price=3720.0, start_utc=datetime(2026, 12, 4, 6, 0, tzinfo=timezone.utc))
        df.iloc[-4, df.columns.get_loc("High")] = 3722.0
        df.iloc[-3, df.columns.get_loc("Open")] = 3721.0
        df.iloc[-3, df.columns.get_loc("High")] = 3722.2
        df.iloc[-3, df.columns.get_loc("Low")] = 3720.5
        df.iloc[-3, df.columns.get_loc("Close")] = 3721.8
        df.iloc[-2, df.columns.get_loc("Open")] = 3724.5
        df.iloc[-2, df.columns.get_loc("Low")] = 3724.2
        df.iloc[-2, df.columns.get_loc("Close")] = 3731.0
        df.iloc[-2, df.columns.get_loc("High")] = 3731.5
        df.iloc[-2, df.columns.get_loc("tick_volume")] = 260.0

        base_cfg = dict(get_auto_trading_config())
        base_cfg.update({
            "AUTO_TRADING": True,
            "TRADING_MODE": "FULL_AUTO",
            "AUTO_LOOSE_MODE": False,
            "REQUIRE_REAL_ACCOUNT_CONFIRMATION": False,
            "AUTO_IMPULSE_DETECT_ENABLED": True,
            "AUTO_IMPULSE_FOLLOW_ENABLED": True,
            "MIN_ZONE_SCORE": 70.0,
            "EARLY_PENDING_MIN_SCORE": 70.0,
            "AUTO_CANCEL_GRADE_A_PENDING_LIMIT": False,
            "CONFLICT_MIDZONE_LIMIT_ENABLED": False,
            "MAX_ACTIVE_PENDING_ORDERS": 1,
        })

        with tempfile.TemporaryDirectory() as tmp:
            mt5_mock = _IsolatedMockMT5(bid=3731.20, ask=3731.40)
            sm = ExecutionStateManager(state_file=os.path.join(tmp, "state.json"))
            sm.set_trading_mode("FULL_AUTO", auto_trading=True, entry_mode="ADAPTIVE")
            sm.authorize_account(99112233, "Mock-Real", "USD", "REAL", real_confirmed=True, balance=10000.0, equity=10000.0)
            jnl = ExecutionJournal(journal_path=os.path.join(tmp, "journal.csv"))

            mon = AutoExecutionMonitor(
                mt5_api=mt5_mock,
                state_mgr=sm,
                journal=jnl,
                symbol="XAUUSDc",
                cfg=base_cfg,
                connect_fn=lambda: True,
            )

            snap = {
                "symbol": "XAUUSDc",
                "current_price": 3731.30,
                "bid": 3731.20,
                "ask": 3731.40,
                "spread": 0.20,
                "market_status": "OPEN",
                "live": True,
                "tick_age": 0.0,
                "frames": {"M15": df, "M5": df},
            }
            # active_zones non-empty (has_live_scan_zones=True) tanpa berisi IMP_ zone
            scan_with_other_zone = {
                "symbol": "XAUUSDc",
                "current_price": 3731.30,
                "htf_context": {"H4": "BULLISH", "H1": "BULLISH", "M30": "BULLISH", "has_conflict": False},
                "active_zones": [
                    {
                        "zone_id": "SMC_M15_DEMAND_FAR_BELOW",
                        "symbol": "XAUUSDc",
                        "timeframe": "M15",
                        "zone_type": "DEMAND",
                        "price_low": 3690.0,
                        "price_high": 3695.0,
                        "midpoint": 3692.5,
                        "score": 72.0,
                        "grade": "B",
                        "freshness": "FRESH",
                        "invalidation_price": 3689.0,
                        "is_valid": True,
                        "status": "ACTIVE",
                        "zone_relevance": "ACTIVE",
                        "distance": 36.3,
                    }
                ],
                "radar_zones": [],
            }

            cyc1 = mon.run_once(
                snapshot=snap,
                scan_result=scan_with_other_zone,
                decision={"htf_context": scan_with_other_zone["htf_context"]},
                news_override={"blackout": False, "status": "READY"},
            )
            self.assertEqual(len(mt5_mock.orders), 1)
            orig_ticket = mt5_mock.orders[0].ticket

            for _ in range(2):
                cyc_next = mon.run_once(
                    snapshot=snap,
                    scan_result=scan_with_other_zone,
                    decision={"htf_context": scan_with_other_zone["htf_context"]},
                    news_override={"blackout": False, "status": "READY"},
                )
                self.assertEqual(cyc_next["order_audit"]["cancelled"], [])
                self.assertEqual(len(mt5_mock.orders), 1)
                self.assertEqual(mt5_mock.orders[0].ticket, orig_ticket)

            self.assertEqual(len(mt5_mock.sent_requests), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
