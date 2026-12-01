# -*- coding: utf-8 -*-
"""
xauusd1.py — Sistem Analisis Trading Emas (XAUUSD) Terintegrasi MT5 dan Gemini AI.
Dimodularisasi ke dalam package modules/ agar kode rapi, cepat, dan mudah dipelihara.
"""
import csv
import os
import re
import sys
import time
from datetime import datetime

# Pastikan folder project selalu ada di urutan pertama sys.path agar package modules selalu terbaca
_DIR_PROYEK = os.path.dirname(os.path.abspath(__file__))
if _DIR_PROYEK not in sys.path:
    sys.path.insert(0, _DIR_PROYEK)

import MetaTrader5 as mt5
from google import genai
from google.genai import types

# Import dan re-export seluruh submodule agar kompatibel penuh 100%
import modules.config as _m_config
import modules.utils as _m_utils
import modules.mt5_conn as _m_mt5
import modules.analisis_teknikal as _m_tek
import modules.analisis_pasar as _m_pasar
import modules.sinyal_jurnal as _m_jurnal
import modules.state_manager as _m_state
import modules.ai_gemini as _m_ai
import modules.pantau as _m_pantau
import modules.zone_scanner as _m_zone
import modules.state_manager as SM
import modules.snr as _m_snr
import modules.unified_monitor as _m_unified
import modules.us_news_radar as _m_news
import modules.execution_monitor as _m_auto
import modules.session_amd_engine as _m_amd
import modules.telegram_bot as _m_tg
from modules.terminal_ui import print_terminal

# Expose every function, variable, and helper (including _catat_error, _tutup_mt5, etc.)
for _mod in (_m_config, _m_utils, _m_mt5, _m_tek, _m_pasar, _m_jurnal, _m_state, _m_ai, _m_pantau, _m_zone):
    for _k, _v in _mod.__dict__.items():
        if not _k.startswith('__'):
            globals()[_k] = _v

# Expose SNR & Unified Monitor functions without overwriting existing SMC exports
for _mod_ext in (_m_snr, _m_unified):
    for _k, _v in _mod_ext.__dict__.items():
        if not _k.startswith('__') and _k not in globals():
            globals()[_k] = _v


def format_command_menu_help():
    """
    Menyusun tampilan menu perintah terminal yang jelas (ANALYSIS, MONITORING, OTHER).
    """
    lines = [
        "=" * 70,
        "📖 COMMAND MENU — XAUUSD SMC & SNR SCANNER",
        "=" * 70,
        "ANALYSIS:",
        "- scan             : Scan SMC (5 Bagian Ringkas)",
        "- scan detail      : Scan SMC detail & audit lengkap",
        "- scan snr         : Scan SNR (Support & Resistance Independen)",
        "- scan snr detail  : Scan SNR detail (22 Bagian Audit)",
        "- scan gabungan    : Scan Gabungan SMC + SNR (1 Shared Snapshot + Market Context)",
        "- scan all detail  : Scan Gabungan SMC + SNR Detail (1 Shared Snapshot)",
        "",
        "MONITORING:",
        "- pantau           : Unified Monitor (SMC + SNR + Account + Auto Exec)",
        "- pantau detail    : Unified Monitor detail",
        "- pantau smc       : Monitor SMC saja",
        "- pantau smc detail: Monitor SMC detail",
        "- pantau snr       : Monitor SNR saja",
        "- pantau snr detail: Monitor SNR detail",
        "",
        "AUTO TRADING:",
        "- auto status      : Status lengkap Adaptive Auto Trading & evaluasi zona",
        "- auto real        : Otorisasi & aktifkan FULL_AUTO pada akun REAL (konfirmasi eksplisit)",
        "- auto loose on    : Mengaktifkan mode auto trading dengan toleransi kesalahan",
        "- auto loose off   : Menonaktifkan mode auto trading dengan toleransi kesalahan",     
        "- auto demo        : Aktifkan FULL_AUTO pada akun DEMO",
        "- auto dryrun      : Simulasi eksekusi dengan harga live tanpa kirim order MT5",
        "- auto semi        : Mode SEMI_AUTO (persetujuan 'auto approve' / 'auto reject')",
        "- auto on / off    : Aktifkan / matikan auto trading & batalkan pending scanner",
        "- auto positions   : Lihat posisi aktif MT5 (Scanner vs Manual)",
        "- auto orders      : Lihat pending order MT5 (Scanner vs Manual)",
        "- auto risk        : Audit eksposur akun, daily loss, & risk budget",
        "- auto journal     : Statistik & log jurnal eksekusi otomatis",
        "- auto emergency   : Hentikan eksekusi darurat & batalkan pending scanner",
        "",
        "TELEGRAM BOT:",
        "- telegram status  : Cek status koneksi bot, token (masked), & chat ID",
        "- telegram detect  : Deteksi Chat ID pengirim /start terbaru ('detect save' untuk simpan)",
        "- telegram chatid  : Simpan Chat ID tujuan ('telegram chatid <id>')",
        "- telegram test    : Kirim pesan tes ke Telegram",
        "- telegram on / off: Aktifkan / matikan integrasi & polling Telegram",
        "",
        "OTHER:",
        "- zona             : Cek status zona supply & demand SMC aktif",
        "- jurnal           : Catat & rekap log entry MT5 (.csv) + status zona diambil",
        "- audit            : Audit fakta akun MT5, pending order & status ADR",
        "- refresh          : Perbarui analisis dengan data market MT5 terkini",
        "- news             : Kalender Ekonomi AS + Gold Market News (news detail / news refresh)",
        "- amd              : Sesi trading + fase Power of Three/AMD berbasis harga aktual (amd detail)",
        "- help             : Menampilkan panduan dan daftar perintah ini",
        "- exit             : Keluar dari aplikasi (q / quit / keluar)",
        "",
        "UTILITY TAMBAHAN:",
        "- diag             : Diagnostik lengkap filter dan zona SMC",
        "- sinyal           : Cek status sinyal aktif yang tersimpan di sistem",
        "- ambil <no>       : Tandai sinyal pada jurnal sebagai diambil",
        "- skip <no>        : Batalkan tanda diambil pada sinyal jurnal",
        "- simpan           : Simpan hasil analisis & jurnal ke file Markdown",
        "=" * 70,
    ]
    return "\n".join(lines)


def parse_cli_command(cmd_str):
    """
    Parser command deterministik untuk membedakan command SMC, SNR, dan Unified Monitor
    tanpa salah membaca command yang mirip.
    """
    raw = str(cmd_str or "").strip().lower()
    tokens = raw.split()
    if not tokens:
        return {"action": "EMPTY", "method": "NONE", "detailed": False}

    if raw in ("scan all detail", "scan gabungan detail", "scan unified detail", "scanner gabungan detail", "scanner unified detail"):
        return {"action": "SCAN", "method": "UNIFIED", "detailed": True}
    if raw in ("scan all", "scan gabungan", "scan unified", "scanner gabungan", "scanner unified"):
        return {"action": "SCAN", "method": "UNIFIED", "detailed": False}

    if raw in ("scan snr detail", "scanner snr detail", "snr detail", "scan snd detail", "scanner snd detail", "snd detail"):
        return {"action": "SCAN", "method": "SNR", "detailed": True}
    if raw in ("scan snr", "scanner snr", "snr", "scan snd", "scanner snd", "snd"):
        return {"action": "SCAN", "method": "SNR", "detailed": False}

    if raw in ("scan detail", "scanner detail", "zona detail", "zone detail", "scan smc detail", "smc detail"):
        return {"action": "SCAN", "method": "SMC", "detailed": True}
    if raw in ("zona", "zone", "scanner", "scan", "smc", "scan smc"):
        return {"action": "SCAN", "method": "SMC", "detailed": False}

    if tokens[0] in ("pantau", "watch"):
        mon_parsed = _m_unified.parse_monitor_command(raw)
        return {
            "action": "PANTAU",
            "method": mon_parsed["mode"].upper(),
            "detailed": bool(mon_parsed["detailed"]),
        }

    if tokens[0] == "auto":
        sub = tokens[1] if len(tokens) > 1 else "status"
        return {"action": "AUTO", "method": sub.upper(), "detailed": False}

    if tokens[0] in ("telegram", "tg"):
        sub = tokens[1] if len(tokens) > 1 else "status"
        return {"action": "TELEGRAM", "method": sub.upper(), "detailed": False}

    if tokens[0] == "news":
        sub = tokens[1] if len(tokens) > 1 else "SUMMARY"
        return {"action": "NEWS", "method": sub.upper(), "detailed": ("detail" in tokens)}

    if raw in ("amd", "amd detail", "sesi", "sesi amd", "po3"):
        return {"action": "AMD", "method": "AMD", "detailed": True}

    if raw in ("diag", "diagnostik", "diagnostic", "scan diag"):
        return {"action": "DIAG", "method": "SMC", "detailed": True}

    if raw in ("sinyal", "status sinyal", "signal", "setup"):
        return {"action": "SINYAL", "method": "NONE", "detailed": False}

    if raw.startswith(("ambil ", "tandai ", "skip ", "batal ambil ", "tidak ambil ")):
        is_batal = raw.startswith(("skip ", "batal ambil ", "tidak ambil "))
        return {"action": "TANDAI_SINYAL", "method": "SKIP" if is_batal else "AMBIL", "detailed": False}

    if raw in ("chart", "overlay", "chart status", "mt5 chart"):
        return {"action": "CHART", "method": "STATUS", "detailed": False}

    if raw in ("help", "bantuan", "menu", "?", "panduan"):
        return {"action": "HELP", "method": "NONE", "detailed": False}
    if raw in ("exit", "keluar", "quit", "q"):
        return {"action": "EXIT", "method": "NONE", "detailed": False}
    if raw in ("jurnal", "journal", "rekap", "statistik", "stat", "evaluasi", "riwayat sinyal"):
        return {"action": "JURNAL", "method": "NONE", "detailed": False}
    if raw in ("audit", "audit mt5", "cek akun", "cek order", "audit order"):
        return {"action": "AUDIT", "method": "NONE", "detailed": False}
    if raw in ("refresh", "update", "reload"):
        return {"action": "REFRESH", "method": "SMC", "detailed": False}

    return {"action": "OTHER", "method": "NONE", "detailed": False}


def execute_cli_command(cmd_str, snapshot=None, max_cycles=1, smc_runner=None, snr_runner=None):
    """
    Menjalankan command scan/pantau (SMC, SNR, maupun Unified) serta command menu lainnya,
    dan mengembalikan hasil terstruktur beserta teks outputnya.
    """
    parsed = parse_cli_command(cmd_str)
    act = parsed["action"]
    method = parsed["method"]
    detailed = parsed["detailed"]

    if act == "SCAN" and method == "UNIFIED":
        cyc = _m_unified.run_unified_scan(
            symbol=SYMBOL,
            snapshot=snapshot,
            detailed=detailed,
            smc_runner=smc_runner,
            snr_runner=snr_runner,
        )
        return {
            "parsed": parsed,
            "cycle_result": cyc,
            "snapshot_id": cyc.get("snapshot_id"),
            "smc": cyc.get("smc"),
            "snr": cyc.get("snr"),
            "comparison": cyc.get("comparison"),
            "market_context": cyc.get("market_context"),
            "output": cyc["formatted_report"],
        }

    if act == "SCAN" and method == "SNR":
        res, dec, txt = _m_snr.scan_snr(
            snapshot=snapshot,
            live=(snapshot is None),
            detailed=detailed,
        )
        return {
            "parsed": parsed,
            "scan_result": res,
            "decision": dec,
            "output": txt,
        }

    if act == "SCAN" and method == "SMC":
        snap = snapshot if snapshot is not None else create_market_snapshot()
        hasil_scan = scan_xauusd_zones(snapshot=snap)
        dec = evaluate_trade_decision(snapshot=snap, scan_result=hasil_scan)
        txt = format_scan_presentation(hasil_scan, dec, detailed=detailed)
        return {
            "parsed": parsed,
            "scan_result": hasil_scan,
            "decision": dec,
            "output": txt,
        }

    if act == "PANTAU":
        mon = _m_unified.UnifiedMonitor(
            symbol=SYMBOL,
            smc_runner=smc_runner,
            snr_runner=snr_runner,
        )
        mode_map = {
            "UNIFIED": "unified",
            "SMC": "smc",
            "SNR": "snr",
        }
        m_str = mode_map.get(method, "unified")
        cycle_res = mon.run_cycle(snapshot=snapshot, mode=m_str, detailed=detailed)
        if m_str == "unified":
            output = cycle_res.get("detail_report") if detailed else cycle_res.get("compact_report")
        else:
            output = cycle_res["formatted_report"]
        return {
            "parsed": parsed,
            "cycle_result": cycle_res,
            "news": cycle_res.get("news"),
            "news_alerts": cycle_res.get("news_alerts") or [],
            "output": output,
        }

    if act == "AUTO":
        res_auto = _m_auto.handle_auto_cli_command(cmd_str, input_fn=None)
        return {
            "parsed": parsed,
            "auto_result": res_auto,
            "output": res_auto.get("output", ""),
        }

    if act == "TELEGRAM":
        res_tg = _m_tg.handle_telegram_cli_command(cmd_str)
        return {
            "parsed": parsed,
            "telegram_result": res_tg,
            "output": res_tg.get("output", ""),
        }

    if act == "NEWS":
        txt_news = _m_news.handle_command(
            str(cmd_str or "").strip().lower(),
            ask_ai=None,
            active_signal=SINYAL_AKTIF_DINAMIS,
        )
        return {"parsed": parsed, "output": txt_news}

    if act == "AMD":
        txt_amd = _m_amd.format_session_amd(_m_amd.scan_session_amd(), detailed=True)
        return {"parsed": parsed, "output": txt_amd}

    if act == "DIAG":
        snap = snapshot if snapshot is not None else create_market_snapshot()
        hasil_scan = scan_xauusd_zones(snapshot=snap)
        txt_diag = format_diagnostic_report(hasil_scan)
        return {"parsed": parsed, "scan_result": hasil_scan, "output": txt_diag}

    if act == "CHART":
        from modules.mt5_chart_overlay import get_overlay_status_text
        return {"parsed": parsed, "output": get_overlay_status_text()}

    if act == "SINYAL":
        state_aktif = muat_state_sinyal()
        sig_aktif = SINYAL_AKTIF_DINAMIS or (state_aktif.get("sinyal") if state_aktif else None)
        sig_lama = SINYAL_SEBELUMNYA_DINAMIS or (state_aktif.get("sinyal_sebelumnya") if state_aktif else None)
        tick_now = mt5.symbol_info_tick(SYMBOL) if pastikan_mt5_aktif() else None
        bid_now = tick_now.bid if tick_now else 0.0

        sinyal_ditampilkan = None
        for cand in (sig_aktif, sig_lama):
            if cand and isinstance(cand, dict) and cand.get("lo"):
                st_c, al_c = evaluasi_validitas_sinyal(cand, bid_now)
                if sinyal_masih_aktif(st_c):
                    sinyal_ditampilkan = (cand, st_c, al_c)
                    break

        lines_s = ["=" * 56, "📊 STATUS SINYAL & ZONA TERSIMPAN", f"• Harga Bid MT5: {bid_now:.2f}"]
        if sinyal_ditampilkan:
            sig_t, st_t, al_t = sinyal_ditampilkan
            lbl_eks_t, _, info_eks_t = cek_status_eksekusi_sinyal(sig_t)
            lines_s.extend([
                f"🎯 Setup Aktif  : {sig_t['arah']} @ {sig_t['lo']:.2f} - {sig_t['hi']:.2f}",
                f"• SL / TP1 / TP2: {sig_t['sl']:.2f} | {sig_t['tp1']:.2f} | {sig_t.get('tp2', sig_t['tp1']):.2f}",
                f"• Status        : [{st_t}] -> {al_t}",
                f"• Status Akun   : {lbl_eks_t} ({info_eks_t})",
            ])
        else:
            lines_s.append("🎯 Status Sinyal: WAIT / BELUM ADA SETUP AKTIF")

        if state_aktif:
            lines_s.append(f"• Disimpan      : {state_aktif.get('waktu_simpan', '-')}")
            if state_aktif.get("bawah"):
                lb, hb, jb = state_aktif["bawah"]
                lines_s.append(f"• Demand Bawah  : {lb:.2f} - {hb:.2f} (SL {jb:.2f})")
            if state_aktif.get("atas"):
                la, ha, ja = state_aktif["atas"]
                lines_s.append(f"• Supply Atas   : {la:.2f} - {ha:.2f} (SL {ja:.2f})")
        lines_s.append("=" * 56)
        return {"parsed": parsed, "output": "\n".join(lines_s)}

    if act == "TANDAI_SINYAL":
        raw_l = str(cmd_str or "").strip().lower()
        angka_list = [int(x) for x in re.findall(r"\d+", raw_l)]
        if not angka_list and "terakhir" in raw_l and os.path.exists(FILE_JURNAL_SINYAL):
            with open(FILE_JURNAL_SINYAL, "r", encoding="utf-8") as f_cnt:
                jml_baris = len(list(csv.DictReader(f_cnt)))
            if jml_baris > 0:
                angka_list = [jml_baris]
        if not angka_list:
            return {"parsed": parsed, "output": "Format: ambil <nomor> (contoh: ambil 7) atau skip <nomor>."}
        status_set = "TIDAK (MANUAL)" if method == "SKIP" else "YA (MANUAL)"
        ok_t, info_t = tandai_sinyal_diambil_jurnal(angka_list, status_set, mode_by_id=False)
        if ok_t:
            label_aksi = "DIHAPUS dari daftar diambil" if method == "SKIP" else "DITANDAI sebagai DIAMBIL"
            return {"parsed": parsed, "output": f"[BERHASIL] Zona {info_t} telah {label_aksi}."}
        return {"parsed": parsed, "output": f"[GAGAL] {info_t}"}

    if act == "HELP":
        return {
            "parsed": parsed,
            "output": format_command_menu_help(),
        }

    if act == "EXIT":
        return {
            "parsed": parsed,
            "output": "Selesai. Semoga trading Anda lancar!",
        }

    if act == "AUDIT":
        info_mt5 = cek_posisi_terbuka_mt5(SYMBOL)
        txt = (
            "=" * 70 + "\n"
            "AUDIT FAKTA AKUN MT5, PENDING ORDER & VOLATILITAS PASAR\n"
            + "=" * 70 + "\n"
            + str(info_mt5) + "\n"
            + "=" * 70
        )
        return {
            "parsed": parsed,
            "output": txt,
        }

    if act == "JURNAL":
        import io
        import contextlib
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            tampilkan_rekap()
        return {
            "parsed": parsed,
            "output": buf.getvalue(),
        }

    if act == "REFRESH":
        snap = snapshot if snapshot is not None else create_market_snapshot()
        hasil_scan = scan_xauusd_zones(snapshot=snap)
        dec = evaluate_trade_decision(snapshot=snap, scan_result=hasil_scan)
        txt = format_scan_presentation(hasil_scan, dec, detailed=False)
        return {
            "parsed": parsed,
            "scan_result": hasil_scan,
            "decision": dec,
            "output": txt,
        }

    return {"parsed": parsed, "output": ""}


def main():
    global SINYAL_AKTIF_DINAMIS, SINYAL_SEBELUMNYA_DINAMIS, ZONA_ATAS_DINAMIS, ZONA_BAWAH_DINAMIS
    state_sebelumnya = muat_state_sinyal() or {}

    # Hubungkan MT5 lebih awal agar evaluasi harga real-time akurat
    mt5_terhubung = pastikan_mt5_aktif()
    tick_cek = mt5.symbol_info_tick(SYMBOL) if mt5_terhubung else None
    bid_cek = tick_cek.bid if tick_cek else 0.0

    # Ambil kandidat sinyal dari state sebelumnya (prioritaskan sinyal aktif, lalu sinyal_sebelumnya)
    cand_s = state_sebelumnya.get("sinyal")
    if not (cand_s and isinstance(cand_s, dict) and cand_s.get("lo")):
        cand_s = state_sebelumnya.get("sinyal_sebelumnya")

    sig_sebelumnya = None
    if cand_s and isinstance(cand_s, dict) and cand_s.get("lo"):
        status_lama, alasan_lama = evaluasi_validitas_sinyal(cand_s, bid_cek)
        if sinyal_masih_aktif(status_lama):
            sig_sebelumnya = cand_s
            SINYAL_AKTIF_DINAMIS = sig_sebelumnya
            SINYAL_SEBELUMNYA_DINAMIS = sig_sebelumnya
        else:
            simpan_state_sinyal(None, None, state_sebelumnya.get("atas"), state_sebelumnya.get("bawah"), "Reset Sinyal Invalid", hapus_riwayat=True)
            SINYAL_AKTIF_DINAMIS = None
            SINYAL_SEBELUMNYA_DINAMIS = None
            sig_sebelumnya = None

    # Status Komponen Sistem
    mt5_ok = bool(mt5_terhubung and mt5.terminal_info() is not None)
    tick_live = mt5.symbol_info_tick(SYMBOL) if mt5_ok else None
    engine_ok = True

    client = None
    ai_status = "DISCONNECTED"
    if API_KEY:
        try:
            client = genai.Client(
                api_key=API_KEY,
                http_options=types.HttpOptions(
                    timeout=25000,
                    retry_options=types.HttpRetryOptions(attempts=1),
                ),
            )
            ai_status = "READY"
        except Exception as e_ai:
            ai_status = f"ERROR ({type(e_ai).__name__})"
            client = None
    else:
        ai_status = "DISCONNECTED"
    if client is None and _m_ai._env_groq("GROQ_API_KEY"):
        client = "GROQ_ONLY"
        ai_status = "READY (Groq)"
    elif client is not None and _m_ai._env_groq("GROQ_API_KEY"):
        ai_status = "READY (Groq utama, Gemini cadangan)"

    # TAMPILKAN STARTUP AWAL RINGKAS (4 BAGIAN: HEADER, SYSTEM STATUS, MARKET OVERVIEW, COMMAND MENU)
    print_terminal(format_startup_presentation(
        symbol=SYMBOL,
        mt5_connected=mt5_ok,
        tick=tick_live,
        engine_ready=engine_ok,
        ai_status=ai_status,
        version=APP_VERSION,
    ))
    try:
        _nl = [x.replace(" : ", " : ", 1) for x in _m_news.startup_lines()]
        print_terminal("\n5. US NEWS RADAR")
        for _x in _nl:
            _k, _, _v = _x.partition(" : ")
            print_terminal(f"• {_k:<20}: {_v}")
        print_terminal("=" * 70)
    except Exception:
        print_terminal("\n5. US NEWS RADAR\n• Status              : UNAVAILABLE\n" + "=" * 70)

    # Sinkronisasi target zona awal Python Scanner ke state jika belum diset
    if not ZONA_ATAS_DINAMIS or not ZONA_BAWAH_DINAMIS:
        try:
            _tgt_init = ekstrak_target_ai("")
            if not ZONA_ATAS_DINAMIS and _tgt_init.get("atas"):
                ZONA_ATAS_DINAMIS = _tgt_init["atas"]
            if not ZONA_BAWAH_DINAMIS and _tgt_init.get("bawah"):
                ZONA_BAWAH_DINAMIS = _tgt_init["bawah"]
        except Exception:
            pass

    # Rekonsiliasi startup Auto Execution State & nyalakan background real-time monitor (aman: default SCANNER_ONLY / OFF)
    try:
        _auto_mon_main = _m_auto.get_auto_execution_monitor()
        if mt5_ok:
            _auto_mon_main.reconcile_now()
        _auto_mon_main.start_background()
    except Exception as _e_amon:
        _catat_error("startup_auto_monitor", _e_amon)

    # Jalankan Telegram Bot Service (sender async + polling 2-arah bila aktif & token terkonfigurasi)
    try:
        _tg_bot = _m_tg.get_telegram_bot()
        _tg_bot.start()
    except Exception as _e_tg:
        _catat_error("startup_telegram_bot", _e_tg)

    riwayat_chat = []

    while True:
        try:
            tanya = input("\n[XAUUSD SMC] > ").strip()
        except (EOFError, KeyboardInterrupt):
            print_terminal("\nSelesai. Semoga trading Anda lancar!")
            break

        if not tanya:
            continue
        cmd = tanya.lower()
        if cmd in ("exit", "keluar", "quit", "q"):
            print_terminal("Selesai. Semoga trading Anda lancar!")
            break

        if cmd in ("amd", "amd detail", "sesi", "sesi amd", "po3"):
            try:
                print_terminal("\n" + _m_amd.format_session_amd(_m_amd.scan_session_amd(), detailed=True))
            except Exception as e_amd_cli:
                print_terminal(f"\n[ERROR AMD COMMAND]: {e_amd_cli}")
            continue

        if cmd == "auto" or cmd.startswith("auto "):
            try:
                res_auto_cli = _m_auto.handle_auto_cli_command(tanya, input_fn=input)
                print_terminal("\n" + str(res_auto_cli.get("output") or ""))
            except Exception as e_auto_cli:
                print_terminal(f"\n[ERROR AUTO COMMAND]: {e_auto_cli}")
            continue

        if cmd in ("telegram", "tg") or cmd.startswith(("telegram ", "tg ")):
            try:
                res_tg_cli = _m_tg.handle_telegram_cli_command(tanya)
                print_terminal("\n" + str(res_tg_cli.get("output") or ""))
            except Exception as e_tg_cli:
                print_terminal(f"\n[ERROR TELEGRAM COMMAND]: {e_tg_cli}")
            continue

        if cmd in ("sinyal", "status", "status sinyal", "signal", "setup"):
            state_aktif = muat_state_sinyal()
            sig_aktif = SINYAL_AKTIF_DINAMIS or (state_aktif.get("sinyal") if state_aktif else None)
            sig_lama = SINYAL_SEBELUMNYA_DINAMIS or (state_aktif.get("sinyal_sebelumnya") if state_aktif else None)

            tick_now = mt5.symbol_info_tick(SYMBOL) if pastikan_mt5_aktif() else None
            bid_now = tick_now.bid if tick_now else 0.0

            print_terminal("\n" + "=" * 70)
            print_terminal("📊 [MONITORING STATUS SINYAL]")
            print_terminal(f"• Harga Bid MT5 Saat Ini: {bid_now:.2f}")

            # Evaluasi apakah ada sinyal yang benar-benar MASIH VALID
            sinyal_ditampilkan = None
            if sig_aktif and isinstance(sig_aktif, dict) and sig_aktif.get("lo"):
                st_aktif, al_aktif = evaluasi_validitas_sinyal(sig_aktif, bid_now)
                if sinyal_masih_aktif(st_aktif):
                    sinyal_ditampilkan = (sig_aktif, st_aktif, al_aktif)
                else:
                    # Sinyal sudah tidak valid -> bersihkan dari memori
                    simpan_state_sinyal(None, None, state_aktif.get("atas") if state_aktif else None, state_aktif.get("bawah") if state_aktif else None, "Reset Sinyal Invalid", hapus_riwayat=True)
                    SINYAL_AKTIF_DINAMIS = None

            if not sinyal_ditampilkan and sig_lama and isinstance(sig_lama, dict) and sig_lama.get("lo"):
                st_lama, al_lama = evaluasi_validitas_sinyal(sig_lama, bid_now)
                if sinyal_masih_aktif(st_lama):
                    sinyal_ditampilkan = (sig_lama, st_lama, al_lama)
                else:
                    simpan_state_sinyal(None, None, state_aktif.get("atas") if state_aktif else None, state_aktif.get("bawah") if state_aktif else None, "Reset Sinyal Invalid", hapus_riwayat=True)
                    SINYAL_SEBELUMNYA_DINAMIS = None

            if sinyal_ditampilkan:
                sig_t, st_t, al_t = sinyal_ditampilkan
                lbl_eks_t, _, info_eks_t = cek_status_eksekusi_sinyal(sig_t)
                kat_t, ket_r_t = tentukan_klasifikasi_risiko_sinyal(sig_t)
                tag_risk_icon = "⚠️" if kat_t == "HIGH RISK" else ("🛡️" if kat_t == "LOW RISK" else "⚡")

                print_terminal("\n" + "─" * 70)
                print_terminal(f"🎯 SINYAL AKTIF (MASIH VALID) — [{lbl_eks_t}]:")
                print_terminal(f"   • Setup Sinyal   : {sig_t['arah']} @ {sig_t['lo']:.2f} - {sig_t['hi']:.2f}")
                print_terminal(f"   • Tingkat Risiko : {tag_risk_icon} [{kat_t}] ({ket_r_t})")
                if kat_t == "HIGH RISK":
                    print_terminal("   • Pertimbangan   : ⚠️ Sinyal ini dadakan di LTF M5. Anda bebas SKIP / TIDAK DIAMBIL jika ingin santai, ATAU ambil dengan lot mini (0.25%).")
                print_terminal(f"   • Stop Loss & TP : SL {sig_t['sl']:.2f} | TP1 {sig_t['tp1']:.2f} | TP2 {sig_t.get('tp2', sig_t['tp1']):.2f}")
                print_terminal(f"   • Status Saat Ini: [{st_t}] -> {al_t}")
                print_terminal(f"   • Status di Akun : {lbl_eks_t} ({info_eks_t})")
                info_kentut_st = evaluasi_limit_kena_kentut(sig_t, bid_now)
                if info_kentut_st:
                    print_terminal(f"   • Note Limit     : [{info_kentut_st['judul']}]")
                    print_terminal(f"     (Anti Kentut)    {info_kentut_st['catatan']}")
                mm_s = hitung_mm_sinyal(sig_t['lo'], sig_t['hi'], sig_t['sl'], sig_t['tp1'], sig_t.get('tp2', 0))
                if mm_s:
                    from modules.utils import format_price_distance
                    sl_dist_txt = format_price_distance(mm_s['jarak_sl'], spec=mm_s, include_mt5_points=True, include_pips=True)
                    print_terminal(f"   • Rasio R:R      : TP1 1:{mm_s['rrr_tp1']:.1f} | TP2 1:{mm_s['rrr_tp2']:.1f} (Jarak SL: {sl_dist_txt})")
                    if kat_t == "HIGH RISK":
                        print_terminal(f"   • Lot High Risk  : {mm_s.get('lot_025', mm_s['lot_05']):.2f} lot (Risiko mini 0.25%: -${mm_s.get('risk_025_usd', mm_s['risk_05_usd']):.2f}) [batas maksimum bila tetap diambil]")
                    print_terminal(f"   • Rekomendasi Lot: 0.5% (Konservatif): {mm_s['lot_05']:.2f} lot (-${mm_s['risk_05_usd']:.2f}) | 1.0% (Risiko Lebih Tinggi): {mm_s['lot_10']:.2f} lot (-${mm_s['risk_10_usd']:.2f})")
                    if mm_s.get("melebihi_batas"):
                        print_terminal(f"   ⚠️ Lot minimum broker ({mm_s['lot_05']:.2f}) membuat risiko melebihi 0.5% modal — pertimbangkan SL lebih dekat atau lewati setup.")
            else:
                print_terminal("\n" + "─" * 70)
                print_terminal("🎯 STATUS SINYAL: WAIT / BELUM ADA SETUP AKTIF (Menunggu konfirmasi jemputan zona baru).")
                print_terminal("   (Sinyal sebelumnya yang sudah tidak valid/selesai telah dibersihkan).")

            if state_aktif:
                print_terminal("\n" + "─" * 70)
                print_terminal(f"• Terakhir Disimpan : {state_aktif.get('waktu_simpan', '-')}")
                if state_aktif.get("bawah"):
                    lb, hb, jb = state_aktif["bawah"]
                    print_terminal(f"• Zona Demand Bawah : {lb:.2f} - {hb:.2f} (Batas SL Zona: {jb:.2f})")
                if state_aktif.get("atas"):
                    la, ha, ja = state_aktif["atas"]
                    print_terminal(f"• Zona Supply Atas  : {la:.2f} - {ha:.2f} (Batas SL Zona: {ja:.2f})")
            print_terminal("=" * 70)
            continue

        # US News Radar (informasional; terisolasi, tidak memengaruhi scanner/order)
        try:
            if cmd == "news" or cmd.startswith("news "):
                _ask_news = None
                if client is not None:
                    _ask_news = lambda p: sanitasi_output_gemini(panggil_gemini(client, [{"role": "user", "parts": [{"text": p}]}])[0])
                _sig_ref = SINYAL_AKTIF_DINAMIS
                print_terminal("\n" + _m_news.handle_command(cmd, ask_ai=_ask_news, active_signal=_sig_ref))
                continue
            _is_unified_cmd = (
                cmd in ("scan all", "scan gabungan", "scan unified", "scanner gabungan", "scanner unified",
                        "scan all detail", "scan gabungan detail", "scan unified detail", "scanner gabungan detail", "scanner unified detail")
                or (
                    (cmd.startswith("pantau") or cmd.startswith("watch"))
                    and _m_unified.parse_monitor_command(tanya).get("mode") != "legacy_manual"
                )
            )
            if cmd.split()[0] in ("scan", "scanner", "zona", "zone", "smc", "snr", "snd"):
                try:
                    _amd_ln = _m_amd.context_lines()
                    if _amd_ln:
                        print_terminal("\n" + "\n".join(_amd_ln))
                except Exception:
                    pass
            if not _is_unified_cmd and cmd.split()[0] in ("scan", "scanner", "zona", "zone", "smc", "snr", "snd", "pantau", "watch"):
                print_terminal("\n" + "\n".join(_m_news.context_lines()))
        except Exception:
            pass

        catatan_jebol_otomatis = None
        if cmd.startswith("pantau") or cmd.startswith("watch"):
            teks_ai_terakhir = next((m["parts"][0]["text"] for m in reversed(riwayat_chat) if m["role"] == "model"), "")
            mon_parsed = _m_unified.parse_monitor_command(tanya)
            if mon_parsed.get("mode") == "legacy_manual":
                hasil_pantau = mode_pantau_mt5(tanya, teks_ai_terakhir)
                if hasil_pantau:
                    catatan_jebol_otomatis = hasil_pantau
                    jawab_refresh = input("\nZona telah ditembus! Ingin AI menjelaskan alasan kenapa jebol & mencari zona baru sekarang? (y/n) [y]: ").strip().lower()
                    if jawab_refresh in ("", "y", "ya", "yes"):
                        cmd = "refresh"
                    else:
                        continue
                else:
                    continue
            else:
                _m_unified.run_unified_pantau(tanya, teks_ai_terakhir)
                continue

        if cmd.startswith(("ambil ", "tandai ", "skip ", "batal ambil ", "tidak ambil ")):
            is_batal = cmd.startswith(("skip ", "batal ambil ", "tidak ambil "))
            angka_list = [int(x) for x in re.findall(r"\d+", cmd)]
            if not angka_list and "terakhir" in cmd:
                if os.path.exists(FILE_JURNAL_SINYAL):
                    with open(FILE_JURNAL_SINYAL, "r", encoding="utf-8") as f_cnt:
                        jml_baris = len(list(csv.DictReader(f_cnt)))
                    if jml_baris > 0:
                        angka_list = [jml_baris]
            if not angka_list:
                print_terminal("   [ℹ️ Gunakan format: 'ambil <nomor>' (contoh: ambil 7 atau ambil 7,8,20) atau 'skip <nomor>' (contoh: skip 9).]")
                continue
            status_set = "TIDAK (MANUAL)" if is_batal else "YA (MANUAL)"
            ok_t, info_t = tandai_sinyal_diambil_jurnal(angka_list, status_set, mode_by_id=False)
            if ok_t:
                label_aksi = "DIHAPUS dari daftar diambil (⚪ -)" if is_batal else "DITANDAI sebagai ✅ DIAMBIL"
                print_terminal(f"\n   [✅ BERHASIL]: Zona {info_t} telah {label_aksi}!")
                tampilkan_rekap()
            else:
                print_terminal(f"\n   [⚠️ GAGAL]: {info_t}")
            continue

        if cmd in ("rekap", "statistik", "stat", "jurnal", "journal", "evaluasi", "riwayat sinyal") or any(k in cmd for k in ("jurnal sinyal", "rekap sinyal", "cek jurnal", "tabel sinyal", "evaluasi sinyal", "zona kena sl", "zona kena tp", "mana zona")):
            tampilkan_rekap()
            continue

        if cmd in ("chart", "overlay", "chart status", "mt5 chart"):
            try:
                from modules.mt5_chart_overlay import get_overlay_status_text
                print_terminal("\n" + get_overlay_status_text())
            except Exception as e_ov:
                print_terminal(f"Gagal memeriksa status MT5 Chart Overlay: {e_ov}")
            continue

        if cmd in ("chart install", "overlay install", "install chart", "install overlay"):
            try:
                from modules.mt5_chart_overlay import export_mt5_chart_overlay, install_mql5_indicator
                inst = install_mql5_indicator()
                if inst.get("ok"):
                    print_terminal("\n[✅ BERHASIL]: Indikator XAUUSD_ZoneOverlay disalin ke MT5:")
                    print_terminal(f"   Tujuan (.mq5): {inst.get('dst_path')}")
                    if inst.get("ex5_copied"):
                        print_terminal(f"   Tujuan (.ex5): {inst.get('ex5_dst_path')}")
                    try:
                        snap_ov = create_market_snapshot()
                        scan_ov = scan_xauusd_zones(snapshot=snap_ov)
                        dec_ov = evaluate_trade_decision(snapshot=snap_ov, scan_result=scan_ov)
                        snr_ov = None
                        try:
                            s_res_ov, s_dec_ov, _ = _m_snr.scan_snr(snapshot=snap_ov, live=False, detailed=False)
                            snr_ov = {"scan_result": s_res_ov, "decision": s_dec_ov}
                        except Exception:
                            snr_ov = None
                        exp_ov = export_mt5_chart_overlay(
                            scan_result=scan_ov, decision=dec_ov, snr_result=snr_ov,
                            symbol=SYMBOL, force=True,
                        )
                        if exp_ov.get("ok"):
                            cnt_ov = exp_ov.get("counts") or {}
                            print_terminal(
                                f"   Overlay TSV diekspor: SMC={cnt_ov.get('smc', 0)} | "
                                f"SNR={cnt_ov.get('snr', 0)} | FVG={cnt_ov.get('fvg', 0)}"
                            )
                            for wp in (exp_ov.get("written_paths") or []):
                                print_terminal(f"   File TSV : {wp}")
                    except Exception as e_ov_exp:
                        print_terminal(f"   [INFO]: Ekspor awal zona tertunda ({e_ov_exp}) — jalankan 'scan' / 'scan all'.")
                    print_terminal("   Langkah berikutnya di MT5:")
                    if inst.get("ex5_copied"):
                        print_terminal("   1. Di MT5 tekan Ctrl+N (Navigator) -> klik kanan Indicators -> Refresh -> drag 'XAUUSD_ZoneOverlay' ke chart XAUUSD (cek Ctrl+I untuk memastikan terpasang).")
                        print_terminal("   2. Compile di MetaEditor (F4 -> F7) opsional karena file .ex5 sudah ikut disalin.")
                    else:
                        print_terminal("   1. Tekan F4 di MT5 (buka MetaEditor) -> buka Indicators\\XAUUSD_ZoneOverlay.mq5 -> tekan F7 (Compile).")
                        print_terminal("   2. Di MT5 tekan Ctrl+N (Navigator) -> Indicators -> drag 'XAUUSD_ZoneOverlay' ke chart XAUUSD (cek Ctrl+I untuk memastikan terpasang).")
                else:
                    print_terminal(f"\n[⚠️ GAGAL]: {inst.get('reason')}")
            except Exception as e_ov_i:
                print_terminal(f"Gagal memasang indikator MT5 Chart Overlay: {e_ov_i}")
            continue

        if cmd in ("scan all detail", "scan gabungan detail", "scan unified detail", "scanner gabungan detail", "scanner unified detail"):
            try:
                cyc_u_det = _m_unified.run_unified_scan(symbol=SYMBOL, detailed=True)
                print_terminal("\n" + cyc_u_det["formatted_report"])
            except Exception as e_u_d:
                print_terminal(f"Gagal menjalankan Scan Gabungan Detail: {e_u_d}")
            continue

        if cmd in ("scan all", "scan gabungan", "scan unified", "scanner gabungan", "scanner unified"):
            try:
                cyc_u = _m_unified.run_unified_scan(symbol=SYMBOL, detailed=False)
                print_terminal("\n" + cyc_u["formatted_report"])
            except Exception as e_u:
                print_terminal(f"Gagal menjalankan Scan Gabungan: {e_u}")
            continue

        if cmd in ("scan snr detail", "scanner snr detail", "snr detail", "scan snd detail", "scanner snd detail", "snd detail"):
            try:
                res_snr_d, dec_snr_d, txt_snr_det = _m_snr.scan_snr_detail()
                try:
                    from modules.mt5_chart_overlay import export_mt5_chart_overlay
                    export_mt5_chart_overlay(snr_result={"scan_result": res_snr_d, "decision": dec_snr_d}, symbol=SYMBOL)
                except Exception:
                    pass
                print_terminal("\n" + txt_snr_det)
            except Exception as e_snr_d:
                print_terminal(f"Gagal menjalankan SNR Scanner Detail: {e_snr_d}")
            continue

        if cmd in ("scan snr", "scanner snr", "snr", "scan snd", "scanner snd", "snd"):
            try:
                res_snr, dec_snr, txt_snr = _m_snr.scan_snr(detailed=False)
                try:
                    from modules.mt5_chart_overlay import export_mt5_chart_overlay
                    export_mt5_chart_overlay(snr_result={"scan_result": res_snr, "decision": dec_snr}, symbol=SYMBOL)
                except Exception:
                    pass
                print_terminal("\n" + txt_snr)
            except Exception as e_snr:
                print_terminal(f"Gagal menjalankan SNR Scanner: {e_snr}")
            continue

        if cmd in ("scan detail", "scanner detail", "zona detail", "zone detail", "scan smc detail", "smc detail"):
            try:
                snap = create_market_snapshot()
                hasil_scan = scan_xauusd_zones(snapshot=snap)
                dec = evaluate_trade_decision(snapshot=snap, scan_result=hasil_scan)
                try:
                    from modules.mt5_chart_overlay import export_mt5_chart_overlay
                    export_mt5_chart_overlay(scan_result=hasil_scan, decision=dec, symbol=SYMBOL)
                except Exception:
                    pass
                print_terminal("\n" + format_scan_presentation(hasil_scan, dec, detailed=True))
            except Exception as e_sc:
                print_terminal(f"Gagal menjalankan Zone Scanner Detail: {e_sc}")
            continue

        if cmd in ("zona", "zone", "scanner", "scan", "smc", "scan smc"):
            try:
                snap = create_market_snapshot()
                hasil_scan = scan_xauusd_zones(snapshot=snap)
                dec = evaluate_trade_decision(snapshot=snap, scan_result=hasil_scan)
                try:
                    from modules.mt5_chart_overlay import export_mt5_chart_overlay
                    export_mt5_chart_overlay(scan_result=hasil_scan, decision=dec, symbol=SYMBOL)
                except Exception:
                    pass
                print_terminal("\n" + format_scan_presentation(hasil_scan, dec, detailed=False))
            except Exception as e_sc:
                print_terminal(f"Gagal menjalankan Zone Scanner: {e_sc}")
            continue

        if cmd in ("audit", "audit mt5", "cek akun", "cek order", "audit order"):
            try:
                print_terminal("\n" + "=" * 70)
                print_terminal("AUDIT FAKTA AKUN MT5, PENDING ORDER & VOLATILITAS PASAR")
                print_terminal("=" * 70)
                info_mt5 = cek_posisi_terbuka_mt5(SYMBOL)
                print_terminal(info_mt5)
                try:
                    df_d1 = ambil_data(SYMBOL, "D1", 20)
                    if df_d1 is not None and len(df_d1) >= 14:
                        ref_price = float(df_d1["Close"].iloc[-1])
                        adr_text = analisa_adr_exhaustion(df_d1, ref_price)
                        print_terminal(adr_text)
                except Exception as e_adr:
                    print_terminal(f"ADR Info tidak dapat dimuat: {e_adr}")
                print_terminal("=" * 70)
            except Exception as e_aud:
                print_terminal(f"Gagal melakukan audit MT5: {e_aud}")
            continue

        if cmd in ("diag", "diagnostik", "diagnostic", "scan diag"):
            try:
                snap = create_market_snapshot()
                hasil_scan = scan_xauusd_zones(snapshot=snap)
                print_terminal("\n" + format_diagnostic_report(hasil_scan))
            except Exception as e_diag:
                print_terminal(f"Gagal menjalankan diagnostik scanner: {e_diag}")
            continue

        if cmd in ("help", "bantuan", "menu", "?", "panduan"):
            print_terminal("\n" + format_command_menu_help())
            continue

        if cmd in ("simpan", "save"):
            nama_file = os.path.join(_DIR_SCRIPT, f"Jurnal_XAUUSD_{datetime.now():%Y%m%d_%H%M%S}.md")
            rows_jurnal, _ = evaluasi_dan_perbarui_jurnal_sinyal()
            tabel_md = susun_tabel_jurnal_markdown(rows_jurnal)
            with open(nama_file, "w", encoding="utf-8") as f:
                f.write(f"# Jurnal Analisis {SYMBOL} — {datetime.now():%Y-%m-%d %H:%M:%S}\n\n")
                f.write("## 📋 Tabel Jurnal Sinyal & Evaluasi Zona (Hit TP vs Hit SL)\n\n")
                f.write(tabel_md)
                f.write("\n---\n\n")
                for msg in riwayat_chat[1:]:
                    role = "AI Analis" if msg["role"] == "model" else "Trader"
                    f.write(f"## {role}\n{msg['parts'][0]['text']}\n\n---\n\n")
            print_terminal(f"   Jurnal berhasil disimpan ke: {nama_file}")
            continue

        if cmd in ("refresh", "update"):
            if client is None:
                print_terminal("\n   [INFO]: Gemini AI tidak aktif. Memperbarui data market dan Python Scanner...")
                try:
                    snap = create_market_snapshot()
                    hasil_scan = scan_xauusd_zones(snapshot=snap)
                    dec = evaluate_trade_decision(snapshot=snap, scan_result=hasil_scan)
                    print_terminal("\n" + format_scan_presentation(hasil_scan, dec, detailed=False))
                except Exception as e_rf:
                    print_terminal(f"Gagal memperbarui scanner: {e_rf}")
                continue

            # Jika user ketik refresh manual, cek juga apakah zona dari AI sebelumnya sudah ditembus oleh harga terbaru
            teks_ai_lama = next((m["parts"][0]["text"] for m in reversed(riwayat_chat) if m["role"] == "model"), "")
            target_lama = ekstrak_target_ai(teks_ai_lama)
            try:
                info_jurnal_ref = ringkasan_jurnal_untuk_ai(5)
                prompt_baru = kumpulkan_konteks_mt5(is_refresh=True) + (f"\n\n{info_jurnal_ref}" if info_jurnal_ref else "")
            except KonteksError as e_ctx:
                print_terminal(f"\n   Gagal menarik data MT5: {e_ctx}")
                continue

            if not catatan_jebol_otomatis and CATATAN_JEBOL_PANTAU:
                catatan_jebol_otomatis = "\n".join(CATATAN_JEBOL_PANTAU)
                CATATAN_JEBOL_PANTAU.clear()

            if not catatan_jebol_otomatis and any(target_lama.values()):
                m_harga = re.search(r"Bid\s+(\d+(?:\.\d+)?)", prompt_baru)
                if m_harga:
                    h_skrg = float(m_harga.group(1))
                    if target_lama["atas"] and h_skrg > target_lama["atas"][2]:
                        catatan_jebol_otomatis = f"Zona Supply Atas sebelumnya ({target_lama['atas'][0]:.2f}-{target_lama['atas'][1]:.2f}) telah JEBOL ke atas (Harga sekarang {h_skrg:.2f} > batas {target_lama['atas'][2]:.2f})."
                    elif target_lama["bawah"] and h_skrg < target_lama["bawah"][2]:
                        catatan_jebol_otomatis = f"Zona Demand Bawah sebelumnya ({target_lama['bawah'][0]:.2f}-{target_lama['bawah'][1]:.2f}) telah JEBOL ke bawah (Harga sekarang {h_skrg:.2f} < batas {target_lama['bawah'][2]:.2f})."
                    elif target_lama["sinyal"]:
                        s = target_lama["sinyal"]
                        if (s["arah"] == "BUY" and h_skrg <= s["sl"]) or (s["arah"] == "SELL" and h_skrg >= s["sl"]):
                            catatan_jebol_otomatis = f"Sinyal {s['arah']} sebelumnya ({s['lo']:.2f}-{s['hi']:.2f}) telah BATAL / JEBOL SL ({s['sl']:.2f}) karena harga sekarang di {h_skrg:.2f}."

            if catatan_jebol_otomatis:
                prompt_baru += (
                    f"\n\n[PENTING — EVALUASI FORENSIK ZONA SEBELUMNYA YANG JEBOL]:\n{catatan_jebol_otomatis}\n"
                    "INSTRUKSI KHUSUS: Pada bagian paling atas jawabanmu, buat bagian berjudul "
                    "'🔍 EVALUASI KENAPA ZONA SEBELUMNYA JEBOL (POST-BREAKOUT AUTOPSY)'. "
                    "Jelaskan secara objektif dan detail dari data terbaru: kenapa zona tersebut gagal menahan harga "
                    "(apakah karena lonjakan volume/orderan besar institusi, dampak korelasi USD/berita, ketiadaan CHoCH konfirmasi di M5, atau likuiditas di balik zona yang sedang diincar), "
                    "serta apakah penjebolan ini adalah VALID BREAKOUT (sehingga zona lama berubah menjadi Breaker/Flip Zone untuk dicari Retest-nya) atau FAKEOUT/LIQUIDITY SWEEP!"
                )

            print_terminal("   Mengirim data live ke AI (streaming real-time)...", end="\r")
            jwb_baru, mdl = panggil_gemini(client, prompt_baru, stream_output=True)
            if jwb_baru:
                jwb_baru = sanitasi_output_gemini(jwb_baru)
                _tgt_baru = ekstrak_target_ai(jwb_baru)
                _cand_baru = _tgt_baru.get("sinyal")
                if _cand_baru and mdl:
                    _cand_baru["model"] = mdl
                sinyal_kandidat = terapkan_gerbang(_cand_baru)
                if sinyal_kandidat and mdl:
                    sinyal_kandidat["model"] = mdl
                tick_ref = mt5.symbol_info_tick(SYMBOL) if pastikan_mt5_aktif() else None
                bid_ref = tick_ref.bid if tick_ref else 0.0
                st_aktif_ref = "UNKNOWN"
                if SINYAL_AKTIF_DINAMIS and isinstance(SINYAL_AKTIF_DINAMIS, dict) and bid_ref > 0:
                    st_aktif_ref, _ = evaluasi_validitas_sinyal(SINYAL_AKTIF_DINAMIS, bid_ref)

                # 🔒 SIGNAL & DIRECTIONAL LOCK via helper terpusat (konteks REFRESH)
                sig_pilih, sig_rw, logs_lock, diubah = putuskan_sinyal_terkunci(
                    sinyal_kandidat,
                    SINYAL_AKTIF_DINAMIS,
                    status_aktif=st_aktif_ref,
                    paksa_ganti=False,
                    izinkan_balik_arah=False,
                    konteks="REFRESH",
                )
                for p in logs_lock:
                    print_terminal(p)
                if sig_rw:
                    # Pengarsipan di Refresh adalah perubahan perilaku yang disengaja (jika sinyal lama diganti karena selesai/batal)
                    SINYAL_SEBELUMNYA_DINAMIS = sig_rw

                SINYAL_AKTIF_DINAMIS = sig_pilih
                if SINYAL_AKTIF_DINAMIS and isinstance(SINYAL_AKTIF_DINAMIS, dict):
                    if SINYAL_AKTIF_DINAMIS["arah"] == "BUY":
                        ZONA_BAWAH_DINAMIS = (SINYAL_AKTIF_DINAMIS["lo"], SINYAL_AKTIF_DINAMIS["hi"], SINYAL_AKTIF_DINAMIS["sl"])
                        ZONA_ATAS_DINAMIS = _tgt_baru.get("atas") or ZONA_ATAS_DINAMIS
                    else:
                        ZONA_ATAS_DINAMIS = (SINYAL_AKTIF_DINAMIS["lo"], SINYAL_AKTIF_DINAMIS["hi"], SINYAL_AKTIF_DINAMIS["sl"])
                        ZONA_BAWAH_DINAMIS = _tgt_baru.get("bawah") or ZONA_BAWAH_DINAMIS
                else:
                    ZONA_ATAS_DINAMIS = _tgt_baru.get("atas")
                    ZONA_BAWAH_DINAMIS = _tgt_baru.get("bawah")
                simpan_state_sinyal(SINYAL_AKTIF_DINAMIS, SINYAL_SEBELUMNYA_DINAMIS, atas=ZONA_ATAS_DINAMIS, bawah=ZONA_BAWAH_DINAMIS, catatan="Refresh Manual")
                riwayat_chat = [
                    {"role": "user", "parts": [{"text": prompt_baru}]},
                    {"role": "model", "parts": [{"text": jwb_baru}]},
                ]
            else:
                print_terminal("\nGagal memperbarui analisa (server padat). Coba lagi sebentar.")
            continue

        tanya_lower = tanya.lower()
        kata_kunci_sinyal = (
            "sinyal baru", "setup baru", "ganti sinyal", "reset sinyal",
            "buatkan sinyal", "minta sinyal", "minta setup", "rekomendasi sinyal",
            "cari sinyal baru", "cari setup baru", "buat sinyal baru"
        )
        minta_baru = any(k in tanya_lower for k in kata_kunci_sinyal)
        tanya_posisi = any(k in tanya_lower for k in (
            "posisi", "floating", "order", "pending", "tiket", "ticket",
            "lot", "akun", "saldo", "balance", "equity", "bep"
        ))

        live_snap = snapshot_live_qa()
        teks_kunci_qa = ""
        if SINYAL_AKTIF_DINAMIS and isinstance(SINYAL_AKTIF_DINAMIS, dict):
            sd_q = SINYAL_AKTIF_DINAMIS
            tick_q0 = mt5.symbol_info_tick(SYMBOL) if pastikan_mt5_aktif() else None
            bid_q0 = tick_q0.bid if tick_q0 else 0.0
            st_q0, al_q0 = evaluasi_validitas_sinyal(sd_q, bid_q0)
            if sinyal_masih_aktif(st_q0):
                teks_kunci_qa = (
                    f"\n[STATUS SINYAL AKTIF TERKUNCI]:\n"
                    f"- Sinyal Saat Ini: {sd_q['arah']} @ {sd_q['lo']:.2f}-{sd_q['hi']:.2f} | SL {sd_q['sl']:.2f} | TP1 {sd_q['tp1']:.2f} | TP2 {sd_q.get('tp2', sd_q['tp1']):.2f}\n"
                    f"- Status Validitas: [{st_q0}] -> {al_q0}\n"
                    f"- Jaga konsistensi: jangan menggeser/mengganti angka sinyal aktif ini kecuali trader meminta 'ganti sinyal' / 'sinyal baru'.\n"
                )

        if minta_baru:
            instruksi_qa = (
                f"Pertanyaan trader: \"{tanya}\"\n\n"
                f"{live_snap}\n"
                f"{teks_kunci_qa}\n"
                "🛡️ INSTRUKSI JAWABAN (PERMINTAAN SETUP / SINYAL BARU):\n"
                "1. Trader secara eksplisit meminta setup/sinyal baru.\n"
                "2. Periksa status Python Zone Scanner & konfirmasi multi-timeframe di atas. JIKA status pasar WAIT atau terdapat konflik tren HTF (misal H4 Bullish vs H1 Bearish): JELASKAN secara singkat, tegas, dan padat bahwa belum ada sinyal valid, pasar dalam fase WAIT, dan sebutkan zona mana yang paling logis untuk ditunggu. DILARANG memaksakan sinyal entry jika syarat belum terpenuhi!\n"
                "3. JIKA dan HANYA JIKA ada setup yang lolos validasi penuh: tuliskan rencana setup secara ringkas dan WAJIB sertakan blok [RADAR_TARGET] di baris paling akhir jawaban.\n"
                "4. Jawab langsung to the point tanpa basa-basi dan tanpa template A/B/C."
            )
        else:
            instruksi_qa = (
                f"Pertanyaan trader: \"{tanya}\"\n\n"
                f"{live_snap}\n"
                f"{teks_kunci_qa}\n"
                "🛡️ INSTRUKSI JAWABAN (MODE TANYA JAWAB CEPAT & TO THE POINT):\n"
                "1. JAWAB LANGSUNG KE INTI PERTANYAAN (MAKSIMAL 1-3 PARAGRAF RINGKAS, PADAT, DAN JELAS).\n"
                "2. DILARANG KERAS MENGGUNAKAN FORMAT TEMPLATE: DILARANG membuat bagian A, B, C; DILARANG menulis header '### A. Status Order Flow...', '### B...', dsb.\n"
                "3. DILARANG MEMBUAT BOX [SINYAL ...] DAN DILARANG MENYERTAKAN BLOK [RADAR_TARGET]! Trader HANYA bertanya biasa seputar market/zona/kondisi teknikal, BUKAN meminta sinyal baru.\n"
                f"{'4. Jelaskan status posisi/order/akun trader secara spesifik sesuai pertanyaannya.' if tanya_posisi else '4. DILARANG mengulang audit pending order atau saldo akun karena trader tidak bertanya tentang akun/posisi.'}\n"
                "5. Jika trader menanyakan zona teknikal tertentu (misal: 'zona X masih valid ga dan ada apa disitu' atau 'apakah ada zona buy yang valid'):\n"
                "   - Jelaskan langsung apa yang ada di area harga tersebut (misal: FVG H1, Order Block, Swing High/Low, Liquidity Pool, dsb. dari data MT5 di atas).\n"
                "   - Jelaskan apakah zona itu valid atau tidak berdasar bias HTF dan struktur terkini.\n"
                "   - Berikan arahan singkat: apakah layak ditunggu atau sebaiknya WAIT.\n"
                "6. Gunakan gaya bahasa profesional, lugas, santai namun presisi seperti rekan trader ahli (tanpa basa-basi)."
            )

        # Jika Gemini AI offline, infokan kepada trader dan arahkan ke perintah lokal
        if client is None:
            print_terminal("\n   [INFO]: Layanan Gemini AI tidak aktif (GEMINI_API_KEY belum dikonfigurasi atau offline).")
            print_terminal("   Gunakan perintah lokal scanner seperti 'scan', 'zona', 'pantau', 'jurnal', 'audit', atau 'help'.")
            continue

        # Untuk sesi Tanya Jawab, gunakan hanya percakapan Q&A terakhir (hingga 6 giliran terakhir)
        percakapan_qa = list(riwayat_chat[-6:]) if riwayat_chat else []
        konten_qa = percakapan_qa + [{"role": "user", "parts": [{"text": instruksi_qa}]}]

        print_terminal("   Menghubungi server AI...", end="\r")
        jawaban_qa, mdl = panggil_gemini(client, konten_qa, stream_output=True)
        if jawaban_qa:
            jawaban_qa = sanitasi_output_gemini(jawaban_qa)
            if minta_baru:
                _tgt_qa = ekstrak_target_ai(jawaban_qa)
                _cand_qa = _tgt_qa.get("sinyal")
                if _cand_qa and mdl:
                    _cand_qa["model"] = mdl
                sig_qa = terapkan_gerbang(_cand_qa)
                if sig_qa and mdl:
                    sig_qa["model"] = mdl
                izinkan_balik = any(k in tanya_lower for k in ("balik arah", "reversal", "ganti sell", "ganti buy", "switch"))
                tick_q = mt5.symbol_info_tick(SYMBOL) if pastikan_mt5_aktif() else None
                bid_q = tick_q.bid if tick_q else 0.0
                st_q_curr = "UNKNOWN"
                if SINYAL_AKTIF_DINAMIS and isinstance(SINYAL_AKTIF_DINAMIS, dict) and bid_q > 0:
                    st_q_curr, _ = evaluasi_validitas_sinyal(SINYAL_AKTIF_DINAMIS, bid_q)

                if sig_qa:
                    # 🔒 SIGNAL & DIRECTIONAL LOCK via helper terpusat (konteks QA)
                    sig_pilih, sig_rw, logs_lock, diubah = putuskan_sinyal_terkunci(
                        sig_qa,
                        SINYAL_AKTIF_DINAMIS,
                        status_aktif=st_q_curr,
                        paksa_ganti=minta_baru,
                        izinkan_balik_arah=izinkan_balik,
                        konteks="QA",
                    )
                    for p in logs_lock:
                        print_terminal(p)
                    if sig_rw:
                        SINYAL_SEBELUMNYA_DINAMIS = sig_rw
                    if diubah:
                        SINYAL_AKTIF_DINAMIS = sig_pilih
                        if SINYAL_AKTIF_DINAMIS["arah"] == "BUY":
                            ZONA_BAWAH_DINAMIS = (SINYAL_AKTIF_DINAMIS["lo"], SINYAL_AKTIF_DINAMIS["hi"], SINYAL_AKTIF_DINAMIS["sl"])
                            ZONA_ATAS_DINAMIS = _tgt_qa.get("atas") or ZONA_ATAS_DINAMIS
                        else:
                            ZONA_ATAS_DINAMIS = (SINYAL_AKTIF_DINAMIS["lo"], SINYAL_AKTIF_DINAMIS["hi"], SINYAL_AKTIF_DINAMIS["sl"])
                            ZONA_BAWAH_DINAMIS = _tgt_qa.get("bawah") or ZONA_BAWAH_DINAMIS
                        simpan_state_sinyal(SINYAL_AKTIF_DINAMIS, SINYAL_SEBELUMNYA_DINAMIS, ZONA_ATAS_DINAMIS, ZONA_BAWAH_DINAMIS, catatan=f"Update QA: {tanya[:30]}")
            else:
                # Tanya jawab biasa: bersihkan status penolakan parser agar tidak bocor ke giliran berikutnya
                _STATE_PARSER["ditolak"] = []

            riwayat_chat.append({"role": "user", "parts": [{"text": f"Pertanyaan trader: {tanya}"}]})
            riwayat_chat.append({"role": "model", "parts": [{"text": jawaban_qa}]})
        else:
            print_terminal("   Maaf, server AI sedang sibuk. Silakan kirim ulang pertanyaan Anda.")



if __name__ == "__main__":
    try:
        main()
    finally:
        try:
            _m_tg.get_telegram_bot().stop(timeout=2.0)
        except Exception:
            pass
        try:
            _m_auto.get_auto_execution_monitor().stop_background(timeout=2.0)
        except Exception:
            pass
        _tutup_mt5()
