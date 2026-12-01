"""首次帮卖新团长自动/批量发送当期最新合集（汤团 & 汤团2 分号对应）。"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import core

TZ_CN = timezone(timedelta(hours=8))
ROOT = Path(__file__).parent
DATA_DIR = ROOT / "data"
SENT_FILE = DATA_DIR / "welcome_sent.json"
STATE_FILE = DATA_DIR / "welcome_state.json"
SHORT_CACHE_FILE = DATA_DIR / "short_link_cache.json"

ACCOUNTS = [
    {"key": "tang", "name": "汤团", "gh_id": "PspU4o9_bsxkBH0_6c6cef00"},
    {"key": "tang2", "name": "汤团2", "gh_id": "PsHHJN8_bsMtSbS_b09f0984"},
]

DEFAULT_TEMPLATE = (
    "欢迎加入【{account_name}】帮卖！🎉\n"
    "为您送上今日当前时段最新精选合集，点开即可一键跟团👇\n\n"
    "【{collection_title}】{collection_link}\n\n"
    "有任何选品或售后问题随时发消息联系我～"
)

_send_lock = threading.Lock()
_bg_thread: threading.Thread | None = None
_bg_stop = threading.Event()


def _load_json(path: Path, default: Any) -> Any:
    try:
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        pass
    return default


def _save_json(path: Path, data: Any) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def current_slot_info(now: datetime | None = None) -> dict:
    """根据当前北京时间判断所属时段（早间 / 午间 / 日间集市）。"""
    now = now or datetime.now(TZ_CN)
    hm = now.hour * 60 + now.minute
    if 5 * 60 + 45 <= hm < 12 * 60 + 15:
        return {"slot": "morning", "label": "早间主推/热点", "keywords": ["昨日热点", "主推榜"]}
    if 12 * 60 + 15 <= hm < 18 * 60 + 45:
        return {"slot": "noon", "label": "午间好物", "keywords": ["午间好物", "午间好品"]}
    return {"slot": "daily", "label": "日间集市", "keywords": ["日间集市"]}


def _get_collection_short_link(session, headers, gh_id: str, cid: int | str, title: str) -> str:
    cache = _load_json(SHORT_CACHE_FILE, {})
    ckey = f"coll:{cid}"
    if cache.get(ckey):
        return cache[ckey]

    page_url = f"pro/pages/homepage/group-homepage/group-homepage?groupId={gh_id}&actCollectionId={cid}"
    try:
        r = session.post(
            f"{core.BASE_URL}/wxa-link/pc/gen_short_link",
            headers=headers,
            json={
                "pageTitle": title[:30],
                "pageUrl": page_url,
                "appId": "wx059cd327295ab444",
                "isPermanent": True,
            },
            timeout=10,
        ).json()
        d = r.get("data") or {}
        if d.get("link") and not d.get("errCode"):
            cache[ckey] = d["link"]
            _save_json(SHORT_CACHE_FILE, cache)
            return d["link"]
    except Exception:
        pass
    return page_url


def get_latest_slot_collection(session, headers, gh_id: str) -> dict | None:
    """获取指定账号当天当前时段的最新合集（若本时段尚未建，回退至当天或最近一条合集）。"""
    r = session.post(
        f"{core.BASE_URL}/ghome-feed/act_collection/act_collection_list",
        headers=headers,
        json={"ghId": gh_id, "page": 1, "pageSize": 10},
        timeout=10,
    ).json()
    if r.get("code") != 200:
        return None
    lst = (r.get("data") or {}).get("list") or []
    if not lst:
        return None

    now_cn = datetime.now(TZ_CN)
    today_prefix = f"{now_cn.month}.{now_cn.day}"
    today_date = now_cn.date()
    slot_info = current_slot_info(now_cn)

    def _is_today(item: dict) -> bool:
        title = (item.get("title") or "").strip()
        if title.startswith(today_prefix):
            return True
        ct = item.get("createTime") or 0
        if ct:
            dt = datetime.fromtimestamp(ct / 1000.0, tz=TZ_CN).date()
            return dt == today_date
        return False

    today_items = [x for x in lst if _is_today(x)]
    picked = None
    # 1. 优先匹配今天 + 当前时段关键字
    for kw in slot_info["keywords"]:
        for x in today_items:
            if kw in (x.get("title") or ""):
                picked = x
                break
        if picked:
            break
    # 2. 次选今天最新一条
    if not picked and today_items:
        picked = today_items[0]
    # 3. 兜底取最近一条
    if not picked:
        picked = lst[0]

    cid = picked.get("actCollectionId")
    title = picked.get("title") or ""
    ct_ms = picked.get("createTime") or 0
    ct_str = datetime.fromtimestamp(ct_ms / 1000.0, tz=TZ_CN).strftime("%Y-%m-%d %H:%M") if ct_ms else ""
    link = _get_collection_short_link(session, headers, gh_id, cid, title)
    return {
        "actCollectionId": cid,
        "title": title,
        "createTime": ct_str,
        "isToday": _is_today(picked),
        "slotLabel": slot_info["label"],
        "link": link,
        "actCount": len(picked.get("actIdList") or []),
    }


def find_new_leaders(
    session,
    headers,
    gh_id: str,
    days: int = 3,
    only_helped: bool = True,
    max_pages: int = 3,
) -> list[dict]:
    """查询近期建联且未发过合集欢迎语的新团长（默认筛选已有首次帮卖动作的新团长）。"""
    sent_map = _load_json(SENT_FILE, {})
    now_ms = datetime.now(TZ_CN).timestamp() * 1000.0
    cutoff_ms = now_ms - max(1, days) * 86400 * 1000.0

    candidates: list[dict] = []
    for pg in range(1, max_pages + 1):
        r = session.post(
            f"{core.BASE_URL}/ghome-relation/help_sale/query_help_sale_gh_list_ghome",
            headers=headers,
            json={
                "ghId": gh_id,
                "ghNameKeyword": "",
                "pageSize": 50,
                "saleType": 0,
                "sort": 20,  # 按建联时间倒序
                "amountFrom": 0,
                "hasRelation": True,
                "page": pg,
                "type": 0,
            },
            timeout=10,
        ).json()
        if r.get("code") != 200:
            break
        batch = (r.get("data") or {}).get("entityList") or []
        if not batch:
            break

        stop_paging = False
        for item in batch:
            cr_ms = item.get("createRelationTime") or 0
            if cr_ms and cr_ms < cutoff_ms:
                stop_paging = True
                continue
            target_gh = item.get("ghId") or ""
            if not target_gh or item.get("rejectStatus"):
                continue

            help_ms = item.get("latestHelpSaleTime") or 0
            if only_helped and not help_ms and not (item.get("saleGroupLastEvent") or "").strip():
                continue

            sent_key = f"{gh_id}:{target_gh}"
            already_sent = sent_key in sent_map
            cr_str = datetime.fromtimestamp(cr_ms / 1000.0, tz=TZ_CN).strftime("%Y-%m-%d %H:%M") if cr_ms else ""
            help_str = datetime.fromtimestamp(help_ms / 1000.0, tz=TZ_CN).strftime("%Y-%m-%d %H:%M") if help_ms else ""

            candidates.append({
                "ghId": target_gh,
                "ghName": item.get("ghName") or "未命名团长",
                "createRelationTime": cr_str,
                "latestHelpSaleTime": help_str,
                "hasHelped": bool(help_ms or (item.get("saleGroupLastEvent") or "").strip()),
                "lastEvent": (item.get("saleGroupLastEvent") or "")[:60],
                "orderCount": item.get("orderCount") or 0,
                "lastImTime": item.get("lastImTime") or 0,
                "alreadySent": already_sent,
                "sentRecord": sent_map.get(sent_key),
            })
        if stop_paging or len(batch) < 50:
            break

    return candidates


def send_im_text(session, headers, from_gh: str, to_gh: str, uid: str, text: str) -> dict:
    """通过群接龙 OpenIM 接口发送文本/小程序链接消息。"""
    cid = uuid.uuid4().hex
    now_ms = int(time.time() * 1000)
    inner_msg = {
        "clientMessageId": cid,
        "type": 1,
        "content": {
            "resource": text,
            "type": 1,
            "workerNo": str(uid),
            "workerName": "群接龙助手",
            "clientMessageId": cid,
            "version": "6.3.04",
            "workerId": str(uid),
        },
        "fromId": f"g_{from_gh}",
        "toId": f"g_{to_gh}",
        "time": now_ms,
        "version": "6.3.04",
    }
    payload = {
        "timelineType": 10,
        "toAccount": f"g_{to_gh}",
        "timelineMessageType": 10,
        "fromAccount": f"g_{from_gh}",
        "message": json.dumps(inner_msg, ensure_ascii=False),
        "clientMessageId": cid,
        "simpleLastMsg": text,
    }
    r = session.post(
        f"{core.BASE_URL}/tech-messages-open-im/api/open_im/msg/send_message",
        headers=headers,
        json=payload,
        timeout=12,
    ).json()
    return r


def preview_targets(cfg: dict, days: int = 3, only_helped: bool = True) -> dict:
    """预览汤团 & 汤团2 的当前时段最新合集与待触达新团长列表。"""
    if not cfg.get("auth_token"):
        return {"ok": False, "msg": "请先在配置中填写 auth_token"}

    session = core.make_session()
    headers = core.make_headers(cfg)
    state = _load_json(STATE_FILE, {"auto_enabled": False, "days": days, "only_helped": only_helped, "template": DEFAULT_TEMPLATE})

    accounts_out = []
    for acc in ACCOUNTS:
        coll = get_latest_slot_collection(session, headers, acc["gh_id"])
        leaders = find_new_leaders(session, headers, acc["gh_id"], days=days, only_helped=only_helped)
        pending = [x for x in leaders if not x["alreadySent"]]
        accounts_out.append({
            "key": acc["key"],
            "name": acc["name"],
            "gh_id": acc["gh_id"],
            "collection": coll,
            "leaders": leaders,
            "pending_count": len(pending),
            "total_count": len(leaders),
        })

    sent_map = _load_json(SENT_FILE, {})
    history = sorted(sent_map.values(), key=lambda x: x.get("sentAt", ""), reverse=True)[:50]
    return {
        "ok": True,
        "slot": current_slot_info(),
        "state": state,
        "accounts": accounts_out,
        "history": history,
    }


def run_welcome_batch(
    cfg: dict,
    targets: list[dict] | None = None,
    days: int = 3,
    only_helped: bool = True,
    template: str = "",
    dry_run: bool = False,
) -> dict:
    """向新团长发送对应账号（汤团/汤团2）当天当前时段的最新合集。"""
    if not cfg.get("auth_token"):
        return {"ok": False, "msg": "请先在配置中填写 auth_token"}

    session = core.make_session()
    headers = core.make_headers(cfg)
    uid = str(cfg.get("uid") or "")
    tpl = (template or "").strip() or DEFAULT_TEMPLATE

    with _send_lock:
        sent_map = _load_json(SENT_FILE, {})
        coll_map = {}
        for acc in ACCOUNTS:
            coll_map[acc["gh_id"]] = get_latest_slot_collection(session, headers, acc["gh_id"])

        send_queue: list[dict] = []
        if targets is not None:
            # targets: [{"account_gh_id": ..., "account_name": ..., "leader_gh_id": ..., "leader_name": ...}]
            for t in targets:
                send_queue.append(t)
        else:
            for acc in ACCOUNTS:
                leaders = find_new_leaders(session, headers, acc["gh_id"], days=days, only_helped=only_helped)
                for l in leaders:
                    if not l["alreadySent"]:
                        send_queue.append({
                            "account_gh_id": acc["gh_id"],
                            "account_name": acc["name"],
                            "leader_gh_id": l["ghId"],
                            "leader_name": l["ghName"],
                        })

        results = []
        sent_ok = 0
        for item in send_queue:
            from_gh = item["account_gh_id"]
            acc_name = item["account_name"]
            to_gh = item["leader_gh_id"]
            to_name = item["leader_name"]
            sent_key = f"{from_gh}:{to_gh}"
            if sent_key in sent_map:
                results.append({"leader": to_name, "account": acc_name, "status": "skipped", "msg": "已发送过"})
                continue

            coll = coll_map.get(from_gh)
            if not coll or not coll.get("link"):
                results.append({"leader": to_name, "account": acc_name, "status": "error", "msg": "未找到当天合集"})
                continue

            text = tpl.format(
                account_name=acc_name,
                collection_title=coll["title"],
                collection_link=coll["link"],
                leader_name=to_name,
            )

            if dry_run:
                results.append({
                    "leader": to_name,
                    "account": acc_name,
                    "status": "dry_run",
                    "collection": coll["title"],
                    "preview": text,
                })
                continue

            try:
                r = send_im_text(session, headers, from_gh, to_gh, uid, text)
                if r.get("code") == 200 and r.get("data") is True:
                    sent_map[sent_key] = {
                        "accountName": acc_name,
                        "accountGhId": from_gh,
                        "leaderName": to_name,
                        "leaderGhId": to_gh,
                        "collectionId": coll["actCollectionId"],
                        "collectionTitle": coll["title"],
                        "collectionLink": coll["link"],
                        "sentAt": datetime.now(TZ_CN).strftime("%Y-%m-%d %H:%M:%S"),
                    }
                    _save_json(SENT_FILE, sent_map)
                    sent_ok += 1
                    results.append({"leader": to_name, "account": acc_name, "status": "sent", "collection": coll["title"]})
                else:
                    results.append({"leader": to_name, "account": acc_name, "status": "error", "msg": r.get("msg") or str(r)})
            except Exception as exc:
                results.append({"leader": to_name, "account": acc_name, "status": "error", "msg": str(exc)})
            time.sleep(1.5)

        return {
            "ok": True,
            "dry_run": dry_run,
            "total": len(send_queue),
            "sent_ok": sent_ok,
            "results": results,
        }


def get_state() -> dict:
    return _load_json(STATE_FILE, {"auto_enabled": False, "days": 3, "only_helped": True, "template": DEFAULT_TEMPLATE})


def update_state(patch: dict) -> dict:
    st = get_state()
    st.update(patch)
    _save_json(STATE_FILE, st)
    return st


def start_background_loop(load_config_fn):
    global _bg_thread
    if _bg_thread and _bg_thread.is_alive():
        return

    def _loop():
        while not _bg_stop.is_set():
            try:
                st = get_state()
                if st.get("auto_enabled"):
                    cfg = load_config_fn()
                    if cfg.get("auth_token"):
                        run_welcome_batch(
                            cfg,
                            days=int(st.get("days", 3)),
                            only_helped=bool(st.get("only_helped", True)),
                            template=st.get("template", DEFAULT_TEMPLATE),
                            dry_run=False,
                        )
            except Exception:
                pass
            _bg_stop.wait(600)

    _bg_thread = threading.Thread(target=_loop, daemon=True)
    _bg_thread.start()
