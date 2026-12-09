# -*- coding: utf-8 -*-
"""
modules/orderflow_proxy.py
Order Flow Proxy Engine berbasis Live Tick MT5 & Volume Profile M5 (Zero-Cost, Non-Blocking):
1. Tick Delta & CVD Shift       : Estimasi agresi buyer vs seller dari perubahan Bid/Ask/Mid per tick.
2. Absorption Detection         : Lonjakan aktivitas tick (velocity) di dalam zona dengan efisiensi gerak rendah
                                  atau reclaim kuat + pergeseran delta searah zona.
3. Unidirectional Burst Guard   : Mendeteksi hantaman tick satu arah ekstrem (anti-falling-knife) untuk
                                  menahan blind EARLY_PENDING limit sampai muncul tanda penyerapan.
4. Intraday Volume Profile Proxy: Estimasi POC, VAH, VAL dari candle M5 closed untuk konteks lokasi likuiditas.

Catatan arsitektur:
- Indikator opsional: jika data tick MT5 tidak tersedia/error, fallback aman ke OHLC_PROXY informasional
  tanpa pernah memblokir entry valid dari trigger M5 atau memicu error eksekusi.
"""
from __future__ import annotations

import math
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple

import numpy as np
import pandas as pd

from modules.config import SYMBOL, get_orderflow_config
from modules.mt5_conn import MT5_IPC_LOCK


_TICK_CACHE_LOCK = threading.Lock()
_TICK_CACHE: Dict[Tuple[int, str, int], Tuple[float, List[Dict[str, float]]]] = {}


def clear_orderflow_tick_cache() -> None:
    """Bersihkan cache tick Order Flow (berguna untuk isolasi unit test / reset sesi)."""
    with _TICK_CACHE_LOCK:
        _TICK_CACHE.clear()


def _extract_attr_or_key(item: Any, key: str, default: Any = 0.0) -> Any:
    if isinstance(item, dict):
        return item.get(key, default)
    try:
        if hasattr(item, "dtype") and getattr(item.dtype, "names", None) and key in item.dtype.names:
            return item[key]
    except Exception:
        pass
    try:
        return getattr(item, key, default)
    except Exception:
        return default


def normalize_ticks(raw_ticks: Any) -> List[Dict[str, float]]:
    """
    Normalisasi berbagai format tick (numpy structured array MT5, DataFrame, list dict/object)
    menjadi list terurut kronologis: [{"t": sec, "bid": ..., "ask": ..., "mid": ..., "spread": ...}].
    """
    if raw_ticks is None:
        return []

    rows: Iterable[Any]
    if isinstance(raw_ticks, pd.DataFrame):
        if raw_ticks.empty:
            return []
        rows = raw_ticks.to_dict("records")
    else:
        try:
            if len(raw_ticks) == 0:
                return []
        except TypeError:
            return []
        rows = raw_ticks

    out: List[Dict[str, float]] = []
    for item in rows:
        t_msc = _extract_attr_or_key(item, "time_msc", None)
        t_sec = _extract_attr_or_key(item, "time", None)
        t_alt = _extract_attr_or_key(item, "t", None)

        ts_val = 0.0
        for raw_t, scale in ((t_msc, 0.001), (t_alt, 1.0), (t_sec, 1.0)):
            if raw_t is None or raw_t == "":
                continue
            try:
                f_t = float(raw_t)
                if math.isfinite(f_t) and f_t > 0:
                    ts_val = f_t * scale if (scale != 1.0 or f_t <= 4_102_444_800.0) else f_t * 0.001
                    break
            except (TypeError, ValueError):
                continue

        try:
            bid = float(_extract_attr_or_key(item, "bid", 0.0) or 0.0)
        except (TypeError, ValueError):
            bid = 0.0
        try:
            ask = float(_extract_attr_or_key(item, "ask", 0.0) or 0.0)
        except (TypeError, ValueError):
            ask = 0.0
        try:
            last = float(_extract_attr_or_key(item, "last", 0.0) or 0.0)
        except (TypeError, ValueError):
            last = 0.0
        try:
            mid_in = float(_extract_attr_or_key(item, "mid", 0.0) or 0.0)
        except (TypeError, ValueError):
            mid_in = 0.0

        if bid > 0 and ask >= bid:
            mid = round((bid + ask) / 2.0, 5)
            spread = round(ask - bid, 5)
        elif mid_in > 0:
            mid = mid_in
            bid = bid if bid > 0 else mid
            ask = ask if ask > 0 else mid
            spread = max(0.0, ask - bid)
        elif last > 0:
            mid = last
            bid = last
            ask = last
            spread = 0.0
        else:
            continue

        if not (math.isfinite(mid) and mid > 0):
            continue

        out.append({
            "t": ts_val,
            "bid": bid,
            "ask": ask,
            "mid": mid,
            "spread": spread,
        })

    if len(out) > 1:
        out.sort(key=lambda r: r["t"])
    return out


def fetch_mt5_ticks_cached(
    mt5_api: Any,
    symbol: str = SYMBOL,
    lookback_seconds: int = 300,
    cache_ttl: float = 2.0,
) -> List[Dict[str, float]]:
    """
    Ambil tick terbaru dari MT5 dengan TTL cache singkat per (mt5_api, symbol, lookback)
    agar siklus monitoring 1 detik tidak membanjiri IPC terminal MT5.
    Mengacu pada timestamp tick MT5 terbaru sehingga aman terhadap perbedaan zona waktu server broker.
    """
    if mt5_api is None:
        return []
    lb_sec = max(30, int(lookback_seconds or 300))
    ttl = max(0.0, float(cache_ttl or 0.0))
    cache_key = (id(mt5_api), str(symbol or SYMBOL), lb_sec)
    now_mono = time.monotonic()

    if ttl > 0:
        with _TICK_CACHE_LOCK:
            cached = _TICK_CACHE.get(cache_key)
            if cached is not None and (now_mono - cached[0]) <= ttl:
                return list(cached[1])

    raw_ticks = None
    try:
        with MT5_IPC_LOCK:
            tk = mt5_api.symbol_info_tick(symbol) if hasattr(mt5_api, "symbol_info_tick") else None
            ref_ts = int(getattr(tk, "time", 0) or 0) if tk is not None else 0
            if ref_ts <= 0:
                ref_ts = int(time.time())
            dt_to = datetime.fromtimestamp(ref_ts + 2, tz=timezone.utc)
            dt_from = datetime.fromtimestamp(max(1, ref_ts - lb_sec), tz=timezone.utc)
            flags = getattr(mt5_api, "COPY_TICKS_ALL", 0)
            if hasattr(mt5_api, "copy_ticks_range"):
                raw_ticks = mt5_api.copy_ticks_range(symbol, dt_from, dt_to, flags)
            elif hasattr(mt5_api, "copy_ticks_from"):
                raw_ticks = mt5_api.copy_ticks_from(symbol, dt_from, 2000, flags)
    except Exception:
        return []

    ticks = normalize_ticks(raw_ticks)
    if ttl > 0:
        with _TICK_CACHE_LOCK:
            _TICK_CACHE[cache_key] = (now_mono, ticks)
            if len(_TICK_CACHE) > 24:
                oldest_k = min(_TICK_CACHE, key=lambda k: _TICK_CACHE[k][0])
                _TICK_CACHE.pop(oldest_k, None)
    return list(ticks)


def _resolve_col_ci(df: pd.DataFrame, names: Tuple[str, ...]) -> Optional[str]:
    if df is None or not isinstance(df, pd.DataFrame):
        return None
    cmap = {str(c).lower(): str(c) for c in df.columns}
    for nm in names:
        if nm.lower() in cmap:
            return cmap[nm.lower()]
    return None


def compute_volume_profile_proxy(
    df_m5_closed: Optional[pd.DataFrame],
    lookback_bars: int = 72,
    zone_low: float = 0.0,
    zone_high: float = 0.0,
    zone_type: str = "",
    atr_ref: float = 0.0,
) -> Dict[str, Any]:
    """
    Hitung proxy Volume Profile intraday (POC, VAH, VAL) dari candle M5 closed
    untuk melihat apakah zona berada di area nilai utama (HVN/POC) atau tepi value area.
    """
    empty = {
        "available": False,
        "poc": 0.0,
        "vah": 0.0,
        "val": 0.0,
        "bin_size": 0.0,
        "relation": "NONE",
        "poc_volume_ratio": 0.0,
    }
    if df_m5_closed is None or not isinstance(df_m5_closed, pd.DataFrame) or len(df_m5_closed) < 10:
        return empty

    h_col = _resolve_col_ci(df_m5_closed, ("High", "high"))
    l_col = _resolve_col_ci(df_m5_closed, ("Low", "low"))
    c_col = _resolve_col_ci(df_m5_closed, ("Close", "close"))
    v_col = _resolve_col_ci(df_m5_closed, ("Volume", "tick_volume", "TickVolume", "volume"))
    if not (h_col and l_col and c_col):
        return empty

    tail = df_m5_closed.iloc[-max(10, int(lookback_bars or 72)):]
    highs = pd.to_numeric(tail[h_col], errors="coerce").to_numpy(dtype=float)
    lows = pd.to_numeric(tail[l_col], errors="coerce").to_numpy(dtype=float)
    closes = pd.to_numeric(tail[c_col], errors="coerce").to_numpy(dtype=float)
    if v_col:
        vols = pd.to_numeric(tail[v_col], errors="coerce").fillna(1.0).to_numpy(dtype=float)
    else:
        vols = np.ones(len(tail), dtype=float)

    valid_mask = np.isfinite(highs) & np.isfinite(lows) & np.isfinite(closes) & (highs >= lows)
    if valid_mask.sum() < 10:
        return empty
    highs = highs[valid_mask]
    lows = lows[valid_mask]
    vols = np.where(np.isfinite(vols[valid_mask]) & (vols[valid_mask] > 0), vols[valid_mask], 1.0)

    p_min = float(np.min(lows))
    p_max = float(np.max(highs))
    if p_max <= p_min:
        return empty

    eff_atr = float(atr_ref or 0.0)
    if eff_atr <= 0.0:
        eff_atr = float(np.median(np.maximum(0.1, highs - lows)))
    bin_size = min(2.0, max(0.50, round(eff_atr * 0.35, 2)))
    n_bins = max(4, min(250, int(math.ceil((p_max - p_min) / bin_size)) + 1))
    if n_bins >= 250:
        bin_size = round((p_max - p_min) / 200.0, 2)
        n_bins = max(4, int(math.ceil((p_max - p_min) / bin_size)) + 1)

    hist = np.zeros(n_bins, dtype=float)
    for lo_b, hi_b, v_b in zip(lows, highs, vols):
        i0 = max(0, min(n_bins - 1, int(math.floor((lo_b - p_min) / bin_size))))
        i1 = max(i0, min(n_bins - 1, int(math.floor((hi_b - p_min) / bin_size))))
        span_bins = (i1 - i0) + 1
        hist[i0:i1 + 1] += (v_b / float(span_bins))

    total_vol = float(np.sum(hist))
    if total_vol <= 0:
        return empty

    poc_idx = int(np.argmax(hist))
    poc_px = round(p_min + (poc_idx + 0.5) * bin_size, 2)

    # Value Area 70%: ekspansi keluar dari bin POC ke sisi bervolume lebih besar
    target_va = total_vol * 0.70
    acc_vol = float(hist[poc_idx])
    left_i = poc_idx
    right_i = poc_idx
    while acc_vol < target_va and (left_i > 0 or right_i < n_bins - 1):
        v_left = float(hist[left_i - 1]) if left_i > 0 else -1.0
        v_right = float(hist[right_i + 1]) if right_i < n_bins - 1 else -1.0
        if v_right >= v_left and right_i < n_bins - 1:
            right_i += 1
            acc_vol += float(hist[right_i])
        elif left_i > 0:
            left_i -= 1
            acc_vol += float(hist[left_i])
        else:
            break

    val_px = round(p_min + left_i * bin_size, 2)
    vah_px = round(p_min + (right_i + 1) * bin_size, 2)
    avg_bin_vol = total_vol / float(n_bins)
    poc_vol_ratio = round(float(hist[poc_idx]) / max(avg_bin_vol, 1e-9), 2)

    relation = "NONE"
    z_lo = float(zone_low or 0.0)
    z_hi = float(zone_high or 0.0)
    if z_lo > 0 and z_hi >= z_lo:
        tol = max(0.50, bin_size)
        z_type_u = str(zone_type or "").upper()
        if (z_lo - tol) <= poc_px <= (z_hi + tol):
            relation = "AT_POC"
        elif (z_type_u == "DEMAND" and abs(((z_lo + z_hi) / 2.0) - val_px) <= tol * 1.5) or (
            z_type_u == "SUPPLY" and abs(((z_lo + z_hi) / 2.0) - vah_px) <= tol * 1.5
        ):
            relation = "AT_VALUE_EDGE"
        elif (z_hi < val_px - tol) or (z_lo > vah_px + tol):
            relation = "EXTENDED"
        else:
            z_mid = (z_lo + z_hi) / 2.0
            z_bin = max(0, min(n_bins - 1, int(math.floor((z_mid - p_min) / bin_size))))
            if hist[z_bin] <= avg_bin_vol * 0.70:
                relation = "LVN_REJECTION"
            else:
                relation = "INSIDE_VALUE"

    return {
        "available": True,
        "poc": poc_px,
        "vah": vah_px,
        "val": val_px,
        "bin_size": round(bin_size, 2),
        "relation": relation,
        "poc_volume_ratio": poc_vol_ratio,
    }


def _classify_tick_signs(ticks: List[Dict[str, float]]) -> List[int]:
    """Klasifikasikan setiap tick (+1 buyer lift, -1 seller hit) memakai aturan Bid/Ask + Mid."""
    if not ticks:
        return []
    signs: List[int] = [0]
    last_sign = 0
    for i in range(1, len(ticks)):
        cur = ticks[i]
        prev = ticks[i - 1]
        if cur["ask"] > prev["ask"] + 1e-9 or cur["mid"] > prev["mid"] + 1e-9:
            s = 1
        elif cur["bid"] < prev["bid"] - 1e-9 or cur["mid"] < prev["mid"] - 1e-9:
            s = -1
        else:
            s = last_sign
        if s != 0:
            last_sign = s
        signs.append(s)
    return signs


def _zone_fields(zone: Any) -> Tuple[str, float, float, float]:
    if zone is None:
        return "", 0.0, 0.0, 0.0
    if isinstance(zone, dict):
        zt = str(zone.get("zone_type") or zone.get("type") or "").upper()
        lo = float(zone.get("price_low") or zone.get("low") or 0.0)
        hi = float(zone.get("price_high") or zone.get("high") or 0.0)
        inv = float(zone.get("invalidation_price") or 0.0)
    else:
        zt = str(getattr(zone, "zone_type", "") or "").upper()
        lo = float(getattr(zone, "price_low", 0.0) or 0.0)
        hi = float(getattr(zone, "price_high", 0.0) or 0.0)
        inv = float(getattr(zone, "invalidation_price", 0.0) or 0.0)
    if zt == "SUPPORT":
        zt = "DEMAND"
    elif zt == "RESISTANCE":
        zt = "SUPPLY"
    if lo > hi > 0:
        lo, hi = hi, lo
    if inv <= 0 and lo > 0 and hi > 0:
        inv = lo if zt == "DEMAND" else hi
    return zt, lo, hi, inv


def format_orderflow_summary(of_res: Optional[Dict[str, Any]], detailed: bool = False) -> str:
    """Format ringkasan 1-baris untuk panel Pantau/Execution atau laporan detail untuk `auto orderflow`."""
    if not isinstance(of_res, dict) or not of_res.get("available"):
        if not detailed:
            return "-"
        return "\n".join([
            "=" * 64,
            "ORDER FLOW PROXY SNAPSHOT (MT5 TICK + VOLUME PROFILE)",
            "=" * 64,
            "Data Source        : UNAVAILABLE (menunggu tick/candle M5 atau koneksi MT5)",
            "=" * 64,
        ])
    src_tag = "TICK" if of_res.get("data_source") == "MT5_TICKS" else "OHLC_PROXY"
    bias = str(of_res.get("bias") or "NEUTRAL").upper()
    state_lbl = str(of_res.get("state_label") or "BALANCED").upper()
    delta_pct = int(round(float(of_res.get("delta_ratio_recent") or 0.0) * 100.0))
    vel = float(of_res.get("velocity_ratio") or 1.0)
    vp = of_res.get("volume_profile") if isinstance(of_res.get("volume_profile"), dict) else {}
    poc = float(vp.get("poc") or 0.0)
    vp_rel = str(vp.get("relation") or "NONE")

    if not detailed:
        parts = [f"{bias} ({state_lbl})"]
        if src_tag == "TICK":
            parts.append(f"Δ:{delta_pct:+d}%")
            parts.append(f"Vel:{vel:.1f}x")
        if poc > 0:
            vp_str = f"POC:{poc:.2f}" + (f" [{vp_rel}]" if vp_rel not in ("NONE", "") else "")
            parts.append(vp_str)
        parts.append(f"({src_tag})")
        return " | ".join(parts)

    lines = [
        "=" * 64,
        "ORDER FLOW PROXY SNAPSHOT (MT5 TICK + VOLUME PROFILE)",
        "=" * 64,
        f"Data Source        : {of_res.get('data_source', 'NONE')}",
        f"Bias / State       : {bias} ({state_lbl})",
        f"Tick Count (60s/5m): {int(of_res.get('tick_count_recent') or 0)} / {int(of_res.get('tick_count_baseline') or 0)}",
        f"Tick Delta Ratio   : {delta_pct:+d}% (Shift: {int(of_res.get('delta_shift') or 0):+d})",
        f"Velocity Ratio     : {vel:.2f}x ({float(of_res.get('ticks_per_sec_recent') or 0.0):.2f} vs {float(of_res.get('ticks_per_sec_baseline') or 0.0):.2f} t/s)",
        f"Price Efficiency   : {float(of_res.get('price_efficiency') or 0.0):.2f} | Reclaim: {float(of_res.get('reclaim_ratio') or 0.0):.2f}",
        f"Absorption / Burst : Absorption={bool(of_res.get('absorption_confirmed'))} | OpposingBurst={bool(of_res.get('opposing_burst'))}",
        f"Trigger Status     : {of_res.get('trigger_name', 'NONE')} (valid={bool(of_res.get('trigger_valid'))})",
    ]
    if poc > 0:
        lines.append(
            f"Volume Profile M5  : POC={poc:.2f} | VAH={float(vp.get('vah') or 0.0):.2f} | VAL={float(vp.get('val') or 0.0):.2f} [{vp_rel}]"
        )
    if of_res.get("hold_reason"):
        lines.append(f"Early Pending Guard: {of_res.get('hold_reason')}")
    lines.append("=" * 64)
    return "\n".join(lines)


def analyze_orderflow_proxy(
    zone: Any = None,
    ticks: Any = None,
    df_m5_closed: Optional[pd.DataFrame] = None,
    mt5_api: Any = None,
    symbol: str = SYMBOL,
    current_price: float = 0.0,
    atr_ref: float = 0.0,
    allow_mt5_fetch: bool = False,
    cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Evaluasi Order Flow Proxy terpadu untuk 1 zona (atau market umum jika `zone=None`).
    Mengembalikan metrik terstruktur beserta sinyal OR-trigger (`trigger_valid`) dan guard (`hold_early_pending`).
    """
    of_cfg = dict(get_orderflow_config())
    if isinstance(cfg, dict):
        for k, v in cfg.items():
            if str(k).startswith("ORDERFLOW_"):
                of_cfg[k] = v

    z_type, z_lo, z_hi, z_inv = _zone_fields(zone)
    eff_atr = float(atr_ref or 0.0)
    if eff_atr <= 0.0 and isinstance(df_m5_closed, pd.DataFrame) and not df_m5_closed.empty:
        atr_col = _resolve_col_ci(df_m5_closed, ("ATR14", "atr14", "atr"))
        if atr_col:
            try:
                v_atr = float(pd.to_numeric(df_m5_closed[atr_col], errors="coerce").dropna().iloc[-1])
                if math.isfinite(v_atr) and v_atr > 0:
                    eff_atr = v_atr
            except Exception:
                pass
    if eff_atr <= 0.0:
        eff_atr = 1.5

    vp = compute_volume_profile_proxy(
        df_m5_closed,
        lookback_bars=int(of_cfg.get("ORDERFLOW_VP_LOOKBACK_BARS", 72)),
        zone_low=z_lo,
        zone_high=z_hi,
        zone_type=z_type,
        atr_ref=eff_atr,
    )

    out: Dict[str, Any] = {
        "available": False,
        "data_source": "NONE",
        "bias": "NEUTRAL",
        "state_label": "UNAVAILABLE",
        "tick_count_recent": 0,
        "tick_count_baseline": 0,
        "ticks_per_sec_recent": 0.0,
        "ticks_per_sec_baseline": 0.0,
        "velocity_ratio": 1.0,
        "delta_recent": 0,
        "delta_ratio_recent": 0.0,
        "delta_first_half": 0,
        "delta_last_half": 0,
        "delta_ratio_last_half": 0.0,
        "delta_shift": 0,
        "price_efficiency": 0.0,
        "reclaim_ratio": 0.0,
        "cvd_divergence": False,
        "absorption_confirmed": False,
        "opposing_burst": False,
        "touched_zone_in_ticks": False,
        "trigger_valid": False,
        "trigger_name": "NONE",
        "hold_early_pending": False,
        "hold_reason": "",
        "reason_code": "OK",
        "volume_profile": vp,
        "summary_text": "-",
    }

    if not bool(of_cfg.get("ORDERFLOW_ENGINE_ENABLED", True)):
        return out

    norm_ticks = normalize_ticks(ticks) if ticks is not None else []
    if not norm_ticks and allow_mt5_fetch and mt5_api is not None:
        norm_ticks = fetch_mt5_ticks_cached(
            mt5_api=mt5_api,
            symbol=symbol,
            lookback_seconds=int(of_cfg.get("ORDERFLOW_BASELINE_WINDOW_SECONDS", 300)),
            cache_ttl=float(of_cfg.get("ORDERFLOW_TICK_CACHE_SECONDS", 2.0)),
        )

    min_ticks = max(5, int(of_cfg.get("ORDERFLOW_MIN_TICKS", 25)))
    recent_win = float(of_cfg.get("ORDERFLOW_TICK_WINDOW_SECONDS", 60))
    base_win = max(recent_win, float(of_cfg.get("ORDERFLOW_BASELINE_WINDOW_SECONDS", 300)))

    if len(norm_ticks) >= min_ticks:
        t_end = norm_ticks[-1]["t"]
        has_ts = (t_end > 0 and norm_ticks[0]["t"] > 0 and t_end > norm_ticks[0]["t"])
        if has_ts:
            base_start = t_end - base_win
            recent_start = t_end - recent_win
            base_ticks = [tk for tk in norm_ticks if tk["t"] >= base_start]
            recent_ticks = [tk for tk in base_ticks if tk["t"] >= recent_start]
            if len(recent_ticks) < min_ticks:
                recent_ticks = base_ticks
            older_ticks = [tk for tk in base_ticks if tk["t"] < recent_ticks[0]["t"]] if recent_ticks else []
            span_recent = max(1.0, recent_ticks[-1]["t"] - recent_ticks[0]["t"]) if len(recent_ticks) > 1 else recent_win
            span_older = (recent_ticks[0]["t"] - older_ticks[0]["t"]) if len(older_ticks) > 1 else 0.0
        else:
            base_ticks = norm_ticks
            recent_ticks = norm_ticks[-max(min_ticks, len(norm_ticks) // 2):]
            older_ticks = norm_ticks[:max(0, len(norm_ticks) - len(recent_ticks))]
            span_recent = recent_win
            span_older = max(0.0, base_win - recent_win)

        signs_recent = _classify_tick_signs(recent_ticks)
        n_rec = len(recent_ticks)
        n_base = len(base_ticks)
        tps_rec = float(n_rec) / max(1.0, span_recent)
        if len(older_ticks) >= 5 and span_older >= 10.0:
            tps_base = float(len(older_ticks)) / span_older
        else:
            tps_base = max(0.25, float(n_base) / base_win)
        vel_ratio = round(tps_rec / max(0.25, tps_base), 2)

        # Bagi window recent menjadi paruh pertama (tekanan awal) vs paruh kedua (reaksi/takeover)
        if has_ts and len(recent_ticks) >= 4:
            mid_t = recent_ticks[0]["t"] + 0.5 * max(0.0, recent_ticks[-1]["t"] - recent_ticks[0]["t"])
            split_idx = next((i for i, tk in enumerate(recent_ticks) if tk["t"] >= mid_t), n_rec // 2)
            split_idx = max(1, min(n_rec - 1, split_idx))
        else:
            split_idx = max(1, n_rec // 2)

        delta_1 = int(sum(signs_recent[:split_idx]))
        delta_2 = int(sum(signs_recent[split_idx:]))
        delta_rec = delta_1 + delta_2
        n_half2 = max(1, n_rec - split_idx)
        delta_ratio_rec = round(float(delta_rec) / float(n_rec), 4)
        delta_ratio_2 = round(float(delta_2) / float(n_half2), 4)
        delta_shift = delta_2 - delta_1

        mids_1 = [tk["mid"] for tk in recent_ticks[:split_idx]]
        mids_2 = [tk["mid"] for tk in recent_ticks[split_idx:]]
        mids_all = mids_1 + mids_2
        hi_rec = max(mids_all)
        lo_rec = min(mids_all)
        rng_rec = max(0.0, hi_rec - lo_rec)
        net_move = mids_all[-1] - mids_all[0]
        eff_move = round(abs(net_move) / max(0.05, rng_rec), 4)

        hi_1, lo_1 = max(mids_1), min(mids_1)
        hi_2, lo_2 = max(mids_2), min(mids_2)

        min_vel_abs = float(of_cfg.get("ORDERFLOW_ABSORPTION_MIN_VEL_RATIO", 1.35))
        max_eff_abs = float(of_cfg.get("ORDERFLOW_ABSORPTION_MAX_EFFICIENCY", 0.45))
        takeover_ratio = float(of_cfg.get("ORDERFLOW_TAKEOVER_DELTA_RATIO", 0.20))
        burst_vel = float(of_cfg.get("ORDERFLOW_BURST_VELOCITY_RATIO", 2.2))
        burst_delta = float(of_cfg.get("ORDERFLOW_BURST_DELTA_RATIO", 0.55))

        demand = (z_type == "DEMAND")
        supply = (z_type == "SUPPLY")
        inval_breached = bool(
            z_inv > 0
            and (
                (demand and mids_all[-1] < z_inv)
                or (supply and mids_all[-1] > z_inv)
            )
        )
        zone_tol = max(0.35, 0.15 * eff_atr)
        touched_ticks = bool(
            (z_lo <= 0 or z_hi <= 0)
            or (demand and lo_rec <= z_hi + zone_tol and mids_all[-1] >= z_lo - 0.15)
            or (supply and hi_rec >= z_lo - zone_tol and mids_all[-1] <= z_hi + 0.15)
        )

        if demand:
            reclaim_ratio = round((mids_all[-1] - lo_rec) / max(0.05, rng_rec), 4)
            cvd_div = bool(lo_2 <= lo_1 + 0.15 and delta_2 > delta_1 and delta_ratio_2 >= takeover_ratio)
            takeover_ok = bool(delta_ratio_2 >= takeover_ratio and delta_shift > 0)
            opp_move_ok = bool(net_move <= -max(0.50, 0.35 * eff_atr))
            opp_delta_ok = bool(delta_ratio_rec <= -burst_delta)
        elif supply:
            reclaim_ratio = round((hi_rec - mids_all[-1]) / max(0.05, rng_rec), 4)
            cvd_div = bool(hi_2 >= hi_1 - 0.15 and delta_2 < delta_1 and delta_ratio_2 <= -takeover_ratio)
            takeover_ok = bool(delta_ratio_2 <= -takeover_ratio and delta_shift < 0)
            opp_move_ok = bool(net_move >= max(0.50, 0.35 * eff_atr))
            opp_delta_ok = bool(delta_ratio_rec >= burst_delta)
        else:
            reclaim_ratio = round(abs(net_move) / max(0.05, rng_rec), 4)
            cvd_div = bool(abs(delta_ratio_2) >= takeover_ratio and ((delta_2 > delta_1 and lo_2 <= lo_1 + 0.15) or (delta_2 < delta_1 and hi_2 >= hi_1 - 0.15)))
            takeover_ok = bool(abs(delta_ratio_2) >= takeover_ratio and abs(delta_shift) > 0)
            opp_move_ok = False
            opp_delta_ok = False

        absorption_ok = bool(
            (not inval_breached)
            and touched_ticks
            and vel_ratio >= min_vel_abs
            and (eff_move <= max_eff_abs or reclaim_ratio >= 0.45)
            and (cvd_div or takeover_ok)
        )
        opposing_burst = bool(
            (demand or supply)
            and (not absorption_ok)
            and vel_ratio >= burst_vel
            and eff_move >= 0.55
            and opp_delta_ok
            and opp_move_ok
        )

        trigger_valid = bool(
            (demand or supply)
            and (not inval_breached)
            and touched_ticks
            and (absorption_ok or (cvd_div and reclaim_ratio >= 0.45))
        )
        trigger_name = (
            "VALID ORDERFLOW ABSORPTION"
            if absorption_ok
            else ("VALID ORDERFLOW DELTA SHIFT" if trigger_valid else "NONE")
        )
        hold_ep = bool(of_cfg.get("ORDERFLOW_EARLY_PENDING_GUARD_ENABLED", True) and opposing_burst)
        hold_reason = ""
        if hold_ep:
            side_lbl = "SELLING" if demand else "BUYING"
            hold_reason = (
                f"OrderFlow {side_lbl} burst agresif tanpa penyerapan "
                f"(Δ={delta_ratio_rec * 100:+.0f}%, Vel={vel_ratio:.1f}x) — tahan limit & tunggu konfirmasi"
            )

        if delta_ratio_rec >= takeover_ratio or (demand and trigger_valid):
            bias_lbl = "BULLISH"
        elif delta_ratio_rec <= -takeover_ratio or (supply and trigger_valid):
            bias_lbl = "BEARISH"
        else:
            bias_lbl = "NEUTRAL"

        if absorption_ok:
            st_lbl = "ABSORPTION"
        elif opposing_burst:
            st_lbl = "BURST_COUNTER"
        elif cvd_div:
            st_lbl = "DELTA_SHIFT"
        elif vel_ratio >= min_vel_abs:
            st_lbl = "ACTIVE_FLOW"
        else:
            st_lbl = "BALANCED"

        out.update({
            "available": True,
            "data_source": "MT5_TICKS",
            "bias": bias_lbl,
            "state_label": st_lbl,
            "tick_count_recent": n_rec,
            "tick_count_baseline": n_base,
            "ticks_per_sec_recent": round(tps_rec, 3),
            "ticks_per_sec_baseline": round(tps_base, 3),
            "velocity_ratio": vel_ratio,
            "delta_recent": delta_rec,
            "delta_ratio_recent": delta_ratio_rec,
            "delta_first_half": delta_1,
            "delta_last_half": delta_2,
            "delta_ratio_last_half": delta_ratio_2,
            "delta_shift": delta_shift,
            "price_efficiency": eff_move,
            "reclaim_ratio": reclaim_ratio,
            "cvd_divergence": cvd_div,
            "absorption_confirmed": absorption_ok,
            "opposing_burst": opposing_burst,
            "touched_zone_in_ticks": touched_ticks,
            "trigger_valid": trigger_valid,
            "trigger_name": trigger_name,
            "hold_early_pending": hold_ep,
            "hold_reason": hold_reason,
            "reason_code": "ORDERFLOW_OPPOSING_BURST" if hold_ep else "OK",
        })
        out["summary_text"] = format_orderflow_summary(out, detailed=False)
        return out

    # Fallback OHLC_PROXY (strictly informasional — tidak pernah memicu trigger eksekusi atau guard blokir)
    if isinstance(df_m5_closed, pd.DataFrame) and len(df_m5_closed) >= 10:
        h_col = _resolve_col_ci(df_m5_closed, ("High", "high"))
        l_col = _resolve_col_ci(df_m5_closed, ("Low", "low"))
        c_col = _resolve_col_ci(df_m5_closed, ("Close", "close"))
        v_col = _resolve_col_ci(df_m5_closed, ("Volume", "tick_volume", "TickVolume", "volume"))
        if h_col and l_col and c_col:
            tail = df_m5_closed.iloc[-20:]
            h_arr = pd.to_numeric(tail[h_col], errors="coerce").to_numpy(dtype=float)
            l_arr = pd.to_numeric(tail[l_col], errors="coerce").to_numpy(dtype=float)
            c_arr = pd.to_numeric(tail[c_col], errors="coerce").to_numpy(dtype=float)
            v_arr = (
                pd.to_numeric(tail[v_col], errors="coerce").fillna(1.0).to_numpy(dtype=float)
                if v_col else np.ones(len(tail), dtype=float)
            )
            rng_3 = np.maximum(0.05, h_arr[-3:] - l_arr[-3:])
            clv_3 = (2.0 * c_arr[-3:] - h_arr[-3:] - l_arr[-3:]) / rng_3
            vol_3 = np.where(np.isfinite(v_arr[-3:]) & (v_arr[-3:] > 0), v_arr[-3:], 1.0)
            sum_v3 = float(np.sum(vol_3))
            d_ratio = round(float(np.sum(clv_3 * vol_3) / max(1e-9, sum_v3)), 4)
            v_ma = float(np.mean(np.where(np.isfinite(v_arr) & (v_arr > 0), v_arr, 1.0)))
            v_ratio = round(float(vol_3[-1] / max(1e-9, v_ma)), 2)

            bias_o = "BULLISH" if d_ratio >= 0.25 else ("BEARISH" if d_ratio <= -0.25 else "NEUTRAL")
            st_o = "ACTIVE_FLOW" if v_ratio >= 1.35 else "BALANCED"
            out.update({
                "available": True,
                "data_source": "OHLC_PROXY",
                "bias": bias_o,
                "state_label": st_o,
                "velocity_ratio": v_ratio,
                "delta_ratio_recent": d_ratio,
            })
            out["summary_text"] = format_orderflow_summary(out, detailed=False)

    return out
