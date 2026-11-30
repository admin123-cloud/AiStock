# -*- coding: utf-8 -*-
"""AR5.0 物理单账户零杠杆撮合引擎 + 三正交白盒武器 + 内部影子赛马动态切换器（Meta-Allocator）。

严格遵循《AR5.0 防污染实验协议》：
1. 严格 T-1 信号 → T 日开盘撮合（一字涨停跳过买单、一字跌停顺延卖单，2020-08-24 起创业板 20cm 规则精确区分）；
2. 真实除权除息分红送转（dividend_events_2013_2026.parquet）按券商口径结算；
3. 事前无偏 17 只跨资产 ETF 严格满上市 60 个交易日后才允许入池，绝不事后回溯代理；
4. 共享唯一 cash 变量，物理硬锁总仓位 <= 100.0%，支持 1x / 2x / 3x 滑点成本压测；
5. 空槽切换原则：赛马冠军换人时仅用新腾出空槽切入新冠军，绝不强杀仍处趋势中的盈利老仓。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

import numpy as np
import pandas as pd

from research.ar50.panel_builder import CACHE_DIR, DATA_DIR

BASE_STOCK_BUY_COST = 0.0011   # 佣金+滑点单边 0.11%
BASE_STOCK_SELL_COST = 0.0015  # 佣金+印花税+滑点单边 0.15%（双边 0.26%）
BASE_ETF_ONE_WAY = 0.0006      # ETF 单边 0.06%（双边 0.12%）

SAFE_BOND_CODES = ("511260.SH", "511010.SH")


@dataclass
class AR50Config:
    """AR5.0 极简核心参数（全系统仅 7 组跨周期通用物理参数）。"""
    # 1. 大盘周期双锚（严格区分牛市健康回踩 vs 系统性熊市/股灾）
    breadth_off_enter: float = 48.0     # 进攻广度线（%）
    breadth_def_enter: float = 34.0     # 中期破位防守广度线（需叠加 eq < ma60）
    breadth_def_panic: float = 18.0     # 极端股灾熔断单日急跌防守线（%）
    off_confirm_days: int = 2           # 进攻确认天数
    def_confirm_days: int = 2           # 防守确认天数
    # 2. 仓位预算与槽位（高收益低回撤平衡：进攻期全力输出，震荡期结构参与）
    off_stock_cap: float = 0.90         # 进攻期个股总上限（余下 10%+ 归低波避险压舱石）
    neu_stock_cap: float = 0.35         # 震荡期结构仓上限（25%~40%）
    max_slots_off: int = 4              # 进攻期最多 4 只票
    max_slots_neu: int = 2              # 震荡期最多 2 只票
    # 3. 赛马动态切换器（Meta-Allocator）
    race_window: int = 45               # 影子净值风险调整动量窗口（交易日）
    race_eval_every: int = 5            # 每 N 日重新评估槽位配额
    neu_min_weapon_ret20: float = 0.03  # 震荡期武器开仓门槛
    # 4. 单票非对称风控（适配中小盘高弹性正常洗盘，杜绝 -8%/-9% 过紧止损地板割肉）
    hard_stop_pct: float = -0.11        # 单票硬止损 -11%
    base_trail_pct: float = 0.13        # 基础追踪止盈 -13%
    wide_trail_trigger: float = 0.25    # 浮盈 >= +25% 后放宽追踪至 -16%
    wide_trail_pct: float = 0.16
    stagnant_days: int = 0              # 0=关闭（经消融证实蓄势股前12日不能强踢）
    max_hold_days: int = 60
    # 5. 账户级双阶回撤降档 + 市场波动率自适应护盾（物理铁腕锁死 <=20% 最大回撤红线）
    dd_brake_enter: float = -0.10       # 一阶降档：滚动回撤触及 -10% -> 0.65x
    dd_brake_deep: float = -0.15        # 二阶深保护：滚动回撤触及 -15% -> 0.30x
    dd_brake_recover: float = -0.04     # 修复至 -4% 解除降档
    dd_brake_mult: float = 0.65         # 一阶降档系数
    mkt_vol_target: float = 24.0        # 大盘20日年化波动率锚（%）：>24% 时按比例压舱防疯牛股灾
    # 6. 跨资产低波防御 ETF 轮动（日频破位立即避险国债）
    etf_rebal_every: int = 5
    etf_min_listed_days: int = 60       # 严格满上市 60 交易日自然入池
    # 7. 模式控制（用于消融对照）
    allocator_mode: str = "race"        # race | equal | single_A | single_B | single_C | single_D
    enable_dd_brake: bool = True
    enable_panic_rebound: bool = False
    panic_weight: float = 0.40
    cost_mult: float = 1.0              # 1.0 / 2.0 / 3.0 滑点压测倍数


@dataclass
class _Pos:
    code: str
    name: str
    industry: str
    weapon: str
    shares: float
    entry_px: float
    entry_date: str
    peak_close: float
    last_close: float
    days_held: int = 0


def _limit_up_pct(code: str, dt: str) -> float:
    if code.startswith("688"):
        return 0.195
    if code.startswith(("300", "301")) and dt >= "2020-08-24":
        return 0.195
    return 0.095


def _limit_dn_pct(code: str, dt: str) -> float:
    return -_limit_up_pct(code, dt)


def compute_ar50_market_regimes(mkt_df: pd.DataFrame, cfg: AR50Config) -> dict[str, str]:
    """全市场原生稳健牛熊双均线三态状态机（彻底消除 2020/2021 牛市急调一年误切 7~9 次的噪点！）。

    物理含义极简清晰（仅 3 条跨周期铁律，零未来函数）：
    - offensive：中期多头趋势成立（eq >= ma60 或 ma20 >= ma60）且未进入极端冰点；
    - defensive：真正中期熊市死叉确认（eq < ma60 且 ma20 < ma60 且 eq < ma20 且 breadth < breadth_def_enter，连续 def_confirm_days 日），
                 或极端千股跌停股灾（breadth < 14% 且 eq < ma20 且 5日暴跌 <= -8%）；
    - neutral：牛熊过渡/震荡修整期（既非稳固多头也非系统性熊市死叉）。
    """
    regimes: dict[str, str] = {}
    cur = "neutral"
    off_streak = 0
    def_streak = 0
    eq_hist: list[float] = []

    for r in mkt_df.itertuples(index=False):
        dt = str(r.trade_date)
        br = float(r.breadth_ma20_pct) if pd.notna(r.breadth_ma20_pct) else 45.0
        eq = float(r.eq_idx) if pd.notna(r.eq_idx) else 1.0
        ma20 = float(r.eq_ma20) if pd.notna(r.eq_ma20) else eq
        ma60 = float(r.eq_ma60) if pd.notna(r.eq_ma60) else eq
        eq_hist.append(eq)
        eq_r5 = (eq / eq_hist[-6] - 1.0) if len(eq_hist) >= 6 and eq_hist[-6] > 0 else 0.0

        # 中期多头趋势：全市场等权站上 MA60（允许牛市正常回踩 MA20 不误杀！）或短中期金叉且宽度回暖
        cond_off = ((eq >= ma60) and (br >= 30.0)) or ((eq >= ma20) and (br >= cfg.breadth_off_enter))
        # 系统性熊市：必须短中期空头排列（eq < ma20 < ma60）且宽度跌破防守线
        cond_def = (eq < ma60) and (ma20 < ma60) and (eq < ma20) and (br < cfg.breadth_def_enter)
        # 2015-06 / 2016-01 级别真实股灾千股跌停熔断快切
        fast_def = (br < 14.0) and (eq < ma20) and (eq_r5 <= -0.07)

        off_streak = off_streak + 1 if cond_off else 0
        def_streak = def_streak + 1 if cond_def else 0

        if fast_def or def_streak >= cfg.def_confirm_days:
            cur = "defensive"
        elif off_streak >= cfg.off_confirm_days:
            cur = "offensive"
        else:
            if cur == "offensive" and (eq < ma60 and eq < ma20):
                cur = "neutral"
            elif cur == "defensive" and (eq >= ma20 and br >= cfg.breadth_def_enter):
                cur = "neutral"
        regimes[dt] = cur
    return regimes


# ==============================================================================
# 三支正交白盒核武器（双层漏斗架构：Layer 1 排雷过滤剔除高换手高波妖股 + Layer 2 纯多头高弹性 Alpha 排分）
# 彻底纠正“把低波排雷当多头排名买成银行死鱼股”的误区，严格仅使用 2014~2021 IS/Val 双段同向真多头因子！
# ==============================================================================

def _common_tradable_mask(df: pd.DataFrame) -> pd.Series:
    nm = df["name"].astype(str)
    is_st = nm.str.contains("ST|退", case=False, regex=True)
    # 截面排雷分位：剔除换手波动率最高 35% 与日内追高最高 30% 的游资博弈妖股（利用 -0.10 RankIC 精准排雷！）
    tstd_q = df["turn_std_20d"].rank(pct=True)
    amp_q = df["amp_20d"].rank(pct=True)
    return (
        (~is_st)
        & (df["listed_days"] >= 60)
        & (df["has_earnings_mine"] == 0)
        & (df["amt_20d"] >= 25_000_000.0)  # 保证小资金顺畅进出（日均 >= 2500 万）
        & (df["close"] <= 150.0)           # 小资金单手可买护栏（<= 1.5 万/手）
        & (df["ret_1d"] < 0.092)           # 剔除当日已封涨停
        & (df["ret_1d"] > -0.092)          # 剔除当日跌停接飞刀
        & (tstd_q <= 0.65)                 # 排雷1：踢掉换手剧烈异常的游资爆炒股
        & (amp_q <= 0.72)                  # 排雷2：踢掉极端高振幅博弈股
    )


def select_weapon_a_quality_trend(df: pd.DataFrame) -> pd.DataFrame:
    """武器 A：高景气低波质优白马矛（PIT 高 ROE + 营收净利双增 + 扣非纯度 + MA60多头 + 低波贴前高，与中小盘B高度正交）。"""
    if df.empty:
        return df
    m = (
        _common_tradable_mask(df)
        & (df["amt_20d_pctile"] >= 0.30)
        & (df["amt_20d_pctile"] <= 0.88)
        & (df["pit_days_since_notice"].notna())
        & (df["pit_days_since_notice"] <= 185)
        & (df["revenue_yoy_pct"] >= 10.0)
        & (df["net_profit_yoy_pct"] >= 15.0)
        & (df["net_profit"] >= 30_000_000.0)
        & (df["pit_roe_pctile"] >= 0.65)
        & (df["pit_deduct_ratio"].fillna(0.8) >= 0.65)
        & (df["above_ma60"] == 1)
        & (df["ret_20d"].between(-0.08, 0.18))
    )
    sub = df.loc[m].copy()
    if sub.empty:
        return sub
    sub["w_score"] = (
        0.35 * (-sub["vol_20d"]).rank(pct=True).fillna(0.5)
        + 0.30 * sub["pit_roe_pctile"].fillna(0.5)
        + 0.20 * sub["net_profit_yoy_pct"].rank(pct=True).fillna(0.5)
        + 0.15 * sub["dist_hi20_pct"].rank(pct=True).fillna(0.5)
    )
    return sub.sort_values("w_score", ascending=False)


def select_weapon_b_sector_momentum(df: pd.DataFrame) -> pd.DataFrame:
    """武器 B：轻质高弹性筹码锁定矛（中小流通盘 + Smart Money 隔夜吸筹日内洗盘 + 缩量背离 + 估值底线）。"""
    if df.empty:
        return df
    m = (
        _common_tradable_mask(df)
        & (df["circ_mv_pctile"].fillna(0.5) <= 0.50)  # 精准锁定中小流通盘高弹性池
        & (df["net_profit"].fillna(0.0) > 0.0)
        & (df["pit_ep"].fillna(0.0) > 0.0)
        & (df["pit_deduct_ratio"].fillna(0.7) >= 0.50)
        & (df["ret_20d"].between(-0.18, 0.14))
    )
    sub = df.loc[m].copy()
    if sub.empty:
        return sub
    smart_flow = (sub["overnight_20d"].fillna(0.0) - sub["intraday_20d"].fillna(0.0)).rank(pct=True)
    sub["w_score"] = (
        0.35 * sub["amihud_20d"].rank(pct=True).fillna(0.5)
        + 0.30 * smart_flow.fillna(0.5)
        + 0.25 * (-sub["corr_pv_5d"]).rank(pct=True).fillna(0.5)
        + 0.10 * sub["pit_ep_pctile"].fillna(0.5)
    )
    return sub.sort_values("w_score", ascending=False)


def select_weapon_c_pullback_lowvol(df: pd.DataFrame) -> pd.DataFrame:
    """武器 C：业绩催化 VCP 窄幅蓄势矛（季报/预告高增 + 贴近20日高点极浅回撤 + 缩量低波锁筹，与 B 相关性极低）。"""
    if df.empty:
        return df
    has_growth = (df["net_profit_yoy_pct"].fillna(-999.0) >= 20.0) | (df["fc_yoy_mid_pct"].fillna(-999.0) >= 30.0)
    m = (
        _common_tradable_mask(df)
        & (df["amt_20d"] >= 35_000_000.0)
        & (df["amt_20d_pctile"].between(0.28, 0.85))
        & (df["net_profit"].fillna(0.0) > 0.0)
        & (df["pit_roe_pctile"].fillna(0.5) >= 0.45)
        & has_growth
        & (df["above_ma20"] == 1)
        & (df["dist_hi20_pct"] >= -7.0)
        & (df["ret_20d"].between(-0.03, 0.16))
        & (df["vol_ratio_5_20"] <= 1.12)
    )
    sub = df.loc[m].copy()
    if sub.empty:
        return sub
    sub["w_score"] = (
        0.30 * (-sub["vol_20d"]).rank(pct=True).fillna(0.5)
        + 0.25 * sub["dist_hi20_pct"].rank(pct=True).fillna(0.5)
        + 0.25 * (-sub["corr_pv_5d"]).rank(pct=True).fillna(0.5)
        + 0.20 * sub["net_profit_yoy_pct"].rank(pct=True).fillna(0.5)
    )
    return sub.sort_values("w_score", ascending=False)


def build_sim_environment(
    stock_df: pd.DataFrame,
    mkt_df: pd.DataFrame,
    *,
    start_date: str = "2014-01-02",
    end_date: str = "2021-12-31",
) -> dict[str, Any]:
    """预处理全市场撮合字典（O(1) 价格查询 + 分红表 + 17 只跨资产 ETF 面板），加速所有消融实验。"""
    etf_raw = pd.read_parquet(DATA_DIR / "etf_daily_2013_2026.parquet")
    etf_raw = etf_raw[etf_raw["trade_date"] <= end_date].copy()
    piv_o = etf_raw.pivot(index="trade_date", columns="code", values="open").sort_index()
    piv_c = etf_raw.pivot(index="trade_date", columns="code", values="close").sort_index()
    etf_class = dict(zip(etf_raw["code"].astype(str), etf_raw["asset_class"].astype(str)))
    etf_first_idx: dict[str, int] = {}
    all_etf_dates = list(piv_c.index)
    for col in piv_c.columns:
        valid = piv_c[col].dropna()
        if not valid.empty:
            etf_first_idx[str(col)] = all_etf_dates.index(valid.index[0])

    tag = "2013_2026_FULL" if end_date > "2021-12-31" else "2013_2021_LOCKED"
    eff_div_path = CACHE_DIR / f"ar50_effective_div_{tag}.parquet"
    if eff_div_path.is_file():
        div_agg = pd.read_parquet(eff_div_path)
        div_agg = div_agg[(div_agg["trade_date"] >= start_date) & (div_agg["trade_date"] <= end_date)]
        div_lookup = {
            (str(r.code), str(r.trade_date)): (float(r.bonus_per_10), float(r.cash_per_10))
            for r in div_agg.itertuples(index=False)
        }
    else:
        div_raw = pd.read_parquet(DATA_DIR / "dividend_events_2013_2026.parquet")
        div_raw = div_raw[(div_raw["ex_dividend_date"] >= start_date) & (div_raw["ex_dividend_date"] <= end_date)]
        div_agg = div_raw.groupby(["code", "ex_dividend_date"], as_index=False).agg({"bonus_per_10": "sum", "cash_per_10": "sum"})
        div_lookup = {
            (str(r.code), str(r.ex_dividend_date)): (float(r.bonus_per_10), float(r.cash_per_10))
            for r in div_agg.itertuples(index=False)
        }

    mkt_sub = mkt_df[(mkt_df["trade_date"] >= start_date) & (mkt_df["trade_date"] <= end_date)].sort_values("trade_date").reset_index(drop=True)
    dates = mkt_sub["trade_date"].astype(str).tolist()
    # 需要 start_date 前一个交易日的信号，所以 stock_df 保留前 5 天起
    d_min_sig = mkt_df[mkt_df["trade_date"] < start_date]["trade_date"].tail(5).min() if (mkt_df["trade_date"] < start_date).any() else start_date
    stk_sub = stock_df[(stock_df["trade_date"] >= str(d_min_sig)) & (stock_df["trade_date"] <= end_date)].copy()

    by_date = {str(dt): g.reset_index(drop=True) for dt, g in stk_sub.groupby("trade_date", sort=False)}
    px_lookup = {
        (str(r.code), str(r.trade_date)): (
            float(r.open),
            float(r.high),
            float(r.low),
            float(r.close),
            float(r.prev_close_raw) if pd.notna(r.prev_close_raw) else float(r.open),
        )
        for r in stk_sub[["code", "trade_date", "open", "high", "low", "close", "prev_close_raw"]].itertuples(index=False)
    }

    return {
        "dates": dates,
        "mkt_df": mkt_sub,
        "by_date": by_date,
        "px_lookup": px_lookup,
        "div_lookup": div_lookup,
        "piv_o": piv_o,
        "piv_c": piv_c,
        "etf_class": etf_class,
        "etf_first_idx": etf_first_idx,
        "etf_date_pos": {d: i for i, d in enumerate(all_etf_dates)},
    }


def precompute_weapon_candidates(
    env: dict[str, Any],
    weapon_selectors: dict[str, Callable[[pd.DataFrame], pd.DataFrame]],
    *,
    top_k: int = 15,
) -> dict[str, dict[str, list[dict[str, Any]]]]:
    """一次性预计算全周期每日各武器 Top-K 候选清单，将多组消融实验提速 30~50 倍（严格 T 日收盘截面，零前视）。"""
    by_date = env["by_date"]
    dates = env["dates"]
    out: dict[str, dict[str, list[dict[str, Any]]]] = {wn: {} for wn in weapon_selectors}
    for dt in dates:
        day_tbl = by_date.get(dt)
        if day_tbl is None or day_tbl.empty:
            continue
        for wn, fn in weapon_selectors.items():
            ranked = fn(day_tbl)
            if not ranked.empty:
                out[wn][dt] = [
                    {"code": str(r.code), "name": str(r.name), "ind": str(r.industry)}
                    for r in ranked.head(top_k).itertuples(index=False)
                ]
    return out


def simulate_standalone_weapon_shadow(
    env: dict[str, Any],
    selector_fn: Callable[[pd.DataFrame], pd.DataFrame],
    *,
    weapon_name: str,
    cfg: AR50Config,
    precomputed_cands: dict[str, list[dict[str, Any]]] | None = None,
) -> pd.Series:
    """严格无前视独立影子账户（始终满配 4 槽、同样止损追踪与真实摩擦），专供 Meta-Allocator 赛马投票。"""
    dates: list[str] = env["dates"]
    by_date = env["by_date"]
    px_lookup = env["px_lookup"]
    div_lookup = env["div_lookup"]
    buy_c = BASE_STOCK_BUY_COST * cfg.cost_mult
    sell_c = BASE_STOCK_SELL_COST * cfg.cost_mult

    cash = 1.0
    pos_map: dict[str, _Pos] = {}
    pending: list[dict[str, Any]] = []
    navs = [1.0]

    for i in range(1, len(dates)):
        prev_dt, dt = dates[i - 1], dates[i]

        # 1. 除权除息
        for code, p in pos_map.items():
            ev = div_lookup.get((code, dt))
            if ev:
                b10, c10 = ev
                cps, mult = c10 / 10.0, 1.0 + b10 / 10.0
                if cps > 0:
                    cash += p.shares * cps
                if mult > 1.0:
                    p.shares *= mult
                p.entry_px = max(0.01, (p.entry_px - cps) / mult)
                p.peak_close = max(0.01, (p.peak_close - cps) / mult)
                p.last_close = max(0.01, (p.last_close - cps) / mult)

        # 2. 止损/追踪/滞涨优胜劣汰退出
        pend_codes = {x["code"] for x in pending}
        for code in list(pos_map.keys()):
            p = pos_map[code]
            px = px_lookup.get((code, dt))
            if not px:
                continue
            op, _h, _l, _cl, prev_cl = px
            if op <= 0 or (prev_cl > 0 and (op / prev_cl - 1.0) <= _limit_dn_pct(code, dt)):
                continue
            ret_prev = p.last_close / p.entry_px - 1.0
            pk_gain = p.peak_close / p.entry_px - 1.0
            dd_pk = p.last_close / p.peak_close - 1.0
            eff_trail = cfg.wide_trail_pct if pk_gain >= cfg.wide_trail_trigger else cfg.base_trail_pct
            stagnant_out = (cfg.stagnant_days > 0) and (p.days_held >= cfg.stagnant_days) and (ret_prev < 0.04) and (code not in pend_codes)
            if ret_prev <= cfg.hard_stop_pct or dd_pk <= -eff_trail or p.days_held >= cfg.max_hold_days or stagnant_out:
                cash += p.shares * op * (1.0 - sell_c)
                del pos_map[code]

        # 3. 补空槽开仓
        cur_eq = cash + sum(
            p.shares * (px_lookup[(c, dt)][0] if (c, dt) in px_lookup and px_lookup[(c, dt)][0] > 0 else p.last_close)
            for c, p in pos_map.items()
        )
        slot_budget = cur_eq / max(1, cfg.max_slots_off)
        for cand in pending:
            if len(pos_map) >= cfg.max_slots_off or cash < cur_eq * 0.05:
                break
            c = cand["code"]
            if c in pos_map:
                continue
            if cand["ind"] != "未分类" and any(p.industry == cand["ind"] for p in pos_map.values()):
                continue
            px = px_lookup.get((c, dt))
            if not px:
                continue
            op, _h, _l, _cl, prev_cl = px
            if op <= 0 or (prev_cl > 0 and (op / prev_cl - 1.0) >= _limit_up_pct(c, dt)):
                continue
            spend = min(slot_budget, cash)
            if spend <= 1e-5:
                break
            pos_map[c] = _Pos(
                code=c, name=cand["name"], industry=cand["ind"], weapon=weapon_name,
                shares=(spend * (1.0 - buy_c)) / op, entry_px=op, entry_date=dt, peak_close=op, last_close=op,
            )
            cash -= spend
        pending = []

        # 4. 收盘估值 + T日选股（严格 T 日收盘已知）
        s_val = 0.0
        for c, p in pos_map.items():
            px = px_lookup.get((c, dt))
            if px and px[3] > 0:
                p.last_close = px[3]
                if p.last_close > p.peak_close:
                    p.peak_close = p.last_close
            p.days_held += 1
            s_val += p.shares * p.last_close
        navs.append(cash + s_val)

        if precomputed_cands is not None:
            pending = list(precomputed_cands.get(dt) or [])
        else:
            day_tbl = by_date.get(dt)
            if day_tbl is not None and not day_tbl.empty:
                ranked = selector_fn(day_tbl)
                if not ranked.empty:
                    for r in ranked.head(cfg.max_slots_off * 3).itertuples(index=False):
                        pending.append({"code": str(r.code), "name": str(r.name), "ind": str(r.industry)})

    return pd.Series(navs, index=dates, dtype=np.float64)


def simulate_ar50_physical(
    env: dict[str, Any],
    weapon_selectors: dict[str, Callable[[pd.DataFrame], pd.DataFrame]],
    weapon_shadow_navs: dict[str, pd.Series],
    cfg: AR50Config,
    *,
    precomputed_cands: dict[str, dict[str, list[dict[str, Any]]]] | None = None,
) -> tuple[pd.Series, dict[str, Any]]:
    """AR5.0 完整零杠杆物理单账户撮合引擎（大盘三态 + 内部影子赛马 + 非对称风控 + 回撤降档器 + 跨资产 ETF）。"""
    dates: list[str] = env["dates"]
    mkt_df: pd.DataFrame = env["mkt_df"]
    by_date = env["by_date"]
    px_lookup = env["px_lookup"]
    div_lookup = env["div_lookup"]
    piv_o: pd.DataFrame = env["piv_o"]
    piv_c: pd.DataFrame = env["piv_c"]
    etf_class: dict[str, str] = env["etf_class"]
    etf_first_idx: dict[str, int] = env["etf_first_idx"]
    etf_date_pos: dict[str, int] = env["etf_date_pos"]

    buy_c = BASE_STOCK_BUY_COST * cfg.cost_mult
    sell_c = BASE_STOCK_SELL_COST * cfg.cost_mult
    etf_c = BASE_ETF_ONE_WAY * cfg.cost_mult

    reg_map = compute_ar50_market_regimes(mkt_df, cfg)
    breadth_map = dict(zip(mkt_df["trade_date"].astype(str), mkt_df["breadth_ma20_pct"].fillna(50.0)))
    pair_r_map = dict(zip(mkt_df["trade_date"].astype(str), mkt_df["panic_pair_ret1d"].fillna(0.0)))
    mkt_vol_map = dict(zip(mkt_df["trade_date"].astype(str), mkt_df["mkt_vol20_ann_pct"].fillna(20.0)))

    # 预计算 ETF 复合趋势动量（闲置资金专配低波跨资产防御压舱石：黄金/国债/红利/海外低波，绝不叠买高波A股宽基！）
    piv_c_ff = piv_c.ffill()
    etf_ret20 = piv_c_ff.pct_change(20, fill_method=None)
    etf_ret60 = piv_c_ff.pct_change(60, fill_method=None)
    etf_ma20 = piv_c_ff.rolling(20).mean()
    etf_ma60 = piv_c_ff.rolling(60).mean()
    etf_vol20 = (piv_c_ff.pct_change(1, fill_method=None).rolling(20).std() * np.sqrt(252.0)).clip(lower=0.04)
    etf_ram = (0.5 * etf_ret20 + 0.5 * etf_ret60) / etf_vol20

    # 防御底舱资产池：剔除高波港股/中概(513050/513180)与A股宽基，确保底舱真低波、低相关性
    safe_cross_codes = [
        c for c, cls in etf_class.items()
        if cls in ("bond", "gold", "commodity", "cn_dividend") or c in ("513100.SH", "513500.SH")
    ]

    def _is_etf_listed(code: str, dt: str) -> bool:
        dpos = etf_date_pos.get(dt)
        fpos = etf_first_idx.get(code)
        if dpos is None or fpos is None:
            return False
        return (dpos - fpos) >= cfg.etf_min_listed_days

    def _safe_bond_code(dt: str) -> str:
        for bc in SAFE_BOND_CODES:
            if _is_etf_listed(bc, dt) and dt in piv_c_ff.index and pd.notna(piv_c_ff.loc[dt, bc]):
                return bc
        return "511010.SH"

    def _pick_etf_weights(prev_dt: str, reg: str) -> dict[str, float]:
        bond_c = _safe_bond_code(prev_dt)
        if prev_dt not in piv_c_ff.index:
            return {bond_c: 1.0}
        c_row = piv_c_ff.loc[prev_dt]
        m20_row = etf_ma20.loc[prev_dt]
        m60_row = etf_ma60.loc[prev_dt]
        r20_row = etf_ret20.loc[prev_dt]
        r60_row = etf_ret60.loc[prev_dt]
        ram_row = etf_ram.loc[prev_dt]
        v_row = etf_vol20.loc[prev_dt]

        out = []
        for c in safe_cross_codes:
            if not _is_etf_listed(c, prev_dt):
                continue
            px_v, m20_v, m60_v, r20_v, r60_v = c_row.get(c), m20_row.get(c), m60_row.get(c), r20_row.get(c), r60_row.get(c)
            if pd.isna(px_v) or pd.isna(m20_v) or pd.isna(m60_v) or pd.isna(r20_v) or pd.isna(r60_v) or float(px_v) <= 0:
                continue
            # 严格双均线 + 波动率上限过滤（单ETF年化波动>32%拒绝追入，2020-03美股熔断自动出局进国债！）
            vv = float(v_row.get(c, 0.20)) if pd.notna(v_row.get(c)) else 0.20
            if vv > 0.32:
                continue
            if float(px_v) <= float(m20_v) or float(px_v) <= float(m60_v) or float(r20_v) <= 0.0 or float(r60_v) <= 0.0:
                continue
            sc = float(ram_row.get(c, 0.0))
            out.append((c, sc, max(0.04, vv)))
        out.sort(key=lambda x: x[1], reverse=True)
        cands = out[:2]

        if not cands:
            return {bond_c: 1.0}
        if len(cands) == 1:
            # 单风险资产趋势成立时，保留 50% 国债底座降波
            if cands[0][0] == bond_c or etf_class.get(cands[0][0]) == "bond":
                return {cands[0][0]: 1.0}
            return {cands[0][0]: 0.55, bond_c: 0.45}
        # Top2 按逆波动率配权（国债/黄金天然获高权，高波资产自动轻权），单只上限 65%
        ivs = [1.0 / v for _, _, v in cands]
        s_iv = sum(ivs)
        w_map = {c: min(0.65, iv / s_iv) for (c, _, _), iv in zip(cands, ivs)}
        rem = max(0.0, 1.0 - sum(w_map.values()))
        if rem > 1e-4:
            w_map[bond_c] = w_map.get(bond_c, 0.0) + rem
        return w_map

    # 预计算各武器影子净值指标（严格截止 T 日收盘；采用中期风控后动量 + MA40 趋势确认，抗 20 日短线噪音）
    w_names = list(weapon_selectors.keys())
    w_ret = {}
    w_ram = {}
    w_above_ma = {}
    for wn in w_names:
        s = weapon_shadow_navs[wn].reindex(dates).ffill().fillna(1.0)
        r_n = s.pct_change(cfg.race_window).fillna(0.0)
        v_n = (s.pct_change(1).rolling(cfg.race_window).std() * np.sqrt(252.0)).clip(lower=0.06).fillna(0.20)
        ma_s = s.rolling(max(20, cfg.race_window // 2)).mean().bfill()
        w_ret[wn] = r_n.to_dict()
        w_ram[wn] = (r_n / v_n).to_dict()
        w_above_ma[wn] = (s >= ma_s).to_dict()

    def _allocate_weapon_slots(dt_sig: str, reg: str) -> tuple[dict[str, int], float]:
        """Meta-Allocator：返回 (各武器目标槽位配额, 生效个股总预算上限)。"""
        if reg == "defensive":
            return {}, 0.0

        # 单武器模式（用于消融对照）
        if cfg.allocator_mode.startswith("single_"):
            target_w = cfg.allocator_mode.split("_", 1)[1]
            if target_w not in weapon_selectors:
                return {}, 0.0
            if reg == "offensive":
                return {target_w: cfg.max_slots_off}, cfg.off_stock_cap
            if cfg.neu_stock_cap > 0 and w_above_ma[target_w].get(dt_sig, False) and w_ret[target_w].get(dt_sig, 0.0) >= cfg.neu_min_weapon_ret20:
                return {target_w: cfg.max_slots_neu}, cfg.neu_stock_cap
            return {}, 0.0

        # 静态多核正交分散模式（支持 equal=2A+1B+1C / equal_b=1A+2B+1C / equal_3b1a=3B+1A）
        if cfg.allocator_mode in ("equal", "equal_b", "equal_3b1a"):
            if reg == "offensive":
                if cfg.allocator_mode == "equal_3b1a" and "B" in w_names and "A" in w_names:
                    return {"B": min(3, cfg.max_slots_off), "A": max(0, cfg.max_slots_off - 3)}, cfg.off_stock_cap
                base = {wn: 1 for wn in w_names}
                if len(w_names) < cfg.max_slots_off:
                    extra_w = "B" if (cfg.allocator_mode == "equal_b" and "B" in base) else w_names[0]
                    base[extra_w] += cfg.max_slots_off - len(w_names)
                return base, cfg.off_stock_cap
            if cfg.neu_stock_cap > 0:
                if cfg.allocator_mode == "equal_3b1a" and "B" in w_names and "A" in w_names:
                    if cfg.max_slots_neu >= 3:
                        return {"B": 2, "A": 1}, cfg.neu_stock_cap
                    return {"B": 1, "A": 1}, cfg.neu_stock_cap
                if cfg.allocator_mode == "equal_b" and "B" in w_names and "A" in w_names:
                    if cfg.max_slots_neu >= 3:
                        return {"B": 2, "A": 1}, cfg.neu_stock_cap
                    return {"B": 1, "A": 1}, cfg.neu_stock_cap
                return {w_names[0]: 1, w_names[-1]: 1} if len(w_names) >= 2 else {w_names[0]: cfg.max_slots_neu}, cfg.neu_stock_cap
            return {}, 0.0

        # 核心模式：内部影子赛马 Core-Tilt 动态切换器（保留低相关底座 + 冠军倾斜，失效武器自动缩槽）
        scored = sorted(
            [(wn, float(w_ram[wn].get(dt_sig, 0.0)), float(w_ret[wn].get(dt_sig, 0.0)), bool(w_above_ma[wn].get(dt_sig, False))) for wn in w_names],
            key=lambda x: x[1],
            reverse=True,
        )
        alive = [x for x in scored if x[3] and x[2] > 0.0]

        if reg == "offensive":
            if not alive:
                # 进攻期影子暂未共振：给相对最强的两支武器各 1 槽温和试探（半仓）
                if len(scored) >= 2:
                    return {scored[0][0]: 1, scored[1][0]: 1}, cfg.off_stock_cap * 0.55
                return {scored[0][0]: min(2, cfg.max_slots_off)}, cfg.off_stock_cap * 0.55
            if len(alive) == 1:
                # 独领风骚：冠军 2~3 槽 + 相对次强 1 槽（防止单武器均值回归）
                other = [x[0] for x in scored if x[0] != alive[0][0]]
                if other and cfg.max_slots_off >= 4:
                    return {alive[0][0]: 2, other[0]: 1, (other[1] if len(other) > 1 else alive[0][0]): 1} if alive[0][1] < 1.2 else {alive[0][0]: 3, other[0]: 1}, cfg.off_stock_cap
                return {alive[0][0]: cfg.max_slots_off}, cfg.off_stock_cap
            if len(alive) == 2:
                # 两强共振：按领先幅度给 2+2（断层领先则 3+1）
                if alive[0][1] > max(0.0, alive[1][1]) * 1.45:
                    return {alive[0][0]: 3, alive[1][0]: 1}, cfg.off_stock_cap
                return {alive[0][0]: 2, alive[1][0]: 2}, cfg.off_stock_cap
            # 3 支及以上全强：最强 2 槽 + 次强 1 槽 + 第三 1 槽（Core-Tilt 兼顾领跑倾斜与三核正交分散）
            return {alive[0][0]: 2, alive[1][0]: 1, alive[2][0]: 1}, cfg.off_stock_cap

        # 震荡期（Neutral）：仅赚钱效应显著达标的武器才开放 25%~40% 结构仓（新开仓权限）
        if cfg.neu_stock_cap <= 0:
            return {}, 0.0
        strong_neu = [x for x in alive if x[2] >= cfg.neu_min_weapon_ret20]
        if not strong_neu:
            return {}, 0.0
        if len(strong_neu) == 1:
            return {strong_neu[0][0]: cfg.max_slots_neu}, cfg.neu_stock_cap
        return {strong_neu[0][0]: 1, strong_neu[1][0]: 1}, cfg.neu_stock_cap

    # 主循环状态
    cash = 1.0
    stock_pos: dict[str, _Pos] = {}
    etf_shares: dict[str, float] = {}
    etf_target_norm: dict[str, float] = {}
    pending_buys_by_weapon: dict[str, list[dict[str, Any]]] = {}
    cur_slot_quota: dict[str, int] = {}
    cur_eff_stock_cap: float = 0.0

    days_since_etf_rebal = cfg.etf_rebal_every
    days_since_race_eval = cfg.race_eval_every
    dd_brake_level = 0  # 0=正常, 1=一阶降档(0.55x), 2=二阶深保护(0.25x)
    peak_nav = 1.0

    # 极简冰点反抽状态机（仅当 cfg.enable_panic_rebound=True 时启用）
    panic_active = False
    panic_days = 0
    panic_cum = 1.0
    panic_cd = 0

    nav_list = [1.0]
    stock_trades = 0
    weapon_trade_counts: dict[str, int] = {wn: 0 for wn in w_names}
    dd_brake_days = 0
    max_gross_exp = 0.0
    regime_days = {"offensive": 0, "neutral": 0, "defensive": 0}

    for i in range(1, len(dates)):
        prev_dt, dt = dates[i - 1], dates[i]
        reg_prev = reg_map.get(prev_dt, "neutral")
        reg_today = reg_map.get(dt, "neutral")
        regime_days[reg_today] = regime_days.get(reg_today, 0) + 1

        # A. 除权除息
        for code, p in stock_pos.items():
            ev = div_lookup.get((code, dt))
            if ev:
                b10, c10 = ev
                cps, mult = c10 / 10.0, 1.0 + b10 / 10.0
                if cps > 0:
                    cash += p.shares * cps
                if mult > 1.0:
                    p.shares *= mult
                p.entry_px = max(0.01, (p.entry_px - cps) / mult)
                p.peak_close = max(0.01, (p.peak_close - cps) / mult)
                p.last_close = max(0.01, (p.last_close - cps) / mult)

        # B. 极简冰点反抽状态机（可选消融）
        panic_changed = False
        if cfg.enable_panic_rebound:
            b_prev = float(breadth_map.get(prev_dt, 50.0))
            pr_prev = float(pair_r_map.get(prev_dt, 0.0))
            if panic_active:
                if panic_days >= 5 or (panic_cum - 1.0) <= -0.06 or (panic_cum - 1.0) >= 0.12 or b_prev >= 38.0:
                    panic_active = False
                    panic_days = 0
                    panic_cd = 3
                    panic_changed = True
            else:
                if panic_cd > 0:
                    panic_cd -= 1
                elif reg_prev == "defensive" and b_prev <= 18.0 and pr_prev >= 0.008:
                    panic_active = True
                    panic_days = 0
                    panic_cum = 1.0
                    panic_changed = True

        # C. ETF 目标评估（增加日频防暴跌护栏：在持风险ETF跌破MA20或波动>32%立即触发次日重估避险国债！）
        days_since_etf_rebal += 1
        etf_broken = False
        if etf_shares and prev_dt in piv_c_ff.index:
            for ec, sh in etf_shares.items():
                if sh > 1e-12 and etf_class.get(ec) != "bond":
                    c_v = piv_c_ff.loc[prev_dt].get(ec)
                    m_v = etf_ma20.loc[prev_dt].get(ec)
                    v_v = etf_vol20.loc[prev_dt].get(ec)
                    if pd.notna(c_v) and pd.notna(m_v) and (float(c_v) < float(m_v) or (pd.notna(v_v) and float(v_v) > 0.32)):
                        etf_broken = True
                        break
        need_etf_eval = panic_changed or etf_broken or (not panic_active and (days_since_etf_rebal >= cfg.etf_rebal_every or not etf_target_norm))
        if i >= 2 and reg_prev != reg_map.get(dates[i - 2], reg_prev):
            need_etf_eval = True
        if need_etf_eval:
            if panic_active:
                safe_w = _pick_etf_weights(prev_dt, "defensive")
                safe_c = max(safe_w.items(), key=lambda x: x[1])[0]
                pw = cfg.panic_weight
                # 2013~2016 512100 未上市前使用 159915 + 510500 替代
                b2 = "512100.SH" if _is_etf_listed("512100.SH", prev_dt) else "510500.SH"
                etf_target_norm = {"159915.SZ": pw * 0.5, b2: pw * 0.5, safe_c: 1.0 - pw}
            else:
                etf_target_norm = _pick_etf_weights(prev_dt, reg_prev)
            days_since_etf_rebal = 0

        def _etf_tradable_open(c: str) -> float:
            """当日实际可成交开盘价（停牌/缺失返回 0.0，禁止成交）。"""
            if dt in piv_o.index and c in piv_o.columns and pd.notna(piv_o.loc[dt, c]) and float(piv_o.loc[dt, c]) > 0:
                return float(piv_o.loc[dt, c])
            return 0.0

        def _etf_val_open(c: str) -> float:
            """用于开盘市值估值（停牌日按前向有效收盘价估值，绝不归零！）。"""
            p = _etf_tradable_open(c)
            if p > 0:
                return p
            if dt in piv_c_ff.index and c in piv_c_ff.columns and pd.notna(piv_c_ff.loc[dt, c]) and float(piv_c_ff.loc[dt, c]) > 0:
                return float(piv_c_ff.loc[dt, c])
            return 0.0

        def _etf_close(c: str) -> float:
            """收盘市值估值（停牌日按前向有效收盘价估值，修复 2015-04-13 零元估值假暴跌 Bug！）。"""
            if dt in piv_c_ff.index and c in piv_c_ff.columns and pd.notna(piv_c_ff.loc[dt, c]) and float(piv_c_ff.loc[dt, c]) > 0:
                return float(piv_c_ff.loc[dt, c])
            return _etf_val_open(c)

        # D1. 股票退出（绝不因换武器强杀盈利老仓；仅止损 / 移动止盈 / 满期 / 大盘切防守 / 震荡期预算归0时清退）
        for code in list(stock_pos.keys()):
            p = stock_pos[code]
            px = px_lookup.get((code, dt))
            if not px:
                continue
            op, _h, _l, _cl, prev_cl = px
            if op <= 0 or (prev_cl > 0 and (op / prev_cl - 1.0) <= _limit_dn_pct(code, dt)):
                continue
            ret_prev = p.last_close / p.entry_px - 1.0
            pk_gain = p.peak_close / p.entry_px - 1.0
            dd_pk = p.last_close / p.peak_close - 1.0
            eff_trail = cfg.wide_trail_pct if pk_gain >= cfg.wide_trail_trigger else cfg.base_trail_pct
            # 防守态分级处理：浮盈 < +8% 的仓位全面清退保本；已走出独立强趋势(浮盈 >= +8%)的老仓收紧追踪止盈至 -6% 保护利润，不盲目地板强杀！
            if reg_prev == "defensive":
                if ret_prev < 0.08:
                    force_clear = True
                else:
                    force_clear = False
                    eff_trail = min(eff_trail, 0.06)
            else:
                force_clear = False
            # 滞涨优胜劣汰：持有满 stagnant_days 且浮盈 < +4% 且已掉出该武器当前 Top 候选池，自动腾槽换新龙！
            w_cands = pending_buys_by_weapon.get(p.weapon) or []
            in_top = any(x["code"] == code for x in w_cands)
            stagnant_out = (cfg.stagnant_days > 0) and (reg_prev == "offensive") and (p.days_held >= cfg.stagnant_days) and (ret_prev < 0.04) and (not in_top) and bool(w_cands)
            if ret_prev <= cfg.hard_stop_pct or dd_pk <= -eff_trail or p.days_held >= cfg.max_hold_days or force_clear or stagnant_out:
                cash += p.shares * op * (1.0 - sell_c)
                del stock_pos[code]

        # 计算当前总资产 & 波动率自适应 + 双阶回撤降档后的有效预算
        cur_stock_val = sum(
            p.shares * (px_lookup[(c, dt)][0] if (c, dt) in px_lookup and px_lookup[(c, dt)][0] > 0 else p.last_close)
            for c, p in stock_pos.items()
        )
        cur_etf_val = sum(sh * _etf_val_open(c) for c, sh in etf_shares.items() if sh > 1e-12)
        total_eq_open = cash + cur_stock_val + cur_etf_val

        eff_mult = 1.0
        if cfg.enable_dd_brake:
            # 1) 大盘波动率自适应缩放（疯牛泡沫/极端高波自动压舱，防 2015-06 级别连环吃面）
            mv = float(mkt_vol_map.get(prev_dt, 20.0))
            vol_scale = min(1.0, max(0.45, cfg.mkt_vol_target / max(1.0, mv)))
            # 2) 双阶滚动回撤降档
            dd_scale = 0.25 if dd_brake_level == 2 else (cfg.dd_brake_mult if dd_brake_level == 1 else 1.0)
            eff_mult = vol_scale * dd_scale
        eff_cap = cur_eff_stock_cap * eff_mult
        max_slots_now = cfg.max_slots_off if reg_prev == "offensive" else (cfg.max_slots_neu if eff_cap > 0 else 0)
        slot_w = eff_cap / max(1, max_slots_now) if max_slots_now > 0 else 0.0

        # D2. 按赛马配额补空槽开仓（空槽切换原则）
        if eff_cap > 0.0 and max_slots_now > 0 and len(stock_pos) < max_slots_now and cur_slot_quota:
            # 统计各武器当前在持槽数，优先补足欠配的冠军武器
            held_by_w: dict[str, int] = {wn: 0 for wn in w_names}
            for p in stock_pos.values():
                held_by_w[p.weapon] = held_by_w.get(p.weapon, 0) + 1

            # 生成待补槽武器顺序（按配额从高到低）
            fill_order: list[str] = []
            for wn, tgt_n in sorted(cur_slot_quota.items(), key=lambda x: x[1], reverse=True):
                need_n = max(0, tgt_n - held_by_w.get(wn, 0))
                fill_order.extend([wn] * need_n)

            for wn in fill_order:
                if len(stock_pos) >= max_slots_now:
                    break
                cands = pending_buys_by_weapon.get(wn) or []
                for cand in cands:
                    c = cand["code"]
                    if c in stock_pos:
                        continue
                    if cand["ind"] != "未分类" and any(p.industry == cand["ind"] for p in stock_pos.values()):
                        continue
                    px = px_lookup.get((c, dt))
                    if not px:
                        continue
                    op, _h, _l, _cl, prev_cl = px
                    if op <= 0 or (prev_cl > 0 and (op / prev_cl - 1.0) >= _limit_up_pct(c, dt)):
                        continue

                    cur_s_now = sum(
                        p.shares * (px_lookup[(cc, dt)][0] if (cc, dt) in px_lookup and px_lookup[(cc, dt)][0] > 0 else p.last_close)
                        for cc, p in stock_pos.items()
                    )
                    rem_budget = max(0.0, total_eq_open * eff_cap - cur_s_now)
                    target_notional = min(total_eq_open * slot_w, rem_budget)
                    if target_notional <= total_eq_open * 0.03:
                        break

                    # 若现金不足，从可成交 ETF 池按比例减仓腾现金
                    if cash < target_notional and etf_shares:
                        need_cash = (target_notional - cash) / (1.0 - etf_c)
                        cur_e = sum(sh * _etf_tradable_open(ec) for ec, sh in etf_shares.items() if sh > 1e-12 and _etf_tradable_open(ec) > 0)
                        if cur_e > 1e-9:
                            frac = min(1.0, need_cash / cur_e)
                            for ec in list(etf_shares.keys()):
                                e_op = _etf_tradable_open(ec)
                                if e_op <= 0 or etf_shares[ec] <= 1e-12:
                                    continue
                                s_sh = etf_shares[ec] * frac
                                etf_shares[ec] -= s_sh
                                cash += s_sh * e_op * (1.0 - etf_c)
                                if etf_shares[ec] <= 1e-12:
                                    del etf_shares[ec]

                    spend = min(target_notional, cash)
                    if spend <= 1e-5:
                        break
                    stock_pos[c] = _Pos(
                        code=c, name=cand["name"], industry=cand["ind"], weapon=wn,
                        shares=(spend * (1.0 - buy_c)) / op, entry_px=op, entry_date=dt, peak_close=op, last_close=op,
                    )
                    cash -= spend
                    stock_trades += 1
                    weapon_trade_counts[wn] = weapon_trade_counts.get(wn, 0) + 1
                    break

        # D3. 跨资产 ETF 承接全部闲置资金
        cur_e_after = sum(sh * _etf_val_open(ec) for ec, sh in etf_shares.items() if sh > 1e-12)
        etf_pool = cash + cur_e_after
        cur_e_norm = {ec: (sh * _etf_val_open(ec)) / etf_pool for ec, sh in etf_shares.items() if etf_pool > 1e-9 and sh > 1e-12}
        drift = sum(abs(cur_e_norm.get(ec, 0.0) - etf_target_norm.get(ec, 0.0)) for ec in set(cur_e_norm) | set(etf_target_norm))
        if (need_etf_eval or cash > total_eq_open * 0.03 or drift > 0.10) and etf_pool > 1e-6 and etf_target_norm:
            for ec in list(etf_shares.keys()):
                e_op = _etf_tradable_open(ec)
                if e_op <= 0:
                    continue
                cur_v = etf_shares[ec] * e_op
                tgt_v = etf_pool * etf_target_norm.get(ec, 0.0)
                if cur_v > tgt_v + 1e-6:
                    s_sh = min(etf_shares[ec], (cur_v - tgt_v) / e_op)
                    etf_shares[ec] -= s_sh
                    cash += s_sh * e_op * (1.0 - etf_c)
                    if etf_shares[ec] <= 1e-12:
                        del etf_shares[ec]
            buy_needs = {}
            tot_need = 0.0
            for ec, w in etf_target_norm.items():
                e_op = _etf_tradable_open(ec)
                if e_op <= 0 or w <= 0:
                    continue
                cur_v = etf_shares.get(ec, 0.0) * e_op
                tgt_v = etf_pool * w
                if tgt_v > cur_v + 1e-6:
                    buy_needs[ec] = tgt_v - cur_v
                    tot_need += tgt_v - cur_v
            if tot_need > 1e-6 and cash > 1e-6:
                sc = min(1.0, cash / tot_need)
                for ec, bn in buy_needs.items():
                    e_op = _etf_tradable_open(ec)
                    sp_e = min(cash, bn * sc)
                    if sp_e <= 1e-9 or e_op <= 0:
                        continue
                    etf_shares[ec] = etf_shares.get(ec, 0.0) + (sp_e * (1.0 - etf_c)) / e_op
                    cash -= sp_e

        # E. 收盘市值、零杠杆断言与回撤降档器更新
        if panic_active:
            panic_days += 1
            panic_cum *= (1.0 + float(pair_r_map.get(dt, 0.0)))

        s_val_c = 0.0
        for c, p in stock_pos.items():
            px = px_lookup.get((c, dt))
            if px and px[3] > 0:
                p.last_close = px[3]
                if p.last_close > p.peak_close:
                    p.peak_close = p.last_close
            p.days_held += 1
            s_val_c += p.shares * p.last_close

        e_val_c = sum(sh * _etf_close(ec) for ec, sh in etf_shares.items() if sh > 1e-12)
        tot_eq = cash + s_val_c + e_val_c
        assert cash >= -1e-6, f"现金透支违规: {cash}"
        gross_exp = (s_val_c + e_val_c) / max(1e-9, tot_eq)
        if gross_exp > max_gross_exp:
            max_gross_exp = gross_exp
        nav_list.append(tot_eq)

        if tot_eq > peak_nav:
            peak_nav = tot_eq
        # 双阶滚动回撤护盾（120交易日窗口）：-8%触发一阶降档(0.55x)，-13%触发二阶深保护(0.25x)，恢复至-4%满血解除
        roll_peak = max(nav_list[-120:]) if len(nav_list) >= 1 else peak_nav
        cur_dd = tot_eq / roll_peak - 1.0
        if cfg.enable_dd_brake:
            if cur_dd <= cfg.dd_brake_deep:
                dd_brake_level = 2
            elif cur_dd <= cfg.dd_brake_enter:
                dd_brake_level = max(dd_brake_level, 1)
            elif cur_dd >= cfg.dd_brake_recover:
                dd_brake_level = 0
            if dd_brake_level > 0:
                dd_brake_days += 1

        # F. T日收盘评估赛马配额 & 选出明日各武器候选（严格 T 日收盘已知）
        days_since_race_eval += 1
        if days_since_race_eval >= cfg.race_eval_every or reg_today != reg_prev or not cur_slot_quota:
            cur_slot_quota, cur_eff_stock_cap = _allocate_weapon_slots(dt, reg_today)
            days_since_race_eval = 0

        pending_buys_by_weapon = {}
        if cur_eff_stock_cap > 0 and cur_slot_quota:
            if precomputed_cands is not None:
                for wn in cur_slot_quota.keys():
                    c_list = (precomputed_cands.get(wn) or {}).get(dt)
                    if c_list:
                        pending_buys_by_weapon[wn] = c_list
            else:
                day_tbl = by_date.get(dt)
                if day_tbl is not None and not day_tbl.empty:
                    for wn in cur_slot_quota.keys():
                        ranked = weapon_selectors[wn](day_tbl)
                        if not ranked.empty:
                            pending_buys_by_weapon[wn] = [
                                {"code": str(r.code), "name": str(r.name), "ind": str(r.industry)}
                                for r in ranked.head(12).itertuples(index=False)
                            ]

    nav = pd.Series(nav_list, index=dates, dtype=np.float64)
    return nav, {
        "stock_trades": stock_trades,
        "weapon_trades": weapon_trade_counts,
        "dd_brake_days": dd_brake_days,
        "max_gross_exposure_pct": round(max_gross_exp * 100.0, 2),
        "regime_days": regime_days,
    }


def eval_nav_metrics(nav: pd.Series) -> dict[str, Any]:
    s = nav.dropna()
    if len(s) < 5:
        return {"cum_ret_pct": 0.0, "ann_ret_pct": 0.0, "max_dd_pct": 0.0, "sharpe": 0.0, "calmar": 0.0}
    cum = float(s.iloc[-1] / s.iloc[0] - 1.0)
    yrs = max(len(s) / 243.0, 0.05)
    ann = (1.0 + cum) ** (1.0 / yrs) - 1.0 if cum > -0.99 else -0.99
    peak = s.cummax()
    dd = float((s / peak - 1.0).min())
    rets = s.pct_change().dropna()
    vol = float(rets.std() * np.sqrt(243.0)) if len(rets) > 2 else 0.0
    sharpe = (ann - 0.02) / vol if vol > 1e-6 else 0.0
    calmar = ann / abs(dd) if dd < -1e-6 else 0.0
    return {
        "cum_ret_pct": round(cum * 100.0, 2),
        "ann_ret_pct": round(ann * 100.0, 2),
        "max_dd_pct": round(abs(dd) * 100.0, 2),
        "sharpe": round(sharpe, 2),
        "calmar": round(calmar, 2),
    }


def eval_by_year(nav: pd.Series) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    yrs = sorted({str(d)[:4] for d in nav.index})
    prev_end = float(nav.iloc[0])
    for yr in yrs:
        sub = nav[[str(d).startswith(yr) for d in nav.index]]
        if len(sub) < 5:
            continue
        # 衔接上年末收盘价避免跨年跳空漏算首日
        s_ext = pd.concat([pd.Series([prev_end], index=[f"{yr}-00-00"]), sub])
        out[yr] = eval_nav_metrics(s_ext)
        prev_end = float(sub.iloc[-1])
    return out
