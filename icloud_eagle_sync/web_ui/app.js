const $ = (id) => document.getElementById(id);

let currentPlan = null;
let currentTab = "add_to_eagle";
let conflictChoices = {}; // { content_hash: "icloud" | "eagle" | "skip" }
let isBusy = false;

function formatBytes(bytes) {
  if (bytes == null || bytes < 0) return "未知";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let val = bytes;
  let i = 0;
  while (val >= 1024 && i < units.length - 1) {
    val /= 1024;
    i++;
  }
  return `${val.toFixed(i === 0 ? 0 : 1)} ${units[i]}`;
}

function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function showBanner(msg, type = "warn") {
  const el = $("banner");
  el.textContent = msg;
  el.className = `banner ${type}`;
}

function hideBanner() {
  $("banner").className = "banner hidden";
}

function setLogs(lines) {
  const box = $("log-box");
  box.textContent = lines.length ? lines.join("\n") : "准备就绪。";
  box.scrollTop = box.scrollHeight;
}

function setBusy(busy) {
  isBusy = busy;
  $("btn-scan").disabled = busy;
  $("btn-apply").disabled = busy || !currentPlan;
}

async function apiGet(url) {
  const res = await fetch(url);
  const data = await res.json();
  if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
  return data;
}

async function apiPost(url, body = {}) {
  const res = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  const data = await res.json();
  if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
  return data;
}

async function loadConfig() {
  try {
    const cfg = await apiGet("/api/config");
    $("input-icloud").value = cfg.icloud_dir || "";
    $("input-eagle").value = cfg.eagle_library || "";
    $("input-from-eagle").value = cfg.from_eagle_dirname || "_From_Eagle";
    $("select-policy").value = cfg.conflict_policy || "readable";
    $("chk-fast-size").checked = cfg.fast_size_match !== false;
    $("chk-evict").checked = Boolean(cfg.evict_after_download);
    $("chk-no-delete").checked = Boolean(cfg.no_delete);
  } catch (e) {
    console.error(e);
  }
}

async function refreshStatus() {
  const eaglePath = $("input-eagle").value.trim();
  const pillEagle = $("pill-eagle");
  const pillHelper = $("pill-helper");

  try {
    const qs = eaglePath ? `?eagle=${encodeURIComponent(eaglePath)}` : "";
    const st = await apiGet(`/api/status${qs}`);

    if (!st.eagle_running) {
      pillEagle.className = "pill";
      pillEagle.querySelector(".pill-text").textContent = "Eagle 未运行";
    } else if (eaglePath && !st.library_matches) {
      pillEagle.className = "pill warn";
      pillEagle.querySelector(".pill-text").textContent = "Eagle 已运行（当前库不匹配）";
    } else {
      pillEagle.className = "pill ok";
      pillEagle.querySelector(".pill-text").textContent = "Eagle 已就绪";
    }

    if (st.helper_running) {
      pillHelper.className = "pill ok";
      pillHelper.querySelector(".pill-text").textContent = "重命名插件在线";
    } else {
      pillHelper.className = "pill";
      pillHelper.querySelector(".pill-text").textContent = "重命名插件未开";
    }
  } catch (e) {
    pillEagle.className = "pill";
    pillEagle.querySelector(".pill-text").textContent = "状态检测失败";
  }
}

async function pickFolder(targetInputId, prompt) {
  try {
    const res = await apiPost("/api/pick-folder", { prompt });
    if (res.path) {
      $(targetInputId).value = res.path;
      if (targetInputId === "input-eagle") {
        refreshStatus();
      }
    }
  } catch (e) {
    showBanner(`选择文件夹失败: ${e.message}`, "error");
  }
}

function renderStats(plan) {
  const c = plan.counts;
  $("cnt-add-eagle").textContent = c.add_to_eagle;
  $("cnt-add-icloud").textContent = c.add_to_icloud;
  $("cnt-rename-eagle").textContent = c.rename_eagle;
  $("cnt-rename-icloud").textContent = c.rename_icloud;
  $("cnt-trash").textContent = c.trash_eagle + c.trash_icloud;
  $("cnt-conflicts").textContent = c.conflicts;
  $("cnt-download").textContent = c.needs_download;
  $("cnt-synced").textContent = c.already_synced;

  $("stats-section").classList.remove("hidden");
  $("details-section").classList.remove("hidden");

  // Auto-select first non-empty interesting tab
  const order = [
    ["conflicts", c.conflicts],
    ["add_to_eagle", c.add_to_eagle],
    ["add_to_icloud", c.add_to_icloud],
    ["rename_eagle", c.rename_eagle],
    ["rename_icloud", c.rename_icloud],
    ["trash", c.trash_eagle + c.trash_icloud],
    ["needs_download", c.needs_download],
  ];
  const firstNonEmpty = order.find(([, cnt]) => cnt > 0);
  switchTab(firstNonEmpty ? firstNonEmpty[0] : "add_to_eagle");
}

function switchTab(tabName) {
  currentTab = tabName;
  document.querySelectorAll(".tab").forEach((el) => {
    el.classList.toggle("active", el.dataset.tab === tabName);
  });
  renderTabContent();
}

function renderTabContent() {
  const container = $("tab-content");
  if (!currentPlan) {
    container.innerHTML = `<div class="empty-state">暂无数据</div>`;
    return;
  }

  if (currentTab === "add_to_eagle") {
    const items = currentPlan.add_to_eagle;
    if (!items.length) return (container.innerHTML = `<div class="empty-state">没有需要导入 Eagle 的新增素材</div>`);
    container.innerHTML = `
      <table class="item-list">
        <thead><tr><th>iCloud 相对路径</th><th>导入名称</th><th>大小</th></tr></thead>
        <tbody>
          ${items.map((a) => `
            <tr>
              <td class="mono">${escapeHtml(a.rel_path)}</td>
              <td>${escapeHtml(a.name)}</td>
              <td class="mono">${formatBytes(a.size)}</td>
            </tr>`).join("")}
        </tbody>
      </table>`;
    return;
  }

  if (currentTab === "add_to_icloud") {
    const items = currentPlan.add_to_icloud;
    if (!items.length) return (container.innerHTML = `<div class="empty-state">没有需要导回 iCloud 的 Eagle 独有素材</div>`);
    container.innerHTML = `
      <table class="item-list">
        <thead><tr><th>Eagle 名称</th><th>导回目标目录</th><th>大小</th></tr></thead>
        <tbody>
          ${items.map((a) => `
            <tr>
              <td>${escapeHtml(a.name)}.${escapeHtml(a.ext)}</td>
              <td class="mono">${escapeHtml(a.target_dir)}/</td>
              <td class="mono">${formatBytes(a.size)}</td>
            </tr>`).join("")}
        </tbody>
      </table>`;
    return;
  }

  if (currentTab === "rename_eagle") {
    const items = currentPlan.rename_eagle;
    if (!items.length) return (container.innerHTML = `<div class="empty-state">没有需要同步重命名到 Eagle 的素材</div>`);
    container.innerHTML = `
      <table class="item-list">
        <thead><tr><th>Eagle 原名称</th><th>新名称</th><th>原因</th></tr></thead>
        <tbody>
          ${items.map((r) => `
            <tr>
              <td class="mono">${escapeHtml(r.old_name)}</td>
              <td><strong>${escapeHtml(r.new_name)}</strong></td>
              <td><span class="tag">${escapeHtml(r.reason)}</span></td>
            </tr>`).join("")}
        </tbody>
      </table>`;
    return;
  }

  if (currentTab === "rename_icloud") {
    const items = currentPlan.rename_icloud;
    if (!items.length) return (container.innerHTML = `<div class="empty-state">没有需要同步重命名到 iCloud 的文件</div>`);
    container.innerHTML = `
      <table class="item-list">
        <thead><tr><th>iCloud 原路径</th><th>新文件名</th><th>原因</th></tr></thead>
        <tbody>
          ${items.map((r) => `
            <tr>
              <td class="mono">${escapeHtml(r.rel_path)}</td>
              <td><strong>${escapeHtml(r.new_name)}.${escapeHtml(r.ext)}</strong></td>
              <td><span class="tag">${escapeHtml(r.reason)}</span></td>
            </tr>`).join("")}
        </tbody>
      </table>`;
    return;
  }

  if (currentTab === "trash") {
    const eg = currentPlan.trash_eagle;
    const ic = currentPlan.trash_icloud;
    if (!eg.length && !ic.length) {
      return (container.innerHTML = `<div class="empty-state">没有需要移入回收站的素材</div>`);
    }
    container.innerHTML = `
      <table class="item-list">
        <thead><tr><th>目标侧</th><th>素材</th><th>说明</th></tr></thead>
        <tbody>
          ${eg.map((a) => `
            <tr>
              <td><span class="tag danger">Eagle 回收站</span></td>
              <td>${escapeHtml(a.name)}.${escapeHtml(a.ext)}</td>
              <td class="mono">iCloud 中已手动删除</td>
            </tr>`).join("")}
          ${ic.map((a) => `
            <tr>
              <td><span class="tag danger">macOS 废纸篓</span></td>
              <td class="mono">${escapeHtml(a.rel_path)}</td>
              <td class="mono">Eagle 中已手动删除</td>
            </tr>`).join("")}
        </tbody>
      </table>`;
    return;
  }

  if (currentTab === "conflicts") {
    const items = currentPlan.conflicts;
    if (!items.length) {
      return (container.innerHTML = `<div class="empty-state">没有需要手动决定的重命名冲突 🎉</div>`);
    }
    container.innerHTML = `
      <div class="conflict-toolbar">
        <span>以下素材两边名称都具有可读性（或同时改名），请逐条选择保留哪一侧：</span>
        <div class="choice-group">
          <button class="btn btn-secondary btn-sm" id="btn-all-icloud">全部选 iCloud</button>
          <button class="btn btn-secondary btn-sm" id="btn-all-eagle">全部选 Eagle</button>
        </div>
      </div>
      <table class="item-list">
        <thead><tr><th>iCloud 名称</th><th>Eagle 名称</th><th>保留哪一侧</th></tr></thead>
        <tbody>
          ${items.map((c) => {
            const cur = conflictChoices[c.content_hash] || "skip";
            return `
            <tr>
              <td><strong>${escapeHtml(c.icloud_name)}</strong><div class="mono" style="color:var(--text-muted)">${escapeHtml(c.rel_path)}</div></td>
              <td><strong>${escapeHtml(c.eagle_name)}</strong><div class="mono" style="color:var(--text-muted)">ID: ${escapeHtml(c.eagle_id)}</div></td>
              <td>
                <div class="choice-group">
                  <button class="choice-btn ${cur === "icloud" ? "selected" : ""}" data-hash="${c.content_hash}" data-choice="icloud">用 iCloud</button>
                  <button class="choice-btn ${cur === "eagle" ? "selected" : ""}" data-hash="${c.content_hash}" data-choice="eagle">用 Eagle</button>
                  <button class="choice-btn ${cur === "skip" ? "selected" : ""}" data-hash="${c.content_hash}" data-choice="skip">跳过</button>
                </div>
              </td>
            </tr>`;
          }).join("")}
        </tbody>
      </table>`;

    container.querySelectorAll(".choice-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        conflictChoices[btn.dataset.hash] = btn.dataset.choice;
        renderTabContent();
      });
    });
    const btnAllIc = $("btn-all-icloud");
    if (btnAllIc) {
      btnAllIc.addEventListener("click", () => {
        items.forEach((c) => (conflictChoices[c.content_hash] = "icloud"));
        renderTabContent();
      });
    }
    const btnAllEg = $("btn-all-eagle");
    if (btnAllEg) {
      btnAllEg.addEventListener("click", () => {
        items.forEach((c) => (conflictChoices[c.content_hash] = "eagle"));
        renderTabContent();
      });
    }
    return;
  }

  if (currentTab === "needs_download") {
    const items = currentPlan.needs_download;
    if (!items.length) {
      return (container.innerHTML = `<div class="empty-state">没有未下载的云端占位符</div>`);
    }
    container.innerHTML = `
      <table class="item-list">
        <thead><tr><th>iCloud 相对路径</th><th>大小</th></tr></thead>
        <tbody>
          ${items.map((a) => `
            <tr>
              <td class="mono">☁ ${escapeHtml(a.rel_path)}</td>
              <td class="mono">${formatBytes(a.size)}</td>
            </tr>`).join("")}
        </tbody>
      </table>`;
  }
}

async function pollJob(jobId, onDone) {
  while (true) {
    const data = await apiGet(`/api/job/${jobId}`);
    setLogs(data.logs || []);
    if (data.status === "done") {
      onDone(null, data);
      return;
    }
    if (data.status === "error") {
      onDone(new Error(data.error || "未知错误"), data);
      return;
    }
    await new Promise((r) => setTimeout(r, 400));
  }
}

async function startScan() {
  hideBanner();
  currentPlan = null;
  conflictChoices = {};
  setBusy(true);
  $("action-hint").textContent = "正在扫描 Eagle 库与 iCloud 目录...";
  setLogs(["开始扫描预览..."]);

  try {
    const body = {
      icloud_dir: $("input-icloud").value.trim(),
      eagle_library: $("input-eagle").value.trim(),
      from_eagle_dirname: $("input-from-eagle").value.trim() || "_From_Eagle",
      conflict_policy: $("select-policy").value,
      fast_size_match: $("chk-fast-size").checked,
      evict_after_download: $("chk-evict").checked,
      no_delete: $("chk-no-delete").checked,
    };
    const { job_id } = await apiPost("/api/scan", body);
    await pollJob(job_id, (err, data) => {
      if (err) {
        showBanner(`扫描失败: ${err.message}`, "error");
        $("action-hint").textContent = "扫描出错，请检查路径或日志。";
      } else {
        currentPlan = data.plan;
        renderStats(currentPlan);
        const totalChanges =
          currentPlan.counts.add_to_eagle +
          currentPlan.counts.add_to_icloud +
          currentPlan.counts.rename_eagle +
          currentPlan.counts.rename_icloud +
          currentPlan.counts.trash_eagle +
          currentPlan.counts.trash_icloud +
          currentPlan.counts.conflicts +
          currentPlan.counts.needs_download;

        if (totalChanges === 0) {
          showBanner("两边内容与文件名已完全一致，无需同步！", "success");
          $("action-hint").textContent = "已完全一致。";
        } else {
          $("action-hint").textContent = `预览完成，共 ${totalChanges} 项待处理。确认无误后点击「确认执行同步」。`;
        }
      }
      setBusy(false);
      refreshStatus();
    });
  } catch (e) {
    showBanner(`启动扫描失败: ${e.message}`, "error");
    setBusy(false);
  }
}

async function startApply() {
  if (!currentPlan) return;

  const trashTotal = currentPlan.counts.trash_eagle + currentPlan.counts.trash_icloud;
  if (trashTotal > 0) {
    const ok = window.confirm(
      `本次同步将把 ${trashTotal} 个素材移入回收站/废纸篓（可恢复），是否确认执行？`
    );
    if (!ok) return;
  }

  hideBanner();
  setBusy(true);
  $("action-hint").textContent = "正在执行同步，请勿关闭 Eagle...";

  try {
    const { job_id } = await apiPost("/api/apply", {
      conflict_choices: conflictChoices,
    });
    await pollJob(job_id, (err, data) => {
      if (err) {
        showBanner(`执行失败: ${err.message}`, "error");
        $("action-hint").textContent = "同步中断，请查看下方日志。";
      } else {
        const s = data.stats || {};
        let msg =
          `同步完成！导入 Eagle ${s.added_to_eagle || 0}，导回 iCloud ${s.added_to_icloud || 0}，` +
          `重命名 Eagle ${s.renamed_eagle || 0}，重命名 iCloud ${s.renamed_icloud || 0}，` +
          `移入回收站 ${(s.trashed_eagle || 0) + (s.trashed_icloud || 0)}。`;
        if (s.pending_eagle_renames > 0) {
          msg += `（另有 ${s.pending_eagle_renames} 条 Eagle 重命名已写入待处理文件，请在 Eagle 插件中点击一键应用）`;
          showBanner(msg, "warn");
        } else if ((s.errors || 0) > 0) {
          msg += `（有 ${s.errors} 项错误，请查看日志）`;
          showBanner(msg, "warn");
        } else {
          showBanner(msg, "success");
        }
        currentPlan = null;
        $("action-hint").textContent = "同步完成，可再次点击「扫描预览」复核状态。";
      }
      setBusy(false);
      refreshStatus();
    });
  } catch (e) {
    showBanner(`执行同步失败: ${e.message}`, "error");
    setBusy(false);
  }
}

document.addEventListener("DOMContentLoaded", async () => {
  await loadConfig();
  await refreshStatus();

  $("btn-pick-icloud").addEventListener("click", () =>
    pickFolder("input-icloud", "请选择 iCloud 素材文件夹")
  );
  $("btn-pick-eagle").addEventListener("click", () =>
    pickFolder("input-eagle", "请选择移动硬盘上的 Eagle .library 资源库")
  );
  $("btn-refresh-status").addEventListener("click", refreshStatus);
  $("input-eagle").addEventListener("change", refreshStatus);
  $("btn-scan").addEventListener("click", startScan);
  $("btn-apply").addEventListener("click", startApply);
  $("btn-clear-log").addEventListener("click", () => setLogs([]));

  document.querySelectorAll(".tab").forEach((el) => {
    el.addEventListener("click", () => switchTab(el.dataset.tab));
  });
  document.querySelectorAll(".stat-card[data-tab]").forEach((el) => {
    el.addEventListener("click", () => switchTab(el.dataset.tab));
  });
});
