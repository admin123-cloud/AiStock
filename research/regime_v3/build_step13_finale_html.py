# -*- coding: utf-8 -*-
"""生成 Step 13 全系统大结局终版交互看板（13年净值+回撤 + 四色仓位堆叠全景 + 三腿归因 + 逐年战绩）。"""
from __future__ import annotations

import json
from pathlib import Path

JSON_PATH = Path(r"F:\Aistock\storage\artifacts\factor_mining\reports\regime_v3\step13_grand_finale_2014_2026.json")
OUT_HTML = Path(r"C:\Users\Administrator\.gemini\antigravity\brain\eeb987be-be2e-4842-b974-a8d46672f393\step13_grand_finale_2014_2026.html")


def main() -> None:
    data = json.loads(JSON_PATH.read_text(encoding="utf-8"))
    payload = json.dumps(data, ensure_ascii=False)

    html = f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Regime V3.2 · Step 13 全系统终极大结局全景看板（2014–2026）</title>
<style>
  :root {{
    --bg: #090e1a; --card: #11192d; --border: #22304f;
    --text: #e6ecf8; --muted: #93a4c3;
    --blue: #38bdf8; --amber: #f59e0b; --teal: #14b8a6; --purple: #c084fc;
    --green: #22c55e; --red: #ef4444;
  }}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif; background: var(--bg); color: var(--text); padding: 18px; }}
  .wrap {{ max-width: 1440px; margin: 0 auto; display: flex; flex-direction: column; gap: 16px; }}
  .header {{ display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 12px; background: linear-gradient(135deg, #111b33 0%, #162342 100%); border: 1px solid #2b3f6b; border-radius: 14px; padding: 18px 22px; }}
  .title {{ font-size: 21px; font-weight: 700; }}
  .sub {{ font-size: 12.5px; color: var(--muted); margin-top: 5px; }}
  .badge {{ padding: 7px 14px; border-radius: 999px; font-size: 12px; font-weight: 700; background: rgba(34,197,94,.16); color: #86efac; border: 1px solid rgba(34,197,94,.4); }}
  .kpis {{ display: grid; grid-template-columns: repeat(4, 1fr); gap: 12px; }}
  @media (max-width: 980px) {{ .kpis {{ grid-template-columns: repeat(2, 1fr); }} }}
  .kpi {{ background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 14px 16px; }}
  .kpi .k {{ font-size: 12px; color: var(--muted); }}
  .kpi .v {{ font-size: 24px; font-weight: 800; margin-top: 4px; }}
  .kpi .d {{ font-size: 11.5px; color: var(--muted); margin-top: 3px; }}
  .card {{ background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 16px 18px; }}
  .card-head {{ display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 10px; margin-bottom: 6px; }}
  .card h2 {{ font-size: 15px; margin: 0; }}
  .hint {{ font-size: 12px; color: var(--muted); margin-bottom: 10px; }}
  .btn-group {{ display: inline-flex; gap: 6px; }}
  .btn {{ background: #1a2542; color: #cbd5e1; border: 1px solid var(--border); border-radius: 6px; padding: 5px 11px; font-size: 12px; cursor: pointer; }}
  .btn.active {{ background: #0284c7; color: #fff; border-color: #38bdf8; }}
  .grid2 {{ display: grid; grid-template-columns: 1fr 1fr; gap: 16px; }}
  @media (max-width: 1024px) {{ .grid2 {{ grid-template-columns: 1fr; }} }}
  canvas {{ width: 100%; display: block; }}
  .legend {{ display: flex; flex-wrap: wrap; gap: 14px; font-size: 12px; margin-top: 8px; color: var(--muted); }}
  .legend span {{ display: inline-flex; align-items: center; gap: 6px; }}
  .dot {{ width: 10px; height: 10px; border-radius: 3px; display: inline-block; }}
  #tooltip {{ position: fixed; pointer-events: none; display: none; background: rgba(9,14,26,0.96); border: 1px solid #38bdf8; border-radius: 8px; padding: 10px 12px; font-size: 12px; line-height: 1.55; z-index: 99; min-width: 245px; box-shadow: 0 10px 28px rgba(0,0,0,.55); }}
  table {{ width: 100%; border-collapse: collapse; font-size: 12px; }}
  th, td {{ padding: 6px 8px; border-bottom: 1px solid var(--border); text-align: right; white-space: nowrap; }}
  th:first-child, td:first-child, th:nth-child(2), td:nth-child(2) {{ text-align: left; }}
  th {{ color: var(--muted); font-weight: 600; background: rgba(255,255,255,.02); }}
  tr.hl {{ background: rgba(56,189,248,.11); }}
  .pos {{ color: #4ade80; font-weight: 600; }}
  .neg {{ color: #f87171; }}
</style>
</head>
<body>
<div class="wrap">
  <div class="header">
    <div>
      <div class="title">Regime V3.2 终版封板 · 全系统三腿架构全景看板（2014–2026）</div>
      <div class="sub">唯一冠军：BASE (B3_B1_LIN1.5_E10 + Rev20) + L3_STATIC_RP3 (国债/黄金/红利 90日逆波月配 + 5%死区，零开关) ｜ 真实 3x 成本（股票30bp / ETF 15bp）</div>
    </div>
    <div class="badge">🏆 2024–2026 黑箱盲测 Sh3x = 1.331（保持率 127.0%）</div>
  </div>

  <div class="kpis">
    <div class="kpi">
      <div class="k">2024–2026 纯盲测（3x成本）</div>
      <div class="v" style="color:#4ade80;">Sh 1.331</div>
      <div class="d">年化 +10.63% ｜ 最大回撤 9.04% ｜ Calmar 1.18</div>
    </div>
    <div class="kpi">
      <div class="k">2026 震荡熊年（全A -15.7%）</div>
      <div class="v" style="color:#38bdf8;">+3.72%</div>
      <div class="d">Sh3x +0.65 ｜ 最大回撤仅 5.0% ｜ 3/3 盲测年全正</div>
    </div>
    <div class="kpi">
      <div class="k">2016–2026 近11年全景</div>
      <div class="v" style="color:#c084fc;">DD 9.53%</div>
      <div class="d">Sh3x 0.893 (1x 1.095) ｜ 远胜全A 52.9% 与老3.1 14.5%</div>
    </div>
    <div class="kpi">
      <div class="k">2014–2026 13年日历胜率</div>
      <div class="v" style="color:#f59e0b;">12 / 13 正</div>
      <div class="d">13年年化 +9.61% (3.29x) ｜ Sh3x 1.104 ｜ 2018仅 -1.4%</div>
    </div>
  </div>

  <div class="card">
    <div class="card-head">
      <h2>1. 2014–2026 全周期 3x 成本净值曲线与动态回撤（竖虚线 = 2024-01-01 黑箱盲测分界）</h2>
      <div class="btn-group">
        <button class="btn active" id="btnLog" onclick="setScale('log')">对数坐标</button>
        <button class="btn" id="btnLin" onclick="setScale('lin')">线性坐标</button>
      </div>
    </div>
    <div class="hint">右半部蓝色底纹区域为 100% 纯盲测区间（2024–2026）；下方同步显示冠军系统 vs 全A买并持有 vs 老3.1配债 的水下回撤曲线。</div>
    <canvas id="navCanvas" height="420"></canvas>
    <div class="legend" id="navLegend"></div>
  </div>

  <div class="card">
    <div class="card-head">
      <h2>2. 唯一冠军系统四色仓位堆叠全景图（悬停查看逐日各腿精确配比）</h2>
      <div class="btn-group">
        <button class="btn active" id="btnVAll" onclick="setPosView('all')">全13年 (2014–2026)</button>
        <button class="btn" id="btnVOos" onclick="setPosView('oos')">纯盲测 (2024–2026)</button>
        <button class="btn" id="btnV26" onclick="setPosView('2026')">2026 震荡熊实战</button>
      </div>
    </div>
    <div class="hint">四色含义：🔵 腿1·全A慢趋势 ｜ 🟠 腿2·全A深冰点(20d) ｜ 🟢 腿3·国债ETF ｜ 🟣 腿3·黄金+红利ETF（白虚线叠加全A等权走势参考）。</div>
    <canvas id="stackCanvas" height="320"></canvas>
    <div class="legend">
      <span><i class="dot" style="background:#38bdf8"></i>腿1 · 全A慢趋势 (均12.2%)</span>
      <span><i class="dot" style="background:#f59e0b"></i>腿2 · 全A深冰点20d (均8.5%)</span>
      <span><i class="dot" style="background:#14b8a6"></i>腿3 · 国债ETF (均55.4%)</span>
      <span><i class="dot" style="background:#c084fc"></i>腿3 · 黄金+红利ETF (均21.8%: 金11.1%+红10.7%)</span>
      <span><i class="dot" style="background:#ffffff"></i>白线 · 全A等权指数(右轴)</span>
    </div>
  </div>

  <div class="grid2">
    <div class="card">
      <div class="card-head">
        <h2>3A. 三条腿 3x 净收益年化贡献拆解（加性精确对账）</h2>
        <div class="btn-group">
          <button class="btn active" id="btnA1" onclick="setAttrKey('2024–2026 纯盲测')">24–26盲测</button>
          <button class="btn" id="btnA2" onclick="setAttrKey('2026 震荡熊单年')">2026单年</button>
          <button class="btn" id="btnA3" onclick="setAttrKey('2014–2026 13年全期')">13年全期</button>
        </div>
      </div>
      <div class="hint">清晰展示腿 1（趋势）、腿 2（冰点）与腿 3（国债 / 黄金 / 红利）各自的真实年化贡献。</div>
      <canvas id="attrCanvas" height="280"></canvas>
    </div>
    <div class="card">
      <h2>3B. 2014–2026 逐年日历收益率对比（冠军系统 vs 全A买并持有）</h2>
      <div class="hint">13 个自然年里冠军系统 12 正 1 负（2018 仅 -1.4%），2024–2026 盲测 3/3 全正。</div>
      <canvas id="yearCanvas" height="280"></canvas>
      <div class="legend">
        <span><i class="dot" style="background:#38bdf8"></i>★冠军系统(样本内)</span>
        <span><i class="dot" style="background:#22c55e"></i>★冠军系统(24–26盲测)</span>
        <span><i class="dot" style="background:rgba(148,163,184,0.45)"></i>全A买并持有</span>
      </div>
    </div>
  </div>

  <div class="card">
    <h2>4. 全系统终考总账表（2024–2026 盲测 + 2026 单年 + 2016–2026 近11年 + 2014–2026 13年）</h2>
    <div style="overflow-x:auto;"><table id="scoreTable"></table></div>
  </div>
</div>
<div id="tooltip"></div>

<script>
const DATA = {payload};
let navScale = "log";
let posView = "all";
let attrKey = "2024–2026 纯盲测";
let stackHover = -1;

function setScale(s) {{
  navScale = s;
  document.getElementById("btnLog").classList.toggle("active", s === "log");
  document.getElementById("btnLin").classList.toggle("active", s === "lin");
  drawNavAndDD();
}}
function setPosView(v) {{
  posView = v; stackHover = -1;
  document.getElementById("btnVAll").classList.toggle("active", v === "all");
  document.getElementById("btnVOos").classList.toggle("active", v === "oos");
  document.getElementById("btnV26").classList.toggle("active", v === "2026");
  drawStack();
}}
function setAttrKey(k) {{
  attrKey = k;
  document.getElementById("btnA1").classList.toggle("active", k === "2024–2026 纯盲测");
  document.getElementById("btnA2").classList.toggle("active", k === "2026 震荡熊单年");
  document.getElementById("btnA3").classList.toggle("active", k === "2014–2026 13年全期");
  drawAttr();
}}

function setupCanvas(id, hPx) {{
  const c = document.getElementById(id);
  const dpr = window.devicePixelRatio || 1;
  const w = c.clientWidth || 800;
  c.width = w * dpr; c.height = hPx * dpr;
  c.style.height = hPx + "px";
  const ctx = c.getContext("2d");
  ctx.scale(dpr, dpr);
  return {{ c, ctx, w, h: hPx }};
}}

function drawNavAndDD() {{
  const {{ ctx, w, h }} = setupCanvas("navCanvas", 420);
  const padL = 56, padR = 20;
  const pw = w - padL - padR;
  const pTop = {{ y: 14, h: 255 }}, pBot = {{ y: 292, h: 96 }};
  const dates = DATA.pos_stack.dates;
  const n = dates.length;
  const xOf = i => padL + (i / (n - 1)) * pw;

  const series = [
    ["B0_BH_EW", "全A买并持有", "#64748b", 1.3, [4,4]],
    ["L3_ONLY_STATIC_RP3", "纯腿3全天候", "#14b8a6", 1.5, [2,2]],
    ["BASE_ONLY", "主地基纯现金", "#f59e0b", 1.5, [3,3]],
    ["NOTE_BASE+TREND_RP3", "淘汰注脚MA200", "#94a3b8", 1.3, [5,3]],
    ["OLD_HMM31_BULL_BOND", "有偏老3.1配债", "#a78bfa", 1.7, []],
    ["CHAMPION_BASE+RP3", "★唯一冠军系统", "#38bdf8", 2.7, []],
  ];

  // OOS 阴影
  const iOos = dates.findIndex(d => d >= "2024-01-01");
  const xOos = iOos >= 0 ? xOf(iOos) : padL + pw;
  [pTop, pBot].forEach(p => {{
    ctx.fillStyle = "#0d1426"; ctx.fillRect(padL, p.y, pw, p.h);
    ctx.fillStyle = "rgba(56,189,248,0.08)"; ctx.fillRect(xOos, p.y, padL + pw - xOos, p.h);
  }});

  // 计算纵轴范围
  const tr = v => navScale === "log" ? Math.log(Math.max(0.2, v)) : v;
  let yMin = 1e9, yMax = -1e9;
  for (const [k] of series) for (const v of DATA.navs[k]) {{
    const tv = tr(v); if (tv < yMin) yMin = tv; if (tv > yMax) yMax = tv;
  }}
  yMin -= (yMax - yMin) * 0.05; yMax += (yMax - yMin) * 0.06;

  // 网格 + 年份
  ctx.strokeStyle = "#1e293b"; ctx.fillStyle = "#93a4c3"; ctx.font = "10.5px sans-serif";
  for (let g = 0; g <= 5; g++) {{
    const tv = yMin + (yMax - yMin) * (g / 5);
    const val = navScale === "log" ? Math.exp(tv) : tv;
    const y = pTop.y + pTop.h - (g / 5) * pTop.h;
    ctx.beginPath(); ctx.moveTo(padL, y); ctx.lineTo(padL + pw, y); ctx.stroke();
    ctx.fillText(val.toFixed(2) + "x", 6, y + 4);
  }}
  for (let yr = 2014; yr <= 2026; yr++) {{
    const idx = dates.findIndex(d => d >= yr + "-01-01");
    if (idx >= 0) {{
      const x = xOf(idx);
      [pTop, pBot].forEach(p => {{ ctx.beginPath(); ctx.moveTo(x, p.y); ctx.lineTo(x, p.y + p.h); ctx.stroke(); }});
      ctx.fillText(String(yr), x - 12, h - 8);
    }}
  }}

  // OOS 分界竖线
  ctx.save(); ctx.strokeStyle = "#38bdf8"; ctx.setLineDash([5,4]); ctx.lineWidth = 1.4;
  ctx.beginPath(); ctx.moveTo(xOos, pTop.y); ctx.lineTo(xOos, pBot.y + pBot.h); ctx.stroke();
  ctx.fillStyle = "#7dd3fc"; ctx.fillText("2024–2026 纯盲测 →", xOos + 6, pTop.y + 16);
  ctx.restore();

  // 画净值
  const leg = document.getElementById("navLegend"); leg.innerHTML = "";
  for (const [k, lb, col, lw, dash] of series) {{
    const arr = DATA.navs[k];
    ctx.save(); ctx.strokeStyle = col; ctx.lineWidth = lw; ctx.setLineDash(dash);
    ctx.beginPath();
    arr.forEach((v, i) => {{
      const x = xOf(i), y = pTop.y + pTop.h - ((tr(v) - yMin) / (yMax - yMin)) * pTop.h;
      if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
    }});
    ctx.stroke(); ctx.restore();
    const s13 = DATA.stats.FULL_14_26[k], so = DATA.stats.OOS_24_26[k];
    const sp = document.createElement("span");
    sp.innerHTML = `<i class="dot" style="background:${{col}}"></i>${{lb}} (13年Sh=${{s13.sh3x.toFixed(2)}}, 盲测Sh=${{so.sh3x.toFixed(2)}})`;
    leg.appendChild(sp);
  }}

  // 画水下回撤（下子图）
  const ddMin = -65;
  ctx.fillStyle = "#93a4c3"; ctx.fillText("动态回撤 (%)", padL + 6, pBot.y + 13);
  [0, -20, -40, -60].forEach(lv => {{
    const y = pBot.y + (lv / ddMin) * pBot.h;
    ctx.strokeStyle = "#1e293b"; ctx.beginPath(); ctx.moveTo(padL, y); ctx.lineTo(padL + pw, y); ctx.stroke();
    ctx.fillText(lv + "%", 14, y + 3);
  }});
  [["B0_BH_EW", "rgba(100,116,139,0.5)", 1.1], ["OLD_HMM31_BULL_BOND", "#a78bfa", 1.3], ["CHAMPION_BASE+RP3", "#38bdf8", 2.0]].forEach(([k, col, lw]) => {{
    const arr = DATA.dds[k];
    ctx.save(); ctx.strokeStyle = col; ctx.lineWidth = lw;
    ctx.beginPath();
    arr.forEach((v, i) => {{
      const x = xOf(i), y = pBot.y + (Math.max(ddMin, v) / ddMin) * pBot.h;
      if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
    }});
    ctx.stroke(); ctx.restore();
  }});
}}

function drawStack() {{
  const {{ c, ctx, w, h }} = setupCanvas("stackCanvas", 320);
  const ps = DATA.pos_stack;
  const startDt = posView === "2026" ? "2026-01-01" : (posView === "oos" ? "2024-01-01" : "2014-01-01");
  const idxList = [];
  for (let i = 0; i < ps.dates.length; i++) if (ps.dates[i] >= startDt) idxList.push(i);
  const m = idxList.length;
  const padL = 48, padR = 56, padT = 16, padB = 28;
  const pw = w - padL - padR, ph = h - padT - padB;
  const xOf = j => padL + (j / (m - 1)) * pw;
  const bw = Math.max(1.2, pw / m + 0.35);

  ctx.fillStyle = "#0d1426"; ctx.fillRect(padL, padT, pw, ph);

  // 4 色堆叠柱：自下而上 腿1(蓝) -> 腿2(橙) -> 国债(青绿) -> 黄金+红利(紫)
  for (let j = 0; j < m; j++) {{
    const i = idxList[j];
    const x = xOf(j) - bw / 2;
    const v1 = ps.leg1_trend[i], v2 = ps.leg2_rev[i], v3 = ps.leg3_bond[i], v4 = ps.leg3_gold[i] + ps.leg3_div[i];
    let acc = 0;
    const drawSeg = (val, col) => {{
      if (val <= 0.001) return;
      const yTop = padT + ph - Math.min(1, acc + val) * ph;
      const segH = (Math.min(1, acc + val) - acc) * ph;
      ctx.fillStyle = col;
      ctx.fillRect(x, yTop, bw, segH + 0.4);
      acc += val;
    }};
    drawSeg(v1, "rgba(56,189,248,0.88)");
    drawSeg(v2, "rgba(245,158,11,0.90)");
    drawSeg(v3, "rgba(20,184,166,0.72)");
    drawSeg(v4, "rgba(192,132,252,0.82)");
  }}

  // 叠加全A等权曲线（右轴）
  const ewVals = idxList.map(i => ps.ew_close[i]);
  const eMin = Math.min(...ewVals) * 0.96, eMax = Math.max(...ewVals) * 1.04;
  ctx.save(); ctx.strokeStyle = "rgba(255,255,255,0.82)"; ctx.lineWidth = 1.5;
  ctx.beginPath();
  for (let j = 0; j < m; j++) {{
    const x = xOf(j), y = padT + ph - ((ewVals[j] - eMin) / (eMax - eMin)) * ph;
    if (j === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
  }}
  ctx.stroke(); ctx.restore();

  // 左轴百分比与右轴全A点位
  ctx.fillStyle = "#93a4c3"; ctx.font = "10.5px sans-serif";
  [0, 0.25, 0.5, 0.75, 1.0].forEach(lv => {{
    const y = padT + ph - lv * ph;
    ctx.strokeStyle = "rgba(255,255,255,0.10)";
    ctx.beginPath(); ctx.moveTo(padL, y); ctx.lineTo(padL + pw, y); ctx.stroke();
    ctx.fillText((lv * 100).toFixed(0) + "%", 10, y + 3);
    const ev = eMin + (eMax - eMin) * lv;
    ctx.fillText(ev.toFixed(0), padL + pw + 6, y + 3);
  }});

  // 横轴时间标签
  const step = Math.max(1, Math.floor(m / 10));
  for (let j = 0; j < m; j += step) {{
    ctx.fillText(ps.dates[idxList[j]].slice(0, 7), xOf(j) - 18, h - 8);
  }}

  // 悬停十字线
  if (stackHover >= 0 && stackHover < m) {{
    const x = xOf(stackHover);
    ctx.save(); ctx.strokeStyle = "#fff"; ctx.setLineDash([4,3]);
    ctx.beginPath(); ctx.moveTo(x, padT); ctx.lineTo(x, padT + ph); ctx.stroke();
    ctx.restore();
  }}

  c.onmousemove = (e) => {{
    const rect = c.getBoundingClientRect();
    const mx = e.clientX - rect.left;
    const j = Math.round(((mx - padL) / pw) * (m - 1));
    if (j < 0 || j >= m) {{ stackHover = -1; document.getElementById("tooltip").style.display = "none"; return; }}
    stackHover = j; drawStack();
    const i = idxList[j];
    const tip = document.getElementById("tooltip");
    tip.style.display = "block";
    tip.style.left = Math.min(window.innerWidth - 270, e.clientX + 16) + "px";
    tip.style.top = Math.min(window.innerHeight - 200, e.clientY + 12) + "px";
    const tot = ps.leg1_trend[i] + ps.leg2_rev[i] + ps.leg3_bond[i] + ps.leg3_gold[i] + ps.leg3_div[i];
    tip.innerHTML = `
      <div style="font-weight:700;color:#38bdf8;margin-bottom:4px;">${{ps.dates[i]}} (全A=${{ps.ew_close[i]}})</div>
      <div style="color:#7dd3fc;">🔵 腿1·全A慢趋势: <b>${{(ps.leg1_trend[i]*100).toFixed(1)}}%</b></div>
      <div style="color:#fbbf24;">🟠 腿2·全A深冰点: <b>${{(ps.leg2_rev[i]*100).toFixed(1)}}%</b></div>
      <div style="color:#5eead4;">🟢 腿3·国债 ETF: <b>${{(ps.leg3_bond[i]*100).toFixed(1)}}%</b></div>
      <div style="color:#d8b4fe;">🟣 腿3·黄金/红利: <b>${{(ps.leg3_gold[i]*100).toFixed(1)}}%</b> / <b>${{(ps.leg3_div[i]*100).toFixed(1)}}%</b></div>
      <hr style="border:none;border-top:1px solid #22304f;margin:4px 0;"/>
      <div>总投资仓位: <b>${{(tot*100).toFixed(1)}}%</b> (现金 ${{(Math.max(0,1-tot)*100).toFixed(1)}}%)</div>
    `;
  }};
  c.onmouseleave = () => {{ stackHover = -1; document.getElementById("tooltip").style.display = "none"; drawStack(); }};
}}

function drawAttr() {{
  const {{ ctx, w, h }} = setupCanvas("attrCanvas", 280);
  const att = DATA.attribution[attrKey];
  const items = [
    ["腿1·全A趋势", att.leg1_trend["ann_contrib%"], "#38bdf8"],
    ["腿2·全A冰点", att.leg2_rev20["ann_contrib%"], "#f59e0b"],
    ["腿3·国债", att.leg3_bond["ann_contrib%"], "#14b8a6"],
    ["腿3·黄金", att.leg3_gold["ann_contrib%"], "#eab308"],
    ["腿3·红利", att.leg3_div["ann_contrib%"], "#c084fc"],
    ["总计(3x净)", att.total["ann_contrib%"], "#22c55e"],
  ];
  const pad = {{ l: 48, r: 16, t: 24, b: 36 }};
  const pw = w - pad.l - pad.r, ph = h - pad.t - pad.b;
  const vals = items.map(x => x[1]);
  const yMin = Math.min(-1.5, Math.floor(Math.min(...vals) - 1));
  const yMax = Math.max(5, Math.ceil(Math.max(...vals) + 1.5));
  const y0 = pad.t + ph - ((0 - yMin) / (yMax - yMin)) * ph;

  ctx.strokeStyle = "#1e293b"; ctx.fillStyle = "#93a4c3"; ctx.font = "11px sans-serif";
  for (let g = 0; g <= 4; g++) {{
    const v = yMin + (yMax - yMin) * (g / 4);
    const y = pad.t + ph - (g / 4) * ph;
    ctx.beginPath(); ctx.moveTo(pad.l, y); ctx.lineTo(w - pad.r, y); ctx.stroke();
    ctx.fillText(v.toFixed(1) + "%", 4, y + 4);
  }}
  ctx.strokeStyle = "#475569"; ctx.beginPath(); ctx.moveTo(pad.l, y0); ctx.lineTo(w - pad.r, y0); ctx.stroke();

  const slot = pw / items.length;
  items.forEach(([lb, v, col], idx) => {{
    const cx = pad.l + idx * slot + slot * 0.2;
    const bw = slot * 0.6;
    const yv = pad.t + ph - ((v - yMin) / (yMax - yMin)) * ph;
    ctx.fillStyle = col;
    ctx.fillRect(cx, Math.min(yv, y0), bw, Math.max(2, Math.abs(yv - y0)));
    ctx.fillStyle = "#e6ecf8"; ctx.font = "11px sans-serif";
    ctx.fillText((v >= 0 ? "+" : "") + v.toFixed(2) + "%", cx + 2, v >= 0 ? yv - 6 : yv + 13);
    ctx.fillStyle = "#93a4c3"; ctx.fillText(lb, cx - 4, h - 10);
  }});
}}

function drawYearly() {{
  const {{ ctx, w, h }} = setupCanvas("yearCanvas", 280);
  const yrs = DATA.yearly;
  const pad = {{ l: 44, r: 12, t: 20, b: 30 }};
  const pw = w - pad.l - pad.r, ph = h - pad.t - pad.b;
  const allV = yrs.flatMap(y => [y.champ_ret, y.bh_ret]);
  const yMin = Math.min(-40, Math.floor(Math.min(...allV) / 10) * 10);
  const yMax = Math.max(45, Math.ceil(Math.max(...allV) / 10) * 10);
  const y0 = pad.t + ph - ((0 - yMin) / (yMax - yMin)) * ph;

  ctx.strokeStyle = "#1e293b"; ctx.fillStyle = "#93a4c3"; ctx.font = "10.5px sans-serif";
  [-40, -20, 0, 20, 40, 60, 80, 100].forEach(v => {{
    if (v < yMin || v > yMax) return;
    const y = pad.t + ph - ((v - yMin) / (yMax - yMin)) * ph;
    ctx.beginPath(); ctx.moveTo(pad.l, y); ctx.lineTo(w - pad.r, y); ctx.stroke();
    ctx.fillText(v + "%", 6, y + 3);
  }});
  ctx.strokeStyle = "#475569"; ctx.beginPath(); ctx.moveTo(pad.l, y0); ctx.lineTo(w - pad.r, y0); ctx.stroke();

  const slot = pw / yrs.length;
  yrs.forEach((y, idx) => {{
    const x0 = pad.l + idx * slot;
    const bw = slot * 0.36;
    // BH 柱
    const ybh = pad.t + ph - ((y.bh_ret - yMin) / (yMax - yMin)) * ph;
    ctx.fillStyle = "rgba(148,163,184,0.42)";
    ctx.fillRect(x0 + slot * 0.12, Math.min(ybh, y0), bw, Math.max(1.5, Math.abs(ybh - y0)));
    // 冠军柱
    const ych = pad.t + ph - ((y.champ_ret - yMin) / (yMax - yMin)) * ph;
    ctx.fillStyle = y.year >= 2024 ? "#22c55e" : "#38bdf8";
    ctx.fillRect(x0 + slot * 0.50, Math.min(ych, y0), bw, Math.max(1.5, Math.abs(ych - y0)));
    ctx.fillStyle = y.year >= 2024 ? "#86efac" : "#93a4c3";
    ctx.fillText(String(y.year).slice(2), x0 + slot * 0.30, h - 8);
  }});
}}

function renderTable() {{
  const tbl = document.getElementById("scoreTable");
  let html = `<thead><tr>
    <th>定位</th><th>模型名称</th>
    <th>24-26 Sh3x</th><th>24-26 年化</th><th>24-26 DD</th><th>保持率</th>
    <th>2024</th><th>2025</th><th>2026(收/DD/Sh)</th>
    <th>16-26 Sh3x</th><th>16-26 DD</th><th>13年 Sh3x</th><th>13年 年化</th>
  </tr></thead><tbody>`;
  for (const m of DATA.models) {{
    const k = m.key;
    const ris = DATA.stats.IS_14_23[k], ro = DATA.stats.OOS_24_26[k], r11 = DATA.stats.POST15_16_26[k], r13 = DATA.stats.FULL_14_26[k];
    const r24 = DATA.stats.Y2024[k], r25 = DATA.stats.Y2025[k], r26 = DATA.stats.Y2026[k];
    const ret = Math.abs(ris.sh3x) > 1e-4 ? (ro.sh3x / ris.sh3x * 100) : 0;
    const isChamp = k === "CHAMPION_BASE+RP3";
    html += `<tr class="${{isChamp ? "hl" : ""}}">
      <td>${{m.role}}</td><td>${{k}}</td>
      <td class="${{ro.sh3x >= 1.2 ? "pos" : ""}}">${{ro.sh3x.toFixed(3)}}</td>
      <td>${{ro["ann3%"].toFixed(2)}}%</td>
      <td>${{ro["dd3%"].toFixed(2)}}%</td>
      <td class="${{ret >= 100 ? "pos" : ""}}">${{ret.toFixed(1)}}%</td>
      <td>${{r24["ann3%"]>=0?"+":""}}${{r24["ann3%"].toFixed(1)}}%</td>
      <td>${{r25["ann3%"]>=0?"+":""}}${{r25["ann3%"].toFixed(1)}}%</td>
      <td class="${{r26.sh3x > 0.5 ? "pos" : (r26.sh3x < 0 ? "neg" : "")}}">${{r26["ann3%"]>=0?"+":""}}${{r26["ann3%"].toFixed(1)}}% / ${{r26["dd3%"].toFixed(1)}}% / ${{r26.sh3x.toFixed(2)}}</td>
      <td class="${{r11.sh3x >= 0.85 ? "pos" : ""}}">${{r11.sh3x.toFixed(3)}}</td>
      <td class="${{r11["dd3%"] < 10 ? "pos" : ""}}">${{r11["dd3%"].toFixed(2)}}%</td>
      <td>${{r13.sh3x.toFixed(3)}}</td>
      <td>${{r13["ann3%"].toFixed(2)}}%</td>
    </tr>`;
  }}
  html += "</tbody>";
  tbl.innerHTML = html;
}}

function renderAll() {{ drawNavAndDD(); drawStack(); drawAttr(); drawYearly(); renderTable(); }}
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
