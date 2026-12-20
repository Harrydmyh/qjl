"""企微群推送的常驻调度器 —— 挂在 server.py 里跑（和合集 / 自动开团同一套做法）。

每天 21:10 跑 wecom_bot.py --send-all（当天停掉的团 + 高退款率名单，没有内容就不发）。
排在 21:00 的零利润巡检 / 退款率扫描之后，推的是它们刚出的结果。
状态落盘在 data/wecom_runner.json，重启不丢；服务当时没在跑的话，
21:00~22:00 之间启动也会补跑一次（当天只跑一次）。
"""
import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(ROOT, "data")
STATE = os.path.join(DATA, "wecom_runner.json")
LOG = os.path.join(ROOT, "logs", "wecom_push.log")

RUN_HOUR, RUN_MINUTE = 21, 10
CATCHUP_MINUTES = 60
TICK = 30
TIMEOUT = 900

_state_lock = threading.Lock()
_run_lock = threading.Lock()
_thread = None
_current = None
_last_tick = None


def load_state():
    try:
        with open(STATE, encoding="utf-8") as f:
            st = json.load(f)
            if isinstance(st, dict):
                return st
    except Exception:
        pass
    return {"enabled": True}


def save_state(st):
    os.makedirs(DATA, exist_ok=True)
    tmp = STATE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STATE)


def set_enabled(flag):
    with _state_lock:
        st = load_state()
        st["enabled"] = bool(flag)
        st["toggledAt"] = datetime.now().isoformat(timespec="seconds")
        save_state(st)
    if flag:
        ensure_thread()
    return st


def execute(dry_run=False, trigger="定时"):
    """跑一轮；同一时刻只允许一轮。"""
    global _current
    if not _run_lock.acquire(blocking=False):
        return {"ok": False, "msg": "上一轮还没跑完"}
    t0 = time.time()
    _current = {"since": datetime.now().isoformat(timespec="seconds"), "trigger": trigger}
    status, tail = "ok", ""
    try:
        cmd = [sys.executable, "-u", os.path.join(ROOT, "wecom_bot.py"), "--send-all"]
        os.makedirs(os.path.dirname(LOG), exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as lf:
            lf.write(f"\n===== {datetime.now():%Y-%m-%d %H:%M:%S} {trigger}{' dry-run' if dry_run else ''} =====\n")
            lf.flush()
            p = subprocess.run(cmd, cwd=ROOT, stdout=lf, stderr=subprocess.STDOUT, timeout=TIMEOUT)
        if p.returncode != 0:
            status = f"exit {p.returncode}"
    except subprocess.TimeoutExpired:
        status = "timeout"
    except Exception as e:
        status = f"{type(e).__name__}: {e}"
    finally:
        _current = None
        _run_lock.release()
    if not dry_run:
        with _state_lock:
            st = load_state()
            now = datetime.now()
            st.update({"lastDate": now.strftime("%Y-%m-%d"),
                       "lastRunAt": now.isoformat(timespec="seconds"),
                       "lastStatus": status, "lastTrigger": trigger,
                       "lastSeconds": round(time.time() - t0, 1)})
            save_state(st)
    return {"ok": status == "ok", "status": status}


def tick():
    global _last_tick
    now = datetime.now()
    _last_tick = now.isoformat(timespec="seconds")
    st = load_state()
    if not st.get("enabled", True):
        return
    diff = now.hour * 60 + now.minute - (RUN_HOUR * 60 + RUN_MINUTE)
    if not (0 <= diff < CATCHUP_MINUTES):
        return
    if st.get("lastDate") == now.strftime("%Y-%m-%d"):
        return
    execute(trigger="定时")


def _loop():
    while True:
        try:
            tick()
        except Exception as e:
            print(f"[wecom_runner] 调度异常 {type(e).__name__}: {e}", flush=True)
        time.sleep(TICK)


def ensure_thread():
    global _thread
    if _thread and _thread.is_alive():
        return _thread
    _thread = threading.Thread(target=_loop, name="wecom-scheduler", daemon=True)
    _thread.start()
    return _thread


def status():
    st = load_state()
    return {
        "enabled": bool(st.get("enabled", True)),
        "time": f"{RUN_HOUR:02d}:{RUN_MINUTE:02d}",
        "threadAlive": bool(_thread and _thread.is_alive()),
        "lastTick": _last_tick,
        "current": _current,
        "lastDate": st.get("lastDate"),
        "lastRunAt": st.get("lastRunAt"),
        "lastStatus": st.get("lastStatus"),
        "serverTime": datetime.now().isoformat(timespec="seconds"),
    }
