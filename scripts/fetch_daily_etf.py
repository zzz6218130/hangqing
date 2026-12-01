#!/usr/bin/env python3
"""
每日收盘后自动抓取 A 股核心宽基 ETF 资金净流向（国家队代理口径）与上证指数收盘行情，
并更新 data/daily_flows.json（兼容 AKShare 1.20+ 新版接口）。
"""

from __future__ import annotations

import json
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


def now_cst() -> datetime:
    return datetime.now(timezone(timedelta(hours=8)))


def fetch_latest_ssec() -> tuple[str, float, float]:
    """获取上证指数最新交易日日期、收盘点位与涨跌幅（%），自动兼容多版本 AKShare。"""
    candidates = [
        ("index_zh_daily_em", {"symbol": "sh000001"}),
        ("index_zh_daily_tx", {"symbol": "sh000001"}),
        ("index_zh_daily_sina", {"symbol": "sh000001"}),
        ("stock_zh_index_daily_em", {"symbol": "sh000001"}),
        ("stock_zh_index_daily", {"symbol": "sh000001"}),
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
                df = res
                print(f"[INFO] 上证指数接口命中: {fn_name}")
                break
        except Exception as exc:
            last_err = exc
            print(f"[WARN] {fn_name} 调用失败: {exc}", file=sys.stderr)

    if df is None or len(df) < 2:
        raise RuntimeError(f"未能获取上证指数日线数据: {last_err}")

    date_col = next((c for c in df.columns if str(c).lower() in ("date", "日期")), df.columns[0])
    close_col = next((c for c in df.columns if str(c).lower() in ("close", "收盘", "收盘价")), None)
    if close_col is None:
        raise RuntimeError(f"未找到收盘价列，实际列名: {list(df.columns)}")

    df = df.sort_values(date_col).reset_index(drop=True)
    latest = df.iloc[-1]
    prev = df.iloc[-2]
    trade_date = str(latest[date_col])[:10]
    close_val = float(latest[close_col])
    prev_close = float(prev[close_col])
    pct = round((close_val - prev_close) / prev_close * 100.0, 2) if prev_close else 0.0
    return trade_date, round(close_val, 2), pct


def fetch_etf_basket_via_spot(target_date: str) -> tuple[float | None, int]:
    """
    通过全市场 ETF 实时/收盘快照获取核心宽基最新份额与价格，
    并与 data/etf_shares_cache.json 中的上一交易日份额做差计算净流向（亿元）。
    """
    spot_fn = getattr(ak, "fund_etf_spot_em", None)
    if spot_fn is None:
        return None, 0

    df = spot_fn()
    if df is None or df.empty:
        return None, 0

    code_col = next((c for c in df.columns if "代码" in str(c)), None)
    price_col = next((c for c in df.columns if "最新价" in str(c) or "收盘" in str(c)), None)
    share_col = next((c for c in df.columns if "份额" in str(c)), None)
    cap_col = next((c for c in df.columns if "总市值" in str(c) or "流通市值" in str(c)), None)

    if not code_col or not price_col:
        return None, 0

    df[code_col] = df[code_col].astype(str).str.strip()
    today_snap: dict[str, dict[str, float]] = {}

    for code, _ in CORE_BROAD_ETFS:
        sub = df[df[code_col] == code]
        if sub.empty:
            continue
        row = sub.iloc[0]
        price = pd.to_numeric(row[price_col], errors="coerce")
        if pd.isna(price) or price <= 0:
            continue
        shares = None
        if share_col:
            s_val = pd.to_numeric(row[share_col], errors="coerce")
            if not pd.isna(s_val) and s_val > 0:
                shares = float(s_val)
        if shares is None and cap_col:
            cap_val = pd.to_numeric(row[cap_col], errors="coerce")
            if not pd.isna(cap_val) and cap_val > 0:
                shares = float(cap_val) / float(price)
        if shares is not None:
            today_snap[code] = {"price": float(price), "shares": shares}

    if len(today_snap) < 3:
        return None, 0

    cache: dict = {}
    if CACHE_FILE.exists():
        try:
            cache = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
        except Exception:
            cache = {}

    prev_dates = sorted(d for d in cache.keys() if d < target_date)
    cache[target_date] = today_snap
    # 仅保留最近 30 天快照避免文件膨胀
    for old_d in sorted(cache.keys())[:-30]:
        cache.pop(old_d, None)
    CACHE_FILE.write_text(json.dumps(cache, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    if not prev_dates:
        print(f"[INFO] 首次建立 ETF 份额基准快照（{target_date}，共 {len(today_snap)} 只），次一交易日起将自动计算每日净流向。")
        return None, len(today_snap)

    prev_snap = cache[prev_dates[-1]]
    total_flow_yi = 0.0
    ok_count = 0
    for code, cur in today_snap.items():
        if code not in prev_snap:
            continue
        delta_shares = cur["shares"] - prev_snap[code]["shares"]
        # 自动识别份 vs 万份
        if cur["shares"] < 1e7:
            flow_yi = (delta_shares * 1e4 * cur["price"]) / 1e8
        else:
            flow_yi = (delta_shares * cur["price"]) / 1e8
        total_flow_yi += flow_yi
        ok_count += 1

    return round(total_flow_yi, 2), ok_count


def main() -> int:
    payload = json.loads(DATA_FILE.read_text(encoding="utf-8"))
    daily_list: list[dict] = payload.get("daily", [])

    trade_date, ssec_close, ssec_pct = fetch_latest_ssec()
    print(f"[INFO] 最新交易日: {trade_date}, 上证指数: {ssec_close} ({ssec_pct:+.2f}%)")

    flow_yi, ok_count = fetch_etf_basket_via_spot(trade_date)
    if flow_yi is None or ok_count < 3:
        print("[INFO] 基准快照已保存或份额尚未完整更新，本次保持现有历史数据不变。")
        payload["updated_at"] = now_cst().strftime("%Y-%m-%d %H:%M:%S CST")
        DATA_FILE.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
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
        "url": "https://data.eastmoney.com/",
    }

    by_date = {item["date"]: item for item in daily_list}
    by_date[trade_date] = record
    merged = [by_date[k] for k in sorted(by_date.keys())][-MAX_TRADING_DAYS:]

    payload["updated_at"] = now_cst().strftime("%Y-%m-%d %H:%M:%S CST")
    payload["daily"] = merged

    DATA_FILE.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"[OK] 已写入 {trade_date}: {flow_yi:+.2f} 亿元（共保留 {len(merged)} 个交易日）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
