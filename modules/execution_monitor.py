# -*- coding: utf-8 -*-
"""
modules/execution_monitor.py
Real-Time Execution Monitoring Engine, Mode Pantau Formatter, & CLI 'auto' Command Suite:
- Background daemon monitoring setiap 1 detik (configurable) yang berjalan independen dari
  rendering CLI dan analisis Gemini AI (Section 13).
- Rekonsiliasi otomatis saat startup & setelah reconnect MT5 (Section 20).
- Formatter panel eksekusi ringkas & faktual untuk Mode Pantau (Section 18).
- Handler lengkap seluruh CLI command 'auto ...' (Section 17).
"""
from __future__ import annotations

import math
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional

from modules.config import SYMBOL, get_auto_trading_config
from modules.execution_engine import MT5ExecutionEngine, is_scanner_owned_item
from modules.execution_journal import ExecutionJournal, get_execution_journal
from modules.execution_state import (
    ExecutionStateManager,
    REASON_DAILY_LOSS_LIMIT,
    REASON_MARKET_CLOSED,
    REASON_MAX_TRADES_PER_DAY,
    REASON_MT5_DISCONNECTED,
    REASON_PRICE_LEFT_ENTRY_RANGE,
    REASON_UNPROTECTED_POSITION_NO_SL,
    STATE_BLOCKED,
    STATE_COMPLETED,
    STATE_ENTRY_READY,
    STATE_ORDER_PLACED,
    STATE_POSITION_ACTIVE,
    get_execution_state_manager,
)
from modules.mt5_conn import MT5_IPC_LOCK, pastikan_mt5_aktif
from modules.order_manager import PendingOrderManager
from modules.position_manager import PositionManager
from modules.risk_manager import (
    compute_effective_risk_budget,
    evaluate_portfolio_risk_and_daily_limits,
    inspect_mt5_account_and_permissions,
)
from modules.trade_validator import select_candidate_zones, validate_trade_candidate
from modules.utils import _catat_error, format_wib_timestamp
from modules.zone_scanner import create_market_snapshot, evaluate_trade_decision, scan_xauusd_zones


class AutoExecutionMonitor:
    """
    Real-Time Monitoring & Auto-Execution Engine:
    - Update tick setiap MONITOR_INTERVAL_SECONDS (default 1s) tanpa membebani CPU.
    - Refresh struktur market penuh saat candle M5 baru terbentuk atau interval berkala.
    - Mengeksekusi setup segera ketika ENTRY_READY tercapai dalam mode yang diotorisasi.
    - Berhenti otomatis mengirim order baru saat MT5 terputus / market closed, lalu melakukan
      rekonsiliasi penuh saat koneksi pulih.
    """

    def __init__(
        self,
        mt5_api: Any = None,
        state_mgr: Optional[ExecutionStateManager] = None,
        journal: Optional[ExecutionJournal] = None,
        symbol: str = SYMBOL,
        cfg: Optional[Dict[str, Any]] = None,
        connect_fn: Optional[Callable[[], bool]] = None,
        notifier: Any = None,
    ):
        if mt5_api is None:
            import MetaTrader5 as _mt5_mod
            self.mt5 = _mt5_mod
        else:
            self.mt5 = mt5_api
        self._custom_cfg_provided: bool = cfg is not None
        self.cfg = dict(cfg) if cfg is not None else get_auto_trading_config()
        self.symbol = str(symbol or self.cfg.get("SYMBOL") or SYMBOL)
        self.state_mgr = state_mgr or get_execution_state_manager()
        self.journal = journal or get_execution_journal()
        self.engine = MT5ExecutionEngine(
            mt5_api=self.mt5, state_mgr=self.state_mgr, journal=self.journal, cfg=self.cfg, notifier=notifier
        )
        self.order_mgr = PendingOrderManager(
            exec_engine=self.engine, state_mgr=self.state_mgr, cfg=self.cfg
        )
        self.pos_mgr = PositionManager(
            exec_engine=self.engine, state_mgr=self.state_mgr, cfg=self.cfg
        )
        self.connect_fn = connect_fn or pastikan_mt5_aktif

        self._cycle_lock = threading.RLock()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._was_connected: bool = False
        self._startup_reconciled: bool = False
        self._cached_scan: Optional[Dict[str, Any]] = None
        self._cached_decision: Optional[Dict[str, Any]] = None
        self._cached_snr: Optional[Dict[str, Any]] = None
        self._cached_snapshot: Optional[Dict[str, Any]] = None
        self._last_structure_refresh_mono: float = 0.0
        self._last_m5_bucket: Optional[int] = None
        self._last_cycle_summary: Dict[str, Any] = {}

    # -------------------------------------------------------------------------
    # BACKGROUND THREAD LIFECYCLE
    # -------------------------------------------------------------------------
    def start_background(self) -> bool:
        if self._thread is not None and self._thread.is_alive():
            return True
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._background_loop,
            name="xauusd-auto-exec-monitor",
            daemon=True,
        )
        self._thread.start()
        return True

    def stop_background(self, timeout: float = 3.0) -> None:
        self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)
        self._thread = None

    @property
    def is_running(self) -> bool:
        return bool(self._thread is not None and self._thread.is_alive() and not self._stop_event.is_set())

    def _background_loop(self) -> None:
        interval = max(0.25, float(self.cfg.get("MONITOR_INTERVAL_SECONDS", 1.0)))
        while not self._stop_event.is_set():
            t0 = time.monotonic()
            try:
                mode_info = self.state_mgr.get_mode_info()
                # Jalankan siklus aktif apabila auto_trading ON atau masih ada posisi/order scanner aktif yang wajib dikawal
                pos_recs, ord_recs = self.state_mgr.get_active_scanner_records()
                should_tick = bool(
                    mode_info.get("auto_trading")
                    or mode_info.get("trading_mode") in ("DRY_RUN", "SEMI_AUTO", "FULL_AUTO")
                    or pos_recs
                    or ord_recs
                    or not self._startup_reconciled
                )
                if should_tick:
                    self.run_once()
            except Exception as exc:
                _catat_error("auto_execution_monitor_loop", exc)

            elapsed = time.monotonic() - t0
            wait_s = max(0.05, interval - elapsed)
            self._stop_event.wait(timeout=wait_s)

    # -------------------------------------------------------------------------
    # STARTUP & RECONNECT RECONCILIATION (SECTION 20)
    # -------------------------------------------------------------------------
    def _fetch_deals_for_reconciliation(self, tickets: Optional[List[int]] = None, days: int = 2) -> List[Any]:
        """Ambil history_deals untuk rekonsiliasi close/PnL per position_id + jendela waktu (dipanggil dalam MT5_IPC_LOCK)."""
        if not hasattr(self.mt5, "history_deals_get"):
            return []
        deals_map: Dict[Any, Any] = {}
        unresolved = False

        def _add_deals(seq: Any) -> int:
            added = 0
            for d in (seq or ()):
                dtkt = getattr(d, "ticket", None) if not isinstance(d, dict) else d.get("ticket")
                key = ("T", int(dtkt)) if dtkt not in (None, "", 0) else ("ID", id(d))
                if key not in deals_map:
                    deals_map[key] = d
                    added += 1
            return added

        for tkt in (tickets or []):
            t_int = int(tkt or 0)
            if t_int <= 0:
                continue
            try:
                got = list(self.mt5.history_deals_get(position=t_int) or ())
                if not got:
                    unresolved = True
                _add_deals(got)
            except TypeError:
                unresolved = True
            except Exception:
                unresolved = True

        if not tickets or unresolved:
            try:
                now_u = datetime.now(timezone.utc)
                _add_deals(self.mt5.history_deals_get(now_u - timedelta(days=days), now_u + timedelta(days=1)))
            except Exception:
                pass
        return list(deals_map.values())

    def reconcile_now(self) -> Dict[str, Any]:
        """Rekonsiliasi penuh posisi, order, histori deal, daily counter, dan proteksi SL."""
        magic = int(self.cfg.get("SCANNER_MAGIC_NUMBER", 20260991))
        acc_snap = inspect_mt5_account_and_permissions(
            mt5_api=self.mt5, symbol=self.symbol, state_mgr=self.state_mgr, cfg=self.cfg
        )
        if not acc_snap.get("connected"):
            self._was_connected = False
            return {"ok": False, "reason_code": REASON_MT5_DISCONNECTED, "account": acc_snap}

        active_tkts = sorted({
            int(r.get(k) or 0)
            for r in (self.state_mgr.state.get("setups") or {}).values()
            if isinstance(r, dict) and str(r.get("state") or "").upper() in (STATE_POSITION_ACTIVE, STATE_ORDER_PLACED)
            for k in ("position_ticket", "order_ticket")
            if int(r.get(k) or 0) > 0
        })

        with MT5_IPC_LOCK:
            positions = list(self.mt5.positions_get(symbol=self.symbol) or self.mt5.positions_get() or ())
            orders = list(self.mt5.orders_get(symbol=self.symbol) or self.mt5.orders_get() or ())
            deals = self._fetch_deals_for_reconciliation(tickets=active_tkts, days=2)

        recon = self.state_mgr.reconcile_with_mt5(
            positions=positions, orders=orders, history_deals=deals, magic_number=magic
        )
        # Catat ke jurnal jika terdapat transisi posisi yang tertutup saat offline/restart
        for tr in (recon.get("transitions") or []):
            if tr.get("to") == STATE_COMPLETED:
                sid_tr = str(tr.get("setup_id") or "")
                rec_tr = self.state_mgr.get_setup(sid_tr) or {"setup_id": sid_tr, "position_ticket": tr.get("ticket")}
                self.journal.record_trade_closed(
                    setup_rec=rec_tr,
                    realized_pnl=float(tr.get("pnl") or 0.0),
                    exit_reason=str(tr.get("exit_reason") or "CLOSED"),
                    account_mode=str(acc_snap.get("account_mode") or ""),
                    currency=str(acc_snap.get("currency") or ""),
                )

        # Verifikasi proteksi SL seluruh posisi scanner segera setelah reconnect/startup
        pos_audit = self.pos_mgr.audit_and_manage_positions(symbol=self.symbol)
        portfolio = evaluate_portfolio_risk_and_daily_limits(
            mt5_api=self.mt5, state_mgr=self.state_mgr, symbol=self.symbol, cfg=self.cfg
        )

        self._was_connected = True
        self._startup_reconciled = True
        return {
            "ok": True,
            "account": acc_snap,
            "reconciliation": recon,
            "position_audit": pos_audit,
            "portfolio": portfolio,
        }

    # -------------------------------------------------------------------------
    # SINGLE MONITORING & EXECUTION CYCLE
    # -------------------------------------------------------------------------
    def run_once(
        self,
        snapshot: Optional[Dict[str, Any]] = None,
        scan_result: Optional[Dict[str, Any]] = None,
        decision: Optional[Dict[str, Any]] = None,
        snr_result: Optional[Dict[str, Any]] = None,
        news_override: Optional[Dict[str, Any]] = None,
        force_structure_refresh: bool = False,
    ) -> Dict[str, Any]:
        """
        Jalankan 1 siklus monitoring real-time secara thread-safe:
        1. Cek koneksi MT5 & rekonsiliasi otomatis jika baru terhubung kembali.
        2. Kelola posisi aktif (verifikasi SL / emergency protection) & pending order (auto-cancel invalid).
        3. Refresh struktur market bila candle M5 berganti atau snapshot eksternal diberikan.
        4. Evaluasi kandidat zona terbaik dengan 7-layer validator.
        5. Jika ENTRY_READY & auto_trading aktif -> eksekusi sesuai mode trading!
        """
        with self._cycle_lock:
            if not getattr(self, "_custom_cfg_provided", False):
                self.cfg.update(get_auto_trading_config())
            mode_info = self.state_mgr.get_mode_info()
            trading_mode = str(mode_info.get("trading_mode") or "SCANNER_ONLY").upper()
            auto_enabled = bool(mode_info.get("auto_trading", False))

            # Pastikan koneksi MT5 hidup jika menggunakan live MT5
            if snapshot is None:
                try:
                    self.connect_fn()
                except Exception:
                    pass

            acc_snap = inspect_mt5_account_and_permissions(
                mt5_api=self.mt5,
                symbol=self.symbol,
                state_mgr=self.state_mgr,
                require_exec_permission=(auto_enabled and trading_mode in ("FULL_AUTO", "SEMI_AUTO")),
                trading_mode=trading_mode,
                cfg=self.cfg,
            )

            # Jika koneksi MT5 terputus -> hentikan eksekusi baru, jangan pakai tick lama!
            if not acc_snap.get("connected"):
                self._was_connected = False
                summary = {
                    "timestamp": format_wib_timestamp(default_now=True),
                    "connected": False,
                    "trading_mode": trading_mode,
                    "auto_trading": auto_enabled,
                    "state": STATE_BLOCKED,
                    "decision": STATE_BLOCKED,
                    "reason_code": REASON_MT5_DISCONNECTED,
                    "reason_text": acc_snap.get("reason_text") or "MT5 Disconnected — eksekusi baru dihentikan",
                    "account": acc_snap,
                    "pending_warning": "PERINGATAN: Pending order di server broker tetap aktif saat koneksi Python/MT5 terputus.",
                }
                self.state_mgr.record_last_decision(summary)
                self._last_cycle_summary = summary
                return summary

            # Jika baru tersambung (startup atau reconnect pasca-disconnect) -> rekonsiliasi penuh terlebih dahulu!
            if not self._was_connected or not self._startup_reconciled:
                self.reconcile_now()
            else:
                # Rekonsiliasi ringan posisi/order setiap siklus agar fill/close baru segera tercatat beserta PnL deal aktual
                with MT5_IPC_LOCK:
                    pos_l = list(self.mt5.positions_get(symbol=self.symbol) or ())
                    ord_l = list(self.mt5.orders_get(symbol=self.symbol) or ())
                live_pos_tkts = {int(getattr(p, "ticket", 0) or (p.get("ticket", 0) if isinstance(p, dict) else 0) or 0) for p in pos_l}
                live_ord_tkts = {int(getattr(o, "ticket", 0) or (o.get("ticket", 0) if isinstance(o, dict) else 0) or 0) for o in ord_l}
                missing_tkts: List[int] = []
                for _srec in (self.state_mgr.state.get("setups") or {}).values():
                    if not isinstance(_srec, dict):
                        continue
                    _sst = str(_srec.get("state") or "").upper()
                    _pt = int(_srec.get("position_ticket") or 0)
                    _ot = int(_srec.get("order_ticket") or 0)
                    if _sst == STATE_POSITION_ACTIVE:
                        _lk = _pt or _ot
                        if _lk > 0 and _lk not in live_pos_tkts:
                            missing_tkts.append(_lk)
                    elif _sst == STATE_ORDER_PLACED and _ot > 0 and _ot not in live_ord_tkts and _ot not in live_pos_tkts:
                        missing_tkts.append(_ot)
                deals_l: List[Any] = []
                if missing_tkts:
                    with MT5_IPC_LOCK:
                        deals_l = self._fetch_deals_for_reconciliation(tickets=missing_tkts, days=2)
                recon_step = self.state_mgr.reconcile_with_mt5(
                    pos_l, ord_l, history_deals=deals_l, magic_number=int(self.cfg.get("SCANNER_MAGIC_NUMBER", 20260991))
                )
                for tr in (recon_step.get("transitions") or []):
                    if tr.get("to") == STATE_COMPLETED:
                        sid_tr = str(tr.get("setup_id") or "")
                        rec_tr = self.state_mgr.get_setup(sid_tr) or {"setup_id": sid_tr, "position_ticket": tr.get("ticket")}
                        self.journal.record_trade_closed(
                            setup_rec=rec_tr,
                            realized_pnl=float(tr.get("pnl") or 0.0),
                            exit_reason=str(tr.get("exit_reason") or "CLOSED"),
                            account_mode=str(acc_snap.get("account_mode") or ""),
                            currency=str(acc_snap.get("currency") or ""),
                        )

            # Audit posisi scanner aktif (proteksi SL darurat, BEP/Trailing opsional)
            pos_audit = self.pos_mgr.audit_and_manage_positions(symbol=self.symbol)

            # Tentukan apakah struktur candle perlu di-refresh penuh atau cukup update live tick
            tick = acc_snap.get("tick")
            tick_ts = int(getattr(tick, "time", 0) or 0) if tick is not None else 0
            cur_m5_bucket = (tick_ts // 300) if tick_ts > 0 else None
            now_mono = time.monotonic()

            if snapshot is not None and scan_result is not None:
                eff_snap = snapshot
                eff_scan = scan_result
                eff_dec = decision if decision is not None else evaluate_trade_decision(snapshot=eff_snap, scan_result=eff_scan)
                eff_snr = snr_result if snr_result is not None else self._cached_snr
                self._cached_snapshot = eff_snap
                self._cached_scan = eff_scan
                self._cached_decision = eff_dec
                if snr_result is not None:
                    self._cached_snr = snr_result
                self._last_structure_refresh_mono = now_mono
                if cur_m5_bucket is not None:
                    self._last_m5_bucket = cur_m5_bucket
            else:
                need_full_refresh = (
                    force_structure_refresh
                    or self._cached_scan is None
                    or self._cached_snapshot is None
                    or (cur_m5_bucket is not None and cur_m5_bucket != self._last_m5_bucket)
                    or ((now_mono - self._last_structure_refresh_mono) >= 60.0)
                )
                if need_full_refresh:
                    eff_snap = create_market_snapshot(symbol=self.symbol, tick=tick)
                    eff_scan = scan_xauusd_zones(snapshot=eff_snap, symbol=self.symbol)
                    eff_dec = evaluate_trade_decision(snapshot=eff_snap, scan_result=eff_scan)
                    eff_snr = None
                    try:
                        from modules.snr import scan_snr as _run_snr_scan
                        _s_res, _s_dec, _ = _run_snr_scan(snapshot=eff_snap, live=False, detailed=False)
                        eff_snr = {"scan_result": _s_res, "decision": _s_dec}
                    except Exception:
                        eff_snr = None
                    self._cached_snapshot = eff_snap
                    self._cached_scan = eff_scan
                    self._cached_decision = eff_dec
                    self._cached_snr = eff_snr
                    self._last_structure_refresh_mono = now_mono
                    if cur_m5_bucket is not None:
                        self._last_m5_bucket = cur_m5_bucket
                    try:
                        from modules.mt5_chart_overlay import export_mt5_chart_overlay
                        export_mt5_chart_overlay(
                            scan_result=eff_scan, decision=eff_dec, snr_result=eff_snr,
                            symbol=self.symbol, mt5_api=self.mt5,
                        )
                    except Exception:
                        pass
                else:
                    # Update harga live pada snapshot cached tanpa memanggil ulang copy_rates berat
                    eff_snap = dict(self._cached_snapshot)
                    eff_scan = dict(self._cached_scan)
                    eff_dec = self._cached_decision
                    eff_snr = self._cached_snr
                    if tick is not None:
                        b_v = float(getattr(tick, "bid", 0.0) or 0.0)
                        a_v = float(getattr(tick, "ask", 0.0) or 0.0)
                        if b_v > 0 and a_v >= b_v:
                            m_v = round((b_v + a_v) / 2.0, 2)
                            sp_v = round(a_v - b_v, 3)
                            eff_snap.update({"bid": b_v, "ask": a_v, "mid": m_v, "current_price": m_v, "spread": sp_v, "tick_age": 0.0})
                            eff_scan.update({"bid": b_v, "ask": a_v, "mid": m_v, "current_price": m_v, "spread": sp_v})

            # Evaluasi kandidat zona terbaik (Hybrid SMC + SNR + Impulse Pullback) terlebih dahulu
            # agar seluruh zona aktif/dinamis ikut dikenali saat audit pending order (cegah cancel->re-place loop).
            candidates = select_candidate_zones(eff_scan, eff_dec, snr_result=eff_snr)
            # Stabilitas zona SNR: zona SNR hanya boleh dieksekusi setelah hadir terus-menerus >= N detik.
            # Zona yang baru muncul / sering berganti (flip fokus) tidak boleh langsung memicu order.
            import time as _tm
            _now_m = _tm.monotonic()
            _min_stable = float(self.cfg.get("SNR_ZONE_MIN_STABLE_SECONDS", 120.0))
            _seen = getattr(self, "_snr_zone_first_seen", None)
            if _seen is None:
                _seen = {}
                self._snr_zone_first_seen = _seen
            _present = {str(c.get("zone_id")) for c in candidates if str(c.get("source") or "").upper() == "SNR"}
            for _zid in list(_seen):
                if _zid not in _present:
                    del _seen[_zid]
            for _zid in _present:
                _seen.setdefault(_zid, _now_m)
            _locked_snr_Ids = set()
            for _srec in (self.state_mgr.state.get("setups") or {}).values():
                if isinstance(_srec, dict) and _srec.get("state") in (STATE_ORDER_PLACED, STATE_POSITION_ACTIVE):
                    _szid = str(_srec.get("zone_id") or "").strip()
                    if _szid:
                        _locked_snr_Ids.add(_szid)
            candidates = [
                c for c in candidates
                if str(c.get("source") or "").upper() != "SNR"
                or str(c.get("zone_id") or "") in _locked_snr_Ids
                or (_now_m - _seen.get(str(c.get("zone_id")), _now_m)) >= _min_stable
            ]
            impulse_info: Optional[Dict[str, Any]] = None
            if bool(self.cfg.get("AUTO_IMPULSE_DETECT_ENABLED", True)) and isinstance(eff_snap, dict) and isinstance(eff_snap.get("frames"), dict):
                try:
                    from modules.impulse_detector import detect_institutional_impulse
                    _imp_px = float(eff_snap.get("current_price") or (eff_scan or {}).get("current_price") or 0.0)
                    impulse_info = detect_institutional_impulse(
                        frames=eff_snap.get("frames"),
                        current_price=_imp_px,
                        server_time=eff_snap.get("server_time"),
                        news_state=news_override if isinstance(news_override, dict) else None,
                        gold_news_state={"status": "UNAVAILABLE", "articles": []} if news_override is not None else None,
                        cfg=self.cfg,
                        symbol=self.symbol,
                    )
                except Exception:
                    impulse_info = None
                if isinstance(impulse_info, dict) and impulse_info.get("detected") and bool(self.cfg.get("AUTO_IMPULSE_FOLLOW_ENABLED", True)):
                    _want_zt = "DEMAND" if str(impulse_info.get("direction") or "").upper() == "BUY" else "SUPPLY"
                    candidates = (
                        [c for c in candidates if str(c.get("zone_type") or "").upper() == _want_zt]
                        + [c for c in candidates if str(c.get("zone_type") or "").upper() != _want_zt]
                    )
                    _pb_z = impulse_info.get("pullback_zone")
                    if isinstance(_pb_z, dict):
                        _pb_id = str(_pb_z.get("zone_id") or "")
                        _pb_lo = float(_pb_z.get("price_low") or 0.0)
                        _pb_hi = float(_pb_z.get("price_high") or 0.0)
                        _pb_mid = (_pb_lo + _pb_hi) / 2.0
                        _pb_tol = max(1.0, 0.5 * (_pb_hi - _pb_lo))
                        _dup_pb = any(
                            str(c.get("zone_id") or "") == _pb_id
                            or (
                                str(c.get("zone_type") or "").upper() == _want_zt
                                and abs(((float(c.get("price_low") or c.get("low") or 0.0) + float(c.get("price_high") or c.get("high") or 0.0)) / 2.0) - _pb_mid) <= _pb_tol
                            )
                            for c in candidates
                        )
                        if not _dup_pb:
                            candidates = [_pb_z] + candidates

            # Audit pending order scanner terhadap struktur terbaru, kandidat dinamis, & news blackout
            ord_audit = self.order_mgr.audit_and_manage_pending_orders(
                snapshot=eff_snap,
                scan_result=eff_scan,
                news_override=news_override,
                symbol=self.symbol,
                snr_result=eff_snr,
                extra_zones=candidates,
            )

            focus_tp = eff_dec.get("best_trade_plan") if isinstance(eff_dec, dict) and isinstance(eff_dec.get("best_trade_plan"), dict) else None
            focus_zid = str(focus_tp.get("zone_id") or "").strip() if focus_tp else ""
            focus_dir = str(focus_tp.get("direction") or "").strip().upper() if focus_tp else ""

            max_cands = max(12, int(self.cfg.get("MAX_CANDIDATE_ZONES_PER_CYCLE", 24) or 24))
            eval_candidates = list(candidates[:max_cands])
            if focus_zid and focus_zid not in {str(c.get("zone_id") or "").strip() for c in eval_candidates}:
                focus_cand = next((c for c in candidates[max_cands:] if str(c.get("zone_id") or "").strip() == focus_zid), None)
                if focus_cand is not None:
                    if len(eval_candidates) < max_cands:
                        eval_candidates.append(focus_cand)
                    else:
                        eval_candidates[-1] = focus_cand

            best_eval: Optional[Dict[str, Any]] = None
            evaluated_list: List[Dict[str, Any]] = []
            ready_market_eval: Optional[Dict[str, Any]] = None
            ready_pending_candidates: List[tuple] = []

            for cand_z in eval_candidates:
                val_res = validate_trade_candidate(
                    zone_in=cand_z,
                    mt5_api=self.mt5,
                    state_mgr=self.state_mgr,
                    snapshot=eff_snap,
                    scan_result=eff_scan,
                    decision=eff_dec,
                    trading_mode=trading_mode,
                    news_override=news_override,
                    cfg=self.cfg,
                )
                evaluated_list.append(val_res)
                if val_res.get("state") in ("INVALIDATED", "EXPIRED") or val_res.get("reason_code") == REASON_PRICE_LEFT_ENTRY_RANGE:
                    # Release locked plan lama pada state_mgr agar tidak menghalangi pencarian kandidat pengganti
                    self.state_mgr.update_setup_state(
                        str(val_res["setup_id"]),
                        state=str(val_res["state"] if val_res["state"] in ("INVALIDATED", "EXPIRED") else "EXPIRED"),
                        reason_code=str(val_res["reason_code"]),
                        reason_text=str(val_res["reason_text"]),
                        zone_id=str(val_res["zone_id"]),
                    )
                if val_res.get("can_execute") and val_res.get("state") == STATE_ENTRY_READY:
                    if str(val_res.get("entry_mode") or "").upper() == "EARLY_PENDING":
                        ready_pending_candidates.append((cand_z, val_res))
                    elif ready_market_eval is None:
                        ready_market_eval = val_res
                        break

            if ready_market_eval is not None:
                best_eval = ready_market_eval
            elif ready_pending_candidates:
                if focus_zid:
                    def _rp_sort_key(item: tuple) -> tuple:
                        _ev = item[1]
                        _z = _ev.get("zone") or {}
                        _htf_strong = bool(_ev.get("strong_zone_validated") and ("H4" in str(_z.get("timeframe") or "").upper()) and ("H1" in str(_z.get("timeframe") or "").upper()))
                        return (
                            0 if _htf_strong else 1,
                            0 if str(_ev.get("zone_id") or "").strip() == focus_zid else 1,
                            0 if (focus_dir in ("BUY", "SELL") and str((_ev.get("trade_plan") or {}).get("direction") or "").upper() == focus_dir) else 1,
                            -float(_z.get("score") or 0.0),
                        )
                    ready_pending_candidates.sort(key=_rp_sort_key)
                best_eval = ready_pending_candidates[0][1]
            elif evaluated_list:
                # Prioritaskan kandidat pengganti yang masih aktif/valid dibanding zona invalid/missed, selaraskan dengan fokus Trade Plan bila setara
                state_rank = {
                    STATE_POSITION_ACTIVE: 0,
                    STATE_ORDER_PLACED: 1,
                    "WAIT_TRIGGER": 2,
                    "ZONE_TOUCHED": 3,
                    "APPROACHING": 4,
                    "RADAR": 5,
                    STATE_BLOCKED: 6,
                    "EXPIRED": 8,
                    "INVALIDATED": 9,
                }
                evaluated_list.sort(
                    key=lambda r: (
                        7 if str(r.get("reason_code") or "") == "ZONE_TOO_FAR" else state_rank.get(str(r.get("state")), 9),
                        0 if (focus_zid and str(r.get("zone_id") or "").strip() == focus_zid) else 1,
                        0 if (focus_dir in ("BUY", "SELL") and str((r.get("trade_plan") or {}).get("direction") or "").upper() == focus_dir) else 1,
                        -float((r.get("zone") or {}).get("score") or 0.0),
                    )
                )
                best_eval = evaluated_list[0]

            def _sync_eval_to_state(ev_item: Dict[str, Any]) -> None:
                sid_i = str(ev_item["setup_id"])
                cur_rec_i = self.state_mgr.get_setup(sid_i)
                if not (isinstance(cur_rec_i, dict) and cur_rec_i.get("state") in (STATE_ORDER_PLACED, STATE_POSITION_ACTIVE)):
                    self.state_mgr.update_setup_state(
                        sid_i,
                        state=str(ev_item["state"]),
                        reason_code=str(ev_item["reason_code"]),
                        reason_text=str(ev_item["reason_text"]),
                        zone_id=str(ev_item["zone_id"]),
                        symbol=self.symbol,
                        direction=str((ev_item.get("trade_plan") or {}).get("direction") or ""),
                        entry_mode=str(ev_item.get("entry_mode") or ""),
                        sub_mode=str(ev_item.get("sub_mode") or (ev_item.get("trade_plan") or {}).get("sub_mode") or ""),
                        planned_entry=float((ev_item.get("trade_plan") or {}).get("entry") or 0.0),
                        sl=float((ev_item.get("trade_plan") or {}).get("sl") or 0.0),
                        tp=float((ev_item.get("trade_plan") or {}).get("tp") or 0.0),
                        target_lot=float(ev_item.get("target_lot") or 0.0),
                        final_lot=float(ev_item.get("final_lot") or 0.0),
                        zone_score=float((ev_item.get("zone") or {}).get("score") or 0.0),
                        zone_grade=str((ev_item.get("zone") or {}).get("grade") or ""),
                        zone_quality=str(ev_item.get("zone_quality") or ""),
                        zone_timeframe=str((ev_item.get("zone") or {}).get("timeframe") or ""),
                        trigger_name=str((ev_item.get("triggers") or {}).get("primary_trigger") or ""),
                        extra={
                            "zone_low": float((ev_item.get("zone") or {}).get("price_low") or (ev_item.get("trade_plan") or {}).get("zone_low") or 0.0),
                            "zone_high": float((ev_item.get("zone") or {}).get("price_high") or (ev_item.get("trade_plan") or {}).get("zone_high") or 0.0),
                            **({"is_scale_in": True} if ev_item.get("is_scale_in") else {}),
                        },
                    )

            def _apply_exec_outcome(ev_item: Dict[str, Any], out_res: Dict[str, Any]) -> None:
                ev_item["execution_result"] = out_res
                if out_res.get("executed"):
                    ev_item["execution_status"] = out_res.get("state", STATE_POSITION_ACTIVE)
                    ev_item["state"] = out_res.get("state", STATE_POSITION_ACTIVE)
                elif out_res.get("simulated"):
                    ev_item["execution_status"] = out_res.get("execution_status", "DRY_RUN_SIMULATED")
                elif out_res.get("queued_for_approval"):
                    ev_item["execution_status"] = "AWAITING_USER_APPROVAL"
                else:
                    ev_item["execution_status"] = out_res.get("state", STATE_BLOCKED)
                    ev_item["decision"] = STATE_BLOCKED
                    ev_item["reason_code"] = out_res.get("reason_code", ev_item["reason_code"])
                    ev_item["reason_text"] = out_res.get("reason_text", ev_item["reason_text"])

            execution_outcome = None
            extra_pending_outcomes: List[Dict[str, Any]] = []
            if best_eval is not None:
                _sync_eval_to_state(best_eval)

                # Catat missed entry ke jurnal bila harga meninggalkan zona
                log_blocked_pref = bool(self.cfg.get("JOURNAL_LOG_BLOCKED_EVENTS", False))
                if best_eval.get("reason_code") == REASON_PRICE_LEFT_ENTRY_RANGE:
                    self.journal.record_execution_event(
                        event_type="MISSED_ENTRY",
                        validation_result=best_eval,
                        trading_mode=trading_mode,
                        decision_reason=REASON_PRICE_LEFT_ENTRY_RANGE,
                    )
                elif log_blocked_pref and best_eval.get("state") == STATE_BLOCKED and best_eval.get("reason_code") not in (REASON_MARKET_CLOSED, "DUPLICATE_SETUP"):
                    self.journal.record_execution_event(
                        event_type="BLOCKED",
                        validation_result=best_eval,
                        trading_mode=trading_mode,
                        decision_reason=str(best_eval.get("reason_code") or ""),
                    )

                # EKSEKUSI OTOMATIS APABILA ENTRY_READY DAN AUTO_TRADING AKTIF!
                if best_eval.get("can_execute") and best_eval.get("state") == STATE_ENTRY_READY:
                    if auto_enabled and trading_mode in ("FULL_AUTO", "DRY_RUN", "SEMI_AUTO"):
                        execution_outcome = self.engine.execute_validated_setup(best_eval, trading_mode=trading_mode)
                        _apply_exec_outcome(best_eval, execution_outcome)

                        # Pasang juga pending order limit untuk seluruh zona valid lainnya bila tidak ada market entry
                        if ready_market_eval is None and len(ready_pending_candidates) > 1:
                            for idx_p, (cand_p, _) in enumerate(ready_pending_candidates[1:], start=1):
                                fresh_p = validate_trade_candidate(
                                    zone_in=cand_p,
                                    mt5_api=self.mt5,
                                    state_mgr=self.state_mgr,
                                    snapshot=eff_snap,
                                    scan_result=eff_scan,
                                    decision=eff_dec,
                                    trading_mode=trading_mode,
                                    news_override=news_override,
                                    cfg=self.cfg,
                                )
                                if fresh_p.get("can_execute") and fresh_p.get("state") == STATE_ENTRY_READY:
                                    _sync_eval_to_state(fresh_p)
                                    out_p = self.engine.execute_validated_setup(fresh_p, trading_mode=trading_mode)
                                    _apply_exec_outcome(fresh_p, out_p)
                                    extra_pending_outcomes.append(out_p)
                    else:
                        best_eval["execution_status"] = "AUTO_TRADING_DISABLED"

            port_snap: Optional[Dict[str, Any]] = (
                best_eval.get("portfolio_risk")
                if isinstance(best_eval, dict) and isinstance(best_eval.get("portfolio_risk"), dict) and best_eval.get("portfolio_risk")
                else None
            )
            if port_snap is None:
                try:
                    port_snap = evaluate_portfolio_risk_and_daily_limits(
                        mt5_api=self.mt5,
                        state_mgr=self.state_mgr,
                        symbol=self.symbol,
                        cfg=self.cfg,
                    )
                except Exception:
                    port_snap = None
            portfolio_blocker = _extract_portfolio_blocker(port_snap, self.cfg)

            cycle_summary = {
                "timestamp": format_wib_timestamp(default_now=True),
                "connected": True,
                "market_open": bool(acc_snap.get("market_open")),
                "trading_mode": trading_mode,
                "auto_trading": auto_enabled,
                "account": acc_snap,
                "portfolio_risk": port_snap,
                "portfolio_blocker": portfolio_blocker,
                "best_evaluation": best_eval,
                "execution_outcome": execution_outcome,
                "extra_pending_outcomes": extra_pending_outcomes,
                "position_audit": pos_audit,
                "order_audit": ord_audit,
                "impulse_orderflow": impulse_info,
                "premarket_plan": (eff_dec.get("best_trade_plan") if isinstance(eff_dec, dict) else None) if not acc_snap.get("market_open") else None,
            }
            self.state_mgr.record_last_decision({
                "timestamp": cycle_summary["timestamp"],
                "trading_mode": trading_mode,
                "auto_trading": auto_enabled,
                "setup_id": (best_eval or {}).get("setup_id", ""),
                "zone_id": (best_eval or {}).get("zone_id", ""),
                "decision": (best_eval or {}).get("decision", "NO_SETUP"),
                "execution_status": (best_eval or {}).get("execution_status", "IDLE"),
                "reason_code": (best_eval or {}).get("reason_code", ""),
                "reason_text": (best_eval or {}).get("reason_text", ""),
                "target_lot": (best_eval or {}).get("target_lot", 0.0),
                "final_lot": (best_eval or {}).get("final_lot", 0.0),
            })
            self._last_cycle_summary = cycle_summary
            return cycle_summary


def _extract_portfolio_blocker(
    portfolio_risk: Optional[Dict[str, Any]],
    cfg: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, str]]:
    """Ekstrak blocker portofolio/harian tertinggi agar tampil jelas di AUTO EXEC meski kandidat masih RADAR."""
    if not isinstance(portfolio_risk, dict) or not portfolio_risk:
        return None
    conf = cfg if isinstance(cfg, dict) else {}
    ignore_manual = bool(conf.get("IGNORE_MANUAL_POSITIONS_IN_AUTO_RISK", portfolio_risk.get("ignore_manual_positions", False)))
    if (portfolio_risk.get("scanner_without_sl_tickets") or []) or ((not ignore_manual) and int(portfolio_risk.get("unbounded_manual_count") or 0) > 0):
        return {"code": REASON_UNPROTECTED_POSITION_NO_SL, "text": "Posisi aktif tanpa SL"}
    if portfolio_risk.get("daily_loss_limit_reached"):
        return {
            "code": REASON_DAILY_LOSS_LIMIT,
            "text": f"Loss {float(portfolio_risk.get('daily_loss_pct') or 0.0):.2f}%/{float(conf.get('MAX_DAILY_LOSS_PERCENT', 2.0)):.1f}%",
        }
    if portfolio_risk.get("max_trades_reached"):
        return {
            "code": REASON_MAX_TRADES_PER_DAY,
            "text": f"Trades {int(portfolio_risk.get('trades_today') or 0)}/{int(conf.get('MAX_TRADES_PER_DAY', 3))}",
        }
    return None


# =============================================================================
# FORMATTER TAMPILAN EKSEKUSI MODE PANTAU (SECTION 18)
# =============================================================================
def format_adaptive_execution_panel(
    cycle_summary: Optional[Dict[str, Any]],
    state_mgr: Optional[ExecutionStateManager] = None,
) -> str:
    """
    Format ringkas & akurat status Adaptive Auto Trading untuk Mode Pantau (Section 18).
    Seluruh angka berasal dari hasil analisis Python, risk manager, dan respons aktual MT5.
    """
    sm = state_mgr or get_execution_state_manager()
    mode_info = sm.get_mode_info()
    cyc = cycle_summary or {}
    acc = cyc.get("account") or {}
    ev = cyc.get("best_evaluation") or {}

    acc_mode = str(acc.get("account_mode") or mode_info.get("authorized_account", {}).get("account_mode") or "UNKNOWN")
    currency = str(acc.get("currency") or mode_info.get("authorized_account", {}).get("currency") or "N/A")
    auto_on = bool(cyc.get("auto_trading", mode_info.get("auto_trading", False)))
    t_mode = str(cyc.get("trading_mode") or mode_info.get("trading_mode") or "SCANNER_ONLY")
    mt5_stat = "CONNECTED" if cyc.get("connected") else "DISCONNECTED"
    if cyc.get("connected") and not cyc.get("market_open", True):
        mt5_stat = "CONNECTED (MARKET CLOSED)"

    auto_lbl = f"ENABLED ({t_mode})" if auto_on else f"DISABLED ({t_mode})"

    lines = [
        "=" * 52,
        "       XAUUSD SMC ADAPTIVE AUTO TRADING",
        "=" * 52,
        f"ACCOUNT MODE : {acc_mode}",
        f"CURRENCY     : {currency}",
        f"AUTO TRADING : {auto_lbl}",
        f"MT5 STATUS   : {mt5_stat}",
    ]
    pb = cyc.get("portfolio_blocker") if isinstance(cyc.get("portfolio_blocker"), dict) else None
    if pb and pb.get("code"):
        pb_txt = f" ({pb.get('text')})" if pb.get("text") else ""
        lines.append(f"PORTFOLIO    : BLOCKED [{pb['code']}]{pb_txt}")
    _imp_panel = cyc.get("impulse_orderflow") if isinstance(cyc.get("impulse_orderflow"), dict) else None
    if isinstance(_imp_panel, dict) and _imp_panel.get("detected") and _imp_panel.get("summary_text"):
        lines.append(f"IMPULSE FLOW : {_imp_panel['summary_text']}")

    if not ev:
        lines.extend([
            "",
            "DECISION     : WAIT",
            "REASON       : NO_QUALIFIED_ZONE_CANDIDATE",
            "NEXT ACTION  : Terus memindai SMC & SNR secara otomatis untuk mencari kandidat zona valid berikutnya",
            "=" * 52,
        ])
        return "\n".join(lines)

    bias = ev.get("market_bias") or {}
    plan = ev.get("trade_plan") or {}
    zone = ev.get("zone") or {}
    touch = ev.get("touch") or {}
    trigs = ev.get("triggers") or {}
    exec_res = ev.get("execution_result") or cyc.get("execution_outcome") or {}

    live_px = float(ev.get("live_price") or 0.0)
    z_tf = str(zone.get("timeframe") or plan.get("zone_timeframe") or "").replace("+", " + ")
    z_type_raw = str(zone.get("zone_type") or "")
    z_status = "INVALIDATED" if ev.get("state") == "INVALIDATED" else ("EXPIRED" if ev.get("state") == "EXPIRED" else "ACTIVE")
    z_score = float(zone.get("score") or plan.get("zone_score") or 0.0)
    z_grade = str(zone.get("grade") or plan.get("zone_grade") or "-")

    lines.extend([
        "",
        f"LIVE PRICE   : {live_px:.2f}",
        f"DIRECTION    : {plan.get('direction', '-')}",
        "",
        f"H4           : {bias.get('H4', '-')}",
        f"H1           : {bias.get('H1', '-')}",
        f"M30          : {bias.get('M30', '-')}",
        f"M5           : {bias.get('M5', '-')}",
        f"SESSION/AMD  : {bias.get('SESSION_AMD', '-')}",
        f"ORDERFLOW    : {bias.get('ORDERFLOW', '-')}",
        f"PROB / EV    : {bias.get('PROBABILITY', '-')}",
        "",
        f"ZONE TYPE    : {z_tf} {z_type_raw}".strip(),
        f"ZONE STATUS  : {z_status}",
        f"ZONE QUALITY : {ev.get('zone_quality', '-')}",
        f"ZONE SCORE   : {z_grade} / {z_score:.0f}",
        f"ZONE TOUCH   : {str(bool(touch.get('touched'))).upper()}",
        "",
        f"ENTRY MODE   : {str(ev.get('entry_mode', 'ADAPTIVE')).replace('_ENTRY', '')}",
        f"TRIGGER      : {trigs.get('primary_trigger', 'NONE')}",
        f"CHoCH        : {trigs.get('choch_status', 'NOT CONFIRMED')}",
        f"CISD         : {trigs.get('cisd_status', 'NOT CONFIRMED')}",
        "",
        f"ENTRY        : {float(plan.get('entry') or 0.0):.2f}",
        f"STRUCT INV   : {float(plan.get('invalidation_price') or zone.get('invalidation_price') or 0.0):.2f}",
        f"SL           : {float(plan.get('sl') or 0.0):.2f}",
        f"TP           : {float(plan.get('tp') or 0.0):.2f}",
        f"RR           : 1:{float(ev.get('actual_rr') or plan.get('planned_rr') or 0.0):.2f}",
        "",
        f"TARGET LOT   : {float(ev.get('target_lot') or 0.0):.2f}",
        f"FINAL LOT    : {float(ev.get('final_lot') or 0.0):.2f}",
        f"LOT REASON   : {ev.get('lot_reason', '-')}",
        "",
        f"RISK CHECK   : {ev.get('risk_check', '-')}",
        f"VALIDATION   : {ev.get('validation', '-')}",
        f"DECISION     : {ev.get('decision', '-')}",
        f"EXECUTION    : {ev.get('execution_status', '-')}",
    ])

    if ev.get("decision") != STATE_ENTRY_READY and ev.get("reason_code") and ev.get("reason_code") != "OK":
        lines.append(f"REASON       : {ev.get('reason_code')} ({ev.get('reason_text', '')})")
    if exec_res.get("retcode") is not None and not exec_res.get("simulated"):
        lines.append(f"MT5 RETCODE  : {exec_res.get('retcode')} (attempts={exec_res.get('attempts', 1)})")
    if ev.get("next_action"):
        lines.append(f"NEXT ACTION  : {ev.get('next_action')}")

    # Tampilkan detail tiket broker HANYA apabila benar-benar dikonfirmasi broker (bukan simulasi!)
    setup_rec = sm.get_setup(str(ev.get("setup_id") or "")) or {}
    if exec_res.get("executed") and not exec_res.get("simulated"):
        tkt_disp = exec_res.get("position_ticket") or exec_res.get("order_ticket")
        lines.extend([
            "-" * 52,
            f"ORDER TICKET : {tkt_disp}",
            f"ACTUAL ENTRY : {float(exec_res.get('actual_entry') or 0.0):.2f}",
            f"ACTUAL LOT   : {float(exec_res.get('actual_lot') or 0.0):.2f}",
            f"ACTUAL SL    : {float(exec_res.get('actual_sl') or 0.0):.2f}",
            f"ACTUAL TP    : {float(exec_res.get('actual_tp') or 0.0):.2f}",
        ])
    elif setup_rec.get("state") in (STATE_POSITION_ACTIVE, STATE_ORDER_PLACED):
        tkt_disp = setup_rec.get("position_ticket") or setup_rec.get("order_ticket")
        lines.extend([
            "-" * 52,
            f"ORDER TICKET : {tkt_disp}",
            f"ACTUAL ENTRY : {float(setup_rec.get('actual_entry') or setup_rec.get('planned_entry') or 0.0):.2f}",
            f"ACTUAL LOT   : {float(setup_rec.get('actual_lot') or setup_rec.get('final_lot') or 0.0):.2f}",
            f"ACTUAL SL    : {float(setup_rec.get('sl') or 0.0):.2f}",
            f"ACTUAL TP    : {float(setup_rec.get('tp') or 0.0):.2f}",
        ])

    lines.append("=" * 52)
    return "\n".join(lines)


# =============================================================================
# SINGLETON MONITOR & CLI 'auto ...' COMMAND HANDLER (SECTION 17)
# =============================================================================
_GLOBAL_AUTO_MONITOR_LOCK = threading.Lock()
_GLOBAL_AUTO_MONITOR: Optional[AutoExecutionMonitor] = None


def get_auto_execution_monitor() -> AutoExecutionMonitor:
    global _GLOBAL_AUTO_MONITOR
    with _GLOBAL_AUTO_MONITOR_LOCK:
        if _GLOBAL_AUTO_MONITOR is None:
            _GLOBAL_AUTO_MONITOR = AutoExecutionMonitor()
        return _GLOBAL_AUTO_MONITOR


def handle_auto_cli_command(
    raw_cmd: str,
    input_fn: Optional[Callable[[str], str]] = input,
    monitor: Optional[AutoExecutionMonitor] = None,
) -> Dict[str, Any]:
    """
    Handler terpusat untuk seluruh command CLI `auto ...` (Section 17):
    - auto status
    - auto on
    - auto off
    - auto real
    - auto loose off
    - auto loose on
    - auto demo
    - auto dryrun
    - auto semi (serta auto approve / auto reject)
    - auto positions
    - auto orders
    - auto journal
    - auto risk
    - auto emergency (serta auto emergency close)
    """
    mon = monitor or get_auto_execution_monitor()
    if not getattr(mon, "_custom_cfg_provided", False):
        mon.cfg.update(get_auto_trading_config())
    sm = mon.state_mgr
    conf = mon.cfg
    tokens = str(raw_cmd or "").strip().split()
    sub = tokens[1].lower() if len(tokens) > 1 else "status"
    arg2 = tokens[2].lower() if len(tokens) > 2 else ""

    try:
        mon.connect_fn()
    except Exception:
        pass

    acc = inspect_mt5_account_and_permissions(mt5_api=mon.mt5, symbol=mon.symbol, state_mgr=sm, cfg=conf)
    cur = acc.get("currency") or "UNIT"

    # 1. AUTO STATUS
    if sub == "status":
        cyc = mon.run_once()
        panel = format_adaptive_execution_panel(cyc, state_mgr=sm)
        approvals = sm.get_pending_approvals()
        extra = ""
        if approvals:
            extra = f"\n[SEMI_AUTO QUEUE]: {len(approvals)} setup menunggu persetujuan ('auto approve' / 'auto reject')."
        return {"ok": True, "subcommand": "status", "output": panel + extra, "cycle": cyc}

    # 2. AUTO REAL (Aktivasi FULL_AUTO eksplisit pada akun REAL IDC/USD dengan konfirmasi user!)
    if sub == "real":
        if not acc.get("connected"):
            return {"ok": False, "subcommand": "real", "output": f"[BLOCKED] MT5 tidak terhubung: {acc.get('reason_text')}"}
        if acc.get("account_mode") != "REAL":
            return {
                "ok": False,
                "subcommand": "real",
                "output": f"[BLOCKED] Akun yang sedang login bukan akun REAL (terdeteksi: {acc.get('account_mode')} #{acc.get('login')}). Gunakan 'auto demo' untuk akun demo.",
            }
        if not acc.get("algo_allowed"):
            return {
                "ok": False,
                "subcommand": "real",
                "output": "[BLOCKED] Algorithmic Trading / External Python API masih NONAKTIF di terminal MT5. Aktifkan tombol 'Algo Trading' di MT5 terlebih dahulu.",
            }

        summary_lines = [
            "=" * 64,
            "⚠️  KONFIRMASI AKTIVASI FULL_AUTO — REAL ACCOUNT MT5",
            "=" * 64,
            f"Account Login     : {acc.get('login')}",
            f"Server            : {acc.get('server')}",
            f"Account Mode      : {acc.get('account_mode')}",
            f"Account Currency  : {cur}",
            f"Balance           : {acc.get('balance', 0.0):,.2f} {cur}",
            f"Equity            : {acc.get('equity', 0.0):,.2f} {cur}",
            f"Free Margin       : {acc.get('free_margin', 0.0):,.2f} {cur}",
            f"Maximum Lot       : {conf.get('MAX_LOT', 0.05):.2f} lot",
            *(
                [
                    f"Lot 0.01 TP Rule  : Fixed {float(conf.get('REAL_LOT_001_FIXED_TP_PIPS', 110.0)):g} pips "
                    f"({float(conf.get('REAL_LOT_001_FIXED_TP_PIPS', 110.0)) * 0.10:.2f} USD) | Min RR 1:{float(conf.get('MIN_RR', 1.5)):.2f}"
                ]
                if conf.get("REAL_LOT_001_FIXED_TP_ENABLED", True)
                else []
            ),
            *(
                [
                    f"80+ 2-Stage Entry : Stage-1 Limit {conf.get('EARLY_PENDING_MAX_LOT', 0.01):.2f} -> "
                    f"Stage-2 Confirm M5 (+{conf.get('LOT_MEDIUM', 0.02):.2f} / +{conf.get('LOT_STRONG', 0.03):.2f} lot)"
                ]
                if conf.get("SCALE_IN_80PLUS_ENABLED", True)
                else []
            ),
            f"Risk per Trade    : Adaptive {conf.get('RISK_ADAPTIVE_PERCENT', 0.50):.2f}% | Early Pending {conf.get('RISK_EARLY_PENDING_PERCENT', 0.25):.2f}% (Abs Max {conf.get('MAX_RISK_PER_TRADE_PERCENT', 1.0):.2f}%)",
            f"Daily Loss Limit  : {conf.get('MAX_DAILY_LOSS_PERCENT', 2.0):.2f}%",
            f"Maximum Exposure  : {conf.get('MAX_TOTAL_EXPOSURE_PERCENT', 1.0):.2f}%",
            "=" * 64,
            "PERINGATAN: Sistem akan mengirim order LIVE secara otomatis pada akun REAL di atas",
            "ketika seluruh validasi ketat terpenuhi. Jangan pernah membagikan password akun Anda.",
        ]
        header_txt = "\n".join(summary_lines)
        if input_fn is None:
            return {"ok": False, "subcommand": "real", "output": header_txt + "\n[DIBATALKAN] Konfirmasi interaktif diperlukan."}

        print(header_txt)
        ans = str(input_fn("Ketik 'YES' atau 'KONFIRMASI REAL' untuk mengaktifkan FULL_AUTO REAL: ") or "").strip().upper()
        if ans not in ("YES", "KONFIRMASI REAL"):
            return {"ok": False, "subcommand": "real", "output": "[DIBATALKAN] Aktivasi FULL_AUTO pada akun REAL dibatalkan oleh user."}

        sm.authorize_account(
            login=int(acc["login"]),
            server=str(acc.get("server") or ""),
            currency=cur,
            account_mode="REAL",
            real_confirmed=True,
            balance=float(acc.get("balance") or 0.0),
            equity=float(acc.get("equity") or 0.0),
        )
        sm.set_trading_mode("FULL_AUTO", auto_trading=True, clear_emergency=True)
        mon.reconcile_now()
        mon.start_background()
        return {
            "ok": True,
            "subcommand": "real",
            "output": f"[AKTIF] FULL_AUTO pada akun REAL #{acc.get('login')} ({cur}) berhasil diotorisasi dan background monitor aktif.",
        }

    # 3. AUTO DEMO
    if sub == "demo":
        if not acc.get("connected"):
            return {"ok": False, "subcommand": "demo", "output": f"[BLOCKED] MT5 tidak terhubung: {acc.get('reason_text')}"}
        if acc.get("account_mode") == "REAL":
            return {
                "ok": False,
                "subcommand": "demo",
                "output": f"[BLOCKED] Akun yang sedang login adalah akun REAL (#{acc.get('login')}). Gunakan 'auto real' atau 'auto dryrun'.",
            }
        if not acc.get("algo_allowed"):
            return {"ok": False, "subcommand": "demo", "output": "[BLOCKED] Algo Trading belum diaktifkan di terminal MT5."}
        sm.authorize_account(
            login=int(acc["login"]),
            server=str(acc.get("server") or ""),
            currency=cur,
            account_mode=str(acc.get("account_mode") or "DEMO"),
            real_confirmed=False,
            balance=float(acc.get("balance") or 0.0),
            equity=float(acc.get("equity") or 0.0),
        )
        sm.set_trading_mode("FULL_AUTO", auto_trading=True, clear_emergency=True)
        mon.reconcile_now()
        mon.start_background()
        return {
            "ok": True,
            "subcommand": "demo",
            "output": f"[AKTIF] FULL_AUTO pada akun DEMO #{acc.get('login')} ({cur}) aktif.",
        }

    # 4. AUTO DRYRUN
    if sub in ("dryrun", "dry", "dry_run"):
        if acc.get("connected") and acc.get("login") is not None:
            sm.authorize_account(
                login=int(acc["login"]),
                server=str(acc.get("server") or ""),
                currency=cur,
                account_mode=str(acc.get("account_mode") or "UNKNOWN"),
                real_confirmed=False,
                balance=float(acc.get("balance") or 0.0),
                equity=float(acc.get("equity") or 0.0),
            )
        sm.set_trading_mode("DRY_RUN", auto_trading=True, clear_emergency=True)
        mon.start_background()
        return {
            "ok": True,
            "subcommand": "dryrun",
            "output": "[AKTIF] Mode DRY_RUN aktif — evaluasi real-time menggunakan harga aktual MT5 tanpa mengirim order.",
        }

    # 5. AUTO SEMI (+ APPROVE / REJECT)
    if sub == "semi":
        if acc.get("connected") and acc.get("login") is not None:
            sm.authorize_account(
                login=int(acc["login"]),
                server=str(acc.get("server") or ""),
                currency=cur,
                account_mode=str(acc.get("account_mode") or "UNKNOWN"),
                real_confirmed=(acc.get("account_mode") == "REAL"),
                balance=float(acc.get("balance") or 0.0),
                equity=float(acc.get("equity") or 0.0),
            )
        sm.set_trading_mode("SEMI_AUTO", auto_trading=True, clear_emergency=True)
        mon.start_background()
        return {
            "ok": True,
            "subcommand": "semi",
            "output": "[AKTIF] Mode SEMI_AUTO aktif — setiap setup ENTRY_READY akan meminta persetujuan ('auto approve' / 'auto reject').",
        }

    if sub == "approve":
        queued = sm.pop_semi_auto_setup(arg2 if arg2 else None)
        if not queued:
            return {"ok": False, "subcommand": "approve", "output": "[INFO] Tidak ada setup SEMI_AUTO dalam antrean."}
        queued["user_approved"] = True
        res_ex = mon.engine.execute_validated_setup(queued, trading_mode="SEMI_AUTO")
        return {
            "ok": bool(res_ex.get("executed")),
            "subcommand": "approve",
            "output": f"[SEMI_AUTO EXECUTION] Status={res_ex.get('state')} | Ticket={res_ex.get('position_ticket') or res_ex.get('order_ticket') or '-'} | {res_ex.get('reason_text')}",
            "result": res_ex,
        }

    if sub == "reject":
        queued = sm.pop_semi_auto_setup(arg2 if arg2 else None)
        if not queued:
            return {"ok": False, "subcommand": "reject", "output": "[INFO] Tidak ada setup SEMI_AUTO dalam antrean."}
        sm.update_setup_state(str(queued.get("setup_id") or ""), STATE_BLOCKED, reason_code="USER_REJECTED", reason_text="Ditolak manual oleh user")
        return {"ok": True, "subcommand": "reject", "output": f"[DITOLAK] Setup {queued.get('setup_id')} dibatalkan dari antrean SEMI_AUTO."}

    # 6. AUTO ON
    if sub == "on":
        m_inf = sm.get_mode_info()
        cur_tmode = str(m_inf.get("trading_mode") or "SCANNER_ONLY").upper()
        if acc.get("account_mode") == "REAL":
            auth = m_inf.get("authorized_account") or {}
            if not auth.get("real_confirmed") or auth.get("login") != acc.get("login"):
                return {
                    "ok": False,
                    "subcommand": "on",
                    "output": "[BLOCKED] Akun REAL terdeteksi. Demi keamanan, gunakan perintah 'auto real' untuk konfirmasi eksplisit akun real, atau 'auto dryrun' untuk simulasi.",
                }
            target_mode = "FULL_AUTO" if cur_tmode == "SCANNER_ONLY" else cur_tmode
        else:
            target_mode = "FULL_AUTO" if cur_tmode == "SCANNER_ONLY" else cur_tmode
            if acc.get("connected") and acc.get("login") is not None:
                sm.authorize_account(
                    login=int(acc["login"]),
                    server=str(acc.get("server") or ""),
                    currency=cur,
                    account_mode=str(acc.get("account_mode") or "DEMO"),
                    real_confirmed=False,
                    balance=float(acc.get("balance") or 0.0),
                    equity=float(acc.get("equity") or 0.0),
                )
        sm.set_trading_mode(target_mode, auto_trading=True, clear_emergency=True)
        mon.reconcile_now()
        mon.start_background()
        return {"ok": True, "subcommand": "on", "output": f"[AKTIF] Auto Trading ENABLED dalam mode {target_mode}."}

    # 7. AUTO OFF
    if sub == "off":
        sm.set_trading_mode("SCANNER_ONLY", auto_trading=False)
        cancelled = []
        if acc.get("connected"):
            cancelled = mon.order_mgr.cancel_all_scanner_pending_orders(symbol=mon.symbol, reason="AUTO_OFF")
        c_cnt = sum(1 for c in cancelled if c.get("cancelled"))
        return {
            "ok": True,
            "subcommand": "off",
            "output": (
                f"[NONAKTIF] Auto Trading dimatikan (mode SCANNER_ONLY). "
                f"Pending order scanner dibatalkan: {c_cnt}. Posisi aktif tetap berjalan dengan proteksi SL/TP broker."
            ),
        }

    # 8. AUTO EMERGENCY
    if sub == "emergency":
        sm.trigger_emergency_halt("USER_EMERGENCY_COMMAND")
        cancelled = []
        closed = []
        if acc.get("connected"):
            cancelled = mon.order_mgr.cancel_all_scanner_pending_orders(symbol=mon.symbol, reason="EMERGENCY")
            magic = int(conf.get("SCANNER_MAGIC_NUMBER", 20260991))
            with MT5_IPC_LOCK:
                sc_pos = [
                    p for p in (mon.mt5.positions_get(symbol=mon.symbol) or mon.mt5.positions_get() or ())
                    if is_scanner_owned_item(p, magic)
                ]
            if sc_pos:
                want_close = (arg2 == "close")
                if not want_close and input_fn is not None:
                    ans_e = str(input_fn(
                        f"Terdapat {len(sc_pos)} posisi aktif milik scanner. Ketik 'CLOSE' untuk menutup seluruh posisi scanner sekarang (Enter untuk biarkan dengan SL/TP broker): "
                    ) or "").strip().upper()
                    want_close = (ans_e == "CLOSE")
                if want_close:
                    closed = mon.pos_mgr.emergency_close_all_scanner_positions(symbol=mon.symbol)

        c_ord = sum(1 for x in cancelled if x.get("cancelled"))
        c_pos = sum(1 for x in closed if x.get("closed"))
        return {
            "ok": True,
            "subcommand": "emergency",
            "output": (
                f"[🚨 EMERGENCY HALT AKTIF] Eksekusi baru dihentikan. "
                f"Pending order scanner dibatalkan: {c_ord} | Posisi scanner ditutup: {c_pos} "
                f"(Posisi/order manual user tidak disentuh)."
            ),
        }

    # 9. AUTO POSITIONS
    if sub == "positions":
        if not acc.get("connected"):
            return {"ok": False, "subcommand": "positions", "output": "[DISCONNECTED] MT5 tidak terhubung."}
        magic = int(conf.get("SCANNER_MAGIC_NUMBER", 20260991))
        with MT5_IPC_LOCK:
            all_pos = list(mon.mt5.positions_get(symbol=mon.symbol) or mon.mt5.positions_get() or ())
        lines = [
            "=" * 68,
            f"POSISI AKTIF MT5 ({len(all_pos)} Total | Mata Uang: {cur})",
            "=" * 68,
        ]
        if not all_pos:
            lines.append("Tidak ada posisi terbuka saat ini.")
        for p in all_pos:
            owner = "SCANNER" if is_scanner_owned_item(p, magic) else "MANUAL"
            p_dir = "BUY" if int(getattr(p, "type", 0) or 0) == 0 else "SELL"
            lines.append(
                f"[{owner:<7}] Ticket #{getattr(p, 'ticket', '-')} | {getattr(p, 'symbol', mon.symbol)} | "
                f"{p_dir:<4} {float(getattr(p, 'volume', 0.0)):.2f} lot @ {float(getattr(p, 'price_open', 0.0)):.2f} | "
                f"SL {float(getattr(p, 'sl', 0.0)):.2f} | TP {float(getattr(p, 'tp', 0.0)):.2f} | "
                f"P/L: {float(getattr(p, 'profit', 0.0)):+,.2f} {cur}"
            )
        lines.append("=" * 68)
        return {"ok": True, "subcommand": "positions", "output": "\n".join(lines)}

    # 10. AUTO ORDERS
    if sub == "orders":
        if not acc.get("connected"):
            return {"ok": False, "subcommand": "orders", "output": "[DISCONNECTED] MT5 tidak terhubung."}
        magic = int(conf.get("SCANNER_MAGIC_NUMBER", 20260991))
        with MT5_IPC_LOCK:
            all_ord = list(mon.mt5.orders_get(symbol=mon.symbol) or mon.mt5.orders_get() or ())
        lines = [
            "=" * 68,
            f"PENDING ORDER AKTIF MT5 ({len(all_ord)} Total)",
            "=" * 68,
        ]
        if not all_ord:
            lines.append("Tidak ada pending order aktif saat ini.")
        for o in all_ord:
            owner = "SCANNER" if is_scanner_owned_item(o, magic) else "MANUAL"
            o_t = int(getattr(o, "type", 2) or 2)
            o_lbl = "BUY LIMIT" if o_t == 2 else ("SELL LIMIT" if o_t == 3 else f"TYPE_{o_t}")
            vol_o = float(getattr(o, "volume_current", getattr(o, "volume_initial", 0.0)) or 0.0)
            lines.append(
                f"[{owner:<7}] Ticket #{getattr(o, 'ticket', '-')} | {getattr(o, 'symbol', mon.symbol)} | "
                f"{o_lbl:<10} {vol_o:.2f} lot @ {float(getattr(o, 'price_open', 0.0)):.2f} | "
                f"SL {float(getattr(o, 'sl', 0.0)):.2f} | TP {float(getattr(o, 'tp', 0.0)):.2f}"
            )
        if any(is_scanner_owned_item(o, magic) for o in all_ord):
            lines.append("⚠️ CATATAN: Pending order di server broker tetap aktif meskipun aplikasi Python ditutup.")
        lines.append("=" * 68)
        return {"ok": True, "subcommand": "orders", "output": "\n".join(lines)}

    # 11. AUTO RISK
    if sub == "risk":
        port = evaluate_portfolio_risk_and_daily_limits(mt5_api=mon.mt5, state_mgr=sm, symbol=mon.symbol, cfg=conf)
        rb_ad = compute_effective_risk_budget("ADAPTIVE_ENTRY", port, cfg=conf)
        rb_ep = compute_effective_risk_budget("EARLY_PENDING", port, cfg=conf, is_pending_order=True)
        max_pos_lbl = "UNLIMITED" if int(conf.get("MAX_ACTIVE_POSITIONS", 0)) <= 0 else str(conf["MAX_ACTIVE_POSITIONS"])
        max_pend_lbl = "UNLIMITED" if int(conf.get("MAX_ACTIVE_PENDING_ORDERS", 0)) <= 0 else str(conf["MAX_ACTIVE_PENDING_ORDERS"])
        max_trades_lbl = "UNLIMITED" if int(conf.get("MAX_TRADES_PER_DAY", 0)) <= 0 else str(conf["MAX_TRADES_PER_DAY"])
        lines = [
            "=" * 68,
            f"AUDIT MANAJEMEN RISIKO & KUOTA HARIAN ({cur})",
            "=" * 68,
            f"Balance / Equity       : {port['balance']:,.2f} {cur} / {port['equity']:,.2f} {cur}",
            f"Scanner Positions/Ords : Pos={port['scanner_positions_count']}/{max_pos_lbl} | Pending={port['scanner_orders_count']}/{max_pend_lbl}",
            f"Manual Positions/Ords  : Pos={port['manual_positions_count']} | Pending={port['manual_orders_count']} (Dihitung ke exposure, tidak dimodifikasi)",
            f"Total Open Exposure    : {port['total_open_risk_nominal']:,.2f} {cur} ({port['open_exposure_pct']:.2f}% / maks {conf['MAX_TOTAL_EXPOSURE_PERCENT']:.2f}%)",
            f"Realized P/L Today     : {port['realized_pnl_today']:+,.2f} {cur}",
            f"Floating P/L Net       : {port['floating_pnl_net']:+,.2f} {cur}",
            f"Effective Daily Loss   : {port['daily_loss_nominal']:,.2f} {cur} ({port['daily_loss_pct']:.2f}% / maks {conf['MAX_DAILY_LOSS_PERCENT']:.2f}%)",
            f"Trades Count Today     : {port['trades_today']} / {max_trades_lbl}",
            f"Adaptive Risk Budget   : {rb_ad['risk_budget_nominal']:,.2f} {cur} ({rb_ad['effective_risk_pct']:.2f}%) [{rb_ad['reason_code']}]",
            f"Early Pending Budget   : {rb_ep['risk_budget_nominal']:,.2f} {cur} ({rb_ep['effective_risk_pct']:.2f}%) [{rb_ep['reason_code']}]",
            f"Lot Tiers              : Standard={conf['LOT_STANDARD']} (70-79) | Medium={conf['LOT_MEDIUM']} (80-89) | Strong={conf['LOT_STRONG']} (90+ HTF Validated)",
        ]
        try:
            from modules.probability_engine import evaluate_setup_probability
            p_r = evaluate_setup_probability(
                risk_pct=float(rb_ad.get("effective_risk_pct") or conf.get("RISK_ADAPTIVE_PERCENT", 1.0)),
                actual_rr=float(conf.get("TP1_RR", 1.5)),
                journal_path=mon.journal.journal_path,
                cfg=conf,
            )
            sm_r = p_r.get("streak_metrics") or {}
            lines.append(
                f"Probability & Streak   : Pwin={p_r['p_win']*100:.1f}% (n={p_r['sample_size']} [{p_r['confidence']}]) | "
                f"3x Loss DD={sm_r.get('dd_3_losses_pct', 0.0):.2f}% ({sm_r.get('prob_3_losses', 0.0)*100:.1f}%) | "
                f"5x Loss DD={sm_r.get('dd_5_losses_pct', 0.0):.2f}% ({sm_r.get('prob_5_losses', 0.0)*100:.1f}%)"
            )
        except Exception:
            pass
        lines.append("=" * 68)
        return {"ok": True, "subcommand": "risk", "output": "\n".join(lines), "portfolio": port}

    # 12. AUTO JOURNAL
    if sub == "journal":
        stats = mon.journal.compute_analytics()
        rows = mon.journal.read_rows()
        lines = [
            "=" * 72,
            "📊 ANALITIK JURNAL EKSEKUSI AUTO TRADING",
            "=" * 72,
            f"File Jurnal          : {mon.journal.journal_path}",
            f"Total Event Tercatat : {stats['total_events']} | Order Tereksekusi: {stats['executed_count']} | Posisi Closed: {stats['closed_trades']}",
            f"Win / Loss / WR      : {stats['wins']}W / {stats['losses']}L | Win Rate: {stats['win_rate_pct']:.1f}%",
            f"Expectancy / PF      : {stats['expectancy']:+,.2f} per trade | Profit Factor: {stats['profit_factor']}",
            f"Net P/L / Max DD     : {stats['net_pnl']:+,.2f} | Max Drawdown: {stats['max_drawdown']:,.2f}",
            f"Average Actual RR    : 1:{stats['average_rr']:.2f}",
            f"Missed / Blocked     : Missed={stats['missed_entries']} | Blocked={stats['blocked_entries']} | Rejected={stats['rejected_orders']} ({stats['rejection_rate_pct']:.1f}%)",
            f"Avg Execution Latency: {stats['avg_latency_ms']:.2f} ms",
        ]
        try:
            from modules.probability_engine import compute_losing_streak_metrics, load_empirical_journal_stats
            emp_j = load_empirical_journal_stats(mon.journal.journal_path)
            g_j = emp_j.get("global") or {}
            avg_rr_j = float(stats.get("average_rr") or conf.get("TP1_RR", 1.5))
            be_wr_j = (100.0 / (1.0 + avg_rr_j)) if avg_rr_j > 0 else 50.0
            emp_p = (g_j.get("wins", 0) / g_j.get("total", 0)) if g_j.get("total", 0) > 0 else (stats["win_rate_pct"] / 100.0 if stats["closed_trades"] > 0 else 0.44)
            st_j = compute_losing_streak_metrics(emp_p, risk_pct_per_trade=float(conf.get("RISK_ADAPTIVE_PERCENT", 1.0)))
            lines.append(
                f"Break-Even / Streak  : BE WR@{avg_rr_j:.2f}R={be_wr_j:.1f}% | Calibrated n={int(g_j.get('total', 0))} | "
                f"P(3x Loss)={st_j['prob_3_losses']*100:.1f}% | P(5x Loss)={st_j['prob_5_losses']*100:.1f}%"
            )
        except Exception:
            pass
        if stats["by_entry_mode"]:
            lines.append("Per Entry Mode       : " + " | ".join(
                f"{k}: {v['trades']}tr, WR {v['win_rate_pct']}%, Net {v['net_pnl']:+.2f}" for k, v in stats["by_entry_mode"].items()
            ))
        if stats["by_zone_timeframe"]:
            lines.append("Per Zone Timeframe   : " + " | ".join(
                f"{k}: {v['trades']}tr, Net {v['net_pnl']:+.2f}" for k, v in stats["by_zone_timeframe"].items()
            ))
        if stats["by_lot_classification"]:
            lines.append("Per Lot Tier         : " + " | ".join(
                f"{k} lot: {v['trades']}tr, Net {v['net_pnl']:+.2f}" for k, v in stats["by_lot_classification"].items()
            ))
        if rows:
            lines.append("-" * 72)
            lines.append("5 Event Terbaru:")
            for r in rows[-5:]:
                lines.append(
                    f"  • {r.get('timestamp', '')[:19]} | {r.get('event_type', ''):<16} | "
                    f"{r.get('direction', '')} {r.get('final_lot', '')} lot @ {r.get('actual_entry') or r.get('planned_entry')} | "
                    f"Mode={r.get('entry_mode')} | Score={r.get('zone_score')} | Reason={r.get('decision_reason')}"
                )
        lines.append("=" * 72)
        return {"ok": True, "subcommand": "journal", "output": "\n".join(lines), "analytics": stats}

    # AUTO LOOSE (on/off/status) — default OFF; hanya mengubah AUTO_LOOSE_MODE di .env
    if sub == "loose":
        from modules.config import set_env_value
        if arg2 in ("on", "off"):
            set_env_value("AUTO_LOOSE_MODE", "true" if arg2 == "on" else "false")
            mon.cfg.update(get_auto_trading_config())
        state_now = bool(get_auto_trading_config().get("AUTO_LOOSE_MODE"))
        extra_l = (
            f" | MaxActive={conf.get('MAX_ACTIVE_POSITIONS')} | RR=1:{conf.get('TP1_RR')} | "
            f"Zona invalid tetap DIBLOKIR | SL/TP wajib"
        ) if state_now else ""
        return {"ok": True, "subcommand": "loose", "output": f"[LOOSE MODE] {'ON' if state_now else 'OFF'}{extra_l}"}

    # 13. AUTO BE / CANCEL / CLOSE (khusus order/posisi milik scanner)
    if sub == "be":
        if not acc.get("connected"):
            return {"ok": False, "subcommand": "be", "output": "[DISCONNECTED] MT5 tidak terhubung."}
        magic = int(conf.get("SCANNER_MAGIC_NUMBER", 20260991))
        with MT5_IPC_LOCK:
            all_pos = list(mon.mt5.positions_get(symbol=mon.symbol) or mon.mt5.positions_get() or ())
        sc_pos = [p for p in all_pos if is_scanner_owned_item(p, magic)]

        target_tkt: Optional[int] = None
        if arg2:
            try:
                target_tkt = int(arg2.lstrip("#"))
            except ValueError:
                return {"ok": False, "subcommand": "be", "output": f"[ERROR] Format ticket tidak valid: '{arg2}'."}
            if any(int(getattr(p, "ticket", 0) or 0) == target_tkt for p in all_pos if not is_scanner_owned_item(p, magic)):
                return {"ok": False, "subcommand": "be", "output": f"[DITOLAK] Posisi #{target_tkt} adalah posisi MANUAL (dilindungi)."}
            matched = [p for p in sc_pos if int(getattr(p, "ticket", 0) or 0) == target_tkt]
            if not matched:
                return {"ok": False, "subcommand": "be", "output": f"[INFO] Posisi scanner #{target_tkt} tidak ditemukan."}
            pos = matched[0]
        else:
            if not sc_pos:
                return {"ok": False, "subcommand": "be", "output": "[INFO] Tidak ada posisi scanner aktif untuk di-BE+."}
            if len(sc_pos) > 1:
                t_list = ", ".join(f"#{getattr(p, 'ticket', '-')}" for p in sc_pos)
                return {"ok": False, "subcommand": "be", "output": f"[INFO] Ada {len(sc_pos)} posisi scanner ({t_list}). Pilih ticket: /be <ticket>"}
            pos = sc_pos[0]

        tkt = int(getattr(pos, "ticket", 0) or 0)
        pos_sym = str(getattr(pos, "symbol", mon.symbol) or mon.symbol)
        is_buy = int(getattr(pos, "type", 0) or 0) == 0
        entry_px = float(getattr(pos, "price_open", 0.0) or 0.0)
        cur_sl = float(getattr(pos, "sl", 0.0) or 0.0)
        cur_tp = float(getattr(pos, "tp", 0.0) or 0.0)

        with MT5_IPC_LOCK:
            tick = mon.mt5.symbol_info_tick(pos_sym)
            sym_info = mon.mt5.symbol_info(pos_sym)
        if tick is None:
            return {"ok": False, "subcommand": "be", "output": f"[ERROR] Tick {pos_sym} tidak tersedia."}
        bid = float(getattr(tick, "bid", 0.0) or 0.0)
        ask = float(getattr(tick, "ask", 0.0) or 0.0)
        point = float(getattr(sym_info, "point", 0.01) or 0.01) if sym_info else 0.01
        stops_lvl = float(getattr(sym_info, "trade_stops_level", 0) or 0) * point if sym_info else 0.0
        freeze_lvl = float(getattr(sym_info, "trade_freeze_level", 0) or 0) * point if sym_info else 0.0
        min_brk_dist = max(stops_lvl, freeze_lvl, 0.05)

        from modules.execution_engine import normalize_price_to_tick
        lock_pts = max(float(conf.get("BREAK_EVEN_LOCK_POINTS", 0.30) or 0.30), 0.30)
        raw_be_sl = (entry_px + lock_pts) if is_buy else (entry_px - lock_pts)
        norm_be_sl = normalize_price_to_tick(raw_be_sl, sym_info, symbol=pos_sym)

        if is_buy:
            if cur_sl > 0 and norm_be_sl <= cur_sl + 1e-6:
                return {"ok": False, "subcommand": "be", "output": f"[INFO] SL #{tkt} ({cur_sl:.2f}) sudah berada di atas/sama dengan BE+ ({norm_be_sl:.2f})."}
            if (bid - norm_be_sl) < min_brk_dist:
                return {"ok": False, "subcommand": "be", "output": f"[GAGAL] Posisi #{tkt} belum cukup profit untuk BE+ {norm_be_sl:.2f} (Bid saat ini: {bid:.2f})."}
        else:
            if cur_sl > 0 and norm_be_sl >= cur_sl - 1e-6:
                return {"ok": False, "subcommand": "be", "output": f"[INFO] SL #{tkt} ({cur_sl:.2f}) sudah berada di bawah/sama dengan BE+ ({norm_be_sl:.2f})."}
            if (norm_be_sl - ask) < min_brk_dist:
                return {"ok": False, "subcommand": "be", "output": f"[GAGAL] Posisi #{tkt} belum cukup profit untuk BE+ {norm_be_sl:.2f} (Ask saat ini: {ask:.2f})."}

        m_res = mon.engine.modify_scanner_position_sl_tp(tkt, new_sl=norm_be_sl, new_tp=cur_tp, symbol=pos_sym)
        if not m_res.get("modified"):
            return {"ok": False, "subcommand": "be", "output": f"[GAGAL] Gagal geser SL #{tkt} ke BE+: {m_res.get('reason', 'MODIFY_FAILED')}"}
        return {
            "ok": True,
            "subcommand": "be",
            "output": f"[BERHASIL] SL posisi #{tkt} ({pos_sym}) digeser ke BE+ {m_res['sl']:.2f} (Entry: {entry_px:.2f} | Old SL: {cur_sl:.2f}).",
        }

    if sub == "cancel":
        if not acc.get("connected"):
            return {"ok": False, "subcommand": "cancel", "output": "[DISCONNECTED] MT5 tidak terhubung."}
        magic = int(conf.get("SCANNER_MAGIC_NUMBER", 20260991))
        with MT5_IPC_LOCK:
            all_ords = list(mon.mt5.orders_get(symbol=mon.symbol) or mon.mt5.orders_get() or ())
        sc_ords = [o for o in all_ords if is_scanner_owned_item(o, magic)]

        if arg2:
            try:
                target_tkt = int(arg2.lstrip("#"))
            except ValueError:
                return {"ok": False, "subcommand": "cancel", "output": f"[ERROR] Format ticket tidak valid: '{arg2}'."}
            if any(int(getattr(o, "ticket", 0) or 0) == target_tkt for o in all_ords if not is_scanner_owned_item(o, magic)):
                return {"ok": False, "subcommand": "cancel", "output": f"[DITOLAK] Pending order #{target_tkt} adalah order MANUAL (dilindungi)."}
            matched = [o for o in sc_ords if int(getattr(o, "ticket", 0) or 0) == target_tkt]
            if not matched:
                return {"ok": False, "subcommand": "cancel", "output": f"[INFO] Pending order scanner #{target_tkt} tidak ditemukan."}
            ord_obj = matched[0]
        else:
            if not sc_ords:
                return {"ok": False, "subcommand": "cancel", "output": "[INFO] Tidak ada pending order scanner aktif."}
            if len(sc_ords) > 1:
                t_list = ", ".join(f"#{getattr(o, 'ticket', '-')}" for o in sc_ords)
                return {"ok": False, "subcommand": "cancel", "output": f"[INFO] Ada {len(sc_ords)} pending scanner ({t_list}). Pilih ticket: /cancel <ticket>"}
            ord_obj = sc_ords[0]

        tkt = int(getattr(ord_obj, "ticket", 0) or 0)
        ord_sym = str(getattr(ord_obj, "symbol", mon.symbol) or mon.symbol)
        c_res = mon.engine.cancel_scanner_pending_order(tkt, symbol=ord_sym, reason="USER_CANCEL_COMMAND")
        if not c_res.get("cancelled"):
            return {"ok": False, "subcommand": "cancel", "output": f"[GAGAL] Gagal cancel pending #{tkt}: {c_res.get('reason', 'CANCEL_FAILED')}"}
        return {"ok": True, "subcommand": "cancel", "output": f"[BERHASIL] Pending order scanner #{tkt} ({ord_sym}) dibatalkan."}

    if sub == "close":
        if not acc.get("connected"):
            return {"ok": False, "subcommand": "close", "output": "[DISCONNECTED] MT5 tidak terhubung."}
        magic = int(conf.get("SCANNER_MAGIC_NUMBER", 20260991))
        with MT5_IPC_LOCK:
            all_pos = list(mon.mt5.positions_get(symbol=mon.symbol) or mon.mt5.positions_get() or ())
        sc_pos = [p for p in all_pos if is_scanner_owned_item(p, magic)]

        if arg2 and arg2 != "confirm":
            try:
                target_tkt = int(arg2.lstrip("#"))
            except ValueError:
                return {"ok": False, "subcommand": "close", "output": f"[ERROR] Format ticket tidak valid: '{arg2}'."}
            if any(int(getattr(p, "ticket", 0) or 0) == target_tkt for p in all_pos if not is_scanner_owned_item(p, magic)):
                return {"ok": False, "subcommand": "close", "output": f"[DITOLAK] Posisi #{target_tkt} adalah posisi MANUAL (dilindungi)."}
            matched = [p for p in sc_pos if int(getattr(p, "ticket", 0) or 0) == target_tkt]
            if not matched:
                return {"ok": False, "subcommand": "close", "output": f"[INFO] Posisi scanner #{target_tkt} tidak ditemukan."}
            pos = matched[0]
        else:
            if not sc_pos:
                return {"ok": False, "subcommand": "close", "output": "[INFO] Tidak ada posisi scanner aktif."}
            if len(sc_pos) > 1:
                t_list = ", ".join(f"#{getattr(p, 'ticket', '-')}" for p in sc_pos)
                return {"ok": False, "subcommand": "close", "output": f"[INFO] Ada {len(sc_pos)} posisi scanner ({t_list}). Pilih ticket: /close <ticket> confirm"}
            pos = sc_pos[0]

        tkt = int(getattr(pos, "ticket", 0) or 0)
        pos_sym = str(getattr(pos, "symbol", mon.symbol) or mon.symbol)
        cls_res = mon.engine.close_scanner_position(tkt, symbol=pos_sym, reason="USER_CLOSE_COMMAND")
        if not cls_res.get("closed"):
            return {"ok": False, "subcommand": "close", "output": f"[GAGAL] Gagal menutup posisi #{tkt}: {cls_res.get('reason', 'CLOSE_FAILED')}"}
        return {"ok": True, "subcommand": "close", "output": f"[BERHASIL] Posisi scanner #{tkt} ({pos_sym}) ditutup."}

    if sub in ("orderflow", "of"):
        from modules.orderflow_proxy import analyze_orderflow_proxy, format_orderflow_summary
        from modules.adaptive_entry_engine import _prepare_closed_m5
        df5_of = None
        cached_snap = getattr(mon, "_cached_snapshot", None)
        if isinstance(cached_snap, dict) and isinstance(cached_snap.get("frames"), dict):
            df5_of = _prepare_closed_m5(cached_snap["frames"].get("M5"), server_time=cached_snap.get("server_time"))
        if df5_of is None and acc.get("connected") and hasattr(mon.mt5, "copy_rates_from_pos"):
            try:
                import pandas as _pd_of
                tf_m5 = getattr(mon.mt5, "TIMEFRAME_M5", 5)
                with MT5_IPC_LOCK:
                    rates_m5 = mon.mt5.copy_rates_from_pos(mon.symbol, tf_m5, 0, 100)
                if rates_m5 is not None and len(rates_m5) > 0:
                    df5_raw = _pd_of.DataFrame(rates_m5)
                    df5_raw.rename(columns={"open": "Open", "high": "High", "low": "Low", "close": "Close", "tick_volume": "Volume"}, inplace=True)
                    df5_of = df5_raw.iloc[:-1].copy() if len(df5_raw) > 2 else df5_raw
            except Exception:
                df5_of = None
        last_ev = (getattr(mon, "_last_cycle_summary", None) or {}).get("best_evaluation") or {}
        last_z = last_ev.get("zone") if isinstance(last_ev, dict) else None
        of_res = analyze_orderflow_proxy(
            zone=last_z,
            df_m5_closed=df5_of,
            mt5_api=mon.mt5 if acc.get("connected") else None,
            symbol=mon.symbol,
            allow_mt5_fetch=bool(acc.get("connected")),
            cfg=conf,
        )
        return {"ok": True, "subcommand": "orderflow", "output": format_orderflow_summary(of_res, detailed=True), "orderflow": of_res}

    if sub in ("prob", "probability", "ev"):
        from modules.probability_engine import (
            evaluate_setup_probability,
            format_probability_summary,
            load_empirical_journal_stats,
        )
        last_ev = (getattr(mon, "_last_cycle_summary", None) or {}).get("best_evaluation") or {}
        last_z = last_ev.get("zone") if isinstance(last_ev, dict) else None
        last_plan = last_ev.get("trade_plan") if isinstance(last_ev, dict) else {}
        emp_st = load_empirical_journal_stats(mon.journal.journal_path)
        prob_res = evaluate_setup_probability(
            zone=last_z,
            entry_mode=str(last_ev.get("entry_mode") or "ADAPTIVE_ENTRY"),
            entry_price=float((last_plan or {}).get("entry") or 0.0),
            sl_price=float((last_plan or {}).get("sl") or 0.0),
            tp_price=float((last_plan or {}).get("tp") or (last_plan or {}).get("tp1") or 0.0),
            spread=float(last_ev.get("spread") or 0.0),
            actual_rr=float(last_ev.get("actual_rr") or conf.get("TP1_RR", 1.5)),
            journal_path=mon.journal.journal_path,
            empirical_stats=emp_st,
            cfg=conf,
        )
        return {
            "ok": True,
            "subcommand": "prob",
            "output": format_probability_summary(prob_res, detailed=True, empirical_stats=emp_st),
            "probability": prob_res,
            "empirical_stats": emp_st,
        }

    help_auto = (
        "Perintah Auto Trading yang tersedia:\n"
        "  auto status    | auto on       | auto off       | auto real\n"
        "  auto demo      | auto dryrun   | auto semi      | auto approve / reject\n"
        "  auto positions | auto orders   | auto journal   | auto risk\n"
        "  auto orderflow | auto prob     | auto be [id]   | auto cancel [id] | auto close [id]\n"
        "  auto loose [on|off]\n"
        "  auto emergency [close]"
    )
    return {"ok": False, "subcommand": sub, "output": help_auto}
