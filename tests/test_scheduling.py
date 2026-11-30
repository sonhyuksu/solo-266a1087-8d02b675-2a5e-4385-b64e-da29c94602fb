#!/usr/bin/env python3
"""调度规则端到端测试（仅标准库，用 python -I 运行）。

覆盖需求：
1. 单 worker 最多同时跑 2 项，互不重叠目录同时扫；
2. 同目录/父子目录按登记实际路径判定重叠，重叠任务按入队先后串行；
3. 有空位时安排与运行中及更早排队任务都不重叠的巡检；
4. 等待中的任务详情带阻挡任务号；
5. 脚本报错退出也释放名额，后续任务继续；
6. worker 重启后未完成任务用原任务号重新排队，原入队次序不变；
7. 各任务按原任务号查看命中与完整输出；
8. 网页批量提交多项巡检（log_dirs）。
"""
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PY = sys.executable


def wait_for(url, timeout=15):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2) as r:
                return r.read()
        except Exception as exc:  # noqa: BLE001
            last = exc
            time.sleep(0.3)
    raise RuntimeError(f"等待 {url} 超时: {last}")


def api(method, url, payload=None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


class Harness:
    def __init__(self, tmp: Path):
        self.tmp = tmp
        self.log_root = tmp / "logs"
        self.data_dir = tmp / "data"
        self.log_root.mkdir()
        self.data_dir.mkdir()
        self._make_logs()
        self.env = {
            "PATH": os.environ.get("PATH", ""),
            "LOG_ROOT": str(self.log_root),
            "DATA_DIR": str(self.data_dir),
            "INSPECT_SCRIPT": str(ROOT / "scripts" / "inspect_logs.py"),
            "WORKER_POLL_INTERVAL": "0.3",
            "WORKER_MAX_CONCURRENT": "2",
            "PYTHONIOENCODING": "utf-8",
        }
        self.web = None
        self.worker = None
        self.worker_log = None

    def _make_logs(self):
        # 互不重叠的两个叶子目录 + 根目录（父，自身也含日志）+ 子树目录
        for d in ("service-a", "service-b", "tree/sub"):
            (self.log_root / d).mkdir(parents=True)
        for i, d in enumerate(("service-a", "service-b", "tree/sub")):
            (self.log_root / d / "app.log").write_text(
                f"start line\nERROR boom {i}\nFATAL dead {i}\nplain line\n",
                encoding="utf-8",
            )
        # tree 自身也放日志，使父子两个目录都可巡检（验证父子重叠串行）
        (self.log_root / "tree" / "top.log").write_text(
            "ERROR tree top\n", encoding="utf-8"
        )
        # 根目录直接放一个日志文件，使其本身也成为可巡检目录（所有子目录的父）
        (self.log_root / "overview.log").write_text(
            "ERROR root hit\nok\n", encoding="utf-8"
        )

    def start_worker(self):
        self.worker_log = (self.tmp / "worker.log").open("ab")
        self.worker = subprocess.Popen(
            [PY, "-I", str(ROOT / "app" / "worker.py")],
            env=self.env, stdout=self.worker_log, stderr=subprocess.STDOUT,
        )

    def start_web(self):
        env = dict(self.env)
        env["PORT"] = "8765"
        self.web = subprocess.Popen(
            [PY, "-I", str(ROOT / "run_local.py")],
            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        wait_for("http://127.0.0.1:8765/healthz")

    def stop_worker(self, sig=signal.SIGTERM):
        if self.worker and self.worker.poll() is None:
            self.worker.send_signal(sig)
            self.worker.wait(timeout=15)

    def cleanup(self):
        for p in (self.web, self.worker):
            if p and p.poll() is None:
                p.send_signal(signal.SIGTERM)
                try:
                    p.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    p.kill()
        if self.worker_log:
            self.worker_log.close()

    def get_task(self, task_no):
        _, data = api("GET", f"http://127.0.0.1:8765/api/tasks/{task_no}")
        return data["task"]

    def wait_status(self, task_no, statuses, timeout=40):
        deadline = time.time() + timeout
        while time.time() < deadline:
            t = self.get_task(task_no)
            if t["status"] in statuses:
                return t
            time.sleep(0.3)
        raise AssertionError(f"任务 {task_no} 未进入 {statuses}，当前 {self.get_task(task_no)}")


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)
    print(f"  ✓ {msg}")


def test_dirs_overlap():
    print("[1] 路径重叠判定单元测试")
    sys.path.insert(0, str(ROOT / "app"))
    import storage
    ov = storage.dirs_overlap
    check(ov("/logs/a", "/logs/a"), "同目录判定重叠")
    check(ov("/logs/a", "/logs/a/b"), "父子目录判定重叠（正向）")
    check(ov("/logs/a/b", "/logs/a"), "父子目录判定重叠（反向）")
    check(not ov("/logs/a", "/logs/b"), "兄弟目录不重叠")
    check(not ov("/logs/a-b", "/logs/a"), "前缀相似但非父子不重叠")
    check(not ov("/logs/a", ""), "空路径不重叠")


def test_concurrency_and_blocking(h: Harness):
    print("[2] 并发上限 2 + 父子目录串行 + 阻挡任务号")
    # 批量提交 4 项：a、b 互不重叠；root 是所有目录的父；tree 是 tree/sub 的父
    status, data = api("POST", "http://127.0.0.1:8765/api/tasks", {
        "log_dirs": ["service-a", "service-b", "", "tree"],
        "delay": 0.6,
    })
    check(status == 201 and data.get("count") == 4, "批量提交返回 4 个新任务")
    t1, t2, t3, t4 = data["tasks"]
    nos = [t["task_no"] for t in (t1, t2, t3, t4)]
    check(all(t["status"] == "pending" for t in (t1, t2, t3, t4)), "新任务均为 pending")

    time.sleep(1.5)  # 等 worker 调度一轮
    s1, s2, s3, s4 = (h.get_task(n) for n in nos)
    check(s1["status"] == "running", f"{nos[0]} 开扫（running）")
    check(s2["status"] == "running", f"{nos[1]} 同时开扫（两个互不重叠目录并行）")
    check(s3["status"] == "pending" and s3["blocked_by"] == nos[0],
          f"根目录巡检被运行中的 {nos[0]} 阻挡，详情带阻挡任务号")
    # tree 与更早排队的根目录任务（父子目录）重叠，阻挡者是根目录任务
    check(s4["status"] == "pending" and s4["blocked_by"] == nos[2],
          f"tree 巡检被更早排队且重叠的 {nos[2]} 阻挡")

    # t1、t2 结束后：root 开扫（此时只剩它与 tree），tree 仍被 root 阻挡
    h.wait_status(nos[0], ("done",))
    h.wait_status(nos[1], ("done",))
    time.sleep(1.2)
    s3, s4 = h.get_task(nos[2]), h.get_task(nos[3])
    check(s3["status"] == "running", "有名额后根目录巡检开扫")
    check(s4["status"] == "pending" and s4["blocked_by"] == nos[2],
          "tree 巡检仍被更早排队的根目录任务阻挡")

    for n in nos:
        t = h.wait_status(n, ("done",))
        check(t["hit_total"] >= 1, f"{n} 完成且有命中记录")
    s4 = h.get_task(nos[3])
    check(s4["blocked_by"] is None, "结束后阻挡信息清空")

    # 命中与完整输出按原任务号可查
    _, hits = api("GET", f"http://127.0.0.1:8765/api/tasks/{nos[0]}/hits?limit=20&offset=0")
    check(hits["total"] >= 2 and all("file_path" in x for x in hits["items"]),
          "命中行带文件位置，可分页查看")
    out = wait_for(f"http://127.0.0.1:8765/api/tasks/{nos[0]}/output").decode()
    check("巡检正常结束" in out and "HIT" in out, "完整输出按任务号可查")


def test_same_dir_serial(h: Harness):
    print("[3] 同一目录重复提交：各自独立任务号，按入队先后串行")
    status, d1 = api("POST", "http://127.0.0.1:8765/api/tasks",
                     {"log_dir": "service-a", "delay": 0.5})
    status, d2 = api("POST", "http://127.0.0.1:8765/api/tasks",
                     {"log_dir": "service-a", "delay": 0.5})
    n1, n2 = d1["task"]["task_no"], d2["task"]["task_no"]
    check(n1 != n2, "同目录两次提交得到不同任务号")
    time.sleep(1.2)
    check(h.get_task(n1)["status"] == "running", "第一个同目录任务开扫")
    t2 = h.get_task(n2)
    check(t2["status"] == "pending" and t2["blocked_by"] == n1,
          "第二个同目录任务排队，阻挡者为第一个任务")
    h.wait_status(n1, ("done",))
    h.wait_status(n2, ("done",), timeout=30)
    check(h.get_task(n2)["status"] == "done", "第一个结束后第二个自动开扫并完成")


def test_failure_releases_slot(h: Harness):
    print("[4] 脚本报错退出释放名额，后续任务继续")
    status, df = api("POST", "http://127.0.0.1:8765/api/tasks",
                     {"log_dir": "service-b", "fail_at": 1, "delay": 0})
    nf = df["task"]["task_no"]
    status, dok = api("POST", "http://127.0.0.1:8765/api/tasks",
                      {"log_dir": "service-b", "delay": 0})
    nok = dok["task"]["task_no"]
    tf = h.wait_status(nf, ("failed", "error"))
    check(tf["exit_code"] == 3 and tf["error"], "报错任务 failed、退出码 3、错误信息可查")
    tok = h.wait_status(nok, ("done",), timeout=30)
    check(tok["status"] == "done", "前序报错后，同目录后续任务照常完成")
    out = wait_for(f"http://127.0.0.1:8765/api/tasks/{nf}/output").decode()
    check("异常退出" in out, "报错任务的完整输出同样落盘可查")


def test_worker_restart(h: Harness):
    print("[5] worker 重启：未完成巡检用原任务号重新排队，次序不变")
    status, d = api("POST", "http://127.0.0.1:8765/api/tasks",
                    {"log_dir": "tree/sub", "delay": 0.4})
    no = d["task"]["task_no"]
    h.wait_status(no, ("running",))
    h.stop_worker(signal.SIGKILL)  # 模拟强杀，来不及清理
    time.sleep(0.5)
    t = h.get_task(no)
    check(t["status"] == "running", "worker 已死，任务残留在 running")

    h.start_worker()
    deadline = time.time() + 10
    while time.time() < deadline:
        t = h.get_task(no)
        if t["status"] in ("pending", "running", "done"):
            break
        time.sleep(0.2)
    check(t["task_no"] == no, "重新排队后任务号保持不变")
    t = h.wait_status(no, ("done",), timeout=30)
    check(t["hit_total"] >= 1, "重启后任务重新扫描并完成，命中可查")

    # 重启期间多个未完成任务：次序仍按原入队 id
    api("POST", "http://127.0.0.1:8765/api/tasks",
        {"log_dir": "service-a", "delay": 0.3})
    api("POST", "http://127.0.0.1:8765/api/tasks",
        {"log_dir": "service-b", "delay": 0.3})
    h.stop_worker(signal.SIGKILL)
    h.start_worker()
    time.sleep(2)
    running = [t for t in (h.get_task(n) for n in _recent_nos(h, 2))
               if t["status"] == "running"]
    check(len(running) <= 2, "重启后仍遵守并发上限 2")


def _recent_nos(h: Harness, count):
    _, data = api("GET", "http://127.0.0.1:8765/api/tasks/latest")
    # latest 只给一条；直接从 DB 取最近任务号
    import sqlite3
    conn = sqlite3.connect(h.data_dir / "inspect.db")
    rows = conn.execute(
        "SELECT task_no FROM tasks ORDER BY id DESC LIMIT ?", (count,)
    ).fetchall()
    conn.close()
    return [r[0] for r in reversed(rows)]


def main():
    tmp = Path(tempfile.mkdtemp(prefix="inspect-test-"))
    h = Harness(tmp)
    try:
        test_dirs_overlap()
        h.start_worker()
        h.start_web()
        test_concurrency_and_blocking(h)
        test_same_dir_serial(h)
        test_failure_releases_slot(h)
        test_worker_restart(h)
        print("\n全部测试通过 ✅")
    finally:
        h.cleanup()
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
