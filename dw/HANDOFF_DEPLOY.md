# 群接龙私域数据底座 — 服务器部署与 AI 交接文档

本文档供**服务器端运维或部署 AI** 直接按步骤执行，完成 **PostgreSQL 数据底座 + 定时采集调度 + 监控告警 + BI 看板（Metabase / DataEase）** 的上线部署。

---

## 1. 架构与目录说明

所有新增代码位于 `dw/` 目录，不破坏原项目根目录任何脚本：

- `dw/schema.sql`：PostgreSQL 建表脚本
  - **调度审计表**：`etl_job_runs`（记录每次任务的开始/结束时间、耗时、写入行数、错误详情）
  - **基础明细与快照表（6组）**：
    - `fact_orders`（订单商品明细，按 `(order_no, order_item_no)` 幂等 UPSERT）
    - `fact_after_sales`（售后明细，区分 `as_type`: 1=仅退款 / 2=退货退款 / 3=换货）
    - `dim_leaders`（帮卖团长档案：粉丝数、省市、搭建关系时间、最新帮卖时间）
    - `dim_activities`（活动维表）
    - `snap_daily_goods`（每日商品 UV / 心愿单 / 转化率快照）
    - `snap_daily_act_uv`（每日活动累计浏览与 UV 快照，相邻两天相减得日增量）
    - `fact_child_open_logs`（子团开团流水，含 0 成交开团与小时分布）
  - **成品报表宽表（4张）**：`dm_activity_daily`、`dm_goods_daily`、`dm_leader_act_daily`、`dm_leader_daily`
- `dw/config.py`：环境变量读取 + 双通道全量日志（标准输出 + `logs/dw_etl.log` 自动轮转 10MB×10 份）
- `dw/qjl_client.py`：群接龙 API 客户端（内置 `403` Token 失效检测与重试）
- `dw/ingest.py`：各采集任务、4 张宽表聚合 SQL、企微异常告警与 CLI 入口
- `dw/scheduler.py`：APScheduler 守护进程（`Asia/Shanghai` 时区）
- `dw/docker-compose.yml` & `dw/Dockerfile`：容器编排（PostgreSQL 16 + ETL 调度器 + Metabase）

---

## 2. 服务器部署步骤（请按顺序执行）

### Step 1：准备环境变量
```bash
cd /path/to/qjl/dw
cp .env.example .env
```
编辑 `.env`，填入真实值：
- `POSTGRES_PASSWORD`：数据库强密码
- `QJL_TOKEN`：最新抓包的群接龙 `Authorization` JWT
- `QJL_UID`：`164779047`（或当前账号 uid）
- `QJL_GH_ID`：`PspU4o9_bsxkBH0_6c6cef00`
- `WECOM_WEBHOOK_URL`：企业微信群机器人 Webhook（用于 Token 过期、高退货、爆品起量告警）

### Step 2：启动容器集群
```bash
docker compose -f dw/docker-compose.yml --env-file dw/.env up -d --build
```
*(若服务器上想改用 DataEase 看板，可注释掉 `docker-compose.yml` 中的 `metabase` 服务，单独部署 DataEase 后直连宿主机 `5432` 端口的 `qjl_dw` 库。)*

### Step 3：验证数据库建表与首次历史回补（重要）
1. 检查表是否已自动初始化：
   ```bash
   docker exec -it qjl-postgres psql -U qjl -d qjl_dw -c "\dt"
   ```
2. **首次回补近 30 天订单 + 售后 + 团长档案 + 今日 UV 快照**：
   ```bash
   docker exec -it qjl-dw-etl python -m dw.ingest --init-db --job all --days 30
   ```
3. **补跑历史日期的 4 张报表宽表**（按需替换日期）：
   ```bash
   docker exec -it qjl-dw-etl python -m dw.ingest --job marts --date 2026-12-08
   ```

---

## 3. 定时任务排期（`dw/scheduler.py` 已内置）

| 任务 | 频率 / 时间 | 写入表 | 说明 |
| :--- | :--- | :--- | :--- |
| `sync_orders_and_after_sales` | 每 30 分钟 | `fact_orders`、`fact_after_sales` | 滑动拉取近 2 天订单与售后，状态变化自动更新 |
| `snapshot_daily_uv` | 每天 `12:30`、`23:55` | `snap_daily_goods`、`snap_daily_act_uv` | 必须在零点前落库当日商品 UV/心愿单与活动 UV |
| `sync_leaders_and_child_opens` | 每 2 小时 | `dim_leaders`、`fact_child_open_logs` | 同步团长关系、轮询刷新省市/粉丝数及子团开团时段 |
| `build_daily_marts` | 每天 `01:05` | `dm_*` 4 张宽表 | 汇总前一日 4 张报表数据 |
| `run_alerts` | 每 15 分钟 | `etl_job_runs` | Token 探活 + 2小时起量爆品 + 近3天高退货率(≥8%)告警 |

---

## 4. 日志排查与日常运维

1. **查看实时日志**：
   ```bash
   docker logs -f --tail 200 qjl-dw-etl
   # 或直接查看宿主机挂载的轮转日志文件
   tail -f logs/dw_etl.log
   ```
2. **查看数据库任务执行审计记录**：
   ```sql
   SELECT id, job_name, status, started_at, duration_ms, rows_affected, left(detail, 120)
   FROM etl_job_runs
   ORDER BY id DESC LIMIT 30;
   ```
3. **Token 过期更换流程**：
   - 收到企微 `Token 已失效` 告警后，更新 `dw/.env` 中的 `QJL_TOKEN`；
   - 重启 ETL 容器：`docker compose -f dw/docker-compose.yml restart etl`；
   - 如中间断更超过 2 天，手动补跑：`docker exec -it qjl-dw-etl python -m dw.ingest --job orders --days 7`。
   - 补跑宽表：`docker exec -it qjl-dw-etl python -m dw.ingest --job marts --from 2026-12-01 --to 2026-12-10`（逐日重算，幂等）。

---

## 4.1 2026-12-10 修复记录（重要，看板口径变了）

1. **订单分页只拉第一页（真 bug）**：订单列表接口的翻页字段是 `pageInfo.isNext / allPage / totalCounts`，
   并没有 `hasNextPage`。旧代码判 `hasNextPage` 恒为 None，每次同步取完 100 单就停 —— 12-09 只补到
   120/277 单。现改为统一判 `pageInfo`（售后/feed 仍走 `hasNextPage`），2 天窗口一跑就是 6 页 ~550 单。
2. **`dm_activity_daily` 口径修正**：旧版从 `dim_activities`（只同步到几百个活动）出发 LEFT JOIN 订单，
   当天有单的 86 个活动只命中 11 个 → 日 GMV 1280 元 vs 明细 17717 元（差一个数量级）。
   现改为「有单 / 有 UV / 有子团开团 / 有活动档案」四者并集为全集，再左连档案补名字与类目。
   另外补上了 `top3_leaders`（Top3 团长）。
3. **`dm_goods_daily` 口径修正**：旧版整表来自 12:30 抓的商品榜快照，当天只有 30 件销量；
   现销量/GMV/退款/复购一律由 `fact_orders`+`fact_after_sales` 聚合，快照只提供 UV / 心愿单。
4. **`dm_leader_act_daily` / `dm_leader_daily` 不再依赖档案表**：改为「有单 ∪ 有开团 ∪ 档案」并集，
   0 成交但有开团的团长也能进榜；`dm_leader_act_daily` 的 `open_time` 由 `fact_child_open_logs` 补上，
   `dm_leader_daily` 补上 `top3_acts`。
5. **当天宽表上线**：新增定时任务 `build_today_marts`（每小时 :20 / :50，紧跟订单同步），
   看板当天可见；01:05 那次仍只结昨天的终版。
6. **批量 UPSERT 去重**：同一批里出现重复主键会触发
   `ON CONFLICT DO UPDATE command cannot affect row a second time`（12-10 10:46 / 11:16 两次失败）。
   现插入前按主键去重（保留最后一条）。

> 注意：修好分页后**要补历史**，否则旧的缺单会一直留在库里：
> `python -m dw.ingest --job orders --days 7` → 再 `--job marts --from <起始日>`。

---

## 5. BI 看板连接（Metabase / DataEase）

- **Metabase**：访问 `http://<服务器IP>:3000` 完成初始化向导，添加 PostgreSQL 数据源：
  - Host: `postgres`（同 Docker 网络内）或服务器 IP
  - Port: `5432` / Database: `qjl_dw`
- **建议直接配置的基础图表**：
  - 看板 1（经营大盘）：查 `dm_activity_daily` 与 `fact_orders`（净 GMV、有效订单、退款拆分、省市热力图）
  - 看板 2（选品漏斗）：查 `dm_goods_daily`（高 UV/心愿单低转化清单、高复购返场池、高退货率预警）
  - 看板 3（团长运营）：查 `dm_leader_daily` 与 `dim_leaders`（S/A/B/C 分层、新团长首单激活、开团小时分布）
