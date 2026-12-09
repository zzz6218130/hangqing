#!/usr/bin/env python3
"""
每日收盘后自动抓取：
1. A 股核心宽基 ETF 资金净流向（国家队代理口径）与上证指数收盘行情 -> data/daily_flows.json
2. 单只核心宽基 ETF 拆解明细（当日 + 近5日累计）-> data/market_review.json
3. 每日行业/概念板块资金流向（同花顺即时 + 5日排行）-> data/market_review.json
4. 每日连板梯队与短线情绪（涨停池、连板分层、炸板率、跌停数，保留近5日）-> data/market_review.json

兼容 AKShare 1.20+ 新版接口，避开海外 IP 下东方财富 push2 限流。
"""

from __future__ import annotations

import json
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import akshare as ak
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
DATA_FILE = ROOT / "data" / "daily_flows.json"
CACHE_FILE = ROOT / "data" / "etf_shares_cache.json"
REVIEW_FILE = ROOT / "data" / "market_review.json"
MAX_TRADING_DAYS = 180
MAX_LADDER_HISTORY = 5

# 国家队高频代理核心宽基 ETF 篮子（中央汇金历史核心重仓代表）
CORE_BROAD_ETFS = [
    ("510300", "华泰柏瑞沪深300ETF"),
    ("510310", "易方达沪深300ETF"),
    ("510330", "华夏沪深300ETF"),
    ("159919", "嘉实沪深300ETF"),
    ("510050", "华夏上证50ETF"),
    ("510500", "南方中证500ETF"),
    ("512100", "南方中证1000ETF"),
    ("159845", "华夏中证1000ETF"),
    ("560010", "广发中证1000ETF"),
    ("159915", "易方达创业板ETF"),
    ("588000", "华夏科创50ETF"),
]
CORE_NAME_MAP = dict(CORE_BROAD_ETFS)
CORE_CODES = {code for code, _ in CORE_BROAD_ETFS}
SSE_CODES = {code for code in CORE_CODES if code.startswith(("51", "56", "58"))}
SZSE_CODES = CORE_CODES - SSE_CODES


def now_cst() -> datetime:
    return datetime.now(timezone(timedelta(hours=8)))


def _safe_float(val: object, default: float = 0.0) -> float:
    if val is None:
        return default
    if isinstance(val, (int, float)):
        return default if pd.isna(val) else float(val)
    s = str(val).strip().replace(",", "").replace("%", "").replace("亿", "")
    try:
        v = float(s)
        return default if pd.isna(v) else v
    except Exception:
        return default


def _safe_int(val: object, default: int = 0) -> int:
    try:
        v = pd.to_numeric(val, errors="coerce")
        return default if pd.isna(v) else int(v)
    except Exception:
        return default


def fetch_latest_ssec() -> tuple[str, str, float, float, list[str]]:
    """
    获取上证指数最新交易日日期、上一交易日日期、收盘点位、涨跌幅（%）及近期交易日列表。
    优先使用腾讯/新浪接口（GitHub Actions 海外环境稳定且快速），最后兜底东方财富。
    """
    start_str = (now_cst() - timedelta(days=30)).strftime("%Y%m%d")
    candidates = [
        ("index_zh_daily_tx", {"symbol": "sh000001", "start_date": start_str}),
        ("index_zh_daily_sina", {"symbol": "sh000001"}),
        ("stock_zh_index_daily", {"symbol": "sh000001"}),
        ("index_zh_daily_em", {"symbol": "sh000001"}),
        ("stock_zh_index_daily_em", {"symbol": "sh000001"}),
    ]
    last_err = None
    df = None
    for fn_name, kwargs in candidates:
        fn = getattr(ak, fn_name, None)
        if fn is None:
            continue
        try:
            res = fn(**kwargs)
            if res is not None and len(res) >= 2:
                df = res.copy()
                print(f"[INFO] 上证指数接口命中: {fn_name}")
                break
        except TypeError:
            try:
                res = fn(symbol=kwargs["symbol"])
                if res is not None and len(res) >= 2:
                    df = res.copy()
                    print(f"[INFO] 上证指数接口命中(兼容模式): {fn_name}")
                    break
            except Exception as exc:
                last_err = exc
                print(f"[WARN] {fn_name} 调用失败: {exc}", file=sys.stderr)
        except Exception as exc:
            last_err = exc
            print(f"[WARN] {fn_name} 调用失败: {exc}", file=sys.stderr)

    if df is None or len(df) < 2:
        raise RuntimeError(f"未能获取上证指数日线数据: {last_err}")

    date_col = next((c for c in df.columns if str(c).lower() in ("date", "日期")), df.columns[0])
    close_col = next((c for c in df.columns if str(c).lower() in ("close", "收盘", "收盘价")), None)
    if close_col is None:
        raise RuntimeError(f"未找到收盘价列，实际列名: {list(df.columns)}")

    df["_date"] = pd.to_datetime(df[date_col], errors="coerce").dt.strftime("%Y-%m-%d")
    df["_close"] = pd.to_numeric(df[close_col], errors="coerce")
    df = df.dropna(subset=["_date", "_close"]).drop_duplicates(subset=["_date"]).sort_values("_date").reset_index(drop=True)
    if len(df) < 2:
        raise RuntimeError("上证指数有效日线记录不足 2 条")

    latest = df.iloc[-1]
    prev = df.iloc[-2]
    trade_date = str(latest["_date"])
    prev_trade_date = str(prev["_date"])
    close_val = float(latest["_close"])
    prev_close = float(prev["_close"])
    pct = round((close_val - prev_close) / prev_close * 100.0, 2) if prev_close else 0.0
    recent_dates = [str(d) for d in df["_date"].tail(10).tolist()]
    return trade_date, prev_trade_date, round(close_val, 2), pct, recent_dates


def _extract_code(val: object) -> str:
    m = re.search(r"(\d{6})", str(val))
    return m.group(1) if m else str(val).strip()


def fetch_sse_shares(date_str: str) -> dict[str, float]:
    """从上交所官方接口获取指定日期核心上交所宽基 ETF 份额（单位：份）。"""
    fn = getattr(ak, "fund_etf_scale_sse", None)
    if fn is None:
        return {}
    try:
        df = fn(date=date_str.replace("-", ""))
        if df is None or df.empty:
            return {}
        code_col = next((c for c in df.columns if "代码" in str(c)), None)
        share_col = next((c for c in df.columns if "份额" in str(c)), None)
        if not code_col or not share_col:
            return {}
        result: dict[str, float] = {}
        for _, row in df.iterrows():
            code = _extract_code(row[code_col])
            if code not in SSE_CODES:
                continue
            val = pd.to_numeric(row[share_col], errors="coerce")
            if not pd.isna(val) and val > 0:
                result[code] = float(val)
        return result
    except Exception as exc:
        print(f"[WARN] 上交所 ETF 份额接口({date_str})暂不可用: {exc}", file=sys.stderr)
        return {}


def fetch_szse_shares(prev_date: str, trade_date: str) -> tuple[dict[str, float], dict[str, float]]:
    """从深交所官方日频接口获取上一交易日与目标交易日核心深交所宽基 ETF 份额（单位：份）。"""
    fn = getattr(ak, "fund_scale_daily_szse", None)
    if fn is None:
        return {}, {}
    try:
        df = fn(
            start_date=prev_date.replace("-", ""),
            end_date=trade_date.replace("-", ""),
            symbol="ETF",
        )
        if df is None or df.empty:
            return {}, {}
        date_col = next((c for c in df.columns if "日期" in str(c)), None)
        code_col = next((c for c in df.columns if "代码" in str(c)), None)
        share_col = next((c for c in df.columns if "份额" in str(c)), None)
        if not date_col or not code_col or not share_col:
            return {}, {}

        df = df.copy()
        df["_date"] = pd.to_datetime(df[date_col], errors="coerce").dt.strftime("%Y-%m-%d")
        df["_code"] = df[code_col].map(_extract_code)
        df = df[df["_code"].isin(SZSE_CODES)]

        prev_map: dict[str, float] = {}
        cur_map: dict[str, float] = {}
        for _, row in df.iterrows():
            val = pd.to_numeric(row[share_col], errors="coerce")
            if pd.isna(val) or val <= 0:
                continue
            d = row["_date"]
            code = row["_code"]
            if d == prev_date:
                prev_map[code] = float(val)
            elif d == trade_date:
                cur_map[code] = float(val)
        return prev_map, cur_map
    except Exception as exc:
        print(f"[WARN] 深交所 ETF 份额接口({prev_date}~{trade_date})暂不可用: {exc}", file=sys.stderr)
        return {}, {}


def fetch_etf_prices(target_codes: set[str], trade_date: str) -> dict[str, float]:
    """
    批量获取核心宽基 ETF 收盘参考价：
    1) 新浪 ETF 实时/收盘行情 (fund_etf_category_sina)
    2) 同花顺 ETF 净值行情 (fund_etf_spot_ths)
    3) 腾讯个基日线 (index_zh_daily_tx) 逐只补缺
    """
    prices: dict[str, float] = {}

    sina_fn = getattr(ak, "fund_etf_category_sina", None)
    if sina_fn is not None:
        try:
            df = sina_fn(symbol="ETF基金")
            if df is not None and not df.empty:
                code_col = next((c for c in df.columns if "代码" in str(c)), None)
                last_col = next((c for c in df.columns if "最新价" in str(c)), None)
                prev_col = next((c for c in df.columns if "昨收" in str(c)), None)
                if code_col and (last_col or prev_col):
                    for _, row in df.iterrows():
                        code = _extract_code(row[code_col])
                        if code not in target_codes:
                            continue
                        p = pd.to_numeric(row[last_col], errors="coerce") if last_col else float("nan")
                        if (pd.isna(p) or p <= 0) and prev_col:
                            p = pd.to_numeric(row[prev_col], errors="coerce")
                        if not pd.isna(p) and p > 0:
                            prices[code] = float(p)
                    print(f"[INFO] 新浪 ETF 行情命中 {len(prices)}/{len(target_codes)} 只")
        except Exception as exc:
            print(f"[WARN] 新浪 ETF 行情获取失败: {exc}", file=sys.stderr)

    missing = target_codes - set(prices.keys())
    ths_fn = getattr(ak, "fund_etf_spot_ths", None)
    if missing and ths_fn is not None:
        try:
            df = ths_fn()
            if df is not None and not df.empty:
                code_col = next((c for c in df.columns if "代码" in str(c)), None)
                nav_cols = [c for c in df.columns if "单位净值" in str(c)]
                if code_col and nav_cols:
                    for _, row in df.iterrows():
                        code = _extract_code(row[code_col])
                        if code not in missing:
                            continue
                        for nc in nav_cols:
                            val = pd.to_numeric(row[nc], errors="coerce")
                            if not pd.isna(val) and val > 0:
                                prices[code] = float(val)
                                break
        except Exception as exc:
            print(f"[WARN] 同花顺 ETF 净值获取失败: {exc}", file=sys.stderr)

    missing = target_codes - set(prices.keys())
    tx_fn = getattr(ak, "index_zh_daily_tx", None)
    if missing and tx_fn is not None:
        start_str = (now_cst() - timedelta(days=20)).strftime("%Y%m%d")
        for code in sorted(missing):
            prefix = "sh" if code in SSE_CODES else "sz"
            try:
                hist = tx_fn(symbol=f"{prefix}{code}", start_date=start_str)
                if hist is not None and not hist.empty and "close" in hist.columns:
                    hist = hist.copy()
                    hist["_date"] = pd.to_datetime(hist["date"], errors="coerce").dt.strftime("%Y-%m-%d")
                    matched = hist[hist["_date"] == trade_date]
                    row = matched.iloc[-1] if not matched.empty else hist.iloc[-1]
                    val = pd.to_numeric(row["close"], errors="coerce")
                    if not pd.isna(val) and val > 0:
                        prices[code] = float(val)
            except Exception as exc:
                print(f"[WARN] 腾讯日线补缺 {code} 失败: {exc}", file=sys.stderr)

    return prices


def _load_json(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_cache(cache: dict[str, dict[str, dict[str, float]]]) -> None:
    for old_d in sorted(cache.keys())[:-30]:
        cache.pop(old_d, None)
    CACHE_FILE.write_text(json.dumps(cache, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def compute_rolling_etf_breakdown(cache: dict, days: int = 5) -> dict | None:
    """基于 etf_shares_cache.json 计算最近 N 个交易日逐只核心宽基 ETF 累计净流向（亿元）。"""
    dates = sorted(cache.keys())
    if len(dates) < 2:
        return None
    window_dates = dates[-(days + 1):]
    if len(window_dates) < 2:
        return None

    acc: dict[str, float] = {}
    for i in range(1, len(window_dates)):
        prev_snap = cache.get(window_dates[i - 1], {})
        cur_snap = cache.get(window_dates[i], {})
        for code, cur in cur_snap.items():
            if code not in prev_snap:
                continue
            cur_sh = _safe_float(cur.get("shares"))
            prev_sh = _safe_float(prev_snap[code].get("shares"))
            price = _safe_float(cur.get("price"))
            if cur_sh <= 0 or prev_sh <= 0 or price <= 0:
                continue
            delta = cur_sh - prev_sh
            flow_yi = (delta * 1e4 * price) / 1e8 if cur_sh < 1e7 else (delta * price) / 1e8
            acc[code] = acc.get(code, 0.0) + flow_yi

    if not acc:
        return None

    items = [
        {
            "code": code,
            "name": CORE_NAME_MAP.get(code, code),
            "flow": round(val, 2),
        }
        for code, val in acc.items()
    ]
    items.sort(key=lambda x: x["flow"], reverse=True)
    return {
        "start_date": window_dates[1],
        "end_date": window_dates[-1],
        "days": len(window_dates) - 1,
        "items": items,
    }


def fetch_etf_basket_flow(trade_date: str, prev_trade_date: str) -> tuple[float | None, int, list[dict]]:
    """
    结合上交所/深交所官方日频份额接口与 ETF 收盘参考价，计算当日核心宽基 ETF 合计净流向（亿元）与逐只明细。
    """
    cache = _load_json(CACHE_FILE)

    sse_cur = fetch_sse_shares(trade_date)
    sse_prev = fetch_sse_shares(prev_trade_date) if sse_cur else {}
    szse_prev, szse_cur = fetch_szse_shares(prev_trade_date, trade_date)

    cur_shares: dict[str, float] = {}
    cur_shares.update(sse_cur)
    cur_shares.update(szse_cur)

    prev_shares: dict[str, float] = {}
    prev_shares.update(sse_prev)
    prev_shares.update(szse_prev)

    cached_prev = cache.get(prev_trade_date, {})
    for code, entry in cached_prev.items():
        if code not in prev_shares and isinstance(entry, dict) and entry.get("shares", 0) > 0:
            prev_shares[code] = float(entry["shares"])

    print(
        f"[INFO] 交易所份额统计: {trade_date} 命中 {len(cur_shares)} 只 "
        f"(上交所 {len(sse_cur)}/{len(SSE_CODES)}, 深交所 {len(szse_cur)}/{len(SZSE_CODES)}), "
        f"{prev_trade_date} 命中 {len(prev_shares)} 只"
    )

    if len(cur_shares) < 3:
        return None, len(cur_shares), []

    prices = fetch_etf_prices(set(cur_shares.keys()), trade_date)

    snap = cache.get(trade_date, {})
    for code, sh in cur_shares.items():
        if code in prices:
            snap[code] = {"price": round(prices[code], 4), "shares": round(sh, 2)}
    if snap:
        cache[trade_date] = snap
        _save_cache(cache)

    total_flow_yi = 0.0
    ok_count = 0
    details: list[dict] = []
    for code, name in CORE_BROAD_ETFS:
        if code not in cur_shares or code not in prev_shares or code not in prices:
            continue
        cur_sh = cur_shares[code]
        prev_sh = prev_shares[code]
        price = prices[code]
        delta_shares = cur_sh - prev_sh
        if cur_sh < 1e7:
            flow_yi = (delta_shares * 1e4 * price) / 1e8
        else:
            flow_yi = (delta_shares * price) / 1e8
        total_flow_yi += flow_yi
        ok_count += 1
        details.append({
            "code": code,
            "name": name,
            "flow": round(flow_yi, 2),
            "price": round(price, 3),
            "delta_shares_wan": round(delta_shares / 1e4, 1),
        })
        print(f"  - {code} {name}: 份额变动 {delta_shares:+,.0f} 份 × {price:.3f} = {flow_yi:+.2f} 亿元")

    if ok_count < 3:
        return None, ok_count, []

    details.sort(key=lambda x: x["flow"], reverse=True)
    return round(total_flow_yi, 2), ok_count, details


def _parse_ths_sector_df(df: pd.DataFrame, is_multi_day: bool = False) -> list[dict]:
    if df is None or df.empty:
        return []
    name_col = next((c for c in df.columns if "行业" in str(c) or "概念" in str(c) or "名称" in str(c)), None)
    pct_col = next((c for c in df.columns if "涨跌幅" in str(c) and "领涨" not in str(c)), None)
    net_col = next((c for c in df.columns if "净额" in str(c)), None)
    in_col = next((c for c in df.columns if "流入" in str(c)), None)
    out_col = next((c for c in df.columns if "流出" in str(c)), None)
    lead_col = next((c for c in df.columns if "领涨股" == str(c)), None)
    lead_pct_col = next((c for c in df.columns if "领涨股-涨跌幅" in str(c)), None)
    cnt_col = next((c for c in df.columns if "公司家数" in str(c)), None)

    if not name_col or not net_col:
        return []

    rows: list[dict] = []
    for _, row in df.iterrows():
        name = str(row[name_col]).strip()
        if not name:
            continue
        item = {
            "name": name,
            "pct": round(_safe_float(row[pct_col]) if pct_col else 0.0, 2),
            "net": round(_safe_float(row[net_col]), 2),
            "inflow": round(_safe_float(row[in_col]) if in_col else 0.0, 2),
            "outflow": round(_safe_float(row[out_col]) if out_col else 0.0, 2),
            "count": _safe_int(row[cnt_col]) if cnt_col else 0,
        }
        if not is_multi_day and lead_col:
            item["leader"] = str(row[lead_col]).strip()
            item["leader_pct"] = round(_safe_float(row[lead_pct_col]) if lead_pct_col else 0.0, 2)
        rows.append(item)
    return rows


def fetch_sector_flows(trade_date: str) -> dict | None:
    """抓取同花顺行业（当日+5日）与概念（当日）资金流向。"""
    ind_fn = getattr(ak, "stock_fund_flow_industry_ths", None) or getattr(ak, "stock_fund_flow_industry", None)
    con_fn = getattr(ak, "stock_fund_flow_concept_ths", None) or getattr(ak, "stock_fund_flow_concept", None)

    industry_today: list[dict] = []
    industry_5d: list[dict] = []
    concept_today: list[dict] = []

    if ind_fn is not None:
        try:
            df = ind_fn(symbol="即时")
            industry_today = _parse_ths_sector_df(df, is_multi_day=False)
            print(f"[INFO] 同花顺当日行业资金命中 {len(industry_today)} 个行业")
        except Exception as exc:
            print(f"[WARN] 同花顺当日行业资金获取失败: {exc}", file=sys.stderr)

        try:
            df5 = ind_fn(symbol="5日排行")
            industry_5d = _parse_ths_sector_df(df5, is_multi_day=True)
            print(f"[INFO] 同花顺5日行业资金命中 {len(industry_5d)} 个行业")
        except Exception as exc:
            print(f"[WARN] 同花顺5日行业资金获取失败: {exc}", file=sys.stderr)

    if con_fn is not None:
        try:
            dfc = con_fn(symbol="即时")
            concept_today = _parse_ths_sector_df(dfc, is_multi_day=False)
            print(f"[INFO] 同花顺当日概念资金命中 {len(concept_today)} 个概念")
        except Exception as exc:
            print(f"[WARN] 同花顺当日概念资金获取失败: {exc}", file=sys.stderr)

    if not industry_today and not industry_5d and not concept_today:
        return None

    def _split_top(items: list[dict], k: int = 12) -> dict:
        by_net = sorted(items, key=lambda x: x["net"], reverse=True)
        inflows = [x for x in by_net if x["net"] > 0][:k]
        outflows = sorted([x for x in by_net if x["net"] < 0], key=lambda x: x["net"])[:k]
        total_net = round(sum(x["net"] for x in items), 2)
        in_count = sum(1 for x in items if x["net"] > 0)
        out_count = sum(1 for x in items if x["net"] < 0)
        return {
            "total_count": len(items),
            "in_count": in_count,
            "out_count": out_count,
            "total_net": total_net,
            "top_in": inflows,
            "top_out": outflows,
        }

    return {
        "date": trade_date,
        "source": "同花顺行业/概念资金流向",
        "industry_today": _split_top(industry_today, 12),
        "industry_5d": _split_top(industry_5d, 12),
        "concept_today": _split_top(concept_today, 12),
        "_raw_industry_today": industry_today,
        "_raw_industry_5d": industry_5d,
    }


def _fmt_hhmm(val: object) -> str:
    s = re.sub(r"\D", "", str(val or ""))
    if len(s) >= 4:
        return f"{s[:2]}:{s[2:4]}"
    return "--:--"


def fetch_limit_up_ladder_for_date(date_str: str) -> dict | None:
    """抓取指定交易日涨停池、炸板池、跌停池，构建连板梯队与短线情绪数据。"""
    zt_fn = getattr(ak, "stock_zt_pool_em", None)
    zb_fn = getattr(ak, "stock_zt_pool_zbgc_em", None)
    dt_fn = getattr(ak, "stock_zt_pool_dtgc_em", None)
    if zt_fn is None:
        return None

    d_compact = date_str.replace("-", "")
    try:
        zt_df = zt_fn(date=d_compact)
    except Exception as exc:
        print(f"[WARN] 涨停池({date_str})获取失败: {exc}", file=sys.stderr)
        return None

    if zt_df is None or zt_df.empty:
        return None

    zb_count = 0
    if zb_fn is not None:
        try:
            zb_df = zb_fn(date=d_compact)
            zb_count = len(zb_df) if zb_df is not None else 0
        except Exception as exc:
            print(f"[WARN] 炸板池({date_str})获取失败: {exc}", file=sys.stderr)

    dt_count = 0
    max_dt_boards = 0
    if dt_fn is not None:
        try:
            dt_df = dt_fn(date=d_compact)
            if dt_df is not None and not dt_df.empty:
                dt_count = len(dt_df)
                if "连续跌停" in dt_df.columns:
                    max_dt_boards = _safe_int(dt_df["连续跌停"].max(), 0)
        except Exception as exc:
            print(f"[WARN] 跌停池({date_str})获取失败: {exc}", file=sys.stderr)

    stocks: list[dict] = []
    for _, row in zt_df.iterrows():
        boards = max(1, _safe_int(row.get("连板数", 1), 1))
        seal_yi = round(_safe_float(row.get("封板资金", 0)) / 1e8, 2)
        turnover_yi = round(_safe_float(row.get("成交额", 0)) / 1e8, 2)
        mkt_cap_yi = round(_safe_float(row.get("流通市值", 0)) / 1e8, 1)
        stocks.append({
            "code": _extract_code(row.get("代码", "")),
            "name": str(row.get("名称", "")).strip(),
            "boards": boards,
            "stats": str(row.get("涨停统计", f"{boards}/{boards}")).strip(),
            "industry": str(row.get("所属行业", "其他")).strip() or "其他",
            "price": round(_safe_float(row.get("最新价", 0)), 2),
            "pct": round(_safe_float(row.get("涨跌幅", 0)), 2),
            "seal_yi": seal_yi,
            "turnover_yi": turnover_yi,
            "mkt_cap_yi": mkt_cap_yi,
            "turnover_rate": round(_safe_float(row.get("换手率", 0)), 2),
            "first_time": _fmt_hhmm(row.get("首次封板时间", "")),
            "last_time": _fmt_hhmm(row.get("最后封板时间", "")),
            "open_times": _safe_int(row.get("炸板次数", 0), 0),
        })

    # 按连板数降序、首次封板时间升序、封板资金降序排列
    stocks.sort(key=lambda s: (-s["boards"], s["first_time"], -s["seal_yi"]))

    zt_count = len(stocks)
    max_boards = max((s["boards"] for s in stocks), default=0)
    lianban_count = sum(1 for s in stocks if s["boards"] >= 2)
    first_board_count = zt_count - lianban_count
    zb_rate = round(zb_count / (zt_count + zb_count) * 100.0, 1) if (zt_count + zb_count) > 0 else 0.0

    # 按连板梯队分组
    tiers_map: dict[int, list[dict]] = {}
    for s in stocks:
        tiers_map.setdefault(s["boards"], []).append(s)

    tiers = [
        {"boards": b, "count": len(tiers_map[b]), "stocks": tiers_map[b]}
        for b in sorted(tiers_map.keys(), reverse=True)
    ]

    # 统计涨停板块热点 TOP10
    ind_counts: dict[str, int] = {}
    for s in stocks:
        ind_counts[s["industry"]] = ind_counts.get(s["industry"], 0) + 1
    hot_industries = [
        {"name": k, "count": v}
        for k, v in sorted(ind_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:10]
    ]

    leaders = [s["name"] for s in tiers[0]["stocks"][:3]] if tiers and max_boards >= 2 else []

    print(
        f"[INFO] 连板梯队({date_str}): 涨停 {zt_count} 家 (连板 {lianban_count} / 首板 {first_board_count}), "
        f"最高 {max_boards} 板, 炸板 {zb_count} ({zb_rate}%), 跌停 {dt_count}"
    )

    return {
        "date": date_str,
        "summary": {
            "zt_count": zt_count,
            "lianban_count": lianban_count,
            "first_board_count": first_board_count,
            "max_boards": max_boards,
            "leaders": leaders,
            "zb_count": zb_count,
            "zb_rate": zb_rate,
            "dt_count": dt_count,
            "max_dt_boards": max_dt_boards,
        },
        "hot_industries": hot_industries,
        "tiers": tiers,
    }


def _match_industry_row(name: str, lookup: dict[str, dict]) -> dict | None:
    """精确或模糊匹配东方财富行业名与同花顺行业名。"""
    if not name:
        return None
    if name in lookup:
        return lookup[name]
    clean = re.sub(r"[ⅠⅡⅢIV0-9]+$", "", name).strip()
    if clean in lookup:
        return lookup[clean]
    for k, v in lookup.items():
        if clean and (clean in k or k in clean):
            return v
    return None


def compute_market_intelligence(
    trade_date: str,
    industry_today_all: list[dict],
    industry_5d_all: list[dict],
    ladder_history: dict[str, dict],
) -> dict:
    """
    交叉计算：
    1) 短线情绪周期温度计（0-100）+ 连板晋级率
    2) 当前最强题材共识榜（涨停家数 × 连板高度 × 当日资金 × 5日持续性）
    3) 未来潜伏方向雷达（暗流潜伏 / 分歧吸筹 / 新题材萌芽）
    """
    dates = sorted(ladder_history.keys())
    today_ladder = ladder_history.get(trade_date) or (ladder_history.get(dates[-1]) if dates else None)
    prev_ladder = None
    if today_ladder and len(dates) >= 2:
        idx = dates.index(today_ladder["date"]) if today_ladder["date"] in dates else len(dates) - 1
        if idx > 0:
            prev_ladder = ladder_history.get(dates[idx - 1])

    # --- 1. 短线情绪温度计 & 连板晋级率 ---
    emotion = {
        "date": today_ladder["date"] if today_ladder else trade_date,
        "score": 50,
        "stage": "震荡分化",
        "tone": "amber",
        "advice": "聚焦主线前排核心，控制追高节奏",
        "promotion_rates": [],
    }

    if today_ladder:
        sm = today_ladder.get("summary", {})
        zt = sm.get("zt_count", 0)
        lb = sm.get("lianban_count", 0)
        mb = sm.get("max_boards", 0)
        zbr = sm.get("zb_rate", 30.0)
        dt = sm.get("dt_count", 0)

        # 0-100 综合情绪分
        raw_score = (
            min(zt / 90.0, 1.2) * 32
            + min(lb / 18.0, 1.2) * 20
            + min(mb / 6.0, 1.2) * 18
            + max(0.0, (45.0 - zbr) / 45.0) * 18
            + max(0.0, (25.0 - dt) / 25.0) * 12
        )
        score = int(max(5, min(98, round(raw_score))))

        if score >= 78:
            stage, tone, advice = "情绪高潮", "red", "赚钱效应极强但防次日分化，持筹为主、忌盲目接力后排"
        elif score >= 60:
            stage, tone, advice = "主升发酵", "red", "主线共识明确，适合围绕最强题材前排与核心中军积极做多"
        elif score >= 44:
            stage, tone, advice = "分歧轮动", "amber", "题材快速轮动，重潜伏低吸与高切低，精选分歧转一致核心"
        elif score >= 28:
            stage, tone, advice = "退潮防守", "emerald", "炸板或跌停偏多，收缩仓位、回避中高位杂毛，等待新周期"
        else:
            stage, tone, advice = "冰点试错", "emerald", "情绪极度低迷，轻仓观察新题材首板试错与国家队托底信号"

        # 计算连板晋级率（对比前一交易日各板数）
        promo_list = []
        if prev_ladder:
            prev_by_b = {t["boards"]: t["count"] for t in prev_ladder.get("tiers", [])}
            cur_by_b = {t["boards"]: t["count"] for t in today_ladder.get("tiers", [])}
            for b_from, label in [(1, "1进2"), (2, "2进3"), (3, "3进4")]:
                denom = prev_by_b.get(b_from, 0)
                numer = cur_by_b.get(b_from + 1, 0)
                if denom > 0:
                    rate = round(min(100.0, numer / denom * 100.0), 1)
                    promo_list.append({"label": label, "numer": numer, "denom": denom, "rate": rate})
            # 高标晋级 (4板及以上)
            high_denom = sum(cnt for b, cnt in prev_by_b.items() if b >= 4)
            high_numer = sum(cnt for b, cnt in cur_by_b.items() if b >= 5)
            if high_denom > 0:
                promo_list.append({
                    "label": "4进5+",
                    "numer": high_numer,
                    "denom": high_denom,
                    "rate": round(min(100.0, high_numer / high_denom * 100.0), 1),
                })

        emotion.update({
            "score": score,
            "stage": stage,
            "tone": tone,
            "advice": advice,
            "promotion_rates": promo_list,
        })

    # --- 2. 当前最强题材共识榜 (Top 6) ---
    ind_today_map = {x["name"]: x for x in industry_today_all}
    ind_5d_map = {x["name"]: x for x in industry_5d_all}

    # 从涨停池按行业聚合
    zt_by_ind: dict[str, list[dict]] = {}
    if today_ladder:
        for t in today_ladder.get("tiers", []):
            for s in t.get("stocks", []):
                zt_by_ind.setdefault(s["industry"], []).append(s)

    prev_zt_counts: dict[str, int] = {}
    if prev_ladder:
        for t in prev_ladder.get("tiers", []):
            for s in t.get("stocks", []):
                prev_zt_counts[s["industry"]] = prev_zt_counts.get(s["industry"], 0) + 1

    # 合并所有候选行业名
    candidate_names = set(zt_by_ind.keys()) | {x["name"] for x in sorted(industry_today_all, key=lambda r: r["net"], reverse=True)[:15]}
    theme_scores: list[dict] = []

    for name in candidate_names:
        if not name or name == "其他":
            continue
        stocks = zt_by_ind.get(name, [])
        zt_cnt = len(stocks)
        lb_cnt = sum(1 for s in stocks if s["boards"] >= 2)
        max_b = max((s["boards"] for s in stocks), default=0)
        stocks_sorted = sorted(stocks, key=lambda s: (-s["boards"], -s["seal_yi"]))
        leader_stock = stocks_sorted[0]["name"] if stocks_sorted else ""

        t_row = _match_industry_row(name, ind_today_map)
        d5_row = _match_industry_row(name, ind_5d_map)

        net_today = t_row["net"] if t_row else 0.0
        pct_today = t_row["pct"] if t_row else 0.0
        net_5d = d5_row["net"] if d5_row else 0.0
        pct_5d = d5_row["pct"] if d5_row else 0.0
        if not leader_stock and t_row and t_row.get("leader"):
            leader_stock = t_row["leader"]

        # 过滤既无涨停又无资金净流入的行业
        if zt_cnt == 0 and net_today <= 2.0:
            continue

        # 四维共振评分 (0-100)
        s_zt = min(zt_cnt * 7.5, 34.0)
        s_lb = min(lb_cnt * 7.0 + max(0, max_b - 1) * 5.0, 26.0)
        s_flow_today = max(-8.0, min(net_today * 1.4, 24.0))
        s_flow_5d = max(-4.0, min(net_5d * 0.6, 16.0))
        score = int(max(10, min(99, round(s_zt + s_lb + s_flow_today + s_flow_5d))))

        if max_b >= 3 and zt_cnt >= 3 and net_today >= 0:
            stage = "主升领涨"
        elif zt_cnt >= 3 and (net_today > 0 or net_5d > 0):
            stage = "强势发酵"
        elif net_today >= 8 and pct_today <= 0.5:
            stage = "分歧吸筹"
        elif zt_cnt >= 2 and prev_zt_counts.get(name, 0) <= 1:
            stage = "首日启动"
        elif max_b >= 2:
            stage = "梯队活跃"
        else:
            stage = "资金异动"

        reasons = []
        if zt_cnt > 0:
            reasons.append(f"涨停{zt_cnt}家" + (f"(最高{max_b}板)" if max_b >= 2 else ""))
        if net_today > 0:
            reasons.append(f"当日净流入+{net_today:.1f}亿")
        elif net_today < -5:
            reasons.append(f"当日资金分歧{net_today:.1f}亿")
        if net_5d > 2:
            reasons.append(f"5日持续吸金+{net_5d:.1f}亿")

        theme_scores.append({
            "name": name,
            "score": score,
            "stage": stage,
            "zt_count": zt_cnt,
            "lianban_count": lb_cnt,
            "max_boards": max_b,
            "leader": leader_stock or "--",
            "net_today": round(net_today, 2),
            "pct_today": round(pct_today, 2),
            "net_5d": round(net_5d, 2),
            "pct_5d": round(pct_5d, 2),
            "reason": " · ".join(reasons) or "资金与涨停共振活跃",
        })

    theme_scores.sort(key=lambda x: (-x["score"], -x["zt_count"], -x["net_today"]))
    strongest_themes = theme_scores[:6]

    # --- 3. 未来潜伏方向雷达 (3 大模型) ---
    # 3a) 暗流潜伏：5日主力净流入 > 0 且 5日涨幅温和 (-4% ~ +4%)，尚未全面高潮
    stealth_inflow = []
    for row in industry_5d_all:
        if row["net"] > 0.5 and -4.0 <= row["pct"] <= 4.5:
            t_row = ind_today_map.get(row["name"], {})
            zt_c = len(zt_by_ind.get(row["name"], []))
            if zt_c <= 2:
                stealth_inflow.append({
                    "name": row["name"],
                    "net_5d": round(row["net"], 2),
                    "pct_5d": round(row["pct"], 2),
                    "net_today": round(t_row.get("net", 0.0), 2),
                    "pct_today": round(t_row.get("pct", 0.0), 2),
                    "leader": t_row.get("leader", "--"),
                    "signal": f"5日净流入 +{row['net']:.2f}亿，但5日仅涨 {row['pct']:+.2f}%，资金先于价格潜伏",
                })
    stealth_inflow.sort(key=lambda x: -x["net_5d"])
    stealth_inflow = stealth_inflow[:6]

    # 3b) 分歧吸筹：当日指数回调或横盘 (pct <= +0.5%) 但主力资金大幅净流入 (net >= 1.5亿)
    divergence_buy = []
    for row in industry_today_all:
        if row["net"] >= 1.0 and row["pct"] <= 0.6:
            d5 = ind_5d_map.get(row["name"], {})
            divergence_buy.append({
                "name": row["name"],
                "net_today": round(row["net"], 2),
                "pct_today": round(row["pct"], 2),
                "net_5d": round(d5.get("net", 0.0), 2),
                "pct_5d": round(d5.get("pct", 0.0), 2),
                "leader": row.get("leader", "--"),
                "signal": f"指数 {row['pct']:+.2f}% 震荡洗盘，主力逆势吸筹 +{row['net']:.2f}亿",
            })
    divergence_buy.sort(key=lambda x: -x["net_today"])
    divergence_buy = divergence_buy[:6]

    # 3c) 新题材萌芽：昨日涨停 <= 1 家，今日突然冒出 >= 2 家涨停（首板/低位试盘）
    new_sprout = []
    for name, stocks in zt_by_ind.items():
        if not name or name == "其他":
            continue
        cur_c = len(stocks)
        prev_c = prev_zt_counts.get(name, 0)
        if cur_c >= 2 and prev_c <= 1:
            t_row = _match_industry_row(name, ind_today_map) or {}
            stocks_sorted = sorted(stocks, key=lambda s: (-s["boards"], -s["seal_yi"]))
            new_sprout.append({
                "name": name,
                "zt_today": cur_c,
                "zt_prev": prev_c,
                "net_today": round(t_row.get("net", 0.0), 2),
                "pct_today": round(t_row.get("pct", 0.0), 2),
                "leader": stocks_sorted[0]["name"] if stocks_sorted else "--",
                "signal": f"昨日涨停 {prev_c} 家 → 今日突增至 {cur_c} 家（领涨 {stocks_sorted[0]['name']}），新题材试盘异动",
            })
    new_sprout.sort(key=lambda x: (-x["zt_today"], -x["net_today"]))
    new_sprout = new_sprout[:6]

    return {
        "emotion": emotion,
        "strongest_themes": strongest_themes,
        "future_radar": {
            "date": trade_date,
            "stealth_inflow": stealth_inflow,
            "divergence_buy": divergence_buy,
            "new_sprout": new_sprout,
        },
    }


def _extract_etf_count(note: str) -> int:
    m = re.search(r"核心\s*(\d+)\s*只", note or "")
    return int(m.group(1)) if m else 0


def main() -> int:
    payload = _load_json(DATA_FILE)
    daily_list: list[dict] = payload.get("daily", [])

    trade_date, prev_trade_date, ssec_close, ssec_pct, recent_dates = fetch_latest_ssec()
    print(f"[INFO] 最新交易日: {trade_date} (前一交易日: {prev_trade_date}), 上证指数: {ssec_close} ({ssec_pct:+.2f}%)")

    # 1. 抓取核心宽基 ETF 资金流向
    flow_yi, ok_count, etf_details = fetch_etf_basket_flow(trade_date, prev_trade_date)
    if flow_yi is not None and ok_count >= 3:
        by_date = {item["date"]: item for item in daily_list}
        existing = by_date.get(trade_date)
        if existing and _extract_etf_count(existing.get("note", "")) > ok_count:
            print(
                f"[INFO] {trade_date} 已有更完整口径记录（{_extract_etf_count(existing.get('note', ''))} 只 > 本次 {ok_count} 只），跳过降级覆盖。"
            )
        else:
            note = (
                f"GitHub Actions 自动更新（核心 {ok_count} 只宽基ETF口径）："
                f"当日净{'流入' if flow_yi >= 0 else '流出'} {abs(flow_yi):.2f} 亿元。"
            )
            record = {
                "date": trade_date,
                "flow": flow_yi,
                "ssec": ssec_close,
                "pct": ssec_pct,
                "note": note,
                "url": "https://www.sse.com.cn/assortment/fund/etf/list/scale/",
            }
            if existing != record:
                by_date[trade_date] = record
                merged = [by_date[k] for k in sorted(by_date.keys())][-MAX_TRADING_DAYS:]
                payload["updated_at"] = now_cst().strftime("%Y-%m-%d %H:%M:%S CST")
                payload["daily"] = merged
                DATA_FILE.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                print(f"[OK] 已写入 daily_flows.json {trade_date}: {flow_yi:+.2f} 亿元（核心 {ok_count} 只宽基ETF）")
            else:
                print(f"[INFO] {trade_date} 宽基ETF数据无变化（{flow_yi:+.2f} 亿元），跳过重复写入。")
    else:
        print(f"[INFO] 当日({trade_date})交易所份额尚未完整披露（命中 {ok_count}/{len(CORE_BROAD_ETFS)} 只），宽基日度台账保持不变。")

    # 2. 更新综合复盘数据 data/market_review.json
    review = _load_json(REVIEW_FILE)
    review["updated_at"] = now_cst().strftime("%Y-%m-%d %H:%M:%S CST")
    review["latest_trade_date"] = trade_date
    review["ssec"] = {"date": trade_date, "close": ssec_close, "pct": ssec_pct}

    # 2a. 宽基 ETF 结构拆解（当日 + 近5日滚动）
    etf_section = review.get("etf_breakdown", {})
    if etf_details:
        prev_daily = etf_section.get("latest_daily", {})
        if prev_daily.get("date") != trade_date or len(etf_details) >= len(prev_daily.get("items", [])):
            etf_section["latest_daily"] = {
                "date": trade_date,
                "count": ok_count,
                "total_flow": flow_yi,
                "items": etf_details,
            }
    cache_after = _load_json(CACHE_FILE)
    if not etf_section.get("latest_daily"):
        latest_from_cache = compute_rolling_etf_breakdown(cache_after, days=1)
        if latest_from_cache and latest_from_cache.get("items"):
            items = latest_from_cache["items"]
            etf_section["latest_daily"] = {
                "date": latest_from_cache["end_date"],
                "count": len(items),
                "total_flow": round(sum(x["flow"] for x in items), 2),
                "items": items,
            }
    rolling_5d = compute_rolling_etf_breakdown(cache_after, days=5)
    if rolling_5d:
        etf_section["rolling_5d"] = rolling_5d
    review["etf_breakdown"] = etf_section

    # 2b. 每日板块资金流向（同花顺）
    sector_flow_full = fetch_sector_flows(trade_date)
    ind_today_all: list[dict] = []
    ind_5d_all: list[dict] = []
    if sector_flow_full:
        ind_today_all = sector_flow_full.pop("_raw_industry_today", [])
        ind_5d_all = sector_flow_full.pop("_raw_industry_5d", [])
        review["sector_flow"] = sector_flow_full

    # 2c. 每日连板梯队（保留最近 MAX_LADDER_HISTORY 个交易日）
    ladder_history: dict[str, dict] = review.get("limit_up_history", {})
    target_dates = recent_dates[-MAX_LADDER_HISTORY:]
    for d in target_dates:
        if d == trade_date or d not in ladder_history:
            ladder = fetch_limit_up_ladder_for_date(d)
            if ladder:
                ladder_history[d] = ladder

    kept_dates = sorted(ladder_history.keys())[-MAX_LADDER_HISTORY:]
    review["limit_up_history"] = {d: ladder_history[d] for d in kept_dates}
    if kept_dates:
        review["limit_up_latest_date"] = kept_dates[-1]

    # 2d. 交叉生成：短线情绪温度计 + 最强题材共识榜 + 未来潜伏方向雷达
    intel = compute_market_intelligence(
        trade_date=trade_date,
        industry_today_all=ind_today_all,
        industry_5d_all=ind_5d_all,
        ladder_history=review["limit_up_history"],
    )
    review["emotion"] = intel["emotion"]
    review["strongest_themes"] = intel["strongest_themes"]
    review["future_radar"] = intel["future_radar"]

    REVIEW_FILE.write_text(json.dumps(review, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(
        f"[OK] 已更新 {REVIEW_FILE.name}（情绪 {intel['emotion']['score']}分/{intel['emotion']['stage']}, "
        f"最强题材 {len(intel['strongest_themes'])} 个, 潜伏信号 {len(intel['future_radar']['stealth_inflow'])}+{len(intel['future_radar']['divergence_buy'])}+{len(intel['future_radar']['new_sprout'])} 个）"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
