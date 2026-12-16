const defaultReplyConfig = {
    draw_pending_message: "🎨 收到灵感，正在绘制...",
    selfie_pending_message: "ℹ️ 正在为「{persona_name}」生成自拍，请稍候...",
    draw_error_message: "💥 绘制失败: {error}",
    selfie_error_message: "💥 自拍生成失败: {error}"
};

const defaultCacheConfig = {
    enable_scheduled_cleanup: false,
    scheduled_cleanup_interval_hours: 24,
    enable_size_limit_cleanup: false,
    max_cache_size_mb: 512
};

const GEMINI_OFFICIAL_BASE_URL = "https://generativelanguage.googleapis.com/v1beta";
const GEMINI_DEFAULT_MODEL = "gemini-3.1-flash-image";
const GEMINI_DEFAULT_MODELS = [GEMINI_DEFAULT_MODEL, "gemini-3-pro-image-preview"];

const mockConfig = {
    permission_config: { usable_users: "", allowed_users: "", blocked_users: "", unlimited_groups: "" },
    usage_config: {
        enable_daily_limit: false,
        daily_image_limit: 20,
        enable_checkin: false,
        checkin_bonus_min: 1,
        checkin_bonus_max: 3
    },
    cache_config: { ...defaultCacheConfig },
    reply_config: { ...defaultReplyConfig },
    persona_config: {
        active_persona_id: "default",
        persona_name: "默认助理",
        persona_base_prompt: "",
        persona_ref_image: [],
        profiles: [
            { id: "default", persona_name: "默认助理", persona_base_prompt: "", persona_ref_image: [] }
        ]
    },
    optimizer_config: {
        enable_optimizer: true,
        use_astrbot_provider: false,
        optimizer_style: "手机日常原生感",
        chain_optimizer: "node_1",
        optimizer_model: "gpt-4o-mini",
        optimizer_timeout: 15,
        max_batch_count: 0,
        optimizer_custom_prompt: ""
    },
    router_config: { chain_text2img: "node_1", chain_selfie: "node_1", chain_video: "video_node_1" },
    presets: ["写真:daily smartphone portrait --size 1024x1024"],
    providers: [
        { id: "node_1", api_type: "openai_image", base_url: "https://api.example.com/v1", model: "gpt-image-2.6-flare", available_models: ["gpt-image-2.6-flare", "gpt-image-2.6-sunburst"], timeout: 120, default_params: "", async_image_task: false, reference_image_mode: "auto", max_reference_images: 0, async_poll_timeout: 0, async_poll_path: "", api_keys: "" }
    ],
    video_providers: [
        { id: "video_node_1", api_type: "async_task", base_url: "https://api.example.com/v1", model: "veo", available_models: ["veo"], timeout: 300, default_size: "", default_params: "", api_keys: "" }
    ],
    verbose_report: false,
    show_generation_time: false,
    show_request_model: false
};

const mockUsageStats = {
    date: new Date().toISOString().slice(0, 10),
    total: 0,
    users: [],
    quota: { enabled: false, daily_limit: 0 }
};

const mockCacheStats = {
    total: { count: 0, bytes: 0, human_size: "0 B" },
    dirs: {
        temp_images: { count: 0, bytes: 0, human_size: "0 B" },
        user_refs: { count: 0, bytes: 0, human_size: "0 B" }
    },
    targets: ["temp_images", "user_refs"]
};

const bridge = window.AstrBotPluginPage || {
    ready: async () => ({}),
    apiGet: async (name) => JSON.parse(JSON.stringify(
        name === "get_usage_stats"
            ? { success: true, stats: mockUsageStats }
            : name === "get_cache_stats"
                ? { success: true, stats: mockCacheStats }
                : mockConfig
    )),
    apiPost: async (name, payload) => {
        console.info(`[OmniDraw local preview] ${name}`);
        return { success: true, stats: mockCacheStats, cleanup: { deleted_count: 0, human_deleted_size: "0 B" } };
    }
};

let state = {
    permission_config: { usable_users: "", allowed_users: "", blocked_users: "", unlimited_groups: "" },
    usage_config: {
        enable_daily_limit: false,
        daily_image_limit: 20,
        enable_checkin: false,
        checkin_bonus_min: 1,
        checkin_bonus_max: 3
    },
    usage_stats: { date: "", total: 0, users: [], quota: { enabled: false, daily_limit: 0 } },
    cache_config: { ...defaultCacheConfig },
    cache_stats: JSON.parse(JSON.stringify(mockCacheStats)),
    reply_config: { ...defaultReplyConfig },
    persona_config: { active_persona_id: "default", profiles: [], persona_ref_image: [] },
    optimizer_config: {},
    router_config: {},
    route_backup_enabled: { text2img: false, selfie: false, video: false },
    presets: [],
    providers: [],
    video_providers: [],
    verbose_report: false,
    show_generation_time: false,
    show_request_model: false
};

let initialized = false;
let dirtyState = false;
let editRevision = 0;
let usageRequestVersion = 0;
let cacheRequestVersion = 0;
let usageRequest = null;
let cacheRequest = null;
let usageLoaded = false;
let cacheLoaded = false;
let activeTabId = "tab-basic";
const expandedAdvancedProviders = new Set();
const openedTabs = new Set([activeTabId]);
const deferredPanels = new Map();
const renderedMarkup = new WeakMap();
const previewReferences = new Map();
const previewObjectUrls = new Set();
const previewRequests = new Map();
const previewQueue = [];
let previewObserver = null;
let previewGeneration = 0;
let activePreviewRequests = 0;
// Keep fields not represented by this UI intact during a read/edit/save cycle.
let originalConfig = {};

function escapeHtml(value) {
    return String(value ?? "").replace(/[&<>"']/g, (char) => ({
        "&": "&amp;",
        "<": "&lt;",
        ">": "&gt;",
        '"': "&quot;",
        "'": "&#39;"
    }[char]));
}

function parsePreset(rawPreset) {
    if (typeof rawPreset === "object" && rawPreset !== null) {
        return { name: rawPreset.name || "", prompt: rawPreset.prompt || "" };
    }
    const text = String(rawPreset || "");
    const idx = text.indexOf(":");
    if (idx === -1) return { name: text, prompt: "" };
    return { name: text.slice(0, idx), prompt: text.slice(idx + 1) };
}

const deepFind = (obj, keys, def = "") => {
    if (!obj) return def;
    for (const key of keys) {
        if (obj[key] !== undefined) return obj[key];
    }
    return def;
};

const byId = (id) => document.getElementById(id);

function notifyRender(root) {
    if (root) window.dispatchEvent(new CustomEvent("omnidraw:render", { detail: { root } }));
}

function replaceMarkup(container, html) {
    if (renderedMarkup.get(container) === html) return;
    window.dispatchEvent(new CustomEvent("omnidraw:dispose", { detail: { root: container } }));
    container.innerHTML = html;
    renderedMarkup.set(container, html);
    notifyRender(container);
}

function deferPanel(tabId, render) {
    if (activeTabId === tabId) return false;
    if (!deferredPanels.has(tabId)) deferredPanels.set(tabId, new Set());
    deferredPanels.get(tabId).add(render);
    return true;
}

function normalizeModelList(value) {
    const source = Array.isArray(value) ? value : String(value || "").split(/[\r\n,]+/);
    return [...new Set(source.map((item) => String(item).trim()).filter(Boolean))];
}

function normalizeTextAreaKeys(value) {
    return Array.isArray(value) ? value.join("\n") : String(value || "");
}

function maskApiKeyText(value) {
    return normalizeTextAreaKeys(value)
        .split(/\r?\n/)
        .map((item) => item.trim())
        .filter(Boolean)
        .map((item) => item.startsWith("••••") ? item : `••••${item.length >= 4 ? item.slice(-4) : ""}`)
        .join("\n");
}

function mergeUniqueModels(...groups) {
    return [...new Set(groups.flat().map((item) => String(item || "").trim()).filter(Boolean))];
}

function applyImageProviderDefaults(provider) {
    if (!provider || provider.api_type !== "gemini_official") return provider;
    provider.available_models = mergeUniqueModels(provider.available_models || [], GEMINI_DEFAULT_MODELS);
    if (!String(provider.model || "").trim()) {
        provider.model = provider.available_models[0] || GEMINI_DEFAULT_MODEL;
    }
    const timeout = parseFloat(provider.timeout);
    provider.timeout = Number.isFinite(timeout) && timeout >= 120 ? timeout : 120;
    return provider;
}

function readNonnegativeIntInput(id, fallback = 0) {
    const parsed = parseInt(byId(id)?.value, 10);
    return Number.isFinite(parsed) && parsed >= 0 ? parsed : fallback;
}

function normalizeBool(value) {
    if (typeof value === "boolean") return value;
    if (typeof value === "number") return value !== 0;
    return !["", "0", "false", "no", "off", "关闭"].includes(String(value ?? "").trim().toLowerCase());
}

function normalizeIdText(value) {
    const source = Array.isArray(value)
        ? value.flatMap((item) => String(item || "").split(/[\s,]+/))
        : String(value || "").split(/[\s,]+/);
    return [...new Set(source.map((item) => String(item).trim()).filter(Boolean))].join("\n");
}

function splitChain(value) {
    const source = Array.isArray(value)
        ? value
        : String(value || "").replace(/\r/g, "\n").split(/[\s,]+/);
    const seen = new Set();
    return source
        .map((item) => String(item || "").trim())
        .filter((item) => {
            if (!item || seen.has(item)) return false;
            seen.add(item);
            return true;
        });
}

function joinChain(value) {
    return splitChain(value).join(",");
}

function mergeIdText(...values) {
    return normalizeIdText(values.flatMap((value) => normalizeIdText(value).split("\n")));
}

function normalizePermissionConfig(value = {}) {
    return {
        usable_users: mergeIdText(value.usable_users, value.access_users, value.use_whitelist),
        allowed_users: mergeIdText(value.allowed_users, value.unlimited_users, value.user_whitelist),
        blocked_users: mergeIdText(value.blocked_users, value.user_blacklist),
        unlimited_groups: mergeIdText(value.unlimited_groups, value.group_whitelist)
    };
}

function normalizeUsageConfig(value = {}) {
    const limit = parseInt(value.daily_image_limit ?? 20, 10);
    const bonusMin = parseInt(value.checkin_bonus_min ?? 1, 10);
    const bonusMax = parseInt(value.checkin_bonus_max ?? 3, 10);
    const normalizedMin = Number.isFinite(bonusMin) && bonusMin >= 0 ? bonusMin : 1;
    const normalizedMax = Number.isFinite(bonusMax) && bonusMax >= 0 ? bonusMax : 3;
    return {
        enable_daily_limit: normalizeBool(value.enable_daily_limit),
        daily_image_limit: Number.isFinite(limit) && limit >= 0 ? limit : 20,
        enable_checkin: normalizeBool(value.enable_checkin),
        checkin_bonus_min: normalizedMin,
        checkin_bonus_max: Math.max(normalizedMin, normalizedMax)
    };
}

function normalizeCacheConfig(value = {}) {
    const interval = parseInt(value.scheduled_cleanup_interval_hours ?? defaultCacheConfig.scheduled_cleanup_interval_hours, 10);
    const maxMb = parseInt(value.max_cache_size_mb ?? defaultCacheConfig.max_cache_size_mb, 10);
    return {
        enable_scheduled_cleanup: normalizeBool(value.enable_scheduled_cleanup),
        scheduled_cleanup_interval_hours: Number.isFinite(interval) && interval > 0 ? interval : defaultCacheConfig.scheduled_cleanup_interval_hours,
        enable_size_limit_cleanup: normalizeBool(value.enable_size_limit_cleanup),
        max_cache_size_mb: Number.isFinite(maxMb) && maxMb > 0 ? maxMb : defaultCacheConfig.max_cache_size_mb
    };
}

function normalizeReplyConfig(value = {}) {
    return {
        draw_pending_message: String(value.draw_pending_message ?? defaultReplyConfig.draw_pending_message).trim() || defaultReplyConfig.draw_pending_message,
        selfie_pending_message: String(value.selfie_pending_message ?? defaultReplyConfig.selfie_pending_message).trim() || defaultReplyConfig.selfie_pending_message,
        draw_error_message: String(value.draw_error_message ?? defaultReplyConfig.draw_error_message).trim() || defaultReplyConfig.draw_error_message,
        selfie_error_message: String(value.selfie_error_message ?? defaultReplyConfig.selfie_error_message).trim() || defaultReplyConfig.selfie_error_message
    };
}

function normalizeUsageStats(value = {}) {
    const stats = value.stats || value;
    const rawUsers = Array.isArray(stats.users)
        ? stats.users
        : Object.entries(stats.users || {}).map(([userId, record]) => ({ user_id: userId, ...(record || {}) }));
    const users = rawUsers
        .map((user) => ({
            user_id: String(user.user_id || user.id || "").trim(),
            display_name: String(user.display_name || user.name || "").trim(),
            count: parseInt(user.count || 0, 10) || 0,
            bonus: parseInt(user.bonus || 0, 10) || 0,
            checkin_at: parseInt(user.checkin_at || 0, 10) || 0,
            group_id: String(user.group_id || "").trim(),
            access_level: String(user.access_level || "limited").trim(),
            last_at: parseInt(user.last_at || 0, 10) || 0
        }))
        .filter((user) => user.user_id)
        .sort((a, b) => b.count - a.count || a.user_id.localeCompare(b.user_id));
    const total = Number.isFinite(parseInt(stats.total, 10))
        ? parseInt(stats.total, 10)
        : users.reduce((sum, user) => sum + user.count, 0);
    return {
        date: stats.date || "",
        total,
        users,
        quota: {
            enabled: Boolean(stats.quota?.enabled),
            daily_limit: parseInt(stats.quota?.daily_limit || 0, 10) || 0,
            checkin_enabled: Boolean(stats.quota?.checkin_enabled),
            checkin_bonus_min: parseInt(stats.quota?.checkin_bonus_min || 0, 10) || 0,
            checkin_bonus_max: parseInt(stats.quota?.checkin_bonus_max || 0, 10) || 0
        }
    };
}

function normalizeCacheStats(value = {}) {
    const stats = value.stats || value;
    const dirs = stats.dirs || {};
    const normalizeDir = (name) => ({
        count: parseInt(dirs[name]?.count || 0, 10) || 0,
        bytes: parseInt(dirs[name]?.bytes || 0, 10) || 0,
        human_size: String(dirs[name]?.human_size || "0 B")
    });
    const totalBytes = parseInt(stats.total?.bytes || 0, 10) || 0;
    return {
        total: {
            count: parseInt(stats.total?.count || 0, 10) || 0,
            bytes: totalBytes,
            human_size: String(stats.total?.human_size || formatBytes(totalBytes))
        },
        dirs: {
            temp_images: normalizeDir("temp_images"),
            user_refs: normalizeDir("user_refs")
        },
        targets: Array.isArray(stats.targets) ? stats.targets : ["temp_images", "user_refs"]
    };
}

function formatBytes(size) {
    let value = Math.max(0, Number(size) || 0);
    const units = ["B", "KB", "MB", "GB"];
    for (const unit of units) {
        if (value < 1024 || unit === "GB") {
            return unit === "B" ? `${Math.round(value)} B` : `${value.toFixed(1)} ${unit}`;
        }
        value /= 1024;
    }
    return `${value.toFixed(1)} GB`;
}

function formatUsageTime(timestamp) {
    if (!timestamp) return "—";
    return new Date(timestamp * 1000).toLocaleString("zh-CN", {
        month: "2-digit",
        day: "2-digit",
        hour: "2-digit",
        minute: "2-digit"
    });
}

function normalizePersonaImages(value) {
    if (typeof value === "string" && value.trim()) return [value];
    if (Array.isArray(value)) return value.filter(Boolean);
    return [];
}

function makePersonaId(seed, fallbackIndex = 1) {
    const ascii = String(seed || "")
        .trim()
        .toLowerCase()
        .replace(/[^a-z0-9_-]+/g, "_")
        .replace(/^_+|_+$/g, "");
    return ascii || `persona_${fallbackIndex}`;
}

function uniquePersonaId(seed, index, usedIds) {
    const base = makePersonaId(seed, index + 1);
    let candidate = base;
    let suffix = 2;
    while (usedIds.has(candidate)) {
        candidate = `${base}_${suffix}`;
        suffix += 1;
    }
    usedIds.add(candidate);
    return candidate;
}

function normalizePersonaProfiles(rawPersonaConfig = {}) {
    const rawProfiles = Array.isArray(rawPersonaConfig.profiles) && rawPersonaConfig.profiles.length
        ? rawPersonaConfig.profiles
        : [{
            id: rawPersonaConfig.active_persona_id || rawPersonaConfig.persona_id || "default",
            persona_name: rawPersonaConfig.persona_name || "默认助理",
            persona_base_prompt: rawPersonaConfig.persona_base_prompt || "",
            persona_ref_image: rawPersonaConfig.persona_ref_image || rawPersonaConfig.persona_ref_images || []
        }];

    const usedIds = new Set();
    const profiles = rawProfiles.map((profile, index) => {
        const source = profile && typeof profile === "object" ? profile : {};
        const name = String(source.persona_name || source.name || (index === 0 ? "默认助理" : `人设 ${index + 1}`)).trim() || (index === 0 ? "默认助理" : `人设 ${index + 1}`);
        const id = uniquePersonaId(source.id || (index === 0 ? "default" : name), index, usedIds);
        return {
            ...source,
            id,
            persona_name: name,
            persona_base_prompt: String(source.persona_base_prompt ?? source.base_prompt ?? ""),
            persona_ref_image: normalizePersonaImages(source.persona_ref_image ?? source.persona_ref_images ?? source.ref_images)
        };
    });

    if (!profiles.length) {
        profiles.push({ id: "default", persona_name: "默认助理", persona_base_prompt: "", persona_ref_image: [] });
    }

    const requestedActive = String(rawPersonaConfig.active_persona_id || "").trim();
    const requestedActiveLower = requestedActive.toLowerCase();
    const activeProfile = profiles.find((profile) => profile.id === requestedActive || profile.id.toLowerCase() === requestedActiveLower) || profiles[0];
    return {
        active_persona_id: activeProfile.id,
        profiles,
        persona_name: activeProfile.persona_name,
        persona_base_prompt: activeProfile.persona_base_prompt,
        persona_ref_image: activeProfile.persona_ref_image
    };
}

function getActivePersona() {
    if (!Array.isArray(state.persona_config.profiles) || !state.persona_config.profiles.length) {
        state.persona_config.profiles = [{ id: "default", persona_name: "默认助理", persona_base_prompt: "", persona_ref_image: [] }];
    }
    let active = state.persona_config.profiles.find((profile) => profile.id === state.persona_config.active_persona_id);
    if (!active) {
        active = state.persona_config.profiles[0];
        state.persona_config.active_persona_id = active.id;
    }
    active.persona_ref_image = normalizePersonaImages(active.persona_ref_image);
    return active;
}

function syncActivePersonaMirror() {
    const active = getActivePersona();
    state.persona_config.active_persona_id = active.id;
    state.persona_config.persona_name = active.persona_name;
    state.persona_config.persona_base_prompt = active.persona_base_prompt;
    state.persona_config.persona_ref_image = active.persona_ref_image;
}

function writeActivePersonaFieldsFromForm() {
    const active = getActivePersona();
    const nameInput = byId("persona_name");
    const promptInput = byId("persona_prompt");
    if (nameInput) active.persona_name = nameInput.value.trim() || "未命名人设";
    if (promptInput) active.persona_base_prompt = promptInput.value;
    syncActivePersonaMirror();
}

function bindPersonaFields() {
    syncActivePersonaMirror();
    const active = getActivePersona();
    byId("persona_name").value = active.persona_name || "默认助理";
    byId("persona_prompt").value = active.persona_base_prompt || "";
}

const defaultChibiConfig = {
    enable_chibi: false,
    chibi_ref_image: "",
    chibi_keywords: "Q版,q版,chibi,二头身,三头身,四头身,迷你版,小小只,萌版,团子",
    chibi_prompt: "Q-version chibi proportions, about two heads tall, big head and small body, rounded and cute",
    chibi_base_prompt: ""
};

function normalizeChibiConfig(raw) {
    const source = raw && typeof raw === "object" ? raw : {};
    const keywords = Array.isArray(source.chibi_keywords)
        ? source.chibi_keywords.join(",")
        : String(source.chibi_keywords || "").trim();
    return {
        ...source,
        enable_chibi: source.enable_chibi === true || source.enable_chibi === "true" || source.enable_chibi === 1,
        chibi_ref_image: String(source.chibi_ref_image || ""),
        chibi_keywords: keywords || defaultChibiConfig.chibi_keywords,
        chibi_prompt: String(source.chibi_prompt || "").trim() || defaultChibiConfig.chibi_prompt,
        chibi_base_prompt: String(source.chibi_base_prompt || "")
    };
}

function bindChibiFields() {
    const chibi = normalizeChibiConfig(state.persona_config.chibi_config);
    state.persona_config.chibi_config = chibi;
    const enable = byId("chibi_enable");
    if (!enable) return;
    enable.checked = Boolean(chibi.enable_chibi);
    byId("chibi_ref_image").value = chibi.chibi_ref_image || "";
    byId("chibi_keywords").value = chibi.chibi_keywords || "";
    byId("chibi_prompt").value = chibi.chibi_prompt || "";
    byId("chibi_base_prompt").value = chibi.chibi_base_prompt || "";
}

function readChibiFields() {
    const enable = byId("chibi_enable");
    if (!enable) return;
    const chibi = normalizeChibiConfig(state.persona_config.chibi_config);
    chibi.enable_chibi = enable.checked;
    chibi.chibi_ref_image = byId("chibi_ref_image").value.trim();
    chibi.chibi_keywords = byId("chibi_keywords").value.trim() || defaultChibiConfig.chibi_keywords;
    chibi.chibi_prompt = byId("chibi_prompt").value.trim() || defaultChibiConfig.chibi_prompt;
    chibi.chibi_base_prompt = byId("chibi_base_prompt").value.trim();
    state.persona_config.chibi_config = chibi;
}

function showToast(message, type = "success") {
    window.dispatchEvent(new CustomEvent("omnidraw:toast", { detail: { message, type } }));
}

function setDirty(force) {
    if (!initialized) return;
    if (typeof force !== "boolean") editRevision += 1;
    dirtyState = typeof force === "boolean" ? force : true;
    const isDirty = dirtyState;
    document.body.classList.toggle("is-dirty", isDirty);
    const saveState = byId("save-state");
    if (saveState) saveState.textContent = isDirty ? "有未保存更改" : "配置已同步";
}

function uniqueProviderId(prefix, providers) {
    const used = new Set((providers || []).map((provider) => String(provider.id || "").trim()));
    let index = providers.length + 1;
    let candidate = `${prefix}${index}`;
    while (used.has(candidate)) {
        index += 1;
        candidate = `${prefix}${index}`;
    }
    return candidate;
}

function updateMetrics() {
    byId("metric-image-nodes").textContent = state.providers.length;
    byId("metric-video-nodes").textContent = state.video_providers.length;
    byId("metric-presets").textContent = state.presets.filter((preset) => preset.name.trim()).length;
    byId("metric-today-images").textContent = usageLoaded ? (state.usage_stats.total || 0) : "—";
}

function usageAccessLabel(level) {
    return ({
        limited: "受限",
        usable_user: "可使用白名单",
        unlimited_user: "用户白名单",
        unlimited_group: "群白名单",
        not_usable_user: "未在可使用白名单",
        blocked_user: "黑名单"
    }[level] || "受限");
}

function renderUsageStats() {
    updateMetrics();
    if (deferPanel("tab-usage", renderUsageStats)) return;
    const stats = state.usage_stats || {};
    byId("usage-stat-date").textContent = stats.date || "今日";
    byId("usage-stat-total").textContent = stats.total || 0;
    byId("usage-stat-users").textContent = (stats.users || []).length;
    byId("usage-stat-limit").textContent = state.usage_config.enable_daily_limit
        ? `${state.usage_config.daily_image_limit} 张/人${state.usage_config.enable_checkin ? " + 签到" : ""}`
        : "不限";

    const container = byId("usage-users-container");
    if (!container) return;
    const users = stats.users || [];
    replaceMarkup(container, users.map((user) => {
        const label = user.display_name && user.display_name !== user.user_id
            ? `${escapeHtml(user.display_name)} · ${escapeHtml(user.user_id)}`
            : escapeHtml(user.user_id);
        const accessLabel = usageAccessLabel(user.access_level);
        const isUnlimited = user.access_level === "unlimited_user" || user.access_level === "unlimited_group";
        const effectiveLimit = (state.usage_config.daily_image_limit || 0) + (user.bonus || 0);
        const quotaText = state.usage_config.enable_daily_limit
            ? (isUnlimited ? `${user.count} · 不限` : `${user.count}/${effectiveLimit}`)
            : `${user.count}`;
        const meta = [`最后生成 ${formatUsageTime(user.last_at)}`, accessLabel];
        if (user.group_id) meta.push(`群 ${escapeHtml(user.group_id)}`);
        if (user.bonus) meta.push(`签到 +${user.bonus}`);
        if (user.checkin_at) meta.push(`签到 ${formatUsageTime(user.checkin_at)}`);
        return `
            <div class="usage-user-row">
                <div class="usage-user-main">
                    <strong>${label}</strong>
                    <small>${meta.join(" · ")}</small>
                </div>
                <span>${quotaText}</span>
            </div>
        `;
    }).join("") || `<div class="empty-state">${usageLoaded ? "今日暂无生图记录" : "统计尚未加载"}</div>`);
}

async function loadUsageStats(showToastOnSuccess = false) {
    try {
        if (!usageRequest) {
            const requestVersion = ++usageRequestVersion;
            usageRequest = (async () => {
                try {
                    byId("usage-stat-date").textContent = "统计读取中...";
                    const res = await bridge.apiGet("get_usage_stats");
                    if (requestVersion !== usageRequestVersion) return;
                    if (res?.success === false) throw new Error(res.message || "统计读取失败");
                    state.usage_stats = normalizeUsageStats(res?.stats || res || {});
                    usageLoaded = true;
                    renderUsageStats();
                } finally {
                    usageRequest = null;
                }
            })();
        }
        await usageRequest;
        if (showToastOnSuccess) showToast("统计已刷新");
    } catch (error) {
        console.error(error);
        if (showToastOnSuccess) showToast("统计刷新失败", "error");
        renderUsageStats();
    }
}

function renderCacheStats() {
    if (deferPanel("tab-usage", renderCacheStats)) return;
    const stats = normalizeCacheStats(state.cache_stats || {});
    state.cache_stats = stats;
    const total = stats.total || {};
    const temp = stats.dirs?.temp_images || {};
    const refs = stats.dirs?.user_refs || {};
    if (byId("cache-total-count")) byId("cache-total-count").textContent = total.count || 0;
    if (byId("cache-total-size")) byId("cache-total-size").textContent = total.human_size || "0 B";
    if (byId("cache-temp-count")) byId("cache-temp-count").textContent = temp.count || 0;
    if (byId("cache-temp-size")) byId("cache-temp-size").textContent = temp.human_size || "0 B";
    if (byId("cache-refs-count")) byId("cache-refs-count").textContent = refs.count || 0;
    if (byId("cache-refs-size")) byId("cache-refs-size").textContent = refs.human_size || "0 B";
}

async function loadCacheStats(showToastOnSuccess = false) {
    try {
        if (!cacheRequest) {
            const requestVersion = ++cacheRequestVersion;
            cacheRequest = (async () => {
                try {
                    const res = await bridge.apiGet("get_cache_stats");
                    if (requestVersion !== cacheRequestVersion) return;
                    if (res?.success === false) throw new Error(res.message || "缓存统计读取失败");
                    state.cache_stats = normalizeCacheStats(res?.stats || res || {});
                    cacheLoaded = true;
                    renderCacheStats();
                } finally {
                    cacheRequest = null;
                }
            })();
        }
        await cacheRequest;
        if (showToastOnSuccess) showToast("缓存统计已刷新");
    } catch (error) {
        console.error(error);
        if (showToastOnSuccess) showToast("缓存统计刷新失败", "error");
        renderCacheStats();
    }
}

async function clearCache(btn) {
    btn.disabled = true;
    const originalText = btn.textContent;
    btn.textContent = "清理中...";
    try {
        const res = await bridge.apiPost("clear_cache", {});
        if (res?.success) {
            cacheRequestVersion += 1;
            cacheLoaded = true;
            state.cache_stats = normalizeCacheStats(res.stats || {});
            renderCacheStats();
            const cleanup = res.cleanup || {};
            showToast(`已清理 ${cleanup.deleted_count || 0} 个图片，释放 ${cleanup.human_deleted_size || "0 B"}`);
        } else {
            showToast(res?.message || "缓存清理失败", "error");
        }
    } catch (error) {
        console.error(error);
        showToast(error?.message || "网络错误", "error");
    } finally {
        btn.disabled = false;
        btn.textContent = originalText;
    }
}

const routeDefs = {
    text2img: {
        stateKey: "chain_text2img",
        inputId: "route_img",
        selectorId: "sel-route-img",
        backupSelectorId: "sel-route-img-backup",
        backupToggleId: "route_img_backup",
        fallback: "node_1",
        source: () => state.providers
    },
    selfie: {
        stateKey: "chain_selfie",
        inputId: "route_selfie",
        selectorId: "sel-route-selfie",
        backupSelectorId: "sel-route-selfie-backup",
        backupToggleId: "route_selfie_backup",
        fallback: "node_1",
        source: () => state.providers
    },
    video: {
        stateKey: "chain_video",
        inputId: "route_video",
        selectorId: "sel-route-video",
        backupSelectorId: "sel-route-video-backup",
        backupToggleId: "route_video_backup",
        fallback: "video_node_1",
        source: () => state.video_providers
    }
};

function routeChain(routeName) {
    const def = routeDefs[routeName];
    if (!def) return [];
    const chain = splitChain(state.router_config[def.stateKey]);
    if (chain.length) return chain;
    return def.fallback ? [def.fallback] : [];
}

function routePrimary(routeName) {
    return routeChain(routeName)[0] || "";
}

function routeBackups(routeName) {
    return routeChain(routeName).slice(1);
}

function writeRouteChain(routeName, chain) {
    const def = routeDefs[routeName];
    if (!def) return;
    const normalized = splitChain(chain);
    state.router_config[def.stateKey] = normalized.join(",");
    const hiddenInput = byId(def.inputId);
    if (hiddenInput) hiddenInput.value = normalized[0] || "";
}

function syncRouteFromHidden(routeName) {
    const def = routeDefs[routeName];
    if (!def) return;
    const primary = String(byId(def.inputId)?.value || routePrimary(routeName) || def.fallback || "").trim();
    const backups = state.route_backup_enabled[routeName]
        ? routeBackups(routeName).filter((nodeId) => nodeId !== primary)
        : [];
    writeRouteChain(routeName, primary ? [primary, ...backups] : backups);
}

function setRouteBackupEnabled(routeName, enabled) {
    if (!routeDefs[routeName]) return;
    state.route_backup_enabled[routeName] = Boolean(enabled);
    if (!enabled) {
        writeRouteChain(routeName, [routePrimary(routeName)]);
    }
    renderSelectors(routeName);
}

function handleRouteChipClick(chip) {
    const routeName = chip.getAttribute("data-route");
    const role = chip.getAttribute("data-role");
    const nodeId = chip.getAttribute("data-id");
    if (!routeDefs[routeName] || !nodeId) return;

    const chain = routeChain(routeName);
    const currentPrimary = chain[0] || "";
    let backups = chain.slice(1);

    if (role === "backup") {
        if (nodeId === currentPrimary) return;
        const existingIndex = backups.indexOf(nodeId);
        if (existingIndex === -1) {
            backups.push(nodeId);
        } else {
            backups.splice(existingIndex, 1);
        }
        writeRouteChain(routeName, [currentPrimary, ...backups]);
        renderSelectors(routeName);
        setDirty();
        return;
    }

    backups = backups.filter((backupId) => backupId !== nodeId);
    writeRouteChain(routeName, [nodeId, ...backups]);
    renderSelectors(routeName);
    setDirty();
}

function renderSelectors(changedRoute) {
    const renderPrimaryTo = (routeName) => {
        const def = routeDefs[routeName];
        const container = byId(def.selectorId);
        const hiddenInput = byId(def.inputId);
        if (!container || !hiddenInput) return;
        const currentVal = routePrimary(routeName);
        hiddenInput.value = currentVal;
        const sourceList = def.source();
        const html = sourceList.map((node) => {
            const nodeId = node.id || node["节点ID"];
            if (!nodeId) return "";
            const isActive = nodeId === currentVal;
            return `<button type="button" class="selector-chip ${isActive ? "active" : ""}" aria-pressed="${isActive}" data-route="${routeName}" data-role="primary" data-id="${escapeHtml(nodeId)}">${escapeHtml(nodeId)}</button>`;
        }).join("");
        replaceMarkup(container, html || '<span class="empty-hint">暂无可选节点</span>');
    };

    const renderBackupTo = (routeName) => {
        const def = routeDefs[routeName];
        const container = byId(def.backupSelectorId);
        const toggle = byId(def.backupToggleId);
        if (!container || !toggle) return;

        const primary = routePrimary(routeName);
        const backups = routeBackups(routeName);
        const enabled = Boolean(state.route_backup_enabled[routeName] || backups.length);
        state.route_backup_enabled[routeName] = enabled;
        toggle.checked = enabled;
        toggle.closest(".route-backup-panel")?.classList.toggle("is-enabled", enabled);
        toggle.closest(".route-control")?.classList.toggle("has-backups-enabled", enabled);

        const sourceList = def.source();
        const html = sourceList.map((node) => {
            const nodeId = node.id || node["节点ID"];
            if (!nodeId || nodeId === primary) return "";
            const order = backups.indexOf(nodeId);
            const isActive = order !== -1;
            const orderBadge = isActive ? `<span class="selector-chip-order">${order + 1}</span>` : "";
            return `<button type="button" class="selector-chip ${isActive ? "active" : ""}" aria-pressed="${isActive}" data-route="${routeName}" data-role="backup" data-id="${escapeHtml(nodeId)}"><span>${escapeHtml(nodeId)}</span>${orderBadge}</button>`;
        }).join("");
        replaceMarkup(container, html || '<span class="empty-hint">暂无可选备用节点</span>');
        notifyRender(toggle.parentElement);
    };

    const renderSingleTo = (containerId, sourceList, inputId) => {
        const container = byId(containerId);
        const hiddenInput = byId(inputId);
        if (!container || !hiddenInput) return;
        const currentVal = hiddenInput.value;
        const html = sourceList.map((node) => {
            const nodeId = node.id || node["节点ID"];
            if (!nodeId) return "";
            const isActive = nodeId === currentVal;
            return `<button type="button" class="selector-chip ${isActive ? "active" : ""}" aria-pressed="${isActive}" data-id="${escapeHtml(nodeId)}" data-input="${escapeHtml(inputId)}">${escapeHtml(nodeId)}</button>`;
        }).join("");
        replaceMarkup(container, html || '<span class="empty-hint">暂无可选节点</span>');
    };

    if (!deferPanel("tab-hub", renderSelectors)) {
        for (const routeName of (routeDefs[changedRoute] ? [changedRoute] : Object.keys(routeDefs))) {
            renderPrimaryTo(routeName);
            renderBackupTo(routeName);
        }
    }
    if (!deferPanel("tab-optimizer", renderSelectors)) {
        renderSingleTo("sel-opt-chain", state.providers, "opt_chain");
    }
}

function renderPersonaProfiles() {
    if (deferPanel("tab-persona", renderPersonaProfiles)) return;
    const container = byId("persona-profiles-container");
    if (!container) return;
    syncActivePersonaMirror();
    const profiles = state.persona_config.profiles || [];
    replaceMarkup(container, profiles.map((profile, index) => {
        const isActive = profile.id === state.persona_config.active_persona_id;
        const deleteControl = profiles.length > 1
            ? `<button type="button" class="persona-profile-delete" data-action="del-persona" data-index="${index}" aria-label="删除人设 ${escapeHtml(profile.persona_name)}" title="删除人设">×</button>`
            : "";
        return `
            <div class="persona-profile">
                <button type="button" class="persona-profile-chip ${isActive ? "active" : ""}" data-action="switch-persona" data-index="${index}" aria-pressed="${isActive}">
                    <span class="persona-profile-name">${escapeHtml(profile.persona_name || "未命名人设")}</span>
                    <small>${escapeHtml(profile.id)} · ${normalizePersonaImages(profile.persona_ref_image).length} 图</small>
                </button>
                ${deleteControl}
            </div>
        `;
    }).join(""));
}

function renderPersonaImages() {
    if (deferPanel("tab-persona", renderPersonaImages)) return;
    const container = byId("persona-upload-container");
    if (!container) return;
    releasePersonaPreviews();
    syncActivePersonaMirror();
    container.querySelectorAll(".image-preview-wrapper").forEach((el) => el.remove());
    const trigger = byId("persona-upload-trigger");
    const images = getActivePersona().persona_ref_image || [];
    images.forEach((url, idx) => {
        const wrapper = document.createElement("div");
        wrapper.className = "image-preview-wrapper";
        const img = document.createElement("img");
        const imageRef = String(url || "");
        previewReferences.set(img, imageRef);
        img.referrerPolicy = "no-referrer";
        img.loading = "lazy";
        img.decoding = "async";
        img.className = "image-preview";
        img.alt = `Reference ${idx + 1}`;
        const button = document.createElement("button");
        button.className = "btn-del-img";
        button.dataset.action = "del-persona-img";
        button.dataset.index = String(idx);
        button.type = "button";
        button.setAttribute("aria-label", `删除参考图 ${idx + 1}`);
        button.textContent = "×";
        const retry = document.createElement("button");
        retry.type = "button";
        retry.className = "btn-secondary";
        retry.textContent = "重试预览";
        retry.hidden = true;
        retry.addEventListener("click", () => queuePersonaPreview(img, retry));
        wrapper.append(img, button, retry);
        container.insertBefore(wrapper, trigger);
        if (pagePreviewToken(imageRef)) {
            img.alt = `参考图 ${idx + 1}（加载中）`;
            if (typeof IntersectionObserver === "undefined") queuePersonaPreview(img, retry);
            else {
                previewObserver ??= new IntersectionObserver((entries) => {
                    entries.forEach((entry) => {
                        if (!entry.isIntersecting) return;
                        previewObserver?.unobserve(entry.target);
                        queuePersonaPreview(entry.target, entry.target.parentElement.querySelector(".btn-secondary"));
                    });
                }, { rootMargin: "128px" });
                previewObserver.observe(img);
            }
        } else {
            img.src = imageRef;
        }
    });
    notifyRender(container);
}

function pagePreviewToken(ref) {
    try {
        const parsed = new URL(ref, location.href);
        return parsed.pathname.endsWith("/astrbot_plugin_omnidraw/get_image") ? parsed.searchParams.get("token") : null;
    } catch {
        return null;
    }
}

function releasePersonaPreviews() {
    previewGeneration += 1;
    previewObserver?.disconnect();
    previewObserver = null;
    previewQueue.length = 0;
    previewReferences.forEach((_, image) => image.removeAttribute("src"));
    previewReferences.clear();
    previewObjectUrls.forEach((url) => URL.revokeObjectURL(url));
    previewObjectUrls.clear();
}

function queuePersonaPreview(image, retry) {
    retry.hidden = true;
    image.alt = "参考图加载中...";
    previewQueue.push({ image, retry, generation: previewGeneration });
    pumpPersonaPreviews();
}

function pumpPersonaPreviews() {
    while (activePreviewRequests < 3 && previewQueue.length) {
        const task = previewQueue.shift();
        const { image, retry, generation } = task;
        const ref = previewReferences.get(image);
        if (!ref || generation !== previewGeneration || !image.isConnected) continue;
        activePreviewRequests += 1;
        const requestKey = `${generation}:${ref}`;
        if (!previewRequests.has(requestKey)) {
            previewRequests.set(requestKey, (async () => {
                // The host SDK only transports authorized JSON. Never put its
                // protected image endpoint directly into an unauthenticated src.
                const result = await bridge.apiGet("get_image", { token: pagePreviewToken(ref), format: "data_url" });
                if (!result?.success || !/^data:image\//i.test(result.data_url || "")) {
                    throw new Error(result?.message || "参考图预览加载失败");
                }
                return await (await fetch(result.data_url)).blob();
            })());
        }
        void (async () => {
            try {
                const blob = await previewRequests.get(requestKey);
                if (generation !== previewGeneration || !image.isConnected) return;
                const objectUrl = URL.createObjectURL(blob);
                previewObjectUrls.add(objectUrl);
                image.src = objectUrl;
                image.alt = "人设参考图";
            } catch (error) {
                if (generation !== previewGeneration || !image.isConnected) return;
                image.alt = "参考图预览加载失败";
                image.title = error?.message || "请重试";
                retry.hidden = false;
            } finally {
                previewRequests.delete(requestKey);
                activePreviewRequests -= 1;
                pumpPersonaPreviews();
            }
        })();
    }
}

function renderPresets() {
    updateMetrics();
    if (deferPanel("tab-presets", renderPresets)) return;
    const html = state.presets.map((p, i) => `
        <div class="list-item">
            <input type="text" class="input-glass preset-name" aria-label="快捷指令名称 ${i + 1}" placeholder="快捷指令名" value="${escapeHtml(p.name)}" data-sync="preset-name" data-index="${i}">
            <span class="preset-arrow">→</span>
            <input type="text" class="input-glass preset-prompt" aria-label="快捷指令提示词 ${i + 1}" placeholder="提示词与参数" value="${escapeHtml(p.prompt)}" data-sync="preset-prompt" data-index="${i}">
            <button data-action="del-preset" data-index="${i}" class="btn-glass-secondary btn-danger" type="button">移除</button>
        </div>
    `).join("");
    replaceMarkup(byId("presets-container"), html || '<div class="empty-state">尚未配置快捷指令</div>');
}

function renderProviderList(isVideo, index) {
    const list = isVideo ? state.video_providers : state.providers;
    const container = byId(isVideo ? "video-providers-container" : "providers-container");
    if (Number.isInteger(index) && container.children[index]?.classList.contains("node-card")) {
        const card = container.children[index];
        const template = document.createElement("template");
        template.innerHTML = renderProviderCard(list[index], index, isVideo);
        window.dispatchEvent(new CustomEvent("omnidraw:dispose", { detail: { root: card } }));
        const replacement = template.content.firstElementChild;
        card.replaceWith(replacement);
        renderedMarkup.delete(container);
        notifyRender(replacement);
    } else {
        const html = list.map((p, i) => renderProviderCard(p, i, isVideo)).join("");
        replaceMarkup(container, html || `<div class="empty-state">尚未配置${isVideo ? "视频" : "图像"}节点</div>`);
    }
}

function renderProviders(index) {
    updateMetrics();
    if (deferPanel("tab-nodes", renderProviders)) return;
    renderProviderList(false, index);
}

function renderVideoProviders(index) {
    updateMetrics();
    if (deferPanel("tab-nodes", renderVideoProviders)) return;
    renderProviderList(true, index);
}


function renderProviderCard(p, i, isVideo) {
    const prefix = isVideo ? "vid" : "prov";
    const delAction = isVideo ? "del-video-provider" : "del-provider";
    const addModelAction = isVideo ? "add-vid-model" : "add-prov-model";
    const delModelAction = isVideo ? "del-vid-model" : "del-prov-model";
    const modelInputId = isVideo ? `new-model-vid-${i}` : `new-model-img-${i}`;
    const modes = isVideo
        ? [
            ["async_task", "异步轮询"],
            ["openai_sync", "同步阻塞"],
            ["openai_chat", "对话伪装"]
        ]
        : [
            ["openai_image", "标准生图"],
            ["openai_chat", "对话透传"],
            ["gemini_official", "Gemini"],
            ["custom_endpoint", "自定义"]
        ];

    const modeChips = modes.map(([value, label]) => {
        const active = isVideo ? (p.api_type || "").includes(value) : p.api_type === value;
        return `<button type="button" class="api-chip ${active ? "active" : ""}" data-sync="${prefix}-api" data-index="${i}" data-val="${value}" aria-pressed="${active}">${label}</button>`;
    }).join("");

    const modelChips = (p.available_models || []).map((model, modelIdx) => `
        <span class="model-chip ${p.model === model ? "active" : ""}">
            <button type="button" class="api-chip ${p.model === model ? "active" : ""}" data-sync="${prefix}-model-select" data-index="${i}" data-val="${escapeHtml(model)}" aria-pressed="${p.model === model}">${escapeHtml(model)}</button>
            <button type="button" class="chip-del" data-action="${delModelAction}" data-index="${i}" data-midx="${modelIdx}" aria-label="移除模型 ${escapeHtml(model)}">×</button>
        </span>
    `).join("") || '<span class="empty-hint">暂无模型</span>';

    const supportsAsyncAndRefMode = !isVideo && (p.api_type === "openai_image" || p.api_type === "custom_endpoint");
    const asyncEnabled = Boolean(p.async_image_task);
    const refMode = ["auto", "url_upload", "multipart"].includes(String(p.reference_image_mode || "").toLowerCase())
        ? String(p.reference_image_mode).toLowerCase()
        : "auto";
    const maxRefs = Math.min(14, Math.max(0, parseInt(p.max_reference_images ?? 0, 10) || 0));
    const asyncPollTimeout = Math.min(3600, Math.max(0, parseFloat(p.async_poll_timeout ?? 0) || 0));
    const asyncPollPath = String(p.async_poll_path ?? "").trim();
    const advSummaryParts = [];
    if (asyncEnabled) advSummaryParts.push(asyncPollTimeout > 0 ? `异步轮询 ${asyncPollTimeout}s` : "异步轮询");
    if (asyncPollPath) advSummaryParts.push("自定义轮询路径");
    if (refMode === "url_upload") advSummaryParts.push("先上传 URL");
    if (refMode === "multipart") advSummaryParts.push("强制 Multipart");
    if (maxRefs > 0) advSummaryParts.push(`最多 ${maxRefs} 张`);
    const advHasCustom = advSummaryParts.length > 0;
    const advSummaryText = advHasCustom ? advSummaryParts.join(" · ") : "默认";
    const advIsOpen = expandedAdvancedProviders.has(i);

    const asyncChips = [
        ["false", "同步（默认）"],
        ["true", "异步轮询"]
    ].map(([value, label]) => {
        const active = String(asyncEnabled) === value;
        return `<button type="button" class="api-chip ${active ? "active" : ""}" data-sync="prov-async" data-index="${i}" data-val="${value}" aria-pressed="${active}">${label}</button>`;
    }).join("");
    const refModeChips = [
        ["auto", "自动"],
        ["url_upload", "先上传 URL"],
        ["multipart", "Multipart"]
    ].map(([value, label]) => {
        const active = refMode === value;
        return `<button type="button" class="api-chip ${active ? "active" : ""}" data-sync="prov-ref-mode" data-index="${i}" data-val="${value}" aria-pressed="${active}">${label}</button>`;
    }).join("");

    return `
        <div class="node-card">
            <div class="node-card-header">
                <input type="text" class="input-glass node-id-input" aria-label="${isVideo ? "视频节点 ID" : "图像节点 ID"}" placeholder="${isVideo ? "视频节点 ID" : "图像节点 ID"}" value="${escapeHtml(p.id)}" data-sync="${prefix}-id" data-index="${i}">
                <button data-action="${delAction}" data-index="${i}" class="btn-ghost btn-danger" type="button">移除节点</button>
            </div>
            <div class="node-form-grid">
                <div class="form-group">
                    <label>${isVideo ? "调用协议" : "接口模式"}</label>
                    <div class="chip-group">${modeChips}</div>
                </div>
                <div class="form-group">
                    <label for="${prefix}-url-${i}">接口地址</label>
                    <input id="${prefix}-url-${i}" type="text" class="input-glass" value="${escapeHtml(p.base_url)}" placeholder="${!isVideo && p.api_type === "gemini_official" ? GEMINI_OFFICIAL_BASE_URL : ""}" data-sync="${prefix}-url" data-index="${i}">
                    ${!isVideo && p.api_type === "gemini_official" ? '<p class="field-hint">Gemini 原生协议，可填写中转地址；仅留空时使用 Google 默认地址。与 OpenAI Chat 协议不同。</p>' : ""}
                </div>
                <div class="form-group full-width">
                    <label for="${prefix}-keys-${i}">API Keys</label>
                    <textarea id="${prefix}-keys-${i}" class="input-glass" rows="3" spellcheck="false" autocomplete="off" data-sync="${prefix}-keys" data-index="${i}">${escapeHtml(p.api_keys)}</textarea>
                    <p class="field-hint">每行一个密钥。已保存密钥仅显示脱敏值，保持不变即可继续使用。</p>
                </div>
                <div class="form-group full-width">
                    <label for="${modelInputId}">${isVideo ? "视频模型" : "图像模型"}</label>
                    <div class="chip-group">${modelChips}</div>
                    <div class="model-row">
                        <input type="text" class="input-glass" id="${modelInputId}" data-model-input="${isVideo ? "video" : "image"}" data-index="${i}" placeholder="${isVideo ? "输入视频模型名称" : "输入新模型名称"}">
                        <button data-action="${addModelAction}" data-index="${i}" class="btn-glass-secondary" type="button">添加模型</button>
                    </div>
                    ${!isVideo && p.api_type === "openai_image" && /^gpt-image-2\.6-(?:sunburst|flare)(?:-\d{4}-\d{2}-\d{2})?$/.test(p.model) ? '<p class="field-hint">此模型可请求 GIF；需要服务商开放 GIF preview 权限。使用 /gif，尺寸建议 auto。</p>' : ""}
                </div>
                <div class="form-group">
                    <label for="${prefix}-time-${i}">请求超时（秒）</label>
                    <input id="${prefix}-time-${i}" type="number" class="input-glass" value="${escapeHtml(p.timeout)}" min="1" max="3600" data-sync="${prefix}-time" data-index="${i}">
                </div>
                ${isVideo ? `
                <div class="form-group">
                    <label for="${prefix}-size-${i}">默认尺寸</label>
                    <input id="${prefix}-size-${i}" type="text" class="input-glass" value="${escapeHtml(p.default_size || "")}" placeholder="1280x720" data-sync="${prefix}-size" data-index="${i}">
                </div>
                ` : `
                <div class="form-group full-width">
                    <label for="${prefix}-defaults-${i}">默认参数</label>
                    <textarea id="${prefix}-defaults-${i}" class="input-glass" rows="2" spellcheck="false" autocomplete="off" placeholder="--size 3840x2160, --quality max, --background transparent, --output_format png" data-sync="${prefix}-defaults" data-index="${i}">${escapeHtml(p.default_params || "")}</textarea>
                    <p class="field-hint">语法与指令附加参数一致：<code>--key value</code>，逗号、分号或换行分隔，不需要的留空即可；以后要加新参数直接写在这里。生成时手动传的同名参数优先，GIF 请求不叠加静态尺寸；仅标准生图与自定义端点会带上除 size 外的参数。</p>
                </div>
                ${supportsAsyncAndRefMode ? `
                <details class="full-width" data-advanced-panel="${i}" ${advIsOpen ? "open" : ""} style="border:1px solid #e5e7eb;border-radius:10px;background:#f9fafb;padding:12px 14px;">
                    <summary style="cursor:pointer;list-style:none;display:flex;align-items:center;justify-content:space-between;gap:12px;font-size:13px;font-weight:600;color:#374151;user-select:none;">
                        <span>${advIsOpen ? "▾" : "▸"} 异步任务与参考图高级选项</span>
                        <span style="font-size:12px;font-weight:500;color:${advHasCustom ? "#2563eb" : "#6b7280"};">${escapeHtml(advSummaryText)}</span>
                    </summary>
                    <div class="node-form-grid" style="margin-top:14px;padding-top:14px;border-top:1px solid #e5e7eb;">
                        <div class="form-group">
                            <label>异步生图轮询</label>
                            <div class="chip-group">${asyncChips}</div>
                            <p class="field-hint">适用于提交后返回 task_id 与 pending / queued 等状态的异步生图接口；任务已受理后超时不会切换备用节点重复提交。</p>
                        </div>
                        <div class="form-group">
                            <label for="prov-async-timeout-${i}">异步轮询总超时（秒）</label>
                            <input id="prov-async-timeout-${i}" type="number" class="input-glass" value="${escapeHtml(asyncPollTimeout)}" min="0" max="3600" placeholder="0 表示沿用请求超时" data-sync="prov-async-timeout" data-index="${i}" ${asyncEnabled ? "" : "disabled"}>
                            <p class="field-hint">${asyncEnabled ? "0 表示沿用请求超时；异步任务建议 120-300 秒。" : "开启左侧「异步轮询」后可单独设置总截止时间。"}</p>
                        </div>
                        <div class="form-group full-width">
                            <label for="prov-async-poll-path-${i}">异步轮询查询路径（可选）</label>
                            <input id="prov-async-poll-path-${i}" type="text" class="input-glass" value="${escapeHtml(asyncPollPath)}" placeholder="留空自动推导，如 /v1/tasks/{task_id} 或完整 URL" data-sync="prov-async-poll-path" data-index="${i}" ${asyncEnabled ? "" : "disabled"}>
                            <p class="field-hint">留空则优先查 {提交地址}/{task_id}，404 时依次回退 {API根路径}/tasks/{task_id} 与 /api/tasks/{task_id}；支持 {task_id} 占位符。</p>
                        </div>
                        <div class="form-group">
                            <label>参考图传输方式</label>
                            <div class="chip-group">${refModeChips}</div>
                            <p class="field-hint">若上游不接受 Base64 或 multipart 表单，可选「先上传 URL」，先调 /uploads/images 获取链接再传 image_urls（本地图会生成公开链接，已有公网 URL 直接透传）。</p>
                        </div>
                        <div class="form-group">
                            <label for="prov-max-refs-${i}">最大参考图数量</label>
                            <input id="prov-max-refs-${i}" type="number" class="input-glass" value="${escapeHtml(maxRefs)}" min="0" max="14" step="1" placeholder="0 表示沿用默认上限" data-sync="prov-max-refs" data-index="${i}">
                            <p class="field-hint">0 为通道默认上限；可按模型设为 1 / 3 / 5 / 10。</p>
                        </div>
                    </div>
                </details>
                ` : ""}
                `}
            </div>
        </div>
    `;
}

function bindBasicFields() {
    byId("perm_usable_users").value = state.permission_config.usable_users || "";
    byId("perm_allowed_users").value = state.permission_config.allowed_users || "";
    byId("perm_blocked_users").value = state.permission_config.blocked_users || "";
    byId("perm_unlimited_groups").value = state.permission_config.unlimited_groups || "";
    byId("usage_enable").checked = Boolean(state.usage_config.enable_daily_limit);
    byId("usage_daily_limit").value = state.usage_config.daily_image_limit ?? 20;
    byId("usage_checkin_enable").checked = Boolean(state.usage_config.enable_checkin);
    byId("usage_checkin_min").value = state.usage_config.checkin_bonus_min ?? 1;
    byId("usage_checkin_max").value = state.usage_config.checkin_bonus_max ?? 3;
    byId("cache_scheduled_enable").checked = Boolean(state.cache_config.enable_scheduled_cleanup);
    byId("cache_scheduled_hours").value = state.cache_config.scheduled_cleanup_interval_hours || defaultCacheConfig.scheduled_cleanup_interval_hours;
    byId("cache_limit_enable").checked = Boolean(state.cache_config.enable_size_limit_cleanup);
    byId("cache_max_mb").value = state.cache_config.max_cache_size_mb || defaultCacheConfig.max_cache_size_mb;
    byId("reply_draw_pending").value = state.reply_config.draw_pending_message || defaultReplyConfig.draw_pending_message;
    byId("reply_selfie_pending").value = state.reply_config.selfie_pending_message || defaultReplyConfig.selfie_pending_message;
    byId("reply_draw_error").value = state.reply_config.draw_error_message || defaultReplyConfig.draw_error_message;
    byId("reply_selfie_error").value = state.reply_config.selfie_error_message || defaultReplyConfig.selfie_error_message;
    byId("route_img").value = routePrimary("text2img") || "node_1";
    byId("route_selfie").value = routePrimary("selfie") || "node_1";
    byId("route_video").value = routePrimary("video") || "video_node_1";
    bindPersonaFields();
    bindChibiFields();
    byId("opt_enable").checked = normalizeBool(state.optimizer_config.enable_optimizer);
    byId("opt_astrbot").checked = normalizeBool(state.optimizer_config.use_astrbot_provider);
    const style = state.optimizer_config.optimizer_style;
    if (style && !Array.from(byId("opt_style").options).some((option) => option.value === style)) {
        byId("opt_style").add(new Option(style, style));
    }
    byId("opt_style").value = state.optimizer_config.optimizer_style || "手机日常原生感";
    byId("opt_chain").value = state.optimizer_config.chain_optimizer || "node_1";
    byId("opt_model").value = state.optimizer_config.optimizer_model || "gpt-4o-mini";
    byId("opt_timeout").value = state.optimizer_config.optimizer_timeout || 15;
    byId("opt_batch").value = state.optimizer_config.max_batch_count || 0;
    byId("opt_custom").value = state.optimizer_config.optimizer_custom_prompt || "";
    byId("verbose_report").checked = Boolean(state.verbose_report);
    byId("show_generation_time").checked = Boolean(state.show_generation_time);
    byId("show_request_model").checked = Boolean(state.show_request_model);
}

function readBasicFields() {
    state.permission_config.usable_users = normalizeIdText(byId("perm_usable_users").value);
    state.permission_config.allowed_users = normalizeIdText(byId("perm_allowed_users").value);
    state.permission_config.blocked_users = normalizeIdText(byId("perm_blocked_users").value);
    state.permission_config.unlimited_groups = normalizeIdText(byId("perm_unlimited_groups").value);
    const permissionAliases = {
        usable_users: ["access_users", "use_whitelist"],
        allowed_users: ["unlimited_users", "user_whitelist"],
        blocked_users: ["user_blacklist"],
        unlimited_groups: ["group_whitelist"]
    };
    Object.entries(permissionAliases).forEach(([key, aliases]) => {
        aliases.forEach((alias) => {
            if (Object.hasOwn(state.permission_config, alias)) {
                state.permission_config[alias] = state.permission_config[key];
            }
        });
    });
    state.usage_config.enable_daily_limit = byId("usage_enable").checked;
    state.usage_config.daily_image_limit = readNonnegativeIntInput("usage_daily_limit", 20);
    state.usage_config.enable_checkin = byId("usage_checkin_enable").checked;
    state.usage_config.checkin_bonus_min = readNonnegativeIntInput("usage_checkin_min", 0);
    state.usage_config.checkin_bonus_max = readNonnegativeIntInput("usage_checkin_max", 0);
    if (state.usage_config.checkin_bonus_max < state.usage_config.checkin_bonus_min) {
        state.usage_config.checkin_bonus_max = state.usage_config.checkin_bonus_min;
    }
    state.cache_config.enable_scheduled_cleanup = byId("cache_scheduled_enable").checked;
    state.cache_config.scheduled_cleanup_interval_hours = Math.max(1, parseInt(byId("cache_scheduled_hours").value, 10) || defaultCacheConfig.scheduled_cleanup_interval_hours);
    state.cache_config.enable_size_limit_cleanup = byId("cache_limit_enable").checked;
    state.cache_config.max_cache_size_mb = Math.max(1, parseInt(byId("cache_max_mb").value, 10) || defaultCacheConfig.max_cache_size_mb);
    state.reply_config.draw_pending_message = byId("reply_draw_pending").value.trim() || defaultReplyConfig.draw_pending_message;
    state.reply_config.selfie_pending_message = byId("reply_selfie_pending").value.trim() || defaultReplyConfig.selfie_pending_message;
    state.reply_config.draw_error_message = byId("reply_draw_error").value.trim() || defaultReplyConfig.draw_error_message;
    state.reply_config.selfie_error_message = byId("reply_selfie_error").value.trim() || defaultReplyConfig.selfie_error_message;
    syncRouteFromHidden("text2img");
    syncRouteFromHidden("selfie");
    syncRouteFromHidden("video");
    writeActivePersonaFieldsFromForm();
    readChibiFields();
    state.optimizer_config.enable_optimizer = byId("opt_enable").checked;
    state.optimizer_config.use_astrbot_provider = byId("opt_astrbot").checked;
    state.optimizer_config.optimizer_style = byId("opt_style").value;
    state.optimizer_config.chain_optimizer = byId("opt_chain").value.trim();
    state.optimizer_config.optimizer_model = byId("opt_model").value.trim();
    state.optimizer_config.optimizer_timeout = Math.min(3600, Math.max(1, parseFloat(byId("opt_timeout").value) || 15));
    state.optimizer_config.max_batch_count = Math.min(10, Math.max(0, parseInt(byId("opt_batch").value, 10) || 0));
    state.optimizer_config.optimizer_custom_prompt = byId("opt_custom").value;
    state.verbose_report = byId("verbose_report").checked;
    state.show_generation_time = byId("show_generation_time").checked;
    state.show_request_model = byId("show_request_model").checked;
}

function serializeImageProvider(p) {
    const out = { ...p };
    const asyncTask = Boolean(out.async_image_task);
    const refMode = ["auto", "url_upload", "multipart"].includes(String(out.reference_image_mode || "").toLowerCase())
        ? String(out.reference_image_mode).toLowerCase()
        : "auto";
    const maxRefs = Math.min(14, Math.max(0, parseInt(out.max_reference_images ?? 0, 10) || 0));
    const asyncTimeout = Math.min(3600, Math.max(0, parseFloat(out.async_poll_timeout ?? 0) || 0));
    const asyncPollPath = String(out.async_poll_path ?? "").trim();
    const hasAdvObj = Boolean(out.advanced_options && typeof out.advanced_options === "object");
    const hasCustomAdv = asyncTask || refMode !== "auto" || maxRefs > 0 || asyncTimeout > 0 || Boolean(asyncPollPath);
    delete out.async_image_task;
    delete out.reference_image_mode;
    delete out.max_reference_images;
    delete out.async_poll_timeout;
    delete out.async_poll_path;
    if (hasAdvObj || hasCustomAdv) {
        out.advanced_options = {
            ...(hasAdvObj ? out.advanced_options : {}),
            async_image_task: asyncTask,
            async_poll_timeout: asyncTimeout,
            async_poll_path: asyncPollPath,
            reference_image_mode: refMode,
            max_reference_images: maxRefs
        };
    }
    return out;
}

function buildPayload(readForm = true) {
    if (readForm) readBasicFields();
    return {
        ...originalConfig,
        permission_config: state.permission_config,
        usage_config: state.usage_config,
        cache_config: state.cache_config,
        reply_config: state.reply_config,
        persona_config: state.persona_config,
        optimizer_config: state.optimizer_config,
        router_config: state.router_config,
        presets: state.presets.filter((p) => p.name.trim()).map((p) => `${p.name.trim()}:${p.prompt || ""}`),
        providers: state.providers.map(serializeImageProvider),
        video_providers: state.video_providers,
        verbose_report: state.verbose_report,
        show_generation_time: state.show_generation_time,
        show_request_model: state.show_request_model
    };
}

function isCompleteCustomEndpoint(value) {
    try {
        const url = new URL(String(value || "").trim());
        if (!["http:", "https:"].includes(url.protocol)) return false;
        const segments = url.pathname.split("/").filter(Boolean);
        if (!segments.length) return false;
        const last = segments[segments.length - 1] || "";
        if (/^v\d+(beta\d*)?$/i.test(last) || last.toLowerCase() === "api") return false;
        return true;
    } catch {
        return false;
    }
}

function validateConfig() {
    const checkinMin = readNonnegativeIntInput("usage_checkin_min", 0);
    const checkinMax = readNonnegativeIntInput("usage_checkin_max", 0);
    if (byId("usage_checkin_enable").checked && checkinMax < checkinMin) return "签到奖励最大张数不能小于最小张数";
    if (byId("cache_scheduled_enable").checked && readNonnegativeIntInput("cache_scheduled_hours", 0) <= 0) return "定时清理间隔必须大于 0";
    if (byId("cache_limit_enable").checked && readNonnegativeIntInput("cache_max_mb", 0) <= 0) return "缓存容量上限必须大于 0";

    readBasicFields();
    const validateList = (list, label) => {
        const ids = list.map((node) => String(node.id || "").trim()).filter(Boolean);
        const duplicates = ids.filter((id, idx) => ids.indexOf(id) !== idx);
        if (list.some((node) => !String(node.id || "").trim())) return `${label}存在未填写节点 ID`;
        if (duplicates.length) return `${label}节点 ID 重复：${duplicates[0]}`;
        const invalidCustom = list.find((node) => node.api_type === "custom_endpoint" && !isCompleteCustomEndpoint(node.base_url));
        if (invalidCustom) return `${label}自定义节点 ${invalidCustom.id || ""} 必须填写完整 http(s) 请求路径，不能只填域名或 /v1`;
        return "";
    };
    const validateRoute = (routeName, label) => {
        const def = routeDefs[routeName];
        const ids = new Set(def.source().map((node) => String(node.id || "").trim()).filter(Boolean));
        if (!ids.size) return "";
        const missing = routeChain(routeName).find((nodeId) => !ids.has(nodeId));
        return missing ? `${label}链路包含不存在的节点：${missing}` : "";
    };
    writeActivePersonaFieldsFromForm();
    const personaIds = state.persona_config.profiles.map((profile) => String(profile.id || "").trim()).filter(Boolean);
    const personaNames = state.persona_config.profiles.map((profile) => String(profile.persona_name || "").trim());
    const duplicatePersonaIds = personaIds.filter((id, idx) => personaIds.indexOf(id) !== idx);
    if (!state.persona_config.profiles.length) return "至少需要保留一个人设";
    if (personaNames.some((name) => !name)) return "人设名称不能为空";
    if (duplicatePersonaIds.length) return `人设 ID 重复：${duplicatePersonaIds[0]}`;
    if (state.usage_config.enable_daily_limit && parseInt(byId("usage_daily_limit").value, 10) < 0) return "每日生图上限不能小于 0";
    return validateList(state.providers, "图像")
        || validateList(state.video_providers, "视频")
        || validateRoute("text2img", "图像生成")
        || validateRoute("selfie", "人设自拍")
        || validateRoute("video", "视频渲染");
}

function setActiveTab(navItem) {
    const targetId = navItem.getAttribute("data-target");
    const targetPane = byId(targetId);
    if (!targetPane) return;
    if (activeTabId === "tab-persona" && targetId !== activeTabId) {
        releasePersonaPreviews();
        if (!deferredPanels.has("tab-persona")) deferredPanels.set("tab-persona", new Set());
        deferredPanels.get("tab-persona").add(renderPersonaImages);
    }
    document.querySelectorAll(".nav-item").forEach((item) => {
        item.classList.toggle("active", item === navItem);
        if (item === navItem) item.setAttribute("aria-current", "page");
        else item.removeAttribute("aria-current");
    });
    document.querySelectorAll(".tab-pane").forEach((pane) => pane.classList.toggle("active", pane === targetPane));
    activeTabId = targetId;
    const deferred = deferredPanels.get(targetId);
    deferredPanels.delete(targetId);
    deferred?.forEach((render) => render());
    if (!openedTabs.has(targetId)) {
        openedTabs.add(targetId);
        notifyRender(targetPane);
    }
    notifyRender(navItem.parentElement);
    if (targetId === "tab-usage") {
        if (!usageLoaded) void loadUsageStats(false);
        if (!cacheLoaded) void loadCacheStats(false);
    }
    byId("active-title").textContent = targetPane.dataset.title || navItem.textContent.trim();
    const descriptions = {
        "tab-basic": "管理使用权限与消息显示，现有配置无需迁移。",
        "tab-usage": "查看用量、设置每日额度与管理图片缓存。",
        "tab-persona": "管理人设描述与参考图，保留每个角色的独立配置。",
        "tab-hub": "为图像、自拍和视频选择主节点与有序备用链路。",
        "tab-optimizer": "设置提示词优化节点、风格与补充要求。",
        "tab-presets": "将常用提示词与参数保存为快捷指令。",
        "tab-nodes": "管理接口、模型与密钥，保留所有原有调用方式。"
    };
    document.querySelector(".topbar-caption").textContent = descriptions[targetId] || "";
    navItem.scrollIntoView({ behavior: "instant", inline: "nearest", block: "nearest" });
}

function animateAdd(containerId) {
    setTimeout(() => {
        const container = byId(containerId);
        const el = container?.lastElementChild;
        if (!el) return;
        el.scrollIntoView({ behavior: "instant", block: "nearest" });
    }, 10);
}

function animateDel(containerId, stateArray, index, renderFn, callback) {
    stateArray.splice(index, 1);
    renderFn();
    callback?.();
    setDirty();
}

function addModel(kind, idx) {
    const isVideo = kind === "video";
    const list = isVideo ? state.video_providers : state.providers;
    const input = byId(isVideo ? `new-model-vid-${idx}` : `new-model-img-${idx}`);
    const newModel = input?.value.trim();
    if (!newModel) return;
    if (list[idx].available_models.includes(newModel)) {
        showToast("模型已存在", "error");
        return;
    }
    list[idx].available_models.push(newModel);
    if (!list[idx].model) list[idx].model = newModel;
    input.value = "";
    isVideo ? renderVideoProviders(idx) : renderProviders(idx);
    setDirty();
}

function switchPersona(index) {
    const profiles = state.persona_config.profiles || [];
    if (!profiles[index]) return;
    writeActivePersonaFieldsFromForm();
    state.persona_config.active_persona_id = profiles[index].id;
    bindPersonaFields();
    renderPersonaProfiles();
    renderPersonaImages();
    showToast(`已切换至「${profiles[index].persona_name || "未命名人设"}」`);
    setDirty();
}

function addPersona() {
    writeActivePersonaFieldsFromForm();
    const usedIds = new Set((state.persona_config.profiles || []).map((profile) => profile.id));
    const index = state.persona_config.profiles.length;
    const id = uniquePersonaId(`persona_${index + 1}`, index, usedIds);
    const profile = {
        id,
        persona_name: `人设 ${index + 1}`,
        persona_base_prompt: "",
        persona_ref_image: []
    };
    state.persona_config.profiles.push(profile);
    state.persona_config.active_persona_id = profile.id;
    bindPersonaFields();
    renderPersonaProfiles();
    renderPersonaImages();
    showToast("已新增人设");
    setDirty();
    byId("persona_name")?.focus();
}

function deletePersona(index) {
    const profiles = state.persona_config.profiles || [];
    if (profiles.length <= 1 || !profiles[index]) {
        showToast("至少需要保留一个人设", "error");
        return;
    }
    const removingActive = profiles[index].id === state.persona_config.active_persona_id;
    const removed = profiles.splice(index, 1)[0];
    if (removingActive) {
        const fallback = profiles[Math.max(0, index - 1)] || profiles[0];
        state.persona_config.active_persona_id = fallback.id;
        bindPersonaFields();
        renderPersonaImages();
    }
    renderPersonaProfiles();
    showToast(`已删除「${removed.persona_name || removed.id}」`);
    setDirty();
}

function setupEventDelegation() {
    const fileInput = byId("hidden-file-input");
    document.querySelectorAll(".ios-switch").forEach((input) => {
        if (input.hasAttribute("aria-label")) return;
        const heading = input.closest(".setting-row, .card-header")?.querySelector("h3")?.textContent;
        const route = input.closest(".route-row")?.querySelector(":scope > label")?.textContent;
        input.setAttribute("aria-label", heading || `${route || ""} ${input.labels?.[0]?.textContent || "开关"}`.trim());
    });

    window.addEventListener("beforeunload", (event) => {
        if (!dirtyState) return;
        event.preventDefault();
        event.returnValue = "";
    });

    document.body.addEventListener("click", (e) => {
        const navItem = e.target.closest(".nav-item");
        if (navItem) {
            setActiveTab(navItem);
            return;
        }

        const chip = e.target.closest(".selector-chip");
        if (chip) {
            if (chip.hasAttribute("data-route")) {
                handleRouteChipClick(chip);
                return;
            }
            const inputId = chip.getAttribute("data-input");
            byId(inputId).value = chip.getAttribute("data-id");
            document.querySelectorAll(`.selector-chip[data-input="${inputId}"]`).forEach((item) => {
                item.classList.remove("active");
                item.setAttribute("aria-pressed", "false");
            });
            chip.classList.add("active");
            chip.setAttribute("aria-pressed", "true");
            renderedMarkup.delete(chip.parentElement);
            notifyRender(chip.parentElement);
            setDirty();
            return;
        }

        const apiChip = e.target.closest(".api-chip");
        if (apiChip && !e.target.closest(".chip-del")) {
            const sync = apiChip.getAttribute("data-sync");
            const idx = parseInt(apiChip.getAttribute("data-index"), 10);
            const val = apiChip.getAttribute("data-val");
            if (sync === "prov-api") {
                state.providers[idx].api_type = val;
                applyImageProviderDefaults(state.providers[idx]);
            }
            if (sync === "prov-async") {
                state.providers[idx].async_image_task = val === "true";
            }
            if (sync === "prov-ref-mode") {
                state.providers[idx].reference_image_mode = val;
            }
            if (sync === "vid-api") state.video_providers[idx].api_type = val;
            if (sync === "prov-model-select") state.providers[idx].model = val;
            if (sync === "vid-model-select") state.video_providers[idx].model = val;
            sync.startsWith("vid") ? renderVideoProviders(idx) : renderProviders(idx);
            setDirty();
            return;
        }

        if (e.target.closest("#persona-upload-trigger")) {
            fileInput.click();
            return;
        }

        const btn = e.target.closest("[data-action]");
        if (!btn) return;
        const act = btn.getAttribute("data-action");
        const idx = parseInt(btn.getAttribute("data-index"), 10);

        if (act === "save-config") saveConfig(btn);
        if (act === "refresh-usage") {
            loadUsageStats(true);
            return;
        }
        if (act === "refresh-cache") {
            loadCacheStats(true);
            return;
        }
        if (act === "clear-cache") {
            clearCache(btn);
            return;
        }
        if (act === "switch-persona") {
            switchPersona(idx);
            return;
        }
        if (act === "add-persona") {
            addPersona();
            return;
        }
        if (act === "del-persona") {
            deletePersona(idx);
            return;
        }
        if (act === "add-preset") {
            state.presets.push({ name: "", prompt: "" });
            renderPresets();
            animateAdd("presets-container");
            setDirty();
        }
        if (act === "del-preset") animateDel("presets-container", state.presets, idx, renderPresets);
        if (act === "add-provider") {
            state.providers.push({ id: uniqueProviderId("node_", state.providers), api_type: "openai_image", base_url: "", model: "", available_models: [], api_keys: "", timeout: 60, default_params: "", async_image_task: false, reference_image_mode: "auto", max_reference_images: 0, async_poll_timeout: 0, async_poll_path: "" });
            renderProviders();
            renderSelectors();
            animateAdd("providers-container");
            setDirty();
        }
        if (act === "del-provider") animateDel("providers-container", state.providers, idx, renderProviders, renderSelectors);
        if (act === "add-video-provider") {
            state.video_providers.push({ id: uniqueProviderId("video_node_", state.video_providers), api_type: "async_task", base_url: "", model: "", available_models: [], api_keys: "", timeout: 300, default_size: "" });
            renderVideoProviders();
            renderSelectors();
            animateAdd("video-providers-container");
            setDirty();
        }
        if (act === "del-video-provider") animateDel("video-providers-container", state.video_providers, idx, renderVideoProviders, renderSelectors);
        if (act === "del-persona-img") {
            animateDel("persona-upload-container", getActivePersona().persona_ref_image, idx, () => {
                syncActivePersonaMirror();
                renderPersonaImages();
                renderPersonaProfiles();
            });
        }
        if (act === "add-prov-model") addModel("image", idx);
        if (act === "add-vid-model") addModel("video", idx);
        if (act === "del-prov-model") {
            const modelIdx = parseInt(btn.getAttribute("data-midx"), 10);
            const removed = state.providers[idx].available_models.splice(modelIdx, 1)[0];
            if (state.providers[idx].model === removed) state.providers[idx].model = state.providers[idx].available_models[0] || "";
            renderProviders(idx);
            setDirty();
        }
        if (act === "del-vid-model") {
            const modelIdx = parseInt(btn.getAttribute("data-midx"), 10);
            const removed = state.video_providers[idx].available_models.splice(modelIdx, 1)[0];
            if (state.video_providers[idx].model === removed) state.video_providers[idx].model = state.video_providers[idx].available_models[0] || "";
            renderVideoProviders(idx);
            setDirty();
        }
    });

    document.body.addEventListener("input", (e) => {
        const input = e.target;
        if (!input.hasAttribute("data-sync")) {
            if (["INPUT", "TEXTAREA", "SELECT"].includes(input.tagName)) setDirty();
            return;
        }
        const s = input.getAttribute("data-sync");
        const i = parseInt(input.getAttribute("data-index"), 10);
        const v = input.value;
        if (s === "preset-name") state.presets[i].name = v;
        if (s === "preset-prompt") state.presets[i].prompt = v;
        if (s === "persona-name") {
            getActivePersona().persona_name = v.trim() || "未命名人设";
            syncActivePersonaMirror();
            renderPersonaProfiles();
        }
        if (s === "persona-prompt") {
            getActivePersona().persona_base_prompt = v;
            syncActivePersonaMirror();
        }
        if (s === "prov-id") state.providers[i].id = v;
        if (s === "prov-url") state.providers[i].base_url = v;
        if (s === "prov-time") state.providers[i].timeout = Math.min(3600, Math.max(1, parseFloat(v) || 60));
        if (s === "prov-max-refs") {
            const parsed = parseInt(v, 10);
            state.providers[i].max_reference_images = Number.isFinite(parsed) ? Math.min(14, Math.max(0, parsed)) : 0;
        }
        if (s === "prov-async-timeout") {
            const parsed = parseFloat(v);
            state.providers[i].async_poll_timeout = Number.isFinite(parsed) ? Math.min(3600, Math.max(0, parsed)) : 0;
        }
        if (s === "prov-async-poll-path") {
            state.providers[i].async_poll_path = v.trim();
        }
        if (s === "prov-defaults") state.providers[i].default_params = v.trim();
        if (s === "prov-keys") state.providers[i].api_keys = v;
        if (s === "vid-id") state.video_providers[i].id = v;
        if (s === "vid-url") state.video_providers[i].base_url = v;
        if (s === "vid-time") state.video_providers[i].timeout = Math.min(3600, Math.max(1, parseFloat(v) || 300));
        if (s === "vid-size") state.video_providers[i].default_size = v.trim();
        if (s === "vid-keys") state.video_providers[i].api_keys = v;
        setDirty();
    });

    document.body.addEventListener("change", (e) => {
        const input = e.target;
        if (input.classList.contains("route-backup-toggle")) {
            setRouteBackupEnabled(input.getAttribute("data-route"), input.checked);
            setDirty();
            return;
        }
        if (input.hasAttribute("data-sync") && ["prov-id", "vid-id"].includes(input.getAttribute("data-sync"))) {
            renderSelectors();
        }
        setDirty();
    });

    document.body.addEventListener("toggle", (e) => {
        const panel = e.target;
        if (!panel || !panel.hasAttribute || !panel.hasAttribute("data-advanced-panel")) return;
        const idx = parseInt(panel.getAttribute("data-advanced-panel"), 10);
        if (!Number.isFinite(idx)) return;
        if (panel.open) expandedAdvancedProviders.add(idx);
        else expandedAdvancedProviders.delete(idx);
        const titleSpan = panel.querySelector("summary > span:first-child");
        if (titleSpan) titleSpan.textContent = `${panel.open ? "▾" : "▸"} 异步任务与参考图高级选项`;
    }, true);

    document.body.addEventListener("keydown", (e) => {
        const input = e.target.closest("[data-model-input]");
        if (!input || e.key !== "Enter") return;
        e.preventDefault();
        addModel(input.getAttribute("data-model-input"), parseInt(input.getAttribute("data-index"), 10));
    });

    fileInput.addEventListener("change", (e) => {
        const files = Array.from(e.target.files || []);
        if (!files.length) return;
        const activePersona = getActivePersona();
        const currentCount = (activePersona.persona_ref_image || []).length;
        const accepted = files.filter((file) => {
            if (!String(file.type || "").toLowerCase().startsWith("image/")) {
                showToast(`${file.name} 不是受支持的图片`, "error");
                return false;
            }
            if (file.size > 20 * 1024 * 1024) {
                showToast(`${file.name} 超过 20MB 限制`, "error");
                return false;
            }
            return true;
        }).slice(0, Math.max(0, 14 - currentCount));
        if (!accepted.length) {
            fileInput.value = "";
            return;
        }
        let loadedCount = 0;
        let addedCount = 0;
        activePersona.persona_ref_image ||= [];
        const finishRead = () => {
            loadedCount += 1;
            if (loadedCount !== accepted.length) return;
            syncActivePersonaMirror();
            renderPersonaImages();
            renderPersonaProfiles();
            if (addedCount) {
                showToast(`已添加 ${addedCount} 张图片`);
                setDirty();
            }
        };
        accepted.forEach((file) => {
            const reader = new FileReader();
            reader.onload = (evt) => {
                activePersona.persona_ref_image.push(evt.target.result);
                addedCount += 1;
                finishRead();
            };
            reader.onerror = () => {
                showToast(`${file.name} 读取失败`, "error");
                finishRead();
            };
            reader.readAsDataURL(file);
        });
        fileInput.value = "";
    });
}

async function saveConfig(btn) {
    if (!initialized || btn.disabled) return;
    const validationError = validateConfig();
    if (validationError) {
        showToast(validationError, "error");
        return;
    }
    btn.disabled = true;
    const originalText = btn.textContent;
    btn.textContent = "保存中...";
    try {
        const payload = structuredClone(buildPayload(false));
        const submittedRevision = editRevision;
        const res = await bridge.apiPost("save_config", payload);
        if (res?.success) {
            const editedDuringSave = editRevision !== submittedRevision;
            ["providers", "video_providers"].forEach((key) => {
                const submittedById = new Map(payload[key].map((item) => [item.id, item]));
                state[key].forEach((provider, index) => {
                    const submitted = submittedById.get(provider.id);
                    if (submitted && submitted.api_keys === provider.api_keys) {
                        provider.api_keys = maskApiKeyText(provider.api_keys);
                        const input = byId(`${key === "providers" ? "prov" : "vid"}-keys-${index}`);
                        if (input) input.value = provider.api_keys;
                    }
                });
                renderedMarkup.delete(byId(key === "providers" ? "providers-container" : "video-providers-container"));
            });
            applySavedPersonaRefs(payload.persona_config, res.persona_refs);
            setDirty(editedDuringSave);
            renderUsageStats();
            showToast(editedDuringSave ? "已保存提交的配置，仍有后续修改待保存" : window.AstrBotPluginPage ? "配置已保存" : "本地预览：未写入实际配置");
        } else {
            showToast(res?.message || "保存失败", "error");
        }
    } catch (error) {
        console.error(error);
        showToast(error?.message || "网络错误", "error");
    } finally {
        btn.disabled = false;
        btn.textContent = originalText;
    }
}

function applySavedPersonaRefs(submitted, saved) {
    if (!saved || !Array.isArray(saved.profiles)) return;
    const replacements = new Map();
    const mapRefs = (before, after) => {
        if (!Array.isArray(before) || !Array.isArray(after) || before.length !== after.length) return;
        before.forEach((ref, index) => {
            if (typeof ref === "string" && typeof after[index] === "string" && after[index] && ref !== after[index]) {
                replacements.set(ref, after[index]);
            }
        });
    };
    const savedProfiles = new Map(saved.profiles.map((profile) => [profile.id, profile]));
    submitted.profiles.forEach((profile) => mapRefs(profile.persona_ref_image, savedProfiles.get(profile.id)?.persona_ref_image));
    mapRefs(submitted.persona_ref_image, saved.persona_ref_image);
    if (!replacements.size) return;
    // A save response may arrive after another edit. Replace matching references
    // only; never restore submitted profile arrays over the current state.
    state.persona_config.profiles.forEach((profile) => {
        profile.persona_ref_image = profile.persona_ref_image.map((ref) => replacements.get(ref) || ref);
    });
    syncActivePersonaMirror();
    previewReferences.forEach((ref, image) => {
        const replacement = replacements.get(ref);
        if (replacement) previewReferences.set(image, replacement);
    });
}

function isUnsupportedPageConfig(error) {
    const status = Number(error?.status ?? error?.statusCode ?? error?.response?.status);
    const message = String(error?.message || error || "");
    return status === 404 || error?.code === "NOT_FOUND" || error?.code === "UNSUPPORTED_API"
        || /\b404\b|unknown (?:api|endpoint)|unsupported (?:api|endpoint)|get_page_config.*not found|(?:接口|API).*(?:不存在|不支持)/i.test(message);
}

async function loadPageConfig() {
    try {
        const response = await bridge.apiGet("get_page_config");
        if (response?.success === false) throw Object.assign(new Error(response.message || "配置读取失败"), response);
        return response || {};
    } catch (error) {
        if (!isUnsupportedPageConfig(error)) throw error;
        const response = await bridge.apiGet("get_config");
        if (response?.success === false) throw new Error(response.message || "配置读取失败");
        return response || {};
    }
}

async function init() {
    const content = document.querySelector(".content");
    const pageStatus = byId("page-status");
    try {
        await bridge.ready();
        const rawConfig = await loadPageConfig();
        originalConfig = rawConfig;
        const perm = rawConfig.permission_config || rawConfig;
        const pers = rawConfig.persona_config || rawConfig;
        const opt = rawConfig.optimizer_config || rawConfig;
        const route = rawConfig.router_config || rawConfig;

        state.permission_config = { ...(rawConfig.permission_config || {}), ...normalizePermissionConfig(perm) };
        state.usage_config = { ...(rawConfig.usage_config || {}), ...normalizeUsageConfig(rawConfig.usage_config || {}) };
        state.cache_config = { ...(rawConfig.cache_config || {}), ...normalizeCacheConfig(rawConfig.cache_config || {}) };
        state.reply_config = { ...(rawConfig.reply_config || {}), ...normalizeReplyConfig(rawConfig.reply_config || {}) };
        state.router_config = { ...(rawConfig.router_config || {}) };
        state.router_config.chain_text2img = joinChain(splitChain(deepFind(route, ["chain_text2img"], "node_1"))) || "node_1";
        state.router_config.chain_selfie = joinChain(splitChain(deepFind(route, ["chain_selfie"], "node_1"))) || "node_1";
        state.router_config.chain_video = joinChain(splitChain(deepFind(route, ["chain_video"], "video_node_1"))) || "video_node_1";
        state.route_backup_enabled = {
            text2img: splitChain(state.router_config.chain_text2img).length > 1,
            selfie: splitChain(state.router_config.chain_selfie).length > 1,
            video: splitChain(state.router_config.chain_video).length > 1
        };
        state.persona_config = { ...(rawConfig.persona_config || {}), ...normalizePersonaProfiles(pers) };

        state.optimizer_config = { ...(rawConfig.optimizer_config || {}) };
        state.optimizer_config.enable_optimizer = deepFind(opt, ["enable_optimizer"], true);
        state.optimizer_config.use_astrbot_provider = deepFind(opt, ["use_astrbot_provider"], false);
        state.optimizer_config.optimizer_style = deepFind(opt, ["optimizer_style"], "手机日常原生感");
        state.optimizer_config.chain_optimizer = deepFind(opt, ["chain_optimizer"], "node_1");
        state.optimizer_config.optimizer_model = deepFind(opt, ["optimizer_model"], "gpt-4o-mini");
        state.optimizer_config.optimizer_timeout = parseFloat(deepFind(opt, ["optimizer_timeout"], 15)) || 15;
        state.optimizer_config.max_batch_count = parseInt(deepFind(opt, ["max_batch_count"], 0), 10) || 0;
        state.optimizer_config.optimizer_custom_prompt = deepFind(opt, ["optimizer_custom_prompt"]);

        state.presets = (rawConfig.presets || []).map(parsePreset);
        state.providers = (rawConfig.providers || []).map((p) => {
            const availableModels = normalizeModelList(p.available_models?.length ? p.available_models : (p.model || p["模型名称"] || ""));
            const model = p.model && !String(p.model).includes(",") ? p.model : (availableModels[0] || "");
            const adv = (p.advanced_options && typeof p.advanced_options === "object") ? p.advanced_options : {};
            const rawAsyncTask = ("async_image_task" in adv) ? adv.async_image_task : p.async_image_task;
            const rawRefMode = ("reference_image_mode" in adv) ? adv.reference_image_mode : p.reference_image_mode;
            const rawMaxRefs = ("max_reference_images" in adv) ? adv.max_reference_images : p.max_reference_images;
            const rawAsyncTimeout = ("async_poll_timeout" in adv) ? adv.async_poll_timeout : p.async_poll_timeout;
            const rawAsyncPollPath = ("async_poll_path" in adv) ? adv.async_poll_path : p.async_poll_path;
            return {
                ...p,
                id: p.id || p["节点ID"] || "",
                api_type: p.api_type || p["接口模式"] || "openai_image",
                base_url: p.base_url ?? p["接口地址 (需含/v1)"] ?? "",
                model,
                available_models: availableModels,
                timeout: p.timeout || p["超时时间(秒)"] || 60,
                default_size: String(p.default_size ?? p.default_resolution ?? "").trim(),
                default_params: String(p.default_params ?? "").trim(),
                async_image_task: normalizeBool(rawAsyncTask),
                reference_image_mode: ["auto", "url_upload", "multipart"].includes(String(rawRefMode || "").trim().toLowerCase())
                    ? String(rawRefMode).trim().toLowerCase()
                    : "auto",
                max_reference_images: Math.min(14, Math.max(0, parseInt(rawMaxRefs ?? 0, 10) || 0)),
                async_poll_timeout: Math.min(3600, Math.max(0, parseFloat(rawAsyncTimeout ?? 0) || 0)),
                async_poll_path: String(rawAsyncPollPath ?? "").trim(),
                api_keys: normalizeTextAreaKeys(p.api_keys ?? p["API密钥"] ?? "")
            };
        });

        state.video_providers = (rawConfig.video_providers || []).map((p) => {
            const availableModels = normalizeModelList(p.available_models?.length ? p.available_models : (p.model || p["模型名称"] || ""));
            const model = p.model && !String(p.model).includes(",") ? p.model : (availableModels[0] || "");
            return {
                ...p,
                id: p.id || p["节点ID"] || "",
                api_type: p.api_type || p["接口模式"] || "async_task",
                base_url: p.base_url ?? p["接口地址 (需含/v1或/v2)"] ?? p["接口地址 (需含/v1)"] ?? "",
                model,
                available_models: availableModels,
                timeout: p.timeout || p["超时时间(秒)"] || 300,
                default_size: String(p.default_size ?? p.default_resolution ?? "").trim(),
                api_keys: normalizeTextAreaKeys(p.api_keys ?? p["API密钥"] ?? "")
            };
        });

        state.verbose_report = normalizeBool(rawConfig.verbose_report);
        state.show_generation_time = normalizeBool(rawConfig.show_generation_time);
        state.show_request_model = normalizeBool(rawConfig.show_request_model);

        bindBasicFields();
        renderSelectors();
        renderPersonaProfiles();
        renderPresets();
        renderProviders();
        renderVideoProviders();
        renderPersonaImages();
        renderUsageStats();
        renderCacheStats();
        setupEventDelegation();
        updateMetrics();
        initialized = true;
        document.querySelector('[data-action="save-config"]').disabled = false;
        setDirty(false);
        notifyRender(byId(activeTabId));
        content?.setAttribute("aria-busy", "false");
        pageStatus?.querySelector("strong")?.replaceChildren(window.AstrBotPluginPage ? "已连接" : "本地预览");
        document.body.classList.remove("is-loading");
    } catch (error) {
        console.error(error);
        content?.setAttribute("aria-busy", "false");
        pageStatus?.querySelector("strong")?.replaceChildren("连接失败");
        byId("save-state").textContent = "配置未加载，不能保存";
        document.body.classList.remove("is-loading");
        showToast("配置页初始化失败，请刷新后重试", "error");
    }
}

document.addEventListener("keydown", (event) => {
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "s") {
        event.preventDefault();
        document.querySelector('[data-action="save-config"]')?.click();
    }
});
window.addEventListener("pagehide", releasePersonaPreviews);
window.addEventListener("pageshow", (event) => {
    if (event.persisted && activeTabId === "tab-persona") renderPersonaImages();
});

init();
