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

    # 2. 更新综合复盘数据 data/market_review.json（宽基明细 + 每日板块资金 + 每日连板梯队）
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
    sector_flow = fetch_sector_flows(trade_date)
    if sector_flow:
        review["sector_flow"] = sector_flow

    # 2c. 每日连板梯队（保留最近 MAX_LADDER_HISTORY 个交易日）
    ladder_history: dict[str, dict] = review.get("limit_up_history", {})
    target_dates = recent_dates[-MAX_LADDER_HISTORY:]
    for d in target_dates:
        # 最新交易日总是刷新（收盘后数据可能更新），历史日期缺失时自动补全
        if d == trade_date or d not in ladder_history:
            ladder = fetch_limit_up_ladder_for_date(d)
            if ladder:
                ladder_history[d] = ladder

    # 仅保留最近 MAX_LADDER_HISTORY 天
    kept_dates = sorted(ladder_history.keys())[-MAX_LADDER_HISTORY:]
    review["limit_up_history"] = {d: ladder_history[d] for d in kept_dates}
    if kept_dates:
        review["limit_up_latest_date"] = kept_dates[-1]

    REVIEW_FILE.write_text(json.dumps(review, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"[OK] 已更新 {REVIEW_FILE.name}（最新交易日 {trade_date}，连板梯队共保留 {len(kept_dates)} 日）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
