#!/usr/bin/env python3
"""
每日收盘后自动抓取 A 股核心宽基 ETF 资金净流向（国家队代理口径）与上证指数收盘行情，
并更新 data/daily_flows.json（兼容 AKShare 1.20+ 新版接口，避开海外 IP 下东方财富 push2 限流）。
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
MAX_TRADING_DAYS = 180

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
CORE_CODES = {code for code, _ in CORE_BROAD_ETFS}
SSE_CODES = {code for code in CORE_CODES if code.startswith(("51", "56", "58"))}
SZSE_CODES = CORE_CODES - SSE_CODES


def now_cst() -> datetime:
    return datetime.now(timezone(timedelta(hours=8)))


def fetch_latest_ssec() -> tuple[str, str, float, float]:
    """
    获取上证指数最新交易日日期、上一交易日日期、收盘点位与涨跌幅（%）。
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
            # 兼容低版本 index_zh_daily_tx 不支持 start_date 参数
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
    return trade_date, prev_trade_date, round(close_val, 2), pct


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

    # 1) 新浪全市场 ETF 行情（稳定且快速）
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

    # 2) 同花顺 ETF 净值补缺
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

    # 3) 腾讯日线逐只补缺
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


def _load_cache() -> dict[str, dict[str, dict[str, float]]]:
    if not CACHE_FILE.exists():
        return {}
    try:
        data = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_cache(cache: dict[str, dict[str, dict[str, float]]]) -> None:
    for old_d in sorted(cache.keys())[:-30]:
        cache.pop(old_d, None)
    CACHE_FILE.write_text(json.dumps(cache, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def fetch_etf_basket_flow(trade_date: str, prev_trade_date: str) -> tuple[float | None, int]:
    """
    结合上交所/深交所官方日频份额接口与 ETF 收盘参考价，计算当日核心宽基 ETF 合计净流向（亿元）。
    同时维护 data/etf_shares_cache.json 作为历史份额兜底缓存。
    """
    cache = _load_cache()

    # 1) 官方交易所日频份额（优先直接使用交易所历史日频，无需等待次日建基准）
    sse_cur = fetch_sse_shares(trade_date)
    sse_prev = fetch_sse_shares(prev_trade_date) if sse_cur else {}
    szse_prev, szse_cur = fetch_szse_shares(prev_trade_date, trade_date)

    cur_shares: dict[str, float] = {}
    cur_shares.update(sse_cur)
    cur_shares.update(szse_cur)

    prev_shares: dict[str, float] = {}
    prev_shares.update(sse_prev)
    prev_shares.update(szse_prev)

    # 若交易所上一交易日个别缺口，尝试从本地缓存补齐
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
        return None, len(cur_shares)

    prices = fetch_etf_prices(set(cur_shares.keys()), trade_date)

    # 更新本地份额缓存（方便后续容灾与校验）
    snap = cache.get(trade_date, {})
    for code, sh in cur_shares.items():
        if code in prices:
            snap[code] = {"price": round(prices[code], 4), "shares": round(sh, 2)}
    if snap:
        cache[trade_date] = snap
        _save_cache(cache)

    total_flow_yi = 0.0
    ok_count = 0
    for code, name in CORE_BROAD_ETFS:
        if code not in cur_shares or code not in prev_shares or code not in prices:
            continue
        cur_sh = cur_shares[code]
        prev_sh = prev_shares[code]
        price = prices[code]
        delta_shares = cur_sh - prev_sh
        # 自动识别份 vs 万份
        if cur_sh < 1e7:
            flow_yi = (delta_shares * 1e4 * price) / 1e8
        else:
            flow_yi = (delta_shares * price) / 1e8
        total_flow_yi += flow_yi
        ok_count += 1
        print(f"  - {code} {name}: 份额变动 {delta_shares:+,.0f} 份 × {price:.3f} = {flow_yi:+.2f} 亿元")

    if ok_count < 3:
        return None, ok_count

    return round(total_flow_yi, 2), ok_count


def _extract_etf_count(note: str) -> int:
    m = re.search(r"核心\s*(\d+)\s*只", note or "")
    return int(m.group(1)) if m else 0


def main() -> int:
    payload = json.loads(DATA_FILE.read_text(encoding="utf-8"))
    daily_list: list[dict] = payload.get("daily", [])

    trade_date, prev_trade_date, ssec_close, ssec_pct = fetch_latest_ssec()
    print(f"[INFO] 最新交易日: {trade_date} (前一交易日: {prev_trade_date}), 上证指数: {ssec_close} ({ssec_pct:+.2f}%)")

    flow_yi, ok_count = fetch_etf_basket_flow(trade_date, prev_trade_date)
    if flow_yi is None or ok_count < 3:
        print(f"[INFO] 当日({trade_date})交易所份额尚未完整披露（命中 {ok_count}/{len(CORE_BROAD_ETFS)} 只），本次保持现有历史数据不变。")
        return 0

    by_date = {item["date"]: item for item in daily_list}
    existing = by_date.get(trade_date)
    if existing and _extract_etf_count(existing.get("note", "")) > ok_count:
        print(
            f"[INFO] {trade_date} 已有更完整口径记录（{_extract_etf_count(existing.get('note', ''))} 只 > 本次 {ok_count} 只），跳过降级覆盖。"
        )
        return 0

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

    if existing == record:
        print(f"[INFO] {trade_date} 数据无变化（{flow_yi:+.2f} 亿元，核心 {ok_count} 只），跳过重复写入。")
        return 0

    by_date[trade_date] = record
    merged = [by_date[k] for k in sorted(by_date.keys())][-MAX_TRADING_DAYS:]

    payload["updated_at"] = now_cst().strftime("%Y-%m-%d %H:%M:%S CST")
    payload["daily"] = merged

    DATA_FILE.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"[OK] 已写入 {trade_date}: {flow_yi:+.2f} 亿元（核心 {ok_count} 只宽基ETF，共保留 {len(merged)} 个交易日）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
