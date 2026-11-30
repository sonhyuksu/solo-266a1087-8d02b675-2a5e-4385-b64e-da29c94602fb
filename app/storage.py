"""SQLite 持久化层。

网页进程与巡检 worker 进程通过同一个 SQLite 文件共享任务状态，
因此网页服务重启（甚至停机）不会影响 worker 对任务状态的更新。
"""
import sqlite3
import json
import os
import threading
import time
import uuid
from pathlib import Path

_DATA_DIR = Path(os.environ.get("DATA_DIR",
                                Path(__file__).resolve().parent.parent / "data"))
DB_PATH = _DATA_DIR / "inspect.db"
OUTPUT_DIR = _DATA_DIR / "outputs"

ACTIVE_STATUSES = ("pending", "running")
TERMINAL_STATUSES = ("done", "failed", "error")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_no TEXT UNIQUE NOT NULL,
    log_dir TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('pending','running','done','failed','error')),
    exit_code INTEGER,
    error TEXT,
    created_at REAL NOT NULL,
    started_at REAL,
    ended_at REAL,
    heartbeat_at REAL,
    pid INTEGER,
    output_file TEXT,
    params TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS hits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL,
    seq INTEGER NOT NULL,
    file_path TEXT NOT NULL,
    line_no INTEGER NOT NULL,
    content TEXT NOT NULL,
    FOREIGN KEY(task_id) REFERENCES tasks(id)
);

-- 任务按入队顺序（自增 id）调度；同目录允许排队多个巡检，由 worker 串行化。
CREATE INDEX IF NOT EXISTS idx_tasks_created ON tasks(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_hits_task ON hits(task_id, seq);
"""

# 旧版本用部分唯一索引限制“同目录只允许一个未结束任务”，新规则允许同目录
# 排队多个巡检（按入队先后串行），启动时把旧索引迁移掉。
_LEGACY_INDEX = "idx_task_active_dir"

_local = threading.local()


def get_db() -> sqlite3.Connection:
    """每个线程持有一个独立连接（Flask 多线程请求与 worker 心跳线程都安全）。"""
    conn = getattr(_local, "conn", None)
    if conn is None:
        DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(DB_PATH, timeout=30, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA foreign_keys=ON")
        _local.conn = conn
    return conn


def close_db(_exc=None):
    conn = getattr(_local, "conn", None)
    if conn is not None:
        conn.close()
        _local.conn = None


def init_db():
    conn = get_db()
    conn.executescript(_SCHEMA)
    # 兼容旧库：缺列时补上
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(tasks)").fetchall()}
    if "params" not in cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN params TEXT NOT NULL DEFAULT '{}'")
    # 兼容旧库：移除“同目录唯一未结束任务”的部分唯一索引
    indexes = {r["name"] for r in conn.execute("PRAGMA index_list(tasks)").fetchall()}
    if _LEGACY_INDEX in indexes:
        conn.execute(f"DROP INDEX IF EXISTS {_LEGACY_INDEX}")
    conn.commit()


def new_task_no() -> str:
    return "insp-" + time.strftime("%Y%m%d%H%M%S") + "-" + uuid.uuid4().hex[:8]


def output_path_for(task_no: str) -> Path:
    return OUTPUT_DIR / f"{task_no}.log"


def dirs_overlap(dir_a: str, dir_b: str) -> bool:
    """两个已登记的实际路径是否为同一目录或父子目录。

    登记的路径在创建任务时已 resolve 为绝对真实路径，这里按路径分量判定，
    避免字符串前缀把 /logs/a-b 误判为 /logs/a 的子目录。
    """
    if not dir_a or not dir_b:
        return False
    parts_a = Path(dir_a).parts
    parts_b = Path(dir_b).parts
    short, long_ = (parts_a, parts_b) if len(parts_a) <= len(parts_b) else (parts_b, parts_a)
    return long_[: len(short)] == short


def get_task_by_no(task_no: str):
    return get_db().execute("SELECT * FROM tasks WHERE task_no=?", (task_no,)).fetchone()


def get_latest_task(log_dir: str | None = None):
    conn = get_db()
    if log_dir:
        cur = conn.execute(
            "SELECT * FROM tasks WHERE log_dir=? ORDER BY id DESC LIMIT 1", (log_dir,)
        )
    else:
        cur = conn.execute("SELECT * FROM tasks ORDER BY id DESC LIMIT 1")
    return cur.fetchone()


def create_task(log_dir: str, params: dict | None = None):
    """创建巡检任务并按入队先后排队（同一目录允许排队多个，调度时串行）。"""
    conn = get_db()
    task_no = new_task_no()
    out = output_path_for(task_no)
    conn.execute(
        "INSERT INTO tasks(task_no, log_dir, status, created_at, output_file, params) "
        "VALUES(?, ?, 'pending', ?, ?, ?)",
        (task_no, log_dir, time.time(), str(out),
         json.dumps(params or {}, ensure_ascii=False)),
    )
    conn.commit()
    out.touch()
    return get_task_by_no(task_no), True


def find_blocker(task) -> dict | None:
    """返回阻挡该 pending 任务开扫的任务信息（任务号 + 目录），无阻挡返回 None。

    阻挡者包括：正在运行的任务，以及入队更早（id 更小）的排队任务，
    只要其登记路径与本任务是同一目录或父子目录即构成阻挡。
    """
    if task is None or task["status"] != "pending":
        return None
    conn = get_db()
    rows = conn.execute(
        "SELECT task_no, log_dir FROM tasks "
        "WHERE status IN ('pending','running') AND id < ? ORDER BY id",
        (task["id"],),
    ).fetchall()
    running = conn.execute(
        "SELECT id, task_no, log_dir FROM tasks WHERE status='running' ORDER BY id"
    ).fetchall()
    # 正在运行的任务 id 可能更大（更早入队的任务先被认领），单独合并去重
    seen = {r["task_no"] for r in rows}
    candidates = list(rows) + [r for r in running if r["task_no"] not in seen]
    for row in candidates:
        if dirs_overlap(task["log_dir"], row["log_dir"]):
            return {"task_no": row["task_no"], "log_dir": row["log_dir"]}
    return None


def claim_eligible_tasks(pid: int, max_claim: int):
    """在一个事务内按调度规则认领最多 max_claim 个可立即开扫的 pending 任务。

    规则（入队先后 = 自增 id 顺序）：
    - 正在运行的任务占用名额，且其登记路径加入“占用目录”集合；
    - pending 任务按 id 升序逐个判断，与任一运行中任务或更早排队任务的
      登记路径重叠（同目录/父子目录）则跳过；
    - 不重叠且仍有名额的任务原子置为 running 并返回。
    """
    conn = get_db()
    conn.execute("BEGIN IMMEDIATE")
    try:
        running = conn.execute(
            "SELECT id, task_no, log_dir FROM tasks WHERE status='running' ORDER BY id"
        ).fetchall()
        running_dirs = [r["log_dir"] for r in running]
        free_slots = max(0, max_claim - len(running))
        claimed = []
        if free_slots:
            pending = conn.execute(
                "SELECT * FROM tasks WHERE status='pending' ORDER BY id"
            ).fetchall()
            # blocked_dirs 累积更早排队任务的目录：被跳过的任务继续占位，
            # 保证后面的任务不能越过它先跑。
            blocked_dirs = list(running_dirs)
            for row in pending:
                if free_slots == 0:
                    break
                if any(dirs_overlap(row["log_dir"], d) for d in blocked_dirs):
                    blocked_dirs.append(row["log_dir"])
                    continue
                conn.execute(
                    "UPDATE tasks SET status='running', started_at=?, pid=?, "
                    "heartbeat_at=? WHERE id=?",
                    (time.time(), pid, time.time(), row["id"]),
                )
                # 清理上一次异常中断可能残留的命中记录，重新扫描
                conn.execute("DELETE FROM hits WHERE task_id=?", (row["id"],))
                claimed.append(row["task_no"])
                blocked_dirs.append(row["log_dir"])
                free_slots -= 1
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    if not claimed:
        return []
    placeholders = ",".join("?" for _ in claimed)
    return conn.execute(
        f"SELECT * FROM tasks WHERE task_no IN ({placeholders}) ORDER BY id", claimed
    ).fetchall()


def heartbeat(task_id: int, pid: int):
    conn = get_db()
    conn.execute(
        "UPDATE tasks SET heartbeat_at=?, pid=? WHERE id=?",
        (time.time(), pid, task_id),
    )
    conn.commit()


def add_hit(task_id: int, seq: int, file_path: str, line_no: int, content: str):
    conn = get_db()
    conn.execute(
        "INSERT INTO hits(task_id, seq, file_path, line_no, content) "
        "VALUES(?,?,?,?,?)",
        (task_id, seq, file_path, line_no, content),
    )
    conn.commit()


def list_hits(task_id: int, limit: int, offset: int):
    conn = get_db()
    total = conn.execute(
        "SELECT COUNT(*) AS c FROM hits WHERE task_id=?", (task_id,)
    ).fetchone()["c"]
    rows = conn.execute(
        "SELECT * FROM hits WHERE task_id=? ORDER BY seq LIMIT ? OFFSET ?",
        (task_id, limit, offset),
    ).fetchall()
    return rows, total


def finish_task(task_id: int, status: str, exit_code: int | None, error: str | None):
    conn = get_db()
    conn.execute(
        "UPDATE tasks SET status=?, exit_code=?, error=?, ended_at=?, heartbeat_at=NULL "
        "WHERE id=?",
        (status, exit_code, error, time.time(), task_id),
    )
    conn.commit()


def reset_interrupted() -> int:
    """worker 启动时调用：把上次 worker 被强杀而残留在 running 的任务重新排队。"""
    conn = get_db()
    conn.execute("BEGIN IMMEDIATE")
    try:
        rows = conn.execute(
            "SELECT id FROM tasks WHERE status='running'"
        ).fetchall()
        ids = [r["id"] for r in rows]
        if ids:
            conn.executemany(
                "UPDATE tasks SET status='pending', pid=NULL, started_at=NULL, "
                "heartbeat_at=NULL WHERE id=?",
                [(i,) for i in ids],
            )
            conn.executemany("DELETE FROM hits WHERE task_id=?", [(i,) for i in ids])
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return len(ids)
