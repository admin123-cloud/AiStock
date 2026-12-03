# -*- coding: utf-8 -*-
"""生成 Step 11 一次性盲测解封终考 + 2026 K线/价格与三轨堆叠仓位交互式复核看板。"""
from __future__ import annotations

import json
from pathlib import Path

JSON_PATH = Path(r"F:\Aistock\storage\artifacts\factor_mining\reports\regime_v3\step11_blind_unseal_2024_2026.json")
OUT_HTML = Path(r"C:\Users\Administrator\.gemini\antigravity\brain\eeb987be-be2e-4842-b974-a8d46672f393\step11_blind_unseal_2024_2026.html")


def main() -> None:
    data = json.loads(JSON_PATH.read_text(encoding="utf-8"))
    payload = json.dumps(data, ensure_ascii=False)

    html = f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Regime V3.2 · Step 11 2024–2026 黑箱盲测终考与 2026 实战复核</title>
<style>
  :root {{
    --bg: #0b1020; --card: #121a2f; --border: #24304d;
    --text: #e6ecf8; --muted: #93a4c3;
    --green: #22c55e; --red: #ef4444; --amber: #f59e0b;
    --blue: #38bdf8; --purple: #a78bfa; --emerald: #10b981;
  }}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif; background: var(--bg); color: var(--text); padding: 18px; }}
  .wrap {{ max-width: 1420px; margin: 0 auto; display: flex; flex-direction: column; gap: 16px; }}
  .header {{ display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 12px; background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 16px 20px; }}
  .title {{ font-size: 20px; font-weight: 700; }}
  .sub {{ font-size: 12.5px; color: var(--muted); margin-top: 4px; }}
  .badge {{ padding: 6px 12px; border-radius: 999px; font-size: 12px; font-weight: 600; background: rgba(56,189,248,.14); color: #7dd3fc; border: 1px solid rgba(56,189,248,.35); }}
  .kpis {{ display: grid; grid-template-columns: repeat(4, 1fr); gap: 12px; }}
  @media (max-width: 980px) {{ .kpis {{ grid-template-columns: repeat(2, 1fr); }} }}
  .kpi {{ background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 12px 14px; }}
  .kpi .k {{ font-size: 12px; color: var(--muted); }}
  .kpi .v {{ font-size: 22px; font-weight: 700; margin-top: 4px; }}
  .kpi .d {{ font-size: 11.5px; color: var(--muted); margin-top: 2px; }}
  .card {{ background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 16px 18px; position: relative; }}
  .card-head {{ display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 10px; margin-bottom: 8px; }}
  .card h2 {{ font-size: 15px; margin: 0; }}
  .hint {{ font-size: 12px; color: var(--muted); margin-bottom: 10px; }}
  .btn-group {{ display: inline-flex; gap: 6px; }}
  .btn {{ background: #1a2542; color: #cbd5e1; border: 1px solid var(--border); border-radius: 6px; padding: 5px 10px; font-size: 12px; cursor: pointer; }}
  .btn.active {{ background: #0284c7; color: #fff; border-color: #38bdf8; }}
  canvas {{ width: 100%; display: block; }}
  .legend {{ display: flex; flex-wrap: wrap; gap: 14px; font-size: 12px; margin-top: 8px; color: var(--muted); }}
  .legend span {{ display: inline-flex; align-items: center; gap: 6px; }}
  .dot {{ width: 10px; height: 10px; border-radius: 3px; display: inline-block; }}
  #tooltip {{ position: fixed; pointer-events: none; display: none; background: rgba(11,16,32,0.95); border: 1px solid #38bdf8; border-radius: 8px; padding: 10px 12px; font-size: 12px; line-height: 1.55; z-index: 99; min-width: 240px; box-shadow: 0 8px 24px rgba(0,0,0,.5); }}
  table {{ width: 100%; border-collapse: collapse; font-size: 12px; }}
  th, td {{ padding: 6px 8px; border-bottom: 1px solid var(--border); text-align: right; white-space: nowrap; }}
  th:first-child, td:first-child, th:nth-child(2), td:nth-child(2) {{ text-align: left; }}
  th {{ color: var(--muted); font-weight: 600; background: rgba(255,255,255,.02); }}
  tr.hl {{ background: rgba(56,189,248,.10); }}
  .pos {{ color: #4ade80; font-weight: 600; }}
  .neg {{ color: #f87171; }}
</style>
</head>
<body>
<div class="wrap">
  <div class="header">
    <div>
      <div class="title">Regime V3.2 · Step 11 一次性黑箱盲测终考（2024–2026）与 2026 实战仓位复核</div>
      <div class="sub">参数 100% 冻结自 Step 10/10.5 ｜ 纯现金 3x 成本（单边 30bp）｜ T收盘 → T+2 结算 ｜ 零事后补丁</div>
    </div>
    <div class="badge">✅ 2024–2026 一次性开箱完成（截止 2026-11-30）</div>
  </div>

  <div class="kpis">
    <div class="kpi">
      <div class="k">★盲测选手1：LIN1.5_E10 + Rev20</div>
      <div class="v" style="color:#38bdf8;">Sh3x 0.775</div>
      <div class="d">2024–2026 保持率 109.2% ｜ 2026震荡年 +0.42 (回撤5.8%)</div>
    </div>
    <div class="kpi">
      <div class="k">★盲测选手2：SAT2.5_E10 + Rev20</div>
      <div class="v" style="color:#10b981;">Sh3x 0.762</div>
      <div class="d">2024–2026 保持率 109.1% ｜ 2026震荡年 +0.44 (回撤5.7%)</div>
    </div>
    <div class="kpi">
      <div class="k">有偏参照：OLD_HMM31 连续 + Rev20</div>
      <div class="v" style="color:#a78bfa;">Sh3x 0.867</div>
      <div class="d">零补丁双腿 ｜ 2026震荡年 +0.39 (回撤仅3.9%)</div>
    </div>
    <div class="kpi">
      <div class="k">基准对照：全A等权 Buy &amp; Hold</div>
      <div class="v" style="color:#f87171;">2026 -17.2%</div>
      <div class="d">2024–2026 Sh 0.403 (回撤31.3%) ｜ 2026 Sh -0.60</div>
    </div>
  </div>

  <div class="card">
    <div class="card-head">
      <h2>1. 2025-11 ~ 2026-12 实战复核图：行情走势 + 三轨仓位拆解（移动鼠标查看逐日细节）</h2>
      <div class="btn-group">
        <button class="btn active" id="btnBoth" onclick="setPriceMode('both')">全A等权 + 上证双轴</button>
        <button class="btn" id="btnEw" onclick="setPriceMode('ew')">仅全A等权(含MA20/60)</button>
        <button class="btn" id="btnSh" onclick="setPriceMode('sh')">仅上证指数</button>
      </div>
    </div>
    <div class="hint">
      上区：行情曲线（橙色竖带标注全A宽度 breadth20 ≤ 15% 深冰点触发日）；
      中区 1：老 HMM3.1 硬切（红柱）vs 连续概率（紫线）；
      中区 2：★盲测选手1 `LIN1.5_E10+Rev20`（蓝=0.7趋势腿，橙=0.3冰点腿）；
      下区 3：★盲测选手2 `SAT2.5_E10+Rev20`（绿=0.7趋势腿，橙=0.3冰点腿）。
    </div>
    <canvas id="kCanvas" height="650"></canvas>
    <div class="legend">
      <span><i class="dot" style="background:#f8fafc"></i>全A等权</span>
      <span><i class="dot" style="background:#f472b6"></i>上证指数</span>
      <span><i class="dot" style="background:rgba(245,158,11,0.35)"></i>breadth20 ≤ 15% 冰点日</span>
      <span><i class="dot" style="background:#ef4444"></i>OLD_HMM31 硬切</span>
      <span><i class="dot" style="background:#a78bfa"></i>OLD_HMM31 连续</span>
      <span><i class="dot" style="background:#38bdf8"></i>选手1 趋势腿(0.7)</span>
      <span><i class="dot" style="background:#10b981"></i>选手2 趋势腿(0.7)</span>
      <span><i class="dot" style="background:#f59e0b"></i>独立左侧冰点腿(0.3)</span>
    </div>
  </div>

  <div class="card">
    <h2>2. 2024–2026 纯现金 3x 成本盲测净值曲线（全量 704 交易日）</h2>
    <div class="hint">对比 Buy&amp;Hold、两支纯盲测主力、淘汰注脚 CJM3 以及老 HMM 3.1 有偏参照组</div>
    <canvas id="navCanvas" height="320"></canvas>
    <div class="legend" id="navLegend"></div>
  </div>

  <div class="card">
    <h2>3. 终考核心成绩单（2024–2026 纯盲测 + 2026 震荡年 + 2014–2026 13年全周期）</h2>
    <div style="overflow-x:auto;"><table id="scoreTable"></table></div>
  </div>
</div>
<div id="tooltip"></div>

<script>
const DATA = {payload};
let priceMode = "both";
let hoverIdx = -1;

function setPriceMode(m) {{
  priceMode = m;
  ["btnBoth","btnEw","btnSh"].forEach(id => document.getElementById(id).classList.remove("active"));
  document.getElementById(m === "both" ? "btnBoth" : (m === "ew" ? "btnEw" : "btnSh")).classList.add("active");
  drawK2026();
}}

function setupCanvas(id, hPx) {{
  const c = document.getElementById(id);
  const dpr = window.devicePixelRatio || 1;
  const w = c.clientWidth || 900;
  const h = hPx;
  c.width = w * dpr;
  c.height = h * dpr;
  c.style.height = h + "px";
  const ctx = c.getContext("2d");
  ctx.scale(dpr, dpr);
  return {{ c, ctx, w, h }};
}}

function drawK2026() {{
  const {{ c, ctx, w, h }} = setupCanvas("kCanvas", 650);
  const k = DATA.k2026;
  const n = k.dates.length;
  const padL = 58, padR = 58;
  const pw = w - padL - padR;

  // 4 个垂直面板区域
  const pPrice = {{ y: 16, h: 220 }};
  const pTr1   = {{ y: 258, h: 105, title: "轨道 1 · OLD_HMM31 硬切 (红) vs 连续概率 (紫) [无补丁]" }};
  const pTr2   = {{ y: 386, h: 105, title: "轨道 2 · ★盲测选手1 B3_B1_LIN1.5_E10+Rev20 (蓝=0.7趋势 / 橙=0.3冰点)" }};
  const pTr3   = {{ y: 514, h: 105, title: "轨道 3 · ★盲测选手2 B3_B1_SAT2.5_E10+Rev20 (绿=0.7趋势 / 橙=0.3冰点)" }};

  const xOf = i => padL + (i / (n - 1)) * pw;

  // 背景与月份网格
  ctx.fillStyle = "#0e1528";
  [pPrice, pTr1, pTr2, pTr3].forEach(p => ctx.fillRect(padL, p.y, pw, p.h));

  // 冰点日高亮背景（breadth20 <= 15）
  for (let i = 0; i < n; i++) {{
    if (k.breadth20[i] !== null && k.breadth20[i] <= 15.0) {{
      const x = xOf(i);
      const bw = Math.max(2, pw / n + 0.5);
      ctx.fillStyle = "rgba(245,158,11,0.16)";
      ctx.fillRect(x - bw / 2, pPrice.y, bw, pPrice.h);
    }}
  }}

  // 月份刻度线
  ctx.strokeStyle = "#1e293b";
  ctx.lineWidth = 1;
  ctx.fillStyle = "#93a4c3";
  ctx.font = "11px sans-serif";
  let prevYm = "";
  for (let i = 0; i < n; i++) {{
    const ym = k.dates[i].slice(0, 7);
    if (ym !== prevYm) {{
      prevYm = ym;
      const x = xOf(i);
      [pPrice, pTr1, pTr2, pTr3].forEach(p => {{
        ctx.beginPath(); ctx.moveTo(x, p.y); ctx.lineTo(x, p.y + p.h); ctx.stroke();
      }});
      ctx.fillText(ym.slice(2), x + 2, h - 8);
    }}
  }}

  // 绘制行情曲线（全A等权 / 上证指数）
  const drawSeries = (arr, color, lw, dash, axisSide) => {{
    const vals = arr.filter(v => v !== null);
    const lo = Math.min(...vals) * 0.985;
    const hi = Math.max(...vals) * 1.015;
    ctx.save();
    ctx.strokeStyle = color;
    ctx.lineWidth = lw;
    ctx.setLineDash(dash || []);
    ctx.beginPath();
    let started = false;
    for (let i = 0; i < n; i++) {{
      if (arr[i] === null) continue;
      const x = xOf(i);
      const y = pPrice.y + pPrice.h - ((arr[i] - lo) / (hi - lo)) * pPrice.h;
      if (!started) {{ ctx.moveTo(x, y); started = true; }} else ctx.lineTo(x, y);
    }}
    ctx.stroke();
    ctx.restore();
    if (axisSide) {{
      ctx.fillStyle = color;
      ctx.font = "10.5px sans-serif";
      for (let g = 0; g <= 4; g++) {{
        const v = lo + (hi - lo) * (g / 4);
        const y = pPrice.y + pPrice.h - (g / 4) * pPrice.h;
        if (axisSide === "left") ctx.fillText(v.toFixed(0), 6, y + 4);
        else ctx.fillText(v.toFixed(0), w - padR + 6, y + 4);
      }}
    }}
    return {{ lo, hi }};
  }};

  if (priceMode === "ew") {{
    const r = drawSeries(k.ew_close, "#f8fafc", 2.0, [], "left");
    // MA20 / MA60 同刻度
    const drawSameScale = (arr, col, dash) => {{
      ctx.save(); ctx.strokeStyle = col; ctx.lineWidth = 1.2; ctx.setLineDash(dash);
      ctx.beginPath(); let st = false;
      for (let i = 0; i < n; i++) {{
        if (arr[i] === null) continue;
        const x = xOf(i);
        const y = pPrice.y + pPrice.h - ((arr[i] - r.lo) / (r.hi - r.lo)) * pPrice.h;
        if (!st) {{ ctx.moveTo(x, y); st = true; }} else ctx.lineTo(x, y);
      }}
      ctx.stroke(); ctx.restore();
    }};
    drawSameScale(k.ew_ma20, "#38bdf8", [3,3]);
    drawSameScale(k.ew_ma60, "#f59e0b", [5,4]);
  }} else if (priceMode === "sh") {{
    drawSeries(k.sh_close, "#f472b6", 2.0, [], "left");
  }} else {{
    drawSeries(k.ew_close, "#f8fafc", 2.0, [], "left");
    drawSeries(k.sh_close, "#f472b6", 1.7, [3,2], "right");
  }}

  // 辅助画仓位轨道框与 0%/50%/100% 刻度
  const drawTrackFrame = (p) => {{
    ctx.strokeStyle = "#24304d"; ctx.lineWidth = 1;
    ctx.strokeRect(padL, p.y, pw, p.h);
    ctx.fillStyle = "#cbd5e1"; ctx.font = "11.5px sans-serif";
    ctx.fillText(p.title, padL + 6, p.y - 5);
    ctx.fillStyle = "#64748b"; ctx.font = "10px sans-serif";
    [0, 0.5, 1.0].forEach(lv => {{
      const y = p.y + p.h - lv * p.h;
      ctx.strokeStyle = "rgba(148,163,184,0.16)";
      ctx.beginPath(); ctx.moveTo(padL, y); ctx.lineTo(padL + pw, y); ctx.stroke();
      ctx.fillText((lv * 100).toFixed(0) + "%", 22, y + 3);
    }});
  }};

  // 轨道 1：OLD_HMM31 硬切 + 连续
  drawTrackFrame(pTr1);
  const bw = Math.max(1.8, pw / n);
  for (let i = 0; i < n; i++) {{
    if (k.hmm_bin[i] > 0.5) {{
      ctx.fillStyle = "rgba(239,68,68,0.38)";
      ctx.fillRect(xOf(i) - bw / 2, pTr1.y, bw, pTr1.h);
    }}
  }}
  ctx.strokeStyle = "#a78bfa"; ctx.lineWidth = 1.8;
  ctx.beginPath();
  for (let i = 0; i < n; i++) {{
    const x = xOf(i), y = pTr1.y + pTr1.h - k.hmm_cont[i] * pTr1.h;
    if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
  }}
  ctx.stroke();

  // 轨道 2 & 3：堆叠面积图（趋势腿 + 左侧冰点腿）
  const drawStacked = (p, trendArr, revArr, trendCol, revCol) => {{
    drawTrackFrame(p);
    for (let i = 0; i < n; i++) {{
      const x = xOf(i) - bw / 2;
      const tH = Math.min(1, trendArr[i]) * p.h;
      const rH = Math.min(1 - trendArr[i], revArr[i]) * p.h;
      if (tH > 0.3) {{
        ctx.fillStyle = trendCol;
        ctx.fillRect(x, p.y + p.h - tH, bw + 0.4, tH);
      }}
      if (rH > 0.3) {{
        ctx.fillStyle = revCol;
        ctx.fillRect(x, p.y + p.h - tH - rH, bw + 0.4, rH);
      }}
    }}
    // 总仓位描边
    ctx.strokeStyle = "#e2e8f0"; ctx.lineWidth = 1.1;
    ctx.beginPath();
    for (let i = 0; i < n; i++) {{
      const tot = Math.min(1, trendArr[i] + revArr[i]);
      const x = xOf(i), y = p.y + p.h - tot * p.h;
      if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
    }}
    ctx.stroke();
  }};

  drawStacked(pTr2, k.lin_trend, k.rev_leg, "rgba(56,189,248,0.68)", "rgba(245,158,11,0.82)");
  drawStacked(pTr3, k.sat_trend, k.rev_leg, "rgba(16,185,129,0.68)", "rgba(245,158,11,0.82)");

  // 悬停十字线
  if (hoverIdx >= 0 && hoverIdx < n) {{
    const x = xOf(hoverIdx);
    ctx.save();
    ctx.strokeStyle = "rgba(255,255,255,0.65)";
    ctx.setLineDash([4, 3]);
    ctx.beginPath(); ctx.moveTo(x, pPrice.y); ctx.lineTo(x, pTr3.y + pTr3.h); ctx.stroke();
    ctx.restore();
  }}

  c.onmousemove = (e) => {{
    const rect = c.getBoundingClientRect();
    const mx = e.clientX - rect.left;
    const idx = Math.round(((mx - padL) / pw) * (n - 1));
    if (idx < 0 || idx >= n) {{ hoverIdx = -1; document.getElementById("tooltip").style.display = "none"; return; }}
    hoverIdx = idx;
    drawK2026();
    const tip = document.getElementById("tooltip");
    tip.style.display = "block";
    tip.style.left = Math.min(window.innerWidth - 270, e.clientX + 16) + "px";
    tip.style.top = Math.min(window.innerHeight - 200, e.clientY + 12) + "px";
    tip.innerHTML = `
      <div style="font-weight:700;color:#38bdf8;margin-bottom:4px;">${{k.dates[idx]}}</div>
      <div>全A等权: <b>${{k.ew_close[idx]}}</b> ｜ 上证: <b>${{k.sh_close[idx]}}</b></div>
      <div>breadth20: <b style="color:${{k.breadth20[idx]<=15?'#f59e0b':'#e6ecf8'}}">${{k.breadth20[idx]}}%</b> ｜ dvol8: <b>${{k.dvol_ewma_8[idx]}}%</b></div>
      <hr style="border:none;border-top:1px solid #24304d;margin:5px 0;"/>
      <div>老HMM硬切/连续: <b>${{(k.hmm_bin[idx]*100).toFixed(0)}}%</b> / <b>${{(k.hmm_cont[idx]*100).toFixed(0)}}%</b></div>
      <div style="color:#7dd3fc;">★选手1 LIN双腿: <b>${{(k.lin_tot[idx]*100).toFixed(0)}}%</b> (趋势${{(k.lin_trend[idx]*100).toFixed(0)}}% + 冰点${{(k.rev_leg[idx]*100).toFixed(0)}}%)</div>
      <div style="color:#6ee7b7;">★选手2 SAT双腿: <b>${{(k.sat_tot[idx]*100).toFixed(0)}}%</b> (趋势${{(k.sat_trend[idx]*100).toFixed(0)}}% + 冰点${{(k.rev_leg[idx]*100).toFixed(0)}}%)</div>
    `;
  }};
  c.onmouseleave = () => {{ hoverIdx = -1; document.getElementById("tooltip").style.display = "none"; drawK2026(); }};
}}

function drawOosNav() {{
  const {{ ctx, w, h }} = setupCanvas("navCanvas", 320);
  const pad = {{ l: 50, r: 20, t: 16, b: 30 }};
  const pw = w - pad.l - pad.r, ph = h - pad.t - pad.b;
  const dates = DATA.oos_dates;
  const lines = [
    ["B0_BH_EW", "B0_BH 全A等权", "#94a3b8", 1.5, [4,4]],
    ["B1_LIN_s1.5_expZ_E10", "选手1·单趋势", "#60a5fa", 1.4, [3,3]],
    ["B3_B1_LIN1.5_E10+Rev20", "★盲测选手1 LIN双腿", "#38bdf8", 2.5, []],
    ["B3_B1_SAT2.5_E10+Rev20", "★盲测选手2 SAT双腿", "#10b981", 2.2, []],
    ["B3_CJM3_roll252_WF+Rev20", "淘汰注脚 CJM3双腿", "#f59e0b", 1.5, [2,2]],
    ["OLD_HMM31_BULL_CONF2", "有偏参照 HMM硬切", "#ef4444", 1.6, [5,3]],
    ["OLD_HMM31_CONT+Rev20", "有偏参照 HMM连续+冰", "#a78bfa", 2.0, []],
  ];
  let yMin = 1e9, yMax = -1e9;
  for (const [k] of lines) for (const v of DATA.oos_nav[k]) {{ if (v < yMin) yMin = v; if (v > yMax) yMax = v; }}
  yMin = Math.floor(yMin * 20) / 20;
  yMax = Math.ceil(yMax * 20) / 20;

  // 2026 区域浅红底色
  const i26 = dates.findIndex(d => d >= "2026-01-01");
  if (i26 >= 0) {{
    const x26 = pad.l + (i26 / (dates.length - 1)) * pw;
    ctx.fillStyle = "rgba(239,68,68,0.07)";
    ctx.fillRect(x26, pad.t, pad.l + pw - x26, ph);
  }}

  ctx.strokeStyle = "#1e293b"; ctx.fillStyle = "#93a4c3"; ctx.font = "11px sans-serif";
  for (let g = 0; g <= 5; g++) {{
    const v = yMin + (yMax - yMin) * (g / 5);
    const y = pad.t + ph - (g / 5) * ph;
    ctx.beginPath(); ctx.moveTo(pad.l, y); ctx.lineTo(w - pad.r, y); ctx.stroke();
    ctx.fillText(v.toFixed(2), 8, y + 4);
  }}
  ["2024-01","2024-07","2025-01","2025-07","2026-01","2026-07"].forEach(m => {{
    const idx = dates.findIndex(d => d >= m);
    if (idx >= 0) {{
      const x = pad.l + (idx / (dates.length - 1)) * pw;
      ctx.beginPath(); ctx.moveTo(x, pad.t); ctx.lineTo(x, pad.t + ph); ctx.stroke();
      ctx.fillText(m, x - 18, h - 8);
    }}
  }});

  const leg = document.getElementById("navLegend"); leg.innerHTML = "";
  for (const [k, lb, col, lw, dash] of lines) {{
    const arr = DATA.oos_nav[k];
    ctx.save(); ctx.strokeStyle = col; ctx.lineWidth = lw; ctx.setLineDash(dash);
    ctx.beginPath();
    arr.forEach((v, i) => {{
      const x = pad.l + (i / (arr.length - 1)) * pw;
      const y = pad.t + ph - ((v - yMin) / (yMax - yMin)) * ph;
      if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
    }});
    ctx.stroke(); ctx.restore();
    const s = DATA.stats.OOS_24_26[k];
    const sp = document.createElement("span");
    sp.innerHTML = `<i class="dot" style="background:${{col}}"></i>${{lb}} (Sh3x=${{s.sh3x.toFixed(2)}}, DD=${{s["dd3%"].toFixed(1)}}%)`;
    leg.appendChild(sp);
  }}
}}

function renderScoreTable() {{
  const tbl = document.getElementById("scoreTable");
  const hl = new Set(["B3_B1_LIN1.5_E10+Rev20", "B3_B1_SAT2.5_E10+Rev20", "OLD_HMM31_CONT+Rev20"]);
  let html = `<thead><tr>
    <th>定位</th><th>模型名称</th>
    <th>24-26 Sh3x</th><th>24-26 DD</th><th>24-26 α3x</th><th>保持率</th>
    <th>2024 Sh</th><th>2025 Sh</th><th>2026 Sh</th><th>2026 年化</th><th>2026 DD</th><th>2026 换手</th>
    <th>13年 Sh3x</th><th>13年 DD</th>
  </tr></thead><tbody>`;
  for (const item of DATA.roster) {{
    const nm = item.name;
    const ris = DATA.stats.IS_14_23[nm], roos = DATA.stats.OOS_24_26[nm], rfull = DATA.stats.FULL_14_26[nm];
    const r24 = DATA.stats.Y2024[nm], r25 = DATA.stats.Y2025[nm], r26 = DATA.stats.Y2026[nm];
    const ret = Math.abs(ris.sh3x) > 1e-4 ? (roos.sh3x / ris.sh3x * 100) : 0;
    html += `<tr class="${{hl.has(nm) ? "hl" : ""}}">
      <td>${{item.role}}</td><td>${{nm}}</td>
      <td class="${{roos.sh3x >= 0.70 ? "pos" : ""}}">${{roos.sh3x.toFixed(3)}}</td>
      <td>${{roos["dd3%"].toFixed(1)}}%</td>
      <td class="${{roos["alpha_ann3%"] > 0 ? "pos" : "neg"}}">${{roos["alpha_ann3%"] >= 0 ? "+" : ""}}${{roos["alpha_ann3%"].toFixed(2)}}%</td>
      <td>${{ret.toFixed(0)}}%</td>
      <td>${{r24.sh3x.toFixed(2)}}</td>
      <td>${{r25.sh3x.toFixed(2)}}</td>
      <td class="${{r26.sh3x > 0.3 ? "pos" : (r26.sh3x < 0 ? "neg" : "")}}">${{r26.sh3x.toFixed(2)}}</td>
      <td>${{r26["ann3%"].toFixed(1)}}%</td>
      <td>${{r26["dd3%"].toFixed(1)}}%</td>
      <td>${{r26.turn_yr.toFixed(1)}}x</td>
      <td>${{rfull.sh3x.toFixed(3)}}</td>
      <td>${{rfull["dd3%"].toFixed(1)}}%</td>
    </tr>`;
  }}
  html += "</tbody>";
  tbl.innerHTML = html;
}}

function renderAll() {{ drawK2026(); drawOosNav(); renderScoreTable(); }}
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
