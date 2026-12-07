# -*- coding: utf-8 -*-
"""
tests/test_telegram_bot.py
Unit & Integration Test Suite untuk integrasi Telegram Bot 2-arah:
- 100% offline dengan Mock HTTP Client & Mock MT5 (tanpa jaringan & tanpa order live).
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from typing import Any, Dict, List

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

import xauusd1
from modules.config import SCANNER_MAGIC_NUMBER, get_auto_trading_config, get_telegram_config
from modules.execution_engine import MT5ExecutionEngine, RETCODE_DONE
from modules.execution_state import (
    ExecutionStateManager,
    STATE_ENTRY_READY,
    STATE_ORDER_PLACED,
    STATE_POSITION_ACTIVE,
)
from modules.telegram_bot import (
    TelegramBotService,
    format_cli_output_for_telegram,
    format_execution_notification,
    format_news_alert_notification,
    format_pending_cancelled_notification,
    handle_telegram_cli_command,
    mask_telegram_token,
    split_telegram_message,
)
from tests.test_adaptive_auto_trading import MockMT5


class MockHTTPResponse:
    def __init__(self, status_code: int = 200, json_data: Any = None, text: str = ""):
        self.status_code = status_code
        self._json = json_data if json_data is not None else {"ok": True, "result": {}}
        self.text = text

    def json(self):
        return self._json


class MockHTTPClient:
    def __init__(self, fail_exc: Exception = None):
        self.calls: List[Dict[str, Any]] = []
        self.fail_exc = fail_exc
        self.get_me_result = {"id": 9229688275, "is_bot": True, "username": "XauusdSmcBot"}
        self.updates_queue: List[Dict[str, Any]] = []

    def post(self, url: str, json: Dict[str, Any] = None, timeout: float = 10.0):
        self.calls.append({"url": url, "json": dict(json or {}), "timeout": timeout})
        if self.fail_exc is not None:
            raise self.fail_exc
        method = url.rsplit("/", 1)[-1]
        if method == "getMe":
            return MockHTTPResponse(200, {"ok": True, "result": self.get_me_result})
        if method == "getUpdates":
            return MockHTTPResponse(200, {"ok": True, "result": list(self.updates_queue)})
        if method == "sendMessage":
            return MockHTTPResponse(200, {"ok": True, "result": {"message_id": len(self.calls)}})
        if method in ("setMyCommands", "sendChatAction"):
            return MockHTTPResponse(200, {"ok": True, "result": True})
        return MockHTTPResponse(200, {"ok": True, "result": {}})


def _make_validation_result(
    direction: str = "BUY",
    execution_type: str = "MARKET",
    entry_mode: str = "ADAPTIVE_ENTRY",
    entry: float = 3645.30,
    sl: float = 3640.00,
    tp1: float = 3650.60,
    final_lot: float = 0.02,
    is_scale_in: bool = False,
    setup_id: str = "SETUP_TG_TEST_01",
    zone_id: str = "Z_H1_DEMAND_1",
) -> Dict[str, Any]:
    return {
        "setup_id": setup_id,
        "symbol": "XAUUSDc",
        "direction": direction,
        "entry_mode": entry_mode,
        "state": STATE_ENTRY_READY,
        "can_execute": True,
        "final_lot": final_lot,
        "target_lot": final_lot,
        "is_scale_in": is_scale_in,
        "zone_quality": "STRONG",
        "zone": {
            "zone_id": zone_id,
            "timeframe": "H1",
            "grade": "A",
            "score": 86.5,
            "bos_candle_time": "2026-12-01 07:00",
        },
        "trade_plan": {
            "direction": direction,
            "order_type": execution_type,
            "execution_type": execution_type,
            "entry": entry,
            "sl": sl,
            "tp": tp1,
            "tp1": tp1,
            "rr": 1.0,
        },
        "lot_decision": {"target_lot": final_lot, "final_lot": final_lot},
        "triggers": {"primary_trigger": "Rejection"},
    }


class TestTelegramBotIntegration(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.state_path = os.path.join(self.tmpdir.name, "state_auto.json")
        self.state_mgr = ExecutionStateManager(state_file=self.state_path)
        self.state_mgr.authorize_account(
            login=88001122,
            server="Broker-Real",
            currency="IDC",
            account_mode="REAL",
            real_confirmed=True,
            balance=15_000_000.0,
            equity=15_000_000.0,
        )
        self.state_mgr.set_trading_mode("FULL_AUTO", auto_trading=True, clear_emergency=True)

        self.cfg_state = {
            "TELEGRAM_ENABLED": True,
            "TELEGRAM_BOT_TOKEN": "999999999:TEST_SECRET_TOKEN_XYZ1234",
            "TELEGRAM_CHAT_ID": "123456789",
            "TELEGRAM_POLLING_ENABLED": True,
            "TELEGRAM_POLL_TIMEOUT_SECONDS": 5,
            "TELEGRAM_SEND_TIMEOUT_SECONDS": 3.0,
            "TELEGRAM_NOTIFY_EXECUTION": True,
            "TELEGRAM_NOTIFY_DRY_RUN": False,
        }
        self.http = MockHTTPClient()
        self.cmd_calls: List[str] = []

        def _mock_cmd(cmd: str) -> Dict[str, Any]:
            self.cmd_calls.append(cmd)
            return {"ok": True, "output": f"CMD_OK:{cmd}"}

        def _env_set(k: str, v: str) -> bool:
            self.cfg_state[k] = v
            return True

        self.bot = TelegramBotService(
            cfg_loader=lambda: dict(self.cfg_state),
            http_client=self.http,
            command_handler=_mock_cmd,
            env_setter=_env_set,
        )

    def tearDown(self):
        self.bot.stop(timeout=1.0)
        self.tmpdir.cleanup()

    def test_01_config_and_token_masking(self):
        cfg = get_telegram_config()
        self.assertIn("TELEGRAM_BOT_TOKEN", cfg)
        self.assertIn("TELEGRAM_CHAT_ID", cfg)
        self.assertIn("TELEGRAM_NOTIFY_DRY_RUN", cfg)

        masked = mask_telegram_token(self.cfg_state["TELEGRAM_BOT_TOKEN"])
        self.assertNotIn("TEST_SECRET_TOKEN", masked)
        self.assertTrue(masked.endswith("1234"))

        status_txt = self.bot.format_status_text()
        self.assertNotIn("TEST_SECRET_TOKEN", status_txt)
        self.assertIn("123456789", status_txt)

    def test_02_execution_notification_variants_and_dryrun(self):
        val_mkt = _make_validation_result(direction="BUY", execution_type="MARKET")
        ex_mkt = {
            "executed": True,
            "simulated": False,
            "state": STATE_POSITION_ACTIVE,
            "position_ticket": 50001,
            "order_ticket": 50001,
            "actual_entry": 3645.30,
            "actual_sl": 3640.00,
            "actual_tp": 3650.60,
            "actual_lot": 0.02,
            "target_lot": 0.02,
            "actual_rr": 1.0,
            "retcode": RETCODE_DONE,
            "slippage": 0.05,
            "latency_ms": 12.4,
            "setup_id": "SETUP_TG_TEST_01",
        }
        msg_mkt = format_execution_notification(ex_mkt, val_mkt, acc_info={"account_mode": "REAL", "currency": "IDC"})
        self.assertIn("BUY MARKET TERBUKA", msg_mkt)
        self.assertIn("#50001", msg_mkt)
        self.assertIn("3645.30", msg_mkt)

        msg_scale = format_execution_notification(ex_mkt, val_mkt, acc_info={"account_mode": "REAL", "currency": "IDC"}, is_scale_in=True)
        self.assertIn("SCALE-IN BUY MARKET TERKONFIRMASI", msg_scale)

        ex_lim = dict(ex_mkt, state=STATE_ORDER_PLACED, position_ticket=0, order_ticket=50002, reconciled=True, partial_fill=True)
        val_lim = _make_validation_result(direction="SELL", execution_type="SELL_LIMIT")
        msg_lim = format_execution_notification(ex_lim, val_lim, acc_info={"account_mode": "DEMO", "currency": "USD"})
        self.assertIn("SELL LIMIT TERPASANG", msg_lim)
        self.assertIn("PARTIAL FILL", msg_lim)
        self.assertIn("RECONCILED", msg_lim)

        # Rejected order MUST NOT notify
        self.assertFalse(self.bot.notify_order_executed({"executed": False, "simulated": False}, val_mkt))

        # DRY_RUN suppressed by default
        ex_dry = {"executed": False, "simulated": True, "simulated_entry": 3645.30, "simulated_lot": 0.01, "sl": 3640.0, "tp": 3650.6}
        self.assertFalse(self.bot.notify_order_executed(ex_dry, val_mkt))

        # DRY_RUN enabled -> sends with explicit SIMULASI label
        self.cfg_state["TELEGRAM_NOTIFY_DRY_RUN"] = True
        self.assertTrue(self.bot.notify_order_executed(ex_dry, val_mkt))
        self.bot._send_queue.join()
        send_calls = [c for c in self.http.calls if c["url"].endswith("/sendMessage")]
        self.assertEqual(len(send_calls), 1)
        self.assertIn("SIMULASI DRY_RUN", send_calls[0]["json"]["text"])

    def test_03_engine_integration_execute_and_cancel(self):
        mt5 = MockMT5()
        cfg = get_auto_trading_config()
        cfg.update({
            "MAX_RISK_PER_TRADE_PERCENT": 5.0,
            "MAX_TOTAL_EXPOSURE_PERCENT": 10.0,
            "RISK_ADAPTIVE_PERCENT": 5.0,
            "RISK_EARLY_PENDING_PERCENT": 5.0,
        })
        eng = MT5ExecutionEngine(mt5_api=mt5, state_mgr=self.state_mgr, cfg=cfg, notifier=self.bot)

        # 1) Execute BUY LIMIT first (before any active position)
        val_lim = _make_validation_result(
            direction="BUY",
            execution_type="BUY_LIMIT",
            entry_mode="EARLY_PENDING",
            entry=3641.00,
            sl=3637.00,
            tp1=3645.00,
            final_lot=0.01,
            setup_id="SETUP_TG_LIM_02",
            zone_id="Z_H1_DEMAND_2",
        )
        res_lim = eng.execute_validated_setup(val_lim, trading_mode="FULL_AUTO")
        self.assertTrue(res_lim["executed"], res_lim)
        lim_ticket = int(res_lim["order_ticket"])

        # 2) Cancel scanner pending order -> MUST notify
        c_ok = eng.cancel_scanner_pending_order(lim_ticket, symbol="XAUUSDc", reason="ZONE_INVALIDATED")
        self.assertTrue(c_ok["cancelled"])

        # 3) Execute BUY MARKET
        val_mkt = _make_validation_result(direction="BUY", execution_type="MARKET", entry=3645.30, sl=3640.00, tp1=3650.60, final_lot=0.02)
        res_mkt = eng.execute_validated_setup(val_mkt, trading_mode="FULL_AUTO")
        self.assertTrue(res_mkt["executed"], res_mkt)

        # 4) Manual order protected -> MUST NOT notify
        mt5.orders.append(SimpleNamespace(
            ticket=99001, symbol="XAUUSDc", type=mt5.ORDER_TYPE_BUY_LIMIT,
            volume_current=0.05, price_open=3610.0, sl=3600.0, tp=3630.0, magic=0, comment="manual",
        ))
        c_manual = eng.cancel_scanner_pending_order(99001, symbol="XAUUSDc", reason="MANUAL_TEST")
        self.assertFalse(c_manual["cancelled"])
        self.assertEqual(c_manual["reason"], "MANUAL_ORDER_PROTECTED")

        # 5) Already filled during cancellation -> MUST NOT notify cancel
        mt5.orders.append(SimpleNamespace(
            ticket=99002, symbol="XAUUSDc", type=mt5.ORDER_TYPE_BUY_LIMIT,
            volume_current=0.01, price_open=3615.0, sl=3610.0, tp=3620.0, magic=SCANNER_MAGIC_NUMBER, comment="XAU_S_TEST",
        ))
        mt5.fill_pending_during_cancel = True
        c_filled = eng.cancel_scanner_pending_order(99002, symbol="XAUUSDc", reason="ZONE_EXPIRED")
        self.assertTrue(c_filled["already_filled"])

        # 6) Non-active order -> MUST NOT notify cancel
        c_missing = eng.cancel_scanner_pending_order(999999, symbol="XAUUSDc", reason="NOT_THERE")
        self.assertTrue(c_missing["cancelled"])
        self.assertEqual(c_missing["reason"], "ORDER_NOT_ACTIVE")

        self.bot._send_queue.join()
        texts = [c["json"]["text"] for c in self.http.calls if c["url"].endswith("/sendMessage")]
        self.assertEqual(len(texts), 3)
        self.assertIn("BUY LIMIT TERPASANG", texts[0])
        self.assertIn("PENDING ORDER DIBATALKAN", texts[1])
        self.assertIn("ZONE_INVALIDATED", texts[1])
        self.assertIn("BUY MARKET TERBUKA", texts[2])

    def test_04_notification_http_failure_never_breaks_execution(self):
        broken_http = MockHTTPClient(fail_exc=RuntimeError("network down 999999999:TEST_SECRET_TOKEN_XYZ1234"))
        broken_bot = TelegramBotService(
            cfg_loader=lambda: dict(self.cfg_state),
            http_client=broken_http,
            command_handler=lambda c: {"ok": True, "output": c},
        )
        try:
            mt5 = MockMT5()
            cfg = get_auto_trading_config()
            cfg.update({"MAX_RISK_PER_TRADE_PERCENT": 5.0, "MAX_TOTAL_EXPOSURE_PERCENT": 10.0, "RISK_ADAPTIVE_PERCENT": 5.0})
            eng = MT5ExecutionEngine(mt5_api=mt5, state_mgr=self.state_mgr, cfg=cfg, notifier=broken_bot)
            val = _make_validation_result(direction="BUY", execution_type="MARKET")
            res = eng.execute_validated_setup(val, trading_mode="FULL_AUTO")
            self.assertTrue(res["executed"])
            broken_bot._send_queue.join()
            # Token must be redacted from _last_error
            self.assertNotIn("TEST_SECRET_TOKEN", broken_bot._last_error)
        finally:
            broken_bot.stop(timeout=1.0)

    def test_05_two_way_command_dispatch_and_security(self):
        # Authorized commands (including @BotName suffix)
        for tg_cmd, expected_cli in [
            ("/status", "auto status"),
            ("/status@XauusdSmcBot", "auto status"),
            ("/positions", "auto positions"),
            ("/orders", "auto orders"),
            ("/risk", "auto risk"),
            ("/auto off", "auto off"),
            ("/emergency", "auto emergency"),
        ]:
            reply = self.bot.process_update({"update_id": 1, "message": {"chat": {"id": 123456789}, "text": tg_cmd}})
            self.assertIn(f"CMD_OK:{expected_cli}", reply)

        self.assertEqual(
            self.cmd_calls,
            ["auto status", "auto status", "auto positions", "auto orders", "auto risk", "auto off", "auto emergency"],
        )

        # /auto real & /auto on must be refused for REAL safety
        self.cmd_calls.clear()
        r_real = self.bot.process_update({"update_id": 2, "message": {"chat": {"id": 123456789}, "text": "/auto real"}})
        self.assertIn("DITOLAK", r_real)
        r_on = self.bot.process_update({"update_id": 3, "message": {"chat": {"id": 123456789}, "text": "/auto on"}})
        self.assertIn("DITOLAK", r_on)
        self.assertEqual(self.cmd_calls, [])

        # Unauthorized chat MUST be silently ignored
        r_unauth = self.bot.process_update({"update_id": 4, "message": {"chat": {"id": 999888777}, "text": "/emergency"}})
        self.assertIsNone(r_unauth)
        self.assertEqual(self.cmd_calls, [])

        # Empty TELEGRAM_CHAT_ID: /start & plain text guide pairing, control commands blocked
        self.cfg_state["TELEGRAM_CHAT_ID"] = ""
        r_start = self.bot.process_update({"update_id": 5, "message": {"chat": {"id": 555444333, "first_name": "Budi"}, "text": "/start"}})
        self.assertIn("555444333", r_start)
        self.assertIn("telegram chatid 555444333", r_start)
        r_plain_unpaired = self.bot.process_update({"update_id": 6, "message": {"chat": {"id": 555444333}, "text": "test"}})
        self.assertIn("555444333", r_plain_unpaired)
        self.assertIn("telegram chatid 555444333", r_plain_unpaired)
        r_blocked = self.bot.process_update({"update_id": 7, "message": {"chat": {"id": 555444333}, "text": "/status"}})
        self.assertIn("belum dikonfigurasi", r_blocked)
        self.assertEqual(self.cmd_calls, [])

        # Paired TELEGRAM_CHAT_ID: plain text without '/' is ignored
        self.cfg_state["TELEGRAM_CHAT_ID"] = "123456789"
        r_plain_paired = self.bot.process_update({"update_id": 8, "message": {"chat": {"id": 123456789}, "text": "test"}})
        self.assertIsNone(r_plain_paired)

    def test_06_offset_priming_skips_stale_updates(self):
        # 1) When already paired: skips stale updates without replying or executing commands
        self.http.updates_queue = [
            {"update_id": 100, "message": {"chat": {"id": 123456789}, "text": "/emergency"}},
            {"update_id": 105, "message": {"chat": {"id": 123456789}, "text": "/auto off"}},
        ]
        self.bot._prime_offset_if_needed()
        self.assertEqual(self.bot._offset, 106)
        self.assertEqual(self.cmd_calls, [])
        self.assertIn("123456789", self.bot._seen_chats)
        sends_paired = [c for c in self.http.calls if c["url"].endswith("/sendMessage")]
        self.assertEqual(len(sends_paired), 0)

        # 2) When unpaired (TELEGRAM_CHAT_ID empty): sends single pairing reply without executing commands
        self.bot._offset = None
        self.bot._seen_chats.clear()
        self.http.calls.clear()
        self.cfg_state["TELEGRAM_CHAT_ID"] = ""
        now_ts = int(time.time())
        self.http.updates_queue = [
            {"update_id": 200, "message": {"chat": {"id": 555444333}, "date": now_ts - 10, "text": "/start"}},
            {"update_id": 201, "message": {"chat": {"id": 555444333}, "date": now_ts - 5, "text": "/emergency"}},
            {"update_id": 202, "message": {"chat": {"id": 555444333}, "date": now_ts - 2, "text": "test"}},
        ]
        self.bot._prime_offset_if_needed()
        self.assertEqual(self.bot._offset, 203)
        self.assertEqual(self.cmd_calls, [])
        self.assertIn("555444333", self.bot._seen_chats)
        sends_unpaired = [c for c in self.http.calls if c["url"].endswith("/sendMessage")]
        self.assertEqual(len(sends_unpaired), 1)
        self.assertIn("555444333", sends_unpaired[0]["json"]["text"])
        self.assertIn("telegram chatid 555444333", sends_unpaired[0]["json"]["text"])

    def test_07_message_chunking(self):
        long_msg = "\n".join(f"Baris ke-{i:03d}: " + ("X" * 80) for i in range(100))
        chunks = split_telegram_message(long_msg, max_len=3900)
        self.assertGreater(len(chunks), 1)
        for ch in chunks:
            self.assertLessEqual(len(ch), 3900)
        self.assertEqual("\n".join(chunks).replace("\n", ""), long_msg.replace("\n", ""))

    def test_08_cli_commands_and_parser(self):
        parsed = xauusd1.parse_cli_command("telegram status")
        self.assertEqual(parsed["action"], "TELEGRAM")
        self.assertEqual(parsed["method"], "STATUS")
        self.assertEqual(xauusd1.parse_cli_command("tg test")["action"], "TELEGRAM")

        res_st = handle_telegram_cli_command("telegram status", bot=self.bot)
        self.assertTrue(res_st["ok"])
        self.assertIn("STATUS INTEGRASI TELEGRAM BOT", res_st["output"])

        res_bad = handle_telegram_cli_command("telegram chatid abc", bot=self.bot)
        self.assertFalse(res_bad["ok"])

        res_cid = handle_telegram_cli_command("telegram chatid -10011223344", bot=self.bot)
        self.assertTrue(res_cid["ok"])
        self.assertEqual(self.cfg_state["TELEGRAM_CHAT_ID"], "-10011223344")

        res_tst = handle_telegram_cli_command("telegram test", bot=self.bot)
        self.assertTrue(res_tst["ok"])
        self.assertIn("@XauusdSmcBot", res_tst["output"])

        self.http.updates_queue = [
            {"update_id": 201, "message": {"chat": {"id": 777666555, "type": "private", "first_name": "Trader"}, "text": "/start"}}
        ]
        self.bot.stop_polling(timeout=1.0)
        res_det = handle_telegram_cli_command("telegram detect save", bot=self.bot)
        self.assertTrue(res_det["ok"])
        self.assertEqual(self.cfg_state["TELEGRAM_CHAT_ID"], "777666555")

        res_off = handle_telegram_cli_command("telegram off", bot=self.bot)
        self.assertTrue(res_off["ok"])
        self.assertEqual(self.cfg_state["TELEGRAM_ENABLED"], "false")

        res_on = handle_telegram_cli_command("telegram on", bot=self.bot)
        self.assertTrue(res_on["ok"])
        self.assertEqual(self.cfg_state["TELEGRAM_ENABLED"], "true")

        res_sync = handle_telegram_cli_command("telegram sync", bot=self.bot)
        self.assertTrue(res_sync["ok"])
        self.assertTrue(self.bot._commands_registered)

    def test_09_full_telegram_commands_and_menu(self):
        import re as _re

        self.cmd_calls.clear()
        expected_routes = [
            ("/scan", "scan"),
            ("/scan detail", "scan detail"),
            ("/scan_detail", "scan detail"),
            ("/snr", "scan snr"),
            ("/snr detail", "scan snr detail"),
            ("/scan_all", "scan gabungan"),
            ("/scan_all detail", "scan all detail"),
            ("/zona", "zona"),
            ("/diag", "diag"),
            ("/refresh", "refresh"),
            ("/pantau", "pantau"),
            ("/pantau detail", "pantau detail"),
            ("/pantau smc", "pantau smc"),
            ("/pantau snr detail", "pantau snr detail"),
            ("/journal", "auto journal"),
            ("/dryrun", "auto dryrun"),
            ("/demo", "auto demo"),
            ("/semi", "auto semi"),
            ("/approve", "auto approve"),
            ("/approve S1", "auto approve s1"),
            ("/reject S1", "auto reject s1"),
            ("/loose on", "auto loose on"),
            ("/loose off", "auto loose off"),
            ("/auto journal", "auto journal"),
            ("/auto dryrun", "auto dryrun"),
            ("/auto approve S2", "auto approve s2"),
            ("/emergency", "auto emergency"),
            ("/emergency close confirm", "auto emergency close"),
            ("/news", "news"),
            ("/news detail", "news detail"),
            ("/news refresh", "news refresh"),
            ("/amd", "amd"),
            ("/amd detail", "amd detail"),
            ("/audit", "audit"),
            ("/jurnal", "jurnal"),
            ("/sinyal", "sinyal"),
            ("/chart", "chart"),
            ("/ambil 7", "ambil 7"),
            ("/skip 7", "skip 7"),
        ]
        for tg_cmd, expected_cli in expected_routes:
            reply = self.bot.process_update({"update_id": 1, "message": {"chat": {"id": 123456789}, "text": tg_cmd}})
            self.assertEqual(reply, f"CMD_OK:{expected_cli}", f"Mismatch for {tg_cmd}")

        # /emergency close without 'confirm' must ask confirmation and NOT call auto emergency close
        self.cmd_calls.clear()
        r_em_warn = self.bot.process_update({"update_id": 2, "message": {"chat": {"id": 123456789}, "text": "/emergency close"}})
        self.assertIn("confirm", r_em_warn.lower())
        self.assertEqual(self.cmd_calls, [])

        # /ambil without number returns usage hint
        r_ambil_hint = self.bot.process_update({"update_id": 3, "message": {"chat": {"id": 123456789}, "text": "/ambil"}})
        self.assertIn("/ambil 7", r_ambil_hint)
        self.assertEqual(self.cmd_calls, [])

        # /auto real & /auto on remain strictly blocked
        self.assertIn("DITOLAK", self.bot.process_update({"update_id": 4, "message": {"chat": {"id": 123456789}, "text": "/auto real"}}))
        self.assertIn("DITOLAK", self.bot.process_update({"update_id": 5, "message": {"chat": {"id": 123456789}, "text": "/auto on"}}))
        self.assertEqual(self.cmd_calls, [])

        # /help and /menu return complete clickable shortcuts in a single Telegram message
        r_help = self.bot.process_update({"update_id": 6, "message": {"chat": {"id": 123456789}, "text": "/help"}})
        r_menu = self.bot.process_update({"update_id": 7, "message": {"chat": {"id": 123456789}, "text": "/menu"}})
        self.assertEqual(r_help, r_menu)
        self.assertLessEqual(len(r_help), 3900)
        self.assertEqual(len(split_telegram_message(r_help, max_len=3900)), 1)
        for shortcut in (
            "/scan", "/scan_detail", "/snr", "/snr_detail", "/scan_all", "/scan_all_detail",
            "/zona", "/diag", "/refresh", "/pantau", "/pantau_detail", "/pantau_smc", "/pantau_snr",
            "/status", "/positions", "/orders", "/risk", "/journal",
            "/dryrun", "/demo", "/semi", "/approve", "/reject", "/loose", "/off", "/emergency",
            "/news", "/amd", "/audit", "/jurnal", "/sinyal", "/chart", "/ambil", "/skip", "/id", "/help",
        ):
            self.assertIn(shortcut, r_help)

        # setMyCommands registration check
        self.http.calls.clear()
        reg_res = self.bot.register_bot_commands()
        self.assertTrue(reg_res["ok"])
        set_calls = [c for c in self.http.calls if c["url"].endswith("/setMyCommands")]
        self.assertEqual(len(set_calls), 1)
        cmds_sent = set_calls[0]["json"]["commands"]
        self.assertGreaterEqual(len(cmds_sent), 30)
        for item in cmds_sent:
            self.assertRegex(item["command"], _re.compile(r"^[a-z0-9_]{1,32}$"))
            self.assertTrue(3 <= len(item["description"]) <= 256)

    def test_10_command_error_resilience_and_cli_parser(self):
        # Parser checks for newly wired commands
        self.assertEqual(xauusd1.parse_cli_command("news detail")["action"], "NEWS")
        self.assertTrue(xauusd1.parse_cli_command("news detail")["detailed"])
        self.assertEqual(xauusd1.parse_cli_command("amd")["action"], "AMD")
        self.assertEqual(xauusd1.parse_cli_command("diag")["action"], "DIAG")
        self.assertEqual(xauusd1.parse_cli_command("sinyal")["action"], "SINYAL")
        self.assertEqual(xauusd1.parse_cli_command("ambil 7")["action"], "TANDAI_SINYAL")
        self.assertEqual(xauusd1.parse_cli_command("skip 7")["method"], "SKIP")
        self.assertEqual(xauusd1.parse_cli_command("chart")["action"], "CHART")

        # Command handler exception must reply cleanly with [ERROR]
        err_bot = TelegramBotService(
            cfg_loader=lambda: dict(self.cfg_state),
            http_client=self.http,
            command_handler=lambda _cmd: (_ for _ in ()).throw(RuntimeError("boom test")),
        )
        try:
            reply = err_bot.process_update({"update_id": 1, "message": {"chat": {"id": 123456789}, "text": "/scan"}})
            self.assertIn("[ERROR]", reply)
            self.assertIn("boom test", reply)
        finally:
            err_bot.stop(timeout=1.0)

    def test_11_telegram_html_formatting_and_fallback(self):
        raw_cli = (
            "\x1b[36m====================================================\x1b[0m\n"
            "       AUDIT RISIKO & KUOTA HARIAN\n"
            "====================================================\n"
            "Account Mode     : DEMO & <TEST>\n"
            "MT5 Status       : [DISCONNECTED]\n"
            "- Baris bullet satu\n"
            "====================================================\n"
        )
        formatted = format_cli_output_for_telegram(raw_cli)
        self.assertIn("<b>📌 AUDIT RISIKO &amp; KUOTA HARIAN</b>", formatted)
        self.assertIn("• <b>Account Mode:</b> DEMO &amp; &lt;TEST&gt;", formatted)
        self.assertIn("• <b>MT5 Status:</b> <b>[DISCONNECTED]</b>", formatted)
        self.assertIn("• Baris bullet satu", formatted)
        self.assertNotIn("====", formatted)
        self.assertNotIn("\x1b[", formatted)

        # HTML parse_mode sent and HTTP 400 falls back to plain text without HTML tags
        class FallbackHTTPClient(MockHTTPClient):
            def post(self, url: str, json: Dict[str, Any] = None, timeout: float = 10.0):
                if url.endswith("/sendMessage") and (json or {}).get("parse_mode") == "HTML":
                    self.calls.append({"url": url, "json": dict(json or {}), "timeout": timeout})
                    return MockHTTPResponse(400, {"ok": False, "description": "Bad Request: can't parse entities"})
                return super().post(url, json=json, timeout=timeout)

        fb_http = FallbackHTTPClient()
        fb_bot = TelegramBotService(cfg_loader=lambda: dict(self.cfg_state), http_client=fb_http)
        try:
            res = fb_bot.send_message_sync("<b>Halo</b> &amp; <code>123</code>", chat_id="123456789", use_html=True)
            self.assertTrue(res["ok"])
            send_calls = [c for c in fb_http.calls if c["url"].endswith("/sendMessage")]
            self.assertEqual(len(send_calls), 2)
            self.assertEqual(send_calls[0]["json"].get("parse_mode"), "HTML")
            self.assertNotIn("parse_mode", send_calls[1]["json"])
            self.assertEqual(send_calls[1]["json"]["text"], "Halo & 123")
        finally:
            fb_bot.stop(timeout=1.0)

    def test_12_news_alert_telegram_notifications(self):
        pre_alert = (
            "[US NEWS ALERT] HIGH IMPACT | Nonfarm Payrolls | T-15m (HIGH ALERT)\n"
            "RELEASE : 19:30 WIB | SOURCE: BLS\n"
            "XAUUSD RISK : VOLATILE"
        )
        gold_alert = (
            "[GOLD NEWS] NEW | US Dollar / DXY | Potential Impact: POTENTIAL BEARISH\n"
            "  Euro extends losses against US Dollar | FXStreet (03-Dec 14:16 WIB)"
        )

        fmt_pre = format_news_alert_notification(pre_alert)
        self.assertIn("🚨", fmt_pre)
        self.assertIn("<b>RELEASE:</b> 19:30 WIB", fmt_pre)

        fmt_gold = format_news_alert_notification(gold_alert)
        self.assertIn("📰", fmt_gold)
        self.assertIn("[GOLD NEWS]", fmt_gold)

        # notify_news_alert sends once and deduplicates identical alert
        self.http.calls.clear()
        self.assertTrue(self.bot.notify_news_alert(pre_alert))
        self.assertFalse(self.bot.notify_news_alert(pre_alert))
        self.assertTrue(self.bot.notify_news_alert(gold_alert))
        self.bot._send_queue.join()
        send_calls = [c for c in self.http.calls if c["url"].endswith("/sendMessage")]
        self.assertEqual(len(send_calls), 2)
        self.assertEqual(send_calls[0]["json"].get("parse_mode"), "HTML")

        # Respects TELEGRAM_NOTIFY_NEWS = False
        self.cfg_state["TELEGRAM_NOTIFY_NEWS"] = False
        self.assertFalse(self.bot.notify_news_alert("[US NEWS ALERT] HIGH IMPACT | CPI | T-60m (UPCOMING)"))

    def test_13_be_cancel_close_commands_and_manual_protection(self):
        # 1) Telegram routing & /close confirmation guard
        self.cmd_calls.clear()
        for tg_cmd, expected_cli in [
            ("/be", "auto be"),
            ("/be 50001", "auto be 50001"),
            ("/cancel", "auto cancel"),
            ("/cancel 50002", "auto cancel 50002"),
            ("/close confirm", "auto close"),
            ("/close 50001 confirm", "auto close 50001"),
            ("/auto be 50001", "auto be 50001"),
            ("/auto cancel 50002", "auto cancel 50002"),
            ("/auto close 50001 confirm", "auto close 50001"),
        ]:
            reply = self.bot.process_update({"update_id": 1, "message": {"chat": {"id": 123456789}, "text": tg_cmd}})
            self.assertEqual(reply, f"CMD_OK:{expected_cli}", f"Mismatch for {tg_cmd}")

        # /close without confirm MUST NOT execute auto close
        self.cmd_calls.clear()
        r_cls_warn = self.bot.process_update({"update_id": 2, "message": {"chat": {"id": 123456789}, "text": "/close 50001"}})
        self.assertIn("confirm", r_cls_warn.lower())
        self.assertEqual(self.cmd_calls, [])

        # /help includes /be, /cancel, /close
        r_help = self.bot.process_update({"update_id": 3, "message": {"chat": {"id": 123456789}, "text": "/help"}})
        for cmd_sc in ("/be", "/cancel", "/close"):
            self.assertIn(cmd_sc, r_help)

        # 2) Backend execution via handle_auto_cli_command with MockMT5 (no live MT5)
        from unittest.mock import patch
        from modules.execution_monitor import AutoExecutionMonitor, handle_auto_cli_command

        mt5 = MockMT5()
        mt5.bid = 3655.00
        mt5.ask = 3655.30
        cfg = get_auto_trading_config()
        mon = AutoExecutionMonitor(mt5_api=mt5, state_mgr=self.state_mgr, cfg=cfg, notifier=self.bot)

        # Scanner BUY position in profit (entry 3645.00, sl 3640.00, current bid 3655.00)
        mt5.positions.append(SimpleNamespace(
            ticket=70001, symbol="XAUUSDc", type=0, volume=0.02,
            price_open=3645.00, sl=3640.00, tp=3665.00, profit=2000.0,
            magic=SCANNER_MAGIC_NUMBER, comment="XAU_S_BE",
        ))
        # Manual position (must be protected)
        mt5.positions.append(SimpleNamespace(
            ticket=80001, symbol="XAUUSDc", type=0, volume=0.05,
            price_open=3640.00, sl=3630.00, tp=3670.00, profit=7500.0,
            magic=0, comment="manual",
        ))
        # Scanner pending order & manual pending order
        mt5.orders.append(SimpleNamespace(
            ticket=70002, symbol="XAUUSDc", type=mt5.ORDER_TYPE_BUY_LIMIT,
            volume_current=0.01, price_open=3635.00, sl=3630.00, tp=3645.00,
            magic=SCANNER_MAGIC_NUMBER, comment="XAU_S_PEND",
        ))
        mt5.orders.append(SimpleNamespace(
            ticket=80002, symbol="XAUUSDc", type=mt5.ORDER_TYPE_SELL_LIMIT,
            volume_current=0.01, price_open=3697.99, sl=3704.00, tp=3686.00,
            magic=0, comment="manual",
        ))

        with patch("modules.execution_monitor.get_auto_execution_monitor", return_value=mon):
            # Manual protection checks
            r_man_be = handle_auto_cli_command("auto be 80001")
            self.assertFalse(r_man_be["ok"])
            self.assertIn("MANUAL", r_man_be["output"])

            r_man_can = handle_auto_cli_command("auto cancel 80002")
            self.assertFalse(r_man_can["ok"])
            self.assertIn("MANUAL", r_man_can["output"])

            r_man_cls = handle_auto_cli_command("auto close 80001")
            self.assertFalse(r_man_cls["ok"])
            self.assertIn("MANUAL", r_man_cls["output"])

            # Scanner BE+
            r_be = handle_auto_cli_command("auto be")
            self.assertTrue(r_be["ok"], r_be)
            self.assertIn("BE+", r_be["output"])
            self.assertGreater(mt5.positions[0].sl, 3645.00)

            # Scanner cancel pending
            r_can = handle_auto_cli_command("auto cancel")
            self.assertTrue(r_can["ok"], r_can)
            self.assertIn("dibatalkan", r_can["output"])

            # Scanner close position
            r_cls = handle_auto_cli_command("auto close")
            self.assertTrue(r_cls["ok"], r_cls)
            self.assertIn("ditutup", r_cls["output"])

    def test_14_prerelease_news_alerts_before_event_and_post_volatility_suppressed(self):
        from datetime import datetime, timedelta, timezone
        from unittest.mock import patch
        from modules import analisis_pasar
        from modules.us_news_radar import NewsAlertEngine, _collect_ff_supplement_events

        ev_dt = datetime(2026, 12, 4, 2, 37, tzinfo=timezone.utc)  # 09:37 WIB
        ev = {
            "id": "FF|2026-12-04T02:37:00+00:00|usclaims",
            "key": "FF_USD",
            "event_type": "FF_USD",
            "name": "US Unemployment Claims",
            "impact": "HIGH",
            "dt_utc": ev_dt.isoformat(),
            "unit": "",
            "forecast": "215K",
            "actual": None,
            "previous": "213K",
            "revised": False,
            "source": "ForexFactory (USD Calendar)",
            "official_agency": "ForexFactory",
            "verification": "VERIFIED",
            "series": None,
        }
        state_ready = {"status": "READY", "events": [ev], "source_status": {"FRED": "OK"}}
        gold_empty = {"status": "UNAVAILABLE", "articles": []}

        # 1) Seluruh stage pra-rilis T-60, T-30, T-15, T-5, T-2 (FINAL WARNING) aktif SEBELUM jam berita
        eng = NewsAlertEngine()
        for mins_before, expected_tag in [
            (45, "(UPCOMING)"),
            (25, "(CAUTION)"),
            (12, "(HIGH ALERT)"),
            (4, "(RELEASE IMMINENT)"),
            (2, "(FINAL WARNING)"),
        ]:
            now_t = ev_dt - timedelta(minutes=mins_before)
            res = eng.evaluate(now=now_t, state=state_ready, gold_state=gold_empty)
            self.assertEqual(len(res["alerts"]), 1, f"Expected pre-release alert at T-{mins_before}m")
            self.assertIn(expected_tag, res["alerts"][0])
            self.assertIn("T-", res["alerts"][0])

        # 2) Cache STALE saat refresh di background TIDAK boleh memblokir alert pra-rilis
        eng_stale = NewsAlertEngine()
        state_stale = {"status": "STALE", "events": [ev], "source_status": {"FRED": "OK"}}
        res_stale_pre = eng_stale.evaluate(now=ev_dt - timedelta(minutes=10), state=state_stale, gold_state=gold_empty)
        self.assertEqual(len(res_stale_pre["alerts"]), 1)
        self.assertIn("(HIGH ALERT)", res_stale_pre["alerts"][0])
        res_stale_post = eng_stale.evaluate(now=ev_dt + timedelta(minutes=4), state=state_stale, gold_state=gold_empty)
        self.assertEqual(res_stale_post["alerts"], [])

        # 3) T-2m (FINAL WARNING) memakai ikon 🚨 di Telegram; POST-RELEASE VOLATILITY (T+4m) disaring default
        t2_msg = format_news_alert_notification(
            "[US NEWS ALERT] HIGH IMPACT | Unemployment Claims | T-2m (FINAL WARNING)\n"
            "RELEASE : 09:37 WIB | SOURCE: VERIFIED (ForexFactory)\n"
            "XAUUSD RISK : VOLATILE"
        )
        self.assertIn("🚨", t2_msg)

        self.cfg_state["TELEGRAM_NOTIFY_NEWS"] = True
        self.cfg_state["TELEGRAM_NOTIFY_NEWS_POST_VOLATILITY"] = False
        self.http.calls.clear()
        post_vol_alert = (
            "[US NEWS ALERT] HIGH IMPACT | Unemployment Claims | T+4m (POST-RELEASE VOLATILITY)\n"
            "RELEASE : 09:37 WIB | SOURCE: VERIFIED (ForexFactory)\n"
            "XAUUSD RISK : VOLATILE"
        )
        self.assertFalse(self.bot.notify_news_alert(post_vol_alert))

        actual_update = (
            "[US NEWS UPDATE] CPI | ACTUAL 2.8% vs FORECAST 2.7% (PREV 2.6%)\n"
            "XAUUSD IMPACT : BEARISH | SOURCE: VERIFIED (BLS)"
        )
        self.assertTrue(self.bot.notify_news_alert(actual_update))

        # Bila TELEGRAM_NOTIFY_NEWS_POST_VOLATILITY=True maka POST-RELEASE VOLATILITY diizinkan
        self.cfg_state["TELEGRAM_NOTIFY_NEWS_POST_VOLATILITY"] = True
        self.assertTrue(self.bot.notify_news_alert(post_vol_alert + " [OPT_IN]"))
        self.bot._send_queue.join()
        send_calls = [c for c in self.http.calls if c["url"].endswith("/sendMessage")]
        self.assertEqual(len(send_calls), 2)

        # 4) Suplemen ForexFactory USD High/Medium tidak menduplikasi event FRED yang sudah ada
        ff_events = [
            {"dt": ev_dt, "impact": "High", "title": "US Unemployment Claims", "forecast": "215K", "previous": "213K"},
            {"dt": ev_dt + timedelta(hours=2), "impact": "Medium", "title": "Factory Orders m/m", "forecast": "0.3%", "previous": "0.1%"},
        ]
        with patch.dict(analisis_pasar._CACHE_BERITA, {"events": ff_events, "waktu": time.time(), "gagal": False, "err": ""}):
            merged = _collect_ff_supplement_events([ev])
            self.assertEqual(len(merged), 1)
            self.assertEqual(merged[0]["name"], "Factory Orders m/m")
            self.assertEqual(merged[0]["impact"], "MEDIUM")

        # 5) poll_and_notify_news_alerts dengan mock alert_engine langsung mengirim alert pra-rilis
        self.cfg_state["TELEGRAM_NOTIFY_NEWS_POST_VOLATILITY"] = False
        self.http.calls.clear()
        eng_poll = NewsAlertEngine()
        class _FakePreEngine:
            def evaluate(self_inner):
                return eng_poll.evaluate(now=ev_dt - timedelta(minutes=2), state=state_ready, gold_state=gold_empty)
        cnt_sent = self.bot.poll_and_notify_news_alerts(force=True, alert_engine=_FakePreEngine())
        self.assertEqual(cnt_sent, 1)
        self.assertEqual(self.bot.poll_and_notify_news_alerts(force=True, alert_engine=_FakePreEngine()), 0)
        self.bot._send_queue.join()
        send_calls2 = [c for c in self.http.calls if c["url"].endswith("/sendMessage")]
        self.assertEqual(len(send_calls2), 1)
        self.assertIn("FINAL WARNING", send_calls2[0]["json"]["text"])

    def test_15_gold_news_no_startup_blast_stale_filtered_and_directional_only(self):
        from datetime import datetime, timedelta, timezone
        from unittest.mock import patch
        from modules.us_news_radar import NewsAlertEngine

        now_utc = datetime(2026, 12, 7, 7, 41, 0, tzinfo=timezone.utc)  # 14:41 WIB
        state_empty = {"status": "READY", "events": [], "source_status": {"FRED": "OK"}}

        art_1432 = {
            "article_id": "art_1432",
            "canonical_url": "https://www.fxstreet.com/news/1432",
            "publisher": "FXStreet",
            "headline": "Forex Today: US Dollar holds steady to start critical Fed week",
            "topic": "US Dollar / DXY",
            "published_at": "2026-12-07T07:32:00+00:00",  # 9m old
            "updated_at": "2026-12-07T07:32:00+00:00",
            "credibility_tier": 2,
            "relevance_score": 80,
            "integrity_status": "VERIFIED",
            "sentiment": {"direction": "NEUTRAL"},
        }
        art_1425 = {
            "article_id": "art_1425",
            "canonical_url": "https://www.fxstreet.com/news/1425",
            "publisher": "FXStreet",
            "headline": "Euro holds marginal gains despite downbeat German Factory Orders",
            "topic": "US Employment (NFP)",
            "published_at": "2026-12-07T07:25:00+00:00",  # 16m old (>15m default)
            "updated_at": "2026-12-07T07:25:00+00:00",
            "credibility_tier": 2,
            "relevance_score": 70,
            "integrity_status": "VERIFIED",
            "sentiment": {"direction": "UNCONFIRMED"},
        }

        eng = NewsAlertEngine()
        with patch("modules.us_news_radar._get_gold_news_alert_max_age_minutes", return_value=15.0):
            # 1) Siklus startup tidak boleh meledakkan artikel yang sudah ada di feed ke gold_alerts
            res1 = eng.evaluate(
                now=now_utc,
                state=state_empty,
                gold_state={"status": "READY", "articles": [art_1432, art_1425]},
            )
            self.assertEqual(res1["gold_alerts"], [])
            self.assertEqual(res1["alerts"], [])

            # 2) Siklus berikutnya: artikel baru usia 2m -> alert muncul; artikel telat usia 25m -> disaring
            now_next = now_utc + timedelta(seconds=30)
            art_fresh_2m = {
                "article_id": "art_fresh_2m",
                "canonical_url": "https://www.fxstreet.com/news/fresh-2m",
                "publisher": "FXStreet",
                "headline": "Gold surges above $3,800 after surprise Fed dovish signal",
                "topic": "Fed Rate / Powell",
                "published_at": (now_next - timedelta(minutes=2)).isoformat(),
                "updated_at": (now_next - timedelta(minutes=2)).isoformat(),
                "credibility_tier": 1,
                "relevance_score": 90,
                "integrity_status": "VERIFIED",
                "sentiment": {"direction": "POTENTIAL BULLISH"},
            }
            art_stale_25m = {
                "article_id": "art_stale_25m",
                "canonical_url": "https://www.fxstreet.com/news/stale-25m",
                "publisher": "FXStreet",
                "headline": "Delayed commentary on US yields",
                "topic": "US Yields / Treasury",
                "published_at": (now_next - timedelta(minutes=25)).isoformat(),
                "updated_at": (now_next - timedelta(minutes=25)).isoformat(),
                "credibility_tier": 2,
                "relevance_score": 75,
                "integrity_status": "VERIFIED",
                "sentiment": {"direction": "POTENTIAL BEARISH"},
            }
            res2 = eng.evaluate(
                now=now_next,
                state=state_empty,
                gold_state={"status": "READY", "articles": [art_fresh_2m, art_stale_25m, art_1432, art_1425]},
            )
            self.assertEqual(len(res2["gold_alerts"]), 1)
            self.assertIn("Gold surges above $3,800", res2["gold_alerts"][0])

        # 3) Filter Telegram untuk GOLD NEWS: tolak NEUTRAL & UNCONFIRMED secara default, loloskan BULLISH/BEARISH
        self.cfg_state["TELEGRAM_NOTIFY_NEWS"] = True
        self.cfg_state["TELEGRAM_NOTIFY_GOLD_NEWS"] = True
        self.cfg_state["TELEGRAM_NOTIFY_GOLD_NEWS_ONLY_DIRECTIONAL"] = True
        self.http.calls.clear()

        neutral_alert = (
            "[GOLD NEWS] NEW | US Dollar / DXY | Potential Impact: NEUTRAL\n"
            "  Forex Today: US Dollar holds steady to start critical Fed week | FXStreet (07-Dec 14:32 WIB)"
        )
        unconfirmed_alert = (
            "[GOLD NEWS] NEW | US Employment (NFP) | Potential Impact: UNCONFIRMED\n"
            "  Euro holds marginal gains despite downbeat German Factory Orders | FXStreet (07-Dec 14:25 WIB)"
        )
        bullish_alert = (
            "[GOLD NEWS] NEW | Fed Rate / Powell | Potential Impact: POTENTIAL BULLISH\n"
            "  Gold surges above $3,800 after surprise Fed dovish signal | FXStreet (07-Dec 14:40 WIB)"
        )
        bearish_alert = (
            "[GOLD NEWS] NEW | US Yields / Treasury | Potential Impact: POTENTIAL BEARISH\n"
            "  US 10Y Treasury yields jump on hawkish Fed remarks | FXStreet (07-Dec 14:40 WIB)"
        )
        self.assertFalse(self.bot.notify_news_alert(neutral_alert))
        self.assertFalse(self.bot.notify_news_alert(unconfirmed_alert))
        self.assertTrue(self.bot.notify_news_alert(bullish_alert))
        self.assertTrue(self.bot.notify_news_alert(bearish_alert))

        # Jika ONLY_DIRECTIONAL=False, NEUTRAL diizinkan
        self.cfg_state["TELEGRAM_NOTIFY_GOLD_NEWS_ONLY_DIRECTIONAL"] = False
        self.assertTrue(self.bot.notify_news_alert(neutral_alert + " [OPT]"))

        # Jika TELEGRAM_NOTIFY_GOLD_NEWS=False, semua GOLD NEWS diblokir tapi US NEWS ALERT pra-rilis tetap lolos
        self.cfg_state["TELEGRAM_NOTIFY_GOLD_NEWS"] = False
        self.assertFalse(self.bot.notify_news_alert(bullish_alert + " [BLOCKED]"))
        self.assertTrue(
            self.bot.notify_news_alert(
                "[US NEWS ALERT] HIGH IMPACT | FOMC Statement | T-15m (HIGH ALERT)\n"
                "RELEASE : 02:00 WIB | SOURCE: VERIFIED (Fed)"
            )
        )
        self.bot._send_queue.join()


if __name__ == "__main__":
    unittest.main()
