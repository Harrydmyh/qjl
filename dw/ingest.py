"""ETL ingestion, daily DM mart aggregation, and WeCom monitoring alerts."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import datetime
import re
import time
import requests

from .config import WECOM_WEBHOOK_URL, get_logger
from .db import finish_job_run, get_conn, init_schema, start_job_run, upsert_batch
from .qjl_client import QJLClient, TokenExpiredError

log = get_logger("qjl_dw.ingest")

PROVINCES = [
    "黑龙江", "内蒙古", "新疆", "西藏", "广西", "宁夏",
    "北京", "天津", "上海", "重庆",
    "河北", "山西", "辽宁", "吉林", "江苏", "浙江", "安徽", "福建", "江西", "山东",
    "河南", "湖北", "湖南", "广东", "海南", "四川", "贵州", "云南", "陕西", "甘肃", "青海",
    "台湾", "香港", "澳门",
]
MUNICIPALITIES = {"北京", "天津", "上海", "重庆"}


def parse_region(addr: str) -> tuple[str, str]:
    s = (addr or "").strip()
    if not s:
        return "", ""
    prov = ""
    rest = s
    for p in PROVINCES:
        if s.startswith(p):
            prov = p + ("市" if p in MUNICIPALITIES else ("省" if p not in ("内蒙古", "新疆", "西藏", "广西", "宁夏", "香港", "澳门") else ""))
            rest = s[len(p):].lstrip("省市自治区特别行政区 ")
            break
    if prov.rstrip("市") in MUNICIPALITIES:
        return prov, prov
    m = re.match(r"^([\u4e00-\u9fff]{2,8}?(?:市|自治州|地区|盟))", rest)
    city = m.group(1) if m else ""
    return prov, city


def _ms_to_dt(ms) -> datetime.datetime | None:
    if not ms:
        return None
    try:
        return datetime.datetime.fromtimestamp(int(ms) / 1000)
    except Exception:
        return None


def _parse_dt(val) -> datetime.datetime | None:
    if not val:
        return None
    if isinstance(val, (int, float)):
        return _ms_to_dt(val)
    s = str(val).strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def _dedupe(rows: list[tuple], key_cols: int) -> list[tuple]:
    """按前 key_cols 列去重（保留最后一条）。

    平台偶尔会在不同分页里重复返回同一单/同一售后，直接 execute_values 会触发
    `ON CONFLICT DO UPDATE command cannot affect row a second time`（2026-12-10
    10:46 / 11:16 两次同步就是这么挂的）。
    """
    if not rows:
        return rows
    seen = {}
    for r in rows:
        seen[r[:key_cols]] = r
    return list(seen.values())


def send_wecom(markdown_text: str):
    if not WECOM_WEBHOOK_URL:
        log.info("WECOM_WEBHOOK_URL not set; alert skipped:\n%s", markdown_text)
        return
    try:
        r = requests.post(
            WECOM_WEBHOOK_URL,
            json={"msgtype": "markdown", "markdown": {"content": markdown_text}},
            timeout=10,
        ).json()
        log.info("WeCom alert sent: errcode=%s errmsg=%s", r.get("errcode"), r.get("errmsg"))
    except Exception as exc:
        log.error("Failed to send WeCom alert: %s", exc)


def _run_with_audit(job_name: str, fn, *args, **kwargs):
    run_id = start_job_run(job_name)
    t0 = time.time()
    log.info("Job [%s] started (run_id=%d)", job_name, run_id)
    try:
        rows, detail = fn(*args, **kwargs)
        finish_job_run(run_id, "SUCCESS", t0, rows_affected=rows, detail=detail)
        log.info("Job [%s] finished SUCCESS: rows=%d, duration=%dms, detail=%s",
                 job_name, rows, int((time.time() - t0) * 1000), detail)
        return rows
    except TokenExpiredError as exc:
        finish_job_run(run_id, "TOKEN_EXPIRED", t0, detail=str(exc))
        log.error("Job [%s] TOKEN_EXPIRED: %s", job_name, exc)
        send_wecom(f"### ⚠️ 群接龙数据底座 Token 已失效\n- 任务：`{job_name}`\n- 错误：`{exc}`\n- 请尽快更新 `QJL_TOKEN` 并重启/补跑历史数据。")
        raise
    except Exception as exc:
        finish_job_run(run_id, "FAILED", t0, detail=repr(exc))
        log.exception("Job [%s] FAILED: %s", job_name, exc)
        send_wecom(f"### ❌ 群接龙数据底座任务异常\n- 任务：`{job_name}`\n- 异常：`{exc}`")
        raise


# ------------------------------------------------------------------ Job 1: 订单 + 售后
def sync_orders_and_after_sales(days: int = 2, max_as_pages: int = 20) -> tuple[int, str]:
    client = QJLClient()
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    beg = (now_utc - datetime.timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    end = now_utc.strftime("%Y-%m-%dT%H:%M:%S.000Z")

    order_rows = []
    order_count = 0
    for pg, batch in client.iter_orders(beg, end, page_size=100):
        order_count += len(batch)
        for o in batch:
            dt = _parse_dt(o.get("takePartTime")) or _ms_to_dt(o.get("createTime"))
            odate = dt.date() if dt else None
            prov, city = parse_region(o.get("address") or "")
            sup = o.get("superiorGhHomeInfo") or {}
            root = o.get("rootCertificateDataListDTO") or {}
            items = o.get("orderCertificateOfItemDTOS") or [{}]
            pay_total = int(o.get("payAmount") or 0)
            order_refund = int(o.get("refundAmount") or 0)
            n_items = len(items)
            # 行级实付：整单 payAmount 会被复制到每一行，直接 SUM 会重复累加。
            # 这里按「单价×件数」权重分摊整单实付，合计精确等于整单实付（含运费）。
            weights = [int(it.get("price") or 0) * int(it.get("buyCount") or 0) for it in items]
            wsum = sum(weights)
            if wsum > 0:
                shares = [round(pay_total * w / wsum) for w in weights]
                k = weights.index(max(weights))
            else:
                shares = [round(pay_total / n_items)] * n_items
                k = 0
            if shares:
                shares[k] += pay_total - sum(shares)  # 四舍五入差额补到权重最大的一行
            for idx, it in enumerate(items):
                item_no = str(it.get("orderItemNo") or f"idx_{idx}")
                # 行级退款优先用平台返回的行级值；缺失时把整单退款按行数平分，
                # 不能整单复制（多行订单会重复）。
                row_refund = it.get("refundAmount")
                if row_refund is None:
                    row_refund = int(order_refund / n_items)
                order_rows.append((
                    str(o.get("orderNo")), item_no, dt, o.get("createTime"), odate,
                    o.get("tradeStatus"), o.get("orderRefundStatus"), o.get("logisticsStatus"),
                    o.get("uid"), o.get("nickName") or "", o.get("linkName") or "", o.get("linkPhone") or "",
                    o.get("address") or "", prov, city,
                    o.get("actId"), o.get("pactId"), o.get("activityName") or "",
                    o.get("ghId") or "", o.get("pghId") or "", o.get("sghId") or "",
                    sup.get("ghName") or "", root.get("ghId") or "", root.get("ghName") or "",
                    it.get("actGoodsId"), it.get("goodsName") or "", it.get("oriGoodsName") or "", it.get("goodsUnit") or "",
                    int(it.get("buyCount") or 0), int(it.get("price") or 0),
                    pay_total, int(shares[idx]), int(it.get("refundNum") or 0),
                    int(row_refund or 0), order_refund,
                    int(it.get("userGoodsAgainNum") or 0), bool(it.get("asOrderFlag")),
                ))
        if pg % 10 == 0:
            log.info("sync_orders progress: page=%d orders=%d items=%d", pg, order_count, len(order_rows))

    order_rows = _dedupe(order_rows, 2)
    n_orders = upsert_batch(
        """
        INSERT INTO fact_orders (
            order_no, order_item_no, take_part_time, create_time_ms, order_date,
            trade_status, order_refund_status, logistics_status,
            uid, nick_name, link_name, link_phone, address, province, city,
            act_id, pact_id, activity_name, gh_id, pgh_id, sgh_id,
            superior_gh_name, supplier_gh_id, supplier_name,
            act_goods_id, goods_name, ori_goods_name, goods_unit,
            buy_count, price_fen, pay_amount_fen, line_amount_fen,
            refund_num, refund_amount_fen, order_refund_fen,
            user_goods_again_num, as_order_flag, updated_at
        ) VALUES %s
        ON CONFLICT (order_no, order_item_no) DO UPDATE SET
            trade_status = EXCLUDED.trade_status,
            order_refund_status = EXCLUDED.order_refund_status,
            logistics_status = EXCLUDED.logistics_status,
            line_amount_fen = EXCLUDED.line_amount_fen,
            refund_num = EXCLUDED.refund_num,
            refund_amount_fen = EXCLUDED.refund_amount_fen,
            order_refund_fen = EXCLUDED.order_refund_fen,
            as_order_flag = EXCLUDED.as_order_flag,
            updated_at = NOW()
        """,
        [(r + (datetime.datetime.now(datetime.timezone.utc),)) for r in order_rows],
    )

    as_rows = []
    for pg, batch in client.iter_after_sales(page_size=50, max_pages=max_as_pages):
        for r in batch:
            dt = _parse_dt(r.get("asCreateTime"))
            adate = dt.date() if dt else None
            items = r.get("orderItemList") or [{}]
            for idx, oi in enumerate(items):
                as_rows.append((
                    str(r.get("asOrderNo")), idx, str(r.get("orderNo") or ""),
                    dt, adate, r.get("asType"), r.get("asStatus"), r.get("asContent") or "",
                    oi.get("goodsName") or "", oi.get("goodsUnit") or "",
                    int(oi.get("buyQuantity") or 0), int(oi.get("groupPrice") or 0),
                    r.get("ghName") or "", datetime.datetime.now(datetime.timezone.utc),
                ))

    as_rows = _dedupe(as_rows, 2)
    n_as = upsert_batch(
        """
        INSERT INTO fact_after_sales (
            as_order_no, item_idx, order_no, as_create_time, as_date,
            as_type, as_status, as_content, goods_name, goods_unit,
            buy_quantity, group_price_fen, gh_name, updated_at
        ) VALUES %s
        ON CONFLICT (as_order_no, item_idx) DO UPDATE SET
            as_status = EXCLUDED.as_status,
            as_type = EXCLUDED.as_type,
            as_content = EXCLUDED.as_content,
            updated_at = NOW()
        """,
        as_rows,
    )
    return n_orders + n_as, f"days={days} orders={order_count} items_upserted={n_orders} as_upserted={n_as}"


# ------------------------------------------------------------------ Job 2: 商品 & 活动 UV 快照
def snapshot_daily_uv() -> tuple[int, str]:
    client = QJLClient()
    today = datetime.date.today()
    now_utc = datetime.datetime.now(datetime.timezone.utc)

    goods = client.fetch_goods_rank_today(max_pages=60)
    g_rows = [
        (
            today, int(g["goodsId"]), g.get("goodsName") or "",
            int(g.get("uv") or 0), int(g.get("buyQuantity") or 0), int(g.get("gmv") or 0),
            float(g.get("turnRate") or 0), int(g.get("againNumber") or 0), int(g.get("wishCount") or 0),
            str(g.get("latestStatisticTime") or ""), now_utc,
        )
        for g in goods if g.get("goodsId")
    ]
    n_goods = upsert_batch(
        """
        INSERT INTO snap_daily_goods (
            stat_date, goods_id, goods_name, uv, buy_quantity, gmv_fen,
            turn_rate, again_number, wish_count, latest_statistic_time, captured_at
        ) VALUES %s
        ON CONFLICT (stat_date, goods_id) DO UPDATE SET
            uv = GREATEST(snap_daily_goods.uv, EXCLUDED.uv),
            buy_quantity = GREATEST(snap_daily_goods.buy_quantity, EXCLUDED.buy_quantity),
            gmv_fen = GREATEST(snap_daily_goods.gmv_fen, EXCLUDED.gmv_fen),
            turn_rate = EXCLUDED.turn_rate,
            again_number = EXCLUDED.again_number,
            wish_count = GREATEST(snap_daily_goods.wish_count, EXCLUDED.wish_count),
            captured_at = NOW()
        """,
        g_rows,
    )

    acts = client.fetch_feed_activities(max_pages=12)
    act_dim_rows = []
    cutoff_ms = int((datetime.datetime.now() - datetime.timedelta(days=14)).timestamp() * 1000)
    recent_acts = []
    for a in acts:
        aid = int(a["actId"])
        pics = [p for p in (a.get("picList") or []) if p]
        act_dim_rows.append((
            aid, a.get("activityName") or "", a.get("activityType"),
            a.get("activityStatus"), a.get("pauseSw"),
            _ms_to_dt(a.get("createTime")), _ms_to_dt(a.get("endTime")),
            pics[0] if pics else "", now_utc,
        ))
        if (a.get("createTime") or 0) >= cutoff_ms or (a.get("activityStatus") == 10 and a.get("pauseSw") == 5):
            recent_acts.append(a)

    upsert_batch(
        """
        INSERT INTO dim_activities (
            act_id, activity_name, activity_type, activity_status, pause_sw,
            create_time, end_time, pic_first, updated_at
        ) VALUES %s
        ON CONFLICT (act_id) DO UPDATE SET
            activity_name = EXCLUDED.activity_name,
            activity_status = EXCLUDED.activity_status,
            pause_sw = EXCLUDED.pause_sw,
            end_time = EXCLUDED.end_time,
            updated_at = NOW()
        """,
        act_dim_rows,
    )

    # 合并最近2天有成交的 act_id + feed 近期活动（避免只抓 feed 导致大量成交活动 UV 漏抓）
    order_act_ids: list[int] = []
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT DISTINCT act_id FROM fact_orders WHERE order_date >= CURRENT_DATE - INTERVAL '2 days' AND act_id IS NOT NULL"
            )
            order_act_ids = [int(r[0]) for r in cur.fetchall()]

    target_map: dict[int, dict] = {}
    for a in recent_acts[:250]:
        target_map[int(a["actId"])] = a
    for aid in order_act_ids:
        if aid not in target_map:
            target_map[aid] = {"actId": aid, "viewCount": 0}
    targets = list(target_map.values())

    def _one_stat(a):
        aid = int(a["actId"])
        try:
            st = client.fetch_activity_stats(aid)
        except TokenExpiredError:
            raise
        except Exception as exc:
            log.debug("act_stats err %s: %s", aid, exc)
            st = {}
        ent = st.get("entiretyStats") or {}
        slf = st.get("selfStats") or {}
        hlp = st.get("helpStats") or {}
        return (
            today, aid, int(a.get("viewCount") or 0),
            int(ent.get("enterPersonCount") or 0), int(slf.get("enterPersonCount") or 0),
            int(hlp.get("enterPersonCount") or 0), int(ent.get("joinPersonCount") or 0),
            int(ent.get("orderCount") or 0), int(ent.get("shareCount") or 0),
            float(ent.get("conversionRate") or 0), now_utc,
        )

    uv_rows = []
    with ThreadPoolExecutor(max_workers=8) as ex:
        for row in ex.map(_one_stat, targets):
            uv_rows.append(row)

    n_uv = upsert_batch(
        """
        INSERT INTO snap_daily_act_uv (
            stat_date, act_id, view_count, enter_person_count, self_enter_count,
            help_enter_count, join_person_count, order_count, share_count,
            conversion_rate, captured_at
        ) VALUES %s
        ON CONFLICT (stat_date, act_id) DO UPDATE SET
            view_count = GREATEST(snap_daily_act_uv.view_count, EXCLUDED.view_count),
            enter_person_count = GREATEST(snap_daily_act_uv.enter_person_count, EXCLUDED.enter_person_count),
            self_enter_count = GREATEST(snap_daily_act_uv.self_enter_count, EXCLUDED.self_enter_count),
            help_enter_count = GREATEST(snap_daily_act_uv.help_enter_count, EXCLUDED.help_enter_count),
            join_person_count = GREATEST(snap_daily_act_uv.join_person_count, EXCLUDED.join_person_count),
            order_count = GREATEST(snap_daily_act_uv.order_count, EXCLUDED.order_count),
            share_count = GREATEST(snap_daily_act_uv.share_count, EXCLUDED.share_count),
            conversion_rate = EXCLUDED.conversion_rate,
            captured_at = NOW()
        """,
        uv_rows,
    )
    return n_goods + n_uv, f"goods_snap={n_goods} act_uv_snap={n_uv}"


# ------------------------------------------------------------------ Job 3: 团长档案 + 子团开团流水
def sync_leaders_and_child_opens(enrich_limit: int = 80, act_scan_limit: int = 120) -> tuple[int, str]:
    client = QJLClient()
    now_utc = datetime.datetime.now(datetime.timezone.utc)

    leader_rows = []
    for pg, batch in client.iter_selection_leaders(page_size=50, max_pages=160):
        for it in batch:
            gid = it.get("childGhId")
            if not gid:
                continue
            leader_rows.append((
                gid, it.get("ghName") or "",
                _ms_to_dt(it.get("createTime")), _ms_to_dt(it.get("followTime")),
                int(it.get("followHelpSaleOrderCount") or 0),
                int(it.get("followHelpSaleAmount") or 0),
                now_utc,
            ))
    n_leaders = upsert_batch(
        """
        INSERT INTO dim_leaders (
            gh_id, gh_name, create_relation_time, latest_help_sale_time,
            total_order_count, total_help_income_fen, updated_at
        ) VALUES %s
        ON CONFLICT (gh_id) DO UPDATE SET
            gh_name = EXCLUDED.gh_name,
            latest_help_sale_time = GREATEST(dim_leaders.latest_help_sale_time, EXCLUDED.latest_help_sale_time),
            total_order_count = EXCLUDED.total_order_count,
            total_help_income_fen = EXCLUDED.total_help_income_fen,
            updated_at = NOW()
        """,
        leader_rows,
    )

    # Enrich leaders missing detail or stale > 7 days
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT gh_id FROM dim_leaders
                WHERE detail_synced_at IS NULL OR detail_synced_at < NOW() - INTERVAL '7 days'
                ORDER BY total_help_income_fen DESC NULLS LAST
                LIMIT %s
                """,
                (enrich_limit,),
            )
            to_enrich = [r[0] for r in cur.fetchall()]

    def _enrich_one(gid: str):
        hdr = client.fetch_leader_header(gid)
        hm = client.fetch_leader_home(gid)
        pos = ((hm.get("editDeliverAddrInfoParam") or {}).get("positionDetail")) or ""
        prov, city = parse_region(pos)
        return (
            gid, hm.get("userNickName") or "", int(hdr.get("fansNum") or 0),
            hdr.get("originType"), pos, prov, city, now_utc,
        )

    enriched = []
    if to_enrich:
        with ThreadPoolExecutor(max_workers=4) as ex:
            for res in ex.map(_enrich_one, to_enrich):
                enriched.append(res)
        upsert_batch(
            """
            INSERT INTO dim_leaders (
                gh_id, user_nick_name, fans_num, origin_type,
                position_detail, province, city, detail_synced_at
            ) VALUES %s
            ON CONFLICT (gh_id) DO UPDATE SET
                user_nick_name = COALESCE(NULLIF(EXCLUDED.user_nick_name, ''), dim_leaders.user_nick_name),
                fans_num = EXCLUDED.fans_num,
                origin_type = COALESCE(EXCLUDED.origin_type, dim_leaders.origin_type),
                position_detail = COALESCE(NULLIF(EXCLUDED.position_detail, ''), dim_leaders.position_detail),
                province = COALESCE(NULLIF(EXCLUDED.province, ''), dim_leaders.province),
                city = COALESCE(NULLIF(EXCLUDED.city, ''), dim_leaders.city),
                detail_synced_at = NOW()
            """,
            enriched,
        )

    # Scan child activity opens for active/recent parent activities
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT act_id FROM dim_activities
                WHERE activity_status = 10 AND pause_sw = 5
                ORDER BY create_time DESC NULLS LAST
                LIMIT %s
                """,
                (act_scan_limit,),
            )
            parent_ids = [r[0] for r in cur.fetchall()]

    child_rows = []
    for pid in parent_ids:
        kids = client.fetch_child_activities(pid, max_pages=3)
        for k in kids:
            cid = k.get("actId")
            dt = _ms_to_dt(k.get("createTime"))
            if not cid or not dt:
                continue
            child_rows.append((
                int(cid), int(pid), k.get("ghId") or "", k.get("ghName") or "",
                dt, dt.date(), dt.hour, now_utc,
            ))

    n_children = upsert_batch(
        """
        INSERT INTO fact_child_open_logs (
            child_act_id, parent_act_id, leader_gh_id, leader_name,
            create_time, open_date, open_hour, updated_at
        ) VALUES %s
        ON CONFLICT (child_act_id) DO NOTHING
        """,
        child_rows,
    )
    return n_leaders + n_children, f"leaders={n_leaders} enriched={len(enriched)} child_opens={n_children}"


# ------------------------------------------------------------------ Job 4: 宽表聚合（可重算某一天，含当天）
def build_daily_marts(stat_date: datetime.date | None = None) -> tuple[int, str]:
    """重算指定日期（默认昨天）的 4 张宽表。幂等，可重复跑；当天数据可每小时刷新。"""
    target = stat_date or (datetime.date.today() - datetime.timedelta(days=1))
    prev = target - datetime.timedelta(days=1)

    with get_conn() as conn:
        with conn.cursor() as cur:
            # 1. dm_activity_daily —— 以「当天有单/有UV/有子团开团/有活动档案」的活动为全集。
            #    早期版本从 dim_activities 出发 LEFT JOIN 订单，活动档案不全（只同步到几百个），
            #    当天有单的活动八成不在档案里 → GMV 少一个数量级。这里改成先并集再左连档案。
            cur.execute(
                """
                WITH ord AS (
                    SELECT
                        COALESCE(NULLIF(pact_id, 0), act_id) AS act_id,
                        COUNT(DISTINCT uid) AS buyer_count,
                        COUNT(DISTINCT order_no) AS order_count,
                        ROUND(SUM(line_amount_fen) / 100.0, 2) AS gmv_yuan,
                        ROUND(SUM(refund_amount_fen) / 100.0, 2) AS refund_yuan,
                        COUNT(DISTINCT CASE WHEN user_goods_again_num > 0 THEN uid END) AS repeat_buyers,
                        MAX(activity_name) AS activity_name,
                        MAX(supplier_name) AS supplier_name
                    FROM fact_orders
                    WHERE order_date = %s AND act_id IS NOT NULL
                    GROUP BY 1
                ),
                asf AS (
                    SELECT
                        COALESCE(NULLIF(o.pact_id, 0), o.act_id) AS act_id,
                        COUNT(DISTINCT CASE WHEN a.as_type = 1 THEN a.as_order_no END) AS only_refund_cnt,
                        COUNT(DISTINCT CASE WHEN a.as_type = 2 THEN a.as_order_no END) AS return_refund_cnt,
                        COUNT(DISTINCT CASE WHEN a.as_type = 3 THEN a.as_order_no END) AS exchange_cnt
                    FROM fact_after_sales a
                    JOIN fact_orders o ON a.order_no = o.order_no
                    WHERE a.as_date = %s
                    GROUP BY 1
                ),
                uv AS (
                    SELECT
                        c.act_id,
                        CASE
                            WHEN p.enter_person_count IS NOT NULL THEN GREATEST(0, c.enter_person_count - p.enter_person_count)
                            WHEN da.create_time::date = c.stat_date THEN c.enter_person_count
                            ELSE 0
                        END AS uv_delta
                    FROM snap_daily_act_uv c
                    LEFT JOIN snap_daily_act_uv p ON p.act_id = c.act_id AND p.stat_date = %s
                    LEFT JOIN dim_activities da ON da.act_id = c.act_id
                    WHERE c.stat_date = %s
                ),
                opens AS (
                    SELECT parent_act_id AS act_id, COUNT(*) AS help_act_count
                    FROM fact_child_open_logs WHERE open_date = %s
                    GROUP BY 1
                ),
                top3 AS (
                    SELECT act_id, STRING_AGG(superior_gh_name, '、' ORDER BY gmv_fen DESC) AS top3_leaders
                    FROM (
                        SELECT
                            COALESCE(NULLIF(pact_id, 0), act_id) AS act_id,
                            superior_gh_name,
                            SUM(line_amount_fen) AS gmv_fen,
                            ROW_NUMBER() OVER (
                                PARTITION BY COALESCE(NULLIF(pact_id, 0), act_id)
                                ORDER BY SUM(line_amount_fen) DESC
                            ) AS rn
                        FROM fact_orders
                        WHERE order_date = %s
                          AND pgh_id <> ''
                          AND COALESCE(superior_gh_name, '') <> ''
                        GROUP BY 1, 2
                    ) x
                    WHERE x.rn <= 3
                    GROUP BY 1
                ),
                acts AS (
                    SELECT act_id FROM ord
                    UNION SELECT act_id FROM uv
                    UNION SELECT act_id FROM opens
                    UNION SELECT act_id FROM dim_activities
                )
                INSERT INTO dm_activity_daily (
                    stat_date, act_id, activity_name, publish_time, activity_status,
                    supplier_name, category_l1, help_act_count, buyer_count, order_count,
                    gmv_yuan, refund_yuan, uv_delta, conversion_rate, repurchase_rate,
                    top3_leaders, only_refund_cnt, return_refund_cnt, exchange_cnt, updated_at
                )
                SELECT
                    %s, a.act_id,
                    COALESCE(NULLIF(d.activity_name, ''), o.activity_name),
                    d.create_time, d.activity_status,
                    COALESCE(NULLIF(d.supplier_name, ''), o.supplier_name),
                    d.category_l1,
                    COALESCE(op.help_act_count, 0), COALESCE(o.buyer_count, 0), COALESCE(o.order_count, 0),
                    COALESCE(o.gmv_yuan, 0), COALESCE(o.refund_yuan, 0), COALESCE(u.uv_delta, 0),
                    CASE WHEN COALESCE(u.uv_delta, 0) > 0 THEN ROUND(COALESCE(o.buyer_count, 0)::numeric / u.uv_delta, 4) ELSE 0 END,
                    CASE WHEN COALESCE(o.buyer_count, 0) > 0 THEN ROUND(COALESCE(o.repeat_buyers, 0)::numeric / o.buyer_count, 4) ELSE 0 END,
                    t3.top3_leaders,
                    COALESCE(af.only_refund_cnt, 0), COALESCE(af.return_refund_cnt, 0), COALESCE(af.exchange_cnt, 0),
                    NOW()
                FROM acts a
                LEFT JOIN dim_activities d ON d.act_id = a.act_id
                LEFT JOIN ord o ON o.act_id = a.act_id
                LEFT JOIN asf af ON af.act_id = a.act_id
                LEFT JOIN uv u ON u.act_id = a.act_id
                LEFT JOIN opens op ON op.act_id = a.act_id
                LEFT JOIN top3 t3 ON t3.act_id = a.act_id
                WHERE COALESCE(o.order_count, 0) > 0
                   OR COALESCE(op.help_act_count, 0) > 0
                   OR COALESCE(u.uv_delta, 0) > 0
                ON CONFLICT (stat_date, act_id) DO UPDATE SET
                    buyer_count = EXCLUDED.buyer_count, order_count = EXCLUDED.order_count,
                    gmv_yuan = EXCLUDED.gmv_yuan, refund_yuan = EXCLUDED.refund_yuan,
                    uv_delta = EXCLUDED.uv_delta, conversion_rate = EXCLUDED.conversion_rate,
                    repurchase_rate = EXCLUDED.repurchase_rate,
                    top3_leaders = EXCLUDED.top3_leaders,
                    only_refund_cnt = EXCLUDED.only_refund_cnt,
                    return_refund_cnt = EXCLUDED.return_refund_cnt,
                    exchange_cnt = EXCLUDED.exchange_cnt, updated_at = NOW()
                """,
                (target, target, prev, target, target, target, target),
            )
            c1 = cur.rowcount

            # 2. dm_goods_daily —— 销量/GMV 一律按订单商品明细算；快照只提供 UV/心愿单。
            #    早期版本整张表来自 12:30 的商品榜快照，当天只有几十件销量，和订单差两个数量级。
            cur.execute(
                """
                WITH ord AS (
                    SELECT
                        act_goods_id AS goods_id,
                        MAX(goods_name) AS goods_name,
                        SUM(buy_count) AS buy_quantity,
                        COUNT(DISTINCT order_no) AS order_count,
                        COUNT(DISTINCT uid) AS buyer_count,
                        COUNT(DISTINCT CASE WHEN user_goods_again_num > 0 THEN uid END) AS repeat_buyer_count,
                        SUM(line_amount_fen) AS gmv_fen,
                        SUM(refund_amount_fen) AS refund_fen
                    FROM fact_orders
                    WHERE order_date = %s AND act_goods_id IS NOT NULL
                    GROUP BY 1
                ),
                asf AS (
                    SELECT
                        o.act_goods_id AS goods_id,
                        COUNT(DISTINCT CASE WHEN a.as_type = 1 THEN a.as_order_no END) AS only_refund_cnt,
                        COUNT(DISTINCT CASE WHEN a.as_type = 2 THEN a.as_order_no END) AS return_refund_cnt,
                        COUNT(DISTINCT CASE WHEN a.as_type = 3 THEN a.as_order_no END) AS exchange_cnt
                    FROM fact_after_sales a
                    JOIN fact_orders o ON a.order_no = o.order_no
                    WHERE a.as_date = %s AND o.act_goods_id IS NOT NULL
                    GROUP BY 1
                ),
                snap_raw AS (
                    SELECT goods_id, TRIM(goods_name) AS goods_name, uv, wish_count
                    FROM snap_daily_goods
                    WHERE stat_date = %s
                ),
                snap_by_id AS (
                    SELECT goods_id, MAX(goods_name) AS goods_name, MAX(uv) AS uv, MAX(wish_count) AS wish_count
                    FROM snap_raw
                    GROUP BY 1
                ),
                snap_by_name AS (
                    SELECT goods_name, MAX(uv) AS uv, MAX(wish_count) AS wish_count
                    FROM snap_raw
                    WHERE goods_name <> ''
                    GROUP BY 1
                ),
                ord_enriched AS (
                    SELECT
                        o.goods_id,
                        o.goods_name,
                        o.buy_quantity,
                        o.order_count,
                        o.buyer_count,
                        o.repeat_buyer_count,
                        o.gmv_fen,
                        o.refund_fen,
                        COALESCE(si.uv, sn.uv, 0) AS uv,
                        COALESCE(si.wish_count, sn.wish_count, 0) AS wish_count,
                        COALESCE(af.return_refund_cnt, 0) AS return_refund_cnt,
                        COALESCE(af.only_refund_cnt, 0) AS only_refund_cnt,
                        COALESCE(af.exchange_cnt, 0) AS exchange_cnt
                    FROM ord o
                    LEFT JOIN snap_by_id si ON si.goods_id = o.goods_id
                    LEFT JOIN snap_by_name sn ON sn.goods_name = TRIM(o.goods_name)
                    LEFT JOIN asf af ON af.goods_id = o.goods_id
                ),
                snap_only AS (
                    SELECT
                        si.goods_id,
                        si.goods_name,
                        0::bigint AS buy_quantity,
                        0::bigint AS order_count,
                        0::bigint AS buyer_count,
                        0::bigint AS repeat_buyer_count,
                        0::bigint AS gmv_fen,
                        0::bigint AS refund_fen,
                        si.uv,
                        si.wish_count,
                        0::bigint AS return_refund_cnt,
                        0::bigint AS only_refund_cnt,
                        0::bigint AS exchange_cnt
                    FROM snap_by_id si
                    WHERE NOT EXISTS (SELECT 1 FROM ord o WHERE o.goods_id = si.goods_id)
                      AND NOT EXISTS (SELECT 1 FROM ord o WHERE TRIM(o.goods_name) = si.goods_name AND si.goods_name <> '')
                ),
                combined AS (
                    SELECT * FROM ord_enriched
                    UNION ALL
                    SELECT * FROM snap_only
                )
                INSERT INTO dm_goods_daily (
                    stat_date, goods_id, goods_name, sales_rank, buy_quantity, gmv_yuan,
                    buyer_count, order_count, repeat_buyer_count, repurchase_rate,
                    uv, conversion_rate, refund_yuan, return_refund_cnt, only_refund_cnt,
                    exchange_cnt, refund_rate, wish_count, updated_at
                )
                SELECT
                    %s, c.goods_id, c.goods_name,
                    ROW_NUMBER() OVER (ORDER BY c.gmv_fen DESC, c.buy_quantity DESC, c.uv DESC),
                    c.buy_quantity, ROUND(c.gmv_fen / 100.0, 2),
                    c.buyer_count, c.order_count, c.repeat_buyer_count,
                    CASE WHEN c.buyer_count > 0
                         THEN ROUND(c.repeat_buyer_count::numeric / c.buyer_count, 4) ELSE 0 END,
                    c.uv,
                    CASE WHEN c.uv > 0
                         THEN ROUND(c.buyer_count::numeric / c.uv, 4) ELSE 0 END,
                    ROUND(c.refund_fen / 100.0, 2),
                    c.return_refund_cnt, c.only_refund_cnt, c.exchange_cnt,
                    CASE WHEN c.gmv_fen > 0
                         THEN ROUND(c.refund_fen::numeric / c.gmv_fen, 4) ELSE 0 END,
                    c.wish_count, NOW()
                FROM combined c
                ON CONFLICT (stat_date, goods_id) DO UPDATE SET
                    goods_name = EXCLUDED.goods_name, sales_rank = EXCLUDED.sales_rank,
                    buy_quantity = EXCLUDED.buy_quantity, gmv_yuan = EXCLUDED.gmv_yuan,
                    buyer_count = EXCLUDED.buyer_count, order_count = EXCLUDED.order_count,
                    repeat_buyer_count = EXCLUDED.repeat_buyer_count,
                    repurchase_rate = EXCLUDED.repurchase_rate,
                    uv = EXCLUDED.uv, conversion_rate = EXCLUDED.conversion_rate,
                    refund_yuan = EXCLUDED.refund_yuan,
                    return_refund_cnt = EXCLUDED.return_refund_cnt,
                    only_refund_cnt = EXCLUDED.only_refund_cnt,
                    exchange_cnt = EXCLUDED.exchange_cnt, refund_rate = EXCLUDED.refund_rate,
                    wish_count = EXCLUDED.wish_count, updated_at = NOW()
                """,
                (target, target, target, target),
            )
            c2 = cur.rowcount

            # 3. dm_leader_act_daily —— 子团维度；0 成交的团也进（开团但没卖动同样要看）
            cur.execute(
                """
                WITH ord AS (
                    SELECT
                        pgh_id AS leader_gh_id,
                        act_id AS child_act_id,
                        MAX(superior_gh_name) AS leader_name,
                        MAX(pact_id) AS parent_act_id,
                        MAX(activity_name) AS activity_name,
                        COUNT(DISTINCT uid) AS buyer_count,
                        COUNT(DISTINCT order_no) AS order_count,
                        ROUND(SUM(line_amount_fen) / 100.0, 2) AS gmv_yuan,
                        CASE WHEN COUNT(DISTINCT order_no) > 0
                             THEN ROUND((SUM(line_amount_fen) / 100.0) / COUNT(DISTINCT order_no), 2) ELSE 0 END AS avg_order_yuan,
                        ROUND(SUM(refund_amount_fen) / 100.0, 2) AS refund_yuan
                    FROM fact_orders
                    WHERE order_date = %s AND pgh_id <> ''
                    GROUP BY 1, 2
                ),
                kids AS (
                    SELECT child_act_id, leader_gh_id, leader_name, parent_act_id, create_time AS open_time
                    FROM fact_child_open_logs
                    WHERE open_date = %s AND leader_gh_id <> ''
                ),
                base AS (
                    SELECT leader_gh_id, child_act_id FROM ord
                    UNION SELECT leader_gh_id, child_act_id FROM kids
                )
                INSERT INTO dm_leader_act_daily (
                    stat_date, leader_gh_id, leader_name, parent_act_id, activity_name,
                    child_act_id, open_time, buyer_count, order_count, gmv_yuan,
                    avg_order_yuan, refund_yuan, updated_at
                )
                SELECT
                    %s, b.leader_gh_id,
                    COALESCE(NULLIF(o.leader_name, ''), NULLIF(k.leader_name, ''), l.gh_name, b.leader_gh_id),
                    COALESCE(o.parent_act_id, k.parent_act_id),
                    COALESCE(NULLIF(o.activity_name, ''), d.activity_name),
                    b.child_act_id, k.open_time,
                    COALESCE(o.buyer_count, 0), COALESCE(o.order_count, 0),
                    COALESCE(o.gmv_yuan, 0), COALESCE(o.avg_order_yuan, 0), COALESCE(o.refund_yuan, 0),
                    NOW()
                FROM base b
                LEFT JOIN ord o ON o.leader_gh_id = b.leader_gh_id AND o.child_act_id = b.child_act_id
                LEFT JOIN kids k ON k.child_act_id = b.child_act_id
                LEFT JOIN dim_leaders l ON l.gh_id = b.leader_gh_id
                LEFT JOIN dim_activities d ON d.act_id = COALESCE(o.parent_act_id, k.parent_act_id)
                WHERE COALESCE(o.order_count, 0) > 0 OR k.child_act_id IS NOT NULL
                ON CONFLICT (stat_date, leader_gh_id, child_act_id) DO UPDATE SET
                    leader_name = EXCLUDED.leader_name, parent_act_id = EXCLUDED.parent_act_id,
                    activity_name = EXCLUDED.activity_name, open_time = EXCLUDED.open_time,
                    buyer_count = EXCLUDED.buyer_count, order_count = EXCLUDED.order_count,
                    gmv_yuan = EXCLUDED.gmv_yuan, avg_order_yuan = EXCLUDED.avg_order_yuan,
                    refund_yuan = EXCLUDED.refund_yuan, updated_at = NOW()
                """,
                (target, target, target),
            )
            c3 = cur.rowcount

            # 4. dm_leader_daily —— 团长日榜；有单或有开团的团长都保留（不再依赖档案表）
            cur.execute(
                """
                WITH ord AS (
                    SELECT
                        pgh_id AS leader_gh_id,
                        MAX(superior_gh_name) AS leader_name,
                        COUNT(DISTINCT act_id) AS paid_act_count,
                        COUNT(DISTINCT order_no) AS order_count,
                        COUNT(DISTINCT uid) AS buyer_count,
                        ROUND(SUM(line_amount_fen) / 100.0, 2) AS gmv_yuan,
                        ROUND(SUM(line_amount_fen - refund_amount_fen) / 100.0, 2) AS net_gmv_yuan
                    FROM fact_orders
                    WHERE order_date = %s AND pgh_id <> ''
                    GROUP BY 1
                ),
                top3 AS (
                    SELECT leader_gh_id, STRING_AGG(activity_name, '、' ORDER BY gmv_fen DESC) AS top3_acts
                    FROM (
                        SELECT
                            pgh_id AS leader_gh_id,
                            activity_name,
                            SUM(line_amount_fen) AS gmv_fen,
                            ROW_NUMBER() OVER (PARTITION BY pgh_id ORDER BY SUM(line_amount_fen) DESC) AS rn
                        FROM fact_orders
                        WHERE order_date = %s AND pgh_id <> '' AND COALESCE(activity_name, '') <> ''
                        GROUP BY 1, 2
                    ) x
                    WHERE x.rn <= 3
                    GROUP BY 1
                ),
                op AS (
                    SELECT
                        leader_gh_id,
                        COUNT(*) AS open_count,
                        STRING_AGG(open_hour || ':00(' || cnt || ')', '、' ORDER BY open_hour) AS open_hour_dist
                    FROM (
                        SELECT leader_gh_id, open_hour, COUNT(*) AS cnt
                        FROM fact_child_open_logs WHERE open_date = %s AND leader_gh_id <> ''
                        GROUP BY 1, 2
                    ) t
                    GROUP BY 1
                ),
                base AS (
                    SELECT gh_id AS leader_gh_id FROM dim_leaders
                    UNION SELECT leader_gh_id FROM ord
                    UNION SELECT leader_gh_id FROM op
                )
                INSERT INTO dm_leader_daily (
                    stat_date, leader_gh_id, leader_name, user_nick_name, create_relation_time,
                    fans_num, province, city, latest_help_sale_time,
                    open_count, paid_act_count, order_count, buyer_count,
                    gmv_yuan, net_gmv_yuan, avg_order_yuan, top3_acts, open_hour_dist,
                    eval_activity, eval_order, eval_gmv, updated_at
                )
                SELECT
                    %s, b.leader_gh_id,
                    COALESCE(NULLIF(l.gh_name, ''), NULLIF(o.leader_name, ''), b.leader_gh_id),
                    l.user_nick_name, l.create_relation_time,
                    COALESCE(l.fans_num, 0), l.province, l.city, l.latest_help_sale_time,
                    COALESCE(op.open_count, 0), COALESCE(o.paid_act_count, 0),
                    COALESCE(o.order_count, 0), COALESCE(o.buyer_count, 0),
                    COALESCE(o.gmv_yuan, 0), COALESCE(o.net_gmv_yuan, 0),
                    CASE WHEN COALESCE(o.order_count, 0) > 0
                         THEN ROUND(COALESCE(o.gmv_yuan, 0) / o.order_count, 2) ELSE 0 END,
                    t3.top3_acts, COALESCE(op.open_hour_dist, ''),
                    CASE WHEN COALESCE(op.open_count, 0) >= 10 THEN '优秀'
                         WHEN COALESCE(op.open_count, 0) >= 3 THEN '一般' ELSE '较差' END,
                    CASE WHEN COALESCE(o.order_count, 0) >= 10 THEN '优秀'
                         WHEN COALESCE(o.order_count, 0) >= 2 THEN '一般' ELSE '较差' END,
                    CASE WHEN COALESCE(o.gmv_yuan, 0) >= 500 THEN '优秀'
                         WHEN COALESCE(o.gmv_yuan, 0) >= 100 THEN '一般' ELSE '较差' END,
                    NOW()
                FROM base b
                LEFT JOIN dim_leaders l ON l.gh_id = b.leader_gh_id
                LEFT JOIN ord o ON o.leader_gh_id = b.leader_gh_id
                LEFT JOIN op ON op.leader_gh_id = b.leader_gh_id
                LEFT JOIN top3 t3 ON t3.leader_gh_id = b.leader_gh_id
                WHERE COALESCE(o.order_count, 0) > 0 OR COALESCE(op.open_count, 0) > 0
                ON CONFLICT (stat_date, leader_gh_id) DO UPDATE SET
                    leader_name = EXCLUDED.leader_name,
                    open_count = EXCLUDED.open_count, paid_act_count = EXCLUDED.paid_act_count,
                    order_count = EXCLUDED.order_count, buyer_count = EXCLUDED.buyer_count,
                    gmv_yuan = EXCLUDED.gmv_yuan, net_gmv_yuan = EXCLUDED.net_gmv_yuan,
                    avg_order_yuan = EXCLUDED.avg_order_yuan, top3_acts = EXCLUDED.top3_acts,
                    open_hour_dist = EXCLUDED.open_hour_dist,
                    eval_activity = EXCLUDED.eval_activity, eval_order = EXCLUDED.eval_order,
                    eval_gmv = EXCLUDED.eval_gmv, updated_at = NOW()
                """,
                (target, target, target, target),
            )
            c4 = cur.rowcount

    return c1 + c2 + c3 + c4, f"date={target} dm_act={c1} dm_goods={c2} dm_leader_act={c3} dm_leader={c4}"


# ------------------------------------------------------------------ Job 5: 监控告警
def run_alerts() -> tuple[int, str]:
    client = QJLClient()
    client.check_health()

    alerts = []
    with get_conn() as conn:
        with conn.cursor() as cur:
            # 1. Breakout products in last 2 hours (>= 3 distinct leaders)
            cur.execute(
                """
                SELECT activity_name, COUNT(DISTINCT pgh_id) AS leaders, COUNT(DISTINCT order_no) AS orders
                FROM fact_orders
                WHERE take_part_time >= NOW() - INTERVAL '2 hours' AND pgh_id <> ''
                GROUP BY activity_name
                HAVING COUNT(DISTINCT pgh_id) >= 3
                ORDER BY orders DESC LIMIT 5
                """
            )
            hot = cur.fetchall()
            if hot:
                alerts.append("**🔥 2小时起量爆品（≥3位团长出单）**\n" + "\n".join(
                    f"- {r[0][:28]}：{r[1]} 位团长 / {r[2]} 单" for r in hot
                ))

            # 2. High refund rate activities in last 3 days
            cur.execute(
                """
                SELECT activity_name, COUNT(DISTINCT order_no) AS orders,
                       ROUND(SUM(refund_amount_fen)::numeric / NULLIF(SUM(line_amount_fen), 0) * 100, 1) AS ref_pct
                FROM fact_orders
                WHERE order_date >= CURRENT_DATE - 3
                GROUP BY activity_name
                HAVING COUNT(DISTINCT order_no) >= 10
                   AND SUM(refund_amount_fen)::numeric / NULLIF(SUM(line_amount_fen), 0) >= 0.08
                ORDER BY ref_pct DESC LIMIT 5
                """
            )
            bad = cur.fetchall()
            if bad:
                alerts.append("**🚨 高退款率预警（近3天 ≥8% 且 ≥10单）**\n" + "\n".join(
                    f"- {r[0][:28]}：退款率 {r[2]}%（{r[1]} 单）" for r in bad
                ))

    if alerts:
        send_wecom("### 📊 群接龙数据监控告警\n" + "\n\n".join(alerts))
    return len(alerts), f"alerts_triggered={len(alerts)}"


def main():
    ap = argparse.ArgumentParser(description="QJL Data Warehouse CLI")
    ap.add_argument("--init-db", action="store_true", help="Initialize PostgreSQL tables")
    ap.add_argument("--job", choices=["orders", "uv", "leaders", "marts", "alerts", "all"], help="Run a specific job")
    ap.add_argument("--days", type=int, default=2, help="Lookback days for orders sync (e.g., 30 for backfill)")
    ap.add_argument("--date", type=str, default="", help="Target YYYY-MM-DD for marts")
    ap.add_argument("--from", dest="date_from", type=str, default="", help="Marts backfill start YYYY-MM-DD")
    ap.add_argument("--to", dest="date_to", type=str, default="", help="Marts backfill end YYYY-MM-DD (default: today)")
    args = ap.parse_args()

    if args.init_db:
        init_schema()
    if not args.job:
        return

    if args.job in ("orders", "all"):
        _run_with_audit("sync_orders_and_after_sales", sync_orders_and_after_sales, days=args.days)
    if args.job in ("uv", "all"):
        _run_with_audit("snapshot_daily_uv", snapshot_daily_uv)
    if args.job in ("leaders", "all"):
        _run_with_audit("sync_leaders_and_child_opens", sync_leaders_and_child_opens)
    if args.job in ("marts", "all"):
        if args.date_from:
            d0 = datetime.date.fromisoformat(args.date_from)
            d1 = datetime.date.fromisoformat(args.date_to) if args.date_to else datetime.date.today()
            if d0 > d1:
                raise SystemExit("--from 必须早于 --to")
            day = d0
            while day <= d1:
                _run_with_audit("build_daily_marts", build_daily_marts, stat_date=day)
                day += datetime.timedelta(days=1)
        else:
            dt = datetime.date.fromisoformat(args.date) if args.date else None
            _run_with_audit("build_daily_marts", build_daily_marts, stat_date=dt)
    if args.job in ("alerts", "all"):
        _run_with_audit("run_alerts", run_alerts)


if __name__ == "__main__":
    main()
