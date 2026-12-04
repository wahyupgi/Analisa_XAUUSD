# -*- coding: utf-8 -*-
"""
modules/impulse_detector.py
Detektor Impuls / Orderflow Institusional (No-Repaint, Closed-Candle Only):
- Mendeteksi lonjakan buyer/seller agresif (single-bar atau multi-bar displacement + volume surge + BOS/FVG)
  pada candle yang SUDAH CLOSE (`df.iloc[:-1]`) di M15 & M5.
- Mengatribusikan indikasi penyebab (High-Impact USD News, Gold Headline News, Overlap/Open Sesi,
  Liquidity Sweep + BOS, atau Displacement Institusional).
- Mengekstrak zona pullback valid (FVG hasil impuls atau origin base candle) lengkap dengan
  structural invalidation, tanpa pernah mengejar harga di pucuk.
"""
from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd

from modules.config import SYMBOL, get_auto_trading_config


def _empty_impulse_result() -> Dict[str, Any]:
    return {
        "detected": False,
        "direction": "",
        "timeframe": "",
        "strength": 0.0,
        "body_atr": 0.0,
        "vol_ratio": 0.0,
        "has_fvg": False,
        "has_bos": False,
        "has_sweep": False,
        "candle_time": None,
        "cause_code": "NONE",
        "cause_text": "",
        "summary_text": "",
        "signature": "",
        "pullback_zone": None,
    }


def _resolve_col(df: pd.DataFrame, names: Tuple[str, ...]) -> Optional[str]:
    if df is None or not isinstance(df, pd.DataFrame):
        return None
    col_map = {str(c).lower(): c for c in df.columns}
    for name in names:
        hit = col_map.get(name.lower())
        if hit is not None:
            return str(hit)
    return None


def _compute_atr14_series(df: pd.DataFrame, high_s: pd.Series, low_s: pd.Series, close_s: pd.Series) -> pd.Series:
    atr_col = _resolve_col(df, ("ATR14", "atr14", "atr"))
    if atr_col is not None:
        raw_atr = pd.to_numeric(df[atr_col], errors="coerce")
        if raw_atr.notna().sum() >= 5:
            return raw_atr
    prev_close = close_s.shift(1)
    tr = pd.concat(
        [
            (high_s - low_s).abs(),
            (high_s - prev_close).abs(),
            (low_s - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    return tr.rolling(14, min_periods=1).mean()


def _to_utc_datetime(val: Any) -> Optional[datetime]:
    """Konversi timestamp/epoch/string ke datetime tz-aware UTC (tz-naive diperlakukan sebagai UTC)."""
    if val is None or val == "":
        return None
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        v = float(val)
        if not math.isfinite(v) or v <= 0:
            return None
        if v > 4_102_444_800:
            v = v / 1000.0
        try:
            return datetime.fromtimestamp(v, tz=timezone.utc)
        except Exception:
            return None
    try:
        if hasattr(val, "tzinfo"):
            dt = val.to_pydatetime() if hasattr(val, "to_pydatetime") else val
            if getattr(dt, "tzinfo", None) is None:
                return dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
    except Exception:
        pass
    try:
        ts = pd.to_datetime(val, errors="coerce")
        if ts is None or pd.isna(ts):
            return None
        if getattr(ts, "tzinfo", None) is None:
            ts = ts.tz_localize("UTC")
        else:
            ts = ts.tz_convert("UTC")
        return ts.to_pydatetime()
    except Exception:
        return None


def _safe_num(val: Any, default: float = 0.0) -> float:
    try:
        f = float(val)
        return f if math.isfinite(f) else default
    except Exception:
        return default


def _check_sweep(
    high_arr: List[float],
    low_arr: List[float],
    close_arr: List[float],
    leg_start: int,
    direction: str,
) -> bool:
    """Deteksi apakah 1-4 candle di awal leg sempat melakukan liquidity sweep lalu reclaim."""
    ref_end = max(0, leg_start - 3)
    ref_start = max(0, leg_start - 15)
    if ref_end <= ref_start:
        return False
    win_start = max(0, leg_start - 3)
    win_end = leg_start + 1
    if direction == "BUY":
        ref_low = min(low_arr[ref_start:ref_end])
        for k in range(win_start, min(win_end, len(low_arr))):
            if low_arr[k] < ref_low and close_arr[k] >= ref_low:
                return True
    else:
        ref_high = max(high_arr[ref_start:ref_end])
        for k in range(win_start, min(win_end, len(high_arr))):
            if high_arr[k] > ref_high and close_arr[k] <= ref_high:
                return True
    return False


def _attribute_impulse_cause(
    candle_utc: Optional[datetime],
    server_time: Any,
    has_sweep: bool,
    has_bos: bool,
    news_state: Optional[Dict[str, Any]] = None,
    gold_news_state: Optional[Dict[str, Any]] = None,
) -> Tuple[str, str]:
    """Atribusikan indikasi penyebab impuls (News USD -> Sweep+BOS -> Sesi -> Headline Emas -> Displacement)."""
    ref_dt = candle_utc or _to_utc_datetime(server_time)
    reasons: List[Tuple[int, str, str]] = []

    # 1. US Economic Calendar (verified HIGH/MEDIUM event dalam window -75m..+30m)
    eff_news = news_state
    if eff_news is None:
        try:
            from modules import us_news_radar
            eff_news = us_news_radar.get_state(force=False, non_blocking=True)
        except Exception:
            eff_news = None

    if isinstance(eff_news, dict) and ref_dt is not None:
        for ev in (eff_news.get("events") or []):
            if not isinstance(ev, dict):
                continue
            ver = str(ev.get("verification") or "VERIFIED").upper()
            imp = str(ev.get("impact") or "").upper()
            if ver != "VERIFIED" or imp not in ("HIGH", "MEDIUM"):
                continue
            ev_dt = _to_utc_datetime(ev.get("dt_utc") or ev.get("time_utc") or ev.get("timestamp"))
            if ev_dt is None:
                continue
            diff_m = (ref_dt - ev_dt).total_seconds() / 60.0
            if -30.0 <= diff_m <= 75.0:
                ev_name = str(ev.get("name") or ev.get("title") or "USD Event").strip()
                reasons.append((1, "HIGH_IMPACT_NEWS", f"News USD: {ev_name} ({diff_m:+.0f}m)"))
                break

    # 2. Liquidity Sweep + BOS
    if has_sweep and has_bos:
        reasons.append((2, "LIQUIDITY_SWEEP_BOS", "Liquidity Sweep & BOS"))

    # 3. Session Liquidity Windows (UTC)
    if ref_dt is not None:
        h_utc = ref_dt.hour
        if 12 <= h_utc < 16:
            reasons.append((3, "SESSION_LIQUIDITY", "Overlap London-NY / Awal Sesi NY"))
        elif 7 <= h_utc < 10:
            reasons.append((3, "SESSION_LIQUIDITY", "Awal Sesi London"))
        elif 0 <= h_utc < 3:
            reasons.append((3, "SESSION_LIQUIDITY", "Awal Sesi Asia"))

    # 4. Gold Headline News (non-blocking cache, within 90 minutes)
    eff_gold = gold_news_state
    if eff_gold is None and news_state is None:
        try:
            from modules import us_news_radar
            eff_gold = us_news_radar.get_gold_news_state(force=False, non_blocking=True)
        except Exception:
            eff_gold = None

    if isinstance(eff_gold, dict) and ref_dt is not None:
        for art in (eff_gold.get("articles") or []):
            if not isinstance(art, dict):
                continue
            pub_dt = _to_utc_datetime(art.get("published_at") or art.get("dt_utc") or art.get("time"))
            if pub_dt is None:
                continue
            age_m = abs((ref_dt - pub_dt).total_seconds()) / 60.0
            if age_m <= 90.0:
                title = str(art.get("title") or "").strip()
                if title:
                    short_t = (title[:48] + "...") if len(title) > 51 else title
                    reasons.append((4, "GOLD_HEADLINE_NEWS", f"Headline Emas: {short_t}"))
                    break

    if not reasons:
        return "INSTITUTIONAL_DISPLACEMENT", "Displacement Institusional + Volume Surge"

    reasons.sort(key=lambda r: r[0])
    primary_code = reasons[0][1]
    texts: List[str] = []
    for _, _, txt in reasons[:2]:
        if txt not in texts:
            texts.append(txt)
    return primary_code, " + ".join(texts)


def _scan_timeframe_impulse(
    tf: str,
    df: pd.DataFrame,
    current_price: float,
    server_time: Any,
    news_state: Optional[Dict[str, Any]],
    gold_news_state: Optional[Dict[str, Any]],
    conf: Dict[str, Any],
    symbol: str,
) -> Optional[Dict[str, Any]]:
    if df is None or not isinstance(df, pd.DataFrame) or len(df) < 25:
        return None

    # No look-ahead / no repainting: potong candle berjalan `iloc[-1]`
    closed = df.iloc[:-1]
    if len(closed) < 20:
        return None

    o_col = _resolve_col(closed, ("Open", "open"))
    h_col = _resolve_col(closed, ("High", "high"))
    l_col = _resolve_col(closed, ("Low", "low"))
    c_col = _resolve_col(closed, ("Close", "close"))
    if not (o_col and h_col and l_col and c_col):
        return None
    v_col = _resolve_col(closed, ("tick_volume", "TickVolume", "Volume", "volume", "real_volume"))

    open_s = pd.to_numeric(closed[o_col], errors="coerce")
    high_s = pd.to_numeric(closed[high_col := h_col], errors="coerce")
    low_s = pd.to_numeric(closed[l_col], errors="coerce")
    close_s = pd.to_numeric(closed[c_col], errors="coerce")
    atr_s = _compute_atr14_series(closed, high_s, low_s, close_s)
    vol_s = pd.to_numeric(closed[v_col], errors="coerce") if v_col else pd.Series([0.0] * len(closed), index=closed.index)

    open_arr = [_safe_num(x) for x in open_s.tolist()]
    high_arr = [_safe_num(x) for x in high_s.tolist()]
    low_arr = [_safe_num(x) for x in low_s.tolist()]
    close_arr = [_safe_num(x) for x in close_s.tolist()]
    atr_arr = [_safe_num(x) for x in atr_s.tolist()]
    vol_arr = [_safe_num(x) for x in vol_s.tolist()]
    idx_list = list(closed.index)

    min_body_atr = float(conf.get("IMPULSE_MIN_BODY_ATR", 1.6))
    min_multi_atr = float(conf.get("IMPULSE_MIN_MULTI_ATR", 2.2))
    min_body_ratio = float(conf.get("IMPULSE_MIN_BODY_RATIO", 0.60))
    min_vol_ratio = float(conf.get("IMPULSE_MIN_VOL_RATIO", 1.4))
    lookback = max(1, int(conf.get("IMPULSE_LOOKBACK_CLOSED_BARS", 3)))

    n_bars = len(closed)
    start_scan = n_bars - 1
    end_scan = max(15, n_bars - lookback)

    for i in range(start_scan, end_scan - 1, -1):
        atr = atr_arr[i]
        if atr <= 0.0:
            continue
        o_i, h_i, l_i, c_i = open_arr[i], high_arr[i], low_arr[i], close_arr[i]
        rng_i = h_i - l_i
        body_i = abs(c_i - o_i)
        if rng_i <= 0.0 or body_i <= 0.0:
            continue

        vol_slice = [v for v in vol_arr[max(0, i - 20):i] if v > 0.0]
        vol_mean = (sum(vol_slice) / len(vol_slice)) if vol_slice else 0.0
        vol_ratio_i = (vol_arr[i] / vol_mean) if (vol_mean > 0.0 and vol_arr[i] > 0.0) else 0.0
        body_atr_i = body_i / atr
        body_ratio_i = body_i / rng_i

        direction = ""
        leg_start = i
        eff_body_atr = body_atr_i
        eff_vol_ratio = vol_ratio_i

        # 1) Single-bar institutional surge
        vol_ok_single = (vol_mean <= 0.0) or (vol_ratio_i >= min_vol_ratio)
        if body_atr_i >= min_body_atr and body_ratio_i >= min_body_ratio and vol_ok_single:
            direction = "BUY" if c_i > o_i else ("SELL" if c_i < o_i else "")
            leg_start = i

        # 2) Multi-bar consecutive surge (2 or 3 same-direction closed bars ending at i)
        if not direction:
            for k_len in (3, 2):
                s_idx = i - k_len + 1
                if s_idx < 3:
                    continue
                signs = [1 if close_arr[m] > open_arr[m] else (-1 if close_arr[m] < open_arr[m] else 0) for m in range(s_idx, i + 1)]
                if len(set(signs)) != 1 or signs[0] == 0:
                    continue
                ratios_ok = all(
                    (high_arr[m] - low_arr[m]) > 0.0
                    and (abs(close_arr[m] - open_arr[m]) / (high_arr[m] - low_arr[m])) >= 0.45
                    for m in range(s_idx, i + 1)
                )
                if not ratios_ok:
                    continue
                net_disp = abs(close_arr[i] - open_arr[s_idx])
                net_atr = net_disp / atr
                if net_atr < min_multi_atr:
                    continue
                if vol_mean > 0.0:
                    avg_v = sum(vol_arr[s_idx:i + 1]) / k_len
                    avg_vr = avg_v / vol_mean
                    if avg_vr < max(1.2, min_vol_ratio - 0.2):
                        continue
                    eff_vol_ratio = avg_vr
                direction = "BUY" if signs[0] > 0 else "SELL"
                leg_start = s_idx
                eff_body_atr = net_atr
                break

        if not direction:
            continue

        # 3) Jejak struktural wajib: FVG atau BOS
        fvg_lo = fvg_hi = 0.0
        has_fvg = False
        fvg_bar_idx = i
        for cand_idx in range(i, max(1, leg_start - 1), -1):
            if cand_idx < 2:
                continue
            if direction == "BUY" and high_arr[cand_idx - 2] < low_arr[cand_idx]:
                fvg_lo = high_arr[cand_idx - 2]
                fvg_hi = low_arr[cand_idx]
                has_fvg = True
                fvg_bar_idx = cand_idx
                break
            if direction == "SELL" and low_arr[cand_idx - 2] > high_arr[cand_idx]:
                fvg_lo = high_arr[cand_idx]
                fvg_hi = low_arr[cand_idx - 2]
                has_fvg = True
                fvg_bar_idx = cand_idx
                break

        bos_win_start = max(0, i - 10)
        has_bos = False
        if i > bos_win_start:
            if direction == "BUY":
                has_bos = close_arr[i] > max(high_arr[bos_win_start:i])
            else:
                has_bos = close_arr[i] < min(low_arr[bos_win_start:i])

        if not (has_fvg or has_bos):
            continue

        has_sweep = _check_sweep(high_arr, low_arr, close_arr, leg_start, direction)
        candle_utc = _to_utc_datetime(idx_list[i])
        cause_code, cause_text = _attribute_impulse_cause(
            candle_utc=candle_utc,
            server_time=server_time,
            has_sweep=has_sweep,
            has_bos=has_bos,
            news_state=news_state,
            gold_news_state=gold_news_state,
        )

        # 4) Ekstraksi Zona Pullback (FVG atau Origin Base Candle)
        origin_idx = max(0, leg_start - 1)
        if has_fvg and fvg_hi > fvg_lo:
            z_lo, z_hi = fvg_lo, fvg_hi
        else:
            z_lo, z_hi = low_arr[origin_idx], high_arr[origin_idx]

        pb_zone: Optional[Dict[str, Any]] = None
        z_height = z_hi - z_lo
        min_h = max(0.20, 0.15 * atr)
        max_h = max(12.0, 3.0 * atr)
        ts_tag = candle_utc.strftime("%Y%m%d_%H%M") if candle_utc is not None else f"BAR{i}"
        zone_id = f"IMP_{tf}_{direction}_{ts_tag}"

        if z_hi > z_lo and min_h <= z_height <= max_h:
            span_lo_idx = max(0, min(origin_idx, fvg_bar_idx - 2 if has_fvg else origin_idx))
            if direction == "BUY":
                inval = min(low_arr[span_lo_idx:i + 1])
                inval = min(inval, z_lo)
            else:
                inval = max(high_arr[span_lo_idx:i + 1])
                inval = max(inval, z_hi)

            price_valid = True
            if current_price > 0.0:
                if direction == "BUY" and (current_price < z_lo or current_price <= inval):
                    price_valid = False
                elif direction == "SELL" and (current_price > z_hi or current_price >= inval):
                    price_valid = False

            if price_valid:
                raw_score = (
                    68.0
                    + (4.0 if eff_body_atr >= 2.0 else 2.0)
                    + (4.0 if has_fvg else 0.0)
                    + (4.0 if has_bos else 0.0)
                    + (2.0 if eff_vol_ratio >= 1.8 else 0.0)
                    + (2.0 if has_sweep else 0.0)
                )
                score = round(min(82.0, max(65.0, raw_score)), 1)
                grade = "A" if score >= 75.0 else "B"
                z_type = "DEMAND" if direction == "BUY" else "SUPPLY"
                mid_p = round((z_lo + z_hi) / 2.0, 2)
                dist = 0.0
                if current_price > 0.0:
                    dist = round(max(0.0, current_price - z_hi if direction == "BUY" else z_lo - current_price), 2)

                fvg_payload = None
                if has_fvg:
                    fvg_payload = {
                        "type": "BULLISH_FVG" if direction == "BUY" else "BEARISH_FVG",
                        "price_low": round(z_lo, 2),
                        "price_high": round(z_hi, 2),
                        "low": round(z_lo, 2),
                        "high": round(z_hi, 2),
                        "status": "UNTOUCHED",
                        "time": idx_list[fvg_bar_idx],
                    }

                pb_zone = {
                    "zone_id": zone_id,
                    "symbol": symbol,
                    "timeframe": tf,
                    "zone_type": z_type,
                    "price_low": round(z_lo, 2),
                    "price_high": round(z_hi, 2),
                    "midpoint": mid_p,
                    "score": score,
                    "grade": grade,
                    "origin_bos": {
                        "tipe": "BOS" if has_bos else "IMPULSE_DISPLACEMENT",
                        "arah": "bull" if direction == "BUY" else "bear",
                        "origin_valid": True,
                    },
                    "fvg_confirmation": fvg_payload,
                    "displacement_strength": round(eff_body_atr, 2),
                    "freshness": "FRESH",
                    "touch_count": 0,
                    "liquidity_sweep_status": "SWEEP_RECLAIM" if has_sweep else "NONE",
                    "invalidation_price": round(inval, 2),
                    "is_valid": True,
                    "rejection_reason": "",
                    "bos_candle_time": idx_list[i],
                    "ob_candle_time": idx_list[origin_idx],
                    "bos_timeframe": tf,
                    "status": "ACTIVE",
                    "source": "IMPULSE",
                    "zone_relevance": "ACTIVE",
                    "distance": dist,
                    "is_impulse_follow": True,
                    "impulse_cause": cause_text,
                }

        actor = "BUYER SURGE" if direction == "BUY" else "SELLER SURGE"
        vol_seg = f", Vol {eff_vol_ratio:.1f}x" if eff_vol_ratio > 0.0 else ""
        pb_seg = f" | Pullback {pb_zone['price_low']:.2f}-{pb_zone['price_high']:.2f}" if pb_zone else ""
        summary_text = f"{actor} ({tf} {eff_body_atr:.1f}x ATR{vol_seg}) | Penyebab: {cause_text}{pb_seg}"

        return {
            "detected": True,
            "direction": direction,
            "timeframe": tf,
            "strength": round(eff_body_atr, 2),
            "body_atr": round(eff_body_atr, 2),
            "vol_ratio": round(eff_vol_ratio, 2),
            "has_fvg": has_fvg,
            "has_bos": has_bos,
            "has_sweep": has_sweep,
            "candle_time": candle_utc.isoformat() if candle_utc is not None else str(idx_list[i]),
            "cause_code": cause_code,
            "cause_text": cause_text,
            "summary_text": summary_text,
            "signature": f"{tf}:{direction}:{ts_tag}:{cause_code}",
            "pullback_zone": pb_zone,
        }

    return None


def detect_institutional_impulse(
    frames: Optional[Dict[str, pd.DataFrame]],
    current_price: float = 0.0,
    server_time: Any = None,
    news_state: Optional[Dict[str, Any]] = None,
    gold_news_state: Optional[Dict[str, Any]] = None,
    cfg: Optional[Dict[str, Any]] = None,
    symbol: str = SYMBOL,
) -> Dict[str, Any]:
    """
    Deteksi lonjakan orderflow/impuls institusional terbaru (closed candles M15/M5)
    beserta penyebab dan zona pullback tervalidasi.
    """
    if not isinstance(frames, dict) or not frames:
        return _empty_impulse_result()

    conf = cfg or get_auto_trading_config()
    if not bool(conf.get("AUTO_IMPULSE_DETECT_ENABLED", True)):
        return _empty_impulse_result()

    hits: Dict[str, Dict[str, Any]] = {}
    for tf in ("M15", "M5"):
        df_tf = frames.get(tf)
        if df_tf is None:
            continue
        try:
            res = _scan_timeframe_impulse(
                tf=tf,
                df=df_tf,
                current_price=_safe_num(current_price, 0.0),
                server_time=server_time,
                news_state=news_state,
                gold_news_state=gold_news_state,
                conf=conf,
                symbol=symbol,
            )
            if res is not None:
                hits[tf] = res
        except Exception:
            continue

    if not hits:
        return _empty_impulse_result()

    if "M15" in hits and "M5" in hits:
        if hits["M15"]["body_atr"] >= hits["M5"]["body_atr"] * 0.85:
            return hits["M15"]
        return hits["M5"]
    return hits.get("M15") or hits["M5"]
