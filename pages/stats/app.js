const bridge = window.AstrBotPluginPage;

const tbody = document.getElementById("tbody");
const summaryEl = document.getElementById("summary");
const emptyEl = document.getElementById("empty");
const searchInput = document.getElementById("searchInput");
const typeFilter = document.getElementById("typeFilter");
const refreshBtn = document.getElementById("refreshBtn");
const saveAllBtn = document.getElementById("saveAllBtn");
const refreshAllBtn = document.getElementById("refreshAllBtn");
const searchBtn = document.getElementById("searchBtn");
const clearBtn = document.getElementById("clearBtn");
const autoChk = document.getElementById("autoRefresh");

const editModal = document.getElementById("editModal");
const editClose = document.getElementById("editClose");
const editCancel = document.getElementById("editCancel");
const editKey = document.getElementById("editKey");
const editType = document.getElementById("editType");
const editName = document.getElementById("editName");
const editImpression = document.getElementById("editImpression");
const editSaveBtn = document.getElementById("editSaveBtn");
const editRefreshBtn = document.getElementById("editRefreshBtn");
const editCounter = document.getElementById("editCounter");
const editCreated = document.getElementById("editCreated");
const editUpdated = document.getElementById("editUpdated");
const editUpdateCount = document.getElementById("editUpdateCount");
const editInterCount = document.getElementById("editInterCount");

const confirmModal = document.getElementById("confirmModal");
const confirmText = document.getElementById("confirmText");
const confirmOk = document.getElementById("confirmOk");
const confirmCancel = document.getElementById("confirmCancel");
const confirmClose = document.getElementById("confirmClose");

const toastBox = document.getElementById("toastBox");

let timer = null;
let currentItems = [];
let autoRefreshMs = 30000;

// -------------------------------------------------------------------------
// Toast
// -------------------------------------------------------------------------

function toast(msg, type = "info", duration = 3000) {
  if (!toastBox) return;
  const el = document.createElement("div");
  el.className = `toast toast-${type}`;
  el.textContent = msg;
  toastBox.appendChild(el);
  requestAnimationFrame(() => el.classList.add("show"));
  setTimeout(() => {
    el.classList.remove("show");
    setTimeout(() => el.remove(), 300);
  }, duration);
}

// -------------------------------------------------------------------------
// Async confirm
// -------------------------------------------------------------------------

function asyncConfirm(message, { okText = "确认", cancelText = "取消", danger = false } = {}) {
  return new Promise((resolve) => {
    if (!confirmModal) {
      resolve(true);
      return;
    }
    confirmText.textContent = message;
    confirmOk.textContent = okText;
    confirmCancel.textContent = cancelText;
    confirmOk.className = danger ? "btn danger" : "btn";
    confirmModal.classList.add("show");

    const cleanup = (val) => {
      confirmModal.classList.remove("show");
      confirmOk.removeEventListener("click", onOk);
      confirmCancel.removeEventListener("click", onCancel);
      confirmClose.removeEventListener("click", onCancel);
      confirmModal.removeEventListener("click", onBackdrop);
      resolve(val);
    };
    const onOk = () => cleanup(true);
    const onCancel = () => cleanup(false);
    const onBackdrop = (e) => {
      if (e.target === confirmModal) cleanup(false);
    };
    confirmOk.addEventListener("click", onOk);
    confirmCancel.addEventListener("click", onCancel);
    confirmClose.addEventListener("click", onCancel);
    confirmModal.addEventListener("click", onBackdrop);
  });
}

// -------------------------------------------------------------------------
// Utils
// -------------------------------------------------------------------------

function fmtTime(ts) {
  if (!ts) return "-";
  const d = new Date(ts * 1000);
  const pad = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

function typeBadge(type) {
  if (type === "group") return '<span class="badge badge-group">群聊</span>';
  if (type === "private") return '<span class="badge badge-private">私聊</span>';
  return '<span class="badge">未知</span>';
}

function updateCounter() {
  const len = (editImpression.value || "").length;
  editCounter.textContent = `${len} 字`;
}

// -------------------------------------------------------------------------
// Data loading
// -------------------------------------------------------------------------

async function loadStatus() {
  try {
    const res = await bridge.apiGet("status");
    return res && res.data !== undefined ? res.data : res;
  } catch (e) {
    console.warn("status 加载失败", e);
    return null;
  }
}

async function loadList({ q = "", type_ = "", limit = 500, offset = 0 } = {}) {
  const params = { limit, offset };
  if (q) params.q = q;
  if (type_) params.type = type_; // type 关键字过滤在前端做
  const res = await bridge.apiGet("list", params);
  const data = res && res.data !== undefined ? res.data : res;
  let items = data.items || [];
  if (type_) items = items.filter((i) => i.type === type_);
  return { total: items.length, items };
}

async function saveImpression(key, impression) {
  const res = await bridge.apiPost("update", { key, impression });
  const data = res && res.data !== undefined ? res.data : res;
  return data;
}

async function deleteImpression(key) {
  const res = await bridge.apiPost("delete", { key });
  const data = res && res.data !== undefined ? res.data : res;
  return data;
}

async function refreshImpression(key) {
  const res = await bridge.apiPost("refresh", { key });
  const data = res && res.data !== undefined ? res.data : res;
  return data;
}

async function refreshAll() {
  const res = await bridge.apiPost("refresh", {});
  const data = res && res.data !== undefined ? res.data : res;
  return data;
}

async function saveAll() {
  const res = await bridge.apiPost("save", {});
  const data = res && res.data !== undefined ? res.data : res;
  return data;
}

// -------------------------------------------------------------------------
// Render
// -------------------------------------------------------------------------

async function renderAll() {
  const q = searchInput.value.trim();
  const type_ = typeFilter.value;
  try {
    const [status, list] = await Promise.all([loadStatus(), loadList({ q, type_ })]);
    if (status) {
      const total = status.count || 0;
      const groups = (status.by_type && status.by_type.group) || 0;
      const privates = (status.by_type && status.by_type.private) || 0;
      summaryEl.innerHTML =
        `插件：<b>${status.enable ? "启用中" : "已停用"}</b> · ` +
        `共 <b>${total}</b> 条印象（群聊 <b>${groups}</b> / 私聊 <b>${privates}</b>）· ` +
        `注入方式：<b>${status.inject_mode}</b> · ` +
        `生成 Provider：<b>${status.impression_provider_id}</b> · ` +
        `决定 Provider：<b>${status.decide_provider_id}</b> · ` +
        `待处理任务：<b>${status.pending_tasks || 0}</b>`;
    }
    currentItems = list.items;
    renderTable(list.items);
  } catch (e) {
    console.error(e);
    toast("加载失败：" + (e && e.message ? e.message : String(e)), "error");
  }
}

function renderTable(items) {
  if (!items.length) {
    tbody.innerHTML = "";
    emptyEl.hidden = false;
    return;
  }
  emptyEl.hidden = true;
  tbody.innerHTML = items
    .map((it, i) => {
      const updated = fmtTime(it.updated_at);
      return (
        `<tr>
          <td>${i + 1}</td>
          <td>${typeBadge(it.type)}</td>
          <td class="name-cell">${escapeHtml(it.name || "-")}</td>
          <td class="key-cell"><code>${escapeHtml(it.key)}</code></td>
          <td class="preview-cell">${escapeHtml(it.preview || "")}</td>
          <td class="time-cell">${updated}</td>
          <td class="num">${it.update_count || 0}</td>
          <td class="num">${it.interaction_count || 0}</td>
          <td class="actions">
            <button class="btn mini" data-act="edit" data-key="${escapeAttr(it.key)}">✏️ 编辑</button>
            <button class="btn mini warn" data-act="refresh" data-key="${escapeAttr(it.key)}">⚡ 刷新</button>
            <button class="btn mini danger" data-act="delete" data-key="${escapeAttr(it.key)}">🗑 删除</button>
          </td>
        </tr>`
      );
    })
    .join("");
}

function escapeHtml(s) {
  if (s == null) return "";
  return String(s)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function escapeAttr(s) {
  if (s == null) return "";
  return String(s).replace(/"/g, "&quot;");
}

// -------------------------------------------------------------------------
// Edit modal
// -------------------------------------------------------------------------

let editingKey = null;

function openEdit(key) {
  const item = currentItems.find((x) => x.key === key);
  if (!item) {
    toast("记录已不存在，请刷新。", "error");
    return;
  }
  editingKey = key;
  editKey.value = key;
  editType.value = item.type === "group" ? "群聊" : item.type === "private" ? "私聊" : (item.type || "");
  editName.value = item.name || "-";
  editImpression.value = item.impression || "";
  editCreated.textContent = fmtTime(item.created_at);
  editUpdated.textContent = fmtTime(item.updated_at);
  editUpdateCount.textContent = String(item.update_count || 0);
  editInterCount.textContent = String(item.interaction_count || 0);
  updateCounter();
  editModal.classList.add("show");
  setTimeout(() => editImpression.focus(), 100);
}

function closeEdit() {
  editingKey = null;
  editModal.classList.remove("show");
}

editClose.addEventListener("click", closeEdit);
editCancel.addEventListener("click", closeEdit);
editImpression.addEventListener("input", updateCounter);
editModal.addEventListener("click", (e) => {
  if (e.target === editModal) closeEdit();
});

editSaveBtn.addEventListener("click", async () => {
  if (!editingKey) return;
  const content = (editImpression.value || "").trim();
  if (!content) {
    toast("印象内容不能为空", "error");
    return;
  }
  const ok = await asyncConfirm(
    `确认保存 ${editingKey} 的印象修改？当前字数：${content.length}`,
    { okText: "保存", danger: false }
  );
  if (!ok) return;
  try {
    const res = await saveImpression(editingKey, content);
    if (res && res.ok) {
      toast("已保存", "success");
      closeEdit();
      renderAll();
    } else {
      toast("保存失败：" + (res && res.msg ? res.msg : "未知错误"), "error");
    }
  } catch (e) {
    console.error(e);
    toast("保存异常：" + (e && e.message ? e.message : String(e)), "error");
  }
});

editRefreshBtn.addEventListener("click", async () => {
  if (!editingKey) return;
  const ok = await asyncConfirm(
    `确认触发刷新 ${editingKey}？将清除节流时间戳并让决定 LLM 在下次交互时立即判断是否更新。`,
    { okText: "触发", danger: true }
  );
  if (!ok) return;
  try {
    const res = await refreshImpression(editingKey);
    if (res && res.ok) {
      toast(res.msg || "已触发刷新", "success");
    } else {
      toast("触发失败：" + (res && res.msg ? res.msg : "未知错误"), "error");
    }
  } catch (e) {
    console.error(e);
    toast("触发异常：" + (e && e.message ? e.message : String(e)), "error");
  }
});

// -------------------------------------------------------------------------
// Row actions
// -------------------------------------------------------------------------

tbody.addEventListener("click", async (e) => {
  const btn = e.target.closest("button[data-act]");
  if (!btn) return;
  const act = btn.dataset.act;
  const key = btn.dataset.key;
  if (!key) return;

  if (act === "edit") {
    openEdit(key);
    return;
  }
  if (act === "refresh") {
    const ok = await asyncConfirm(`确认触发刷新 ${key}？`, { okText: "触发", danger: true });
    if (!ok) return;
    try {
      const res = await refreshImpression(key);
      if (res && res.ok) {
        toast(res.msg || "已触发刷新", "success");
      } else {
        toast("触发失败：" + (res && res.msg ? res.msg : "未知错误"), "error");
      }
    } catch (e) {
      toast("触发异常：" + (e && e.message ? e.message : String(e)), "error");
    }
    return;
  }
  if (act === "delete") {
    const ok = await asyncConfirm(
      `确认删除印象 ${key}？此操作不可恢复。`,
      { okText: "删除", danger: true }
    );
    if (!ok) return;
    try {
      const res = await deleteImpression(key);
      if (res && res.ok) {
        toast("已删除", "success");
        renderAll();
      } else {
        toast("删除失败：" + (res && res.msg ? res.msg : "未知错误"), "error");
      }
    } catch (e) {
      toast("删除异常：" + (e && e.message ? e.message : String(e)), "error");
    }
    return;
  }
});

// -------------------------------------------------------------------------
// Toolbar actions
// -------------------------------------------------------------------------

refreshBtn.addEventListener("click", () => renderAll());
saveAllBtn.addEventListener("click", async () => {
  const ok = await asyncConfirm("确认立即把全部印象保存到文件？");
  if (!ok) return;
  try {
    const res = await saveAll();
    if (res && res.ok) {
      toast(`已保存 ${res.count || 0} 条印象到文件`, "success");
    } else {
      toast("保存失败", "error");
    }
  } catch (e) {
    toast("保存异常：" + (e && e.message ? e.message : String(e)), "error");
  }
});
refreshAllBtn.addEventListener("click", async () => {
  const ok = await asyncConfirm(
    "确认重置全部印象的节流时间戳？下次交互时会立即触发决定 LLM。",
    { okText: "确认", danger: true }
  );
  if (!ok) return;
  try {
    const res = await refreshAll();
    if (res && res.ok) {
      toast(res.msg || "已处理", "success");
    } else {
      toast("失败：" + (res && res.msg ? res.msg : "未知错误"), "error");
    }
  } catch (e) {
    toast("异常：" + (e && e.message ? e.message : String(e)), "error");
  }
});

searchBtn.addEventListener("click", () => renderAll());
clearBtn.addEventListener("click", () => {
  searchInput.value = "";
  typeFilter.value = "";
  renderAll();
});
searchInput.addEventListener("keydown", (e) => {
  if (e.key === "Enter") renderAll();
});

// -------------------------------------------------------------------------
// Auto refresh
// -------------------------------------------------------------------------

function setupAuto() {
  if (timer) clearInterval(timer);
  timer = null;
  if (autoChk.checked) {
    timer = setInterval(() => renderAll(), autoRefreshMs);
  }
}
autoChk.addEventListener("change", setupAuto);
setupAuto();

// -------------------------------------------------------------------------
// Boot
// -------------------------------------------------------------------------

(async function boot() {
  if (bridge && typeof bridge.ready === "function") {
    try {
      await bridge.ready();
    } catch (e) {
      console.warn("bridge.ready failed", e);
    }
  }
  await renderAll();
})();
