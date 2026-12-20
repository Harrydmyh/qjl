"""活动级利润 ETL —— 每场团一行，回答两个问题：

1. 这个团值不值得开？  → keep_rate（每 100 元净成交能留下几块）
2. 上下游佣金比例对不对？ → in_rate（收率）/ out_rate（付率）

数据源（全部平台口径，不估算）：
  POST /order-certificate/api/mina/activity_certificate/query_activity_order_stats
      → price 全期成交额、refundPrice 全期退款、orderCount、pghName 上游供货商、
        orderItemSumInfos 每个规格的件数
  POST /act-data/actPsSta/query_act_sta
      → income 旧口径实收净额、sendItems.incomes/outcomes 佣金收付明细（psType + psTypeStr）；
        自营团不走这个账本（返 0），且不含平台「利润推荐佣金」，**利润判定不再用它**
  POST /activity-biz/activity/detail/frame/{help_sale_root|help_sale_child|open_group_child}
      → activityStatInfo.pureIncome 平台纯收入（分）：自营/帮卖统一口径，
        已扣活动服务费、商品差价、利润推荐佣金等平台扣项（2026-12-20 用户拍板）

⚠️ 两个必须记住的坑：
  - order_stats 是「按当前账号给视角」的：用非属主账号查会返回全 0，
    所以要先试出属主，再用属主账号查账本。
  - order_stats 传母团 pactId 返回 0，必须传子团 actId。
  - act_sta 的 income 精确等于 Σincomes + Σoutcomes，**已经扣过平台服务费**
    （psType 100030「接龙活动服务费」就在 outcomes 里）；
    但它不含平台「利润推荐佣金」且自营团为 0，所以看板利润统一改用 pure_income_fen。
"""

from __future__ import annotations

import argparse
import datetime
import threading

from .config import get_logger
from .db import get_conn, upsert_batch
from .qjl_client import QJLClient, TokenExpiredError

log = get_logger("qjl_dw.act_profit")

ACCOUNTS: list[tuple[str, str]] = [
    ("汤团", "PspU4o9_bsxkBH0_6c6cef00"),
    ("汤团²", "PsHHJN8_bsMtSbS_b09f0984"),
]
GH_BY_NAME = {name: gh for name, gh in ACCOUNTS}

# 账号级扣项（不在活动账本里），用于把 income 折算成真正到手。
# ⚠️ 服务费（psType 100030 接龙活动服务费）已经在 act_sta 的 outcomes 里，
#    income 已经扣过一遍，这里绝对不能再扣，否则重复扣两次。
#    剩下的只有通道费：实测 = 实付 × 0.6%（昨天 217.34 / 36229.41）。
CHANNEL_FEE_RATE = 0.0060

DETAIL_FRAME_BY_TYPE = {150: "help_sale_root", 160: "help_sale_child", 20: "open_group_child"}
DETAIL_FRAME_FALLBACK = ("help_sale_root", "help_sale_child", "open_group_child")

_local = threading.local()


def _client(gh_id: str) -> QJLClient:
    cache = getattr(_local, "clients", None)
    if cache is None:
        cache = _local.clients = {}
    if gh_id not in cache:
        cache[gh_id] = QJLClient(gh_id=gh_id)
    return cache[gh_id]


def _order_stats(act_id: int, gh_id: str) -> dict:
    return _client(gh_id).request(
        "POST",
        "/order-certificate/api/mina/activity_certificate/query_activity_order_stats",
        json_body={
            "actId": int(act_id), "dlvIdList": [], "helpSaleGhIdList": [], "groupsId": 0,
            "currentGhId": gh_id, "promoteUID": 0, "logisticsModel": 0, "refundStatusList": [],
            "orderTags": [], "logisticsPushStatus": [], "exportStatusList": [],
            "orderManagerType": 0, "userGoodsAgainFlag": False,
        },
    )


def _act_sta(act_id: int, gh_id: str) -> dict:
    return _client(gh_id).request(
        "POST",
        "/act-data/actPsSta/query_act_sta",
        json_body={"actId": int(act_id), "ghId": gh_id, "ghViewType": 10},
    )


def _act_detail(act_id: int, gh_id: str, act_type: int | None):
    """拉活动详情 + 统计，返回 (activity, activityStatInfo)；拿不到返回 (None, {})。"""
    order = []
    if act_type in DETAIL_FRAME_BY_TYPE:
        order.append(DETAIL_FRAME_BY_TYPE[act_type])
    order += [e for e in DETAIL_FRAME_FALLBACK if e not in order]
    for ep in order:
        try:
            res = _client(gh_id).request(
                "POST",
                f"/activity-biz/activity/detail/frame/{ep}",
                json_body={"activityId": int(act_id)},
            )
        except TokenExpiredError:
            raise
        except Exception as exc:
            log.warning("act_detail err act=%s frame=%s: %s", act_id, ep, exc)
            continue
        if res.get("code") == 200:
            data = res.get("data") or {}
            act = data.get("activity")
            if act:
                return act, (data.get("activityStatInfo") or {})
    return None, {}


def fetch_act(act_id: int) -> dict | None:
    """查一场团的全期成交 + 佣金收付。查不到（团已删/过期）返回 None。"""
    stats: dict = {}
    used_gh = ""
    for _, gh in ACCOUNTS:
        try:
            d = (_order_stats(act_id, gh).get("data") or {})
        except TokenExpiredError:
            raise
        except Exception as exc:
            log.warning("order_stats err act=%s gh=%s: %s", act_id, gh, exc)
            continue
        if d.get("ghName") and (d.get("price") or d.get("orderCount")):
            stats, used_gh = d, gh
            break
    if not stats:
        return None

    owner_name = str(stats.get("ghName") or "")
    owner_gh = GH_BY_NAME.get(owner_name, used_gh)

    try:
        sta = (_act_sta(act_id, owner_gh).get("data") or {})
    except TokenExpiredError:
        raise
    except Exception as exc:
        log.warning("act_sta err act=%s: %s", act_id, exc)
        sta = {}

    send = sta.get("sendItems") or {}
    incomes = send.get("incomes") or []
    outcomes = send.get("outcomes") or []
    c_in = int(send.get("incomeStat") or sum(int(x.get("amount") or 0) for x in incomes))
    c_out = int(send.get("outcomesStat") or sum(int(x.get("amount") or 0) for x in outcomes))
    income = int(sta.get("income") or (c_in + c_out))

    gmv = int(stats.get("price") or 0)
    refund = int(stats.get("refundPrice") or 0)
    net = gmv - refund

    # 平台纯收入（含利润推荐佣金等平台扣项，自营/帮卖统一口径）
    atype = int(stats.get("activityType") or 0)
    try:
        det_act, det_stat = _act_detail(act_id, owner_gh, atype)
    except TokenExpiredError:
        raise
    except Exception as exc:
        log.warning("act_detail err act=%s: %s", act_id, exc)
        det_act, det_stat = None, {}
    if det_act:
        atype = int(det_act.get("activityType") or atype or 0)
    pure_raw = det_stat.get("pureIncome")
    pure_income = int(pure_raw) if pure_raw is not None else None

    def rate(v: int) -> float:
        return round(v / net, 4) if net > 0 else 0.0

    keep = rate(income)
    return {
        "act_id": int(act_id),
        "pact_id": int(stats.get("pactId") or 0),
        "act_name": str(stats.get("actName") or ""),
        "owner_gh_id": owner_gh,
        "owner_name": owner_name,
        "supplier_name": str(stats.get("pghName") or ""),
        "activity_type": atype,
        "gmv_fen": gmv,
        "refund_fen": refund,
        "net_fen": net,
        "order_count": int(stats.get("orderCount") or 0),
        "goods_count": int(stats.get("goodsCount") or 0),
        "commission_in_fen": c_in,
        "commission_out_fen": abs(c_out),
        "income_fen": income,
        "pure_income_fen": pure_income,
        "in_rate": rate(c_in),
        "out_rate": rate(abs(c_out)),
        "keep_rate": keep,
        "keep_rate_net": round(keep - CHANNEL_FEE_RATE, 4) if net > 0 else 0.0,
        "items": [
            {
                "goods_id": int(x.get("goodsId") or 0),
                "act_goods_id": int(x.get("actGoodsId") or 0),
                "goods_name": str(x.get("goodsName") or ""),
                "unit": str(x.get("unit") or ""),
                "buy_count": int(x.get("count") or 0),
                "refund_num": int(x.get("refundNum") or 0),
            }
            for x in (stats.get("orderItemSumInfos") or [])
        ],
        "commission": (
            [{"direction": "in", **x} for x in incomes]
            + [{"direction": "out", **x} for x in outcomes]
        ),
    }


def sync_act_profit(days: int = 0, workers: int = 6, snapshot: datetime.date | None = None) -> tuple[int, str]:
    """拉取活动级利润。days=0 表示全部有单活动；否则只看最近 days 天有单的。"""
    snap = snapshot or datetime.date.today()
    with get_conn() as conn:
        with conn.cursor() as cur:
            if days > 0:
                cur.execute(
                    "SELECT act_id, MIN(order_date), MAX(order_date) FROM fact_orders "
                    "WHERE act_id IS NOT NULL AND order_date >= %s GROUP BY 1",
                    (snap - datetime.timedelta(days=days),),
                )
            else:
                cur.execute(
                    "SELECT act_id, MIN(order_date), MAX(order_date) FROM fact_orders "
                    "WHERE act_id IS NOT NULL GROUP BY 1"
                )
            acts = cur.fetchall()

    log.info("act_profit: %d activities to fetch (days=%s)", len(acts), days)
    date_map = {int(r[0]): (r[1], r[2]) for r in acts}

    results: list[dict] = []
    failed = 0
    from concurrent.futures import ThreadPoolExecutor, as_completed

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = {pool.submit(fetch_act, int(r[0])): int(r[0]) for r in acts}
        for i, fut in enumerate(as_completed(futs), 1):
            aid = futs[fut]
            try:
                res = fut.result()
            except TokenExpiredError:
                raise
            except Exception as exc:
                log.warning("fetch_act err act=%s: %s", aid, exc)
                res = None
            if res is None:
                failed += 1
            else:
                results.append(res)
            if i % 50 == 0:
                log.info("act_profit progress %d/%d ok=%d failed=%d", i, len(acts), len(results), failed)

    now = datetime.datetime.now(datetime.timezone.utc)
    rows, comm_map, goods_map = [], {}, {}
    for r in results:
        d0, d1 = date_map.get(r["act_id"], (None, None))
        rows.append((
            r["act_id"], snap, r["pact_id"], r["act_name"], r["owner_gh_id"], r["owner_name"],
            r["supplier_name"], r["activity_type"], r["gmv_fen"], r["refund_fen"], r["net_fen"],
            r["order_count"], r["goods_count"], r["commission_in_fen"], r["commission_out_fen"],
            r["income_fen"], r["pure_income_fen"], r["in_rate"], r["out_rate"], r["keep_rate"], r["keep_rate_net"],
            d0, d1, now,
        ))
        # psType 不是唯一键（同一个码在不同场景含义不同），主键必须带 ps_type_str；
        # 平台偶尔会返回重复项，按主键聚合而不是让 UPSERT 撞车。
        for c in r["commission"]:
            key = (r["act_id"], snap, c["direction"], int(c.get("psType") or 0),
                   str(c.get("psTypeStr") or ""))
            amt = int(c.get("amount") or 0)
            ori = int(c.get("oriAmount") or 0)
            ref = int(c.get("refundAmount") or 0)
            if key in comm_map:
                o = comm_map[key]
                comm_map[key] = o[:5] + (o[5] + amt, o[6] + ori, o[7] + ref, o[8])
            else:
                comm_map[key] = key + (amt, ori, ref, now)
        # 同规格可能多行返回，按主键合并件数
        for it in r["items"]:
            key = (r["act_id"], snap, it["act_goods_id"], it["unit"])
            if key in goods_map:
                o = goods_map[key]
                goods_map[key] = o[:6] + (o[6] + it["buy_count"], o[7] + it["refund_num"], o[8])
            else:
                goods_map[key] = (r["act_id"], snap, it["goods_id"], it["act_goods_id"],
                                  it["goods_name"], it["unit"], it["buy_count"],
                                  it["refund_num"], now)
    comm_rows = list(comm_map.values())
    goods_rows = list(goods_map.values())

    n = 0
    if rows:
        n += upsert_batch(
            """
            INSERT INTO fact_act_profit (
                act_id, snapshot_date, pact_id, act_name, owner_gh_id, owner_name,
                supplier_name, activity_type, gmv_fen, refund_fen, net_fen,
                order_count, goods_count, commission_in_fen, commission_out_fen,
                income_fen, pure_income_fen, in_rate, out_rate, keep_rate, keep_rate_net,
                first_order_date, last_order_date, updated_at
            ) VALUES %s
            ON CONFLICT (act_id, snapshot_date) DO UPDATE SET
                pact_id = EXCLUDED.pact_id, act_name = EXCLUDED.act_name,
                owner_gh_id = EXCLUDED.owner_gh_id, owner_name = EXCLUDED.owner_name,
                supplier_name = EXCLUDED.supplier_name, activity_type = EXCLUDED.activity_type,
                gmv_fen = EXCLUDED.gmv_fen, refund_fen = EXCLUDED.refund_fen, net_fen = EXCLUDED.net_fen,
                order_count = EXCLUDED.order_count, goods_count = EXCLUDED.goods_count,
                commission_in_fen = EXCLUDED.commission_in_fen,
                commission_out_fen = EXCLUDED.commission_out_fen, income_fen = EXCLUDED.income_fen,
                pure_income_fen = EXCLUDED.pure_income_fen,
                in_rate = EXCLUDED.in_rate, out_rate = EXCLUDED.out_rate,
                keep_rate = EXCLUDED.keep_rate, keep_rate_net = EXCLUDED.keep_rate_net,
                first_order_date = EXCLUDED.first_order_date,
                last_order_date = EXCLUDED.last_order_date, updated_at = NOW()
            """,
            rows,
        )
    if comm_rows:
        upsert_batch(
            """
            INSERT INTO fact_act_commission (
                act_id, snapshot_date, direction, ps_type, ps_type_str,
                amount_fen, ori_amount_fen, refund_fen, updated_at
            ) VALUES %s
            ON CONFLICT (act_id, snapshot_date, direction, ps_type, ps_type_str) DO UPDATE SET
                ps_type_str = EXCLUDED.ps_type_str, amount_fen = EXCLUDED.amount_fen,
                ori_amount_fen = EXCLUDED.ori_amount_fen, refund_fen = EXCLUDED.refund_fen,
                updated_at = NOW()
            """,
            comm_rows,
        )
    if goods_rows:
        upsert_batch(
            """
            INSERT INTO fact_act_goods (
                act_id, snapshot_date, goods_id, act_goods_id, goods_name,
                unit, buy_count, refund_num, updated_at
            ) VALUES %s
            ON CONFLICT (act_id, snapshot_date, act_goods_id, unit) DO UPDATE SET
                goods_id = EXCLUDED.goods_id, goods_name = EXCLUDED.goods_name,
                buy_count = EXCLUDED.buy_count, refund_num = EXCLUDED.refund_num,
                updated_at = NOW()
            """,
            goods_rows,
        )

    detail = (f"snapshot={snap} acts={len(acts)} ok={len(results)} failed={failed} "
              f"commission_rows={len(comm_rows)} goods_rows={len(goods_rows)}")
    log.info("act_profit done: %s", detail)
    return n, detail


def main():
    ap = argparse.ArgumentParser(description="活动级利润 ETL")
    ap.add_argument("--days", type=int, default=0, help="只看最近 N 天有单的活动；0=全部")
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--date", type=str, default="", help="快照日 YYYY-MM-DD，默认今天")
    args = ap.parse_args()
    snap = datetime.date.fromisoformat(args.date) if args.date else None
    n, detail = sync_act_profit(days=args.days, workers=args.workers, snapshot=snap)
    print(f"rows={n} {detail}")


if __name__ == "__main__":
    main()
