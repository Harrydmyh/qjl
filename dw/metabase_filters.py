"""给 Metabase 看板加筛选器 + 新增「客户分布」地图看板。

直接生成 SQL 写入 Metabase 应用库（和 qjl_dw 同库）。可重复执行（按卡片名/看板名幂等）。
用法：python3 dw/metabase_filters.py > /tmp/mb.sql && docker exec -i qjl-postgres psql -U qjl -d qjl_dw -v ON_ERROR_STOP=1 < /tmp/mb.sql
"""
import json
import secrets
import string
import uuid

DB = 2
COLLECTION = 5
CREATOR = 1
GEO_KEY = "china_provinces"


def q(s: str) -> str:
    return "'" + s.replace("'", "''") + "'"


def nanoid() -> str:
    a = string.ascii_letters + string.digits + "_-"
    return "".join(secrets.choice(a) for _ in range(21))


def tag(name, display, kind, field_id=None, widget=None):
    t = {"id": str(uuid.uuid5(uuid.NAMESPACE_DNS, name + display)), "name": name,
         "display-name": display, "type": kind}
    if field_id:
        t["dimension"] = ["field", field_id, None]
        t["widget-type"] = widget
    return t


def dq(sql, tags):
    return json.dumps({"type": "native", "database": DB,
                       "native": {"query": sql, "template-tags": tags}}, ensure_ascii=False)


# ---- 参数定义（看板级） ----
def P(pid, name, slug, ptype, section):
    return {"id": pid, "name": name, "slug": slug, "type": ptype, "sectionId": section}


DATE = lambda pid="d_date": P(pid, "日期", "date", "date/all-options", "date")
SUPP = lambda: P("d_supplier", "供应商", "supplier", "string/=", "string")
PROV = lambda: P("d_prov", "省份", "province", "string/=", "string")
GOODS = lambda: P("d_goods", "商品名称", "goods", "string/contains", "string")
LEADER = lambda: P("d_leader", "团长", "leader", "string/contains", "string")
ACTN = lambda: P("d_act", "团名", "act", "string/contains", "string")
VERD = lambda: P("d_verdict", "结论", "verdict", "string/=", "string")

# 字段 id（metabase_field）
F = dict(
    act_name=5779, act_supplier=5781, act_open=5782, act_verdict=5797,
    daily_date=5799,
    goods_name=5811, goods_supplier=5812, goods_last=5818,
    leader_name=5820, leader_last=5829,
    dma_date=447, dma_supplier=452, dma_act=449,
    dmg_date=467, dmg_name=469,
    dmla_date=486, dmla_leader=488,
    dml_date=499, dml_leader=501,
    fo_date=675, fo_prov=684, fo_city=685, fo_supplier=694,
    as_date=653, open_date=668,
)

# 卡片定义: id -> (sql, tags, {param_id: tag_name})
CARDS = {}


def add(cid, sql, tags, maps):
    CARDS[cid] = (sql, tags, maps)


# ======= 看板 4-7（视图类，每看板一张表） =======
add(53, '''SELECT stat_date AS "日期", gmv_yuan AS "成交额(元)", refund_yuan AS "退款(元)", net_yuan AS "净成交(元)",
  order_count AS "订单数", buyer_count AS "买家数", est_income_yuan AS "平台纯收入(元)", est_real_yuan AS "实际到手(元)",
  est_real_pct AS "每100留几块", refund_rate_pct AS "退款率(%)"
FROM v_board_daily
WHERE {{stat_date}}
ORDER BY stat_date DESC''',
    {"stat_date": tag("stat_date", "日期", "dimension", F["daily_date"], "date/all-options")},
    {"d_date": "stat_date"})

add(54, '''SELECT goods_name AS "商品", supplier_name AS "供货商", act_count AS "开团场次", buy_count AS "件数",
  net_yuan AS "净成交(元)", income_yuan AS "平台纯收入(元)", real_keep_pct AS "每100留几块", last_order_date AS "最近开团"
FROM v_board_goods
WHERE {{supplier}} AND {{goods}} AND {{last_date}}
ORDER BY net_yuan DESC
LIMIT 300''',
    {"supplier": tag("supplier", "供应商", "dimension", F["goods_supplier"], "string/="),
     "goods": tag("goods", "商品名称", "dimension", F["goods_name"], "string/contains"),
     "last_date": tag("last_date", "最近开团", "dimension", F["goods_last"], "date/all-options")},
    {"d_supplier": "supplier", "d_goods": "goods", "d_date": "last_date"})

add(55, '''SELECT act_name AS "团名", supplier_name AS "供货商", open_date AS "开团日", net_yuan AS "净成交(元)",
  refund_rate_pct AS "退款率(%)", in_rate_pct AS "收率(%)", out_rate_pct AS "付率(%)",
  real_keep_pct AS "每100留几块", vs_median_pct AS "比全站中位(%)", verdict AS "值不值得开"
FROM v_board_act
WHERE {{open_date}} AND {{supplier}} AND {{act}} AND {{verdict}}
ORDER BY net_yuan DESC
LIMIT 500''',
    {"open_date": tag("open_date", "开团日", "dimension", F["act_open"], "date/all-options"),
     "supplier": tag("supplier", "供应商", "dimension", F["act_supplier"], "string/="),
     "act": tag("act", "团名", "dimension", F["act_name"], "string/contains"),
     "verdict": tag("verdict", "结论", "dimension", F["act_verdict"], "string/=")},
    {"d_date": "open_date", "d_supplier": "supplier", "d_act": "act", "d_verdict": "verdict"})

add(56, '''SELECT leader_name AS "团长", act_count AS "帮卖场次", order_count AS "订单数", net_yuan AS "净成交(元)",
  refund_rate_pct AS "退款率(%)", est_commission_paid_yuan AS "付给他的佣金(元)", est_out_rate_pct AS "付率(%)",
  last_order_date AS "最近帮卖"
FROM v_board_leader
WHERE {{leader}} AND {{last_date}}
ORDER BY net_yuan DESC
LIMIT 200''',
    {"leader": tag("leader", "团长", "dimension", F["leader_name"], "string/contains"),
     "last_date": tag("last_date", "最近帮卖", "dimension", F["leader_last"], "date/all-options")},
    {"d_leader": "leader", "d_date": "last_date"})

# ======= 看板 1：经营大盘 =======
add(40, '''SELECT
  COALESCE(SUM(gmv_yuan), 0) AS "总GMV(元)",
  COALESCE(SUM(gmv_yuan - refund_yuan), 0) AS "净GMV(元)",
  COALESCE(SUM(refund_yuan), 0) AS "退款金额(元)",
  COALESCE(SUM(order_count), 0) AS "有效订单数",
  COALESCE(SUM(buyer_count), 0) AS "买家数(按活动日累加)"
FROM dm_activity_daily
WHERE {{stat_date}} AND {{supplier}}''',
    {"stat_date": tag("stat_date", "日期", "dimension", F["dma_date"], "date/all-options"),
     "supplier": tag("supplier", "供应商", "dimension", F["dma_supplier"], "string/=")},
    {"d_date": "stat_date", "d_supplier": "supplier"})

add(41, '''SELECT stat_date AS "日期", SUM(gmv_yuan) AS "总GMV(元)", SUM(gmv_yuan - refund_yuan) AS "净GMV(元)",
  SUM(refund_yuan) AS "退款金额(元)", SUM(order_count) AS "订单数"
FROM dm_activity_daily
WHERE {{stat_date}} AND {{supplier}}
GROUP BY stat_date
ORDER BY stat_date''',
    {"stat_date": tag("stat_date", "日期", "dimension", F["dma_date"], "date/all-options"),
     "supplier": tag("supplier", "供应商", "dimension", F["dma_supplier"], "string/=")},
    {"d_date": "stat_date", "d_supplier": "supplier"})

add(42, '''SELECT stat_date AS "日期", act_id AS "活动ID", activity_name AS "活动名称", supplier_name AS "供应商",
  category_l1 AS "一级类目", help_act_count AS "帮卖开团数", buyer_count AS "买家数", order_count AS "订单数",
  gmv_yuan AS "GMV(元)", refund_yuan AS "退款(元)", (gmv_yuan - refund_yuan) AS "净GMV(元)",
  uv_delta AS "日增UV", conversion_rate AS "转化率", repurchase_rate AS "复购率", top3_leaders AS "Top3团长"
FROM dm_activity_daily
WHERE {{stat_date}} AND {{supplier}}
ORDER BY stat_date DESC, gmv_yuan DESC
LIMIT 50''',
    {"stat_date": tag("stat_date", "日期", "dimension", F["dma_date"], "date/all-options"),
     "supplier": tag("supplier", "供应商", "dimension", F["dma_supplier"], "string/=")},
    {"d_date": "stat_date", "d_supplier": "supplier"})

add(43, '''SELECT
  COALESCE(NULLIF(province, ''), '未知') AS "省份",
  COUNT(DISTINCT order_no) AS "订单数",
  COUNT(DISTINCT uid) AS "买家数",
  ROUND(SUM(line_amount_fen - refund_amount_fen) / 100.0, 2) AS "净GMV(元)"
FROM fact_orders
WHERE {{order_date}} AND {{province}} AND {{supplier}}
GROUP BY 1
ORDER BY 4 DESC
LIMIT 20''',
    {"order_date": tag("order_date", "日期", "dimension", F["fo_date"], "date/all-options"),
     "province": tag("province", "省份", "dimension", F["fo_prov"], "string/="),
     "supplier": tag("supplier", "供应商", "dimension", F["fo_supplier"], "string/=")},
    {"d_date": "order_date", "d_prov": "province", "d_supplier": "supplier"})

add(44, '''SELECT
  CASE as_type WHEN 1 THEN '仅退款' WHEN 2 THEN '退货退款' WHEN 3 THEN '换货' ELSE '其他' END AS "售后类型",
  COUNT(*) AS "售后单数",
  ROUND(SUM(buy_quantity * group_price_fen) / 100.0, 2) AS "涉及金额(元)"
FROM fact_after_sales
WHERE {{as_date}}
GROUP BY 1
ORDER BY 2 DESC''',
    {"as_date": tag("as_date", "日期", "dimension", F["as_date"], "date/all-options")},
    {"d_date": "as_date"})

# ======= 看板 2：选品漏斗（dm_goods_daily） =======
GOODS_TAGS = {"stat_date": tag("stat_date", "日期", "dimension", F["dmg_date"], "date/all-options"),
              "goods": tag("goods", "商品名称", "dimension", F["dmg_name"], "string/contains")}
GOODS_MAP = {"d_date": "stat_date", "d_goods": "goods"}

add(45, '''SELECT stat_date AS "日期", sales_rank AS "排名", goods_name AS "商品名称", buy_quantity AS "销量",
  gmv_yuan AS "GMV(元)", buyer_count AS "买家数", uv AS "UV", wish_count AS "心愿单",
  conversion_rate AS "转化率", repurchase_rate AS "复购率", refund_rate AS "退货率"
FROM dm_goods_daily
WHERE {{stat_date}} AND {{goods}}
ORDER BY stat_date DESC, gmv_yuan DESC
LIMIT 50''', GOODS_TAGS, GOODS_MAP)

add(46, '''SELECT stat_date AS "日期", goods_name AS "商品名称", uv AS "UV", wish_count AS "心愿单",
  buy_quantity AS "销量", conversion_rate AS "转化率", gmv_yuan AS "GMV(元)"
FROM dm_goods_daily
WHERE (uv >= 50 OR wish_count >= 10) AND conversion_rate < 0.05 AND {{stat_date}} AND {{goods}}
ORDER BY stat_date DESC, uv DESC, wish_count DESC
LIMIT 50''', GOODS_TAGS, GOODS_MAP)

add(47, '''SELECT stat_date AS "日期", goods_name AS "商品名称", buyer_count AS "买家数",
  repeat_buyer_count AS "复购人数", repurchase_rate AS "复购率", gmv_yuan AS "GMV(元)"
FROM dm_goods_daily
WHERE repeat_buyer_count > 0 AND {{stat_date}} AND {{goods}}
ORDER BY stat_date DESC, repurchase_rate DESC, repeat_buyer_count DESC
LIMIT 50''', GOODS_TAGS, GOODS_MAP)

add(48, '''SELECT stat_date AS "日期", goods_name AS "商品名称", buy_quantity AS "销量",
  only_refund_cnt AS "仅退款数", return_refund_cnt AS "退货退款数", exchange_cnt AS "换货数",
  refund_yuan AS "退款金额(元)", refund_rate AS "退货率"
FROM dm_goods_daily
WHERE refund_rate >= 0.08 AND {{stat_date}} AND {{goods}}
ORDER BY stat_date DESC, refund_rate DESC, refund_yuan DESC
LIMIT 50''', GOODS_TAGS, GOODS_MAP)

# ======= 看板 3：团长运营 =======
add(50, '''SELECT open_hour AS "开团小时", COUNT(*) AS "开团次数", COUNT(DISTINCT leader_gh_id) AS "活跃团长数"
FROM fact_child_open_logs
WHERE {{open_date}}
GROUP BY open_hour
ORDER BY open_hour''',
    {"open_date": tag("open_date", "日期", "dimension", F["open_date"], "date/all-options")},
    {"d_date": "open_date"})

add(51, '''SELECT stat_date AS "日期", leader_name AS "团长名称", province AS "省份", city AS "城市", fans_num AS "粉丝数",
  open_count AS "开团数", paid_act_count AS "成交活动数", order_count AS "订单数", buyer_count AS "买家数",
  gmv_yuan AS "GMV(元)", net_gmv_yuan AS "净GMV(元)", avg_order_yuan AS "客单价(元)", eval_gmv AS "GMV评级",
  top3_acts AS "Top3活动"
FROM dm_leader_daily
WHERE {{stat_date}} AND {{leader}}
ORDER BY stat_date DESC, gmv_yuan DESC
LIMIT 50''',
    {"stat_date": tag("stat_date", "日期", "dimension", F["dml_date"], "date/all-options"),
     "leader": tag("leader", "团长", "dimension", F["dml_leader"], "string/contains")},
    {"d_date": "stat_date", "d_leader": "leader"})

add(52, '''SELECT stat_date AS "日期", leader_name AS "团长名称", activity_name AS "活动名称", open_time AS "开团时间",
  buyer_count AS "买家数", order_count AS "订单数", gmv_yuan AS "GMV(元)", avg_order_yuan AS "客单价(元)",
  refund_yuan AS "退款(元)"
FROM dm_leader_act_daily
WHERE {{stat_date}} AND {{leader}}
ORDER BY stat_date DESC, gmv_yuan DESC
LIMIT 100''',
    {"stat_date": tag("stat_date", "日期", "dimension", F["dmla_date"], "date/all-options"),
     "leader": tag("leader", "团长", "dimension", F["dmla_leader"], "string/contains")},
    {"d_date": "stat_date", "d_leader": "leader"})

# dashboard_id -> (参数列表, [card ids])
DASH = {
    2: ([DATE(), SUPP(), PROV()], [40, 41, 42, 43, 44]),
    3: ([DATE(), GOODS()], [45, 46, 47, 48]),
    4: ([DATE(), LEADER()], [50, 51, 52]),
    5: ([DATE()], [53]),
    6: ([P("d_supplier", "供应商", "supplier", "string/=", "string"),
         GOODS(), P("d_date", "最近开团", "date", "date/all-options", "date")], [54]),
    7: ([P("d_date", "开团日", "date", "date/all-options", "date"), SUPP(), ACTN(), VERD()], [55]),
    8: ([LEADER(), P("d_date", "最近帮卖", "date", "date/all-options", "date")], [56]),
}

# ======= 新看板 9：客户分布 =======
PROV_SQL = '''CASE
    WHEN province IN ('广西', '广西省') THEN '广西壮族自治区'
    WHEN province IN ('内蒙古', '内蒙古省') THEN '内蒙古自治区'
    WHEN province IN ('宁夏', '宁夏省') THEN '宁夏回族自治区'
    WHEN province IN ('新疆', '新疆省') THEN '新疆维吾尔自治区'
    WHEN province IN ('西藏', '西藏省') THEN '西藏自治区'
    WHEN province IN ('北京', '上海', '天津', '重庆') THEN province || '市'
    WHEN province IN ('香港', '香港特别行政区') THEN '香港特别行政区'
    WHEN province IN ('澳门', '澳门特别行政区') THEN '澳门特别行政区'
    WHEN province IN ('台湾', '台湾省') THEN '台湾省'
    WHEN province !~ '(省|市|自治区|特别行政区)$' THEN province || '省'
    ELSE province END'''

GEO_TAGS = {"order_date": tag("order_date", "日期", "dimension", F["fo_date"], "date/all-options"),
            "province": tag("province", "省份", "dimension", F["fo_prov"], "string/=")}
GEO_MAP = {"d_date": "order_date", "d_prov": "province"}

NEW_CARDS = [
    dict(name="客户地图 · 买家数热力（按省）", display="map",
         sql=f'''SELECT {PROV_SQL} AS "省份",
  COUNT(DISTINCT uid) AS "买家数",
  COUNT(DISTINCT order_no) AS "订单数",
  ROUND(SUM(line_amount_fen - refund_amount_fen) / 100.0, 2) AS "净GMV(元)"
FROM fact_orders
WHERE province IS NOT NULL AND province <> '' AND {{{{order_date}}}} AND {{{{province}}}}
GROUP BY 1''',
         viz={"map.type": "region", "map.region": GEO_KEY, "map.dimension": "省份", "map.metric": "买家数",
              "map.colors": ["#f7e9e9", "#dd5c4b"]},
         pos=(0, 0, 12, 10)),
    dict(name="客户地图 · 净GMV热力（按省）", display="map",
         sql=f'''SELECT {PROV_SQL} AS "省份",
  ROUND(SUM(line_amount_fen - refund_amount_fen) / 100.0, 2) AS "净GMV(元)",
  COUNT(DISTINCT uid) AS "买家数",
  COUNT(DISTINCT order_no) AS "订单数"
FROM fact_orders
WHERE province IS NOT NULL AND province <> '' AND {{{{order_date}}}} AND {{{{province}}}}
GROUP BY 1''',
         viz={"map.type": "region", "map.region": GEO_KEY, "map.dimension": "省份", "map.metric": "净GMV(元)",
              "map.colors": ["#e8f1fb", "#1f6fd1"]},
         pos=(0, 12, 12, 10)),
    dict(name="客户分布 · 省份明细（含复购）", display="table",
         sql=f'''WITH b AS (
  SELECT {PROV_SQL} AS prov, uid, COUNT(DISTINCT order_no) AS n,
         SUM(line_amount_fen - refund_amount_fen) AS net
  FROM fact_orders
  WHERE province IS NOT NULL AND province <> '' AND {{{{order_date}}}} AND {{{{province}}}}
  GROUP BY 1, 2
)
SELECT prov AS "省份", COUNT(*) AS "买家数", SUM(n) AS "订单数",
  COUNT(*) FILTER (WHERE n >= 2) AS "复购买家数",
  ROUND(COUNT(*) FILTER (WHERE n >= 2)::numeric / COUNT(*) * 100, 1) AS "复购率(%)",
  ROUND(SUM(net) / 100.0, 2) AS "净GMV(元)",
  ROUND(SUM(net) / 100.0 / COUNT(*), 2) AS "人均净GMV(元)"
FROM b GROUP BY prov ORDER BY 6 DESC''',
         viz={}, pos=(10, 0, 24, 9)),
    dict(name="客户分布 · 城市 Top 50", display="table",
         sql='''SELECT COALESCE(NULLIF(province, ''), '未知') AS "省份", COALESCE(NULLIF(city, ''), '未知') AS "城市",
  COUNT(DISTINCT uid) AS "买家数", COUNT(DISTINCT order_no) AS "订单数",
  ROUND(SUM(line_amount_fen - refund_amount_fen) / 100.0, 2) AS "净GMV(元)"
FROM fact_orders
WHERE {{order_date}} AND {{province}}
GROUP BY 1, 2
ORDER BY 5 DESC
LIMIT 50''',
         viz={}, pos=(19, 0, 24, 10)),
]
NEW_DASH_NAME = "看板 8：客户分布（地图热力）"


def main():
    out = ["BEGIN;"]
    # 1) 更新已有卡片
    for cid, (sql, tags, _) in CARDS.items():
        out.append(
            f"UPDATE report_card SET dataset_query={q(dq(sql, tags))}, result_metadata=NULL, "
            f"updated_at=now(), card_schema=COALESCE(card_schema,24) WHERE id={cid};")
    # 2) 看板参数 + 卡片映射
    for did, (params, cids) in DASH.items():
        out.append(f"UPDATE report_dashboard SET parameters={q(json.dumps(params, ensure_ascii=False))}, updated_at=now() WHERE id={did};")
        for cid in cids:
            mp = [{"parameter_id": pid, "card_id": cid, "target": ["dimension", ["template-tag", tname]]}
                  for pid, tname in CARDS[cid][2].items()
                  if any(p["id"] == pid for p in params)]
            out.append(f"UPDATE report_dashboardcard SET parameter_mappings={q(json.dumps(mp, ensure_ascii=False))}, updated_at=now() "
                       f"WHERE dashboard_id={did} AND card_id={cid};")
    # 3) 新看板
    out.append(f"DELETE FROM report_dashboardcard WHERE dashboard_id IN (SELECT id FROM report_dashboard WHERE name={q(NEW_DASH_NAME)});")
    out.append(f"DELETE FROM report_dashboard WHERE name={q(NEW_DASH_NAME)};")
    out.append(f"DELETE FROM report_card WHERE name IN ({','.join(q(c['name']) for c in NEW_CARDS)});")
    dparams = [DATE("d_date"), PROV()]
    out.append(
        "INSERT INTO report_dashboard (created_at, updated_at, name, creator_id, parameters, entity_id, collection_id) "
        f"VALUES (now(), now(), {q(NEW_DASH_NAME)}, {CREATOR}, {q(json.dumps(dparams, ensure_ascii=False))}, {q(nanoid())}, {COLLECTION});")
    for c in NEW_CARDS:
        tags = dict(GEO_TAGS)
        out.append(
            "INSERT INTO report_card (created_at, updated_at, name, display, dataset_query, visualization_settings, "
            "creator_id, database_id, entity_id, collection_id, type, card_schema) VALUES "
            f"(now(), now(), {q(c['name'])}, {q(c['display'])}, {q(dq(c['sql'], tags))}, "
            f"{q(json.dumps(c['viz'], ensure_ascii=False))}, {CREATOR}, {DB}, {q(nanoid())}, {COLLECTION}, 'question', 24);")
        row, col, sx, sy = c["pos"]
        mp = [{"parameter_id": pid, "card_id": None, "target": ["dimension", ["template-tag", tname]]}
              for pid, tname in GEO_MAP.items()]
        mp_json = json.dumps(mp, ensure_ascii=False)
        out.append(
            "INSERT INTO report_dashboardcard (created_at, updated_at, size_x, size_y, row, col, dashboard_id, card_id, "
            "parameter_mappings, visualization_settings, entity_id) "
            f"SELECT now(), now(), {sx}, {sy}, {row}, {col}, d.id, c.id, "
            f"replace({q(mp_json)}, 'null', c.id::text), '{{}}', {q(nanoid())} "
            f"FROM report_dashboard d, report_card c WHERE d.name={q(NEW_DASH_NAME)} AND c.name={q(c['name'])};")
    # 4) 自定义 GeoJSON（省级地图）
    geo = {GEO_KEY: {"name": "中国省份", "url": "https://150-136-15-0.sslip.io/geo/china.json",
                     "region_key": "name", "region_name": "name"}}
    out.append(
        f"INSERT INTO setting (key, value) VALUES ('custom-geojson', {q(json.dumps(geo, ensure_ascii=False))}) "
        "ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value;")
    out.append("COMMIT;")
    print("\n".join(out))


if __name__ == "__main__":
    main()
