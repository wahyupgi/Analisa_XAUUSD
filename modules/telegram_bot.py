# -*- coding: utf-8 -*-
"""
modules/telegram_bot.py
Integrasi Telegram Bot 2-arah untuk XAUUSD SMC Adaptive Auto Trading System:
- Outbound: notifikasi async non-blocking saat order tereksekusi (Market/Limit/Scale-in) & cancel pending.
- Inbound : polling command terotorisasi (/status, /positions, /orders, /risk, /auto off, /emergency, /start, /help).
- Keamanan: token tidak pernah diekspos mentah, /auto real ditolak dari Telegram, & order manual tidak pernah disentuh.
"""
from __future__ import annotations

import html
import queue
import re
import threading
import time
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Set

import requests

from modules.config import get_telegram_config, set_env_value
from modules.utils import _catat_error

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
_CHAT_ID_RE = re.compile(r"^-?\d+$")

_TELEGRAM_BOT_COMMANDS: List[Dict[str, str]] = [
    {"command": "status", "description": "Status auto trading & evaluasi zona"},
    {"command": "positions", "description": "Posisi aktif MT5 (Scanner vs Manual)"},
    {"command": "orders", "description": "Pending order aktif MT5"},
    {"command": "risk", "description": "Audit risiko, exposure & kuota harian"},
    {"command": "journal", "description": "Analitik jurnal eksekusi auto trading"},
    {"command": "scan", "description": "Scan zona SMC (tambah 'detail' untuk lengkap)"},
    {"command": "scan_detail", "description": "Scan SMC detail & audit lengkap"},
    {"command": "snr", "description": "Scan SNR (Support & Resistance)"},
    {"command": "snr_detail", "description": "Scan SNR detail (22 bagian audit)"},
    {"command": "scan_all", "description": "Scan gabungan SMC + SNR"},
    {"command": "scan_all_detail", "description": "Scan gabungan SMC + SNR detail"},
    {"command": "zona", "description": "Cek zona Supply & Demand SMC aktif"},
    {"command": "diag", "description": "Diagnostik filter & zona SMC"},
    {"command": "refresh", "description": "Perbarui analisis market terkini"},
    {"command": "pantau", "description": "Unified Monitor 1 siklus (SMC+SNR+Auto)"},
    {"command": "pantau_detail", "description": "Unified Monitor 1 siklus detail"},
    {"command": "pantau_smc", "description": "Monitor SMC 1 siklus"},
    {"command": "pantau_snr", "description": "Monitor SNR 1 siklus"},
    {"command": "news", "description": "Kalender ekonomi AS & berita emas"},
    {"command": "amd", "description": "Sesi trading & fase PO3/AMD"},
    {"command": "audit", "description": "Audit akun MT5, pending & ADR"},
    {"command": "jurnal", "description": "Rekap jurnal sinyal XAUUSD"},
    {"command": "sinyal", "description": "Cek status sinyal & zona tersimpan"},
    {"command": "chart", "description": "Cek status MT5 Chart Overlay"},
    {"command": "dryrun", "description": "Aktifkan simulasi DRY_RUN"},
    {"command": "demo", "description": "Aktifkan FULL_AUTO akun DEMO"},
    {"command": "semi", "description": "Aktifkan mode SEMI_AUTO"},
    {"command": "approve", "description": "Setujui setup antrean SEMI_AUTO"},
    {"command": "reject", "description": "Tolak setup antrean SEMI_AUTO"},
    {"command": "be", "description": "Geser SL posisi scanner ke BE+ (/be [ticket])"},
    {"command": "cancel", "description": "Batalkan pending scanner (/cancel [ticket])"},
    {"command": "close", "description": "Tutup posisi scanner (/close [ticket] confirm)"},
    {"command": "loose", "description": "Cek atau ubah LOOSE mode (on/off)"},
    {"command": "off", "description": "Matikan auto trading & cancel pending"},
    {"command": "emergency", "description": "Emergency halt (stop & cancel pending)"},
    {"command": "help", "description": "Daftar lengkap perintah bot Telegram"},
    {"command": "id", "description": "Cek Chat ID Telegram Anda"},
]

_TELEGRAM_HELP_TEXT = (
    "<b>🤖 XAUUSD SMC Auto Bot — Daftar Perintah</b>\n\n"
    "<b>📊 Analysis &amp; Scan</b>\n"
    "/scan — Scan zona SMC (<code>detail|smc|snr|all</code>)\n"
    "/scan_detail — Scan SMC detail &amp; audit lengkap\n"
    "/snr — Scan SNR independen (<code>/snr detail</code>)\n"
    "/snr_detail — Scan SNR detail (22 bagian audit)\n"
    "/scan_all — Scan gabungan SMC + SNR\n"
    "/scan_all_detail — Scan gabungan SMC + SNR detail\n"
    "/zona — Cek zona Supply &amp; Demand SMC aktif\n"
    "/diag — Diagnostik filter dan zona SMC\n"
    "/refresh — Perbarui analisa scanner market terkini\n\n"
    "<b>📡 Monitoring (1 Siklus)</b>\n"
    "/pantau — Unified Monitor (SMC + SNR + Auto)\n"
    "/pantau_detail — Unified Monitor detail\n"
    "/pantau_smc — Monitor SMC (<code>/pantau_smc detail</code>)\n"
    "/pantau_snr — Monitor SNR (<code>/pantau_snr detail</code>)\n\n"
    "<b>⚙️ Auto Trading</b>\n"
    "/status — Status monitor &amp; evaluasi zona\n"
    "/positions — Posisi terbuka MT5 (Scanner vs Manual)\n"
    "/orders — Pending order aktif MT5\n"
    "/risk — Audit risiko, exposure &amp; kuota harian\n"
    "/journal — Analitik jurnal eksekusi auto trading\n"
    "/dryrun — Mode simulasi DRY_RUN (tanpa kirim order)\n"
    "/demo — Mode FULL_AUTO pada akun DEMO\n"
    "/semi — Mode SEMI_AUTO (perlu persetujuan)\n"
    "/approve — Setujui setup antrean (<code>/approve [id]</code>)\n"
    "/reject — Tolak setup antrean (<code>/reject [id]</code>)\n"
    "/be — Geser SL posisi scanner ke BE+ (<code>/be [ticket]</code>)\n"
    "/cancel — Batalkan pending scanner (<code>/cancel [ticket]</code>)\n"
    "/close — Tutup posisi scanner (<code>/close [ticket] confirm</code>)\n"
    "/loose — Cek/ubah mode loose (<code>/loose [on|off]</code>)\n"
    "/off — Matikan auto trading &amp; cancel pending\n"
    "/emergency — Stop darurat &amp; cancel pending\n"
    "<i>(Tambah <code>/emergency close confirm</code> untuk + tutup posisi scanner)</i>\n\n"
    "<b>📰 Market &amp; Utility</b>\n"
    "/news — Kalender AS &amp; berita emas (<code>detail|refresh</code>)\n"
    "/amd — Sesi trading &amp; fase PO3/AMD (<code>detail</code>)\n"
    "/audit — Audit akun MT5, pending order &amp; ADR\n"
    "/jurnal — Rekap jurnal sinyal XAUUSD\n"
    "/sinyal — Status sinyal &amp; zona tersimpan\n"
    "/chart — Status MT5 Chart Overlay\n"
    "/ambil — Tandai sinyal diambil (<code>/ambil &lt;no&gt;</code>)\n"
    "/skip — Batalkan tanda diambil (<code>/skip &lt;no&gt;</code>)\n"
    "/id — Cek Chat ID Telegram Anda\n"
    "/help — Tampilkan daftar perintah ini\n\n"
    "🔒 <i>Keamanan: Aktivasi akun REAL (<code>auto real</code> / <code>auto on</code>) wajib lewat CLI lokal.</i>"
)


def mask_telegram_token(token: str) -> str:
    """Samarkan token bot Telegram agar aman ditampilkan di CLI/log."""
    raw = str(token or "").strip()
    if not raw:
        return "(kosong)"
    if ":" in raw:
        bot_id, secret = raw.split(":", 1)
        sec_tail = secret[-4:] if len(secret) >= 4 else "****"
        return f"{bot_id}:****{sec_tail}"
    if len(raw) <= 8:
        return "****"
    return f"{raw[:4]}****{raw[-4:]}"


def parse_allowed_chat_ids(raw: str) -> Set[str]:
    """Parse daftar TELEGRAM_CHAT_ID (dipisah koma atau titik koma) menjadi set string."""
    out: Set[str] = set()
    for part in re.split(r"[,;\s]+", str(raw or "").strip()):
        tok = part.strip()
        if tok and _CHAT_ID_RE.match(tok):
            out.add(tok)
    return out


def strip_ansi_codes(text: str) -> str:
    """Hilangkan escape sequence warna ANSI sebelum dikirim ke Telegram."""
    return _ANSI_RE.sub("", str(text or ""))


def split_telegram_message(text: str, max_len: int = 3900) -> List[str]:
    """Pecah pesan panjang agar selalu berada di bawah batas 4096 karakter Telegram."""
    clean = strip_ansi_codes(text).strip()
    if not clean:
        return []
    limit = max(200, min(4000, int(max_len or 3900)))
    if len(clean) <= limit:
        return [clean]

    chunks: List[str] = []
    remaining = clean
    while remaining:
        if len(remaining) <= limit:
            chunks.append(remaining)
            break
        split_at = remaining.rfind("\n", 0, limit)
        if split_at < limit // 3:
            split_at = remaining.rfind(" ", 0, limit)
        if split_at < limit // 3:
            split_at = limit
        chunk = remaining[:split_at].rstrip()
        if chunk:
            chunks.append(chunk)
        remaining = remaining[split_at:].lstrip("\n")
    return chunks


def _redact_token_text(msg: str, token: str) -> str:
    txt = str(msg or "")
    tok = str(token or "").strip()
    if tok and tok in txt:
        txt = txt.replace(tok, mask_telegram_token(tok))
    return txt


_DIVIDER_RE = re.compile(r"^[\s=\-─═_]{6,}$")
_KV_RE = re.compile(r"^([A-Za-z][A-Za-z0-9 _/\-\.\(\)#]{1,36}?)\s+:\s+(.+)$")
_SECTION_HEADER_RE = re.compile(r"^(\[[A-Za-z0-9 _/+\-]+\]|[A-Z0-9 _/+\-]{3,40}:)$")
_STATUS_TAG_RE = re.compile(r"(\[(?:ERROR|GAGAL|DITOLAK|DISCONNECTED|BERHASIL|AKTIF|NONAKTIF|OK|WAIT|BLOCKED|WARNING|PERINGATAN)\])")
_HTML_TAG_RE = re.compile(r"</?(?:b|i|code|pre|u|s|a)(?:\s+[^>]*)?>")


def _strip_html_tags(text: str) -> str:
    """Hilangkan tag HTML sederhana Telegram untuk fallback plain-text."""
    return html.unescape(_HTML_TAG_RE.sub("", str(text or "")))


def format_cli_output_for_telegram(text: str) -> str:
    """Rapikan output CLI agar mudah dibaca di Telegram (mobile & desktop) dengan HTML ringan."""
    clean = strip_ansi_codes(text).strip()
    if not clean:
        return ""

    raw_lines = clean.splitlines()
    out_lines: List[str] = []
    n = len(raw_lines)
    i = 0

    while i < n:
        line = raw_lines[i].rstrip()
        stripped = line.strip()

        # 1) Banner 3-baris: divider + judul + divider
        if (
            _DIVIDER_RE.match(stripped)
            and i + 2 < n
            and raw_lines[i + 1].strip()
            and not _DIVIDER_RE.match(raw_lines[i + 1].strip())
            and _DIVIDER_RE.match(raw_lines[i + 2].strip())
        ):
            title = html.escape(raw_lines[i + 1].strip(), quote=False)
            if out_lines and out_lines[-1] != "":
                out_lines.append("")
            out_lines.append(f"<b>📌 {title}</b>")
            i += 3
            continue

        # 2) Garis pemisah panjang (==== / ----)
        if _DIVIDER_RE.match(stripped):
            if not out_lines or i == n - 1:
                i += 1
                continue
            if out_lines[-1] not in ("", "────────────"):
                out_lines.append("────────────")
            i += 1
            continue

        # 3) Baris kosong (maksimal 1 berturut-turut)
        if not stripped:
            if out_lines and out_lines[-1] != "":
                out_lines.append("")
            i += 1
            continue

        # 4) Pasangan Key : Value dengan spasi padding
        kv_match = _KV_RE.match(stripped)
        if kv_match:
            key_raw = kv_match.group(1).strip()
            val_raw = kv_match.group(2).strip()
            if key_raw.lower() not in ("http", "https"):
                key_esc = html.escape(key_raw, quote=False)
                val_esc = html.escape(val_raw, quote=False)
                val_esc = _STATUS_TAG_RE.sub(r"<b>\1</b>", val_esc)
                out_lines.append(f"• <b>{key_esc}:</b> {val_esc}")
                i += 1
                continue

        # 5) Sub-header / judul seksi
        if _SECTION_HEADER_RE.match(stripped):
            hdr_esc = html.escape(stripped, quote=False)
            out_lines.append(f"<b>{hdr_esc}</b>")
            i += 1
            continue

        # 6) Bullet dash "- item" -> "• item"
        if stripped.startswith("- "):
            item_esc = html.escape(stripped[2:].strip(), quote=False)
            item_esc = _STATUS_TAG_RE.sub(r"<b>\1</b>", item_esc)
            out_lines.append(f"• {item_esc}")
            i += 1
            continue

        # 7) Baris biasa (pertahankan indentasi ringan jika ada, tapi rapikan spasi berlebih)
        escaped = html.escape(stripped, quote=False)
        escaped = _STATUS_TAG_RE.sub(r"<b>\1</b>", escaped)
        out_lines.append(escaped)
        i += 1

    while out_lines and out_lines[-1] in ("", "────────────"):
        out_lines.pop()
    while out_lines and out_lines[0] in ("", "────────────"):
        out_lines.pop(0)

    return "\n".join(out_lines)


def format_execution_notification(
    exec_result: Dict[str, Any],
    validation_result: Dict[str, Any],
    acc_info: Optional[Dict[str, Any]] = None,
    is_scale_in: bool = False,
) -> str:
    """Format ringkas hasil eksekusi order terverifikasi broker untuk Telegram (HTML)."""
    ex = exec_result or {}
    val = validation_result or {}
    acc = acc_info or {}
    plan = val.get("trade_plan") or {}
    zone = val.get("zone") or {}
    triggers = val.get("triggers") or {}

    direction = str(plan.get("direction") or val.get("direction") or "-").upper()
    exec_type = str(plan.get("order_type") or plan.get("execution_type") or "MARKET").upper()
    entry_mode = str(val.get("entry_mode") or "-").upper()
    symbol = str(val.get("symbol") or acc.get("symbol") or "XAUUSDc")

    is_sim = bool(ex.get("simulated"))
    is_reconciled = bool(ex.get("reconciled"))
    is_partial = bool(ex.get("partial_fill"))
    state_u = str(ex.get("state") or "").upper()
    is_limit = ("LIMIT" in exec_type) or (state_u == "ORDER_PLACED")

    if is_sim:
        header = f"🧪 SIMULASI DRY_RUN — {direction} {'LIMIT' if is_limit else 'MARKET'} (TIDAK DIKIRIM KE MT5)"
    elif is_scale_in:
        header = f"➕ SCALE-IN {direction} {'LIMIT' if is_limit else 'MARKET'} TERKONFIRMASI"
    elif is_limit:
        header = f"📌 {direction} LIMIT TERPASANG"
    else:
        header = f"✅ {direction} MARKET TERBUKA"

    flags: List[str] = []
    if is_partial:
        flags.append("PARTIAL FILL")
    if is_reconciled:
        flags.append("RECONCILED")
    if flags:
        header = f"{header} [{', '.join(flags)}]"

    entry_px = ex.get("simulated_entry") if is_sim else ex.get("actual_entry")
    if entry_px is None:
        entry_px = ex.get("planned_entry") or plan.get("entry") or 0.0
    sl_px = ex.get("sl") if is_sim else ex.get("actual_sl")
    if sl_px is None:
        sl_px = plan.get("sl") or 0.0
    tp_px = ex.get("tp") if is_sim else ex.get("actual_tp")
    if tp_px is None:
        tp_px = plan.get("tp") or plan.get("tp1") or 0.0

    lot_act = ex.get("simulated_lot") if is_sim else ex.get("actual_lot")
    if lot_act is None:
        lot_act = ex.get("final_lot") or (val.get("lot_decision") or {}).get("final_lot") or 0.0
    target_lot = ex.get("target_lot") or (val.get("lot_decision") or {}).get("target_lot") or lot_act
    actual_rr = ex.get("actual_rr") or plan.get("rr") or 0.0

    ticket = ex.get("position_ticket") or ex.get("order_ticket") or "-"
    setup_id = html.escape(str(ex.get("setup_id") or val.get("setup_id") or "-"), quote=False)
    acc_mode = html.escape(str(acc.get("account_mode") or "UNKNOWN").upper(), quote=False)
    cur = html.escape(str(acc.get("currency") or "UNIT"), quote=False)
    z_tf = html.escape(str(zone.get("timeframe") or "-"), quote=False)
    z_grade = html.escape(str(zone.get("grade") or "-"), quote=False)
    try:
        z_score = f"{float(zone.get('score') or 0.0):.1f}"
    except (TypeError, ValueError):
        z_score = "-"
    trig = html.escape(str(triggers.get("primary_trigger") or "-"), quote=False)
    sym_esc = html.escape(symbol, quote=False)
    mode_esc = html.escape(entry_mode, quote=False)

    lines = [
        f"<b>{html.escape(header, quote=False)}</b>",
        f"<code>{sym_esc}</code> · {acc_mode} ({cur}) · <code>#{html.escape(str(ticket), quote=False)}</code>",
        "",
        "<b>📊 Detail Order</b>",
        f"• <b>Entry:</b> <code>{float(entry_px):.2f}</code>",
        f"• <b>SL:</b> <code>{float(sl_px):.2f}</code>  |  <b>TP:</b> <code>{float(tp_px):.2f}</code>",
        f"• <b>Lot:</b> <code>{float(lot_act):.2f}</code> (Target: <code>{float(target_lot):.2f}</code>)  |  <b>RR:</b> <code>1:{float(actual_rr):.2f}</code>",
        "",
        "<b>🎯 Zona &amp; Trigger</b>",
        f"• <b>Zona:</b> {z_tf} Grade {z_grade} (Score <code>{z_score}</code>)",
        f"• <b>Mode:</b> {mode_esc}  |  <b>Trigger:</b> {trig}",
        f"• <b>Setup:</b> <code>{setup_id}</code>",
    ]
    if not is_sim:
        lines.append(
            f"<i>Broker: retcode={html.escape(str(ex.get('retcode', '-')), quote=False)} | Slip={float(ex.get('slippage') or 0.0):.2f} | {float(ex.get('latency_ms') or 0.0):.1f} ms</i>"
        )
    else:
        lines.append(f"<i>Latency: {float(ex.get('latency_ms') or 0.0):.1f} ms</i>")
    return "\n".join(lines)


def format_pending_cancelled_notification(
    ticket: int,
    symbol: str,
    reason: str,
    order_info: Optional[Dict[str, Any]] = None,
    cancel_result: Optional[Dict[str, Any]] = None,
) -> str:
    """Format ringkas pembatalan pending order scanner untuk Telegram (HTML)."""
    oi = order_info or {}
    cr = cancel_result or {}
    o_type = oi.get("type")
    if o_type == 2:
        type_lbl = "BUY LIMIT"
    elif o_type == 3:
        type_lbl = "SELL LIMIT"
    else:
        type_lbl = "PENDING ORDER"

    sym_esc = html.escape(str(symbol or oi.get("symbol") or "XAUUSDc"), quote=False)
    reason_esc = html.escape(str(reason or cr.get("reason") or "CANCELLED"), quote=False)

    lines = [
        f"<b>🚫 PENDING ORDER DIBATALKAN ({type_lbl})</b>",
        f"<code>{sym_esc}</code> · <code>#{ticket}</code>",
        "",
    ]
    if oi.get("price_open"):
        vol = float(oi.get("volume") or 0.0)
        lines.append(f"• <b>Detail:</b> <code>{vol:.2f}</code> lot @ <code>{float(oi.get('price_open') or 0.0):.2f}</code>")
        lines.append(f"• <b>SL / TP:</b> <code>{float(oi.get('sl') or 0.0):.2f}</code> / <code>{float(oi.get('tp') or 0.0):.2f}</code>")
    lines.append(f"• <b>Alasan:</b> <code>{reason_esc}</code>")
    if cr.get("retcode") is not None:
        lines.append(f"<i>Broker: retcode={html.escape(str(cr.get('retcode')), quote=False)}</i>")
    return "\n".join(lines)


def format_news_alert_notification(alert_text: str) -> str:
    """Format alert US News (pra-rilis / pasca-rilis) & Gold News untuk Telegram (HTML)."""
    raw = strip_ansi_codes(alert_text).strip()
    if not raw:
        return ""
    lines_in = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    first = lines_in[0] if lines_in else ""
    first_up = first.upper()

    if "[US NEWS ALERT]" in first_up:
        if "HIGH ALERT" in first_up or "IMMINENT" in first_up or "FINAL WARNING" in first_up:
            icon = "🚨"
        elif "CAUTION" in first_up:
            icon = "⚠️"
        else:
            icon = "⏰"
        out = [f"<b>{icon} {html.escape(first, quote=False)}</b>"]
    elif "[US NEWS UPDATE]" in first_up:
        out = [f"<b>📊 {html.escape(first, quote=False)}</b>"]
    elif "[GOLD NEWS]" in first_up:
        out = [f"<b>📰 {html.escape(first, quote=False)}</b>"]
    else:
        out = [f"<b>📢 {html.escape(first, quote=False)}</b>"]

    for ln in lines_in[1:]:
        kv = _KV_RE.match(ln)
        if kv:
            k_esc = html.escape(kv.group(1).strip(), quote=False)
            v_esc = html.escape(kv.group(2).strip(), quote=False)
            out.append(f"• <b>{k_esc}:</b> {v_esc}")
        else:
            out.append(f"• {html.escape(ln, quote=False)}")
    return "\n".join(out)


class TelegramBotService:
    """Layanan Telegram Bot 2-arah (outbound queue async + inbound command poller)."""

    def __init__(
        self,
        cfg_loader: Callable[[], Dict[str, Any]] = get_telegram_config,
        http_client: Any = None,
        command_handler: Optional[Callable[[str], Dict[str, Any]]] = None,
        env_setter: Callable[[str, str], bool] = set_env_value,
    ):
        self._cfg_loader = cfg_loader
        self._custom_http = http_client
        self._http = http_client or requests
        self._http_local = threading.local()
        self._command_handler = command_handler
        self._env_setter = env_setter

        self._send_queue: "queue.Queue[Dict[str, Any]]" = queue.Queue(maxsize=200)
        self._stop_event = threading.Event()
        self._sender_lock = threading.Lock()
        self._sender_thread: Optional[threading.Thread] = None
        self._poll_thread: Optional[threading.Thread] = None
        self._news_thread: Optional[threading.Thread] = None
        self._poll_lock = threading.Lock()

        self._offset: Optional[int] = None
        self._commands_registered: bool = False
        self._seen_chats: Dict[str, Dict[str, Any]] = {}
        self._seen_lock = threading.Lock()
        self._news_lock = threading.Lock()
        self._sent_news_alerts: Dict[str, float] = {}
        self._last_news_poll_mono: float = 0.0
        self._last_error: str = ""
        self._last_send_ok_at: str = ""

    def _get_cfg(self) -> Dict[str, Any]:
        cfg = dict(self._cfg_loader() or {})
        return cfg

    def _run_command(self, cmd_str: str) -> Dict[str, Any]:
        if callable(self._command_handler):
            return self._command_handler(cmd_str)
        low = str(cmd_str or "").strip().lower()
        if low == "auto" or low.startswith("auto "):
            from modules.execution_monitor import handle_auto_cli_command
            return handle_auto_cli_command(cmd_str, input_fn=None)
        from xauusd1 import execute_cli_command
        return execute_cli_command(cmd_str)

    def register_bot_commands(self) -> Dict[str, Any]:
        """Daftarkan daftar command `/` clickable ke menu bot Telegram (setMyCommands)."""
        res = self._api_call(
            "setMyCommands",
            payload={"commands": _TELEGRAM_BOT_COMMANDS},
            timeout=8.0,
        )
        if res.get("ok"):
            self._commands_registered = True
        return res

    def _get_http_client(self) -> Any:
        """Gunakan requests.Session() per thread (HTTP Keep-Alive) untuk koneksi Telegram cepat."""
        if self._custom_http is not None:
            return self._custom_http
        sess = getattr(self._http_local, "session", None)
        if sess is None:
            sess = requests.Session()
            self._http_local.session = sess
        return sess

    def _send_typing(self, chat_id: str) -> None:
        if self._custom_http is not None:
            try:
                self._api_call("sendChatAction", payload={"chat_id": chat_id, "action": "typing"}, timeout=3.0)
            except Exception:
                pass
            return

        def _bg_typing() -> None:
            try:
                self._api_call("sendChatAction", payload={"chat_id": chat_id, "action": "typing"}, timeout=2.5)
            except Exception:
                pass

        threading.Thread(target=_bg_typing, name="xauusd-tg-typing", daemon=True).start()

    def _api_call(self, method: str, payload: Optional[Dict[str, Any]] = None, timeout: float = 10.0) -> Dict[str, Any]:
        cfg = self._get_cfg()
        token = str(cfg.get("TELEGRAM_BOT_TOKEN") or "").strip()
        if not token:
            return {"ok": False, "status_code": 0, "error": "TELEGRAM_BOT_TOKEN belum diisi"}

        url = f"https://api.telegram.org/bot{token}/{method}"
        try:
            resp = self._get_http_client().post(url, json=(payload or {}), timeout=timeout)
            status_code = int(getattr(resp, "status_code", 0) or 0)
            data: Dict[str, Any] = {}
            try:
                parsed = resp.json()
                if isinstance(parsed, dict):
                    data = parsed
            except Exception:
                data = {}
            ok = bool(status_code == 200 and data.get("ok", True))
            err = ""
            if not ok:
                err = str(data.get("description") or getattr(resp, "text", "") or f"HTTP {status_code}")
                err = _redact_token_text(err, token)
                self._last_error = err
            return {"ok": ok, "status_code": status_code, "data": data, "result": data.get("result"), "error": err}
        except Exception as exc:
            err = _redact_token_text(f"{type(exc).__name__}: {exc}", token)
            self._last_error = err
            return {"ok": False, "status_code": 0, "data": {}, "result": None, "error": err}

    # -------------------------------------------------------------------------
    # LIFECYCLE (SENDER + POLLER THREADS)
    # -------------------------------------------------------------------------
    def _ensure_sender_started(self) -> None:
        with self._sender_lock:
            if self._sender_thread is not None and self._sender_thread.is_alive():
                return
            self._stop_event.clear()
            self._sender_thread = threading.Thread(
                target=self._sender_loop,
                name="xauusd-telegram-sender",
                daemon=True,
            )
            self._sender_thread.start()

    def start(self) -> bool:
        """Mulai sender queue dan polling 2-arah bila Telegram aktif."""
        cfg = self._get_cfg()
        if not cfg.get("TELEGRAM_ENABLED") or not cfg.get("TELEGRAM_BOT_TOKEN"):
            return False
        self._stop_event.clear()
        self._ensure_sender_started()
        if cfg.get("TELEGRAM_POLLING_ENABLED", True):
            self.start_polling()
        if cfg.get("TELEGRAM_NOTIFY_NEWS", True) and self._custom_http is None:
            self.start_news_poller()
        return True

    def start_news_poller(self) -> bool:
        """Jalankan poller notifikasi berita secara independen dari timeout getUpdates."""
        cfg = self._get_cfg()
        if not cfg.get("TELEGRAM_ENABLED") or not cfg.get("TELEGRAM_BOT_TOKEN"):
            return False
        if not cfg.get("TELEGRAM_NOTIFY_NEWS", True):
            return False
        if self._news_thread is not None and self._news_thread.is_alive():
            return True
        self._stop_event.clear()
        self._news_thread = threading.Thread(
            target=self._news_poll_loop,
            name="xauusd-telegram-news-poller",
            daemon=True,
        )
        self._news_thread.start()
        return True

    def _news_poll_loop(self) -> None:
        first_run = True
        while not self._stop_event.is_set():
            try:
                self.poll_and_notify_news_alerts(force=first_run)
                first_run = False
            except Exception:
                pass
            cfg = self._get_cfg()
            interval = max(10.0, float(cfg.get("TELEGRAM_NOTIFY_NEWS_INTERVAL_SECONDS", 15) or 15))
            self._stop_event.wait(timeout=interval)

    def start_polling(self) -> bool:
        cfg = self._get_cfg()
        if not cfg.get("TELEGRAM_ENABLED") or not cfg.get("TELEGRAM_BOT_TOKEN"):
            return False
        if not cfg.get("TELEGRAM_POLLING_ENABLED", True):
            return False
        if self._poll_thread is not None and self._poll_thread.is_alive():
            return True
        self._stop_event.clear()
        self._poll_thread = threading.Thread(
            target=self._poll_loop,
            name="xauusd-telegram-poller",
            daemon=True,
        )
        self._poll_thread.start()
        return True

    def stop_polling(self, timeout: float = 2.0) -> None:
        self._stop_event.set()
        if self._poll_thread is not None and self._poll_thread.is_alive():
            self._poll_thread.join(timeout=timeout)
        self._poll_thread = None

    def stop(self, timeout: float = 2.0) -> None:
        self._stop_event.set()
        try:
            self._send_queue.put_nowait({"_stop": True})
        except queue.Full:
            pass
        if self._poll_thread is not None and self._poll_thread.is_alive():
            self._poll_thread.join(timeout=timeout)
        if self._news_thread is not None and self._news_thread.is_alive():
            self._news_thread.join(timeout=timeout)
        if self._sender_thread is not None and self._sender_thread.is_alive():
            self._sender_thread.join(timeout=timeout)
        self._poll_thread = None
        self._news_thread = None
        self._sender_thread = None

    def _sender_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                item = self._send_queue.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                if item.get("_stop"):
                    break
                self.send_message_sync(
                    text=str(item.get("text") or ""),
                    chat_id=item.get("chat_id"),
                    use_html=bool(item.get("use_html", False)),
                )
            except Exception as exc:
                _catat_error("telegram_sender_loop", exc)
            finally:
                self._send_queue.task_done()

    # -------------------------------------------------------------------------
    # OUTBOUND MESSAGING
    # -------------------------------------------------------------------------
    def send_message_sync(
        self,
        text: str,
        chat_id: Optional[str] = None,
        use_html: bool = False,
    ) -> Dict[str, Any]:
        cfg = self._get_cfg()
        if not cfg.get("TELEGRAM_ENABLED", True):
            return {"ok": False, "status_code": 0, "error": "TELEGRAM_ENABLED=false", "sent_chats": []}
        if not cfg.get("TELEGRAM_BOT_TOKEN"):
            return {"ok": False, "status_code": 0, "error": "TELEGRAM_BOT_TOKEN kosong", "sent_chats": []}

        if chat_id is not None and str(chat_id).strip():
            targets = [str(chat_id).strip()]
        else:
            targets = sorted(parse_allowed_chat_ids(cfg.get("TELEGRAM_CHAT_ID", "")))

        if not targets:
            return {"ok": False, "status_code": 0, "error": "TELEGRAM_CHAT_ID belum diset", "sent_chats": []}

        chunks = split_telegram_message(text)
        if not chunks:
            return {"ok": False, "status_code": 0, "error": "Pesan kosong", "sent_chats": []}

        timeout = float(cfg.get("TELEGRAM_SEND_TIMEOUT_SECONDS", 8.0))
        sent_chats: List[str] = []
        last_res: Dict[str, Any] = {"ok": False, "status_code": 0, "error": ""}

        for cid in targets:
            cid_ok = True
            for chunk in chunks:
                payload: Dict[str, Any] = {"chat_id": cid, "text": chunk}
                if use_html:
                    payload["parse_mode"] = "HTML"
                res = self._api_call("sendMessage", payload=payload, timeout=timeout)
                if not res["ok"] and use_html and res.get("status_code") == 400:
                    res = self._api_call(
                        "sendMessage",
                        payload={"chat_id": cid, "text": _strip_html_tags(chunk)},
                        timeout=timeout,
                    )
                last_res = res
                if not res["ok"]:
                    cid_ok = False
                    break
            if cid_ok:
                sent_chats.append(cid)

        overall_ok = len(sent_chats) == len(targets) and len(sent_chats) > 0
        if overall_ok:
            self._last_send_ok_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        return {
            "ok": overall_ok,
            "status_code": last_res.get("status_code", 0),
            "error": "" if overall_ok else str(last_res.get("error") or "Gagal mengirim pesan"),
            "sent_chats": sent_chats,
        }

    def send_async(self, text: str, chat_id: Optional[str] = None, use_html: bool = False) -> bool:
        cfg = self._get_cfg()
        if not cfg.get("TELEGRAM_ENABLED", True) or not cfg.get("TELEGRAM_BOT_TOKEN"):
            return False
        if chat_id is None and not parse_allowed_chat_ids(cfg.get("TELEGRAM_CHAT_ID", "")):
            return False
        if not str(text or "").strip():
            return False
        self._ensure_sender_started()
        try:
            self._send_queue.put_nowait({"text": text, "chat_id": chat_id, "use_html": use_html})
            return True
        except queue.Full:
            return False

    def notify_order_executed(
        self,
        exec_result: Dict[str, Any],
        validation_result: Dict[str, Any],
        acc_info: Optional[Dict[str, Any]] = None,
        is_scale_in: bool = False,
    ) -> bool:
        """Kirim notifikasi eksekusi order secara non-blocking jika syarat terpenuhi."""
        cfg = self._get_cfg()
        if not cfg.get("TELEGRAM_ENABLED", True) or not cfg.get("TELEGRAM_NOTIFY_EXECUTION", True):
            return False
        if not cfg.get("TELEGRAM_BOT_TOKEN") or not parse_allowed_chat_ids(cfg.get("TELEGRAM_CHAT_ID", "")):
            return False

        ex = exec_result or {}
        is_executed = bool(ex.get("executed"))
        is_sim = bool(ex.get("simulated"))
        if not is_executed and not (is_sim and cfg.get("TELEGRAM_NOTIFY_DRY_RUN", False)):
            return False

        msg = format_execution_notification(ex, validation_result, acc_info=acc_info, is_scale_in=is_scale_in)
        return self.send_async(msg, use_html=True)

    def notify_pending_cancelled(
        self,
        ticket: int,
        symbol: str,
        reason: str,
        order_info: Optional[Dict[str, Any]] = None,
        cancel_result: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """Kirim notifikasi cancel pending order secara non-blocking."""
        cfg = self._get_cfg()
        if not cfg.get("TELEGRAM_ENABLED", True) or not cfg.get("TELEGRAM_NOTIFY_EXECUTION", True):
            return False
        if not cfg.get("TELEGRAM_BOT_TOKEN") or not parse_allowed_chat_ids(cfg.get("TELEGRAM_CHAT_ID", "")):
            return False

        cr = cancel_result or {}
        if not cr.get("cancelled"):
            return False
        if str(reason or cr.get("reason") or "").upper() == "ORDER_NOT_ACTIVE":
            return False

        msg = format_pending_cancelled_notification(
            ticket=ticket,
            symbol=symbol,
            reason=reason,
            order_info=order_info,
            cancel_result=cr,
        )
        return self.send_async(msg, use_html=True)

    def notify_news_alert(self, alert_text: str) -> bool:
        """Kirim notifikasi berita (US News pra-rilis/update atau Gold News) secara non-blocking & terdeduplikasi."""
        cfg = self._get_cfg()
        if not cfg.get("TELEGRAM_ENABLED", True) or not cfg.get("TELEGRAM_NOTIFY_NEWS", True):
            return False
        if not cfg.get("TELEGRAM_BOT_TOKEN") or not parse_allowed_chat_ids(cfg.get("TELEGRAM_CHAT_ID", "")):
            return False

        clean = strip_ansi_codes(alert_text).strip()
        if not clean:
            return False

        clean_up = clean.upper()
        if "[US NEWS ALERT]" in clean_up and "POST-RELEASE VOLATILITY" in clean_up and not cfg.get("TELEGRAM_NOTIFY_NEWS_POST_VOLATILITY", False):
            return False
        if "[GOLD NEWS]" in clean_up:
            if not cfg.get("TELEGRAM_NOTIFY_GOLD_NEWS", True):
                return False
            if cfg.get("TELEGRAM_NOTIFY_GOLD_NEWS_ONLY_DIRECTIONAL", True):
                if "POTENTIAL IMPACT: NEUTRAL" in clean_up or "POTENTIAL IMPACT: UNCONFIRMED" in clean_up:
                    return False

        now_m = time.monotonic()
        with self._news_lock:
            last_ts = self._sent_news_alerts.get(clean)
            if last_ts is not None and (now_m - last_ts) < 3600.0:
                return False
            self._sent_news_alerts[clean] = now_m
            if len(self._sent_news_alerts) > 200:
                cutoff = now_m - 7200.0
                for k in list(self._sent_news_alerts.keys()):
                    if self._sent_news_alerts[k] < cutoff:
                        self._sent_news_alerts.pop(k, None)

        msg = format_news_alert_notification(clean)
        return self.send_async(msg, use_html=True)

    def poll_and_notify_news_alerts(self, force: bool = False, alert_engine: Any = None) -> int:
        """Cek us_news_radar (termasuk peringatan T-60m/T-30m/T-15m/T-5m/T-2m) dan kirim ke Telegram jika ada alert baru."""
        cfg = self._get_cfg()
        if not cfg.get("TELEGRAM_ENABLED", True) or not cfg.get("TELEGRAM_NOTIFY_NEWS", True):
            return 0
        if not cfg.get("TELEGRAM_BOT_TOKEN") or not parse_allowed_chat_ids(cfg.get("TELEGRAM_CHAT_ID", "")):
            return 0

        interval = float(cfg.get("TELEGRAM_NOTIFY_NEWS_INTERVAL_SECONDS", 15) or 15)
        now_m = time.monotonic()
        if not force and self._last_news_poll_mono > 0.0 and (now_m - self._last_news_poll_mono) < interval:
            return 0
        self._last_news_poll_mono = now_m

        try:
            if alert_engine is not None:
                ev_res = alert_engine.evaluate() or {}
            else:
                from modules.us_news_radar import get_shared_alert_engine
                ev_res = get_shared_alert_engine().evaluate() or {}
        except Exception:
            return 0

        sent_count = 0
        for al in ev_res.get("alerts") or []:
            if self.notify_news_alert(str(al)):
                sent_count += 1
        return sent_count

    # -------------------------------------------------------------------------
    # INBOUND 2-WAY POLLING & COMMAND DISPATCH
    # -------------------------------------------------------------------------
    def _record_seen_chat(self, msg: Dict[str, Any]) -> None:
        chat = msg.get("chat") or {}
        cid = str(chat.get("id") or "").strip()
        if not cid:
            return
        sender = msg.get("from") or {}
        entry = {
            "chat_id": cid,
            "chat_type": str(chat.get("type") or "private"),
            "username": str(chat.get("username") or sender.get("username") or ""),
            "first_name": str(chat.get("first_name") or sender.get("first_name") or chat.get("title") or ""),
            "last_text": str(msg.get("text") or "")[:80],
            "seen_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
        with self._seen_lock:
            self._seen_chats[cid] = entry

    def _prime_offset_if_needed(self) -> None:
        if self._offset is not None:
            return
        pending_pairing_cids: List[str] = []
        with self._poll_lock:
            if self._offset is not None:
                return
            cfg = self._get_cfg()
            allowed = parse_allowed_chat_ids(cfg.get("TELEGRAM_CHAT_ID", ""))
            payload = {"timeout": 0} if not allowed else {"timeout": 0, "offset": -1}
            res = self._api_call("getUpdates", payload=payload, timeout=5.0)
            if not res["ok"]:
                return
            updates = res.get("result") or []
            if isinstance(updates, list) and updates:
                latest_by_chat: Dict[str, Dict[str, Any]] = {}
                for u in updates:
                    msg = (u or {}).get("message") or (u or {}).get("edited_message")
                    if isinstance(msg, dict):
                        self._record_seen_chat(msg)
                        cid = str((msg.get("chat") or {}).get("id") or "").strip()
                        if cid:
                            latest_by_chat[cid] = msg
                max_id = max(int((u or {}).get("update_id") or 0) for u in updates)
                self._offset = max_id + 1
                if not allowed:
                    now_ts = time.time()
                    for cid, msg in latest_by_chat.items():
                        msg_date = msg.get("date")
                        is_recent = True
                        if msg_date is not None:
                            try:
                                is_recent = (now_ts - float(msg_date)) <= 1800.0
                            except (TypeError, ValueError):
                                is_recent = True
                        if is_recent:
                            pending_pairing_cids.append(cid)
            else:
                self._offset = 0

        for cid in pending_pairing_cids:
            self._reply(
                cid,
                f"Chat ID Anda: {cid}\n"
                f"Status: BELUM TERPAIRING.\n"
                f"Jalankan di CLI aplikasi:\n"
                f"telegram chatid {cid}\n"
                f"(atau ketik: telegram detect save)",
            )

    def _poll_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                cfg = self._get_cfg()
                if not cfg.get("TELEGRAM_ENABLED", True) or not cfg.get("TELEGRAM_POLLING_ENABLED", True):
                    self._stop_event.wait(timeout=1.0)
                    continue
                if not cfg.get("TELEGRAM_BOT_TOKEN"):
                    self._stop_event.wait(timeout=2.0)
                    continue

                if not self._commands_registered:
                    try:
                        self.register_bot_commands()
                    except Exception:
                        pass

                self._prime_offset_if_needed()
                poll_timeout = int(cfg.get("TELEGRAM_POLL_TIMEOUT_SECONDS", 20))
                payload: Dict[str, Any] = {"timeout": poll_timeout, "allowed_updates": ["message"]}
                if self._offset is not None and self._offset > 0:
                    payload["offset"] = self._offset

                with self._poll_lock:
                    res = self._api_call("getUpdates", payload=payload, timeout=float(poll_timeout) + 5.0)

                if res["ok"] and isinstance(res.get("result"), list):
                    for upd in res["result"]:
                        uid = int((upd or {}).get("update_id") or 0)
                        if uid > 0:
                            self._offset = uid + 1
                        self.process_update(upd)
                else:
                    self._stop_event.wait(timeout=2.0)

                try:
                    self.poll_and_notify_news_alerts()
                except Exception:
                    pass
            except Exception as exc:
                _catat_error("telegram_poll_loop", exc)
                self._stop_event.wait(timeout=2.0)

    def _reply(self, chat_id: str, text: str, use_html: bool = False) -> str:
        self.send_message_sync(text, chat_id=chat_id, use_html=use_html)
        return text

    def process_update(self, update: Dict[str, Any]) -> Optional[str]:
        """Proses satu update Telegram secara deterministik dan aman."""
        if not isinstance(update, dict):
            return None
        msg = update.get("message") or update.get("edited_message")
        if not isinstance(msg, dict):
            return None

        self._record_seen_chat(msg)
        chat = msg.get("chat") or {}
        chat_id = str(chat.get("id") or "").strip()
        raw_text = str(msg.get("text") or "").strip()
        if not chat_id or not raw_text:
            return None

        cfg = self._get_cfg()
        allowed = parse_allowed_chat_ids(cfg.get("TELEGRAM_CHAT_ID", ""))

        if not raw_text.startswith("/"):
            if not allowed:
                return self._reply(
                    chat_id,
                    f"Chat ID Anda: {chat_id}\n"
                    f"Status: BELUM TERPAIRING.\n"
                    f"Jalankan di CLI aplikasi:\n"
                    f"telegram chatid {chat_id}\n"
                    f"(atau ketik: telegram detect save)",
                )
            return None

        parts = raw_text.split()
        cmd_tok = parts[0].split("@", 1)[0].lower()
        args = [a.lower() for a in parts[1:]]

        if cmd_tok in ("/start", "/id"):
            if not allowed:
                return self._reply(
                    chat_id,
                    f"Chat ID Anda: {chat_id}\n"
                    f"Status: BELUM TERPAIRING.\n"
                    f"Jalankan di CLI aplikasi:\n"
                    f"telegram chatid {chat_id}\n"
                    f"(atau ketik: telegram detect save)",
                )
            if chat_id in allowed:
                return self._reply(
                    chat_id,
                    f"<b>🤖 Bot XAUUSD SMC Aktif</b>\n"
                    f"• <b>Status:</b> Terotorisasi\n"
                    f"• <b>Chat ID:</b> <code>{html.escape(chat_id, quote=False)}</code>\n\n"
                    f"Ketik /help untuk melihat daftar perintah.",
                    use_html=True,
                )
            return None

        if not allowed:
            return self._reply(
                chat_id,
                f"TELEGRAM_CHAT_ID belum dikonfigurasi.\n"
                f"Chat ID Anda: {chat_id}\n"
                f"Ketik di CLI aplikasi: telegram chatid {chat_id}\n"
                f"(atau ketik: telegram detect save)",
            )

        if chat_id not in allowed:
            return None

        if cmd_tok in ("/help", "/menu"):
            return self._reply(chat_id, _TELEGRAM_HELP_TEXT, use_html=True)

        routed = self._resolve_authorized_command(cmd_tok, args)
        if routed["action"] == "REPLY":
            return self._reply(chat_id, routed["text"])

        if routed["action"] == "RUN":
            self._send_typing(chat_id)
            try:
                res = self._run_command(routed["cli"])
                raw_out = (res or {}).get("output") or "(tidak ada output)"
                out = format_cli_output_for_telegram(raw_out) or "(tidak ada output)"
            except Exception as exc:
                _catat_error("telegram_run_command", exc)
                err_esc = html.escape(str(exc), quote=False)
                cli_esc = html.escape(str(routed["cli"]), quote=False)
                out = f"<b>❌ [ERROR]</b> Gagal menjalankan <code>{cli_esc}</code>:\n<code>{err_esc}</code>"
            return self._reply(chat_id, out, use_html=True)

        return self._reply(chat_id, "Perintah tidak dikenali. Ketik /help untuk melihat daftar perintah.")

    def _resolve_authorized_command(self, cmd_tok: str, args: List[str]) -> Dict[str, str]:
        """Petakan slash-command Telegram terotorisasi menjadi perintah CLI lokal."""
        if cmd_tok == "/scan":
            valid_subs = {"detail", "smc", "smc detail", "snr", "snr detail", "all", "all detail", "gabungan", "gabungan detail"}
            sub = " ".join(args)
            if not sub:
                return {"action": "RUN", "cli": "scan"}
            if sub in valid_subs:
                return {"action": "RUN", "cli": f"scan {sub}"}
            return {"action": "REPLY", "text": "Format: /scan [detail|smc|snr|all] atau /scan snr detail."}

        if cmd_tok == "/pantau":
            valid_subs = {"detail", "smc", "smc detail", "snr", "snr detail"}
            sub = " ".join(args)
            if not sub:
                return {"action": "RUN", "cli": "pantau"}
            if sub in valid_subs:
                return {"action": "RUN", "cli": f"pantau {sub}"}
            return {"action": "REPLY", "text": "Format: /pantau [detail|smc|snr] atau /pantau snr detail."}

        if cmd_tok == "/snr":
            return {"action": "RUN", "cli": "scan snr detail" if args == ["detail"] else "scan snr"}
        if cmd_tok in ("/scan_all", "/gabungan"):
            return {"action": "RUN", "cli": "scan all detail" if args == ["detail"] else "scan gabungan"}
        if cmd_tok == "/pantau_smc":
            return {"action": "RUN", "cli": "pantau smc detail" if args == ["detail"] else "pantau smc"}
        if cmd_tok == "/pantau_snr":
            return {"action": "RUN", "cli": "pantau snr detail" if args == ["detail"] else "pantau snr"}
        if cmd_tok == "/news":
            return {"action": "RUN", "cli": f"news {args[0]}" if args and args[0] in ("detail", "refresh") else "news"}
        if cmd_tok == "/amd":
            return {"action": "RUN", "cli": "amd detail" if args == ["detail"] else "amd"}

        if cmd_tok in ("/approve", "/reject", "/be", "/cancel"):
            sub = cmd_tok.lstrip("/")
            return {"action": "RUN", "cli": f"auto {sub} {args[0]}" if args else f"auto {sub}"}
        if cmd_tok == "/close":
            if args == ["confirm"]:
                return {"action": "RUN", "cli": "auto close"}
            if len(args) == 2 and args[1] == "confirm":
                return {"action": "RUN", "cli": f"auto close {args[0]}"}
            tkt_hint = f" {args[0]}" if args and args[0] != "confirm" else ""
            return {
                "action": "REPLY",
                "text": (
                    f"Konfirmasi diperlukan untuk menutup posisi scanner. Kirim:\n"
                    f"/close{tkt_hint} confirm"
                ),
            }
        if cmd_tok == "/loose":
            return {"action": "RUN", "cli": f"auto loose {args[0]}" if args and args[0] in ("on", "off") else "auto loose"}

        if cmd_tok == "/emergency":
            if args == ["close", "confirm"]:
                return {"action": "RUN", "cli": "auto emergency close"}
            if args == ["close"]:
                return {
                    "action": "REPLY",
                    "text": "Konfirmasi diperlukan untuk menutup posisi scanner. Kirim:\n/emergency close confirm\n(Atau kirim /emergency untuk stop eksekusi & cancel pending saja).",
                }
            return {"action": "RUN", "cli": "auto emergency"}

        if cmd_tok in ("/ambil", "/skip"):
            if not args:
                ex_no = "7"
                return {"action": "REPLY", "text": f"Sertakan nomor baris jurnal. Contoh: {cmd_tok} {ex_no}"}
            return {"action": "RUN", "cli": f"{cmd_tok.lstrip('/')} {' '.join(args)}"}

        if cmd_tok == "/auto":
            sub = args[0] if args else "status"
            if sub in ("real", "on"):
                return {
                    "action": "REPLY",
                    "text": "[DITOLAK] Demi keamanan akun REAL, perintah 'auto real' / 'auto on' wajib dijalankan dan dikonfirmasi langsung di CLI lokal.",
                }
            if sub in ("status", "positions", "orders", "risk", "journal", "dryrun", "demo", "semi", "off"):
                return {"action": "RUN", "cli": f"auto {sub}"}
            if sub in ("approve", "reject", "be", "cancel"):
                return {"action": "RUN", "cli": f"auto {sub} {args[1]}" if len(args) > 1 else f"auto {sub}"}
            if sub == "close":
                if args[1:] == ["confirm"]:
                    return {"action": "RUN", "cli": "auto close"}
                if len(args) == 3 and args[2] == "confirm":
                    return {"action": "RUN", "cli": f"auto close {args[1]}"}
                tkt_hint = f" {args[1]}" if len(args) > 1 and args[1] != "confirm" else ""
                return {
                    "action": "REPLY",
                    "text": (
                        f"Konfirmasi diperlukan untuk menutup posisi scanner. Kirim:\n"
                        f"/auto close{tkt_hint} confirm"
                    ),
                }
            if sub == "loose":
                return {"action": "RUN", "cli": f"auto loose {args[1]}" if len(args) > 1 and args[1] in ("on", "off") else "auto loose"}
            if sub == "emergency":
                if args[1:] == ["close", "confirm"]:
                    return {"action": "RUN", "cli": "auto emergency close"}
                if args[1:] == ["close"]:
                    return {
                        "action": "REPLY",
                        "text": "Konfirmasi diperlukan untuk menutup posisi scanner. Kirim:\n/auto emergency close confirm\n(Atau /emergency untuk stop & cancel pending saja).",
                    }
                return {"action": "RUN", "cli": "auto emergency"}
            return {"action": "REPLY", "text": "Sub-perintah /auto tidak dikenali. Ketik /help untuk daftar perintah."}

        direct_map = {
            "/scan_detail": "scan detail",
            "/snr_detail": "scan snr detail",
            "/scan_all_detail": "scan all detail",
            "/zona": "zona",
            "/diag": "diag",
            "/refresh": "refresh",
            "/pantau_detail": "pantau detail",
            "/status": "auto status",
            "/positions": "auto positions",
            "/orders": "auto orders",
            "/risk": "auto risk",
            "/journal": "auto journal",
            "/dryrun": "auto dryrun",
            "/demo": "auto demo",
            "/semi": "auto semi",
            "/auto_off": "auto off",
            "/off": "auto off",
            "/audit": "audit",
            "/jurnal": "jurnal",
            "/sinyal": "sinyal",
            "/chart": "chart",
        }
        if cmd_tok in direct_map:
            return {"action": "RUN", "cli": direct_map[cmd_tok]}
        return {"action": "UNKNOWN"}

    # -------------------------------------------------------------------------
    # DIAGNOSTICS & PAIRING
    # -------------------------------------------------------------------------
    def get_me(self) -> Dict[str, Any]:
        return self._api_call("getMe", payload={}, timeout=5.0)

    def detect_recent_chats(self) -> Dict[str, Any]:
        """Ambil daftar chat pengirim terbaru (dari cache poller atau getUpdates aman)."""
        with self._seen_lock:
            cached = list(self._seen_chats.values())
        if cached:
            return {"ok": True, "chats": cached, "source": "poller_cache"}

        if self._poll_thread is not None and self._poll_thread.is_alive():
            return {"ok": True, "chats": [], "source": "poller_active_empty"}

        with self._poll_lock:
            res = self._api_call("getUpdates", payload={"timeout": 0}, timeout=6.0)
        if not res["ok"]:
            return {"ok": False, "chats": [], "error": res.get("error", "")}

        updates = res.get("result") or []
        if isinstance(updates, list):
            for u in updates:
                msg = (u or {}).get("message") or (u or {}).get("edited_message")
                if isinstance(msg, dict):
                    self._record_seen_chat(msg)
        with self._seen_lock:
            found = list(self._seen_chats.values())
        return {"ok": True, "chats": found, "source": "getUpdates"}

    def get_status_dict(self) -> Dict[str, Any]:
        cfg = self._get_cfg()
        chats = sorted(parse_allowed_chat_ids(cfg.get("TELEGRAM_CHAT_ID", "")))
        return {
            "enabled": bool(cfg.get("TELEGRAM_ENABLED", True)),
            "token_configured": bool(cfg.get("TELEGRAM_BOT_TOKEN")),
            "token_masked": mask_telegram_token(cfg.get("TELEGRAM_BOT_TOKEN", "")),
            "chat_ids": chats,
            "polling_enabled": bool(cfg.get("TELEGRAM_POLLING_ENABLED", True)),
            "polling_active": bool(self._poll_thread is not None and self._poll_thread.is_alive()),
            "news_poller_active": bool(self._news_thread is not None and self._news_thread.is_alive()),
            "sender_active": bool(self._sender_thread is not None and self._sender_thread.is_alive()),
            "queue_size": self._send_queue.qsize(),
            "notify_execution": bool(cfg.get("TELEGRAM_NOTIFY_EXECUTION", True)),
            "notify_dry_run": bool(cfg.get("TELEGRAM_NOTIFY_DRY_RUN", False)),
            "notify_news": bool(cfg.get("TELEGRAM_NOTIFY_NEWS", True)),
            "last_send_ok_at": self._last_send_ok_at or "-",
            "last_error": self._last_error or "-",
        }

    def format_status_text(self) -> str:
        st = self.get_status_dict()
        cids = ", ".join(st["chat_ids"]) if st["chat_ids"] else "(belum diset — kirim /start ke bot lalu jalankan 'telegram detect')"
        lines = [
            "=" * 64,
            "STATUS INTEGRASI TELEGRAM BOT",
            "=" * 64,
            f"Enabled          : {'ON' if st['enabled'] else 'OFF'}",
            f"Bot Token        : {st['token_masked']}",
            f"Allowed Chat ID  : {cids}",
            f"Polling 2-Arah   : {'AKTIF' if st['polling_active'] else ('SIAP' if st['polling_enabled'] else 'NONAKTIF')}",
            f"Sender Queue     : {'AKTIF' if st['sender_active'] else 'STANDBY'} (antrean: {st['queue_size']})",
            f"Notify Execution : {'ON' if st['notify_execution'] else 'OFF'} | Dry-Run Notify: {'ON' if st['notify_dry_run'] else 'OFF'} | News Alert: {'ON' if st['notify_news'] else 'OFF'}",
            f"Last Send OK     : {st['last_send_ok_at']}",
            f"Last Error       : {st['last_error']}",
            "=" * 64,
        ]
        return "\n".join(lines)


# =============================================================================
# SINGLETON & CLI HANDLER
# =============================================================================
_GLOBAL_TG_LOCK = threading.Lock()
_GLOBAL_TG_BOT: Optional[TelegramBotService] = None


def get_telegram_bot() -> TelegramBotService:
    global _GLOBAL_TG_BOT
    with _GLOBAL_TG_LOCK:
        if _GLOBAL_TG_BOT is None:
            _GLOBAL_TG_BOT = TelegramBotService()
        return _GLOBAL_TG_BOT


def handle_telegram_cli_command(
    raw_cmd: str,
    bot: Optional[TelegramBotService] = None,
) -> Dict[str, Any]:
    """
    Handler CLI `telegram ...` / `tg ...`:
    - telegram / telegram status
    - telegram test
    - telegram detect [save]
    - telegram chatid <id>
    - telegram on / off
    """
    svc = bot or get_telegram_bot()
    tokens = str(raw_cmd or "").strip().split()
    sub = tokens[1].lower() if len(tokens) > 1 else "status"
    arg2 = tokens[2].strip() if len(tokens) > 2 else ""

    if sub in ("status", "info"):
        return {"ok": True, "subcommand": "status", "output": svc.format_status_text(), "status": svc.get_status_dict()}

    if sub == "test":
        me = svc.get_me()
        if not me.get("ok"):
            return {
                "ok": False,
                "subcommand": "test",
                "output": f"[GAGAL] Verifikasi token Telegram gagal: {me.get('error')}",
            }
        bot_user = ((me.get("result") or {}).get("username") or "bot")
        now_s = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        res = svc.send_message_sync(
            f"✅ Tes koneksi XAUUSD SMC Bot (@{bot_user}) berhasil!\nWaktu: {now_s}"
        )
        if res.get("ok"):
            return {
                "ok": True,
                "subcommand": "test",
                "output": f"[BERHASIL] Pesan tes terkirim via @{bot_user} ke Chat ID: {', '.join(res.get('sent_chats') or [])}",
                "result": res,
            }
        return {
            "ok": False,
            "subcommand": "test",
            "output": f"[GAGAL] Bot @{bot_user} terhubung, tetapi gagal kirim pesan: {res.get('error')}",
            "result": res,
        }

    if sub == "detect":
        det = svc.detect_recent_chats()
        if not det.get("ok"):
            return {
                "ok": False,
                "subcommand": "detect",
                "output": f"[GAGAL] Tidak dapat memeriksa chat Telegram: {det.get('error')}",
            }
        chats = det.get("chats") or []
        if not chats:
            return {
                "ok": True,
                "subcommand": "detect",
                "chats": [],
                "output": (
                    "[INFO] Belum ada pesan masuk terdeteksi.\n"
                    "Buka bot Anda di Telegram lalu kirim '/start', kemudian jalankan 'telegram detect' lagi."
                ),
            }
        lines = ["Daftar Chat ID terdeteksi:"]
        for c in chats:
            uname = f"@{c['username']}" if c.get("username") else "-"
            lines.append(
                f"  • Chat ID: {c['chat_id']} ({c.get('chat_type')}) | {c.get('first_name')} {uname} | '{c.get('last_text')}'"
            )
        if arg2.lower() == "save":
            chosen_id = str(chats[-1]["chat_id"])
            svc._env_setter("TELEGRAM_CHAT_ID", chosen_id)
            svc.start()
            lines.append(f"[TERSIMPAN] TELEGRAM_CHAT_ID={chosen_id} disimpan ke .env.")
        else:
            lines.append(f"Gunakan 'telegram chatid {chats[-1]['chat_id']}' atau 'telegram detect save' untuk menyimpan.")
        return {"ok": True, "subcommand": "detect", "chats": chats, "output": "\n".join(lines)}

    if sub in ("chatid", "setchat", "id"):
        if not arg2 or not all(_CHAT_ID_RE.match(p.strip()) for p in re.split(r"[,;\s]+", arg2) if p.strip()):
            return {
                "ok": False,
                "subcommand": "chatid",
                "output": "[ERROR] Format Chat ID tidak valid. Contoh: 'telegram chatid 123456789' atau ID grup '-100123456789'.",
            }
        cleaned = ",".join(p.strip() for p in re.split(r"[,;\s]+", arg2) if p.strip())
        svc._env_setter("TELEGRAM_CHAT_ID", cleaned)
        svc.start()
        return {
            "ok": True,
            "subcommand": "chatid",
            "output": f"[BERHASIL] TELEGRAM_CHAT_ID={cleaned} disimpan ke .env. Jalankan 'telegram test' untuk uji kirim.",
        }

    if sub == "on":
        svc._env_setter("TELEGRAM_ENABLED", "true")
        started = svc.start()
        return {
            "ok": True,
            "subcommand": "on",
            "output": f"[AKTIF] Integrasi Telegram diaktifkan (worker {'aktif' if started else 'menunggu token'}). Log status dengan 'telegram status'.",
        }

    if sub == "off":
        svc._env_setter("TELEGRAM_ENABLED", "false")
        svc.stop()
        return {
            "ok": True,
            "subcommand": "off",
            "output": "[NONAKTIF] Integrasi Telegram dimatikan (sender & poller dihentikan).",
        }

    if sub in ("sync", "commands", "menu"):
        res_sync = svc.register_bot_commands()
        if res_sync.get("ok"):
            return {
                "ok": True,
                "subcommand": "sync",
                "output": f"[BERHASIL] {len(_TELEGRAM_BOT_COMMANDS)} perintah menu '/' berhasil didaftarkan ke Telegram.",
            }
        return {
            "ok": False,
            "subcommand": "sync",
            "output": f"[GAGAL] Gagal mendaftarkan menu Telegram: {res_sync.get('error')}",
        }

    help_tg = (
        "Perintah Telegram Bot yang tersedia:\n"
        "  telegram status       : Cek status koneksi, token (masked) & chat ID\n"
        "  telegram detect [save]: Deteksi Chat ID dari pengirim /start terbaru\n"
        "  telegram chatid <id>  : Simpan TELEGRAM_CHAT_ID ke .env\n"
        "  telegram test         : Kirim pesan tes ke TELEGRAM_CHAT_ID\n"
        "  telegram sync         : Daftarkan menu perintah '/' ke Telegram\n"
        "  telegram on / off     : Aktifkan / matikan integrasi Telegram"
    )
    return {"ok": False, "subcommand": sub, "output": help_tg}
