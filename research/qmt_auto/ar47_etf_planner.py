# -*- coding: utf-8 -*-
"""AiStock AR4.7/AR4.8 纯 ETF 镜像策略规划、风控门禁与 OMS 状态机（兼容 Python 3.6.8+）。

本模块不依赖任何第三方重型库（仅标准库），可同时运行于：
1. 国金证券完整版 QMT 内置 Python 3.6.8 引擎；
2. AiStock 宿主机/测试环境（Python 3.10+ / pytest）。

核心安全设计：
- 严格遵循 `AR4.7_ETF_ONLY_MIRROR`：默认硬锁定零个股，拦截 300/688 及一切非白名单标的；
- 盘中 `live_px >= MA20` 硬门禁 + `+1.5%` 不追高上限 + `AllVol_18%` 超额波动现金/国债泊位保护；
- 5 日轮动锁：持有期内未满 5 个交易日且周期未切换、现存核心 ETF 未破 MA20 时保持持仓不空耗手续费；
- 幂等 `order_remark`、先卖确认回款后买、60s 未成自动撤单改价追单（最多 2 次）全闭环 OMS 状态机。
"""

import datetime
import hashlib
import json
import math
import time
import urllib.error
import urllib.request

# ==============================================================================
# 1. 核心跨资产 ETF 白名单（严格对齐 /api/g3/mining/ar3/radar 15 只核心池）
# ==============================================================================

ETF_UNIVERSE_META = {
    "588000.SH": {"code6": "588000", "name": "科创50ETF", "asset_class": "cn_broad", "star_etf": True, "chinext_etf": False},
    "510300.SH": {"code6": "510300", "name": "沪深300ETF", "asset_class": "cn_broad", "star_etf": False, "chinext_etf": False},
    "510500.SH": {"code6": "510500", "name": "中证500ETF", "asset_class": "cn_broad", "star_etf": False, "chinext_etf": False},
    "159915.SZ": {"code6": "159915", "name": "创业板ETF", "asset_class": "cn_broad", "star_etf": False, "chinext_etf": True},
    "512100.SH": {"code6": "512100", "name": "中证1000ETF", "asset_class": "cn_broad", "star_etf": False, "chinext_etf": False},
    "512890.SH": {"code6": "512890", "name": "红利低波ETF", "asset_class": "cn_dividend", "star_etf": False, "chinext_etf": False},
    "510880.SH": {"code6": "510880", "name": "红利ETF", "asset_class": "cn_dividend", "star_etf": False, "chinext_etf": False},
    "518880.SH": {"code6": "518880", "name": "黄金ETF", "asset_class": "gold", "star_etf": False, "chinext_etf": False},
    "159985.SZ": {"code6": "159985", "name": "豆粕ETF", "asset_class": "commodity", "star_etf": False, "chinext_etf": False},
    "511260.SH": {"code6": "511260", "name": "十年国债ETF", "asset_class": "bond", "star_etf": False, "chinext_etf": False},
    "511090.SH": {"code6": "511090", "name": "30年国债ETF", "asset_class": "bond", "star_etf": False, "chinext_etf": False},
    "513180.SH": {"code6": "513180", "name": "恒生科技ETF", "asset_class": "overseas", "star_etf": False, "chinext_etf": False},
    "513050.SH": {"code6": "513050", "name": "中概互联ETF", "asset_class": "overseas", "star_etf": False, "chinext_etf": False},
    "513500.SH": {"code6": "513500", "name": "标普500ETF", "asset_class": "overseas", "star_etf": False, "chinext_etf": False},
    "513100.SH": {"code6": "513100", "name": "纳指ETF", "asset_class": "overseas", "star_etf": False, "chinext_etf": False},
}

DEFAULT_BOND_PARK_CODE = "511260.SH"
PANIC_MIRROR_WEIGHTS = {
    "159915.SZ": 0.30,
    "512100.SH": 0.30,
}

# QMT 常见终态/活动态状态字兼容映射（具体数值将在阶段一实盘打印 dir(ORDER) 后进一步对齐）
ACTIVE_ORDER_STATUS_CODES = set([48, 49, 50, 51, 52, 55])
FINAL_ORDER_STATUS_CODES = set([53, 54, 56, 57, 255])


def normalize_qmt_code(code):
    """将 6 位代码或带后缀代码规范为 QMT 标准 `XXXXXX.SH/SZ` 格式。"""
    raw = str(code or "").strip().upper()
    if not raw:
        return ""
    if "." in raw:
        left, right = raw.split(".", 1)
        code6 = left.zfill(6)
        suffix = "SH" if right in ("SH", "SS", "XSHG") else ("SZ" if right in ("SZ", "XSHE") else right)
        return code6 + "." + suffix
    code6 = raw.zfill(6)
    if code6.startswith(("5", "6", "9")):
        return code6 + ".SH"
    if code6.startswith(("0", "1", "2", "3")):
        return code6 + ".SZ"
    if code6.startswith(("4", "8")):
        return code6 + ".BJ"
    return code6 + ".SZ"


def code6_of(code):
    """提取 6 位证券代码。"""
    raw = str(code or "").strip().upper()
    if "." in raw:
        return raw.split(".", 1)[0].zfill(6)
    return raw.zfill(6)


def etf_tick_size(code):
    """ETF 最小变动价位（基金统一 0.001 元，股票 0.01 元）。"""
    qmt_code = normalize_qmt_code(code)
    if qmt_code in ETF_UNIVERSE_META or code6_of(qmt_code).startswith(("51", "56", "58", "159")):
        return 0.001
    return 0.01


def round_price(price, tick):
    """按最小价位四舍五入报价。"""
    t = float(tick) if float(tick) > 0 else 0.001
    decimals = 3 if t < 0.01 else 2
    return round(round(float(price) / t) * t, decimals)


def safe_getattr_first(obj, attr_names, default=None):
    """多字段别名安全读取器，兼容 dict 与 QMT C++ PythonObj。"""
    for name in attr_names:
        if isinstance(obj, dict):
            if name in obj and obj[name] is not None:
                return obj[name]
        else:
            if hasattr(obj, name):
                val = getattr(obj, name)
                if val is not None:
                    return val
    return default


# ==============================================================================
# 2. HTTP 无代理直连封装（绕过 Clash Verge 等系统代理，避免 QMT IllegalIP）
# ==============================================================================

def http_get_json_direct(url, timeout_sec=5.0):
    """显式清除代理并请求本地 HTTP GET JSON 接口。"""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, headers={"Accept": "application/json"}, method="GET")
    resp = opener.open(req, timeout=float(timeout_sec))
    try:
        raw = resp.read().decode("utf-8", errors="replace")
        return resp.getcode(), json.loads(raw)
    finally:
        resp.close()


def http_post_json_direct(url, payload, timeout_sec=5.0):
    """显式清除代理并请求本地 HTTP POST JSON 接口。"""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    resp = opener.open(req, timeout=float(timeout_sec))
    try:
        raw = resp.read().decode("utf-8", errors="replace")
        try:
            body = json.loads(raw)
        except ValueError:
            body = {"raw": raw}
        return resp.getcode(), body
    finally:
        resp.close()


# ==============================================================================
# 3. 交易权限与硬风控保险丝（Kill Switch）
# ==============================================================================

class KillSwitchConfig(object):
    """实盘硬风控熔断配置（任何越界在提交 passorder 前立即拦截）。"""

    def __init__(
        self,
        strategy_mode="AR4.7_ETF_ONLY_MIRROR",
        allow_individual_stocks=False,
        allow_chinext_300=False,
        allow_star_688=False,
        exclude_588_etf=False,
        exclude_159_chinext_etf=False,
        allowed_etf_codes=None,
        max_single_order_yuan=120000.0,
        max_daily_orders=20,
        max_single_etf_weight=1.0,
        min_order_yuan=100.0,
        only_manage_whitelist=True,
    ):
        self.strategy_mode = str(strategy_mode)
        self.allow_individual_stocks = bool(allow_individual_stocks)
        self.allow_chinext_300 = bool(allow_chinext_300)
        self.allow_star_688 = bool(allow_star_688)
        self.exclude_588_etf = bool(exclude_588_etf)
        self.exclude_159_chinext_etf = bool(exclude_159_chinext_etf)
        if allowed_etf_codes is None:
            self.allowed_etf_codes = set(ETF_UNIVERSE_META.keys())
        else:
            self.allowed_etf_codes = set([normalize_qmt_code(c) for c in allowed_etf_codes])
        self.max_single_order_yuan = float(max_single_order_yuan)
        self.max_daily_orders = int(max_daily_orders)
        self.max_single_etf_weight = float(max_single_etf_weight)
        self.min_order_yuan = float(min_order_yuan)
        self.only_manage_whitelist = bool(only_manage_whitelist)


def check_symbol_permission(code, cfg):
    """校验标的代码是否被当前账户权限与 ETF 白名单放行，返回 `(ok, reason)`。"""
    qmt_code = normalize_qmt_code(code)
    c6 = code6_of(qmt_code)
    if not c6 or len(c6) != 6:
        return False, "invalid_symbol:" + str(code)

    # 先硬拦截创业板/科创板/北交所板块代码，绝不因后续扩展误穿
    if c6.startswith(("300", "301")) and not cfg.allow_chinext_300:
        return False, "blocked_chinext_300_no_permission:" + qmt_code
    if c6.startswith(("688", "689")) and not cfg.allow_star_688:
        return False, "blocked_star_688_no_permission:" + qmt_code
    if c6.startswith(("8", "4", "920")):
        return False, "blocked_bj_unsupported:" + qmt_code

    meta = ETF_UNIVERSE_META.get(qmt_code)
    if meta is not None:
        if qmt_code not in cfg.allowed_etf_codes:
            return False, "blocked_etf_not_in_whitelist:" + qmt_code
        if cfg.exclude_588_etf and meta.get("star_etf"):
            return False, "blocked_588_star_etf_permission_guard:" + qmt_code
        if cfg.exclude_159_chinext_etf and meta.get("chinext_etf"):
            return False, "blocked_159_chinext_etf_guard:" + qmt_code
        return True, "ok_etf_whitelist"

    # 非 ETF 核心池代码（全部视作个股/非白名单品种）
    if not cfg.allow_individual_stocks or cfg.strategy_mode.upper().endswith("ETF_ONLY_MIRROR"):
        return False, "blocked_non_etf_in_etf_only_mirror:" + qmt_code

    return True, "ok_stock_permitted"


def validate_order_against_kill_switch(
    order,
    cfg,
    daily_order_count=0,
    circuit_tripped=False,
):
    """下单前终极保险丝门禁，返回 `(allowed, reason)`。"""
    if circuit_tripped:
        return False, "kill_switch_circuit_tripped"

    if int(daily_order_count) >= int(cfg.max_daily_orders):
        return False, "kill_switch_max_daily_orders_exceeded"

    code = normalize_qmt_code(order.get("code", ""))
    side = str(order.get("side", "")).upper()
    if side not in ("BUY", "SELL"):
        return False, "kill_switch_invalid_side:" + side

    ok_sym, sym_reason = check_symbol_permission(code, cfg)
    if not ok_sym:
        return False, "kill_switch_" + sym_reason

    shares = int(order.get("shares") or 0)
    price = float(order.get("limit_price") or order.get("price") or 0.0)
    if shares <= 0 or shares % 100 != 0:
        return False, "kill_switch_invalid_lot_shares:" + str(shares)
    if price <= 0.0:
        return False, "kill_switch_invalid_price:" + str(price)

    amount = shares * price
    if amount < cfg.min_order_yuan:
        return False, "kill_switch_below_min_yuan:%.2f" % amount
    if amount > cfg.max_single_order_yuan:
        return False, "kill_switch_single_order_cap_exceeded:%.2f>%.2f" % (amount, cfg.max_single_order_yuan)

    return True, "ok"


# ==============================================================================
# 4. 信号解析（AiStock /radar + /rebalance-plan）与断网本地降级计算
# ==============================================================================

def _normalize_weights(weight_map):
    total = sum([max(0.0, float(v)) for v in weight_map.values()])
    if total <= 1e-9:
        return {}
    out = {}
    for k, v in weight_map.items():
        w = max(0.0, float(v))
        if w > 0.0:
            out[k] = round(w / total, 6)
    return out


def extract_signal_from_aistock(
    radar_doc,
    plan_doc=None,
    cfg=None,
    panic_mirror_mode="DEFENSIVE_ONLY",
    open_gate="always",
):
    """从 AiStock 在线 `/radar` 与 `/rebalance-plan` 提取纯净 `AR4.7_ETF_ONLY_MIRROR` 目标组合。

    关键处理：
    1. 生产 `/radar` 当前在 AR4.8 下输出 `account_weight_pct` 仅占 50%（另外 50% 为个股预算），
       而 `basket_weight_pct`（或 `acct2` 的 `target_allocation`）已按 ETF 篮子归一化为 100% 且含 `AllVol_18%` 缩仓+十年国债泊位；
    2. 过滤无权限 ETF（如开启 `exclude_588_etf`），若遇 `bond` 低于 MA20 标记 `eligible=False`，保留现金安全垫（不强塞风险资产）；
    3. 支持 `open_gate` 高确定性休眠门禁：
       - `"always"`: 全周期跟随 AR4.8 ETF 镜像；
       - `"panic_only"`: 平时 100% 空仓休眠，仅当 `panic_triggered=True` 时买入 50% `159915.SZ` + 50% `512100.SH`；
       - `"panic_or_offensive"`: 仅极端冰点或 `is_offensive=True` 时开仓，横盘/防守期一律空仓现金。
    """
    cfg = cfg or KillSwitchConfig()
    radar = radar_doc or {}
    er = radar.get("etf_radar") or {}
    plan = plan_doc or {}
    gate_mode = str(open_gate or "always").strip().lower()

    version = str(radar.get("version") or "AR4.8")
    regime = str(plan.get("regime") or radar.get("regime") or "defensive")
    is_offensive = bool(
        plan.get("is_offensive") if "is_offensive" in plan else radar.get("is_offensive")
    )
    panic_triggered = bool(
        plan.get("panic_triggered")
        if "panic_triggered" in plan
        else (er.get("panic_triggered") or radar.get("is_panic_ab_active"))
    )
    macro_dash = radar.get("macro_dashboard") or {}
    raw_breadth = plan.get("breadth_pct") or radar.get("breadth_pct") or macro_dash.get("breadth_pct") or macro_dash.get("market_above_ma20_pct")
    try:
        breadth_pct = float(raw_breadth) if raw_breadth is not None else None
    except (TypeError, ValueError):
        breadth_pct = None

    # 提取全池 MA20 与资格元数据
    universe_meta = {}
    for u in er.get("universe") or []:
        qc = normalize_qmt_code(u.get("code", ""))
        if qc:
            universe_meta[qc] = {
                "code": qc,
                "name": str(u.get("name") or ""),
                "asset_class": str(u.get("asset_class") or ""),
                "ma20": float(u.get("ma20") or 0.0),
                "above_ma20": bool(u.get("above_ma20")),
                "eligible": bool(u.get("eligible")),
            }

    targets_raw = []
    # 优先用 plan.target_allocation（若全部为 ETF）否则用 er.targets
    plan_alloc = plan.get("target_allocation") or []
    er_targets = er.get("targets") or []
    if plan_alloc and all([str(x.get("asset_kind") or "etf") == "etf" for x in plan_alloc]):
        for item in plan_alloc:
            qc = normalize_qmt_code(item.get("code", ""))
            if not qc:
                continue
            targets_raw.append({
                "code": qc,
                "name": str(item.get("name") or universe_meta.get(qc, {}).get("name") or ""),
                "weight": float(item.get("target_weight_pct") or 0.0) / 100.0,
                "ma20": float(item.get("ma20") or universe_meta.get(qc, {}).get("ma20") or 0.0),
                "ref_price": float(item.get("ref_price") or 0.0),
                "entry_rule": str(item.get("entry_rule") or "trend_above_ma20"),
                "asset_class": str(universe_meta.get(qc, {}).get("asset_class") or ""),
                "reason": str(item.get("reason") or ""),
            })
    else:
        for item in er_targets:
            qc = normalize_qmt_code(item.get("ts_code") or item.get("code") or "")
            if not qc:
                continue
            w = float(item.get("basket_weight_pct") or item.get("account_weight_pct") or 0.0) / 100.0
            targets_raw.append({
                "code": qc,
                "name": str(item.get("name") or universe_meta.get(qc, {}).get("name") or ""),
                "weight": w,
                "ma20": float(item.get("ma20") or universe_meta.get(qc, {}).get("ma20") or 0.0),
                "ref_price": float(item.get("live_price") or item.get("close") or 0.0),
                "entry_rule": "trend_above_ma20",
                "asset_class": str(item.get("asset_class") or universe_meta.get(qc, {}).get("asset_class") or ""),
                "reason": str(item.get("reason") or ""),
            })

    # 高确定性开仓门禁（panic_only / panic_or_offensive）：未触发高确定性信号时清空目标保持 100% 现金待命
    if gate_mode == "panic_only":
        if panic_triggered and (not is_offensive):
            targets_raw = _build_panic_rebound_targets(universe_meta, cfg, "open_gate=panic_only 冰点30m确认出击双宽基")
        else:
            targets_raw = []
    elif gate_mode == "panic_or_offensive":
        if panic_triggered and (not is_offensive):
            targets_raw = _build_panic_rebound_targets(universe_meta, cfg, "open_gate=panic_or_offensive 冰点30m确认出击")
        elif not is_offensive:
            targets_raw = []

    # 若启用 PANIC_30_30_40 镜像模式且当前触发极端冰点、且尚未显式含双宽基
    existing_codes = set([t["code"] for t in targets_raw])
    if (
        gate_mode == "always"
        and str(panic_mirror_mode).upper() == "PANIC_30_30_40"
        and (not is_offensive)
        and panic_triggered
        and not ("159915.SZ" in existing_codes or "512100.SH" in existing_codes)
    ):
        defensive_total = sum([max(0.0, t["weight"]) for t in targets_raw])
        scaled = []
        for pcode, pw in sorted(PANIC_MIRROR_WEIGHTS.items()):
            ok_p, _ = check_symbol_permission(pcode, cfg)
            if ok_p:
                um = universe_meta.get(pcode, {})
                scaled.append({
                    "code": pcode,
                    "name": um.get("name") or ETF_UNIVERSE_META.get(pcode, {}).get("name", pcode),
                    "weight": pw,
                    "ma20": float(um.get("ma20") or 0.0),
                    "ref_price": 0.0,
                    "entry_rule": "panic_rebound_30m",
                    "asset_class": "cn_broad",
                    "reason": "AR4.7_ETF_ONLY_MIRROR 极端冰点 30m 宽基切换",
                })
        if defensive_total > 1e-9:
            rem_ratio = max(0.0, 1.0 - sum([x["weight"] for x in scaled]))
            for t in targets_raw:
                t_copy = dict(t)
                t_copy["weight"] = round((t["weight"] / defensive_total) * rem_ratio, 6)
                scaled.append(t_copy)
        targets_raw = scaled

    # 权限过滤与权重规整
    filtered = []
    blocked_notes = []
    for t in targets_raw:
        ok_sym, reason = check_symbol_permission(t["code"], cfg)
        if not ok_sym:
            blocked_notes.append("%s(%s)" % (t["code"], reason))
            continue
        if t["weight"] > 0.0:
            filtered.append(t)

    # 若总权重 > 1.0，则等比压缩到 <= 1.0；若被无权限品种剔除后非空但全市场需重规整（非故意留白 cash_defense），
    # 注意仅当总权重 > 1.0 或被权限剔除时重规整非 bond 风险权重，不要把 AllVol 刻意留白的预算硬塞满。
    tot_w = sum([t["weight"] for t in filtered])
    if tot_w > 1.0 + 1e-6:
        for t in filtered:
            t["weight"] = round(t["weight"] / tot_w, 6)

    target_by_code = {}
    for t in filtered:
        c = t["code"]
        if c in target_by_code:
            target_by_code[c]["weight"] = round(target_by_code[c]["weight"] + t["weight"], 6)
        else:
            target_by_code[c] = t

    return {
        "source": "aistock_http",
        "version": version,
        "trade_date": str(plan.get("date") or er.get("latest_date") or ""),
        "regime": regime,
        "is_offensive": is_offensive,
        "panic_triggered": panic_triggered,
        "breadth_pct": breadth_pct,
        "open_gate": gate_mode,
        "targets": target_by_code,
        "universe_meta": universe_meta,
        "blocked_targets": blocked_notes,
        "cash_defense_pct": float(er.get("cash_defense_pct") or 0.0),
    }


def compute_local_fallback_targets(
    sh_closes,
    etf_closes_map,
    cfg=None,
    vol_target_pct=18.0,
):
    """断网/AiStock API 不可达时的纯 QMT 本地降级信号引擎（5日轮动 + AllVol_18% + MA20 门禁）。"""
    cfg = cfg or KillSwitchConfig()
    is_offensive = False
    regime = "defensive"
    if len(sh_closes) >= 20:
        c_now = float(sh_closes[-1])
        ma5 = sum(sh_closes[-5:]) / 5.0
        ma20 = sum(sh_closes[-20:]) / 20.0
        if c_now >= ma20 and ma5 >= ma20:
            is_offensive = True
            regime = "offensive"

    candidates = []
    universe_meta = {}
    for code, meta in sorted(ETF_UNIVERSE_META.items()):
        closes = [float(x) for x in (etf_closes_map.get(code) or []) if x is not None and float(x) > 0]
        if len(closes) < 21:
            continue
        last_px = closes[-1]
        ma20 = sum(closes[-20:]) / 20.0
        mom20 = (last_px / closes[-21]) - 1.0
        rets = [(closes[i] / closes[i - 1]) - 1.0 for i in range(-20, 0) if closes[i - 1] > 0]
        if len(rets) >= 5:
            mean_r = sum(rets) / len(rets)
            var_r = sum([(r - mean_r) ** 2 for r in rets]) / max(1, len(rets) - 1)
            vol_ann_pct = math.sqrt(max(0.0, var_r)) * math.sqrt(252.0) * 100.0
        else:
            vol_ann_pct = 18.0
        vol_ann = max(vol_ann_pct, 1.0)
        risk_adj_mom = mom20 / (vol_ann / 100.0)
        above_ma20 = last_px >= ma20
        ok_sym, _ = check_symbol_permission(code, cfg)
        eligible = bool(above_ma20 and ok_sym and mom20 > 0.0)
        info = {
            "code": code,
            "name": meta["name"],
            "asset_class": meta["asset_class"],
            "close": round(last_px, 4),
            "ma20": round(ma20, 4),
            "mom20": round(mom20, 6),
            "vol_ann_pct": round(vol_ann_pct, 2),
            "risk_adj_mom": round(risk_adj_mom, 6),
            "above_ma20": above_ma20,
            "eligible": eligible,
        }
        universe_meta[code] = info
        if eligible:
            candidates.append(info)

    targets = {}
    if is_offensive:
        broad = [c for c in candidates if c["asset_class"] == "cn_broad"]
        picks = sorted(broad, key=lambda x: x["risk_adj_mom"], reverse=True)[:2]
        if picks:
            w = round(1.0 / len(picks), 6)
            for p in picks:
                targets[p["code"]] = {
                    "code": p["code"],
                    "name": p["name"],
                    "weight": w,
                    "ma20": p["ma20"],
                    "ref_price": p["close"],
                    "entry_rule": "trend_above_ma20",
                    "asset_class": p["asset_class"],
                    "reason": "本地降级进攻期宽基Top%d" % len(picks),
                }
    else:
        non_a = [c for c in candidates if c["asset_class"] in ("gold", "commodity", "overseas", "cn_dividend")]
        non_a.sort(key=lambda x: x["risk_adj_mom"], reverse=True)
        if non_a:
            top1 = non_a[0]
            scale = min(1.0, float(vol_target_pct) / max(float(top1["vol_ann_pct"]), 1.0))
            targets[top1["code"]] = {
                "code": top1["code"],
                "name": top1["name"],
                "weight": round(scale, 4),
                "ma20": top1["ma20"],
                "ref_price": top1["close"],
                "entry_rule": "trend_above_ma20",
                "asset_class": top1["asset_class"],
                "reason": "本地降级防守期非A单核(AllVol_%.0f%% x%.2f)" % (vol_target_pct, scale),
            }
            park_w = round(max(0.0, 1.0 - scale), 4)
            bond = universe_meta.get(DEFAULT_BOND_PARK_CODE)
            if park_w >= 0.05 and bond and bond["above_ma20"] and bond["mom20"] > 0:
                targets[DEFAULT_BOND_PARK_CODE] = {
                    "code": DEFAULT_BOND_PARK_CODE,
                    "name": bond["name"],
                    "weight": park_w,
                    "ma20": bond["ma20"],
                    "ref_price": bond["close"],
                    "entry_rule": "trend_above_ma20",
                    "asset_class": "bond",
                    "reason": "本地降级超额波动国债泊位",
                }
        else:
            bond = universe_meta.get(DEFAULT_BOND_PARK_CODE)
            if bond and bond["above_ma20"]:
                targets[DEFAULT_BOND_PARK_CODE] = {
                    "code": DEFAULT_BOND_PARK_CODE,
                    "name": bond["name"],
                    "weight": 1.0,
                    "ma20": bond["ma20"],
                    "ref_price": bond["close"],
                    "entry_rule": "trend_above_ma20",
                    "asset_class": "bond",
                    "reason": "全资产跌破MA20->十年国债防守",
                }

    return {
        "source": "qmt_local_fallback",
        "version": "AR4.7_LOCAL_FALLBACK",
        "trade_date": "",
        "regime": regime,
        "is_offensive": is_offensive,
        "panic_triggered": False,
        "targets": targets,
        "universe_meta": universe_meta,
        "blocked_targets": [],
        "cash_defense_pct": round(max(0.0, 1.0 - sum([t["weight"] for t in targets.values()])) * 100.0, 1),
    }


# ==============================================================================
# 5. 五日轮动锁（5-Day Rebalance Lock）
# ==============================================================================

def _parse_ymd(s):
    txt = str(s or "").strip()[:10]
    if not txt:
        return None
    try:
        return datetime.datetime.strptime(txt, "%Y-%m-%d").date()
    except ValueError:
        return None


def count_weekdays_between(start_date, end_date):
    """计算两个日期字符串 YYYY-MM-DD 之间经过的工作日数（不含 start_date 当天）。"""
    d0 = _parse_ymd(start_date)
    d1 = _parse_ymd(end_date)
    if d0 is None or d1 is None or d1 <= d0:
        return 0
    cnt = 0
    cur = d0 + datetime.timedelta(days=1)
    while cur <= d1:
        if cur.weekday() < 5:
            cnt += 1
        cur += datetime.timedelta(days=1)
    return cnt


def _build_panic_rebound_targets(universe_meta, cfg, reason):
    """构造冰点 30m 双宽基等权反弹目标篮子（受权限过滤与权重归一化约束）。"""
    panic_targets = []
    for pcode, pw in (("159915.SZ", 0.50), ("512100.SH", 0.50)):
        ok_p, _ = check_symbol_permission(pcode, cfg)
        if ok_p:
            um = universe_meta.get(pcode, {})
            panic_targets.append({
                "code": pcode,
                "name": um.get("name") or ETF_UNIVERSE_META.get(pcode, {}).get("name", pcode),
                "weight": pw,
                "ma20": float(um.get("ma20") or 0.0),
                "ref_price": 0.0,
                "entry_rule": "panic_rebound_30m",
                "asset_class": "cn_broad",
                "reason": reason,
            })
    tot_pt = sum([x["weight"] for x in panic_targets])
    if tot_pt > 0:
        for x in panic_targets:
            x["weight"] = round(x["weight"] / tot_pt, 6)
    return panic_targets


def evaluate_panic_only_exit(
    lock_state,
    today_str,
    signal,
    holdings,
    live_prices,
    max_hold_days=5,
    stop_loss_pct=-0.06,
    take_profit_pct=0.12,
    breadth_exit_pct=38.0,
):
    """评估冰点高确定性持仓的退出条件（<=5日 / -6%硬止损 / +12%止盈 / 宽度>=38%或转进攻）。"""
    state = lock_state or {}
    last_date = str(state.get("last_rebal_date") or "")[:10]
    if not last_date:
        return True, "panic_only_untracked_holdings_exit"

    elapsed = count_weekdays_between(last_date, today_str)
    sig = signal or {}
    breadth = sig.get("breadth_pct")
    is_off = bool(sig.get("is_offensive"))

    cost_sum = 0.0
    mkt_sum = 0.0
    for code, pos in (holdings or {}).items():
        qc = normalize_qmt_code(code)
        vol = int((pos or {}).get("volume") or 0)
        if qc not in ETF_UNIVERSE_META or vol < 100:
            continue
        op = float((pos or {}).get("open_price") or (pos or {}).get("cost_price") or 0.0)
        px = float((live_prices or {}).get(qc) or (pos or {}).get("last_price") or 0.0)
        if op > 0.0 and px > 0.0:
            cost_sum += vol * op
            mkt_sum += vol * px
    pnl = ((mkt_sum / cost_sum) - 1.0) if cost_sum > 0.0 else None

    if pnl is not None and pnl <= float(stop_loss_pct) and elapsed >= 1:
        return True, "panic_only_hard_stop(%.2f%%<=%.2f%%)" % (pnl * 100.0, float(stop_loss_pct) * 100.0)
    if pnl is not None and pnl >= float(take_profit_pct) and elapsed >= 1:
        return True, "panic_only_take_profit(%.2f%%>=%.2f%%)" % (pnl * 100.0, float(take_profit_pct) * 100.0)
    if elapsed >= int(max_hold_days):
        return True, "panic_only_max_hold_%dd>=%dd" % (elapsed, int(max_hold_days))
    if is_off and elapsed >= 1:
        return True, "panic_only_regime_offensive_exit"
    if breadth is not None and float(breadth) >= float(breadth_exit_pct) and elapsed >= 1:
        return True, "panic_only_breadth_recovery(%.1f>=%.1f)" % (float(breadth), float(breadth_exit_pct))
    return False, "panic_only_holding_%dd_of_%dd" % (elapsed, int(max_hold_days))


def evaluate_rebalance_lock(
    lock_state,
    today_str,
    signal,
    holdings,
    live_prices,
    rebal_every_days=5,
    ma20_break_buffer=0.005,
    open_gate="always",
    panic_cooldown_days=2,
):
    """判定今日是否受 5 日轮动锁或高确定性休眠门禁保护，返回 `(should_rebalance, effective_targets, reason)`。"""
    state = lock_state or {}
    last_date = str(state.get("last_rebal_date") or "")[:10]
    locked_regime = str(state.get("locked_regime") or "")
    locked_panic = bool(state.get("panic_triggered"))
    gate_mode = str(open_gate or signal.get("open_gate") or "always").strip().lower()

    cur_regime = "offensive" if signal.get("is_offensive") else "defensive"
    cur_panic = bool(signal.get("panic_triggered"))
    held_etfs = [
        c for c, pos in (holdings or {}).items()
        if normalize_qmt_code(c) in ETF_UNIVERSE_META and int(pos.get("volume") or 0) >= 100
    ]

    if gate_mode == "panic_only":
        if held_etfs:
            should_exit, exit_reason = evaluate_panic_only_exit(
                state, today_str, signal, holdings, live_prices, max_hold_days=rebal_every_days
            )
            if should_exit:
                return True, {}, exit_reason
            held_locked_targets = {}
            w_each = round(1.0 / len(held_etfs), 6)
            for code in held_etfs:
                qc = normalize_qmt_code(code)
                t_info = dict((signal.get("universe_meta") or {}).get(qc) or {})
                t_info["code"] = qc
                t_info["name"] = t_info.get("name") or ETF_UNIVERSE_META.get(qc, {}).get("name", qc)
                t_info["weight"] = w_each
                t_info["entry_rule"] = "panic_rebound_30m"
                held_locked_targets[qc] = t_info
            return False, held_locked_targets, exit_reason

        last_exit = str(state.get("last_panic_exit_date") or "")[:10]
        if last_exit and count_weekdays_between(last_exit, today_str) < int(panic_cooldown_days):
            return False, {}, "panic_only_cooldown_lock"
        if signal.get("targets"):
            return True, signal.get("targets") or {}, "unlock_panic_only_entry"
        return False, {}, "panic_only_standby_cash"

    if gate_mode == "panic_or_offensive":
        if held_etfs and (state.get("locked_mode") == "panic" or locked_panic):
            should_exit, exit_reason = evaluate_panic_only_exit(
                state, today_str, signal, holdings, live_prices, max_hold_days=rebal_every_days
            )
            if should_exit:
                return True, signal.get("targets") or {}, exit_reason
            held_locked_targets = {}
            w_each = round(1.0 / len(held_etfs), 6)
            for code in held_etfs:
                qc = normalize_qmt_code(code)
                t_info = dict((signal.get("universe_meta") or {}).get(qc) or {})
                t_info["code"] = qc
                t_info["name"] = t_info.get("name") or ETF_UNIVERSE_META.get(qc, {}).get("name", qc)
                t_info["weight"] = w_each
                t_info["entry_rule"] = "panic_rebound_30m"
                held_locked_targets[qc] = t_info
            return False, held_locked_targets, exit_reason
        if not (signal.get("targets") or {}):
            if held_etfs:
                return True, {}, "unlock_open_gate_exit_to_cash"
            return False, {}, "open_gate_standby_cash"

    if not last_date or not held_etfs:
        return True, signal.get("targets") or {}, "unlock_initial_or_empty_holdings"

    if locked_regime and locked_regime != cur_regime:
        return True, signal.get("targets") or {}, "unlock_regime_switch:%s->%s" % (locked_regime, cur_regime)

    if locked_panic != cur_panic:
        return True, signal.get("targets") or {}, "unlock_panic_toggle:%s->%s" % (locked_panic, cur_panic)

    days_elapsed = count_weekdays_between(last_date, today_str)
    if days_elapsed >= int(rebal_every_days):
        return True, signal.get("targets") or {}, "unlock_rebal_cycle_%dd>=%dd" % (days_elapsed, rebal_every_days)

    # 检查现持核心 ETF 是否盘中/收盘确认跌破 MA20（忽略十年国债等超额波动辅助泊位）
    universe_meta = signal.get("universe_meta") or {}
    new_targets = signal.get("targets") or {}
    for code in held_etfs:
        qc = normalize_qmt_code(code)
        meta = universe_meta.get(qc) or new_targets.get(qc) or {}
        ma20 = float(meta.get("ma20") or 0.0)
        px = float((live_prices or {}).get(qc) or 0.0)
        if ma20 > 0 and px > 0 and px < ma20 * (1.0 - float(ma20_break_buffer)):
            return True, new_targets, "unlock_holding_below_ma20:%s(%.3f<%.3f)" % (qc, px, ma20)

    # 处于 5 日锁仓期内：保持当前持仓权重大致不变（不主动换手）
    held_locked_targets = {}
    w_each = round(1.0 / len(held_etfs), 6)
    for code in held_etfs:
        qc = normalize_qmt_code(code)
        t_info = dict(new_targets.get(qc) or universe_meta.get(qc) or {})
        t_info["code"] = qc
        t_info["name"] = t_info.get("name") or ETF_UNIVERSE_META.get(qc, {}).get("name", qc)
        t_info["weight"] = t_info.get("weight") or w_each
        t_info["entry_rule"] = t_info.get("entry_rule") or "trend_above_ma20"
        held_locked_targets[qc] = t_info

    return False, held_locked_targets, "locked_within_%dd_of_%dd" % (days_elapsed, rebal_every_days)


def build_renewed_lock_state(trade_date, signal, effective_targets=None, rebal_every_days=5, prev_lock_state=None):
    """构造可序列化给 :8791 桥接服务的 5 日轮动锁最新状态（含冰点清仓冷却保护）。"""
    sig = signal or {}
    prev = prev_lock_state or {}
    targets = effective_targets if effective_targets is not None else (sig.get("targets") or {})
    exited_panic = (not targets) and (bool(prev.get("panic_triggered")) or prev.get("locked_mode") == "panic")
    last_panic_exit = str(trade_date or "")[:10] if exited_panic else str(prev.get("last_panic_exit_date") or "")[:10]
    return {
        "last_rebal_date": str(trade_date or "")[:10],
        "locked_regime": "offensive" if sig.get("is_offensive") else "defensive",
        "panic_triggered": bool(sig.get("panic_triggered")),
        "locked_mode": "panic" if (sig.get("panic_triggered") and targets) else "normal",
        "last_panic_exit_date": last_panic_exit,
        "rebal_every_days": max(1, int(rebal_every_days)),
        "target_codes": sorted(list(targets.keys())),
        "updated_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }


# ==============================================================================
# 6. 盘中 MA20 门禁 + 整百股资金利用率最大化 + 幂等指令生成
# ==============================================================================

def make_idempotent_order_remark(trade_date, batch_seq, side, code, retry_idx=0):
    """生成长度 <= 32 的幂等委托备注 `userOrderId -> m_strRemark`（防重复下单/断线重连防重）。"""
    ymd = str(trade_date or "").replace("-", "")[:8] or "00000000"
    c6 = code6_of(code)
    s = "B" if str(side).upper() == "BUY" else "S"
    raw = "%s:%s:%s:%s" % (ymd, str(batch_seq), s, c6)
    digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:5].upper()
    remark = "AS_%s_%s_%s%s_R%d_%s" % (ymd[2:], str(batch_seq), s, c6, int(retry_idx), digest)
    return remark[:32]


def check_buy_price_gate(live_px, target, max_chase_pct=0.015, hard_ma20_gate=True):
    """检验盘中实时买价是否满足 `live_px >= MA20` 与不追高上限。返回 `(ok, reason)`。"""
    px = float(live_px or 0.0)
    if px <= 0.0:
        return False, "invalid_live_price"

    entry_rule = str(target.get("entry_rule") or "trend_above_ma20")
    ma20 = float(target.get("ma20") or 0.0)
    if hard_ma20_gate and entry_rule != "panic_rebound_30m" and ma20 > 0.0 and px < ma20:
        return False, "live_px_below_ma20(%.4f<%.4f)" % (px, ma20)

    ref_px = float(target.get("ref_price") or 0.0)
    if ref_px > 0.0 and max_chase_pct > 0.0:
        ceiling = ref_px * (1.0 + float(max_chase_pct))
        if px > ceiling:
            return False, "chase_limit_exceeded(%.4f>%.4f)" % (px, ceiling)

    return True, "ok"


def build_rebalance_instructions(
    total_assets,
    available_cash,
    holdings,
    target_weights_or_meta,
    live_prices,
    cfg=None,
    trade_date="",
    batch_seq=1,
    slippage_ticks=2,
    fee_buffer_rate=0.0008,
    max_chase_pct=0.015,
    min_delta_yuan=500.0,
    hard_ma20_gate=True,
):
    """生成严格对齐先卖后买、整百股资金利用率最大化与 KillSwitch 校验的指令包。

    支持两种输入：
    - `{code: weight_float}` 简表；
    - `{code: {"weight": ..., "ma20": ..., "ref_price": ..., "entry_rule": ...}}` 完整目标结构。
    """
    cfg = cfg or KillSwitchConfig()
    norm_holdings = {}
    for raw_c, pos in (holdings or {}).items():
        qc = normalize_qmt_code(raw_c)
        if not qc:
            continue
        norm_holdings[qc] = dict(pos or {})

    norm_targets = {}
    for raw_c, info in (target_weights_or_meta or {}).items():
        qc = normalize_qmt_code(raw_c)
        if not qc:
            continue
        if isinstance(info, dict):
            item = dict(info)
            item["code"] = qc
            item["weight"] = float(item.get("weight") or 0.0)
        else:
            item = {
                "code": qc,
                "name": ETF_UNIVERSE_META.get(qc, {}).get("name", qc),
                "weight": float(info or 0.0),
                "ma20": 0.0,
                "ref_price": 0.0,
                "entry_rule": "trend_above_ma20",
            }
        if item["weight"] > 0.0:
            norm_targets[qc] = item

    # 1. 盘中价格硬门禁过滤买侧目标（不影响已持有的卖出逻辑）
    buy_eligible = {}
    gate_rejections = []
    for qc, tgt in sorted(norm_targets.items()):
        ok_sym, sym_reason = check_symbol_permission(qc, cfg)
        if not ok_sym:
            gate_rejections.append({"code": qc, "reason": sym_reason})
            continue
        px = float((live_prices or {}).get(qc) or tgt.get("ref_price") or 0.0)
        ok_px, px_reason = check_buy_price_gate(px, tgt, max_chase_pct=max_chase_pct, hard_ma20_gate=hard_ma20_gate)
        if not ok_px:
            gate_rejections.append({"code": qc, "reason": px_reason})
            continue
        buy_eligible[qc] = tgt

    # 2. 先算 SELL 清单：卖出不在有效目标集里（或严重超配）的托管标的白名单持仓
    sell_orders = []
    est_sell_proceeds = 0.0
    for qc, pos in sorted(norm_holdings.items()):
        vol = int(pos.get("volume") or 0)
        can_use = int(pos.get("can_use") or 0)
        if vol <= 0 or can_use < 100:
            continue
        is_managed = qc in cfg.allowed_etf_codes
        if cfg.only_manage_whitelist and not is_managed:
            continue

        px = float((live_prices or {}).get(qc) or pos.get("last_price") or pos.get("open_price") or 0.0)
        if px <= 0.0:
            continue
        tick = etf_tick_size(qc)
        limit_px = round_price(max(tick, px - slippage_ticks * tick), tick)

        tgt = norm_targets.get(qc)
        if tgt is None:
            sell_vol = (can_use // 100) * 100
            reason = "exit_non_target_etf"
        else:
            tgt_val = float(total_assets) * min(float(tgt["weight"]), cfg.max_single_etf_weight)
            cur_val = vol * px
            diff = cur_val - tgt_val
            if diff < float(min_delta_yuan):
                continue
            raw_lots = int(diff // (px * 100.0))
            sell_vol = min((can_use // 100) * 100, raw_lots * 100)
            reason = "trim_overweight_etf"

        if sell_vol >= 100:
            est_amt = round(sell_vol * limit_px * (1.0 - float(fee_buffer_rate)), 2)
            remark = make_idempotent_order_remark(trade_date, batch_seq, "SELL", qc, retry_idx=0)
            ord_dict = {
                "code": qc,
                "name": pos.get("name") or ETF_UNIVERSE_META.get(qc, {}).get("name", qc),
                "side": "SELL",
                "shares": sell_vol,
                "ref_price": round(px, 4),
                "limit_price": limit_px,
                "est_amount": est_amt,
                "reason": reason,
                "order_remark": remark,
                "phase": "1_SELL",
            }
            ok_ks, ks_reason = validate_order_against_kill_switch(ord_dict, cfg)
            if ok_ks:
                sell_orders.append(ord_dict)
                est_sell_proceeds += est_amt
            else:
                gate_rejections.append({"code": qc, "side": "SELL", "reason": ks_reason})

    # 3. 后算 BUY 清单：区分“现有现金立即可买”与“确认卖出回款后总可买预算”
    def _allocate_buys(cash_budget, phase_tag):
        rem_cash = max(0.0, float(cash_budget))
        if rem_cash < 100.0 or float(total_assets) <= 0.0 or not buy_eligible:
            return []

        desired_adds = {}
        buy_prices = {}
        for qc, tgt in sorted(buy_eligible.items()):
            px = float((live_prices or {}).get(qc) or tgt.get("ref_price") or 0.0)
            if px <= 0.0:
                continue
            tick = etf_tick_size(qc)
            limit_px = round_price(px + slippage_ticks * tick, tick)
            buy_prices[qc] = (px, limit_px, tick)

            cur_vol = int((norm_holdings.get(qc) or {}).get("volume") or 0)
            cap_w = min(float(tgt["weight"]), cfg.max_single_etf_weight)
            tgt_val = float(total_assets) * cap_w
            deficit = max(0.0, tgt_val - cur_vol * px)
            if deficit >= float(min_delta_yuan) or (cur_vol == 0 and tgt_val >= 100.0 * limit_px):
                desired_adds[qc] = deficit

        if not desired_adds:
            return []

        tot_deficit = sum(desired_adds.values())
        lots_map = {}
        spent = 0.0
        # 第一轮：按目标缺口比例分配整百股（不超可用现金 & 不超单个标的的目标缺口）
        for qc, deficit in sorted(desired_adds.items()):
            px, limit_px, _ = buy_prices[qc]
            lot_cost = 100.0 * limit_px * (1.0 + float(fee_buffer_rate))
            budget_share = deficit if tot_deficit <= rem_cash else rem_cash * (deficit / tot_deficit)
            lots = int(budget_share // lot_cost)
            lots = max(0, lots)
            if lots > 0 and spent + lots * lot_cost <= rem_cash + 1e-6:
                lots_map[qc] = lots
                spent += lots * lot_cost
            else:
                lots_map[qc] = 0

        # 第二轮：整百股资金利用率最大化——用零头余钱优先补足仍显著低配且未超权重上限的标的
        leftover = rem_cash - spent
        while True:
            best_qc = None
            best_shortfall = 0.0
            for qc, deficit in sorted(desired_adds.items()):
                px, limit_px, _ = buy_prices[qc]
                lot_cost = 100.0 * limit_px * (1.0 + float(fee_buffer_rate))
                if lot_cost > leftover:
                    continue
                allocated = lots_map.get(qc, 0) * 100.0 * limit_px
                # 允许不超过 +0.5 手容差以避免 AllVol 超买风险，且绝不超过 max_single_order_yuan
                if allocated + lot_cost > cfg.max_single_order_yuan:
                    continue
                if allocated + 0.5 * 100.0 * limit_px <= deficit + 1e-6:
                    shortfall = deficit - allocated
                    if shortfall > best_shortfall:
                        best_shortfall = shortfall
                        best_qc = qc
            if best_qc is None:
                break
            _, limit_px, _ = buy_prices[best_qc]
            lot_cost = 100.0 * limit_px * (1.0 + float(fee_buffer_rate))
            lots_map[best_qc] = lots_map.get(best_qc, 0) + 1
            leftover -= lot_cost

        buys = []
        for qc, lots in sorted(lots_map.items()):
            if lots <= 0:
                continue
            vol = lots * 100
            px, limit_px, _ = buy_prices[qc]
            tgt = buy_eligible[qc]
            remark = make_idempotent_order_remark(trade_date, batch_seq, "BUY", qc, retry_idx=0)
            ord_dict = {
                "code": qc,
                "name": tgt.get("name") or ETF_UNIVERSE_META.get(qc, {}).get("name", qc),
                "side": "BUY",
                "shares": vol,
                "ref_price": round(px, 4),
                "limit_price": limit_px,
                "est_amount": round(vol * limit_px * (1.0 + float(fee_buffer_rate)), 2),
                "target_weight_pct": round(float(tgt["weight"]) * 100.0, 2),
                "ma20": round(float(tgt.get("ma20") or 0.0), 4),
                "entry_rule": str(tgt.get("entry_rule") or "trend_above_ma20"),
                "reason": tgt.get("reason") or "ar47_etf_rebalance",
                "order_remark": remark,
                "phase": phase_tag,
            }
            ok_ks, ks_reason = validate_order_against_kill_switch(ord_dict, cfg)
            if ok_ks:
                buys.append(ord_dict)
            else:
                gate_rejections.append({"code": qc, "side": "BUY", "reason": ks_reason})
        return buys

    # 必须按可买预算计算（预留双边费用）
    immediate_buys = _allocate_buys(available_cash, "2_BUY_IMMEDIATE")
    post_sell_cash = max(0.0, float(available_cash) + est_sell_proceeds)
    post_sell_buys = _allocate_buys(post_sell_cash, "2_BUY_AFTER_SELL")

    return {
        "sell_orders": sell_orders,
        "immediate_buy_orders": immediate_buys,
        "post_sell_buy_orders": post_sell_buys,
        "est_sell_proceeds": round(est_sell_proceeds, 2),
        "available_cash": round(float(available_cash), 2),
        "post_sell_cash": round(post_sell_cash, 2),
        "gate_rejections": gate_rejections,
    }


# ==============================================================================
# 7. OMS 全闭环执行器（幂等防重 + 先卖后买确认 + 60s撤单追单最多2次）
# ==============================================================================

class OmsOrderManager(object):
    """全自动订单状态机：管理幂等去重、先卖后买隔离门禁、超时撤单改价追单及成交回报。"""

    def __init__(
        self,
        cfg=None,
        cancel_timeout_sec=60.0,
        max_chase_retries=2,
        chase_ticks=2,
        max_chase_pct=0.015,
    ):
        self.cfg = cfg or KillSwitchConfig()
        self.cancel_timeout_sec = float(cancel_timeout_sec)
        self.max_chase_retries = int(max_chase_retries)
        self.chase_ticks = int(chase_ticks)
        self.max_chase_pct = float(max_chase_pct)
        self.records_by_remark = {}
        self.sysid_to_remark = {}
        self.superseded_sysids = set()
        self.seen_trade_ids = set()
        self.trade_date = ""
        self.batch_seq = 1
        self.daily_order_count = 0
        self.circuit_tripped = False
        self.sell_phase_confirmed_empty_or_done = False

    def reset_for_new_day(self, trade_date):
        if self.trade_date != trade_date:
            self.trade_date = trade_date
            self.records_by_remark = {}
            self.sysid_to_remark = {}
            self.superseded_sysids = set()
            self.seen_trade_ids = set()
            self.batch_seq = 1
            self.daily_order_count = 0
            self.sell_phase_confirmed_empty_or_done = False

    def export_state(self):
        """导出可 JSON 序列化的当日 OMS 快照，供 `:8791` HTTP 桥接持久化防重启丢单。"""
        return {
            "trade_date": self.trade_date,
            "batch_seq": int(self.batch_seq),
            "daily_order_count": int(self.daily_order_count),
            "circuit_tripped": bool(self.circuit_tripped),
            "sell_phase_confirmed_empty_or_done": bool(self.sell_phase_confirmed_empty_or_done),
            "records_by_remark": dict(self.records_by_remark),
            "sysid_to_remark": dict(self.sysid_to_remark),
            "superseded_sysids": sorted(list(self.superseded_sysids)),
            "seen_trade_ids": sorted(list(self.seen_trade_ids)),
        }

    def load_state(self, doc, today_str=""):
        """从 `:8791` HTTP 桥接恢复当日 OMS 状态（跨日自动忽略旧单仅做日期切换）。"""
        if not isinstance(doc, dict):
            return False
        doc_date = str(doc.get("trade_date") or "").strip()[:10]
        target_date = str(today_str or doc_date or "").strip()[:10]
        if target_date and doc_date != target_date:
            self.reset_for_new_day(target_date)
            return False
        self.trade_date = doc_date or self.trade_date
        self.batch_seq = max(1, int(doc.get("batch_seq") or 1))
        self.daily_order_count = max(0, int(doc.get("daily_order_count") or 0))
        self.circuit_tripped = bool(doc.get("circuit_tripped"))
        self.sell_phase_confirmed_empty_or_done = bool(doc.get("sell_phase_confirmed_empty_or_done"))
        self.records_by_remark = dict(doc.get("records_by_remark") or {})
        self.sysid_to_remark = dict(doc.get("sysid_to_remark") or {})
        self.superseded_sysids = set([str(x) for x in (doc.get("superseded_sysids") or []) if x])
        self.seen_trade_ids = set([str(x) for x in (doc.get("seen_trade_ids") or []) if x])
        return True

    def has_pending_sells(self):
        return self._active_sells_pending()

    def has_active_orders(self):
        for rec in self.records_by_remark.values():
            if rec["status"] not in ("FILLED", "CANCELED", "REJECTED", "EXHAUSTED"):
                return True
        return False

    def register_intent(self, order_dict, now_ts=None):
        """幂等注册一笔母单意向（同一 remark 绝不二次发单）。返回 `(is_new, rec)`。"""
        remark = str(order_dict.get("order_remark") or "")
        if not remark:
            raise ValueError("order_remark required for idempotency")
        if remark in self.records_by_remark:
            return False, self.records_by_remark[remark]

        ts = float(now_ts if now_ts is not None else time.time())
        rec = {
            "base_remark": remark,
            "active_remark": remark,
            "code": normalize_qmt_code(order_dict["code"]),
            "name": order_dict.get("name") or "",
            "side": str(order_dict["side"]).upper(),
            "target_shares": int(order_dict["shares"]),
            "filled_shares": 0,
            "remaining_shares": int(order_dict["shares"]),
            "limit_price": float(order_dict["limit_price"]),
            "ref_price": float(order_dict.get("ref_price") or order_dict["limit_price"]),
            "ma20": float(order_dict.get("ma20") or 0.0),
            "retry_count": 0,
            "status": "READY_TO_SUBMIT",
            "order_sys_id": "",
            "submitted_at": 0.0,
            "cancel_sent_at": 0.0,
            "created_at": ts,
            "avg_fill_price": 0.0,
            "fill_amount": 0.0,
            "last_error": "",
        }
        self.records_by_remark[remark] = rec
        return True, rec

    def _active_sells_pending(self):
        for rec in self.records_by_remark.values():
            if rec["side"] == "SELL" and rec["status"] not in ("FILLED", "CANCELED", "REJECTED", "EXHAUSTED"):
                return True
        return False

    def next_submittable_orders(self, now_ts=None, sell_first=True):
        """返回此刻允许提交给 QMT `passorder` 的子单动作列表，严格遵守先卖后买。"""
        ts = float(now_ts if now_ts is not None else time.time())
        sells_busy = self._active_sells_pending() if sell_first else False
        out = []
        for base_remark, rec in sorted(self.records_by_remark.items()):
            if rec["status"] != "READY_TO_SUBMIT":
                continue
            if rec["side"] == "BUY" and sell_first and sells_busy:
                continue
            if rec["remaining_shares"] < 100:
                rec["status"] = "FILLED"
                continue
            candidate = {
                "code": rec["code"],
                "side": rec["side"],
                "shares": rec["remaining_shares"],
                "limit_price": rec["limit_price"],
                "order_remark": rec["active_remark"],
                "base_remark": base_remark,
                "retry_count": rec["retry_count"],
            }
            ok_ks, ks_reason = validate_order_against_kill_switch(
                candidate,
                self.cfg,
                daily_order_count=self.daily_order_count,
                circuit_tripped=self.circuit_tripped,
            )
            if ok_ks:
                out.append(candidate)
            else:
                rec["status"] = "REJECTED"
                rec["last_error"] = ks_reason
        return out

    def mark_submitted(self, base_remark, active_remark="", now_ts=None):
        rec = self.records_by_remark.get(base_remark)
        if not rec:
            return
        ts = float(now_ts if now_ts is not None else time.time())
        rec["status"] = "SUBMITTED"
        rec["submitted_at"] = ts
        if active_remark:
            rec["active_remark"] = active_remark
        self.daily_order_count += 1

    def on_order_update(self, order_obj):
        """消费 QMT `order_callback` 或定时 `get_trade_detail_data(...,'ORDER')` 回报。"""
        remark = str(safe_getattr_first(order_obj, ("m_strRemark", "order_remark", "remark"), "") or "")
        sys_id = str(safe_getattr_first(order_obj, ("m_strOrderSysID", "m_strEntrustNo", "order_sys_id"), "") or "")
        traded_vol = int(safe_getattr_first(order_obj, ("m_nBusinessVol", "m_nVolumeTraded", "traded_volume"), 0) or 0)
        status_code = safe_getattr_first(order_obj, ("m_nOrderStatus", "m_eEntrustStatus", "m_nStatus", "status_code"), None)
        status_text = str(safe_getattr_first(order_obj, ("m_strStatus", "status_text"), "") or "")

        if sys_id and sys_id in self.superseded_sysids:
            return None
        rec = self._find_record(remark, sys_id)
        if not rec:
            return None
        if remark and remark != rec["active_remark"]:
            return rec
        if sys_id:
            rec["order_sys_id"] = sys_id
            self.sysid_to_remark[sys_id] = rec["base_remark"]

        if traded_vol > rec["filled_shares"]:
            rec["filled_shares"] = min(rec["target_shares"], traded_vol)
            rec["remaining_shares"] = max(0, rec["target_shares"] - rec["filled_shares"])

        # 终态判断（兼容数字状态码与中文状态文本）
        is_filled = (rec["remaining_shares"] == 0) or (status_code == 56) or ("全部成交" in status_text or "已成" == status_text)
        is_canceled = (status_code in (54, 53)) or ("已撤" in status_text or "部撤" in status_text)
        is_rejected = (status_code == 57) or ("废单" in status_text or "拒" in status_text)

        if is_filled:
            rec["status"] = "FILLED"
        elif is_rejected:
            rec["status"] = "REJECTED"
            rec["last_error"] = status_text or ("order_rejected:" + str(status_code))
        elif is_canceled:
            # 若撤单因“60s 超时追单”而发起，且尚有剩余未成股数且未超最大追单次数，转入 READY_TO_SUBMIT 等下一跳改价重发
            if rec["status"] == "CANCELING" and rec["remaining_shares"] >= 100 and rec["retry_count"] < self.max_chase_retries:
                next_retry = rec["retry_count"] + 1
                tick = etf_tick_size(rec["code"])
                delta = self.chase_ticks * tick
                new_px = rec["limit_price"] + delta if rec["side"] == "BUY" else max(tick, rec["limit_price"] - delta)
                new_px = round_price(new_px, tick)
                ref_px = float(rec.get("ref_price") or 0.0)
                if rec["side"] == "BUY" and ref_px > 0.0 and self.max_chase_pct > 0.0:
                    ceiling = ref_px * (1.0 + float(self.max_chase_pct))
                    if new_px > ceiling + 1e-6:
                        rec["status"] = "EXHAUSTED"
                        rec["last_error"] = "chase_cap_exceeded_on_retry(%.4f>%.4f)" % (new_px, ceiling)
                        return rec
                rec["retry_count"] = next_retry
                rec["limit_price"] = new_px
                # 将旧子单 sys_id 标记为已作废防全量轮询回放覆盖 _R1_ 状态
                if rec.get("order_sys_id"):
                    self.superseded_sysids.add(rec["order_sys_id"])
                    self.sysid_to_remark.pop(rec["order_sys_id"], None)
                # 将 active_remark 后缀切换为 _R{retry_count} 保持新子单幂等
                rec["active_remark"] = rec["base_remark"].replace("_R0_", "_R%d_" % rec["retry_count"])
                rec["order_sys_id"] = ""
                rec["status"] = "READY_TO_SUBMIT"
            elif rec["status"] == "CANCELING":
                rec["status"] = "EXHAUSTED" if rec["retry_count"] >= self.max_chase_retries else "CANCELED"
            else:
                rec["status"] = "CANCELED"
        elif rec["filled_shares"] > 0:
            rec["status"] = "PARTIAL_FILLED"
        return rec

    def on_deal_update(self, deal_obj):
        """消费 QMT `deal_callback` 成交主推并更新均价/金额，按 trade_id 严格去重。"""
        remark = str(safe_getattr_first(deal_obj, ("m_strRemark", "order_remark", "remark"), "") or "")
        sys_id = str(safe_getattr_first(deal_obj, ("m_strOrderSysID", "m_strEntrustNo", "order_sys_id"), "") or "")
        trade_id = str(safe_getattr_first(deal_obj, ("m_strTradeID", "trade_id"), "") or "")
        deal_vol = int(safe_getattr_first(deal_obj, ("m_nVolume", "m_nBusinessVol", "volume"), 0) or 0)
        deal_px = float(safe_getattr_first(deal_obj, ("m_dPrice", "m_dTradedPrice", "price"), 0.0) or 0.0)
        fee = float(safe_getattr_first(deal_obj, ("m_dComission", "m_dCommission", "fee"), 0.0) or 0.0)

        duplicated = False
        if trade_id:
            if trade_id in self.seen_trade_ids:
                duplicated = True
            else:
                self.seen_trade_ids.add(trade_id)

        rec = self._find_record(remark, sys_id)
        if (not duplicated) and rec and deal_vol > 0 and deal_px > 0:
            new_tot_amt = rec["fill_amount"] + deal_vol * deal_px
            new_tot_vol = min(rec["target_shares"], rec["filled_shares"] + deal_vol)
            if new_tot_vol > 0:
                rec["filled_shares"] = new_tot_vol
                rec["remaining_shares"] = max(0, rec["target_shares"] - new_tot_vol)
                rec["fill_amount"] = round(new_tot_amt, 2)
                rec["avg_fill_price"] = round(new_tot_amt / float(new_tot_vol), 4)
            if rec["remaining_shares"] == 0:
                rec["status"] = "FILLED"
            else:
                rec["status"] = "PARTIAL_FILLED"

        return {
            "trade_date": self.trade_date,
            "order_sys_id": sys_id,
            "trade_id": trade_id,
            "order_remark": (rec["active_remark"] if (not remark and rec) else remark),
            "code": normalize_qmt_code(safe_getattr_first(deal_obj, ("m_strInstrumentID", "code"), "")),
            "side": (rec["side"] if rec else ""),
            "shares": deal_vol,
            "volume": deal_vol,
            "price": deal_px,
            "fee": fee,
            "duplicated": duplicated,
        }

    def collect_timeout_cancellations(self, now_ts=None):
        """扫描超过 `cancel_timeout_sec`（默认 60s）未完全成交的委托，触发撤单动作列表。"""
        ts = float(now_ts if now_ts is not None else time.time())
        to_cancel = []
        for base_remark, rec in sorted(self.records_by_remark.items()):
            if rec["status"] not in ("SUBMITTED", "PARTIAL_FILLED"):
                continue
            if rec["submitted_at"] <= 0.0 or (ts - rec["submitted_at"]) < self.cancel_timeout_sec:
                continue
            if not rec["order_sys_id"]:
                continue
            if rec["retry_count"] >= self.max_chase_retries:
                # 已用尽追单次数，最后超时撤单不再追买
                rec["status"] = "CANCELING"
                rec["cancel_sent_at"] = ts
                to_cancel.append({
                    "base_remark": base_remark,
                    "order_sys_id": rec["order_sys_id"],
                    "code": rec["code"],
                    "reason": "timeout_final_cancel_max_retries_reached",
                    "will_chase": False,
                })
            else:
                rec["status"] = "CANCELING"
                rec["cancel_sent_at"] = ts
                to_cancel.append({
                    "base_remark": base_remark,
                    "order_sys_id": rec["order_sys_id"],
                    "code": rec["code"],
                    "reason": "timeout_60s_cancel_for_chase_%d" % (rec["retry_count"] + 1),
                    "will_chase": True,
                })
        return to_cancel

    def _find_record(self, remark, sys_id):
        if remark:
            if remark in self.records_by_remark:
                return self.records_by_remark[remark]
            # 将 _R1_ / _R2_ 还原查母单
            for base_k, rec in self.records_by_remark.items():
                if rec["active_remark"] == remark:
                    return rec
        if sys_id and sys_id in self.sysid_to_remark:
            return self.records_by_remark.get(self.sysid_to_remark[sys_id])
        return None
