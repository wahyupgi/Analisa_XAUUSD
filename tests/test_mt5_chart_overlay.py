# -*- coding: utf-8 -*-
"""
tests/test_mt5_chart_overlay.py
Unit test untuk MT5 Chart Overlay Exporter & Indikator MQL5 (100% read-only, aman, tanpa MT5 live).
"""
from __future__ import annotations

import copy
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace

import pandas as pd

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from modules.mt5_chart_overlay import (
    _to_mt5_epoch,
    build_overlay_rows,
    build_overlay_rows_with_counts,
    export_mt5_chart_overlay,
    get_overlay_status_text,
    install_mql5_indicator,
    resolve_mt5_overlay_paths,
)


class MockMT5:
    def terminal_info(self):
        raise AssertionError("MockMT5.terminal_info tidak boleh dipanggil ke folder live")


class TestMT5ChartOverlay(unittest.TestCase):
    def test_to_mt5_epoch_treats_tz_naive_as_utc(self):
        ts = pd.Timestamp("2026-12-01 01:00:00")
        self.assertEqual(_to_mt5_epoch(ts), 1796086800)
        ts_aware = pd.Timestamp("2026-12-01 08:00:00+07:00")
        self.assertEqual(_to_mt5_epoch(ts_aware), 1796086800)

    def test_build_overlay_rows_structure_filtering_and_immutability(self):
        scan_result = {
            "symbol": "XAUUSDc",
            "current_price": 3620.50,
            "htf_context": {"H4": "BULLISH", "H1": "BEARISH"},
            "active_zones": [
                {
                    "zone_id": "ZONE_M5_SUPPLY_1",
                    "timeframe": "M5",
                    "zone_type": "SUPPLY",
                    "price_low": 3619.71,
                    "price_high": 3627.67,
                    "midpoint": 3623.69,
                    "score": 79.4,
                    "grade": "A",
                    "freshness": "FRESH",
                    "zone_relevance": "ACTIVE",
                    "is_valid": True,
                    "is_broken": False,
                    "ob_candle_time": pd.Timestamp("2026-12-01 01:00:00"),
                    "fvg_confirmation": {
                        "type": "BEARISH_FVG",
                        "price_low": 3617.00,
                        "price_high": 3619.50,
                        "status": "PARTIALLY_MITIGATED",
                        "time": pd.Timestamp("2026-12-01 01:05:00"),
                    },
                },
                {
                    "zone_id": "ZONE_BROKEN_IGNORED",
                    "timeframe": "M15",
                    "zone_type": "DEMAND",
                    "price_low": 3600.0,
                    "price_high": 3604.0,
                    "score": 80.0,
                    "grade": "A",
                    "freshness": "INVALIDATED",
                    "is_valid": False,
                    "is_broken": True,
                },
            ],
            "radar_zones": [
                {
                    "zone_id": "ZONE_H1_DEMAND_RADAR",
                    "timeframe": "H1",
                    "zone_type": "DEMAND",
                    "price_low": 3590.00,
                    "price_high": 3596.00,
                    "score": 74.0,
                    "grade": "B",
                    "freshness": "FRESH",
                    "zone_relevance": "RADAR",
                    "is_valid": True,
                    "is_broken": False,
                }
            ],
        }
        decision = {
            "plan": {
                "zone_id": "ZONE_M5_SUPPLY_1",
                "direction": "SELL",
                "zone_timeframe": "M5",
                "entry": 3623.69,
                "sl": 3628.27,
                "tp1": 3612.69,
                "zone_score": 79.4,
                "zone_grade": "A",
            }
        }
        snr_result = {
            "scan_result": {
                "resistances": [
                    {
                        "zone_id": "SNR_M30_RES_3627",
                        "timeframe": "M30",
                        "zone_type": "RESISTANCE",
                        "low": 3620.67,
                        "high": 3627.67,
                        "score": 74.5,
                        "grade": "B",
                        "touch_count": 0,
                        "lifecycle_status": "ACTIVE",
                        "formation_time": "2026-12-01 01:00:00",
                    },
                    {
                        "zone_id": "SNR_BROKEN_SKIP",
                        "timeframe": "M30",
                        "zone_type": "RESISTANCE",
                        "low": 3610.0,
                        "high": 3612.0,
                        "score": 60.0,
                        "lifecycle_status": "BROKEN",
                    },
                ],
                "supports": [
                    {
                        "zone_id": "SNR_H4_SUP_3557",
                        "timeframe": "H4",
                        "zone_type": "SUPPORT",
                        "low": 3557.53,
                        "high": 3571.00,
                        "score": 85.5,
                        "grade": "A",
                        "touch_count": 1,
                        "lifecycle_status": "TESTED",
                    }
                ],
            }
        }

        snap_sc = copy.deepcopy(scan_result)
        snap_dec = copy.deepcopy(decision)
        snap_snr = copy.deepcopy(snr_result)

        rows = build_overlay_rows(
            scan_result=scan_result,
            decision=decision,
            snr_result=snr_result,
            symbol="XAUUSDc",
        )

        # Input dicts TIDAK pernah bermutasi
        self.assertEqual(scan_result, snap_sc)
        self.assertEqual(decision, snap_dec)
        self.assertEqual(snr_result, snap_snr)

        # Validasi struktur 14 kolom pada setiap baris
        self.assertGreaterEqual(len(rows), 9)
        for ln in rows:
            self.assertEqual(len(ln.split("\t")), 14, f"Kolom harus 14: {ln}")

        kinds = [ln.split("\t")[0] for ln in rows[1:]]
        ids = [ln.split("\t")[1] for ln in rows[1:]]
        self.assertIn("META", kinds)
        self.assertEqual(kinds.count("SMC_ZONE"), 2)
        self.assertEqual(kinds.count("FVG"), 1)
        self.assertEqual(kinds.count("SNR_ZONE"), 2)
        self.assertIn("PLAN_ENTRY", kinds)
        self.assertIn("PLAN_SL", kinds)
        self.assertIn("PLAN_TP", kinds)
        self.assertNotIn("ZONE_BROKEN_IGNORED", ids)
        self.assertNotIn("SNR_BROKEN_SKIP", ids)

        smc_row = next(ln.split("\t") for ln in rows if ln.startswith("SMC_ZONE\tZONE_M5_SUPPLY_1\t"))
        self.assertEqual(smc_row[8], "1796086800")

    def test_export_atomic_write_and_deduplication(self):
        scan_result = {
            "current_price": 3620.0,
            "active_zones": [
                {
                    "zone_id": "ZONE_M5_SUPPLY_TEST",
                    "timeframe": "M5",
                    "zone_type": "SUPPLY",
                    "price_low": 3620.0,
                    "price_high": 3625.0,
                    "score": 78.0,
                    "grade": "A",
                    "freshness": "FRESH",
                    "is_valid": True,
                    "is_broken": False,
                }
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            out_file = os.path.join(tmp, "xauusd_zones_overlay.tsv")
            res1 = export_mt5_chart_overlay(
                scan_result=scan_result,
                symbol="XAUUSDc",
                output_paths=[out_file],
                force=True,
                silent=False,
            )
            self.assertTrue(res1["ok"])
            self.assertEqual(res1["written_paths"], [out_file])
            self.assertEqual(res1["counts"]["smc"], 1)
            self.assertTrue(os.path.isfile(out_file))

            # Panggilan kedua tanpa perubahan konten -> skip write ulang
            res2 = export_mt5_chart_overlay(
                scan_result=scan_result,
                symbol="XAUUSDc",
                output_paths=[out_file],
                force=False,
                silent=False,
            )
            self.assertTrue(res2["ok"])
            self.assertEqual(res2["written_paths"], [])

            # force=True -> menulis ulang
            res3 = export_mt5_chart_overlay(
                scan_result=scan_result,
                symbol="XAUUSDc",
                output_paths=[out_file],
                force=True,
                silent=False,
            )
            self.assertTrue(res3["ok"])
            self.assertEqual(res3["written_paths"], [out_file])

    def test_mock_mt5_isolation_returns_empty_paths(self):
        old_env = os.environ.pop("MT5_OVERLAY_DIR", None)
        try:
            paths = resolve_mt5_overlay_paths(mt5_api=MockMT5())
            self.assertEqual(paths, [])
        finally:
            if old_env is not None:
                os.environ["MT5_OVERLAY_DIR"] = old_env

    def test_mql5_indicator_source_static_integrity(self):
        mq5_path = os.path.join(ROOT_DIR, "mql5", "XAUUSD_ZoneOverlay.mq5")
        self.assertTrue(os.path.isfile(mq5_path))
        with open(mq5_path, "r", encoding="utf-8") as fh:
            src = fh.read()
        self.assertEqual(src.count("{"), src.count("}"))
        self.assertIn('#define OBJ_PREFIX "XAUZ_"', src)
        self.assertIn("FILE_COMMON", src)
        self.assertIn("FILE_SHARE_READ", src)
        self.assertNotIn('"SUPP")', src)
        self.assertIn("Menunggu file ", src)
        self.assertIn("int OnInit()", src)
        self.assertIn("void OnTimer()", src)
        self.assertIn("int OnCalculate(", src)
        self.assertIn("void OnDeinit(", src)
        # Pastikan ASCII-only agar aman dikompilasi MetaEditor
        self.assertTrue(all(ord(ch) < 128 for ch in src))

    def test_install_mql5_indicator_copies_mq5_and_ex5_and_updates_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            class _DummyTerminalAPI:
                def terminal_info(self):
                    return SimpleNamespace(data_path=tmp, commondata_path=tmp)

            stub = _DummyTerminalAPI()
            res = install_mql5_indicator(mt5_api=stub)
            self.assertTrue(res["ok"])
            self.assertTrue(res["ex5_copied"])
            mq5_dst = os.path.join(tmp, "MQL5", "Indicators", "XAUUSD_ZoneOverlay.mq5")
            ex5_dst = os.path.join(tmp, "MQL5", "Indicators", "XAUUSD_ZoneOverlay.ex5")
            self.assertTrue(os.path.isfile(mq5_dst))
            self.assertTrue(os.path.isfile(ex5_dst))
            self.assertEqual(res["dst_path"], mq5_dst)
            self.assertEqual(res["ex5_dst_path"], ex5_dst)

            status_txt = get_overlay_status_text(mt5_api=stub)
            self.assertIn(".ex5 siap pakai", status_txt)

    def test_smart_zone_and_fvg_directional_and_filled_filtering(self):
        scan_result = {
            "symbol": "XAUUSDc",
            "current_price": 3665.73,
            "htf_context": {"H4": "BULLISH", "H1": "BULLISH"},
            "active_zones": [
                {
                    "zone_id": "DEMAND_VALID_BELOW",
                    "timeframe": "M15",
                    "zone_type": "DEMAND",
                    "price_low": 3655.00,
                    "price_high": 3660.00,
                    "score": 82.0,
                    "grade": "A",
                    "freshness": "FRESH",
                    "zone_relevance": "ACTIVE",
                    "is_valid": True,
                    "is_broken": False,
                    # FVG yang sudah FULLY_MITIGATED di atas harga tidak boleh digambar lagi
                    "fvg_confirmation": {
                        "type": "BULLISH_FVG",
                        "price_low": 3668.00,
                        "price_high": 3678.00,
                        "status": "FULLY_MITIGATED",
                    },
                },
                {
                    "zone_id": "DEMAND_WRONG_SIDE_ABOVE_PRICE",
                    "timeframe": "M5",
                    "zone_type": "DEMAND",
                    "price_low": 3670.00,
                    "price_high": 3675.00,
                    "score": 80.0,
                    "grade": "A",
                    "freshness": "FRESH",
                    "zone_relevance": "ACTIVE",
                    "is_valid": True,
                    "is_broken": False,
                },
                {
                    "zone_id": "SUPPLY_VALID_ABOVE",
                    "timeframe": "H1",
                    "zone_type": "SUPPLY",
                    "price_low": 3685.00,
                    "price_high": 3692.00,
                    "score": 85.0,
                    "grade": "A",
                    "freshness": "FRESH",
                    "zone_relevance": "ACTIVE",
                    "is_valid": True,
                    "is_broken": False,
                    "fvg_confirmation": {
                        "type": "BEARISH_FVG",
                        "price_low": 3680.00,
                        "price_high": 3684.50,
                        "status": "UNTOUCHED",
                    },
                },
                {
                    "zone_id": "SUPPLY_WRONG_SIDE_BELOW_PRICE",
                    "timeframe": "M5",
                    "zone_type": "SUPPLY",
                    "price_low": 3640.00,
                    "price_high": 3645.00,
                    "score": 78.0,
                    "grade": "A",
                    "freshness": "FRESH",
                    "zone_relevance": "ACTIVE",
                    "is_valid": True,
                    "is_broken": False,
                },
            ],
        }
        snr_result = {
            "scan_result": {
                "supports": [
                    {
                        "zone_id": "SNR_SUP_WRONG_ABOVE",
                        "timeframe": "M15",
                        "zone_type": "SUPPORT",
                        "low": 3672.00,
                        "high": 3676.00,
                        "score": 75.0,
                    },
                    {
                        "zone_id": "SNR_SUP_VALID_BELOW",
                        "timeframe": "M30",
                        "zone_type": "SUPPORT",
                        "low": 3648.00,
                        "high": 3652.00,
                        "score": 81.0,
                    },
                ],
                "resistances": [
                    {
                        "zone_id": "SNR_RES_WRONG_BELOW",
                        "timeframe": "M15",
                        "zone_type": "RESISTANCE",
                        "low": 3630.00,
                        "high": 3634.00,
                        "score": 75.0,
                    }
                ],
            }
        }

        rows = build_overlay_rows(scan_result=scan_result, snr_result=snr_result, symbol="XAUUSDc")
        ids = [ln.split("\t")[1] for ln in rows[1:]]
        self.assertIn("DEMAND_VALID_BELOW", ids)
        self.assertIn("SUPPLY_VALID_ABOVE", ids)
        self.assertIn("FVG_SUPPLY_VALID_ABOVE", ids)
        self.assertIn("SNR_SUP_VALID_BELOW", ids)

        self.assertNotIn("FVG_DEMAND_VALID_BELOW", ids)
        self.assertNotIn("DEMAND_WRONG_SIDE_ABOVE_PRICE", ids)
        self.assertNotIn("SUPPLY_WRONG_SIDE_BELOW_PRICE", ids)
        self.assertNotIn("SNR_SUP_WRONG_ABOVE", ids)
        self.assertNotIn("SNR_RES_WRONG_BELOW", ids)

    def test_snr_ranked_zones_resistance_and_support_exported(self):
        snr_result = {
            "scan_result": {
                "bid": 3742.14,
                "ranked_zones": {
                    "active_resistances": [
                        {
                            "zone_id": "SNR_R1_H1_3773",
                            "timeframe": "H1",
                            "zone_type": "RESISTANCE",
                            "low": 3772.00,
                            "high": 3778.00,
                            "score": 84.0,
                            "grade": "A",
                            "freshness": "FRESH",
                            "lifecycle_status": "ACTIVE",
                        }
                    ],
                    "active_supports": [
                        {
                            "zone_id": "SNR_S1_M15_3715",
                            "timeframe": "M15",
                            "zone_type": "SUPPORT",
                            "low": 3714.00,
                            "high": 3718.00,
                            "score": 76.0,
                            "grade": "B",
                            "freshness": "FRESH",
                            "lifecycle_status": "ACTIVE",
                        }
                    ],
                },
            }
        }
        rows, counts = build_overlay_rows_with_counts(snr_result=snr_result, symbol="XAUUSDc")
        self.assertEqual(counts["snr"], 2)
        ids = [ln.split("\t")[1] for ln in rows[1:]]
        self.assertIn("SNR_R1_H1_3773", ids)
        self.assertIn("SNR_S1_M15_3715", ids)

    def test_export_retains_unbroken_zones_and_plans_until_invalidated_or_breached(self):
        scan1 = {
            "symbol": "XAUUSDc",
            "current_price": 3700.0,
            "htf_context": {"H4": "BULLISH", "H1": "BULLISH"},
            "active_zones": [
                {
                    "zone_id": "SMC_DEMAND_KEEP",
                    "timeframe": "M15",
                    "zone_type": "DEMAND",
                    "price_low": 3680.0,
                    "price_high": 3685.0,
                    "score": 82.0,
                    "grade": "A",
                    "freshness": "FRESH",
                    "is_valid": True,
                    "is_broken": False,
                },
                {
                    "zone_id": "SMC_DEMAND_TO_REJECT",
                    "timeframe": "M15",
                    "zone_type": "DEMAND",
                    "price_low": 3670.0,
                    "price_high": 3674.0,
                    "score": 78.0,
                    "grade": "A",
                    "freshness": "FRESH",
                    "is_valid": True,
                    "is_broken": False,
                },
            ],
        }
        impulse1 = {
            "detected": True,
            "direction": "SELL",
            "pullback_zone": {
                "zone_id": "IMP_M15_SELL_TEST",
                "timeframe": "M15",
                "zone_type": "SUPPLY",
                "price_low": 3710.0,
                "price_high": 3715.0,
                "midpoint": 3712.5,
                "score": 80.0,
                "grade": "A",
                "freshness": "FRESH",
                "zone_relevance": "ACTIVE",
                "is_valid": True,
                "is_broken": False,
                "source": "IMPULSE",
                "is_impulse_follow": True,
                "fvg_confirmation": {
                    "type": "BEARISH_FVG",
                    "price_low": 3710.0,
                    "price_high": 3715.0,
                    "status": "UNTOUCHED",
                },
            },
        }
        dec1 = {
            "plan": {
                "direction": "SELL",
                "zone_id": "IMP_M15_SELL_TEST",
                "zone_timeframe": "M15",
                "source": "IMPULSE",
                "entry": 3712.5,
                "sl": 3717.0,
                "tp1": 3702.0,
            }
        }
        snr1 = {
            "scan_result": {
                "bid": 3700.0,
                "ranked_zones": {
                    "active_supports": [
                        {
                            "zone_id": "SNR_SUP_KEEP",
                            "timeframe": "H1",
                            "zone_type": "SUPPORT",
                            "low": 3688.0,
                            "high": 3692.0,
                            "score": 80.0,
                            "grade": "A",
                            "freshness": "FRESH",
                            "lifecycle_status": "ACTIVE",
                        }
                    ]
                },
            }
        }

        with tempfile.TemporaryDirectory() as tmp:
            out_file = os.path.join(tmp, "xauusd_zones_overlay.tsv")
            # 1) Initial export writes SMC, Impulse Supply + Bearish FVG, SNR Support, and Plan
            res1 = export_mt5_chart_overlay(
                scan_result=scan1,
                decision=dec1,
                snr_result=snr1,
                symbol="XAUUSDc",
                output_paths=[out_file],
                force=True,
                silent=False,
                impulse_info=impulse1,
            )
            self.assertEqual(res1["counts"], {"smc": 3, "snr": 1, "fvg": 1, "plan": 1})

            # 2) Next cycle omits impulse_info, decision plan, and SMC_DEMAND_KEEP (e.g., partial scan),
            #    while live price 3704.0 has NOT breached any of them -> all unbroken objects RETAINED!
            scan2 = {"symbol": "XAUUSDc", "current_price": 3704.0, "htf_context": {"H4": "BULLISH", "H1": "BULLISH"}}
            res2 = export_mt5_chart_overlay(
                scan_result=scan2,
                decision=None,
                snr_result=None,
                symbol="XAUUSDc",
                output_paths=[out_file],
                force=True,
                silent=False,
                impulse_info=None,
            )
            self.assertEqual(res2["counts"], {"smc": 3, "snr": 1, "fvg": 1, "plan": 1})
            with open(out_file, "r", encoding="utf-8") as fh:
                txt2 = fh.read()
            self.assertIn("IMP_M15_SELL_TEST", txt2)
            self.assertIn("FVG_IMP_M15_SELL_TEST", txt2)
            self.assertIn("SMC_DEMAND_KEEP", txt2)
            self.assertIn("SNR_SUP_KEEP", txt2)
            self.assertIn("PLAN_ENTRY_IMP_M15_SELL_TEST", txt2)

            # 3) Live price breaches IMP_M15_SELL_TEST (3718.0 > 3715.0 & > SL 3717.0) AND SMC_DEMAND_TO_REJECT is explicitly rejected ->
            #    breached/invalidated objects REMOVED, while still-unbroken SMC_DEMAND_KEEP & SNR_SUP_KEEP remain!
            scan3 = {
                "symbol": "XAUUSDc",
                "current_price": 3718.0,
                "htf_context": {"H4": "BULLISH", "H1": "BULLISH"},
                "rejected_zones": [{"zone_id": "SMC_DEMAND_TO_REJECT"}],
            }
            res3 = export_mt5_chart_overlay(
                scan_result=scan3,
                decision=None,
                snr_result=None,
                symbol="XAUUSDc",
                output_paths=[out_file],
                force=True,
                silent=False,
                impulse_info=None,
            )
            self.assertEqual(res3["counts"], {"smc": 1, "snr": 1, "fvg": 0, "plan": 0})
            with open(out_file, "r", encoding="utf-8") as fh:
                txt3 = fh.read()
            self.assertNotIn("IMP_M15_SELL_TEST", txt3)
            self.assertNotIn("FVG_IMP_M15_SELL_TEST", txt3)
            self.assertNotIn("SMC_DEMAND_TO_REJECT", txt3)
            self.assertNotIn("PLAN_ENTRY_IMP_M15_SELL_TEST", txt3)
            self.assertIn("SMC_DEMAND_KEEP", txt3)
            self.assertIn("SNR_SUP_KEEP", txt3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
