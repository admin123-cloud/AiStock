# -*- coding: utf-8 -*-
"""回归测试：/api/g3/desk 与 AR3 雷达/调仓单核心性能路径优化。"""
from __future__ import annotations

import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

from services.mining import ar3_dual_core_live as ar3
from services.mining import live_router
from services.trading import t_daily_plan as tdp
from services.trading import t_trade_signal as tts


def _make_klines(n: int = 30, base: float = 10.0, day_prefix: str = "2026-11-30") -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for i in range(n):
        px = round(base + i * 0.05, 3)
        rows.append(
            {
                "ts": f"{day_prefix} 10:{i:02d}:00" if i < 60 else f"{day_prefix} 11:00:00",
                "open": px - 0.02,
                "close": px,
                "volume": 1000.0,
                "amount": px * 100000.0,
            }
        )
    return rows


def test_live_router_latest_feature_slice_uses_sidecar_and_mem_cache(tmp_path: Path, monkeypatch) -> None:
    live_router._SLICE_CACHE.clear()
    panel_path = tmp_path / "panel_2023-01-01_2026-11-30_amt50m.parquet"
    df_init = pd.DataFrame(
        [
            {"code": "000001.SZ", "trade_date": "2026-11-26", "close": 10.0, "rs_20d_vs_hs300": 1.0},
            {"code": "000002.SZ", "trade_date": "2026-11-27", "close": 11.5, "rs_20d_vs_hs300": 3.2},
            {"code": "600519.SH", "trade_date": "2026-11-27", "close": 1500.0, "rs_20d_vs_hs300": 2.4},
        ]
    )
    pq.write_table(pa.Table.from_pandas(df_init, preserve_index=False), panel_path)

    # 1. 冷加载：提取最新一天并落盘 sidecar
    dt1, sl1 = live_router._load_latest_feature_slice(cache_dir=tmp_path)
    assert dt1 == "2026-11-27"
    assert sorted(sl1["code"].tolist()) == ["000002.SZ", "600519.SH"]
    sidecar_pq = tmp_path / f".latest_slice_{panel_path.stem}.parquet"
    sidecar_meta = tmp_path / f".latest_slice_{panel_path.stem}.meta.json"
    assert sidecar_pq.exists() and sidecar_meta.exists()
    # 验证 sidecar 不匹配 panel_*.parquet
    assert [p.name for p in tmp_path.glob("panel_*.parquet")] == [panel_path.name]

    # 2. 命中进程内内存缓存（不得再触发任何 pq.read_table）
    orig_read_table = live_router.pq.read_table

    def _forbid_read(*args, **kwargs):
        raise AssertionError("内存缓存命中时不应重新读取 Parquet")

    monkeypatch.setattr(live_router.pq, "read_table", _forbid_read)
    dt2, sl2 = live_router._load_latest_feature_slice(cache_dir=tmp_path)
    assert dt2 == "2026-11-27"
    assert len(sl2) == 2

    # 3. 清空内存缓存（模拟重启），验证仅读 sidecar 不读主文件
    live_router._SLICE_CACHE.clear()
    read_paths: list[str] = []

    def _track_read(source, *args, **kwargs):
        read_paths.append(Path(source).name)
        return orig_read_table(source, *args, **kwargs)

    monkeypatch.setattr(live_router.pq, "read_table", _track_read)
    dt3, sl3 = live_router._load_latest_feature_slice(cache_dir=tmp_path)
    assert dt3 == "2026-11-27"
    assert len(sl3) == 2
    assert read_paths == [sidecar_pq.name]

    # 4. 源 Parquet 更新后自动失效并更新 sidecar
    df_new = pd.DataFrame(
        [
            {"code": "000001.SZ", "trade_date": "2026-11-27", "close": 10.2, "rs_20d_vs_hs300": 1.1},
            {"code": "300750.SZ", "trade_date": "2026-11-30", "close": 210.0, "rs_20d_vs_hs300": 5.6},
        ]
    )
    time.sleep(0.02)
    pq.write_table(pa.Table.from_pandas(df_new, preserve_index=False), panel_path)
    live_router._SLICE_CACHE.clear()
    dt4, sl4 = live_router._load_latest_feature_slice(cache_dir=tmp_path)
    assert dt4 == "2026-11-30"
    assert sl4["code"].tolist() == ["300750.SZ"]


def test_t_daily_plan_rsi_swr_and_tencent_fallback(monkeypatch) -> None:
    with tdp._PLAN_CACHE_LOCK:
        tdp._rsi_cache.clear()
        tdp._rsi_refreshing.clear()
    tts.reset_klt_cache()

    today_str = datetime.now(tdp.BJ_TZ).strftime("%Y-%m-%d")

    # 1. 东财超时时自动降级腾讯分钟线算出有效 RSI
    def _east_timeout(*args, **kwargs):
        raise TimeoutError("eastmoney read timed out")

    monkeypatch.setattr(tts, "cached_east_klines", _east_timeout)
    monkeypatch.setattr(tts, "_tencent_fallback_klines", lambda c, klt, lmt=120: _make_klines(28, base=12.0, day_prefix=today_str))

    snap = tdp.fetch_live_rsi_snapshot("301606", live_price=13.5, force_refresh=True, timeout=0.5)
    assert snap["source"] == "kline_5m"
    assert snap["rsi5m"] is not None
    assert snap["rsi15m"] is not None
    assert snap["vwap_5m"] is not None

    # 2. 强制缓存进入 SWR 窗口（同日、超过 fresh_ttl、仍在 swr_ttl 内）：主线程不阻塞并后台刷新
    stale_doc = {"rsi5m": 44.4, "rsi15m": 55.5, "vwap_5m": 12.1, "bar_ts": f"{today_str} 10:20:00", "source": "kline_5m"}
    with tdp._PLAN_CACHE_LOCK:
        tdp._rsi_cache["301606"] = (time.time() - 900.0, today_str, stale_doc)
        tdp._rsi_refreshing.clear()

    gate = threading.Event()

    def _slow_compute(code6, live_price, *, timeout=1.5, klt_ttl=45.0):
        gate.wait(timeout=2.0)
        return {"rsi5m": 77.7, "rsi15m": 66.6, "vwap_5m": 12.8, "bar_ts": f"{today_str} 14:55:00", "source": "kline_5m"}

    monkeypatch.setattr(tdp, "_compute_live_rsi_snapshot", _slow_compute)
    t0 = time.perf_counter()
    swr_res = tdp.fetch_live_rsi_snapshot("301606", live_price=13.0, force_refresh=False)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert elapsed_ms < 150.0
    assert swr_res["rsi5m"] == 44.4

    gate.set()
    time.sleep(0.08)
    with tdp._PLAN_CACHE_LOCK:
        _, _, updated_doc = tdp._unpack_rsi_cache_entry(tdp._rsi_cache["301606"])
    assert updated_doc["rsi5m"] == 77.7


def test_ar3_radar_and_scan_base_swr_nonblocking(monkeypatch) -> None:
    ar3.invalidate_ar3_radar_cache(clear_base=True)
    today_bj = datetime.now(ar3.BJ_TZ).strftime("%Y-%m-%d")

    cfg = ar3.load_ar3_config()
    dyn_enabled = bool(cfg.get("enable_macro_dynamic_cap", True))
    cd_enabled = bool(cfg.get("enable_cleandual_offensive", True))
    cd_alpha = float(cfg.get("cleandual_alpha", 0.60))
    pwb_enabled = bool(cfg.get("enable_panic_whitebox", True))
    etf_vt_pct = float(ar3.DEFAULT_ETF_VOL_TARGET_PCT if cfg.get("etf_vol_target_pct") is None else cfg.get("etf_vol_target_pct"))
    cache_key = (
        f"balanced|False|{cfg['active_stock_mode']}|{cfg['etf_core_mode']}|{cfg['stock_budget_cap_pct']}|"
        f"{dyn_enabled}|{cfg['max_slots']}|{cd_enabled}|{cd_alpha:.2f}|{pwb_enabled}|{etf_vt_pct:.1f}"
    )

    stale_payload = {
        "version": "AR4.8",
        "generated_at": f"{today_bj} 10:00:00",
        "regime": "balanced",
        "etf_radar": {"targets": [], "universe": []},
        "stock_radar": {"exec_queue": [], "f2a_candidates": [], "f3a_candidates": []},
    }
    now_mono = time.monotonic()
    with ar3._RADAR_LOCK:
        ar3._RADAR_CACHE.update(
            {
                "key": cache_key,
                "date": today_bj,
                "expires_at": now_mono - 10.0,
                "swr_until": now_mono + 1000.0,
                "payload": stale_payload,
                "refreshing": False,
                "epoch": 1,
            }
        )

    gate = threading.Event()

    def _slow_radar(**kwargs):
        gate.wait(timeout=2.0)
        return {**stale_payload, "generated_at": f"{today_bj} 10:06:00"}

    monkeypatch.setattr(ar3, "_compute_radar_payload", _slow_radar)

    t0 = time.perf_counter()
    res = ar3.build_ar3_dual_core_radar(
        market_gate={"regime": "balanced"},
        panic_signal={"triggered": False},
        force_refresh=False,
        include_live_quotes=False,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert elapsed_ms < 150.0
    assert res["generated_at"] == f"{today_bj} 10:00:00"

    gate.set()
    time.sleep(0.08)
    with ar3._RADAR_LOCK:
        assert ar3._RADAR_CACHE["payload"]["generated_at"] == f"{today_bj} 10:06:00"
    ar3.invalidate_ar3_radar_cache(clear_base=True)
