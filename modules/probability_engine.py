# -*- coding: utf-8 -*-
"""
modules/probability_engine.py
Probability & Expected Value (EV) Engine untuk XAUUSD SMC Adaptive Auto Trading System:
- Kalibrasi empiris berbasis histori `POSITION_CLOSED` nyata dari `jurnal_eksekusi_auto.csv`
  menggunakan Beta-Binomial Bayesian Shrinkage (mencegah overfit saat sampel sedikit).
- Perhitungan Cost-Adjusted Expected Value (EV dalam R) & Break-Even Winrate (P_BE)
  yang memasukkan spread aktual, slippage buffer, dan estimasi komisi broker.
- Estimasi Fractional Kelly Advisory, Wilson Score Lower Bound (80%), dan Probabilitas
  Losing Streak (3x / 4x / 5x beruntun) beserta dampak drawdown akun.
- Tidak pernah memanipulasi skor zona atau melanggar batas risiko/lot sistem.
"""
from __future__ import annotations

import csv
import math
import os
import threading
from typing import Any, Dict, Optional, Tuple

from modules.config import FILE_JURNAL_AUTO_EXECUTION, get_probability_config


_JOURNAL_STATS_LOCK = threading.Lock()
_JOURNAL_STATS_CACHE: Dict[str, Tuple[Tuple[float, int], Dict[str, Any]]] = {}


def clear_probability_cache() -> None:
    """Bersihkan cache statistik empiris jurnal (berguna untuk isolasi unit test)."""
    with _JOURNAL_STATS_LOCK:
        _JOURNAL_STATS_CACHE.clear()


def _empty_bucket() -> Dict[str, int]:
    return {"wins": 0, "losses": 0, "total": 0}


def _record_bucket(mapping: Dict[str, Dict[str, int]], key: str, is_win: bool) -> None:
    k = str(key or "").strip().upper()
    if not k:
        return
    b = mapping.setdefault(k, _empty_bucket())
    if is_win:
        b["wins"] += 1
    else:
        b["losses"] += 1
    b["total"] += 1


def _score_tier_key(score: float) -> str:
    if score >= 90.0:
        return "90+"
    if score >= 80.0:
        return "80-89"
    if score >= 70.0:
        return "70-79"
    return "<70"


def _normalize_tf_key(tf_raw: Any) -> str:
    s = str(tf_raw or "").strip().upper()
    if not s:
        return ""
    for tf in ("H4", "H1", "M30", "M15", "M5"):
        if tf in s:
            return tf
    return s


def load_empirical_journal_stats(journal_path: Optional[str] = None) -> Dict[str, Any]:
    """
    Muat statistik win/loss empiris yang sudah selesai (`POSITION_CLOSED`) dari jurnal CSV.
    Baris `CLOSED_RECONCILED` dengan `realized_pnl == 0` dan tanpa label TP/SL eksplisit
    diabaikan agar tidak mendistorsi winrate ke 0%.
    """
    path = os.path.abspath(str(journal_path or FILE_JURNAL_AUTO_EXECUTION))
    empty_stats: Dict[str, Any] = {
        "journal_path": path,
        "global": _empty_bucket(),
        "by_entry_mode": {},
        "by_timeframe": {},
        "by_score_tier": {},
        "by_trigger": {},
    }
    if not os.path.exists(path):
        return empty_stats

    try:
        st = os.stat(path)
        sig = (float(st.st_mtime), int(st.st_size))
    except OSError:
        return empty_stats

    with _JOURNAL_STATS_LOCK:
        cached = _JOURNAL_STATS_CACHE.get(path)
        if cached is not None and cached[0] == sig:
            return cached[1]

    glob = _empty_bucket()
    by_mode: Dict[str, Dict[str, int]] = {}
    by_tf: Dict[str, Dict[str, int]] = {}
    by_score: Dict[str, Dict[str, int]] = {}
    by_trig: Dict[str, Dict[str, int]] = {}

    try:
        with open(path, "r", newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            for row in reader:
                if str(row.get("event_type") or "").strip().upper() != "POSITION_CLOSED":
                    continue
                exit_rsn = str(row.get("exit_reason") or row.get("decision_reason") or "").strip().upper()
                pnl_raw = str(row.get("realized_pnl") or "").strip()
                pnl_val: Optional[float] = None
                if pnl_raw != "":
                    try:
                        pv = float(pnl_raw)
                        if math.isfinite(pv):
                            pnl_val = pv
                    except ValueError:
                        pnl_val = None

                is_win: Optional[bool] = None
                if pnl_val is not None and abs(pnl_val) > 1e-9:
                    is_win = pnl_val > 0.0
                elif any(tok in exit_rsn for tok in ("TP_HIT", "TP1", "TP2")):
                    is_win = True
                elif "SL_HIT" in exit_rsn:
                    is_win = False
                else:
                    # Skip `CLOSED_RECONCILED` dengan PnL 0.0 agar tidak mengacaukan kalibrasi
                    continue

                if is_win:
                    glob["wins"] += 1
                else:
                    glob["losses"] += 1
                glob["total"] += 1

                _record_bucket(by_mode, str(row.get("entry_mode") or ""), is_win)
                _record_bucket(by_tf, _normalize_tf_key(row.get("zone_timeframe") or ""), is_win)
                try:
                    sc_v = float(row.get("zone_score") or 0.0)
                except ValueError:
                    sc_v = 0.0
                if sc_v > 0:
                    _record_bucket(by_score, _score_tier_key(sc_v), is_win)
                trig = str(row.get("trigger") or "NONE").strip().upper()
                if trig:
                    _record_bucket(by_trig, trig, is_win)
    except Exception:
        return empty_stats

    res: Dict[str, Any] = {
        "journal_path": path,
        "global": glob,
        "by_entry_mode": by_mode,
        "by_timeframe": by_tf,
        "by_score_tier": by_score,
        "by_trigger": by_trig,
    }
    with _JOURNAL_STATS_LOCK:
        _JOURNAL_STATS_CACHE[path] = (sig, res)
    return res


def compute_wilson_lower_bound(wins: float, total: float, z: float = 1.2816) -> float:
    """Hitung batas bawah Wilson score (default 80% one-sided confidence, z=1.2816)."""
    n = float(total or 0.0)
    if n <= 0.0:
        return 0.0
    p = min(1.0, max(0.0, float(wins or 0.0) / n))
    z2 = z * z
    denom = 1.0 + (z2 / n)
    center = p + (z2 / (2.0 * n))
    rad = z * math.sqrt(max(0.0, (p * (1.0 - p) + z2 / (4.0 * n)) / n))
    return round(min(1.0, max(0.0, (center - rad) / denom)), 4)


def compute_losing_streak_metrics(
    p_win: float,
    risk_pct_per_trade: float = 1.0,
    horizon_trades: int = 20,
) -> Dict[str, Any]:
    """
    Hitung probabilitas losing streak beruntun & estimasi drawdown majemuk (tanpa martingale)
    untuk membantu trader mengontrol ukuran risiko per trade.
    """
    pw = min(0.95, max(0.05, float(p_win or 0.44)))
    pl = 1.0 - pw
    r_frac = min(0.50, max(0.0, float(risk_pct_per_trade or 0.0) / 100.0))

    p3 = pl ** 3
    p4 = pl ** 4
    p5 = pl ** 5

    def _prob_run_in_n(run_len: int, n_tr: int) -> float:
        # Aproksimasi independen peluang munculnya minimal 1 run kekalahan sepanjang run_len dalam n_tr trade
        if n_tr < run_len:
            return 0.0
        trials = max(1, (n_tr - run_len) + 1)
        p_single = pl ** run_len
        return min(1.0, max(0.0, 1.0 - ((1.0 - p_single * pw) ** trials)))

    def _exp_max_streak(n_tr: int) -> float:
        if pl <= 0.0 or n_tr <= 0:
            return 0.0
        return round(math.log(max(1.0, n_tr * pw)) / abs(math.log(pl)), 1)

    dd3 = (1.0 - ((1.0 - r_frac) ** 3)) * 100.0
    dd5 = (1.0 - ((1.0 - r_frac) ** 5)) * 100.0

    return {
        "p_loss": round(pl, 4),
        "prob_3_losses": round(p3, 4),
        "prob_4_losses": round(p4, 4),
        "prob_5_losses": round(p5, 4),
        "prob_3_losses_in_20": round(_prob_run_in_n(3, max(10, int(horizon_trades or 20))), 4),
        "prob_5_losses_in_50": round(_prob_run_in_n(5, 50), 4),
        "expected_max_streak_20": _exp_max_streak(20),
        "expected_max_streak_50": _exp_max_streak(50),
        "dd_3_losses_pct": round(dd3, 2),
        "dd_5_losses_pct": round(dd5, 2),
    }


def _zone_prop(zone: Any, key: str, default: Any = None) -> Any:
    if zone is None:
        return default
    if isinstance(zone, dict):
        return zone.get(key, default)
    return getattr(zone, key, default)


def format_probability_summary(
    prob_res: Optional[Dict[str, Any]],
    detailed: bool = False,
    empirical_stats: Optional[Dict[str, Any]] = None,
) -> str:
    """Format ringkasan 1-baris untuk Pantau atau laporan analitik detail untuk `auto prob`."""
    if not isinstance(prob_res, dict) or not prob_res.get("available"):
        if not detailed:
            return "-"
        return "PROBABILITY ENGINE: UNAVAILABLE"

    p_win_pct = float(prob_res.get("p_win", 0.0)) * 100.0
    p_be_pct = float(prob_res.get("p_breakeven", 0.0)) * 100.0
    ev_r = float(prob_res.get("ev_r", 0.0))
    edge_pct = float(prob_res.get("edge_pct", 0.0))
    n_samp = int(prob_res.get("sample_size", 0))
    min_cal = int(prob_res.get("min_calibrated_samples", 20))
    conf_lbl = str(prob_res.get("confidence", "PRIOR_ONLY"))

    if not detailed:
        if not prob_res.get("is_calibrated"):
            n_tag = f"n={n_samp}/{min_cal} [{conf_lbl}:LOW_SAMPLE]" if n_samp > 0 else f"n=0/{min_cal} [{conf_lbl}]"
        else:
            n_tag = f"n={n_samp} [{conf_lbl}]"
        return (
            f"Pwin:{p_win_pct:.0f}% (BE:{p_be_pct:.0f}%) | "
            f"EV:{ev_r:+.2f}R | Edge:{edge_pct:+.0f}% | {n_tag}"
        )

    st = prob_res.get("streak_metrics") or {}
    lines = [
        "=" * 68,
        "PROBABILITY & EXPECTED VALUE (EV) ANALYTICS",
        "=" * 68,
        f"Calibration Tier   : {conf_lbl} (Resolved Trades n={n_samp}, Effective n={float(prob_res.get('effective_samples', 0.0)):.1f})",
        f"Structural Prior   : {float(prob_res.get('p_prior', 0.0)) * 100.0:.1f}%",
        f"Estimated P(Win)   : {p_win_pct:.1f}% (Conservative 80% LB: {float(prob_res.get('p_low', 0.0)) * 100.0:.1f}%)",
        f"Break-Even P(BE)   : {p_be_pct:.1f}% (Gross RR=1:{float(prob_res.get('gross_rr', 0.0)):.2f}, Cost={float(prob_res.get('cost_r', 0.0)):.3f}R, Net RR=1:{float(prob_res.get('net_rr', 0.0)):.2f})",
        f"Cost-Adjusted EV   : {ev_r:+.3f}R per trade (Conservative EV: {float(prob_res.get('ev_conservative_r', 0.0)):+.3f}R | Edge: {edge_pct:+.1f}%)",
        f"Kelly Advisory     : Quarter-Kelly={float(prob_res.get('quarter_kelly_pct', 0.0)):.2f}% equity (Full={float(prob_res.get('full_kelly_pct', 0.0)):.2f}%)",
        f"Losing Streak Risk : 3x={float(st.get('prob_3_losses', 0.0)) * 100.0:.1f}% (DD ~{float(st.get('dd_3_losses_pct', 0.0)):.2f}%) | "
        f"5x={float(st.get('prob_5_losses', 0.0)) * 100.0:.1f}% (DD ~{float(st.get('dd_5_losses_pct', 0.0)):.2f}%)",
        f"EV Gate / Lot Cap  : Gate={'BLOCKED' if prob_res.get('ev_gate_blocked') else 'PASS'} | LotCap={'ACTIVE (0.01)' if prob_res.get('ev_lot_cap_active') else 'NORMAL'}",
    ]
    if isinstance(empirical_stats, dict):
        modes = empirical_stats.get("by_entry_mode") or {}
        tfs = empirical_stats.get("by_timeframe") or {}
        if modes:
            lines.append("-" * 68)
            lines.append(
                "Empirical by Mode  : " + " | ".join(
                    f"{k}: {v['wins']}W/{v['losses']}L ({round(v['wins'] / max(1, v['total']) * 100.0, 1)}%)"
                    for k, v in modes.items()
                )
            )
        if tfs:
            lines.append(
                "Empirical by TF    : " + " | ".join(
                    f"{k}: {v['wins']}W/{v['losses']}L ({round(v['wins'] / max(1, v['total']) * 100.0, 1)}%)"
                    for k, v in tfs.items()
                )
            )
    lines.append("=" * 68)
    return "\n".join(lines)


def evaluate_setup_probability(
    zone: Any = None,
    entry_mode: str = "ADAPTIVE_ENTRY",
    entry_price: float = 0.0,
    sl_price: float = 0.0,
    tp_price: float = 0.0,
    spread: float = 0.0,
    htf_aligned: bool = True,
    h1_neutral: bool = False,
    trigger_name: str = "NONE",
    orderflow: Optional[Dict[str, Any]] = None,
    session_label: str = "",
    actual_rr: float = 0.0,
    risk_pct: float = 0.0,
    journal_path: Optional[str] = None,
    empirical_stats: Optional[Dict[str, Any]] = None,
    cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Evaluasi probabilitas setup secara kuantitatif (Bayesian Empirical + Cost-Adjusted EV):
    - Prior struktural konservatif (dibatasi ketat [32%, 62%]) digabung dengan data historis
      terkalibrasi dari jurnal (`Beta-Binomial`).
    - Menghitung Break-Even Winrate & Cost-Adjusted Expected Value (spread + slippage + komisi).
    - Menyediakan metrik Losing Streak & Fractional Kelly tanpa melemahkan pagar risiko.
    """
    conf = cfg or {}
    prob_cfg = dict(get_probability_config())
    for k, v in conf.items():
        if str(k).startswith("PROBABILITY_"):
            prob_cfg[k] = v

    if not bool(prob_cfg.get("PROBABILITY_ENGINE_ENABLED", True)):
        return {"available": False, "ev_gate_blocked": False, "ev_lot_cap_active": False, "summary_text": "-"}

    # 1. Structural Prior (konservatif & terikat ketat [0.32, 0.62])
    p_prior = float(prob_cfg.get("PROBABILITY_PRIOR_WINRATE", 0.44))
    score = float(_zone_prop(zone, "score", 75.0) or 75.0)
    fresh = str(_zone_prop(zone, "freshness", "FRESH") or "FRESH").upper()
    tf_key = _normalize_tf_key(_zone_prop(zone, "timeframe", ""))
    mode_u = str(entry_mode or "ADAPTIVE_ENTRY").strip().upper()
    trig_u = str(trigger_name or "NONE").strip().upper()

    if score >= 90.0:
        p_prior += 0.04
    elif score >= 80.0:
        p_prior += 0.025
    elif score < 70.0:
        p_prior -= 0.04

    if fresh == "FRESH":
        p_prior += 0.02
    elif "TESTED_2" in fresh:
        p_prior -= 0.03

    if htf_aligned:
        p_prior += 0.025 if not h1_neutral else -0.015
    else:
        p_prior -= 0.06

    if mode_u in ("CONFIRMED", "CONFIRMED_ENTRY"):
        p_prior += 0.03
    elif "SCALE_IN" in mode_u:
        p_prior += 0.025
    elif mode_u == "EARLY_PENDING":
        p_prior -= 0.02

    if any(tok in trig_u for tok in ("SWEEP", "ABSORPTION", "CHOCH", "CISD")):
        p_prior += 0.02

    if isinstance(orderflow, dict) and orderflow.get("available"):
        if orderflow.get("absorption_confirmed"):
            p_prior += 0.02
        elif orderflow.get("opposing_burst"):
            p_prior -= 0.05
        vp_rel = str((orderflow.get("volume_profile") or {}).get("relation") or "")
        if vp_rel in ("AT_POC", "AT_VALUE_EDGE"):
            p_prior += 0.015

    sess_u = str(session_label or "").upper()
    if any(tok in sess_u for tok in ("LONDON", "NEW YORK", "OVERLAP")):
        p_prior += 0.015
    elif "ASIA" in sess_u:
        p_prior -= 0.015

    p_prior = round(min(0.62, max(0.32, p_prior)), 4)

    # 2. Gabungkan dengan Data Empiris Jurnal via Beta-Binomial Bayesian Shrinkage
    eff_jrn_path = journal_path or str(prob_cfg.get("PROBABILITY_JOURNAL_PATH") or FILE_JURNAL_AUTO_EXECUTION)
    emp = empirical_stats if isinstance(empirical_stats, dict) else load_empirical_journal_stats(eff_jrn_path)
    g_bkt = emp.get("global") or _empty_bucket()
    global_total = int(g_bkt.get("total") or 0)

    bucket_weights = [
        (g_bkt, 0.50),
        ((emp.get("by_entry_mode") or {}).get(mode_u), 1.00),
        ((emp.get("by_timeframe") or {}).get(tf_key), 0.80),
        ((emp.get("by_score_tier") or {}).get(_score_tier_key(score)), 0.80),
        ((emp.get("by_trigger") or {}).get(trig_u) if trig_u and trig_u != "NONE" else None, 0.60),
    ]

    w_sum = 0.0
    n_sum = 0.0
    wt_sum = 0.0
    for bkt, wt in bucket_weights:
        if isinstance(bkt, dict) and int(bkt.get("total") or 0) > 0:
            w_sum += float(bkt["wins"]) * wt
            n_sum += float(bkt["total"]) * wt
            wt_sum += wt

    if wt_sum > 0.0 and n_sum > 0.0:
        emp_wr = w_sum / n_sum
        n_eff = min(float(global_total), n_sum / wt_sum) if global_total > 0 else (n_sum / wt_sum)
        w_eff = emp_wr * n_eff
    else:
        n_eff = 0.0
        w_eff = 0.0

    m0 = float(prob_cfg.get("PROBABILITY_PRIOR_STRENGTH", 12.0))
    alpha0 = p_prior * m0
    beta0 = (1.0 - p_prior) * m0

    p_win = min(0.90, max(0.05, (alpha0 + w_eff) / (alpha0 + beta0 + n_eff)))
    p_win = round(p_win, 4)
    p_low = compute_wilson_lower_bound(alpha0 + w_eff, alpha0 + beta0 + n_eff)

    # 3. Cost-Adjusted Expected Value (EV in R) & Break-Even Winrate
    ep = float(entry_price or 0.0)
    sl = float(sl_price or 0.0)
    tp = float(tp_price or 0.0)
    risk_dist = abs(ep - sl) if (ep > 0.0 and sl > 0.0) else 0.0
    if risk_dist > 0.0 and tp > 0.0:
        gross_rr = abs(tp - ep) / risk_dist
    else:
        gross_rr = max(0.0, float(actual_rr or 0.0))

    slip_pts = max(0.0, float(conf.get("SLIPPAGE_BUFFER_PRICE", 0.20)))
    comm_usd_per_lot = max(0.0, float(conf.get("COMMISSION_PER_LOT_USD_EST", 7.0)))
    comm_pts = comm_usd_per_lot / 100.0  # 1.00 USD/oz pada 1.0 lot XAUUSD = 100 USD -> konversi ke harga/oz
    total_cost_pts = max(0.0, float(spread or 0.0)) + slip_pts + comm_pts
    cost_r = (total_cost_pts / risk_dist) if risk_dist > 0.0 else 0.03
    cost_r = round(min(0.60, max(0.0, cost_r)), 4)

    net_rr = max(0.0, gross_rr - cost_r)
    p_be = min(0.99, (1.0 + cost_r) / (1.0 + gross_rr)) if gross_rr > 0.0 else 1.0
    ev_r = (p_win * gross_rr) - (1.0 - p_win) - cost_r
    ev_cons_r = (p_low * gross_rr) - (1.0 - p_low) - cost_r
    edge_pct = (p_win - p_be) * 100.0

    # 4. Kelly Advisory & Losing Streak Metrics
    kelly_frac = float(prob_cfg.get("PROBABILITY_KELLY_FRACTION", 0.25))
    max_risk_pct = float(conf.get("MAX_RISK_PER_TRADE_PERCENT", 2.5))
    full_kelly = max(0.0, ((p_win * net_rr - (1.0 - p_win)) / net_rr) * 100.0) if net_rr > 0.0 else 0.0
    q_kelly = min(max_risk_pct, full_kelly * kelly_frac)

    eff_risk_pct = float(risk_pct or 0.0)
    if eff_risk_pct <= 0.0:
        if mode_u == "EARLY_PENDING":
            eff_risk_pct = float(conf.get("RISK_EARLY_PENDING_PERCENT", 0.5))
        else:
            eff_risk_pct = float(conf.get("RISK_ADAPTIVE_PERCENT", 1.0))

    streak = compute_losing_streak_metrics(p_win, risk_pct_per_trade=eff_risk_pct)

    min_cal = max(5, int(prob_cfg.get("PROBABILITY_MIN_CALIBRATED_SAMPLES", 20)))
    is_calibrated = global_total >= min_cal
    if is_calibrated:
        conf_tier = "CALIBRATED"
    elif global_total >= 10:
        conf_tier = "MEDIUM"
    elif global_total >= 1:
        conf_tier = "LOW"
    else:
        conf_tier = "PRIOR_ONLY"

    min_ev_r = float(prob_cfg.get("PROBABILITY_MIN_EV_R", 0.0))
    ev_gate_blocked = bool(
        bool(prob_cfg.get("PROBABILITY_EV_GATE_ENABLED", False))
        and is_calibrated
        and (ev_r < min_ev_r - 1e-9)
    )
    ev_lot_cap_active = bool(
        bool(prob_cfg.get("PROBABILITY_EV_LOT_CAP_ENABLED", True))
        and is_calibrated
        and (ev_r <= 0.0)
    )

    out = {
        "available": True,
        "p_prior": p_prior,
        "p_win": p_win,
        "p_low": p_low,
        "p_breakeven": round(p_be, 4),
        "gross_rr": round(gross_rr, 2),
        "cost_r": cost_r,
        "net_rr": round(net_rr, 2),
        "ev_r": round(ev_r, 4),
        "ev_conservative_r": round(ev_cons_r, 4),
        "edge_pct": round(edge_pct, 2),
        "full_kelly_pct": round(full_kelly, 2),
        "quarter_kelly_pct": round(q_kelly, 2),
        "sample_size": global_total,
        "min_calibrated_samples": min_cal,
        "effective_samples": round(n_eff, 2),
        "confidence": conf_tier,
        "is_calibrated": is_calibrated,
        "ev_gate_blocked": ev_gate_blocked,
        "ev_lot_cap_active": ev_lot_cap_active,
        "streak_metrics": streak,
    }
    out["summary_text"] = format_probability_summary(out, detailed=False)
    return out
