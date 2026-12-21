#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""发货异常监控：超时未发货 + 物流异常（清晰分类 + 严格去重）。

接口来自 发货.chlz，状态码字典与异常判定来自小程序源码 appservice.app.js。
用法：
  /opt/homebrew/bin/python3 shipping_check.py
"""
from __future__ import annotations

import datetime
import json
import os
from collections import Counter, defaultdict
from typing import Any

import requests

HERE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(HERE, "data")
BASE = "https://apipro.qunjielong.com"
APP_ID = "wx059cd327295ab444"
DEFAULT_GH = "PspU4o9_bsxkBH0_6c6cef00"  # 汤团

# 官方物流状态码中文字典（来自 appservice.app.js）
LOGISTICS_STATUS_MAP: dict[int, str] = {
    0: "在途", 1001: "到达派件城市", 1002: "干线", 1003: "转递",
    1: "揽收", 101: "已下单", 102: "待揽收", 103: "已揽收",
    2: "疑难", 201: "超时未签收", 202: "超时未更新", 203: "拒收",
    204: "派件异常", 205: "柜或驿站超时未取", 206: "无法联系",
    207: "超区", 208: "滞留", 209: "破损", 210: "销单",
    3: "签收", 301: "本人签收", 302: "派件异常后签收", 303: "代签", 304: "投柜或站签收",
    4: "退签", 401: "已销单",
    5: "派件", 501: "投柜或驿站",
    6: "退回", 7: "转投", 8: "清关",
    10: "待清关", 11: "清关中", 12: "已清关", 13: "清关异常", 14: "拒签",
    9993: "团长标记", 9994: "其他异常", 9995: "待提货",
    9996: "单号异常警告", 9997: "长时间未揽收", 9998: "单号异常", 9999: "已发货",
}

ABNORMAL_CODES: set[int] = {
    13, 14, 2, 201, 202, 203, 204, 205, 206, 207, 208, 209, 210,
    9993, 9994, 9996, 9997, 9998,
}

# 细分类定义（顺序即展示顺序，互斥）
CATEGORY_DEFS: list[tuple[str, str, str]] = [
    ("timeout_severe", "严重超时(≥48h)", "timeout"),
    ("timeout_partial", "部分发货超时", "timeout"),
    ("timeout_normal", "普通超时(<48h)", "timeout"),
    ("abn_uncollected", "长时间未揽收", "abnormal"),
    ("abn_waybill", "单号异常", "abnormal"),
    ("abn_delivery", "派件/滞留/拒收", "abnormal"),
    ("abn_other", "其他/团长标记", "abnormal"),
]
CATEGORY_LABELS = {k: lbl for k, lbl, _ in CATEGORY_DEFS}


def _load_creds(gh_id: str = "") -> tuple[dict[str, str], str]:
    tok = (os.environ.get("QJL_TOKEN") or "").strip()
    uid = ""
    cfg_gh = ""
    for fn in ("config.json", "open_account.json"):
        p = os.path.join(DATA_DIR, fn)
        if not os.path.exists(p):
            continue
        try:
            d = json.load(open(p, encoding="utf-8"))
        except Exception:
            continue
        if not tok and d.get("auth_token"):
            tok = str(d["auth_token"]).strip()
        if not uid and d.get("uid"):
            uid = str(d["uid"]).strip()
        if not cfg_gh and d.get("gh_id"):
            cfg_gh = str(d["gh_id"]).strip()
    headers = {
        "Host": "apipro.qunjielong.com",
        "Authorization": tok,
        "appid": APP_ID,
        "client-version": "6.3.06",
        "companyId": "190",
        "content-type": "application/json",
        "device-type": "10",
        "feature-tag": "f0000",
        "uid": uid or "164779047",
        "version": "3.0.0",
        "charset": "utf-8",
    }
    return headers, (gh_id.strip() or DEFAULT_GH or cfg_gh)


def _session() -> requests.Session:
    s = requests.Session()
    s.trust_env = False
    s.proxies.clear()
    return s


def _iso_utc(dt: datetime.datetime) -> str:
    return dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _fmt_ms(ms: Any) -> str:
    if not ms:
        return ""
    try:
        tz = datetime.timezone(datetime.timedelta(hours=8))
        return datetime.datetime.fromtimestamp(int(ms) / 1000.0, tz=tz).strftime("%m-%d %H:%M")
    except Exception:
        return ""


def _classify_order(order: dict[str, Any], source: str) -> str:
    if source == "timeout":
        if order.get("logisticsNo"):
            return "timeout_partial"
        if (order.get("overdueHours") or 0) >= 48:
            return "timeout_severe"
        return "timeout_normal"
    sc = order.get("statusCode")
    if sc == 9997:
        return "abn_uncollected"
    if sc in (9996, 9998):
        return "abn_waybill"
    if sc in (2, 13, 14, 201, 202, 203, 204, 205, 206, 207, 208, 209, 210):
        return "abn_delivery"
    return "abn_other"


def _parse_order(it: dict[str, Any], now_ms: int, source: str = "timeout") -> dict[str, Any]:
    sup = ((it.get("superiorGhHomeInfo") or {}).get("ghName") or "").strip() or "自营/未知"
    deadline_ms = it.get("deliveryDeadline") or 0
    overdue_h = round((now_ms - int(deadline_ms)) / 3600000.0, 1) if deadline_ms and now_ms > int(deadline_ms) else 0.0

    last_log = (it.get("lastLogisticsDTO") or [None])[0] or {}
    lt = last_log.get("lastestTrack") or {}
    sc_raw = lt.get("statusCode")
    try:
        sc = int(sc_raw) if sc_raw is not None and str(sc_raw).strip() != "" else None
    except Exception:
        sc = None
    status_text = LOGISTICS_STATUS_MAP.get(sc, "") if sc is not None else ""
    if not status_text and it.get("logisticsExceptionReason"):
        status_text = str(it["logisticsExceptionReason"])

    is_abnormal = bool(
        sc in ABNORMAL_CODES
        and it.get("seqStatus") != 8
        and it.get("orderRefundStatus") != 20
    )

    items = it.get("orderCertificateOfItemDTOS") or []
    goods_title = ""
    if items:
        goods_title = str(items[0].get("goodsName") or items[0].get("title") or "").strip()
    if not goods_title:
        goods_title = str(it.get("activityName") or "").replace("\u200b", "").strip()[:36]

    rec = {
        "orderNo": str(it.get("orderNo") or ""),
        "actId": str(it.get("actId") or ""),
        "goods": goods_title[:42],
        "supplier": sup,
        "payYuan": round((it.get("payAmount") or 0) / 100.0, 2),
        "takePartTime": str(it.get("takePartTime") or ""),
        "deadline": _fmt_ms(deadline_ms),
        "overdueHours": overdue_h,
        "seqStatus": it.get("seqStatus"),
        "orderRefundStatus": it.get("orderRefundStatus"),
        "logisticsCompany": str(it.get("logisticsCompany") or last_log.get("logisticsCompany") or ""),
        "logisticsNo": str(it.get("logisticsNo") or last_log.get("logisticsNo") or ""),
        "statusCode": sc,
        "statusText": status_text or (lt.get("status") or ""),
        "trackContext": str(lt.get("context") or it.get("logisticsExceptionReason") or ""),
        "trackTime": str(lt.get("ftime") or ""),
        "isAbnormal": is_abnormal,
        "source": source,
    }
    rec["category"] = _classify_order(rec, source)
    rec["categoryLabel"] = CATEGORY_LABELS.get(rec["category"], rec["category"])
    return rec


def _fetch_pages(s: requests.Session, headers: dict[str, str], body_base: dict[str, Any],
                 max_pages: int = 6, page_size: int = 50) -> tuple[list[dict[str, Any]], int]:
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    total = 0
    for page in range(1, max_pages + 1):
        url = f"{BASE}/order-certificate/api/mina/homepage_certificate/query_order_certificate_list?page={page}&pageSize={page_size}"
        r = s.post(url, json=body_base, headers=headers, timeout=25).json()
        if r.get("code") == 403:
            raise RuntimeError(r.get("msg") or "登录凭证已过期，请在「自动开团」Tab 更新 Token")
        d = r.get("data") or {}
        lst = d.get("entityList") or []
        pi = d.get("pageInfo") or {}
        if page == 1:
            total = int(pi.get("totalCounts") or 0)
        if not lst:
            break
        for it in lst:
            ono = str(it.get("orderNo") or "")
            if ono and ono in seen:
                continue
            if ono:
                seen.add(ono)
            out.append(it)
        if len(out) >= total or len(lst) < page_size:
            break
    return out, total


def _dedup_orders(timeout_orders: list[dict[str, Any]], abnormal_orders: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """跨源按 orderNo 严格去重；若同一单同时命中两边，保留更具体的异常分类。"""
    by_no: dict[str, dict[str, Any]] = {}
    for o in timeout_orders:
        ono = o["orderNo"]
        if ono and ono not in by_no:
            by_no[ono] = o
    for o in abnormal_orders:
        ono = o["orderNo"]
        if not ono:
            continue
        if ono in by_no:
            o = dict(o)
            o["alsoTimeout"] = True
        by_no[ono] = o
    return list(by_no.values())


def fetch_shipping_exceptions(gh_id: str = "", days: int = 90) -> dict[str, Any]:
    headers, target_gh = _load_creds(gh_id)
    if not headers.get("Authorization"):
        raise RuntimeError("未找到 Token，请先在「自动开团」Tab 填写保存")

    s = _session()
    now_dt = datetime.datetime.now(datetime.timezone.utc)
    now_ms = int(now_dt.timestamp() * 1000)
    begin_dt = now_dt - datetime.timedelta(days=max(1, min(int(days or 90), 180)))
    base_body = {
        "beginTime": _iso_utc(begin_dt),
        "endTime": _iso_utc(now_dt + datetime.timedelta(hours=1)),
        "orderManagerType": 0,
        "ghId": target_gh,
        "keyword": "",
        "tagType": 0,
        "ghViewType": 10,
        "logisticsModel": 0,
    }

    # 1. 一级统计
    stat_r = s.post(
        f"{BASE}/order-certificate/api/mina/homepage_certificate/query_order_certificate_stat",
        json=base_body, headers=headers, timeout=25,
    ).json()
    if stat_r.get("code") == 403:
        raise RuntimeError(stat_r.get("msg") or "登录凭证已过期，请在「自动开团」Tab 更新 Token")
    stat = stat_r.get("data") or {}

    # 2. 超时未发货（timeoutPeriod=10）
    timeout_body = dict(base_body, timeoutPeriod=10, sortType=0)
    raw_timeout, timeout_total = _fetch_pages(s, headers, timeout_body, max_pages=6, page_size=50)
    timeout_orders = [_parse_order(x, now_ms, source="timeout") for x in raw_timeout]

    # 3. 物流异常（logisticsPushStatus=[70, 80, 90] 再按官方规则过滤已取消/全额退款）
    abn_body = dict(base_body, logisticsPushStatus=[70, 80, 90], sortType=0)
    raw_abn, abn_raw_total = _fetch_pages(s, headers, abn_body, max_pages=6, page_size=50)
    abnormal_orders = [o for o in (_parse_order(x, now_ms, source="abnormal") for x in raw_abn) if o["isAbnormal"]]

    # 4. 跨源严格按 orderNo 去重
    all_orders = _dedup_orders(timeout_orders, abnormal_orders)
    all_orders.sort(key=lambda x: (0 if x["category"] == "timeout_severe" else 1 if x["source"] == "timeout" else 2, -x["overdueHours"]))
    dup_removed = (len(timeout_orders) + len(abnormal_orders)) - len(all_orders)

    # 5. 分类统计
    cat_counts = Counter(o["category"] for o in all_orders)
    cat_sups: dict[str, set[str]] = defaultdict(set)
    for o in all_orders:
        cat_sups[o["category"]].add(o["supplier"])
    categories = [
        {"key": k, "label": lbl, "group": grp, "count": cat_counts.get(k, 0), "suppliers": len(cat_sups.get(k, set()))}
        for k, lbl, grp in CATEGORY_DEFS
    ]

    # 6. 按上游供应商汇总（只做清晰分类计数，无催单文案）
    sup_map: dict[str, dict[str, Any]] = defaultdict(lambda: {
        "supplier": "", "timeout_severe": 0, "timeout_other": 0,
        "abn_uncollected": 0, "abn_other": 0, "total": 0,
    })
    for o in all_orders:
        rec = sup_map[o["supplier"]]
        rec["supplier"] = o["supplier"]
        cat = o["category"]
        if cat == "timeout_severe":
            rec["timeout_severe"] += 1
        elif cat.startswith("timeout_"):
            rec["timeout_other"] += 1
        elif cat == "abn_uncollected":
            rec["abn_uncollected"] += 1
        else:
            rec["abn_other"] += 1
        rec["total"] += 1
    suppliers = sorted(sup_map.values(), key=lambda x: (-x["total"], -x["timeout_severe"], -x["abn_uncollected"]))

    return {
        "ok": True,
        "ghId": target_gh,
        "days": days,
        "fetchedAt": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "stat": {
            "unSentCount": int(stat.get("unSentCount") or 0),
            "partSentCount": int(stat.get("partSentCount") or 0),
            "timedOutCount": int(stat.get("timedOutCount") or timeout_total),
            "aboutToTimeOutCount": int(stat.get("aboutToTimeOutCount") or 0),
            "abnormalLogisticsCount": int(stat.get("abnormalLogisticsCount") or len(abnormal_orders)),
            "abnormalRawTotal": abn_raw_total,
            "dedupTotal": len(all_orders),
            "dupRemoved": dup_removed,
        },
        "categories": categories,
        "orders": all_orders,
        "suppliers": suppliers,
    }


if __name__ == "__main__":
    res = fetch_shipping_exceptions()
    print("概览:", res["stat"])
    print("分类:", [(c["label"], c["count"]) for c in res["categories"] if c["count"]])
    for sp in res["suppliers"][:10]:
        print(f"  {sp['supplier']}: 严重超时 {sp['timeout_severe']} / 普通超时 {sp['timeout_other']} / 未揽收 {sp['abn_uncollected']} / 其他异常 {sp['abn_other']}")
