#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""企业微信群机器人 webhook 推送脚手架。

配置（data/ 已被 .gitignore 忽略，webhook 地址不要提交到仓库）：
    data/wecom_bot.json
    {"webhook": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=..."}
    也可以用环境变量 QJL_WECOM_WEBHOOK 覆盖。

发送格式（群机器人文档 https://developer.work.weixin.qq.com/document/path/99110）：
    统一用 msgtype="markdown"（最长 4096 字节 UTF-8），两类固定模板：
    1) 已被停掉的团  build_closed_message()
    2) 高退款率链接  build_high_refund_message()

用法：
    /opt/homebrew/bin/python3 wecom_bot.py --preview         # 打印示例格式，不发
    /opt/homebrew/bin/python3 wecom_bot.py --send-preview    # 发一条格式预览（示例数据）
    /opt/homebrew/bin/python3 wecom_bot.py --send-closed     # 发已停掉的团（默认今天）
    /opt/homebrew/bin/python3 wecom_bot.py --send-refund     # 发高退款率名单
    /opt/homebrew/bin/python3 wecom_bot.py --send-all        # 两类都发
    加 --all-days 让 --send-closed 发全部历史已停团（默认只发当天）。

数据源：
    已停掉的团    data/close_zero_state.json  ->  closed[actId]
    高退款率链接  data/high_refund_report.json（refund_scan.py 生成）
"""
import argparse
import json
import os
import sys
from datetime import datetime
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
CFG_PATH = DATA / "wecom_bot.json"
CLOSE_STATE = DATA / "close_zero_state.json"
REFUND_REPORT = DATA / "high_refund_report.json"
SEND_LOG = DATA / "wecom_bot_log.jsonl"

MARKDOWN_BYTE_LIMIT = 4096
MESSAGE_BYTE_BUDGET = 4000      # 留余量，避免贴着上限被截
MAX_CLOSED_ROWS = 12            # 正文最多展示条数，剩余条数用一行说明
MAX_REFUND_ROWS = 15

TYPE_LABEL = {150: "帮卖（150）", 160: "子团（160）", 20: "跟团（20）"}

# ── 示例数据（--preview / --send-preview 用）────────────────────────────────
SAMPLE_CLOSED = [{
    "actId": "2611060001835646", "actName": "天然雨露洗衣液 2L 装",
    "activityType": 150, "gmv": 59.0, "refund": 0.0, "income": 0.0,
    "pureIncome": -0.35, "real": -0.35, "ratePct": -0.6, "closedAt": "2026-12-20 19:33:05",
    "link": "#小程序://群接龙/SampleLink01",
}]
SAMPLE_REFUND = {
    "at": "2026-12-20 21:00:05", "cacheUpdatedAt": "2026-12-20 20:30:00",
    "rateThreshold": 0.2, "minGmv": 500.0, "minOrders": 5, "count": 1,
    "rows": [{
        "actId": "2611281472025793", "owner": "汤团", "supplier": "示例供货商",
        "gmv": 1280.0, "refund": 420.0, "refundRate": 32.8,
        "orderNum": 18, "name": "示例商品·冬季加绒卫衣",
    }],
}


# ── 配置与发送 ─────────────────────────────────────────────────────────────
def load_webhook() -> str:
    env = os.environ.get("QJL_WECOM_WEBHOOK", "").strip()
    if env:
        return env
    if not CFG_PATH.exists():
        raise SystemExit(
            "缺少 data/wecom_bot.json，内容示例：\n"
            '  {"webhook": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=..."}'
        )
    cfg = json.loads(CFG_PATH.read_text(encoding="utf-8"))
    url = (cfg.get("webhook") or "").strip()
    if not url.startswith("https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key="):
        raise SystemExit("data/wecom_bot.json 里的 webhook 格式不对")
    return url


def mask_webhook(url: str) -> str:
    key = url.rsplit("key=", 1)[-1]
    return url.split("key=")[0] + "key=" + key[:6] + "..." + (key[-4:] if len(key) > 6 else "")


def make_session() -> requests.Session:
    s = requests.Session()
    s.trust_env = False          # 不走系统代理，企微直连（同 wecom_groups.py）
    return s


def send_markdown(content: str, webhook: str | None = None, kind: str = "markdown") -> dict:
    """发送 markdown 消息；返回接口响应（errcode=0 为成功），并写发送流水。"""
    url = webhook or load_webhook()
    content = _clip_utf8(content, MESSAGE_BYTE_BUDGET)
    payload = {"msgtype": "markdown", "markdown": {"content": content}}
    t0 = time_now()
    rec = {"at": t0, "kind": kind, "bytes": len(content.encode("utf-8")),
           "title": content.splitlines()[0][:60] if content else ""}
    try:
        r = make_session().post(url, json=payload, timeout=15)
        r.raise_for_status()
        d = r.json()
        rec.update({"ok": d.get("errcode") == 0, "errcode": d.get("errcode"), "errmsg": d.get("errmsg")})
        _append_log(rec)
    except Exception as exc:
        rec.update({"ok": False, "errmsg": str(exc)[:160]})
        _append_log(rec)
        raise
    if d.get("errcode") != 0:
        raise RuntimeError(f"企业微信返回错误 errcode={d.get('errcode')} errmsg={d.get('errmsg')}")
    return d


def send_text(content: str, webhook: str | None = None, kind: str = "text") -> dict:
    """备用：纯文本消息（上限 2048 字节）。"""
    url = webhook or load_webhook()
    content = _clip_utf8(content, 2000)
    r = make_session().post(url, json={"msgtype": "text", "text": {"content": content}}, timeout=15)
    r.raise_for_status()
    d = r.json()
    _append_log({"at": time_now(), "kind": kind, "bytes": len(content.encode("utf-8")),
                 "ok": d.get("errcode") == 0, "errcode": d.get("errcode"), "errmsg": d.get("errmsg")})
    if d.get("errcode") != 0:
        raise RuntimeError(f"企业微信返回错误 errcode={d.get('errcode')} errmsg={d.get('errmsg')}")
    return d


def time_now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _append_log(rec: dict) -> None:
    try:
        DATA.mkdir(parents=True, exist_ok=True)
        with open(SEND_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _clip_utf8(text: str, limit: int) -> str:
    """按 UTF-8 字节数截断，尽量保留整行。"""
    if len(text.encode("utf-8")) <= limit:
        return text
    tail = "\n…（内容过长，已截断）"
    budget = limit - len(tail.encode("utf-8"))
    lines, used = [], 0
    for line in text.splitlines():
        b = len(line.encode("utf-8")) + 1
        if used + b > budget:
            break
        lines.append(line)
        used += b
    return "\n".join(lines).rstrip() + tail


def _money(v) -> str:
    try:
        return f"{float(v):,.2f}"
    except (TypeError, ValueError):
        return str(v)


def _money_exact(v) -> str:
    try:
        return f"{float(v):,.2f}"
    except (TypeError, ValueError):
        return str(v)


def _safe(s, fallback="—") -> str:
    s = str(s or "").replace("\n", " ").strip()
    return s or fallback


NAME_MAX = 18


def _short(s, n: int = NAME_MAX, fallback: str = "（未命名）") -> str:
    """商品/团标题截断到 n 个字，避免长标题把消息撑爆 4096 字节。"""
    t = _safe(s, fallback)
    return t if len(t) <= n else t[: n - 1] + "…"


# ── 消息模板 ───────────────────────────────────────────────────────────────
def build_closed_message(rows: list[dict], at: str | None = None,
                         title: str = "汤团 · 已被停掉的团") -> str:
    """模板一：已被停掉的团（close_zero_profit 关停的平台纯收入 ≤ 0 的链接）。

    rows 字段：actId, actName, activityType, gmv, refund, income, pureIncome, ratePct, closedAt
    """
    at = at or time_now()
    rows = list(rows or [])
    n = len(rows)
    out = [f"## {title}（{n} 条）",
           f"> 平台纯收入 ≤ 0 的在售链接已自动结束接龙 · 汇总时间 {at}"]
    if n == 0:
        out.append("> 本轮没有需要停掉的团。")
        return "\n".join(out)
    for i, r in enumerate(rows[:MAX_CLOSED_ROWS], 1):
        name = _short(r.get("actName"), fallback="（未命名团）")
        tlabel = TYPE_LABEL.get(r.get("activityType"), f"类型 {r.get('activityType') or '—'}")
        out.append(f"\n**{i}. {name}**")
        out.append(f"> 活动 `{r.get('actId')}` · {tlabel} · 成交 {_money(r.get('gmv'))} 元 / 退款 {_money(r.get('refund'))} 元")
        rate = r.get("ratePct")
        rate_txt = f"{rate}%" if rate is not None else "—"
        profit = r.get("pureIncome")
        if profit is None:
            profit = r.get("real")
        out.append(f"> 平台纯收入 <font color=\"warning\">{_money_exact(profit)} 元</font>（{rate_txt}）· 停团 {_safe(r.get('closedAt'))}")
        link = _safe(r.get("link"), "")
        if link:
            # 企微 markdown 只认 [文字](url) 语法；实测 B 写法（短链放链接位）点得开
            out.append(f"> [打开小程序]({link})")
    if n > MAX_CLOSED_ROWS:
        out.append(f"\n> 其余 {n - MAX_CLOSED_ROWS} 条未展开（完整名单见 data/close_zero_state.json）")
    return "\n".join(out)


def build_high_refund_message(report: dict, title: str = "汤团 · 高退款率提醒") -> str:
    """模板二：高退款率链接（refund_scan.py 的 data/high_refund_report.json）。

    report 字段：at, cacheUpdatedAt, rateThreshold(0-1), minGmv, minOrders, count, rows[]
    rows 字段：actId, owner, supplier, gmv, refund, refundRate(百分数), orderNum, name
    """
    report = report or {}
    rows = list(report.get("rows") or [])
    n = report.get("count", len(rows))
    rate = report.get("rateThreshold", 0.2)
    try:
        rate_pct = f"{float(rate) * 100:g}%"
    except (TypeError, ValueError):
        rate_pct = "—"
    out = [f"## {title}（{n} 条）",
           f"> 近 7 天 · 退款率 ≥ {rate_pct} · 成交 ≥ {_money(report.get('minGmv', 500))} 元 · 单数 ≥ {report.get('minOrders', 5)} · 数据截至 {_safe(report.get('cacheUpdatedAt'))}"]
    if n == 0 or not rows:
        out.append("> 本轮没有命中高退款率的链接。")
        return "\n".join(out)
    for i, r in enumerate(rows[:MAX_REFUND_ROWS], 1):
        name = _short(r.get("name"), fallback="（未命名商品）")
        out.append(f"\n**{i}. {name}**")
        out.append(f"> 活动 `{r.get('actId')}` · {_safe(r.get('owner'))} · 供货商 {_safe(r.get('supplier'))}")
        out.append(f"> 成交 {_money(r.get('gmv'))} 元 · 退款 {_money(r.get('refund'))} 元 · 退款率 <font color=\"warning\">{_safe(r.get('refundRate'))}%</font> · {r.get('orderNum', '—')} 单")
    if n > MAX_REFUND_ROWS:
        out.append(f"\n> 其余 {n - MAX_REFUND_ROWS} 条未展开（完整名单见 data/high_refund_report.json）")
    return "\n".join(out)


# ── 数据读取（基层调用）────────────────────────────────────────────────────
def load_closed_rows(today_only: bool = True) -> list[dict]:
    """从 data/close_zero_state.json 取已停掉的团；默认只取今天停的。"""
    if not CLOSE_STATE.exists():
        return []
    blob = json.loads(CLOSE_STATE.read_text(encoding="utf-8"))
    rows = list((blob.get("closed") or {}).values())
    if today_only:
        today = datetime.now().strftime("%Y-%m-%d")
        rows = [r for r in rows if str(r.get("closedAt", "")).startswith(today)]
    rows.sort(key=lambda r: str(r.get("closedAt", "")), reverse=True)
    return rows


def load_refund_report() -> dict:
    if not REFUND_REPORT.exists():
        return {"count": 0, "rows": [], "at": None}
    return json.loads(REFUND_REPORT.read_text(encoding="utf-8"))


def notify_closed(rows: list[dict], webhook: str | None = None,
                  at: str | None = None) -> dict | None:
    """给流程调用的薄封装：有团才发，返回接口响应；没有则返回 None。"""
    if not rows:
        return None
    return send_markdown(build_closed_message(rows, at=at), webhook=webhook, kind="closed")


def notify_high_refund(report: dict, webhook: str | None = None) -> dict | None:
    """给流程调用的薄封装：有命中才发。"""
    if not (report or {}).get("rows"):
        return None
    return send_markdown(build_high_refund_message(report), webhook=webhook, kind="high_refund")


def preview_messages() -> tuple[str, str]:
    closed = build_closed_message(SAMPLE_CLOSED, at=time_now(),
                                  title="汤团 · 已被停掉的团【格式预览·示例】")
    refund = build_high_refund_message(SAMPLE_REFUND,
                                       title="汤团 · 高退款率提醒【格式预览·示例】")
    return closed, refund


def main() -> int:
    ap = argparse.ArgumentParser(description="企业微信群机器人推送（已停掉的团 / 高退款率）")
    ap.add_argument("--preview", action="store_true", help="只打印两条示例消息，不发送（默认）")
    ap.add_argument("--send-preview", action="store_true", help="发送示例格式预览到群")
    ap.add_argument("--send-closed", action="store_true", help="发送已停掉的团")
    ap.add_argument("--send-refund", action="store_true", help="发送高退款率名单")
    ap.add_argument("--send-all", action="store_true", help="两类都发")
    ap.add_argument("--all-days", action="store_true", help="--send-closed 时发全部历史（默认只发当天）")
    a = ap.parse_args()

    closed_msg, refund_msg = preview_messages()
    if a.preview or not any([a.send_preview, a.send_closed, a.send_refund, a.send_all]):
        print("===== 模板一：已被停掉的团 =====")
        print(closed_msg)
        print("\n===== 模板二：高退款率 ======")
        print(refund_msg)
        return 0

    if a.send_preview:
        try:
            send_markdown(closed_msg, kind="preview_closed")
            send_markdown(refund_msg, kind="preview_refund")
            print("已发送 2 条格式预览到企业微信群")
        except Exception as exc:
            print(f"[error] 发送失败: {exc}", file=sys.stderr)
            return 1
        return 0

    if a.send_closed or a.send_all:
        rows = load_closed_rows(today_only=not a.all_days)
        if not rows:
            print("[skip] 没有已停掉的团（当天）—— 不发送")
        else:
            try:
                send_markdown(build_closed_message(rows), kind="closed")
                print(f"已发送已停掉的团 {len(rows)} 条")
            except Exception as exc:
                print(f"[error] 发送已停掉的团失败: {exc}", file=sys.stderr)
                return 1

    if a.send_refund or a.send_all:
        report = load_refund_report()
        if not report.get("rows"):
            print("[skip] 没有高退款率名单，或 data/high_refund_report.json 不存在 —— 不发送")
        else:
            try:
                send_markdown(build_high_refund_message(report), kind="high_refund")
                print(f"已发送高退款率名单 {report.get('count', len(report['rows']))} 条")
            except Exception as exc:
                print(f"[error] 发送高退款率名单失败: {exc}", file=sys.stderr)
                return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
