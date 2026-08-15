// =============================================================
// 交互印象插件 WebUI 脚本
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
// 诊断：收集在 window 上实际找到的「半成品」bridge（有 ready 无 apiGet）
let _bridgeDiagnostics = [];

// 从 URL 或父窗口读取 asset_token（AstrBot 页面 API 鉴权用）
function getAssetToken() {
  try {
    const url = new URL(window.location.href);
    const t = url.searchParams.get("asset_token") || url.searchParams.get("token") || "";
    if (t) return t;
  } catch (_) {}
  try {
    const raw = window.location.search || "";
    const m = raw.match(/[?&]asset_token=([^&]+)/);
    if (m && m[1]) return decodeURIComponent(m[1]);
  } catch (_) {}
  return "";
}
const _ASSET_TOKEN = getAssetToken();

function scanWindowsForBridges() {
  const bridgeNames = [
    "AstrBotPluginPage",
    "PluginBridge",
    "astrbotPlugin",
    "astrbotPluginBridge",
    "AstrBotPluginBridge",
    "AstrBotBridge",
    "pluginBridge",
    "__ASTRBOT_BRIDGE__",
    "__BRIDGE__",
  ];
  const wins = [];
  wins.push({ w: window, label: "window" });
  try { if (window.parent && window.parent !== window) wins.push({ w: window.parent, label: "parent" }); } catch (_) {}
  try { if (window.top && window.top !== window && window.top !== window.parent) wins.push({ w: window.top, label: "top" }); } catch (_) {}
  const found = [];
  for (const { w, label } of wins) {
    for (const name of bridgeNames) {
      try {
        const cand = w[name];
        if (!cand) continue;
        const keys = typeof cand === "object"
          ? Object.keys(cand).filter(k => typeof cand[k] === "function").slice(0, 10).join(",")
          : typeof cand;
        found.push({ label, name, type: typeof cand, fn: keys, validStrict: isBridgeStrictValid(cand), validLoose: isBridgeLooseValid(cand) });
      } catch (e) {
        found.push({ label, name, error: String(e).slice(0, 120) });
      }
    }
  }
  return found;
}

_bridgeDiagnostics = scanWindowsForBridges();

function findBridge(mode) {
  // strict: 必须同时有 apiGet + apiPost
  // loose:  只要有 apiGet 或 apiPost 其中之一
  const names = [
    "AstrBotPluginPage",
    "PluginBridge",
    "astrbotPlugin",
    "astrbotPluginBridge",
    "AstrBotPluginBridge",
    "AstrBotBridge",
    "pluginBridge",
    "__ASTRBOT_BRIDGE__",
    "__BRIDGE__",
  ];
  const wins = [];
  wins.push(window);
  try { if (window.parent && window.parent !== window) wins.push(window.parent); } catch (_) {}
  try { if (window.top && window.top !== window && window.top !== window.parent) wins.push(window.top); } catch (_) {}
  const check = mode === "strict" ? isBridgeStrictValid : isBridgeLooseValid;
  for (const w of wins) {
    for (const name of names) {
      try {
        const cand = w[name];
        if (check(cand)) return cand;
      } catch (_) {}
    }
  }
  return null;
}

function isBridgeStrictValid(b) {
  if (!b || typeof b !== "object") return false;
  return typeof b.apiGet === "function" && typeof b.apiPost === "function";
}

function isBridgeLooseValid(b) {
  if (!b || typeof b !== "object") return false;
  return typeof b.apiGet === "function" || typeof b.apiPost === "function";
}

// 初始不立即判定，由 initBridge() 异步探测
// （AstrBot 可能异步注入 window.AstrBotPluginPage，同步执行 findBridge() 往往拿不到）
_bridge = null;

function _applyBridge(b) {
  if (!b) return false;
  if (typeof b.ready !== "function") b.ready = () => Promise.resolve();
  if (typeof b.apiGet !== "function") {
    b.apiGet = () => Promise.reject(new Error("bridge 不支持 apiGet"));
  }
  if (typeof b.apiPost !== "function") {
    b.apiPost = () => Promise.reject(new Error("bridge 不支持 apiPost"));
  }
  _bridge = b;
  _fallbackFetch = false;
  return true;
}

function _applyFallbackFetch() {
  _fallbackFetch = true;
  _bridge = {
    ready: () => Promise.resolve(),
    apiGet: (path, params) => fetchJson(path, "GET", null, params),
    apiPost: (path, body) => fetchJson(path, "POST", body, null),
  };
}

// 轮询等待 bridge 注入（AstrBot 可能异步注入 window.AstrBotPluginPage）
function waitForBridge(timeout = 6000, interval = 150) {
  return new Promise((resolve) => {
    const tryFind = () => findBridge("strict") || findBridge("loose");
    const b = tryFind();
    if (b) return resolve(b);
    const start = Date.now();
    const timer = setInterval(() => {
      const found = tryFind();
      if (found || Date.now() - start >= timeout) {
        clearInterval(timer);
        resolve(found);
      }
    }, interval);
  });
}

// 一次性初始化：先轮询等待 bridge，超时则降级到直连
async function initBridge() {
  const b = await waitForBridge(6000);
  if (b && _applyBridge(b)) {
    return;
  }
  _applyFallbackFetch();
}

// bridge 代理对象：对外接口稳定，内部按 _bridge 实际状态调用，失败时自动降级到直连 fetch
function _expandBridgePaths(path) {
  const altPaths = [];
  const clean = path && path.startsWith("/") ? path.slice(1) : (path || "");
  if (clean) {
    altPaths.push(clean);                 // list
    altPaths.push("/" + clean);           // /list
    altPaths.push(`page/${clean}`);       // page/list
    altPaths.push(`/page/${clean}`);      // /page/list
    altPaths.push(`${PLUGIN_NAME}/page/${clean}`);
    altPaths.push(`/${PLUGIN_NAME}/page/${clean}`);
    altPaths.push(`api/plugin/${PLUGIN_NAME}/page/${clean}`);
    altPaths.push(`/api/plugin/${PLUGIN_NAME}/page/${clean}`);
  }
  const out = [];
  for (const p of altPaths) if (!out.includes(p)) out.push(p);
  return out;
}
const bridge = {
  ready: async () => {
    if (_bridge && typeof _bridge.ready === "function") {
      try { await _bridge.ready(); } catch (_) {}
    }
  },
  apiGet: async (path, params) => {
    if (_fallbackFetch || !_bridge || typeof _bridge.apiGet !== "function") {
      if (!_fallbackFetch) _applyFallbackFetch();
      return _bridge.apiGet(path, params);
    }
    const candidates = _expandBridgePaths(path);
    let firstErr = null;
    for (const p of candidates) {
      try {
        return await _bridge.apiGet(p, params);
      } catch (e) {
        if (!firstErr) firstErr = e;
      }
    }
    // 全部 bridge 候选都失败：降级到直连 fetch
    _applyFallbackFetch();
    try {
      return await _bridge.apiGet(path, params);
    } catch (_) {
      throw firstErr;
    }
  },
  apiPost: async (path, body) => {
    if (_fallbackFetch || !_bridge || typeof _bridge.apiPost !== "function") {
      if (!_fallbackFetch) _applyFallbackFetch();
      return _bridge.apiPost(path, body);
    }
    const candidates = _expandBridgePaths(path);
    let firstErr = null;
    for (const p of candidates) {
      try {
        return await _bridge.apiPost(p, body);
      } catch (e) {
        if (!firstErr) firstErr = e;
      }
    }
    _applyFallbackFetch();
    try {
      return await _bridge.apiPost(path, body);
    } catch (_) {
      throw firstErr;
    }
  },
};

// ready 之后再做一次探测（某些 AstrBot 版本是 ready() 后才真正注入 apiGet/apiPost）
let _bridgeReady = false;
async function ensureBridgeReady() {
  if (_bridgeReady) return;
  try {
    if (typeof bridge.ready === "function") {
      await bridge.ready();
    }
  } catch (e) {
    console.warn("bridge.ready 异常，继续", e);
  }
  // ready 后强制重新探测（即使当前是 fallback 模式，也尝试切回原生 bridge）
  const postReady = findBridge("strict") || findBridge("loose");
  if (postReady) {
    _applyBridge(postReady);
  }
  _bridgeReady = true;
}

// 诊断函数：把 bridge 扫描结果 + 当前 location + pathname 生成一段文字
function diagBridgeText() {
  const lines = [];
  lines.push(`location: ${window.location.href}`);
  lines.push(`origin: ${window.location.origin}`);
  lines.push(`pathname: ${window.location.pathname}`);
  lines.push(`hash: ${window.location.hash || "(none)"}`);
  lines.push(`protocol: ${window.location.protocol} (mixed=${window.location.protocol === 'https:' ? 'HTTPS/' : 'HTTP/'}${location.port})`);
  lines.push(`fallback: ${_fallbackFetch ? "YES" : "NO"}`);
  lines.push(`_bridge: ${_bridge ? "object" : "null"}`);
  lines.push(`_bridge.fn.apiGet: ${typeof (_bridge && _bridge.apiGet)}`);
  lines.push(`_bridge.fn.apiPost: ${typeof (_bridge && _bridge.apiPost)}`);
  lines.push(`_bridge.fn.ready: ${typeof (_bridge && _bridge.ready)}`);
  lines.push(`候选对象:`);
  for (const d of _bridgeDiagnostics) {
    if (d.error) { lines.push(`  ${d.label}.${d.name}: ERR ${d.error}`); continue; }
    lines.push(`  ${d.label}.${d.name}: type=${d.type} fns=[${d.fn}] strict=${d.validStrict} loose=${d.validLoose}`);
  }
  return lines.join("\n");
}
window.__impressionDiag = diagBridgeText;

// ---------------------------------------------------------------------
// 直连 fetch（多路径候选 + 首次成功后缓存前缀）
// ---------------------------------------------------------------------

// 把候选前缀分成两类：
//   A. 绝对（带 origin）——用于完整路径直连
//   B. 相对（以 "/" 开头）——最关键！用相对路径 fetch 由浏览器根据当前文档自动补 origin，
//      这在 iframe 下（或 AstrBot 挂在反向代理子路径下）经常是唯一可行的方式
function candidatePrefixes() {
  const origin = window.location.origin;
  // 最高优先级：基于当前 pathname 精准推导（AstrBot 页面资源在 /api/plugin/page/content/{插件名}/{页面名}/ 下）
  // 对应插件 API 通常在 /api/plugin/page/{插件名}/ 下
  const relative = [
    `/api/plugin/page/${PLUGIN_NAME}/`,
    `/api/plugin/page/${PLUGIN_NAME}/page/`,
    `/${PLUGIN_NAME}/page/`,
    `/api/plugin/${PLUGIN_NAME}/page/`,
    `/api/${PLUGIN_NAME}/page/`,
    `/plugin_api/${PLUGIN_NAME}/page/`,
    `/plugins/${PLUGIN_NAME}/page/`,
    `/plugin/${PLUGIN_NAME}/page/`,
    // 精确 pathname 推导：把 content/{page_name} 段去掉
  ];
  // 从当前 pathname：/api/plugin/page/content/{PLUGIN_NAME}/stats/ 推导
  // 尝试把末尾的 "content/{page_name}/" 替换为 "{PLUGIN_NAME}/"
  try {
    const pn = window.location.pathname || "";
    if (pn) {
      const replaced = pn
        .replace(/\/content\/[^\/]+\/?$/, `/${PLUGIN_NAME}/`)
        .replace(/\/content\/?$/, `/${PLUGIN_NAME}/`);
      if (replaced && replaced !== pn) {
        relative.push(replaced.endsWith("/") ? replaced : replaced + "/");
      }
      // 另外去掉 "content/" 部分：/api/plugin/page/content/x/y → /api/plugin/page/x/
      const noContent = pn.replace(/\/content\//, "/");
      if (noContent !== pn) {
        // 去掉末尾 page name 段
        const parts = noContent.split("/").filter(Boolean);
        while (parts.length) {
          const cand = "/" + parts.join("/") + "/";
          relative.push(cand);
          relative.push(cand + "page/");
          if (parts[parts.length - 1] === PLUGIN_NAME) break;
          parts.pop();
        }
      }
    }
  } catch (_) {}
  // 再追加常规候选
  const extras = [
    `/${PLUGIN_NAME}/`,
    `/api/plugin/${PLUGIN_NAME}/`,
    `/api/${PLUGIN_NAME}/`,
    `/plugin_api/${PLUGIN_NAME}/`,
    `/plugins/${PLUGIN_NAME}/`,
    `/plugin/${PLUGIN_NAME}/`,
  ];
  for (const e of extras) if (!relative.includes(e)) relative.push(e);
  // pathname 推导（如 /dashboard/plugin/impression → 前 N 段做前缀）
  const segs = window.location.pathname.split("/").filter(Boolean);
  for (let i = 1; i <= Math.min(segs.length, 3); i++) {
    const pre = "/" + segs.slice(0, i).join("/");
    relative.push(`${pre}/${PLUGIN_NAME}/page/`);
    relative.push(`${pre}/api/${PLUGIN_NAME}/page/`);
    relative.push(`${pre}/plugin/${PLUGIN_NAME}/page/`);
    relative.push(`${pre}/${PLUGIN_NAME}/`);
    relative.push(`${pre}/api/${PLUGIN_NAME}/`);
    relative.push(`${pre}/plugin/${PLUGIN_NAME}/`);
  }
  // 再加上当前 pathname 去掉 hash 后末尾的 plugin 页面路径，上溯 1 层作为候选
  // 例如 /dashboard/plugin/xxx/stats → 上溯得到 /dashboard/plugin/xxx/
  if (window.location.pathname) {
    const p = window.location.pathname.replace(/\/+$/, "");
    const parts = p.split("/").filter(Boolean);
    for (let k = 1; k <= Math.min(parts.length, 4); k++) {
      const sub = "/" + parts.slice(0, parts.length - k + 1).join("/") + "/";
      relative.push(`${sub}${PLUGIN_NAME}/page/`);
      relative.push(`${sub}api/${PLUGIN_NAME}/page/`);
      relative.push(`${sub}plugin/${PLUGIN_NAME}/page/`);
      relative.push(`${sub}${PLUGIN_NAME}/`);
      relative.push(`${sub}api/${PLUGIN_NAME}/`);
      relative.push(`${sub}plugin/${PLUGIN_NAME}/`);
    }
  }
  // 去重保序
  const seenRel = new Set();
  const uniqRel = [];
  for (const r of relative) { if (!seenRel.has(r)) { seenRel.add(r); uniqRel.push(r); } }

  // 先尝试相对路径（最高优先级：正确的同源路径 + 端口 + 协议自动匹配）
  const out = uniqRel.slice();
  // 再加上绝对路径（同源情况下与相对等价；跨端口/协议时一定会失败）
  for (const r of uniqRel) {
    out.push(origin + r);
  }
  return out;
}

async function fetchJson(path, method, body, qs) {
  const qparts = [];
  if (qs && typeof qs === "object") {
    for (const [k, v] of Object.entries(qs)) {
      if (v === undefined || v === null || v === "") continue;
      qparts.push(encodeURIComponent(k) + "=" + encodeURIComponent(String(v)));
    }
  }
  // 自动附加 asset_token（AstrBot 页面访问鉴权）
  if (_ASSET_TOKEN) {
    let already = false;
    for (const kv of qparts) if (kv.startsWith("asset_token=") || kv.startsWith("token=")) { already = true; break; }
    if (!already) qparts.push("asset_token=" + encodeURIComponent(_ASSET_TOKEN));
  }
  const qsStr = qparts.length ? "?" + qparts.join("&") : "";
  const subPath = `${path}${qsStr}`;

  const opts = {
    method: method || "GET",
    // 注意：iframe origin=null 场景下 credentials: 'same-origin' 会导致请求不发 cookies，
    // 但我们主要靠 asset_token 参数鉴权，所以改成 omit 更稳，避免预检
    credentials: "omit",
    headers: { Accept: "application/json" },
  };
  if (method !== "GET" && method !== "HEAD") {
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body || {});
  }

  const prefixes = _fetchBasePrefix ? [_fetchBasePrefix] : candidatePrefixes();

  let lastErr = null;
  let lastStatuses = [];
  let triedList = [];
  for (const prefix of prefixes) {
    let url;
    try {
      url = (prefix.startsWith("http:") || prefix.startsWith("https:") || prefix.startsWith("/"))
        ? prefix + subPath.replace(/^\/+/, "")
        : (prefix + subPath.replace(/^\/+/, ""));
      // 对相对路径交给 fetch 自动解析
    } catch (e) {
      lastErr = e;
      continue;
    }
    triedList.push(url);
    try {
      const res = await fetch(url, opts);
      let text = "";
      try { text = await res.text(); } catch (_) {}
      lastStatuses.push(`${res.status}@${url}`);
      if (res.ok) {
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
      lastStatuses.push(`ERR(${e && e.message ? e.message : String(e)})@${url}`);
    }
  }

  // 全部失败：输出完整诊断
  const msg = lastErr ? (lastErr.message || String(lastErr)) : "fetch 无可用候选路径";
  const hintLines = [];
  hintLines.push("完整尝试序列 (" + triedList.length + "):");
  // Failed to fetch 通常不是路径问题，而是 网络/CORS/混合内容/iframe sandbox
  const isFailedToFetch = /Failed to fetch/i.test(String(msg)) || /TypeError: Failed to fetch/i.test(String(msg));
  if (isFailedToFetch) {
    hintLines.push("⚠️  'Failed to fetch' 常见原因：");
    hintLines.push("  1) 混合内容：页面为 https，但 fetch 目标为 http（请确认 AstrBot 监听端口是否也走 HTTPS）");
    hintLines.push("  2) iframe sandbox 限制了 fetch 跨域/同端口（需要原生 bridge）");
    hintLines.push("  3) AstrBot Web 后端真实端口 ≠ " + (window.location.port || "default") + "（浏览器地址栏可能是代理端口）");
    hintLines.push("  4) WebSocket/postMessage bridge 未就绪 → 请点页面顶部「🔍 诊断」按钮把结果贴给作者");
  }
  hintLines.push("具体每个 URL 的状态（最后 12 条）：");
  const tail = lastStatuses.slice(-12);
  for (const s of tail) hintLines.push("  · " + s);
  throw new Error(`直连 API 失败：${msg}\n${hintLines.join("\n")}`);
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

  // 先等 bridge ready（AstrBot 某些版本 ready() 后才会真正注入 apiGet/apiPost）
  try {
    await ensureBridgeReady();
  } catch (e) {
    console.warn("ensureBridgeReady 报错，继续", e);
  }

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
  // 诊断按钮（点击后弹窗展示 bridge 扫描结果 + 每个前缀的探测结果）
  diagLines.push(
    `<button id="btn-diag-01" class="btn mini" type="button" style="vertical-align:middle;margin-left:6px;">🔍 诊断</button>`
  );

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
        `生成 Provider：<b>${escapeHtml(status.summary_provider_id)}</b> · ` +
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
  // 给诊断按钮绑定事件（innerHTML 会重建元素，所以每次 render 后都绑定）
  setTimeout(bindDiag, 0);
}

async function bindDiag() {
  const b = document.getElementById("btn-diag-01");
  if (!b) return;
  b.onclick = runDiagnostics;
}

async function runDiagnostics() {
  // 1) 输出 bridge 扫描
  const parts = [];
  parts.push("===== Bridge / Window 诊断 =====\n");
  try { parts.push(diagBridgeText()); } catch (e) { parts.push("ERR: " + String(e)); }
  parts.push("\n===== 候选前缀数目 =====\n");
  const candidates = candidatePrefixes();
  parts.push("共 " + candidates.length + " 个候选前缀（先相对后绝对）\n");
  parts.push("前 8 个：" + candidates.slice(0, 8).join("\n   ") + "\n");
  parts.push("\n===== 逐个探测 status API（最多前 16 条，并发 4） =====\n");
  // 并发探测，把每个前缀拼 status 试一下
  const probes = [];
  const toTry = candidates.slice(0, 16);
  const chunk = 4;
  for (let i = 0; i < toTry.length; i += chunk) {
    const sub = toTry.slice(i, i + chunk);
    const proms = sub.map(async (prefix) => {
      let url = prefix + "status";
      if (_ASSET_TOKEN) {
        url += (url.includes("?") ? "&" : "?") + "asset_token=" + encodeURIComponent(_ASSET_TOKEN);
      }
      const t0 = performance.now();
      try {
        const res = await fetch(url, { method: "GET", credentials: "omit", headers: { Accept: "application/json" } });
        const dt = Math.round(performance.now() - t0);
        let text = "";
        try { text = await res.text(); } catch (_) {}
        return { prefix, url, ok: res.ok, status: res.status, dt, body: (text || "").slice(0, 120) };
      } catch (e) {
        const dt = Math.round(performance.now() - t0);
        return { prefix, url, ok: false, status: -1, dt, err: e && e.message ? e.message : String(e) };
      }
    });
    const subRes = await Promise.all(proms);
    probes.push(...subRes);
  }
  for (const p of probes) {
    if (p.ok) {
      parts.push(`OK  ${p.dt.toString().padStart(5, " ")}ms  HTTP ${p.status}  ${p.url}\n      body: ${p.body || "(empty)"}\n`);
    } else {
      if (p.status > 0) parts.push(`    ${p.dt.toString().padStart(5, " ")}ms  HTTP ${p.status}  ${p.url}\n      body: ${p.body || "(empty)"}\n`);
      else parts.push(`    ${p.dt.toString().padStart(5, " ")}ms  ERR ${p.err || ""}  ${p.url}\n`);
    }
  }
  const firstOk = probes.find(p => p.ok);
  if (firstOk) {
    parts.push("\n✅  命中有效前缀: " + firstOk.prefix + "\n");
  } else {
    parts.push("\n❌  所有候选都未命中。请把本诊断完整贴给作者。\n");
  }
  const text = parts.join("");
  // 用一个简洁的 modal 展示
  showDiagModal(text);
}

function showDiagModal(text) {
  let el = document.getElementById("diag-modal");
  if (!el) {
    el = document.createElement("div");
    el.id = "diag-modal";
    el.style.cssText = "position:fixed;inset:0;background:rgba(17,24,39,.55);display:flex;align-items:center;justify-content:center;z-index:99999;padding:24px;";
    el.innerHTML =
      `<div style="width:min(960px,96vw);max-height:86vh;overflow:auto;background:#fff;border-radius:10px;box-shadow:0 12px 40px rgba(0,0,0,.2);padding:18px 20px;">
        <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:10px;">
          <div style="font-size:15px;font-weight:600;color:#111827;">交互印象插件诊断结果（请全选复制给作者）</div>
          <div>
            <button id="diag-copy" class="btn mini" type="button" style="margin-right:8px;">📋 复制</button>
            <button id="diag-close" class="btn mini" type="button">关闭</button>
          </div>
        </div>
        <pre id="diag-body" style="margin:0;background:#0b1020;color:#e5e7eb;font-size:12.5px;line-height:1.55;padding:14px 16px;border-radius:8px;white-space:pre-wrap;word-break:break-all;"></pre>
      </div>`;
    document.body.appendChild(el);
    el.addEventListener("click", (e) => { if (e.target === el) el.remove(); });
    el.querySelector("#diag-close").onclick = () => el.remove();
    el.querySelector("#diag-copy").onclick = () => {
      const b = el.querySelector("#diag-body").innerText;
      try {
        navigator.clipboard.writeText(b).then(() => toast("已复制到剪贴板", "success"), () => fallbackCopy(b));
      } catch (_) { fallbackCopy(b); }
    };
  }
  el.querySelector("#diag-body").innerText = text;
  el.style.display = "flex";
}

function fallbackCopy(s) {
  try {
    const ta = document.createElement("textarea");
    ta.value = s;
    ta.style.position = "fixed";
    ta.style.left = "-9999px";
    document.body.appendChild(ta);
    ta.select();
    document.execCommand("copy");
    document.body.removeChild(ta);
    toast("已复制（fallback）", "success");
  } catch (e) {
    toast("复制失败，请手动复制", "error");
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
    // 先轮询等待 bridge 注入（最多 6s），超时则降级到直连 fetch
    await initBridge();
    await renderAll();
  } catch (e) {
    console.error(e);
    if (summaryEl) {
      summaryEl.textContent = "启动失败：" + (e && e.message ? e.message : String(e));
    }
  }
})();
