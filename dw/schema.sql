-- QJL 私域数据底座 PostgreSQL 建表脚本 (6张基础表 + 4张报表宽表 + 1张调度审计表)

CREATE TABLE IF NOT EXISTS etl_job_runs (
    id              BIGSERIAL PRIMARY KEY,
    job_name        VARCHAR(64) NOT NULL,
    status          VARCHAR(16) NOT NULL, -- RUNNING / SUCCESS / FAILED / TOKEN_EXPIRED
    started_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at     TIMESTAMPTZ,
    duration_ms     INTEGER,
    rows_affected   INTEGER DEFAULT 0,
    detail          TEXT
);
CREATE INDEX IF NOT EXISTS idx_etl_job_runs_name_time ON etl_job_runs (job_name, started_at DESC);

-- 1. 订单商品明细表 (按 order_no + order_item_no 幂等 UPSERT)
CREATE TABLE IF NOT EXISTS fact_orders (
    order_no            VARCHAR(64) NOT NULL,
    order_item_no       VARCHAR(64) NOT NULL,
    take_part_time      TIMESTAMP,
    create_time_ms      BIGINT,
    order_date          DATE,
    trade_status        INTEGER,
    order_refund_status INTEGER,
    logistics_status    INTEGER,
    uid                 BIGINT,
    nick_name           VARCHAR(255),
    link_name           VARCHAR(128),
    link_phone          VARCHAR(64),
    address             TEXT,
    province            VARCHAR(64),
    city                VARCHAR(64),
    act_id              BIGINT,
    pact_id             BIGINT,
    activity_name       TEXT,
    gh_id               VARCHAR(64),
    pgh_id              VARCHAR(64),
    sgh_id              VARCHAR(64),
    superior_gh_name    VARCHAR(255),
    supplier_gh_id      VARCHAR(64),
    supplier_name       VARCHAR(255),
    act_goods_id        BIGINT,
    goods_name          TEXT,
    ori_goods_name      TEXT,
    goods_unit          VARCHAR(255),
    buy_count           INTEGER DEFAULT 0,
    price_fen           BIGINT DEFAULT 0,
    pay_amount_fen      BIGINT DEFAULT 0,
    -- 行级实付金额：pay_amount_fen 是整单金额，一单多行时每行都复制一份，
    -- 直接 SUM 会把整单金额重复累加（实测 37.6 万 vs 真实 27.9 万）。
    -- line_amount_fen 按「行单价×件数」权重把整单实付分摊到每一行，合计精确等于整单实付（含运费）。
    line_amount_fen     BIGINT DEFAULT 0,
    refund_num          INTEGER DEFAULT 0,
    refund_amount_fen   BIGINT DEFAULT 0,
    order_refund_fen    BIGINT DEFAULT 0,
    user_goods_again_num INTEGER DEFAULT 0,
    as_order_flag       BOOLEAN DEFAULT FALSE,
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (order_no, order_item_no)
);
CREATE INDEX IF NOT EXISTS idx_fact_orders_date ON fact_orders (order_date);
CREATE INDEX IF NOT EXISTS idx_fact_orders_act ON fact_orders (act_id, order_date);
CREATE INDEX IF NOT EXISTS idx_fact_orders_leader ON fact_orders (pgh_id, order_date);

-- 2. 售后明细表 (区分仅退款/退货退款/换货 + 原因)
CREATE TABLE IF NOT EXISTS fact_after_sales (
    as_order_no     VARCHAR(64) NOT NULL,
    item_idx        INTEGER NOT NULL DEFAULT 0,
    order_no        VARCHAR(64),
    as_create_time  TIMESTAMP,
    as_date         DATE,
    as_type         INTEGER, -- 1=仅退款, 2=退货退款, 3=换货
    as_status       INTEGER,
    as_content      TEXT,
    goods_name      TEXT,
    goods_unit      VARCHAR(255),
    buy_quantity    INTEGER DEFAULT 0,
    group_price_fen BIGINT DEFAULT 0,
    gh_name         VARCHAR(255),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (as_order_no, item_idx)
);
CREATE INDEX IF NOT EXISTS idx_fact_as_order ON fact_after_sales (order_no);
CREATE INDEX IF NOT EXISTS idx_fact_as_date ON fact_after_sales (as_date, as_type);

-- 3. 帮卖团长档案维表
CREATE TABLE IF NOT EXISTS dim_leaders (
    gh_id                   VARCHAR(64) PRIMARY KEY,
    gh_name                 VARCHAR(255),
    user_nick_name          VARCHAR(255),
    fans_num                INTEGER DEFAULT 0,
    origin_type             INTEGER,
    position_detail         TEXT,
    province                VARCHAR(64),
    city                    VARCHAR(64),
    create_relation_time    TIMESTAMP,
    latest_help_sale_time   TIMESTAMP,
    total_order_count       INTEGER DEFAULT 0,
    total_help_income_fen   BIGINT DEFAULT 0,
    tier                    VARCHAR(8),
    detail_synced_at        TIMESTAMPTZ,
    updated_at              TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 4. 活动维表
CREATE TABLE IF NOT EXISTS dim_activities (
    act_id          BIGINT PRIMARY KEY,
    activity_name   TEXT,
    activity_type   INTEGER,
    activity_status INTEGER,
    pause_sw        INTEGER,
    create_time     TIMESTAMP,
    end_time        TIMESTAMP,
    pic_first       TEXT,
    supplier_name   VARCHAR(255),
    source_owner    VARCHAR(128),
    category_l1     VARCHAR(64),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 5. 每日商品 UV / 心愿单快照表
CREATE TABLE IF NOT EXISTS snap_daily_goods (
    stat_date               DATE NOT NULL,
    goods_id                BIGINT NOT NULL,
    goods_name              TEXT,
    uv                      INTEGER DEFAULT 0,
    buy_quantity            INTEGER DEFAULT 0,
    gmv_fen                 BIGINT DEFAULT 0,
    turn_rate               NUMERIC(8,4) DEFAULT 0,
    again_number            INTEGER DEFAULT 0,
    wish_count              INTEGER DEFAULT 0,
    latest_statistic_time   VARCHAR(64),
    captured_at             TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (stat_date, goods_id)
);

-- 6a. 每日活动累计浏览/UV快照表 (相邻两天相减即按日增量)
CREATE TABLE IF NOT EXISTS snap_daily_act_uv (
    stat_date           DATE NOT NULL,
    act_id              BIGINT NOT NULL,
    view_count          INTEGER DEFAULT 0,
    enter_person_count  INTEGER DEFAULT 0,
    self_enter_count    INTEGER DEFAULT 0,
    help_enter_count    INTEGER DEFAULT 0,
    join_person_count   INTEGER DEFAULT 0,
    order_count         INTEGER DEFAULT 0,
    share_count         INTEGER DEFAULT 0,
    conversion_rate     NUMERIC(8,2) DEFAULT 0,
    captured_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (stat_date, act_id)
);

-- 6b. 子团开团流水表 (含 0 成交开团与精确小时分布)
CREATE TABLE IF NOT EXISTS fact_child_open_logs (
    child_act_id    BIGINT PRIMARY KEY,
    parent_act_id   BIGINT NOT NULL,
    leader_gh_id    VARCHAR(64),
    leader_name     VARCHAR(255),
    create_time     TIMESTAMP NOT NULL,
    open_date       DATE NOT NULL,
    open_hour       INTEGER NOT NULL,
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_child_open_date ON fact_child_open_logs (open_date, leader_gh_id);

-- 7. 活动利润表（每场团一行；按 snapshot_date 保留每日快照）
--    回答「这个团值不值得开」（keep_rate）与「上下游佣金比例对不对」（in_rate/out_rate）。
--    成交/退款是**活动全期**口径（order_stats），不是当天。
CREATE TABLE IF NOT EXISTS fact_act_profit (
    act_id             BIGINT NOT NULL,
    snapshot_date      DATE NOT NULL,
    pact_id            BIGINT,
    act_name           TEXT,
    owner_gh_id        VARCHAR(64),
    owner_name         VARCHAR(255),
    supplier_name      VARCHAR(255),
    activity_type      INTEGER,
    gmv_fen            BIGINT DEFAULT 0,
    refund_fen         BIGINT DEFAULT 0,
    net_fen            BIGINT DEFAULT 0,
    order_count        INTEGER DEFAULT 0,
    goods_count        INTEGER DEFAULT 0,
    commission_in_fen  BIGINT DEFAULT 0,
    commission_out_fen BIGINT DEFAULT 0,
    income_fen         BIGINT DEFAULT 0,
    pure_income_fen    BIGINT,
    in_rate            NUMERIC(8,4) DEFAULT 0,
    out_rate           NUMERIC(8,4) DEFAULT 0,
    keep_rate          NUMERIC(8,4) DEFAULT 0,
    keep_rate_net      NUMERIC(8,4) DEFAULT 0,
    first_order_date   DATE,
    last_order_date    DATE,
    updated_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (act_id, snapshot_date)
);
ALTER TABLE fact_act_profit ADD COLUMN IF NOT EXISTS pure_income_fen BIGINT;
CREATE INDEX IF NOT EXISTS idx_act_profit_snap ON fact_act_profit (snapshot_date, keep_rate_net DESC);
CREATE INDEX IF NOT EXISTS idx_act_profit_pact ON fact_act_profit (pact_id);

-- 8. 活动佣金明细表（活动 × 佣金类型 × 方向）
--    psType 不是唯一键（200020 同时是商品差价/自卖商品差价），必须连 ps_type_str 一起看。
CREATE TABLE IF NOT EXISTS fact_act_commission (
    act_id         BIGINT NOT NULL,
    snapshot_date  DATE NOT NULL,
    direction      VARCHAR(8) NOT NULL,
    ps_type        INTEGER NOT NULL,
    ps_type_str    VARCHAR(64) NOT NULL DEFAULT '',
    amount_fen     BIGINT DEFAULT 0,
    ori_amount_fen BIGINT DEFAULT 0,
    refund_fen     BIGINT DEFAULT 0,
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (act_id, snapshot_date, direction, ps_type, ps_type_str)
);
CREATE INDEX IF NOT EXISTS idx_act_comm_snap ON fact_act_commission (snapshot_date, direction, ps_type);

-- 9. 活动商品表（活动 × 规格）
CREATE TABLE IF NOT EXISTS fact_act_goods (
    act_id        BIGINT NOT NULL,
    snapshot_date DATE NOT NULL,
    goods_id      BIGINT,
    act_goods_id  BIGINT NOT NULL,
    goods_name    TEXT,
    unit          TEXT NOT NULL DEFAULT '',
    buy_count     INTEGER DEFAULT 0,
    refund_num    INTEGER DEFAULT 0,
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (act_id, snapshot_date, act_goods_id, unit)
);
CREATE INDEX IF NOT EXISTS idx_act_goods_goods ON fact_act_goods (snapshot_date, goods_id);

-- ================= 4张成品报表宽表 (DM层) =================

-- 宽表1: 活动经营数据报表
CREATE TABLE IF NOT EXISTS dm_activity_daily (
    stat_date           DATE NOT NULL,
    act_id              BIGINT NOT NULL,
    activity_name       TEXT,
    publish_time        TIMESTAMP,
    activity_status     INTEGER,
    supplier_name       VARCHAR(255),
    category_l1         VARCHAR(64),
    help_act_count      INTEGER DEFAULT 0,
    buyer_count         INTEGER DEFAULT 0,
    order_count         INTEGER DEFAULT 0,
    gmv_yuan            NUMERIC(12,2) DEFAULT 0,
    refund_yuan         NUMERIC(12,2) DEFAULT 0,
    uv_delta            INTEGER DEFAULT 0,
    conversion_rate     NUMERIC(8,4) DEFAULT 0,
    repurchase_rate     NUMERIC(8,4) DEFAULT 0,
    top3_leaders        TEXT,
    only_refund_cnt     INTEGER DEFAULT 0,
    return_refund_cnt   INTEGER DEFAULT 0,
    exchange_cnt        INTEGER DEFAULT 0,
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (stat_date, act_id)
);

-- 宽表2: 商品销售数据报表
CREATE TABLE IF NOT EXISTS dm_goods_daily (
    stat_date           DATE NOT NULL,
    goods_id            BIGINT NOT NULL,
    goods_name          TEXT,
    sales_rank          INTEGER DEFAULT 0,
    buy_quantity        INTEGER DEFAULT 0,
    gmv_yuan            NUMERIC(12,2) DEFAULT 0,
    buyer_count         INTEGER DEFAULT 0,
    order_count         INTEGER DEFAULT 0,
    repeat_buyer_count  INTEGER DEFAULT 0,
    repurchase_rate     NUMERIC(8,4) DEFAULT 0,
    uv                  INTEGER DEFAULT 0,
    conversion_rate     NUMERIC(8,4) DEFAULT 0,
    refund_yuan         NUMERIC(12,2) DEFAULT 0,
    return_refund_cnt   INTEGER DEFAULT 0,
    only_refund_cnt     INTEGER DEFAULT 0,
    exchange_cnt        INTEGER DEFAULT 0,
    refund_rate         NUMERIC(8,4) DEFAULT 0,
    wish_count          INTEGER DEFAULT 0,
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (stat_date, goods_id)
);

-- 宽表3: 团长开团明细数据报表
CREATE TABLE IF NOT EXISTS dm_leader_act_daily (
    stat_date           DATE NOT NULL,
    leader_gh_id        VARCHAR(64) NOT NULL,
    leader_name         VARCHAR(255),
    parent_act_id       BIGINT,
    activity_name       TEXT,
    child_act_id        BIGINT NOT NULL,
    open_time           TIMESTAMP,
    buyer_count         INTEGER DEFAULT 0,
    order_count         INTEGER DEFAULT 0,
    gmv_yuan            NUMERIC(12,2) DEFAULT 0,
    avg_order_yuan      NUMERIC(12,2) DEFAULT 0,
    refund_yuan         NUMERIC(12,2) DEFAULT 0,
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (stat_date, leader_gh_id, child_act_id)
);

-- 宽表4: 团长帮卖数据报表
CREATE TABLE IF NOT EXISTS dm_leader_daily (
    stat_date           DATE NOT NULL,
    leader_gh_id        VARCHAR(64) NOT NULL,
    leader_name         VARCHAR(255),
    user_nick_name      VARCHAR(255),
    create_relation_time TIMESTAMP,
    fans_num            INTEGER DEFAULT 0,
    province            VARCHAR(64),
    city                VARCHAR(64),
    latest_help_sale_time TIMESTAMP,
    open_count          INTEGER DEFAULT 0,
    paid_act_count      INTEGER DEFAULT 0,
    order_count         INTEGER DEFAULT 0,
    buyer_count         INTEGER DEFAULT 0,
    gmv_yuan            NUMERIC(12,2) DEFAULT 0,
    net_gmv_yuan        NUMERIC(12,2) DEFAULT 0,
    avg_order_yuan      NUMERIC(12,2) DEFAULT 0,
    top3_acts           TEXT,
    open_hour_dist      TEXT,
    eval_activity       VARCHAR(16),
    eval_order          VARCHAR(16),
    eval_gmv            VARCHAR(16),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (stat_date, leader_gh_id)
);

-- ================= 看板视图 =================
-- 口径说明（2026-12-20 修订，用户拍板）：
--  1. 每场团取「它自己最新的一次快照」(v_act_latest)，而不是全局 MAX(snapshot_date)。
--     旧写法在每天 08:10 之后（只刷近 2 天活动的快照）会让全站只剩 ~380 场团，
--     直到 23:40 全量重算前，所有看板的利润口径都是残缺的。
--  2. 利润统一用平台活动详情 activityStatInfo.pureIncome（pure_income_fen）：
--     自营/帮卖都适用，已经扣过接龙活动服务费、商品差价、利润推荐佣金等平台扣项，
--     不再额外扣 0.6% 通道费。旧快照没有 pure_income_fen 时才退回旧口径
--     income_fen − 0.6% × gmv_fen。
--  3. 先 drop 再建：fact_act_profit 新增列后 v_act_latest 的 p.* 列顺序会变，
--     直接 CREATE OR REPLACE 会报 cannot change name of view column。
DROP VIEW IF EXISTS v_board_act, v_board_daily, v_board_goods, v_board_leader, v_act_latest CASCADE;
CREATE OR REPLACE VIEW v_act_latest AS
SELECT DISTINCT ON (p.act_id)
    p.*,
    CASE WHEN p.net_fen > 0
         THEN COALESCE(p.pure_income_fen::numeric, p.income_fen::numeric - 0.006 * p.gmv_fen) / p.net_fen
         ELSE 0 END AS keep_real
FROM fact_act_profit p
ORDER BY p.act_id, p.snapshot_date DESC;

CREATE OR REPLACE VIEW v_board_act AS
WITH med AS (
    SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY keep_real::double precision) AS median_keep
    FROM v_act_latest WHERE net_fen > 0
)
SELECT
    p.act_id,
    p.pact_id,
    p.act_name,
    p.owner_name,
    p.supplier_name,
    p.first_order_date AS open_date,
    p.last_order_date,
    ROUND(p.gmv_fen::numeric / 100.0, 2) AS gmv_yuan,
    ROUND(p.refund_fen::numeric / 100.0, 2) AS refund_yuan,
    ROUND(p.net_fen::numeric / 100.0, 2) AS net_yuan,
    CASE WHEN p.gmv_fen > 0 THEN ROUND((p.refund_fen::numeric / p.gmv_fen::numeric) * 100, 2) ELSE 0 END AS refund_rate_pct,
    p.order_count,
    p.goods_count,
    ROUND(p.commission_in_fen::numeric / 100.0, 2) AS commission_in_yuan,
    ROUND(p.commission_out_fen::numeric / 100.0, 2) AS commission_out_yuan,
    ROUND(COALESCE(p.pure_income_fen::numeric, p.income_fen::numeric - 0.006 * p.gmv_fen) / 100.0, 2) AS income_yuan,
    ROUND(p.in_rate * 100, 2) AS in_rate_pct,
    ROUND(p.out_rate * 100, 2) AS out_rate_pct,
    ROUND(p.keep_rate * 100, 2) AS keep_pct,
    ROUND(p.keep_real * 100, 2) AS real_keep_pct,
    CASE
        WHEN p.net_fen <= 0 THEN '无成交'
        WHEN p.keep_real >= 0.06 THEN '值得开'
        WHEN p.keep_real >= 0.03 THEN '一般'
        ELSE '别碰'
    END AS verdict,
    CASE
        WHEN p.net_fen > 0 THEN ROUND(((p.keep_real::double precision - med.median_keep))::numeric * 100, 2)
        ELSE NULL::numeric
    END AS vs_median_pct
FROM v_act_latest p
CROSS JOIN med
ORDER BY p.net_fen DESC;

CREATE OR REPLACE VIEW v_board_daily AS
WITH o AS (
    SELECT
        order_date AS stat_date,
        SUM(line_amount_fen) AS gmv_fen,
        SUM(refund_amount_fen) AS refund_fen,
        COUNT(DISTINCT order_no) AS order_count,
        COUNT(DISTINCT uid) AS buyer_count
    FROM fact_orders
    WHERE order_date IS NOT NULL
    GROUP BY order_date
),
act_day AS (
    SELECT
        order_date,
        act_id,
        SUM(line_amount_fen) AS gmv_fen,
        SUM(line_amount_fen - refund_amount_fen) AS net_fen
    FROM fact_orders
    WHERE act_id IS NOT NULL
    GROUP BY order_date, act_id
),
sim AS (
    SELECT
        ad.order_date AS stat_date,
        SUM(ad.net_fen) AS sim_net_fen,
        SUM(ad.net_fen * COALESCE(p.keep_real, 0)) AS sim_income_fen,
        SUM(ad.net_fen * COALESCE(p.keep_real, 0)) AS sim_real_fen
    FROM act_day ad
    LEFT JOIN v_act_latest p ON p.act_id = ad.act_id
    GROUP BY ad.order_date
)
SELECT
    o.stat_date,
    ROUND(o.gmv_fen / 100.0, 2) AS gmv_yuan,
    ROUND(o.refund_fen / 100.0, 2) AS refund_yuan,
    ROUND((o.gmv_fen - o.refund_fen) / 100.0, 2) AS net_yuan,
    o.order_count,
    o.buyer_count,
    ROUND(COALESCE(s.sim_income_fen, 0) / 100.0, 2) AS est_income_yuan,
    ROUND(COALESCE(s.sim_real_fen, 0) / 100.0, 2) AS est_real_yuan,
    CASE WHEN COALESCE(s.sim_net_fen, 0) > 0 THEN ROUND((s.sim_income_fen / s.sim_net_fen) * 100, 2) ELSE 0 END AS est_keep_pct,
    CASE WHEN COALESCE(s.sim_net_fen, 0) > 0 THEN ROUND((s.sim_real_fen / s.sim_net_fen) * 100, 2) ELSE 0 END AS est_real_pct,
    CASE WHEN o.gmv_fen > 0 THEN ROUND((o.refund_fen / o.gmv_fen) * 100, 2) ELSE 0 END AS refund_rate_pct
FROM o
LEFT JOIN sim s ON s.stat_date = o.stat_date
ORDER BY o.stat_date DESC;

CREATE OR REPLACE VIEW v_board_goods AS
WITH gs AS (
    SELECT g.goods_id, g.act_id, SUM(g.buy_count) AS cnt
    FROM fact_act_goods g
    JOIN v_act_latest l ON l.act_id = g.act_id AND l.snapshot_date = g.snapshot_date
    GROUP BY g.goods_id, g.act_id
),
tot AS (
    SELECT act_id, SUM(cnt) AS total FROM gs GROUP BY act_id
),
sh AS (
    SELECT gs.goods_id, gs.act_id, gs.cnt,
           CASE WHEN tot.total > 0 THEN gs.cnt::numeric / tot.total ELSE 0 END AS w
    FROM gs
    JOIN tot USING (act_id)
),
gname AS (
    SELECT g.goods_id, MAX(g.goods_name) AS goods_name
    FROM fact_act_goods g
    JOIN v_act_latest l ON l.act_id = g.act_id AND l.snapshot_date = g.snapshot_date
    GROUP BY g.goods_id
)
SELECT
    sh.goods_id,
    MAX(gn.goods_name) AS goods_name,
    MAX(p.supplier_name::text) AS supplier_name,
    COUNT(DISTINCT sh.act_id) AS act_count,
    SUM(sh.cnt) AS buy_count,
    ROUND(SUM(p.net_fen::numeric * sh.w) / 100.0, 2) AS net_yuan,
    ROUND(SUM(COALESCE(p.pure_income_fen::numeric, p.income_fen::numeric - 0.006 * p.gmv_fen) * sh.w) / 100.0, 2) AS income_yuan,
    CASE WHEN SUM(p.net_fen::numeric * sh.w) > 0
         THEN ROUND((SUM(p.net_fen::numeric * sh.w * p.keep_real) / SUM(p.net_fen::numeric * sh.w)) * 100, 2)
         ELSE 0 END AS real_keep_pct,
    MAX(p.last_order_date) AS last_order_date
FROM sh
JOIN v_act_latest p ON p.act_id = sh.act_id
LEFT JOIN gname gn ON gn.goods_id = sh.goods_id
GROUP BY sh.goods_id
ORDER BY ROUND(SUM(p.net_fen::numeric * sh.w) / 100.0, 2) DESC;

CREATE OR REPLACE VIEW v_board_leader AS
SELECT
    fo.pgh_id AS leader_gh_id,
    MAX(fo.superior_gh_name::text) AS leader_name,
    COUNT(DISTINCT fo.act_id) AS act_count,
    COUNT(DISTINCT fo.order_no) AS order_count,
    ROUND(SUM(fo.line_amount_fen) / 100.0, 2) AS gmv_yuan,
    ROUND(SUM(fo.refund_amount_fen) / 100.0, 2) AS refund_yuan,
    ROUND(SUM(fo.line_amount_fen - fo.refund_amount_fen) / 100.0, 2) AS net_yuan,
    CASE WHEN SUM(fo.line_amount_fen) > 0 THEN ROUND((SUM(fo.refund_amount_fen) / SUM(fo.line_amount_fen)) * 100, 2) ELSE 0 END AS refund_rate_pct,
    ROUND(SUM((fo.line_amount_fen - fo.refund_amount_fen)::numeric * COALESCE(p.out_rate, 0)) / 100.0, 2) AS est_commission_paid_yuan,
    CASE WHEN SUM(fo.line_amount_fen - fo.refund_amount_fen) > 0
         THEN ROUND((SUM((fo.line_amount_fen - fo.refund_amount_fen)::numeric * COALESCE(p.out_rate, 0)) / SUM(fo.line_amount_fen - fo.refund_amount_fen)) * 100, 2)
         ELSE 0 END AS est_out_rate_pct,
    MAX(fo.order_date) AS last_order_date
FROM fact_orders fo
LEFT JOIN v_act_latest p ON p.act_id = fo.act_id
WHERE fo.pgh_id IS NOT NULL AND fo.pgh_id::text <> ''
GROUP BY fo.pgh_id
ORDER BY ROUND(SUM(fo.line_amount_fen - fo.refund_amount_fen) / 100.0, 2) DESC;
