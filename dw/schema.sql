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
    in_rate            NUMERIC(8,4) DEFAULT 0,
    out_rate           NUMERIC(8,4) DEFAULT 0,
    keep_rate          NUMERIC(8,4) DEFAULT 0,
    keep_rate_net      NUMERIC(8,4) DEFAULT 0,
    first_order_date   DATE,
    last_order_date    DATE,
    updated_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (act_id, snapshot_date)
);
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
