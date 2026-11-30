# -*- coding: utf-8 -*-
"""AR4.6-CleanDual 生产级 Purged 模型固化与半年度无前视滚动重训器。

核心职责：
1. 严格遵循 Purged Embargo 零泄露铁律：
   对任意生效基准日 `as_of_date`（默认当前最新已收盘交易日，如 2026-11-27；半年重训日如 2027-01-01 / 2027-07-01），
   强制断言所有训练样本与早停验证样本的真实模拟平仓日 `fwd_trail10_exit_date < as_of_date`；
   且训练集与早停验证集之间同样做 Purged Embargo 隔离（`fit_exit_date < es_start_date`）；
2. 训练并固化 CleanDual 双正交引擎共 6 个原生 LightGBM Booster 模型（`.txt` 跨平台稳定格式）：
   - 引擎 A (`base60_mse_s{42,101,2026}.txt`): Phase 1 精炼 60 特征 MSE 回归预测 `fwd_trail10_ret_pct` 截面秩；
   - 引擎 B (`v2_ranker_s{42,101,2026}.txt`): Phase 1+2 91 特征 `LGBMRanker(lambdarank)` 专注 Top-K 头部排序；
3. 生成 `manifest.json`（含特征顺序锁定、训练/早停样本数、最大平仓日、SHA256 模型校验和、版本标识），
   写入 `F:\\Aistock\\storage\\artifacts\\factor_mining\\shadow\\models\\<version>\\` 并同步更新 `latest\\`。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import lightgbm as lgb
import numpy as np
import pandas as pd

from research.factor_mining.alpha_factory import FACTOR_META
from research.factor_mining.ch_data_loader import ARTIFACT_ROOT
from research.factor_mining.phase2_features import (
    PHASE2_FACTOR_META,
    build_or_load_phase2_factor_panel,
    build_or_load_targets_v2,
)
from research.factor_mining.phase2_walkforward_models import (
    SEEDS,
    _make_purged_fit_es_masks,
    _rank_features_by_date,
)

BJ_TZ = timezone(timedelta(hours=8))
SHADOW_ROOT = ARTIFACT_ROOT / "shadow"
MODELS_ROOT = SHADOW_ROOT / "models"
MODELS_ROOT.mkdir(parents=True, exist_ok=True)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def get_cleandual_feature_lists() -> tuple[list[str], list[str]]:
    """返回严格锁定顺序的 base60 与 all91 特征列表（推理与训练 100% 顺序一致）。"""
    base60 = [
        c for c in FACTOR_META.keys()
        if c not in ("f2a_base_score", "f3a_base_score") and c not in PHASE2_FACTOR_META
    ]
    v2_new = list(PHASE2_FACTOR_META.keys())
    all91 = base60 + v2_new
    assert len(base60) == 60, f"期望 base60=60，实际={len(base60)}"
    assert len(all91) == 91, f"期望 all91=91，实际={len(all91)}"
    return base60, all91


def train_and_export_cleandual_bundle(
    *,
    as_of_date: str = "2026-11-27",
    version_tag: str | None = None,
    update_latest: bool = True,
) -> dict[str, Any]:
    """训练并导出指定 `as_of_date` 下 100% Purged 零泄露的 CleanDual 6 模型固化包。"""
    t0 = time.time()
    base60_cols, all91_cols = get_cleandual_feature_lists()
    ver = version_tag or f"cleandual_{as_of_date.replace('-', '')}"
    out_dir = MODELS_ROOT / ver
    out_dir.mkdir(parents=True, exist_ok=True)

    fac2 = build_or_load_phase2_factor_panel()
    tgt2 = build_or_load_targets_v2()
    df = fac2.merge(tgt2, on=["code", "trade_date"], how="left")
    liq = df[(df["amt_20d_yi"] >= 2.0) & df["entry_tradable"]].copy().reset_index(drop=True)

    X_all91 = _rank_features_by_date(liq, all91_cols)
    X_base60 = X_all91[base60_cols]
    grp_d = liq.groupby("trade_date", sort=False)
    y_t10_rank = (grp_d["fwd_trail10_ret_pct"].rank(pct=True) - 0.5).astype(np.float32)
    pct_t10 = grp_d["fwd_trail10_ret_pct"].rank(pct=True)
    y_rel6 = pd.Series(
        np.select(
            [pct_t10 >= 0.95, pct_t10 >= 0.90, pct_t10 >= 0.80, pct_t10 >= 0.65, pct_t10 >= 0.40],
            [5, 4, 3, 2, 1],
            default=0,
        ),
        index=liq.index,
        dtype=np.int32,
    )
    valid_t10 = y_t10_rank.notna() & (liq["fwd_trail10_exit_date"] < "9999-12-31")

    fit_m, es_m = _make_purged_fit_es_masks(liq["trade_date"], liq["fwd_trail10_exit_date"], valid_t10, as_of_date)
    max_exit_fit = str(liq.loc[fit_m, "fwd_trail10_exit_date"].max())
    max_exit_es = str(liq.loc[es_m, "fwd_trail10_exit_date"].max())
    min_trade_fit = str(liq.loc[fit_m, "trade_date"].min())
    max_trade_es = str(liq.loc[es_m, "trade_date"].max())
    assert max_exit_fit < as_of_date and max_exit_es < as_of_date, (
        f"Purged 零泄露断言失败: fit_exit={max_exit_fit}, es_exit={max_exit_es}, as_of={as_of_date}"
    )

    print(
        f"[CleanDual 模型固化] version={ver} | as_of={as_of_date} | "
        f"fit={int(fit_m.sum()):,} ({min_trade_fit}..max_exit={max_exit_fit}) | "
        f"es={int(es_m.sum()):,} (max_trade={max_trade_es}, max_exit={max_exit_es})",
        flush=True,
    )

    model_files: dict[str, dict[str, Any]] = {}

    # 1. 引擎 A: base60_mse (3 种子)
    X_fit_60, y_fit_60 = X_base60.loc[fit_m], y_t10_rank.loc[fit_m]
    X_es_60, y_es_60 = X_base60.loc[es_m], y_t10_rank.loc[es_m]
    gain_60: dict[str, float] = {c: 0.0 for c in base60_cols}
    for sd in SEEDS:
        m = lgb.LGBMRegressor(
            objective="regression",
            n_estimators=450,
            learning_rate=0.03,
            max_depth=4,
            num_leaves=15,
            min_child_samples=800,
            subsample=0.7,
            subsample_freq=1,
            colsample_bytree=0.65,
            reg_alpha=5.0,
            reg_lambda=25.0,
            random_state=sd,
            n_jobs=6,
            verbose=-1,
        )
        m.fit(
            X_fit_60,
            y_fit_60,
            eval_set=[(X_es_60, y_es_60)],
            callbacks=[lgb.early_stopping(stopping_rounds=35, verbose=False)],
        )
        fname = f"base60_mse_s{sd}.txt"
        fpath = out_dir / fname
        m.booster_.save_model(str(fpath))
        model_files[fname] = {
            "engine": "base60_mse",
            "seed": sd,
            "best_iteration": int(m.best_iteration_ or 0),
            "sha256": _sha256_file(fpath),
        }
        for c, g in zip(base60_cols, m.booster_.feature_importance(importance_type="gain")):
            gain_60[c] += float(g) / len(SEEDS)
        print(f"  -> 导出 {fname} (best_iter={m.best_iteration_})", flush=True)

    # 2. 引擎 B: v2_ranker (3 种子 LambdaRank)
    fit_idx = liq["trade_date"].loc[fit_m].sort_values(kind="mergesort").index
    es_idx = liq["trade_date"].loc[es_m].sort_values(kind="mergesort").index
    X_fit_91, y_fit_r = X_all91.loc[fit_idx], y_rel6.loc[fit_idx].astype(np.int32)
    X_es_91, y_es_r = X_all91.loc[es_idx], y_rel6.loc[es_idx].astype(np.int32)
    g_fit = liq["trade_date"].loc[fit_idx].value_counts(sort=False).reindex(liq["trade_date"].loc[fit_idx].unique()).to_numpy()
    g_es = liq["trade_date"].loc[es_idx].value_counts(sort=False).reindex(liq["trade_date"].loc[es_idx].unique()).to_numpy()
    gain_91: dict[str, float] = {c: 0.0 for c in all91_cols}

    for sd in SEEDS:
        m = lgb.LGBMRanker(
            objective="lambdarank",
            metric="ndcg",
            ndcg_eval_at=[5, 10, 20],
            lambdarank_truncation_level=30,
            label_gain=[0, 1, 2, 4, 8, 16],
            n_estimators=400,
            learning_rate=0.03,
            max_depth=4,
            num_leaves=15,
            min_child_samples=600,
            subsample=0.7,
            subsample_freq=1,
            colsample_bytree=0.65,
            reg_alpha=5.0,
            reg_lambda=25.0,
            random_state=sd,
            n_jobs=6,
            verbose=-1,
        )
        m.fit(
            X_fit_91,
            y_fit_r,
            group=g_fit,
            eval_set=[(X_es_91, y_es_r)],
            eval_group=[g_es],
            callbacks=[lgb.early_stopping(stopping_rounds=30, verbose=False)],
        )
        fname = f"v2_ranker_s{sd}.txt"
        fpath = out_dir / fname
        m.booster_.save_model(str(fpath))
        model_files[fname] = {
            "engine": "v2_ranker",
            "seed": sd,
            "best_iteration": int(m.best_iteration_ or 0),
            "sha256": _sha256_file(fpath),
        }
        for c, g in zip(all91_cols, m.booster_.feature_importance(importance_type="gain")):
            gain_91[c] += float(g) / len(SEEDS)
        print(f"  -> 导出 {fname} (best_iter={m.best_iteration_})", flush=True)

    manifest = {
        "schema_version": "ar46_cleandual_v1",
        "version_tag": ver,
        "as_of_date": as_of_date,
        "created_at_bj": datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S+08:00"),
        "purged_audit": {
            "fit_samples": int(fit_m.sum()),
            "es_samples": int(es_m.sum()),
            "fit_min_trade_date": min_trade_fit,
            "fit_max_exit_date": max_exit_fit,
            "es_max_trade_date": max_trade_es,
            "es_max_exit_date": max_exit_es,
            "strictly_purged": bool(max_exit_fit < as_of_date and max_exit_es < as_of_date),
        },
        "blend_spec": {
            "offensive_alpha": 0.60,
            "engine_weights": {"base60_mse": 0.50, "v2_ranker": 0.50},
            "panic_whitebox": {"pit_roe": 0.30, "neg_corr_pv_5d": 0.25},
        },
        "features": {
            "base60": base60_cols,
            "all91": all91_cols,
        },
        "models": model_files,
        "top_gains": {
            "base60_mse": sorted([(k, round(v, 1)) for k, v in gain_60.items()], key=lambda x: x[1], reverse=True)[:15],
            "v2_ranker": sorted([(k, round(v, 1)) for k, v in gain_91.items()], key=lambda x: x[1], reverse=True)[:15],
        },
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    if update_latest:
        latest_dir = MODELS_ROOT / "latest"
        if latest_dir.exists():
            shutil.rmtree(latest_dir)
        shutil.copytree(out_dir, latest_dir)
        print(f"  -> 同步 latest 模型目录: {latest_dir}", flush=True)

    print(f"[CleanDual 模型包导出完成] {out_dir} ({time.time()-t0:.1f}s)", flush=True)
    return manifest


def load_cleandual_bundle(bundle_dir: Path | None = None) -> dict[str, Any]:
    """加载已固化模型包并校验 SHA256 完整性，返回 LightGBM Booster 对象。"""
    bdir = bundle_dir or (MODELS_ROOT / "latest")
    m_path = bdir / "manifest.json"
    if not m_path.exists():
        raise FileNotFoundError(f"未找到 CleanDual 模型清单: {m_path}")
    manifest = json.loads(m_path.read_text(encoding="utf-8"))
    boosters: dict[str, list[lgb.Booster]] = {"base60_mse": [], "v2_ranker": []}
    for fname, meta in manifest["models"].items():
        fpath = bdir / fname
        if not fpath.exists():
            raise FileNotFoundError(f"缺少模型文件: {fpath}")
        actual_sha = _sha256_file(fpath)
        if actual_sha != meta["sha256"]:
            raise ValueError(f"模型文件哈希校验失败: {fname}")
        boosters[meta["engine"]].append(lgb.Booster(model_file=str(fpath)))
    return {"manifest": manifest, "boosters": boosters, "dir": bdir}


def predict_cleandual_scores(df_day: pd.DataFrame, bundle: dict[str, Any]) -> pd.DataFrame:
    """对单日或批量截面的流动性池 (>=2亿) 计算 CleanDual 正交融合评分。

    返回包含以下列的新 DataFrame（索引与输入对齐）：
    - `pred_base60_mse`, `pred_v2_ranker`
    - `rank_base60_mse`, `rank_v2_ranker`, `cleandual_score` (0~1 截面百分位融合分)
    """
    manifest = bundle["manifest"]
    boosters = bundle["boosters"]
    base60_cols = manifest["features"]["base60"]
    all91_cols = manifest["features"]["all91"]

    work = df_day.copy()
    if "trade_date" not in work.columns:
        work["trade_date"] = "single"
    X_all91 = _rank_features_by_date(work, all91_cols)
    X_base60 = X_all91[base60_cols]

    p60 = np.mean([b.predict(X_base60) for b in boosters["base60_mse"]], axis=0).astype(np.float32)
    p91 = np.mean([b.predict(X_all91) for b in boosters["v2_ranker"]], axis=0).astype(np.float32)

    out = pd.DataFrame(index=df_day.index)
    out["trade_date"] = work["trade_date"]
    out["pred_base60_mse"] = p60
    out["pred_v2_ranker"] = p91
    grp = out.groupby("trade_date", sort=False)
    out["rank_base60_mse"] = grp["pred_base60_mse"].rank(pct=True).astype(np.float32)
    out["rank_v2_ranker"] = grp["pred_v2_ranker"].rank(pct=True).astype(np.float32)
    w60 = float(manifest["blend_spec"]["engine_weights"]["base60_mse"])
    w91 = float(manifest["blend_spec"]["engine_weights"]["v2_ranker"])
    out["cleandual_score"] = (w60 * out["rank_base60_mse"] + w91 * out["rank_v2_ranker"]).astype(np.float32)
    return out.drop(columns=["trade_date"])


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="AR4.6-CleanDual Purged 模型固化器")
    ap.add_argument("--as-of", default="2026-11-27", help="Purged 截断基准日 YYYY-MM-DD（训练样本 exit_date < as_of）")
    ap.add_argument("--version", default=None, help="版本目录名（默认 cleandual_YYYYMMDD）")
    ap.add_argument("--no-latest", action="store_true", help="不覆盖 latest 目录")
    args = ap.parse_args()
    train_and_export_cleandual_bundle(
        as_of_date=args.as_of,
        version_tag=args.version,
        update_latest=not args.no_latest,
    )
