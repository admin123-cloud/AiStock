# -*- coding: utf-8 -*-
"""AR5.0 Phase 0 独立研究数据仓构建器（2013-01-01 ~ 2026-11-27，严格隔离生产表）。

核心职责：
1. 绝不写入任何 ClickHouse 生产表，仅只读 ClickHouse 现有 2018~2026 数据，并从公开权威源
   （东方财富数据中心 + 腾讯前复权日K）补齐 2013~2018 历史数据，合并输出高洁净度 Parquet 至
   `F:\\Aistock\\storage\\artifacts\\ar50_research\\data\\`；
2. 4 大核心数据资产：
   - `etf_daily_2013_2026.parquet`：16 只事前无偏跨资产 ETF（含 2013 上市的 511010 国债与 159920 恒生）
   - `financial_disclosure_2013_2026.parquet`：全市场 2013~2026 正式季报 + 业绩快报（严格 notice_date > report_date）
   - `earnings_forecast_2013_2026.parquet`：全市场 2013~2026 业绩预告（归母净利润）
   - `dividend_events_2013_2026.parquet`：全市场 2013~2026 实施分配除权除息事件
3. 输出 `data_audit_report_2013_2026.json` 完整数据体检与零泄露审计单。
"""
from __future__ import annotations

import concurrent.futures
import io
import json
import os
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pandas as pd
import pyarrow.parquet as pq

os.environ["NO_PROXY"] = "*"
BJ_TZ = timezone(timedelta(hours=8))

AR50_ROOT = Path(r"F:\Aistock\storage\artifacts\ar50_research")
DATA_DIR = AR50_ROOT / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)

OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

# 事前无偏跨资产核心 ETF 池（16 只，含 2013 年已上市的 511010.SH 国债与 159920.SZ 恒生）
AR50_UNBIASED_ETFS: list[dict[str, str]] = [
    # A股宽基
    {"code": "510300.SH", "tx": "sh510300", "name": "沪深300ETF", "asset_class": "cn_broad"},
    {"code": "510500.SH", "tx": "sh510500", "name": "中证500ETF", "asset_class": "cn_broad"},
    {"code": "159915.SZ", "tx": "sz159915", "name": "创业板ETF", "asset_class": "cn_broad"},
    {"code": "512100.SH", "tx": "sh512100", "name": "中证1000ETF", "asset_class": "cn_broad"},
    {"code": "588000.SH", "tx": "sh588000", "name": "科创50ETF", "asset_class": "cn_broad"},
    # A股红利
    {"code": "510880.SH", "tx": "sh510880", "name": "红利ETF", "asset_class": "cn_dividend"},
    {"code": "512890.SH", "tx": "sh512890", "name": "红利低波ETF", "asset_class": "cn_dividend"},
    # 黄金与商品
    {"code": "518880.SH", "tx": "sh518880", "name": "黄金ETF", "asset_class": "gold"},
    {"code": "159985.SZ", "tx": "sz159985", "name": "豆粕ETF", "asset_class": "commodity"},
    # 全球/跨境权益
    {"code": "513100.SH", "tx": "sh513100", "name": "纳指ETF", "asset_class": "overseas"},
    {"code": "513500.SH", "tx": "sh513500", "name": "标普500ETF", "asset_class": "overseas"},
    {"code": "159920.SZ", "tx": "sz159920", "name": "恒生ETF", "asset_class": "overseas"},
    {"code": "513050.SH", "tx": "sh513050", "name": "中概互联ETF", "asset_class": "overseas"},
    {"code": "513180.SH", "tx": "sh513180", "name": "恒生科技ETF", "asset_class": "overseas"},
    # 利率债避险（2013 起 511010 真实可交易，2017 起 511260 自然加入，2023 起 511090 自然加入）
    {"code": "511010.SH", "tx": "sh511010", "name": "国债ETF", "asset_class": "bond"},
    {"code": "511260.SH", "tx": "sh511260", "name": "十年国债ETF", "asset_class": "bond"},
    {"code": "511090.SH", "tx": "sh511090", "name": "30年国债ETF", "asset_class": "bond"},
]

BACKFILL_REPORT_DATES = [
    f"{yr}-{md}"
    for yr in range(2012, 2020)
    for md in ("03-31", "06-30", "09-30", "12-31")
    if not (yr == 2012 and md in ("03-31", "06-30"))
]


def _ch_query_df(sql: str, timeout: int = 60) -> pd.DataFrame:
    host = (os.environ.get("AISTOCK_CLICKHOUSE_HOST") or "127.0.0.1").strip()
    port = (os.environ.get("AISTOCK_CLICKHOUSE_PORT") or "8123").strip()
    req = urllib.request.Request(f"http://{host}:{port}/", data=(sql.strip() + "\nFORMAT Parquet").encode("utf-8"), method="POST")
    with OPENER.open(req, timeout=timeout) as resp:
        raw = resp.read()
    return pq.read_table(io.BytesIO(raw)).to_pandas() if raw else pd.DataFrame()


def _to_float_or_none(v: Any) -> float | None:
    if v is None or v == "" or v == "-":
        return None
    try:
        x = float(v)
        return None if x != x else x
    except Exception:
        return None


def _clean_date(v: Any) -> str | None:
    if not v:
        return None
    s = str(v).strip()[:10]
    return s if (len(s) == 10 and s[4] == "-" and s[7] == "-") else None


def _normalize_code(secucode: Any, raw_code: Any) -> str | None:
    s = str(secucode or "").strip().upper()
    if len(s) == 9 and s[6] == "." and s[7:] in ("SH", "SZ", "BJ"):
        return s
    c = str(raw_code or "").strip()
    if len(c) == 6 and c.isdigit():
        if c.startswith(("6", "9")):
            return f"{c}.SH"
        if c.startswith(("0", "3", "2")):
            return f"{c}.SZ"
        if c.startswith(("4", "8")):
            return f"{c}.BJ"
    return None


def _quarter_num(report_date: str) -> int:
    return {"03-31": 1, "06-30": 2, "09-30": 3, "12-31": 4}.get(report_date[5:10], 0)


def _fetch_em_page(report_name: str, columns: str, filter_str: str, page: int, page_size: int = 500) -> dict[str, Any]:
    params = urllib.parse.urlencode({
        "reportName": report_name,
        "columns": columns,
        "pageNumber": page,
        "pageSize": page_size,
        "sortColumns": "SECURITY_CODE",
        "sortTypes": "1",
        "filter": filter_str,
    })
    url = f"https://datacenter-web.eastmoney.com/api/data/v1/get?{params}"
    for attempt in range(4):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with OPENER.open(req, timeout=25) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception:
            if attempt == 3:
                raise
            time.sleep(0.6 * (attempt + 1))
    return {}


def _fetch_em_all(report_name: str, columns: str, filter_str: str, page_size: int = 500) -> list[dict[str, Any]]:
    first = _fetch_em_page(report_name, columns, filter_str, 1, page_size)
    res = first.get("result") or {}
    rows = list(res.get("data") or [])
    pages = int(res.get("pages") or 1)
    if pages <= 1:
        return rows

    def _one(p: int) -> list[dict[str, Any]]:
        d = _fetch_em_page(report_name, columns, filter_str, p, page_size)
        return list((d.get("result") or {}).get("data") or [])

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
        for batch in ex.map(_one, range(2, pages + 1)):
            rows.extend(batch)
    return rows


def build_etf_daily_2013_2026() -> dict[str, Any]:
    """拉取 17 只事前无偏跨资产 ETF 2013-01-01 ~ 2026-11-27 东方财富后复权日线（fqt=2，天然因果且零近零畸变）。"""
    t0 = time.time()

    def _fetch_one_etf(meta: dict[str, str]) -> list[dict[str, Any]]:
        code = meta["code"]
        code6 = code[:6]
        secid = f"1.{code6}" if code.endswith(".SH") else f"0.{code6}"
        url = (
            "https://push2his.eastmoney.com/api/qt/stock/kline/get"
            f"?secid={secid}&fields1=f1,f2,f3,f4,f5,f6&fields2=f51,f52,f53,f54,f55,f56,f57,f58,f59"
            "&klt=101&fqt=2&beg=20130101&end=20261127"
        )
        klines: list[str] = []
        for attempt in range(4):
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
                with OPENER.open(req, timeout=25) as r:
                    d = json.loads(r.read().decode("utf-8"))
                klines = list(((d.get("data") or {}).get("klines")) or [])
                if klines:
                    break
            except Exception:
                if attempt == 3:
                    raise
                time.sleep(0.5 * (attempt + 1))

        out: list[dict[str, Any]] = []
        for line in klines:
            parts = str(line).split(",")
            if len(parts) < 6:
                continue
            dt = parts[0][:10]
            if dt < "2013-01-01" or dt > "2026-11-27":
                continue
            o, c, h, l, vol = float(parts[1]), float(parts[2]), float(parts[3]), float(parts[4]), float(parts[5])
            if c <= 0 or o <= 0:
                continue
            out.append({
                "code": code,
                "name": meta["name"],
                "asset_class": meta["asset_class"],
                "trade_date": dt,
                "open": o,
                "close": c,
                "high": h,
                "low": l,
                "volume": vol,
            })
        return out

    all_rows: list[dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
        for rows in ex.map(_fetch_one_etf, AR50_UNBIASED_ETFS):
            all_rows.extend(rows)

    df = pd.DataFrame(all_rows).sort_values(["code", "trade_date"]).reset_index(drop=True)
    # 强断言校验 510880.SH 红利ETF 在 2013~2016 无减法前复权近零畸变（单日涨跌幅绝对值 < 12%）
    g_hl = df[(df["code"] == "510880.SH") & (df["trade_date"] <= "2016-12-31")].copy()
    max_hl_r1 = float(g_hl["close"].pct_change().abs().max()) if len(g_hl) > 5 else 0.0
    assert max_hl_r1 < 0.12, f"510880.SH 2013~2016 复权畸变断言失败: max|r1|={max_hl_r1:.4f}"

    out_path = DATA_DIR / "etf_daily_2013_2026.parquet"
    df.to_parquet(out_path, index=False)

    summary = {}
    for code, g in df.groupby("code"):
        summary[str(code)] = {
            "name": str(g["name"].iloc[0]),
            "asset_class": str(g["asset_class"].iloc[0]),
            "start": str(g["trade_date"].min()),
            "end": str(g["trade_date"].max()),
            "days": int(len(g)),
            "max_abs_r1_pct": round(float(g["close"].pct_change().abs().max() or 0.0) * 100.0, 2),
        }
    print(f"[1/4 ETF] 后复权(fqt=2)完成 {len(df):,} 行 ({len(summary)} 只 ETF, 510880 max|r1|={max_hl_r1*100:.2f}%, {time.time()-t0:.1f}s) -> {out_path}", flush=True)
    return {"rows": int(len(df)), "adj_mode": "eastmoney_fqt2_hfq", "etfs": summary, "elapsed_sec": round(time.time() - t0, 1)}


def build_financial_disclosure_2013_2026() -> dict[str, Any]:
    """补齐 2012Q3~2019Q4 东方财富 PIT 正式季报与业绩快报，并与 ClickHouse 现有数据合并去重。"""
    t0 = time.time()
    cols_off = (
        "SECUCODE,SECURITY_CODE,SECURITY_NAME_ABBR,SECURITY_TYPE_CODE,REPORTDATE,NOTICE_DATE,"
        "TOTAL_OPERATE_INCOME,YSTZ,PARENT_NETPROFIT,SJLTZ,YSHZ,SJLHZ,"
        "WEIGHTAVG_ROE,XSMLL,BASIC_EPS,DEDUCT_BASIC_EPS"
    )
    cols_exp = (
        "SECUCODE,SECURITY_CODE,SECURITY_NAME_ABBR,SECURITY_TYPE_CODE,REPORT_DATE,NOTICE_DATE,"
        "TOTAL_OPERATE_INCOME,YSTZ,PARENT_NETPROFIT,JLRTBZCL,DJDYSHZ,DJDJLHZ,WEIGHTAVG_ROE,BASIC_EPS"
    )
    rows_new: list[dict[str, Any]] = []
    skipped_bad = 0

    for rdate in BACKFILL_REPORT_DATES:
        flt = f'(REPORTDATE=\'{rdate}\')(SECURITY_TYPE_CODE in ("058001001","058001008"))'
        raw = _fetch_em_all("RPT_LICO_FN_CPD", cols_off, flt, page_size=500)
        c_ok = 0
        for row in raw:
            code = _normalize_code(row.get("SECUCODE"), row.get("SECURITY_CODE"))
            rd = _clean_date(row.get("REPORTDATE"))
            nd = _clean_date(row.get("NOTICE_DATE"))
            if not code or not rd or not nd or nd <= rd:
                skipped_bad += 1
                continue
            rows_new.append({
                "code": code,
                "name": str(row.get("SECURITY_NAME_ABBR") or "").strip(),
                "report_date": rd,
                "notice_date": nd,
                "source_type": "official",
                "report_quarter": _quarter_num(rd),
                "revenue": _to_float_or_none(row.get("TOTAL_OPERATE_INCOME")),
                "revenue_yoy_pct": _to_float_or_none(row.get("YSTZ")),
                "net_profit": _to_float_or_none(row.get("PARENT_NETPROFIT")),
                "net_profit_yoy_pct": _to_float_or_none(row.get("SJLTZ")),
                "revenue_qoq_pct": _to_float_or_none(row.get("YSHZ")),
                "net_profit_qoq_pct": _to_float_or_none(row.get("SJLHZ")),
                "roe_pct": _to_float_or_none(row.get("WEIGHTAVG_ROE")),
                "gross_margin_pct": _to_float_or_none(row.get("XSMLL")),
                "basic_eps": _to_float_or_none(row.get("BASIC_EPS")),
                "deduct_eps": _to_float_or_none(row.get("DEDUCT_BASIC_EPS")),
            })
            c_ok += 1

        flt_e = f'(REPORT_DATE=\'{rdate}\')(SECURITY_TYPE_CODE in ("058001001","058001008"))'
        raw_e = _fetch_em_all("RPT_FCI_PERFORMANCEE", cols_exp, flt_e, page_size=500)
        e_ok = 0
        for row in raw_e:
            code = _normalize_code(row.get("SECUCODE"), row.get("SECURITY_CODE"))
            rd = _clean_date(row.get("REPORT_DATE"))
            nd = _clean_date(row.get("NOTICE_DATE"))
            if not code or not rd or not nd or nd <= rd:
                skipped_bad += 1
                continue
            rows_new.append({
                "code": code,
                "name": str(row.get("SECURITY_NAME_ABBR") or "").strip(),
                "report_date": rd,
                "notice_date": nd,
                "source_type": "express",
                "report_quarter": _quarter_num(rd),
                "revenue": _to_float_or_none(row.get("TOTAL_OPERATE_INCOME")),
                "revenue_yoy_pct": _to_float_or_none(row.get("YSTZ")),
                "net_profit": _to_float_or_none(row.get("PARENT_NETPROFIT")),
                "net_profit_yoy_pct": _to_float_or_none(row.get("JLRTBZCL")),
                "revenue_qoq_pct": _to_float_or_none(row.get("DJDYSHZ")),
                "net_profit_qoq_pct": _to_float_or_none(row.get("DJDJLHZ")),
                "roe_pct": _to_float_or_none(row.get("WEIGHTAVG_ROE")),
                "gross_margin_pct": None,
                "basic_eps": _to_float_or_none(row.get("BASIC_EPS")),
                "deduct_eps": None,
            })
            e_ok += 1
        print(f"  [fin] {rdate}: official={c_ok}, express={e_ok}", flush=True)

    ch_df = _ch_query_df(
        """
        SELECT code, name, toString(report_date) AS report_date, toString(notice_date) AS notice_date,
               source_type, report_quarter, revenue, revenue_yoy_pct, net_profit, net_profit_yoy_pct,
               revenue_qoq_pct, net_profit_qoq_pct, roe_pct, gross_margin_pct, basic_eps, deduct_eps
        FROM stock.stock_financial_disclosure FINAL
        WHERE notice_date > report_date
        """
    )
    df_new = pd.DataFrame(rows_new)
    merged = pd.concat([df_new, ch_df], ignore_index=True)
    merged = merged[merged["notice_date"] > merged["report_date"]].copy()
    merged = merged.drop_duplicates(subset=["code", "report_date", "notice_date", "source_type"], keep="last")
    merged = merged.sort_values(["code", "notice_date", "report_date"]).reset_index(drop=True)

    out_path = DATA_DIR / "financial_disclosure_2013_2026.parquet"
    merged.to_parquet(out_path, index=False)
    by_yr = merged.groupby(merged["notice_date"].str.slice(0, 4))["code"].nunique().to_dict()
    print(f"[2/4 FIN] 完成 {len(merged):,} 行 (skipped_bad={skipped_bad}, {time.time()-t0:.1f}s) -> {out_path}", flush=True)
    return {
        "rows": int(len(merged)),
        "unique_codes": int(merged["code"].nunique()),
        "min_notice_date": str(merged["notice_date"].min()),
        "max_notice_date": str(merged["notice_date"].max()),
        "pit_violations": int((merged["notice_date"] <= merged["report_date"]).sum()),
        "unique_codes_by_notice_year": {str(k): int(v) for k, v in sorted(by_yr.items())},
        "elapsed_sec": round(time.time() - t0, 1),
    }


def build_earnings_forecast_2013_2026() -> dict[str, Any]:
    """补齐 2012Q3~2019Q4 归母净利润业绩预告并与 ClickHouse 现有数据合并去重。"""
    t0 = time.time()
    cols = (
        "SECUCODE,SECURITY_CODE,SECURITY_NAME_ABBR,SECURITY_TYPE_CODE,REPORT_DATE,NOTICE_DATE,"
        "PREDICT_FINANCE_CODE,PREDICT_TYPE,PREDICT_AMT_LOWER,PREDICT_AMT_UPPER,"
        "ADD_AMP_LOWER,ADD_AMP_UPPER,PREYEAR_SAME_PERIOD"
    )
    rows_new: list[dict[str, Any]] = []
    for rdate in BACKFILL_REPORT_DATES:
        flt = f'(REPORT_DATE=\'{rdate}\')(PREDICT_FINANCE_CODE="004")(SECURITY_TYPE_CODE in ("058001001","058001008"))'
        raw = _fetch_em_all("RPT_PUBLIC_OP_NEWPREDICT", cols, flt, page_size=500)
        for row in raw:
            code = _normalize_code(row.get("SECUCODE"), row.get("SECURITY_CODE"))
            rd = _clean_date(row.get("REPORT_DATE"))
            nd = _clean_date(row.get("NOTICE_DATE"))
            if not code or not rd or not nd:
                continue
            lo = _to_float_or_none(row.get("ADD_AMP_LOWER"))
            hi = _to_float_or_none(row.get("ADD_AMP_UPPER"))
            mid = (lo + hi) / 2.0 if (lo is not None and hi is not None) else (lo if lo is not None else hi)
            rows_new.append({
                "code": code,
                "name": str(row.get("SECURITY_NAME_ABBR") or "").strip(),
                "report_date": rd,
                "notice_date": nd,
                "predict_type": str(row.get("PREDICT_TYPE") or "").strip(),
                "profit_lower": _to_float_or_none(row.get("PREDICT_AMT_LOWER")),
                "profit_upper": _to_float_or_none(row.get("PREDICT_AMT_UPPER")),
                "yoy_lower_pct": lo,
                "yoy_upper_pct": hi,
                "yoy_mid_pct": mid,
                "preyear_profit": _to_float_or_none(row.get("PREYEAR_SAME_PERIOD")),
            })

    ch_df = _ch_query_df(
        """
        SELECT code, name, toString(report_date) AS report_date, toString(notice_date) AS notice_date,
               predict_type, profit_lower, profit_upper, yoy_lower_pct, yoy_upper_pct, yoy_mid_pct, preyear_profit
        FROM stock.stock_earnings_forecast FINAL
        """
    )
    merged = pd.concat([pd.DataFrame(rows_new), ch_df], ignore_index=True)
    merged = merged.drop_duplicates(subset=["code", "report_date", "notice_date"], keep="last")
    merged = merged.sort_values(["code", "notice_date", "report_date"]).reset_index(drop=True)

    out_path = DATA_DIR / "earnings_forecast_2013_2026.parquet"
    merged.to_parquet(out_path, index=False)
    by_yr = merged.groupby(merged["notice_date"].str.slice(0, 4))["code"].count().to_dict()
    print(f"[3/4 FC]  完成 {len(merged):,} 行 ({time.time()-t0:.1f}s) -> {out_path}", flush=True)
    return {
        "rows": int(len(merged)),
        "unique_codes": int(merged["code"].nunique()),
        "min_notice_date": str(merged["notice_date"].min()),
        "max_notice_date": str(merged["notice_date"].max()),
        "rows_by_notice_year": {str(k): int(v) for k, v in sorted(by_yr.items())},
        "elapsed_sec": round(time.time() - t0, 1),
    }


def build_dividend_events_2013_2026() -> dict[str, Any]:
    """补齐 2013~2019 实施分配除权除息分红送转事件并与 ClickHouse 现有数据合并去重。"""
    t0 = time.time()
    cols = "SECUCODE,SECURITY_CODE,EX_DIVIDEND_DATE,BONUS_IT_RATIO,PRETAX_BONUS_RMB,REPORT_DATE,ASSIGN_PROGRESS"
    rows_new: list[dict[str, Any]] = []
    for yr in range(2013, 2020):
        flt = f'(EX_DIVIDEND_DATE>=\'{yr}-01-01\')(EX_DIVIDEND_DATE<=\'{yr}-12-31\')(ASSIGN_PROGRESS="实施分配")'
        raw = _fetch_em_all("RPT_SHAREBONUS_DET", cols, flt, page_size=500)
        c_ok = 0
        for row in raw:
            code = _normalize_code(row.get("SECUCODE"), row.get("SECURITY_CODE"))
            exd = _clean_date(row.get("EX_DIVIDEND_DATE"))
            rd = _clean_date(row.get("REPORT_DATE")) or exd
            if not code or not exd or not rd:
                continue
            b10 = _to_float_or_none(row.get("BONUS_IT_RATIO")) or 0.0
            c10 = _to_float_or_none(row.get("PRETAX_BONUS_RMB")) or 0.0
            if b10 == 0.0 and c10 == 0.0:
                continue
            rows_new.append({
                "code": code,
                "ex_dividend_date": exd,
                "bonus_per_10": float(b10),
                "cash_per_10": float(c10),
                "report_date": rd,
            })
            c_ok += 1
        print(f"  [div] {yr}: {c_ok} rows", flush=True)

    ch_df = _ch_query_df(
        """
        SELECT code, toString(ex_dividend_date) AS ex_dividend_date, bonus_per_10, cash_per_10, toString(report_date) AS report_date
        FROM stock.stock_dividend_events FINAL
        """
    )
    merged = pd.concat([pd.DataFrame(rows_new), ch_df], ignore_index=True)
    merged = merged.drop_duplicates(subset=["code", "ex_dividend_date", "report_date"], keep="last")
    merged = merged.sort_values(["code", "ex_dividend_date"]).reset_index(drop=True)

    out_path = DATA_DIR / "dividend_events_2013_2026.parquet"
    merged.to_parquet(out_path, index=False)
    by_yr = merged.groupby(merged["ex_dividend_date"].str.slice(0, 4))["code"].count().to_dict()
    print(f"[4/4 DIV] 完成 {len(merged):,} 行 ({time.time()-t0:.1f}s) -> {out_path}", flush=True)
    return {
        "rows": int(len(merged)),
        "unique_codes": int(merged["code"].nunique()),
        "min_ex_date": str(merged["ex_dividend_date"].min()),
        "max_ex_date": str(merged["ex_dividend_date"].max()),
        "rows_by_ex_year": {str(k): int(v) for k, v in sorted(by_yr.items())},
        "elapsed_sec": round(time.time() - t0, 1),
    }


def audit_kline_universe_and_coverage(fin_path: Path) -> dict[str, Any]:
    """核验 2013~2026 日线全市场退市股保留情况及 PIT 财报历史覆盖率。"""
    kd = _ch_query_df(
        """
        SELECT toString(toYear(trade_date)) AS yr, uniqExact(code) AS codes, count() AS rows
        FROM stock.kline_daily
        WHERE trade_date >= '2013-01-01' AND trade_date <= '2026-11-27'
        GROUP BY yr ORDER BY yr
        """
    )
    delisted = _ch_query_df(
        """
        SELECT count() AS cnt FROM (
            SELECT DISTINCT code FROM stock.kline_daily WHERE trade_date >= '2014-01-01' AND trade_date <= '2019-12-31'
            EXCEPT
            SELECT DISTINCT code FROM stock.kline_daily WHERE trade_date >= '2026-01-01'
        )
        """
    )
    fin = pd.read_parquet(fin_path, columns=["code", "notice_date"])
    fin_codes_14_19 = set(fin[(fin["notice_date"] >= "2013-01-01") & (fin["notice_date"] <= "2019-12-31")]["code"])
    kd_codes_14_19 = set(
        _ch_query_df(
            "SELECT DISTINCT code FROM stock.kline_daily WHERE trade_date >= '2014-01-01' AND trade_date <= '2019-12-31' AND (startsWith(code,'0') OR startsWith(code,'3') OR startsWith(code,'6'))"
        )["code"]
    )
    cov_14_19 = round(len(kd_codes_14_19 & fin_codes_14_19) / max(1, len(kd_codes_14_19)) * 100.0, 2)
    return {
        "kline_by_year": {str(r.yr): {"codes": int(r.codes), "rows": int(r.rows)} for r in kd.itertuples(index=False)},
        "delisted_codes_in_2014_2019_absent_in_2026": int(delisted["cnt"].iloc[0]),
        "fin_coverage_on_2014_2019_ashares_pct": cov_14_19,
        "ashare_codes_2014_2019": int(len(kd_codes_14_19)),
        "ashare_codes_with_fin_2014_2019": int(len(kd_codes_14_19 & fin_codes_14_19)),
    }


def main() -> int:
    import sys
    t_all = time.time()
    if "--only-etf" in sys.argv:
        print("=== AR5.0 Phase 0 仅重建 17 只 ETF 后复权(fqt=2)数据 ===", flush=True)
        r_etf = build_etf_daily_2013_2026()
        audit_path = DATA_DIR / "data_audit_report_2013_2026.json"
        if audit_path.is_file():
            rep = json.loads(audit_path.read_text(encoding="utf-8"))
            rep["etf_daily"] = r_etf
            rep["etf_updated_at_bj"] = datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S+08:00")
            audit_path.write_text(json.dumps(rep, ensure_ascii=False, indent=2), encoding="utf-8")
        return 0

    print("=== AR5.0 Phase 0 独立研究数据仓构建启动 (2013-01-01 ~ 2026-11-27) ===", flush=True)
    r_etf = build_etf_daily_2013_2026()
    r_fin = build_financial_disclosure_2013_2026()
    r_fc = build_earnings_forecast_2013_2026()
    r_div = build_dividend_events_2013_2026()
    r_aud = audit_kline_universe_and_coverage(DATA_DIR / "financial_disclosure_2013_2026.parquet")

    report = {
        "schema": "ar50_data_audit/1",
        "generated_at_bj": datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S+08:00"),
        "total_elapsed_sec": round(time.time() - t_all, 1),
        "splits_frozen": {
            "warmup": ["2013-01-01", "2013-12-31"],
            "is_train": ["2014-01-02", "2019-12-31"],
            "val_select": ["2020-01-02", "2021-12-31"],
            "vault_oos_locked": ["2022-01-04", "2026-11-27"],
        },
        "etf_daily": r_etf,
        "financial_disclosure": r_fin,
        "earnings_forecast": r_fc,
        "dividend_events": r_div,
        "universe_audit": r_aud,
    }
    audit_path = DATA_DIR / "data_audit_report_2013_2026.json"
    audit_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n=== AR5.0 Phase 0 数据构建与审计完成 ({report['total_elapsed_sec']}s) ===", flush=True)
    print(json.dumps(r_aud, ensure_ascii=False, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
