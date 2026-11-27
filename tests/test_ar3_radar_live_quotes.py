# -*- coding: utf-8 -*-
"""AR4.6 双核选股雷达实时行情叠加单元测试。"""
from __future__ import annotations

from services.mining import ar3_dual_core_live as mod


def test_overlay_live_quotes_preserves_daily_close_and_enriches_both_legs() -> None:
    base = {
        "version": "AR4.6",
        "etf_radar": {
            "available": True,
            "targets": [{"code": "512890", "ts_code": "512890.SH", "close": 1.261, "ma20": 1.250, "ret_1d_pct": 0.48}],
            "universe": [
                {"code": "512890", "ts_code": "512890.SH", "close": 1.261, "ma20": 1.250, "ret_1d_pct": 0.48},
                {"code": "518880", "ts_code": "518880.SH", "close": 7.270, "ma20": 7.400, "ret_1d_pct": 1.41},
            ],
        },
        "stock_radar": {
            "available": True,
            "exec_queue": [{"code": "301606", "ts_code": "301606.SZ", "close": 62.10, "ret_1d_pct": 1.80}],
            "f2a_candidates": [{"code": "600499", "ts_code": "600499.SH", "close": 12.73, "ret_1d_pct": 10.03}],
            "f3a_candidates": [{"code": "301606", "ts_code": "301606.SZ", "close": 62.10, "ret_1d_pct": 1.80}],
        },
    }
    quotes = {
        "512890": {"price": 1.247, "prev_close": 1.261, "change_pct": -1.11, "quote_ts": "10:48:58", "source": "tencent_qt"},
        "518880": {"price": 7.420, "prev_close": 7.270, "change_pct": 2.06, "quote_ts": "10:48:59", "source": "tencent_qt"},
        "301606": {"price": 61.33, "prev_close": 62.10, "change_pct": -1.24, "quote_ts": "10:48:57", "source": "tencent_qt"},
        "600499": {"price": 12.56, "prev_close": 12.73, "change_pct": -1.34, "quote_ts": "10:49:00", "source": "tencent_qt"},
    }

    enriched = mod._overlay_live_quotes_on_radar(base, live_quotes_override=quotes)

    # 1. 原缓存基线对象未被污染
    assert "live_price" not in base["etf_radar"]["universe"][0]
    assert "live_price" not in base["stock_radar"]["exec_queue"][0]

    # 2. ETF 实时价、实时涨跌幅、实时 MA20 判定准确叠加，同时保留日线收盘价
    u0 = enriched["etf_radar"]["universe"][0]
    u1 = enriched["etf_radar"]["universe"][1]
    assert u0["close"] == 1.261
    assert u0["live_price"] == 1.247
    assert u0["live_change_pct"] == -1.11
    assert u0["live_above_ma20"] is False
    assert u1["live_price"] == 7.42
    assert u1["live_above_ma20"] is True

    # 3. 个股实时价准确叠加
    s0 = enriched["stock_radar"]["exec_queue"][0]
    s1 = enriched["stock_radar"]["f2a_candidates"][0]
    assert s0["close"] == 62.10
    assert s0["live_price"] == 61.33
    assert s0["live_change_pct"] == -1.24
    assert s1["live_price"] == 12.56
    assert s1["live_change_pct"] == -1.34

    # 4. 元数据完整
    meta = enriched["live_quotes_meta"]
    assert meta["available"] is True
    assert meta["matched_count"] == 4
    assert meta["quote_ts"] == "10:49:00"


def test_overlay_live_quotes_degrades_gracefully_when_empty() -> None:
    base = {
        "etf_radar": {"universe": [{"code": "512890", "close": 1.261, "ma20": 1.250}]},
        "stock_radar": {"exec_queue": [{"code": "301606", "close": 62.10}]},
    }
    enriched = mod._overlay_live_quotes_on_radar(base, live_quotes_override={})
    assert enriched["etf_radar"]["universe"][0]["is_live_quote"] is False
    assert enriched["stock_radar"]["exec_queue"][0]["is_live_quote"] is False
    assert enriched["live_quotes_meta"]["available"] is False
