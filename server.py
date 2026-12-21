"""群接龙开团助手 - Web 服务"""

import asyncio
import json
import os
import queue
import secrets
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Optional
from urllib.parse import quote

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel

import analytics_service
import core
import open_profit
import welcome_sender
try:
    from weekly800 import BASE_RECHECK_DAYS as _BASE_RECHECK_DAYS
except Exception:      # 出表脚本缺依赖时别把服务挡在启动前
    _BASE_RECHECK_DAYS = 14

DATA_DIR = Path(__file__).parent / "data"


# 已存在就别调 mkdir：某些沙箱/包装环境（如 WorkBuddy 的 sitecustomize shim）
# 会拦截 mkdir 且不认 exist_ok=True，直接抛 FileExistsError 把请求打成 500。
def _ensure_dir(p):
    try:
        if not Path(p).is_dir():
            Path(p).mkdir()
    except FileExistsError:
        pass
    return Path(p)


if not DATA_DIR.is_dir():
    DATA_DIR.mkdir(parents=True, exist_ok=True)

CONFIG_FILE = DATA_DIR / "config.json"
ACTIVITIES_FILE = DATA_DIR / "activities.json"
LOG_FILE = DATA_DIR / "open_log.json"

app = FastAPI()

_fetch_lock = threading.Lock()
_open_lock = threading.Lock()

ACCESS_COOKIE = "qjl_key"


def load_config() -> dict:
    if CONFIG_FILE.exists():
        return json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    return {"auth_token": "", "gh_id": "", "uid": ""}


def access_key() -> str:
    return (load_config().get("access_key") or "").strip()


def strict_access_key() -> bool:
    """严格模式：设了 access_key 就**一律**要求密钥（连本机也不放行）。

    为什么需要：把后端挂上隧道后，请求是从本机 127.0.0.1 转进来的，
    而反代/隧道**可能把 Host 改写回 127.0.0.1**（Go 的 httputil 反代默认就会），
    那样「本机免密钥」的白名单就可能被穿透。挂隧道时务必打开本开关。
    """
    return bool(load_config().get("strict_access_key"))


# 反向代理/隧道会带上的来源头。走隧道时「对端」也是 127.0.0.1，
# 所以光看 IP 分不出本机还是外部，必须靠这些头来区分。
_PROXY_HDRS = ("x-forwarded-for", "x-forwarded-host", "x-real-ip", "cf-connecting-ip")
_LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")


def _hostname(value: str) -> str:
    v = (value or "").strip()
    if not v:
        return ""
    if v.startswith("["):                      # [::1]:8765
        return v[1:v.index("]")].lower() if "]" in v else v.lower()
    return v.split(":")[0].lower()


def is_local_request(request: Request) -> bool:
    """是不是「本机直连」—— 只有本机才享受免密钥。

    四个条件全满足才算（**从严**，宁可让本机多带一次密钥）：
      ① 对端是回环地址；
      ② 没有任何代理头（有就说明是隧道/反代转发来的）；
      ③ Host 是回环主机名（本地页面访问必然是 127.0.0.1/localhost）；
      ④ 没有跨站 Origin —— 浏览器发起的跨域请求一定带 Origin，
         而本机自己的页面要么不带、要么 Origin 就是 127.0.0.1。

    注意 ③ 不能单独依赖：部分反代会把 Host 改写成上游地址，
    所以挂隧道时还要开 `strict_access_key`（见上）。
    """
    host = (request.client.host if request.client else "") or ""
    if host not in _LOOPBACK_HOSTS:
        return False
    if any(request.headers.get(h) for h in _PROXY_HDRS):
        return False
    if _hostname(request.headers.get("host") or "") not in _LOOPBACK_HOSTS:
        return False
    origin = request.headers.get("origin")
    if origin and _hostname(origin.split("//")[-1]) not in _LOOPBACK_HOSTS:
        return False
    return True


@app.middleware("http")
async def access_gate(request: Request, call_next):
    """访问密钥闸门。

    为什么需要：这个服务**能真的开团**，还能改写账号凭证（`POST /api/config`）。
    一旦挂到内网或公网，谁打开页面谁就能用你的账号做事。
    所以只要 config 里设了 `access_key`，**非本机**的请求都必须带密钥。

    · 本机直连（回环对端 + 无代理头 + 回环 Host + 非跨站 Origin）→ 免密钥，
      本地预览面板和书签照旧能用；
    · 其它来源（局域网 IP、隧道转发、挂在 Vercel 上的前端）→ 必须带密钥；
    · `strict_access_key=true` 时连本机也要密钥（挂隧道时建议打开，见函数注释）。

    三种带法任选：cookie / `?k=密钥` / 请求头 `X-Access-Key`。
    跨域（前端挂 Vercel）时**必须用请求头** —— 第三方 Cookie 会被浏览器拦掉。
    带 `?k=` 访问一次后端会自动种 cookie，同源场景下之后就不用再带了。

    ⚠️ 刻意**不用 HTTP Basic**：用户是在嵌入式预览面板里操作，
    浏览器原生的用户名/密码弹窗会被静默吞掉（项目里踩过这个坑，见 MEMORY）。

    没设 access_key 时**完全不生效**（默认状态），保持本地单机使用的原样。
    """
    key = access_key()
    # CORS 预检不带自定义头，必须放行（正常由最外层的 CORS 中间件直接应答，这里是兜底）
    if request.method == "OPTIONS":
        return await call_next(request)
    if not key:
        return await call_next(request)
    if not strict_access_key() and is_local_request(request):
        return await call_next(request)
    given = (request.cookies.get(ACCESS_COOKIE)
             or request.query_params.get("k")
             or request.headers.get("X-Access-Key")
             or "")
    if given != key:
        accept = request.headers.get("accept", "")
        if "text/html" in accept or request.url.path in ("/", "/auto"):
            html = """<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>群接龙助手 · 验证密钥</title>
<style>
  body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background: #f6f8f7; display: flex; align-items: center; justify-content: center; min-height: 100vh; margin: 0; padding: 20px; box-sizing: border-box; }
  .card { background: #fff; padding: 28px 24px; border-radius: 12px; box-shadow: 0 4px 20px rgba(0,0,0,0.06); max-width: 360px; width: 100%; text-align: center; }
  h2 { margin: 0 0 8px; font-size: 19px; color: #192620; }
  p { margin: 0 0 20px; font-size: 13px; color: #64746b; line-height: 1.5; }
  input { width: 100%; padding: 12px; font-size: 15px; border: 1px solid #d2dcd5; border-radius: 8px; box-sizing: border-box; margin-bottom: 14px; outline: none; }
  input:focus { border-color: #1f6f4a; }
  button { width: 100%; padding: 12px; font-size: 15px; font-weight: 600; color: #fff; background: #1f6f4a; border: none; border-radius: 8px; cursor: pointer; }
  button:active { background: #18583a; }
</style>
</head>
<body>
<div class="card">
  <h2>🔐 访问受限</h2>
  <p>该系统需输入访问密钥方可使用。<br>请输入密钥后点击进入：</p>
  <form onsubmit="event.preventDefault(); submitKey();">
    <input id="keyInput" type="text" placeholder="请输入访问密钥 (Access Key)" autofocus />
    <button type="submit">进入系统</button>
  </form>
</div>
<script>
function submitKey() {
  const val = document.getElementById('keyInput').value.trim();
  if (!val) return;
  const url = new URL(window.location.href);
  url.searchParams.set('k', val);
  window.location.href = url.toString();
}
</script>
</body>
</html>"""
            return HTMLResponse(html, status_code=401)
        return JSONResponse(
            {"detail": "需要访问密钥。请在网址后面加上 ?k=你的密钥 再打开。"},
            status_code=401)
    resp = await call_next(request)
    if request.query_params.get("k") == key:
        resp.set_cookie(ACCESS_COOKIE, key, max_age=180 * 24 * 3600,
                        httponly=True, samesite="lax")
    return resp


@app.get("/api/access")
async def access_status():
    """当前访问密钥状态（不返回密钥本身）"""
    k = access_key()
    return {"enabled": bool(k), "length": len(k), "strict": strict_access_key()}


class StrictReq(BaseModel):
    strict: bool = True


@app.post("/api/access/strict")
async def access_strict(req: StrictReq):
    """开关「严格模式」：开了之后连本机访问也要密钥。

    挂隧道 / 前端挂公网托管时**建议打开** —— 反代可能把 Host 改写回 127.0.0.1，
    那样「本机免密钥」的白名单就有被穿透的风险。
    """
    cfg = load_config()
    cfg["strict_access_key"] = bool(req.strict)
    save_config(cfg)
    return {"ok": True, "strict": bool(req.strict)}


@app.post("/api/access/rotate")
async def access_rotate():
    """生成 / 轮换访问密钥（旧密钥立即失效）。

    密钥没设时可直接调用（此时服务本来就谁都能访问）；
    已设密钥时会被上面的闸门拦截，必须带着旧密钥才能换。
    """
    cfg = load_config()
    cfg["access_key"] = secrets.token_urlsafe(18)
    save_config(cfg)
    return {"ok": True, "access_key": cfg["access_key"]}


@app.post("/api/access/disable")
async def access_disable():
    """关掉访问密钥（回到本地单机、无鉴权的状态）"""
    cfg = load_config()
    cfg.pop("access_key", None)
    save_config(cfg)
    return {"ok": True}


def save_config(cfg: dict):
    CONFIG_FILE.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


def load_activities() -> list:
    if ACTIVITIES_FILE.exists():
        return json.loads(ACTIVITIES_FILE.read_text(encoding="utf-8"))
    return []


def save_activities(items: list):
    ACTIVITIES_FILE.write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")


def load_log() -> list:
    if LOG_FILE.exists():
        return json.loads(LOG_FILE.read_text(encoding="utf-8"))
    return []


def append_log(entry: dict):
    log = load_log()
    log.append(entry)
    LOG_FILE.write_text(json.dumps(log, ensure_ascii=False, indent=2), encoding="utf-8")


def _goods_meta(act_ids) -> dict:
    """查这些 actId 的 goodsIds / goodsNames（先查本地 activities.json，查不到再打接口）。

    为什么要单独抽出来：写 open_log 时**必须带上 goodsIds + goodsNames**，
    5 天同款冷却是靠它们认出「同一款货被别的供应商重新上架 / 标题被改过」的。
    本地的 activities.json 可能是旧快照（没有 goodsNames 字段），所以查不到就现打一次详情。
    """
    wanted = [int(a) for a in dict.fromkeys(act_ids or [])]
    meta = {}
    by_id = {a.get("actId"): a for a in load_activities() if a.get("actId")}
    missing = []
    for aid in wanted:
        a = by_id.get(aid)
        if not a:
            missing.append(aid)
            continue
        names = a.get("goodsNames") or ([a["goodsName"]] if a.get("goodsName") else [])
        meta[aid] = {"goodsIds": a.get("goodsIds") or [], "goodsNames": names}
    if missing:
        try:
            cfg = load_config()
            details = core._fetch_details_batch(
                core.make_session(), core.make_headers(cfg), cfg["gh_id"], missing)
            for it in details:
                meta[it.get("actId")] = {
                    "goodsIds": core._item_goods_ids(it),
                    "goodsNames": core._item_names(it),
                }
        except Exception:
            pass
    return meta


def sse_stream(work_fn, *args):
    """在线程里运行 work_fn，通过队列把事件转成 SSE 流"""
    q = queue.Queue()

    def run():
        try:
            work_fn(*args, q)
        except Exception as e:
            q.put({"type": "error", "msg": str(e)})
        finally:
            q.put(None)

    threading.Thread(target=run, daemon=True).start()

    async def generator():
        while True:
            try:
                item = q.get_nowait()
            except queue.Empty:
                await asyncio.sleep(0.05)
                continue
            if item is None:
                break
            yield f"data: {json.dumps(item, ensure_ascii=False)}\n\n"

    return StreamingResponse(
        generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/", response_class=HTMLResponse)
async def index():
    html_path = Path(__file__).parent / "index.html"
    # 禁止缓存：页面里是内联 JS，浏览器拿到旧的 index.html 会跟新接口对不上，
    # 表现为「按钮点了没反应」。宁可每次都重新读盘。
    return HTMLResponse(
        html_path.read_text(encoding="utf-8"),
        headers={"Cache-Control": "no-store, no-cache, must-revalidate", "Pragma": "no-cache"},
    )


@app.get("/api/config")
async def get_config():
    cfg = load_config()
    info = core.token_info(cfg)
    # ⚠️ 密钥类字段一个都不能下发给前端（页面可能挂在 Vercel 等公网静态托管上）
    _SECRET_KEYS = ("auth_token", "access_key", "deepseek_api_key")
    return {"config": {k: v for k, v in cfg.items() if k not in _SECRET_KEYS},
            "token_preview": cfg.get("auth_token", "")[:20] + "..." if cfg.get("auth_token") else "",
            "token_info": info,
            "access_enabled": bool(cfg.get("access_key")),
            "categories": core.CATEGORY_MAP}


class ConfigUpdate(BaseModel):
    auth_token: str = ""
    gh_id: str = ""
    uid: str = ""


@app.post("/api/config")
async def update_config(body: ConfigUpdate):
    cfg = load_config()
    if body.auth_token:
        cfg["auth_token"] = body.auth_token.strip()
    if body.gh_id:
        cfg["gh_id"] = body.gh_id.strip()
    if body.uid:
        cfg["uid"] = body.uid.strip()
    save_config(cfg)
    info = core.token_info(cfg)
    return {"ok": True, "token_info": info}


# ── 剔除规则（商品名关键词 × 供应商白名单）──
# 落盘在 data/exclude_rules.json，页面刷新/换浏览器都还在。
# 规则只由前端用来「默认不勾 + 打标」，不参与服务端开团逻辑：
# 真正开哪几个由前端提交的 actIds 决定，规则没勾的压根不会传上来。
EXCLUDE_RULE_FILE = DATA_DIR / "exclude_rules.json"


def load_exclude_rules() -> list:
    try:
        if EXCLUDE_RULE_FILE.exists():
            raw = json.loads(EXCLUDE_RULE_FILE.read_text(encoding="utf-8"))
            rules = raw.get("rules", []) if isinstance(raw, dict) else raw
            return rules if isinstance(rules, list) else []
    except Exception:
        pass
    return []


def _clean_rule(raw: dict, idx: int) -> Optional[dict]:
    """洗一条规则：关键词/白名单都去空白、去重、丢空值。关键词全空的规则直接丢。"""
    def _words(v):
        out, seen = [], set()
        for x in (v if isinstance(v, list) else []):
            s = str(x or "").strip()
            if s and s.lower() not in seen:
                seen.add(s.lower())
                out.append(s)
        return out

    kws = _words(raw.get("kws"))
    if not kws:
        return None
    return {
        "id": str(raw.get("id") or f"r{idx + 1}"),
        "kws": kws[:50],
        "keepGh": _words(raw.get("keepGh"))[:50],
        "on": raw.get("on", True) is not False,
        "note": str(raw.get("note") or "").strip()[:80],
    }


@app.get("/api/exclude-rules")
async def get_exclude_rules():
    return {"rules": load_exclude_rules()}


@app.post("/api/exclude-rules")
async def save_exclude_rules(request: Request):
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="body 不是合法 JSON")
    raw_rules = body.get("rules") if isinstance(body, dict) else None
    if not isinstance(raw_rules, list):
        raise HTTPException(status_code=400, detail="需要 {\"rules\": [...]}")
    rules = []
    for i, rr in enumerate(raw_rules):
        if not isinstance(rr, dict):
            continue
        cleaned = _clean_rule(rr, i)
        if cleaned:
            rules.append(cleaned)
    payload = {"rules": rules, "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
    tmp = EXCLUDE_RULE_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(EXCLUDE_RULE_FILE)   # 原子替换，避免写一半被读到
    return {"ok": True, "rules": rules}


class FetchParams(BaseModel):
    category_ids: list[int] = []
    upstream_types: list[int] = [2, 3]
    days_range: int = 7
    dates: list[str] = []   # ["YYYY-MM-DD", ...] 按具体某几天拉取；给了就忽略 days_range
    include_followed: bool = True   # 保留「我已跟过」的活动（默认保留；设 False 可主动排除）
    keywords: list[str] = []        # 供应商名/关键词，服务端搜索，只拉匹配的活动


@app.post("/api/fetch")
async def fetch_activities(params: FetchParams):
    if not _fetch_lock.acquire(blocking=False):
        raise HTTPException(409, "正在抓取中，请稍候")

    cfg = load_config()
    if not cfg.get("auth_token"):
        _fetch_lock.release()
        raise HTTPException(400, "未配置 Token")

    cat_ids = params.category_ids or core.ALL_CATEGORY_IDS

    real_q = queue.Queue()

    def run_fetch():
        try:
            inner_q = queue.Queue()
            log_entries = load_log()

            def work():
                # 关键：不管 fetch_activities 正常结束还是抛异常，都必须给 inner_q
                # 放一个结束哨兵。否则 run_fetch 会永远阻塞在 inner_q.get()，
                # 下面的 finally 不执行 → _fetch_lock 永久泄漏，
                # 之后所有 /api/fetch 都返回 409 直到重启服务（已踩过一次）。
                try:
                    core.fetch_activities(
                        cfg, inner_q, cat_ids, params.upstream_types, params.days_range,
                        log_entries=log_entries, dates=params.dates or None,
                        include_followed=params.include_followed,
                        keywords=params.keywords or None)
                except Exception as e:
                    inner_q.put({"type": "error", "msg": f"{type(e).__name__}: {e}"})
                finally:
                    inner_q.put(None)

            threading.Thread(target=work, daemon=True).start()
            while True:
                item = inner_q.get()
                if item is None:
                    real_q.put(None)
                    break
                if item.get("type") == "done":
                    if "items" in item:
                        save_activities(item["items"])
                    real_q.put(item)
                    real_q.put(None)
                    break
                real_q.put(item)
        except Exception as e:
            real_q.put({"type": "error", "msg": str(e)})
            real_q.put(None)
        finally:
            _fetch_lock.release()

    threading.Thread(target=run_fetch, daemon=True).start()

    async def generator():
        while True:
            try:
                item = real_q.get_nowait()
            except queue.Empty:
                await asyncio.sleep(0.05)
                continue
            if item is None:
                break
            yield f"data: {json.dumps(item, ensure_ascii=False)}\n\n"

    return StreamingResponse(
        generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/api/activities")
async def get_activities():
    return {"items": load_activities()}


class OpenJobParams(BaseModel):
    act_ids: list[int] = []
    dry_run: bool = False
    delay: float = 3.0            # 两条之间的基准间隔（秒）
    jitter: float = 0.0           # 在 delay 上 ±jitter 秒随机浮动
    start_at: Optional[str] = None  # 本地时间 ISO 串（如 2026-09-17T00:00），空 = 立即开始


# ── 开团任务：服务端执行，支持定时开始、随时取消、页面重开可接回 ──

JOB_EVENT_LIMIT = 3000

_job = {
    "id": 0,
    "state": "idle",        # idle | scheduled | running | done | cancelled | failed
    "start_ts": None,       # 计划开始时间（epoch 秒）
    "remaining": None,      # 距开始还有几秒（仅 scheduled）
    "total": 0,
    "index": 0,
    "ok": 0,
    "fail": 0,
    "current": None,
    "next_wait": None,
    "dry_run": False,
    "delay": 0.0,
    "jitter": 0.0,
    "error": None,
    "created_at": None,
    "finished_at": None,
    "events": [],
}
_job_lock = threading.Lock()
_job_cancel = threading.Event()


def _now_str():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _job_update(**kw):
    with _job_lock:
        _job.update(kw)


def _job_push(kind, msg):
    with _job_lock:
        _job["events"].append({"t": datetime.now().strftime("%H:%M:%S"),
                               "kind": kind, "msg": msg})
        if len(_job["events"]) > JOB_EVENT_LIMIT:
            del _job["events"][:len(_job["events"]) - JOB_EVENT_LIMIT]


def _job_snapshot(with_events_from=None):
    with _job_lock:
        snap = {k: v for k, v in _job.items() if k != "events"}
        snap["event_count"] = len(_job["events"])
        if with_events_from is not None:
            snap["events"] = _job["events"][with_events_from:]
    return snap


def _job_thread(job_id, act_ids, dry_run, delay, jitter, start_ts):
    """等到达开始时间（可取消）→ 执行开团 → 累计事件与计数"""
    try:
        # 1) 等待到点
        while True:
            if _job_cancel.is_set() or _job["id"] != job_id:
                _job_update(state="cancelled", finished_at=_now_str(),
                            remaining=None, next_wait=None)
                _job_push("info", "已取消，未开始开团")
                return
            remaining = start_ts - time.time()
            if remaining <= 0:
                break
            _job_update(remaining=int(remaining) + 1)
            time.sleep(min(1.0, remaining))

        _job_update(state="running", remaining=None)
        _job_push("info", f"开始开团：共 {len(act_ids)} 个，"
                          f"间隔 {delay:g}s" + (f" ± {jitter:g}s" if jitter else ""))

        # 开团成功时要记进 open_log 的两项：活动里所有商品的 goodsId 与商品名。
        # goodsId 会因为「同款被别的供应商重新上架」而变，所以商品名也必须记 ——
        # 冷却判定靠它认出「不同供应商的同款」（见 core._finish_fetch）。
        # ⚠️ 曾经这里只算了 goods_by_act / names_by_act，names_by_act 从没被写进日志，
        # 结果**新开的团在日志里没有 goodsNames**，5 天冷却只剩 actId/goodsId 两种命中方式，
        # 「同款换了个供应商重新上架」就认不出来了 —— 表现为同一款反复被开。
        goods_meta = _goods_meta(act_ids)
        inner_q = queue.Queue()

        def should_stop():
            return _job_cancel.is_set() or _job["id"] != job_id

        def work():
            # 同 /api/fetch：必须保证结束哨兵一定被放入，
            # 否则 batch_open_groups 抛异常时 _job_thread 会永远阻塞在 inner_q.get()，
            # _open_lock 永久泄漏（开团按钮一直禁用 / 后续都 409）。
            try:
                core.batch_open_groups(
                    load_config, act_ids, inner_q, dry_run, delay, jitter, should_stop)
            except Exception as e:
                _job_push("err", f"任务异常：{type(e).__name__}: {e}")
                _job_update(state="failed", error=f"{type(e).__name__}: {e}",
                            finished_at=_now_str())
            finally:
                inner_q.put(None)

        threading.Thread(target=work, daemon=True).start()

        ok = fail = idx = 0
        aborted = False
        while True:
            item = inner_q.get()
            if item is None:
                break
            t = item.get("type")

            if t == "item":
                if item.get("ok") and not dry_run:
                    _meta = goods_meta.get(item["actId"]) or {}
                    append_log({
                        "time": _now_str(),
                        "actId": item["actId"],
                        "newActId": item.get("newActId"),
                        "actName": item.get("actName", ""),
                        "goodsIds": _meta.get("goodsIds") or [],
                        # 这一项是 5 天同款冷却的关键，别漏写（曾经就漏了）
                        "goodsNames": _meta.get("goodsNames") or [],
                        "status": "ok",
                    })
                elif not item.get("ok"):
                    append_log({
                        "time": _now_str(),
                        "actId": item["actId"],
                        "actName": item.get("actName", ""),
                        "status": "fail",
                        "error": item.get("error", ""),
                    })
                idx = item["index"]
                if item.get("ok"):
                    ok += 1
                else:
                    fail += 1
                _job_update(index=idx, ok=ok, fail=fail, next_wait=None,
                            current=item.get("actName") or str(item["actId"]))
                _job_push("ok" if item.get("ok") else "err",
                          f"[{idx}/{len(act_ids)}] "
                          + (f"✓ {item.get('actName')}"
                             + (" [dry]" if dry_run else f" → {item.get('newActId')}")
                             if item.get("ok")
                             else f"✗ {item.get('actName')}: {item.get('error')}"))

            elif t == "wait":
                _job_update(next_wait=item["seconds"])
                _job_push("info", f"等待 {item['seconds']:g} 秒后开下一条 …")

            elif t == "aborted":
                aborted = True

            elif t == "error":
                _job_push("err", item.get("msg", "未知错误"))

            elif t == "done":
                _job_push("ok", f"完成：✓{item.get('success', 0)}  ✗{item.get('fail', 0)}")
                break

        _job_update(state="cancelled" if aborted else "done",
                    finished_at=_now_str(), next_wait=None, current=None)
    except Exception as e:
        _job_update(state="failed", error=str(e), finished_at=_now_str())
        _job_push("err", f"任务异常: {e}")
    finally:
        _open_lock.release()


@app.post("/api/open/start")
async def open_start(params: OpenJobParams):
    if not _open_lock.acquire(blocking=False):
        raise HTTPException(409, "已有开团任务在排队或运行中，请先取消")

    cfg = load_config()
    if not cfg.get("auth_token"):
        _open_lock.release()
        raise HTTPException(400, "未配置 Token")

    act_ids = params.act_ids or [a["actId"] for a in load_activities()]
    if not act_ids:
        _open_lock.release()
        raise HTTPException(400, "没有可开团的活动")

    start_ts = time.time()
    if params.start_at:
        try:
            start_ts = datetime.fromisoformat(params.start_at.strip()).timestamp()
        except ValueError:
            _open_lock.release()
            raise HTTPException(400, "开始时间格式不正确")
        if start_ts < time.time() - 5:
            _open_lock.release()
            raise HTTPException(400, "开始时间已过，请重新选择")

    with _job_lock:
        _job["id"] += 1
        job_id = _job["id"]
        _job["events"] = []
        _job.update({
            "state": "scheduled" if params.start_at else "running",
            "start_ts": start_ts,
            "remaining": max(0, int(start_ts - time.time())) if params.start_at else None,
            "total": len(act_ids), "index": 0, "ok": 0, "fail": 0,
            "current": None, "next_wait": None, "error": None,
            "dry_run": params.dry_run,
            "delay": params.delay, "jitter": params.jitter,
            "created_at": _now_str(), "finished_at": None,
        })
    _job_cancel.clear()

    threading.Thread(
        target=_job_thread,
        args=(job_id, act_ids, params.dry_run, params.delay, params.jitter, start_ts),
        daemon=True,
    ).start()

    return _job_snapshot()


@app.post("/api/open/cancel")
async def open_cancel():
    _job_cancel.set()
    _job_push("info", "收到取消指令 …")
    return _job_snapshot()


@app.get("/api/open/status")
async def open_status(since: int = 0):
    return _job_snapshot(with_events_from=max(0, since))


@app.get("/api/log")
async def get_log():
    log = load_log()
    return {"items": list(reversed(log))}


@app.delete("/api/log")
async def clear_log():
    LOG_FILE.write_text("[]", encoding="utf-8")
    return {"ok": True}


class MarkReq(BaseModel):
    actIds: list


@app.post("/api/log/mark")
async def mark_logged(req: MarkReq):
    """手动把活动记成「我已经开过」→ 纳入 5 天同款冷却。

    为什么需要这个：本工具只能看到**帮卖广场**，看不到「你自己在群接龙里开的团」。
    实测全库里 ghId 等于自己账号的活动数是 0，广场接口也不提供自己的团列表。
    所以在工具之外开的团不会进 open_log，冷却认不出来，同一款货就会被反复开
    （用户 2026-09-23 报的「印花卷边毛圈卫衣」4 天开了 4 次就是这种情况）。

    标记一次后，同款（按 actId / goodsId / 商品名，含改名与跨供应商）5 天内都不会再进入开团范围，
    满 5 天自动恢复。
    """
    meta = _goods_meta(req.actIds)
    now = _now_str()
    marked, empty = [], []
    for aid in dict.fromkeys(int(a) for a in (req.actIds or [])):
        m = meta.get(aid) or {}
        if not (m.get("goodsIds") or m.get("goodsNames")):
            # 拿不到商品信息也记，但只能靠 actId 命中冷却，要告诉用户
            empty.append(aid)
        append_log({
            "time": now,
            "actId": aid,
            "newActId": None,
            "actName": "",
            "goodsIds": m.get("goodsIds") or [],
            "goodsNames": m.get("goodsNames") or [],
            "status": "ok",
            "manual": True,        # 不是本工具开的团，是用户手动标记的
        })
        marked.append(aid)
    return {"ok": True, "marked": marked, "weak": empty}


# ── 自动开团（常驻调度，挂在服务里，不依赖 AI 定时任务）────────────────
@app.get("/auto", response_class=HTMLResponse)
async def auto_page():
    html_path = Path(__file__).parent / "auto.html"
    return HTMLResponse(
        html_path.read_text(encoding="utf-8"),
        headers={"Cache-Control": "no-store, no-cache, must-revalidate", "Pragma": "no-cache"},
    )


@app.get("/api/auto/status")
async def auto_status():
    import auto_runner
    return auto_runner.status()


@app.get("/api/auto/day")
async def auto_day(date: str = ""):
    """某一天的开团清单（页面点日期看明细用）。"""
    import auto_runner
    return auto_runner.day_items(date)


class AutoToggle(BaseModel):
    enabled: bool


@app.post("/api/auto/toggle")
async def auto_toggle(body: AutoToggle):
    import auto_runner
    st = auto_runner.set_enabled(body.enabled)
    # 启动时顺手体检一次：token 过期/没配号，这时候就该说，而不是等到时间点才发现开不出来
    warn = None
    if body.enabled:
        try:
            a = auto_runner.account_info()
            ti = a.get("tokenInfo") or {}
            if not a.get("ghId"):
                warn = "还没配置开团账号的 ghId，启动了也开不出来"
            elif not ti.get("valid"):
                warn = f"token 已过期（{ti.get('exp_str')}），先换 token 再启动才有效"
        except Exception as e:
            warn = f"账号检查失败：{type(e).__name__}: {e}"
    return {"ok": True, "enabled": st.get("enabled"), "warn": warn}


@app.post("/api/auto/run")
async def auto_run_once():
    """立刻巡一次（页面上「马上开一条」，不受开关与时间窗限制）。"""
    import auto_runner
    return {"ok": True, "result": auto_runner.tick(force=True)}


class AutoAccount(BaseModel):
    ghId: str = ""
    authToken: str = ""
    uid: str = ""
    name: str = ""


@app.post("/api/auto/account")
async def auto_account(body: AutoAccount):
    import auto_runner
    info = auto_runner.save_account(body.model_dump())
    tok = (body.authToken or "").strip()
    if tok:
        cfg_p = DATA_DIR / "config.json"
        if cfg_p.exists():
            try:
                cfg = json.loads(cfg_p.read_text(encoding="utf-8"))
                cfg["auth_token"] = tok
                cfg_p.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
            except Exception:
                pass
    return {"ok": True, "account": info}


# ── 零利润链接巡检（每天 21:00，常驻调度）─────────────────────────────────
@app.get("/api/close_zero/status")
async def close_zero_status():
    import close_zero_runner
    return close_zero_runner.status()


@app.post("/api/close_zero/toggle")
async def close_zero_toggle(body: AutoToggle):
    import close_zero_runner
    st = close_zero_runner.set_enabled(body.enabled)
    return {"ok": True, "enabled": st.get("enabled")}


@app.post("/api/close_zero/run")
async def close_zero_run(dry_run: bool = True):
    """手动跑一轮；默认 dry-run 只看不关。"""
    import close_zero_runner
    import threading
    threading.Thread(target=close_zero_runner.execute, kwargs={"dry_run": dry_run, "trigger": "手动"},
                     daemon=True).start()
    return {"ok": True, "started": True, "dryRun": dry_run}


# ── 高退款率链接扫描（每天 21:00，只出报告）──────────────────────────────
@app.get("/api/refund_scan/status")
async def refund_scan_status():
    import refund_scan_runner
    return refund_scan_runner.status()


@app.get("/api/refund_scan/report")
async def refund_scan_report():
    p = DATA_DIR / "high_refund_report.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {"count": 0, "rows": []}


@app.post("/api/refund_scan/run")
async def refund_scan_run():
    import refund_scan_runner
    import threading
    threading.Thread(target=refund_scan_runner.execute, kwargs={"trigger": "手动"}, daemon=True).start()
    return {"ok": True, "started": True}


# ── 企微群推送（每天 21:10）──────────────────────────────────────────────
@app.get("/api/wecom/status")
async def wecom_status():
    import wecom_runner
    return wecom_runner.status()


@app.post("/api/wecom/toggle")
async def wecom_toggle(body: AutoToggle):
    import wecom_runner
    return {"ok": True, "enabled": wecom_runner.set_enabled(body.enabled).get("enabled")}


# ── 合集定时任务（常驻调度，挂在服务里）────────────────────────────────────
@app.get("/api/collection/status")
async def collection_status():
    import collection_runner
    return collection_runner.status()


@app.post("/api/collection/toggle")
async def collection_toggle(body: AutoToggle):
    import collection_runner
    st = collection_runner.set_enabled(body.enabled)
    return {"ok": True, "enabled": st.get("enabled")}


class CollectionRunReq(BaseModel):
    taskId: str
    apply: bool = False


@app.post("/api/collection/run")
async def collection_run(body: CollectionRunReq):
    import collection_runner
    return collection_runner.run_task_async(body.taskId, apply=body.apply)


# ── 周报生成与下载 ───────────────────────────────────────────────────────
_gen_lock = threading.Lock()
_gen_state = {
    "state": "idle",       # idle, running, done, failed
    "started_at": None,
    "finished_at": None,
    "progress": "",
    "error": None,
    "logs": [],
}

GEN_LAST_FILE = Path(__file__).parent / "data" / "gen_last.json"
GEN_MIN_GAP_HOURS = 20      # 20 小时内不重复出表：间隔太短会把"订单没变"的链接误剔


def _read_gen_last():
    try:
        with open(GEN_LAST_FILE) as f:
            return json.load(f)
    except Exception:
        return {}


def _write_gen_last(extra=None):
    try:
        _ensure_dir(GEN_LAST_FILE.parent)
        blob = {"finished_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
        if extra:
            blob.update(extra)
        tmp = str(GEN_LAST_FILE) + ".tmp"
        with open(tmp, "w") as f:
            json.dump(blob, f, ensure_ascii=False)
        os.replace(tmp, GEN_LAST_FILE)
    except Exception:
        pass


def _last_gen_gap_hours():
    """距上次成功出表多少小时。

    只认 data/gen_last.json——不要用报表文件的 mtime：`git pull` 会把文件时间
    刷成"刚刚"，会把正常出表误判成"刚生成过"。
    """
    last = _read_gen_last()
    ts = last.get("finished_at")
    if not ts:
        return None, None
    try:
        return (datetime.now() - datetime.strptime(ts, "%Y-%m-%d %H:%M:%S")).total_seconds() / 3600, ts
    except Exception:
        return None, None


def _lookback_label(days: int) -> str:
    if days <= 0:
        return "不扫广场（只用底池 + 历史池）"
    return f"近 {days / 30:.0f} 个月广场"


def _run_weekly_gen(offline: bool = False, min_orders: int = 800, lookback: int = 90):
    global _gen_state
    cmd = [sys.executable, "-u", str(Path(__file__).parent / "weekly800.py"), "--min", str(min_orders)]
    if lookback is not None and lookback >= 0:
        cmd += ["--lookback", str(lookback)]
    if offline:
        cmd.append("--offline")
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            cwd=str(Path(__file__).parent),
        )
        for raw_line in proc.stdout:
            line = raw_line.strip()
            if not line:
                continue
            with _gen_lock:
                _gen_state["logs"].append({"t": datetime.now().strftime("%H:%M:%S"), "text": line})
                if len(_gen_state["logs"]) > 250:
                    _gen_state["logs"].pop(0)
                _gen_state["progress"] = line
        proc.wait()
        with _gen_lock:
            if proc.returncode == 0:
                _gen_state["state"] = "done"
                _gen_state["finished_at"] = _now_str()
                _gen_state["progress"] = "周报与开团清单已生成完毕！"
            else:
                _gen_state["state"] = "failed"
                _gen_state["finished_at"] = _now_str()
                _gen_state["error"] = f"进程异常退出（代码: {proc.returncode}）"
        if proc.returncode == 0:
            _write_gen_last({"ok": True})
    except Exception as e:
        with _gen_lock:
            _gen_state["state"] = "failed"
            _gen_state["finished_at"] = _now_str()
            _gen_state["error"] = str(e)


class GenReq(BaseModel):
    offline: bool = False
    min_orders: int = 800
    lookback: int = 90       # 广场回看天数；0 = 不扫广场，只吃底池
    force: bool = False       # 确认过了要重跑（页面第二次点击会带 true）


@app.post("/api/auto/generate")
async def auto_generate(req: GenReq = GenReq()):
    global _gen_state
    with _gen_lock:
        if _gen_state["state"] == "running":
            return {"ok": False, "msg": "周报正在生成中，请稍候"}
    # 20 小时内不重复出表：间隔太短会让"近期有出单"判据失效，表会整批缩水
    gap, last_at = _last_gen_gap_hours()
    if gap is not None and gap < GEN_MIN_GAP_HOURS and not req.force:
        return {
            "ok": False,
            "need_confirm": True,
            "msg": f"上次生成是 {last_at}（{gap:.1f} 小时前）。"
                   f"{GEN_MIN_GAP_HOURS} 小时内重复生成，会把订单数还没变化的链接当成冷团剔掉，表会缩水一截。"
                   f"确认还要重跑，就在 30 秒内再点一次。",
        }
    with _gen_lock:
        _gen_state = {
            "state": "running",
            "started_at": _now_str(),
            "finished_at": None,
            "progress": "正在启动 weekly800.py 扫描周报并生成开团清单...",
            "error": None,
            "logs": [{"t": datetime.now().strftime("%H:%M:%S"), "text": f"开始执行 weekly800.py (门槛≥{req.min_orders}单，{_lookback_label(req.lookback)})..."}],
        }
    threading.Thread(target=_run_weekly_gen, args=(req.offline, req.min_orders, req.lookback), daemon=True).start()
    return {"ok": True, "msg": "已开始在后台生成周报与开团计划"}


@app.get("/api/auto/generate-status")
async def auto_generate_status():
    with _gen_lock:
        return dict(_gen_state)


@app.get("/api/auto/base-pool")
async def auto_base_pool():
    """底池概况：已确认 ≥ 门槛且在售、不必每次重查的老团。"""
    p = Path(__file__).parent / "data" / "weekly800_base_pool.json"
    try:
        blob = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {"ok": False, "count": 0, "min": 800, "updated": None,
                "recheck_days": _BASE_RECHECK_DAYS}
    ids = blob.get("ids") or {}
    return {
        "ok": True,
        "count": len(ids),
        "min": blob.get("min") or 800,
        "updated": blob.get("updated"),
        "recheck_days": _BASE_RECHECK_DAYS,
    }


@app.get("/api/auto/reports")
async def auto_reports():
    reports_dir = _ensure_dir(Path(__file__).parent / "周报")
    files = []
    for f in reports_dir.glob("*.xlsx"):
        if f.name.startswith("~$"):
            continue
        st = f.stat()
        files.append({
            "name": f.name,
            "size": st.st_size,
            "size_str": f"{st.st_size / 1024:.1f} KB" if st.st_size < 1024 * 1024 else f"{st.st_size / (1024 * 1024):.1f} MB",
            "mtime": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M"),
        })
    files.sort(key=lambda x: x["mtime"], reverse=True)
    return {"ok": True, "files": files}


@app.get("/api/auto/promo")
async def auto_promo():
    """最新一份社群推广预告文案（周报/群推广预告_*.txt）。"""
    d = Path(__file__).parent / "周报"
    fs = sorted(d.glob("群推广预告_*.txt"), key=lambda f: f.name, reverse=True)
    if not fs:
        return {"ok": True, "name": "", "text": ""}
    f = fs[0]
    return {"ok": True, "name": f.name, "text": f.read_text(encoding="utf-8"),
            "html": f.name.replace("预告", "计划").replace(".txt", ".html")}


_promo_pool_job = {"running": False, "date": "", "error": "", "finished_at": ""}


def _load_promo_pool_data(day: str = ""):
    if day:
        p = DATA_DIR / f"promo_pool_{day}.json"
        if p.exists():
            return json.loads(p.read_text(encoding="utf-8"))
    fs = sorted(DATA_DIR.glob("promo_pool_*.json"), key=lambda f: f.name, reverse=True)
    if fs:
        return json.loads(fs[0].read_text(encoding="utf-8"))
    # 若尚未生成独立候选池，回退读取最新 promo_plan_*.json
    pfs = sorted(DATA_DIR.glob("promo_plan_*.json"), key=lambda f: f.name, reverse=True)
    if pfs:
        d = json.loads(pfs[0].read_text(encoding="utf-8"))
        items = []
        for idx, it in enumerate(d.get("items") or [], 1):
            x = dict(it)
            x.setdefault("id", idx)
            x.setdefault("recent_dup", False)
            items.append(x)
        return {"date": d.get("date", ""), "generated_at": d.get("generated_at", ""),
                "count": len(items), "items": items, "fallback": True}
    return {"date": day, "generated_at": "", "count": 0, "items": []}


def _chat_session_path(day: str) -> Path:
    return DATA_DIR / f"promo_chat_{day}.json"


def _load_chat_session(day: str) -> dict:
    p = _chat_session_path(day)
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"date": day, "messages": [], "draft": None}


def _save_chat_session(day: str, sess: dict):
    _chat_session_path(day).write_text(json.dumps(sess, ensure_ascii=False, indent=1), encoding="utf-8")


def _code_initial_draft(pool: dict) -> dict | None:
    """首次纯代码规则从候选池初选 15 条（0 大模型消耗），后续对话才接入 AI。"""
    items = pool.get("items") or []
    if not items:
        return None
    import promo_plan as pp
    fresh = [dict(x) for x in items if not x.get("recent_dup")]
    if not fresh:
        fresh = [dict(x) for x in items]
    tang = [x for x in fresh if x.get("account") == "tang"] or fresh
    tang2 = [x for x in fresh if x.get("account") == "tang2"]
    used_subcats = set()
    pick_t = pp.pick(tang, {1: 5, 2: 3}, used_subcats=used_subcats)
    taken = {pp.norm(x["goodsName"]) for x in pick_t}
    pick_t2 = pp.pick(tang2, {5: 2, 3: 5}, exclude=taken, used_subcats=used_subcats) if tang2 else []
    gap = 2 - len([x for x in pick_t2 if x.get("cat") == 5])
    if gap > 0:
        taken |= {pp.norm(x["goodsName"]) for x in pick_t2}
        pick_t += pp.pick(tang, {5: gap}, exclude=taken, used_subcats=used_subcats)
    chosen = pp.schedule(pick_t + pick_t2) if (pick_t or pick_t2) else fresh[:15]

    cat_names = {1: "食品", 2: "日用", 3: "服饰", 5: "美妆", 4: "杂货"}
    draft_items = []
    for it in chosen:
        tags = [t for t in (it.get("deal_tags") or []) if t in ("买赠", "加赠", "加送", "加购", "拍发多件", "双12", "直降", "清仓", "秒杀")]
        pre = f"【{tags[0]}】" if tags and tags[0] not in it.get("goodsName", "") else ""
        draft_items.append({
            "id": int(it["id"]),
            "cat": it.get("cat"),
            "cat_name": cat_names.get(it.get("cat"), ""),
            "subcat": it.get("subcat", ""),
            "goodsName": it.get("goodsName", ""),
            "price": it.get("price", 0),
            "mother_orders": it.get("mother_orders", 0),
            "mother_help_count": it.get("mother_help_count", 0),
            "ord_y": it.get("ord_y", 0),
            "mother_gh": it.get("mother_gh", ""),
            "deal_tags": it.get("deal_tags") or [],
            "recent_dup": bool(it.get("recent_dup")),
            "copy": f"{pre}{pp.clean(it.get('goodsName', ''))[:24]} ¥{it.get('price', 0):g}",
        })
    return {
        "reply": "已由代码规则免费初选 15 条（未消耗大模型）。你可以直接点「确认定稿」，或在下方发消息让 AI 换品/润色文案。",
        "items": draft_items,
        "source": "code",
    }


@app.get("/api/promo/pool")
async def api_promo_pool(date: str = ""):
    pool = _load_promo_pool_data(date.strip())
    day = pool.get("date") or date.strip()
    sess = _load_chat_session(day) if day else {"date": "", "messages": [], "draft": None}
    if day and not sess.get("draft") and pool.get("items"):
        sess["draft"] = _code_initial_draft(pool)
    return {
        "ok": True,
        "date": day,
        "generated_at": pool.get("generated_at", ""),
        "count": pool.get("count", 0),
        "fallback": bool(pool.get("fallback")),
        "job": _promo_pool_job,
        "session": sess,
    }


@app.post("/api/promo/pool/build")
async def api_promo_pool_build(date: str = ""):
    if _promo_pool_job["running"]:
        return {"ok": True, "already_running": True, "job": _promo_pool_job}
    from datetime import timedelta
    target_day = date.strip() or (datetime.now().date() + timedelta(days=1)).isoformat()
    _promo_pool_job.update({"running": True, "date": target_day, "error": "", "finished_at": ""})

    def _run():
        try:
            cmd = [sys.executable, str(Path(__file__).parent / "promo_plan.py"), "--date", target_day, "--no-history"]
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
            if r.returncode != 0:
                _promo_pool_job["error"] = (r.stderr or r.stdout or "执行失败")[-300:]
        except Exception as e:
            _promo_pool_job["error"] = str(e)
        finally:
            _promo_pool_job["running"] = False
            _promo_pool_job["finished_at"] = datetime.now().strftime("%H:%M:%S")

    threading.Thread(target=_run, daemon=True).start()
    return {"ok": True, "job": _promo_pool_job}


class PromoChatReq(BaseModel):
    date: str = ""
    message: str = ""
    reset: bool = False


def _run_promo_chat_sync(day: str, user_msg: str, reset: bool):
    import requests as _req
    import classify_cat as cc
    import promo_plan as pp

    pool = _load_promo_pool_data(day)
    day = pool.get("date") or day
    items = pool.get("items") or []
    if not items:
        raise HTTPException(400, "暂无爆款候选池，请先点击「刷新候选池」")

    if reset:
        sess = {"date": day, "messages": [], "draft": None}
        _save_chat_session(day, sess)
        if not user_msg.strip():
            return {"ok": True, "date": day, "reply": "已清空对话，可以重新开始筛选。", "items": [], "raw_json": None, "messages": []}
    else:
        sess = _load_chat_session(day)

    key = cc._key()
    if not key:
        raise HTTPException(400, "未配置 deepseek_api_key（见 data/config.json）")

    cat_names = {1: "食品", 2: "日用", 3: "服饰", 5: "美妆", 4: "杂货"}
    compact_lines = []
    by_id = {}
    for it in items[:260]:
        pid = int(it["id"])
        by_id[pid] = it
        tags = ",".join(it.get("deal_tags") or [])
        dup_s = "近期已发" if it.get("recent_dup") else ""
        must_s = f"必选:{it['must_pick']}" if it.get("must_pick") else ""
        flag = "/".join(x for x in (must_s, dup_s, tags) if x)
        compact_lines.append(
            f"{pid}|{cat_names.get(it.get('cat'), '')}|{it.get('subcat', '')}|¥{it.get('price', 0)}"
            f"|母{it.get('mother_orders', 0)}/帮{it.get('mother_help_count', 0)}/昨{it.get('ord_y', 0)}"
            f"|{it.get('mother_gh', '')[:10]}|{flag}|{it.get('goodsName', '')[:40]}"
        )

    sys_prompt = (
        f"你是社群团购选品助手。今天正在为 {day} 挑选每日发群推广商品（默认 15 条：食品5、日用3、服饰5、美妆2，也可按用户要求增减）。\n"
        "选品原则：\n"
        "1. 冬季应季与冬至主题（羊肉、羊蝎子、火锅、肥牛、热饮保暖等）及买赠/双12/清仓优惠力度大的优先；\n"
        "2. 重点参考母团单量与帮卖团长数，不要求昨日一定出单；\n"
        "3. 同单品品类（第3列）同一天不重复（如不出现两条苹果、两件羽绒/棉服、两套四件套）；\n"
        "4. 标记「近期已发」的尽量不选（除非用户明确点名要）；标记「必选」的优先入选。\n"
        "你必须严格返回 JSON 对象，不要包含 Markdown 代码块，格式如下：\n"
        "{\n"
        '  "reply": "给运营看的简短说明（说明选品思路或本轮调整了哪几条，2-4句话）",\n'
        '  "items": [\n'
        '    {"id": 12, "copy": "30字以内带卖点和到手价的发群短文案"}\n'
        "  ]\n"
        "}\n"
        "注意：items 里的 id 必须严格来自下方候选池第一列，不能编造不存在的 id。\n\n"
        "【爆款候选池（id|大类|单品|价|母团/帮卖/昨单|供货商|标签|商品名）】\n"
        + "\n".join(compact_lines)
    )

    history = list(sess.get("messages") or [])[-12:]
    api_msgs = [{"role": "system", "content": sys_prompt}]
    for m in history:
        api_msgs.append({"role": m["role"], "content": m["raw_content"] if m["role"] == "assistant" and m.get("raw_content") else m["content"]})
    actual_user_prompt = user_msg.strip()
    if not history and sess.get("draft") and sess["draft"].get("items"):
        cur_ids = [f"#{x['id']}:{x.get('goodsName', '')[:18]}" for x in sess["draft"]["items"]]
        actual_user_prompt = f"当前代码初选的 {len(cur_ids)} 条为：{', '.join(cur_ids)}。\n我的调整要求：{actual_user_prompt}"
    api_msgs.append({"role": "user", "content": actual_user_prompt})

    s = _req.Session()
    s.trust_env = False
    s.proxies.clear()
    resp = s.post(
        cc.API,
        json={
            "model": cc._model(),
            "messages": api_msgs,
            "temperature": 0.2,
            "response_format": {"type": "json_object"},
        },
        headers={"Authorization": f"Bearer {key}"},
        timeout=60,
    ).json()

    raw_txt = ((resp.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
    if not raw_txt:
        raise HTTPException(502, f"大模型返回为空: {resp}")
    parsed = json.loads(raw_txt)
    reply = str(parsed.get("reply") or "").strip()
    raw_items = parsed.get("items") or []

    enriched = []
    seen_ids = set()
    for row in raw_items:
        try:
            pid = int(row.get("id") if isinstance(row, dict) else row)
        except Exception:
            continue
        if pid in seen_ids or pid not in by_id:
            continue
        seen_ids.add(pid)
        src = by_id[pid]
        copy_txt = str(row.get("copy") or "").strip() if isinstance(row, dict) else ""
        enriched.append({
            "id": pid,
            "cat": src.get("cat"),
            "cat_name": cat_names.get(src.get("cat"), ""),
            "subcat": src.get("subcat", ""),
            "goodsName": src.get("goodsName", ""),
            "price": src.get("price", 0),
            "mother_orders": src.get("mother_orders", 0),
            "mother_help_count": src.get("mother_help_count", 0),
            "ord_y": src.get("ord_y", 0),
            "mother_gh": src.get("mother_gh", ""),
            "deal_tags": src.get("deal_tags") or [],
            "recent_dup": bool(src.get("recent_dup")),
            "copy": copy_txt or pp.clean(src.get("goodsName", ""))[:28],
        })

    sess["messages"] = history + [
        {"role": "user", "content": user_msg.strip(), "ts": datetime.now().strftime("%H:%M:%S")},
        {"role": "assistant", "content": reply, "raw_content": raw_txt, "raw_json": parsed, "ts": datetime.now().strftime("%H:%M:%S")},
    ]
    sess["draft"] = {"reply": reply, "items": enriched, "raw_json": parsed}
    _save_chat_session(day, sess)
    return {
        "ok": True,
        "date": day,
        "reply": reply,
        "items": enriched,
        "raw_json": parsed,
        "messages": sess["messages"],
    }


@app.post("/api/promo/chat")
async def api_promo_chat(req: PromoChatReq):
    return await asyncio.to_thread(_run_promo_chat_sync, req.date.strip(), req.message, req.reset)


class PromoConfirmReq(BaseModel):
    date: str = ""
    items: list = []


@app.post("/api/promo/confirm")
async def api_promo_confirm(req: PromoConfirmReq):
    import promo_plan as pp
    if not req.items:
        raise HTTPException(400, "请先通过 AI 对话选出至少 1 条商品")
    pool = _load_promo_pool_data(req.date.strip())
    day = req.date.strip() or pool.get("date") or ""
    if not day:
        raise HTTPException(400, "缺少推广日期")
    res = await asyncio.to_thread(pp.finalize_from_pool, day, req.items, True)
    txt_path = Path(res["export"]["txt"])
    return {
        "ok": True,
        "date": day,
        "name": txt_path.name,
        "text": res["export"]["preview"],
    }


@app.get("/api/shipping/exceptions")
async def api_shipping_exceptions(days: int = 90, gh_id: str = ""):
    import shipping_check
    try:
        return await asyncio.to_thread(shipping_check.fetch_shipping_exceptions, gh_id, days)
    except RuntimeError as e:
        raise HTTPException(400, str(e))


@app.get("/api/auto/download")
async def auto_download(file: str = ""):
    if not file:
        raise HTTPException(400, "缺少文件名")
    file_name = Path(file).name
    target = (Path(__file__).parent / "周报" / file_name).resolve()
    base = (Path(__file__).parent / "周报").resolve()
    if not target.is_relative_to(base) or not target.exists():
        raise HTTPException(404, "文件不存在")
    encoded_name = quote(file_name)
    headers = {
        "Content-Disposition": f"attachment; filename*=UTF-8''{encoded_name}",
        "Access-Control-Expose-Headers": "Content-Disposition",
    }
    return FileResponse(
        str(target),
        headers=headers,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        filename=file_name,
    )


@app.get("/analytics", response_class=HTMLResponse)
async def analytics_page():
    p = Path(__file__).parent / "analytics.html"
    if not p.exists():
        raise HTTPException(404, "analytics.html not found")
    return HTMLResponse(p.read_text(encoding="utf-8"))


@app.get("/api/analytics/dashboard")
async def api_analytics_dashboard(
    stage: str = "today",
    begin_date: str = "",
    end_date: str = "",
    leader_order: str = "orderNum",
    goods_order: str = "buyQuantity",
    supplier_stat_limit: int = 30,
    gh_id: str = "",
):
    cfg = load_config()
    if gh_id.strip():
        cfg = dict(cfg, gh_id=gh_id.strip())
    return await asyncio.to_thread(
        analytics_service.fetch_dashboard,
        cfg,
        stage,
        begin_date,
        end_date,
        leader_order,
        goods_order,
        supplier_stat_limit,
    )


@app.get("/api/analytics/supplier-detail")
async def api_analytics_supplier_detail(
    superior_gh_id: str,
    stage: str = "today",
    begin_date: str = "",
    end_date: str = "",
    page_size: int = 20,
    gh_id: str = "",
):
    cfg = load_config()
    target_gh = gh_id.strip() or cfg.get("gh_id", "")
    if not cfg.get("auth_token") or not target_gh:
        return {"ok": False, "msg": "请先在配置中填写 auth_token 和 gh_id"}
    begin_utc, end_utc = analytics_service._resolve_time_range(stage, begin_date, end_date)
    session = core.make_session()
    headers = core.make_headers(cfg)
    return await asyncio.to_thread(
        analytics_service.fetch_supplier_detail,
        session,
        headers,
        target_gh,
        superior_gh_id,
        begin_utc,
        end_utc,
        page_size,
    )


class AnalyticsExportReq(BaseModel):
    stage: str = "today"
    begin_date: str = ""
    end_date: str = ""
    leader_order: str = "orderNum"
    goods_order: str = "buyQuantity"
    gh_id: str = ""
    dashboard: Optional[dict] = None


@app.post("/api/analytics/export")
async def api_analytics_export(req: AnalyticsExportReq = AnalyticsExportReq()):
    cfg = load_config()
    target_gh = req.gh_id.strip() or cfg.get("gh_id", "")
    if req.gh_id.strip():
        cfg = dict(cfg, gh_id=req.gh_id.strip())
    data = req.dashboard
    if not (isinstance(data, dict) and data.get("ok")):
        data = await asyncio.to_thread(
            analytics_service.fetch_dashboard,
            cfg,
            req.stage,
            req.begin_date,
            req.end_date,
            req.leader_order,
            req.goods_order,
            30,
        )
        if not data.get("ok"):
            raise HTTPException(400, data.get("msg") or "拉取实时数据失败，无法生成报表")

    await asyncio.to_thread(analytics_service.enrich_goods_wechat_links, cfg, data, target_gh)
    xlsx_bytes = await asyncio.to_thread(analytics_service.build_excel_report, data)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    stage_lbl = data.get("stage_label") or req.stage
    filename = f"群接龙经营报表_{stage_lbl}_{ts}.xlsx"
    encoded_name = quote(filename)
    headers = {
        "Content-Disposition": f"attachment; filename*=UTF-8''{encoded_name}",
        "Access-Control-Expose-Headers": "Content-Disposition",
    }
    return StreamingResponse(
        iter([xlsx_bytes]),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers=headers,
    )


class OpenProfitExportReq(BaseModel):
    days: int = 7
    filters: Optional[dict] = None


def _op_filters(f: Optional[dict]) -> dict:
    """前端筛选条件规整成 open_profit 认的结构。"""
    f = f or {}
    return {
        "accounts": [a for a in (f.get("accounts") or []) if a],
        "cats": [c for c in (f.get("cats") or []) if str(c).strip().isdigit()],
        "date_from": str(f.get("date_from") or ""),
        "date_to": str(f.get("date_to") or ""),
        "kw": str(f.get("kw") or ""),
        "min_margin": f.get("min_margin"),
        "max_margin": f.get("max_margin"),
        "only_sold": bool(f.get("only_sold")),
        "only_profit": bool(f.get("only_profit")),
    }


@app.get("/api/open-profit")
async def api_open_profit(
    days: int = 7,
    accounts: str = "",
    cats: str = "",
    kw: str = "",
    date_from: str = "",
    date_to: str = "",
    min_margin: Optional[float] = None,
    max_margin: Optional[float] = None,
    only_sold: int = 0,
    only_profit: int = 0,
):
    """开团利润明细：每次开团 × 每款商品的实际利润率 + 操作账号（读缓存，秒回）。"""
    f = _op_filters({
        "accounts": [a.strip() for a in accounts.split(",") if a.strip()],
        "cats": [c.strip() for c in cats.split(",") if c.strip()],
        "kw": kw,
        "date_from": date_from,
        "date_to": date_to,
        "min_margin": min_margin,
        "max_margin": max_margin,
        "only_sold": only_sold,
        "only_profit": only_profit,
    })
    data = await asyncio.to_thread(open_profit.view, days, f)
    if data.get("ok"):
        data["summary"] = open_profit.summary(data.get("rows") or [])
        data["filters"] = f
    return data


@app.post("/api/open-profit/refresh")
async def api_open_profit_refresh(days: int = 7, force: int = 0):
    """后台补齐窗口内的团数据，接口立即返回，前端轮询 /status。"""
    cfg = load_config()
    if not cfg.get("auth_token"):
        raise HTTPException(400, "请先在配置中填写 auth_token")
    return await asyncio.to_thread(open_profit.start_refresh, cfg, days, bool(force))


@app.get("/api/open-profit/status")
async def api_open_profit_status():
    return {"ok": True, "state": open_profit.state(),
            "updated_at": open_profit.load_cache().get("updated_at") or ""}


@app.post("/api/open-profit/export")
async def api_open_profit_export(req: OpenProfitExportReq = OpenProfitExportReq()):
    """导出开团利润明细（明细 + 按款 + 按账号 + 按日 + 口径）。"""
    f = _op_filters(req.filters)

    def build() -> bytes:
        rows = open_profit.apply_filters(open_profit.build_rows(req.days), f)
        if not rows:
            raise HTTPException(400, "当前筛选条件下没有数据，无法导出")
        return open_profit.build_excel(rows, req.days)

    xlsx_bytes = await asyncio.to_thread(build)
    ts = datetime.now().strftime("%Y%m%d_%H%M")
    filename = f"开团利润明细_近{req.days}天_{ts}.xlsx"
    headers = {
        "Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}",
        "Access-Control-Expose-Headers": "Content-Disposition",
    }
    return StreamingResponse(
        iter([xlsx_bytes]),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers=headers,
    )


@app.get("/welcome", response_class=HTMLResponse)
async def welcome_page():
    p = Path(__file__).parent / "welcome.html"
    if not p.exists():
        raise HTTPException(404, "welcome.html not found")
    return HTMLResponse(p.read_text(encoding="utf-8"))


@app.get("/api/welcome/preview")
async def api_welcome_preview(days: int = 3, only_helped: bool = True):
    cfg = load_config()
    return await asyncio.to_thread(welcome_sender.preview_targets, cfg, days, only_helped)


class WelcomeSendReq(BaseModel):
    days: int = 3
    only_helped: bool = True
    template: str = ""
    dry_run: bool = False
    targets: Optional[list[dict]] = None


@app.post("/api/welcome/send")
async def api_welcome_send(req: WelcomeSendReq = WelcomeSendReq()):
    cfg = load_config()
    return await asyncio.to_thread(
        welcome_sender.run_welcome_batch,
        cfg,
        req.targets,
        req.days,
        req.only_helped,
        req.template,
        req.dry_run,
    )


class WelcomeToggleReq(BaseModel):
    auto_enabled: bool = False
    days: int = 3
    only_helped: bool = True
    template: str = ""


@app.post("/api/welcome/toggle")
async def api_welcome_toggle(req: WelcomeToggleReq):
    st = welcome_sender.update_state(req.model_dump())
    return {"ok": True, "state": st}


@app.on_event("startup")
async def _start_auto_runner():
    """服务一启动就把调度线程挂上（默认关着，页面上点「启动」才真开）。"""
    import auto_runner
    import collection_runner
    auto_runner.ensure_thread()
    collection_runner.ensure_thread()
    import close_zero_runner
    close_zero_runner.ensure_thread()
    import refund_scan_runner
    refund_scan_runner.ensure_thread()
    import wecom_runner
    wecom_runner.ensure_thread()
    welcome_sender.start_background_loop(load_config)


# ── CORS ────────────────────────────────────────────────────────────────
# 前端可以挂到 Vercel / CloudStudio 这类静态托管上，页面里的请求会跨域打到这台机器，
# 所以必须开 CORS —— 否则浏览器直接拦掉，连 401 都看不到。
#
# 两个要点：
# ① **必须最后 add_middleware**：Starlette 的 user_middleware 是 insert(0)，
#    最后加的会变成最外层。CORS 放最外层才能给「闸门返回的 401」也补上 CORS 头，
#    否则前端只会看到一个不可读的跨域错误、拿不到 detail。
# ② 预检（OPTIONS）不带自定义头，会被密钥闸门挡掉 → 由最外层的 CORS 直接应答，
#    不会走到闸门（`access_gate` 里也额外放行了 OPTIONS 兜底）。
#
# 允许的源默认 `*`：跨域时前端用 `X-Access-Key` 请求头带密钥（不依赖 Cookie，
# 避免被浏览器拦第三方 Cookie），所以密钥仍然是硬门槛。
# 想收紧就在 config.json 里加 `cors_origins`（数组或逗号分隔字符串）。
_cors = load_config().get("cors_origins")
if isinstance(_cors, str):
    _cors = [x.strip() for x in _cors.split(",") if x.strip()]
if not _cors:
    _cors = ["*"]

app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["*"],
)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("server:app", host="0.0.0.0", port=8765, reload=False)
