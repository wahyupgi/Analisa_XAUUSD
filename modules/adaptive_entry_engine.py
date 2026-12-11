# -*- coding: utf-8 -*-
"""
modules/adaptive_entry_engine.py
Adaptive Entry Engine XAUUSD (3 Jalur Saling Melengkapi & Eksklusif per Setup):
- A. EARLY_PENDING    : BUY LIMIT / SELL LIMIT sebelum harga menyentuh zona (H4 & H1 searah, max 0.01 lot).
- B. ADAPTIVE_ENTRY   : Jalur utama saat harga menyentuh/di dalam zona + minimal 1 trigger berkualitas (OR logic).
- C. CONFIRMED_ENTRY  : Jalur konservatif saat harga menyentuh zona + CHoCH/CISD M5 + Displacement searah.

Seluruh deteksi trigger candle menggunakan candle M5 CLOSED (tanpa look-ahead / repainting),
relevan terhadap zone_id, arah setup, waktu pembentukan zona, dan waktu zone touch.
"""
from __future__ import annotations

import math
from datetime import timedelta
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from modules.analisis_teknikal import deteksi_cisd
from modules.config import SYMBOL, get_auto_trading_config, is_grade_a_wait_confirm_zone
from modules.execution_state import (
    REASON_OK,
    REASON_PRICE_LEFT_ENTRY_RANGE,
    REASON_WAIT_TRIGGER,
    REASON_WAIT_ZONE_TOUCH,
    REASON_ZONE_TOO_FAR,
)
from modules.mt5_conn import tambah_indikator
from modules.utils import to_wib_datetime
from modules.zone_scanner import (
    M5_ZONE_TOUCH_LOOKBACK as SCANNER_TOUCH_LOOKBACK,
    _separate_forming_candles,
    _structural_targets,
    compute_structural_sl,
    detect_liquidity_sweeps,
    detect_market_structure,
    detect_swings,
    is_sweep_relevant_to_zone,
    plan_pending_order,
    _zone_from_dict,
    Zone,
)


def _ensure_zone_obj(zone: Any) -> Zone:
    if isinstance(zone, Zone):
        return zone
    if isinstance(zone, dict):
        return _zone_from_dict(zone)
    raise TypeError(f"Tipe objek zona tidak didukung: {type(zone)}")


def _prepare_closed_m5(df_m5: Optional[pd.DataFrame], server_time: Any = None) -> Optional[pd.DataFrame]:
    """Pastikan hanya candle M5 yang sudah CLOSED yang dipakai untuk evaluasi trigger candle."""
    if df_m5 is None or len(df_m5) < 15:
        return None
    closed_map, _ = _separate_forming_candles({"M5": df_m5}, server_time=server_time)
    d5 = (closed_map or {}).get("M5")
    if d5 is None or len(d5) < 15:
        return None
    if "ATR14" not in d5.columns:
        d5 = tambah_indikator(d5.copy())
    return d5


def _resolve_zone_origin_close_wib(zone: Zone, frames: Optional[Dict[str, pd.DataFrame]] = None):
    """Hitung waktu close candle BOS pembentuk zona agar sentuhan/trigger sebelum zona terbentuk diabaikan."""
    if not getattr(zone, "bos_candle_time", None):
        return None
    origin_tf = str(getattr(zone, "bos_timeframe", "") or getattr(zone, "timeframe", "H1")).split("+")[-1].upper()
    origin_df = (frames or {}).get(origin_tf)
    tz_hint = str((getattr(origin_df, "attrs", {}) or {}).get("time_tz", "UTC"))
    dt_wib = to_wib_datetime(zone.bos_candle_time, source_tz=tz_hint)
    if dt_wib is None:
        return None
    dur_min = {"M5": 5, "M15": 15, "M30": 30, "H1": 60, "H4": 240, "D1": 1440, "W1": 10080}.get(origin_tf, 60)
    return dt_wib + timedelta(minutes=dur_min)


def evaluate_zone_touch_and_range(
    zone_in: Any,
    df_m5_closed: Optional[pd.DataFrame],
    current_price: float,
    bid: Optional[float] = None,
    ask: Optional[float] = None,
    frames: Optional[Dict[str, pd.DataFrame]] = None,
    cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Evaluasi apakah harga (live Bid/Ask atau candle M5 terbaru pasca-pembentukan zona)
    telah menyentuh zona, serta apakah harga eksekusi saat ini masih berada dalam
    execution range yang diizinkan (anti-chase).
    """
    conf = cfg or get_auto_trading_config()
    zone = _ensure_zone_obj(zone_in)
    demand = (zone.zone_type == "DEMAND")
    lo, hi = float(zone.price_low), float(zone.price_high)
    inval = float(zone.invalidation_price or (lo if demand else hi))

    exec_price = float(ask) if (demand and ask and ask > 0) else (
        float(bid) if ((not demand) and bid and bid > 0) else float(current_price or 0.0)
    )
    touch_probe = float(bid) if (demand and bid and bid > 0) else (
        float(ask) if ((not demand) and ask and ask > 0) else exec_price
    )

    atr5 = 2.0
    if df_m5_closed is not None and len(df_m5_closed) > 0 and "ATR14" in df_m5_closed.columns:
        raw_atr = float(df_m5_closed["ATR14"].iloc[-1])
        if math.isfinite(raw_atr) and raw_atr > 0:
            atr5 = raw_atr

    origin_close_wib = _resolve_zone_origin_close_wib(zone, frames=frames)
    m5_touched = False
    touch_indices: List[int] = []

    if df_m5_closed is not None and len(df_m5_closed) > 0:
        n5 = len(df_m5_closed)
        H = df_m5_closed["High"].values
        L = df_m5_closed["Low"].values
        m5_tz = str((getattr(df_m5_closed, "attrs", {}) or {}).get("time_tz", "UTC"))
        lookback = int(SCANNER_TOUCH_LOOKBACK or 24)
        for k in range(max(0, n5 - lookback), n5):
            c_wib = to_wib_datetime(df_m5_closed.index[k], source_tz=m5_tz)
            if origin_close_wib is not None and c_wib is not None and c_wib < origin_close_wib:
                continue
            if L[k] <= hi and H[k] >= lo:
                m5_touched = True
                touch_indices.append(k)

    live_inside = (lo <= exec_price <= hi) or (lo <= touch_probe <= hi) or (lo <= current_price <= hi)
    touched = bool(live_inside or m5_touched)

    # Hitung jarak harga eksekusi dari batas zona
    if lo <= exec_price <= hi:
        exec_dist = 0.0
    elif exec_price < lo:
        exec_dist = lo - exec_price
    else:
        exec_dist = exec_price - hi

    chase_allowed = bool(conf.get("CHASE_PRICE", False))
    max_chase_pts = max(
        float(conf.get("EXECUTION_CHASE_MAX_POINTS", 1.5)),
        float(conf.get("EXECUTION_CHASE_MAX_ATR_M5", 0.35)) * atr5,
    )

    first_touch_k = touch_indices[0] if touch_indices else (len(df_m5_closed) - 1 if (df_m5_closed is not None and live_inside) else -1)
    last_touch_k = touch_indices[-1] if touch_indices else first_touch_k

    left_entry_range = False
    waiting_pullback = False
    if touched and not live_inside:
        # Harga sudah keluar dari zona: bedakan antara lari ke arah profit (chase) vs belum kembali / tembus distal
        moved_profit_side = (demand and exec_price > hi) or ((not demand) and exec_price < lo)
        if moved_profit_side and (not chase_allowed) and exec_dist > max_chase_pts:
            left_entry_range = True
        elif not moved_profit_side and exec_dist > max_chase_pts:
            # Berada jauh di sisi belakang zona -> jangan entry
            left_entry_range = True
        elif (
            not chase_allowed
            and df_m5_closed is not None
            and 0 <= last_touch_k < len(df_m5_closed) - 1
        ):
            # Jika pasca-sentuhan candle M5 sudah sempat lari > max_chase_pts ke sisi profit,
            # jangan kejar entry market di luar zona saat harga baru memantul kembali di luar tepi zona.
            post_away = (
                float(np.max(df_m5_closed["High"].values[last_touch_k + 1:])) - hi
                if demand
                else lo - float(np.min(df_m5_closed["Low"].values[last_touch_k + 1:]))
            )
            if post_away > max_chase_pts:
                left_entry_range = True
    elif not touched:
        waiting_pullback = True

    approach_tol = max(5.0, 1.5 * atr5)
    on_valid_side = (exec_price >= lo) if demand else (exec_price <= hi)
    is_approaching = (not touched) and on_valid_side and (exec_dist <= approach_tol)

    return {
        "zone_id": zone.zone_id,
        "touched": touched,
        "live_inside": live_inside,
        "m5_touched": m5_touched,
        "is_approaching": is_approaching,
        "waiting_pullback": waiting_pullback,
        "in_execution_range": touched and (not left_entry_range),
        "left_entry_range": left_entry_range,
        "exec_price": round(exec_price, 2),
        "exec_distance": round(exec_dist, 2),
        "max_chase_distance": round(max_chase_pts, 2),
        "atr_m5": round(atr5, 4),
        "first_touch_k": first_touch_k,
        "last_touch_k": last_touch_k,
        "invalidation_price": inval,
    }


def evaluate_m5_triggers(
    zone_in: Any,
    df_m5_closed: Optional[pd.DataFrame],
    touch_info: Dict[str, Any],
    cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Deteksi matematis & objektif ke-6 trigger M5 berbasis OHLC, ATR, dan Market Structure:
    1. valid_liquidity_sweep_reclaim
    2. valid_choch
    3. valid_cisd
    4. valid_rejection
    5. valid_displacement
    6. valid_micro_structure_shift

    Aturan ketat anti-stale & anti-wrong-zone (Section 5 & Scenario 32):
    - Trigger WAJIB terjadi pada atau sesudah candle sentuhan zona (`k >= first_touch_k - 1` untuk sweep di tepi zona,
      dan `k >= first_touch_k` untuk trigger reaksi), SERTA berusia `<= ADAPTIVE_TRIGGER_MAX_AGE_BARS` dari candle close terakhir.
    - Harga candle trigger harus relevan dengan rentang zona `zone_id` ini (bukan berasal dari zona lain yang jauh).
    - Jika muncul struktur M5 berlawanan arah setelah trigger -> trigger dianggap batal/basi.
    """
    conf = cfg or get_auto_trading_config()
    zone = _ensure_zone_obj(zone_in)
    demand = (zone.zone_type == "DEMAND")
    want_dir = "bull" if demand else "bear"
    lo, hi = float(zone.price_low), float(zone.price_high)
    inval = float(zone.invalidation_price or (lo if demand else hi))

    empty_triggers = {
        "valid_liquidity_sweep_reclaim": False,
        "valid_choch": False,
        "valid_cisd": False,
        "valid_rejection": False,
        "valid_displacement": False,
        "valid_micro_structure_shift": False,
        "any_valid": False,
        "confirmed_valid": False,
        "primary_trigger": "NONE",
        "matched_triggers": [],
        "choch_status": "NOT CONFIRMED",
        "cisd_status": "NOT CONFIRMED",
        "details": {},
    }

    if df_m5_closed is None or len(df_m5_closed) < 15 or not touch_info.get("touched"):
        return empty_triggers

    n5 = len(df_m5_closed)
    O = df_m5_closed["Open"].values
    H = df_m5_closed["High"].values
    L = df_m5_closed["Low"].values
    C = df_m5_closed["Close"].values
    atr_arr = df_m5_closed["ATR14"].values
    atr5 = float(atr_arr[-1]) if math.isfinite(float(atr_arr[-1])) and float(atr_arr[-1]) > 0 else 2.0

    first_touch_k = int(touch_info.get("first_touch_k", -1))
    if first_touch_k < 0:
        return empty_triggers

    max_age = int(conf.get("ADAPTIVE_TRIGGER_MAX_AGE_BARS", 8))
    min_valid_k = max(first_touch_k, n5 - 1 - max_age)
    zone_rel_tol = max(2.5, 1.8 * atr5)

    # Pastikan pasca-sentuhan tidak terjadi close M5 yang menembus invalidasi struktural zona
    post_closes = C[first_touch_k:n5]
    if len(post_closes) > 0:
        if (demand and float(np.min(post_closes)) < inval) or ((not demand) and float(np.max(post_closes)) > inval):
            empty_triggers["details"]["post_touch_breach"] = True
            return empty_triggers

    events, _, swings = detect_market_structure(df_m5_closed)

    def _opposing_break_after(k_idx: int) -> bool:
        return any(ev.get("arah") != want_dir and int(ev.get("k", -1)) > k_idx for ev in events)

    def _candle_near_zone(k_idx: int, extra_tol: float = 0.0) -> bool:
        tol = zone_rel_tol + extra_tol
        return bool(L[k_idx] <= hi + tol and H[k_idx] >= lo - tol)

    details: Dict[str, Any] = {}

    # -------------------------------------------------------------------------
    # 1. VALID LIQUIDITY SWEEP + RECLAIM
    # -------------------------------------------------------------------------
    sweeps = detect_liquidity_sweeps(df_m5_closed, swings, lookback=max(30, max_age + 12))
    want_sw = "SWEEP_LOW" if demand else "SWEEP_HIGH"
    valid_sweep_reclaim = False
    for sw in reversed(sweeps):
        sk = int(sw.get("k", -1))
        if sw.get("type") != want_sw or sk < max(0, first_touch_k - 1) or (n5 - 1 - sk) > max_age:
            continue
        is_rel, _ = is_sweep_relevant_to_zone(sw, zone, atr5)
        if not is_rel or _opposing_break_after(sk):
            continue
        # Pastikan reclaim tetap bertahan pada candle terakhir (close tetap di sisi aman level sweep)
        sw_lvl = float(sw.get("level", 0.0))
        reclaim_held = (C[-1] >= sw_lvl) if demand else (C[-1] <= sw_lvl)
        if reclaim_held:
            valid_sweep_reclaim = True
            details["SWEEP_RECLAIM"] = {
                "k": sk,
                "time": str(df_m5_closed.index[sk]),
                "level": round(sw_lvl, 2),
                "wick": round(float(sw.get("wick_extreme", 0.0)), 2),
                "zone_id": zone.zone_id,
            }
            break

    # Juga dukung sweep batas zona proximal/distal + reclaim tegas (tanpa menembus close di luar distal)
    if not valid_sweep_reclaim:
        for k in range(n5 - 1, max(0, min_valid_k) - 1, -1):
            rng = float(H[k] - L[k])
            ak = float(atr_arr[k]) if math.isfinite(float(atr_arr[k])) and float(atr_arr[k]) > 0 else atr5
            if rng <= 0.25 * ak or _opposing_break_after(k):
                continue
            if demand:
                # Wick menusuk ke bawah titik terendah lokal / midpoint zona lalu reclaim close di atasnya & bullish/strong wick
                ref_low = float(np.min(L[max(0, k - 6):k])) if k >= 2 else lo
                swept_ref = (lo - zone_rel_tol <= L[k] < min(ref_low, hi)) and ((min(ref_low, hi) - L[k]) >= 0.05 * ak)
                lower_wick = min(O[k], C[k]) - L[k]
                reclaimed = C[k] > ref_low and C[-1] >= ref_low and (lower_wick / rng) >= 0.35
                if swept_ref and reclaimed and _candle_near_zone(k):
                    valid_sweep_reclaim = True
                    details["SWEEP_RECLAIM"] = {
                        "k": k, "time": str(df_m5_closed.index[k]),
                        "level": round(ref_low, 2), "wick": round(float(L[k]), 2), "zone_id": zone.zone_id,
                    }
                    break
            else:
                ref_high = float(np.max(H[max(0, k - 6):k])) if k >= 2 else hi
                swept_ref = (max(ref_high, lo) < H[k] <= hi + zone_rel_tol) and ((H[k] - max(ref_high, lo)) >= 0.05 * ak)
                upper_wick = H[k] - max(O[k], C[k])
                reclaimed = C[k] < ref_high and C[-1] <= ref_high and (upper_wick / rng) >= 0.35
                if swept_ref and reclaimed and _candle_near_zone(k):
                    valid_sweep_reclaim = True
                    details["SWEEP_RECLAIM"] = {
                        "k": k, "time": str(df_m5_closed.index[k]),
                        "level": round(ref_high, 2), "wick": round(float(H[k]), 2), "zone_id": zone.zone_id,
                    }
                    break

    # -------------------------------------------------------------------------
    # 2. VALID CHoCH (Structural Change of Character / Break Searah Pasca-Touch)
    # -------------------------------------------------------------------------
    valid_choch = False
    for ev in reversed(events):
        ek = int(ev.get("k", -1))
        if ev.get("arah") != want_dir or ek < first_touch_k or (n5 - 1 - ek) > max_age:
            continue
        if _opposing_break_after(ek):
            continue
        if not _candle_near_zone(ek, extra_tol=atr5):
            continue
        # Wajib berasal dari swing terkonfirmasi yang valid
        if ev.get("tipe") in ("CHoCH", "BOS") and ev.get("origin_valid", True):
            valid_choch = True
            details["CHOCH"] = {
                "k": ek,
                "time": str(df_m5_closed.index[ek]),
                "type": ev.get("tipe"),
                "level": round(float(ev.get("level", 0.0)), 2),
                "zone_id": zone.zone_id,
            }
            break

    # -------------------------------------------------------------------------
    # 3. VALID CISD (Change in State of Delivery)
    # -------------------------------------------------------------------------
    valid_cisd = False
    try:
        cisd_list, _ = deteksi_cisd(df_m5_closed, swings, lookback=max(30, max_age + 12))
    except Exception:
        cisd_list = []
    want_cisd_dir = "BULLISH" if demand else "BEARISH"
    for c_item in reversed(cisd_list or []):
        ck = int(c_item.get("k", -1))
        if str(c_item.get("arah", "")).upper() != want_cisd_dir or ck < first_touch_k or (n5 - 1 - ck) > max_age:
            continue
        if _opposing_break_after(ck) or not _candle_near_zone(ck, extra_tol=atr5):
            continue
        valid_cisd = True
        details["CISD"] = {
            "k": ck,
            "time": str(df_m5_closed.index[ck]),
            "level": round(float(c_item.get("level", C[ck])), 2),
            "zone_id": zone.zone_id,
        }
        break

    # -------------------------------------------------------------------------
    # 4. VALID REJECTION (Wick, Range ATR, Close Location, & Zone Touch)
    #    BUKAN sekadar candle hijau/merah biasa!
    # -------------------------------------------------------------------------
    valid_rejection = False
    if conf.get("ALLOW_VALID_REJECTION", True):
        min_wick_ratio = float(conf.get("REJECTION_MIN_WICK_RATIO", 0.45))
        min_wick_atr = float(conf.get("REJECTION_MIN_WICK_ATR", 0.20))
        min_rng_atr = float(conf.get("REJECTION_MIN_RANGE_ATR", 0.30))
        close_loc_max = float(conf.get("REJECTION_CLOSE_LOCATION_MAX", 0.40))

        for k in range(n5 - 1, max(0, min_valid_k) - 1, -1):
            if _opposing_break_after(k):
                continue
            # Candle rejection sendiri harus menyentuh / berinteraksi langsung dengan zona (toleransi tipis 0.25 ATR)
            touch_tol = 0.25 * atr5
            if not (L[k] <= hi + touch_tol and H[k] >= lo - touch_tol):
                continue
            ak = float(atr_arr[k]) if math.isfinite(float(atr_arr[k])) and float(atr_arr[k]) > 0 else atr5
            rng = float(H[k] - L[k])
            if rng < min_rng_atr * ak or rng <= 0:
                continue

            if demand:
                rej_wick = float(min(O[k], C[k]) - L[k])
                wick_ratio = rej_wick / rng
                # Close harus berada di bagian atas candle (mis. 40% teratas -> (H - C)/rng <= 0.40) dan tidak ditembus candle sesudahnya
                close_from_extreme = (float(H[k]) - float(C[k])) / rng
                held_after = (k == n5 - 1) or bool(np.min(C[k + 1:n5]) >= float(L[k]))
                if (
                    wick_ratio >= min_wick_ratio
                    and rej_wick >= min_wick_atr * ak
                    and close_from_extreme <= close_loc_max
                    and float(C[k]) >= lo
                    and held_after
                ):
                    valid_rejection = True
                    details["REJECTION"] = {
                        "k": k,
                        "time": str(df_m5_closed.index[k]),
                        "wick_ratio": round(wick_ratio, 2),
                        "wick_atr": round(rej_wick / ak, 2),
                        "close": round(float(C[k]), 2),
                        "zone_id": zone.zone_id,
                    }
                    break
            else:
                rej_wick = float(H[k] - max(O[k], C[k]))
                wick_ratio = rej_wick / rng
                close_from_extreme = (float(C[k]) - float(L[k])) / rng
                held_after = (k == n5 - 1) or bool(np.max(C[k + 1:n5]) <= float(H[k]))
                if (
                    wick_ratio >= min_wick_ratio
                    and rej_wick >= min_wick_atr * ak
                    and close_from_extreme <= close_loc_max
                    and float(C[k]) <= hi
                    and held_after
                ):
                    valid_rejection = True
                    details["REJECTION"] = {
                        "k": k,
                        "time": str(df_m5_closed.index[k]),
                        "wick_ratio": round(wick_ratio, 2),
                        "wick_atr": round(rej_wick / ak, 2),
                        "close": round(float(C[k]), 2),
                        "zone_id": zone.zone_id,
                    }
                    break

    # -------------------------------------------------------------------------
    # 5. VALID DIRECTIONAL DISPLACEMENT (Body >= Threshold ATR + Dominasi Body)
    # -------------------------------------------------------------------------
    valid_displacement = False
    min_disp_atr = float(conf.get("ADAPTIVE_DISPLACEMENT_MIN_BODY_ATR", 0.60))
    min_disp_ratio = float(conf.get("ADAPTIVE_DISPLACEMENT_MIN_BODY_RATIO", 0.55))
    disp_tol = max(1.0, 0.5 * atr5)
    live_exec_px = float(touch_info.get("exec_price") or 0.0)

    for k in range(n5 - 1, max(0, min_valid_k) - 1, -1):
        if _opposing_break_after(k) or not (L[k] <= hi + disp_tol and H[k] >= lo - disp_tol):
            continue
        ak = float(atr_arr[k]) if math.isfinite(float(atr_arr[k])) and float(atr_arr[k]) > 0 else atr5
        rng = float(H[k] - L[k])
        if rng <= 0:
            continue
        if demand and C[k] > O[k]:
            body = float(C[k] - O[k])
            prev_high = float(H[k - 1]) if k > 0 else float(O[k])
            held_after = (k == n5 - 1) or bool(np.min(C[k + 1:n5]) >= float(O[k]))
            held_live = (live_exec_px <= 0.0) or (live_exec_px >= float(O[k]))
            if (
                (body / ak) >= min_disp_atr
                and (body / rng) >= min_disp_ratio
                and float(C[k]) > prev_high
                and held_after
                and held_live
            ):
                valid_displacement = True
                details["DISPLACEMENT"] = {
                    "k": k,
                    "time": str(df_m5_closed.index[k]),
                    "body_atr": round(body / ak, 2),
                    "body_ratio": round(body / rng, 2),
                    "zone_id": zone.zone_id,
                }
                break
        elif (not demand) and C[k] < O[k]:
            body = float(O[k] - C[k])
            prev_low = float(L[k - 1]) if k > 0 else float(O[k])
            held_after = (k == n5 - 1) or bool(np.max(C[k + 1:n5]) <= float(O[k]))
            held_live = (live_exec_px <= 0.0) or (live_exec_px <= float(O[k]))
            if (
                (body / ak) >= min_disp_atr
                and (body / rng) >= min_disp_ratio
                and float(C[k]) < prev_low
                and held_after
                and held_live
            ):
                valid_displacement = True
                details["DISPLACEMENT"] = {
                    "k": k,
                    "time": str(df_m5_closed.index[k]),
                    "body_atr": round(body / ak, 2),
                    "body_ratio": round(body / rng, 2),
                    "zone_id": zone.zone_id,
                }
                break

    # -------------------------------------------------------------------------
    # 6. VALID MICRO STRUCTURE SHIFT (Confirmed Micro-Swing n=1 Break Pasca-Touch)
    # -------------------------------------------------------------------------
    valid_mss = False
    micro_swings = detect_swings(df_m5_closed, n=1)
    if micro_swings:
        want_ms_type = "H" if demand else "L"
        # Cari micro swing yang terbentuk/terkonfirmasi di sekitar sentuhan zona lalu ditembus oleh candle close searah
        cand_ms = [
            s for s in micro_swings
            if s["type"] == want_ms_type
            and max(0, first_touch_k - 3) <= int(s["idx"]) < (n5 - 1)
            and int(s["confirmed_at"]) < n5
            and (lo - zone_rel_tol <= float(s["price"]) <= hi + zone_rel_tol)
        ]
        for ms in reversed(cand_ms):
            ms_lvl = float(ms["price"])
            start_brk = max(int(ms["confirmed_at"]), first_touch_k, min_valid_k)
            for k in range(start_brk, n5):
                ak = float(atr_arr[k]) if math.isfinite(float(atr_arr[k])) and float(atr_arr[k]) > 0 else atr5
                if demand and C[k] > ms_lvl + 0.05 * ak and C[k] > O[k] and C[-1] >= ms_lvl:
                    if not _opposing_break_after(k):
                        valid_mss = True
                        details["MICRO_STRUCTURE_SHIFT"] = {
                            "k": k, "time": str(df_m5_closed.index[k]),
                            "level": round(ms_lvl, 2), "zone_id": zone.zone_id,
                        }
                        break
                elif (not demand) and C[k] < ms_lvl - 0.05 * ak and C[k] < O[k] and C[-1] <= ms_lvl:
                    if not _opposing_break_after(k):
                        valid_mss = True
                        details["MICRO_STRUCTURE_SHIFT"] = {
                            "k": k, "time": str(df_m5_closed.index[k]),
                            "level": round(ms_lvl, 2), "zone_id": zone.zone_id,
                        }
                        break
            if valid_mss:
                break

    trigger_flags = [
        ("VALID SWEEP + RECLAIM", valid_sweep_reclaim),
        ("VALID CHoCH", valid_choch),
        ("VALID CISD", valid_cisd),
        ("VALID REJECTION", valid_rejection),
        ("VALID DISPLACEMENT", valid_displacement),
        ("VALID MICRO STRUCTURE SHIFT", valid_mss),
    ]
    matched_names = [name for name, ok_f in trigger_flags if ok_f]

    req_all = bool(conf.get("REQUIRE_ALL_TRIGGERS", False))
    min_trigs = max(1, int(conf.get("MIN_ENTRY_TRIGGERS", 1)))
    if req_all:
        any_valid = all(ok_f for _, ok_f in trigger_flags)
    else:
        any_valid = len(matched_names) >= min_trigs

    # Jalur C (CONFIRMED_ENTRY): Zone Touch + Liquidity Sweep + CHoCH/CISD + Displacement M5
    confirmed_valid = bool(valid_sweep_reclaim and (valid_choch or valid_cisd) and valid_displacement)

    primary_trigger = matched_names[0] if matched_names else "NONE"
    return {
        "valid_liquidity_sweep_reclaim": valid_sweep_reclaim,
        "valid_choch": valid_choch,
        "valid_cisd": valid_cisd,
        "valid_rejection": valid_rejection,
        "valid_displacement": valid_displacement,
        "valid_micro_structure_shift": valid_mss,
        "any_valid": any_valid,
        "confirmed_valid": confirmed_valid,
        "primary_trigger": primary_trigger,
        "matched_triggers": matched_names,
        "choch_status": "CONFIRMED" if valid_choch else "NOT CONFIRMED",
        "cisd_status": "CONFIRMED" if valid_cisd else "NOT CONFIRMED",
        "details": details,
    }


def _extract_session_liquidity_levels(
    frames: Optional[Dict[str, pd.DataFrame]],
    cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, float]:
    """Ekstrak level likuiditas sesi (Asia High/Low & PDH/PDL) secara aman dari frame M5/M15."""
    if not isinstance(frames, dict):
        return {}
    df_m5 = frames.get("M5")
    df_m15 = frames.get("M15")
    if (df_m5 is None or len(df_m5) == 0) and (df_m15 is None or len(df_m15) == 0):
        return {}
    try:
        from modules.config import SERVER_UTC_OFFSET_JAM
        from modules.session_amd_engine import analyze_session_amd

        srv_off = float((cfg or {}).get("SERVER_UTC_OFFSET_JAM", SERVER_UTC_OFFSET_JAM) or 0.0)
        amd = analyze_session_amd(df_m5, frames=frames, server_offset_hours=srv_off)
        out: Dict[str, float] = {}
        name_map = {
            "ASIA HIGH": "asia_high",
            "ASIA LOW": "asia_low",
            "PDH": "pdh",
            "PDL": "pdl",
        }
        for lv in (amd.get("levels") or []):
            if not isinstance(lv, dict):
                continue
            k = name_map.get(str(lv.get("name") or "").strip().upper())
            px = float(lv.get("price") or 0.0)
            if k and math.isfinite(px) and px > 0:
                out[k] = px
        return out
    except Exception:
        return {}


def validate_tp_against_structure(
    direction: str,
    entry_price: float,
    sl_price: float,
    tp1: float,
    tp2: float = 0.0,
    frames: Optional[Dict[str, pd.DataFrame]] = None,
    opposing_zones: Optional[List[Any]] = None,
    snr_context: Optional[Dict[str, Any]] = None,
    atr: float = 0.0,
    min_rr: float = 1.0,
    digits: int = 2,
) -> Dict[str, Any]:
    """
    Validasi TP1 terhadap penghalang struktural (zona opposing SMC/SNR & swing HTF H1/H4)
    serta isi TP2 dari target struktural berikutnya bila masih 0.
    """
    dir_u = str(direction or "").strip().upper()
    demand = (dir_u == "BUY")
    risk_dist = abs(float(entry_price) - float(sl_price))
    res: Dict[str, Any] = {
        "tp1": round(float(tp1), digits) if tp1 > 0 else 0.0,
        "tp2": round(float(tp2), digits) if tp2 > 0 else 0.0,
        "barrier_blocked": False,
        "barrier_price": 0.0,
        "clean_rr": round(abs(float(tp1) - float(entry_price)) / risk_dist, 2) if (risk_dist > 0 and tp1 > 0) else 0.0,
        "tp_source": "FIXED_RR",
    }
    if dir_u not in ("BUY", "SELL") or entry_price <= 0 or sl_price <= 0 or tp1 <= 0 or risk_dist <= 0:
        return res

    tp_buf = 0.30
    htf_frames = {
        tf: frames[tf]
        for tf in ("H1", "H4")
        if isinstance(frames, dict) and frames.get(tf) is not None and len(frames[tf]) > 0
    }
    major_targets = _structural_targets(
        htf_frames,
        "DEMAND" if demand else "SUPPLY",
        entry_price,
        opposing_zones=opposing_zones,
        snr_context=snr_context,
        atr=None,
    )
    # Hindari fallback sintetis saat htf_frames kosong: hanya cek barrier nyata (zona opposing + swing H1/H4)
    if not major_targets and not opposing_zones and not isinstance(snr_context, dict):
        major_targets = []

    barriers: List[float] = []
    for t in major_targets:
        if demand and t > entry_price + tp_buf + 0.05:
            barriers.append(float(t))
        elif (not demand) and 0 < t < entry_price - tp_buf - 0.05:
            barriers.append(float(t))

    if barriers:
        nearest_bar = min(barriers) if demand else max(barriers)
        adj_tp1 = round(nearest_bar - tp_buf if demand else nearest_bar + tp_buf, digits)
        is_closer = (adj_tp1 < res["tp1"] - 0.10) if demand else (adj_tp1 > res["tp1"] + 0.10)
        if is_closer and ((demand and adj_tp1 > entry_price) or ((not demand) and adj_tp1 < entry_price)):
            adj_rr = round(abs(adj_tp1 - entry_price) / risk_dist, 2)
            if adj_rr >= float(min_rr) - 1e-9:
                old_tp1 = res["tp1"]
                res["tp1"] = adj_tp1
                res["clean_rr"] = adj_rr
                res["tp_source"] = "STRUCTURAL_CLAMPED"
                if res["tp2"] <= 0.0 and abs(old_tp1 - adj_tp1) >= max(1.0, 0.3 * float(atr or 0.0)):
                    res["tp2"] = old_tp1
            else:
                res["barrier_blocked"] = True
                res["barrier_price"] = round(nearest_bar, digits)
                res["clean_rr"] = adj_rr
                return res

    # Lengkapi TP2 dari struktur (M15/M30/H1/H4 + opposing zones) bila masih 0
    if res["tp2"] <= 0.0:
        struct_frames = {
            tf: frames[tf]
            for tf in ("M15", "M30", "H1", "H4")
            if isinstance(frames, dict) and frames.get(tf) is not None and len(frames[tf]) > 0
        }
        all_targets = _structural_targets(
            struct_frames,
            "DEMAND" if demand else "SUPPLY",
            entry_price,
            opposing_zones=opposing_zones,
            snr_context=snr_context,
            atr=float(atr) if atr and atr > 0 else None,
        ) if (struct_frames or opposing_zones or isinstance(snr_context, dict)) else []
        min_tp2_gap = max(1.5, 0.5 * float(atr or 0.0))
        for t in all_targets:
            cand_tp2 = round(float(t) - tp_buf if demand else float(t) + tp_buf, digits)
            if (demand and cand_tp2 >= res["tp1"] + min_tp2_gap) or ((not demand) and 0 < cand_tp2 <= res["tp1"] - min_tp2_gap):
                res["tp2"] = cand_tp2
                break

    return res


def compute_setup_sl_tp_levels(
    zone_in: Any,
    entry_price: float,
    frames: Optional[Dict[str, pd.DataFrame]] = None,
    spread: float = 0.0,
    opposing_zones: Optional[List[Any]] = None,
    snr_context: Optional[Dict[str, Any]] = None,
    existing_plan: Optional[Dict[str, Any]] = None,
    cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Hitung SL struktural dan TP1/TP2 menggunakan engine existing (`compute_structural_sl` & `_structural_targets`)
    serta trade plan existing bila tersedia, tanpa pernah mempersempit SL demi memperbesar lot.
    """
    conf = cfg or get_auto_trading_config()
    zone = _ensure_zone_obj(zone_in)
    demand = (zone.zone_type == "DEMAND")
    min_rr = float(conf.get("MIN_RR", 1.5))

    sl = 0.0
    if isinstance(existing_plan, dict) and float(existing_plan.get("sl") or 0.0) > 0:
        cand_sl = float(existing_plan["sl"])
        inval = float(zone.invalidation_price or 0.0)
        if (demand and (inval <= 0 or cand_sl < inval)) or ((not demand) and (inval <= 0 or cand_sl > inval)):
            sl = cand_sl
    if sl <= 0.0:
        sl = compute_structural_sl(zone, frames, spread=float(spread or 0.0))

    risk_dist = abs(entry_price - sl) if sl > 0 else 3.0
    tp1_mode = str(conf.get("TP1_MODE", "FIXED_RR")).upper()
    target_tp1_rr = float(conf.get("TP1_RR", 1.0))
    force_fixed = bool(conf.get("FORCE_FIXED_TP1", True))
    tp1 = 0.0
    tp2 = 0.0

    # Jika FORCE_FIXED_TP1 aktif pada mode FIXED_RR (1:1), selalu hitung TP1 = 1:1 sama persis dengan jarak SL struktural!
    if tp1_mode in ("FIXED_RR", "FIXED", "1:1") and risk_dist > 0 and force_fixed:
        tp1 = round(
            entry_price + (target_tp1_rr * risk_dist)
            if demand
            else entry_price - (target_tp1_rr * risk_dist),
            2,
        )
        if isinstance(existing_plan, dict):
            p_tp2 = float(existing_plan.get("tp2") or 0.0)
            if (demand and p_tp2 > tp1) or ((not demand) and 0 < p_tp2 < tp1):
                tp2 = p_tp2
    elif isinstance(existing_plan, dict) and (float(existing_plan.get("tp1") or existing_plan.get("tp") or 0.0) > 0):
        p_tp1 = float(existing_plan.get("tp1") or existing_plan.get("tp") or 0.0)
        p_tp2 = float(existing_plan.get("tp2") or 0.0)
        if (demand and p_tp1 > entry_price) or ((not demand) and 0 < p_tp1 < entry_price):
            tp1 = p_tp1
            tp2 = p_tp2

    if tp1 <= 0.0 and tp1_mode in ("FIXED_RR", "FIXED", "1:1") and risk_dist > 0:
        tp1 = round(entry_price + (target_tp1_rr * risk_dist) if demand else entry_price - (target_tp1_rr * risk_dist), 2)

    if tp1 <= 0.0:
        atr_ref = float(getattr(zone, "atr_value", 0.0) or 2.0)
        targets = _structural_targets(
            frames or {},
            zone.zone_type,
            entry_price,
            opposing_zones=opposing_zones,
            snr_context=snr_context,
            atr=atr_ref,
        )
        buf = 0.30
        min_reward_req = round(min_rr * risk_dist, 2)
        valid_t = [
            t for t in targets
            if ((round(t - buf, 2) - entry_price) if demand else (entry_price - round(t + buf, 2))) >= min_reward_req - 1e-6
        ]
        chosen = valid_t if valid_t else targets
        if chosen:
            tp1 = round(chosen[0] - buf if demand else chosen[0] + buf, 2)
            if len(chosen) > 1:
                tp2 = round(chosen[1] - buf if demand else chosen[1] + buf, 2)
        elif zone.tp1_recommended > 0:
            tp1 = float(zone.tp1_recommended)
            tp2 = float(zone.tp2_recommended or 0.0)
        else:
            tp1 = round(entry_price + (min_rr * risk_dist) if demand else entry_price - (min_rr * risk_dist), 2)

    if bool(conf.get("VALIDATE_TP_AGAINST_STRUCTURE", True)) and sl > 0 and tp1 > 0:
        tp_val = validate_tp_against_structure(
            direction="BUY" if demand else "SELL",
            entry_price=entry_price,
            sl_price=sl,
            tp1=tp1,
            tp2=tp2,
            frames=frames,
            opposing_zones=opposing_zones,
            snr_context=snr_context,
            atr=float(getattr(zone, "atr_value", 0.0) or 0.0),
            min_rr=min_rr,
            digits=2,
        )
        if not tp_val.get("barrier_blocked"):
            tp1 = float(tp_val["tp1"])
            tp2 = float(tp_val["tp2"])

    return {
        "sl": round(sl, 2) if sl > 0 else 0.0,
        "tp1": round(tp1, 2) if tp1 > 0 else 0.0,
        "tp2": round(tp2, 2) if tp2 > 0 else 0.0,
        "invalidation_price": float(zone.invalidation_price or 0.0),
    }


def is_conflict_or_sideways_market(
    direction: str,
    htf_bias: str = "NETRAL",
    h1_bias: str = "NETRAL",
    m30_status: str = "CONFIRMED",
    has_explicit_htf_conflict: bool = False,
) -> bool:
    """Deteksi apakah market sedang konflik antar-timeframe (HTF_CONFLICT) atau sideways/ranging."""
    if has_explicit_htf_conflict:
        return True
    dir_u = str(direction or "").upper()
    opp_bias = "BEARISH" if dir_u == "BUY" else "BULLISH"
    h4_u = str(htf_bias or "NETRAL").upper()
    h1_u = str(h1_bias or "NETRAL").upper()
    m30_u = str(m30_status or "CONFIRMED").upper()

    if h4_u in ("NETRAL", "NEUTRAL", "SIDEWAYS", "CONFLICT"):
        return True
    if any(tok in h1_u for tok in ("CONFLICT", "COUNTER", "SIDEWAYS", opp_bias)):
        return True
    if h4_u == "BULLISH" and "BEARISH" in h1_u:
        return True
    if h4_u == "BEARISH" and "BULLISH" in h1_u:
        return True
    if any(tok in m30_u for tok in ("CONFLICT", "COUNTER", "OPPOSING", "SIDEWAYS", opp_bias)):
        return True
    return False


def compute_midzone_scalp_levels(
    zone_in: Any,
    spread: float = 0.0,
    cfg: Optional[Dict[str, Any]] = None,
    digits: int = 2,
    atr: float = 0.0,
    liquidity_levels: Optional[Dict[str, float]] = None,
    frames: Optional[Dict[str, pd.DataFrame]] = None,
    opposing_zones: Optional[List[Any]] = None,
    snr_context: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Hitung level presisi untuk mode Conflict/Sideways Mid-Zone 50% Limit:
    - Entry  : tepat di tengah-tengah zona ((lo + hi) / 2) — bukan di awal zona, bukan di akhir zona.
    - SL     : di luar batas belakang zona + buffer adaptif (min config, ATR, & proteksi likuiditas Asia High/Low).
    - TP1    : keluar tepi depan zona sesuai RR target, tervalidasi terhadap struktur lawan.
    """
    conf = cfg or get_auto_trading_config()
    zone = _ensure_zone_obj(zone_in)
    demand = (zone.zone_type == "DEMAND")
    lo = float(zone.price_low or 0.0)
    hi = float(zone.price_high or 0.0)
    width = hi - lo
    max_w = float(conf.get("CONFLICT_MIDZONE_MAX_WIDTH", 16.0))
    max_sl = float(conf.get("SL_JARAK_MAKS", 12.0))
    if lo <= 0.0 or hi <= lo or width < 0.40:
        return {"valid": False, "reason": "Lebar zona terlalu tipis untuk dibagi 2 ke titik tengah"}
    if width > max_w + 1e-6:
        return {"valid": False, "reason": f"Lebar zona ({width:.2f} USD) melebihi batas mid-zone ({max_w:.2f} USD)"}

    mid_entry = round((lo + hi) / 2.0, digits)
    eff_atr = float(atr or 0.0)
    if eff_atr <= 0.0:
        eff_atr = float(getattr(zone, "atr_value", 0.0) or 0.0)
    if eff_atr <= 0.0 and isinstance(zone_in, dict):
        eff_atr = float(zone_in.get("ref_atr") or zone_in.get("atr_value") or 0.0)

    base_buf = float(conf.get("CONFLICT_MIDZONE_SL_BUFFER", 1.50))
    atr_mult = float(conf.get("CONFLICT_MIDZONE_SL_ATR_MULT", 0.15))
    atr_buf = min(3.5, max(0.0, eff_atr * atr_mult)) if eff_atr > 0.0 else 0.0
    eff_buf = round(max(base_buf, atr_buf, max(0.0, float(spread or 0.0)) + 0.30), digits)

    outer_back = lo if demand else hi
    liq_lvls = liquidity_levels if isinstance(liquidity_levels, dict) else _extract_session_liquidity_levels(frames, cfg=conf)
    if isinstance(liq_lvls, dict) and liq_lvls:
        liq_buf = float(conf.get("CONFLICT_MIDZONE_LIQ_BUFFER", 1.50))
        if not demand:
            for k in ("asia_high", "pdh"):
                lvl = float(liq_lvls.get(k) or 0.0)
                if lvl > 0.0 and (outer_back - 1.0) <= lvl <= (outer_back + 2.5):
                    outer_back = max(outer_back, lvl)
                    eff_buf = round(max(eff_buf, liq_buf), digits)
        else:
            for k in ("asia_low", "pdl"):
                lvl = float(liq_lvls.get(k) or 0.0)
                if lvl > 0.0 and (outer_back - 2.5) <= lvl <= (outer_back + 1.0):
                    outer_back = min(outer_back, lvl)
                    eff_buf = round(max(eff_buf, liq_buf), digits)

    sl = round(outer_back - eff_buf if demand else outer_back + eff_buf, digits)
    risk_dist = round(abs(mid_entry - sl), digits)
    if risk_dist <= 0.30 or risk_dist > max_sl + 1e-6:
        return {"valid": False, "reason": f"Jarak SL mid-zone ({risk_dist:.2f} USD) di luar batas aman (maks {max_sl:.2f} USD)"}

    min_rr_eff = max(1.0, float(conf.get("MIN_RR", 1.0)))
    target_rr = max(min_rr_eff, float(conf.get("TP1_RR", 1.0)))
    tp1 = round(mid_entry + (target_rr * risk_dist) if demand else mid_entry - (target_rr * risk_dist), digits)
    # Pastikan TP1 benar-benar jatuh di luar tepi depan zona
    if demand and tp1 <= hi:
        tp1 = round(hi + eff_buf, digits)
    elif (not demand) and tp1 >= lo:
        tp1 = round(lo - eff_buf, digits)

    tp2 = 0.0
    if bool(conf.get("VALIDATE_TP_AGAINST_STRUCTURE", True)) and (opposing_zones or isinstance(snr_context, dict) or frames):
        tp_val = validate_tp_against_structure(
            direction="BUY" if demand else "SELL",
            entry_price=mid_entry,
            sl_price=sl,
            tp1=tp1,
            tp2=0.0,
            frames=frames,
            opposing_zones=opposing_zones,
            snr_context=snr_context,
            atr=eff_atr,
            min_rr=min_rr_eff,
            digits=digits,
        )
        if tp_val.get("barrier_blocked"):
            return {
                "valid": False,
                "reason": (
                    f"TP1 terhalang struktur lawan ({tp_val['barrier_price']:.2f}); "
                    f"RR bersih 1:{tp_val['clean_rr']:.2f} < 1:{min_rr_eff:g}"
                ),
            }
        tp1 = float(tp_val["tp1"])
        tp2 = float(tp_val["tp2"])

    reward_dist = round(abs(tp1 - mid_entry), digits)
    rr_val = round(reward_dist / risk_dist, 2) if risk_dist > 0 else 0.0
    return {
        "valid": True,
        "entry_price": mid_entry,
        "sl": sl,
        "tp1": tp1,
        "tp2": tp2,
        "risk": risk_dist,
        "reward": reward_dist,
        "rr": rr_val,
        "invalidation_price": round(outer_back, digits),
        "buffer": eff_buf,
    }


def _amd_early_pending_hold(
    zone: Zone,
    df_m5_closed: Optional[pd.DataFrame],
    conf: Dict[str, Any],
    frames: Optional[Dict[str, pd.DataFrame]] = None,
) -> Optional[Dict[str, Any]]:
    """
    Guard Session + PO3/AMD khusus EARLY_PENDING & blind loose entry tanpa trigger M5.
    Mengembalikan dict hold (reason_code, reason, relation) atau None. Indikator opsional: data kosong/error => None.
    """
    try:
        from modules.config import SERVER_UTC_OFFSET_JAM, get_amd_config
        from modules.session_amd_engine import analyze_session_amd, evaluate_zone_amd_alignment
        amd_cfg = dict(get_amd_config())
        amd_cfg.update({k: v for k, v in (conf or {}).items() if str(k).startswith("AMD_")})
        if not (amd_cfg.get("AMD_ENGINE_ENABLED", True) and amd_cfg.get("AMD_EARLY_PENDING_GUARD_ENABLED", True)):
            return None
        srv_off = float(conf.get("SERVER_UTC_OFFSET_JAM", SERVER_UTC_OFFSET_JAM) or 0.0)
        amd = analyze_session_amd(df_m5_closed, cfg=amd_cfg, frames=frames, server_offset_hours=srv_off)
        rel = evaluate_zone_amd_alignment(amd, zone.zone_type, zone.price_low, zone.price_high, cfg=amd_cfg)
        if rel.get("hold_early_pending"):
            return {"reason_code": rel["reason_code"], "reason": rel["reason"], "relation": rel["relation"],
                    "phase": amd.get("phase"), "bias": amd.get("bias")}
    except Exception:
        return None
    return None


def _evaluate_zone_orderflow(
    zone: Zone,
    df_m5_closed: Optional[pd.DataFrame],
    touch: Dict[str, Any],
    conf: Dict[str, Any],
    mt5_api: Any = None,
    symbol: str = SYMBOL,
    ticks: Any = None,
    current_price: float = 0.0,
) -> Optional[Dict[str, Any]]:
    """
    Evaluasi Order Flow Proxy (Tick Delta + Absorption + Velocity + Volume Profile) secara non-blocking.
    Hanya mengambil live tick MT5 ketika harga sudah mendekati/menyentuh zona untuk menjaga performa.
    """
    try:
        from modules.config import get_orderflow_config
        from modules.orderflow_proxy import analyze_orderflow_proxy

        of_cfg = dict(get_orderflow_config())
        of_cfg.update({k: v for k, v in (conf or {}).items() if str(k).startswith("ORDERFLOW_")})
        if not bool(of_cfg.get("ORDERFLOW_ENGINE_ENABLED", True)):
            return None

        active_dist = float(of_cfg.get("ORDERFLOW_ACTIVE_DISTANCE_USD", 8.0))
        exec_dist = float((touch or {}).get("exec_distance") or 999.0)
        allow_fetch = bool(
            ticks is None
            and mt5_api is not None
            and (
                bool((touch or {}).get("touched"))
                or bool((touch or {}).get("is_approaching"))
                or exec_dist <= active_dist
            )
        )
        atr_ref = float((touch or {}).get("atr5") or getattr(zone, "atr_value", 0.0) or 0.0)
        return analyze_orderflow_proxy(
            zone=zone,
            ticks=ticks,
            df_m5_closed=df_m5_closed,
            mt5_api=mt5_api,
            symbol=symbol,
            current_price=current_price,
            atr_ref=atr_ref,
            allow_mt5_fetch=allow_fetch,
            cfg=of_cfg,
        )
    except Exception:
        return None


def evaluate_entry_paths_for_zone(
    zone_in: Any,
    frames: Optional[Dict[str, pd.DataFrame]],
    current_price: float,
    bid: Optional[float] = None,
    ask: Optional[float] = None,
    spread: float = 0.0,
    htf_bias: str = "NETRAL",
    h1_bias: str = "NETRAL",
    m30_status: str = "CONFIRMED",
    has_htf_conflict: bool = False,
    server_time: Any = None,
    opposing_zones: Optional[List[Any]] = None,
    snr_context: Optional[Dict[str, Any]] = None,
    existing_plan: Optional[Dict[str, Any]] = None,
    preferred_mode: str = "ADAPTIVE",
    cfg: Optional[Dict[str, Any]] = None,
    force_market_confirmation: bool = False,
    mt5_api: Any = None,
    ticks: Any = None,
) -> Dict[str, Any]:
    """
    Evaluasi terpadu 3 jalur entry yang saling melengkapi & eksklusif pada satu zona:
    - Jika harga sudah menyentuh zona: evaluasi ADAPTIVE_ENTRY (utama) dan/atau CONFIRMED_ENTRY.
    - Jika harga belum menyentuh zona: evaluasi EARLY_PENDING (BUY LIMIT / SELL LIMIT).
    """
    conf = cfg or get_auto_trading_config()
    zone = _ensure_zone_obj(zone_in)
    demand = (zone.zone_type == "DEMAND")
    direction = "BUY" if demand else "SELL"

    df_m5_raw = (frames or {}).get("M5") if isinstance(frames, dict) else None
    df_m5_closed = _prepare_closed_m5(df_m5_raw, server_time=server_time)

    touch = evaluate_zone_touch_and_range(
        zone,
        df_m5_closed=df_m5_closed,
        current_price=current_price,
        bid=bid,
        ask=ask,
        frames=frames,
        cfg=conf,
    )
    triggers = evaluate_m5_triggers(zone, df_m5_closed=df_m5_closed, touch_info=touch, cfg=conf)

    pref_u = str(preferred_mode or conf.get("ENTRY_MODE", "ADAPTIVE")).upper()
    adaptive_en = bool(conf.get("ADAPTIVE_ENTRY_ENABLED", True))
    confirmed_en = bool(conf.get("CONFIRMED_ENTRY_ENABLED", True))
    early_en = bool(conf.get("EARLY_PENDING_ENABLED", True))
    wait_confirm_only = bool(force_market_confirmation or is_grade_a_wait_confirm_zone(zone, cfg=conf))

    # Evaluasi Order Flow Proxy (Tick Delta / Absorption / Burst Guard + Volume Profile)
    of_eval = _evaluate_zone_orderflow(
        zone,
        df_m5_closed=df_m5_closed,
        touch=touch,
        conf=conf,
        mt5_api=mt5_api,
        symbol=str(getattr(zone, "symbol", "") or conf.get("SYMBOL") or SYMBOL),
        ticks=ticks,
        current_price=current_price,
    )
    of_trigger_ok = bool(
        bool(conf.get("ORDERFLOW_TRIGGER_ENABLED", True))
        and isinstance(of_eval, dict)
        and of_eval.get("trigger_valid")
    )

    # Guard Session + PO3/AMD + Order Flow Burst: menahan EARLY_PENDING (pra-sentuh) & entry buta tanpa konfirmasi.
    # Ketika zona sudah tersentuh dan muncul minimal 1 trigger M5 / Order Flow valid, eksekusi tetap langsung jalan!
    amd_hold: Optional[Dict[str, Any]] = None
    of_hold: Optional[Dict[str, Any]] = None
    if (
        (early_en or bool(conf.get("AUTO_LOOSE_MODE", False)))
        and (not wait_confirm_only)
        and pref_u not in ("CONFIRMED", "CONFIRMED_ENTRY")
        and (not triggers.get("any_valid"))
        and (not triggers.get("confirmed_valid"))
        and (not of_trigger_ok)
    ):
        amd_hold = _amd_early_pending_hold(zone, df_m5_closed, conf, frames=frames)
        if (
            bool(conf.get("ORDERFLOW_EARLY_PENDING_GUARD_ENABLED", True))
            and isinstance(of_eval, dict)
            and of_eval.get("hold_early_pending")
        ):
            of_hold = {
                "reason_code": "ORDERFLOW_OPPOSING_BURST",
                "reason": str(
                    of_eval.get("hold_reason")
                    or "OrderFlow burst melawan zona tanpa penyerapan — tahan limit & tunggu konfirmasi"
                ),
            }
    early_hold = amd_hold or of_hold

    # Kasus 0: Market sedang Konflik / Sideways (HTF_CONFLICT) & mode Mid-Zone 50% Limit diaktifkan ->
    # Pasang BUY/SELL LIMIT presisi tepat di tengah-tengah zona (50%) dengan SL & TP tipis di luar ujung zona!
    # (Zona Grade A / A+ / 80+ / 90+ dikecualikan agar menunggu harga menjemput + konfirmasi M5 untuk lot 0.02/0.03)
    if (
        bool(conf.get("CONFLICT_MIDZONE_LIMIT_ENABLED", False))
        and (not wait_confirm_only)
        and early_en
        and (early_hold is None)
        and pref_u not in ("CONFIRMED", "CONFIRMED_ENTRY")
        and is_conflict_or_sideways_market(
            direction=direction,
            htf_bias=htf_bias,
            h1_bias=h1_bias,
            m30_status=m30_status,
            has_explicit_htf_conflict=has_htf_conflict,
        )
    ):
        min_sc_mz = float(conf.get("CONFLICT_MIDZONE_MIN_SCORE", 70.0))
        z_score_mz = float(getattr(zone, "score", 0.0) or 0.0)
        mid_lvls = compute_midzone_scalp_levels(
            zone,
            spread=float(spread or 0.0),
            cfg=conf,
            atr=float(getattr(zone, "atr_value", 0.0) or 0.0),
            frames=frames,
            opposing_zones=opposing_zones,
            snr_context=snr_context,
        )
        if z_score_mz >= min_sc_mz and mid_lvls.get("valid"):
            mid_px = float(mid_lvls["entry_price"])
            ref_mkt_mz = float(
                ask if (demand and ask and ask > 0) else (bid if ((not demand) and bid and bid > 0) else current_price)
            )
            min_gap_mz = max(0.15, float(spread or 0.0))
            limit_side_valid = (demand and mid_px < ref_mkt_mz - min_gap_mz) or ((not demand) and mid_px > ref_mkt_mz + min_gap_mz)
            dist_to_mid = abs(mid_px - ref_mkt_mz)
            from modules.config import ENTRY_JARAK_MAKS
            max_pend_dist = float(conf.get("ENTRY_JARAK_MAKS", ENTRY_JARAK_MAKS))
            if limit_side_valid and dist_to_mid <= max_pend_dist:
                ord_type_mz = "BUY LIMIT" if demand else "SELL LIMIT"
                return {
                    "entry_mode": "EARLY_PENDING",
                    "sub_mode": "CONFLICT_MIDZONE_LIMIT",
                    "order_kind": "LIMIT",
                    "order_type": ord_type_mz,
                    "direction": direction,
                    "touch": touch,
                    "triggers": triggers,
                    "trigger_passed": True,
                    "orderflow": of_eval,
                    "reason_code": REASON_OK,
                    "reason_text": (
                        f"Market konflik/sideways: {ord_type_mz} presisi di tengah zona 50% ({mid_px:.2f}), "
                        f"SL {mid_lvls['sl']:.2f} & TP {mid_lvls['tp1']:.2f} tipis di luar zona"
                    ),
                    "pending_plan": {
                        "valid": True,
                        "status": "READY",
                        "order_type": ord_type_mz,
                        "entry_price": mid_px,
                        "sl": mid_lvls["sl"],
                        "tp1": mid_lvls["tp1"],
                        "tp2": float(mid_lvls.get("tp2") or 0.0),
                        "risk": mid_lvls["risk"],
                        "reward": mid_lvls["reward"],
                        "rr": mid_lvls["rr"],
                    },
                    "levels": {
                        "entry_price": mid_px,
                        "sl": mid_lvls["sl"],
                        "tp1": mid_lvls["tp1"],
                        "tp2": float(mid_lvls.get("tp2") or 0.0),
                        "invalidation_price": mid_lvls["invalidation_price"],
                    },
                }
            if not limit_side_valid and not (touch.get("live_inside") and (adaptive_en or confirmed_en)):
                return {
                    "entry_mode": "EARLY_PENDING",
                    "sub_mode": "CONFLICT_MIDZONE_LIMIT",
                    "order_kind": "LIMIT",
                    "order_type": "BUY LIMIT" if demand else "SELL LIMIT",
                    "direction": direction,
                    "touch": touch,
                    "triggers": triggers,
                    "trigger_passed": False,
                    "orderflow": of_eval,
                    "reason_code": REASON_PRICE_LEFT_ENTRY_RANGE,
                    "reason_text": f"Harga ({ref_mkt_mz:.2f}) sudah melewati titik tengah zona ({mid_px:.2f}) — hindari entry di akhir zona",
                    "levels": {
                        "entry_price": mid_px,
                        "sl": mid_lvls["sl"],
                        "tp1": mid_lvls["tp1"],
                        "tp2": 0.0,
                        "invalidation_price": mid_lvls["invalidation_price"],
                    },
                }

    from modules.config import compute_zone_limit_entry_price, is_scale_in_80plus_zone, resolve_zone_limit_depth
    eff_limit_depth = resolve_zone_limit_depth(zone=zone, cfg=conf)
    zone_limit_px = compute_zone_limit_entry_price(
        zone.price_low,
        zone.price_high,
        demand=demand,
        depth=eff_limit_depth,
        digits=2,
    )
    ref_mkt_live = float(
        ask if (demand and ask and ask > 0) else (bid if ((not demand) and bid and bid > 0) else current_price)
    )
    min_lim_gap = max(0.15, float(spread or 0.0))
    limit_still_ahead = (
        (demand and zone_limit_px < ref_mkt_live - min_lim_gap)
        or ((not demand) and zone_limit_px > ref_mkt_live + min_lim_gap)
    )
    loose_mode_active = bool(conf.get("AUTO_LOOSE_MODE", False))
    is_two_stage_zone = bool((not force_market_confirmation) and is_scale_in_80plus_zone(zone, cfg=conf))
    can_rearm_limit_outside_zone = bool(
        (loose_mode_active or is_two_stage_zone)
        and (not touch["live_inside"])
        and touch["left_entry_range"]
        and int(getattr(zone, "touch_count", 0) or 0) <= 1
        and limit_still_ahead
    )
    defer_loose_edge_to_limit = (
        (loose_mode_active or is_two_stage_zone)
        and (not wait_confirm_only)
        and (early_hold is None)
        and touch["touched"]
        and ((not touch["left_entry_range"]) or can_rearm_limit_outside_zone)
        and early_en
        and pref_u not in ("CONFIRMED", "CONFIRMED_ENTRY")
        and (not triggers["any_valid"])
        and (not triggers["confirmed_valid"])
        and (not of_trigger_ok)
        and limit_still_ahead
    )

    # Kasus 1: Harga sudah menyentuh zona (Market Execution Path: ADAPTIVE_ENTRY atau CONFIRMED_ENTRY)
    # Catatan: Pada LOOSE MODE bila harga baru menyentuh tepi awal zona dan belum mencapai area tengah (zone_limit_px)
    # tanpa trigger M5, lewati market di awal zona agar Kasus 2 memasang LIMIT di area tengah zona!
    if touch["touched"] and not defer_loose_edge_to_limit:
        if touch["left_entry_range"]:
            return {
                "entry_mode": "ADAPTIVE_ENTRY",
                "order_kind": "MARKET",
                "order_type": f"{direction} MARKET",
                "direction": direction,
                "touch": touch,
                "triggers": triggers,
                "orderflow": of_eval,
                "trigger_passed": False,
                "reason_code": REASON_PRICE_LEFT_ENTRY_RANGE,
                "reason_text": (
                    f"Harga ({touch['exec_price']:.2f}) sudah meninggalkan execution range zona "
                    f"(jarak {touch['exec_distance']:.2f} > maks {touch['max_chase_distance']:.2f})"
                ),
                "levels": compute_setup_sl_tp_levels(
                    zone, touch["exec_price"], frames=frames, spread=spread,
                    opposing_zones=opposing_zones, snr_context=snr_context, existing_plan=existing_plan, cfg=conf,
                ),
            }

        levels = compute_setup_sl_tp_levels(
            zone, touch["exec_price"], frames=frames, spread=spread,
            opposing_zones=opposing_zones, snr_context=snr_context, existing_plan=existing_plan, cfg=conf,
        )

        eff_triggers = dict(triggers)
        eff_triggers["details"] = dict(triggers.get("details") or {})
        eff_triggers["matched_triggers"] = list(triggers.get("matched_triggers") or [])
        if of_trigger_ok and isinstance(of_eval, dict):
            of_trig_name = str(of_eval.get("trigger_name") or "VALID ORDERFLOW ABSORPTION")
            eff_triggers["valid_orderflow"] = True
            eff_triggers["details"]["ORDERFLOW"] = of_eval
            if of_trig_name not in eff_triggers["matched_triggers"]:
                eff_triggers["matched_triggers"].append(of_trig_name)
        else:
            eff_triggers["valid_orderflow"] = False

        # Jika user memilih fokus CONFIRMED saja (atau ADAPTIVE dimatikan), wajib syarat CONFIRMED_ENTRY
        if pref_u in ("CONFIRMED", "CONFIRMED_ENTRY") and confirmed_en and not adaptive_en:
            trig_ok = bool(triggers["confirmed_valid"])
            chosen_mode = "CONFIRMED_ENTRY"
        elif pref_u in ("CONFIRMED", "CONFIRMED_ENTRY") and confirmed_en:
            trig_ok = bool(triggers["confirmed_valid"])
            chosen_mode = "CONFIRMED_ENTRY"
        else:
            # Default: ADAPTIVE_ENTRY sebagai jalur utama (OR logic: M5 triggers ATAU Order Flow Absorption/Delta Shift)!
            # (Bila seluruh syarat CONFIRMED_ENTRY juga sekaligus terpenuhi & ADAPTIVE dimatikan, fallback ke CONFIRMED_ENTRY)
            if adaptive_en and triggers["any_valid"]:
                trig_ok = True
                chosen_mode = "ADAPTIVE_ENTRY"
            elif adaptive_en and of_trigger_ok and isinstance(of_eval, dict):
                trig_ok = True
                chosen_mode = "ADAPTIVE_ENTRY"
                eff_triggers["any_valid"] = True
                eff_triggers["primary_trigger"] = str(of_eval.get("trigger_name") or "VALID ORDERFLOW ABSORPTION")
            elif confirmed_en and triggers["confirmed_valid"]:
                trig_ok = True
                chosen_mode = "CONFIRMED_ENTRY"
            else:
                # LOOSE MODE: hanya eksekusi market tanpa trigger M5 bila harga sudah masuk minimal sedalam target limit zona
                # KECUALI pada zona Grade A / A+ / 80+ / 90+ (`wait_confirm_only`) atau saat `early_hold` aktif, WAJIB menunggu konfirmasi M5 close / Order Flow!
                min_in_px = zone_limit_px
                deep_enough = (touch["exec_price"] <= min_in_px + 1e-6) if demand else (touch["exec_price"] >= min_in_px - 1e-6)
                trig_ok = bool(loose_mode_active and deep_enough and (not wait_confirm_only) and (early_hold is None))
                chosen_mode = "ADAPTIVE_ENTRY" if adaptive_en else "CONFIRMED_ENTRY"

        return {
            "entry_mode": chosen_mode,
            "order_kind": "MARKET",
            "order_type": f"{direction} MARKET",
            "direction": direction,
            "touch": touch,
            "triggers": eff_triggers,
            "orderflow": of_eval,
            "trigger_passed": trig_ok,
            "amd_guard": early_hold if not trig_ok else None,
            "reason_code": (
                REASON_OK
                if trig_ok
                else (early_hold["reason_code"] if early_hold else REASON_WAIT_TRIGGER)
            ),
            "reason_text": (
                f"Trigger {eff_triggers['primary_trigger']} terkonfirmasi"
                if (trig_ok and eff_triggers["any_valid"])
                else (
                    f"LOOSE MODE: Harga masuk area tengah zona ({touch['exec_price']:.2f})"
                    if trig_ok
                    else (
                        early_hold["reason"]
                        if early_hold
                        else (
                            f"Zona Grade {zone.grade or 'A'} ({zone.score:.1f}) tersentuh — menunggu minimal 1 konfirmasi M5/OrderFlow untuk eksekusi {chosen_mode}"
                            if wait_confirm_only
                            else f"Zona tersentuh; menunggu minimal 1 trigger {chosen_mode} valid pada M5/OrderFlow"
                        )
                    )
                )
            ),
            "levels": levels,
        }

    # Kasus 2: Harga belum menyentuh area tengah zona -> Evaluasi EARLY_PENDING (BUY LIMIT / SELL LIMIT di area tengah zona)
    # Zona Grade A / A+ / 80+ / 90+ (`wait_confirm_only`) melewati Order Limit agar menunggu harga menjemput + konfirmasi M5!
    if early_en and (not wait_confirm_only) and (early_hold is None) and pref_u not in ("CONFIRMED", "CONFIRMED_ENTRY"):
        pending_plan = plan_pending_order(
            zone,
            current_price=current_price,
            frames=frames,
            htf_bias=htf_bias,
            m30_status=m30_status,
            server_time=server_time,
            bid=bid,
            ask=ask,
            h1_structure=h1_bias,
            opposing_zones=opposing_zones,
            snr_context=snr_context,
        )
        # Validasi tambahan: zona harus fresh (touch_count == 0 / FRESH, atau <= 1x test pada zona 2-Tahap Grade A/80+) & Grade A (>=75) untuk EARLY_PENDING
        loose_ep = loose_mode_active
        z_fresh_u = str(zone.freshness or "FRESH").upper()
        z_touch_cnt = int(zone.touch_count or 0)
        is_fresh_zone = (
            loose_ep
            or (z_fresh_u == "FRESH" and z_touch_cnt == 0)
            or (is_two_stage_zone and z_fresh_u in ("FRESH", "TESTED_1X") and z_touch_cnt <= 1)
        )
        ep_min_score = float(conf.get("EARLY_PENDING_MIN_SCORE", 75.0))
        score_ok_ep = loose_ep or (float(getattr(zone, "score", 0.0) or 0.0) >= ep_min_score)
        tp1_mode_ep = str(conf.get("TP1_MODE", "FIXED_RR")).upper()
        force_fixed_ep = bool(conf.get("FORCE_FIXED_TP1", True))
        target_rr_ep = float(conf.get("TP1_RR", 1.0))
        max_sl_ep = float(conf.get("SL_JARAK_MAKS", 35.0))

        # Jika plan_pending_order hanya gagal karena SL_JARAK_MAKS legacy (20 USD) atau NO_TARGET/RR_TOO_LOW,
        # namun mode FIXED_RR aktif dan jarak SL struktural masih <= max_sl_ep, tetap izinkan EARLY_PENDING di tengah zona!
        ep_plan_valid = bool(pending_plan.get("valid"))
        if (not ep_plan_valid) and is_fresh_zone and score_ok_ep and tp1_mode_ep in ("FIXED_RR", "FIXED", "1:1") and force_fixed_ep:
            rej_ep_str = str(pending_plan.get("rejection_reason") or "")
            recoverable_ep = loose_ep or any(
                k in rej_ep_str
                for k in ("melebihi batas toleransi maksimal", "NO_TARGET", "RR_TOO_LOW")
            )
            if recoverable_ep:
                lim_cand = zone_limit_px
                ref_m_ep = ref_mkt_live
                limit_side_ok = (demand and lim_cand < ref_m_ep - min_lim_gap) or ((not demand) and lim_cand > ref_m_ep + min_lim_gap)
                sl_cand_ep = float(pending_plan.get("sl") or 0.0)
                if sl_cand_ep <= 0.0:
                    sl_cand_ep = compute_structural_sl(zone, frames, spread=float(spread or 0.0))
                risk_ep_dist = round((lim_cand - sl_cand_ep) if demand else (sl_cand_ep - lim_cand), 2)
                if limit_side_ok and sl_cand_ep > 0.0 and 0.5 < risk_ep_dist <= max_sl_ep:
                    tp1_cand_ep = round(
                        lim_cand + (target_rr_ep * risk_ep_dist) if demand else lim_cand - (target_rr_ep * risk_ep_dist),
                        2,
                    )
                    pending_plan = dict(pending_plan)
                    pending_plan.update({
                        "valid": True,
                        "status": "VALID",
                        "early_pending_status": "READY",
                        "entry_price": lim_cand,
                        "sl": sl_cand_ep,
                        "tp1": tp1_cand_ep,
                        "risk": risk_ep_dist,
                        "risk_points": risk_ep_dist,
                        "reward": round(abs(tp1_cand_ep - lim_cand), 2),
                        "rr": target_rr_ep,
                        "rr_tp1": target_rr_ep,
                        "rejection_reason": "",
                    })
                    ep_plan_valid = True

        limit_cand_px = float(pending_plan.get("entry_price") or zone_limit_px)
        # Pastikan limit_cand_px tidak jatuh di tepi awal zona bila lebar zona memadai
        if zone.price_high > zone.price_low + 0.20:
            if (demand and abs(limit_cand_px - zone.price_high) < 1e-6) or ((not demand) and abs(limit_cand_px - zone.price_low) < 1e-6):
                limit_cand_px = zone_limit_px

        max_pend_dist = float(conf.get("PENDING_MAX_DISTANCE_USD", 40.0) or 0.0)
        pend_dist_usd = abs(limit_cand_px - current_price) if (limit_cand_px > 0 and current_price > 0) else 0.0
        dist_ok_ep = (max_pend_dist <= 0.0) or (pend_dist_usd <= max_pend_dist + 1e-9)
        if not dist_ok_ep:
            pending_plan = dict(pending_plan)
            pending_plan["rejection_reason"] = (
                f"Jarak entry limit ({pend_dist_usd:.2f} USD) terlalu jauh melebihi batas maksimal ({max_pend_dist:.2f} USD)"
            )

        if ep_plan_valid and is_fresh_zone and score_ok_ep and dist_ok_ep:
            limit_entry = limit_cand_px
            ep_sl = float(pending_plan.get("sl") or 0.0)
            ep_tp1 = float(pending_plan.get("tp1") or 0.0)
            ep_tp2 = float(pending_plan.get("tp2") or 0.0)
            if tp1_mode_ep in ("FIXED_RR", "FIXED", "1:1") and force_fixed_ep and ep_sl > 0.0:
                ep_risk = abs(limit_entry - ep_sl)
                if ep_risk > 0:
                    ep_tp1 = round(
                        limit_entry + (target_rr_ep * ep_risk) if demand else limit_entry - (target_rr_ep * ep_risk),
                        2,
                    )
                    if not ((demand and ep_tp2 > ep_tp1) or ((not demand) and 0 < ep_tp2 < ep_tp1)):
                        ep_tp2 = 0.0
            return {
                "entry_mode": "EARLY_PENDING",
                "order_kind": "LIMIT",
                "order_type": str(pending_plan.get("order_type") or ("BUY LIMIT" if demand else "SELL LIMIT")),
                "direction": direction,
                "touch": touch,
                "triggers": triggers,
                "orderflow": of_eval,
                "trigger_passed": True,
                "reason_code": REASON_OK,
                "reason_text": f"Limit order {int(round(eff_limit_depth * 100))}% dalam zona ({limit_entry:.2f}) siap dieksekusi",
                "pending_plan": pending_plan,
                "levels": {
                    "sl": round(ep_sl, 2),
                    "tp1": round(ep_tp1, 2),
                    "tp2": round(ep_tp2, 2),
                    "entry_price": limit_entry,
                    "invalidation_price": float(zone.invalidation_price or 0.0),
                },
            }

        # Jika zona terlalu jauh untuk pending order -> laporkan jarak / tunggu sentuhan zona untuk ADAPTIVE_ENTRY
        rej_p = str(pending_plan.get("rejection_reason") or "")
        too_far = "terlalu jauh" in rej_p.lower() or "far" in str(getattr(zone, "zone_relevance", "")).lower()
        limit_px = zone_limit_px
        levels_prov = compute_setup_sl_tp_levels(
            zone, limit_px, frames=frames, spread=spread,
            opposing_zones=opposing_zones, snr_context=snr_context, existing_plan=existing_plan, cfg=conf,
        )
        levels_prov["entry_price"] = limit_px
        return {
            "entry_mode": "ADAPTIVE_ENTRY",
            "order_kind": "MARKET",
            "order_type": f"{direction} MARKET",
            "direction": direction,
            "touch": touch,
            "triggers": triggers,
            "orderflow": of_eval,
            "trigger_passed": False,
            "reason_code": REASON_ZONE_TOO_FAR if too_far else REASON_WAIT_ZONE_TOUCH,
            "reason_text": rej_p if too_far else f"Menunggu harga menyentuh zona {zone.price_low:.2f}-{zone.price_high:.2f}",
            "pending_plan": pending_plan,
            "levels": levels_prov,
        }

    limit_px = zone_limit_px
    levels_prov = compute_setup_sl_tp_levels(
        zone, limit_px, frames=frames, spread=spread,
        opposing_zones=opposing_zones, snr_context=snr_context, existing_plan=existing_plan, cfg=conf,
    )
    levels_prov["entry_price"] = limit_px
    max_pend_dist_f = float(conf.get("PENDING_MAX_DISTANCE_USD", 40.0) or 0.0)
    is_far_z = (
        "far" in str(getattr(zone, "zone_relevance", "")).lower()
        or (max_pend_dist_f > 0.0 and float(touch.get("exec_distance") or 0.0) > max_pend_dist_f)
    )
    return {
        "entry_mode": "ADAPTIVE_ENTRY" if adaptive_en else "CONFIRMED_ENTRY",
        "order_kind": "MARKET",
        "order_type": f"{direction} MARKET",
        "direction": direction,
        "touch": touch,
        "triggers": triggers,
        "orderflow": of_eval,
        "trigger_passed": False,
        "reason_code": (
            REASON_ZONE_TOO_FAR if is_far_z
            else (early_hold["reason_code"] if early_hold else REASON_WAIT_ZONE_TOUCH)
        ),
        "amd_guard": None if is_far_z else early_hold,
        "reason_text": (
            f"Zona {zone.price_low:.2f}-{zone.price_high:.2f} terlalu jauh ({float(touch.get('exec_distance') or 0.0):.2f} USD)"
            if is_far_z
            else (
                early_hold["reason"] if early_hold else (
                    f"Zona Grade {zone.grade or 'A'} ({zone.score:.1f}) tanpa Order Limit — menunggu harga menjemput zona "
                    f"{zone.price_low:.2f}-{zone.price_high:.2f} + konfirmasi M5"
                    if wait_confirm_only
                    else f"Menunggu harga menyentuh zona {zone.price_low:.2f}-{zone.price_high:.2f}"
                )
            )
        ),
        "levels": levels_prov,
    }
