# -*- coding: utf-8 -*-
"""生成 Step 10（2014–2023 严密封存版）参数平原 + 纯现金净值交互式审稿看板。"""
from __future__ import annotations

import json
from pathlib import Path

JSON_PATH = Path(r"F:\Aistock\storage\artifacts\factor_mining\reports\regime_v3\step10_anti_overfit_2014_2023.json")
OUT_HTML = Path(r"C:\Users\Administrator\.gemini\antigravity\brain\eeb987be-be2e-4842-b974-a8d46672f393\step10_anti_overfit_2014_2023.html")


def main() -> None:
    data = json.loads(JSON_PATH.read_text(encoding="utf-8"))
    assert data["vault_cutoff"] == "2023-12-31"
    assert max(data["dates"]) <= "2023-12-31", "黑箱违规！"

    payload = json.dumps(data, ensure_ascii=False)
    html = f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Regime V3.2 · Step 10 防过拟合 2014–2023 审稿看板（2024–2026 封存）</title>
<style>
  :root {{
    --bg: #0b1020; --card: #121a2f; --border: #24304d;
    --text: #e6ecf8; --muted: #93a4c3;
    --green: #22c55e; --red: #ef4444; --amber: #f59e0b;
    --blue: #38bdf8; --purple: #a78bfa; --pink: #f472b6;
  }}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif; background: var(--bg); color: var(--text); padding: 20px; }}
  .wrap {{ max-width: 1380px; margin: 0 auto; display: flex; flex-direction: column; gap: 18px; }}
  .header {{ display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 12px; background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 16px 20px; }}
  .title {{ font-size: 20px; font-weight: 700; margin: 0; }}
  .sub {{ color: var(--muted); font-size: 13px; margin-top: 4px; }}
  .badge {{ display: inline-flex; align-items: center; gap: 6px; padding: 6px 12px; border-radius: 999px; font-size: 12px; font-weight: 600; background: rgba(34,197,94,.14); color: #86efac; border: 1px solid rgba(34,197,94,.35); }}
  .grid2 {{ display: grid; grid-template-columns: 1fr 1fr; gap: 18px; }}
  @media (max-width: 980px) {{ .grid2 {{ grid-template-columns: 1fr; }} }}
  .card {{ background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 16px 18px; }}
  .card h2 {{ font-size: 15px; margin: 0 0 6px 0; }}
  .card .hint {{ font-size: 12px; color: var(--muted); margin-bottom: 12px; }}
  canvas {{ width: 100%; height: 320px; display: block; }}
  .legend {{ display: flex; flex-wrap: wrap; gap: 12px; font-size: 12px; margin-top: 8px; color: var(--muted); }}
  .legend span {{ display: inline-flex; align-items: center; gap: 6px; }}
  .dot {{ width: 10px; height: 10px; border-radius: 50%; display: inline-block; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 12.5px; }}
  th, td {{ padding: 7px 8px; border-bottom: 1px solid var(--border); text-align: right; white-space: nowrap; }}
  th:first-child, td:first-child {{ text-align: left; }}
  th {{ color: var(--muted); font-weight: 600; background: rgba(255,255,255,.02); }}
  tr.hl {{ background: rgba(56,189,248,.09); }}
  .pos {{ color: #4ade80; font-weight: 600; }}
  .neg {{ color: #f87171; }}
  .warn {{ color: #fbbf24; font-weight: 600; }}
</style>
</head>
<body>
<div class="wrap">
  <div class="header">
    <div>
      <div class="title">Regime V3.2 · Step 10 防过拟合对照审稿看板（2014–2023 纯现金）</div>
      <div class="sub">口径：全A等权 ew_r1 + 零收益现金 ｜ T收盘信号 → T+2 结算 ｜ 1x=单边10bp，3x=单边30bp ｜ 严禁接入 DefMix 与老 AR 腿</div>
    </div>
    <div class="badge">🔒 2024–2026 黑箱严密封存（物理截断至 2023-12-29）</div>
  </div>

  <div class="card">
    <h2>1. 2014–2023 纯现金净值曲线（3x 交易成本，严格止步于 2023-12-29）</h2>
    <div class="hint">对比 Buy&Hold、VolTarget、MA60×VolTarget、基线1（饱和动量）、基线2（CJM 2/3态 WF）、基线3（CJM + 左侧深冰点腿）</div>
    <canvas id="navCanvas" height="340"></canvas>
    <div class="legend" id="navLegend"></div>
  </div>

  <div class="grid2">
    <div class="card">
      <h2>2A. 参数平原：CJM（连续）vs JM（离散）跳跃惩罚 λ</h2>
      <div class="hint">纵轴为 2014–2023 3x 成本夏普。CJM 随 λ 增大单调稳健攀升；离散 JM 在 λ≥50 处断崖崩塌（-60.9%）。</div>
      <canvas id="lamCanvas" height="300"></canvas>
      <div class="legend">
        <span><i class="dot" style="background:#38bdf8"></i>CJM-2 态（连续）</span>
        <span><i class="dot" style="background:#a78bfa"></i>CJM-3 态（连续）</span>
        <span><i class="dot" style="background:#f59e0b"></i>JM-2 态（离散对照）</span>
        <span><i class="dot" style="background:#f472b6"></i>JM-3 态（离散对照）</span>
        <span><i class="dot" style="background:#94a3b8"></i>虚线 = Buy&Hold (0.514)</span>
      </div>
    </div>
    <div class="card">
      <h2>2B. 参数平原：基线 1 平滑饱和尺度 c（1x vs 3x 摩擦衰减）</h2>
      <div class="hint">无时间惩罚 λ 导致日频换手高达 12.8x~27.6x/yr，1x 夏普虽有 0.68~0.75，但 3x 成本下被严重吃干（衰减 0.36~0.63）。</div>
      <canvas id="cCanvas" height="300"></canvas>
      <div class="legend">
        <span><i class="dot" style="background:#22c55e"></i>B1 1x 成本夏普</span>
        <span><i class="dot" style="background:#ef4444"></i>B1 3x 成本夏普</span>
        <span><i class="dot" style="background:#94a3b8"></i>虚线 = Buy&Hold (0.514)</span>
      </div>
    </div>
  </div>

  <div class="card">
    <h2>3. 核心对照全量评分表（2014–2023 纯现金，按 3x 成本裁决）</h2>
    <div style="overflow-x:auto;">
      <table id="mainTable"></table>
    </div>
  </div>
</div>

<script>
const DATA = {payload};

function setupCanvas(id, hPx) {{
  const c = document.getElementById(id);
  const dpr = window.devicePixelRatio || 1;
  const w = c.clientWidth || 600;
  const h = hPx || 320;
  c.width = w * dpr;
  c.height = h * dpr;
  c.style.height = h + "px";
  const ctx = c.getContext("2d");
  ctx.scale(dpr, dpr);
  return {{ ctx, w, h }};
}}

function drawNav() {{
  const {{ ctx, w, h }} = setupCanvas("navCanvas", 340);
  const pad = {{ l: 54, r: 22, t: 18, b: 32 }};
  const pw = w - pad.l - pad.r;
  const ph = h - pad.t - pad.b;
  const dates = DATA.dates;
  const series = [
    ["B0_BH_EW", "B0_BH 全A等权", "#94a3b8", 1.5, [4,4]],
    ["B0_MA60_VOLTGT", "B0_MA60×VolTgt", "#64748b", 1.3, [2,3]],
    ["B1_SAT_c1.5", "B1_饱和动量(c=1.5)", "#f87171", 1.8, []],
    ["B2_CJM2_WF_AUTO", "B2_CJM2_WF", "#38bdf8", 2.0, []],
    ["B2_CJM3_WF_AUTO", "B2_CJM3_WF", "#a78bfa", 2.0, []],
    ["B3_CJM2_WF + Rev20", "B3_CJM2_WF + 左侧冰点20d", "#22c55e", 2.4, []],
    ["B3_CJM3_WF + Rev20", "B3_CJM3_WF + 左侧冰点20d", "#f59e0b", 2.4, []],
  ];
  let yMin = 1e9, yMax = -1e9;
  for (const [k] of series) {{
    for (const v of DATA.nav3[k]) {{
      if (v < yMin) yMin = v;
      if (v > yMax) yMax = v;
    }}
  }}
  yMin = Math.max(0.6, Math.floor(yMin * 10) / 10);
  yMax = Math.ceil(yMax * 10) / 10;

  // 时代底色：16-18 与 22-23 震荡熊
  const shadeEra = (d0, d1) => {{
    const i0 = dates.findIndex(d => d >= d0);
    let i1 = dates.findIndex(d => d > d1);
    if (i1 < 0) i1 = dates.length - 1;
    if (i0 >= 0 && i1 > i0) {{
      const x0 = pad.l + (i0 / (dates.length - 1)) * pw;
      const x1 = pad.l + (i1 / (dates.length - 1)) * pw;
      ctx.fillStyle = "rgba(239,68,68,0.06)";
      ctx.fillRect(x0, pad.t, x1 - x0, ph);
    }}
  }};
  shadeEra("2016-01-01", "2018-12-31");
  shadeEra("2022-01-01", "2023-12-31");

  // 网格
  ctx.strokeStyle = "#1e293b";
  ctx.lineWidth = 1;
  ctx.fillStyle = "#93a4c3";
  ctx.font = "11px sans-serif";
  for (let g = 0; g <= 5; g++) {{
    const val = yMin + (yMax - yMin) * (g / 5);
    const y = pad.t + ph - (g / 5) * ph;
    ctx.beginPath(); ctx.moveTo(pad.l, y); ctx.lineTo(w - pad.r, y); ctx.stroke();
    ctx.fillText(val.toFixed(2), 10, y + 4);
  }}
  for (let yr = 2014; yr <= 2023; yr++) {{
    const idx = dates.findIndex(d => d >= yr + "-01-01");
    if (idx >= 0) {{
      const x = pad.l + (idx / (dates.length - 1)) * pw;
      ctx.beginPath(); ctx.moveTo(x, pad.t); ctx.lineTo(x, pad.t + ph); ctx.stroke();
      ctx.fillText(String(yr), x - 12, h - 10);
    }}
  }}

  const leg = document.getElementById("navLegend");
  leg.innerHTML = "";
  for (const [k, label, col, lw, dash] of series) {{
    const arr = DATA.nav3[k];
    ctx.save();
    ctx.strokeStyle = col;
    ctx.lineWidth = lw;
    ctx.setLineDash(dash);
    ctx.beginPath();
    for (let i = 0; i < arr.length; i++) {{
      const x = pad.l + (i / (arr.length - 1)) * pw;
      const y = pad.t + ph - ((arr[i] - yMin) / (yMax - yMin)) * ph;
      if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
    }}
    ctx.stroke();
    ctx.restore();
    const s = DATA.main_table[k];
    const sp = document.createElement("span");
    sp.innerHTML = `<i class="dot" style="background:${{col}}"></i>${{label}} (Sh3x=${{s.sh3x.toFixed(2)}}, DD=${{s["dd3%"].toFixed(1)}}%)`;
    leg.appendChild(sp);
  }}
}}

function drawLineChart(id, labels, datasets, yMin, yMax, refLine) {{
  const {{ ctx, w, h }} = setupCanvas(id, 300);
  const pad = {{ l: 48, r: 24, t: 22, b: 34 }};
  const pw = w - pad.l - pad.r;
  const ph = h - pad.t - pad.b;

  ctx.strokeStyle = "#1e293b";
  ctx.lineWidth = 1;
  ctx.fillStyle = "#93a4c3";
  ctx.font = "11px sans-serif";
  for (let g = 0; g <= 5; g++) {{
    const val = yMin + (yMax - yMin) * (g / 5);
    const y = pad.t + ph - (g / 5) * ph;
    ctx.beginPath(); ctx.moveTo(pad.l, y); ctx.lineTo(w - pad.r, y); ctx.stroke();
    ctx.fillText(val.toFixed(2), 6, y + 4);
  }}
  for (let i = 0; i < labels.length; i++) {{
    const x = pad.l + (i / (labels.length - 1)) * pw;
    ctx.fillText(labels[i], x - 12, h - 10);
  }}

  // 基准参考线
  if (refLine !== undefined) {{
    const ry = pad.t + ph - ((refLine - yMin) / (yMax - yMin)) * ph;
    ctx.save();
    ctx.strokeStyle = "#94a3b8";
    ctx.setLineDash([5, 5]);
    ctx.beginPath(); ctx.moveTo(pad.l, ry); ctx.lineTo(w - pad.r, ry); ctx.stroke();
    ctx.restore();
  }}

  for (const ds of datasets) {{
    ctx.save();
    ctx.strokeStyle = ds.color;
    ctx.lineWidth = 2.2;
    ctx.beginPath();
    ds.values.forEach((v, i) => {{
      const x = pad.l + (i / (labels.length - 1)) * pw;
      const y = pad.t + ph - ((v - yMin) / (yMax - yMin)) * ph;
      if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
    }});
    ctx.stroke();
    ds.values.forEach((v, i) => {{
      const x = pad.l + (i / (labels.length - 1)) * pw;
      const y = pad.t + ph - ((v - yMin) / (yMax - yMin)) * ph;
      ctx.fillStyle = ds.color;
      ctx.beginPath(); ctx.arc(x, y, 4, 0, Math.PI * 2); ctx.fill();
      ctx.fillStyle = "#e6ecf8";
      ctx.fillText(v.toFixed(2), x - 11, y - 8);
    }});
    ctx.restore();
  }}
}}

function renderTable() {{
  const tbl = document.getElementById("mainTable");
  const bh = DATA.main_table["B0_BH_EW"].era_sh3;
  const rows = [
    "B0_BH_EW", "B0_VOLTGT", "B0_MA60_VOLTGT",
    "B1_SAT_c1.5", "B1_SAT_c1.5_expZ",
    "B2_CJM2_WF_AUTO", "B2_CJM3_WF_AUTO", "B2_CJM2_lam20",
    "REV_ONLY_b15_H20",
    "B3_B1_c1.5 + Rev20", "B3_CJM2_WF + Rev20", "B3_CJM3_WF + Rev20"
  ];
  const hl = new Set(["B2_CJM3_WF_AUTO", "B3_CJM2_WF + Rev20", "B3_CJM3_WF + Rev20"]);
  let html = `<thead><tr>
    <th>模型名称</th><th>Sh1x</th><th>Sh3x</th><th>衰减</th><th>年化3x</th><th>最大回撤3x</th><th>Calmar</th><th>年换手</th><th>均仓</th>
    <th>14-15</th><th>16-18(熊)</th><th>19-21</th><th>22-23(熊)</th><th>胜BH时代</th>
  </tr></thead><tbody>`;
  for (const k of rows) {{
    const r = DATA.main_table[k];
    const wins = ["14-15","16-18","19-21","22-23"].filter(e => r.era_sh3[e] > bh[e]).length;
    const decCls = r.decay < 0.20 ? "pos" : "neg";
    html += `<tr class="${{hl.has(k) ? "hl" : ""}}">
      <td>${{k}}</td>
      <td>${{r.sh1x.toFixed(3)}}</td>
      <td class="${{r.sh3x >= 0.514 ? "pos" : ""}}">${{r.sh3x.toFixed(3)}}</td>
      <td class="${{decCls}}">${{r.decay.toFixed(3)}}</td>
      <td>${{r["ann3%"].toFixed(2)}}%</td>
      <td>${{r["dd3%"].toFixed(2)}}%</td>
      <td>${{r.calmar3x.toFixed(2)}}</td>
      <td>${{r.turn_yr.toFixed(1)}}x</td>
      <td>${{r["avg_w%"].toFixed(1)}}%</td>
      <td>${{r.era_sh3["14-15"].toFixed(2)}}</td>
      <td>${{r.era_sh3["16-18"].toFixed(2)}}</td>
      <td>${{r.era_sh3["19-21"].toFixed(2)}}</td>
      <td>${{r.era_sh3["22-23"].toFixed(2)}}</td>
      <td class="${{wins >= 3 ? "pos" : ""}}">${{wins}}/4</td>
    </tr>`;
  }}
  html += "</tbody>";
  tbl.innerHTML = html;
}}

function renderAll() {{
  drawNav();
  const lamL = DATA.plateaus.cjm2_lam.map(x => "λ=" + x.param);
  drawLineChart("lamCanvas", lamL, [
    {{ color: "#38bdf8", values: DATA.plateaus.cjm2_lam.map(x => x.sh3x) }},
    {{ color: "#a78bfa", values: DATA.plateaus.cjm3_lam.map(x => x.sh3x) }},
    {{ color: "#f59e0b", values: DATA.plateaus.jm2_lam.map(x => x.sh3x) }},
    {{ color: "#f472b6", values: DATA.plateaus.jm3_lam.map(x => x.sh3x) }},
  ], 0.0, 0.72, 0.514);

  const cL = DATA.plateaus.b1_c.map(x => "c=" + x.param);
  drawLineChart("cCanvas", cL, [
    {{ color: "#22c55e", values: DATA.plateaus.b1_c.map(x => x.sh1x) }},
    {{ color: "#ef4444", values: DATA.plateaus.b1_c.map(x => x.sh3x) }},
  ], -0.4, 0.85, 0.514);

  renderTable();
}}
window.addEventListener("resize", renderAll);
renderAll();
</script>
</body>
</html>
"""
    OUT_HTML.write_text(html, encoding="utf-8")
    print(f"[SAVED] {OUT_HTML} ({len(html)} bytes)")


if __name__ == "__main__":
    main()
