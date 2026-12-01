# -*- coding: utf-8 -*-
"""G3 Phase 1A：大盘择时总闸门（Market Regime Gate）× R51 仓位水位联动引擎。

核心职责：
1. 聚合四大市场观测源，并为每个源附带独立新鲜度状态（fresh / stale / missing）：
   - 全市场宽度（breadth：above_ma20_pct / level / hl_ratio）
   - 市场情绪（runtime/market_mood/YYYYMMDD.json：涨跌停家数、封板率、最高连板）
   - 基准指数趋势与动量（ClickHouse 000001.SH：index_mom60 + R51 N=2 确认周期）
   - 全市场成交额预测（runtime/market_turnover_forecast/latest.json，严格新鲜度门禁）
2. 输出统一的三档市场状态与 R51 仓位上限：
   - offensive（进攻）：目标仓位上限 75%，允许主升开新仓 + 做T
   - balanced（震荡）：目标仓位上限 50%，精选主升 + 常规做T
   - defensive（防守）：目标仓位上限 25%，严禁开新主升仓，优先降水位与反T降本
3. 结合双账号真实总资产与持仓市值，计算当前实际水位与目标上限差值，输出 R51 分步调仓建议。
"""
from __future__ import annotations

import json
import os
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

from utils.common.paths import runtime_path

BJ_TZ = timezone(timedelta(hours=8))

# AR1（AI Research #1）全市场 4,995 股实证定稿水位与步长（2026-11-21 全面替代旧 R51）
AR1_POSITION_CAPS: dict[str, float] = {
    "extreme_offensive": 0.85,
    "offensive": 0.80,
    "balanced": 0.35,
    "defensive": 0.10,
    "extreme_panic": 0.10,
}
AR1_MAX_STEP_RATIO = 0.30  # AR1 实证果断调仓步长上限 3.0 成/日（原 R51 为 1.5 成）
AR1_DEADBAND_RATIO = 0.05  # 水位匹配死区 ±5%

# 向后兼容别名（统一指向 AR1 实证参数）
R51_POSITION_CAPS = AR1_POSITION_CAPS
R51_MAX_STEP_RATIO = AR1_MAX_STEP_RATIO
R51_DEADBAND_RATIO = AR1_DEADBAND_RATIO

_INDEX_CACHE: dict[str, Any] = {"expires_at": 0.0, "date_key": None, "payload": None}
_AR1_REGIME_CACHE: dict[str, Any] = {"expires_at": 0.0, "date_key": None, "payload": None}


def compute_ar1_five_state_from_series(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """纯函数实现 AR4.8 回测 `_build_ar1_regimes` 五态滞回状态机（N=2 快防守 / N=3 稳进攻）。

    输入 rows 按 trade_date 升序排列，每行含：
      trade_date, idx_close (000001.SH), above_ma20_pct (0~100), total_amt
    严格对齐 scripts/ar1_alpha_experiment.py lines 95-119。
    """
    ordered = sorted(
        [r for r in rows if r.get("trade_date") and float(r.get("idx_close") or 0.0) > 0],
        key=lambda x: str(x["trade_date"])[:10],
    )
    if len(ordered) < 21:
        return {"available": False, "reason": f"insufficient_days:{len(ordered)}"}

    closes = [float(r["idx_close"]) for r in ordered]
    breadths = [
        float(r["above_ma20_pct"]) if r.get("above_ma20_pct") is not None else 50.0
        for r in ordered
    ]
    amts = [float(r.get("total_amt") or 0.0) for r in ordered]

    n = len(ordered)
    raw_def: list[int] = []
    raw_off: list[int] = []
    mom20_list: list[float] = []
    ma20_list: list[float] = []
    vr_list: list[float] = []

    for i in range(n):
        w_start = max(0, i - 19)
        w_cls = closes[w_start : i + 1]
        ma20 = sum(w_cls) / len(w_cls) if len(w_cls) >= 10 else closes[i]
        ma20_list.append(ma20)
        mom20 = ((closes[i] / closes[i - 20] - 1.0) * 100.0) if (i >= 20 and closes[i - 20] > 0) else 0.0
        mom20_list.append(mom20)

        a_start = max(0, i - 4)
        w_amts = amts[a_start : i + 1]
        ma5_amt = sum(w_amts) / len(w_amts) if len(w_amts) >= 3 else amts[i]
        vr = amts[i] / (ma5_amt + 1.0) if ma5_amt > 0 else 1.0
        vr_list.append(vr)

        b = breadths[i]
        r_def = 1 if (b < 30.0 or (closes[i] < ma20 and mom20 < -2.0)) else 0
        r_off = 1 if (b >= 52.0 and closes[i] > ma20 and mom20 > 1.0) else 0
        raw_def.append(r_def)
        raw_off.append(r_off)

    d2 = (raw_def[-1] + raw_def[-2]) == 2 if n >= 2 else False
    o3 = (raw_off[-1] + raw_off[-2] + raw_off[-3]) == 3 if n >= 3 else False
    b_last = breadths[-1]
    m20_last = mom20_list[-1]
    vr_last = vr_list[-1]

    if d2 and b_last <= 18.0:
        phase_5 = "extreme_panic"
    elif d2 or b_last < 25.0:
        phase_5 = "defensive"
    elif o3 and b_last >= 75.0 and m20_last >= 6.0 and vr_last >= 1.05:
        phase_5 = "extreme_offensive"
    elif o3:
        phase_5 = "offensive"
    else:
        phase_5 = "balanced"

    if phase_5 in ("extreme_panic", "defensive"):
        regime_3 = "defensive"
    elif phase_5 in ("extreme_offensive", "offensive"):
        regime_3 = "offensive"
    else:
        regime_3 = "balanced"

    return {
        "available": True,
        "trade_date": str(ordered[-1]["trade_date"])[:10],
        "regime": regime_3,
        "phase_5": phase_5,
        "idx_close": round(closes[-1], 2),
        "idx_ma20": round(ma20_list[-1], 2),
        "idx_mom20_pct": round(m20_last, 2),
        "above_ma20_pct": round(b_last, 2),
        "amt_ratio_5d": round(vr_last, 2),
        "def2_confirmed": bool(d2),
        "off3_confirmed": bool(o3),
    }


def evaluate_ar1_five_state_regime(
    ref_date_str: str,
    *,
    daily_series_fetcher: Optional[Callable[[str], Sequence[Mapping[str, Any]]]] = None,
) -> dict[str, Any]:
    """从 ClickHouse 实时计算与 AR4.8 回测 `_build_ar1_regimes` 100% 一致的五态择时结果（300s 缓存）。"""
    now_mono = time.monotonic()
    if (
        daily_series_fetcher is None
        and _AR1_REGIME_CACHE["payload"] is not None
        and _AR1_REGIME_CACHE["date_key"] == ref_date_str
        and now_mono < float(_AR1_REGIME_CACHE["expires_at"])
    ):
        return dict(_AR1_REGIME_CACHE["payload"])

    if daily_series_fetcher is not None:
        try:
            rows = daily_series_fetcher(ref_date_str)
            return compute_ar1_five_state_from_series(rows)
        except Exception as exc:
            return {"available": False, "reason": str(exc)}

    try:
        from services.mining.ar4_macro_service import _ch_query_df

        ref_dt = datetime.strptime(ref_date_str[:10], "%Y-%m-%d").date()
        since_idx = (ref_dt - timedelta(days=110)).strftime("%Y-%m-%d")
        since_stk = (ref_dt - timedelta(days=90)).strftime("%Y-%m-%d")
        # 严格只读已收盘日线（<= ref_date_str）
        idx_df = _ch_query_df(
            f"""
            SELECT toString(trade_date) AS trade_date, close AS idx_close
            FROM stock.kline_daily FINAL
            WHERE code = '000001.SH'
              AND trade_date >= '{since_idx}'
              AND trade_date <= '{ref_date_str[:10]}'
              AND close > 0
            ORDER BY trade_date
            """,
            timeout=10,
        )
        if idx_df is None or len(idx_df) < 21:
            return {"available": False, "reason": "ch_index_insufficient"}

        # 全市场 A 股（与 feature_store 相同口径：仅个股、排除指数）每日站上 MA20 宽度与总成交额
        brd_df = _ch_query_df(
            f"""
            WITH stock_ma AS (
                SELECT
                    code,
                    trade_date,
                    close,
                    amount,
                    avg(close) OVER (PARTITION BY code ORDER BY trade_date ROWS BETWEEN 19 PRECEDING AND CURRENT ROW) AS ma20,
                    count() OVER (PARTITION BY code ORDER BY trade_date ROWS BETWEEN 19 PRECEDING AND CURRENT ROW) AS cnt20
                FROM stock.kline_daily FINAL
                WHERE trade_date >= '{since_stk}'
                  AND trade_date <= '{ref_date_str[:10]}'
                  AND close > 0
                  AND (startsWith(code, '00') OR startsWith(code, '30') OR startsWith(code, '60') OR startsWith(code, '68'))
            )
            SELECT
                toString(trade_date) AS trade_date,
                round(avgIf(close > ma20, cnt20 >= 20) * 100.0, 2) AS above_ma20_pct,
                sum(amount) AS total_amt
            FROM stock_ma
            GROUP BY trade_date
            HAVING countIf(cnt20 >= 20) >= 1000
            ORDER BY trade_date
            """,
            timeout=15,
        )
        if brd_df is None or brd_df.empty:
            return {"available": False, "reason": "ch_breadth_empty"}

        merged = idx_df.merge(brd_df, on="trade_date", how="inner").tail(45)
        res = compute_ar1_five_state_from_series(merged.to_dict(orient="records"))
        if res.get("available"):
            _AR1_REGIME_CACHE["date_key"] = ref_date_str
            _AR1_REGIME_CACHE["expires_at"] = now_mono + 300.0
            _AR1_REGIME_CACHE["payload"] = dict(res)
        return res
    except Exception as exc:
        return {"available": False, "reason": str(exc)}
_TURNOVER_CACHE: dict[str, Any] = {"expires_at": 0.0, "date_key": None, "payload": None}
_INDEX_CACHE_TTL_SEC = 120.0


def _safe_float(v: Any) -> Optional[float]:
    if v in (None, "", "-"):
        return None
    try:
        f = float(v)
        return f if f == f else None
    except (TypeError, ValueError):
        return None


def _read_json_safe(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _parse_date(raw: Any) -> Optional[date]:
    s = str(raw or "").strip()
    if not s:
        return None
    digits = s.replace("-", "").replace("/", "")[:8]
    if len(digits) == 8 and digits.isdigit():
        try:
            return date(int(digits[:4]), int(digits[4:6]), int(digits[6:8]))
        except ValueError:
            return None
    return None


def _is_date_fresh(doc_date_raw: Any, ref_date: date, *, max_calendar_lag_days: int = 4) -> tuple[bool, Optional[int]]:
    """判断日期相对参考日是否新鲜（考虑周末/小长假，默认允许最多 4 自然日滞后）。"""
    d = _parse_date(doc_date_raw)
    if d is None:
        return False, None
    lag = (ref_date - d).days
    return (0 <= lag <= max_calendar_lag_days), lag


# ---------------------------------------------------------------------------
# 1. R51 N=2 指数周期确认算法（纯函数）
# ---------------------------------------------------------------------------

def compute_r51_index_regime(closes: Sequence[float], confirm_days: int = 2) -> dict[str, Any]:
    """根据按时间升序排列的指数收盘价序列，计算 MA5/10/20、60日动量与 R51 N=2 确认周期。"""
    vals = [float(x) for x in closes if _safe_float(x) is not None and float(x) > 0]
    n = len(vals)
    if n < 20:
        return {
            "status": "missing",
            "raw_regime": "unknown",
            "confirmed_regime": "unknown",
            "streak_days": 0,
            "close": vals[-1] if vals else None,
            "ma5": None,
            "ma10": None,
            "ma20": None,
            "index_mom60": None,
        }

    def _raw_at(idx: int) -> str:
        c = vals[idx]
        ma5 = sum(vals[idx - 4 : idx + 1]) / 5.0
        ma10 = sum(vals[idx - 9 : idx + 1]) / 10.0
        ma20 = sum(vals[idx - 19 : idx + 1]) / 20.0
        if ma5 > ma10 > ma20 and c >= ma5:
            return "up"
        if ma5 < ma10 < ma20 and c <= ma5:
            return "down"
        return "sideways"

    raw_series = [_raw_at(i) for i in range(19, n)]
    # 逐日推进 R51 N=2 确认状态
    confirmed = raw_series[0]
    pending: Optional[str] = None
    pending_count = 0
    for r in raw_series[1:]:
        if r == confirmed:
            pending = None
            pending_count = 0
        else:
            if r == pending:
                pending_count += 1
            else:
                pending = r
                pending_count = 1
            if pending_count >= confirm_days:
                confirmed = r
                pending = None
                pending_count = 0

    # 计算最新 raw 连续天数
    latest_raw = raw_series[-1]
    streak = 0
    for r in reversed(raw_series):
        if r == latest_raw:
            streak += 1
        else:
            break

    ma5 = round(sum(vals[-5:]) / 5.0, 2)
    ma10 = round(sum(vals[-10:]) / 10.0, 2)
    ma20 = round(sum(vals[-20:]) / 20.0, 2)
    mom60 = None
    if n >= 61 and vals[-61] > 0:
        mom60 = round((vals[-1] - vals[-61]) / vals[-61], 4)

    return {
        "status": "fresh",
        "raw_regime": latest_raw,
        "confirmed_regime": confirmed,
        "streak_days": streak,
        "close": round(vals[-1], 2),
        "ma5": ma5,
        "ma10": ma10,
        "ma20": ma20,
        "index_mom60": mom60,
    }


def _fetch_sh_index_closes_from_ch(ref_date_str: str) -> tuple[Optional[str], list[float]]:
    """直连 ClickHouse 获取上证指数近 85 个交易日收盘价（升序）。fail-safe。"""
    now_mono = time.monotonic()
    if (
        _INDEX_CACHE["payload"] is not None
        and _INDEX_CACHE["date_key"] == ref_date_str
        and now_mono < float(_INDEX_CACHE["expires_at"])
    ):
        return _INDEX_CACHE["payload"]

    try:
        import clickhouse_connect

        client = clickhouse_connect.get_client(
            host=os.getenv("AISTOCK_CLICKHOUSE_HOST", "127.0.0.1"),
            port=int(os.getenv("AISTOCK_CLICKHOUSE_PORT", "8123")),
            username=os.getenv("AISTOCK_CLICKHOUSE_USER", "default"),
            password=os.getenv("AISTOCK_CLICKHOUSE_PASSWORD", ""),
            database=os.getenv("AISTOCK_CLICKHOUSE_DATABASE", "stock"),
            connect_timeout=5,
            send_receive_timeout=15,
        )
        try:
            res = client.query(
                """
                SELECT trade_date, anyLast(close) AS close
                FROM stock.kline_daily
                WHERE code IN ('000001.SH', '999999.SH')
                  AND trade_date <= toDate({d:String})
                  AND trade_date >= toDate({d:String}) - 160
                GROUP BY trade_date
                ORDER BY trade_date ASC
                """,
                parameters={"d": ref_date_str},
            )
            rows = res.result_rows or []
        finally:
            client.close()

        if not rows:
            return None, []
        latest_dt = str(rows[-1][0])[:10]
        closes = [float(r[1]) for r in rows if r[1] is not None and float(r[1]) > 0]
        payload = (latest_dt, closes[-85:])
        _INDEX_CACHE["date_key"] = ref_date_str
        _INDEX_CACHE["payload"] = payload
        _INDEX_CACHE["expires_at"] = now_mono + _INDEX_CACHE_TTL_SEC
        return payload
    except Exception:
        return None, []


# ---------------------------------------------------------------------------
# 2. 各观测源读取器
# ---------------------------------------------------------------------------

def _load_latest_market_mood(ref_date: date, mood_dir: Optional[Path] = None) -> dict[str, Any]:
    directory = mood_dir or runtime_path("market_mood")
    if not directory.exists():
        return {"status": "missing", "reason": "market_mood 目录不存在"}

    files = sorted(directory.glob("20*.json"), reverse=True)
    for f in files[:5]:
        doc = _read_json_safe(f)
        if not doc:
            continue
        doc_date = doc.get("date") or f.stem
        final_blk = doc.get("final") if isinstance(doc.get("final"), dict) else None
        rt_blk = doc.get("realtime") if isinstance(doc.get("realtime"), dict) else None
        blk = final_blk or rt_blk
        if not blk:
            continue
        fresh, lag = _is_date_fresh(doc_date, ref_date, max_calendar_lag_days=4)
        lu = int(blk.get("limit_up_count") or 0)
        ld = int(blk.get("limit_down_count") or 0)
        broke = int(blk.get("broke_count") or 0)
        seal_rate = _safe_float(blk.get("seal_rate"))
        max_streak = int(blk.get("max_streak") or 0)

        # 情绪定性
        if ld >= 50 and ld > lu:
            mood_state = "freezing"
            mood_label = "退潮冰点"
        elif ld >= 30 or (seal_rate is not None and seal_rate < 0.55):
            mood_state = "weak"
            mood_label = "情绪偏弱"
        elif lu >= 60 and ld <= 15 and (seal_rate is None or seal_rate >= 0.70):
            mood_state = "warm"
            mood_label = "情绪活跃"
        else:
            mood_state = "neutral"
            mood_label = "情绪中性"

        return {
            "status": "fresh" if fresh else "stale",
            "date": str(doc_date),
            "lag_days": lag,
            "mode": "final" if final_blk else "realtime",
            "limit_up_count": lu,
            "limit_down_count": ld,
            "broke_count": broke,
            "seal_rate": round(seal_rate, 4) if seal_rate is not None else None,
            "max_streak": max_streak,
            "mood_state": mood_state,
            "mood_label": mood_label,
        }

    return {"status": "missing", "reason": "未找到有效 market_mood 快照"}


def _fetch_daily_market_turnover_from_ch(ref_date_str: str) -> Optional[dict[str, Any]]:
    """直连 ClickHouse 获取最近 6 个交易日全市场股票真实收盘成交额及 5 日量比。fail-safe。"""
    now_mono = time.monotonic()
    if (
        _TURNOVER_CACHE["payload"] is not None
        and _TURNOVER_CACHE["date_key"] == ref_date_str
        and now_mono < float(_TURNOVER_CACHE["expires_at"])
    ):
        return _TURNOVER_CACHE["payload"]

    try:
        import clickhouse_connect

        client = clickhouse_connect.get_client(
            host=os.getenv("AISTOCK_CLICKHOUSE_HOST", "127.0.0.1"),
            port=int(os.getenv("AISTOCK_CLICKHOUSE_PORT", "8123")),
            username=os.getenv("AISTOCK_CLICKHOUSE_USER", "default"),
            password=os.getenv("AISTOCK_CLICKHOUSE_PASSWORD", ""),
            database=os.getenv("AISTOCK_CLICKHOUSE_DATABASE", "stock"),
            connect_timeout=5,
            send_receive_timeout=15,
        )
        try:
            res = client.query(
                """
                SELECT trade_date, sum(amount) AS total_amt, count() AS cnt
                FROM (
                    SELECT code, trade_date, anyLast(amount) AS amount
                    FROM stock.kline_daily
                    WHERE trade_date <= toDate({d:String})
                      AND trade_date >= toDate({d:String}) - 25
                      AND (code LIKE '%.SH' OR code LIKE '%.SZ' OR code LIKE '%.BJ')
                      AND NOT (code LIKE '000%' AND code LIKE '%.SH')
                      AND NOT (code LIKE '399%' AND code LIKE '%.SZ')
                      AND NOT (code LIKE '880%' AND code LIKE '%.SH')
                      AND NOT (code LIKE '999%' AND code LIKE '%.SH')
                    GROUP BY code, trade_date
                )
                GROUP BY trade_date
                HAVING cnt >= 3000
                ORDER BY trade_date DESC
                LIMIT 6
                """,
                parameters={"d": ref_date_str},
            )
            rows = res.result_rows or []
        finally:
            client.close()

        if not rows:
            return None
        latest_dt = str(rows[0][0])[:10]
        latest_amt = float(rows[0][1] or 0.0)
        latest_cnt = int(rows[0][2] or 0)
        prev_amts = [float(r[1] or 0.0) for r in rows[1:6] if r[1] is not None and float(r[1]) > 0]
        ma5_amt = sum(prev_amts) / len(prev_amts) if prev_amts else None
        vol_ratio = round(latest_amt / ma5_amt, 2) if (ma5_amt and ma5_amt > 0) else None
        payload = {
            "trade_date": latest_dt,
            "amount": latest_amt,
            "trillion": round(latest_amt / 1e12, 2),
            "ma5_trillion": round(ma5_amt / 1e12, 2) if ma5_amt else None,
            "vol_ratio_5d": vol_ratio,
            "stock_count": latest_cnt,
        }
        _TURNOVER_CACHE["date_key"] = ref_date_str
        _TURNOVER_CACHE["payload"] = payload
        _TURNOVER_CACHE["expires_at"] = now_mono + _INDEX_CACHE_TTL_SEC
        return payload
    except Exception:
        return None


def _load_turnover_forecast(
    ref_date: date,
    forecast_dir: Optional[Path] = None,
    turnover_fetcher: Optional[Callable[[str], Optional[dict[str, Any]]]] = None,
) -> dict[str, Any]:
    ref_date_str = ref_date.strftime("%Y-%m-%d")
    fetcher = turnover_fetcher if turnover_fetcher is not None else _fetch_daily_market_turnover_from_ch
    daily = fetcher(ref_date_str)

    # 1. 最高优先级：若 ClickHouse 已有当日正式收盘成交额，绝不让上午盘中预测覆盖正式收盘！
    if daily and daily.get("amount") and str(daily.get("trade_date") or "")[:10] == ref_date_str:
        return {
            "status": "fresh",
            "mode": "daily_actual",
            "trade_date": ref_date_str,
            "as_of": None,
            "lag_days": 0,
            "forecast_amount": daily["amount"],
            "forecast_trillion": daily["trillion"],
            "ma5_trillion": daily.get("ma5_trillion"),
            "vol_ratio_5d": daily.get("vol_ratio_5d"),
            "stock_count": daily.get("stock_count"),
            "confidence": 1.0,
            "note": None,
        }

    # 2. 盘中窗口：仅当尚未过今日 15:05 盘后截断（或回放历史 ref_date）且当日预测新鲜时采用盘中预测
    now_bj = datetime.now(BJ_TZ)
    is_today_postclose = ref_date == now_bj.date() and (now_bj.hour, now_bj.minute) >= (15, 5)
    directory = forecast_dir or runtime_path("market_turnover_forecast")
    latest_file = directory / "latest.json"
    doc = _read_json_safe(latest_file)
    if doc and doc.get("available") and not is_today_postclose:
        td = doc.get("trade_date") or doc.get("as_of")
        # 仅当日盘中预测视为 fresh（滞后 0 天）
        fresh, lag = _is_date_fresh(td, ref_date, max_calendar_lag_days=0)
        if fresh:
            forecast_amt = _safe_float(doc.get("forecast_amount"))
            forecast_wan_yi = round(forecast_amt / 1e12, 2) if forecast_amt is not None else None
            return {
                "status": "fresh",
                "mode": "intraday_forecast",
                "trade_date": str(doc.get("trade_date") or ""),
                "as_of": doc.get("as_of"),
                "lag_days": lag,
                "forecast_amount": forecast_amt,
                "forecast_trillion": forecast_wan_yi,
                "vol_ratio_5d": None,
                "confidence": _safe_float(doc.get("confidence")),
                "note": None,
            }

    # 3. 盘后或盘中预测未刷新时，自动回退 ClickHouse 最新交易日全市场真实收盘成交额
    if daily and daily.get("amount"):
        fresh, lag = _is_date_fresh(daily.get("trade_date"), ref_date, max_calendar_lag_days=4)
        return {
            "status": "fresh" if fresh else "stale",
            "mode": "daily_actual",
            "trade_date": str(daily.get("trade_date") or ""),
            "as_of": None,
            "lag_days": lag,
            "forecast_amount": daily["amount"],
            "forecast_trillion": daily["trillion"],
            "ma5_trillion": daily.get("ma5_trillion"),
            "vol_ratio_5d": daily.get("vol_ratio_5d"),
            "stock_count": daily.get("stock_count"),
            "confidence": 1.0,
            "note": None if fresh else f"收盘成交额滞后（最后更新 {daily.get('trade_date')}）",
        }

    if doc and doc.get("available"):
        td = doc.get("trade_date") or doc.get("as_of")
        _, lag = _is_date_fresh(td, ref_date, max_calendar_lag_days=0)
        forecast_amt = _safe_float(doc.get("forecast_amount"))
        return {
            "status": "stale",
            "mode": "intraday_forecast_stale",
            "trade_date": str(doc.get("trade_date") or ""),
            "as_of": doc.get("as_of"),
            "lag_days": lag,
            "forecast_amount": forecast_amt,
            "forecast_trillion": round(forecast_amt / 1e12, 2) if forecast_amt is not None else None,
            "vol_ratio_5d": None,
            "confidence": _safe_float(doc.get("confidence")),
            "note": f"成交额预测已过期（最后更新 {doc.get('trade_date')}），已降权不参与打分",
        }

    return {"status": "missing", "mode": "missing", "reason": "无成交额预测及收盘成交额数据"}


# ---------------------------------------------------------------------------
# 3. 综合择时总闸门与 R51 水位联动（核心入口）
# ---------------------------------------------------------------------------

def evaluate_market_regime_gate(
    *,
    breadth: Optional[Mapping[str, Any]] = None,
    total_assets: Optional[float] = None,
    total_market_value: Optional[float] = None,
    today: Optional[date] = None,
    mood_dir: Optional[Path] = None,
    forecast_dir: Optional[Path] = None,
    index_fetcher: Optional[Callable[[str], tuple[Optional[str], list[float]]]] = None,
    turnover_fetcher: Optional[Callable[[str], Optional[dict[str, Any]]]] = None,
) -> dict[str, Any]:
    """综合四大观测源与双账号真实水位，产出 Phase 1A 大盘择时总闸门决策。"""
    ref_date = today or datetime.now(BJ_TZ).date()
    ref_date_str = ref_date.strftime("%Y-%m-%d")

    # 1. 市场宽度（生产无参调用时自动兜底读取最新 runtime/t_tracker/regime_*.json，避免各子系统口径分裂）
    b = dict(breadth or {})
    if not b and index_fetcher is None and mood_dir is None:
        try:
            t_dir = runtime_path("t_tracker")
            if t_dir.exists():
                for rf in sorted(t_dir.glob("regime_20*.json"), reverse=True)[:3]:
                    rdoc = _read_json_safe(rf)
                    if isinstance(rdoc.get("breadth"), Mapping) and rdoc["breadth"].get("above_ma20_pct") is not None:
                        b = dict(rdoc["breadth"])
                        break
        except Exception:  # noqa: BLE001
            pass
    ma20_pct = _safe_float(b.get("above_ma20_pct"))
    b_level = str(b.get("level") or "unknown").lower()
    b_date = b.get("date")
    if ma20_pct is not None or b_level in ("weak", "neutral", "strong"):
        b_fresh, b_lag = _is_date_fresh(b_date, ref_date, max_calendar_lag_days=4) if b_date else (True, 0)
        breadth_src = {
            "status": "fresh" if b_fresh else "stale",
            "date": b_date,
            "lag_days": b_lag,
            "level": b_level,
            "above_ma20_pct": ma20_pct,
            "above_ma5_pct": _safe_float(b.get("above_ma5_pct")),
            "hl_ratio": _safe_float(b.get("hl_ratio")),
        }
    else:
        breadth_src = {"status": "missing", "level": "unknown", "above_ma20_pct": None}

    # 2. 市场情绪
    mood_src = _load_latest_market_mood(ref_date, mood_dir=mood_dir)

    # 3. 上证指数 R51 v2.1（300股大样本实证最优：N=3 连续 3 日确认周期 + index_mom60）
    fetcher = index_fetcher or _fetch_sh_index_closes_from_ch
    idx_date, idx_closes = fetcher(ref_date_str)
    idx_r51 = compute_r51_index_regime(idx_closes, confirm_days=3)
    if idx_r51["status"] == "fresh":
        idx_fresh, idx_lag = _is_date_fresh(idx_date, ref_date, max_calendar_lag_days=4)
        idx_r51["status"] = "fresh" if idx_fresh else "stale"
        idx_r51["date"] = idx_date
        idx_r51["lag_days"] = idx_lag
        idx_r51["code"] = "000001.SH"
    else:
        idx_r51["date"] = idx_date
        idx_r51["code"] = "000001.SH"

    # 4. 成交额（盘中预测优先，盘后/过期自动回退 ClickHouse 最新真实收盘成交额）
    turnover_src = _load_turnover_forecast(ref_date, forecast_dir=forecast_dir, turnover_fetcher=turnover_fetcher)

    # 5. 三档综合判定（Fail-Closed）
    reasons: list[str] = []
    warnings: list[str] = []
    degraded = False

    core_fresh_count = sum(
        1 for s in (breadth_src, mood_src, idx_r51) if s.get("status") == "fresh"
    )
    if turnover_src.get("status") == "stale" and turnover_src.get("note"):
        warnings.append(str(turnover_src["note"]))
    if idx_r51.get("status") != "fresh":
        warnings.append("指数日线趋势源暂不可用或滞后，已保守处理")

    # 判定各项风险与进攻信号
    is_idx_down = idx_r51.get("status") == "fresh" and idx_r51.get("confirmed_regime") == "down"
    is_idx_up = idx_r51.get("status") == "fresh" and idx_r51.get("confirmed_regime") == "up"
    is_breadth_weak = breadth_src.get("status") == "fresh" and (
        breadth_src.get("level") == "weak"
        or (breadth_src.get("above_ma20_pct") is not None and float(breadth_src["above_ma20_pct"]) < 25.0)
    )
    is_breadth_strong = breadth_src.get("status") == "fresh" and (
        breadth_src.get("level") == "strong"
        or (breadth_src.get("above_ma20_pct") is not None and float(breadth_src["above_ma20_pct"]) >= 55.0)
    )
    is_mood_freezing = mood_src.get("status") == "fresh" and mood_src.get("mood_state") == "freezing"
    is_mood_weak = mood_src.get("status") == "fresh" and mood_src.get("mood_state") in ("freezing", "weak")
    is_mood_warm = mood_src.get("status") == "fresh" and mood_src.get("mood_state") == "warm"

    if core_fresh_count == 0:
        regime = "defensive"
        degraded = True
        reasons.append("核心市场源（宽度/情绪/指数）均缺失或过期，触发 fail-closed 防守保护")
    elif is_idx_down or is_breadth_weak or is_mood_freezing:
        regime = "defensive"
        if is_idx_down:
            reasons.append(f"上证指数五态趋势确认处于下降周期（连续 {idx_r51.get('streak_days')} 日）")
        if is_breadth_weak:
            reasons.append(f"全市场宽度弱势（站上MA20占比 {breadth_src.get('above_ma20_pct')}%）")
        if is_mood_freezing:
            reasons.append(
                f"市场情绪退潮冰点（跌停 {mood_src.get('limit_down_count')} 家 > 涨停 {mood_src.get('limit_up_count')} 家）"
            )
    elif (is_idx_up and is_breadth_strong and not is_mood_weak) or (is_idx_up and is_mood_warm and not is_breadth_weak):
        regime = "offensive"
        reasons.append("大盘五态状态机确认主升进攻周期（宽度/趋势/情绪共振），开放 AR4.8 国家队动态股仓")
    else:
        regime = "balanced"
        if is_mood_weak:
            reasons.append(
                f"情绪偏弱（跌停 {mood_src.get('limit_down_count')} 家、封板率 {round((mood_src.get('seal_rate') or 0) * 100, 1)}%），AR4.8 非进攻期清股切 AllVol_18% 逆波 ETF"
            )
        else:
            reasons.append("大盘五态状态机判定横盘平衡区，AR4.8 非进攻期个股 0% · 全切 AllVol_18% 逆波 ETF")

    # 额外检查 index_mom60（大盘60日动量过热参考）
    mom60 = idx_r51.get("index_mom60")
    if mom60 is not None and mom60 > 0.05:
        warnings.append(f"上证 60 日动量 {mom60 * 100:.1f}% > 5%（短线涨幅偏快，注意结合 ERP 与国家队分位控仓）")

    # 6. 映射 AR4.8 大盘五态细分与 A 股风险警戒水位
    # 生产实盘（未注入测试 mock index_fetcher / mood_dir 时）优先采用与 AR4.8 回测 `_build_ar1_regimes`
    # 100% 一致的五态滞回状态机（000001.SH + 全市场 MA20 宽度 + N=2 快防守 / N=3 稳进攻）。
    ar1_sm: dict[str, Any] = {"available": False}
    if index_fetcher is None and mood_dir is None:
        ar1_sm = evaluate_ar1_five_state_regime(ref_date_str)
        if ar1_sm.get("available"):
            regime = str(ar1_sm["regime"])
            ar1_dt = str(ar1_sm.get("trade_date") or "").strip()
            b_dt = str(breadth_src.get("date") or "").strip()
            should_refresh_breadth = ar1_sm.get("above_ma20_pct") is not None and (
                breadth_src.get("above_ma20_pct") is None
                or (ar1_dt and (not b_dt or ar1_dt > b_dt))
            )
            if should_refresh_breadth:
                ma20_new = float(ar1_sm["above_ma20_pct"])
                breadth_src["above_ma20_pct"] = ma20_new
                if ar1_dt:
                    breadth_src["date"] = ar1_dt
                breadth_src["status"] = "fresh"
                breadth_src["lag_days"] = 0
                breadth_src["level"] = (
                    "weak" if ma20_new < 25.0 else ("strong" if ma20_new >= 55.0 else "neutral")
                )
            reasons.insert(
                0,
                f"AR1 五态状态机({ar1_sm['trade_date']})确认 `{ar1_sm['phase_5']}`"
                f"（上证20d动量 {ar1_sm['idx_mom20_pct']:+.2f}% · 宽度 {ar1_sm['above_ma20_pct']:.2f}% · "
                f"N=2防守={ar1_sm['def2_confirmed']} / N=3进攻={ar1_sm['off3_confirmed']}）",
            )

    allow_new_mainwave = regime != "defensive"

    # 五态细分识别（若 AR1 状态机可用则直接采用其五态；否则回退三档+情绪细分）
    ld_cnt = int(mood_src.get("limit_down_count") or 0) if mood_src.get("status") == "fresh" else 0
    lu_cnt = int(mood_src.get("limit_up_count") or 0) if mood_src.get("status") == "fresh" else 0
    sr_val = _safe_float(mood_src.get("seal_rate")) if mood_src.get("status") == "fresh" else None
    ma20_val = _safe_float(breadth_src.get("above_ma20_pct")) if breadth_src.get("status") == "fresh" else None

    if ar1_sm.get("available"):
        phase_5 = str(ar1_sm["phase_5"])
        if phase_5 == "extreme_panic":
            regime_label = "极端防守·恐慌冰点"
            tone = "red"
            action_summary = "AR4.8 实证：个股硬锁 0%（严禁左侧抢跑）· 100% 切入 AllVol_18% 逆波 ETF + 南向港科滤网；宽度≤18%进入冰点戒备，待双创 30m 右侧阳线确认再触发反抽"
        elif phase_5 == "extreme_offensive":
            regime_label = "极端进攻·情绪高潮"
            tone = "emerald"
            action_summary = "AR4.8 实证：维持国家队动态股仓上限（0/35/50/65%）顺势持有 + 同步盯防 ERP<5% 逃顶警戒"
        else:
            meta_map = {
                "offensive": ("主升进攻·趋势上升", "emerald", "AR4.8 实证（右侧进攻窗）：按国家队250日分位动态调节股仓（0/35/50/65%）配 CleanDual AB混合个股 + 剩余配 A股宽基 Top2 ETF"),
                "balanced": ("横盘平衡·结构轮动", "amber", "AR4.8 实证（横盘平衡态）：停止新开进攻个股（已有进攻趋势持仓按日收盘-10%追踪继续持有），其余资金配 AllVol_18% 非A股逆波 ETF"),
                "defensive": ("防守退潮·趋势下跌", "red", "AR4.8 实证（防守退潮浪）：个股硬锁 0%，非目标旧股清退并切入 AllVol_18% 逆波 ETF"),
            }
            regime_label, tone, action_summary = meta_map[regime]
    elif regime == "defensive" and ld_cnt >= 80 and ld_cnt > lu_cnt and (ma20_val is None or ma20_val <= 18.0):
        phase_5 = "extreme_panic"
        regime_label = "极端防守·恐慌冰点"
        tone = "red"
        action_summary = "AR4.8 实证：个股硬锁 0%（严禁左侧抢跑）· 100% 切入 AllVol_18% 逆波 ETF + 南向港科滤网；宽度≤18%进入冰点戒备，待双创右侧阳线确认再触发反抽"
    elif regime == "offensive" and lu_cnt >= 80 and (sr_val is None or sr_val >= 0.75) and (ma20_val is None or ma20_val >= 65.0):
        phase_5 = "extreme_offensive"
        regime_label = "极端进攻·情绪高潮"
        tone = "emerald"
        action_summary = "AR4.8 实证：维持国家队动态股仓上限（0/35/50/65%）顺势持有 + 同步盯防 ERP<5% 逃顶警戒与高潮转分歧"
    else:
        phase_5 = regime
        meta_map = {
            "offensive": ("主升进攻·趋势上升", "emerald", "AR4.8 实证（右侧进攻窗）：按国家队250日分位动态调节股仓（0/35/50/65%）配 CleanDual AB混合个股 + 剩余配 A股宽基 Top2 ETF"),
            "balanced": ("横盘平衡·结构轮动", "amber", "AR4.8 实证（非进攻震荡态）：退出进攻即清股（0%），100% 切入 AllVol_18% 非A股逆波 ETF"),
            "defensive": ("防守退潮·趋势下跌", "red", "AR4.8 实证（防守退潮浪）：个股硬锁 0%，非目标旧股按 ≤30%/日 分步清退并切入 AllVol_18% 逆波 ETF"),
        }
        regime_label, tone, action_summary = meta_map[regime]

    target_cap = AR1_POSITION_CAPS.get(phase_5, AR1_POSITION_CAPS[regime])

    assets_val = _safe_float(total_assets)
    mv_val = _safe_float(total_market_value)
    actual_ratio = None
    gap_ratio = None
    rebalance_status = "unknown"
    rebalance_advice = "暂无双账号总资产数据，无法核对实际水位"

    if assets_val is not None and assets_val > 0 and mv_val is not None and mv_val >= 0:
        actual_ratio = round(mv_val / assets_val, 4)
        gap_ratio = round(actual_ratio - target_cap, 4)
        if gap_ratio > AR1_DEADBAND_RATIO:
            step_pct = min(round(gap_ratio * 100, 1), round(AR1_MAX_STEP_RATIO * 100, 1))
            rebalance_status = "overweight"
            rebalance_advice = (
                f"当前实际水位 {actual_ratio * 100:.1f}% 高于 A 股风险警戒线 {target_cap * 100:.0f}%（超配 {gap_ratio * 100:.1f}%）："
                f"按 AR4.8 平稳调仓纪律，次日开盘/盘中分步清退非目标个股 ≤{step_pct:.1f}%，回款无缝切入 Top2 逆波 ETF"
            )
        elif gap_ratio < -AR1_DEADBAND_RATIO and allow_new_mainwave:
            step_pct = min(round(abs(gap_ratio) * 100, 1), round(AR1_MAX_STEP_RATIO * 100, 1))
            rebalance_status = "underweight"
            rebalance_advice = (
                f"当前实际水位 {actual_ratio * 100:.1f}% 低于目标水位 {target_cap * 100:.0f}%："
                f"按 AR4.8 纪律，次日开盘/盘中按顶部精确买卖单分步加仓 ≤{step_pct:.1f}%（含 Top2 逆波 ETF）"
            )
        else:
            rebalance_status = "aligned"
            rebalance_advice = (
                f"当前实际水位 {actual_ratio * 100:.1f}% 符合 A 股风险警戒要求（≤{target_cap * 100:.0f}%），"
                "按顶部 AR4.8 最终执行单维持目标配比与止损纪律"
            )

    return {
        "schema": "g3_market_regime_gate/1",
        "decision_framework": "AR4.8",
        "as_of": datetime.now(BJ_TZ).isoformat(timespec="seconds"),
        "ref_date": ref_date_str,
        "regime": regime,
        "phase_5": phase_5,
        "regime_label": regime_label,
        "tone": tone,
        "degraded": degraded,
        "target_position_cap": target_cap,
        "target_position_cap_pct": round(target_cap * 100, 1),
        "allow_new_mainwave": allow_new_mainwave,
        "action_summary": action_summary,
        "reasons": reasons,
        "warnings": warnings,
        "r51_waterline": {
            "actual_ratio": actual_ratio,
            "actual_pct": round(actual_ratio * 100, 1) if actual_ratio is not None else None,
            "target_cap_ratio": target_cap,
            "target_cap_pct": round(target_cap * 100, 1),
            "gap_ratio": gap_ratio,
            "gap_pct": round(gap_ratio * 100, 1) if gap_ratio is not None else None,
            "max_step_pct": round(R51_MAX_STEP_RATIO * 100, 1),
            "status": rebalance_status,
            "advice": rebalance_advice,
        },
        "sources": {
            "breadth": breadth_src,
            "market_mood": mood_src,
            "index_r51": idx_r51,
            "turnover_forecast": turnover_src,
            "ar1_state_machine": ar1_sm,
        },
    }
