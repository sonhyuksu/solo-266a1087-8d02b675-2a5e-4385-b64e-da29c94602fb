# 日志巡检平台（Flask + 独立 Worker + Docker Compose）

值班员在网页上选择样例日志目录并启动巡检，随后逐条查看命中的错误行及其
文件位置，也可以查看巡检脚本的完整输出。网页服务与巡检执行进程相互独立：
**只重启网页服务时，已受理的巡检会继续执行**；重新打开目录也能找回最近
一次巡检（包括网页停机期间结束的任务），补看停机期间产生的输出。

## 目录结构

```
.
├── app/
│   ├── main.py            # Flask 网页：页面与 REST API
│   ├── worker.py          # 巡检 worker（独立进程/容器，轮询并执行任务）
│   ├── storage.py         # SQLite 持久化（WAL，网页与 worker 共享）
│   ├── templates/         # index.html（目录选择）、task.html（任务详情）
│   ├── static/            # 前端 CSS/JS（轮询、逐条翻页、增量输出）
│   └── _flask_shim.py     # 仅本地无 Flask 时使用的最小兼容垫片（不进容器）
├── scripts/
│   ├── inspect_logs.py    # 样例巡检脚本：可放慢、可中途报错退出
│   └── make_samples.py    # 重新生成 samples/ 样例日志
├── tests/
│   └── test_scheduling.py # 调度规则端到端测试（标准库，python -I 运行）
├── samples/               # 样例日志目录（只读挂载到容器 /logs）
├── data/                  # 运行期数据（SQLite + 完整输出），git 已忽略
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
├── run_local.py           # 本地无 Flask 时的网页入口（加载垫片）
└── run_local.sh           # 本地一键启动网页 + worker
```

## 快速开始（Docker Compose）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
```

compose 启动两个服务，共用同一镜像和同一个数据卷 `inspector-data`：

| 服务   | 职责                          | 重启策略         |
|--------|-------------------------------|------------------|
| web    | Flask（waitress）网页与 API   | unless-stopped   |
| worker | 轮询任务并执行巡检脚本        | unless-stopped   |

关键设计：**web 与 worker 是两个独立容器**。`docker compose restart web`
只会重启网页，worker 照常执行；任务状态写入共享卷里的 SQLite，完整输出
写入共享卷里的 `data/outputs/<任务号>.log`，网页回来后全部可查。

## 本地运行（机器上没有 Docker / Flask 时）

业务代码基于 Flask 编写；为便于在只有 Python 标准库的环境验证，仓库附带
一个最小 Flask 垫片，行为对 `app/main.py` 透明：

```bash
./run_local.sh                 # 同时启动 worker 与网页
# 或分别启动：
python3 -I app/worker.py
python3 -I run_local.py        # http://127.0.0.1:8000
```

> 垫片仅用于本地测试，容器内使用 `requirements.txt` 中的真实 Flask + waitress。

## 使用流程

1. 首页列出日志根目录下所有含 `.log/.txt` 的目录，并显示每个目录**最近一次
   巡检**的状态与任务号（没有任务号也能从这里找回）。
2. 勾选一个或多个目录（表头可全选），点击“启动巡检”**一次提交多项巡检**，可设置：
   - **每行扫描停顿（秒）**：放慢扫描，方便观察实时输出；
   - **第 N 个命中后报错退出**：填写正整数即可模拟脚本中途失败（退出码 3）；
   - **命中正则**：默认 `ERROR|FATAL|Exception`。
3. 批量入队后页面列出每个任务号与排队状态；单项提交会自动跳转任务详情页。
4. 进入任务详情页：
   - 任务状态、退出码、错误信息、开始/结束时间、命中总数；
   - 因目录重叠排队时，**“阻挡任务”一栏显示阻挡开扫的任务号**（可点击跳转）；
   - 命中错误行逐条浏览（上一条/下一条/跳转，支持键盘 ← →），显示
     `相对文件路径:行号` 和原始行内容；
   - 完整输出区每 1.5 秒增量拉取并自动滚动；任务结束后停止轮询。

## 调度规则（worker）

- **并发上限**：单个 worker 最多同时执行 **2** 项巡检（环境变量
  `WORKER_MAX_CONCURRENT`，默认 2）；互不重叠的目录同时扫。
- **重叠判定**：按任务登记的**实际路径**（resolve 后的绝对路径，按路径分量
  比较）判定，同一目录或父子目录即重叠；仅字符串前缀相似（如 `a` 与 `a-b`）
  不算重叠。
- **串行顺序**：重叠任务按**入队先后**（任务自增 id）串行。每次调度按入队
  顺序逐个考察 pending 任务，只要与任一运行中任务或更早排队任务重叠就跳过，
  被跳过的任务继续“占位”，后面的任务不能越队先跑。
- **名额释放**：巡检脚本退出（正常结束或报错）才释放名额，随后立即重新调度，
  后续任务无论前序成功失败都会继续。
- **重启恢复**：worker 重启时把残留 `running` 的任务用**原任务号**重置为
  `pending` 重新排队；任务 id 不变，因此仍按原入队次序判断冲突。

## 需求与实现对照

| 需求 | 实现方式 |
|------|----------|
| 目录页一次提交多项巡检 | 表格勾选多个目录，`POST /api/tasks` 支持 `log_dirs` 数组，逐项入队并返回任务号 |
| 互不重叠目录同时扫，单 worker 最多 2 项 | worker 以线程池方式执行，`storage.claim_eligible_tasks` 在事务内按规则认领，`WORKER_MAX_CONCURRENT=2` |
| 同目录/父子目录按实际路径判定重叠 | `storage.dirs_overlap` 比较 resolve 后路径的分量；创建任务时登记 `Path.resolve()` 绝对路径 |
| 重叠任务按入队先后串行，不能越队 | 认领时按 `id` 升序扫描 pending，被跳过任务的目录加入占位集合，后续任务须让行 |
| 等待时详情显示阻挡任务号 | `storage.find_blocker` 计算阻挡者，API 与详情页展示 `blocked_by` 任务号及目录 |
| 脚本退出才释放名额，成功/失败都放行后续 | 线程在 `run_task` 内 `proc.wait()` 到脚本退出才结束；主循环回收线程即释放名额 |
| 各任务按原任务号查看命中与完整输出 | `hits` 表与 `data/outputs/<任务号>.log` 均按任务号隔离 |
| worker 重启后原任务号重新排队、次序不变 | `storage.reset_interrupted` 重置残留 running（id/task_no 不变），认领仍按 id 顺序 |
| 网页选目录启动巡检 | `GET /` 列目录；`POST /api/tasks` 创建任务 |
| 逐步查看命中错误行及位置 | worker 解析脚本 `HIT\t文件\t行号\t内容` 协议写入 `hits` 表；`GET /api/tasks/<no>/hits` 分页，前端逐条翻页 |
| 只重启网页，巡检继续 | 巡检在独立 worker 进程/容器执行，网页只读写 SQLite，不执行脚本 |
| 重开目录找回最近一次巡检（哪怕没记住任务号） | `GET /api/tasks/latest?log_dir=...`，首页对每个目录自动查询并给链接 |
| 补看网页停机期间的输出 | 输出由 worker 实时落盘；`GET /api/tasks/<no>/output?tail=<字节偏移>` 支持断点续拉 |
| 退出状态和完整输出可查（含停机期间结束的任务） | `tasks.exit_code/status/error/ended_at` 持久化；输出文件与状态均在共享数据卷 |
| 样例脚本可放慢、可中途报错 | `inspect_logs.py` 读取 `INSPECT_DELAY`、`INSPECT_FAIL_AT` 环境变量，失败时退出码 3 |

## REST API 摘要

| 方法 | 路径 | 说明 |
|------|------|------|
| GET  | `/api/directories` | 列出可选日志目录 |
| POST | `/api/tasks` | 创建巡检任务，body 可为 `{log_dir, ...}` 单项或 `{log_dirs: [...], ...}` 批量；每次都创建新任务并按入队顺序排队 |
| GET  | `/api/tasks/latest?log_dir=` | 某目录（或全局）最近一次任务 |
| GET  | `/api/tasks/<task_no>` | 任务状态、退出码、错误、命中数、`blocked_by`（排队重叠时的阻挡任务号） |
| GET  | `/api/tasks/<task_no>/hits?limit=&offset=` | 命中行分页 |
| GET  | `/api/tasks/<task_no>/output?tail=<字节>` | 完整输出；带 `tail` 时从字节偏移增量返回 |
| GET  | `/healthz` | 健康检查 |

## 任务状态机

```
pending ──worker 认领（有名额且无目录重叠）──▶ running ──退出码 0──▶ done
                                                                 ├──非 0 退出──▶ failed（exit_code/error 可查）
                                                                 └──执行异常───▶ error
pending 且目录重叠：blocked_by 指向阻挡任务，阻挡结束后自动开扫
worker 启动时：残留 running ──重置──▶ pending（原任务号、原入队次序，重新扫描）
```

## 端到端测试

```bash
python3 -I tests/test_scheduling.py
```

覆盖并发上限、父子目录串行、阻挡任务号、报错释放名额、worker 重启恢复与
批量提交（使用临时目录，不污染 samples/ 与 data/）。

## 重新生成样例日志

```bash
python3 scripts/make_samples.py
```
