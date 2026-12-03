const http = require("http");
const fs = require("fs");
const path = require("path");

const PORT = 41596;
let server = null;

function appendLog(msg) {
  const el = document.getElementById("log");
  if (!el) return;
  const ts = new Date().toLocaleTimeString();
  el.textContent += `[${ts}] ${msg}\n`;
  el.scrollTop = el.scrollHeight;
}

async function renameEagleItem(id, newName) {
  const item = await eagle.item.getById(id);
  if (!item) {
    throw new Error(`找不到 Eagle 素材 ID: ${id}`);
  }
  const oldName = item.name;
  item.name = newName;
  await item.save();
  appendLog(`✓ 重命名: [${oldName}] -> [${newName}] (${id})`);
  return { oldName, newName };
}

function startLocalBridge() {
  if (server) return;
  server = http.createServer((req, res) => {
    res.setHeader("Content-Type", "application/json; charset=utf-8");

    if (req.method === "GET" && req.url === "/health") {
      res.writeHead(200);
      res.end(JSON.stringify({ ok: true, plugin: "icloud-eagle-sync-rename-helper" }));
      return;
    }

    if (req.method === "POST" && req.url === "/rename") {
      let body = "";
      req.on("data", (chunk) => (body += chunk));
      req.on("end", async () => {
        try {
          const { id, name } = JSON.parse(body || "{}");
          if (!id || !name) {
            res.writeHead(400);
            res.end(JSON.stringify({ ok: false, error: "缺少 id 或 name 参数" }));
            return;
          }
          const result = await renameEagleItem(id, name);
          res.writeHead(200);
          res.end(JSON.stringify({ ok: true, ...result }));
        } catch (err) {
          appendLog(`✗ 重命名失败: ${err.message}`);
          res.writeHead(500);
          res.end(JSON.stringify({ ok: false, error: err.message }));
        }
      });
      return;
    }

    res.writeHead(404);
    res.end(JSON.stringify({ ok: false, error: "Not Found" }));
  });

  server.listen(PORT, "127.0.0.1", () => {
    const statusEl = document.getElementById("status");
    if (statusEl) {
      statusEl.innerHTML =
        `<span class="ok">● 实时桥接已就绪</span> (127.0.0.1:${PORT})<br/>` +
        `保持此窗口打开时运行 <code>sync_tool.py --apply</code>，Eagle 侧重命名将自动完成。`;
    }
    appendLog(`本地重命名服务已启动: http://127.0.0.1:${PORT}`);
  });

  server.on("error", (err) => {
    const statusEl = document.getElementById("status");
    if (statusEl) {
      statusEl.innerHTML = `<span class="warn">● 端口 ${PORT} 启动失败: ${err.message}</span>`;
    }
    appendLog(`服务错误: ${err.message}`);
  });
}

async function applyPendingFile() {
  try {
    const libPath = eagle.library.path;
    const libName = path.basename(libPath);
    const pendingPath = path.join(path.dirname(libPath), `${libName}.pending_renames.json`);

    if (!fs.existsSync(pendingPath)) {
      appendLog(`未找到待处理文件: ${pendingPath}`);
      return;
    }

    const raw = fs.readFileSync(pendingPath, "utf-8");
    const list = JSON.parse(raw);
    if (!Array.isArray(list) || list.length === 0) {
      appendLog("待处理列表为空。");
      return;
    }

    appendLog(`开始应用 ${list.length} 条重命名任务...`);
    let ok = 0;
    let failed = 0;
    for (const task of list) {
      try {
        await renameEagleItem(task.id, task.newName);
        ok += 1;
      } catch (err) {
        appendLog(`✗ 失败 (${task.id}): ${err.message}`);
        failed += 1;
      }
    }

    if (failed === 0) {
      fs.unlinkSync(pendingPath);
      appendLog(`全部完成 (${ok} 条)，已清理 ${path.basename(pendingPath)}。`);
    } else {
      appendLog(`完成: 成功 ${ok} 条，失败 ${failed} 条。`);
    }
  } catch (err) {
    appendLog(`读取待处理文件失败: ${err.message}`);
  }
}

eagle.onPluginCreate(() => {
  startLocalBridge();

  const btnApply = document.getElementById("btn-apply-pending");
  if (btnApply) {
    btnApply.addEventListener("click", applyPendingFile);
  }
  const btnClear = document.getElementById("btn-clear-log");
  if (btnClear) {
    btnClear.addEventListener("click", () => {
      const el = document.getElementById("log");
      if (el) el.textContent = "";
    });
  }
});

eagle.onPluginBeforeExit(() => {
  if (server) {
    server.close();
    server = null;
  }
});
