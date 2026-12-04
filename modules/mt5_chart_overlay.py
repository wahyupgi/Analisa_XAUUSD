# -*- coding: utf-8 -*-
"""
modules/mt5_chart_overlay.py
Read-Only MT5 Chart Overlay Exporter & MQL5 Indicator Helper:
- Mengekspor zona SMC (Supply/Demand + FVG), zona SNR (Support/Resistance), dan Trade Plan aktif
  ke file TSV (`xauusd_zones_overlay.tsv`) pada folder `MQL5/Files` & `Common/Files` MT5.
- 100% read-only: tidak pernah memodifikasi logika scanner, scoring, validator, risiko, atau order.
- Fail-silent pada hook monitor agar tidak mengganggu proses scanning/eksekusi bila disk/MT5 sibuk.
"""
from __future__ import annotations

import hashlib
import os
import shutil
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from modules.config import SYMBOL
from modules.mt5_conn import MT5_IPC_LOCK
from modules.utils import format_wib_timestamp

_HEADER_COLS = (
    "KIND\tID\tSOURCE\tTF\tTYPE\tLOW\tHIGH\tMID\tSTART_TS\tSCORE\tGRADE\tFRESHNESS\tSTATUS\tLABEL"
)
_INVALID_MARKERS = frozenset({"INVALIDATED", "BROKEN", "REJECTED", "EXPIRED", "MITIGATED"})
_FILLED_FVG_MARKERS = frozenset(
    {"FULLY_MITIGATED", "FULL", "FILLED", "MITIGATED", "INVALIDATED", "BROKEN", "EXPIRED"}
)
_MAX_OVERLAY_SMC_ZONES = 8
_MAX_OVERLAY_SNR_ZONES = 8


def _overlay_min_score() -> float:
    raw = os.getenv("MT5_OVERLAY_MIN_SCORE")
    if raw is None or not str(raw).strip():
        return 70.0
    return max(0.0, _safe_float(raw, 70.0))

_WRITE_LOCK = threading.Lock()
_LAST_EXPORT_CACHE: Dict[str, Tuple[str, float]] = {}
_LAST_COUNTS_CACHE: Dict[str, Any] = {
    "updated_at": "-",
    "paths": [],
    "counts": {"smc": 0, "snr": 0, "fvg": 0, "plan": 0},
}


def _env_bool(name: str, default: bool = True) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


def _overlay_filename(filename: Optional[str] = None) -> str:
    val = str(filename or os.getenv("MT5_OVERLAY_FILENAME") or "xauusd_zones_overlay.tsv").strip()
    return val or "xauusd_zones_overlay.tsv"


def _sanitize_tsv(val: Any) -> str:
    return str(val if val is not None else "").replace("\t", " ").replace("\r", " ").replace("\n", " ").strip()


def _safe_float(val: Any, default: float = 0.0) -> float:
    try:
        if val is None:
            return default
        f = float(val)
        return f if (f == f and abs(f) != float("inf")) else default
    except Exception:
        return default


def _to_dict(obj: Any) -> Optional[Dict[str, Any]]:
    if obj is None:
        return None
    if isinstance(obj, dict):
        return obj
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        try:
            d = obj.to_dict()
            return d if isinstance(d, dict) else None
        except Exception:
            return None
    return None


def _to_mt5_epoch(val: Any) -> int:
    """
    Konversi timestamp zona (pd.Timestamp / datetime / epoch / ISO string) menjadi epoch detik MT5 (UTC).
    Catatan: Index DataFrame repo dibuat via `pd.to_datetime(rates['time'], unit='s')` (tz-naive UTC),
    sehingga datetime/Timestamp tz-naive WAJIB diperlakukan sebagai UTC, bukan waktu lokal OS.
    """
    if val is None or val == "":
        return 0
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        v = float(val)
        if v <= 0 or v != v:
            return 0
        # Jika milidetik (> tahun 2100 dalam detik)
        if v > 4_102_444_800:
            v = v / 1000.0
        return int(v)
    try:
        # pd.Timestamp atau datetime
        if hasattr(val, "tzinfo"):
            dt = val.to_pydatetime() if hasattr(val, "to_pydatetime") else val
            if getattr(dt, "tzinfo", None) is None:
                dt = dt.replace(tzinfo=timezone.utc)
            else:
                dt = dt.astimezone(timezone.utc)
            ep = int(dt.timestamp())
            return ep if ep > 0 else 0
    except Exception:
        pass
    try:
        import pandas as pd  # local import agar ringan saat startup

        ts = pd.to_datetime(val, errors="coerce")
        if ts is None or pd.isna(ts):
            return 0
        if getattr(ts, "tzinfo", None) is None:
            ts = ts.tz_localize("UTC")
        else:
            ts = ts.tz_convert("UTC")
        ep = int(ts.timestamp())
        return ep if ep > 0 else 0
    except Exception:
        return 0


def _is_mock_mt5(mt5_api: Any) -> bool:
    if mt5_api is None:
        return False
    cls_name = type(mt5_api).__name__
    if "Mock" in cls_name:
        return True
    return not callable(getattr(mt5_api, "terminal_info", None))


def _query_terminal_info(mt5_api: Any = None) -> Any:
    if mt5_api is not None:
        if _is_mock_mt5(mt5_api):
            return None
        try:
            return mt5_api.terminal_info()
        except Exception:
            return None
    try:
        import MetaTrader5 as mt5

        with MT5_IPC_LOCK:
            return mt5.terminal_info()
    except Exception:
        return None


def resolve_mt5_overlay_paths(
    mt5_api: Any = None,
    filename: Optional[str] = None,
    extra_dirs: Optional[List[str]] = None,
) -> List[str]:
    """
    Tentukan path file TSV overlay untuk MT5 (`MQL5/Files` & `Common/Files`).
    Pada MockMT5 (unit test), tidak pernah menyentuh folder `%APPDATA%` MT5 live kecuali `extra_dirs` diberikan.
    """
    fname = _overlay_filename(filename)
    candidates: List[str] = []

    if extra_dirs:
        for d in extra_dirs:
            d_str = str(d or "").strip()
            if d_str:
                os.makedirs(d_str, exist_ok=True)
                candidates.append(os.path.join(d_str, fname))

    env_dir = str(os.getenv("MT5_OVERLAY_DIR") or "").strip()
    if env_dir:
        os.makedirs(env_dir, exist_ok=True)
        candidates.append(os.path.join(env_dir, fname))

    is_mock = _is_mock_mt5(mt5_api)
    if not is_mock:
        t_info = _query_terminal_info(mt5_api=mt5_api)
        if t_info is not None:
            data_path = str(getattr(t_info, "data_path", "") or "").strip()
            if data_path and os.path.isdir(data_path) and os.path.isdir(os.path.join(data_path, "MQL5")):
                mql_files = os.path.join(data_path, "MQL5", "Files")
                os.makedirs(mql_files, exist_ok=True)
                candidates.append(os.path.join(mql_files, fname))
            common_path = str(getattr(t_info, "commondata_path", "") or "").strip()
            if common_path and os.path.isdir(common_path):
                common_files = os.path.join(common_path, "Files")
                if os.path.isdir(common_files):
                    candidates.append(os.path.join(common_files, fname))

        appdata = str(os.environ.get("APPDATA") or "").strip()
        if appdata:
            fallback_common = os.path.join(appdata, "MetaQuotes", "Terminal", "Common", "Files")
            if os.path.isdir(fallback_common):
                candidates.append(os.path.join(fallback_common, fname))

    seen = set()
    unique_paths: List[str] = []
    for p in candidates:
        norm = os.path.normcase(os.path.abspath(p))
        if norm not in seen:
            seen.add(norm)
            unique_paths.append(os.path.abspath(p))
    return unique_paths


def _extract_meta(
    scan_result: Optional[Dict[str, Any]],
    decision: Optional[Dict[str, Any]],
    snr_result: Optional[Dict[str, Any]],
    symbol: str,
) -> Tuple[str, str, float]:
    sc = scan_result if isinstance(scan_result, dict) else {}
    dec = decision if isinstance(decision, dict) else {}
    snr_wrap = snr_result if isinstance(snr_result, dict) else {}
    snr_sc = snr_wrap.get("scan_result") if isinstance(snr_wrap.get("scan_result"), dict) else snr_wrap

    htf_ctx = sc.get("htf_context") if isinstance(sc.get("htf_context"), dict) else {}
    h4 = str(htf_ctx.get("H4") or sc.get("htf_bias") or snr_sc.get("h4_bias") or "NETRAL").upper()
    h1 = str(htf_ctx.get("H1") or sc.get("h1_structure") or snr_sc.get("h1_bias") or "NETRAL").upper()
    px = _safe_float(
        sc.get("current_price")
        or dec.get("current_price")
        or snr_sc.get("snapshot_price")
        or snr_sc.get("price")
        or snr_sc.get("last_price"),
        0.0,
    )
    return h4, h1, px


def _is_price_on_valid_side(is_buy_zone: bool, lo: float, hi: float, cur_px: float) -> bool:
    """Pastikan zona buy berada di/bawah harga saat ini dan zona sell berada di/atas harga saat ini."""
    if cur_px <= 0.0:
        return True
    if is_buy_zone:
        return cur_px >= lo
    return cur_px <= hi


def _is_valid_smc_zone(zd: Dict[str, Any], cur_px: float = 0.0, min_score: float = 0.0) -> bool:
    if zd.get("is_valid") is False or zd.get("is_broken") is True or zd.get("is_expired") is True:
        return False
    if zd.get("is_far_reference") is True:
        return False
    for k in ("status", "freshness", "lifecycle_status"):
        if str(zd.get(k) or "").upper() in _INVALID_MARKERS:
            return False
    for k in ("zone_relevance", "radar_eligibility"):
        if str(zd.get(k) or "").upper() == "FAR_REFERENCE":
            return False
    if _safe_float(zd.get("score"), 0.0) < min_score:
        return False
    lo = _safe_float(zd.get("price_low", zd.get("low")), 0.0)
    hi = _safe_float(zd.get("price_high", zd.get("high")), 0.0)
    if not (lo > 0.0 and hi >= lo):
        return False
    z_type = str(zd.get("zone_type") or zd.get("type") or "").upper()
    if z_type in ("DEMAND", "SUPPLY"):
        return _is_price_on_valid_side(z_type == "DEMAND", lo, hi, cur_px)
    return True


def _is_valid_snr_zone(zd: Dict[str, Any], cur_px: float = 0.0, min_score: float = 0.0) -> bool:
    if zd.get("is_valid") is False or zd.get("is_broken") is True or zd.get("is_expired") is True:
        return False
    if zd.get("is_far_reference") is True:
        return False
    for k in ("lifecycle_status", "status", "freshness"):
        if str(zd.get(k) or "").upper() in _INVALID_MARKERS:
            return False
    for k in ("zone_relevance", "radar_eligibility"):
        if str(zd.get(k) or "").upper() == "FAR_REFERENCE":
            return False
    if _safe_float(zd.get("score"), 0.0) < min_score:
        return False
    lo = _safe_float(zd.get("low", zd.get("price_low")), 0.0)
    hi = _safe_float(zd.get("high", zd.get("price_high")), 0.0)
    if not (lo > 0.0 and hi >= lo):
        return False
    z_type = str(zd.get("zone_type") or zd.get("type") or "").upper()
    is_res = z_type in ("RESISTANCE", "SUPPLY")
    return _is_price_on_valid_side(not is_res, lo, hi, cur_px)


def _is_valid_fvg_for_overlay(
    fvg: Dict[str, Any],
    parent_z_type: str,
    parent_lo: float,
    parent_hi: float,
    cur_px: float,
) -> bool:
    """Saring FVG yang sudah terisi penuh (FULL/MITIGATED) atau berada di sisi harga yang berlawanan."""
    f_lo = _safe_float(fvg.get("price_low", fvg.get("low")), 0.0)
    f_hi = _safe_float(fvg.get("price_high", fvg.get("high")), 0.0)
    if not (f_lo > 0.0 and f_hi > f_lo):
        return False
    f_st = _sanitize_tsv(fvg.get("status") or "UNTOUCHED").upper()
    if f_st in _FILLED_FVG_MARKERS or "FULL" in f_st or "FILLED" in f_st:
        return False
    if cur_px > 0.0:
        f_type = _sanitize_tsv(fvg.get("type") or ("BULLISH_FVG" if parent_z_type == "DEMAND" else "BEARISH_FVG")).upper()
        is_bull = "BULL" in f_type
        price_in_parent = parent_lo <= cur_px <= parent_hi
        if not price_in_parent and not _is_price_on_valid_side(is_bull, f_lo, f_hi, cur_px):
            return False
    return True


def _format_row(
    kind: str,
    obj_id: str,
    source: str,
    tf: str,
    z_type: str,
    lo: float,
    hi: float,
    mid: float,
    start_ts: int,
    score: float,
    grade: str,
    freshness: str,
    status: str,
    label: str,
) -> str:
    return "\t".join([
        _sanitize_tsv(kind),
        _sanitize_tsv(obj_id),
        _sanitize_tsv(source),
        _sanitize_tsv(tf),
        _sanitize_tsv(z_type),
        f"{lo:.3f}",
        f"{hi:.3f}",
        f"{mid:.3f}",
        str(int(start_ts)),
        f"{score:.1f}",
        _sanitize_tsv(grade or "-"),
        _sanitize_tsv(freshness or "-"),
        _sanitize_tsv(status or "-"),
        _sanitize_tsv(label),
    ])


def build_overlay_rows_with_counts(
    scan_result: Optional[Dict[str, Any]] = None,
    decision: Optional[Dict[str, Any]] = None,
    snr_result: Optional[Dict[str, Any]] = None,
    symbol: str = SYMBOL,
    impulse_info: Optional[Dict[str, Any]] = None,
) -> Tuple[List[str], Dict[str, int]]:
    """Susun baris TSV overlay 14 kolom beserta ringkasan jumlah objek tanpa mengubah input."""
    sc = scan_result if isinstance(scan_result, dict) else {}
    dec = decision if isinstance(decision, dict) else {}
    snr_wrap = snr_result if isinstance(snr_result, dict) else {}

    rows: List[str] = [_HEADER_COLS]
    counts = {"smc": 0, "snr": 0, "fvg": 0, "plan": 0}

    h4_bias, h1_bias, cur_px = _extract_meta(sc, dec, snr_wrap, symbol)
    now_wib = format_wib_timestamp(default_now=True)
    meta_label = f"{now_wib} | H4:{h4_bias} H1:{h1_bias} | Px:{cur_px:.2f}"
    rows.append(
        _format_row(
            "META", symbol, "HYBRID", "-", "-", 0.0, 0.0, 0.0, int(time.time()),
            0.0, "-", "-", "-", meta_label,
        )
    )

    # 1. SMC Zones + FVG
    min_ov_score = _overlay_min_score()
    smc_pool: List[Tuple[int, Dict[str, Any]]] = []
    seen_smc = set()
    for is_active_bucket, raw_list in ((1, sc.get("active_zones") or []), (0, sc.get("radar_zones") or [])):
        for item in raw_list:
            zd = _to_dict(item)
            if not zd or not _is_valid_smc_zone(zd, cur_px=cur_px, min_score=min_ov_score):
                continue
            zid = _sanitize_tsv(zd.get("zone_id") or "")
            if not zid or zid in seen_smc:
                continue
            seen_smc.add(zid)
            smc_pool.append((is_active_bucket, zd))

    if isinstance(impulse_info, dict) and impulse_info.get("detected"):
        pb_z = _to_dict(impulse_info.get("pullback_zone"))
        if pb_z and _is_valid_smc_zone(pb_z, cur_px=cur_px, min_score=min_ov_score):
            pb_zid = _sanitize_tsv(pb_z.get("zone_id") or "")
            if pb_zid and pb_zid not in seen_smc:
                seen_smc.add(pb_zid)
                smc_pool.append((1, pb_z))

    def _smc_sort_key(pair: Tuple[int, Dict[str, Any]]) -> Tuple[int, int, float, float]:
        is_act, z = pair
        sc_val = _safe_float(z.get("score"), 0.0)
        lo_v = _safe_float(z.get("price_low", z.get("low")), 0.0)
        hi_v = _safe_float(z.get("price_high", z.get("high")), 0.0)
        mid_v = (lo_v + hi_v) / 2.0
        dist = abs(cur_px - mid_v) if cur_px > 0.0 else 0.0
        return (-is_act, -(1 if sc_val >= 70.0 else 0), -sc_val, dist)

    smc_pool.sort(key=_smc_sort_key)
    smc_pool = smc_pool[:_MAX_OVERLAY_SMC_ZONES]

    for is_active_bucket, zd in smc_pool:
        zid = _sanitize_tsv(zd.get("zone_id") or "")
        tf = _sanitize_tsv(zd.get("timeframe") or "-")
        z_type = _sanitize_tsv(zd.get("zone_type") or zd.get("type") or "-").upper()
        lo = _safe_float(zd.get("price_low", zd.get("low")), 0.0)
        hi = _safe_float(zd.get("price_high", zd.get("high")), 0.0)
        mid = _safe_float(zd.get("midpoint"), (lo + hi) / 2.0)
        score = _safe_float(zd.get("score"), 0.0)
        grade = _sanitize_tsv(zd.get("grade") or "-")
        fresh = _sanitize_tsv(zd.get("freshness") or "FRESH").upper()
        rel = _sanitize_tsv(zd.get("zone_relevance") or ("ACTIVE" if is_active_bucket else "RADAR")).upper()
        status = "ACTIVE" if rel == "ACTIVE" else "RADAR"
        start_ts = _to_mt5_epoch(zd.get("ob_candle_time")) or _to_mt5_epoch(zd.get("bos_candle_time"))
        lbl_tag = "IMP" if (str(zd.get("source") or "").upper() == "IMPULSE" or zd.get("is_impulse_follow")) else "SMC"
        label = f"[{lbl_tag} {tf}] {z_type} {score:.1f} ({grade}) {fresh}"
        rows.append(_format_row("SMC_ZONE", zid, "SMC", tf, z_type, lo, hi, mid, start_ts, score, grade, fresh, status, label))
        counts["smc"] += 1

        fvg = zd.get("fvg_confirmation")
        if isinstance(fvg, dict) and _is_valid_fvg_for_overlay(fvg, z_type, lo, hi, cur_px):
            f_lo = _safe_float(fvg.get("price_low", fvg.get("low")), 0.0)
            f_hi = _safe_float(fvg.get("price_high", fvg.get("high")), 0.0)
            f_type = _sanitize_tsv(fvg.get("type") or ("BULLISH_FVG" if z_type == "DEMAND" else "BEARISH_FVG")).upper()
            f_st = _sanitize_tsv(fvg.get("status") or "UNTOUCHED").upper()
            f_short = "BULL" if "BULL" in f_type else "BEAR"
            f_st_short = "UNT" if f_st == "UNTOUCHED" else "PART"
            f_ts = _to_mt5_epoch(fvg.get("time")) or start_ts
            f_mid = (f_lo + f_hi) / 2.0
            f_lbl = f"FVG {tf} {f_short} ({f_st_short})"
            rows.append(_format_row("FVG", f"FVG_{zid}", "SMC", tf, f_type, f_lo, f_hi, f_mid, f_ts, score, grade, f_st, status, f_lbl))
            counts["fvg"] += 1

    # 2. SNR Zones
    snr_sc = snr_wrap.get("scan_result") if isinstance(snr_wrap.get("scan_result"), dict) else snr_wrap
    snr_ranked = snr_sc.get("ranked_zones") if isinstance(snr_sc.get("ranked_zones"), dict) else {}
    snr_raw_list: List[Dict[str, Any]] = []
    for container in (snr_sc, snr_ranked):
        for key in ("active_resistances", "active_supports", "resistances", "supports", "active_zones", "zones"):
            for item in (container.get(key) or []):
                zd = _to_dict(item)
                if zd:
                    snr_raw_list.append(zd)

    snr_pool: List[Dict[str, Any]] = []
    seen_snr = set()
    for zd in snr_raw_list:
        if not _is_valid_snr_zone(zd, cur_px=cur_px, min_score=min_ov_score):
            continue
        zid = _sanitize_tsv(zd.get("zone_id") or "")
        if not zid or zid in seen_snr:
            continue
        seen_snr.add(zid)
        snr_pool.append(zd)

    snr_pool.sort(key=lambda z: (-(1 if _safe_float(z.get("score"), 0.0) >= 70.0 else 0), -_safe_float(z.get("score"), 0.0)))
    snr_pool = snr_pool[:_MAX_OVERLAY_SNR_ZONES]

    for zd in snr_pool:
        zid = _sanitize_tsv(zd.get("zone_id") or "")
        tf = _sanitize_tsv(zd.get("timeframe") or "H1").upper()
        z_type_raw = _sanitize_tsv(zd.get("zone_type") or zd.get("type") or "").upper()
        z_type = "RESISTANCE" if z_type_raw in ("RESISTANCE", "SUPPLY") else "SUPPORT"
        short_t = "RES" if z_type == "RESISTANCE" else "SUP"
        lo = _safe_float(zd.get("low", zd.get("price_low")), 0.0)
        hi = _safe_float(zd.get("high", zd.get("price_high")), 0.0)
        mid = _safe_float(zd.get("midpoint"), (lo + hi) / 2.0)
        score = _safe_float(zd.get("score"), 0.0)
        grade = _sanitize_tsv(zd.get("grade") or "-")
        touches = int(_safe_float(zd.get("touch_count"), 0.0))
        fresh = _sanitize_tsv(zd.get("freshness") or ("FRESH" if touches == 0 else f"TESTED_{touches}X")).upper()
        status = _sanitize_tsv(zd.get("lifecycle_status") or zd.get("status") or "ACTIVE").upper()
        start_ts = _to_mt5_epoch(zd.get("formation_time")) or _to_mt5_epoch(zd.get("confirmed_time"))
        label = f"[SNR {tf}] {short_t} {score:.1f} ({grade}) {fresh}"
        rows.append(_format_row("SNR_ZONE", zid, "SNR", tf, z_type, lo, hi, mid, start_ts, score, grade, fresh, status, label))
        counts["snr"] += 1

    # 3. Trade Plan Lines (jika tersedia & lengkap)
    snr_dec = snr_wrap.get("decision") if isinstance(snr_wrap.get("decision"), dict) else {}
    plan = None
    for cand_plan in (dec.get("plan"), dec.get("best_trade_plan"), snr_dec.get("plan"), snr_dec.get("best_trade_plan")):
        if isinstance(cand_plan, dict):
            ent = _safe_float(cand_plan.get("entry", cand_plan.get("effective_entry")), 0.0)
            sl_p = _safe_float(cand_plan.get("sl"), 0.0)
            tp_p = _safe_float(cand_plan.get("tp1", cand_plan.get("tp")), 0.0)
            if ent > 0.0 and sl_p > 0.0 and tp_p > 0.0:
                plan = (cand_plan, ent, sl_p, tp_p)
                break

    if plan is not None:
        plan_d, ent, sl_p, tp_p = plan
        p_dir = _sanitize_tsv(plan_d.get("direction") or "PLAN").upper()
        p_tf = _sanitize_tsv(plan_d.get("zone_timeframe") or plan_d.get("timeframe") or "-")
        p_src = _sanitize_tsv(plan_d.get("source") or "HYBRID").upper()
        p_id = _sanitize_tsv(plan_d.get("zone_id") or "ACTIVE_PLAN")
        p_score = _safe_float(plan_d.get("zone_score") or plan_d.get("score"), 0.0)
        p_grade = _sanitize_tsv(plan_d.get("zone_grade") or plan_d.get("grade") or "-")
        rows.append(_format_row("PLAN_ENTRY", f"PLAN_ENTRY_{p_id}", p_src, p_tf, p_dir, ent, ent, ent, 0, p_score, p_grade, "-", "PLAN", f"PLAN {p_dir} ENTRY {ent:.2f}"))
        rows.append(_format_row("PLAN_SL", f"PLAN_SL_{p_id}", p_src, p_tf, p_dir, sl_p, sl_p, sl_p, 0, p_score, p_grade, "-", "PLAN", f"PLAN {p_dir} SL {sl_p:.2f}"))
        rows.append(_format_row("PLAN_TP", f"PLAN_TP_{p_id}", p_src, p_tf, p_dir, tp_p, tp_p, tp_p, 0, p_score, p_grade, "-", "PLAN", f"PLAN {p_dir} TP {tp_p:.2f}"))
        counts["plan"] = 1

    return rows, counts


def build_overlay_rows(
    scan_result: Optional[Dict[str, Any]] = None,
    decision: Optional[Dict[str, Any]] = None,
    snr_result: Optional[Dict[str, Any]] = None,
    symbol: str = SYMBOL,
    impulse_info: Optional[Dict[str, Any]] = None,
) -> List[str]:
    """Susun daftar baris TSV overlay 14 kolom dari hasil scan SMC + SNR tanpa mutasi input."""
    rows, _ = build_overlay_rows_with_counts(
        scan_result=scan_result,
        decision=decision,
        snr_result=snr_result,
        symbol=symbol,
        impulse_info=impulse_info,
    )
    return rows


def _atomic_write_text(path: str, content: str) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp_path = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
    try:
        with open(tmp_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
        os.replace(tmp_path, path)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass


def _collect_invalidated_zone_ids(
    scan_result: Optional[Dict[str, Any]] = None,
    snr_result: Optional[Dict[str, Any]] = None,
) -> set:
    """Kumpulkan zone_id yang eksplisit invalid/broken/expired/rejected pada hasil scan terbaru."""
    inv_ids = set()
    sc = scan_result if isinstance(scan_result, dict) else {}
    for rz in (sc.get("rejected_zones") or []):
        zd = _to_dict(rz)
        if zd:
            zid = _sanitize_tsv(zd.get("zone_id") or "")
            if zid:
                inv_ids.add(zid)
    for key in ("active_zones", "radar_zones", "far_reference_zones"):
        for item in (sc.get(key) or []):
            zd = _to_dict(item)
            if not zd:
                continue
            zid = _sanitize_tsv(zd.get("zone_id") or "")
            if not zid:
                continue
            if (
                zd.get("is_valid") is False
                or zd.get("is_broken") is True
                or zd.get("is_expired") is True
                or any(str(zd.get(k) or "").upper() in _INVALID_MARKERS for k in ("status", "freshness", "lifecycle_status"))
            ):
                inv_ids.add(zid)

    snr_wrap = snr_result if isinstance(snr_result, dict) else {}
    snr_sc = snr_wrap.get("scan_result") if isinstance(snr_wrap.get("scan_result"), dict) else snr_wrap
    snr_ranked = snr_sc.get("ranked_zones") if isinstance(snr_sc.get("ranked_zones"), dict) else {}
    for container in (snr_sc, snr_ranked):
        for key in ("broken_zones", "invalidated_zones", "expired_zones"):
            for item in (container.get(key) or []):
                zd = _to_dict(item)
                if zd:
                    zid = _sanitize_tsv(zd.get("zone_id") or "")
                    if zid:
                        inv_ids.add(zid)
        for item in (container.get("all_zones") or []):
            zd = _to_dict(item)
            if not zd:
                continue
            zid = _sanitize_tsv(zd.get("zone_id") or "")
            if not zid:
                continue
            if (
                zd.get("is_valid") is False
                or zd.get("is_broken") is True
                or zd.get("is_expired") is True
                or any(str(zd.get(k) or "").upper() in _INVALID_MARKERS for k in ("lifecycle_status", "status", "freshness"))
            ):
                inv_ids.add(zid)
    return inv_ids


def _merge_retained_unbroken_rows(
    new_rows: List[str],
    prev_rows: List[str],
    cur_px: float,
    invalidated_ids: set,
    symbol: str,
    max_retained_smc: int = 16,
    max_retained_snr: int = 16,
) -> Tuple[List[str], Dict[str, int]]:
    """
    Pertahankan baris zona & plan sebelumnya yang belum invalid/tertembus harga live
    agar garis/kotak di chart MT5 tidak mendadak hilang saat refresh.
    """
    if not prev_rows or len(new_rows) < 2:
        counts_def = {"smc": 0, "snr": 0, "fvg": 0, "plan": 0}
        for ln in new_rows[2:]:
            k = ln.split("\t", 1)[0]
            if k == "SMC_ZONE":
                counts_def["smc"] += 1
            elif k == "SNR_ZONE":
                counts_def["snr"] += 1
            elif k == "FVG":
                counts_def["fvg"] += 1
            elif k == "PLAN_ENTRY":
                counts_def["plan"] = 1
        return new_rows, counts_def

    # Cocokkan simbol dasar pada baris META sebelumnya (6 karakter awal)
    sym_base = str(symbol or "").strip().upper()[:6]
    for ln in prev_rows:
        cols = ln.split("\t")
        if len(cols) >= 2 and cols[0] == "META":
            prev_sym = str(cols[1] or "").strip().upper()[:6]
            if sym_base and prev_sym and prev_sym != sym_base:
                return _merge_retained_unbroken_rows(new_rows, [], cur_px, invalidated_ids, symbol)
            break

    present_keys = set()
    has_new_plan = False
    smc_cnt = 0
    snr_cnt = 0
    for ln in new_rows[2:]:
        cols = ln.split("\t")
        if len(cols) >= 2:
            present_keys.add((cols[0], cols[1]))
            if cols[0] == "PLAN_ENTRY":
                has_new_plan = True
            elif cols[0] == "SMC_ZONE":
                smc_cnt += 1
            elif cols[0] == "SNR_ZONE":
                snr_cnt += 1

    retained_rows: List[str] = []
    prev_plan_rows: List[Tuple[str, List[str]]] = []

    for ln in prev_rows:
        cols = ln.split("\t")
        if len(cols) < 14:
            continue
        kind, obj_id = cols[0], cols[1]
        if kind in ("KIND", "META") or (kind, obj_id) in present_keys:
            continue

        parent_id = obj_id[4:] if (kind == "FVG" and obj_id.startswith("FVG_")) else obj_id
        if obj_id in invalidated_ids or parent_id in invalidated_ids:
            continue

        z_type = cols[4].upper()
        lo = _safe_float(cols[5], 0.0)
        hi = _safe_float(cols[6], 0.0)

        if kind in ("SMC_ZONE", "SNR_ZONE"):
            if lo <= 0.0 or hi < lo:
                continue
            is_sell = ("SUPPLY" in z_type) or ("RES" in z_type)
            if cur_px > 0.0 and not _is_price_on_valid_side(not is_sell, lo, hi, cur_px):
                continue
            if kind == "SMC_ZONE":
                if smc_cnt >= max_retained_smc:
                    continue
                smc_cnt += 1
            else:
                if snr_cnt >= max_retained_snr:
                    continue
                snr_cnt += 1
            present_keys.add((kind, obj_id))
            retained_rows.append(ln)
        elif kind == "FVG":
            if lo <= 0.0 or hi <= lo:
                continue
            is_bear = ("BEAR" in z_type)
            if cur_px > 0.0 and not _is_price_on_valid_side(not is_bear, lo, hi, cur_px):
                continue
            present_keys.add((kind, obj_id))
            retained_rows.append(ln)
        elif kind in ("PLAN_ENTRY", "PLAN_SL", "PLAN_TP"):
            prev_plan_rows.append((ln, cols))

    if (not has_new_plan) and prev_plan_rows:
        p_dir = ""
        sl_p = 0.0
        tp_p = 0.0
        plan_zid = ""
        for _, pcols in prev_plan_rows:
            k_p, id_p = pcols[0], pcols[1]
            p_dir = p_dir or pcols[4].upper()
            px_p = _safe_float(pcols[5], 0.0)
            if k_p == "PLAN_SL":
                sl_p = px_p
                if id_p.startswith("PLAN_SL_"):
                    plan_zid = plan_zid or id_p[8:]
            elif k_p == "PLAN_TP":
                tp_p = px_p
                if id_p.startswith("PLAN_TP_"):
                    plan_zid = plan_zid or id_p[8:]
            elif k_p == "PLAN_ENTRY" and id_p.startswith("PLAN_ENTRY_"):
                plan_zid = plan_zid or id_p[11:]

        plan_invalid = bool(plan_zid and plan_zid in invalidated_ids)
        if (not plan_invalid) and cur_px > 0.0 and sl_p > 0.0 and tp_p > 0.0:
            if p_dir == "BUY" and (cur_px <= sl_p or cur_px >= tp_p):
                plan_invalid = True
            elif p_dir == "SELL" and (cur_px >= sl_p or cur_px <= tp_p):
                plan_invalid = True

        if not plan_invalid:
            for pln_ln, _ in prev_plan_rows:
                retained_rows.append(pln_ln)

    merged = list(new_rows) + retained_rows
    final_counts = {"smc": 0, "snr": 0, "fvg": 0, "plan": 0}
    for ln in merged[2:]:
        k = ln.split("\t", 1)[0]
        if k == "SMC_ZONE":
            final_counts["smc"] += 1
        elif k == "SNR_ZONE":
            final_counts["snr"] += 1
        elif k == "FVG":
            final_counts["fvg"] += 1
        elif k == "PLAN_ENTRY":
            final_counts["plan"] = 1
    return merged, final_counts


def export_mt5_chart_overlay(
    scan_result: Optional[Dict[str, Any]] = None,
    decision: Optional[Dict[str, Any]] = None,
    snr_result: Optional[Dict[str, Any]] = None,
    symbol: str = SYMBOL,
    mt5_api: Any = None,
    output_paths: Optional[List[str]] = None,
    force: bool = False,
    silent: bool = True,
    impulse_info: Optional[Dict[str, Any]] = None,
    retain_unbroken: bool = True,
) -> Dict[str, Any]:
    """
    Ekspor overlay zona ke file TSV MT5 secara atomik & fail-silent.
    Menghindari penulisan ulang ke disk bila konten zona tidak berubah (kecuali force=True atau >30s).
    """
    try:
        if output_paths is None and not _env_bool("MT5_OVERLAY_ENABLED", True):
            return {"ok": False, "disabled": True, "written_paths": [], "counts": {"smc": 0, "snr": 0, "fvg": 0, "plan": 0}}

        targets = list(output_paths) if output_paths is not None else resolve_mt5_overlay_paths(mt5_api=mt5_api)
        if not targets:
            return {"ok": False, "written_paths": [], "counts": {"smc": 0, "snr": 0, "fvg": 0, "plan": 0}}

        rows, counts = build_overlay_rows_with_counts(
            scan_result=scan_result,
            decision=decision,
            snr_result=snr_result,
            symbol=symbol,
            impulse_info=impulse_info,
        )
        now_mono = time.monotonic()

        written: List[str] = []
        with _WRITE_LOCK:
            if retain_unbroken:
                prev_rows: List[str] = []
                for p_chk in targets:
                    if os.path.isfile(p_chk):
                        try:
                            with open(p_chk, "r", encoding="utf-8") as fh:
                                prev_rows = fh.read().splitlines()
                            break
                        except Exception:
                            prev_rows = []
                if prev_rows:
                    _, _, cur_px_ov = _extract_meta(scan_result, decision, snr_result, symbol)
                    inv_ids = _collect_invalidated_zone_ids(scan_result=scan_result, snr_result=snr_result)
                    rows, counts = _merge_retained_unbroken_rows(
                        rows,
                        prev_rows,
                        cur_px=cur_px_ov,
                        invalidated_ids=inv_ids,
                        symbol=symbol,
                    )

            payload = "\n".join(rows) + "\n"
            # Abaikan baris META (index 1, berisi detik timestamp) saat mengecek perubahan konten
            stable_body = "\n".join([rows[0]] + rows[2:])
            digest = hashlib.sha256(stable_body.encode("utf-8")).hexdigest()

            for p in targets:
                norm_p = os.path.normcase(os.path.abspath(p))
                prev = _LAST_EXPORT_CACHE.get(norm_p)
                if (not force) and prev is not None and prev[0] == digest and (now_mono - prev[1]) < 30.0 and os.path.exists(p):
                    continue
                _atomic_write_text(p, payload)
                _LAST_EXPORT_CACHE[norm_p] = (digest, now_mono)
                written.append(p)

            _LAST_COUNTS_CACHE.update({
                "updated_at": format_wib_timestamp(default_now=True),
                "paths": list(targets),
                "counts": dict(counts),
            })

        return {"ok": True, "written_paths": written, "target_paths": targets, "counts": counts}
    except Exception as exc:
        if not silent:
            raise
        return {
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}",
            "written_paths": [],
            "counts": {"smc": 0, "snr": 0, "fvg": 0, "plan": 0},
        }


def install_mql5_indicator(mt5_api: Any = None) -> Dict[str, Any]:
    """
    Salin `mql5/XAUUSD_ZoneOverlay.mq5` (dan `.ex5` jika tersedia) dari workspace
    ke folder `<data_path>/MQL5/Indicators/` milik MT5 aktif.
    """
    root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    src_path = os.path.join(root_dir, "mql5", "XAUUSD_ZoneOverlay.mq5")
    if not os.path.isfile(src_path):
        return {"ok": False, "reason": f"File sumber indikator tidak ditemukan: {src_path}"}

    t_info = _query_terminal_info(mt5_api=mt5_api)
    data_path = str(getattr(t_info, "data_path", "") or "").strip() if t_info is not None else ""
    if not data_path or not os.path.isdir(data_path):
        return {
            "ok": False,
            "src_path": src_path,
            "reason": "Terminal MT5 tidak terhubung / data_path MT5 tidak ditemukan. Pastikan MT5 terbuka & terhubung.",
        }

    ind_dir = os.path.join(data_path, "MQL5", "Indicators")
    os.makedirs(ind_dir, exist_ok=True)
    dst_path = os.path.join(ind_dir, "XAUUSD_ZoneOverlay.mq5")
    shutil.copy2(src_path, dst_path)

    src_ex5 = os.path.join(root_dir, "mql5", "XAUUSD_ZoneOverlay.ex5")
    dst_ex5 = os.path.join(ind_dir, "XAUUSD_ZoneOverlay.ex5")
    ex5_copied = False
    if os.path.isfile(src_ex5):
        shutil.copy2(src_ex5, dst_ex5)
        ex5_copied = True

    return {
        "ok": True,
        "src_path": src_path,
        "dst_path": dst_path,
        "ex5_src_path": src_ex5 if ex5_copied else "",
        "ex5_dst_path": dst_ex5 if ex5_copied else "",
        "ex5_copied": ex5_copied,
        "overlay_paths": resolve_mt5_overlay_paths(mt5_api=mt5_api),
    }


def get_overlay_status_text(mt5_api: Any = None) -> str:
    """Kembalikan ringkasan status MT5 Chart Overlay & panduan pemasangan untuk CLI."""
    enabled = _env_bool("MT5_OVERLAY_ENABLED", True)
    paths = resolve_mt5_overlay_paths(mt5_api=mt5_api)
    t_info = _query_terminal_info(mt5_api=mt5_api)
    data_path = str(getattr(t_info, "data_path", "") or "").strip() if t_info is not None else ""
    mq5_installed = bool(data_path and os.path.isfile(os.path.join(data_path, "MQL5", "Indicators", "XAUUSD_ZoneOverlay.mq5")))
    ex5_installed = bool(data_path and os.path.isfile(os.path.join(data_path, "MQL5", "Indicators", "XAUUSD_ZoneOverlay.ex5")))
    if mq5_installed and ex5_installed:
        ind_status = "TERPASANG (.mq5 + .ex5 siap pakai)"
    elif ex5_installed:
        ind_status = "TERPASANG (.ex5 siap pakai)"
    elif mq5_installed:
        ind_status = "TERPASANG (.mq5 — perlu Compile F7 di MetaEditor)"
    else:
        ind_status = "BELUM DI-COPY (jalankan: chart install)"
    cnt = _LAST_COUNTS_CACHE.get("counts") or {}

    lines = [
        "=" * 70,
        "STATUS MT5 CHART OVERLAY (READ-ONLY VISUAL)",
        "=" * 70,
        f"Status Export    : {'AKTIF' if enabled else 'NONAKTIF'}",
        f"File Overlay     : {_overlay_filename()}",
        f"Indikator MQL5   : {ind_status}",
        f"Update Terakhir  : {_LAST_COUNTS_CACHE.get('updated_at', '-')}",
        f"Jumlah Zona      : SMC={cnt.get('smc', 0)} | SNR={cnt.get('snr', 0)} | FVG={cnt.get('fvg', 0)} | Plan={cnt.get('plan', 0)}",
        "Lokasi Target    :",
    ]
    if paths:
        for p in paths:
            exists_mark = "ADA" if os.path.isfile(p) else "MENUNGGU SCAN"
            lines.append(f"  - [{exists_mark}] {p}")
    else:
        lines.append("  - (MT5 belum terhubung / folder Files tidak terdeteksi)")
    lines.extend([
        "-" * 70,
        "Cara Aktifkan di MT5:",
        "  1. Ketik 'chart install' di CLI ini untuk menyalin XAUUSD_ZoneOverlay (.mq5 & .ex5) ke MT5.",
        "  2. Di MT5 tekan Ctrl+N (Navigator) -> klik kanan Indicators -> Refresh -> drag 'XAUUSD_ZoneOverlay' ke chart XAUUSD.",
        "     (Compile F4/F7 di MetaEditor hanya diperlukan jika file .ex5 tidak ada atau sumber .mq5 diubah.)",
        "=" * 70,
    ])
    return "\n".join(lines)
