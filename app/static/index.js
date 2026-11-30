// 目录选择页：查询每个目录最近一次巡检，勾选多个目录批量启动巡检
const latestCells = document.querySelectorAll(".latest");
const checks = Array.from(document.querySelectorAll(".dir-check"));

function statusBadge(status) {
  return `<span class="badge badge-${status}">${status}</span>`;
}

async function loadLatest() {
  for (const cell of latestCells) {
    const rel = cell.dataset.rel;
    try {
      const q = rel ? `?log_dir=${encodeURIComponent(rel)}` : "";
      const resp = await fetch(`/api/tasks/latest${q}`);
      const data = await resp.json();
      if (data.task) {
        const t = data.task;
        cell.innerHTML =
          `<a class="link" href="/tasks/${t.task_no}">${statusBadge(t.status)}</a> ` +
          `<span style="color:#6b7280">${t.task_no}</span>`;
      } else {
        cell.innerHTML = `<span style="color:#9ca3af">从未巡检</span>`;
      }
    } catch (err) {
      cell.textContent = "查询失败";
    }
  }
}
loadLatest();

const launchCard = document.getElementById("launch-card");
const selectedCountEl = document.getElementById("selected-count");
const selectedDirsEl = document.getElementById("selected-dirs");
const startMsg = document.getElementById("start-msg");
const batchResult = document.getElementById("batch-result");
const batchResultList = document.getElementById("batch-result-list");

function selectedRels() {
  return checks.filter((c) => c.checked).map((c) => c.dataset.rel);
}

function renderSelection() {
  const picked = checks.filter((c) => c.checked);
  selectedCountEl.textContent = picked.length;
  selectedDirsEl.innerHTML = "";
  for (const c of picked) {
    const li = document.createElement("li");
    li.textContent = c.dataset.name || "(根目录)";
    selectedDirsEl.appendChild(li);
  }
  launchCard.hidden = picked.length === 0;
}

document.getElementById("check-all").addEventListener("change", (e) => {
  checks.forEach((c) => { c.checked = e.target.checked; });
  renderSelection();
  if (!e.target.checked) launchCard.hidden = true;
});

checks.forEach((c) => c.addEventListener("change", renderSelection));

// “选择并启动”：勾选该行并滚动到启动区（保留其它已勾选目录，可一起批量提交）
document.querySelectorAll(".select-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    const box = checks.find((c) => c.dataset.rel === btn.dataset.rel);
    if (box) box.checked = true;
    renderSelection();
    startMsg.textContent = "";
    batchResult.hidden = true;
    launchCard.scrollIntoView({ behavior: "smooth" });
  });
});

function taskResultLine(t) {
  const blocker = t.blocked_by
    ? ` <span class="msg err">等待中，被任务 ${t.blocked_by} 阻挡（目录重叠）</span>`
    : "";
  return `<li><a class="link" href="/tasks/${t.task_no}">${t.task_no}</a>
          <span class="badge badge-${t.status}">${t.status}</span>
          <code>${t.log_dir}</code>${blocker}</li>`;
}

document.getElementById("start-btn").addEventListener("click", async () => {
  const rels = selectedRels();
  if (!rels.length) return;
  const common = {
    delay: parseFloat(document.getElementById("delay").value || "0"),
    fail_at: parseInt(document.getElementById("fail-at").value || "0", 10),
    pattern: document.getElementById("pattern").value,
  };
  const body = rels.length === 1
    ? { ...common, log_dir: rels[0] }
    : { ...common, log_dirs: rels };
  startMsg.className = "msg";
  startMsg.textContent = "提交中…";
  try {
    const resp = await fetch("/api/tasks", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const data = await resp.json();
    if (!resp.ok) {
      startMsg.className = "msg err";
      startMsg.textContent = data.description || "启动失败";
      return;
    }
    const tasks = data.tasks || [data.task];
    startMsg.className = "msg ok";
    startMsg.textContent = `已入队 ${tasks.length} 项巡检，worker 将按目录重叠关系调度。`;
    batchResultList.innerHTML = tasks.map(taskResultLine).join("");
    batchResult.hidden = false;
    if (tasks.length === 1) {
      setTimeout(() => {
        window.location.href = `/tasks/${tasks[0].task_no}`;
      }, 800);
    }
  } catch (err) {
    startMsg.className = "msg err";
    startMsg.textContent = `请求失败: ${err}`;
  }
});
