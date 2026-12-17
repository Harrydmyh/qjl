#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""次日社群推广计划：选 15 款 + 9:00-21:00 整点排期 + 小程序短链。

选品口径（用户 2026-12-09 定）：
  · 看「前一天」的数据：销量、访问量、转化（queryPageGhGoodsRank dataType=20）
  · 应季热点（12 月：冬季保暖 / 年货礼盒 / 柑橘车厘子 / 火锅进补）
  · 售后低（活动累计退款率 refundPrice/price）
  · 类目均匀：食品、日用 ← 汤团；服饰、美妆 ← 汤团²

数据链路：
  1. 昨日商品榜（销量 + 访问）—— goods 维度，没有 actId
  2. 商品名 → 关键词搜主页 feed（requireGoodsDTOList=True）→ 精确/近似匹配 goodsName → actId
  3. 同款多个活动（反复重开 / 150 与 160 成对）→ 每款只留一条在售代表
  4. query_activity_order_stats 聚合该款历史累计单量与退款 → 售后率

用法：
  QJL_TOKEN=... python3 promo_plan.py                 # 明天
  QJL_TOKEN=... python3 promo_plan.py --date 2026-12-10 --n 15
"""
import argparse
import datetime
import difflib
import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data")
OUTDIR = os.path.join(HERE, "周报")
BASE = "https://apipro.qunjielong.com"
APP_ID = "wx059cd327295ab444"

TANG = "PspU4o9_bsxkBH0_6c6cef00"       # 汤团（自营跟团）
TANG2 = "PsHHJN8_bsMtSbS_b09f0984"      # 汤团²（纯帮卖）

CAT = {1: "食品", 2: "日用", 3: "服饰", 5: "美妆", 4: "杂货"}
CAT_SUB = {1: "食品", 2: "日用", 3: "服饰美妆"}   # 推广只用前三类

# 排期骨架：(整点, 可放类目) —— 早间吃喝日用，晚间穿戴美妆
# 3=服饰，5=美妆（内部把「服饰美妆」再拆开，保证两类都上）
SLOT_PLAN = [
    ("09:00", {1}), ("10:00", {1, 2}), ("11:00", {1}), ("11:30", {2}),
    ("12:00", {1}), ("13:00", {2}), ("14:00", {3}), ("15:00", {3}),
    ("16:00", {5}), ("17:00", {1}), ("18:00", {2}), ("19:00", {3}),
    ("20:00", {3, 5}), ("20:30", {5}), ("21:00", {5}),
]

# 美妆词：从「服饰美妆」里挑出来单独排（其余算服饰）
BEAUTY = ["面霜", "精华", "面膜", "眼霜", "唇膏", "口红", "唇釉", "护肤", "彩妆", "香水",
          "身体乳", "护手霜", "牙膏", "洗发", "沐浴", "洗面奶", "洁面", "乳液", "水乳",
          "防晒", "素颜", "粉底", "祛痘", "面油", "眼膜", "化妆品", "美妆", "木瓜膏",
          "润唇", "护唇", "卸妆", "乳霜", "保湿霜", "修护霜", "眼影", "眉笔", "腮红",
          "爽肤水", "精华液", "美容", "洁面乳", "泡沫剂洗颜", "凝露"]

SEASON = {
    1: ["冬季", "进补", "羊肉", "羊排", "牛腩", "牛肉", "火锅", "汤底", "腊味", "腊肠", "腊肉",
        "阿胶", "红枣", "坚果", "核桃", "腰果", "开心果", "砂糖橘", "橙", "冰糖心", "苹果",
        "车厘子", "草莓", "年货", "礼盒", "汤圆", "水饺", "红糖", "姜茶", "桂圆", "银耳",
        "蜂蜜", "橘子", "柑橘", "柚子", "板栗", "柿饼", "海鲜", "墨鱼", "干货", "菌菇",
        "茶叶", "茶礼", "普洱", "红茶", "武夷", "热饮", "巧克力", "花胶", "燕窝", "海参",
        "煲汤", "圣诞", "元旦", "新年"],
    2: ["保暖", "加绒", "羊毛", "护膝", "暖手", "热水袋", "暖贴", "保温", "羽绒被", "棉被",
        "毛毯", "床垫", "加湿器", "护手霜", "润唇", "身体乳", "加厚", "珊瑚绒", "棉拖鞋",
        "毛巾", "枕", "四件套", "电热毯", "保温杯", "泡脚", "足浴", "热敷", "暖脚", "烘干"],
    3: ["羽绒", "加绒", "羊毛", "羊绒", "马甲", "大衣", "毛衣", "卫衣", "围巾", "手套",
        "帽", "雪地靴", "保暖裤", "秋裤", "德绒", "面霜", "身体乳", "护手霜", "唇膏",
        "面膜", "精华", "眼霜", "礼盒", "香水", "护肤", "暖绒", "炽暖", "针织", "打底",
        "派克", "羊羔毛", "奥粒绒", "护唇", "木瓜膏"],
}

# 活动力度/买赠/大促信号词
DEAL_REGEXES = [
    (re.compile(r"买\s*[0-9一二两三四五六七八九十]+\s*送\s*[0-9一二两三四五六七八九十]+"), "买赠"),
    (re.compile(r"拍\s*[0-9一二两三四五六七八九十]+\s*发\s*[0-9一二两三四五六七八九十]+"), "拍发多件"),
]
DEAL_WORDS = [
    ("买赠", "买赠"), ("加赠", "加赠"), ("加送", "加送"), ("加购", "加购"),
    ("多送", "多送"), ("买就送", "买就送"), ("送同款", "送同款"), ("加量不加价", "加量"),
    ("赠礼", "赠礼"), ("礼袋", "礼袋"),
    ("双12", "双12"), ("双十二", "双12"), ("年终", "年终"), ("年度", "年度"),
    ("直降", "直降"), ("立减", "立减"), ("满减", "满减"), ("破价", "破价"),
    ("清仓", "清仓"), ("抄底", "抄底"), ("底价", "底价"), ("特惠", "特惠"),
    ("补贴", "补贴"), ("亏本", "亏本"), ("限时", "限时"), ("独家", "独家"),
    ("撤柜", "撤柜"), ("秒杀", "秒杀"), ("史低", "史低"), ("溯源", "溯源"),
    ("断货王", "断货王"),
]

# 冬至 & 冬季吃肉火锅主题加权（12月重点主推）
HOTPOT_SOLSTICE_WORDS = [
    "羊肉", "羊排", "羊蝎子", "羊腿", "羊汤", "羊肉卷", "涮肉", "火锅",
    "肥牛", "牛肉卷", "毛肚", "虾滑", "冬至", "水饺", "饺子", "汤圆",
    "牛腩", "牛腱", "腊肉", "腊肠",
]
THEME_SEARCH_KWS = ("羊肉", "火锅", "水饺")

# 同类大单品归并（防 15:00 羽绒服 + 21:00 棉服 同天撞车）
SUBCAT_GROUP = {
    "羽绒服": "羽绒棉服",
    "儿童羽绒服": "羽绒棉服",
    "棉服": "羽绒棉服",
    "棉衣": "羽绒棉服",
    "派克服": "羽绒棉服",
}
DEFAULT_MUST_PICK = [
    {
        "name": "每月15号淼妈/遇喵纪话梅",
        "day_of_month": [15],
        "goods_kw": ["定制手工话梅王", "遇喵纪话梅", "淼妈", "话梅王"],
        "match_mode": "any",
        "search_kw": "话梅",
    },
]

# 不进社群推广的品类（合规/口碑风险）
BLOCK_WORDS = ["药膏", "皮肤膏", "膏药", "医用", "治疗", "降糖", "减肥", "壮阳", "丰胸",
               "降三高", "壮腰", "祛斑", "生发"]

ZW = "\u200b\u200c\u200d\ufeff"


def clean(s):
    s = s or ""
    for z in ZW:
        s = s.replace(z, "")
    return s.strip()


def norm(s):
    return re.sub(r"[\s\u3000]+", "", clean(s))


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


# 默认必选规则（可通过 data/promo_must_pick.json 覆盖/扩展）
def load_headers():
    tok = (os.environ.get("QJL_TOKEN") or "").strip()
    if not tok:
        cfg = json.load(open(os.path.join(DATA, "config.json"), encoding="utf-8"))
        tok = cfg["auth_token"]
    return {
        "Host": "apipro.qunjielong.com", "Authorization": tok,
        "appid": APP_ID, "client-version": "6.3.06", "companyId": "190",
        "content-type": "application/json", "device-type": "10",
        "feature-tag": "f0000", "uid": "164779047", "version": "3.0.0",
        "charset": "utf-8",
    }


def session():
    s = requests.Session()
    s.trust_env = False          # 忽略会话代理，见 core.make_session 的注释
    s.proxies.clear()
    return s


# ---------------------------------------------------------------- 昨日商品榜
RANK_FIELDS = ("buyQuantity", "uv")


def rank_all(h, gh, field, data_type=20, max_pages=40):
    """data_type: 20=昨天全天，10=今天到此刻。翻页参数是 page。"""
    out, page = {}, 1
    s = session()
    while page <= max_pages:
        try:
            j = s.post(BASE + "/ghdata-biz/api/ghData/queryPageGhGoodsRank",
                       json={"dateTag": "today", "ghId": gh, "ghViewType": 10,
                             "page": page, "pageSize": 30, "dataType": data_type,
                             "orderField": field}, headers=h, timeout=30).json()
        except Exception as e:
            log("商品榜失败", field, page, e)
            break
        lst = ((j.get("data") or {}).get("entityList")) or []
        new = 0
        for x in lst:
            g = x.get("goodsId")
            if g and g not in out:
                out[g] = x
                new += 1
        if not lst or new == 0:
            break
        page += 1
    return out


# ---------------------------------------------------------------- 商品 → 活动
HYPE = ("必备", "神器", "限时", "破价", "清仓", "秒杀", "特价", "好物", "推荐", "新品",
        "爆款", "白菜", "亏本", "回馈", "秋冬", "春季", "夏季", "年末", "大促", "上新",
        "独家", "工厂", "直发", "包邮", "正品", "官方", "臨期", "临期", "现货")


def kw_of(name):
    """从商品名里挑一段最有辨识度的关键词去搜。

    ⚠️ 不能只取最长的一段：「秋冬必备神器！【五支装】Voliko木瓜膏C007」里最长的是
    「秋冬必备神器」，搜它啥也搜不到，木瓜膏就整条丢了。
    规则：先剔掉纯营销词，优先带字母/数字的段（牌号、款号），其次最长。
    """
    s = re.sub(r"^[\s\W_]+", "", clean(name))
    parts = [p for p in re.split(r"[｜|！!，,。:：\-—~～【】\[\]（）()\s🎁❗️🔥✅💯]+", s)
             if len(re.sub(r"[^\w\u4e00-\u9fff]", "", p)) >= 2]
    parts = [re.sub(r"^[^\w\u4e00-\u9fff]+", "", p) for p in parts]
    good = [p for p in parts if not any(h in p for h in HYPE)]
    pool = good or parts
    if not pool:
        return norm(s)[:8]
    pool.sort(key=lambda p: (0 if re.search(r"[A-Za-z0-9]", p) else 1, -len(p)))
    return pool[0][:14]


def search_feed(h, gh, gh_type, kw):
    s = session()
    try:
        r = s.post(BASE + "/ghome-feed/ghome_feed/query_ghome_feed_back_v2",
                   json={"page": 1, "pageSize": 50, "ghId": gh, "keyword": kw,
                         "ghType": gh_type, "sortRule": 10, "activityStatus": 10,
                         "requireGoodsDTOList": True, "uvOrderCountForC": True},
                   headers=h, timeout=25).json()
        return (r.get("data") or {}).get("feedItemDTOList") or []
    except Exception:
        return []


def shape_act(a):
    pics = [x for x in (a.get("picList") or []) if x]
    return {
        "actId": str(a.get("actId")), "name": clean(a.get("activityName") or ""),
        "type": a.get("activityType"), "status": a.get("activityStatus"),
        "pause": a.get("pauseSw"), "create": a.get("createTime") or 0,
        "end": a.get("endTime") or 0, "view": a.get("viewCount") or 0,
        "part": a.get("participationCount") or 0, "gh": a.get("ghId"),
        "nick": clean(a.get("nickName")), "pics": pics,
        "goods": [{"name": clean(g.get("goodsName") or ""),
                   "price": g.get("groupBuyPrice"),
                   "comm": g.get("commissionPercent"),
                   "pic": (g.get("goodsPicList") or [""])[0],
                   "stock": g.get("useStock")}
                  for g in (a.get("goodsDTOList") or [])],
    }


def find_acts(h, gh, goods, primary, fallback):
    """按商品名找活动：先按主口径搜，命中不到再补搜其它口径。"""
    target, kw = norm(goods["goodsName"]), kw_of(goods["goodsName"])
    hits, used = [], set()

    def scan(lst, tag):
        for it in lst:
            a = it.get("actItemDTO") or {}
            if not a.get("actId") or a["actId"] in used:
                continue
            used.add(a["actId"])
            sa = shape_act(a)
            exact = next((g["name"] for g in sa["goods"] if norm(g["name"]) == target), None)
            if exact:
                hits.append((sa, exact, tag))
                continue
            best, bs = None, 0.0
            for g in sa["goods"]:
                r = difflib.SequenceMatcher(None, target, norm(g["name"])).ratio()
                if r > bs:
                    bs, best = r, g["name"]
            if bs >= 0.90:
                hits.append((sa, best, f"{tag}~{bs:.2f}"))

    scan(search_feed(h, gh, primary, kw), f"gt{primary}")
    if not hits:
        for gt in fallback:
            scan(search_feed(h, gh, gt, kw), f"gt{gt}")
    return hits


def recent_feed_acts(h, gh, gh_type, max_pages=4):
    """拉取主页最近几页在售活动（即使昨天本团 0 单，只要母团够爆也能进候选池）。"""
    s = session()
    out, seen = [], set()
    now = int(time.time() * 1000)
    for page in range(1, max_pages + 1):
        try:
            r = s.post(BASE + "/ghome-feed/ghome_feed/query_ghome_feed_back_v2",
                       json={"page": page, "pageSize": 50, "ghId": gh, "keyword": "",
                             "ghType": gh_type, "sortRule": 10, "activityStatus": 10,
                             "requireGoodsDTOList": True, "uvOrderCountForC": True},
                       headers=h, timeout=25).json()
            lst = (r.get("data") or {}).get("feedItemDTOList") or []
        except Exception:
            break
        if not lst:
            break
        for it in lst:
            a = it.get("actItemDTO") or {}
            aid = str(a.get("actId") or "")
            if not aid or aid in seen:
                continue
            seen.add(aid)
            if a.get("activityStatus") != 10 or a.get("pauseSw") == 10 or (a.get("endTime") or 0) <= now:
                continue
            sa = shape_act(a)
            if sa["goods"]:
                out.append(sa)
        if not (r.get("data") or {}).get("hasNextPage"):
            break
    return out


def build_products(h, gh, primary, fallback, top_n=99, uv_extra=50, feed_pages=4,
                   must_rules=None, workers=6):
    """候选池 = 昨日销量榜 + 昨日高UV榜 + 主页近期在售热团 + 当天必选规则搜索。"""
    buy = rank_all(h, gh, "buyQuantity")
    uv = rank_all(h, gh, "uv", max_pages=10)
    log(f"  昨日报表：有单 {len(buy)} 条、UV榜 {len(uv)} 条")

    # 合并销量榜前 top_n 与 UV 榜前 uv_extra（让本团昨天没出单但高曝光的品也进来）
    buy_rows = sorted(buy.values(), key=lambda x: (-x["buyQuantity"], -(x["uv"] or 0)))[:top_n]
    seen_gid = {g["goodsId"] for g in buy_rows}
    uv_rows = [g for g in sorted(uv.values(), key=lambda x: -(x["uv"] or 0))
               if g["goodsId"] not in seen_gid][:uv_extra]
    rows = buy_rows + uv_rows

    def one(g):
        try:
            return g["goodsId"], find_acts(h, gh, g, primary, fallback)
        except Exception:
            return g["goodsId"], []

    got, done = {}, 0
    with ThreadPoolExecutor(max_workers=workers) as ex:
        for f in as_completed([ex.submit(one, g) for g in rows]):
            gid, hits = f.result()
            got[gid] = hits
            done += 1
            if done % 30 == 0:
                log(f"  反查活动 {done}/{len(rows)}")
    by_gid = {g["goodsId"]: g for g in rows}
    hit = sum(1 for v in got.values() if v)
    log(f"  榜单命中活动 {hit}/{len(rows)}")

    now = int(time.time() * 1000)
    prods = {}

    def upsert(act, gname, tag, gid=0, ord_y=0, uv_y=0, gmv_y=0, turn=0, again=0, live_ids=None):
        key = norm(gname)
        if not key:
            return
        p = prods.get(key)
        if p:
            p["ord_y"] = max(p["ord_y"], ord_y) if ord_y and p["ord_y"] == 0 else (p["ord_y"] + ord_y)
            p["uv_y"] = max(p["uv_y"], uv_y) if uv_y and p["uv_y"] == 0 else (p["uv_y"] + uv_y)
            p["gmv_y"] += gmv_y
            if act["create"] > p["act"]["create"]:
                p["act"] = act
                p["match"] = tag
                if _price(act) > 0:
                    p["price"] = _price(act)
            if live_ids:
                p["sib"] = list(set(p.get("sib") or []) | set(live_ids))
            return
        prods[key] = {
            "goodsName": gname, "goodsId": gid, "act": act,
            "ord_y": ord_y, "uv_y": uv_y, "gmv_y": gmv_y,
            "turn": turn, "again": again,
            "price": _price(act), "match": tag,
            "sib": list(live_ids or [act["actId"]]),
        }

    for gid, hits in got.items():
        if not hits:
            continue
        g = by_gid[gid]
        live = [(a, gn, tag) for a, gn, tag in hits
                if a["status"] == 10 and a["pause"] != 10 and (a["end"] or 0) > now]
        if not live:
            continue
        live.sort(key=lambda x: (x[0]["create"]), reverse=True)
        act, gname, tag = live[0]
        upsert(act, gname, tag, gid=gid, ord_y=g.get("buyQuantity") or 0,
               uv_y=g.get("uv") or 0, gmv_y=g.get("gmv") or 0,
               turn=g.get("turnRate") or 0, again=g.get("againNumber") or 0,
               live_ids={x[0]["actId"] for x in live})

    # 补充近期主页在售活动（不依赖本团昨天是否出单）
    feed_acts = recent_feed_acts(h, gh, primary, max_pages=feed_pages)
    for gt in fallback:
        if gt in (10, 20):
            feed_acts += recent_feed_acts(h, gh, gt, max_pages=max(2, feed_pages // 2))
    added_feed = 0
    for sa in feed_acts:
        g0 = _pick_main_goods(sa)
        if not g0:
            continue
        if norm(g0["name"]) not in prods:
            added_feed += 1
        upsert(sa, g0["name"], "feed")
    log(f"  主页近期在售补充 {added_feed} 款（累计候选 {len(prods)}）")

    # 当天必选规则 + 冬季羊肉火锅主题直搜，防漏掉
    extra_kws = [(r.get("search_kw") or "").strip() for r in (must_rules or [])]
    if gh == TANG:
        extra_kws += list(THEME_SEARCH_KWS)
    for skw in dict.fromkeys(k for k in extra_kws if k):
        for gt in (primary, *fallback):
            if gt not in (10, 20):
                continue
            for it in search_feed(h, gh, gt, skw):
                a = it.get("actItemDTO") or {}
                if a.get("activityStatus") != 10 or a.get("pauseSw") == 10 or (a.get("endTime") or 0) <= now:
                    continue
                sa = shape_act(a)
                g0 = _pick_main_goods(sa)
                if g0:
                    upsert(sa, g0["name"], f"theme:{skw}")
    return list(prods.values())


ADDON_SKU_WORDS = ("换购", "试吃装", "赠品", "补差", "运费", "邮费", "专拍", "差价")


def _sku_price(g):
    m = re.match(r"([\d.]+)", str(g.get("price") or ""))
    if m:
        try:
            return float(m.group(1))
        except ValueError:
            pass
    return 0.0


def _is_addon_sku(name, price):
    n = norm(name)
    if price > 0 and price < 5.0:
        return True
    return any(w in n for w in ADDON_SKU_WORDS)


def _pick_main_goods(act):
    """从活动商品列表里挑主推 SKU，避开 0.1 元换购/试吃/赠品子项。"""
    goods = act.get("goods") or []
    for g in goods:
        if not _is_addon_sku(g.get("name") or "", _sku_price(g)):
            return g
    return goods[0] if goods else None


def _price(act):
    g = _pick_main_goods(act)
    if g:
        p = _sku_price(g)
        if p > 0:
            return p
    for g in act["goods"]:
        p = _sku_price(g)
        if p > 0:
            return p
    return 0.0


# ---------------------------------------------------------------- 累计单量 / 售后
def order_stats(h, act_id, gh):
    body = {"actId": int(act_id), "dlvIdList": [], "helpSaleGhIdList": [], "groupsId": 0,
            "currentGhId": gh, "promoteUID": 0, "logisticsModel": 0,
            "refundStatusList": [], "orderTags": [], "logisticsPushStatus": [],
            "exportStatusList": [], "orderManagerType": 0, "userGoodsAgainFlag": False}
    try:
        d = (session().post(
            BASE + "/order-certificate/api/mina/activity_certificate/query_activity_order_stats",
            json=body, headers=h, timeout=25).json().get("data") or {})
        return {"orders": d.get("orderCount") or 0, "price": d.get("price") or 0,
                "refund": d.get("refundPrice") or 0}
    except Exception:
        return {"orders": 0, "price": 0, "refund": 0}


def enrich(h, prods, gh, workers=6):
    def one(p):
        acts = (p.get("sib") or [p["act"]["actId"]])[:4]
        tot = {"orders": 0, "price": 0, "refund": 0}
        for aid in acts:
            r = order_stats(h, aid, gh)
            for k in tot:
                tot[k] += r[k]
        return p, tot

    with ThreadPoolExecutor(max_workers=workers) as ex:
        for f in as_completed([ex.submit(one, p) for p in prods]):
            p, tot = f.result()
            p["life_orders"] = tot["orders"]
            p["life_price"] = tot["price"]
            p["refund_rate"] = (tot["refund"] / tot["price"]) if tot["price"] else 0.0
    return prods


def _resolve_mother_act(s, h, aid, atype):
    """穿透 160 -> 150 -> 上游母团，返回 (mother_act_id, mother_gh_name)。"""
    def post_frame(path, target_id):
        try:
            j = s.post(BASE + path, json={"activityId": int(target_id)},
                       headers=h, timeout=15).json()
            if j.get("code") == 200:
                return (j.get("data") or {}).get("activityRootInfo") or {}
        except Exception:
            pass
        return {}

    cur_id, cur_gh = str(aid), ""
    if atype == 160:
        ri = post_frame("/activity-biz/activity/detail/frame/help_sale_child", cur_id)
        if not ri:
            return None, ""
        cur_id = str(ri.get("actId") or "")
        cur_gh = clean(ri.get("ghName") or "")
        if not cur_id:
            return None, cur_gh
        if ri.get("pghId") in (TANG, TANG2):
            ri2 = post_frame("/activity-biz/activity/detail/frame/help_sale_root", cur_id)
            if ri2 and ri2.get("actId"):
                return str(ri2["actId"]), clean(ri2.get("ghName") or cur_gh)
        return cur_id, cur_gh
    if atype == 150:
        ri = post_frame("/activity-biz/activity/detail/frame/help_sale_root", cur_id)
        if ri and ri.get("actId"):
            return str(ri["actId"]), clean(ri.get("ghName") or "")
    return None, ""


def enrich_mother(h, prods, workers=8):
    """批量补全上游母团的爆品数据（累计单量、累计UV、全网帮卖团长数、母团供货商）。"""
    import core

    def resolve_one(p):
        act = p["act"]
        s = session()
        mid, mgh = _resolve_mother_act(s, h, act["actId"], act.get("type"))
        return p, mid, mgh

    mother_map = {}
    with ThreadPoolExecutor(max_workers=workers) as ex:
        for f in as_completed([ex.submit(resolve_one, p) for p in prods]):
            p, mid, mgh = f.result()
            p["mother_act_id"] = mid or ""
            p["mother_gh"] = mgh or p["act"].get("nick") or ""
            p["mother_orders"] = p["act"].get("part") or 0
            p["mother_uv"] = p["act"].get("view") or 0
            p["mother_help_count"] = 0
            if mid:
                mother_map.setdefault(mid, []).append(p)

    unique_mids = list(mother_map.keys())
    if unique_mids:
        s = session()
        for i in range(0, len(unique_mids), 25):
            batch = unique_mids[i:i + 25]
            details = core._post_detail_batch(s, h, TANG, batch, fromv=8)
            for d in details:
                mid = str(d.get("actId") or "")
                stat = d.get("actStat") or {}
                m_ord = stat.get("totalOrderNum") or 0
                m_uv = stat.get("totalUv") or 0
                m_help = d.get("helpSaleCount") or 0
                m_gh = clean(d.get("ghName") or "")
                for p in mother_map.get(mid, []):
                    if m_ord:
                        p["mother_orders"] = max(p["mother_orders"], m_ord)
                    if m_uv:
                        p["mother_uv"] = max(p["mother_uv"], m_uv)
                    p["mother_help_count"] = m_help
                    if m_gh:
                        p["mother_gh"] = m_gh
    return prods


def deal_tags(text):
    """提取活动力度/买赠/大促标签（去重保序）。"""
    t = clean(text)
    tags = []
    for rx, label in DEAL_REGEXES:
        if rx.search(t) and label not in tags:
            tags.append(label)
    for kw, label in DEAL_WORDS:
        if kw in t and label not in tags:
            tags.append(label)
    return tags


def load_must_pick(day):
    """读取当天生效的标志级爆款/必选规则。"""
    rules = list(DEFAULT_MUST_PICK)
    cfg_path = os.path.join(DATA, "promo_must_pick.json")
    if os.path.exists(cfg_path):
        try:
            extra = json.load(open(cfg_path, encoding="utf-8"))
            if isinstance(extra, list):
                rules = extra
        except Exception as e:
            log("读取 promo_must_pick.json 失败:", e)
    d0 = datetime.date.fromisoformat(day)
    active = []
    for r in rules:
        dom = r.get("day_of_month")
        if dom and d0.day not in dom:
            continue
        dr = r.get("date_range")
        if dr and len(dr) == 2 and not (dr[0] <= day <= dr[1]):
            continue
        active.append(r)
    return active


def match_must_pick(p, rules):
    """判断商品是否命中当天必选规则，返回命中的规则名（或空串）。"""
    g_text = norm(p["goodsName"] + p["act"]["name"])
    s_text = norm((p.get("mother_gh") or "") + p["act"]["name"] + p["act"]["nick"])
    for r in rules:
        g_kws = [norm(w) for w in (r.get("goods_kw") or []) if w]
        s_kws = [norm(w) for w in (r.get("supplier_kw") or []) if w]
        g_ok = any(w in g_text for w in g_kws) if g_kws else False
        s_ok = any(w in s_text for w in s_kws) if s_kws else False
        mode = r.get("match_mode", "all" if (g_kws and s_kws) else "any")
        hit = (g_ok and s_ok) if mode == "all" else (g_ok or s_ok)
        if hit:
            return r.get("name") or "必选爆款"
    return ""
def series_of(name):
    """同名系列（活动名里的第一个【】/首个词组）——用来限制同系列刷屏。"""
    m = re.search(r"[【\[](.*?)[】\]]", clean(name))
    t = m.group(1) if m else clean(name)
    return norm(t)[:6] or norm(name)[:6]


def split_beauty(p):
    if p["cat"] != 3:
        return p["cat"]
    n = norm(p["goodsName"])
    return 5 if any(w in n for w in BEAUTY) else 3


def season_hit(name, cat):
    n = norm(name)
    key = 3 if cat == 5 else cat
    return sum(1 for w in SEASON.get(key, []) if w in n)


def score_all(prods, cat_map, must_rules=None):
    if not prods:
        return prods
    mx = {k: max((p.get(k, 0) for p in prods), default=1) or 1
          for k in ("ord_y", "uv_y", "life_orders", "mother_orders", "mother_help_count")}
    must_rules = must_rules or []
    for p in prods:
        p["cat0"] = cat_map.get(p["goodsName"], 4)
        p["series"] = series_of(p["act"]["name"])
        p["cat"] = p["cat0"]

        # 1. 母团爆品度 & 全网帮卖潜力（重点参考母团，不要求本团昨天一定出单）
        s = 0.0
        s += 2.6 * (_log(p.get("mother_orders", 0)) / _log(mx["mother_orders"]))
        s += 1.8 * (_log(p.get("mother_help_count", 0)) / _log(mx["mother_help_count"]))

        # 2. 本团昨日表现与累计单量（有单加分，无单不否决）
        conf = min(1.0, p["uv_y"] / 10.0)
        s += 1.8 * (p["ord_y"] / mx["ord_y"])
        s += 1.2 * (p["uv_y"] / mx["uv_y"])
        s += 0.8 * min(p["turn"], 100) / 100 * conf
        s += 0.6 * (_log(p["life_orders"]) / _log(mx["life_orders"]))

        # 3. 当季应季 + 活动力度（买赠/加购/大促/直降）
        full_text = p["goodsName"] + " " + p["act"]["name"]
        sh = season_hit(full_text, p["cat0"])
        p["season"] = sh
        s += 2.0 * min(sh, 2) / 2

        # 冬至 & 羊肉火锅主题加权
        hp_hits = sum(1 for w in HOTPOT_SOLSTICE_WORDS if w in norm(full_text))
        if hp_hits and p["cat0"] == 1:
            s += min(3.5 + 0.8 * (hp_hits - 1), 5.0)

        dtags = deal_tags(full_text)
        p["deal_tags"] = dtags
        has_gift = any(t in ("买赠", "加赠", "加送", "加购", "多送", "拍发多件", "买就送", "送同款", "加量")
                       for t in dtags)
        deal_sc = min(len(dtags), 3) / 3.0 + (0.4 if has_gift else 0.0)
        s += 2.2 * min(deal_sc, 1.2)

        # 4. 价格甜区 & 退款惩罚
        s += 0.6 * (1.0 if 9.9 <= p["price"] <= 99 else 0.5 if p["price"] <= 199 else 0.0)
        s -= 14.0 * min(p["refund_rate"], 0.3)

        # 5. 标志级爆款必选加权
        mname = match_must_pick(p, must_rules)
        p["must_pick"] = mname
        if mname:
            s += 20.0

        p["score"] = round(s, 3)
    return prods


def _log(x):
    import math
    return math.log1p(max(x, 0))


HIST_PATH = os.path.join(DATA, "promo_history.json")
MANUAL_RECENT_PATH = os.path.join(DATA, "promo_recent_manual.json")
SUBCAT_CACHE_PATH = os.path.join(DATA, "subcat_cache.json")
NAME_COOLDOWN = 7      # 同款 7 天内不重复推
SUBCAT_COOLDOWN = 5    # 同单品品类 5 天内不重复推
SERIES_PENALTY_DAYS = 4  # 同系列 4 天内降权


def extract_subcats(names):
    """用 DeepSeek 提取商品的核心单品品类（2-5字，如 苹果/四件套/羽绒服/核桃），带本地缓存。"""
    import classify_cat as cc
    try:
        cache = json.load(open(SUBCAT_CACHE_PATH, encoding="utf-8"))
    except Exception:
        cache = {}
    todo = [n for n in dict.fromkeys(names) if n and n not in cache]
    key = cc._key()
    if todo and key:
        s = session()
        model = cc._model()
        for i in range(0, len(todo), 60):
            batch = todo[i:i + 60]
            prompt = (
                "请为以下每个团购商品提取最核心的具体单品品类名称（2到5个汉字，去掉品牌、规格、营销词）。\n"
                "要求：同类商品必须给出完全一致的简称，例如：\n"
                "- 甘肃天水老树花牛苹果5斤 -> 苹果\n"
                "- 阿克苏冰糖心苹果 -> 苹果\n"
                "- 新款牛奶绒双拼四件套 -> 四件套\n"
                "- 长绒棉提花四件套 -> 四件套\n"
                "- 轻量化排骨羽绒服 -> 羽绒服\n"
                "- 儿童三防轻薄羽绒服 -> 羽绒服\n"
                "- 麦愿黑麦坚果棒 -> 坚果棒\n"
                "- 百年老树干核桃 -> 核桃\n"
                "- 玫瑰精华油 -> 精华油\n"
                "请严格按 JSON 对象返回，key 为序号字符串（\"0\", \"1\", ...），value 为品类简称：\n"
                + json.dumps({str(j): n for j, n in enumerate(batch)}, ensure_ascii=False)
            )
            try:
                r = s.post(cc.API, json={
                    "model": model,
                    "messages": [{"role": "user", "content": prompt}],
                    "temperature": 0.0,
                    "response_format": {"type": "json_object"},
                }, headers={"Authorization": f"Bearer {key}"}, timeout=45).json()
                txt = ((r.get("choices") or [{}])[0].get("message") or {}).get("content") or "{}"
                parsed = json.loads(txt)
                for j, orig in enumerate(batch):
                    val = clean(str(parsed.get(str(j)) or "")).strip()
                    if val:
                        cache[orig] = val[:8]
            except Exception as e:
                log("subcat 提取失败:", e)
        json.dump(cache, open(SUBCAT_CACHE_PATH, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    return {n: SUBCAT_GROUP.get(cache.get(n) or "", cache.get(n) or norm(kw_of(n))[:6])
            for n in names}


def load_history(day):
    """读历史推广记录：返回 (近7天已推款名集合, 近4天已推系列集合, 近5天已推单品品类集合, 近7天人工排除关键词)。"""
    try:
        hist = json.load(open(HIST_PATH, encoding="utf-8"))
    except Exception:
        hist = {}
    d0 = datetime.date.fromisoformat(day)
    names, series, subcats = set(), set(), set()
    for k, v in hist.items():
        try:
            gap = (d0 - datetime.date.fromisoformat(k)).days
        except Exception:
            continue
        if 1 <= gap <= NAME_COOLDOWN:
            names |= set(v.get("names", []))
        if 1 <= gap <= SERIES_PENALTY_DAYS:
            series |= set(v.get("series", []))
        if 1 <= gap <= SUBCAT_COOLDOWN:
            subcats |= set(v.get("subcats", []))

    # 兼容补读近 7 天的 data/promo_plan_*.json
    for gap in range(1, NAME_COOLDOWN + 1):
        d_str = (d0 - datetime.timedelta(days=gap)).isoformat()
        pj = os.path.join(DATA, f"promo_plan_{d_str}.json")
        if os.path.exists(pj):
            try:
                items = json.load(open(pj, encoding="utf-8")).get("items") or []
                for it in items:
                    if it.get("goodsName"):
                        names.add(norm(it["goodsName"]))
                    if gap <= SUBCAT_COOLDOWN and it.get("subcat"):
                        subcats.add(it["subcat"])
            except Exception:
                pass

    manual_kws = set()
    if os.path.exists(MANUAL_RECENT_PATH):
        try:
            mdata = json.load(open(MANUAL_RECENT_PATH, encoding="utf-8"))
            for k, kws in mdata.items():
                try:
                    gap = (d0 - datetime.date.fromisoformat(k)).days
                except Exception:
                    continue
                if 1 <= gap <= NAME_COOLDOWN:
                    manual_kws |= {norm(w) for w in kws if w}
        except Exception:
            pass
    return names, series, subcats, manual_kws


def save_history(day, plan):
    try:
        hist = json.load(open(HIST_PATH, encoding="utf-8"))
    except Exception:
        hist = {}
    hist[day] = {"names": [norm(p["goodsName"]) for p in plan],
                 "series": sorted({p.get("series") for p in plan if p.get("series")}),
                 "subcats": sorted({p.get("subcat") for p in plan if p.get("subcat")}),
                 "cats": [p["cat"] for p in plan]}
    for k in sorted(hist)[:-30]:           # 只留最近 30 天
        hist.pop(k)
    json.dump(hist, open(HIST_PATH, "w", encoding="utf-8"), ensure_ascii=False, indent=1)


def _is_recent_dup(p, recent_names, recent_subcats, manual_kws):
    """判断商品是否命中近 7 天已推（精确/模糊/同单品品类/人工近期已发关键词）。"""
    gn = norm(p["goodsName"])
    full = norm(p["goodsName"] + p["act"]["name"])
    if gn in recent_names:
        return True
    if p.get("subcat") and p["subcat"] in recent_subcats:
        return True
    if any(kw in full for kw in manual_kws):
        return True
    for rn in recent_names:
        if difflib.SequenceMatcher(None, gn, rn).ratio() >= 0.72:
            return True
    return False


def pick(prods, quota, exclude=None, used_subcats=None):
    """按类目配额贪心取，优先必选爆款；同单品品类（如苹果/四件套）当天最多1条，供货商优先分散。"""
    out, per_sup = [], {}
    used_names = set(exclude or ())
    subcats = used_subcats if used_subcats is not None else set()
    for cat, need in quota.items():
        pool = [p for p in prods if p["cat"] == cat]
        pool.sort(key=lambda p: (0 if p.get("must_pick") else 1, -p["score"]))
        took = 0
        for cap in (1, 2):
            for p in pool:
                if took >= need:
                    break
                if norm(p["goodsName"]) in used_names:
                    continue
                sc = p.get("subcat") or ""
                if sc and sc in subcats and not p.get("must_pick"):
                    continue
                sup = p.get("mother_gh") or p.get("series") or p["act"]["nick"] or "?"
                if per_sup.get(sup, 0) >= cap:
                    continue
                if p["price"] <= 0:
                    continue
                out.append(p)
                used_names.add(norm(p["goodsName"]))
                if sc:
                    subcats.add(sc)
                per_sup[sup] = per_sup.get(sup, 0) + 1
                took += 1
        log(f"  {CAT.get(cat)} 目标 {need}，取到 {took}")
    return out


def schedule(items):
    """把选中的款按「发布节奏」铺到 9:00-21:00，保证不空档。

    节奏模板（15 条）：早上吃的和用的打头，中午前再上一波吃的，
    下午到晚上全是穿戴美妆 —— 和社群一天的注意力曲线对齐。
    1=食品 2=日用 3=服饰 5=美妆
    """
    times = ["09:00", "10:00", "11:00", "11:30", "12:00", "13:00", "14:00", "15:00",
             "16:00", "17:00", "18:00", "19:00", "20:00", "20:30", "21:00"]
    rhythm = [1, 2, 1, 2, 1, 1, 3, 3, 5, 1, 2, 3, 3, 5, 3]

    pool = {}
    for it in items:
        pool.setdefault(it["cat"], []).append(it)
    for c in pool:
        pool[c].sort(key=lambda x: -x["score"])

    plan = []
    for want in rhythm[:len(items)]:
        pick_cat = want if pool.get(want) else next(
            (c for c in (1, 2, 3, 5) if pool.get(c)), None)
        if pick_cat is None:
            break
        it = pool[pick_cat].pop(0)
        it["time"] = times[len(plan)] if len(plan) < len(times) else times[-1]
        plan.append(it)
    # 条数超过模板就往上叠（同一整点两条）
    rest = [x for c in (1, 2, 3, 5) for x in pool.get(c, [])]
    for i, it in enumerate(rest):
        it["time"] = times[min(i, len(times) - 1)]
        plan.append(it)
    plan.sort(key=lambda x: (x["time"], -x["score"]))
    return plan


# ---------------------------------------------------------------- 短链
def gen_short_link(h, act_id):
    s = session()
    body = {"pageTitle": "",
            "pageUrl": (f"pro/pages/seq-detail/detail-group-buy/detail-group-buy"
                        f"?actId={act_id}&fromShare=1&shareByLink=1"),
            "appId": APP_ID, "isPermanent": True}
    for i in range(2):
        try:
            d = (s.post(BASE + "/wxa-link/pc/gen_short_link", json=body,
                        headers=h, timeout=20).json().get("data") or {})
            if d.get("link") and not d.get("errCode"):
                return d["link"]
        except Exception:
            pass
        time.sleep(1.0 * (i + 1))
    return None


def attach_links(h, plan):
    cache_path = os.path.join(DATA, "short_link_cache.json")
    try:
        cache = json.load(open(cache_path, encoding="utf-8"))
    except Exception:
        cache = {}
    todo = [p for p in plan if str(p["act"]["actId"]) not in cache]
    log(f"短链：缓存命中 {len(plan) - len(todo)}，新生成 {len(todo)}")

    def one(p):
        return p, gen_short_link(h, p["act"]["actId"])

    if todo:
        with ThreadPoolExecutor(max_workers=5) as ex:
            for f in as_completed([ex.submit(one, p) for p in todo]):
                p, link = f.result()
                if link:
                    cache[str(p["act"]["actId"])] = link
        json.dump(cache, open(cache_path, "w", encoding="utf-8"),
                  ensure_ascii=False, indent=1)
    for p in plan:
        aid = str(p["act"]["actId"])
        p["link"] = cache.get(aid) or (
            f"#小程序：//群接龙?pro/pages/seq-detail/detail-group-buy/detail-group-buy?actId={aid}")
        p["link_ok"] = aid in cache
    return plan


def save_pool(day, prods):
    """保存当天过闸后的全部爆款候选池到 data/promo_pool_<day>.json，供 AI 多轮对话筛选。"""
    ranked = sorted(prods, key=lambda p: (0 if p.get("must_pick") else 1, -p["score"]))
    pool_items = []
    for idx, p in enumerate(ranked, 1):
        item = dict(p)
        item["id"] = idx
        pool_items.append(item)
    out = {
        "date": day,
        "generated_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "count": len(pool_items),
        "items": pool_items,
    }
    ppath = os.path.join(DATA, f"promo_pool_{day}.json")
    json.dump(out, open(ppath, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    log(f"候选池 {len(pool_items)} 条 → {ppath}")
    return ppath


def finalize_from_pool(day, selections, save_hist=True):
    """根据用户确认的 [{id, copy}, ...] 从候选池定稿、排期、生成短链并导出。"""
    ppath = os.path.join(DATA, f"promo_pool_{day}.json")
    if not os.path.exists(ppath):
        raise FileNotFoundError(f"候选池不存在：{ppath}")
    pool = json.load(open(ppath, encoding="utf-8")).get("items") or []
    by_id = {int(x["id"]): x for x in pool if "id" in x}

    picked = []
    for sel in selections:
        pid = int(sel["id"] if isinstance(sel, dict) else sel)
        it = by_id.get(pid)
        if not it:
            continue
        item = dict(it)
        if isinstance(sel, dict) and (sel.get("copy") or "").strip():
            item["custom_copy"] = sel["copy"].strip()
        picked.append(item)
    if not picked:
        raise ValueError("未匹配到任何有效候选商品")

    h = load_headers()
    plan = schedule(picked)
    plan = attach_links(h, plan)

    out = {"date": day, "generated_at": datetime.datetime.now().isoformat(timespec="seconds"),
           "items": plan}
    pj = os.path.join(DATA, f"promo_plan_{day}.json")
    json.dump(out, open(pj, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    if save_hist:
        save_history(day, plan)

    import promo_export as pe
    exp = pe.export_plan(plan, day)
    return {"plan": out, "export": exp}


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default="", help="推广日期 YYYY-MM-DD，默认明天")
    ap.add_argument("--n", type=int, default=15)
    ap.add_argument("--no-history", action="store_true", help="不写入 promo_history.json")
    args = ap.parse_args()

    day = args.date or (datetime.date.today() + datetime.timedelta(days=1)).isoformat()
    h = load_headers()
    os.makedirs(OUTDIR, exist_ok=True)
    must_rules = load_must_pick(day)
    if must_rules:
        log("当日生效必选规则:", [r.get("name") for r in must_rules])

    import classify_cat as cc

    all_prods = []
    for acc, gh, primary, fallback in (
        ("tang", TANG, 20, (10, 105)),
        ("tang2", TANG2, 10, (20,)),
    ):
        log(f"[{acc}] 抓昨日榜单 + 主页近期在售热团")
        prods = build_products(h, gh, primary, fallback, must_rules=must_rules)
        log(f"[{acc}] 商品级候选 {len(prods)}，补本团单量/退款 & 母团爆品数据")
        prods = enrich(h, prods, gh)
        prods = enrich_mother(h, prods)
        for p in prods:
            p["account"] = acc
        all_prods += prods

    log(f"合计候选 {len(all_prods)}，跑类目分类")
    # classify() 返回 {原名: 码}，不是列表
    cat_map = cc.classify([p["goodsName"] for p in all_prods])
    import collections as _c
    log("  类目分布:", dict(_c.Counter(cat_map.values())))

    all_prods = score_all(all_prods, cat_map, must_rules=must_rules)
    tang = [p for p in all_prods if p["account"] == "tang"]
    tang2 = [p for p in all_prods if p["account"] == "tang2"]

    def gate(x):
        """售后低 + 有真实热度：不要求本团昨天出单，母团爆品/全网多团长帮卖/必选均可过闸。"""
        if x["refund_rate"] >= 0.08:
            return False
        if _is_addon_sku(x["goodsName"], x["price"]):
            return False
        if x.get("must_pick"):
            return True
        return (x["uv_y"] >= 3 or x["life_orders"] >= 5
                or x.get("mother_orders", 0) >= 150
                or x.get("mother_help_count", 0) >= 30
                or (x["act"].get("part") or 0) >= 80)

    def badname(x):
        n = norm(x["goodsName"])
        return any(w in n for w in BLOCK_WORDS)

    tang = [x for x in tang if gate(x) and not badname(x)]
    tang2 = [x for x in tang2 if gate(x) and not badname(x)]
    log(f"闸门后：汤团 {len(tang)} 条、汤团² {len(tang2)} 条")

    # 用 DeepSeek 提取细粒度单品品类（同一天不撞两条苹果/两条四件套，跨天也用于去重）
    subcat_map = extract_subcats([x["goodsName"] for x in tang + tang2])
    for x in tang + tang2:
        x["subcat"] = subcat_map.get(x["goodsName"]) or ""

    for x in tang2:
        # 服饰美妆号也可能卖日用（毛巾/枕巾）：别硬掰成服饰，留原名目自然落选
        x["cat"] = 5 if is_beauty(x) else (3 if x["cat0"] == 3 else x["cat0"])
    for x in tang:                     # 汤团的美妆只在汤团² 不够时补位
        x["cat"] = 5 if (is_beauty(x) and x["cat0"] in (2, 3)) else x["cat0"]

    # 每天不重样：标记近 7 天已推/模糊相似/近5天同品类/人工近期已发，保存完整候选池
    recent_names, recent_series, recent_subcats, manual_kws = load_history(day)
    for x in tang + tang2:
        x["recent_dup"] = bool(not x.get("must_pick") and _is_recent_dup(x, recent_names, recent_subcats, manual_kws))
        if not x.get("must_pick") and x.get("series") in recent_series:
            x["score"] -= 3.0

    save_pool(day, tang + tang2)

    if recent_names or recent_subcats or manual_kws:
        n0 = len(tang) + len(tang2)
        tang = [x for x in tang if not x["recent_dup"]]
        tang2 = [x for x in tang2 if not x["recent_dup"]]
        log(f"去重：近{NAME_COOLDOWN}天已推 {len(recent_names)} 款 / {len(recent_subcats)} 品类 / 手工 {len(manual_kws)} 词，剔除 {n0 - len(tang) - len(tang2)} 条候选")

    # 类目配额：食品 5 / 日用 3 / 服饰 5 / 美妆 2（美妆不够就用汤团补）；全局共享 used_subcats 防撞车
    used_subcats = set()
    quota_tang = {1: 5, 2: 3}
    log("汤团：")
    pick_t = pick(tang, quota_tang, used_subcats=used_subcats)
    taken = {norm(x["goodsName"]) for x in pick_t}
    log("汤团²：")
    pick_t2 = pick(tang2, {5: 2, 3: 5}, exclude=taken, used_subcats=used_subcats)
    taken |= {norm(x["goodsName"]) for x in pick_t2}

    gap = 2 - len([x for x in pick_t2 if x["cat"] == 5])
    if gap > 0:                                    # 汤团² 美妆不够 → 汤团补
        log(f"汤团² 美妆只有 {2 - gap} 条，汤团补 {gap} 条")
        pick_t += pick(tang, {5: gap}, exclude=taken, used_subcats=used_subcats)
    plan = schedule(pick_t + pick_t2)
    plan = attach_links(h, plan)

    out = {"date": day, "generated_at": datetime.datetime.now().isoformat(timespec="seconds"),
           "items": plan}
    pj = os.path.join(DATA, f"promo_plan_{day}.json")
    json.dump(out, open(pj, "w", encoding="utf-8"), ensure_ascii=False, indent=1)

    if not args.no_history:
        save_history(day, plan)
    log(f"计划 {len(plan)} 条 → {pj}")
    for p in plan:
        tags = ",".join(p.get("deal_tags") or [])
        m_info = f"母{p.get('mother_orders', 0)}/帮{p.get('mother_help_count', 0)}"
        must_tag = f" [必选:{p['must_pick']}]" if p.get("must_pick") else ""
        log(f"  {p['time']} {CAT.get(p['cat'])} 昨日{p['ord_y']:>2} {m_info} "
            f"¥{p['price']:>6.1f} [{tags}] {p.get('mother_gh', '')[:8]} "
            f"{p['goodsName'][:22]}{must_tag}")
    return out


if __name__ == "__main__":
    main()
