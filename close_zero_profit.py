#!/usr/bin/env python3
"""零利润开团链接巡检 —— 每 30 分钟关掉「实留 ≤ 0」的在售开团链接。

口径（和看板 real_keep / v_board_act 的「实留%」一致）：
    净成交 net  = 成交额 gmv − 退款额 refund
    实留   real = 实收净额 income − 成交额 × 0.6%（支付通道费）
    利润率     = real ÷ net
  → 净成交 > 0 且 实留 ≤ 0（不赚钱 / 倒贴）就结束接龙。

关闭接口（来自小程序抓包，2026-12-20 验证）：
    PUT https://apipro.qunjielong.com/activity-biz/act/opt/open_or_close?actId=<id>&status=5
    body: null    （就是小程序「结束接龙」按钮的请求；status 5=结束，10=进行中）
    返回 {"code":200,"success":true}；对已结束的链接重复调用也是 200（幂等）。
    注意：结束接龙后不可重新开始。

候选来源（两路互补）：
    A. data/open_profit_cache.json —— 近 7 天「开出来」的链接，已由 open_profit.py 的
       cron 每 30 分钟刷一次（含 汤团 / 汤团² 两号），字段：gmv/refund/income/owner。
    B. 数仓 v_act_latest —— 所有有单活动的最新快照（含几个月前开的老链接），
       每天 23:40 全量刷新。老链接后来出单变坏就靠这一路兜住。

每一轮：候选 → 实时复核（订单统计 + 实收账本）→ 查在售状态 → 关闭 → 复查状态=5 → 记账。
已关闭 / 已不是坏的 记在 data/close_zero_state.json，不重复折腾。

用法：
    python close_zero_profit.py --dry-run     # 只看要关哪些，不动手
    python close_zero_profit.py               # 真关
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

import core

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
CACHE_PATH = DATA / "open_profit_cache.json"
STATE_PATH = DATA / "close_zero_state.json"
LOG_PATH = DATA / "close_zero_log.jsonl"
LINK_CACHE_PATH = DATA / "short_link_cache.json"

CHANNEL_FEE = 0.0060          # 支付通道费 = 实付 × 0.6%（见 dw/act_profit.py 说明）
ACCOUNTS = [("汤团", "PspU4o9_bsxkBH0_6c6cef00"), ("汤团²", "PsHHJN8_bsMtSbS_b09f0984")]
# 详情帧接口按活动类型分：传错会报 5204「接龙类型与请求接口类型不一致」
FRAME_BY_TYPE = {150: "help_sale_root", 160: "help_sale_child", 20: "open_group_child"}
FRAME_FALLBACK = ["help_sale_root", "open_group_child", "help_sale_child"]

_LOCK = threading.Lock()


# ---------------------------------------------------------------- 基础
def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def load_config() -> dict:
    raw = json.loads((DATA / "config.json").read_text(encoding="utf-8"))
    return {"auth_token": raw["auth_token"], "uid": str(raw.get("uid") or "")}


def load_state() -> dict:
    try:
        s = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        s.setdefault("closed", {})
        s.pop("dismissed", None)
        return s
    except Exception:
        return {"closed": {}}


def save_state(state: dict) -> None:
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, STATE_PATH)


def append_log(rec: dict) -> None:
    with _LOCK:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")


# ---------------------------------------------------------------- 接口
def fetch_detail(session, headers, act_id: int, act_type: int | None = None) -> dict | None:
    """拿活动详情（顺带状态/类型/属主）。按类型试帧接口，5204 就换下一个。"""
    order = []
    if act_type in FRAME_BY_TYPE:
        order.append(FRAME_BY_TYPE[act_type])
    order += [e for e in FRAME_FALLBACK if e not in order]
    for ep in order:
        try:
            r = session.post(
                core.BASE_URL + f"/activity-biz/activity/detail/frame/{ep}",
                json={"activityId": int(act_id)}, headers=headers, timeout=20,
            )
            d = r.json()
        except Exception:
            continue
        if d.get("code") == 200:
            a = (d.get("data") or {}).get("activity")
            if a:
                return a
    return None


def fetch_stats(session, headers, act_id: int, gh_id: str) -> dict | None:
    """实时取成交/退款/实收（用属主账号视角查，否则返回全 0）。"""
    try:
        r = session.post(
            core.BASE_URL + "/order-certificate/api/mina/activity_certificate/query_activity_order_stats",
            json={
                "actId": int(act_id), "dlvIdList": [], "helpSaleGhIdList": [], "groupsId": 0,
                "currentGhId": gh_id, "promoteUID": 0, "logisticsModel": 0,
                "refundStatusList": [], "orderTags": [], "logisticsPushStatus": [],
                "exportStatusList": [], "orderManagerType": 0, "userGoodsAgainFlag": False,
            },
            headers=headers, timeout=20,
        )
        d = r.json()
        if d.get("code") != 200:
            return None
        data = d.get("data") or {}
        gmv = int(data.get("price") or 0)
        refund = int(data.get("refundPrice") or 0)
        order_num = int(data.get("orderCount") or 0)
        st = session.post(
            core.BASE_URL + "/act-data/actPsSta/query_act_sta",
            json={"actId": int(act_id), "ghId": gh_id, "ghViewType": 10},
            headers=headers, timeout=20,
        ).json()
        income = int((st.get("data") or {}).get("income") or 0) if st.get("code") == 200 else 0
        return {"gmv": gmv, "refund": refund, "income": income, "orderNum": order_num}
    except Exception:
        return None


def close_activity(session, headers, act_id: int) -> tuple[bool, str]:
    """结束接龙（status=5）。返回 (成功?, 说明)。偶发失败重试 3 次（接口幂等，重复调用无害）。"""
    last = ""
    for attempt in range(3):
        try:
            r = session.put(
                core.BASE_URL + f"/activity-biz/act/opt/open_or_close?actId={int(act_id)}&status=5",
                data=b"null", headers=headers, timeout=20,
            )
            d = r.json()
            if r.status_code == 200 and d.get("code") == 200:
                return True, "ok"
            last = f"http={r.status_code} code={d.get('code')} msg={str(d.get('msg'))[:80]}"
            if d.get("code") == 403:          # token 失效，重试没意义
                break
        except Exception as exc:
            last = str(exc)[:120]
        time.sleep(1.2 * (attempt + 1))
    return False, last


# ---------------------------------------------------------------- 候选
def load_candidates(state: dict) -> dict[str, dict]:
    """合并两路候选，去掉已处理的。返回 {actId: 来源信息}。"""
    skip = set(state.get("closed", {}))
    out: dict[str, dict] = {}

    # A. 近 7 天开团链接缓存（每 30 分钟刷）
    try:
        cache = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
        for aid, r in (cache.get("acts") or {}).items():
            aid = str(aid)
            if aid in skip:
                continue
            g = int(r.get("gmv") or 0)
            net = g - int(r.get("refund") or 0)
            inc = int(r.get("income") or 0)
            if g > 0 and net > 0 and inc - CHANNEL_FEE * g <= 0:
                out[aid] = {"src": "cache", "owner": r.get("owner") or ""}
    except Exception as exc:
        print(f"[warn] 读缓存失败: {exc}")

    # B. 数仓最新快照里的零负利润活动（含老链接）
    # 宿主机 venv 里没有 psycopg2（dw 的工具跑在 qjl-dw-etl 容器里），所以用 docker exec psql 查
    try:
        import subprocess
        proc = subprocess.run(
            ["docker", "exec", "qjl-postgres", "psql", "-U", "qjl", "-d", "qjl_dw", "-A", "-t", "-F", "|", "-c",
             "SELECT act_id, activity_type FROM v_act_latest WHERE net_fen > 0 AND keep_real <= 0"],
            capture_output=True, text=True, timeout=90,
        )
        if proc.returncode != 0:
            raise RuntimeError((proc.stderr or proc.stdout).strip()[:160])
        for line in proc.stdout.splitlines():
            parts = line.strip().split("|")
            if not parts or not parts[0].isdigit():
                continue
            aid = parts[0]
            if aid in skip:
                continue
            atype = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else None
            out.setdefault(aid, {"src": "dw", "type": atype})
    except Exception as exc:
        print(f"[warn] 查数仓失败: {exc}")
    return out


# ---------------------------------------------------------------- 短链
def _load_link_cache() -> dict:
    try:
        return json.loads(LINK_CACHE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def ensure_short_link(headers: dict, act_id: str) -> str | None:
    """取活动的群接龙小程序短链（#小程序://群接龙/xxxx），带本地缓存。

    先查 data/short_link_cache.json（周报等其它脚本共用），没有就调
    POST /wxa-link/pc/gen_short_link 生成并写回缓存；失败返回 None。
    """
    aid = str(act_id)
    cache = _load_link_cache()
    if cache.get(aid):
        return cache[aid]
    try:
        import hot_acts_report as H
        link = H.gen_short_link(aid, headers)
    except Exception as exc:
        print(f"[warn] 生成短链失败 {aid}: {exc}")
        return None
    if link:
        with _LOCK:
            cache = _load_link_cache()
            cache[aid] = link
            try:
                LINK_CACHE_PATH.write_text(
                    json.dumps(cache, ensure_ascii=False, indent=1), encoding="utf-8")
            except Exception as exc:
                print(f"[warn] 写短链缓存失败: {exc}")
    return link


def backfill_links(headers: dict) -> int:
    """给历史已关闭记录补短链（data/close_zero_state.json 的 closed[*].link）。"""
    state = load_state()
    todo = [aid for aid, r in state["closed"].items() if not r.get("link")]
    if not todo:
        print("短链已齐，无需补齐")
        return 0
    n = 0
    with ThreadPoolExecutor(max_workers=6) as pool:
        futs = {pool.submit(ensure_short_link, headers, aid): aid for aid in todo}
        for fut in futs:
            aid = futs[fut]
            try:
                link = fut.result()
            except Exception:
                link = None
            if link:
                state["closed"][aid]["link"] = link
                n += 1
    save_state(state)
    print(f"补齐短链 {n}/{len(todo)}")
    return n


# ---------------------------------------------------------------- 单条处理
def process_one(session, headers, act_id: str, cand: dict, dry_run: bool) -> dict:
    a = fetch_detail(session, headers, int(act_id), cand.get("type"))
    if not a:
        return {"actId": act_id, "result": "detail_fail"}
    status = a.get("activityStatus")
    name = (a.get("activityName") or "").strip()
    gh = a.get("ghId") or ""
    atype = a.get("activityType")
    base = {"actId": act_id, "actName": name[:60], "activityType": atype, "ghId": gh, "statusBefore": status}
    if status != 10:                       # 早就结束/待开始 → 不用再动
        return {**base, "result": "not_active"}
    st = fetch_stats(session, headers, int(act_id), gh)
    if not st:
        return {**base, "result": "stats_fail"}
    net = st["gmv"] - st["refund"]
    real = st["income"] - CHANNEL_FEE * st["gmv"]
    rate = (real / net * 100) if net > 0 else None
    base.update({"gmv": st["gmv"] / 100, "refund": st["refund"] / 100, "income": st["income"] / 100,
                 "net": net / 100, "real": round(real / 100, 2), "ratePct": round(rate, 2) if rate is not None else None})
    if st["gmv"] <= 0 or net <= 0 or real > 0:   # 复核后其实不亏（或没净成交）→ 放过
        return {**base, "result": "ok_now"}
    if dry_run:
        return {**base, "result": "would_close"}
    ok, msg = close_activity(session, headers, int(act_id))
    if not ok:
        return {**base, "result": "close_fail", "msg": msg}
    a2 = fetch_detail(session, headers, int(act_id), atype)
    st2 = (a2 or {}).get("activityStatus")
    return {**base, "result": "closed" if st2 == 5 else "closed_unverified", "statusAfter": st2}


# ---------------------------------------------------------------- 主流程
def run(dry_run: bool = False) -> dict:
    cfg = load_config()
    headers = core.make_headers(cfg)
    session = core.make_session()
    state = load_state()
    cands = load_candidates(state)
    t0 = time.time()
    done: list[dict] = []
    if cands:
        with ThreadPoolExecutor(max_workers=4) as pool:
            futs = [pool.submit(process_one, session, headers, aid, cand, dry_run) for aid, cand in cands.items()]
            for fut in futs:
                try:
                    done.append(fut.result())
                except Exception as exc:
                    done.append({"result": "err", "msg": str(exc)[:120]})
    # 记账
    for r in done:
        aid = r.get("actId")
        if not aid:
            continue
        if r["result"] in ("closed", "closed_unverified"):
            link = ensure_short_link(headers, aid)
            rec = {**r, "closedAt": now_str()}
            if link:
                rec["link"] = link
            state["closed"][aid] = rec
            append_log({"at": now_str(), "dryRun": dry_run, **r})
        # 其余结果（没过复核/已不在售/查询失败）不入账，下一轮还会再看
        elif r["result"] == "would_close" and dry_run:
            append_log({"at": now_str(), "dryRun": True, **r})
    save_state(state)
    summary: dict[str, int] = {}
    for r in done:
        summary[r["result"]] = summary.get(r["result"], 0) + 1
    print(f"[{now_str()}] candidates={len(cands)} 用时{time.time()-t0:.0f}s 结果={summary} dryRun={dry_run}")
    for r in sorted(done, key=lambda x: x.get("real") or 0):
        if r["result"] in ("closed", "closed_unverified", "would_close", "close_fail", "stats_fail", "detail_fail"):
            print("  ", r["result"], r.get("actId"), f"real={r.get('real')}元 rate={r.get('ratePct')}%", (r.get("actName") or "")[:30], r.get("msg", ""))
    return {"candidates": len(cands), "summary": summary, "rows": done}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="只看不动手")
    ap.add_argument("--backfill-links", action="store_true", help="只给历史已关闭记录补短链，不巡检")
    args = ap.parse_args()
    if args.backfill_links:
        backfill_links(core.make_headers(load_config()))
        return 0
    try:
        res = run(dry_run=args.dry_run)
    except Exception as exc:
        print(f"[error] {exc}", file=sys.stderr)
        return 1
    return 0 if "close_fail" not in res["summary"] and "detail_fail" not in res["summary"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
