#coding:gbk
"""
AiStock AR4.7/AR4.8 x 国金完整版 QMT 阶段一【只读探测 + 通讯验真 + 干跑仿真】脚本
================================================================================
安全铁律（阶段一默认锁定，严禁擅自关闭）:
1. DRY_RUN = True 且 STAGE1_ALLOW_PASSORDER = False，脚本内不触发任何真实 passorder;
2. 仅运行于完整版国金 QMT 内置 Python 引擎（严禁导入 xtquant / MiniQMT 外连交易）;
3. 严禁修改 acct1 生产状态；所有文件测试均独立置于 F:/Aistock/runtime/qmt_bridge/。
"""

import datetime
import hashlib
import json
import math
import os
import sys
import traceback
import urllib.error
import urllib.request

# ======================== 顶部可调参数区 ========================
DRY_RUN = True                  # 阶段一硬锁：必须保持 True
STAGE1_ALLOW_PASSORDER = False  # 阶段一硬锁：必须保持 False（禁止任何真实下单）

ACCOUNT_ID = os.environ.get("QMT_ACCOUNT_ID", "YOUR_QMT_ACCOUNT_ID")  # 国金证券 QMT 实盘资金账号（通过环境变量 QMT_ACCOUNT_ID 配置）
ACCOUNT_TYPE = "STOCK"
BENCHMARK_CODE = "000300.SH"

AISTOCK_BASE_URL = "http://127.0.0.1:3000"
WEIXIN_BRIDGE_URL = "http://127.0.0.1:8789"
BRIDGE_DIR = r"F:\Aistock\runtime\qmt_bridge"

ENABLE_WECHAT_TEST_PING = False  # 如需验证 QMT 直连微信提醒，可临时改 True（默认 False 防打扰）
WECHAT_TEST_SOURCE = "qmt_ar47_auto"

EXCLUDE_588_ETF = False          # 若发现账号无科创板权限且券商拦截 588000.SH，改为 True 自动剔除
PANIC_MIRROR_MODE = "DEFENSIVE_ONLY"  # DEFENSIVE_ONLY 或 PANIC_30_30_40
SIMULATE_CAPITAL_YUAN = 100000.0 # 若当前实盘余额=0，同步输出按 10 万元试算的干跑买卖单预览
RUN_COOLDOWN_SEC = 55            # 定时与末根 K 线去重间隔（秒）

MAX_SINGLE_ORDER_YUAN = 120000.0
MAX_DAILY_ORDERS = 20
MAX_CHASE_PCT = 0.015
SLIPPAGE_TICKS = 2
FEE_BUFFER_RATE = 0.0008
MIN_DELTA_YUAN = 500.0
# ============================================================

ETF_WHITELIST = {
    "588000.SH": {"name": "科创50ETF", "asset_class": "cn_broad", "star_etf": True},
    "510300.SH": {"name": "沪深300ETF", "asset_class": "cn_broad", "star_etf": False},
    "510500.SH": {"name": "中证500ETF", "asset_class": "cn_broad", "star_etf": False},
    "159915.SZ": {"name": "创业板ETF", "asset_class": "cn_broad", "star_etf": False},
    "512100.SH": {"name": "中证1000ETF", "asset_class": "cn_broad", "star_etf": False},
    "512890.SH": {"name": "红利低波ETF", "asset_class": "cn_dividend", "star_etf": False},
    "510880.SH": {"name": "红利ETF", "asset_class": "cn_dividend", "star_etf": False},
    "518880.SH": {"name": "黄金ETF", "asset_class": "gold", "star_etf": False},
    "159985.SZ": {"name": "豆粕ETF", "asset_class": "commodity", "star_etf": False},
    "511260.SH": {"name": "十年国债ETF", "asset_class": "bond", "star_etf": False},
    "511090.SH": {"name": "30年国债ETF", "asset_class": "bond", "star_etf": False},
    "513180.SH": {"name": "恒生科技ETF", "asset_class": "overseas", "star_etf": False},
    "513050.SH": {"name": "中概互联ETF", "asset_class": "overseas", "star_etf": False},
    "513500.SH": {"name": "标普500ETF", "asset_class": "overseas", "star_etf": False},
    "513100.SH": {"name": "纳指ETF", "asset_class": "overseas", "star_etf": False},
}

ALL_ETF_CODES = sorted(ETF_WHITELIST.keys())
_LAST_RUN_EPOCH = 0.0
_WECHAT_PING_SENT = False


def _resolve_account_id():
    env_acc = str(os.environ.get("QMT_ACCOUNT_ID", "") or "").strip()
    if env_acc and env_acc != "YOUR_QMT_ACCOUNT_ID":
        return env_acc
    local_cfg = os.path.join(BRIDGE_DIR, "account_local.json")
    if os.path.isfile(local_cfg):
        try:
            with open(local_cfg, "rb") as fh:
                doc = json.loads(fh.read().decode("utf-8", errors="replace"))
            file_acc = str((doc or {}).get("account_id") or "").strip()
            if file_acc and file_acc != "YOUR_QMT_ACCOUNT_ID":
                return file_acc
        except Exception:
            pass
    return ACCOUNT_ID


def _now_str():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _today_str():
    return datetime.datetime.now().strftime("%Y-%m-%d")


def _log(msg):
    print("[AR47_QMT_STAGE1 %s] %s" % (_now_str(), msg))


def _norm_qmt_code(code):
    raw = str(code or "").strip().upper()
    if not raw:
        return ""
    if "." in raw:
        c6, mkt = raw.split(".", 1)
        c6 = c6.zfill(6)
        sfx = "SH" if mkt in ("SH", "SS") else ("SZ" if mkt == "SZ" else mkt)
        return c6 + "." + sfx
    c6 = raw.zfill(6)
    if c6.startswith(("5", "6", "9")):
        return c6 + ".SH"
    if c6.startswith(("0", "1", "2", "3")):
        return c6 + ".SZ"
    return c6 + ".SZ"


def _code6(code):
    raw = str(code or "").strip().upper()
    return raw.split(".", 1)[0].zfill(6) if "." in raw else raw.zfill(6)


def _check_symbol_allowed(code):
    qc = _norm_qmt_code(code)
    c6 = _code6(qc)
    if c6.startswith(("300", "301")):
        return False, "blocked_300_chinext"
    if c6.startswith(("688", "689")):
        return False, "blocked_688_star"
    if c6.startswith(("8", "4", "920")):
        return False, "blocked_bj"
    meta = ETF_WHITELIST.get(qc)
    if meta is None:
        return False, "blocked_non_etf_whitelist"
    if EXCLUDE_588_ETF and meta.get("star_etf"):
        return False, "blocked_588_star_etf"
    return True, "ok"


def _http_get_json_direct(url, timeout_sec=5.0):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, headers={"Accept": "application/json"}, method="GET")
    resp = opener.open(req, timeout=float(timeout_sec))
    try:
        body = resp.read().decode("utf-8", errors="replace")
        return resp.getcode(), json.loads(body)
    finally:
        resp.close()


def _http_post_json_direct(url, payload, timeout_sec=5.0):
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
        body = resp.read().decode("utf-8", errors="replace")
        try:
            doc = json.loads(body)
        except ValueError:
            doc = {"raw": body}
        return resp.getcode(), doc
    finally:
        resp.close()


def _probe_environment():
    _log("[PROBE_ENV] python=%s" % sys.version.replace("\n", " "))
    proxy_vars = {}
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy", "NO_PROXY"):
        v = os.environ.get(k, "")
        if v:
            proxy_vars[k] = v
    if proxy_vars:
        _log("[PROBE_PROXY_WARN] 检测到环境变量代理 %s（脚本内部已使用 ProxyHandler({}) 直连绕过）" % json.dumps(proxy_vars, ensure_ascii=False))
    else:
        _log("[PROBE_PROXY] 未检测到代理环境变量（直连清洁状态）")
    return {"python": sys.version, "proxy_vars": proxy_vars}


def _probe_file_io(probe_payload):
    """分别探测本地原子写入与回读权限（QMT 沙箱可能放行 wb 写入但拦截 rb 读取）。"""
    target_path = os.path.join(BRIDGE_DIR, "stage1_probe.json")
    write_ok = False
    read_ok = False
    write_err = ""
    read_err = ""
    try:
        if not os.path.isdir(BRIDGE_DIR):
            os.makedirs(BRIDGE_DIR)
        tmp_path = target_path + ".tmp"
        raw = json.dumps(probe_payload, ensure_ascii=False, indent=2)
        with open(tmp_path, "wb") as fh:
            fh.write(raw.encode("utf-8"))
        if hasattr(os, "replace"):
            os.replace(tmp_path, target_path)
        else:
            if os.path.exists(target_path):
                os.remove(target_path)
            os.rename(tmp_path, target_path)
        write_ok = True
        _log("[PROBE_FILE_IO_WRITE] PASS -> %s" % target_path)
    except Exception as exc:
        write_err = "%s: %s" % (type(exc).__name__, exc)
        _log("[PROBE_FILE_IO_WRITE] BLOCKED_OR_FAIL -> %s" % write_err)

    if write_ok:
        try:
            with open(target_path, "rb") as fh:
                read_back = json.loads(fh.read().decode("utf-8"))
            read_ok = True
            _log("[PROBE_FILE_IO_READ] PASS -> ts=%s" % read_back.get("updated_at"))
        except Exception as exc:
            read_err = "%s: %s" % (type(exc).__name__, exc)
            _log("[PROBE_FILE_IO_READ] BLOCKED_OR_FAIL -> %s（写入可用但回读受限，建议双向配置改走 HTTP）" % read_err)

    detail = target_path if (write_ok and read_ok) else ("write_ok=%s read_ok=%s err=%s" % (write_ok, read_ok, write_err or read_err))
    return write_ok, read_ok, detail


def _probe_http_services():
    results = {"health": None, "radar": None, "rebalance_plan": None, "weixin_health": None, "weixin_ping": None}

    for key, path in (
        ("health", "/api/health/runtime"),
        ("radar", "/api/g3/mining/ar3/radar"),
        ("rebalance_plan", "/api/g3/mining/ar3/rebalance-plan?account_id=acct2&smooth_step=false&persist=false"),
    ):
        url = AISTOCK_BASE_URL + path
        try:
            code, doc = _http_get_json_direct(url, timeout_sec=6.0)
            results[key] = doc
            if key == "health":
                _log("[PROBE_HTTP_3000] %s -> HTTP %s status=%s latest=%s" % (path, code, doc.get("status"), doc.get("latest_trade_date")))
            elif key == "radar":
                er = doc.get("etf_radar") or {}
                _log("[PROBE_HTTP_3000] /radar -> HTTP %s version=%s regime=%s is_off=%s panic=%s targets=%d" % (
                    code, doc.get("version"), doc.get("regime"), doc.get("is_offensive"),
                    er.get("panic_triggered"), len(er.get("targets") or [])
                ))
            else:
                _log("[PROBE_HTTP_3000] /rebalance-plan -> HTTP %s date=%s alloc=%d" % (
                    code, doc.get("date"), len(doc.get("target_allocation") or [])
                ))
        except Exception as exc:
            _log("[PROBE_HTTP_3000] FAIL %s -> %s: %s" % (path, type(exc).__name__, exc))

    try:
        code, doc = _http_get_json_direct(WEIXIN_BRIDGE_URL + "/health", timeout_sec=4.0)
        results["weixin_health"] = doc
        _log("[PROBE_HTTP_8789] /health -> HTTP %s ok=%s peer_ready=%s" % (code, doc.get("ok"), doc.get("peer_ready")))
    except Exception as exc:
        _log("[PROBE_HTTP_8789] FAIL /health -> %s: %s" % (type(exc).__name__, exc))

    global _WECHAT_PING_SENT
    if ENABLE_WECHAT_TEST_PING and (not _WECHAT_PING_SENT) and results.get("weixin_health"):
        try:
            code, doc = _http_post_json_direct(
                WEIXIN_BRIDGE_URL + "/send",
                {
                    "title": "【QMT·AR4.7镜像】阶段一只读自检回执",
                    "text": "- 账号: %s\n- 状态: QMT 内置脚本 HTTP 通讯探测成功（DRY_RUN=True，零下单）" % ACCOUNT_ID,
                    "source": WECHAT_TEST_SOURCE,
                },
                timeout_sec=5.0,
            )
            _WECHAT_PING_SENT = True
            results["weixin_ping"] = doc
            _log("[PROBE_WECHAT_SEND] HTTP %s resp=%s" % (code, json.dumps(doc, ensure_ascii=False)))
        except Exception as exc:
            _log("[PROBE_WECHAT_SEND] FAIL -> %s: %s" % (type(exc).__name__, exc))

    return results


def _safe_trade_detail(dtype):
    fn = globals().get("get_trade_detail_data")
    if fn is None:
        return [], "missing_get_trade_detail_data"
    try:
        rows = fn(ACCOUNT_ID, ACCOUNT_TYPE, dtype)
        return list(rows or []), "ok"
    except Exception as exc:
        return [], "%s: %s" % (type(exc).__name__, exc)


def _discover_attrs(obj):
    return [a for a in dir(obj) if a.startswith("m_")]


def _query_qmt_account_snapshot():
    acc_rows, acc_status = _safe_trade_detail("ACCOUNT")
    pos_rows, pos_status = _safe_trade_detail("POSITION")
    ord_rows, ord_status = _safe_trade_detail("ORDER")
    deal_rows, deal_status = _safe_trade_detail("DEAL")

    balance = 0.0
    available = 0.0
    total_asset = 0.0
    if acc_rows:
        a = acc_rows[0]
        balance = float(getattr(a, "m_dBalance", 0.0) or 0.0)
        available = float(getattr(a, "m_dAvailable", 0.0) or 0.0)
        total_asset = float(getattr(a, "m_dAssetBalance", 0.0) or balance)
        _log("[PROBE_QMT_ACCOUNT] status=%s count=%d balance=%.2f available=%.2f asset=%.2f m_attrs=%s" % (
            acc_status, len(acc_rows), balance, available, total_asset, ",".join(_discover_attrs(a)[:18])
        ))
    else:
        _log("[PROBE_QMT_ACCOUNT] status=%s count=0（请检查是否在模型交易模式运行且账号 %s 已登录）" % (acc_status, ACCOUNT_ID))

    holdings = {}
    for p in pos_rows:
        inst = str(getattr(p, "m_strInstrumentID", "") or "")
        exch = str(getattr(p, "m_strExchangeID", "") or "")
        qc = _norm_qmt_code(inst + ("." + exch if exch else ""))
        vol = int(getattr(p, "m_nVolume", 0) or 0)
        can_use = int(getattr(p, "m_nCanUseVolume", 0) or 0)
        open_px = float(getattr(p, "m_dOpenPrice", 0.0) or 0.0)
        mv = float(getattr(p, "m_dMarketValue", 0.0) or 0.0)
        if qc and vol > 0:
            holdings[qc] = {"volume": vol, "can_use": can_use, "open_price": open_px, "market_value": mv}
    _log("[PROBE_QMT_POSITION] status=%s holdings_count=%d keys=%s" % (pos_status, len(holdings), sorted(holdings.keys())))

    pos_mv_sum = sum([h.get("market_value", 0.0) for h in holdings.values()])
    total_asset = max(total_asset, balance, available + pos_mv_sum)

    order_attrs = _discover_attrs(ord_rows[0]) if ord_rows else []
    deal_attrs = _discover_attrs(deal_rows[0]) if deal_rows else []
    _log("[PROBE_SCHEMA_ORDER] status=%s count=%d attrs=%s" % (ord_status, len(ord_rows), ",".join(order_attrs)))
    _log("[PROBE_SCHEMA_DEAL] status=%s count=%d attrs=%s" % (deal_status, len(deal_rows), ",".join(deal_attrs)))

    return {
        "balance": balance,
        "available": available,
        "total_asset": total_asset,
        "holdings": holdings,
        "order_count": len(ord_rows),
        "deal_count": len(deal_rows),
        "order_attrs": order_attrs,
        "deal_attrs": deal_attrs,
    }


def _extract_closes(raw_val):
    if raw_val is None:
        return []
    if hasattr(raw_val, "columns") and "close" in raw_val.columns:
        return [float(x) for x in raw_val["close"].tolist() if x is not None and not math.isnan(float(x)) and float(x) > 0]
    if isinstance(raw_val, dict) and "close" in raw_val:
        return [float(x) for x in (raw_val.get("close") or []) if x is not None and float(x) > 0]
    return []


def _query_qmt_quotes_and_ma20(ContextInfo):
    closes_map = {}
    ticks = {}
    codes = ALL_ETF_CODES + [BENCHMARK_CODE, "000001.SH"]
    try:
        hist = ContextInfo.get_market_data_ex(
            ["close"],
            codes,
            period="1d",
            start_time="",
            end_time="",
            count=35,
            dividend_type="front",
            fill_data=True,
            subscribe=False,
        )
        for c in codes:
            closes_map[c] = _extract_closes((hist or {}).get(c))
    except Exception as exc:
        _log("[PROBE_QMT_QUOTE] get_market_data_ex 失败: %s" % exc)

    try:
        ticks = ContextInfo.get_full_tick(codes) or {}
    except Exception as exc:
        _log("[PROBE_QMT_QUOTE] get_full_tick 失败: %s" % exc)

    live_prices = {}
    ma20_map = {}
    for c in ALL_ETF_CODES:
        tk = ticks.get(c) or {}
        px = float(tk.get("lastPrice") or tk.get("lastClose") or 0.0)
        cs = closes_map.get(c) or []
        if px <= 0.0 and cs:
            px = cs[-1]
        if px > 0.0:
            live_prices[c] = round(px, 4)
        if len(cs) >= 20:
            ma20_map[c] = round(sum(cs[-20:]) / 20.0, 4)
    _log("[PROBE_QMT_QUOTE] 获取 live_prices=%d只 ma20=%d只" % (len(live_prices), len(ma20_map)))
    return live_prices, ma20_map, closes_map


def _build_dryrun_plan(total_assets, available_cash, holdings, targets, live_prices, trade_date):
    sells = []
    est_proceeds = 0.0
    for qc, pos in sorted((holdings or {}).items()):
        ok_sym, _ = _check_symbol_allowed(qc)
        if not ok_sym:
            continue
        can_use = int(pos.get("can_use") or 0)
        if can_use < 100 or qc in targets:
            continue
        px = float(live_prices.get(qc) or pos.get("open_price") or 0.0)
        if px <= 0.0:
            continue
        vol = (can_use // 100) * 100
        limit_px = round(max(0.001, px - SLIPPAGE_TICKS * 0.001), 3)
        amt = round(vol * limit_px * (1.0 - FEE_BUFFER_RATE), 2)
        sells.append({"code": qc, "side": "SELL", "shares": vol, "limit_price": limit_px, "est_amount": amt})
        est_proceeds += amt

    buys = []
    rejections = []
    budget = max(0.0, float(available_cash) + est_proceeds)
    eligible = {}
    for qc, tgt in sorted((targets or {}).items()):
        ok_sym, sym_r = _check_symbol_allowed(qc)
        if not ok_sym:
            rejections.append("%s:%s" % (qc, sym_r))
            continue
        px = float(live_prices.get(qc) or tgt.get("ref_price") or 0.0)
        ma20 = float(tgt.get("ma20") or 0.0)
        ref_px = float(tgt.get("ref_price") or 0.0)
        if px <= 0.0:
            rejections.append("%s:missing_px" % qc)
            continue
        if tgt.get("entry_rule") != "panic_rebound_30m" and ma20 > 0.0 and px < ma20:
            rejections.append("%s:live_px<ma20(%.4f<%.4f)" % (qc, px, ma20))
            continue
        if ref_px > 0.0 and px > ref_px * (1.0 + MAX_CHASE_PCT):
            rejections.append("%s:chase_cap(%.4f>%.4f)" % (qc, px, ref_px * (1.0 + MAX_CHASE_PCT)))
            continue
        eligible[qc] = tgt

    if budget >= 100.0 and total_assets > 0.0 and eligible:
        rem = budget
        for qc, tgt in sorted(eligible.items()):
            px = float(live_prices.get(qc) or tgt.get("ref_price") or 0.0)
            limit_px = round(px + SLIPPAGE_TICKS * 0.001, 3)
            cur_vol = int(((holdings or {}).get(qc) or {}).get("volume") or 0)
            tgt_val = total_assets * float(tgt["weight"])
            deficit = max(0.0, tgt_val - cur_vol * px)
            if deficit < MIN_DELTA_YUAN:
                continue
            alloc = min(rem, deficit)
            lot_cost = 100.0 * limit_px * (1.0 + FEE_BUFFER_RATE)
            lots = int(alloc // lot_cost)
            if lots > 0:
                vol = lots * 100
                amt = round(vol * limit_px * (1.0 + FEE_BUFFER_RATE), 2)
                if amt > MAX_SINGLE_ORDER_YUAN:
                    rejections.append("%s:exceed_max_single_yuan(%.2f)" % (qc, amt))
                    continue
                rem -= amt
                digest = hashlib.sha1(("%s:%s:B" % (trade_date, qc)).encode("utf-8")).hexdigest()[:5].upper()
                remark = "AS_%s_1_B%s_R0_%s" % (trade_date.replace("-", "")[2:], _code6(qc), digest)
                buys.append({
                    "code": qc,
                    "name": tgt.get("name") or ETF_WHITELIST.get(qc, {}).get("name", qc),
                    "side": "BUY",
                    "shares": vol,
                    "ref_price": round(px, 4),
                    "limit_price": limit_px,
                    "ma20": round(float(tgt.get("ma20") or 0.0), 4),
                    "est_amount": amt,
                    "order_remark": remark[:32],
                })

    return {"sells": sells, "buys": buys, "rejections": rejections, "budget": round(budget, 2)}


def _extract_targets(http_res, local_ma20, local_prices):
    radar = http_res.get("radar") or {}
    plan = http_res.get("rebalance_plan") or {}
    er = radar.get("etf_radar") or {}
    raw_list = plan.get("target_allocation") or er.get("targets") or []
    targets = {}
    for item in raw_list:
        qc = _norm_qmt_code(item.get("ts_code") or item.get("code") or "")
        if not qc:
            continue
        ok_sym, _ = _check_symbol_allowed(qc)
        if not ok_sym:
            continue
        w_pct = item.get("target_weight_pct")
        if w_pct is None:
            w_pct = item.get("basket_weight_pct") or item.get("account_weight_pct") or 0.0
        ma20 = float(item.get("ma20") or local_ma20.get(qc) or 0.0)
        ref_px = float(item.get("ref_price") or item.get("live_price") or item.get("close") or local_prices.get(qc) or 0.0)
        if float(w_pct) > 0:
            targets[qc] = {
                "code": qc,
                "name": str(item.get("name") or ETF_WHITELIST.get(qc, {}).get("name", qc)),
                "weight": float(w_pct) / 100.0,
                "ma20": ma20,
                "ref_price": ref_px,
                "entry_rule": str(item.get("entry_rule") or "trend_above_ma20"),
            }
    return targets


def _dryrun_passorder_guard(order_dict):
    """安全锁：阶段一任何路径都绝不会执行真实 passorder。"""
    if DRY_RUN or (not STAGE1_ALLOW_PASSORDER):
        _log("[DRY_RUN_ORDER] %s %s(%s) %d股 @ 限价%.3f (约%.2f元 | MA20=%.4f | remark=%s)" % (
            order_dict.get("side"), order_dict.get("name", ""), order_dict.get("code"),
            int(order_dict.get("shares") or 0), float(order_dict.get("limit_price") or 0.0),
            float(order_dict.get("est_amount") or 0.0), float(order_dict.get("ma20") or 0.0),
            order_dict.get("order_remark", "")
        ))
        return False
    raise RuntimeError("STAGE1_GUARD: unexpected attempt to submit real passorder")


def run_stage1_probe_and_dryrun(ContextInfo, trigger_source="manual"):
    global ACCOUNT_ID
    ACCOUNT_ID = _resolve_account_id()
    if (not DRY_RUN) or STAGE1_ALLOW_PASSORDER:
        raise RuntimeError("安全护栏触发：阶段一脚本禁止修改 DRY_RUN / STAGE1_ALLOW_PASSORDER")

    _log("=== 开始执行阶段一只读探测与干跑仿真 (trigger=%s) ===" % trigger_source)
    env_info = _probe_environment()
    http_res = _probe_http_services()
    acct_snap = _query_qmt_account_snapshot()
    live_prices, ma20_map, _ = _query_qmt_quotes_and_ma20(ContextInfo)

    targets = _extract_targets(http_res, ma20_map, live_prices)
    # 兼容本地行情回补 live_prices
    for qc, tgt in targets.items():
        if qc not in live_prices and tgt.get("ref_price", 0.0) > 0.0:
            live_prices[qc] = tgt["ref_price"]

    trade_date = _today_str()
    real_plan = _build_dryrun_plan(
        total_assets=acct_snap["total_asset"],
        available_cash=acct_snap["available"],
        holdings=acct_snap["holdings"],
        targets=targets,
        live_prices=live_prices,
        trade_date=trade_date,
    )
    for o in real_plan["sells"] + real_plan["buys"]:
        _dryrun_passorder_guard(o)
    _log("[DRY_RUN_REAL_SUMMARY] 实盘资金=%.2f 拟卖=%d 拟买=%d 门禁拦截=%s" % (
        acct_snap["available"], len(real_plan["sells"]), len(real_plan["buys"]), real_plan["rejections"]
    ))

    sim_plan = None
    if acct_snap["available"] < 1000.0 and SIMULATE_CAPITAL_YUAN > 0:
        sim_plan = _build_dryrun_plan(
            total_assets=SIMULATE_CAPITAL_YUAN,
            available_cash=SIMULATE_CAPITAL_YUAN,
            holdings={},
            targets=targets,
            live_prices=live_prices,
            trade_date=trade_date,
        )
        _log("[DRY_RUN_SIM_100K] 当前账户可用不足千元，以下为按 %.0f 元试算的模拟干跑单：" % SIMULATE_CAPITAL_YUAN)
        for o in sim_plan["buys"]:
            _dryrun_passorder_guard(o)
        if sim_plan["rejections"]:
            _log("[DRY_RUN_SIM_REJECTS] %s" % sim_plan["rejections"])

    probe_doc = {
        "schema": "qmt_stage1_probe/1",
        "updated_at": _now_str(),
        "account_id": ACCOUNT_ID,
        "dry_run": DRY_RUN,
        "trigger_source": trigger_source,
        "python": env_info["python"].split()[0],
        "http_3000_ok": bool(http_res.get("radar")),
        "http_8789_ok": bool((http_res.get("weixin_health") or {}).get("ok")),
        "account_snapshot": {
            "balance": acct_snap["balance"],
            "available": acct_snap["available"],
            "holdings_count": len(acct_snap["holdings"]),
            "order_attrs": acct_snap["order_attrs"],
            "deal_attrs": acct_snap["deal_attrs"],
        },
        "targets_count": len(targets),
        "real_plan": real_plan,
        "sim_plan": sim_plan,
    }
    file_write_ok, file_read_ok, file_io_detail = _probe_file_io(probe_doc)
    probe_doc["file_io_ok"] = file_write_ok and file_read_ok
    probe_doc["file_write_ok"] = file_write_ok
    probe_doc["file_read_ok"] = file_read_ok
    probe_doc["file_io_detail"] = file_io_detail
    _log("=== 阶段一自检结束 (http_3000=%s | http_8789=%s | file_write=%s | file_read=%s | DRY_RUN=True) ===" % (
        probe_doc["http_3000_ok"], probe_doc["http_8789_ok"], file_write_ok, file_read_ok
    ))
    return probe_doc


def init(ContextInfo):
    global ACCOUNT_ID
    ACCOUNT_ID = _resolve_account_id()
    if hasattr(ContextInfo, "set_account"):
        try:
            ContextInfo.set_account(ACCOUNT_ID)
        except Exception as exc:
            _log("set_account 提示: %s" % exc)
    if hasattr(ContextInfo, "set_universe"):
        ContextInfo.set_universe(ALL_ETF_CODES + [BENCHMARK_CODE])
    if hasattr(ContextInfo, "run_time"):
        try:
            ContextInfo.run_time("stage1_timer", "60nSecond", "2020-01-01 09:30:00", "SH")
        except Exception as exc:
            _log("run_time 注册提示: %s" % exc)
    _log("init 完成: account=%s DRY_RUN=%s EXCLUDE_588_ETF=%s" % (ACCOUNT_ID, DRY_RUN, EXCLUDE_588_ETF))


def stage1_timer(ContextInfo):
    global _LAST_RUN_EPOCH
    now_ep = datetime.datetime.now().timestamp()
    if (now_ep - _LAST_RUN_EPOCH) < RUN_COOLDOWN_SEC:
        return
    _LAST_RUN_EPOCH = now_ep
    try:
        run_stage1_probe_and_dryrun(ContextInfo, trigger_source="run_time_60s")
    except Exception as exc:
        _log("[STAGE1_ERROR] %s: %s\n%s" % (type(exc).__name__, exc, traceback.format_exc()))


def handlebar(ContextInfo):
    if hasattr(ContextInfo, "is_last_bar") and (not ContextInfo.is_last_bar()):
        return
    global _LAST_RUN_EPOCH
    now_ep = datetime.datetime.now().timestamp()
    if (now_ep - _LAST_RUN_EPOCH) < RUN_COOLDOWN_SEC:
        return
    _LAST_RUN_EPOCH = now_ep
    try:
        run_stage1_probe_and_dryrun(ContextInfo, trigger_source="handlebar_last_bar")
    except Exception as exc:
        _log("[STAGE1_ERROR] %s: %s\n%s" % (type(exc).__name__, exc, traceback.format_exc()))


def order_callback(ContextInfo, orderInfo):
    try:
        sys_id = getattr(orderInfo, "m_strOrderSysID", "")
        remark = getattr(orderInfo, "m_strRemark", "")
        inst = getattr(orderInfo, "m_strInstrumentID", "")
        _log("[CALLBACK_ORDER] sys_id=%s code=%s remark=%s attrs=%s" % (
            sys_id, inst, remark, ",".join(_discover_attrs(orderInfo)[:16])
        ))
    except Exception as exc:
        _log("[CALLBACK_ORDER_ERR] %s" % exc)


def deal_callback(ContextInfo, dealInfo):
    try:
        sys_id = getattr(dealInfo, "m_strOrderSysID", "")
        inst = getattr(dealInfo, "m_strInstrumentID", "")
        vol = getattr(dealInfo, "m_nVolume", 0)
        px = getattr(dealInfo, "m_dPrice", 0.0)
        _log("[CALLBACK_DEAL] sys_id=%s code=%s vol=%s px=%s" % (sys_id, inst, vol, px))
    except Exception as exc:
        _log("[CALLBACK_DEAL_ERR] %s" % exc)


def orderError_callback(ContextInfo, passOrderInfo, msg):
    try:
        code = getattr(passOrderInfo, "orderCode", "")
        _log("[CALLBACK_ORDER_ERR] code=%s msg=%s" % (code, msg))
    except Exception as exc:
        _log("[CALLBACK_ORDER_ERR_FAIL] %s" % exc)
