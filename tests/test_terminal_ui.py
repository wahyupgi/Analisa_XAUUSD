# -*- coding: utf-8 -*-
"""
Unit tests untuk modules/terminal_ui.py (perbaikan flicker/buka-tutup CMD Windows conhost).
"""
import io
import os
import sys
import unittest
from unittest import mock

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from modules import terminal_ui


class _FakeTTYStream(io.StringIO):
    def __init__(self):
        super().__init__()
        self.writes = []

    def isatty(self):
        return True

    def write(self, s):
        self.writes.append(s)
        return super().write(s)


class TestTerminalUIConhostFlickerFix(unittest.TestCase):
    def setUp(self):
        self._orig_stream = terminal_ui._CONSOLE_STREAM
        self._orig_inst = terminal_ui._CONSOLE_INSTANCE
        terminal_ui._CONSOLE_STREAM = None
        terminal_ui._CONSOLE_INSTANCE = None

    def tearDown(self):
        terminal_ui._CONSOLE_STREAM = self._orig_stream
        terminal_ui._CONSOLE_INSTANCE = self._orig_inst

    def test_get_console_enables_ansi_and_replaces_stale_legacy_console(self):
        stream = _FakeTTYStream()
        stale = mock.Mock()
        stale.legacy_windows = True
        terminal_ui._CONSOLE_STREAM = stream
        terminal_ui._CONSOLE_INSTANCE = stale

        with mock.patch.object(terminal_ui.os, "name", "nt"), \
             mock.patch.object(terminal_ui, "_enable_windows_ansi", return_value=True) as m_ansi, \
             mock.patch.object(terminal_ui, "Console", return_value=mock.Mock(legacy_windows=False)) as m_con:
            con = terminal_ui._get_console(stream)

        m_ansi.assert_called_once()
        m_con.assert_called_once()
        self.assertFalse(m_con.call_args.kwargs.get("legacy_windows"))
        self.assertIsNot(con, stale)

    def test_conhost_uses_single_write_ansi_without_pre_erase_and_clamps_height(self):
        stream = _FakeTTYStream()
        clean_env = {
            k: v for k, v in os.environ.items()
            if k not in ("WT_SESSION", "TERM_PROGRAM", "ConEmuPID", "ANSICON", "NO_COLOR", "NO_LIVE_DASHBOARD", "TERM")
        }
        meta = {
            "feed_status": "OPEN",
            "price_direction": "UP",
            "change_direction": "UP",
            "spread_wide": False,
            "header_idx": 0,
            "sym_span": (0, 7),
            "status_span": (8, 19),
            "price_rows": [(1, 0, "change")],
        }
        dash_1 = "\n".join([
            "XAUUSDc MARKET OPEN",
            "3677.690  +17.186 (+0.47%)",
            "MARKET BIAS : H4=BEARISH",
            "TRADE PLAN  : BUY",
        ])
        dash_2 = "\n".join([
            "XAUUSDc MARKET OPEN",
            "3678.120  +17.616 (+0.48%)",
            "MARKET BIAS : H4=BEARISH",
            "TRADE PLAN  : BUY READY",
        ])

        with mock.patch.dict(os.environ, clean_env, clear=True), \
             mock.patch.object(terminal_ui.os, "name", "nt"), \
             mock.patch.object(terminal_ui, "_enable_windows_ansi", return_value=True), \
             mock.patch.object(terminal_ui, "get_terminal_width", return_value=80), \
             mock.patch.object(terminal_ui, "get_terminal_height", return_value=24):
            dash = terminal_ui.LiveTerminalDashboard(stream=stream)
            dash.start()
            self.assertTrue(dash._use_ansi_live)
            self.assertFalse(dash._use_rich_live)
            self.assertIn("\x1b[?25l", stream.writes[0])

            stream.writes.clear()
            dash.update(dash_1, widget_meta=meta)
            self.assertEqual(len(stream.writes), 1)
            frame1 = stream.writes[0]
            self.assertIn("\x1b[0m\x1b[K", frame1)
            self.assertIn("\x1b[", frame1)
            self.assertNotIn("\x1b[2K", frame1)

            stream.writes.clear()
            dash.update(dash_2, widget_meta=meta)
            self.assertEqual(len(stream.writes), 1)
            frame2 = stream.writes[0]
            self.assertTrue(frame2.startswith("\x1b[4A\r"))
            self.assertNotIn("\x1b[2K", frame2)
            self.assertIn("\x1b[0m\x1b[K", frame2)

            # Event emission juga 1x write dan menjaga _ansi_lines tetap konsisten
            stream.writes.clear()
            dash.emit_event("SIGNAL BUY VALID @ 3678.12")
            self.assertEqual(len(stream.writes), 1)
            self.assertTrue(stream.writes[0].startswith("\x1b[4A\r"))

            # Clamping saat tinggi terminal lebih pendek dari jumlah baris dashboard
            long_dash = "\n".join(f"LINE {i} BUY" for i in range(15))
            with mock.patch.object(terminal_ui, "get_terminal_height", return_value=8):
                stream.writes.clear()
                dash.update(long_dash)
                self.assertEqual(len(stream.writes), 1)
                self.assertEqual(dash._ansi_lines, 7)
                self.assertIn("perbesar tinggi jendela terminal", stream.writes[0])

            stream.writes.clear()
            dash.stop()
            self.assertIn("\x1b[?25h", "".join(stream.writes))

    def test_windows_terminal_keeps_rich_live_mode(self):
        stream = _FakeTTYStream()
        wt_env = {k: v for k, v in os.environ.items() if k not in ("NO_LIVE_DASHBOARD", "NO_COLOR", "TERM")}
        wt_env["WT_SESSION"] = "1"
        with mock.patch.dict(os.environ, wt_env, clear=True), \
             mock.patch.object(terminal_ui.os, "name", "nt"), \
             mock.patch.object(terminal_ui, "_enable_windows_ansi", return_value=True), \
             mock.patch.object(terminal_ui, "Live") as m_live:
            m_live_inst = mock.Mock()
            m_live.return_value = m_live_inst
            dash = terminal_ui.LiveTerminalDashboard(stream=stream)
            dash.start()
            self.assertTrue(dash._use_rich_live)
            self.assertFalse(dash._use_ansi_live)
            m_live_inst.start.assert_called_once()
            dash.stop()
            m_live_inst.stop.assert_called_once()


if __name__ == "__main__":
    unittest.main()
