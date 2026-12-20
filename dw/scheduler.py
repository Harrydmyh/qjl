"""APScheduler daemon for continuous server-side ETL and monitoring."""
import datetime
import signal
import sys
from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from .config import get_logger
from .db import init_schema
from .act_profit import sync_act_profit
from .ingest import (
    _run_with_audit,
    build_daily_marts,
    run_alerts,
    snapshot_daily_uv,
    sync_leaders_and_child_opens,
    sync_orders_and_after_sales,
)

log = get_logger("qjl_dw.scheduler")


def main():
    init_schema()
    sched = BlockingScheduler(timezone="Asia/Shanghai")

    # 1. Orders & after-sales every 30 minutes (2-day sliding window)
    sched.add_job(
        lambda: _run_with_audit("sync_orders_and_after_sales", sync_orders_and_after_sales, days=2),
        IntervalTrigger(minutes=30),
        id="sync_orders",
        max_instances=1,
        coalesce=True,
    )

    # 2. Daily UV / wish_count snapshots (daytime every few hours + 23:55 EOD)
    sched.add_job(
        lambda: _run_with_audit("snapshot_daily_uv", snapshot_daily_uv),
        CronTrigger(hour="10,12,15,18,21", minute=30),
        id="snapshot_uv_midday",
        max_instances=1,
        coalesce=True,
    )
    sched.add_job(
        lambda: _run_with_audit("snapshot_daily_uv", snapshot_daily_uv),
        CronTrigger(hour=23, minute=55),
        id="snapshot_uv_eod",
        max_instances=1,
        coalesce=True,
    )

    # 3. Leaders & child opens every 2 hours
    sched.add_job(
        lambda: _run_with_audit("sync_leaders_and_child_opens", sync_leaders_and_child_opens),
        IntervalTrigger(hours=2),
        id="sync_leaders",
        max_instances=1,
        coalesce=True,
    )

    # 4. Daily DM report mart aggregation at 01:05
    sched.add_job(
        lambda: _run_with_audit("build_daily_marts", build_daily_marts),
        CronTrigger(hour=1, minute=5),
        id="build_marts",
        max_instances=1,
        coalesce=True,
    )

    # 4b. 当天宽表每小时重算两次（:20 / :50，紧跟 :16 / :46 的订单同步）
    #     不刷的话看板永远只能看到"昨天"，因为 01:05 那次只建前一天。
    sched.add_job(
        lambda: _run_with_audit(
            "build_today_marts", build_daily_marts, stat_date=datetime.date.today()
        ),
        CronTrigger(minute="20,50"),
        id="build_marts_today",
        max_instances=1,
        coalesce=True,
    )

    # 5. Token heartbeat & business alerts every 15 minutes
    sched.add_job(
        lambda: _run_with_audit("run_alerts", run_alerts),
        IntervalTrigger(minutes=15),
        id="run_alerts",
        max_instances=1,
        coalesce=True,
    )

    # 6. 活动级利润快照：
    #    - 白天每 2 小时刷新近 2 天有单的活动，保证当天看板实收/利润实时可见
    #    - 每天 23:40 全量重算（1358 场约 3.5 分钟，6 并发），避开 :20/:50 的宽表重算和 23:55 的 UV 快照
    sched.add_job(
        lambda: _run_with_audit("sync_act_profit_recent", sync_act_profit, days=2, workers=6),
        CronTrigger(hour="8,10,12,14,16,18,20,22", minute=10),
        id="sync_act_profit_recent",
        max_instances=1,
        coalesce=True,
    )
    sched.add_job(
        lambda: _run_with_audit("sync_act_profit", sync_act_profit, days=0, workers=6),
        CronTrigger(hour=23, minute=40),
        id="sync_act_profit",
        max_instances=1,
        coalesce=True,
    )

    def _graceful(signum, _frame):
        log.info("Received signal %s, shutting down scheduler...", signum)
        sched.shutdown(wait=False)
        sys.exit(0)

    signal.signal(signal.SIGTERM, _graceful)
    signal.signal(signal.SIGINT, _graceful)

    log.info("QJL DW Scheduler started (Asia/Shanghai). Running initial orders/alerts check...")
    try:
        _run_with_audit("run_alerts", run_alerts)
    except Exception:
        pass
    sched.start()


if __name__ == "__main__":
    main()
