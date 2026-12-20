"""开团利润明细 —— 每天每一次开团、每一款商品的「实际利润率」与「开团操作账号」。

数据来源（全部是平台真实口径，不做估算）：
  1. data/open_log.json
       每次开团一条：time / actId(母团) / newActId(新建的子团) / actName / goodsNames
  2. POST /order-certificate/api/mina/activity_certificate/query_activity_order_stats
       → ghName   本次开团的**操作账号名**（汤团 / 汤团²）
       → price    成交额（分）
       → refundPrice 退款额（分）
       → orderCount  订单数
       → pghName  上游供货商
       → orderItemSumInfos 每个商品的件数（几款团用来分摊）
  3. POST /act-data/actPsSta/query_act_sta
       → income   旧口径实收净额（分）＝跟团奖励 － 商品佣金 － 活动服务费；
                  自营团不走这个账本（返 0），且不含平台「利润推荐佣金」扣款，**不再用于利润判定**
  4. POST /activity-biz/activity/detail/frame/{help_sale_root|help_sale_child|open_group_child}
       → activityStatInfo.pureIncome  平台口径纯收入（分），自营/帮卖都适用，
                  已经扣过活动服务费、商品差价、利润推荐佣金等平台扣项。

**实际利润率 = 平台纯收入(pureIncome) ÷ 净成交额（成交额 － 退款）**

⚠️ 这不是「名义佣金率」。名义佣金率是上游挂出来的比例（比如 15%），
   平台纯收入还要扣掉服务费、上游抽成和平台利润推荐佣金等，所以实际利润率会明显更低。
   看板要回答的是「这一款最终赚了几个点」，所以统一用平台 pureIncome。

测试用环境变量覆盖：
   QJL_OPEN_LOG           指定开团记录文件（默认 data/open_log.json）
   QJL_OPEN_PROFIT_CACHE  指定缓存文件（默认 data/open_profit_cache.json）
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from datetime import datetime, timedelta
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Callable

import core

BASE_DIR = Path(__file__).parent
DATA_DIR = BASE_DIR / "data"


def _log_path() -> Path:
    p = os.environ.get("QJL_OPEN_LOG")
    return Path(p) if p else DATA_DIR / "open_log.json"


def _cache_path() -> Path:
    p = os.environ.get("QJL_OPEN_PROFIT_CACHE")
    return Path(p) if p else DATA_DIR / "open_profit_cache.json"


# 两个汤团账号。开团记录里没有存账号，靠 order_stats 返回的 ghName 反认；
# 认不出时按顺序试，第一个能返回 ghName 且内容对得上的就算。
ACCOUNTS: list[tuple[str, str]] = [
    ("汤团", "PspU4o9_bsxkBH0_6c6cef00"),
    ("汤团²", "PsHHJN8_bsMtSbS_b09f0984"),
]
GH_ALIAS = {gh: name for name, gh in ACCOUNTS}

CAT_NAME = {1: "食品", 2: "日用", 3: "服饰", 4: "杂货", 5: "美妆"}

# 类目判定：先美妆 → 服饰 → 食品 → 日用，命中即止（不用大模型，保证刷新时快且离线可用）
CAT_WORDS: list[tuple[int, tuple[str, ...]]] = [
    (5, ("面霜", "精华", "面膜", "眼霜", "唇膏", "口红", "唇釉", "护肤", "彩妆", "香水",
         "身体乳", "护手霜", "牙膏", "洗发", "沐浴", "洗面奶", "洁面", "乳液", "水乳",
         "防晒", "素颜", "粉底", "祛痘", "面油", "眼膜", "化妆品", "美妆", "木瓜膏", "润唇",
         "护唇", "卸妆", "乳霜", "眼影", "眉笔", "腮红", "爽肤水", "美容", "凝露", "发膜",
         "洗发水", "牙膏", "牙贴", "沐浴露", "身体霜", "颈霜", "冻干粉", "原液")),
    (3, ("衣", "裤", "裙", "衫", "袜", "帽", "围巾", "围脖", "鞋", "包", "外套", "羽绒",
         "卫衣", "文胸", "内衣", "牛仔", "风衣", "打底", "马甲", "背心", "家居服", "睡衣",
         "手套", "腰带", "皮带", "丝巾", "披肩", "拖鞋", "靴", "针织", "毛衣", "毛呢")),
    (1, ("零食", "水果", "干果", "坚果", "蔬菜", "菜", "肉", "鱼", "虾", "蟹", "海鲜", "蛋",
         "奶", "茶", "咖啡", "饮料", "果汁", "酒", "饼", "糕", "糖", "巧克", "米", "面",
         "粉", "油", "酱", "醋", "盐", "调料", "火锅", "汤", "粥", "粽", "肠", "丸", "饺",
         "包", "馒头", "螺蛳粉", "腐乳", "蜂蜜", "麦片", "燕麦", "酸奶", "豆", "薯", "菌",
         "菇", "笋", "枣", "橘", "橙", "柚", "果冻", "布丁", "蛋挞", "酥", "月饼", "腊")),
    (2, ("巾", "纸", "洗衣", "清洁", "厨房", "碗", "刷", "收纳", "衣架", "拖", "皂", "消毒",
         "保鲜", "水杯", "杯", "锅", "刀", "盒", "桶", "枕", "床笠", "床单", "被", "凉席",
         "挂钩", "置物", "垃圾袋", "手套", "勺", "筷", "盆", "壶", "保温", "雨伞", "电池",
         "灯", "插座", "风扇", "加湿", "除螨", "除味", "香薰", "洗手液", "湿巾", "口罩")),
]

MODAL = re.compile(r"（\d{1,4}[-—]\d{1,4}）|\(\d{1,4}[-—]\d{1,4}\)")
ZW = "\u200b\u200c\u200d\ufeff"


def clean(s: Any) -> str:
    s = str(s or "")
    for z in ZW:
        s = s.replace(z, "")
    return re.sub(r"\s+", " ", s).strip()


def norm(s: Any) -> str:
    return re.sub(r"[\s\u3000\-\—·,，。.、()（）【】\[\]!！?？:：;；'\"“”‘’/|]+", "", clean(s)).lower()


def guess_cat(name: str) -> int:
    n = norm(name)
    for code, words in CAT_WORDS:
        if any(w in n for w in words):
            return code
    return 4


# ---------------------------------------------------------------- 状态与并发

_LOCK = threading.Lock()
_STATE: dict[str, Any] = {
    "running": False,
    "done": 0,
    "total": 0,
    "ok": 0,
    "failed": 0,
    "started_at": "",
    "finished_at": "",
    "msg": "",
}


def state() -> dict:
    with _LOCK:
        return dict(_STATE)


def _set(**kw) -> None:
    with _LOCK:
        _STATE.update(kw)


# ---------------------------------------------------------------- 接口调用


def _order_stats(session, headers: dict, act_id: int, gh_id: str) -> dict:
    body = {
        "actId": int(act_id),
        "dlvIdList": [],
        "helpSaleGhIdList": [],
        "groupsId": 0,
        "currentGhId": gh_id,
        "promoteUID": 0,
        "logisticsModel": 0,
        "refundStatusList": [],
        "orderTags": [],
        "logisticsPushStatus": [],
        "exportStatusList": [],
        "orderManagerType": 0,
        "userGoodsAgainFlag": False,
    }
    try:
        r = session.post(
            core.BASE_URL + "/order-certificate/api/mina/activity_certificate/query_activity_order_stats",
            json=body,
            headers=headers,
            timeout=20,
        )
        return r.json()
    except Exception as exc:  # 网络异常同样算失败，外层会记录
        return {"code": -1, "msg": str(exc)[:120]}


def _act_sta(session, headers: dict, act_id: int, gh_id: str) -> dict:
    try:
        r = session.post(
            core.BASE_URL + "/act-data/actPsSta/query_act_sta",
            json={"actId": int(act_id), "ghId": gh_id, "ghViewType": 10},
            headers=headers,
            timeout=20,
        )
        return r.json()
    except Exception as exc:
        return {"code": -1, "msg": str(exc)[:120]}


def _match(rec: dict, data: dict) -> bool:
    """防止串号：返回的团名/商品名要和开团记录对得上。

    ⚠️ open_log 里的 actName 是**截断**的（约 40 字，末尾会被切在词中间），
    所以不能比整体相似度（实测只有 0.49），要用前缀比对。
    """
    a, b = norm(rec.get("actName")), norm(data.get("actName"))
    if a and b:
        head = a[:24]
        if len(head) >= 8 and (b.startswith(head) or a.startswith(b[:24]) or head in b):
            return True
        if SequenceMatcher(None, a, b).ratio() >= 0.6:
            return True
    want = [norm(x) for x in (rec.get("goodsNames") or []) if x]
    for x in (data.get("orderItemSumInfos") or []):
        got = norm(x.get("goodsName"))
        for w in want:
            if w and got and (w in got or got in w):
                return True
    return False


def fetch_act(session, headers: dict, act_id: int, rec: dict) -> dict:
    """查一次开团的账号、成交、退款、净收入。

    ⚠️ 关键坑：这个接口是「按当前账号给视角数据」的。
       用汤团去查汤团² 的团，ghName 照样返回「汤团²」（属主是对的），
       但成交额 / 单量 / 商品明细全部返回 0，看着像这团没卖出去。
       所以必须先用属主自己的账号再查一次，否则利润会大面积失真。
    做法：先用汤团查 → 若为空且属主是汤团²，换汤团² 复查；反之同理。
    """
    out: dict[str, Any] = {
        "actId": str(act_id),
        "owner": "",
        "ownerGhId": "",
        "gmv": 0,
        "refund": 0,
        "orderNum": 0,
        "income": 0,
        "pureIncome": None,
        "activityType": 0,
        "supplier": "",
        "pactId": "",
        "items": [],
        "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "err": "",
    }

    def ask(gh: str) -> dict:
        r = _order_stats(session, headers, act_id, gh)
        d = r.get("data") or {}
        if r.get("code") == 200 and d.get("ghName") and _match(rec, d):
            return d
        return {}

    data: dict = {}
    used_gh = ""
    for _, gh in ACCOUNTS:                       # 首选账号试一次
        d = ask(gh)
        if d:
            data, used_gh = d, gh
            break
    if not data:
        out["err"] = "未查到该团数据"
        return out

    owner = clean(data.get("ghName"))
    own_gh = next((g for n, g in ACCOUNTS if n == owner), "")
    # 视角不对（拿到的全是 0，且不是用自己的账号查的）→ 用属主账号复查
    empty = not (data.get("price") or data.get("orderCount"))
    if empty and own_gh and own_gh != used_gh:
        d2 = ask(own_gh)
        if d2:                                   # 复查有数就用真数
            data, used_gh = d2, own_gh

    out["owner"] = owner
    out["ownerGhId"] = own_gh or used_gh
    out["gmv"] = int(data.get("price") or 0)
    out["refund"] = int(data.get("refundPrice") or 0)
    out["orderNum"] = int(data.get("orderCount") or 0)
    out["activityType"] = int(data.get("activityType") or 0)
    out["supplier"] = clean(data.get("pghName"))
    out["pactId"] = str(data.get("pactId") or "")
    out["items"] = [
        {"goods": clean(x.get("goodsName")), "count": int(x.get("count") or 0)}
        for x in (data.get("orderItemSumInfos") or [])
    ]

    # 平台纯收入（含利润推荐佣金等平台扣项），自营/帮卖都适用
    det = core.fetch_activity_detail(session, headers, int(act_id), out["activityType"])
    if det:
        da = det.get("activity") or {}
        out["activityType"] = int(da.get("activityType") or out["activityType"] or 0)
        pi = (det.get("stat") or {}).get("pureIncome")
        if pi is not None:
            out["pureIncome"] = int(pi)

    st = _act_sta(session, headers, act_id, out["ownerGhId"])
    sd = st.get("data") or {}
    if st.get("code") == 200:
        # 一单没成的团，资金明细就是空的，这是正常情况，不能算失败
        out["income"] = int(sd.get("income") or 0)
    else:
        # 利润现在走平台 pureIncome；旧账本查失败只在 pureIncome 也没拿到时才标记
        if out["pureIncome"] is None:
            out["err"] = out.get("err") or ("资金明细查询失败: " + str(st.get("msg") or st.get("code")))[:120]
    return out


# ---------------------------------------------------------------- 缓存


def load_cache() -> dict:
    p = _cache_path()
    if not p.exists():
        return {"version": 1, "updated_at": "", "acts": {}}
    try:
        d = json.load(open(p, encoding="utf-8"))
        if not isinstance(d.get("acts"), dict):
            d["acts"] = {}
        return d
    except Exception:
        return {"version": 1, "updated_at": "", "acts": {}}


def _save_cache(cache: dict) -> None:
    p = _cache_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    json.dump(cache, open(tmp, "w", encoding="utf-8"), ensure_ascii=False)
    os.replace(tmp, p)


def load_log() -> list[dict]:
    p = _log_path()
    if not p.exists():
        return []
    try:
        d = json.load(open(p, encoding="utf-8"))
        return d if isinstance(d, list) else []
    except Exception:
        return []


def _window_acts_from(log: list[dict], days: int) -> dict[str, dict]:
    """开团记录 → {actId: 记录}，按天窗过滤并去重（同一个团重复开只留最早一次）。"""
    today = datetime.now().date()
    since = today - timedelta(days=max(1, int(days)) - 1)
    out: dict[str, dict] = {}
    for rec in log:
        if rec.get("status") != "ok":
            continue
        t = str(rec.get("time") or "")[:10]
        if not t:
            continue
        try:
            d = datetime.strptime(t, "%Y-%m-%d").date()
        except ValueError:
            continue
        if d < since:
            continue
        act = rec.get("newActId") or rec.get("actId")
        if not act:
            continue
        key = str(act)
        if key not in out:
            out[key] = rec
    return out


def _window_acts(days: int) -> dict[str, dict]:
    return _window_acts_from(load_log(), days)


def log_meta(log: list[dict]) -> dict:
    """本机开团记录的覆盖范围 —— 窗口空了要能说清是「没开团」还是「本机没记到」。"""
    times = sorted(str(r.get("time") or "") for r in log if r.get("time"))
    return {"total": len(log), "earliest": times[0][:10] if times else "",
            "latest": times[-1][:19] if times else ""}


def _stale(entry: dict, act_date: str) -> bool:
    """今天/昨天的团数据还在变，每次都重取；更早的缓存复用。"""
    # 旧缓存没有 pureIncome（平台纯收入）→ 有成交的团必须补拉一次，升级口径
    if "pureIncome" not in entry and (entry.get("gmv") or entry.get("orderNum")):
        return True
    if entry.get("err"):
        ts = entry.get("ts") or ""
        try:
            if datetime.strptime(ts, "%Y-%m-%d %H:%M:%S") > datetime.now() - timedelta(hours=6):
                return False  # 6 小时内失败过就先不重试，避免刷新卡在死团上
        except ValueError:
            pass
        return True
    if not entry.get("ts"):
        return True
    today = datetime.now().date()
    try:
        d = datetime.strptime(act_date, "%Y-%m-%d").date()
    except ValueError:
        return True
    if d >= today - timedelta(days=1):
        return True
    return False


def refresh(
    cfg: dict,
    days: int = 7,
    force: bool = False,
    workers: int = 8,
    progress: Callable[[int, int], None] | None = None,
) -> dict:
    """补齐缓存：把窗口内还没查过（或需要重查）的团逐个拉一遍。"""
    from concurrent.futures import ThreadPoolExecutor, as_completed

    # 与 promo_plan.py 等脚本保持一致：允许用环境变量临时顶掉配置里的过期 token
    tok = os.environ.get("QJL_TOKEN")
    if tok:
        cfg = {**cfg, "auth_token": tok}
    if not cfg.get("auth_token"):
        return {"ok": False, "msg": "缺少 auth_token，请先在配置里更新登录态"}

    session = core.make_session()
    headers = core.make_headers(cfg)
    acts = _window_acts(days)
    cache = load_cache()
    entries = cache["acts"]

    todo = [
        (aid, rec) for aid, rec in acts.items()
        if force or aid not in entries or _stale(entries[aid], str(rec.get("time") or "")[:10])
    ]
    _set(running=True, done=0, total=len(todo), ok=0, failed=0,
         started_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"), finished_at="", msg="")

    if not todo:
        cache["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        _save_cache(cache)
        _set(running=False, finished_at=cache["updated_at"], msg="缓存已是最新")
        return {"ok": True, "fetched": 0, "total": len(acts), "msg": "缓存已是最新"}

    done = ok = failed = 0
    lock = threading.Lock()

    def one(item):
        aid, rec = item
        try:
            return aid, fetch_act(session, headers, int(aid), rec)
        except Exception as exc:
            return aid, {"actId": str(aid), "err": str(exc)[:150],
                         "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = [pool.submit(one, item) for item in todo]
        for fut in as_completed(futs):
            aid, entry = fut.result()
            with lock:
                old = entries.get(aid) or {}
                # 新数据拿到成交额就覆盖旧的；失败但旧数据可用则保留旧的
                if entry.get("err") and old.get("gmv"):
                    entry = old
                entries[aid] = entry
                done += 1
                if entry.get("err") and not entry.get("gmv"):
                    failed += 1
                else:
                    ok += 1
            if progress:
                progress(done, len(todo))
            if done % 25 == 0:
                _set(done=done, ok=ok, failed=failed)
                with lock:
                    cache["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    _save_cache(cache)

    cache["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    cache["version"] = 1
    _save_cache(cache)
    _set(running=False, done=done, ok=ok, failed=failed,
         finished_at=cache["updated_at"], msg=f"已刷新 {done} 个团")
    return {"ok": True, "fetched": done, "ok": ok, "failed": failed,
            "total": len(acts), "updated_at": cache["updated_at"]}


def start_refresh(cfg: dict, days: int = 7, force: bool = False) -> dict:
    """后台线程方式刷新，接口立刻返回，前端轮询 /status。"""
    if state()["running"]:
        return {"ok": False, "msg": "已有刷新任务在跑", "state": state()}

    def run():
        try:
            refresh(cfg, days=days, force=force)
        except Exception as exc:
            _set(running=False, msg=f"刷新失败：{exc}",
                 finished_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"))

    threading.Thread(target=run, daemon=True, name="open-profit-refresh").start()
    return {"ok": True, "msg": "已开始刷新", "state": state()}


# ---------------------------------------------------------------- 组装明细


def build_rows(days: int = 7, log: list[dict] | None = None) -> list[dict]:
    """开团记录 × 缓存 → 一行 = 一次开团里的一个商品。"""
    acts = _window_acts(days) if log is None else _window_acts_from(log, days)
    cache = load_cache().get("acts") or {}
    rows: list[dict] = []

    for aid, rec in acts.items():
        e = cache.get(aid)
        t = str(rec.get("time") or "")
        base = {
            "date": t[:10],
            "time": t[11:19],
            "actId": aid,
            "actName": clean(rec.get("actName")),
            "pending": e is None,
        }
        if e is None:
            rows.append({
                **base, "owner": "", "goodsName": clean((rec.get("goodsNames") or [""])[0]),
                "cat": 4, "supplier": "", "orderNum": 0, "gmv": 0.0, "refund": 0.0,
                "netGmv": 0.0, "income": 0.0, "margin": None, "share": False, "err": "",
            })
            continue

        items = e.get("items") or []
        names = [x.get("goods") for x in items if x.get("goods")]
        if not names:
            names = [clean(x) for x in (rec.get("goodsNames") or []) if x]
        if not names:
            names = ["(未记录商品名)"]
        counts = [x.get("count") or 0 for x in items] if items else [0] * len(names)
        total_cnt = sum(counts) or 0
        multi = len(names) > 1

        gmv = (e.get("gmv") or 0) / 100.0
        refund = (e.get("refund") or 0) / 100.0
        order_num = int(e.get("orderNum") or 0)
        err = e.get("err") or ""
        if e.get("pureIncome") is not None:
            income = int(e.get("pureIncome") or 0) / 100.0
        else:
            # 平台详情拿不到 pureIncome 时退回旧 income（兼容老缓存/已失效的团），并在备注标出
            income = (e.get("income") or 0) / 100.0
            if not err and "pureIncome" in e:
                err = "平台纯收入未取到，暂按旧口径"

        for i, nm in enumerate(names):
            if multi:
                w = (counts[i] / total_cnt) if total_cnt else 1.0 / len(names)
            else:
                w = 1.0
            g_i = round(gmv * w, 2)
            r_i = round(refund * w, 2)
            inc_i = round(income * w, 2)
            net = round(g_i - r_i, 2)
            rows.append({
                **base,
                "owner": e.get("owner") or "",
                "ownerGhId": e.get("ownerGhId") or "",
                "goodsName": nm,
                "cat": guess_cat(nm),
                "catName": CAT_NAME.get(guess_cat(nm), "杂货"),
                "supplier": e.get("supplier") or "",
                "orderNum": order_num,
                "gmv": g_i,
                "refund": r_i,
                "netGmv": net,
                "income": inc_i,
                "margin": (inc_i / net) if net > 0 else None,
                "share": multi,
                "err": err,
            })
    rows.sort(key=lambda x: (x["date"], x["time"], x["actId"]), reverse=True)
    return rows


def apply_filters(rows: list[dict], f: dict | None) -> list[dict]:
    """看板与导出共用同一套筛选条件。"""
    f = f or {}
    acc = [a for a in (f.get("accounts") or []) if a]
    cats = [int(c) for c in (f.get("cats") or []) if str(c).strip().isdigit()]
    d1 = str(f.get("date_from") or "")
    d2 = str(f.get("date_to") or "")
    kw = norm(f.get("kw") or "")
    lo = f.get("min_margin")
    hi = f.get("max_margin")
    only_sold = bool(f.get("only_sold"))
    only_profit = bool(f.get("only_profit"))

    out = []
    for r in rows:
        if acc and r["owner"] not in acc:
            continue
        if cats and r["cat"] not in cats:
            continue
        if d1 and r["date"] < d1:
            continue
        if d2 and r["date"] > d2:
            continue
        if only_sold and not r["netGmv"]:
            continue
        if only_profit and not r["income"]:
            continue
        if kw:
            hay = norm(" ".join([r["goodsName"], r["actName"], r["supplier"], r["owner"]]))
            if kw not in hay:
                continue
        m = r["margin"]
        if lo is not None and str(lo) != "":
            if m is None or m < float(lo) / 100.0:
                continue
        if hi is not None and str(hi) != "":
            if m is None or m > float(hi) / 100.0:
                continue
        out.append(r)
    return out


def aggregate(rows: list[dict], by: str) -> list[dict]:
    """按款 / 按账号 / 按天 / 按类目 汇总。利润率一律用总额相除，不用平均值。"""
    key_fn = {
        "goods": lambda r: (r["goodsName"], r["cat"]),
        "account": lambda r: (r["owner"] or "未识别", 0),
        "day": lambda r: (r["date"], 0),
        "cat": lambda r: (r["catName"], r["cat"]),
    }[by]

    agg: dict[Any, dict] = {}
    for r in rows:
        k = key_fn(r)
        a = agg.setdefault(k, {
            "key": k[0], "cat": k[1], "opens": 0, "sold": 0, "orderNum": 0,
            "gmv": 0.0, "refund": 0.0, "netGmv": 0.0, "income": 0.0,
        })
        a["opens"] += 1
        a["orderNum"] += r["orderNum"] if not r["share"] else 0
        a["gmv"] += r["gmv"]
        a["refund"] += r["refund"]
        a["netGmv"] += r["netGmv"]
        a["income"] += r["income"]
        if r["netGmv"] > 0:
            a["sold"] += 1

    out = []
    for a in agg.values():
        a["gmv"] = round(a["gmv"], 2)
        a["refund"] = round(a["refund"], 2)
        a["netGmv"] = round(a["netGmv"], 2)
        a["income"] = round(a["income"], 2)
        a["margin"] = (a["income"] / a["netGmv"]) if a["netGmv"] > 0 else None
        out.append(a)
    out.sort(key=lambda x: (-x["income"], -x["gmv"]))
    return out


def view(days: int = 7, f: dict | None = None) -> dict:
    cache = load_cache()
    log = load_log()
    rows = apply_filters(build_rows(days, log), f)
    pending = sum(1 for r in rows if r.get("pending"))
    return {
        "ok": True,
        "updated_at": cache.get("updated_at") or "",
        "days": days,
        "count": len(rows),
        "pending": pending,
        "rows": rows,
        "log": log_meta(log),
        "state": state(),
    }


def summary(rows: list[dict]) -> dict:
    opens = len({r["actId"] for r in rows})
    gmv = round(sum(r["gmv"] for r in rows), 2)
    refund = round(sum(r["refund"] for r in rows), 2)
    net = round(sum(r["netGmv"] for r in rows), 2)
    income = round(sum(r["income"] for r in rows), 2)
    return {
        "opens": opens,
        "goods": len({r["goodsName"] for r in rows}),
        "soldGoods": len({r["goodsName"] for r in rows if r["netGmv"] > 0}),
        "gmv": gmv,
        "refund": refund,
        "netGmv": net,
        "income": income,
        "margin": (income / net) if net > 0 else None,
        "refundRate": (refund / gmv) if gmv > 0 else None,
    }


# ---------------------------------------------------------------- 导出


def build_excel(rows: list[dict], days: int) -> bytes:
    from io import BytesIO

    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill

    wb = Workbook()
    head_fill = PatternFill("solid", fgColor="1F6F4A")
    head_font = Font(color="FFFFFF", bold=True, size=10)

    def sheet(title: str, headers: list[str], data: list[list], widths: list[int], num_cols: list[int] = ()):
        ws = wb.create_sheet(title)
        ws.append(headers)
        for c in range(1, len(headers) + 1):
            cell = ws.cell(row=1, column=c)
            cell.fill = head_fill
            cell.font = head_font
            cell.alignment = Alignment(horizontal="center", vertical="center")
        for row in data:
            ws.append(row)
        for i, w in enumerate(widths, start=1):
            ws.column_dimensions[ws.cell(row=1, column=i).column_letter].width = w
        for r in range(2, ws.max_row + 1):
            for c in num_cols:
                ws.cell(row=r, column=c).number_format = "#,##0.00"
            ws.cell(row=r, column=1).alignment = Alignment(vertical="center")
        ws.freeze_panes = "A2"
        return ws

    wb.remove(wb.active)

    # 1 明细
    detail = [[
        r["date"], r["time"], r["owner"] or "未识别", r["goodsName"],
        r["catName"], r["supplier"], r["orderNum"],
        r["gmv"], r["refund"], r["netGmv"], r["income"],
        (round(r["margin"] * 100, 2) if r["margin"] is not None else None),
        "是" if r["share"] else "否", r["actId"], r["actName"], r["err"] or "",
    ] for r in rows]
    sheet("开团利润明细",
          ["日期", "开团时间", "开团账号", "商品", "类目", "上游供货商", "订单数",
           "成交额(元)", "退款(元)", "净成交额(元)", "平台纯收入(元)", "实际利润率(%)",
           "多款分摊", "团ID", "团名", "备注"],
          detail, [12, 10, 10, 40, 8, 26, 8, 12, 10, 13, 12, 13, 9, 18, 46, 20],
          num_cols=[8, 9, 10, 11, 12])

    # 2 按款
    g = aggregate(rows, "goods")
    sheet("按款汇总",
          ["商品", "类目", "开团次数", "有成交次数", "成交额(元)", "退款(元)", "净成交额(元)",
           "平台纯收入(元)", "实际利润率(%)"],
          [[a["key"], CAT_NAME.get(a["cat"], ""), a["opens"], a["sold"], a["gmv"], a["refund"],
            a["netGmv"], a["income"], (round(a["margin"] * 100, 2) if a["margin"] is not None else None)]
           for a in g],
          [40, 8, 10, 12, 12, 10, 13, 12, 13], num_cols=[5, 6, 7, 8, 9])

    # 3 按账号
    a_rows = aggregate(rows, "account")
    sheet("按账号汇总",
          ["开团账号", "开团次数", "有成交次数", "成交额(元)", "退款(元)", "净成交额(元)",
           "平台纯收入(元)", "实际利润率(%)"],
          [[a["key"], a["opens"], a["sold"], a["gmv"], a["refund"], a["netGmv"], a["income"],
            (round(a["margin"] * 100, 2) if a["margin"] is not None else None)] for a in a_rows],
          [14, 10, 12, 12, 10, 13, 12, 13], num_cols=[4, 5, 6, 7, 8])

    # 4 按天
    d_rows = sorted(aggregate(rows, "day"), key=lambda x: x["key"])
    sheet("按日汇总",
          ["日期", "开团次数", "有成交次数", "成交额(元)", "退款(元)", "净成交额(元)",
           "平台纯收入(元)", "实际利润率(%)"],
          [[a["key"], a["opens"], a["sold"], a["gmv"], a["refund"], a["netGmv"], a["income"],
            (round(a["margin"] * 100, 2) if a["margin"] is not None else None)] for a in d_rows],
          [12, 10, 12, 12, 10, 13, 12, 13], num_cols=[4, 5, 6, 7, 8])

    # 5 口径
    s = summary(rows)
    ws = wb.create_sheet("口径说明")
    for line in [
        ["开团利润明细 · 口径说明", ""],
        ["统计区间", f"最近 {days} 天（按开团时间）"],
        ["数据来源", "开团记录 data/open_log.json + 平台订单统计 + 活动详情 activityStatInfo.pureIncome"],
        ["开团账号", "取自平台订单统计返回的 ghName，可区分汤团 / 汤团²"],
        ["成交额", "平台订单统计 price（含全部订单，未扣退款）"],
        ["净成交额", "成交额 － 退款额"],
        ["平台纯收入", "活动详情 activityStatInfo.pureIncome：平台算的最终纯收入，已扣活动服务费、商品差价、利润推荐佣金等平台扣项，自营/帮卖统一用这个口径"],
        ["实际利润率", "平台纯收入 ÷ 净成交额 × 100%"],
        ["为什么不是佣金率", "名义佣金率是上游报的比例，实际还要扣平台服务费、上游抽成、平台利润推荐佣金，实际利润率会明显更低"],
        ["多款分摊", "一次开团带多个商品时，成交额与平台纯收入按各商品的件数占比分摊，并在明细里标「是」"],
        ["未识别账号", "极少部分团平台不再返回订单统计（过期/被删），账号留空并计入未识别"],
        ["汇总利润率", "各汇总表都用「总额相除」，不是各条利润率的平均值，避免小样本把均值带偏"],
        ["本次汇总", f"开团 {s['opens']} 次 · 商品 {s['goods']} 款 · 成交额 ¥{s['gmv']:.2f} · 平台纯收入 ¥{s['income']:.2f} · 利润率 "
                     + (f"{s['margin'] * 100:.2f}%" if s["margin"] is not None else "—")],
        ["生成时间", datetime.now().strftime("%Y-%m-%d %H:%M:%S")],
    ]:
        ws.append(line)
    ws.column_dimensions["A"].width = 20
    ws.column_dimensions["B"].width = 96
    ws["A1"].font = Font(bold=True, size=12)

    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="开团利润明细：刷新缓存 / 导出")
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--refresh", action="store_true")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--export", default="")
    args = ap.parse_args()

    cfg = json.load(open(DATA_DIR / "config.json", encoding="utf-8"))
    if os.environ.get("QJL_TOKEN"):
        cfg["auth_token"] = os.environ["QJL_TOKEN"]

    if args.refresh:
        t0 = time.time()
        r = refresh(cfg, days=args.days, force=args.force, workers=args.workers,
                    progress=lambda d, t: print(f"  {d}/{t}", flush=True) if d % 25 == 0 else None)
        print(json.dumps(r, ensure_ascii=False), f"{time.time() - t0:.0f}s")

    rows = build_rows(args.days)
    print(f"窗口 {args.days} 天 → {len(rows)} 行，汇总：", json.dumps(summary(rows), ensure_ascii=False))
    if args.export:
        Path(args.export).write_bytes(build_excel(rows, args.days))
        print("已导出", args.export)
