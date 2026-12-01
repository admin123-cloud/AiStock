# -*- coding: utf-8 -*-
"""AR4.7 CleanDual 生产解耦服务（离线盘后增量推理 + 在线毫秒读取 + Fail-Closed 降级 + 双通道告警）。

架构铁律：
1. `aistock-backend` 保持零 `lightgbm`/`polars` 依赖：本模块顶层仅导入标准库与 pandas/numpy/pyarrow，
   `lightgbm` 与 `polars` 严格延迟导入在 Worker 盘后推理函数内；
2. 盘后预计算（`aistock-pipeline-runner` 每日 17:40）：只读 ClickHouse 近 115 交易日算全市场 93 因果特征，
   加载经 SHA256 校验的 Purged 6 模型固化包（`base60_mse` 3种子 + `v2_ranker` 3种子），
   原子写入 `runtime_path("mining_cache") / "ar47_scores" / {YYYY-MM-DD.json, latest.json}`；
3. 在线消费（`aistock-backend` 毫秒读取）：严格核验 `trade_date == latest_dt`、`liq200_count >= 1000`、
   `model_sha_ok == True`，任一不达标即 Fail-Closed 自动降级回 `AR4.6` 原始分（绝不混用陈旧分数）；
4. 故障告警严格执行微信（`ilink_bridge`）+ QQ 邮箱（`qq_email`）双通道铁律。
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import secrets
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

import numpy as np
import pandas as pd
import pyarrow.parquet as pq

from utils.common.paths import artifacts_root, runtime_path

BJ_TZ = timezone(timedelta(hours=8))
DEFAULT_CLEANDUAL_ALPHA = 0.60
MIN_VALID_LIQ_STOCKS = 1000
MAX_SCORE_PAYLOAD_AGE_DAYS = 7

AR47_BASE60_FEATURES: tuple[str, ...] = (
    "rs_20d_vs_hs300", "np_yoy_pct",
    "corr_pv_5d", "corr_pv_10d", "corr_pv_20d", "corr_ret_dv_10d", "corr_ret_dv_20d",
    "rsv_20d", "rsv_60d", "kmid_10d", "kmid_20d", "shadow_imbal_10d", "shadow_imbal_20d",
    "vol_up_down_20d", "amt_ratio_5_20", "amt_cv_20d",
    "neg_ret_std_20d", "neg_ret_std_60d", "vol_compress_5_20", "neg_downside_vol_20d",
    "neg_ret_skew_20d", "neg_max_ret_20d", "amihud_illiq_20d", "illiq_improve_5_20",
    "neg_beta_60d", "neg_idio_vol_20d", "vol_of_vol_20d",
    "mom_skip3_20d", "mom_skip5_60d", "rev_3d", "rev_5d", "frog_in_pan_20d",
    "up_days_ratio_20d", "resid_mom_20d", "ind_neut_ret_5d", "ind_neut_ret_20d",
    "ind_neut_rev_5d", "intra_ret_20d", "neg_overnight_ret_20d", "intra_minus_on_20d",
    "dd_from_high20_pct", "ma_slope_20d",
    "vwap_dev_5d", "vwap_dev_20d", "pm_minus_am_5d", "pm_minus_am_20d",
    "tail30m_ret_5d", "tail30m_ret_20d", "tail_amt_share_20d", "neg_intra_std_30m_20d",
    "up_30m_ratio_20d",
    "pit_roe", "pit_gm", "pit_np_accel", "pit_rev_accel", "pit_gm_chg",
    "pit_roe_x_gm", "pit_np_qoq", "pit_freshness", "pit_fc_surprise",
)

AR47_V2_NEW31_FEATURES: tuple[str, ...] = (
    "smart_money_10d", "smart_money_20d", "intra_ibs_5d", "intra_ibs_20d",
    "am_hi_hold_10d", "amt_time_center_20d", "intra_up_dn_vol_diff_20d",
    "tail30m_ret_x_share_10d", "intra_worst_30m_20d", "intra_corr_ra_20d",
    "ind_rs20_mean", "ind_breadth_ma20", "ind_amt_share_accel",
    "ind_rank_rs20", "ind_rank_np_yoy", "ind_lead_x_breadth", "ind_rs20_spread",
    "pit_ep_ann", "pit_ep_ind_rank", "pit_peg_inv", "pit_deduct_ratio",
    "pit_net_margin", "pit_nm_chg", "pit_op_leverage", "pit_fc_certainty",
    "pit_fc_surprise_floor", "pit_pead_drift_30d",
    "dist_ma60_pct", "ma20_vs_ma60_pct", "vol_trend_5_60", "ret_60d_sharpe",
)

AR47_ALL91_FEATURES: tuple[str, ...] = AR47_BASE60_FEATURES + AR47_V2_NEW31_FEATURES


def ar47_scores_dir(base_dir: Optional[Path] = None) -> Path:
    d = base_dir if base_dir is not None else (runtime_path("mining_cache") / "ar47_scores")
    d.mkdir(parents=True, exist_ok=True)
    return d


def ar47_models_dir(base_dir: Optional[Path] = None) -> Path:
    if base_dir is not None:
        return base_dir
    env_p = os.getenv("AISTOCK_AR47_MODELS_DIR", "").strip()
    if env_p:
        return Path(env_p)
    prod_dir = artifacts_root() / "ar47_models"
    if (prod_dir / "latest" / "manifest.json").exists():
        return prod_dir
    # 兼容研发期影子模型目录回退（只读）
    shadow_dir = artifacts_root() / "factor_mining" / "shadow" / "models"
    if (shadow_dir / "latest" / "manifest.json").exists():
        return shadow_dir
    return prod_dir


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{secrets.token_hex(3)}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def send_ar47_dual_channel_alert(
    title: str,
    body: str,
    *,
    cooldown_key: str = "ar47_fault",
    cooldown_sec: float = 1800.0,
    scores_dir: Optional[Path] = None,
    notify_fn: Any = None,
) -> dict[str, Any]:
    """严格遵循故障告警双通道铁律：同时推送微信（ilink_bridge）与 QQ 邮箱（qq_email）。"""
    sdir = ar47_scores_dir(scores_dir)
    state_file = sdir / "alert_cooldown.json"
    st: dict[str, Any] = {}
    if state_file.is_file():
        try:
            st = json.loads(state_file.read_text(encoding="utf-8"))
        except Exception:
            st = {}

    now_ts = time.time()
    last_ts = float(st.get(cooldown_key) or 0.0)
    if cooldown_sec > 0 and (now_ts - last_ts) < cooldown_sec:
        return {"ok": True, "skipped": True, "reason": "cooldown"}

    outcomes: dict[str, Any] = {}
    if notify_fn is not None:
        outcomes["wechat"] = notify_fn("ilink_bridge", title, body)
        outcomes["qq_email"] = notify_fn("qq_email", title, body)
    else:
        try:
            from services.trading.t_notify import load_notify_config, send_wechat_notification

            base_cfg = load_notify_config()
            outcomes["wechat"] = send_wechat_notification(title, body, config={**base_cfg, "channel": "ilink_bridge"})
            outcomes["qq_email"] = send_wechat_notification(title, body, config={**base_cfg, "channel": "qq_email"})
        except Exception as exc:  # noqa: BLE001
            outcomes["error"] = f"{type(exc).__name__}: {exc}"

    st[cooldown_key] = now_ts
    st[f"{cooldown_key}_at"] = datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S")
    _atomic_write_json(state_file, st)
    return {"ok": True, "skipped": False, "outcomes": outcomes}


# ==============================================================================
# 1. 在线后端毫秒级读取 + Fail-Closed 强校验 + 进攻腿重排（零 ML 依赖）
# ==============================================================================

def load_ar47_daily_scores(
    *,
    expected_trade_date: Optional[str] = None,
    min_liq_count: int = MIN_VALID_LIQ_STOCKS,
    scores_dir: Optional[Path] = None,
) -> dict[str, Any]:
    """在线读取当日 AR4.7 CleanDual 预计算打分快照；任何日期错位/损坏均 Fail-Closed 降级回 AR4.6。"""
    sdir = ar47_scores_dir(scores_dir)
    candidates: list[Path] = []
    if expected_trade_date:
        candidates.append(sdir / f"{expected_trade_date}.json")
    candidates.append(sdir / "latest.json")

    doc: Optional[dict[str, Any]] = None
    loaded_path: Optional[Path] = None
    for p in candidates:
        if p.is_file():
            try:
                raw = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    doc = raw
                    loaded_path = p
                    break
            except Exception as exc:  # noqa: BLE001
                return {
                    "available": False,
                    "fallback_to_ar46": True,
                    "reason": f"AR4.8 CleanDual 打分快照解析失败({p.name}): {exc}",
                    "scores_by_code": {},
                }

    if doc is None:
        return {
            "available": False,
            "fallback_to_ar46": True,
            "reason": "未找到 AR4.8 CleanDual 盘后打分快照（ar47_scores/latest.json 缺失），自动降级 AR4.6 基线",
            "scores_by_code": {},
        }

    score_date = str(doc.get("trade_date") or "")
    if expected_trade_date and score_date != expected_trade_date:
        return {
            "available": False,
            "fallback_to_ar46": True,
            "score_date": score_date,
            "expected_trade_date": expected_trade_date,
            "reason": f"AR4.8 CleanDual 打分快照日期滞后（快照={score_date} != 雷达={expected_trade_date}），Fail-Closed 自动降级 AR4.6",
            "scores_by_code": {},
        }

    if not bool(doc.get("model_sha_ok", False)):
        return {
            "available": False,
            "fallback_to_ar46": True,
            "score_date": score_date,
            "reason": "AR4.8 CleanDual 模型包 SHA256 校验未通过，Fail-Closed 自动降级 AR4.6",
            "scores_by_code": {},
        }

    scores_map = doc.get("scores_by_code")
    if not isinstance(scores_map, dict) or len(scores_map) < int(min_liq_count):
        cnt = len(scores_map) if isinstance(scores_map, dict) else 0
        return {
            "available": False,
            "fallback_to_ar46": True,
            "score_date": score_date,
            "reason": f"AR4.8 CleanDual 有效流动性覆盖不足（{cnt} < {min_liq_count}），Fail-Closed 自动降级 AR4.6",
            "scores_by_code": {},
        }

    return {
        "available": True,
        "fallback_to_ar46": False,
        "trade_date": score_date,
        "model_version": str(doc.get("model_version") or "cleandual"),
        "model_as_of_date": str(doc.get("model_as_of_date") or ""),
        "generated_at_bj": str(doc.get("generated_at_bj") or ""),
        "liq200_count": int(doc.get("liq200_count") or len(scores_map)),
        "feature_min_cov_pct": doc.get("feature_min_cov_pct"),
        "loaded_from": str(loaded_path) if loaded_path else "",
        "scores_by_code": scores_map,
    }


def apply_cleandual_offensive_rerank(
    sub_df: pd.DataFrame,
    scores_by_code: Mapping[str, Mapping[str, Any]],
    *,
    alpha: float = DEFAULT_CLEANDUAL_ALPHA,
) -> pd.DataFrame:
    """将预计算的 CleanDual 融合分按权重 `alpha`（默认 0.60）注入进攻腿 F2A/F3A 合格池排序。"""
    if sub_df is None or sub_df.empty:
        return pd.DataFrame() if sub_df is None else sub_df.copy()

    out = sub_df.copy()
    base_s = pd.to_numeric(out["score"], errors="coerce").fillna(0.5)
    out["ar47_base_score"] = base_s

    cd_vals: list[float] = []
    b60_vals: list[float] = []
    rnk_vals: list[float] = []
    ded_vals: list[float] = []
    fc_vals: list[float] = []
    for raw_code in out["code"].astype(str):
        c6 = raw_code.split(".")[0].zfill(6)
        rec = scores_by_code.get(raw_code) or scores_by_code.get(c6)
        if isinstance(rec, Mapping):
            cd_vals.append(float(rec["cleandual_score"]) if rec.get("cleandual_score") is not None else np.nan)
            b60_vals.append(float(rec["rank_base60_mse"]) * 100.0 if rec.get("rank_base60_mse") is not None else np.nan)
            rnk_vals.append(float(rec["rank_v2_ranker"]) * 100.0 if rec.get("rank_v2_ranker") is not None else np.nan)
            ded_vals.append(float(rec["pit_deduct_ratio"]) if rec.get("pit_deduct_ratio") is not None else np.nan)
            fc_vals.append(float(rec["pit_fc_surprise"]) if rec.get("pit_fc_surprise") is not None else np.nan)
        else:
            cd_vals.append(np.nan)
            b60_vals.append(np.nan)
            rnk_vals.append(np.nan)
            ded_vals.append(np.nan)
            fc_vals.append(np.nan)

    cd_s = pd.Series(cd_vals, index=out.index, dtype=np.float64)
    out["ar47_cleandual_pct"] = (cd_s * 100.0).astype(np.float32)
    out["ar47_base60_pct"] = pd.Series(b60_vals, index=out.index, dtype=np.float32)
    out["ar47_ranker_pct"] = pd.Series(rnk_vals, index=out.index, dtype=np.float32)
    out["ar47_deduct_ratio"] = pd.Series(ded_vals, index=out.index, dtype=np.float32)
    out["ar47_fc_surprise"] = pd.Series(fc_vals, index=out.index, dtype=np.float32)

    if len(out) >= 2 and cd_s.notna().sum() >= 2:
        pool_rk = cd_s.rank(pct=True).fillna(0.5)
    else:
        pool_rk = pd.Series(0.5, index=out.index)
    out["ar47_pool_rank_pct"] = (pool_rk * 100.0).astype(np.float32)
    out["score"] = (base_s + float(alpha) * pool_rk).astype(np.float64)
    return out.sort_values("score", ascending=False)


# ==============================================================================
# 2. Worker 盘后秒级增量 93 因子计算与 CleanDual 推理落盘（延迟导入 lightgbm/polars）
# ==============================================================================

def _ch_query_df(sql: str, timeout: int = 120) -> pd.DataFrame:
    sql_clean = sql.strip()
    head = sql_clean.lstrip("(").upper()
    if not (head.startswith("SELECT") or head.startswith("WITH")):
        raise ValueError("仅允许只读 SELECT / WITH 查询")
    host = (os.environ.get("AISTOCK_CLICKHOUSE_HOST") or "127.0.0.1").strip()
    port = (os.environ.get("AISTOCK_CLICKHOUSE_PORT") or "8123").strip()
    payload = (sql_clean + "\nFORMAT Parquet").encode("utf-8")
    req = urllib.request.Request(f"http://{host}:{port}/", data=payload, method="POST")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=timeout) as resp:
        raw = resp.read()
    if not raw:
        return pd.DataFrame()
    return pq.read_table(io.BytesIO(raw)).to_pandas()


def resolve_safe_closed_trade_date(explicit_end_date: Optional[str] = None) -> str:
    """盘中未收盘保护铁律：交易日 15:05 前自动过滤未收盘当日 bar。"""
    now_bj = datetime.now(BJ_TZ)
    today_str = now_bj.strftime("%Y-%m-%d")
    is_before_close = (now_bj.hour < 15) or (now_bj.hour == 15 and now_bj.minute < 5)
    if explicit_end_date:
        cond = f"trade_date < '{today_str}'" if (explicit_end_date >= today_str and is_before_close) else f"trade_date <= '{explicit_end_date}'"
    else:
        cond = f"trade_date < '{today_str}'" if is_before_close else f"trade_date <= '{today_str}'"
    df = _ch_query_df(
        f"SELECT toString(max(trade_date)) AS mx FROM stock.kline_daily FINAL WHERE code = '000300.SH' AND {cond}",
        timeout=30,
    )
    latest = str(df.iloc[0]["mx"])
    if len(latest) != 10 or not latest.startswith("20"):
        raise RuntimeError(f"无法确定有效已收盘交易日: {latest}")
    return latest


def _compute_causal_adj_factor(kline_df: pd.DataFrame, div_df: pd.DataFrame) -> np.ndarray:
    if div_df.empty:
        return np.ones(len(kline_df), dtype=np.float64)
    div_agg = div_df.groupby(["code", "ex_date"], as_index=False).agg(
        bonus_per_10=("bonus_per_10", "sum"), cash_per_10=("cash_per_10", "sum")
    )
    tmp = kline_df[["code", "trade_date", "prev_close"]].merge(
        div_agg, left_on=["code", "trade_date"], right_on=["code", "ex_date"], how="left"
    )
    b10 = tmp["bonus_per_10"].fillna(0.0).to_numpy(dtype=np.float64)
    c10 = tmp["cash_per_10"].fillna(0.0).to_numpy(dtype=np.float64)
    pc = tmp["prev_close"].fillna(0.0).to_numpy(dtype=np.float64)
    valid = ((b10 > 0.0) | (c10 > 0.0)) & (pc > 0.0)
    daily_mult = np.ones(len(tmp), dtype=np.float64)
    p_ex = np.maximum((pc[valid] - c10[valid] / 10.0) / (1.0 + b10[valid] / 10.0), pc[valid] * 0.15)
    daily_mult[valid] = np.clip(pc[valid] / p_ex, 0.5, 5.0)
    tmp["_mult"] = daily_mult
    return tmp.groupby("code", sort=False)["_mult"].cumprod().to_numpy(dtype=np.float64)


def _fetch_30m_window(start_dt: str, end_dt: str) -> pd.DataFrame:
    sql = f"""
    SELECT
        code, trade_date,
        toUInt8(bar_cnt) AS bar_cnt,
        toFloat32(if(open_0 > 0 AND c_1130 > 0, c_1130 / open_0 - 1.0, nan)) AS ret_am_30m,
        toFloat32(if(o_1330 > 0 AND close_last > 0, close_last / o_1330 - 1.0, nan)) AS ret_pm_30m,
        toFloat32(if(o_1500 > 0 AND close_last > 0, close_last / o_1500 - 1.0, nan)) AS tail30m_ret,
        toFloat32(amt_first30 / (sum_amt + 1.0)) AS first30m_amt_share,
        toFloat32(amt_last30 / (sum_amt + 1.0)) AS last30m_amt_share,
        toFloat32(amt_pm / (sum_amt + 1.0)) AS pm_amt_share,
        toFloat32(intra_std_30m) AS intra_std_30m,
        toFloat32(up_bars_30m / greatest(bar_cnt, 1)) AS up_30m_ratio,
        toFloat32(
            if(
                sum_vol > 0 AND sum_amt > 0 AND close_last > 0
                AND (close_last / (sum_amt / (sum_vol * 100.0))) > 0.70
                AND (close_last / (sum_amt / (sum_vol * 100.0))) < 1.30,
                close_last / (sum_amt / (sum_vol * 100.0)) - 1.0,
                nan
            )
        ) AS close_vs_vwap_30m,
        toFloat32(
            if(
                sum_amt > 0 AND sum_vol > 0 AND smart_vol > 0,
                (smart_amt / (smart_vol * 100.0)) / (sum_amt / (sum_vol * 100.0)) - 1.0,
                nan
            )
        ) AS smart_vwap_diff,
        toFloat32(if(day_hi > day_lo AND day_hi > 0, (close_last - day_lo) / (day_hi - day_lo), 0.5)) AS intra_ibs,
        toFloat32(if(am_hi > 0 AND close_last > 0, close_last / am_hi - 1.0, nan)) AS am_hi_hold,
        toFloat32(if(sum_amt > 0, weighted_bar_idx / sum_amt, 4.5)) AS amt_time_center,
        toFloat32(up_vol_30m - dn_vol_30m) AS intra_up_dn_vol_diff,
        toFloat32(tail_ret_raw * tail_share_raw) AS tail30m_ret_x_share,
        toFloat32(worst_bar_ret) AS intra_worst_30m,
        toFloat32(corr_ra) AS intra_corr_ra
    FROM (
        SELECT
            code, toString(toDate(dt)) AS trade_date,
            count() AS bar_cnt,
            argMin(open, dt) AS open_0, argMax(close, dt) AS close_last,
            argMinIf(close, dt, formatDateTime(dt, '%H:%i') = '11:30') AS c_1130,
            argMinIf(open, dt, formatDateTime(dt, '%H:%i') = '13:30') AS o_1330,
            argMinIf(open, dt, formatDateTime(dt, '%H:%i') = '15:00') AS o_1500,
            max(high) AS day_hi, min(low) AS day_lo,
            maxIf(high, formatDateTime(dt, '%H:%i') <= '11:30') AS am_hi,
            sum(amount) AS sum_amt, sum(volume) AS sum_vol,
            sumIf(amount, formatDateTime(dt, '%H:%i') = '10:00') AS amt_first30,
            sumIf(amount, formatDateTime(dt, '%H:%i') = '15:00') AS amt_last30,
            sumIf(amount, formatDateTime(dt, '%H:%i') >= '13:30') AS amt_pm,
            stddevPop(bar_ret) AS intra_std_30m,
            countIf(close > open) AS up_bars_30m,
            sum(
                amount * multiIf(
                    formatDateTime(dt, '%H:%i') = '10:00', 1.0,
                    formatDateTime(dt, '%H:%i') = '10:30', 2.0,
                    formatDateTime(dt, '%H:%i') = '11:00', 3.0,
                    formatDateTime(dt, '%H:%i') = '11:30', 4.0,
                    formatDateTime(dt, '%H:%i') = '13:30', 5.0,
                    formatDateTime(dt, '%H:%i') = '14:00', 6.0,
                    formatDateTime(dt, '%H:%i') = '14:30', 7.0,
                    8.0
                )
            ) AS weighted_bar_idx,
            sqrt(coalesce(avgIf(pow(bar_ret, 2), bar_ret > 0), 0.0)) AS up_vol_30m,
            sqrt(coalesce(avgIf(pow(bar_ret, 2), bar_ret < 0), 0.0)) AS dn_vol_30m,
            min(bar_ret) AS worst_bar_ret,
            if(argMinIf(open, dt, formatDateTime(dt, '%H:%i') = '15:00') > 0, argMax(close, dt) / argMinIf(open, dt, formatDateTime(dt, '%H:%i') = '15:00') - 1.0, 0.0) AS tail_ret_raw,
            if(sum(amount) > 0, sumIf(amount, formatDateTime(dt, '%H:%i') = '15:00') / sum(amount), 0.0) AS tail_share_raw,
            coalesce(corr(bar_ret, log1p(greatest(amount, 0.0))), 0.0) AS corr_ra,
            arraySum(arraySlice(arrayReverseSort(x -> x.1, groupArray((smart_s, amount))), 1, 2).2) AS smart_amt,
            arraySum(arraySlice(arrayReverseSort(x -> x.1, groupArray((smart_s, volume))), 1, 2).2) AS smart_vol
        FROM (
            SELECT
                code, dt, open, high, low, close, volume, amount,
                if(open > 0, (close - open) / open, 0.0) AS bar_ret,
                if(open > 0 AND amount > 0, abs((close - open) / open) / sqrt(amount + 1.0), 0.0) AS smart_s
            FROM (
                SELECT
                    assumeNotNull(code) AS code,
                    assumeNotNull(datetime) AS dt,
                    argMax(assumeNotNull(open), coalesce(created_at, toDateTime('1970-01-01 00:00:00'))) AS open,
                    argMax(assumeNotNull(high), coalesce(created_at, toDateTime('1970-01-01 00:00:00'))) AS high,
                    argMax(assumeNotNull(low), coalesce(created_at, toDateTime('1970-01-01 00:00:00'))) AS low,
                    argMax(assumeNotNull(close), coalesce(created_at, toDateTime('1970-01-01 00:00:00'))) AS close,
                    argMax(assumeNotNull(volume), coalesce(created_at, toDateTime('1970-01-01 00:00:00'))) AS volume,
                    argMax(assumeNotNull(amount), coalesce(created_at, toDateTime('1970-01-01 00:00:00'))) AS amount
                FROM stock.kline_minute_30
                WHERE datetime >= '{start_dt} 00:00:00'
                  AND datetime <= '{end_dt} 23:59:59'
                  AND code IN (
                      SELECT code FROM stock.stocks FINAL
                      WHERE type = 'stock' AND quit = 0 AND st = 0 AND listing_status = 'active'
                  )
                GROUP BY code, dt
                SETTINGS optimize_aggregation_in_order = 1
            )
        )
        GROUP BY code, trade_date
        SETTINGS optimize_aggregation_in_order = 1, max_bytes_before_external_group_by = 268435456
    )
    """
    out = _ch_query_df(sql, timeout=180)
    if not out.empty:
        out["pm_minus_am_30m"] = (out["ret_pm_30m"] - out["ret_am_30m"]).astype(np.float32)
        out["smart_vwap_diff"] = np.where(out["smart_vwap_diff"].abs() <= 0.15, out["smart_vwap_diff"], np.nan).astype(np.float32)
        out["am_hi_hold"] = np.where((out["am_hi_hold"] >= -0.30) & (out["am_hi_hold"] <= 0.30), out["am_hi_hold"], np.nan).astype(np.float32)
        out["intra_ibs"] = out["intra_ibs"].clip(0.0, 1.0).astype(np.float32)
        out["intra_corr_ra"] = np.where(np.isfinite(out["intra_corr_ra"]), out["intra_corr_ra"], 0.0).astype(np.float32)
    return out


def _compute_91_features_incremental(latest_dt: str, warmup_trade_days: int = 115) -> tuple[pd.DataFrame, dict[str, Any]]:
    """Worker 端用 Polars 算当日最新截面全部 91 个因果特征（与 7 年离线训练宽表 100% 同口径）。"""
    import polars as pl  # 延迟导入，零污染 backend

    cal_since = (datetime.strptime(latest_dt, "%Y-%m-%d") - timedelta(days=int(warmup_trade_days * 1.8) + 30)).strftime("%Y-%m-%d")
    hs_df = _ch_query_df(
        f"""
        SELECT toString(trade_date) AS trade_date, toFloat64(close) AS hs300_close
        FROM stock.kline_daily FINAL
        WHERE code = '000300.SH' AND trade_date >= '{cal_since}' AND trade_date <= '{latest_dt}'
        ORDER BY trade_date
        """,
        timeout=30,
    ).tail(warmup_trade_days + 5).reset_index(drop=True)
    if len(hs_df) < 70:
        raise RuntimeError(f"沪深300交易日不足({len(hs_df)} < 70)")
    hs_df["hs300_ret_1d"] = hs_df["hs300_close"].pct_change(1) * 100.0
    hs_df["hs300_ret_20d"] = hs_df["hs300_close"].pct_change(20) * 100.0

    start_dt = str(hs_df["trade_date"].iloc[0])
    m30_start_dt = str(hs_df["trade_date"].iloc[-40])
    fin_since = (datetime.strptime(start_dt, "%Y-%m-%d") - timedelta(days=560)).strftime("%Y-%m-%d")
    fc_since = (datetime.strptime(start_dt, "%Y-%m-%d") - timedelta(days=180)).strftime("%Y-%m-%d")

    stocks_df = _ch_query_df(
        """
        SELECT code, name FROM stock.stocks FINAL
        WHERE type = 'stock' AND st = 0 AND quit = 0 AND listing_status = 'active'
          AND positionCaseInsensitive(name, 'ST') = 0 AND position(name, '退') = 0
        """,
        timeout=30,
    )
    valid_codes = set(stocks_df["code"].astype(str))
    sec_df = _ch_query_df(
        """
        SELECT ss.stock_code AS code, any(s.name) AS industry
        FROM stock.sector_stocks ss INNER JOIN stock.sectors s ON ss.sector_code = s.code
        WHERE s.type = 'industry' AND length(trim(s.name)) > 0
        GROUP BY ss.stock_code
        """,
        timeout=30,
    )
    code_to_ind = dict(zip(sec_df["code"].astype(str), sec_df["industry"].astype(str).str.strip()))

    kline = _ch_query_df(
        f"""
        SELECT code, toString(trade_date) AS trade_date,
               toFloat64(open) AS open, toFloat64(high) AS high,
               toFloat64(low) AS low, toFloat64(close) AS close,
               toFloat64(volume) AS volume, toFloat64(amount) AS amount
        FROM stock.kline_daily FINAL
        WHERE trade_date >= '{start_dt}' AND trade_date <= '{latest_dt}'
          AND (endsWith(code, '.SH') OR endsWith(code, '.SZ'))
          AND close > 0 AND open > 0 AND high > 0 AND low > 0 AND amount > 0
        ORDER BY code, trade_date
        """,
        timeout=90,
    )
    kline = kline[kline["code"].isin(valid_codes)].sort_values(["code", "trade_date"]).reset_index(drop=True)
    latest_daily_cnt = int((kline["trade_date"] == latest_dt).sum())

    div_df = _ch_query_df(
        f"""
        SELECT code, toString(ex_dividend_date) AS ex_date,
               sum(bonus_per_10) AS bonus_per_10, sum(cash_per_10) AS cash_per_10
        FROM stock.stock_dividend_events FINAL
        WHERE ex_dividend_date >= '{start_dt}' AND ex_dividend_date <= '{latest_dt}'
        GROUP BY code, ex_date
        """,
        timeout=30,
    )
    g = kline.groupby("code", sort=False)
    kline["prev_close"] = g["close"].shift(1)
    kline["adj_factor"] = _compute_causal_adj_factor(kline, div_df)
    kline["adj_open"] = kline["open"] * kline["adj_factor"]
    kline["adj_high"] = kline["high"] * kline["adj_factor"]
    kline["adj_low"] = kline["low"] * kline["adj_factor"]
    kline["adj_close"] = kline["close"] * kline["adj_factor"]
    kline["adj_prev_close"] = g["adj_close"].shift(1)
    kline["amt_20d_mean"] = g["amount"].rolling(20, min_periods=15).mean().reset_index(level=0, drop=True)
    kline["amt_20d_yi"] = (kline["amt_20d_mean"] / 1e8).astype(np.float32)
    adj_ma20 = g["adj_close"].rolling(20, min_periods=20).mean().reset_index(level=0, drop=True)
    kline["above_ma20"] = (kline["adj_close"] > adj_ma20).astype(np.int8)

    m30 = _fetch_30m_window(m30_start_dt, latest_dt)
    latest_30m_cnt = int((m30["trade_date"] == latest_dt).sum()) if not m30.empty else 0
    if latest_30m_cnt < 2500:
        raise RuntimeError(f"当日 30m 分钟线尚未完整入库 ({latest_dt}: {latest_30m_cnt} 股 < 2500)")
    kline = kline.merge(m30, on=["code", "trade_date"], how="left")

    fin = _ch_query_df(
        f"""
        SELECT code, toString(report_date) AS report_date, toString(notice_date) AS notice_date,
               source_type, report_quarter,
               toFloat64(revenue) AS revenue, toFloat64(revenue_yoy_pct) AS revenue_yoy_pct,
               toFloat64(net_profit) AS net_profit, toFloat64(net_profit_yoy_pct) AS net_profit_yoy_pct,
               toFloat64(net_profit_qoq_pct) AS net_profit_qoq_pct,
               toFloat64(roe_pct) AS roe_pct, toFloat64(gross_margin_pct) AS gross_margin_pct,
               toFloat64(basic_eps) AS basic_eps, toFloat64(deduct_eps) AS deduct_eps
        FROM stock.stock_financial_disclosure FINAL
        WHERE notice_date > report_date AND notice_date >= '{fin_since}' AND notice_date <= '{latest_dt}'
        ORDER BY code, notice_date, report_date
        """,
        timeout=45,
    )
    fin["src_prio"] = (fin["source_type"] == "official").astype(int)
    fin_rd = (
        fin.sort_values(["code", "notice_date", "report_date", "src_prio"])
        .drop_duplicates(subset=["code", "report_date"], keep="first")
        .sort_values(["code", "notice_date", "report_date"])
        .reset_index(drop=True)
    )
    gf = fin_rd.groupby("code", sort=False)
    fin_rd["pit_np_accel"] = fin_rd["net_profit_yoy_pct"] - gf["net_profit_yoy_pct"].shift(1)
    fin_rd["pit_rev_accel"] = fin_rd["revenue_yoy_pct"] - gf["revenue_yoy_pct"].shift(1)
    fin_rd["pit_gm_chg"] = fin_rd["gross_margin_pct"] - gf["gross_margin_pct"].shift(1)
    fin_rd["pit_net_margin"] = np.where(
        fin_rd["revenue"].notna() & (fin_rd["revenue"] > 1e6) & fin_rd["net_profit"].notna(),
        np.clip(fin_rd["net_profit"] / fin_rd["revenue"] * 100.0, -100.0, 100.0),
        np.nan,
    )
    fin_rd["pit_nm_chg"] = fin_rd["pit_net_margin"] - fin_rd.groupby("code", sort=False)["pit_net_margin"].shift(1)
    fin_rd["pit_op_leverage"] = np.clip(fin_rd["net_profit_yoy_pct"] - fin_rd["revenue_yoy_pct"], -300.0, 300.0)
    fin_rd["eps_ann"] = fin_rd["basic_eps"] * fin_rd["report_quarter"].map({1: 4.0, 2: 2.0, 3: 4.0 / 3.0, 4: 1.0}).fillna(1.0)
    fin_rd["_raw_ded"] = np.where(
        fin_rd["deduct_eps"].notna() & fin_rd["basic_eps"].notna() & (fin_rd["basic_eps"].abs() > 0.02),
        np.clip(fin_rd["deduct_eps"] / fin_rd["basic_eps"], -0.5, 1.5),
        np.nan,
    )
    fin_rd["pit_deduct_ratio"] = fin_rd.groupby("code", sort=False)["_raw_ded"].ffill()
    fin_s = fin_rd.drop_duplicates(subset=["code", "notice_date"], keep="last").reset_index(drop=True)
    fin_s["notice_dt"] = pd.to_datetime(fin_s["notice_date"])

    fc = _ch_query_df(
        f"""
        SELECT code, toString(report_date) AS fc_report_date, toString(notice_date) AS fc_notice_date,
               toFloat64(yoy_lower_pct) AS fc_yoy_lower, toFloat64(yoy_upper_pct) AS fc_yoy_upper,
               toFloat64(yoy_mid_pct) AS fc_yoy_mid
        FROM stock.stock_earnings_forecast FINAL
        WHERE notice_date >= '{fc_since}' AND notice_date <= '{latest_dt}'
        ORDER BY code, notice_date, report_date
        """,
        timeout=30,
    )
    fc_s = fc.drop_duplicates(subset=["code", "fc_notice_date"], keep="last").reset_index(drop=True)
    fc_s["fc_notice_dt"] = pd.to_datetime(fc_s["fc_notice_date"])

    kline["trade_dt"] = pd.to_datetime(kline["trade_date"])
    kline = kline.sort_values(["trade_dt", "code"]).reset_index(drop=True)
    kline = pd.merge_asof(
        kline,
        fin_s[
            [
                "code", "notice_dt", "report_date", "net_profit_yoy_pct", "net_profit_qoq_pct",
                "roe_pct", "gross_margin_pct", "pit_np_accel", "pit_rev_accel", "pit_gm_chg",
                "eps_ann", "pit_deduct_ratio", "pit_net_margin", "pit_nm_chg", "pit_op_leverage",
            ]
        ].sort_values(["notice_dt", "code"]),
        left_on="trade_dt", right_on="notice_dt", by="code", direction="backward",
    )
    kline["pit_days_since_notice"] = (kline["trade_dt"] - kline["notice_dt"]).dt.days.astype(np.float32)
    kline = pd.merge_asof(
        kline,
        fc_s[["code", "fc_notice_dt", "fc_report_date", "fc_yoy_lower", "fc_yoy_upper", "fc_yoy_mid"]].sort_values(["fc_notice_dt", "code"]),
        left_on="trade_dt", right_on="fc_notice_dt", by="code", direction="backward",
    )
    kline["fc_days_since"] = (kline["trade_dt"] - kline["fc_notice_dt"]).dt.days.astype(np.float32)
    if int((kline["notice_dt"].notna() & (kline["notice_dt"] > kline["trade_dt"])).sum()) > 0:
        raise RuntimeError("PIT 财报日期违规")
    kline["industry"] = kline["code"].map(code_to_ind).fillna("未分类")
    kline = kline.merge(hs_df[["trade_date", "hs300_ret_1d", "hs300_ret_20d"]], on="trade_date", how="inner")
    kline = kline.drop(columns=["trade_dt", "notice_dt", "fc_notice_dt"]).sort_values(["code", "trade_date"]).reset_index(drop=True)

    lf = pl.from_pandas(kline).lazy()
    lf = lf.with_columns([
        (pl.col("adj_close") / pl.col("adj_prev_close") - 1.0).alias("_ret_1d"),
        (pl.col("adj_close") / pl.col("adj_open") - 1.0).alias("_intra_ret_1d"),
        (pl.col("adj_open") / pl.col("adj_prev_close") - 1.0).alias("_on_ret_1d"),
        ((pl.col("adj_high") - pl.col("adj_low")) / pl.col("adj_open")).alias("_klen"),
        ((pl.col("adj_close") - pl.col("adj_open")) / (pl.col("adj_high") - pl.col("adj_low")).clip(lower_bound=1e-6)).alias("_kmid"),
        (((pl.min_horizontal("adj_open", "adj_close") - pl.col("adj_low")) - (pl.col("adj_high") - pl.max_horizontal("adj_open", "adj_close"))) / pl.col("adj_close").clip(lower_bound=1e-6)).alias("_shadow_imbal"),
        (pl.col("amount") / 1e8).alias("_amt_yi"),
        pl.col("amount").log1p().alias("_log_amt"),
        (pl.col("hs300_ret_1d") / 100.0).alias("_mkt_ret_1d"),
    ])
    lf = lf.with_columns([
        (pl.col("_log_amt") - pl.col("_log_amt").shift(1).over("code")).alias("_d_log_amt"),
        (pl.col("_ret_1d").abs() / pl.col("_amt_yi").clip(lower_bound=0.01)).alias("_amihud_1d"),
        pl.when(pl.col("_ret_1d") < 0.0).then(pl.col("_ret_1d").pow(2)).otherwise(0.0).alias("_neg_ret2"),
        pl.when(pl.col("_ret_1d") > 0.0).then(pl.col("amount")).otherwise(None).alias("_amt_up"),
        pl.when(pl.col("_ret_1d") < 0.0).then(pl.col("amount")).otherwise(None).alias("_amt_dn"),
        (pl.col("_ret_1d") > 0.0).cast(pl.Float32).alias("_is_up"),
        (pl.col("adj_close") / pl.col("adj_close").shift(3).over("code") - 1.0).alias("_ret_3d"),
        (pl.col("adj_close") / pl.col("adj_close").shift(5).over("code") - 1.0).alias("_ret_5d"),
        (pl.col("adj_close") / pl.col("adj_close").shift(20).over("code") - 1.0).alias("_ret_20d"),
        (pl.col("adj_close") / pl.col("adj_close").shift(60).over("code") - 1.0).alias("_ret_60d"),
        pl.col("adj_close").rolling_mean(20, min_samples=20).over("code").alias("_adj_ma20"),
        pl.col("adj_close").rolling_mean(60, min_samples=45).over("code").alias("_adj_ma60"),
        pl.col("adj_high").rolling_max(20, min_samples=20).over("code").alias("_hi20"),
        pl.col("adj_low").rolling_min(20, min_samples=20).over("code").alias("_lo20"),
        pl.col("adj_high").rolling_max(60, min_samples=60).over("code").alias("_hi60"),
        pl.col("adj_low").rolling_min(60, min_samples=60).over("code").alias("_lo60"),
        pl.col("amount").rolling_mean(5, min_samples=5).over("code").alias("_amt_5d"),
        pl.col("amount").rolling_mean(60, min_samples=40).over("code").alias("_amt_60d"),
        pl.col("amount").rolling_std(20, min_samples=15).over("code").alias("_amt_std_20d"),
    ])
    lf = lf.with_columns([
        (
            pl.rolling_cov(pl.col("_ret_1d"), pl.col("_mkt_ret_1d"), window_size=60, min_samples=40).over("code")
            / pl.col("_mkt_ret_1d").rolling_var(60, min_samples=40).over("code").clip(lower_bound=1e-8)
        ).clip(-2.0, 4.0).alias("_beta_60d"),
    ])
    lf = lf.with_columns([
        (pl.col("_ret_1d") - pl.col("_beta_60d") * pl.col("_mkt_ret_1d")).alias("_resid_1d"),
    ])
    lf = lf.with_columns([
        ((pl.col("_ret_20d") * 100.0) - pl.col("hs300_ret_20d")).alias("rs_20d_vs_hs300"),
        pl.col("net_profit_yoy_pct").alias("np_yoy_pct"),
        pl.rolling_corr(pl.col("adj_close"), pl.col("_log_amt"), window_size=5, min_samples=4).over("code").alias("corr_pv_5d"),
        pl.rolling_corr(pl.col("adj_close"), pl.col("_log_amt"), window_size=10, min_samples=8).over("code").alias("corr_pv_10d"),
        pl.rolling_corr(pl.col("adj_close"), pl.col("_log_amt"), window_size=20, min_samples=15).over("code").alias("corr_pv_20d"),
        pl.rolling_corr(pl.col("_ret_1d"), pl.col("_d_log_amt"), window_size=10, min_samples=8).over("code").alias("corr_ret_dv_10d"),
        pl.rolling_corr(pl.col("_ret_1d"), pl.col("_d_log_amt"), window_size=20, min_samples=15).over("code").alias("corr_ret_dv_20d"),
        ((pl.col("adj_close") - pl.col("_lo20")) / (pl.col("_hi20") - pl.col("_lo20")).clip(lower_bound=1e-6)).alias("rsv_20d"),
        ((pl.col("adj_close") - pl.col("_lo60")) / (pl.col("_hi60") - pl.col("_lo60")).clip(lower_bound=1e-6)).alias("rsv_60d"),
        pl.col("_kmid").rolling_mean(10, min_samples=8).over("code").alias("kmid_10d"),
        pl.col("_kmid").rolling_mean(20, min_samples=15).over("code").alias("kmid_20d"),
        pl.col("_shadow_imbal").rolling_mean(10, min_samples=8).over("code").alias("shadow_imbal_10d"),
        pl.col("_shadow_imbal").rolling_mean(20, min_samples=15).over("code").alias("shadow_imbal_20d"),
        ((pl.col("_amt_up").rolling_mean(20, min_samples=3).over("code") + 1.0) / (pl.col("_amt_dn").rolling_mean(20, min_samples=3).over("code") + 1.0)).log().alias("vol_up_down_20d"),
        (pl.col("_amt_5d") / pl.col("amt_20d_mean").clip(lower_bound=1.0)).alias("amt_ratio_5_20"),
        (-(pl.col("_amt_std_20d") / pl.col("amt_20d_mean").clip(lower_bound=1.0))).alias("amt_cv_20d"),
        (-pl.col("_ret_1d").rolling_std(20, min_samples=15).over("code")).alias("neg_ret_std_20d"),
        (-pl.col("_ret_1d").rolling_std(60, min_samples=40).over("code")).alias("neg_ret_std_60d"),
        (-(pl.col("_ret_1d").rolling_std(5, min_samples=4).over("code") / pl.col("_ret_1d").rolling_std(20, min_samples=15).over("code").clip(lower_bound=1e-4))).alias("vol_compress_5_20"),
        (-(pl.col("_neg_ret2").rolling_mean(20, min_samples=15).over("code").sqrt())).alias("neg_downside_vol_20d"),
        (-pl.col("_ret_1d").rolling_skew(20).over("code")).alias("neg_ret_skew_20d"),
        (-pl.col("_ret_1d").rolling_max(20, min_samples=15).over("code")).alias("neg_max_ret_20d"),
        pl.col("_amihud_1d").rolling_mean(20, min_samples=15).over("code").log1p().alias("amihud_illiq_20d"),
        (-(pl.col("_amihud_1d").rolling_mean(5, min_samples=4).over("code") / pl.col("_amihud_1d").rolling_mean(20, min_samples=15).over("code").clip(lower_bound=1e-5))).alias("illiq_improve_5_20"),
        (-pl.col("_beta_60d")).alias("neg_beta_60d"),
        (-pl.col("_resid_1d").rolling_std(20, min_samples=15).over("code")).alias("neg_idio_vol_20d"),
        (-pl.col("_klen").rolling_std(20, min_samples=15).over("code")).alias("vol_of_vol_20d"),
        (pl.col("adj_close").shift(3).over("code") / pl.col("adj_close").shift(20).over("code") - 1.0).alias("mom_skip3_20d"),
        (pl.col("adj_close").shift(5).over("code") / pl.col("adj_close").shift(60).over("code") - 1.0).alias("mom_skip5_60d"),
        (-pl.col("_ret_3d")).alias("rev_3d"),
        (-pl.col("_ret_5d")).alias("rev_5d"),
        (pl.col("_ret_20d") / (pl.col("_ret_1d").abs().rolling_sum(20, min_samples=15).over("code") + 1e-4)).alias("frog_in_pan_20d"),
        pl.col("_is_up").rolling_mean(20, min_samples=15).over("code").alias("up_days_ratio_20d"),
        (pl.col("_ret_20d") * 100.0 - pl.col("_beta_60d") * pl.col("hs300_ret_20d")).alias("resid_mom_20d"),
        pl.col("_intra_ret_1d").rolling_sum(20, min_samples=15).over("code").alias("intra_ret_20d"),
        (-pl.col("_on_ret_1d").rolling_sum(20, min_samples=15).over("code")).alias("neg_overnight_ret_20d"),
        ((pl.col("adj_close") / pl.col("_hi20").clip(lower_bound=1e-6) - 1.0) * 100.0).alias("dd_from_high20_pct"),
        (pl.col("_adj_ma20") / pl.col("_adj_ma20").shift(5).over("code") - 1.0).alias("ma_slope_20d"),
        pl.col("close_vs_vwap_30m").rolling_mean(5, min_samples=3).over("code").alias("vwap_dev_5d"),
        pl.col("close_vs_vwap_30m").rolling_mean(20, min_samples=10).over("code").alias("vwap_dev_20d"),
        pl.col("pm_minus_am_30m").rolling_mean(5, min_samples=3).over("code").alias("pm_minus_am_5d"),
        pl.col("pm_minus_am_30m").rolling_mean(20, min_samples=10).over("code").alias("pm_minus_am_20d"),
        pl.col("tail30m_ret").rolling_mean(5, min_samples=3).over("code").alias("tail30m_ret_5d"),
        pl.col("tail30m_ret").rolling_mean(20, min_samples=10).over("code").alias("tail30m_ret_20d"),
        (pl.col("last30m_amt_share") - pl.col("first30m_amt_share")).rolling_mean(20, min_samples=10).over("code").alias("tail_amt_share_20d"),
        (-pl.col("intra_std_30m").rolling_mean(20, min_samples=10).over("code")).alias("neg_intra_std_30m_20d"),
        pl.col("up_30m_ratio").rolling_mean(20, min_samples=10).over("code").alias("up_30m_ratio_20d"),
        pl.col("roe_pct").alias("pit_roe"),
        pl.col("gross_margin_pct").alias("pit_gm"),
        (pl.col("roe_pct") * pl.col("gross_margin_pct").clip(0.0, 100.0) / 100.0).alias("pit_roe_x_gm"),
        pl.col("net_profit_qoq_pct").alias("pit_np_qoq"),
        ((-pl.col("pit_days_since_notice").clip(0.0, 365.0) / 60.0).exp()).alias("pit_freshness"),
        pl.when(
            pl.col("fc_days_since").is_not_null() & (pl.col("fc_days_since") >= 0) & (pl.col("fc_days_since") <= 90)
            & (pl.col("fc_report_date").fill_null("") >= pl.col("report_date").fill_null(""))
            & pl.col("fc_yoy_mid").is_not_null()
        ).then(pl.col("fc_yoy_mid") - pl.col("net_profit_yoy_pct").fill_null(0.0)).otherwise(0.0).alias("pit_fc_surprise"),
        # Phase 2 新增 31 特征
        pl.col("smart_vwap_diff").rolling_mean(10, min_samples=5).over("code").alias("smart_money_10d"),
        pl.col("smart_vwap_diff").rolling_mean(20, min_samples=10).over("code").alias("smart_money_20d"),
        pl.col("intra_ibs").rolling_mean(5, min_samples=3).over("code").alias("intra_ibs_5d"),
        pl.col("intra_ibs").rolling_mean(20, min_samples=10).over("code").alias("intra_ibs_20d"),
        pl.col("am_hi_hold").rolling_mean(10, min_samples=5).over("code").alias("am_hi_hold_10d"),
        pl.col("amt_time_center").rolling_mean(20, min_samples=10).over("code").alias("amt_time_center_20d"),
        pl.col("intra_up_dn_vol_diff").rolling_mean(20, min_samples=10).over("code").alias("intra_up_dn_vol_diff_20d"),
        pl.col("tail30m_ret_x_share").rolling_mean(10, min_samples=5).over("code").alias("tail30m_ret_x_share_10d"),
        pl.col("intra_worst_30m").rolling_mean(20, min_samples=10).over("code").alias("intra_worst_30m_20d"),
        pl.col("intra_corr_ra").rolling_mean(20, min_samples=10).over("code").alias("intra_corr_ra_20d"),
        pl.when(pl.col("eps_ann").is_not_null() & (pl.col("close") > 0)).then((pl.col("eps_ann") / pl.col("close")).clip(-0.5, 0.5)).otherwise(None).alias("pit_ep_ann"),
        pl.when(
            pl.col("fc_days_since").is_not_null() & (pl.col("fc_days_since") >= 0) & (pl.col("fc_days_since") <= 90)
            & (pl.col("fc_report_date").fill_null("") >= pl.col("report_date").fill_null(""))
            & pl.col("fc_yoy_lower").is_not_null() & pl.col("fc_yoy_upper").is_not_null()
        ).then(-(pl.col("fc_yoy_upper") - pl.col("fc_yoy_lower")).abs() / (pl.col("fc_yoy_mid").abs().fill_null(0.0) + 20.0)).otherwise(None).alias("pit_fc_certainty"),
        pl.when(
            pl.col("fc_days_since").is_not_null() & (pl.col("fc_days_since") >= 0) & (pl.col("fc_days_since") <= 90)
            & (pl.col("fc_report_date").fill_null("") >= pl.col("report_date").fill_null(""))
            & pl.col("fc_yoy_lower").is_not_null()
        ).then((pl.col("fc_yoy_lower") - pl.col("net_profit_yoy_pct").fill_null(0.0)).clip(-300.0, 300.0)).otherwise(0.0).alias("pit_fc_surprise_floor"),
        ((pl.col("adj_close") / pl.col("_adj_ma60").clip(lower_bound=1e-6) - 1.0) * 100.0).alias("dist_ma60_pct"),
        ((pl.col("_adj_ma20") / pl.col("_adj_ma60").clip(lower_bound=1e-6) - 1.0) * 100.0).alias("ma20_vs_ma60_pct"),
        (pl.col("_amt_5d") / pl.col("_amt_60d").clip(lower_bound=1.0)).log1p().alias("vol_trend_5_60"),
        pl.col("_ret_1d").rolling_std(60, min_samples=40).over("code").alias("_std60"),
    ])
    lf = lf.with_columns([
        (pl.col("intra_ret_20d") + pl.col("neg_overnight_ret_20d")).alias("intra_minus_on_20d"),
        (pl.col("_ret_5d") - pl.col("_ret_5d").mean().over(["trade_date", "industry"])).alias("ind_neut_ret_5d"),
        (pl.col("_ret_20d") - pl.col("_ret_20d").mean().over(["trade_date", "industry"])).alias("ind_neut_ret_20d"),
        (pl.col("_ret_60d") / (pl.col("_std60").clip(lower_bound=1e-4) * np.sqrt(60.0))).alias("ret_60d_sharpe"),
        (pl.col("pit_ep_ann") * pl.col("net_profit_yoy_pct").clip(-50.0, 300.0) / 100.0).alias("pit_peg_inv"),
        pl.when(
            (pl.col("pit_days_since_notice").fill_null(999.0) <= 30.0) | (pl.col("fc_days_since").fill_null(999.0) <= 30.0)
        ).then(pl.col("rs_20d_vs_hs300") * (-pl.min_horizontal(pl.col("pit_days_since_notice").fill_null(999.0), pl.col("fc_days_since").fill_null(999.0)).clip(0.0, 30.0) / 20.0).exp()).otherwise(0.0).alias("pit_pead_drift_30d"),
        pl.col("rs_20d_vs_hs300").mean().over(["trade_date", "industry"]).alias("ind_rs20_mean"),
        pl.col("above_ma20").cast(pl.Float32).mean().over(["trade_date", "industry"]).alias("ind_breadth_ma20"),
        pl.col("amount").sum().over(["trade_date", "industry"]).alias("_ind_amt"),
        pl.col("amount").sum().over("trade_date").alias("_mkt_amt"),
        (pl.col("rs_20d_vs_hs300").rank(method="average").over(["trade_date", "industry"]) / pl.col("rs_20d_vs_hs300").count().over(["trade_date", "industry"]).clip(lower_bound=1)).alias("ind_rank_rs20"),
        (pl.col("net_profit_yoy_pct").rank(method="average").over(["trade_date", "industry"]) / pl.col("net_profit_yoy_pct").count().over(["trade_date", "industry"]).clip(lower_bound=1)).alias("ind_rank_np_yoy"),
        (pl.col("pit_ep_ann").rank(method="average").over(["trade_date", "industry"]) / pl.col("pit_ep_ann").count().over(["trade_date", "industry"]).clip(lower_bound=1)).alias("pit_ep_ind_rank"),
    ])
    lf = lf.with_columns([
        (-pl.col("ind_neut_ret_5d")).alias("ind_neut_rev_5d"),
        (pl.col("ind_rank_rs20") * pl.col("ind_breadth_ma20")).alias("ind_lead_x_breadth"),
        (pl.col("rs_20d_vs_hs300") - pl.col("ind_rs20_mean")).alias("ind_rs20_spread"),
        (pl.col("_ind_amt") / pl.col("_mkt_amt").clip(lower_bound=1.0)).alias("_ind_amt_share"),
    ])

    all_pl = lf.select(
        ["code", "trade_date", "industry", "amt_20d_yi", "_ind_amt_share", *[c for c in AR47_ALL91_FEATURES if c != "ind_amt_share_accel"]]
    ).collect()
    ind_ts = (
        all_pl.select(["industry", "trade_date", "_ind_amt_share"])
        .unique(subset=["industry", "trade_date"])
        .sort(["industry", "trade_date"])
        .with_columns([
            (
                pl.col("_ind_amt_share").rolling_mean(5, min_samples=3).over("industry")
                / pl.col("_ind_amt_share").rolling_mean(20, min_samples=10).over("industry").clip(lower_bound=1e-6)
            ).log1p().alias("ind_amt_share_accel")
        ])
        .select(["industry", "trade_date", "ind_amt_share_accel"])
    )
    day_pd = (
        all_pl.join(ind_ts, on=["industry", "trade_date"], how="left")
        .filter((pl.col("trade_date") == latest_dt) & (pl.col("amt_20d_yi") >= 2.0))
        .select(["code", "trade_date", "amt_20d_yi", *AR47_ALL91_FEATURES])
        .to_pandas()
    )
    meta = {"latest_daily_cnt": latest_daily_cnt, "latest_30m_cnt": latest_30m_cnt, "liq200_cnt": int(len(day_pd))}
    return day_pd, meta


def compute_and_persist_ar47_daily_scores(
    *,
    end_date: Optional[str] = None,
    models_root: Optional[Path] = None,
    scores_dir: Optional[Path] = None,
    notify_on_fail: bool = True,
) -> dict[str, Any]:
    """Worker 盘后主入口：增量算 91 特征 + 校验并加载 6 模型包 + 原子落盘 `ar47_scores/latest.json`。"""
    t0 = time.time()
    try:
        import lightgbm as lgb  # 延迟导入

        latest_dt = resolve_safe_closed_trade_date(end_date)
        mdir = ar47_models_dir(models_root) / "latest"
        mpath = mdir / "manifest.json"
        if not mpath.is_file():
            raise FileNotFoundError(f"AR4.8 CleanDual 模型清单缺失: {mpath}")
        manifest = json.loads(mpath.read_text(encoding="utf-8"))

        boosters: dict[str, list[Any]] = {"base60_mse": [], "v2_ranker": []}
        for fname, mmeta in manifest["models"].items():
            fp = mdir / fname
            if not fp.is_file():
                raise FileNotFoundError(f"AR4.8 CleanDual 模型文件缺失: {fp}")
            if _sha256_file(fp) != mmeta["sha256"]:
                raise ValueError(f"AR4.8 CleanDual 模型 SHA256 校验失败: {fname}")
            boosters[mmeta["engine"]].append(lgb.Booster(model_file=str(fp)))

        day_df, fetch_meta = _compute_91_features_incremental(latest_dt)
        if len(day_df) < MIN_VALID_LIQ_STOCKS:
            raise RuntimeError(f"当日流动性池股数不足 ({len(day_df)} < {MIN_VALID_LIQ_STOCKS})")

        base60_cols = list(manifest["features"]["base60"])
        all91_cols = list(manifest["features"]["all91"])
        # 特征覆盖率巡检（剔除 pit_fc_certainty 等天然稀疏事件因子）
        cov_map: dict[str, float] = {}
        core_min_cov = 100.0
        for fc in all91_cols:
            c_pct = round(float(day_df[fc].notna().mean() * 100.0), 2)
            cov_map[fc] = c_pct
            if fc != "pit_fc_certainty":
                core_min_cov = min(core_min_cov, c_pct)

        # 当日截面百分位归一化（-0.5 ~ +0.5）
        X91 = pd.DataFrame(index=day_df.index, dtype=np.float32)
        for fc in all91_cols:
            X91[fc] = (day_df[fc].rank(pct=True) - 0.5).astype(np.float32)
        X60 = X91[base60_cols]

        p60 = np.mean([b.predict(X60) for b in boosters["base60_mse"]], axis=0).astype(np.float64)
        p91 = np.mean([b.predict(X91) for b in boosters["v2_ranker"]], axis=0).astype(np.float64)
        rk60 = pd.Series(p60, index=day_df.index).rank(pct=True)
        rk91 = pd.Series(p91, index=day_df.index).rank(pct=True)
        w60 = float(manifest["blend_spec"]["engine_weights"]["base60_mse"])
        w91 = float(manifest["blend_spec"]["engine_weights"]["v2_ranker"])
        cd_score = w60 * rk60 + w91 * rk91

        scores_by_code: dict[str, dict[str, Any]] = {}
        for idx, row in day_df.iterrows():
            ts = str(row["code"])
            c6 = ts.split(".")[0].zfill(6)
            rec = {
                "ts_code": ts,
                "cleandual_score": round(float(cd_score.loc[idx]), 5),
                "rank_base60_mse": round(float(rk60.loc[idx]), 4),
                "rank_v2_ranker": round(float(rk91.loc[idx]), 4),
                "pit_deduct_ratio": round(float(row["pit_deduct_ratio"]), 3) if pd.notna(row["pit_deduct_ratio"]) else None,
                "pit_fc_surprise": round(float(row["pit_fc_surprise"]), 2) if pd.notna(row["pit_fc_surprise"]) else None,
            }
            scores_by_code[ts] = rec
            scores_by_code[c6] = rec

        payload = {
            "schema_version": "ar47_cleandual_scores/1",
            "trade_date": latest_dt,
            "generated_at_bj": datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S+08:00"),
            "elapsed_sec": round(time.time() - t0, 2),
            "model_version": manifest["version_tag"],
            "model_as_of_date": manifest["as_of_date"],
            "model_sha_ok": True,
            "liq200_count": int(len(day_df)),
            "fetch_meta": fetch_meta,
            "feature_min_cov_pct": round(core_min_cov, 2),
            "feature_cov_map": cov_map,
            "scores_by_code": scores_by_code,
        }
        sdir = ar47_scores_dir(scores_dir)
        _atomic_write_json(sdir / f"{latest_dt}.json", payload)
        _atomic_write_json(sdir / "latest.json", payload)

        # 特征断供硬告警（任意核心特征覆盖率 < 90% 立即双通道告警）
        if core_min_cov < 90.0 and notify_on_fail:
            low_f = [(k, v) for k, v in cov_map.items() if k != "pit_fc_certainty" and v < 90.0]
            send_ar47_dual_channel_alert(
                f"⚠️ AiStock AR4.8 CleanDual 特征覆盖率异常告警 ({latest_dt})",
                f"- 交易日：{latest_dt}\n- 最低核心特征覆盖率：{core_min_cov:.1f}%\n- 异常特征：{low_f[:10]}\n- 建议：立即核查 ClickHouse 对应数据源是否断供。",
                cooldown_key=f"ar47_cov_{latest_dt}",
                scores_dir=sdir,
            )

        return {
            "ok": True,
            "trade_date": latest_dt,
            "model_version": manifest["version_tag"],
            "liq200_count": int(len(day_df)),
            "feature_min_cov_pct": round(core_min_cov, 2),
            "elapsed_sec": payload["elapsed_sec"],
        }
    except Exception as exc:  # noqa: BLE001
        err_msg = f"{type(exc).__name__}: {exc}"
        if notify_on_fail:
            send_ar47_dual_channel_alert(
                "🚨 AiStock AR4.8 CleanDual 盘后打分失败告警（已自动 Fail-Closed 降级 AR4.6）",
                f"- 发生时间：{datetime.now(BJ_TZ).strftime('%Y-%m-%d %H:%M:%S')}\n- 错误详情：{err_msg}\n- 当前保护：在线交易台已自动降级回 AR4.6 基线，不会使用陈旧分数。",
                cooldown_key="ar47_daily_score_fail",
                scores_dir=scores_dir,
            )
        return {"ok": False, "error": err_msg}


def run_ar47_premarket_health_gate(
    *,
    models_root: Optional[Path] = None,
    scores_dir: Optional[Path] = None,
    notify_on_fail: bool = True,
) -> dict[str, Any]:
    """每日盘前 08:50 硬闸门自检：核验昨日收盘 AR4.7 打分就绪，缺失则自动补跑一次，仍失败双通道告警。"""
    try:
        expected_dt = resolve_safe_closed_trade_date()
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"交易日检查失败: {exc}"}

    snap = load_ar47_daily_scores(expected_trade_date=expected_dt, scores_dir=scores_dir)
    if snap.get("available"):
        return {
            "ok": True,
            "status": "ready",
            "trade_date": expected_dt,
            "model_version": snap.get("model_version"),
            "liq200_count": snap.get("liq200_count"),
        }

    # 自动补跑一次
    rerun = compute_and_persist_ar47_daily_scores(
        end_date=expected_dt,
        models_root=models_root,
        scores_dir=scores_dir,
        notify_on_fail=False,
    )
    if rerun.get("ok"):
        return {"ok": True, "status": "auto_recovered", **rerun}

    if notify_on_fail:
        send_ar47_dual_channel_alert(
            f"🚨 AiStock AR4.8 CleanDual 盘前健康闸门失败 ({expected_dt})",
            f"- 目标交易日：{expected_dt}\n- 初始原因：{snap.get('reason')}\n- 盘前补跑失败：{rerun.get('error')}\n- 自动保护：今日实盘自动 Fail-Closed 降级运行 AR4.6 基线。",
            cooldown_key=f"ar47_premarket_{expected_dt}",
            scores_dir=scores_dir,
        )
    return {"ok": False, "status": "degraded_to_ar46", "trade_date": expected_dt, "error": rerun.get("error")}


def collect_unscreened_radar_candidates(
    radar: Mapping[str, Any],
    *,
    codes: Optional[Sequence[str]] = None,
    force_rescreen: bool = False,
    limit: int = 25,
) -> tuple[str, list[dict[str, Any]]]:
    """从 AR4.7 双核雷达中提取待排雷（unknown）或指定复核的个股列表（按出现顺序去重）。"""
    sr = radar.get("stock_radar") or {}
    latest_dt = str(sr.get("latest_date") or datetime.now(BJ_TZ).strftime("%Y-%m-%d"))
    filter_set = {
        str(c or "").split(".")[0].strip().zfill(6)
        for c in (codes or [])
        if str(c or "").strip()
    }
    unscreened: list[dict[str, Any]] = []
    seen: set[str] = set()
    for bucket in ("exec_queue", "f2a_candidates", "f3a_candidates"):
        for item in (sr.get(bucket) or []):
            if not isinstance(item, Mapping):
                continue
            c6 = str(item.get("code") or "").split(".")[0].strip().zfill(6)
            if not c6 or c6 == "000000" or c6 in seen:
                continue
            if filter_set and c6 not in filter_set:
                continue
            light = str(item.get("ai_risk_light") or "unknown").lower()
            if not force_rescreen and not filter_set and light != "unknown":
                continue
            if not force_rescreen and filter_set and light != "unknown":
                continue
            seen.add(c6)
            unscreened.append({
                "code": c6,
                "ts_code": str(item.get("ts_code") or c6),
                "name": item.get("name") or c6,
                "industry": item.get("industry") or "未分类",
                "score": item.get("score"),
                "source_engine": item.get("source_engine"),
                "notice_date": item.get("notice_date"),
                "report_date": item.get("report_date"),
                "net_profit_yoy_pct": item.get("net_profit_yoy_pct"),
                "revenue_yoy_pct": item.get("revenue_yoy_pct"),
                "roe_pct": item.get("roe_pct"),
                "ar47_deduct_ratio": item.get("ar47_deduct_ratio"),
            })
            if len(unscreened) >= max(1, int(limit)):
                return latest_dt, unscreened

    # 若调用方显式传入了未出现在当前榜单中的代码，补充占位以便仍可按需触发
    for c6 in sorted(filter_set - seen):
        if len(unscreened) >= max(1, int(limit)):
            break
        unscreened.append({"code": c6, "ts_code": c6, "name": c6, "industry": "未分类"})
    return latest_dt, unscreened


def _find_pending_screening_job(
    pending_jobs: Sequence[Mapping[str, Any]],
    target_codes: Sequence[str],
) -> Optional[Mapping[str, Any]]:
    """在 AI Bus pending 队列中查找尚未完成且覆盖或重叠目标个股的排雷任务，防止重复入队。"""
    target_set = set(target_codes)
    if not target_set:
        return None
    for job in pending_jobs:
        if not isinstance(job, Mapping):
            continue
        kind = str(job.get("kind") or "")
        if kind not in ("ar47_postclose_screening", "ar47_on_demand_screening"):
            continue
        ctx = job.get("context") if isinstance(job.get("context"), Mapping) else {}
        cands = ctx.get("candidates") if isinstance(ctx.get("candidates"), Sequence) else []
        job_codes = {
            str(c.get("code") or "").split(".")[0].strip().zfill(6)
            for c in cands
            if isinstance(c, Mapping) and c.get("code")
        }
        if target_set.issubset(job_codes) or len(target_set & job_codes) > 0:
            return job
    return None


def trigger_ar47_ai_screening(
    *,
    radar: Mapping[str, Any],
    codes: Optional[Sequence[str]] = None,
    auto_triggered: bool = False,
    force_rescreen: bool = False,
    kind: str = "ar47_on_demand_screening",
    source: Optional[str] = None,
    limit: int = 25,
) -> dict[str, Any]:
    """触发 AI Bus 对当前 AR4.7 待排雷（unknown）候选股执行深度排雷（含去重与离线降级保护）。"""
    from services.g3.ai_bus import get_bus_status, is_session_online, submit_ai_job

    latest_dt, targets = collect_unscreened_radar_candidates(
        radar,
        codes=codes,
        force_rescreen=force_rescreen,
        limit=limit,
    )
    target_codes = [str(x["code"]) for x in targets]
    if not targets:
        return {
            "ok": True,
            "status": "already_screened",
            "trade_date": latest_dt,
            "queued": 0,
            "target_codes": [],
            "targets": [],
            "message": "当前候选股已全部完成 AI 排雷",
        }

    bus_status = get_bus_status(limit=12)
    online = bool(bus_status.get("session_online"))
    if not online:
        online, _ = is_session_online()

    existing_job = _find_pending_screening_job(bus_status.get("pending") or [], target_codes)
    if existing_job is not None:
        return {
            "ok": True,
            "status": "pending",
            "deduplicated": True,
            "job_id": existing_job.get("job_id"),
            "session_online": online,
            "trade_date": latest_dt,
            "queued": len(targets),
            "target_codes": target_codes,
            "targets": targets,
            "message": f"已有 AI 排雷任务排队处理中（{len(targets)} 只待排雷标的）",
        }

    if not online and auto_triggered:
        return {
            "ok": False,
            "status": "session_offline",
            "deduplicated": False,
            "session_online": False,
            "trade_date": latest_dt,
            "queued": 0,
            "target_codes": target_codes,
            "targets": targets,
            "message": "在线 AI 排雷总线当前离线，暂未自动派发（可点击「一键排雷」入队或启动监听）",
        }

    targets_str = "、".join(f"{x['code']}({x['name']})" for x in targets)
    prompt = (
        f"请为 {latest_dt} AR4.8 基本面业绩候选股中的待排雷标的执行深度 AI 排雷"
        f"（核查近期公告、股东/高管减持计划、监管问询/立案、业绩预亏/商誉、近12个月ST摘帽史及主营核心催化），"
        f"并调用 POST /api/g3/ai-screening/ingest（或 save_agent_screening，decision_date='{latest_dt}'，merge_existing=true）"
        f"写入结构化 green/yellow/red 结果：{targets_str}。"
    )
    job = submit_ai_job(
        kind=kind,
        prompt=prompt,
        context={
            "trade_date": latest_dt,
            "auto_triggered": auto_triggered,
            "ingest_endpoint": "/api/g3/ai-screening/ingest",
            "candidates": targets,
        },
        source=source or ("signals_radar_auto" if auto_triggered else "signals_radar_button"),
        wait_timeout_sec=0.0,
    )
    return {
        "ok": bool(job.get("ok", True)),
        "status": str(job.get("status") or "pending"),
        "deduplicated": False,
        "job_id": job.get("job_id"),
        "session_online": bool(job.get("session_online", online)),
        "trade_date": latest_dt,
        "queued": len(targets),
        "target_codes": target_codes,
        "targets": targets,
        "job": job,
        "message": (
            f"已触发 AI 一键排雷，正在核查 {len(targets)} 只待排雷标的…"
            if online
            else f"排雷任务已入队（{len(targets)} 只），待 AI 监听会话上线后自动执行"
        ),
    }


def run_ar47_ai_screening_followup(
    *,
    api_base: str = "http://127.0.0.1:3000",
    notify_on_fail: bool = False,
) -> dict[str, Any]:
    """每日 17:55 联动 AI Bus：为今日 AR4.7 新晋未排雷（unknown）候选自动派发深度排雷任务。"""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(f"{api_base.rstrip('/')}/api/g3/mining/ar3/radar?include_live_quotes=false", timeout=30) as resp:
        radar = json.loads(resp.read().decode("utf-8"))

    res = trigger_ar47_ai_screening(
        radar=radar,
        auto_triggered=True,
        kind="ar47_postclose_screening",
        source="ar47_scheduler",
        limit=15,
    )
    if res.get("status") == "session_offline":
        return {"ok": True, "trade_date": res.get("trade_date"), "queued": 0, "skipped": True, "reason": "AI会话离线，暂不入队"}
    if res.get("status") == "already_screened":
        return {"ok": True, "trade_date": res.get("trade_date"), "queued": 0, "reason": "全部候选已有AI排雷档案"}
    return {"ok": True, "trade_date": res.get("trade_date"), "queued": res.get("queued", 0), "job": res.get("job") or {"job_id": res.get("job_id")}}


def run_ar47_weekly_feature_drift_audit(
    *,
    scores_dir: Optional[Path] = None,
    notify_on_fail: bool = True,
) -> dict[str, Any]:
    """每周日 10:00 审计最近一次 AR4.7 特征覆盖率，防静默数据断供（如历史 turnover_rate 归零）。"""
    sdir = ar47_scores_dir(scores_dir)
    latest_p = sdir / "latest.json"
    if not latest_p.is_file():
        return {"ok": False, "error": "ar47_scores/latest.json 不存在"}
    doc = json.loads(latest_p.read_text(encoding="utf-8"))
    cov = doc.get("feature_cov_map") or {}
    low_feats = sorted([(k, v) for k, v in cov.items() if k != "pit_fc_certainty" and float(v) < 92.0], key=lambda x: x[1])
    report = {
        "audited_at_bj": datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S+08:00"),
        "trade_date": doc.get("trade_date"),
        "model_version": doc.get("model_version"),
        "liq200_count": doc.get("liq200_count"),
        "feature_min_cov_pct": doc.get("feature_min_cov_pct"),
        "low_coverage_features": low_feats,
        "healthy": len(low_feats) == 0,
    }
    _atomic_write_json(sdir / "weekly_drift_audit_latest.json", report)
    if low_feats and notify_on_fail:
        send_ar47_dual_channel_alert(
            f"⚠️ AiStock AR4.8 CleanDual 周度特征断供/漂移告警 ({doc.get('trade_date')})",
            f"- 抽检交易日：{doc.get('trade_date')}\n- 覆盖率低于92%的特征：{low_feats[:12]}\n- 请立即核查 ClickHouse 对应同步任务。",
            cooldown_key=f"ar47_weekly_drift_{doc.get('trade_date')}",
            scores_dir=sdir,
        )
    return {"ok": True, **report}


def record_ar47_vs_ar46_shadow_snapshot(
    *,
    trade_date: str,
    active_leg_scorer: str,
    ar47_top: Sequence[Mapping[str, Any]],
    ar46_top: Sequence[Mapping[str, Any]],
    model_version: Optional[str] = None,
    scores_dir: Optional[Path] = None,
) -> dict[str, Any]:
    """幂等落盘每日 AR4.7 vs AR4.6 Top 候选影子对照，供复盘持续追踪在线超额与漂移。"""
    sdir = ar47_scores_dir(scores_dir)
    sh_dir = sdir / "shadow_compare"
    sh_dir.mkdir(parents=True, exist_ok=True)
    dt = str(trade_date or "").strip()
    if not dt:
        return {}

    def _pack(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for r in list(rows)[:6]:
            c6 = str(r.get("code") or "").split(".")[0].zfill(6)
            out.append({
                "code": c6,
                "name": str(r.get("name") or c6),
                "score": round(float(r.get("score") or 0.0), 2),
                "cleandual_pct": (
                    round(float(r["ar47_cleandual_pct"]), 1)
                    if r.get("ar47_cleandual_pct") is not None
                    else None
                ),
            })
        return out

    p47 = _pack(ar47_top)
    p46 = _pack(ar46_top)
    c47_4 = [x["code"] for x in p47[:4]]
    c46_4 = [x["code"] for x in p46[:4]]
    overlap = [c for c in c47_4 if c in set(c46_4)]
    added = [c for c in c47_4 if c not in set(c46_4)]
    dropped = [c for c in c46_4 if c not in set(c47_4)]

    doc = {
        "trade_date": dt,
        "recorded_at_bj": datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S+08:00"),
        "active_leg_scorer": str(active_leg_scorer),
        "model_version": model_version,
        "top4_overlap_count": len(overlap),
        "top4_overlap_codes": overlap,
        "ar47_promoted_codes": added,
        "ar46_replaced_codes": dropped,
        "ar47_top": p47,
        "ar46_top": p46,
    }
    try:
        _atomic_write_json(sh_dir / f"{dt}.json", doc)
        _atomic_write_json(sh_dir / "latest.json", doc)
    except Exception:
        pass
    return doc


def get_ar47_ops_health_snapshot(
    *,
    expected_trade_date: Optional[str] = None,
    scores_dir: Optional[Path] = None,
) -> dict[str, Any]:
    """零 ML 依赖：汇总 AR4.7 打分快照、周度特征巡检与每日影子对照健康度，供雷达与运维看板透传。"""
    sdir = ar47_scores_dir(scores_dir)
    snap = load_ar47_daily_scores(expected_trade_date=expected_trade_date, scores_dir=sdir)
    weekly: dict[str, Any] = {}
    wp = sdir / "weekly_drift_audit_latest.json"
    if wp.is_file():
        try:
            weekly = json.loads(wp.read_text(encoding="utf-8"))
        except Exception:
            weekly = {}
    shadow: dict[str, Any] = {}
    sp = sdir / "shadow_compare" / "latest.json"
    if sp.is_file():
        try:
            shadow = json.loads(sp.read_text(encoding="utf-8"))
        except Exception:
            shadow = {}
    return {
        "snapshot_available": bool(snap.get("available")),
        "snapshot_trade_date": snap.get("trade_date") or snap.get("score_date"),
        "model_version": snap.get("model_version"),
        "liq200_count": snap.get("liq200_count"),
        "feature_min_cov_pct": snap.get("feature_min_cov_pct"),
        "generated_at_bj": snap.get("generated_at_bj"),
        "snapshot_reason": snap.get("reason"),
        "weekly_audit_healthy": weekly.get("healthy"),
        "weekly_audited_at_bj": weekly.get("audited_at_bj"),
        "weekly_low_cov_count": len(weekly.get("low_coverage_features") or []) if weekly else None,
        "shadow_compare_date": shadow.get("trade_date"),
        "shadow_top4_overlap": shadow.get("top4_overlap_count"),
        "shadow_promoted": shadow.get("ar47_promoted_codes") or [],
        "shadow_replaced": shadow.get("ar46_replaced_codes") or [],
    }
