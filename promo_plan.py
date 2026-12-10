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
        "蜂蜜", "橘子", "柑橘", "柚子", "板栗", "柿饼", "海鲜", "墨鱼", "干货", "菌菇"],
    2: ["保暖", "加绒", "羊毛", "护膝", "暖手", "热水袋", "暖贴", "保温", "羽绒被", "棉被",
        "毛毯", "床垫", "加湿器", "护手霜", "润唇", "身体乳", "加厚", "珊瑚绒", "棉拖鞋",
        "毛巾", "枕", "四件套", "电热毯", "保温杯"],
    3: ["羽绒", "加绒", "羊毛", "羊绒", "马甲", "大衣", "毛衣", "卫衣", "围巾", "手套",
        "帽", "雪地靴", "保暖裤", "秋裤", "德绒", "面霜", "身体乳", "护手霜", "唇膏",
        "面膜", "精华", "眼霜", "礼盒", "香水", "护肤", "暖绒", "炽暖", "针织", "打底"],
}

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


# ---------------------------------------------------------------- 鉴权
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


def build_products(h, gh, primary, fallback, top_n=99, workers=6):
    """昨日有单商品 → 商品级候选（每款一个代表活动）。"""
    buy = rank_all(h, gh, "buyQuantity")
    log(f"  昨日报表有单商品 {len(buy)} 条")
    rows = sorted(buy.values(), key=lambda x: (-x["buyQuantity"], -(x["uv"] or 0)))[:top_n]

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
            if done % 20 == 0:
                log(f"  反查活动 {done}/{len(rows)}")
    by_gid = {g["goodsId"]: g for g in rows}
    hit = sum(1 for v in got.values() if v)
    log(f"  命中活动 {hit}/{len(rows)}")

    now = int(time.time() * 1000)
    prods = {}
    for gid, hits in got.items():
        if not hits:
            continue
        g = by_gid[gid]
        # 同款：优先「自己能发」的类型，其次最新开的在售团
        live = [(a, gn, tag) for a, gn, tag in hits
                if a["status"] == 10 and a["pause"] != 10 and (a["end"] or 0) > now]
        if not live:
            continue
        live.sort(key=lambda x: (x[0]["create"]), reverse=True)
        act, gname, tag = live[0]
        key = norm(gname)
        p = prods.get(key)
        if p and p["act"]["create"] >= act["create"]:
            p["ord_y"] += g["buyQuantity"]
            p["uv_y"] += g["uv"] or 0
            p["gmv_y"] += g["gmv"] or 0
            continue
        if p:
            p["ord_y"] += g["buyQuantity"]
            p["uv_y"] += g["uv"] or 0
            p["gmv_y"] += g["gmv"] or 0
            p["act"] = act
        else:
            prods[key] = {
                "goodsName": gname, "goodsId": gid, "act": act,
                "ord_y": g["buyQuantity"], "uv_y": g["uv"] or 0,
                "gmv_y": g["gmv"] or 0, "turn": g.get("turnRate") or 0,
                "again": g.get("againNumber") or 0,
                "price": _price(act), "match": tag,
            }
        prods[key]["sib"] = list({x[0]["actId"] for x in live})
    return list(prods.values())


def _price(act):
    for g in act["goods"]:
        m = re.match(r"([\d.]+)", str(g.get("price") or ""))
        if m:
            try:
                return float(m.group(1))
            except ValueError:
                pass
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


# ---------------------------------------------------------------- 打分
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


def score_all(prods, cat_map):
    if not prods:
        return prods
    mx = {k: max((p[k] for p in prods), default=1) or 1
          for k in ("ord_y", "uv_y", "life_orders")}
    for p in prods:
        p["cat0"] = cat_map.get(p["goodsName"], 4)
        p["series"] = series_of(p["act"]["name"])
        p["cat"] = p["cat0"]
        conf = min(1.0, p["uv_y"] / 10.0)      # 1 个访客 1 单的「100% 转化」是噪音
        s = 0.0
        s += 3.4 * (p["ord_y"] / mx["ord_y"])
        s += 2.0 * (p["uv_y"] / mx["uv_y"])
        s += 1.2 * min(p["turn"], 100) / 100 * conf
        s += 1.0 * (_log(p["life_orders"]) / _log(mx["life_orders"]))
        sh = season_hit(p["goodsName"] + p["act"]["name"], p["cat0"])
        p["season"] = sh
        s += 1.8 * min(sh, 2) / 2
        s += 0.6 * (1.0 if 9.9 <= p["price"] <= 99 else 0.5 if p["price"] <= 199 else 0.0)
        s -= 14.0 * min(p["refund_rate"], 0.3)
        p["score"] = round(s, 3)
    return prods


def _log(x):
    import math
    return math.log1p(max(x, 0))


HIST_PATH = os.path.join(DATA, "promo_history.json")
NAME_COOLDOWN = 3      # 同款 N 天内不重复推
SERIES_PENALTY_DAYS = 2  # 同系列 N 天内降权


def load_history(day):
    """读历史推广记录：返回 (近 N 天已推款名集合, 近 N 天已推系列集合)。"""
    try:
        hist = json.load(open(HIST_PATH, encoding="utf-8"))
    except Exception:
        hist = {}
    d0 = datetime.date.fromisoformat(day)
    names, series = set(), set()
    for k, v in hist.items():
        try:
            gap = (d0 - datetime.date.fromisoformat(k)).days
        except Exception:
            continue
        if 1 <= gap <= NAME_COOLDOWN:
            names |= set(v.get("names", []))
        if 1 <= gap <= SERIES_PENALTY_DAYS:
            series |= set(v.get("series", []))
    return names, series


def save_history(day, plan):
    try:
        hist = json.load(open(HIST_PATH, encoding="utf-8"))
    except Exception:
        hist = {}
    hist[day] = {"names": [norm(p["goodsName"]) for p in plan],
                 "series": sorted({p.get("series") for p in plan if p.get("series")}),
                 "cats": [p["cat"] for p in plan]}
    for k in sorted(hist)[:-30]:           # 只留最近 30 天
        hist.pop(k)
    json.dump(hist, open(HIST_PATH, "w", encoding="utf-8"), ensure_ascii=False, indent=1)


def pick(prods, quota, exclude=None):
    """按类目配额贪心取，同类同供货商最多 2 条、同款名不重复。"""
    out, per_sup = [], {}
    used_names = set(exclude or ())
    for cat, need in quota.items():
        pool = [p for p in prods if p["cat"] == cat]
        pool.sort(key=lambda p: -p["score"])
        took = 0
        for p in pool:
            if took >= need:
                break
            if norm(p["goodsName"]) in used_names:
                continue
            sup = p.get("series") or p["act"]["nick"] or "?"
            if per_sup.get(sup, 0) >= 2:
                continue
            if p["price"] <= 0:
                continue
            out.append(p)
            used_names.add(norm(p["goodsName"]))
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


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default="", help="推广日期 YYYY-MM-DD，默认明天")
    ap.add_argument("--n", type=int, default=15)
    args = ap.parse_args()

    day = args.date or (datetime.date.today() + datetime.timedelta(days=1)).isoformat()
    h = load_headers()
    os.makedirs(OUTDIR, exist_ok=True)

    import classify_cat as cc

    all_prods = []
    for acc, gh, primary, fallback in (
        ("tang", TANG, 20, (10, 105)),
        ("tang2", TANG2, 10, (20,)),
    ):
        log(f"[{acc}] 抓昨日榜单并反查活动")
        prods = build_products(h, gh, primary, fallback)
        log(f"[{acc}] 商品级候选 {len(prods)}，补累计单量/退款")
        prods = enrich(h, prods, gh)
        for p in prods:
            p["account"] = acc
        all_prods += prods

    log(f"合计候选 {len(all_prods)}，跑类目分类")
    # classify() 返回 {原名: 码}，不是列表
    cat_map = cc.classify([p["goodsName"] for p in all_prods])
    import collections as _c
    log("  类目分布:", dict(_c.Counter(cat_map.values())))

    all_prods = score_all(all_prods, cat_map)
    tang = [p for p in all_prods if p["account"] == "tang"]
    tang2 = [p for p in all_prods if p["account"] == "tang2"]

    def gate(x):
        """售后低 + 有真实样本：退款率 ≥8% 不要；1 个访客 1 单的「100% 转化」不要。"""
        return x["refund_rate"] < 0.08 and (x["uv_y"] >= 3 or x["life_orders"] >= 5)

    def badname(x):
        n = norm(x["goodsName"])
        return any(w in n for w in BLOCK_WORDS)

    tang = [x for x in tang if gate(x) and not badname(x)]
    tang2 = [x for x in tang2 if gate(x) and not badname(x)]
    log(f"闸门后：汤团 {len(tang)} 条、汤团² {len(tang2)} 条")

    # 每天不重样：近 3 天推过的同款直接剔除，近 2 天推过的同系列降权
    recent_names, recent_series = load_history(day)
    if recent_names:
        n0 = len(tang) + len(tang2)
        tang = [x for x in tang if norm(x["goodsName"]) not in recent_names]
        tang2 = [x for x in tang2 if norm(x["goodsName"]) not in recent_names]
        log(f"去重：近{NAME_COOLDOWN}天已推 {len(recent_names)} 款，剔除 {n0 - len(tang) - len(tang2)} 条候选")
    for x in tang + tang2:
        if x.get("series") in recent_series:
            x["score"] -= 3.0

    def is_beauty(p):
        n = norm(p["goodsName"])
        return any(w in n for w in BEAUTY)

    for x in tang2:
        # 服饰美妆号也可能卖日用（毛巾/枕巾）：别硬掰成服饰，留原名目自然落选
        x["cat"] = 5 if is_beauty(x) else (3 if x["cat0"] == 3 else x["cat0"])
    for x in tang:                     # 汤团的美妆只在汤团² 不够时补位
        x["cat"] = 5 if (is_beauty(x) and x["cat0"] in (2, 3)) else x["cat0"]

    # 类目配额：食品 5 / 日用 3 / 服饰 4 / 美妆 3（美妆不够就用服饰补）
    quota_tang = {1: 5, 2: 3}
    log("汤团：")
    pick_t = pick(tang, quota_tang)
    taken = {norm(x["goodsName"]) for x in pick_t}
    log("汤团²：")
    pick_t2 = pick(tang2, {5: 2, 3: 5}, exclude=taken)
    taken |= {norm(x["goodsName"]) for x in pick_t2}

    gap = 2 - len([x for x in pick_t2 if x["cat"] == 5])
    if gap > 0:                                    # 汤团² 美妆不够 → 汤团补
        log(f"汤团² 美妆只有 {2 - gap} 条，汤团补 {gap} 条")
        pick_t += pick(tang, {5: gap}, exclude=taken)
    plan = schedule(pick_t + pick_t2)
    plan = attach_links(h, plan)

    out = {"date": day, "generated_at": datetime.datetime.now().isoformat(timespec="seconds"),
           "items": plan}
    pj = os.path.join(DATA, f"promo_plan_{day}.json")
    json.dump(out, open(pj, "w", encoding="utf-8"), ensure_ascii=False, indent=1)

    save_history(day, plan)
    log(f"计划 {len(plan)} 条 → {pj}")
    for p in plan:
        log(f"  {p['time']} {CAT.get(p['cat'])} 单{p['ord_y']:>3} UV{p['uv_y']:>4} "
            f"转{p['turn']:>3}% 退{p['refund_rate']*100:>4.1f}% ¥{p['price']:>6.1f} "
            f"{p['goodsName'][:26]}")
    return out


if __name__ == "__main__":
    main()
