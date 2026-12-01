#!/usr/bin/env python3
"""
每日收盘后自动抓取 A 股核心宽基 ETF 资金净流向（国家队代理口径）与上证指数收盘行情，
并更新 data/daily_flows.json（保留最近 180 个交易日，支持全设备同步）。

数据源：AKShare (https://akshare.akfamily.xyz/) 公开行情与份额接口
计算公式：单只ETF日净流向 = (当日场内份额 - 前一交易日份额) * 当日收盘价 / 1e8 (亿元)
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
    """获取上证指数最新交易日日期、收盘点位与涨跌幅（%）。"""
    df = ak.stock_zh_index_daily_em(symbol="sh000001")
    if df is None or df.empty:
        raise RuntimeError("未能获取上证指数日线数据")
    df = df.sort_values("date").reset_index(drop=True)
    latest = df.iloc[-1]
    prev = df.iloc[-2]
    trade_date = str(latest["date"])[:10]
    close_val = float(latest["close"])
    prev_close = float(prev["close"])
    pct = round((close_val - prev_close) / prev_close * 100.0, 2) if prev_close else 0.0
    return trade_date, round(close_val, 2), pct


def fetch_etf_basket_net_flow(target_date: str) -> tuple[float, int]:
    """
    通过核心宽基 ETF 场内份额变动 × 收盘价估算当日净流向（亿元）。
    返回: (合计净流向亿元, 成功计算ETF数量)
    """
    total_flow_yi = 0.0
    ok_count = 0

    # 获取基金份额历史（若交易所尚未更新当日份额，则跳过并提示）
    for code, name in CORE_BROAD_ETFS:
        try:
            # 1) 获取日K线收盘价
            hist = ak.fund_etf_hist_em(
                symbol=code,
                period="daily",
                start_date=target_date.replace("-", ""),
                end_date=target_date.replace("-", ""),
                adjust="",
            )
            if hist is None or hist.empty:
                continue
            close_price = float(hist.iloc[-1]["收盘"])

            # 2) 获取ETF场内流通份额历史（上交所/深交所公开份额）
            # 注：不同版本 AKShare 可用 fund_etf_scale_sse / fund_etf_scale_szse 或东方财富份额接口
            share_df = None
            if code.startswith(("51", "56", "58")):
                if hasattr(ak, "fund_etf_scale_sse"):
                    share_df = ak.fund_etf_scale_sse(symbol=code)
            else:
                if hasattr(ak, "fund_etf_scale_szse"):
                    share_df = ak.fund_etf_scale_szse(symbol=code)

            if share_df is None or len(share_df) < 2:
                continue

            # 标准化日期与份额列
            date_col = [c for c in share_df.columns if "日期" in str(c)][0]
            share_col = [c for c in share_df.columns if "份额" in str(c)][0]
            share_df[date_col] = pd.to_datetime(share_df[date_col]).dt.strftime("%Y-%m-%d")
            share_df = share_df.sort_values(date_col).reset_index(drop=True)

            matched = share_df[share_df[date_col] == target_date]
            if matched.empty:
                continue
            idx = matched.index[-1]
            if idx == 0:
                continue

            cur_share = float(share_df.loc[idx, share_col])
            prev_share = float(share_df.loc[idx - 1, share_col])
            # 份额单位通常为万份或份，这里按万份自动识别缩放
            delta_share = cur_share - prev_share
            if abs(cur_share) < 1e7:  # 单位为万份
                flow_yi = (delta_share * 1e4 * close_price) / 1e8
            else:  # 单位为份
                flow_yi = (delta_share * close_price) / 1e8

            total_flow_yi += flow_yi
            ok_count += 1
        except Exception as exc:
            print(f"[WARN] {code} {name} 获取失败: {exc}", file=sys.stderr)

    return round(total_flow_yi, 2), ok_count


def main() -> int:
    payload = json.loads(DATA_FILE.read_text(encoding="utf-8"))
    daily_list: list[dict] = payload.get("daily", [])

    trade_date, ssec_close, ssec_pct = fetch_latest_ssec()
    print(f"[INFO] 最新交易日: {trade_date}, 上证指数: {ssec_close} ({ssec_pct:+.2f}%)")

    flow_yi, ok_count = fetch_etf_basket_net_flow(trade_date)
    if ok_count < 3:
        print(
            f"[INFO] 当日({trade_date})交易所份额数据尚未完整披露（成功 {ok_count}/{len(CORE_BROAD_ETFS)} 只），暂不覆盖。",
            file=sys.stderr,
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
