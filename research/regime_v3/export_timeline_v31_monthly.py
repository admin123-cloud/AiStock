# -*- coding: utf-8 -*-
"""导出 Regime 3.1 (C_HMM4_ROLL5Y_EWMA8_MONTHLY 月度热启动) 逐日数据并刷新交互全景图 HTML。"""
from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path
import numpy as np
import pandas as pd

CACHE_V3 = Path(r"F:\Aistock\storage\artifacts\factor_mining\cache\regime_v3")
OUT_DIR = Path(r"F:\Aistock\storage\artifacts\factor_mining\reports\regime_v3")
BRAIN = Path(r"C:\Users\Administrator\.gemini\antigravity\brain\eeb987be-be2e-4842-b974-a8d46672f393")

sys.path.insert(0, r"F:\Aistock\code\research\regime_v3")
from step6_adaptive_threshold_audit import add_adaptive_features  # noqa: E402
from step8_regime31_upgrades_audit import run_hmm_refit  # noqa: E402
from export_timeline_data import STATE_ORDER, STATE_ID, R0_ID  # noqa: E402


def main() -> None:
    day = add_adaptive_features(pd.read_parquet(CACHE_V3 / "market_unified_2010_2026.parquet"))
    neg_r2 = np.minimum(day["ew_r1"], 0.0) ** 2
    day["dvol_ewma_8"] = np.sqrt(neg_r2.ewm(halflife=8, min_periods=10, adjust=False).mean()) * np.sqrt(242) * 100.0
    labs = pd.read_parquet(CACHE_V3 / "v3_step6_adaptive_labels.parquet")

    prob_df, meta = run_hmm_refit(day, freq="M", window_days=1210, warm=True)
    print("MONTHLY_WARM meta:", meta)

    d = day.join(prob_df[["p_THRUST_BULL", "p_CALM_CHOP", "p_BEAR_GRIND", "p_STRESS_PANIC", "conf2"]], how="inner")
    d = d.rename(columns={"conf2": "regime_v3"})
    d["r0"] = labs["R0_AR1"]
    d = d[(d.index >= "2013-01-01") & d["regime_v3"].notna()].copy()

    d["flag_panic"] = (d["breadth20"] <= 18.0).astype(int)
    d["flag_thrust"] = ((d["b20_chg10"] >= 20.0) & (d["breadth20"] >= 50.0)).astype(int)
    d["ew_norm"] = d["ew_close"] / d["ew_close"].iloc[0] * 100.0
    d["hs300_norm"] = d["idx_000300"] / d["idx_000300"].iloc[0] * 100.0
    d["csi1000_norm"] = d["idx_000852"] / d["idx_000852"].iloc[0] * 100.0

    d.to_parquet(OUT_DIR / "regime_v31_monthly_daily_2013_2026.parquet")

    sp_id = (d["regime_v3"] != d["regime_v3"].shift()).cumsum()
    spells = []
    for _, g in d.groupby(sp_id):
        st = g["regime_v3"].iloc[0]
        ew_ret = (g["ew_close"].iloc[-1] / g["ew_close"].iloc[0] - 1.0) * 100.0
        hs_ret = (g["idx_000300"].iloc[-1] / g["idx_000300"].iloc[0] - 1.0) * 100.0
        spells.append([g.index[0], g.index[-1], STATE_ID[st], int(len(g)), round(float(ew_ret), 1), round(float(hs_ret), 1)])

    r0_sp_id = (d["r0"] != d["r0"].shift()).cumsum()
    r0_spells = [[g.index[0], g.index[-1], R0_ID.get(g["r0"].iloc[0], 2)] for _, g in d.groupby(r0_sp_id)]

    is_trans = (d["regime_v3"] != d["regime_v3"].shift()) | (d["regime_v3"] != d["regime_v3"].shift(-1))
    is_recent = d.index >= "2024-01-01"
    is_stride = (np.arange(len(d)) % 3 == 0)
    keep = is_recent | is_trans | is_stride | (d["flag_panic"] == 1) | (d["flag_thrust"] == 1)
    ds = d.loc[keep]

    pts = []
    for dt, r in ds.iterrows():
        flg = int(r["flag_panic"]) + 2 * int(r["flag_thrust"])
        pts.append([
            dt,
            round(float(r["ew_norm"]), 1),
            round(float(r["hs300_norm"]), 1),
            round(float(r["csi1000_norm"]), 1),
            STATE_ID[r["regime_v3"]],
            R0_ID.get(r["r0"], 2),
            int(round(float(r["p_THRUST_BULL"]) * 100)),
            int(round(float(r["p_CALM_CHOP"]) * 100)),
            int(round(float(r["p_BEAR_GRIND"]) * 100)),
            int(round(float(r["p_STRESS_PANIC"]) * 100)),
            round(float(r["ew_mom20"]), 1),
            round(float(r["dvol_ewma_8"]), 1),
            round(float(r["breadth20"]), 0),
            round(float(r["breadth60"]), 0),
            flg,
            round(float(r["style_lvs20"]), 1) if pd.notna(r["style_lvs20"]) else 0.0,
            round(float(r["amt_z120"]), 2) if pd.notna(r["amt_z120"]) else 1.0,
        ])

    payload = {"pts": pts, "spells": spells, "r0_spells": r0_spells}
    j_str = json.dumps(payload, separators=(",", ":"))
    (BRAIN / "scratch/timeline_payload_v31_monthly.json").write_text(j_str, encoding="utf-8")

    # 刷新交互 HTML
    p_html = BRAIN / "regime_v3_timeline.html"
    html = p_html.read_text(encoding="utf-8")
    html_new, n = re.subn(r"const DATA = \{.*?\};", lambda _: f"const DATA = {j_str};", html, count=1, flags=re.S)
    assert n == 1
    html_new = re.sub(
        r"C_HMM4_ROLL5Y[^<]*2013-01 ~ 2026-12",
        "C_HMM4_ROLL5Y_EWMA8_M (月度热启动) · 2013-01 ~ 2026-12",
        html_new,
    )
    html_new = re.sub(
        r"Regime 3\.0（上，全段 \d+ 段）",
        f"Regime 3.1 月度版（上，全段 {len(spells)} 段）",
        html_new,
    )
    html_new = html_new.replace(
        "5 年滑动窗口严格因果 4 态 HMM（T 日收盘判态、零未来函数）",
        "5 年滑动窗口月度热启动因果 4 态 HMM + EWMA8 下行波（T 日收盘判态、零未来函数）",
    )
    p_html.write_text(html_new, encoding="utf-8")

    # Node 语法检验
    js = re.findall(r"<script>(.*?)</script>", html_new, re.S)[-1]
    tf = Path(tempfile.gettempdir()) / "check_regime_v31_m.js"
    tf.write_text(js, encoding="utf-8")
    r = subprocess.run(["node", "--check", str(tf)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr

    print(f"HTML UPDATED: bytes={len(html_new)}, pts={len(pts)}, V3.1 spells={len(spells)}, R0 spells={len(r0_spells)}, node_exit=0")
    print("\nLatest 15 Regime 3.1 (Monthly Warm) spells:")
    for sp in spells[-15:]:
        print(f"  {sp[0]} ~ {sp[1]} | {STATE_ORDER[sp[2]]:12s} | {sp[3]:3d}d | EW={sp[4]:+5.1f}% | HS300={sp[5]:+5.1f}%")
    print("\nLatest 5 trading days:")
    print(d[["regime_v3", "p_THRUST_BULL", "p_CALM_CHOP", "p_BEAR_GRIND", "p_STRESS_PANIC", "ew_mom20", "dvol_ewma_8", "breadth20", "breadth60"]].tail(5).round(2).to_string())


if __name__ == "__main__":
    main()
