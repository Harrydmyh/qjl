#!/usr/bin/env python3
"""高退款率开团链接扫描 —— 只出报告，不关链接。

数据源：data/open_profit_cache.json（近 7 天开团链接，open_profit.py 每 30 分钟刷新，
字段 gmv/refund 单位是「分」）。
命中条件（三项同时满足）：成交额 ≥ MIN_GMV 元、单数 ≥ MIN_ORDERS、退款率(refund/gmv) ≥ RATE_THRESHOLD。
输出：
    data/high_refund_report.json   最新一轮的完整名单（按退款率倒序，覆盖写）
    stdout                         摘要（由 refund_scan_runner 追加到 logs/refund_scan.log）
用法：python refund_scan.py [--rate 0.2] [--min-gmv 500] [--min-orders 5]
"""
import argparse
import json
import os
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CACHE = ROOT / "data" / "open_profit_cache.json"
REPORT = ROOT / "data" / "high_refund_report.json"
RATE_THRESHOLD = 0.20
MIN_ORDERS = 5          # 单数太少时退款率会被一两单拉得很高
MIN_GMV = 500.0          # 元；成交太小的单笔全退不具统计意义


def scan(rate=RATE_THRESHOLD, min_gmv=MIN_GMV, min_orders=MIN_ORDERS):
    blob = json.loads(CACHE.read_text(encoding="utf-8"))
    rows = []
    for aid, r in (blob.get("acts") or {}).items():
        gmv = (r.get("gmv") or 0) / 100
        refund = (r.get("refund") or 0) / 100
        if gmv < min_gmv or gmv <= 0 or (r.get("orderNum") or 0) < min_orders:
            continue
        rt = refund / gmv
        if rt >= rate:
            rows.append({
                "actId": str(aid), "owner": r.get("owner") or "", "supplier": r.get("supplier") or "",
                "gmv": round(gmv, 2), "refund": round(refund, 2), "refundRate": round(rt * 100, 1),
                "orderNum": r.get("orderNum"), "name": ((r.get("items") or [{}])[0].get("name") if r.get("items") else "") or "",
            })
    rows.sort(key=lambda x: -x["refundRate"])
    out = {"at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "cacheUpdatedAt": blob.get("updated_at"),
           "rateThreshold": rate, "minGmv": min_gmv, "minOrders": min_orders, "count": len(rows), "rows": rows}
    tmp = REPORT.with_suffix(".tmp")
    tmp.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, REPORT)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rate", type=float, default=RATE_THRESHOLD)
    ap.add_argument("--min-gmv", type=float, default=MIN_GMV)
    ap.add_argument("--min-orders", type=int, default=MIN_ORDERS)
    a = ap.parse_args()
    out = scan(a.rate, a.min_gmv, a.min_orders)
    print(f"[{out['at']}] 高退款率链接 {out['count']} 条（退款率≥{a.rate:.0%}、成交≥{a.min_gmv:.0f}元、单数≥{a.min_orders}；缓存 {out['cacheUpdatedAt']}）")
    for r in out["rows"][:30]:
        print(f"  {r['actId']} {r['owner']} 成交{r['gmv']}元 {r['orderNum']}单 退款{r['refund']}元 退款率{r['refundRate']}% {r['supplier']} {r['name'][:24]}")


if __name__ == "__main__":
    main()
