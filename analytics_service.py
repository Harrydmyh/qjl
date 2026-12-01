"""实时经营分析、供应商/团长数据查询、活跃度评估与 Excel 报表导出"""

from __future__ import annotations

import io
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

import core

TZ_CN = timezone(timedelta(hours=8))

AS_STATUS_TEXT = {
    10: "待处理",
    20: "待买家处理",
    30: "已取消",
    40: "已拒绝",
    50: "待平台介入",
    60: "已关闭",
    61: "待举证",
    63: "平台处理中",
    120: "已完成",
}
AS_TYPE_TEXT = {1: "仅退款", 2: "退货退款", 3: "换货"}
AS_ACTIVE_STATUSES = [10, 20, 50, 61, 63]

# 阶段预设映射：
# - date_tag: /ghdata-biz/api/ghData/query 的 dateTag 参数
# - data_type: queryHelpSaleHeadData / queryPageGhGoodsRank 的 dataType 参数
# - days: 订单凭证接口 (gh_order_query_superior_list / query_order_certificate_stat) 的默认回溯天数
STAGE_PRESETS = {
    "today": {"label": "今日实时", "date_tag": "today", "data_type": 10, "days": 1},
    "yesterday": {"label": "昨日", "date_tag": "yesterday", "data_type": 20, "days": 2},
    "7d": {"label": "近7天", "date_tag": "last7", "data_type": 30, "days": 7},
    "30d": {"label": "近30天", "date_tag": "last30", "data_type": 40, "days": 30},
    "all": {"label": "累计/近90天", "date_tag": "last30", "data_type": 50, "days": 90},
}


def _fen_to_yuan(v: Any) -> float:
    try:
        return round(float(v or 0) / 100.0, 2)
    except (TypeError, ValueError):
        return 0.0


def _to_float(v: Any, default: float = 0.0) -> float:
    try:
        return float(v) if v is not None else default
    except (TypeError, ValueError):
        return default


def _to_int(v: Any, default: int = 0) -> int:
    try:
        return int(float(v)) if v is not None else default
    except (TypeError, ValueError):
        return default


def _resolve_time_range(
    stage: str = "today",
    begin_date: str = "",
    end_date: str = "",
) -> tuple[str, str]:
    """将日期或阶段转换为群接龙订单凭证接口所需的 UTC ISO 时间字符串。"""
    now_cn = datetime.now(TZ_CN)
    if begin_date and end_date:
        b_dt = datetime.strptime(begin_date, "%Y-%m-%d").replace(tzinfo=TZ_CN)
        e_dt = datetime.strptime(end_date, "%Y-%m-%d").replace(
            hour=23, minute=59, second=59, tzinfo=TZ_CN
        )
    else:
        preset = STAGE_PRESETS.get(stage, STAGE_PRESETS["today"])
        days = preset["days"]
        if stage == "today":
            b_dt = now_cn.replace(hour=0, minute=0, second=0, microsecond=0)
            e_dt = now_cn.replace(hour=23, minute=59, second=59, microsecond=0)
        elif stage == "yesterday":
            y = now_cn - timedelta(days=1)
            b_dt = y.replace(hour=0, minute=0, second=0, microsecond=0)
            e_dt = y.replace(hour=23, minute=59, second=59, microsecond=0)
        else:
            b_dt = (now_cn - timedelta(days=days - 1)).replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            e_dt = now_cn.replace(hour=23, minute=59, second=59, microsecond=0)

    b_utc = b_dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    e_utc = e_dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    return b_utc, e_utc


def _post_json(session, headers, path: str, payload: dict, timeout: int = 12) -> dict:
    url = f"{core.BASE_URL}{path}"
    resp = session.post(url, headers=headers, json=payload, timeout=timeout)
    resp.raise_for_status()
    return resp.json()


def _get_json(session, headers, path: str, timeout: int = 12) -> dict:
    url = f"{core.BASE_URL}{path}"
    resp = session.get(url, headers=headers, timeout=timeout)
    resp.raise_for_status()
    return resp.json()


def _extract_ghdata_points(res: dict) -> dict[str, float]:
    out: dict[str, float] = {}
    items = (res.get("data") or {}).get("list") or []
    for item in items:
        name = item.get("dataName")
        pts = (item.get("result") or {}).get("pointData") or []
        if name and pts:
            out[name] = _to_float(pts[0], 0.0)
    return out


def _resolve_date_tag(stage: str = "today", begin_date: str = "", end_date: str = "") -> str:
    """将阶段或自定义日期区间映射为 ghData/query 支持的 DateTagEnum。"""
    if begin_date and end_date:
        try:
            now_cn = datetime.now(TZ_CN).date()
            b_d = datetime.strptime(begin_date, "%Y-%m-%d").date()
            e_d = datetime.strptime(end_date, "%Y-%m-%d").date()
            if b_d == e_d == now_cn:
                return "today"
            if b_d == e_d == (now_cn - timedelta(days=1)):
                return "yesterday"
            span = (e_d - b_d).days + 1
            return "last7" if span <= 7 else "last30"
        except ValueError:
            pass
    return STAGE_PRESETS.get(stage, STAGE_PRESETS["today"])["date_tag"]


def fetch_overview(
    session,
    headers,
    gh_id: str,
    stage: str = "today",
    begin_date: str = "",
    end_date: str = "",
) -> dict:
    """查询经营大盘指标与下游团长整体活跃度指标。"""
    date_tag = _resolve_date_tag(stage, begin_date, end_date)

    trade_payload = {
        "module": "trade",
        "ghId": gh_id,
        "ghViewType": 10,
        "resultMode": "point",
        "dataNames": [
            "orderNum", "realPrice", "commissionIn", "commissionOut",
            "buyerNum", "salesPrice", "orderRefundAmount", "customPrice",
            "memberAfterBuyingRate", "newBuyerNum", "exchangeOrderNum",
            "income", "supplyCompanyFeeIn", "refundAmount",
        ],
        "dateTag": date_tag,
    }
    sub_payload = {
        "ghId": gh_id,
        "ghViewType": 10,
        "resultMode": "point",
        "dataNames": [
            "totalSubGroupGhNum", "openActSubGroupGhNum", "subGroupGhRate",
            "noOpenActSubGroupGhNum", "hasOrderSubGroupGhNum", "hasOrderSubGroupGhRate",
            "newSubGroupGhNum", "subGroupAfterBuyingRate", "visitUserNum",
            "totalFollowGroupGhNum", "newFollowGroupGhNum", "followGroupGhRate",
        ],
        "dateTag": date_tag,
    }

    r_trade = _post_json(session, headers, "/ghdata-biz/api/ghData/query", trade_payload)
    if r_trade.get("code") != 200:
        return {"ok": False, "code": r_trade.get("code"), "msg": r_trade.get("msg") or "查询交易大盘失败"}

    r_sub = _post_json(session, headers, "/ghdata-biz/api/ghData/query", sub_payload)
    daily_res = {}
    try:
        daily_res = _get_json(
            session, headers, f"/order-cert/api/mina/group-order/get_group_daliy_amount/{gh_id}"
        )
    except Exception:
        pass

    pts = _extract_ghdata_points(r_trade)
    sub_pts = _extract_ghdata_points(r_sub) if r_sub.get("code") == 200 else {}
    daily_data = (daily_res.get("data") or {}) if daily_res.get("code") == 200 else {}

    return {
        "ok": True,
        "date_tag": date_tag,
        "trade": {
            "sales_yuan": _fen_to_yuan(pts.get("salesPrice", 0)),
            "real_yuan": _fen_to_yuan(pts.get("realPrice", 0)),
            "income_yuan": _fen_to_yuan(pts.get("income", 0)),
            "commission_in_yuan": _fen_to_yuan(pts.get("commissionIn", 0)),
            "commission_out_yuan": _fen_to_yuan(pts.get("commissionOut", 0)),
            "service_fee_out_yuan": _fen_to_yuan(pts.get("serviceFeeOut", 0)),
            "refund_yuan": _fen_to_yuan(pts.get("orderRefundAmount", 0)),
            "custom_price_yuan": _fen_to_yuan(pts.get("customPrice", 0)),
            "order_num": _to_int(pts.get("orderNum", 0)),
            "refund_order_num": _to_int(pts.get("refundOrderNum", 0)),
            "buyer_num": _to_int(pts.get("buyerNum", 0)),
            "new_buyer_num": _to_int(pts.get("newBuyerNum", 0)),
            "visit_user_num": _to_int(pts.get("visitUserNum", 0)),
            "conversion_rate": round(_to_float(pts.get("conversionRate", 0)), 2),
        },
        "daily_realtime": {
            "daily_income_yuan": _fen_to_yuan(daily_data.get("dailyIncome", 0)),
            "daily_order_count": _to_int(daily_data.get("dailyOrderCount", 0)),
            "wait_get_commission_yuan": _fen_to_yuan(daily_data.get("groupWaitGetCommission", 0)),
            "frozen_commission_yuan": _fen_to_yuan(daily_data.get("frozenCommission", 0)),
        },
        "downstream_macro": {
            "total_sub_gh": _to_int(sub_pts.get("totalSubGroupGhNum", 0)),
            "open_act_sub_gh": _to_int(sub_pts.get("openActSubGroupGhNum", 0)),
            "no_open_act_sub_gh": _to_int(sub_pts.get("noOpenActSubGroupGhNum", 0)),
            "has_order_sub_gh": _to_int(sub_pts.get("hasOrderSubGroupGhNum", 0)),
            "new_sub_gh": _to_int(sub_pts.get("newSubGroupGhNum", 0)),
            "sub_open_rate": round(_to_float(sub_pts.get("subGroupGhRate", 0)), 2),
            "sub_order_rate": round(_to_float(sub_pts.get("hasOrderSubGroupGhRate", 0)), 2),
            "total_follow_gh": _to_int(sub_pts.get("totalFollowGroupGhNum", 0)),
            "follow_rate": round(_to_float(sub_pts.get("followGroupGhRate", 0)), 2),
        },
    }


def fetch_suppliers(
    session,
    headers,
    gh_id: str,
    begin_utc: str,
    end_utc: str,
    stat_limit: int = 30,
) -> dict:
    """查询时间范围内的供应商（上游供货团长）订单汇总及前 N 名履约明细。"""
    sup_payload = {
        "ghId": gh_id,
        "ghViewType": 10,
        "keyword": "",
        "orderManagerType": 0,
        "query": {
            "beginTime": begin_utc,
            "endTime": end_utc,
            "orderManagerType": 0,
            "ghId": gh_id,
            "ghViewType": 10,
        },
    }
    r = _post_json(
        session,
        headers,
        "/order-certificate/api/mina/homepage_certificate/gh_order_query_superior_list",
        sup_payload,
    )
    if r.get("code") != 200:
        return {"ok": False, "code": r.get("code"), "msg": r.get("msg") or "查询供应商列表失败"}

    raw_list = r.get("data") or []
    suppliers = [
        {
            "ghId": item.get("ghId", ""),
            "ghName": item.get("ghName", "") or "未命名供应商",
            "orderCount": _to_int(item.get("orderCount", 0)),
            "activate": bool(item.get("activate", True)),
            "stat": None,
        }
        for item in raw_list
        if (item.get("ghName") or "").strip() != "自有商品"
    ]

    # 整体订单履约统计
    overall_stat = {}
    try:
        r_all = _post_json(
            session,
            headers,
            "/order-certificate/api/mina/homepage_certificate/query_order_certificate_stat",
            {
                "beginTime": begin_utc,
                "endTime": end_utc,
                "orderManagerType": 0,
                "ghId": gh_id,
                "keyword": "",
                "tagType": 0,
                "ghViewType": 10,
                "logisticsModel": 0,
            },
        )
        if r_all.get("code") == 200:
            overall_stat = r_all.get("data") or {}
    except Exception:
        pass

    # 并发拉取 Top N 供应商的履约状态明细 + 采购/退款金额
    top_targets = suppliers[: max(0, min(stat_limit, len(suppliers)))]
    if top_targets:
        def _fetch_one(sup: dict):
            base_q = {
                "beginTime": begin_utc,
                "endTime": end_utc,
                "orderManagerType": 0,
                "superiorGhId": sup["ghId"],
                "ghId": gh_id,
                "keyword": "",
                "tagType": 0,
                "ghViewType": 10,
                "logisticsModel": 0,
            }
            res = _post_json(
                session,
                headers,
                "/order-certificate/api/mina/homepage_certificate/query_order_certificate_stat",
                base_q,
                timeout=8,
            )
            stat_data = res.get("data") if res.get("code") == 200 else None

            pay_fen = 0
            ref_fen = 0
            fetched = 0
            total_cnt = sup["orderCount"]
            estimated = False
            for pg in range(1, 4):
                r_lst = _post_json(
                    session,
                    headers,
                    f"/order-certificate/api/mina/homepage_certificate/query_order_certificate_list?page={pg}&pageSize=200",
                    base_q,
                    timeout=10,
                )
                if r_lst.get("code") != 200:
                    break
                d_lst = r_lst.get("data") or {}
                batch = d_lst.get("entityList") or []
                total_cnt = _to_int((d_lst.get("pageInfo") or {}).get("totalCounts"), total_cnt)
                for o in batch:
                    pay_fen += _to_int(o.get("payAmount") or o.get("realPrice") or 0)
                    ref_fen += _to_int(o.get("refundAmount") or 0)
                fetched += len(batch)
                if fetched >= total_cnt or len(batch) < 200:
                    break
            if fetched > 0 and total_cnt > fetched:
                scale = total_cnt / fetched
                pay_fen = int(round(pay_fen * scale))
                ref_fen = int(round(ref_fen * scale))
                estimated = True

            return sup["ghId"], {
                "stat": stat_data,
                "purchaseYuan": _fen_to_yuan(pay_fen),
                "orderRefundYuan": _fen_to_yuan(ref_fen),
                "purchaseEstimated": estimated,
            }

        with ThreadPoolExecutor(max_workers=10) as pool:
            futs = [pool.submit(_fetch_one, s) for s in top_targets]
            extra_map = {}
            for fut in as_completed(futs):
                try:
                    sid, sdata = fut.result()
                    extra_map[sid] = sdata
                except Exception:
                    pass
        for s in suppliers:
            if s["ghId"] in extra_map:
                info = extra_map[s["ghId"]]
                s["stat"] = info["stat"]
                s["purchaseYuan"] = info["purchaseYuan"]
                s["orderRefundYuan"] = info["orderRefundYuan"]
                s["purchaseEstimated"] = info["purchaseEstimated"]
            else:
                s["purchaseYuan"] = None
                s["orderRefundYuan"] = None
                s["purchaseEstimated"] = False

    return {
        "ok": True,
        "total_suppliers": len(suppliers),
        "total_orders": sum(s["orderCount"] for s in suppliers),
        "total_purchase_yuan": round(sum(s.get("purchaseYuan") or 0.0 for s in suppliers), 2),
        "overall_stat": overall_stat,
        "suppliers": suppliers,
    }


def fetch_supplier_detail(
    session,
    headers,
    gh_id: str,
    superior_gh_id: str,
    begin_utc: str,
    end_utc: str,
    page_size: int = 20,
) -> dict:
    """查询单个供应商的履约统计与最新订单凭证列表。"""
    base_q = {
        "beginTime": begin_utc,
        "endTime": end_utc,
        "orderManagerType": 0,
        "superiorGhId": superior_gh_id,
        "ghId": gh_id,
        "keyword": "",
        "tagType": 0,
        "ghViewType": 10,
        "logisticsModel": 0,
    }
    r_stat = _post_json(
        session,
        headers,
        "/order-certificate/api/mina/homepage_certificate/query_order_certificate_stat",
        base_q,
    )
    r_list = _post_json(
        session,
        headers,
        f"/order-certificate/api/mina/homepage_certificate/query_order_certificate_list?page=1&pageSize={page_size}",
        base_q,
    )
    if r_stat.get("code") != 200:
        return {"ok": False, "msg": r_stat.get("msg") or "查询供应商履约状态失败"}

    orders_raw = ((r_list.get("data") or {}).get("entityList") or []) if r_list.get("code") == 200 else []
    orders = [
        {
            "orderNo": o.get("orderNo", ""),
            "takePartTime": o.get("takePartTime", ""),
            "nickName": o.get("nickName", ""),
            "linkName": o.get("linkName", ""),
            "actNo": o.get("actNo", ""),
            "logisticsStatus": o.get("logisticsStatus"),
            "seqStatus": o.get("seqStatus"),
            "realPriceYuan": _fen_to_yuan(o.get("payAmount") or o.get("realPrice") or o.get("payPrice") or 0),
            "refundYuan": _fen_to_yuan(o.get("refundAmount") or 0),
        }
        for o in orders_raw
    ]
    return {
        "ok": True,
        "stat": r_stat.get("data") or {},
        "orders": orders,
    }


def _score_leader(
    item: dict,
    max_orders: float,
    max_gmv: float,
    max_acts: float,
    today_names: set[str],
) -> tuple[int, str, str]:
    """计算下游团长活跃度指数 (0-100)、分层等级与维护建议。"""
    orders = _to_float(item.get("orderNum", 0))
    gmv = _to_float(item.get("helpGmv") or item.get("gmv") or 0)
    acts = _to_float(item.get("actNum", 0))
    gmv_per_act = _to_float(item.get("gmvPerActNum", 0))
    name = item.get("helpSaleHeadName", "")

    # 归一化得分：订单权重 35 + GMV权重 35 + 开团活跃权重 15 + 当日有动销加分 15
    s_orders = min(1.0, (orders / max_orders) ** 0.5) * 35 if max_orders > 0 else 0.0
    s_gmv = min(1.0, (gmv / max_gmv) ** 0.5) * 35 if max_gmv > 0 else 0.0
    s_acts = min(1.0, (acts / max_acts) ** 0.5) * 15 if max_acts > 0 else 0.0
    s_today = 15.0 if name in today_names else 0.0

    score = int(round(min(100.0, s_orders + s_gmv + s_acts + s_today)))

    if score >= 80:
        tier = "S"
        advice = "核心头部团长：维持高频新品优先推送，提供专属高佣/锁库存政策，定期1v1复盘爆品需求。"
    elif score >= 60:
        tier = "A"
        advice = "活跃骨干团长：开团与出单稳定，建议推送高毛利爆品清单及主图/话术素材包，进一步放大单团GMV。"
    elif score >= 35:
        if acts > 0 and gmv_per_act < 3000:
            tier = "B"
            advice = "潜力成长团长：有开团意愿但单团产出偏低，建议推荐高转化刚需引流品并指导优化开团时间。"
        else:
            tier = "B"
            advice = "潜力成长团长：近期动销有提升空间，建议定向推送本周榜单Top20爆款及佣金激励。"
    else:
        if name not in today_names and orders > 0:
            tier = "C"
            advice = "沉睡预警团长：有历史出单但当日无动销，建议及时企微/群内触达激活，推送限时爆款或试吃/样品支持。"
        else:
            tier = "C"
            advice = "低活跃团长：开团与出单均较低，建议纳入批量触达名单，用低门槛高复购日用品破冰。"

    return score, tier, advice


def fetch_leaders(
    session,
    headers,
    gh_id: str,
    stage: str = "today",
    order_field: str = "orderNum",
    limit: int = 100,
) -> dict:
    """查询下游团长销售排行并计算活跃度指数与维护建议。"""
    preset = STAGE_PRESETS.get(stage, STAGE_PRESETS["today"])
    data_type = preset["data_type"]

    r = _post_json(
        session,
        headers,
        "/ghdata-biz/api/ghData/queryHelpSaleHeadData",
        {
            "dataType": data_type,
            "limit": limit,
            "ghId": gh_id,
            "orderField": order_field,
        },
    )
    if r.get("code") != 200:
        return {"ok": False, "code": r.get("code"), "msg": r.get("msg") or "查询团长排行失败"}

    raw_list = (r.get("data") or {}).get("helpSaleGhList") or []

    # 若当前不是查今日，额外拉一次今日榜用于判断「今日是否有动销」
    today_names: set[str] = set()
    if data_type == 10:
        today_names = {x.get("helpSaleHeadName", "") for x in raw_list if _to_int(x.get("orderNum", 0)) > 0}
    else:
        try:
            r_today = _post_json(
                session,
                headers,
                "/ghdata-biz/api/ghData/queryHelpSaleHeadData",
                {"dataType": 10, "limit": 100, "ghId": gh_id, "orderField": "orderNum"},
                timeout=8,
            )
            if r_today.get("code") == 200:
                for x in (r_today.get("data") or {}).get("helpSaleGhList") or []:
                    if _to_int(x.get("orderNum", 0)) > 0:
                        today_names.add(x.get("helpSaleHeadName", ""))
        except Exception:
            pass

    max_orders = max((_to_float(x.get("orderNum", 0)) for x in raw_list), default=1.0) or 1.0
    max_gmv = max((_to_float(x.get("helpGmv") or x.get("gmv") or 0) for x in raw_list), default=1.0) or 1.0
    max_acts = max((_to_float(x.get("actNum", 0)) for x in raw_list), default=1.0) or 1.0

    leaders = []
    tier_counts = {"S": 0, "A": 0, "B": 0, "C": 0}
    for idx, item in enumerate(raw_list, start=1):
        score, tier, advice = _score_leader(item, max_orders, max_gmv, max_acts, today_names)
        tier_counts[tier] += 1
        logo = (item.get("helpSaleHeadLogoUrl") or "").lstrip("/")
        if logo and not logo.startswith("http"):
            logo = f"https://img.qunjielong.com/{logo}"
        leaders.append({
            "rank": idx,
            "name": item.get("helpSaleHeadName") or "未命名团长",
            "logo": logo,
            "orderNum": _to_int(item.get("orderNum", 0)),
            "gmvYuan": _fen_to_yuan(item.get("gmv", 0)),
            "helpGmvYuan": _fen_to_yuan(item.get("helpGmv", 0)),
            "commissionYuan": _fen_to_yuan(item.get("commission", 0)),
            "actNum": _to_int(item.get("actNum", 0)),
            "gmvPerActYuan": _fen_to_yuan(item.get("gmvPerActNum", 0)),
            "activeToday": (item.get("helpSaleHeadName") or "") in today_names,
            "activityScore": score,
            "tier": tier,
            "advice": advice,
        })

    return {
        "ok": True,
        "data_type": data_type,
        "count": len(leaders),
        "tier_counts": tier_counts,
        "leaders": leaders,
    }


def fetch_goods_rank(
    session,
    headers,
    gh_id: str,
    stage: str = "today",
    order_field: str = "buyQuantity",
    page_size: int = 100,
    gh_view_type: int = 10,
) -> dict:
    """查询产品销量/GMV排行数据（自动翻页拉取最多 page_size 条，支持全部/自营视角）。"""
    preset = STAGE_PRESETS.get(stage, STAGE_PRESETS["today"])
    data_type = preset["data_type"]

    api_order_field = "realPrice" if order_field == "gmv" else order_field

    raw_list: list[dict] = []
    seen_ids: set[Any] = set()
    per_page = 30
    max_pages = max(1, (page_size + per_page - 1) // per_page)
    for pg in range(1, max_pages + 1):
        r = _post_json(
            session,
            headers,
            "/ghdata-biz/api/ghData/queryPageGhGoodsRank",
            {
                "dataType": data_type,
                "pageSize": per_page,
                "ghViewType": gh_view_type,
                "page": pg,
                "ghId": gh_id,
                "orderField": api_order_field,
            },
        )
        if r.get("code") != 200:
            if pg == 1:
                return {"ok": False, "code": r.get("code"), "msg": r.get("msg") or "查询产品排行失败"}
            break
        batch = (r.get("data") or {}).get("entityList") or []
        if not batch:
            break
        for g in batch:
            gid = g.get("goodsId")
            if gid in seen_ids:
                continue
            seen_ids.add(gid)
            raw_list.append(g)
            if len(raw_list) >= page_size:
                break
        if len(raw_list) >= page_size or len(batch) < per_page:
            break

    goods = []
    for idx, g in enumerate(raw_list[:page_size], start=1):
        pic = (g.get("picture") or "").lstrip("/")
        if pic and not pic.startswith("http"):
            pic = f"https://img.qunjielong.com/{pic}"
        goods.append({
            "rank": idx,
            "goodsId": g.get("goodsId"),
            "goodsName": g.get("goodsName") or "",
            "picture": pic,
            "buyQuantity": _to_int(g.get("buyQuantity", 0)),
            "gmvYuan": _fen_to_yuan(g.get("gmv", 0)),
            "uv": _to_int(g.get("uv", 0)),
            "turnRate": _to_float(g.get("turnRate", 0)),
            "againNumber": _to_int(g.get("againNumber", 0)),
            "wishCount": _to_int(g.get("wishCount", 0)),
            "latestStatisticTime": g.get("latestStatisticTime") or "",
        })

    return {
        "ok": True,
        "data_type": data_type,
        "gh_view_type": gh_view_type,
        "count": len(goods),
        "goods": goods,
    }


def fetch_after_sales(
    session,
    headers,
    gh_id: str,
    limit: int = 100,
) -> dict:
    """查询售后单状态统计与进行中售后明细，计算售后时效并标记超5小时预警。"""
    r_num = _post_json(
        session,
        headers,
        "/after-sales-biz/as_order_search/v2/as_status_num",
        {
            "asStatusList": [10, 20, 30, 40, 50, 61, 63, 120],
            "ghId": gh_id,
            "ghViewType": 10,
            "searchType": 10,
            "orderSelectType": 0,
        },
    )
    if r_num.get("code") != 200:
        return {"ok": False, "code": r_num.get("code"), "msg": r_num.get("msg") or "查询售后统计失败"}

    status_counts = {str(k): _to_int(v) for k, v in (r_num.get("data") or {}).items()}

    rows: list[dict] = []
    page = 1
    while len(rows) < limit:
        r_search = _post_json(
            session,
            headers,
            "/after-sales-biz/as_order_search/v2/search",
            {
                "ghId": gh_id,
                "ghViewType": 10,
                "searchContent": "",
                "sort": 110,
                "asStatusList": AS_ACTIVE_STATUSES,
                "asReturnGoodsStatusList": [],
                "searchType": 10,
                "orderSelectType": 0,
                "page": page,
                "pageSize": 50,
            },
        )
        if r_search.get("code") != 200:
            break
        d = r_search.get("data") or {}
        batch = d.get("orderSearchInfoList") or []
        rows.extend(batch)
        if not d.get("hasNextPage") or not batch:
            break
        page += 1

    rows = rows[:limit]
    now_ms = datetime.now(timezone.utc).timestamp() * 1000.0
    items: list[dict] = []
    by_supplier: dict[str, dict] = {}
    overdue_5h_count = 0
    pending_count = 0
    total_refund_yuan = 0.0

    for r in rows:
        as_status = _to_int(r.get("asStatus", 0))
        create_ms = _to_float(r.get("asCreateTime", 0))
        is_mine_pending = (as_status == 10)
        elapsed_hours = round(max(0.0, (now_ms - create_ms) / 3600000.0), 1) if (is_mine_pending and create_ms > 0) else None
        overdue_5h = bool(is_mine_pending and elapsed_hours is not None and elapsed_hours > 5.0)

        if overdue_5h:
            overdue_5h_count += 1
        if is_mine_pending:
            pending_count += 1

        refund_yuan = _fen_to_yuan(r.get("refundTotalFee") or r.get("orderRefundTotalFee") or 0)
        order_yuan = _fen_to_yuan(r.get("orderTotalFee") or 0)
        total_refund_yuan = round(total_refund_yuan + refund_yuan, 2)

        chain = r.get("orderChainGhDTO") or {}
        sup_id = chain.get("parentGhId") or ""
        sup_name = chain.get("parentGhName") or ""
        child_name = chain.get("childGhName") or r.get("ghName") or ""

        goods_parts = []
        for oi in r.get("orderItemList") or []:
            gname = oi.get("goodsName") or ""
            qty = _to_int(oi.get("buyQuantity", 0))
            if gname:
                goods_parts.append(f"{gname} ×{qty}")
        goods_summary = "；".join(goods_parts) or (r.get("actName") or "")[:40]

        create_str = ""
        if create_ms > 0:
            create_str = datetime.fromtimestamp(create_ms / 1000.0, tz=TZ_CN).strftime("%Y-%m-%d %H:%M")

        items.append({
            "asOrderNo": r.get("asOrderNo") or "",
            "orderNo": r.get("orderNo") or "",
            "asStatus": as_status,
            "asStatusText": AS_STATUS_TEXT.get(as_status, str(as_status)),
            "asType": _to_int(r.get("asType", 0)),
            "asTypeText": AS_TYPE_TEXT.get(_to_int(r.get("asType", 0)), "其他"),
            "asCreateTime": create_str,
            "elapsedHours": elapsed_hours,
            "overdue5h": overdue_5h,
            "refundYuan": refund_yuan,
            "orderYuan": order_yuan,
            "supplierGhId": sup_id,
            "supplierName": sup_name,
            "leaderName": child_name,
            "buyerName": r.get("nickName") or "",
            "linkMan": r.get("linkMan") or "",
            "goodsSummary": goods_summary,
            "reason": r.get("asContent") or "",
        })

        if sup_id:
            agg = by_supplier.setdefault(sup_id, {"asCount": 0, "overdue5hCount": 0, "asRefundYuan": 0.0})
            agg["asCount"] += 1
            if overdue_5h:
                agg["overdue5hCount"] += 1
            agg["asRefundYuan"] = round(agg["asRefundYuan"] + refund_yuan, 2)

    # 超5小时且待我处理的排在最前
    items.sort(key=lambda x: (not x["overdue5h"], x["asStatus"] != 10, -(x["elapsedHours"] or 0.0)))

    return {
        "ok": True,
        "status_counts": status_counts,
        "summary": {
            "active_count": len(items),
            "pending_count": pending_count,
            "overdue_5h_count": overdue_5h_count,
            "total_refund_yuan": total_refund_yuan,
        },
        "by_supplier": by_supplier,
        "items": items,
    }


def fetch_order_exceptions(
    session,
    headers,
    gh_id: str,
    begin_utc: str,
    end_utc: str,
    max_pages: int = 3,
) -> dict:
    """扫描时间范围内订单，筛选超时订单、即将超时订单、长时间未揽收(>24h)及物流异常订单。"""
    base_q = {
        "beginTime": begin_utc,
        "endTime": end_utc,
        "orderManagerType": 0,
        "ghId": gh_id,
        "keyword": "",
        "tagType": 0,
        "ghViewType": 10,
        "logisticsModel": 0,
    }
    now_ms = datetime.now(timezone.utc).timestamp() * 1000.0
    raw_orders: list[dict] = []
    for pg in range(1, max_pages + 1):
        r = _post_json(
            session,
            headers,
            f"/order-certificate/api/mina/homepage_certificate/query_order_certificate_list?page={pg}&pageSize=200",
            base_q,
            timeout=10,
        )
        if r.get("code") != 200:
            break
        batch = (r.get("data") or {}).get("entityList") or []
        raw_orders.extend(batch)
        if len(batch) < 200:
            break

    items: list[dict] = []
    counts = {
        "timedOut": 0,
        "aboutToTimeOut": 0,
        "longUncollected": 0,
        "abnormalLogistics": 0,
    }

    for o in raw_orders:
        seq_status = _to_int(o.get("seqStatus", 0))
        log_status = _to_int(o.get("logisticsStatus", 0))
        create_ms = _to_float(o.get("createTime", 0))
        deadline_ms = _to_float(o.get("deliveryDeadline", 0))
        exc_reason = (o.get("logisticsExceptionReason") or "").strip()

        is_valid_unsent = (seq_status == 20 and log_status == 10)
        is_timed_out = bool(is_valid_unsent and deadline_ms > 0 and deadline_ms < now_ms)
        is_about_timeout = bool(
            is_valid_unsent and deadline_ms > 0 and 0 <= (deadline_ms - now_ms) <= 24 * 3600 * 1000
        )
        age_hours = round(max(0.0, (now_ms - create_ms) / 3600000.0), 1) if create_ms > 0 else 0.0
        is_long_uncollected = bool(is_valid_unsent and age_hours >= 24.0)
        is_abnormal = bool(exc_reason)

        if not (is_timed_out or is_about_timeout or is_long_uncollected or is_abnormal):
            continue

        tags: list[str] = []
        if is_timed_out:
            counts["timedOut"] += 1
            tags.append("timedOut")
        if is_about_timeout:
            counts["aboutToTimeOut"] += 1
            tags.append("aboutToTimeOut")
        if is_long_uncollected:
            counts["longUncollected"] += 1
            tags.append("longUncollected")
        if is_abnormal:
            counts["abnormalLogistics"] += 1
            tags.append("abnormalLogistics")

        goods_parts = []
        for gi in o.get("orderCertificateOfItemDTOS") or []:
            gname = gi.get("goodsName") or gi.get("itemName") or ""
            qty = _to_int(gi.get("buyQuantity") or gi.get("count") or 1)
            if gname:
                goods_parts.append(f"{gname} ×{qty}")
        goods_summary = "；".join(goods_parts) or (o.get("activityName") or "")[:40]

        deadline_str = ""
        if deadline_ms > 0:
            deadline_str = datetime.fromtimestamp(deadline_ms / 1000.0, tz=TZ_CN).strftime("%Y-%m-%d %H:%M")

        items.append({
            "orderNo": o.get("orderNo") or "",
            "tags": tags,
            "takePartTime": o.get("takePartTime") or "",
            "deadlineStr": deadline_str,
            "ageHours": age_hours,
            "payYuan": _fen_to_yuan(o.get("payAmount") or 0),
            "refundYuan": _fen_to_yuan(o.get("refundAmount") or 0),
            "goodsSummary": goods_summary,
            "supplierName": (o.get("superiorGhHomeInfo") or {}).get("ghName") or "",
            "leaderName": o.get("helpSaleGhName") or "",
            "buyerName": o.get("nickName") or o.get("linkName") or "",
            "exceptionReason": exc_reason,
        })

    return {
        "ok": True,
        "scanned_orders": len(raw_orders),
        "counts": counts,
        "items": items,
    }


def _build_macro_advices(overview: dict, leaders: dict, suppliers: dict, after_sales: dict | None = None) -> list[str]:
    """基于大盘、下游团长、供应商与售后数据生成全局维护建议。"""
    advices: list[str] = []
    macro = (overview or {}).get("downstream_macro") or {}
    total_sub = macro.get("total_sub_gh", 0)
    open_sub = macro.get("open_act_sub_gh", 0)
    no_open = macro.get("no_open_act_sub_gh", 0)
    open_rate = macro.get("sub_open_rate", 0)
    order_rate = macro.get("sub_order_rate", 0)

    if total_sub > 0:
        advices.append(
            f"下游总团长 {total_sub} 人，当前已开团 {open_sub} 人（开团率 {open_rate}%），"
            f"出单率 {order_rate}%，仍有 {no_open} 名未开团团长可作为重点唤醒池。"
        )

    tiers = (leaders or {}).get("tier_counts") or {}
    if any(tiers.values()):
        advices.append(
            f"团长活跃分层：S级核心 {tiers.get('S', 0)} 人、A级骨干 {tiers.get('A', 0)} 人、"
            f"B级潜力 {tiers.get('B', 0)} 人、C级预警 {tiers.get('C', 0)} 人；"
            "建议对 S/A 级优先保障爆品库存与佣金，对 B/C 级定向推送高转化引流品。"
        )

    ov_stat = (suppliers or {}).get("overall_stat") or {}
    unsent = _to_int(ov_stat.get("unSentCount", 0))
    abn = _to_int(ov_stat.get("abnormalLogisticsCount", 0))
    timeout_cnt = _to_int(ov_stat.get("timedOutCount", 0))
    about_timeout = _to_int(ov_stat.get("aboutToTimeOutCount", 0))
    cancel_cnt = _to_int(ov_stat.get("cancelCount", 0))
    wait_ref = _to_int(ov_stat.get("waitRefundCount", 0))
    if unsent or abn or timeout_cnt or about_timeout or cancel_cnt or wait_ref:
        advices.append(
            f"供应链履约与退款监控：待发货 {unsent} 单、异常物流 {abn} 单、已超时 {timeout_cnt} 单、"
            f"即将超时 {about_timeout} 单、已取消/退款 {cancel_cnt} 单、待退款 {wait_ref} 单，"
            "建议优先催促待发货与超时单量较高的上游供应商。"
        )

    as_sum = (after_sales or {}).get("summary") or {}
    overdue_5h = _to_int(as_sum.get("overdue_5h_count", 0))
    active_as = _to_int(as_sum.get("active_count", 0))
    if overdue_5h > 0:
        advices.append(
            f"【售后时效预警】当前进行中售后 {active_as} 单，其中 {overdue_5h} 单已超过 5 小时未完结，"
            "请优先在「售后与退款明细」页处理红色预警单据。"
        )
    return advices


def fetch_dashboard(
    cfg: dict,
    stage: str = "today",
    begin_date: str = "",
    end_date: str = "",
    leader_order: str = "orderNum",
    goods_order: str = "buyQuantity",
    supplier_stat_limit: int = 30,
) -> dict:
    """并发聚合经营大盘、供应商、下游团长、产品排行数据。"""
    if not cfg.get("auth_token") or not cfg.get("gh_id"):
        return {"ok": False, "msg": "请先在配置中填写 auth_token 和 gh_id"}

    session = core.make_session()
    headers = core.make_headers(cfg)
    gh_id = cfg["gh_id"]
    begin_utc, end_utc = _resolve_time_range(stage, begin_date, end_date)

    results: dict[str, dict] = {}
    with ThreadPoolExecutor(max_workers=7) as pool:
        futs = {
            pool.submit(fetch_overview, session, headers, gh_id, stage, begin_date, end_date): "overview",
            pool.submit(fetch_suppliers, session, headers, gh_id, begin_utc, end_utc, supplier_stat_limit): "suppliers",
            pool.submit(fetch_leaders, session, headers, gh_id, stage, leader_order, 100): "leaders",
            pool.submit(fetch_goods_rank, session, headers, gh_id, stage, goods_order, 100, 10): "goods",
            pool.submit(fetch_goods_rank, session, headers, gh_id, stage, goods_order, 100, 20): "self_goods",
            pool.submit(fetch_after_sales, session, headers, gh_id, 100): "after_sales",
            pool.submit(fetch_order_exceptions, session, headers, gh_id, begin_utc, end_utc, 3): "order_exceptions",
        }
        for fut in as_completed(futs):
            key = futs[fut]
            try:
                results[key] = fut.result()
            except Exception as exc:
                results[key] = {"ok": False, "msg": str(exc)}

    # 若核心接口返回 403/登录失效，或全部子模块都请求失败，直接返回错误提示
    for key in ("overview", "suppliers", "leaders", "goods", "after_sales"):
        if results[key].get("code") == 403:
            return {
                "ok": False,
                "code": 403,
                "msg": results[key].get("msg") or "登录凭证不合法或已过期，请更新 auth_token",
            }

    if not any(results[k].get("ok") for k in ("overview", "suppliers", "leaders", "goods")):
        first_err = next((results[k].get("msg") for k in ("overview", "suppliers", "leaders", "goods") if results[k].get("msg")), "实时数据查询失败")
        return {"ok": False, "msg": first_err}

    # 将售后统计按供应商 ghId 合并到供应商列表
    as_by_sup = (results.get("after_sales") or {}).get("by_supplier") or {}
    for sup in (results.get("suppliers") or {}).get("suppliers") or []:
        agg = as_by_sup.get(sup.get("ghId"), {})
        sup["asCount"] = agg.get("asCount", 0)
        sup["asOverdue5hCount"] = agg.get("overdue5hCount", 0)
        sup["asRefundYuan"] = agg.get("asRefundYuan", 0.0)

    macro_advices = _build_macro_advices(
        results.get("overview", {}),
        results.get("leaders", {}),
        results.get("suppliers", {}),
        results.get("after_sales", {}),
    )

    return {
        "ok": True,
        "generated_at": datetime.now(TZ_CN).strftime("%Y-%m-%d %H:%M:%S"),
        "stage": stage,
        "stage_label": STAGE_PRESETS.get(stage, STAGE_PRESETS["today"])["label"],
        "time_range": {"begin_utc": begin_utc, "end_utc": end_utc},
        "overview": results.get("overview", {}),
        "suppliers": results.get("suppliers", {}),
        "leaders": results.get("leaders", {}),
        "goods": results.get("goods", {}),
        "self_goods": results.get("self_goods", {}),
        "after_sales": results.get("after_sales", {}),
        "order_exceptions": results.get("order_exceptions", {}),
        "macro_advices": macro_advices,
    }


def enrich_goods_wechat_links(cfg: dict, dashboard: dict, gh_id: str = "") -> None:
    """为产品排行与自营商品排行补充群接龙微信内部短链（#小程序://群接龙/...）。"""
    if not cfg.get("auth_token"):
        return
    target_gh = gh_id or cfg.get("gh_id") or ""
    if not target_gh:
        return

    from pathlib import Path
    import json

    data_dir = Path(__file__).parent / "data"
    short_cache_file = data_dir / "short_link_cache.json"
    goods_act_file = data_dir / "goods_act_cache.json"

    try:
        short_cache = json.loads(short_cache_file.read_text(encoding="utf-8")) if short_cache_file.exists() else {}
    except Exception:
        short_cache = {}
    try:
        goods_act_cache = json.loads(goods_act_file.read_text(encoding="utf-8")) if goods_act_file.exists() else {}
    except Exception:
        goods_act_cache = {}

    goods_items = ((dashboard.get("goods") or {}).get("goods") or [])
    self_items = ((dashboard.get("self_goods") or {}).get("goods") or [])
    all_pairs = [(g, 10) for g in goods_items] + [(g, 20) for g in self_items]
    if not all_pairs:
        return

    session = core.make_session()
    headers = core.make_headers(cfg)

    def _resolve_one(pair: tuple[dict, int]):
        g, vt = pair
        gid = g.get("goodsId")
        if not gid:
            return
        cache_key = f"{target_gh}:{vt}:{gid}"
        aid = goods_act_cache.get(cache_key)
        if not aid:
            for try_vt in (vt, 10 if vt == 20 else 20):
                try:
                    r = _post_json(
                        session,
                        headers,
                        "/activity-accessory/goods_activity/list_by_goods_id",
                        {
                            "goodsId": gid,
                            "ghViewType": try_vt,
                            "ghId": target_gh,
                            "pageParam": {"page": 1, "pageSize": 5},
                        },
                        timeout=8,
                    )
                    lst = r.get("data") or []
                    if lst and lst[0].get("actId"):
                        aid = str(lst[0]["actId"])
                        goods_act_cache[cache_key] = aid
                        break
                except Exception:
                    pass
        if not aid:
            return

        link = short_cache.get(str(aid))
        if not link:
            page_url = (
                f"pro/pages/seq-detail/detail-group-buy/detail-group-buy"
                f"?actId={aid}&fromShare=1&shareByLink=1"
            )
            try:
                r_link = _post_json(
                    session,
                    headers,
                    "/wxa-link/pc/gen_short_link",
                    {
                        "pageTitle": "",
                        "pageUrl": page_url,
                        "appId": "wx059cd327295ab444",
                        "isPermanent": True,
                    },
                    timeout=10,
                )
                d_link = r_link.get("data") or {}
                if d_link.get("link") and not d_link.get("errCode"):
                    link = d_link["link"]
                    short_cache[str(aid)] = link
                else:
                    link = page_url
            except Exception:
                link = page_url
        g["actId"] = aid
        g["wechatLink"] = link

    todo = [p for p in all_pairs if not p[0].get("wechatLink")]
    if todo:
        with ThreadPoolExecutor(max_workers=10) as pool:
            futs = [pool.submit(_resolve_one, p) for p in todo]
            for fut in as_completed(futs):
                try:
                    fut.result()
                except Exception:
                    pass
        try:
            short_cache_file.write_text(json.dumps(short_cache, ensure_ascii=False, indent=2), encoding="utf-8")
            goods_act_file.write_text(json.dumps(goods_act_cache, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass


def build_excel_report(dashboard: dict) -> bytes:
    """将实时查询结果生成多 Sheet 美观 Excel 报表并返回二进制内容。"""
    wb = Workbook()

    header_fill = PatternFill("solid", fgColor="1F6F4A")
    header_font = Font(color="FFFFFF", bold=True, size=11)
    title_font = Font(bold=True, size=13, color="192620")
    center = Alignment(horizontal="center", vertical="center")
    left = Alignment(horizontal="left", vertical="center", wrap_text=True)

    def _style_header(ws, row_idx: int, cols: int):
        for c in range(1, cols + 1):
            cell = ws.cell(row=row_idx, column=c)
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = center

    def _auto_width(ws, min_w: int = 10, max_w: int = 46):
        for col in ws.columns:
            letter = get_column_letter(col[0].column)
            best = min_w
            for cell in col:
                val = str(cell.value or "")
                # 中文字符按2宽度估算
                w = sum(2 if ord(ch) > 127 else 1 for ch in val) + 3
                if w > best:
                    best = w
            ws.column_dimensions[letter].width = min(best, max_w)

    # ── Sheet 1: 经营总览与维护建议 ──
    ws1 = wb.active
    ws1.title = "经营总览与维护建议"
    ws1["A1"] = f"群接龙实时经营分析报表（{dashboard.get('stage_label', '')}）"
    ws1["A1"].font = title_font
    ws1["A2"] = f"生成时间：{dashboard.get('generated_at', '')}"

    ov = (dashboard.get("overview") or {})
    tr = ov.get("trade") or {}
    dm = ov.get("downstream_macro") or {}
    dr = ov.get("daily_realtime") or {}
    as_sum = ((dashboard.get("after_sales") or {}).get("summary") or {})

    ws1.append([])
    ws1.append(["核心交易指标", "数值", "下游活跃度 / 售后指标", "数值"])
    _style_header(ws1, 4, 4)

    kpi_rows = [
        ["销售额（元）", tr.get("sales_yuan", 0), "下游总团长数", dm.get("total_sub_gh", 0)],
        ["实付金额（元）", tr.get("real_yuan", 0), "已开团团长数", dm.get("open_act_sub_gh", 0)],
        ["预估净收入（元）", tr.get("income_yuan", 0), "未开团团长数", dm.get("no_open_act_sub_gh", 0)],
        ["佣金收入（元）", tr.get("commission_in_yuan", 0), "有出单团长数", dm.get("has_order_sub_gh", 0)],
        ["佣金支出（元）", tr.get("commission_out_yuan", 0), "新增下游团长", dm.get("new_sub_gh", 0)],
        ["订单总数", tr.get("order_num", 0), "下游开团率（%）", dm.get("sub_open_rate", 0)],
        ["退款单数 / 退款金额(元)", f"{tr.get('refund_order_num', 0)} 单 / ¥{tr.get('refund_yuan', 0)}", "下游出单率（%）", dm.get("sub_order_rate", 0)],
        ["访客UV / 转化率(%)", f"{tr.get('visit_user_num', 0)} / {tr.get('conversion_rate', 0)}%", "今日实时成交额（元）", dr.get("daily_income_yuan", 0)],
        ["客单价（元）", tr.get("custom_price_yuan", 0), "进行中售后 / 超5小时预警", f"{as_sum.get('active_count', 0)} 单 / 超5h {as_sum.get('overdue_5h_count', 0)} 单"],
    ]
    for r in kpi_rows:
        ws1.append(r)

    ws1.append([])
    advice_header_row = ws1.max_row + 1
    ws1.append(["全局运营与维护建议"])
    _style_header(ws1, advice_header_row, 4)
    for adv in dashboard.get("macro_advices") or []:
        ws1.append([adv])
        ws1.cell(row=ws1.max_row, column=1).alignment = left
    _auto_width(ws1)

    # ── Sheet 2: 供应商履约与退款售后 ──
    ws2 = wb.create_sheet("供应商履约统计")
    ws2.append([
        "排名", "供应商名称", "供应商ID", "累计订单数", "采购金额(元)", "订单退款额(元)", "激活状态",
        "待发货", "已发货", "部分发货", "异常物流", "已超时", "即将超时",
        "已取消/退款", "申请取消", "待退款", "进行中售后", "超5h待我处理售后", "售后退款额(元)",
    ])
    _style_header(ws2, 1, 19)
    sup_list = ((dashboard.get("suppliers") or {}).get("suppliers") or [])
    for idx, s in enumerate(sup_list, start=1):
        st = s.get("stat") or {}
        ws2.append([
            idx,
            s.get("ghName", ""),
            s.get("ghId", ""),
            s.get("orderCount", 0),
            s.get("purchaseYuan") if s.get("purchaseYuan") is not None else "-",
            s.get("orderRefundYuan") if s.get("orderRefundYuan") is not None else "-",
            "正常" if s.get("activate") else "未激活",
            st.get("unSentCount", "-"),
            st.get("sentCount", "-"),
            st.get("partSentCount", "-"),
            st.get("abnormalLogisticsCount", "-"),
            st.get("timedOutCount", "-"),
            st.get("aboutToTimeOutCount", "-"),
            st.get("cancelCount", "-"),
            st.get("applyCancelCount", "-"),
            st.get("waitRefundCount", "-"),
            s.get("asCount", 0),
            s.get("asOverdue5hCount", 0),
            s.get("asRefundYuan", 0.0),
        ])
    _auto_width(ws2)

    # ── Sheet 3: 下游团长销售与活跃度 ──
    ws3 = wb.create_sheet("下游团长销售与活跃度")
    ws3.append([
        "排名", "团长名称", "订单数", "总GMV(元)", "帮卖GMV(元)",
        "佣金(元)", "开团数", "单团均GMV(元)", "今日有动销", "活跃度指数", "分层", "维护建议",
    ])
    _style_header(ws3, 1, 12)
    for l in ((dashboard.get("leaders") or {}).get("leaders") or []):
        ws3.append([
            l.get("rank"),
            l.get("name"),
            l.get("orderNum"),
            l.get("gmvYuan"),
            l.get("helpGmvYuan"),
            l.get("commissionYuan"),
            l.get("actNum"),
            l.get("gmvPerActYuan"),
            "是" if l.get("activeToday") else "否",
            l.get("activityScore"),
            l.get("tier"),
            l.get("advice"),
        ])
        ws3.cell(row=ws3.max_row, column=12).alignment = left
    _auto_width(ws3)

    # ── Sheet 4: 产品排行数据 ──
    ws4 = wb.create_sheet("产品排行数据")
    ws4.append(["排名", "商品ID", "商品名称", "销量", "GMV(元)", "访客UV", "转化率(%)", "复购人数", "最新统计时间", "群接龙微信内部链接"])
    _style_header(ws4, 1, 10)
    for g in ((dashboard.get("goods") or {}).get("goods") or []):
        ws4.append([
            g.get("rank"),
            g.get("goodsId"),
            g.get("goodsName"),
            g.get("buyQuantity"),
            g.get("gmvYuan"),
            g.get("uv"),
            g.get("turnRate"),
            g.get("againNumber"),
            g.get("latestStatisticTime"),
            g.get("wechatLink") or "",
        ])
    _auto_width(ws4)

    # ── Sheet 4b: 自营商品排行 ──
    ws4b = wb.create_sheet("自营商品排行")
    ws4b.append(["排名", "商品ID", "商品名称", "销量", "GMV(元)", "访客UV", "转化率(%)", "复购人数", "最新统计时间", "群接龙微信内部链接"])
    _style_header(ws4b, 1, 10)
    for g in ((dashboard.get("self_goods") or {}).get("goods") or []):
        ws4b.append([
            g.get("rank"),
            g.get("goodsId"),
            g.get("goodsName"),
            g.get("buyQuantity"),
            g.get("gmvYuan"),
            g.get("uv"),
            g.get("turnRate"),
            g.get("againNumber"),
            g.get("latestStatisticTime"),
            g.get("wechatLink") or "",
        ])
    _auto_width(ws4b)

    # ── Sheet 5: 售后与退款明细 ──
    ws5 = wb.create_sheet("售后与退款明细")
    ws5.append([
        "售后单号", "订单号", "类型", "状态", "申请时间", "耗时(小时)",
        "超5小时预警", "退款金额(元)", "订单金额(元)", "商品信息",
        "上游供应商", "下游团长", "买家昵称", "售后原因",
    ])
    _style_header(ws5, 1, 14)
    warn_fill = PatternFill("solid", fgColor="FBEEED")
    warn_font = Font(color="C0392B", bold=True)
    for item in ((dashboard.get("after_sales") or {}).get("items") or []):
        ws5.append([
            item.get("asOrderNo"),
            item.get("orderNo"),
            item.get("asTypeText"),
            item.get("asStatusText"),
            item.get("asCreateTime"),
            item.get("elapsedHours") if item.get("elapsedHours") is not None else "-",
            "是(超5h)" if item.get("overdue5h") else ("否" if item.get("asStatus") == 10 else "非待我处理"),
            item.get("refundYuan"),
            item.get("orderYuan"),
            item.get("goodsSummary"),
            item.get("supplierName"),
            item.get("leaderName"),
            item.get("buyerName"),
            item.get("reason"),
        ])
        if item.get("overdue5h"):
            for c in range(1, 15):
                cell = ws5.cell(row=ws5.max_row, column=c)
                cell.fill = warn_fill
                if c in (6, 7):
                    cell.font = warn_font
    _auto_width(ws5)

    # ── Sheet 6: 订单履约异常明细 ──
    ws6 = wb.create_sheet("订单履约异常明细")
    ws6.append([
        "订单号", "异常类型", "下单时间", "发货截止时间", "已等待(小时)",
        "实付金额(元)", "退款金额(元)", "商品信息", "上游供应商", "下游团长", "买家", "物流异常原因",
    ])
    _style_header(ws6, 1, 12)
    tag_cn = {
        "timedOut": "超时订单",
        "aboutToTimeOut": "即将超时",
        "longUncollected": "长时间未揽收",
        "abnormalLogistics": "物流异常",
    }
    for it in ((dashboard.get("order_exceptions") or {}).get("items") or []):
        ws6.append([
            it.get("orderNo"),
            "、".join(tag_cn.get(t, t) for t in (it.get("tags") or [])),
            it.get("takePartTime"),
            it.get("deadlineStr"),
            it.get("ageHours"),
            it.get("payYuan"),
            it.get("refundYuan"),
            it.get("goodsSummary"),
            it.get("supplierName"),
            it.get("leaderName"),
            it.get("buyerName"),
            it.get("exceptionReason"),
        ])
    _auto_width(ws6)

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
