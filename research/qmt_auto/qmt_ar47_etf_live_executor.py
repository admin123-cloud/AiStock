#coding:gbk
"""
AiStock AR4.7/AR4.8 x 国金完整版 QMT 阶段二全自动闭环执行器 (AR4.7_ETF_ONLY_MIRROR)
================================================================================
安全三重锁（阶段二默认全安全态，未经 Owner 明确放开绝不触发实盘报单）：
1. DRY_RUN = True             （默认干跑日志，不调用 passorder / cancel）
2. ARM_LIVE_TRADING = False   （双确认实盘开关：必须与 DRY_RUN=False 同时成立且非回测）
3. 连续竞价窗口 + 15只ETF白名单硬熔断（严禁 300/688/个股，单笔上限 & 日委托上限）

架构说明（已实测适配国金 QMT v2.1.19 非对称 FileIO 沙箱）：
- 策略运行于完整版 QMT 内置 Python 3.6.8（严禁导入 xtquant）；
- 因 QMT 拦截 builtins.open("rb")（Foribdden FileIO），所有配置拉取、5日锁、OMS 断点
  与成交记账均通过 http://127.0.0.1:8791 本地桥接持久化，零本地文件读依赖；
- 所有 HTTP 请求均显式 ProxyHandler({}) 绕过系统代理，杜绝 IllegalIP 误杀。
"""

import datetime
import hashlib
import json
import math
import os
import traceback
import urllib.error
import urllib.request

# ======================== 顶部安全与实盘参数区 ========================
DRY_RUN = True                   # 安全第一关：实盘放行前必须保持 True
ARM_LIVE_TRADING = False         # 安全第二关：必须同时设为 True 才允许真实 passorder/cancel
STRATEGY_NAME = "AR47_ETF_AUTO_V2"

ACCOUNT_ID = os.environ.get("QMT_ACCOUNT_ID", "YOUR_QMT_ACCOUNT_ID")
ACCOUNT_TYPE = "STOCK"
BENCHMARK_CODE = "000300.SH"

AISTOCK_BASE_URL = "http://127.0.0.1:3000"
BRIDGE_STUB_URL = "http://127.0.0.1:8791"
WEIXIN_BRIDGE_URL = "http://127.0.0.1:8789"
WECHAT_SOURCE = "qmt_ar47_auto"

EXCLUDE_588_ETF = False          # 若券商因未开科创板权限拒绝 588000.SH，改 True 自动绕行
EXCLUDE_159_CHINEXT_ETF = False
OPEN_GATE = "always"             # always(全周期) | panic_only(平时空仓仅冰点出击) | panic_or_offensive
PANIC_MIRROR_MODE = "DEFENSIVE_ONLY"  # DEFENSIVE_ONLY 或 PANIC_30_30_40
PANIC_MAX_HOLD_DAYS = 5
PANIC_HARD_STOP_PCT = -0.06
PANIC_TAKE_PROFIT_PCT = 0.12
PANIC_COOLDOWN_DAYS = 2
PANIC_BREADTH_EXIT_PCT = 38.0
HARD_MA20_GATE = True            # True=盘中 live_px < MA20 硬拦截；False=对齐 AR4.8 温和提醒
MAX_CHASE_PCT = 0.015            # 相比参考价涨超 +1.5% 不追高
REBAL_EVERY_DAYS = 5             # 5 日轮动锁

MAX_SINGLE_ORDER_YUAN = 120000.0
MAX_DAILY_ORDERS = 20
SLIPPAGE_TICKS = 2
CANCEL_TIMEOUT_SEC = 60.0
MAX_CHASE_RETRIES = 2
CHASE_TICKS = 2

LOOP_TICK_SEC = 10.0             # 定时器心跳与 OMS 超时撤单扫描节拍
SIGNAL_POLL_SEC = 60.0           # 策略大脑信号与调仓轮询间隔
HEARTBEAT_SEC = 60.0             # 向 :8791 桥接上报在线心跳间隔
EXECUTE_START_HHMM = 935         # 09:35 后执行，避开集合竞价毛刺
SIMULATE_CAPITAL_YUAN = 100000.0 # 空仓未注资时按 10 万元输出干跑演练单
ENABLE_FILL_WECHAT_NOTIFY = True # 实盘成交时同步向微信发成交通知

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
ALL_ETF_CODES = sorted(list(ETF_UNIVERSE_META.keys()))
DEFAULT_BOND_PARK_CODE = "511260.SH"
PANIC_MIRROR_WEIGHTS = {"159915.SZ": 0.30, "512100.SH": 0.30}

# 运行期全局状态（单策略进程内存 + :8791 HTTP 持久化）
_RUNTIME = {
    "initialized": False,
    "state_loaded_from_bridge": False,
    "last_tick_epoch": 0.0,
    "last_signal_epoch": 0.0,
    "last_hb_epoch": 0.0,
    "lock_state": {},
    "latest_signal": None,
    "latest_effective_targets": None,
    "sell_wave_started_date": "",
    "buy_wave_done_date": "",
    "lock_renewed_date": "",
    "broker_error_streak": 0,
    "last_alert_ts": {},
    "last_dryrun_sig": "",
}


def _now_dt():
    return datetime.datetime.now()


def _now_str():
    return _now_dt().strftime("%Y-%m-%d %H:%M:%S")


def _today_str():
    return _now_dt().strftime("%Y-%m-%d")


def _log(msg):
    print("[AR47_QMT_EXEC %s] %s" % (_now_str(), msg))


def _normalize_code(code):
    raw = str(code or "").strip().upper()
    if not raw:
        return ""
    if "." in raw:
        left, right = raw.split(".", 1)
        c6 = left.zfill(6)
        sfx = "SH" if right in ("SH", "SS", "XSHG") else ("SZ" if right in ("SZ", "XSHE") else right)
        return c6 + "." + sfx
    c6 = raw.zfill(6)
    if c6.startswith(("5", "6", "9")):
        return c6 + ".SH"
    if c6.startswith(("0", "1", "2", "3")):
        return c6 + ".SZ"
    if c6.startswith(("4", "8")):
        return c6 + ".BJ"
    return c6 + ".SZ"


def _code6(code):
    raw = str(code or "").strip().upper()
    return raw.split(".", 1)[0].zfill(6) if "." in raw else raw.zfill(6)


def _etf_tick(code):
    qc = _normalize_code(code)
    if qc in ETF_UNIVERSE_META or _code6(qc).startswith(("51", "56", "58", "159")):
        return 0.001
    return 0.01


def _round_px(px, tick):
    t = float(tick) if float(tick) > 0 else 0.001
    dec = 3 if t < 0.01 else 2
    return round(round(float(px) / t) * t, dec)


def _safe_attr(obj, names, default=None):
    for n in names:
        if isinstance(obj, dict):
            if n in obj and obj[n] is not None:
                return obj[n]
        else:
            if hasattr(obj, n):
                val = getattr(obj, n)
                if val is not None:
                    return val
    return default


def _http_get_direct(url, timeout_sec=5.0):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, headers={"Accept": "application/json"}, method="GET")
    resp = opener.open(req, timeout=float(timeout_sec))
    try:
        raw = resp.read().decode("utf-8", errors="replace")
        return resp.getcode(), json.loads(raw)
    finally:
        resp.close()


def _http_post_direct(url, payload, timeout_sec=5.0):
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


# ======================== Kill Switch & 订单状态机 ========================

class RuntimeConfig(object):
    def __init__(self):
        self.exclude_588_etf = EXCLUDE_588_ETF
        self.exclude_159_chinext_etf = EXCLUDE_159_CHINEXT_ETF
        self.open_gate = OPEN_GATE
        self.panic_mirror_mode = PANIC_MIRROR_MODE
        self.max_single_order_yuan = MAX_SINGLE_ORDER_YUAN
        self.max_daily_orders = MAX_DAILY_ORDERS
        self.hard_ma20_gate = HARD_MA20_GATE


CFG = RuntimeConfig()


def _check_symbol_permission(code):
    qc = _normalize_code(code)
    c6 = _code6(qc)
    if not c6 or len(c6) != 6:
        return False, "invalid_symbol:" + str(code)
    if c6.startswith(("300", "301")):
        return False, "blocked_chinext_300:" + qc
    if c6.startswith(("688", "689")):
        return False, "blocked_star_688:" + qc
    if c6.startswith(("8", "4", "920")):
        return False, "blocked_bj:" + qc
    meta = ETF_UNIVERSE_META.get(qc)
    if meta is None:
        return False, "blocked_non_etf_in_mirror:" + qc
    if CFG.exclude_588_etf and meta.get("star_etf"):
        return False, "blocked_588_star_etf:" + qc
    if CFG.exclude_159_chinext_etf and meta.get("chinext_etf"):
        return False, "blocked_159_chinext_etf:" + qc
    return True, "ok_etf_whitelist"


def _validate_kill_switch(order, daily_order_count, circuit_tripped):
    if circuit_tripped:
        return False, "kill_switch_circuit_tripped"
    if int(daily_order_count) >= int(CFG.max_daily_orders):
        return False, "kill_switch_max_daily_orders"
    qc = _normalize_code(order.get("code", ""))
    side = str(order.get("side", "")).upper()
    if side not in ("BUY", "SELL"):
        return False, "kill_switch_invalid_side:" + side
    ok_sym, sym_r = _check_symbol_permission(qc)
    if not ok_sym:
        return False, "kill_switch_" + sym_r
    shares = int(order.get("shares") or 0)
    px = float(order.get("limit_price") or 0.0)
    if shares <= 0 or shares % 100 != 0:
        return False, "kill_switch_invalid_lot:" + str(shares)
    if px <= 0.0:
        return False, "kill_switch_invalid_price"
    amt = shares * px
    if amt < 100.0:
        return False, "kill_switch_below_min_yuan"
    if amt > float(CFG.max_single_order_yuan):
        return False, "kill_switch_single_order_cap:%.2f>%.2f" % (amt, float(CFG.max_single_order_yuan))
    return True, "ok"


class OmsExecutor(object):
    def __init__(self):
        self.trade_date = ""
        self.batch_seq = 1
        self.daily_order_count = 0
        self.circuit_tripped = False
        self.records_by_remark = {}
        self.sysid_to_remark = {}
        self.superseded_sysids = set()
        self.seen_trade_ids = set()

    def reset_for_new_day(self, trade_date):
        if self.trade_date != trade_date:
            self.trade_date = trade_date
            self.batch_seq = 1
            self.daily_order_count = 0
            self.circuit_tripped = False
            self.records_by_remark = {}
            self.sysid_to_remark = {}
            self.superseded_sysids = set()
            self.seen_trade_ids = set()

    def export_state(self):
        return {
            "trade_date": self.trade_date,
            "batch_seq": int(self.batch_seq),
            "daily_order_count": int(self.daily_order_count),
            "circuit_tripped": bool(self.circuit_tripped),
            "sell_wave_started_date": _RUNTIME.get("sell_wave_started_date", ""),
            "buy_wave_done_date": _RUNTIME.get("buy_wave_done_date", ""),
            "lock_renewed_date": _RUNTIME.get("lock_renewed_date", ""),
            "records_by_remark": dict(self.records_by_remark),
            "sysid_to_remark": dict(self.sysid_to_remark),
            "superseded_sysids": sorted(list(self.superseded_sysids)),
            "seen_trade_ids": sorted(list(self.seen_trade_ids)),
        }

    def load_state(self, doc, today_str):
        if not isinstance(doc, dict):
            self.reset_for_new_day(today_str)
            return False
        doc_date = str(doc.get("trade_date") or "").strip()[:10]
        if doc_date != today_str:
            self.reset_for_new_day(today_str)
            return False
        self.trade_date = doc_date
        self.batch_seq = max(1, int(doc.get("batch_seq") or 1))
        self.daily_order_count = max(0, int(doc.get("daily_order_count") or 0))
        self.circuit_tripped = bool(doc.get("circuit_tripped"))
        _RUNTIME["sell_wave_started_date"] = str(doc.get("sell_wave_started_date") or "")
        _RUNTIME["buy_wave_done_date"] = str(doc.get("buy_wave_done_date") or "")
        _RUNTIME["lock_renewed_date"] = str(doc.get("lock_renewed_date") or "")
        self.records_by_remark = dict(doc.get("records_by_remark") or {})
        self.sysid_to_remark = dict(doc.get("sysid_to_remark") or {})
        self.superseded_sysids = set([str(x) for x in (doc.get("superseded_sysids") or []) if x])
        self.seen_trade_ids = set([str(x) for x in (doc.get("seen_trade_ids") or []) if x])
        return True

    def has_pending_sells(self):
        for rec in self.records_by_remark.values():
            if rec["side"] == "SELL" and rec["status"] not in ("FILLED", "CANCELED", "REJECTED", "EXHAUSTED"):
                return True
        return False

    def has_active_orders(self):
        for rec in self.records_by_remark.values():
            if rec["status"] not in ("FILLED", "CANCELED", "REJECTED", "EXHAUSTED"):
                return True
        return False

    def register_intent(self, order_dict, now_ts):
        remark = str(order_dict.get("order_remark") or "")
        if not remark:
            raise ValueError("order_remark required")
        if remark in self.records_by_remark:
            return False, self.records_by_remark[remark]
        rec = {
            "base_remark": remark,
            "active_remark": remark,
            "code": _normalize_code(order_dict["code"]),
            "name": order_dict.get("name") or "",
            "side": str(order_dict["side"]).upper(),
            "target_shares": int(order_dict["shares"]),
            "filled_shares": 0,
            "remaining_shares": int(order_dict["shares"]),
            "limit_price": float(order_dict["limit_price"]),
            "ref_price": float(order_dict.get("ref_price") or order_dict["limit_price"]),
            "ma20": float(order_dict.get("ma20") or 0.0),
            "entry_rule": str(order_dict.get("entry_rule") or "trend_above_ma20"),
            "retry_count": 0,
            "status": "READY_TO_SUBMIT",
            "order_sys_id": "",
            "submitted_at": 0.0,
            "cancel_sent_at": 0.0,
            "created_at": float(now_ts),
            "avg_fill_price": 0.0,
            "fill_amount": 0.0,
            "last_error": "",
        }
        self.records_by_remark[remark] = rec
        return True, rec

    def next_submittable_orders(self, sell_first=True):
        sells_busy = self.has_pending_sells() if sell_first else False
        out = []
        for base_remark, rec in sorted(self.records_by_remark.items()):
            if rec["status"] != "READY_TO_SUBMIT":
                continue
            if rec["side"] == "BUY" and sell_first and sells_busy:
                continue
            if rec["remaining_shares"] < 100:
                rec["status"] = "FILLED"
                continue
            cand = {
                "code": rec["code"],
                "name": rec["name"],
                "side": rec["side"],
                "shares": rec["remaining_shares"],
                "limit_price": rec["limit_price"],
                "ref_price": rec["ref_price"],
                "ma20": rec["ma20"],
                "entry_rule": rec.get("entry_rule") or "trend_above_ma20",
                "order_remark": rec["active_remark"],
                "base_remark": base_remark,
                "retry_count": rec["retry_count"],
            }
            ok_ks, ks_r = _validate_kill_switch(cand, self.daily_order_count, self.circuit_tripped)
            if ok_ks:
                out.append(cand)
            else:
                rec["status"] = "REJECTED"
                rec["last_error"] = ks_r
        return out

    def mark_submitted(self, base_remark, active_remark, now_ts):
        rec = self.records_by_remark.get(base_remark)
        if not rec:
            return
        rec["status"] = "SUBMITTED"
        rec["submitted_at"] = float(now_ts)
        if active_remark:
            rec["active_remark"] = active_remark
        self.daily_order_count += 1

    def _find_record(self, remark, sys_id):
        if remark:
            if remark in self.records_by_remark:
                return self.records_by_remark[remark]
            for rec in self.records_by_remark.values():
                if rec["active_remark"] == remark:
                    return rec
        if sys_id and sys_id in self.sysid_to_remark:
            return self.records_by_remark.get(self.sysid_to_remark[sys_id])
        return None

    def on_order_update(self, order_obj):
        remark = str(_safe_attr(order_obj, ("m_strRemark", "order_remark", "remark"), "") or "")
        sys_id = str(_safe_attr(order_obj, ("m_strOrderSysID", "m_strEntrustNo", "order_sys_id"), "") or "")
        traded_vol = int(_safe_attr(order_obj, ("m_nBusinessVol", "m_nVolumeTraded", "traded_volume"), 0) or 0)
        status_code = _safe_attr(order_obj, ("m_nOrderStatus", "m_eEntrustStatus", "m_nStatus", "status_code"), None)
        status_text = str(_safe_attr(order_obj, ("m_strStatus", "status_text"), "") or "")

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

        is_filled = (rec["remaining_shares"] == 0) or (status_code == 56) or ("全部成交" in status_text or "已成" == status_text)
        is_canceled = (status_code in (53, 54)) or ("已撤" in status_text or "部撤" in status_text)
        is_rejected = (status_code == 57) or ("废单" in status_text or "拒" in status_text)

        if is_filled:
            rec["status"] = "FILLED"
        elif is_rejected:
            rec["status"] = "REJECTED"
            rec["last_error"] = status_text or ("order_rejected:" + str(status_code))
        elif is_canceled:
            if rec["status"] == "CANCELING" and rec["remaining_shares"] >= 100 and rec["retry_count"] < MAX_CHASE_RETRIES:
                next_retry = rec["retry_count"] + 1
                tick = _etf_tick(rec["code"])
                delta = CHASE_TICKS * tick
                new_px = rec["limit_price"] + delta if rec["side"] == "BUY" else max(tick, rec["limit_price"] - delta)
                new_px = _round_px(new_px, tick)
                ref_px = float(rec.get("ref_price") or 0.0)
                if rec["side"] == "BUY" and ref_px > 0.0 and MAX_CHASE_PCT > 0.0:
                    ceiling = ref_px * (1.0 + float(MAX_CHASE_PCT))
                    if new_px > ceiling + 1e-6:
                        rec["status"] = "EXHAUSTED"
                        rec["last_error"] = "chase_cap_exceeded(%.4f>%.4f)" % (new_px, ceiling)
                        return rec
                rec["retry_count"] = next_retry
                rec["limit_price"] = new_px
                if rec.get("order_sys_id"):
                    self.superseded_sysids.add(rec["order_sys_id"])
                    self.sysid_to_remark.pop(rec["order_sys_id"], None)
                rec["active_remark"] = rec["base_remark"].replace("_R0_", "_R%d_" % next_retry)
                rec["order_sys_id"] = ""
                rec["status"] = "READY_TO_SUBMIT"
            elif rec["status"] == "CANCELING":
                rec["status"] = "EXHAUSTED" if rec["retry_count"] >= MAX_CHASE_RETRIES else "CANCELED"
            else:
                rec["status"] = "CANCELED"
        elif rec["filled_shares"] > 0:
            rec["status"] = "PARTIAL_FILLED"
        return rec

    def on_deal_update(self, deal_obj):
        remark = str(_safe_attr(deal_obj, ("m_strRemark", "order_remark", "remark"), "") or "")
        sys_id = str(_safe_attr(deal_obj, ("m_strOrderSysID", "m_strEntrustNo", "order_sys_id"), "") or "")
        trade_id = str(_safe_attr(deal_obj, ("m_strTradeID", "trade_id"), "") or "")
        deal_vol = int(_safe_attr(deal_obj, ("m_nVolume", "m_nBusinessVol", "volume"), 0) or 0)
        deal_px = float(_safe_attr(deal_obj, ("m_dPrice", "m_dTradedPrice", "price"), 0.0) or 0.0)
        fee = float(_safe_attr(deal_obj, ("m_dComission", "m_dCommission", "fee"), 0.0) or 0.0)

        duplicated = False
        if trade_id:
            if trade_id in self.seen_trade_ids:
                duplicated = True
            else:
                self.seen_trade_ids.add(trade_id)

        rec = self._find_record(remark, sys_id)
        if (not duplicated) and rec and deal_vol > 0 and deal_px > 0:
            new_amt = rec["fill_amount"] + deal_vol * deal_px
            new_vol = min(rec["target_shares"], rec["filled_shares"] + deal_vol)
            if new_vol > 0:
                rec["filled_shares"] = new_vol
                rec["remaining_shares"] = max(0, rec["target_shares"] - new_vol)
                rec["fill_amount"] = round(new_amt, 2)
                rec["avg_fill_price"] = round(new_amt / float(new_vol), 4)
            rec["status"] = "FILLED" if rec["remaining_shares"] == 0 else "PARTIAL_FILLED"

        return {
            "trade_date": self.trade_date,
            "order_sys_id": sys_id,
            "trade_id": trade_id,
            "order_remark": (rec["active_remark"] if (not remark and rec) else remark),
            "code": _normalize_code(_safe_attr(deal_obj, ("m_strInstrumentID", "code"), "")),
            "side": (rec["side"] if rec else ""),
            "shares": deal_vol,
            "price": deal_px,
            "fee": fee,
            "duplicated": duplicated,
        }

    def collect_timeout_cancellations(self, now_ts):
        to_cancel = []
        for base_remark, rec in sorted(self.records_by_remark.items()):
            if rec["status"] not in ("SUBMITTED", "PARTIAL_FILLED"):
                continue
            if rec["submitted_at"] <= 0.0 or (float(now_ts) - rec["submitted_at"]) < CANCEL_TIMEOUT_SEC:
                continue
            if not rec["order_sys_id"]:
                continue
            rec["status"] = "CANCELING"
            rec["cancel_sent_at"] = float(now_ts)
            will_chase = rec["retry_count"] < MAX_CHASE_RETRIES
            to_cancel.append({
                "base_remark": base_remark,
                "order_sys_id": rec["order_sys_id"],
                "code": rec["code"],
                "reason": "timeout_60s_cancel_%s" % ("chase" if will_chase else "final"),
                "will_chase": will_chase,
            })
        return to_cancel


OMS = OmsExecutor()


# ======================== 信号提取、5日锁与仓位规划 ========================

def _parse_ymd(s):
    txt = str(s or "").strip()[:10]
    if not txt:
        return None
    try:
        return datetime.datetime.strptime(txt, "%Y-%m-%d").date()
    except ValueError:
        return None


def _count_weekdays(d0_str, d1_str):
    d0 = _parse_ymd(d0_str)
    d1 = _parse_ymd(d1_str)
    if d0 is None or d1 is None or d1 <= d0:
        return 0
    cnt = 0
    cur = d0 + datetime.timedelta(days=1)
    while cur <= d1:
        if cur.weekday() < 5:
            cnt += 1
        cur += datetime.timedelta(days=1)
    return cnt


def _make_remark(trade_date, batch_seq, side, code, retry_idx=0):
    ymd = str(trade_date or "").replace("-", "")[:8] or "00000000"
    c6 = _code6(code)
    s = "B" if str(side).upper() == "BUY" else "S"
    raw = "%s:%s:%s:%s" % (ymd, str(batch_seq), s, c6)
    digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:5].upper()
    return ("AS_%s_%s_%s%s_R%d_%s" % (ymd[2:], str(batch_seq), s, c6, int(retry_idx), digest))[:32]


def _build_panic_targets(univ, reason_txt):
    scaled = []
    for pc, pw in (("159915.SZ", 0.50), ("512100.SH", 0.50)):
        if _check_symbol_permission(pc)[0]:
            um = univ.get(pc, {})
            scaled.append({
                "code": pc,
                "name": um.get("name") or ETF_UNIVERSE_META.get(pc, {}).get("name", pc),
                "weight": pw,
                "ma20": float(um.get("ma20") or 0.0),
                "ref_price": 0.0,
                "entry_rule": "panic_rebound_30m",
                "reason": reason_txt,
            })
    tot = sum([x["weight"] for x in scaled])
    if tot > 0.0:
        for x in scaled:
            x["weight"] = round(x["weight"] / tot, 6)
    return scaled


def _extract_signal(radar_doc, plan_doc=None):
    radar = radar_doc or {}
    er = radar.get("etf_radar") or {}
    plan = plan_doc or {}
    gate_mode = str(CFG.open_gate or "always").strip().lower()
    regime = str(plan.get("regime") or radar.get("regime") or "defensive")
    is_off = bool(plan.get("is_offensive") if "is_offensive" in plan else radar.get("is_offensive"))
    panic = bool(plan.get("panic_triggered") if "panic_triggered" in plan else (er.get("panic_triggered") or radar.get("is_panic_ab_active")))
    macro_dash = radar.get("macro_dashboard") or {}
    raw_b = plan.get("breadth_pct") or radar.get("breadth_pct") or macro_dash.get("breadth_pct") or macro_dash.get("market_above_ma20_pct")
    try:
        breadth_pct = float(raw_b) if raw_b is not None else None
    except (TypeError, ValueError):
        breadth_pct = None

    univ = {}
    for u in er.get("universe") or []:
        qc = _normalize_code(u.get("code", ""))
        if qc:
            univ[qc] = {
                "code": qc,
                "name": str(u.get("name") or ""),
                "asset_class": str(u.get("asset_class") or ""),
                "ma20": float(u.get("ma20") or 0.0),
                "above_ma20": bool(u.get("above_ma20")),
                "eligible": bool(u.get("eligible")),
            }

    targets_raw = []
    plan_alloc = plan.get("target_allocation") or []
    er_targets = er.get("targets") or []
    if plan_alloc and all([str(x.get("asset_kind") or "etf") == "etf" for x in plan_alloc]):
        for item in plan_alloc:
            qc = _normalize_code(item.get("code", ""))
            if qc:
                targets_raw.append({
                    "code": qc,
                    "name": str(item.get("name") or univ.get(qc, {}).get("name") or ""),
                    "weight": float(item.get("target_weight_pct") or 0.0) / 100.0,
                    "ma20": float(item.get("ma20") or univ.get(qc, {}).get("ma20") or 0.0),
                    "ref_price": float(item.get("ref_price") or 0.0),
                    "entry_rule": str(item.get("entry_rule") or "trend_above_ma20"),
                    "reason": str(item.get("reason") or ""),
                })
    else:
        for item in er_targets:
            qc = _normalize_code(item.get("ts_code") or item.get("code") or "")
            if qc:
                w = float(item.get("basket_weight_pct") or item.get("account_weight_pct") or 0.0) / 100.0
                targets_raw.append({
                    "code": qc,
                    "name": str(item.get("name") or univ.get(qc, {}).get("name") or ""),
                    "weight": w,
                    "ma20": float(item.get("ma20") or univ.get(qc, {}).get("ma20") or 0.0),
                    "ref_price": float(item.get("live_price") or item.get("close") or 0.0),
                    "entry_rule": "trend_above_ma20",
                    "reason": str(item.get("reason") or ""),
                })

    if gate_mode == "panic_only":
        targets_raw = _build_panic_targets(univ, "open_gate=panic_only 冰点30m出击") if (panic and not is_off) else []
    elif gate_mode == "panic_or_offensive":
        if panic and not is_off:
            targets_raw = _build_panic_targets(univ, "open_gate=panic_or_offensive 冰点30m出击")
        elif not is_off:
            targets_raw = []

    existing = set([t["code"] for t in targets_raw])
    if gate_mode == "always" and str(CFG.panic_mirror_mode).upper() == "PANIC_30_30_40" and (not is_off) and panic and not ("159915.SZ" in existing or "512100.SH" in existing):
        def_tot = sum([max(0.0, t["weight"]) for t in targets_raw])
        scaled = []
        for pc, pw in sorted(PANIC_MIRROR_WEIGHTS.items()):
            if _check_symbol_permission(pc)[0]:
                um = univ.get(pc, {})
                scaled.append({
                    "code": pc,
                    "name": um.get("name") or ETF_UNIVERSE_META.get(pc, {}).get("name", pc),
                    "weight": pw,
                    "ma20": float(um.get("ma20") or 0.0),
                    "ref_price": 0.0,
                    "entry_rule": "panic_rebound_30m",
                    "reason": "AR4.7_ETF_ONLY_MIRROR 冰点宽基切换",
                })
        if def_tot > 1e-9:
            rem_ratio = max(0.0, 1.0 - sum([x["weight"] for x in scaled]))
            for t in targets_raw:
                tc = dict(t)
                tc["weight"] = round((t["weight"] / def_tot) * rem_ratio, 6)
                scaled.append(tc)
        targets_raw = scaled

    filtered = [t for t in targets_raw if t["weight"] > 0.0 and _check_symbol_permission(t["code"])[0]]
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
        "version": str(radar.get("version") or "AR4.8"),
        "regime": regime,
        "is_offensive": is_off,
        "panic_triggered": panic,
        "breadth_pct": breadth_pct,
        "open_gate": gate_mode,
        "targets": target_by_code,
        "universe_meta": univ,
    }


def _local_fallback_signal(ContextInfo):
    live_prices, ma20_map, close_map = _query_quotes(ContextInfo)
    sh = close_map.get("000001.SH") or []
    is_off = False
    if len(sh) >= 20:
        if sh[-1] >= sum(sh[-20:]) / 20.0 and (sum(sh[-5:]) / 5.0) >= (sum(sh[-20:]) / 20.0):
            is_off = True

    cands = []
    univ = {}
    for qc, meta in sorted(ETF_UNIVERSE_META.items()):
        cl = close_map.get(qc) or []
        if len(cl) < 21:
            continue
        last_px = float(live_prices.get(qc) or cl[-1])
        ma20 = float(ma20_map.get(qc) or (sum(cl[-20:]) / 20.0))
        mom20 = (last_px / cl[-21]) - 1.0 if cl[-21] > 0 else 0.0
        rets = [(cl[i] / cl[i - 1]) - 1.0 for i in range(-20, 0) if cl[i - 1] > 0]
        if len(rets) >= 5:
            mr = sum(rets) / len(rets)
            vr = sum([(r - mr) ** 2 for r in rets]) / max(1, len(rets) - 1)
            vol = max(math.sqrt(max(0.0, vr)) * math.sqrt(252.0) * 100.0, 1.0)
        else:
            vol = 18.0
        ok_sym, _ = _check_symbol_permission(qc)
        info = {
            "code": qc,
            "name": meta["name"],
            "asset_class": meta["asset_class"],
            "close": round(last_px, 4),
            "ma20": round(ma20, 4),
            "mom20": mom20,
            "vol": vol,
            "ram": mom20 / (vol / 100.0),
            "above_ma20": last_px >= ma20,
            "eligible": bool(ok_sym and last_px >= ma20 and mom20 > 0.0),
        }
        univ[qc] = info
        if info["eligible"]:
            cands.append(info)

    targets = {}
    if is_off:
        picks = sorted([c for c in cands if c["asset_class"] == "cn_broad"], key=lambda x: x["ram"], reverse=True)[:2]
        if picks:
            w = round(1.0 / len(picks), 6)
            for p in picks:
                targets[p["code"]] = {
                    "code": p["code"], "name": p["name"], "weight": w,
                    "ma20": p["ma20"], "ref_price": p["close"], "entry_rule": "trend_above_ma20",
                    "reason": "断网本地进攻降级",
                }
    else:
        non_a = sorted([c for c in cands if c["asset_class"] in ("gold", "commodity", "overseas", "cn_dividend")], key=lambda x: x["ram"], reverse=True)
        if non_a:
            top1 = non_a[0]
            sc = min(1.0, 18.0 / max(top1["vol"], 1.0))
            targets[top1["code"]] = {
                "code": top1["code"], "name": top1["name"], "weight": round(sc, 4),
                "ma20": top1["ma20"], "ref_price": top1["close"], "entry_rule": "trend_above_ma20",
                "reason": "断网本地防守AllVol_18%",
            }
            park_w = round(max(0.0, 1.0 - sc), 4)
            bond = univ.get(DEFAULT_BOND_PARK_CODE)
            if park_w >= 0.05 and bond and bond["above_ma20"] and bond["mom20"] > 0:
                targets[DEFAULT_BOND_PARK_CODE] = {
                    "code": DEFAULT_BOND_PARK_CODE, "name": bond["name"], "weight": park_w,
                    "ma20": bond["ma20"], "ref_price": bond["close"], "entry_rule": "trend_above_ma20",
                    "reason": "断网本地国债泊位",
                }
        else:
            bond = univ.get(DEFAULT_BOND_PARK_CODE)
            if bond and bond["above_ma20"]:
                targets[DEFAULT_BOND_PARK_CODE] = {
                    "code": DEFAULT_BOND_PARK_CODE, "name": bond["name"], "weight": 1.0,
                    "ma20": bond["ma20"], "ref_price": bond["close"], "entry_rule": "trend_above_ma20",
                    "reason": "断网全资产破位->十年国债",
                }

    gate_mode = str(CFG.open_gate or "always").strip().lower()
    if gate_mode == "panic_only" or (gate_mode == "panic_or_offensive" and not is_off):
        targets = {}

    return {
        "source": "qmt_local_fallback",
        "version": "AR4.7_LOCAL_FALLBACK",
        "regime": "offensive" if is_off else "defensive",
        "is_offensive": is_off,
        "panic_triggered": False,
        "breadth_pct": None,
        "open_gate": gate_mode,
        "targets": targets,
        "universe_meta": univ,
    }


def _eval_panic_exit(state, today_str, signal, holdings, live_prices):
    last_dt = str((state or {}).get("last_rebal_date") or "")[:10]
    if not last_dt:
        return True, "panic_only_untracked_exit"
    elapsed = _count_weekdays(last_dt, today_str)
    sig = signal or {}
    breadth = sig.get("breadth_pct")
    is_off = bool(sig.get("is_offensive"))

    cost_sum = 0.0
    mkt_sum = 0.0
    for code, pos in (holdings or {}).items():
        qc = _normalize_code(code)
        vol = int((pos or {}).get("volume") or 0)
        if qc not in ETF_UNIVERSE_META or vol < 100:
            continue
        op = float((pos or {}).get("open_price") or (pos or {}).get("cost_price") or 0.0)
        px = float((live_prices or {}).get(qc) or (pos or {}).get("last_price") or 0.0)
        if op > 0.0 and px > 0.0:
            cost_sum += vol * op
            mkt_sum += vol * px
    pnl = ((mkt_sum / cost_sum) - 1.0) if cost_sum > 0.0 else None

    if pnl is not None and pnl <= PANIC_HARD_STOP_PCT and elapsed >= 1:
        return True, "panic_only_hard_stop(%.2f%%)" % (pnl * 100.0)
    if pnl is not None and pnl >= PANIC_TAKE_PROFIT_PCT and elapsed >= 1:
        return True, "panic_only_take_profit(%.2f%%)" % (pnl * 100.0)
    if elapsed >= int(PANIC_MAX_HOLD_DAYS):
        return True, "panic_only_max_hold_%dd" % elapsed
    if is_off and elapsed >= 1:
        return True, "panic_only_offensive_exit"
    if breadth is not None and float(breadth) >= PANIC_BREADTH_EXIT_PCT and elapsed >= 1:
        return True, "panic_only_breadth_exit:%.1f" % float(breadth)
    return False, "panic_only_hold_%dd_of_%dd" % (elapsed, int(PANIC_MAX_HOLD_DAYS))


def _evaluate_lock(lock_state, today_str, signal, holdings, live_prices):
    state = lock_state or {}
    last_dt = str(state.get("last_rebal_date") or "")[:10]
    locked_reg = str(state.get("locked_regime") or "")
    locked_panic = bool(state.get("panic_triggered"))
    gate_mode = str(CFG.open_gate or signal.get("open_gate") or "always").strip().lower()
    cur_reg = "offensive" if signal.get("is_offensive") else "defensive"
    cur_panic = bool(signal.get("panic_triggered"))

    held_etfs = [c for c, pos in (holdings or {}).items() if _normalize_code(c) in ETF_UNIVERSE_META and int(pos.get("volume") or 0) >= 100]

    if gate_mode == "panic_only":
        if held_etfs:
            should_exit, reason = _eval_panic_exit(state, today_str, signal, holdings, live_prices)
            if should_exit:
                return True, {}, reason
            held_targets = {}
            w_each = round(1.0 / len(held_etfs), 6)
            for code in held_etfs:
                qc = _normalize_code(code)
                t_info = dict((signal.get("universe_meta") or {}).get(qc) or {})
                t_info["code"] = qc
                t_info["name"] = t_info.get("name") or ETF_UNIVERSE_META.get(qc, {}).get("name", qc)
                t_info["weight"] = w_each
                t_info["entry_rule"] = "panic_rebound_30m"
                held_targets[qc] = t_info
            return False, held_targets, reason

        last_exit = str(state.get("last_panic_exit_date") or "")[:10]
        if last_exit and _count_weekdays(last_exit, today_str) < int(PANIC_COOLDOWN_DAYS):
            return False, {}, "panic_only_cooldown_lock"
        if signal.get("targets"):
            return True, signal.get("targets") or {}, "unlock_panic_only_entry"
        return False, {}, "panic_only_standby_cash"

    if gate_mode == "panic_or_offensive":
        if held_etfs and (state.get("locked_mode") == "panic" or locked_panic):
            should_exit, reason = _eval_panic_exit(state, today_str, signal, holdings, live_prices)
            if should_exit:
                return True, signal.get("targets") or {}, reason
            held_targets = {}
            w_each = round(1.0 / len(held_etfs), 6)
            for code in held_etfs:
                qc = _normalize_code(code)
                t_info = dict((signal.get("universe_meta") or {}).get(qc) or {})
                t_info["code"] = qc
                t_info["name"] = t_info.get("name") or ETF_UNIVERSE_META.get(qc, {}).get("name", qc)
                t_info["weight"] = w_each
                t_info["entry_rule"] = "panic_rebound_30m"
                held_targets[qc] = t_info
            return False, held_targets, reason
        if not (signal.get("targets") or {}):
            if held_etfs:
                return True, {}, "unlock_open_gate_exit_to_cash"
            return False, {}, "open_gate_standby_cash"
    if not last_dt or not held_etfs:
        return True, signal.get("targets") or {}, "unlock_initial_or_empty"
    if locked_reg and locked_reg != cur_reg:
        return True, signal.get("targets") or {}, "unlock_regime_switch"
    if locked_panic != cur_panic:
        return True, signal.get("targets") or {}, "unlock_panic_toggle"
    elapsed = _count_weekdays(last_dt, today_str)
    if elapsed >= int(REBAL_EVERY_DAYS):
        return True, signal.get("targets") or {}, "unlock_rebal_cycle_%dd" % elapsed

    univ = signal.get("universe_meta") or {}
    new_targets = signal.get("targets") or {}
    for code in held_etfs:
        qc = _normalize_code(code)
        meta = univ.get(qc) or new_targets.get(qc) or {}
        ma20 = float(meta.get("ma20") or 0.0)
        px = float((live_prices or {}).get(qc) or 0.0)
        if ma20 > 0 and px > 0 and px < ma20 * 0.995:
            return True, new_targets, "unlock_holding_below_ma20:%s" % qc

    held_targets = {}
    w_each = round(1.0 / len(held_etfs), 6)
    for code in held_etfs:
        qc = _normalize_code(code)
        t_info = dict(new_targets.get(qc) or univ.get(qc) or {})
        t_info["code"] = qc
        t_info["name"] = t_info.get("name") or ETF_UNIVERSE_META.get(qc, {}).get("name", qc)
        t_info["weight"] = t_info.get("weight") or w_each
        t_info["entry_rule"] = t_info.get("entry_rule") or "trend_above_ma20"
        held_targets[qc] = t_info
    return False, held_targets, "locked_%dd_of_%dd" % (elapsed, REBAL_EVERY_DAYS)


def _check_buy_gate(live_px, tgt):
    px = float(live_px or 0.0)
    if px <= 0.0:
        return False, "invalid_live_px"
    rule = str(tgt.get("entry_rule") or "trend_above_ma20")
    ma20 = float(tgt.get("ma20") or 0.0)
    if CFG.hard_ma20_gate and rule != "panic_rebound_30m" and ma20 > 0.0 and px < ma20:
        return False, "below_ma20(%.4f<%.4f)" % (px, ma20)
    ref_px = float(tgt.get("ref_price") or 0.0)
    if ref_px > 0.0 and MAX_CHASE_PCT > 0.0:
        ceil = ref_px * (1.0 + float(MAX_CHASE_PCT))
        if px > ceil:
            return False, "chase_cap(%.4f>%.4f)" % (px, ceil)
    return True, "ok"


def _build_orders(total_assets, available_cash, holdings, targets, live_prices, trade_date, batch_seq, include_buys=True):
    sells = []
    buys = []
    rejects = []
    norm_hold = {_normalize_code(k): dict(v or {}) for k, v in (holdings or {}).items() if _normalize_code(k)}

    # 1. SELL 非目标持仓或显著超配
    for qc, pos in sorted(norm_hold.items()):
        vol = int(pos.get("volume") or 0)
        can_use = int(pos.get("can_use") or 0)
        if vol <= 0 or can_use < 100:
            continue
        if qc not in ETF_UNIVERSE_META:
            continue
        px = float(live_prices.get(qc) or pos.get("last_price") or pos.get("open_price") or 0.0)
        if px <= 0.0:
            continue
        tick = _etf_tick(qc)
        lim = _round_px(max(tick, px - SLIPPAGE_TICKS * tick), tick)
        tgt = targets.get(qc)
        if tgt is None:
            svol = (can_use // 100) * 100
        else:
            tgt_val = float(total_assets) * float(tgt["weight"])
            diff = vol * px - tgt_val
            if diff < 500.0:
                continue
            svol = min((can_use // 100) * 100, int(diff // (px * 100.0)) * 100)
        if svol >= 100:
            ord_d = {
                "code": qc,
                "name": pos.get("name") or ETF_UNIVERSE_META[qc]["name"],
                "side": "SELL",
                "shares": svol,
                "ref_price": round(px, 4),
                "limit_price": lim,
                "ma20": float((tgt or {}).get("ma20") or 0.0),
                "order_remark": _make_remark(trade_date, batch_seq, "SELL", qc, 0),
            }
            ok_ks, ks_r = _validate_kill_switch(ord_d, OMS.daily_order_count, OMS.circuit_tripped)
            if ok_ks:
                sells.append(ord_d)
            else:
                rejects.append("%s:SELL:%s" % (qc, ks_r))

    if not include_buys:
        return {"sells": sells, "buys": buys, "rejections": rejects}

    # 2. BUY 整百股资金利用率最大化（严格使用此刻真实 available_cash）
    buy_eligible = {}
    for qc, tgt in sorted(targets.items()):
        ok_s, s_r = _check_symbol_permission(qc)
        if not ok_s:
            rejects.append("%s:%s" % (qc, s_r))
            continue
        px = float(live_prices.get(qc) or tgt.get("ref_price") or 0.0)
        ok_g, g_r = _check_buy_gate(px, tgt)
        if not ok_g:
            rejects.append("%s:%s" % (qc, g_r))
            continue
        buy_eligible[qc] = (tgt, px)

    rem_cash = max(0.0, float(available_cash))
    if rem_cash >= 100.0 and float(total_assets) > 0.0 and buy_eligible:
        desired = {}
        buy_px = {}
        for qc, (tgt, px) in sorted(buy_eligible.items()):
            tick = _etf_tick(qc)
            lim = _round_px(px + SLIPPAGE_TICKS * tick, tick)
            buy_px[qc] = (px, lim)
            cur_v = int((norm_hold.get(qc) or {}).get("volume") or 0)
            tgt_v = float(total_assets) * float(tgt["weight"])
            deficit = max(0.0, tgt_v - cur_v * px)
            if deficit >= 500.0 or (cur_v == 0 and tgt_v >= 100.0 * lim):
                desired[qc] = deficit

        if desired:
            tot_def = sum(desired.values())
            lots = {}
            spent = 0.0
            for qc, df in sorted(desired.items()):
                px, lim = buy_px[qc]
                lcost = 100.0 * lim * 1.0008
                share = df if tot_def <= rem_cash else rem_cash * (df / tot_def)
                n_lot = max(0, int(share // lcost))
                if n_lot > 0 and spent + n_lot * lcost <= rem_cash + 1e-6:
                    lots[qc] = n_lot
                    spent += n_lot * lcost
                else:
                    lots[qc] = 0

            leftover = rem_cash - spent
            while True:
                best_qc = None
                best_gap = 0.0
                for qc, df in sorted(desired.items()):
                    px, lim = buy_px[qc]
                    lcost = 100.0 * lim * 1.0008
                    if lcost > leftover:
                        continue
                    alloc_v = lots.get(qc, 0) * 100.0 * lim
                    if alloc_v + lcost > float(CFG.max_single_order_yuan):
                        continue
                    if alloc_v + 0.5 * 100.0 * lim <= df + 1e-6:
                        gap = df - alloc_v
                        if gap > best_gap:
                            best_gap = gap
                            best_qc = qc
                if best_qc is None:
                    break
                _, lim = buy_px[best_qc]
                lots[best_qc] += 1
                leftover -= 100.0 * lim * 1.0008

            for qc, n_lot in sorted(lots.items()):
                if n_lot <= 0:
                    continue
                vol = n_lot * 100
                px, lim = buy_px[qc]
                tgt = buy_eligible[qc][0]
                ord_d = {
                    "code": qc,
                    "name": tgt.get("name") or ETF_UNIVERSE_META[qc]["name"],
                    "side": "BUY",
                    "shares": vol,
                    "ref_price": round(px, 4),
                    "limit_price": lim,
                    "ma20": float(tgt.get("ma20") or 0.0),
                    "entry_rule": str(tgt.get("entry_rule") or "trend_above_ma20"),
                    "order_remark": _make_remark(trade_date, batch_seq, "BUY", qc, 0),
                }
                ok_ks, ks_r = _validate_kill_switch(ord_d, OMS.daily_order_count, OMS.circuit_tripped)
                if ok_ks:
                    buys.append(ord_d)
                else:
                    rejects.append("%s:BUY:%s" % (qc, ks_r))

    return {"sells": sells, "buys": buys, "rejections": rejects}


# ======================== QMT 账户/行情/桥接通讯层 ========================

def _query_account_and_positions():
    snap = {"balance": 0.0, "available": 0.0, "total_asset": 0.0, "holdings": {}, "orders": [], "deals": []}
    if not ("get_trade_detail_data" in globals() and callable(globals()["get_trade_detail_data"])):
        return snap
    fn = globals()["get_trade_detail_data"]
    try:
        accts = fn(ACCOUNT_ID, ACCOUNT_TYPE, "ACCOUNT") or []
        if accts:
            a = accts[0]
            snap["balance"] = float(_safe_attr(a, ("m_dBalance", "m_dAvailable"), 0.0) or 0.0)
            snap["available"] = float(_safe_attr(a, ("m_dAvailable", "m_dEnableBalance"), 0.0) or 0.0)
            snap["total_asset"] = float(_safe_attr(a, ("m_dAssetBalance", "m_dAssureAsset", "m_dBalance"), 0.0) or 0.0)
    except Exception as exc:
        _log("[WARN] ACCOUNT 查询异常: %s" % exc)

    try:
        pos_rows = fn(ACCOUNT_ID, ACCOUNT_TYPE, "POSITION") or []
        for p in pos_rows:
            vol = int(_safe_attr(p, ("m_nVolume", "m_nCurrentAmount"), 0) or 0)
            if vol <= 0:
                continue
            inst = str(_safe_attr(p, ("m_strInstrumentID",), "") or "")
            exch = str(_safe_attr(p, ("m_strExchangeID",), "") or "")
            qc = _normalize_code("%s.%s" % (inst, exch) if exch else inst)
            if not qc:
                continue
            snap["holdings"][qc] = {
                "volume": vol,
                "can_use": int(_safe_attr(p, ("m_nCanUseVolume", "m_nEnableAmount"), 0) or 0),
                "open_price": float(_safe_attr(p, ("m_dOpenPrice", "m_dCostPrice"), 0.0) or 0.0),
                "last_price": float(_safe_attr(p, ("m_dLastPrice", "m_dInstrumentValue"), 0.0) or 0.0),
                "name": str(_safe_attr(p, ("m_strInstrumentName",), "") or ""),
            }
    except Exception as exc:
        _log("[WARN] POSITION 查询异常: %s" % exc)

    try:
        snap["orders"] = list(fn(ACCOUNT_ID, ACCOUNT_TYPE, "ORDER") or [])
        snap["deals"] = list(fn(ACCOUNT_ID, ACCOUNT_TYPE, "DEAL") or [])
    except Exception as exc:
        _log("[WARN] ORDER/DEAL 查询异常: %s" % exc)
    return snap


def _query_quotes(ContextInfo):
    codes = ALL_ETF_CODES + [BENCHMARK_CODE, "000001.SH"]
    close_map = {}
    ma20_map = {}
    live_prices = {}
    if ContextInfo is not None and hasattr(ContextInfo, "get_market_data_ex"):
        try:
            bars = ContextInfo.get_market_data_ex(["close"], codes, period="1d", count=40, dividend_type="front")
            if isinstance(bars, dict):
                for qc, df in bars.items():
                    cl = []
                    if hasattr(df, "to_dict"):
                        cl = [float(x) for x in list(df["close"]) if x is not None and float(x) > 0]
                    elif isinstance(df, dict) and "close" in df:
                        cl = [float(x) for x in list(df["close"]) if x is not None and float(x) > 0]
                    if cl:
                        nc = _normalize_code(qc)
                        close_map[nc] = cl
                        live_prices[nc] = float(cl[-1])
                        if len(cl) >= 20:
                            ma20_map[nc] = round(sum(cl[-20:]) / 20.0, 4)
        except Exception as exc:
            _log("[WARN] get_market_data_ex 异常: %s" % exc)

    if ContextInfo is not None and hasattr(ContextInfo, "get_full_tick"):
        try:
            ticks = ContextInfo.get_full_tick(ALL_ETF_CODES)
            if isinstance(ticks, dict):
                for qc, info in ticks.items():
                    if isinstance(info, dict):
                        lp = float(info.get("lastPrice") or info.get("close") or 0.0)
                        if lp > 0.0:
                            live_prices[_normalize_code(qc)] = lp
        except Exception as exc:
            _log("[WARN] get_full_tick 异常: %s" % exc)
    return live_prices, ma20_map, close_map


def _send_fault_alert(cooldown_key, title, body):
    now_ep = _now_dt().timestamp()
    last_ep = float(_RUNTIME["last_alert_ts"].get(cooldown_key) or 0.0)
    if now_ep - last_ep < 300.0:
        return
    _RUNTIME["last_alert_ts"][cooldown_key] = now_ep
    try:
        _http_post_direct(
            BRIDGE_STUB_URL + "/qmt/alert/fault",
            {"cooldown_key": cooldown_key, "title": title, "body": body},
            timeout_sec=5.0,
        )
        return
    except Exception:
        pass
    try:
        _http_post_direct(
            WEIXIN_BRIDGE_URL + "/send",
            {"title": title, "text": body, "source": WECHAT_SOURCE},
            timeout_sec=5.0,
        )
    except Exception as exc:
        _log("[FAULT_ALERT_FAIL] %s" % exc)


def _apply_runtime_config(rc):
    if not isinstance(rc, dict):
        return
    if "exclude_588_etf" in rc:
        CFG.exclude_588_etf = bool(rc["exclude_588_etf"])
    if rc.get("open_gate"):
        CFG.open_gate = str(rc["open_gate"]).strip().lower()
    if rc.get("panic_mirror_mode"):
        CFG.panic_mirror_mode = str(rc["panic_mirror_mode"])
    if rc.get("max_single_order_yuan"):
        CFG.max_single_order_yuan = float(rc["max_single_order_yuan"])
    if rc.get("max_daily_orders"):
        CFG.max_daily_orders = int(rc["max_daily_orders"])
    if "hard_ma20_gate" in rc:
        CFG.hard_ma20_gate = bool(rc["hard_ma20_gate"])


def _sync_bridge_state_from_host(cfg_only=False):
    global ACCOUNT_ID
    try:
        q_acct = "" if (not ACCOUNT_ID or ACCOUNT_ID == "YOUR_QMT_ACCOUNT_ID") else str(ACCOUNT_ID)
        url = BRIDGE_STUB_URL + "/qmt/state" + (("?account_id=" + q_acct) if q_acct else "")
        code, doc = _http_get_direct(url, timeout_sec=3.0)
        if code == 200 and isinstance(doc, dict) and doc.get("ok"):
            rc = doc.get("runtime_config") or {}
            resolved = str(rc.get("account_id") or doc.get("account_id") or "").strip()
            if (not ACCOUNT_ID or ACCOUNT_ID == "YOUR_QMT_ACCOUNT_ID") and resolved and resolved != "YOUR_QMT_ACCOUNT_ID":
                ACCOUNT_ID = resolved
            _apply_runtime_config(rc)
            if not cfg_only:
                _RUNTIME["lock_state"] = dict(doc.get("lock_state") or {})
                OMS.load_state(doc.get("oms_state"), _today_str())
                _RUNTIME["state_loaded_from_bridge"] = True
            return True
    except Exception as exc:
        if not cfg_only:
            _log("[BRIDGE_SYNC_WARN] 读取 :8791 状态失败（降级内存态）: %s" % exc)
    if not cfg_only:
        OMS.reset_for_new_day(_today_str())
    return False


def _push_bridge_state_to_host(include_lock=False):
    payload = {"account_id": ACCOUNT_ID, "oms_state": OMS.export_state()}
    if include_lock and _RUNTIME.get("lock_state"):
        payload["lock_state"] = _RUNTIME["lock_state"]
    try:
        _http_post_direct(BRIDGE_STUB_URL + "/qmt/state", payload, timeout_sec=3.0)
    except Exception:
        pass


def _post_order_audit(rec):
    try:
        _http_post_direct(
            BRIDGE_STUB_URL + "/qmt/order",
            {
                "trade_date": OMS.trade_date or _today_str(),
                "account_id": ACCOUNT_ID,
                "order_sys_id": rec.get("order_sys_id", ""),
                "order_remark": rec.get("active_remark", ""),
                "code": rec.get("code", ""),
                "side": rec.get("side", ""),
                "target_shares": rec.get("target_shares", 0),
                "filled_shares": rec.get("filled_shares", 0),
                "limit_price": rec.get("limit_price", 0.0),
                "retry_count": rec.get("retry_count", 0),
                "status": rec.get("status", ""),
                "last_error": rec.get("last_error", ""),
                "dry_run": (DRY_RUN or not ARM_LIVE_TRADING),
            },
            timeout_sec=3.0,
        )
    except Exception:
        pass


def _post_fill_ledger(deal_dict):
    if not deal_dict or deal_dict.get("duplicated"):
        return
    if int(deal_dict.get("shares") or 0) <= 0 or float(deal_dict.get("price") or 0.0) <= 0.0:
        return
    payload = dict(deal_dict)
    payload["account_id"] = ACCOUNT_ID
    payload["dry_run"] = (DRY_RUN or not ARM_LIVE_TRADING)
    try:
        _http_post_direct(BRIDGE_STUB_URL + "/qmt/fill", payload, timeout_sec=3.0)
    except Exception:
        pass
    if ENABLE_FILL_WECHAT_NOTIFY and (not DRY_RUN) and ARM_LIVE_TRADING:
        try:
            _http_post_direct(
                WEIXIN_BRIDGE_URL + "/send",
                {
                    "title": "【QMT·AR4.7镜像】成交通知",
                    "text": "- 账号: %s\n- %s %s %d股 @ %.4f\n- 备注: %s" % (
                        ACCOUNT_ID, deal_dict.get("side") or "-", deal_dict.get("code"),
                        int(deal_dict.get("shares") or 0), float(deal_dict.get("price") or 0.0),
                        deal_dict.get("order_remark") or "-",
                    ),
                    "source": WECHAT_SOURCE,
                },
                timeout_sec=3.0,
            )
        except Exception:
            pass


# ======================== 实盘下单与撤单安全执行 ========================

def _is_live_armed(ContextInfo):
    if DRY_RUN or (not ARM_LIVE_TRADING):
        return False
    if ContextInfo is not None and getattr(ContextInfo, "do_back_test", False):
        return False
    if not ACCOUNT_ID or ACCOUNT_ID == "YOUR_QMT_ACCOUNT_ID":
        return False
    return True


def _is_trading_window():
    dt = _now_dt()
    if dt.weekday() >= 5:
        return False
    hhmm = dt.hour * 100 + dt.minute
    return (EXECUTE_START_HHMM <= hhmm <= 1128) or (1302 <= hhmm <= 1455)


def _execute_cancel(ContextInfo, cancel_item):
    sys_id = cancel_item["order_sys_id"]
    if not _is_live_armed(ContextInfo):
        _log("[DRY_RUN_CANCEL] sys_id=%s code=%s reason=%s" % (sys_id, cancel_item["code"], cancel_item["reason"]))
        return False
    if "cancel" in globals() and callable(globals()["cancel"]):
        ret = globals()["cancel"](sys_id, ACCOUNT_ID, ACCOUNT_TYPE, ContextInfo)
        _log("[LIVE_CANCEL] sys_id=%s code=%s ret=%s reason=%s" % (sys_id, cancel_item["code"], ret, cancel_item["reason"]))
        return bool(ret)
    _log("[ERROR] QMT 内置 cancel 函数不可用，跳过撤单 sys_id=%s" % sys_id)
    return False


def _execute_passorder(ContextInfo, child_order, live_prices):
    qc = child_order["code"]
    side = child_order["side"]
    shares = int(child_order["shares"])
    lim = float(child_order["limit_price"])
    remark = child_order["order_remark"]

    # 发单前最后一毫秒再次复核 KillSwitch 与 BUY 现价门禁
    ok_ks, ks_r = _validate_kill_switch(child_order, OMS.daily_order_count, OMS.circuit_tripped)
    if not ok_ks:
        rec = OMS.records_by_remark.get(child_order["base_remark"])
        if rec:
            rec["status"] = "REJECTED"
            rec["last_error"] = ks_r
        _log("[KILL_SWITCH_BLOCK] %s %s %d股 -> %s" % (side, qc, shares, ks_r))
        return False

    if side == "BUY":
        cur_px = float((live_prices or {}).get(qc) or child_order.get("ref_price") or lim)
        ok_g, g_r = _check_buy_gate(cur_px, {"entry_rule": str(child_order.get("entry_rule") or "trend_above_ma20"), "ma20": child_order.get("ma20", 0.0), "ref_price": child_order.get("ref_price", 0.0)})
        if not ok_g:
            rec = OMS.records_by_remark.get(child_order["base_remark"])
            if rec:
                rec["status"] = "REJECTED"
                rec["last_error"] = "pre_send_" + g_r
            _log("[PRE_SEND_GATE_BLOCK] BUY %s -> %s" % (qc, g_r))
            return False

    if not _is_live_armed(ContextInfo):
        _log("[DRY_RUN_PASSORDER] %s %s(%s) %d股 @ 限价%.3f remark=%s" % (side, child_order.get("name", ""), qc, shares, lim, remark))
        return False

    if not ("passorder" in globals() and callable(globals()["passorder"])):
        _log("[ERROR] QMT 内置 passorder 不可用，拒绝发单")
        return False

    op_type = 23 if side == "BUY" else 24
    globals()["passorder"](
        op_type,
        1101,
        ACCOUNT_ID,
        qc,
        11,
        lim,
        shares,
        STRATEGY_NAME,
        2,
        remark,
        ContextInfo,
    )
    OMS.mark_submitted(child_order["base_remark"], remark, _now_dt().timestamp())
    _post_order_audit(OMS.records_by_remark[child_order["base_remark"]])
    _push_bridge_state_to_host(include_lock=False)
    _log("[LIVE_PASSORDER] %s %s(%s) %d股 @ 限价%.3f remark=%s" % (side, child_order.get("name", ""), qc, shares, lim, remark))
    return True


def run_executor_tick(ContextInfo, trigger_source="timer"):
    today_str = _today_str()
    if OMS.trade_date != today_str:
        _sync_bridge_state_from_host()

    now_ep = _now_dt().timestamp()
    snap = _query_account_and_positions()
    live_prices, _, _ = _query_quotes(ContextInfo)

    # 1. 轮询同步 ORDER / DEAL 到 OMS 状态机（与回调互补，防丢回调）
    state_dirty = False
    for o_obj in snap["orders"]:
        upd = OMS.on_order_update(o_obj)
        if upd:
            state_dirty = True
    for d_obj in snap["deals"]:
        d_res = OMS.on_deal_update(d_obj)
        if not d_res.get("duplicated") and int(d_res.get("shares") or 0) > 0:
            _post_fill_ledger(d_res)
            state_dirty = True

    # 2. 扫描 60s 超时未成单 -> 撤单并自动改价追单（最多 2 次）
    cancels = OMS.collect_timeout_cancellations(now_ep)
    for c_item in cancels:
        _execute_cancel(ContextInfo, c_item)
        state_dirty = True

    # 3. 每 SIGNAL_POLL_SEC 拉取大脑目标 + 检查 5 日轮动锁 + 注册今日意向批次
    if (now_ep - _RUNTIME["last_signal_epoch"]) >= SIGNAL_POLL_SEC or _RUNTIME["latest_signal"] is None:
        _RUNTIME["last_signal_epoch"] = now_ep
        if _RUNTIME["state_loaded_from_bridge"]:
            _sync_bridge_state_from_host(cfg_only=True)
        signal = None
        try:
            _, r_doc = _http_get_direct(AISTOCK_BASE_URL + "/api/g3/mining/ar3/radar", timeout_sec=12.0)
            p_doc = None
            try:
                _, p_doc = _http_get_direct(AISTOCK_BASE_URL + "/api/g3/mining/ar3/rebalance-plan?account_id=acct2&smooth_step=false&persist=false", timeout_sec=12.0)
            except Exception:
                p_doc = None
            signal = _extract_signal(r_doc, p_doc)
        except Exception as exc:
            _log("[WARN] :3000 不可达，启用 QMT 本地降级信号: %s" % exc)
            _send_fault_alert("aistock_3000_down", "【QMT·AR4.7镜像】策略大脑离线降级告警", "无法访问 127.0.0.1:3000 (%s)，已切换 QMT 本地降级计算。" % exc)
            signal = _local_fallback_signal(ContextInfo)

        _RUNTIME["latest_signal"] = signal
        should_rebal, eff_targets, lock_reason = _evaluate_lock(
            _RUNTIME.get("lock_state"), today_str, signal, snap["holdings"], live_prices
        )
        _RUNTIME["latest_effective_targets"] = eff_targets

        if not _is_live_armed(ContextInfo):
            eff_assets = snap["total_asset"] if snap["available"] >= 1000.0 else SIMULATE_CAPITAL_YUAN
            eff_cash = snap["available"] if snap["available"] >= 1000.0 else SIMULATE_CAPITAL_YUAN
            sim_hold = snap["holdings"] if snap["available"] >= 1000.0 else {}
            plan_res = _build_orders(eff_assets, eff_cash, sim_hold, eff_targets, live_prices, today_str, OMS.batch_seq, include_buys=True)
            dry_sig = "%s|%s|%d|%d|%s" % (lock_reason, sorted(list(eff_targets.keys())), len(plan_res["sells"]), len(plan_res["buys"]), plan_res["rejections"])
            if dry_sig != _RUNTIME["last_dryrun_sig"]:
                _RUNTIME["last_dryrun_sig"] = dry_sig
                _log("[DRY_RUN_PLAN] trigger=%s lock=%s(%s) targets=%s sells=%d buys=%d rejects=%s" % (
                    trigger_source, should_rebal, lock_reason, sorted(list(eff_targets.keys())),
                    len(plan_res["sells"]), len(plan_res["buys"]), plan_res["rejections"]
                ))
                for o in plan_res["sells"] + plan_res["buys"]:
                    _execute_passorder(ContextInfo, o, live_prices)
        elif _is_trading_window() and (not OMS.has_active_orders()) and (not OMS.circuit_tripped):
            if should_rebal and _RUNTIME["buy_wave_done_date"] != today_str:
                # 先仅规划并注册卖出（若无需卖出则立刻算买单）
                plan_sells = _build_orders(snap["total_asset"], snap["available"], snap["holdings"], eff_targets, live_prices, today_str, OMS.batch_seq, include_buys=False)
                if plan_sells["sells"] and _RUNTIME["sell_wave_started_date"] != today_str:
                    for s_ord in plan_sells["sells"]:
                        OMS.register_intent(s_ord, now_ep)
                    _RUNTIME["sell_wave_started_date"] = today_str
                    state_dirty = True
                elif not plan_sells["sells"]:
                    plan_buys = _build_orders(snap["total_asset"], snap["available"], snap["holdings"], eff_targets, live_prices, today_str, OMS.batch_seq + 1, include_buys=True)
                    for b_ord in plan_buys["buys"]:
                        OMS.register_intent(b_ord, now_ep)
                    _RUNTIME["buy_wave_done_date"] = today_str
                    OMS.batch_seq += 1
                    state_dirty = True

    # 4. 先卖后买第二阶段：若卖单已全部终态，按实盘此刻最新 m_dAvailable 现算买单（清空回现金则直接落盘完成）
    if _is_live_armed(ContextInfo) and _is_trading_window() and (not OMS.has_pending_sells()) and (not OMS.has_active_orders()):
        if _RUNTIME["sell_wave_started_date"] == today_str and _RUNTIME["buy_wave_done_date"] != today_str:
            eff_targets = _RUNTIME.get("latest_effective_targets") or {}
            if eff_targets:
                plan_buys = _build_orders(snap["total_asset"], snap["available"], snap["holdings"], eff_targets, live_prices, today_str, OMS.batch_seq + 1, include_buys=True)
                for b_ord in plan_buys["buys"]:
                    OMS.register_intent(b_ord, now_ep)
                _RUNTIME["buy_wave_done_date"] = today_str
                OMS.batch_seq += 1
                state_dirty = True
            else:
                _RUNTIME["buy_wave_done_date"] = today_str
                state_dirty = True

    # 5. 提交允许发送的 READY_TO_SUBMIT 子单
    if _is_live_armed(ContextInfo) and _is_trading_window():
        for child in OMS.next_submittable_orders(sell_first=True):
            _execute_passorder(ContextInfo, child, live_prices)
            state_dirty = True

    # 6. 实盘调仓完毕后原子续锁（含冰点清仓冷却期记录）并上报对账快照
    if _is_live_armed(ContextInfo) and _RUNTIME["buy_wave_done_date"] == today_str and (not OMS.has_active_orders()):
        if _RUNTIME["lock_renewed_date"] != today_str and _RUNTIME.get("latest_signal"):
            eff_t = _RUNTIME.get("latest_effective_targets") or {}
            prev_lock = _RUNTIME.get("lock_state") or {}
            exited_panic = (not eff_t) and (
                bool(prev_lock.get("panic_triggered"))
                or prev_lock.get("locked_mode") == "panic"
                or (str(CFG.open_gate) == "panic_only" and _RUNTIME.get("sell_wave_started_date") == today_str)
            )
            last_panic_exit = today_str if exited_panic else str(prev_lock.get("last_panic_exit_date") or "")[:10]
            _RUNTIME["lock_state"] = {
                "last_rebal_date": today_str,
                "locked_regime": "offensive" if _RUNTIME["latest_signal"].get("is_offensive") else "defensive",
                "panic_triggered": bool(_RUNTIME["latest_signal"].get("panic_triggered")),
                "locked_mode": "panic" if (_RUNTIME["latest_signal"].get("panic_triggered") and eff_t) else "normal",
                "last_panic_exit_date": last_panic_exit,
                "rebal_every_days": REBAL_EVERY_DAYS,
                "target_codes": sorted(list(eff_t.keys())),
                "updated_at": _now_str(),
            }
            _RUNTIME["lock_renewed_date"] = today_str
            _push_bridge_state_to_host(include_lock=True)
            try:
                _http_post_direct(
                    BRIDGE_STUB_URL + "/qmt/reconcile",
                    {
                        "account_id": ACCOUNT_ID,
                        "dry_run": False,
                        "balance": snap["balance"],
                        "available": snap["available"],
                        "holdings": snap["holdings"],
                        "target_codes": sorted(list(eff_t.keys())),
                    },
                    timeout_sec=3.0,
                )
            except Exception:
                pass
            state_dirty = False

    if state_dirty:
        _push_bridge_state_to_host(include_lock=False)

    # 7. 每 60s 发送一次心跳
    if (now_ep - _RUNTIME["last_hb_epoch"]) >= HEARTBEAT_SEC:
        _RUNTIME["last_hb_epoch"] = now_ep
        eff_t = _RUNTIME.get("latest_effective_targets") or {}
        hb_status = "circuit_tripped" if OMS.circuit_tripped else ("standby_cash" if (str(CFG.open_gate) != "always" and not eff_t and not snap["holdings"]) else "ok")
        try:
            _http_post_direct(
                BRIDGE_STUB_URL + "/qmt/heartbeat",
                {
                    "account_id": ACCOUNT_ID,
                    "dry_run": (not _is_live_armed(ContextInfo)),
                    "strategy_mode": "AR4.7_ETF_ONLY_MIRROR",
                    "balance": snap["balance"],
                    "available": snap["available"],
                    "holdings_count": len(snap["holdings"]),
                    "status": hb_status,
                    "detail": "trigger=%s open_gate=%s daily_orders=%d" % (trigger_source, CFG.open_gate, OMS.daily_order_count),
                },
                timeout_sec=3.0,
            )
        except Exception:
            pass


# ======================== QMT 生命周期入口与主推回调 ========================

def init(ContextInfo):
    _sync_bridge_state_from_host()
    if hasattr(ContextInfo, "set_account"):
        try:
            ContextInfo.set_account(ACCOUNT_ID)
        except Exception as exc:
            _log("set_account 提示: %s" % exc)
    if hasattr(ContextInfo, "set_universe"):
        ContextInfo.set_universe(ALL_ETF_CODES + [BENCHMARK_CODE, "000001.SH"])
    if hasattr(ContextInfo, "run_time"):
        try:
            ContextInfo.run_time("stage2_timer", "10nSecond", "2020-01-01 09:30:00", "SH")
        except Exception as exc:
            _log("run_time 注册异常: %s" % exc)
    _RUNTIME["initialized"] = True
    _log("Stage2 初始化完成: account=%s DRY_RUN=%s ARM_LIVE=%s EXCLUDE_588=%s" % (
        ACCOUNT_ID, DRY_RUN, ARM_LIVE_TRADING, CFG.exclude_588_etf
    ))


def stage2_timer(ContextInfo):
    now_ep = _now_dt().timestamp()
    if (now_ep - _RUNTIME["last_tick_epoch"]) < 8.0:
        return
    _RUNTIME["last_tick_epoch"] = now_ep
    try:
        run_executor_tick(ContextInfo, trigger_source="timer_10s")
    except Exception as exc:
        _log("[TICK_ERROR] %s: %s\n%s" % (type(exc).__name__, exc, traceback.format_exc()))
        _send_fault_alert("qmt_tick_err", "【QMT·AR4.7镜像】执行循环异常告警", "%s: %s" % (type(exc).__name__, exc))


def handlebar(ContextInfo):
    if hasattr(ContextInfo, "is_last_bar") and (not ContextInfo.is_last_bar()):
        return
    now_ep = _now_dt().timestamp()
    if (now_ep - _RUNTIME["last_tick_epoch"]) < 8.0:
        return
    _RUNTIME["last_tick_epoch"] = now_ep
    try:
        run_executor_tick(ContextInfo, trigger_source="handlebar_last_bar")
    except Exception as exc:
        _log("[HANDLEBAR_ERROR] %s: %s" % (type(exc).__name__, exc))
        _send_fault_alert("qmt_bar_err", "【QMT·AR4.7镜像】handlebar 异常告警", "%s: %s" % (type(exc).__name__, exc))


def order_callback(ContextInfo, orderInfo):
    try:
        upd = OMS.on_order_update(orderInfo)
        if upd:
            _post_order_audit(upd)
            _push_bridge_state_to_host(include_lock=False)
    except Exception as exc:
        _log("[ORDER_CB_ERR] %s" % exc)


def deal_callback(ContextInfo, dealInfo):
    try:
        d_res = OMS.on_deal_update(dealInfo)
        _post_fill_ledger(d_res)
        _push_bridge_state_to_host(include_lock=False)
    except Exception as exc:
        _log("[DEAL_CB_ERR] %s" % exc)


def orderError_callback(ContextInfo, passOrderInfo, msg):
    try:
        code = str(_safe_attr(passOrderInfo, ("orderCode", "m_strInstrumentID"), "") or "")
        remark = str(_safe_attr(passOrderInfo, ("userOrderId", "m_strRemark"), "") or "")
        _log("[BROKER_ORDER_ERROR] code=%s remark=%s msg=%s" % (code, remark, msg))
        rec = OMS._find_record(remark, "")
        if rec:
            rec["status"] = "REJECTED"
            rec["last_error"] = str(msg)
            _post_order_audit(rec)
        _RUNTIME["broker_error_streak"] += 1
        if _RUNTIME["broker_error_streak"] >= 3:
            OMS.circuit_tripped = True
        _push_bridge_state_to_host(include_lock=False)
        _send_fault_alert(
            "qmt_order_err_" + _code6(code),
            "【QMT·AR4.7镜像】柜台拒单/错单告警",
            "- 账号: %s\n- 代码: %s\n- 备注: %s\n- 错单原因: %s\n- 连续错误计数: %d" % (
                ACCOUNT_ID, code, remark, msg, _RUNTIME["broker_error_streak"]
            ),
        )
    except Exception as exc:
        _log("[ORDER_ERROR_CB_FAIL] %s" % exc)
