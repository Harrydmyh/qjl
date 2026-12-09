"""PostgreSQL connection, schema initialization, and batch UPSERT helpers."""
from contextlib import contextmanager
from pathlib import Path
import time
import psycopg2
from psycopg2.extras import execute_values

from .config import DATABASE_URL, get_logger

log = get_logger("qjl_dw.db")
SCHEMA_PATH = Path(__file__).resolve().parent / "schema.sql"


@contextmanager
def get_conn():
    conn = psycopg2.connect(DATABASE_URL)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_schema():
    sql = SCHEMA_PATH.read_text(encoding="utf-8")
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(sql)
    log.info("Database schema initialized/verified successfully.")


def upsert_batch(sql: str, rows: list[tuple], page_size: int = 500) -> int:
    if not rows:
        return 0
    with get_conn() as conn:
        with conn.cursor() as cur:
            execute_values(cur, sql, rows, page_size=page_size)
    return len(rows)


def start_job_run(job_name: str) -> int:
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO etl_job_runs (job_name, status) VALUES (%s, 'RUNNING') RETURNING id",
                (job_name,),
            )
            return cur.fetchone()[0]


def finish_job_run(run_id: int, status: str, started_ts: float, rows_affected: int = 0, detail: str = ""):
    duration_ms = int((time.time() - started_ts) * 1000)
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE etl_job_runs
                SET status = %s, finished_at = NOW(), duration_ms = %s,
                    rows_affected = %s, detail = %s
                WHERE id = %s
                """,
                (status, duration_ms, rows_affected, (detail or "")[:4000], run_id),
            )
