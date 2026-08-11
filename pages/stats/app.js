// =============================================================
// 印象插件 WebUI 脚本
// 优先使用框架注入的 window.AstrBotPluginPage（必须提供 apiGet 或 apiPost）；
// 未注入时依次尝试 parent / top 上的同名对象；
// 都不可用则兜底为多路径候选的直接 fetch 调用。
// =============================================================

const PLUGIN_NAME = "astrbot_plugin_impression";

// ---------------------------------------------------------------------
// Bridge 获取 + 初始化
// ---------------------------------------------------------------------

let _bridge = null;
let _fallbackFetch = false;
// 记录直连模式实际命中的基础 URL（避免后续每次都多路径探测）
let _fetchBasePrefix = null;

function findBridge() {
  // 按优先级顺序搜索：同名对象 + 别名对象，跨 window/parent/top
  const bridgeNames = [
    "AstrBotPluginPage",
    "PluginBridge",
    "astrbotPlugin",
    "astrbotPluginBridge",
    "AstrBotPluginBridge",
    "AstrBotBridge",
    "pluginBridge",
  ];
  const windows = [];
  windows.push(window);
  try { if (window.parent && window.parent !== window) windows.push(window.parent); } catch (_) {}
  try { if (window.top && window.top !== window && window.top !== window.parent) windows.push(window.top); } catch (_) {}
  for (const w of windows) {
    for (const name of bridgeNames) {
      try {
        const cand = w[name];
        if (isBridgeValid(cand)) return cand;
      } catch (_) {}
    }
  }
  return null;
}

function isBridgeValid(b) {
  // 关键点：必须至少提供 apiGet 或 apiPost，仅有 ready() 不算有效的 bridge。
  if (!b || typeof b !== "object") return false;
  return typeof b.apiGet === "function" && typeof b.apiPost === "function";
}

_bridge = findBridge();

if (_bridge) {
  // 用原生 bridge：如果它没 ready 方法，补一个 noop
  if (typeof _bridge.ready !== "function") _bridge.ready = () => Promise.resolve();
  _fallbackFetch = false;
} else {
  // 兜底：直连 fetch 模式
  _fallbackFetch = true;
  _bridge = {
    ready: () => Promise.resolve(),
    apiGet: (path, params) => fetchJson(path, "GET", null, params),
    apiPost: (path, body) => fetchJson(path, "POST", body, null),
  };
}

const bridge = _bridge;

// ---------------------------------------------------------------------
// 直连 fetch（多路径候选 + 首次成功后缓存前缀）
// ---------------------------------------------------------------------

function candidatePrefixes() {
  // 注册路径：register_web_api(f"/{PLUGIN_NAME}/xxx") 挂在主站下
  // 不同部署下 AstrBot 可能挂载在 /、/api、/manage、/admin、/web 等子路径
  // 下面按优先级给出候选前缀（以 pathname 绝对路径方式）
  const origin = window.location.origin;
  const candidates = [
    `${origin}/${PLUGIN_NAME}/`,
    `${origin}/api/plugin/${PLUGIN_NAME}/`,
    `${origin}/api/${PLUGIN_NAME}/`,
    `${origin}/plugin_api/${PLUGIN_NAME}/`,
    `${origin}/plugins/${PLUGIN_NAME}/`,
    `${origin}/plugin/${PLUGIN_NAME}/`,
  ];
  // 再附加与当前 pathname 前缀相关的候选（例如当前在 /dashboard/plugin/xxx → 挂在 /dashboard 下）
  try {
    const segs = window.location.pathname.split("/").filter(Boolean);
    for (let i = 1; i <= Math.min(segs.length, 3); i++) {
      const pre = "/" + segs.slice(0, i).join("/");
      candidates.push(`${origin}${pre}/${PLUGIN_NAME}/`);
      candidates.push(`${origin}${pre}/api/${PLUGIN_NAME}/`);
      candidates.push(`${origin}${pre}/plugin/${PLUGIN_NAME}/`);
    }
  } catch (_) {}
  // 去重保序
  const seen = new Set();
  const out = [];
  for (const c of candidates) {
    if (seen.has(c)) continue;
    seen.add(c);
    out.push(c);
  }
  return out;
}

async function fetchJson(path, method, body, qs) {
  // 1) 先构造 query string
  const qparts = [];
  if (qs && typeof qs === "object") {
    for (const [k, v] of Object.entries(qs)) {
      if (v === undefined || v === null || v === "") continue;
      qparts.push(encodeURIComponent(k) + "=" + encodeURIComponent(String(v)));
    }
  }
  const qsStr = qparts.length ? "?" + qparts.join("&") : "";
  const subPath = `${path}${qsStr}`;

  const opts = {
    method: method || "GET",
    credentials: "same-origin",
    headers: { Accept: "application/json" },
  };
  if (method !== "GET" && method !== "HEAD") {
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body || {});
  }

  // 2) 如果已缓存命中前缀，直接用它；否则依次尝试候选前缀，首个 2xx 命中则缓存
  const prefixes = _fetchBasePrefix ? [_fetchBasePrefix] : candidatePrefixes();

  let lastErr = null;
  for (const prefix of prefixes) {
    const url = prefix + subPath.replace(/^\/+/, "");
    try {
      const res = await fetch(url, opts);
      let text = "";
      try { text = await res.text(); } catch (_) {}
      if (res.ok) {
        // 成功：缓存前缀
        if (!_fetchBasePrefix) _fetchBasePrefix = prefix;
        let data = null;
        try { data = JSON.parse(text); } catch (_) {
          data = { data: text, raw: text };
        }
        return data;
      } else {
        lastErr = new Error(`HTTP ${res.status}${text ? "：" + text.slice(0, 160) : ""} (${url})`);
      }
    } catch (e) {
      lastErr = e;
    }
  }

  // 3) 全部失败
  const msg = lastErr
    ? (lastErr.message || String(lastErr))
    : "fetch 无可用候选路径";
  const tried = _fetchBasePrefix
    ? [_fetchBasePrefix]
    : prefixes.slice(0, 4);
  throw new Error(`直连 API 失败：${msg}；已尝试前缀：${tried.join(" | ")}`);
}


// ---------------------------------------------------------------------
// DOM 引用
// ---------------------------------------------------------------------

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
const autoRefreshMs = 30000;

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
// Async confirm（替代被 iframe 沙箱阻止的原生 confirm）
// -------------------------------------------------------------------------

function asyncConfirm(message, { okText = "确认", cancelText = "取消", danger = false } = {}) {
  return new Promise((resolve) => {
    if (!confirmModal) { resolve(true); return; }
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
    const onBackdrop = (e) => { if (e.target === confirmModal) cleanup(false); };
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
  if (editCounter) editCounter.textContent = len + " 字";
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

function unwrapData(res) {
  return res && res.data !== undefined ? res.data : res;
}

// -------------------------------------------------------------------------
// Data API wrappers
// -------------------------------------------------------------------------

async function loadStatus() {
  try {
    const res = await bridge.apiGet("status");
    return unwrapData(res);
  } catch (e) {
    console.warn("status 加载失败", e);
    return null;
  }
}

async function loadList({ q = "", type_ = "", limit = 500, offset = 0 } = {}) {
  const params = { limit, offset };
  if (q) params.q = q;
  const res = await bridge.apiGet("list", params);
  let data = unwrapData(res);
  let items = (data && data.items) || [];
  if (type_) items = items.filter((i) => i.type === type_);
  return { total: items.length, items };
}

async function saveImpression(key, impression) {
  const res = await bridge.apiPost("update", { key, impression });
  return unwrapData(res);
}

async function deleteImpression(key) {
  const res = await bridge.apiPost("delete", { key });
  return unwrapData(res);
}

async function refreshImpression(key) {
  const res = await bridge.apiPost("refresh", { key });
  return unwrapData(res);
}

async function refreshAll() {
  const res = await bridge.apiPost("refresh", {});
  return unwrapData(res);
}

async function saveAll() {
  const res = await bridge.apiPost("save", {});
  return unwrapData(res);
}

// -------------------------------------------------------------------------
// Render
// -------------------------------------------------------------------------

async function renderAll() {
  const q = searchInput.value.trim();
  const type_ = typeFilter.value;

  // 诊断信息（无论成功/失败都要放到摘要里，便于用户定位 Cannot read properties of undefined 原因）
  const diagLines = [];
  diagLines.push(_fallbackFetch
    ? '<span style="color:#b45309">通道：🌐 直连 fetch（未找到有效的 bridge 对象）</span>'
    : '<span style="color:#15803d">通道：✅ 框架 bridge（AstrBot 注入）</span>');
  if (_fallbackFetch) {
    if (_fetchBasePrefix) {
      diagLines.push(`<span style="color:#b45309">前缀：已命中 <code>${escapeHtml(_fetchBasePrefix)}</code></span>`);
    } else {
      diagLines.push('<span style="color:#b45309">前缀：尚未探测成功，按候选列表依次尝试</span>');
    }
  }

  try {
    const [status, list] = await Promise.all([loadStatus(), loadList({ q, type_ })]);
    if (status) {
      const total = status.count || 0;
      const groups = (status.by_type && status.by_type.group) || 0;
      const privates = (status.by_type && status.by_type.private) || 0;
      summaryEl.innerHTML =
        `<div style="line-height:1.8;">` +
        diagLines.join(" · ") +
        "<hr style='margin:8px 0;border:0;border-top:1px dashed #e5e7eb'/>" +
        `插件：<b>${status.enable ? "启用中" : "已停用"}</b> · ` +
        `共 <b>${total}</b> 条印象（群聊 <b>${groups}</b> / 私聊 <b>${privates}</b>）· ` +
        `注入方式：<b>${escapeHtml(status.inject_mode)}</b> · ` +
        `生成 Provider：<b>${escapeHtml(status.impression_provider_id)}</b> · ` +
        `决定 Provider：<b>${escapeHtml(status.decide_provider_id)}</b> · ` +
        `待处理任务：<b>${status.pending_tasks || 0}</b>` +
        "</div>";
    } else {
      summaryEl.innerHTML =
        `<div style="line-height:1.8;">` +
        diagLines.join(" · ") +
        "<hr style='margin:8px 0;border:0;border-top:1px dashed #e5e7eb'/>" +
        "加载状态信息失败：后端 status 返回空。请检查插件是否已启动、Web API 是否已注册。" +
        "</div>";
    }
    currentItems = list.items;
    renderTable(list.items);
  } catch (e) {
    console.error(e);
    summaryEl.innerHTML =
      `<div style="line-height:1.8;">` +
      diagLines.join(" · ") +
      "<hr style='margin:8px 0;border:0;border-top:1px dashed #e5e7eb'/>" +
      "<span style='color:#b91c1c;'>加载失败：</span>" +
      escapeHtml(e && e.message ? e.message : String(e)) +
      "</div>";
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

// -------------------------------------------------------------------------
// Edit modal
// -------------------------------------------------------------------------

let editingKey = null;

function openEdit(key) {
  const item = currentItems.find((x) => x.key === key);
  if (!item) { toast("记录已不存在，请刷新。", "error"); return; }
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
  setTimeout(() => editImpression && editImpression.focus(), 120);
}

function closeEdit() {
  editingKey = null;
  if (editModal) editModal.classList.remove("show");
}

if (editClose) editClose.addEventListener("click", closeEdit);
if (editCancel) editCancel.addEventListener("click", closeEdit);
if (editImpression) editImpression.addEventListener("input", updateCounter);
if (editModal) {
  editModal.addEventListener("click", (e) => { if (e.target === editModal) closeEdit(); });
}

if (editSaveBtn) {
  editSaveBtn.addEventListener("click", async () => {
    if (!editingKey) return;
    const content = (editImpression.value || "").trim();
    if (!content) { toast("印象内容不能为空", "error"); return; }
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
}

if (editRefreshBtn) {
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
      toast("触发异常：" + (e && e.message ? e.message : String(e)), "error");
    }
  });
}

// -------------------------------------------------------------------------
// Row actions
// -------------------------------------------------------------------------

if (tbody) {
  tbody.addEventListener("click", async (e) => {
    const btn = e.target.closest("button[data-act]");
    if (!btn) return;
    const act = btn.dataset.act;
    const key = btn.dataset.key;
    if (!key) return;

    if (act === "edit") { openEdit(key); return; }

    if (act === "refresh") {
      const ok = await asyncConfirm(`确认触发刷新 ${key}？`, { okText: "触发", danger: true });
      if (!ok) return;
      try {
        const res = await refreshImpression(key);
        if (res && res.ok) { toast(res.msg || "已触发刷新", "success"); }
        else { toast("触发失败：" + (res && res.msg ? res.msg : "未知错误"), "error"); }
      } catch (ex) { toast("触发异常：" + (ex && ex.message ? ex.message : String(ex)), "error"); }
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
        if (res && res.ok) { toast("已删除", "success"); renderAll(); }
        else { toast("删除失败：" + (res && res.msg ? res.msg : "未知错误"), "error"); }
      } catch (ex) { toast("删除异常：" + (ex && ex.message ? ex.message : String(ex)), "error"); }
      return;
    }
  });
}

// -------------------------------------------------------------------------
// Toolbar actions
// -------------------------------------------------------------------------

if (refreshBtn) refreshBtn.addEventListener("click", () => renderAll());

if (saveAllBtn) {
  saveAllBtn.addEventListener("click", async () => {
    const ok = await asyncConfirm("确认立即把全部印象保存到文件？");
    if (!ok) return;
    try {
      const res = await saveAll();
      if (res && res.ok) { toast(`已保存 ${res.count || 0} 条印象到文件`, "success"); }
      else { toast("保存失败", "error"); }
    } catch (e) { toast("保存异常：" + (e && e.message ? e.message : String(e)), "error"); }
  });
}

if (refreshAllBtn) {
  refreshAllBtn.addEventListener("click", async () => {
    const ok = await asyncConfirm(
      "确认重置全部印象的节流时间戳？下次交互时会立即触发决定 LLM。",
      { okText: "确认", danger: true }
    );
    if (!ok) return;
    try {
      const res = await refreshAll();
      if (res && res.ok) { toast(res.msg || "已处理", "success"); }
      else { toast("失败：" + (res && res.msg ? res.msg : "未知错误"), "error"); }
    } catch (e) { toast("异常：" + (e && e.message ? e.message : String(e)), "error"); }
  });
}

if (searchBtn) searchBtn.addEventListener("click", () => renderAll());
if (clearBtn) {
  clearBtn.addEventListener("click", () => {
    if (searchInput) searchInput.value = "";
    if (typeFilter) typeFilter.value = "";
    renderAll();
  });
}
if (searchInput) {
  searchInput.addEventListener("keydown", (e) => { if (e.key === "Enter") renderAll(); });
}

// -------------------------------------------------------------------------
// Auto refresh
// -------------------------------------------------------------------------

function setupAuto() {
  if (timer) { clearInterval(timer); timer = null; }
  if (autoChk && autoChk.checked) {
    timer = setInterval(() => renderAll(), autoRefreshMs);
  }
}
if (autoChk) autoChk.addEventListener("change", setupAuto);
setupAuto();

// -------------------------------------------------------------------------
// Boot
// -------------------------------------------------------------------------

(async function boot() {
  try {
    if (bridge && typeof bridge.ready === "function") {
      try {
        await bridge.ready();
      } catch (e) {
        console.warn("bridge.ready failed, continue with fallback", e);
      }
    }
    await renderAll();
  } catch (e) {
    console.error(e);
    if (summaryEl) {
      summaryEl.textContent = "启动失败：" + (e && e.message ? e.message : String(e));
    }
  }
})();
