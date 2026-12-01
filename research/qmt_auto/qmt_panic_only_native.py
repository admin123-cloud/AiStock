#coding:gbk
"""
AiStock x 国金完整版 QMT 纯内置零外连「极端冰点休眠狙击」执行器 (QMT_PANIC_ONLY_NATIVE)
======================================================================================
专为国金标准 QMT v2.1.19+「实盘」模式安全约束设计：
1. 零网络/零 Socket：严禁导入 urllib / socket / http / requests，彻底杜绝 onIllegalIPFind 强停；
2. 零磁盘读盘：严禁调用任何读模式 open(..., "r*")，彻底杜绝 Foribdden FileIO 异常；
3. 仅可选单向写出：通过 QMT 沙箱放行的 open(..., "wb") + os.replace 单向写入心跳与持仓快照；
4. 策略纪律（方式 2 · panic_only）：
   - 平时 100% 空仓现金待命（standby_cash），不主动开仓吃震荡磨损；
   - 仅当 T-1 沪深300宽度 <= 18.0% 且次日盘中 10:30~14:30 创业板指(399006.SZ)+中证1000(000852.SH)
     30m 双收阳且均涨 >= +0.80% 时，等权买入 159915.SZ(50%) + 512100.SH(50%)；
   - 持仓触发 -6% 硬止损 / +12% 止盈 / 满 5 个交易日 / 实时宽度 >= 38% 自动清仓回现金，并执行 2 日冷却；
   - 全程受双锁(DRY_RUN / ARM_LIVE_TRADING)、白名单限 159915/512100、60s 撤单追单(最多2次)及 3 次错单熔断保护。
"""

import datetime
import hashlib
import json
import math
import os
import traceback

# ======================== 顶部安全与实盘参数区 ========================
DRY_RUN = True                   # 安全第一关：仓库默认 True；部署到 QMT 实盘副本时改 False
ARM_LIVE_TRADING = False         # 安全第二关：必须与 DRY_RUN=False 同时成立且非回测才发实单
STRATEGY_NAME = "QMT_PANIC_ONLY_NATIVE"

ACCOUNT_ID = os.environ.get("QMT_ACCOUNT_ID", "YOUR_QMT_ACCOUNT_ID")
ACCOUNT_TYPE = "STOCK"
BENCHMARK_CODE = "000300.SH"

HEARTBEAT_FILE = r"F:\Aistock\runtime\qmt_bridge\qmt_heartbeat.json"
SNAPSHOT_FILE = r"F:\Aistock\runtime\qmt_bridge\qmt_native_snapshot.json"

PANIC_TARGET_CODES = ("159915.SZ", "512100.SH")
ETF_NAMES = {
    "159915.SZ": "创业板ETF",
    "512100.SH": "中证1000ETF",
}
INDEX_CYB = "399006.SZ"
INDEX_ZZ1000 = "000852.SH"
INDEX_SH = "000001.SH"

PANIC_BREADTH_THRESHOLD_PCT = 18.0
PANIC_REVERSAL_MIN_PCT = 0.80
PANIC_STOP_LOSS_PCT = -0.06
PANIC_TAKE_PROFIT_PCT = 0.12
PANIC_MAX_HOLD_DAYS = 5
PANIC_BREADTH_EXIT_PCT = 38.0
PANIC_COOLDOWN_DAYS = 2

MAX_SINGLE_ORDER_YUAN = 120000.0
MAX_DAILY_ORDERS = 20
MAX_CHASE_PCT = 0.015
SLIPPAGE_TICKS = 2
CANCEL_TIMEOUT_SEC = 60.0
MAX_CHASE_RETRIES = 2
CHASE_TICKS = 2

ENTRY_START_HHMM = 1030          # 冰点 30m 确认窗口起点（10:30）
ENTRY_END_HHMM = 1450            # 冰点 30m 确认窗口终点（14:50）
EXECUTE_START_HHMM = 932         # 盘中保护退出/撤单起始时间（09:32）
EXECUTE_END_HHMM = 1455
LOOP_TICK_SEC = 10.0
EVAL_POLL_SEC = 30.0
HEARTBEAT_SEC = 60.0

_RUNTIME = {
    "initialized": False,
    "last_tick_epoch": 0.0,
    "last_eval_epoch": 0.0,
    "last_hb_epoch": 0.0,
    "t1_breadth_pct": None,
    "t1_breadth_date": "",
    "cur_breadth_pct": None,
    "breadth_members": [],
    "panic_entry_date": "",
    "panic_last_count_date": "",
    "panic_hold_days": 0,
    "last_panic_exit_date": "",
    "sell_wave_done_date": "",
    "buy_wave_done_date": "",
    "last_dryrun_sig": "",
}


def _now_dt():
    return datetime.datetime.now()


def _now_str():
    return _now_dt().strftime("%Y-%m-%d %H:%M:%S")


def _today_str():
    return _now_dt().strftime("%Y-%m-%d")


def _today_ymd():
    return _now_dt().strftime("%Y%m%d")


def _log(msg):
    print("[QMT_PANIC_NATIVE %s] %s" % (_now_str(), msg))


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


def _round_px(px, tick=0.001):
    t = float(tick) if float(tick) > 0 else 0.001
    return round(round(float(px) / t) * t, 3)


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


def _resolve_account_id(ContextInfo=None):
    global ACCOUNT_ID
    try:
        bound = globals().get("account")
        if bound and str(bound).strip() and str(bound).strip() != "YOUR_QMT_ACCOUNT_ID":
            ACCOUNT_ID = str(bound).strip()
            return ACCOUNT_ID
    except Exception:
        pass
    if ContextInfo is not None and hasattr(ContextInfo, "account_id"):
        try:
            cid = str(getattr(ContextInfo, "account_id") or "").strip()
            if cid and cid != "YOUR_QMT_ACCOUNT_ID":
                ACCOUNT_ID = cid
                return ACCOUNT_ID
        except Exception:
            pass
    return str(ACCOUNT_ID).strip()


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
    return ("QN_%s_%s_%s%s_R%d_%s" % (ymd[2:], str(batch_seq), s, c6, int(retry_idx), digest))[:32]


def _safe_write_json_out(path_str, payload):
    """QMT 仅允许 wb 写出、禁用 r 回读；任何异常静默吞下绝不中断策略主循环。"""
    try:
        parent = os.path.dirname(path_str)
        if parent and (not os.path.isdir(parent)):
            os.makedirs(parent)
        tmp = path_str + ".tmp"
        raw = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        with open(tmp, "wb") as fh:
            fh.write(raw.encode("utf-8"))
        if hasattr(os, "replace"):
            os.replace(tmp, path_str)
        else:
            if os.path.exists(path_str):
                os.remove(path_str)
            os.rename(tmp, path_str)
        return True
    except Exception:
        return False


# ======================== 权限校验与纯内存 OMS 状态机 ========================

def _check_symbol_permission(code):
    qc = _normalize_code(code)
    if qc not in PANIC_TARGET_CODES:
        return False, "blocked_not_in_panic_etf_whitelist:" + qc
    return True, "ok_panic_etf"


def _validate_kill_switch(order, daily_order_count, circuit_tripped):
    if circuit_tripped:
        return False, "kill_switch_circuit_tripped"
    if int(daily_order_count) >= int(MAX_DAILY_ORDERS):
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
    if shares * px < 100.0:
        return False, "kill_switch_below_min_yuan"
    if shares * px > float(MAX_SINGLE_ORDER_YUAN):
        return False, "kill_switch_single_order_cap"
    return True, "ok"


class NativeOmsExecutor(object):
    def __init__(self):
        self.trade_date = ""
        self.batch_seq = 1
        self.daily_order_count = 0
        self.circuit_tripped = False
        self.error_streak = 0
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
            self.error_streak = 0
            self.records_by_remark = {}
            self.sysid_to_remark = {}
            self.superseded_sysids = set()
            self.seen_trade_ids = set()
            _RUNTIME["sell_wave_done_date"] = ""
            _RUNTIME["buy_wave_done_date"] = ""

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
        rec = self.records_by_remark[base_remark]
        rec["active_remark"] = active_remark
        rec["status"] = "SUBMITTED"
        rec["submitted_at"] = float(now_ts)
        self.daily_order_count += 1
        return rec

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
        if sys_id and sys_id in self.superseded_sysids:
            return None
        rec = self._find_record(remark, sys_id)
        if rec is None:
            return None
        if remark and remark != rec["active_remark"]:
            return None
        if sys_id:
            rec["order_sys_id"] = sys_id
            self.sysid_to_remark[sys_id] = rec["base_remark"]

        st = int(_safe_attr(order_obj, ("m_nOrderStatus", "order_status", "status"), -1) or -1)
        b_vol = int(_safe_attr(order_obj, ("m_nBusinessVol", "m_nTradedVolume", "traded_volume"), 0) or 0)
        if b_vol > rec["filled_shares"]:
            rec["filled_shares"] = min(rec["target_shares"], b_vol)
            rec["remaining_shares"] = max(0, rec["target_shares"] - rec["filled_shares"])

        if st == 56 or rec["remaining_shares"] == 0:
            rec["status"] = "FILLED"
            rec["remaining_shares"] = 0
            self.error_streak = 0
        elif st in (57, 58, 59):
            rec["status"] = "REJECTED"
            rec["last_error"] = str(_safe_attr(order_obj, ("m_strCancelInfo", "error_msg"), "broker_rejected") or "broker_rejected")
        elif st in (53, 54, 55):
            if rec["filled_shares"] >= rec["target_shares"] or rec["remaining_shares"] < 100:
                rec["status"] = "FILLED"
            elif rec["retry_count"] < int(MAX_CHASE_RETRIES):
                if rec["order_sys_id"]:
                    self.superseded_sysids.add(rec["order_sys_id"])
                rec["retry_count"] += 1
                delta = CHASE_TICKS * 0.001
                new_px = _round_px(rec["limit_price"] + delta if rec["side"] == "BUY" else max(0.001, rec["limit_price"] - delta))
                if rec["side"] == "BUY" and rec["ref_price"] > 0.0 and new_px > rec["ref_price"] * (1.0 + float(MAX_CHASE_PCT)):
                    rec["status"] = "EXHAUSTED"
                    rec["last_error"] = "chase_cap_exceeded(%.3f)" % new_px
                else:
                    rec["limit_price"] = new_px
                    rec["active_remark"] = _make_remark(self.trade_date, self.batch_seq, rec["side"], rec["code"], rec["retry_count"])
                    rec["order_sys_id"] = ""
                    rec["status"] = "READY_TO_SUBMIT"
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
        if trade_id:
            if trade_id in self.seen_trade_ids:
                return {"duplicated": True}
            self.seen_trade_ids.add(trade_id)
        rec = self._find_record(remark, sys_id)
        if rec and deal_vol > 0 and deal_px > 0:
            new_amt = rec["fill_amount"] + deal_vol * deal_px
            new_vol = min(rec["target_shares"], rec["filled_shares"] + deal_vol)
            if new_vol > 0:
                rec["filled_shares"] = new_vol
                rec["remaining_shares"] = max(0, rec["target_shares"] - new_vol)
                rec["fill_amount"] = round(new_amt, 2)
                rec["avg_fill_price"] = round(new_amt / float(new_vol), 4)
            rec["status"] = "FILLED" if rec["remaining_shares"] == 0 else "PARTIAL_FILLED"
        return {"duplicated": False, "code": _normalize_code(_safe_attr(deal_obj, ("m_strInstrumentID", "code"), "")), "shares": deal_vol, "price": deal_px}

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
            to_cancel.append({"base_remark": base_remark, "order_sys_id": rec["order_sys_id"], "code": rec["code"]})
        return to_cancel


OMS = NativeOmsExecutor()


# ======================== QMT 原生行情与宽度自算 ========================

def _to_float_list(seq):
    out = []
    if seq is None:
        return out
    for v in seq:
        try:
            f = float(v)
            if not math.isnan(f) and not math.isinf(f) and f > 0.0:
                out.append(f)
        except Exception:
            continue
    return out


def _compute_t1_and_live_breadth(ContextInfo, today_ymd):
    """计算沪深300成分股昨日收盘(T-1)宽度与盘中实时宽度（零文件读、零外网）。"""
    members = _RUNTIME.get("breadth_members") or []
    if not members and ContextInfo is not None and hasattr(ContextInfo, "get_stock_list_in_sector"):
        try:
            raw_m = ContextInfo.get_stock_list_in_sector("沪深300") or []
            members = [str(x).strip() for x in raw_m if str(x).strip()]
            _RUNTIME["breadth_members"] = members
        except Exception:
            members = []
    if len(members) < 50 or ContextInfo is None or (not hasattr(ContextInfo, "get_market_data_ex")):
        return None, None

    try:
        md = ContextInfo.get_market_data_ex(
            ["close"],
            stock_code=members,
            period="1d",
            count=25,
            dividend_type="front",
            fill_data=True,
            subscribe=False,
        ) or {}
    except Exception:
        return None, None

    t1_above = 0
    t1_valid = 0
    cur_above = 0
    cur_valid = 0
    for code in members:
        df = md.get(code)
        if df is None or len(df) < 20:
            continue
        try:
            if hasattr(df, "columns") and "close" in df.columns:
                closes_raw = list(df["close"].values)
                idx_vals = [str(ix).replace("-", "")[:8] for ix in getattr(df, "index", [])]
            elif isinstance(df, dict) and "close" in df:
                closes_raw = list(df["close"])
                idx_vals = []
            else:
                continue
        except Exception:
            continue

        vals = _to_float_list(closes_raw)
        if len(vals) >= 20:
            cur_valid += 1
            if vals[-1] > (sum(vals[-20:]) / 20.0):
                cur_above += 1

        # 严格分离 T-1 已完成日线：若末尾 K 线已是今日，剥离今日盘中 bar
        t1_vals = vals[:-1] if (idx_vals and len(idx_vals) == len(closes_raw) and idx_vals[-1] >= today_ymd) else vals
        if len(t1_vals) >= 20:
            t1_valid += 1
            if t1_vals[-1] > (sum(t1_vals[-20:]) / 20.0):
                t1_above += 1

    t1_pct = round(100.0 * t1_above / float(t1_valid), 2) if t1_valid >= 50 else None
    cur_pct = round(100.0 * cur_above / float(cur_valid), 2) if cur_valid >= 50 else None
    return t1_pct, cur_pct


def _check_panic_30m_reversal(ContextInfo):
    """检查创业板指(399006.SZ) + 中证1000(000852.SH) 30m K线双收阳且均涨 >= +0.80%。"""
    pair = (INDEX_CYB, INDEX_ZZ1000)
    bar_ok = False
    try:
        if ContextInfo is not None and hasattr(ContextInfo, "get_market_data_ex"):
            md30 = ContextInfo.get_market_data_ex(
                ["open", "close"],
                stock_code=list(pair),
                period="30m",
                count=5,
                dividend_type="none",
                fill_data=False,
                subscribe=False,
            ) or {}
            both_yang = True
            for c in pair:
                df = md30.get(c)
                if df is None or len(df) < 1:
                    both_yang = False
                    break
                if hasattr(df, "columns") and "open" in df.columns and "close" in df.columns:
                    o_v = float(df["open"].values[-1])
                    c_v = float(df["close"].values[-1])
                elif isinstance(df, dict):
                    o_v = float(df["open"][-1])
                    c_v = float(df["close"][-1])
                else:
                    both_yang = False
                    break
                if not (c_v > o_v and o_v > 0.0):
                    both_yang = False
                    break
            bar_ok = both_yang
    except Exception:
        bar_ok = False

    ticks = {}
    try:
        if ContextInfo is not None and hasattr(ContextInfo, "get_full_tick"):
            ticks = ContextInfo.get_full_tick(list(pair)) or {}
    except Exception:
        ticks = {}

    chgs = []
    for c in pair:
        tk = ticks.get(c)
        if isinstance(tk, dict):
            try:
                lp = float(tk.get("lastPrice", 0.0) or 0.0)
                lc = float(tk.get("lastClose", 0.0) or 0.0)
                if lp > 0.0 and lc > 0.0:
                    chgs.append((lp / lc - 1.0) * 100.0)
            except Exception:
                pass
    if len(chgs) < 2:
        return False, 0.0, bar_ok
    avg_chg = round((chgs[0] + chgs[1]) / 2.0, 2)
    return bool(bar_ok and avg_chg >= float(PANIC_REVERSAL_MIN_PCT)), avg_chg, bar_ok


def _query_etf_prices(ContextInfo):
    live_prices = {}
    ticks = {}
    try:
        if ContextInfo is not None and hasattr(ContextInfo, "get_full_tick"):
            ticks = ContextInfo.get_full_tick(list(PANIC_TARGET_CODES)) or {}
    except Exception:
        ticks = {}
    for qc in PANIC_TARGET_CODES:
        px = 0.0
        tk = ticks.get(qc)
        if isinstance(tk, dict):
            for k in ("lastPrice", "lastClose"):
                v = float(tk.get(k, 0.0) or 0.0)
                if v > 0.0 and (not math.isnan(v)):
                    px = v
                    break
        if px <= 0.0 and ContextInfo is not None and hasattr(ContextInfo, "get_market_data_ex"):
            try:
                md = ContextInfo.get_market_data_ex(["close"], stock_code=[qc], period="1d", count=5, dividend_type="front", fill_data=True, subscribe=False) or {}
                df = md.get(qc)
                if df is not None and len(df) > 0:
                    vals = _to_float_list(df["close"].values if hasattr(df, "columns") else df["close"])
                    if vals:
                        px = float(vals[-1])
            except Exception:
                pass
        if px > 0.0:
            live_prices[qc] = px
    return live_prices


def _query_account_and_positions(account_id):
    snap = {"balance": 0.0, "available": 0.0, "total_asset": 0.0, "holdings": {}, "orders": [], "deals": []}
    if not ("get_trade_detail_data" in globals() and callable(globals()["get_trade_detail_data"])):
        return snap
    fn = globals()["get_trade_detail_data"]
    try:
        accts = fn(account_id, ACCOUNT_TYPE, "ACCOUNT") or []
        if accts:
            a = accts[0]
            snap["balance"] = float(_safe_attr(a, ("m_dBalance", "m_dAvailable"), 0.0) or 0.0)
            snap["available"] = float(_safe_attr(a, ("m_dAvailable", "m_dEnableBalance"), 0.0) or 0.0)
            snap["total_asset"] = float(_safe_attr(a, ("m_dAssetBalance", "m_dAssureAsset", "m_dBalance"), 0.0) or 0.0)
    except Exception as exc:
        _log("[WARN] ACCOUNT 查询异常: %s" % exc)
    try:
        for p in (fn(account_id, ACCOUNT_TYPE, "POSITION") or []):
            inst = str(_safe_attr(p, ("m_strInstrumentID", "code"), "") or "")
            exch = str(_safe_attr(p, ("m_strExchangeID",), "") or "")
            qc = _normalize_code(inst + ("." + exch if (exch and "." not in inst) else ""))
            vol = int(_safe_attr(p, ("m_nVolume", "m_nTotalAmount"), 0) or 0)
            if qc in PANIC_TARGET_CODES and vol > 0:
                snap["holdings"][qc] = {
                    "volume": vol,
                    "can_use": int(_safe_attr(p, ("m_nCanUseVolume", "m_nEnableAmount"), 0) or 0),
                    "open_price": float(_safe_attr(p, ("m_dOpenPrice", "m_dCostPrice"), 0.0) or 0.0),
                    "last_price": float(_safe_attr(p, ("m_dLastPrice", "m_dSettlementPrice"), 0.0) or 0.0),
                    "market_value": float(_safe_attr(p, ("m_dMarketValue",), 0.0) or 0.0),
                }
    except Exception as exc:
        _log("[WARN] POSITION 查询异常: %s" % exc)
    try:
        snap["orders"] = list(fn(account_id, ACCOUNT_TYPE, "ORDER") or [])
    except Exception:
        pass
    try:
        snap["deals"] = list(fn(account_id, ACCOUNT_TYPE, "DEAL") or [])
    except Exception:
        pass
    snap["total_asset"] = max(snap["total_asset"], snap["balance"], snap["available"] + sum([h.get("market_value", 0.0) for h in snap["holdings"].values()]))
    return snap


# ======================== 决策状态机（纯冰点） ========================

def _evaluate_panic_state_machine(today_str, hhmm, snap, live_prices, t1_breadth, cur_breadth, panic_30m_ok, avg_chg):
    holdings = snap["holdings"]
    held_codes = [c for c, pos in holdings.items() if int(pos.get("volume") or 0) >= 100]

    # 1. 已有冰点持仓：盯 -6% 止损 / +12% 止盈 / 满 5 个交易日 / 实时宽度 >= 38%
    if held_codes:
        if not _RUNTIME["panic_entry_date"]:
            # 重启恢复场景：若全为今日新买(can_use==0)记为第0日，否则保守记为已持有至少1日
            all_t0 = all([int(holdings[c].get("can_use") or 0) < 100 for c in held_codes])
            _RUNTIME["panic_entry_date"] = today_str
            _RUNTIME["panic_last_count_date"] = today_str
            _RUNTIME["panic_hold_days"] = 0 if all_t0 else 1
        elif _RUNTIME["panic_last_count_date"] != today_str:
            _RUNTIME["panic_hold_days"] += 1
            _RUNTIME["panic_last_count_date"] = today_str

        hold_days = int(_RUNTIME["panic_hold_days"])
        cost_sum = 0.0
        mkt_sum = 0.0
        for c in held_codes:
            pos = holdings[c]
            vol = int(pos.get("volume") or 0)
            op = float(pos.get("open_price") or 0.0)
            px = float(live_prices.get(c) or pos.get("last_price") or 0.0)
            if op > 0.0 and px > 0.0:
                cost_sum += vol * op
                mkt_sum += vol * px
        pnl = ((mkt_sum / cost_sum) - 1.0) if cost_sum > 0.0 else None

        can_sell_any = any([int(holdings[c].get("can_use") or 0) >= 100 for c in held_codes])
        exit_reason = ""
        if pnl is not None and pnl <= PANIC_STOP_LOSS_PCT and hold_days >= 1:
            exit_reason = "panic_hard_stop(%.2f%%)" % (pnl * 100.0)
        elif pnl is not None and pnl >= PANIC_TAKE_PROFIT_PCT and hold_days >= 1:
            exit_reason = "panic_take_profit(%.2f%%)" % (pnl * 100.0)
        elif hold_days >= int(PANIC_MAX_HOLD_DAYS):
            exit_reason = "panic_max_hold_%dd" % hold_days
        elif cur_breadth is not None and float(cur_breadth) >= float(PANIC_BREADTH_EXIT_PCT) and hold_days >= 1:
            exit_reason = "panic_breadth_recovery(%.1f%%)" % float(cur_breadth)

        if exit_reason and can_sell_any:
            return "EXIT_TO_CASH", {}, exit_reason
        return "HOLD_PANIC", {c: {"weight": 0.50} for c in held_codes}, "holding_day_%d_of_%d" % (hold_days, PANIC_MAX_HOLD_DAYS)

    # 2. 空仓待命状态：清零在途战役字段并校验冷却期 + 冰点双创 30m 信号
    if _RUNTIME["panic_entry_date"]:
        _RUNTIME["last_panic_exit_date"] = today_str
        _RUNTIME["panic_entry_date"] = ""
        _RUNTIME["panic_last_count_date"] = ""
        _RUNTIME["panic_hold_days"] = 0

    last_exit = str(_RUNTIME.get("last_panic_exit_date") or "")[:10]
    if last_exit and _count_weekdays(last_exit, today_str) < int(PANIC_COOLDOWN_DAYS):
        return "STANDBY_CASH", {}, "cooldown_lock_after_%s" % last_exit

    if t1_breadth is None:
        return "STANDBY_CASH", {}, "waiting_t1_breadth"
    if float(t1_breadth) > float(PANIC_BREADTH_THRESHOLD_PCT):
        return "STANDBY_CASH", {}, "t1_breadth_%.1f_gt_%.1f_standby" % (float(t1_breadth), float(PANIC_BREADTH_THRESHOLD_PCT))

    # T-1 宽度 <= 18% 进入冰点戒备，仅在 10:30~14:50 检查 30m 双阳均涨 >= +0.80%
    if not (ENTRY_START_HHMM <= hhmm <= ENTRY_END_HHMM):
        return "STANDBY_CASH", {}, "panic_alert_outside_1030_1450(t1=%.1f%%)" % float(t1_breadth)
    if not panic_30m_ok:
        return "STANDBY_CASH", {}, "panic_alert_waiting_30m_confirm(t1=%.1f%%,chg=%+.2f%%)" % (float(t1_breadth), float(avg_chg))

    return "ENTER_PANIC", {c: {"weight": 0.50} for c in PANIC_TARGET_CODES}, "panic_confirmed(t1=%.1f%%,chg=%+.2f%%)" % (float(t1_breadth), float(avg_chg))


def _build_orders(action, total_assets, available_cash, holdings, targets, live_prices, trade_date, batch_seq):
    sells = []
    buys = []
    if action == "EXIT_TO_CASH":
        for qc, pos in sorted(holdings.items()):
            can_use = int(pos.get("can_use") or 0)
            svol = (can_use // 100) * 100
            px = float(live_prices.get(qc) or pos.get("last_price") or 0.0)
            if svol >= 100 and px > 0.0:
                lim = _round_px(max(0.001, px - SLIPPAGE_TICKS * 0.001))
                ord_d = {
                    "code": qc,
                    "name": ETF_NAMES.get(qc, qc),
                    "side": "SELL",
                    "shares": svol,
                    "ref_price": round(px, 4),
                    "limit_price": lim,
                    "order_remark": _make_remark(trade_date, batch_seq, "SELL", qc, 0),
                }
                if _validate_kill_switch(ord_d, OMS.daily_order_count, OMS.circuit_tripped)[0]:
                    sells.append(ord_d)
        return {"sells": sells, "buys": buys}

    if action == "ENTER_PANIC" and float(available_cash) >= 500.0 and targets:
        rem_cash = float(available_cash)
        buy_px = {}
        desired = {}
        for qc in PANIC_TARGET_CODES:
            if qc not in targets:
                continue
            px = float(live_prices.get(qc) or 0.0)
            if px <= 0.0:
                continue
            lim = _round_px(px + SLIPPAGE_TICKS * 0.001)
            buy_px[qc] = (px, lim)
            cur_v = int((holdings.get(qc) or {}).get("volume") or 0)
            tgt_v = float(total_assets) * float(targets[qc]["weight"])
            df = max(0.0, tgt_v - cur_v * px)
            if df >= 100.0 * lim:
                desired[qc] = df

        if desired:
            tot_def = sum(desired.values())
            lots = {}
            spent = 0.0
            for qc, df in sorted(desired.items()):
                _, lim = buy_px[qc]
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
                    _, lim = buy_px[qc]
                    lcost = 100.0 * lim * 1.0008
                    if lcost > leftover:
                        continue
                    alloc_v = lots.get(qc, 0) * 100.0 * lim
                    if alloc_v + lcost > float(MAX_SINGLE_ORDER_YUAN):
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
                px, lim = buy_px[qc]
                ord_d = {
                    "code": qc,
                    "name": ETF_NAMES.get(qc, qc),
                    "side": "BUY",
                    "shares": n_lot * 100,
                    "ref_price": round(px, 4),
                    "limit_price": lim,
                    "order_remark": _make_remark(trade_date, batch_seq, "BUY", qc, 0),
                }
                if _validate_kill_switch(ord_d, OMS.daily_order_count, OMS.circuit_tripped)[0]:
                    buys.append(ord_d)
    return {"sells": sells, "buys": buys}


# ======================== 实盘下单与撤单执行 ========================

def _is_live_armed(ContextInfo, account_id):
    if DRY_RUN or (not ARM_LIVE_TRADING):
        return False
    if ContextInfo is not None and getattr(ContextInfo, "do_back_test", False):
        return False
    if (not account_id) or account_id == "YOUR_QMT_ACCOUNT_ID":
        return False
    return True


def _is_trading_window():
    dt = _now_dt()
    if dt.weekday() >= 5:
        return False
    hhmm = dt.hour * 100 + dt.minute
    return (EXECUTE_START_HHMM <= hhmm <= 1128) or (1302 <= hhmm <= EXECUTE_END_HHMM)


def _execute_cancel(ContextInfo, account_id, c_item):
    if not _is_live_armed(ContextInfo, account_id):
        _log("[DRY_RUN_CANCEL] sys_id=%s code=%s" % (c_item["order_sys_id"], c_item["code"]))
        return False
    if "cancel" in globals() and callable(globals()["cancel"]):
        ret = globals()["cancel"](c_item["order_sys_id"], account_id, ACCOUNT_TYPE, ContextInfo)
        _log("[LIVE_CANCEL] sys_id=%s code=%s ret=%s" % (c_item["order_sys_id"], c_item["code"], ret))
        return bool(ret)
    return False


def _execute_passorder(ContextInfo, account_id, child):
    if not _validate_kill_switch(child, OMS.daily_order_count, OMS.circuit_tripped)[0]:
        return False
    if not _is_live_armed(ContextInfo, account_id):
        _log("[DRY_RUN_PASSORDER] %s %s(%s) %d股 @ %.3f remark=%s" % (child["side"], child["name"], child["code"], child["shares"], child["limit_price"], child["order_remark"]))
        return False
    if not ("passorder" in globals() and callable(globals()["passorder"])):
        _log("[ERROR] QMT 内置 passorder 不可用")
        return False
    op_type = 23 if child["side"] == "BUY" else 24
    globals()["passorder"](
        op_type, 1101, account_id, child["code"], 11, float(child["limit_price"]),
        int(child["shares"]), STRATEGY_NAME, 2, child["order_remark"], ContextInfo,
    )
    OMS.mark_submitted(child["base_remark"], child["order_remark"], _now_dt().timestamp())
    _log("[LIVE_PASSORDER] %s %s(%s) %d股 @ %.3f remark=%s" % (child["side"], child["name"], child["code"], child["shares"], child["limit_price"], child["order_remark"]))
    return True


def run_native_tick(ContextInfo, trigger_source="timer"):
    account_id = _resolve_account_id(ContextInfo)
    today_str = _today_str()
    today_ymd = _today_ymd()
    if OMS.trade_date != today_str:
        OMS.reset_for_new_day(today_str)

    now_ep = _now_dt().timestamp()
    hhmm = _now_dt().hour * 100 + _now_dt().minute
    snap = _query_account_and_positions(account_id)
    live_prices = _query_etf_prices(ContextInfo)

    for o_obj in snap["orders"]:
        OMS.on_order_update(o_obj)
    for d_obj in snap["deals"]:
        OMS.on_deal_update(d_obj)

    for c_item in OMS.collect_timeout_cancellations(now_ep):
        _execute_cancel(ContextInfo, account_id, c_item)

    if (now_ep - _RUNTIME["last_eval_epoch"]) >= EVAL_POLL_SEC or _RUNTIME["cur_breadth_pct"] is None:
        _RUNTIME["last_eval_epoch"] = now_ep
        t1_b, cur_b = _compute_t1_and_live_breadth(ContextInfo, today_ymd)
        if t1_b is not None:
            _RUNTIME["t1_breadth_pct"] = t1_b
            _RUNTIME["t1_breadth_date"] = today_str
        if cur_b is not None:
            _RUNTIME["cur_breadth_pct"] = cur_b
        p30_ok, avg_chg, _ = _check_panic_30m_reversal(ContextInfo)

        action, targets, reason = _evaluate_panic_state_machine(
            today_str, hhmm, snap, live_prices,
            _RUNTIME.get("t1_breadth_pct"), _RUNTIME.get("cur_breadth_pct"), p30_ok, avg_chg,
        )

        if not _is_live_armed(ContextInfo, account_id):
            sig = "%s|%s|%s" % (action, sorted(list(targets.keys())), reason)
            if sig != _RUNTIME["last_dryrun_sig"]:
                _RUNTIME["last_dryrun_sig"] = sig
                plan = _build_orders(action, snap["total_asset"], snap["available"], snap["holdings"], targets, live_prices, today_str, OMS.batch_seq)
                _log("[DRY_RUN_EVAL] trigger=%s action=%s reason=%s sells=%d buys=%d" % (trigger_source, action, reason, len(plan["sells"]), len(plan["buys"])))
        elif _is_trading_window() and (not OMS.has_active_orders()) and (not OMS.circuit_tripped):
            if action == "EXIT_TO_CASH" and _RUNTIME["sell_wave_done_date"] != today_str:
                plan = _build_orders("EXIT_TO_CASH", snap["total_asset"], snap["available"], snap["holdings"], {}, live_prices, today_str, OMS.batch_seq)
                for s_ord in plan["sells"]:
                    OMS.register_intent(s_ord, now_ep)
                if plan["sells"]:
                    _RUNTIME["sell_wave_done_date"] = today_str
                    _RUNTIME["last_panic_exit_date"] = today_str
                    OMS.batch_seq += 1
            elif action == "ENTER_PANIC" and _RUNTIME["buy_wave_done_date"] != today_str:
                plan = _build_orders("ENTER_PANIC", snap["total_asset"], snap["available"], snap["holdings"], targets, live_prices, today_str, OMS.batch_seq)
                for b_ord in plan["buys"]:
                    OMS.register_intent(b_ord, now_ep)
                if plan["buys"]:
                    _RUNTIME["buy_wave_done_date"] = today_str
                    _RUNTIME["panic_entry_date"] = today_str
                    _RUNTIME["panic_last_count_date"] = today_str
                    _RUNTIME["panic_hold_days"] = 0
                    OMS.batch_seq += 1

        if (now_ep - _RUNTIME["last_hb_epoch"]) >= HEARTBEAT_SEC:
            _RUNTIME["last_hb_epoch"] = now_ep
            hb_status = "circuit_tripped" if OMS.circuit_tripped else ("holding_panic" if snap["holdings"] else "standby_cash")
            detail_txt = "open_gate=panic_only native_zero_socket t1_breadth=%s cur_breadth=%s reason=%s daily_orders=%d" % (
                _RUNTIME.get("t1_breadth_pct"), _RUNTIME.get("cur_breadth_pct"), reason, OMS.daily_order_count
            )
            _safe_write_json_out(HEARTBEAT_FILE, {
                "updated_at": _now_str(),
                "updated_at_epoch": now_ep,
                "account_id": account_id,
                "dry_run": (not _is_live_armed(ContextInfo, account_id)),
                "strategy_mode": STRATEGY_NAME,
                "balance": snap["balance"],
                "available": snap["available"],
                "holdings_count": len(snap["holdings"]),
                "status": hb_status,
                "detail": detail_txt,
            })
            _safe_write_json_out(SNAPSHOT_FILE, {
                "updated_at": _now_str(),
                "account_id": account_id,
                "dry_run": (not _is_live_armed(ContextInfo, account_id)),
                "t1_breadth_pct": _RUNTIME.get("t1_breadth_pct"),
                "cur_breadth_pct": _RUNTIME.get("cur_breadth_pct"),
                "action": action,
                "reason": reason,
                "holdings": snap["holdings"],
                "oms_orders": dict(OMS.records_by_remark),
            })

    if _is_live_armed(ContextInfo, account_id) and _is_trading_window():
        for child in OMS.next_submittable_orders(sell_first=True):
            _execute_passorder(ContextInfo, account_id, child)


# ======================== QMT 生命周期入口与主推回调 ========================

def init(ContextInfo):
    acct = _resolve_account_id(ContextInfo)
    if hasattr(ContextInfo, "set_account"):
        try:
            ContextInfo.set_account(acct)
        except Exception:
            pass
    if hasattr(ContextInfo, "set_universe"):
        ContextInfo.set_universe(list(PANIC_TARGET_CODES) + [BENCHMARK_CODE, INDEX_SH, INDEX_CYB, INDEX_ZZ1000])
    if hasattr(ContextInfo, "run_time"):
        try:
            ContextInfo.run_time("panic_timer", "10nSecond", "2020-01-01 09:30:00", "SH")
        except Exception as exc:
            _log("run_time 注册异常: %s" % exc)
    _RUNTIME["initialized"] = True
    _log("PureNative 初始化完成: account=%s DRY_RUN=%s ARM_LIVE=%s (零网络/零读盘)" % (acct, DRY_RUN, ARM_LIVE_TRADING))


def panic_timer(ContextInfo):
    now_ep = _now_dt().timestamp()
    if (now_ep - _RUNTIME["last_tick_epoch"]) < (LOOP_TICK_SEC * 0.8):
        return
    _RUNTIME["last_tick_epoch"] = now_ep
    try:
        run_native_tick(ContextInfo, trigger_source="timer_10s")
    except Exception as exc:
        _log("[TIMER_ERROR] %s: %s\n%s" % (type(exc).__name__, exc, traceback.format_exc()))


def handlebar(ContextInfo):
    if hasattr(ContextInfo, "is_last_bar") and (not ContextInfo.is_last_bar()):
        return
    try:
        run_native_tick(ContextInfo, trigger_source="handlebar_last_bar")
    except Exception as exc:
        _log("[HANDLEBAR_ERROR] %s: %s" % (type(exc).__name__, exc))


def order_callback(ContextInfo, orderInfo):
    try:
        OMS.on_order_update(orderInfo)
    except Exception as exc:
        _log("[ORDER_CB_FAIL] %s" % exc)


def deal_callback(ContextInfo, dealInfo):
    try:
        OMS.on_deal_update(dealInfo)
    except Exception as exc:
        _log("[DEAL_CB_FAIL] %s" % exc)


def orderError_callback(ContextInfo, orderArgs, errMsg):
    try:
        OMS.error_streak += 1
        _log("[ORDER_ERROR #%d] err=%s args=%s" % (OMS.error_streak, errMsg, orderArgs))
        if OMS.error_streak >= 3:
            OMS.circuit_tripped = True
            _log("[CIRCUIT_BREAKER] 连续 3 次错单触发熔断停止报单")
    except Exception as exc:
        _log("[ORDER_ERROR_CB_FAIL] %s" % exc)
