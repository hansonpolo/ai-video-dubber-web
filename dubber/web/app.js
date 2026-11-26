"use strict";

const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => Array.from(root.querySelectorAll(selector));

const state = {
  health: null,
  file: null,
  job: null,
  jobId: null,
  cursor: 0,
  logs: [],
  pollTimer: null,
  pollController: null,
  polling: false,
  terminalRefreshes: 0,
  translation: null,
  originalSegments: new Map(),
  speakers: null,
  dirty: false,
  versions: [],
  autoOpenedRevision: false,
  toastTimer: null,
};

const STATUS_LABELS = {
  queued: "等待中",
  running: "处理中",
  completed: "已完成",
  failed: "处理失败",
  interrupted: "已中断",
  cancelling: "取消中",
  cancelled: "已取消",
};

const STAGE_LABELS = {
  probe: "媒体探测",
  extract: "抽取音轨",
  separate: "人声分离",
  asr: "识别与断句",
  references: "参考音选择",
  translate: "上下文翻译",
  tts: "配音合成",
  align: "时间轴对齐",
  mix: "混音",
  subtitles: "字幕生成",
  render: "视频渲染",
  report: "生成报告",
};

const PROVIDER_LABELS = {
  demucs: "Demucs · 本地 AI 分离",
  none: "无分离 · 明确降级",
  mock: "Mock · 仅测试",
  faster_whisper: "faster-whisper · 本地 ASR",
  openai_compatible: "OpenAI 兼容接口",
  single: "单说话人降级",
  pyannote: "pyannote · 说话人分离",
  flite: "Flite · 本地普通 TTS",
  f5_tts: "F5-TTS · 参考音克隆",
};

function formatBytes(bytes) {
  if (!Number.isFinite(bytes) || bytes <= 0) return "0 B";
  const units = ["B", "KiB", "MiB", "GiB", "TiB"];
  const index = Math.min(units.length - 1, Math.floor(Math.log(bytes) / Math.log(1024)));
  return `${(bytes / 1024 ** index).toFixed(index === 0 ? 0 : 1)} ${units[index]}`;
}

function showToast(message, kind = "") {
  const toast = $("#toast");
  toast.textContent = message;
  toast.className = `toast ${kind}`.trim();
  clearTimeout(state.toastTimer);
  state.toastTimer = setTimeout(() => toast.classList.add("hidden"), 4200);
}

async function apiRequest(url, options = {}) {
  const response = await fetch(url, options);
  const contentType = response.headers.get("content-type") || "";
  let data = null;
  if (contentType.includes("application/json")) {
    data = await response.json();
  } else {
    data = await response.text();
  }
  if (!response.ok) {
    const error = new Error(
      (data && typeof data === "object" && (data.message || data.error)) ||
        `请求失败 (${response.status})`
    );
    error.status = response.status;
    error.data = data;
    throw error;
  }
  return data;
}

function setServerStatus(online, text) {
  const badge = $("#server-status");
  badge.className = `status-chip ${online ? "completed" : "offline"}`;
  badge.replaceChildren();
  const dot = document.createElement("i");
  const label = document.createElement("span");
  label.textContent = text;
  badge.append(dot, label);
}

function applyDefaults(defaults) {
  $$("[data-option]").forEach((input) => {
    const key = input.dataset.option;
    if (!(key in defaults)) return;
    const value = defaults[key];
    if (input.type === "checkbox") input.checked = Boolean(value);
    else if (value !== null && value !== undefined) input.value = String(value);
  });
}

function populateProviders(adapters) {
  $$("[data-provider]").forEach((select) => {
    const kind = select.dataset.provider;
    const config = adapters?.[kind];
    if (!config?.providers) return;
    select.replaceChildren();
    const automatic = document.createElement("option");
    automatic.value = "";
    automatic.textContent = `服务默认 · ${config.default}`;
    select.append(automatic);
    Object.entries(config.providers).forEach(([name, info]) => {
      const option = document.createElement("option");
      option.value = name;
      const flags = [];
      if (info.is_mock) flags.push("MOCK");
      if (info.degraded) flags.push("降级");
      if (info.installed === false || info.available === false) flags.push("未就绪");
      if (info.supports_cloning) flags.push("支持克隆");
      if (info.supports_cloning && info.installed !== false) flags.push("未验收");
      const label = PROVIDER_LABELS[name] || name;
      option.textContent = `${label}${flags.length ? ` · ${flags.join("/")}` : ""}`;
      select.append(option);
    });
  });
}

function renderHealthWarnings(health) {
  const warnings = health?.warnings || [];
  const banner = $("#health-banner");
  const container = $("#health-warnings");
  container.replaceChildren();
  if (!warnings.length) {
    banner.classList.add("hidden");
    return;
  }
  banner.classList.remove("hidden");
  $("#health-title").textContent = "服务已连接；以下运行配置需要注意";
  const list = document.createElement("ul");
  warnings.forEach((warning) => {
    const item = document.createElement("li");
    item.textContent = warning;
    list.append(item);
  });
  container.append(list);
}

async function loadHealth() {
  try {
    const health = await apiRequest("/api/health");
    state.health = health;
    setServerStatus(true, "服务在线");
    applyDefaults(health.defaults || {});
    populateProviders(health.adapters || {});
    renderHealthWarnings(health);
    const limits = health.limits || {};
    $("#limits-label").textContent = limits.max_upload_mb
      ? `≤ ${limits.max_upload_mb} MiB · ≤ ${Math.round(limits.max_duration_seconds / 60)} min`
      : "服务限制已加载";
    if (limits.allowed_extensions?.length) {
      $("#file-input").accept = limits.allowed_extensions.join(",");
    }
    updatePolicyNote();
  } catch (error) {
    setServerStatus(false, "服务未连接");
    $("#health-banner").classList.remove("hidden");
    $("#health-title").textContent = "无法读取服务健康状态";
    $("#health-warnings").textContent = `${error.message}。请确认后端已启动，然后刷新页面。`;
  }
}

function effectiveProvider(kind) {
  const selected = $(`[data-provider="${kind}"]`)?.value;
  if (selected) return selected;
  return state.health?.adapters?.[kind]?.default || "";
}

function updatePolicyNote() {
  const notes = [];
  let danger = false;
  const selectedProviders = $$("[data-provider]")
    .map((select) => select.value)
    .filter(Boolean);
  if (selectedProviders.includes("mock")) {
    notes.push("已显式选择 Mock 适配器：输出只用于流程和算法验证，UI、日志与报告会明确标记，不代表真实 AI 结果。");
    danger = true;
  }
  if ($('[data-option="skip_unfit"]').checked) {
    notes.push("已启用“无法对齐时跳过”：无法完整容纳的台词不会被截断或重叠，但会从配音和字幕中省略，并列入报告。");
  }
  if ($('[data-option="allow_degraded_audio"]').checked) {
    notes.push("已允许降级原音轨：分离失败时可能保留完整中文原声，包括原中文人声。请仅在明确接受该后果时使用。");
    danger = true;
  }
  const ttsProvider = effectiveProvider("tts");
  const target = $('[data-option="target_language"]').value.split("-")[0];
  const ttsInfo = state.health?.adapters?.tts?.providers?.[ttsProvider];
  if ($('[data-option="clone_voice"]').checked && ttsInfo && !ttsInfo.supports_cloning) {
    notes.push(
      `当前 TTS「${PROVIDER_LABELS[ttsProvider] || ttsProvider}」不支持音色克隆，任务将改用标准音色出片，` +
      "并在报告中明确记录。若确需克隆，请改用已准备就绪且验收通过的克隆适配器。"
    );
  }
  if (target !== "en" && ttsProvider === "flite") {
    notes.push("当前目标语言不是英语，而 TTS 为仅支持英语的 Flite；任务会在合成阶段给出可操作错误，请改用多语言 TTS。");
    danger = true;
  }
  const note = $("#form-policy-note");
  note.replaceChildren();
  if (!notes.length) {
    note.className = "policy-note hidden";
    return;
  }
  note.className = `policy-note${danger ? " danger" : ""}`;
  notes.forEach((text) => {
    const line = document.createElement("div");
    line.textContent = text;
    note.append(line);
  });
}

function setFile(file) {
  if (!file) return;
  const extension = file.name.slice(file.name.lastIndexOf(".")).toLowerCase();
  const allowed = state.health?.limits?.allowed_extensions || [
    ".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v",
  ];
  if (!allowed.includes(extension)) {
    showToast(`不支持的文件格式：${extension || "无扩展名"}`, "error");
    return;
  }
  const maximum = state.health?.limits?.max_upload_bytes || 2048 * 1024 * 1024;
  if (file.size <= 0) {
    showToast("文件为空，请重新选择", "error");
    return;
  }
  if (file.size > maximum) {
    showToast(`文件超过 ${formatBytes(maximum)} 上传限制`, "error");
    return;
  }
  state.file = file;
  $("#file-name").textContent = file.name;
  $("#file-size").textContent = `${formatBytes(file.size)} · 等待上传`;
  $("#dropzone").classList.add("has-file");
  $("#drop-empty").classList.add("hidden");
  $("#file-card").classList.remove("hidden");
  $("#submit-btn").disabled = false;
}

function clearFile() {
  state.file = null;
  $("#file-input").value = "";
  $("#dropzone").classList.remove("has-file");
  $("#drop-empty").classList.remove("hidden");
  $("#file-card").classList.add("hidden");
  $("#submit-btn").disabled = true;
}

function collectOptions() {
  const options = {};
  $$("[data-option]").forEach((input) => {
    const key = input.dataset.option;
    if (input.type === "checkbox") options[key] = input.checked;
    else if (input.type === "number") options[key] = Number(input.value);
    else options[key] = input.value.trim();
  });
  $$("[data-provider]").forEach((select) => {
    if (select.value) options[`${select.dataset.provider}_provider`] = select.value;
  });
  return options;
}

function setSubmitBusy(busy, label = "开始处理") {
  const button = $("#submit-btn");
  button.disabled = busy || !state.file;
  const span = $("span", button);
  span.textContent = busy ? "正在上传与探测…" : label;
}

function resetJobPresentation() {
  state.job = null;
  state.cursor = 0;
  state.logs = [];
  state.terminalRefreshes = 0;
  state.originalSegments = new Map();
  state.speakers = null;
  state.dirty = false;
  state.versions = [];
  state.autoOpenedRevision = false;
  $("#log-view").replaceChildren();
  $("#job-view").classList.add("hidden");
  $("#empty-job").classList.remove("hidden");
  $("#results-section").classList.add("hidden");
  $("#translation-panel").classList.add("hidden");
  $("#quality-gate").classList.add("hidden");
  $("#version-history").classList.add("hidden");
  $("#speaker-rows").replaceChildren();
  $("#translation-rows").replaceChildren();
  $("#result-video").removeAttribute("src");
  $("#result-video").dataset.src = "";
  $("#source-video").removeAttribute("src");
  $("#source-video").dataset.src = "";
  $("#result-video-empty").classList.remove("hidden");
  $$('[data-artifact]').forEach((link) => {
    link.classList.add("hidden");
    link.removeAttribute("href");
  });
}

function stopPolling() {
  clearTimeout(state.pollTimer);
  state.pollTimer = null;
  if (state.pollController) state.pollController.abort();
  state.pollController = null;
  state.polling = false;
}

async function submitJob(event) {
  event.preventDefault();
  if (!state.file) {
    showToast("请先选择视频文件", "error");
    return;
  }
  const formData = new FormData();
  formData.append("file", state.file, state.file.name);
  formData.append("options", JSON.stringify(collectOptions()));
  setSubmitBusy(true);
  try {
    const created = await apiRequest("/api/jobs", { method: "POST", body: formData });
    stopPolling();
    resetJobPresentation();
    state.jobId = created.job_id;
    localStorage.setItem("dubber:lastJobId", created.job_id);
    history.replaceState(null, "", `?job=${created.job_id}`);
    $("#job-id").textContent = `#${created.job_id.slice(0, 8)}`;
    $("#empty-job").classList.add("hidden");
    $("#job-view").classList.remove("hidden");
    showToast("任务已创建，后台开始执行", "success");
    await pollJob(true);
  } catch (error) {
    let message = error.message;
    if (error.data?.details && Array.isArray(error.data.details)) {
      message += `：${error.data.details.map((item) => item.msg).filter(Boolean).join("；")}`;
    }
    showToast(message, "error");
  } finally {
    setSubmitBusy(false);
  }
}

function appendLogEntries(entries) {
  const view = $("#log-view");
  const nearBottom = view.scrollHeight - view.scrollTop - view.clientHeight < 45;
  const fragment = document.createDocumentFragment();
  entries.forEach((entry) => {
    const line = document.createElement("span");
    line.className = `log-line ${entry.level || "info"}`;
    const time = document.createElement("span");
    time.className = "log-time";
    time.textContent = (entry.at || "").slice(11, 19);
    const message = document.createElement("span");
    message.textContent = entry.message || "";
    line.append(time, message);
    fragment.append(line);
    state.logs.push(entry);
  });
  if (entries.length) {
    view.append(fragment);
    while (view.childElementCount > 1200) view.firstElementChild.remove();
    if (nearBottom || state.logs.length === entries.length) view.scrollTop = view.scrollHeight;
  }
}

function setVideoSource(video, url) {
  if (!video || !url || video.dataset.src === url) return;
  video.pause();
  video.src = url;
  video.dataset.src = url;
  video.load();
}

function renderStages(job) {
  const list = $("#stage-list");
  list.replaceChildren();
  (job.stages || []).forEach((stage) => {
    const item = document.createElement("div");
    item.className = `stage-item ${stage.state || "pending"}`;
    const marker = document.createElement("i");
    if (stage.state === "completed") marker.textContent = "✓";
    else if (stage.state === "failed") marker.textContent = "!";
    else if (stage.state === "active") marker.textContent = "•";
    else marker.textContent = String((job.stages || []).indexOf(stage) + 1);
    const label = document.createElement("span");
    label.textContent = stage.label || STAGE_LABELS[stage.name] || stage.name;
    label.title = label.textContent;
    item.append(marker, label);
    list.append(item);
  });
}

function renderWarnings(job) {
  const box = $("#job-warnings");
  const warnings = [...(job.warnings || [])];
  const adapters = job.adapters || {};
  Object.entries(adapters).forEach(([kind, metadata]) => {
    if (metadata?.is_mock) {
      warnings.push(`${kind} 适配器报告为 MOCK：${metadata.provider || "mock"} / ${metadata.model || ""}`);
    }
  });
  const unique = [...new Set(warnings.filter(Boolean))];
  box.replaceChildren();
  if (!unique.length) {
    box.classList.add("hidden");
    return;
  }
  box.classList.remove("hidden");
  const title = document.createElement("strong");
  title.textContent = `警告与降级提示 (${unique.length})`;
  const list = document.createElement("ul");
  unique.forEach((warning) => {
    const item = document.createElement("li");
    item.textContent = warning;
    list.append(item);
  });
  box.append(title, list);
}

function canEditTranslations(job) {
  if (!job || ["queued", "running", "cancelling"].includes(job.status)) return false;
  const checkpoints = job.checkpoints || {};
  return Boolean(
    checkpoints.translate?.status === "completed" ||
      checkpoints.tts?.status === "completed" ||
      checkpoints.align?.status === "completed" ||
      job.status === "completed"
  );
}

function renderQualityGate(job) {
  const gate = $("#quality-gate");
  const quality = job.quality_summary;
  if (!quality) {
    gate.classList.add("hidden");
    return;
  }
  gate.classList.remove("hidden");
  gate.className = `quality-gate ${quality.acceptance || "conditional"}`;
  const labels = { pass: "通过", conditional: "有条件通过 / 需复核", fail: "未通过" };
  $("#quality-title").textContent = `质量验收：${labels[quality.acceptance] || quality.acceptance}`;
  $("#quality-detail").textContent =
    `${quality.placed ?? "-"}/${quality.total ?? "-"} 句放置，跳过 ${quality.skipped ?? "-"}，` +
    `失败 ${quality.failed ?? "-"}，重叠 ${quality.overlaps ?? "-"}，截断 ${quality.truncations ?? "-"}。` +
    (quality.message ? ` ${quality.message}` : "");
}

function updateArtifactLinks(job) {
  const artifacts = job.artifacts || {};
  $$('[data-artifact]').forEach((link) => {
    const key = link.dataset.artifact;
    const artifact = artifacts[key];
    if (!artifact?.url) {
      link.classList.add("hidden");
      link.removeAttribute("href");
      return;
    }
    link.classList.remove("hidden");
    link.href = `${artifact.url}?download=true`;
  });
}

function renderJob(job) {
  state.job = job;
  $("#empty-job").classList.add("hidden");
  $("#job-view").classList.remove("hidden");
  $("#job-id").textContent = `#${job.id.slice(0, 8)}`;
  const status = job.status || "queued";
  const badge = $("#status-badge");
  badge.className = `status-chip ${status}`;
  badge.replaceChildren();
  const dot = document.createElement("i");
  const label = document.createElement("span");
  label.textContent = STATUS_LABELS[status] || status;
  badge.append(dot, label);

  $("#stage-label").textContent = job.stage_label || STAGE_LABELS[job.stage] || "任务处理中";
  const messages = {
    queued: "等待可用工作线程；刷新页面不会创建新任务。",
    running: `第 ${job.attempt || 1} 次执行 · 进度来自真实阶段与片段计数`,
    completed: "处理完成；视频、字幕、时间轴和报告已就绪。",
    failed: "任务已停止，已完成的上游检查点仍然保留。",
    interrupted: "服务重启或工作进程中断；可从建议检查点继续。",
    cancelling: "已请求取消，等待工作线程到达安全检查点。",
    cancelled: "任务已取消；已完成阶段和 Checkpoint 保留，可从建议阶段恢复。",
  };
  $("#job-message").textContent = messages[status] || "";
  const progress = Math.max(0, Math.min(100, Number(job.progress) || 0));
  $("#progress-value").textContent = String(Math.round(progress));
  $("#progress-bar").style.width = `${progress}%`;
  $("#progress-track").setAttribute("aria-valuenow", String(Math.round(progress)));
  renderStages(job);
  renderWarnings(job);
  renderQualityGate(job);

  const errorCard = $("#error-card");
  if (job.error && ["failed", "interrupted", "cancelled"].includes(status)) {
    errorCard.classList.remove("hidden");
    $("#error-title").textContent =
      status === "interrupted" ? "任务中断" : status === "cancelled" ? "任务已取消" : "处理失败";
    $("#error-message").textContent = job.error.message || "未知错误";
    const details = job.error.details || "";
    if (details) {
      $("#error-details-wrap").classList.remove("hidden");
      $("#error-details").textContent = details;
    } else {
      $("#error-details-wrap").classList.add("hidden");
      $("#error-details").textContent = "";
    }
  } else {
    errorCard.classList.add("hidden");
  }

  const resumeButton = $("#resume-btn");
  if (["failed", "interrupted", "cancelled"].includes(status)) {
    resumeButton.classList.remove("hidden");
    const stage = job.suggested_resume_stage || job.error?.stage || "align";
    resumeButton.dataset.stage = stage;
    resumeButton.textContent = `从「${STAGE_LABELS[stage] || stage}」继续`;
    resumeButton.disabled = false;
  } else {
    resumeButton.classList.add("hidden");
  }
  const cancelButton = $("#cancel-job-btn");
  const cancelVisible = ["queued", "running", "cancelling"].includes(status);
  cancelButton.classList.toggle("hidden", !cancelVisible);
  cancelButton.disabled = status === "cancelling";
  cancelButton.textContent = status === "cancelling" ? "正在取消…" : "取消任务";
  $("#edit-translations-btn").classList.toggle("hidden", !canEditTranslations(job));
  updateArtifactLinks(job);

  const videoArtifact = job.artifacts?.video;
  const resultsVisible = status === "completed" || Boolean(videoArtifact);
  $("#results-section").classList.toggle("hidden", !resultsVisible);
  setVideoSource($("#source-video"), `/api/jobs/${job.id}/artifacts/source`);
  if (videoArtifact?.url) {
    setVideoSource($("#result-video"), videoArtifact.url);
    $("#result-video-empty").classList.add("hidden");
  } else {
    $("#result-video").removeAttribute("src");
    $("#result-video").dataset.src = "";
    $("#result-video-empty").classList.remove("hidden");
  }
  const mock = Object.values(job.adapters || {}).some((item) => item?.is_mock) ||
    Object.entries(job.options || {}).some(([key, value]) => key.endsWith("_provider") && value === "mock");
  $("#result-note").textContent = mock
    ? "MOCK / 测试输出 · 非真实 AI 成片"
    : status === "completed" ? "处理完成 · 已验证产物" : "视频已生成";
  $("#result-note").style.color = mock ? "var(--red)" : "";
  if (["completed", "failed", "cancelled", "interrupted"].includes(status)) refreshVersions();
  const wantsRevision = new URLSearchParams(window.location.search).get("revise") === "1";
  if (wantsRevision && !state.autoOpenedRevision && canEditTranslations(job)) {
    state.autoOpenedRevision = true;
    setTimeout(openTranslationEditor, 400);
  }
}

function schedulePoll(delay = 1200) {
  clearTimeout(state.pollTimer);
  state.pollTimer = setTimeout(() => pollJob(false), delay);
}

async function pollJob(reset = false) {
  if (!state.jobId || state.polling) return;
  if (reset) {
    state.cursor = 0;
    state.logs = [];
    $("#log-view").replaceChildren();
  }
  const jobId = state.jobId;
  const controller = new AbortController();
  state.polling = true;
  state.pollController = controller;
  try {
    const job = await apiRequest(`/api/jobs/${jobId}?after=${state.cursor}`, { signal: controller.signal });
    if (jobId !== state.jobId) return;
    appendLogEntries(job.logs || []);
    state.cursor = job.next_log_cursor ?? state.cursor;
    renderJob(job);
    const active = ["queued", "running", "cancelling"].includes(job.status);
    if (active) {
      state.terminalRefreshes = 0;
      schedulePoll(1200);
    } else if (job.status === "failed" && !job.artifacts?.report && state.terminalRefreshes < 5) {
      state.terminalRefreshes += 1;
      schedulePoll(1200);
    }
  } catch (error) {
    if (error.name === "AbortError") return;
    if (jobId !== state.jobId) return;
    if (error.status === 404) {
      stopPolling();
      localStorage.removeItem("dubber:lastJobId");
      state.jobId = null;
      resetJobPresentation();
      showToast("上次任务不存在或已被清理", "error");
      return;
    }
    setServerStatus(false, "轮询中断");
    schedulePoll(3000);
  } finally {
    if (state.pollController === controller) {
      state.polling = false;
      state.pollController = null;
    }
  }
}

async function resumeJob(stage) {
  if (!state.jobId) return;
  const button = $("#resume-btn");
  button.disabled = true;
  try {
    await apiRequest(`/api/jobs/${state.jobId}/resume`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ from_stage: stage || null }),
    });
    showToast(`已从 ${STAGE_LABELS[stage] || stage} 阶段恢复`, "success");
    schedulePoll(300);
  } catch (error) {
    showToast(error.message, "error");
    button.disabled = false;
  }
}

function markRevisionDirty() {
  state.dirty = true;
}

function selectedSegmentIds() {
  return $$("#translation-rows .row-select:checked").map((input) => input.value);
}

function updateSelectionCount() {
  const count = selectedSegmentIds().length;
  $("#selection-count").textContent = `已选 ${count} 句`;
}

function setRevisionBusy(busy) {
  [
    "#save-translations",
    "#retranslate-selected-btn",
    "#resynth-selected-btn",
    "#align-all-btn",
  ].forEach((selector) => {
    const button = $(selector);
    if (button) button.disabled = busy;
  });
}

function segmentAudioUrl(segmentId, kind) {
  return `/api/jobs/${state.jobId}/segments/${encodeURIComponent(segmentId)}/audio?kind=${kind}`;
}

async function openTranslationEditor() {
  if (!state.jobId) return;
  try {
    const data = await apiRequest(`/api/jobs/${state.jobId}/translations`);
    state.translation = data;
    state.originalSegments = new Map(
      (data.segments || []).map((segment) => [
        segment.id,
        {
          source_text: segment.source_text || "",
          translation: segment.translation || "",
          speaker_id: segment.speaker_id || "",
        },
      ])
    );
    state.dirty = false;
    const body = $("#translation-rows");
    body.replaceChildren();
    (data.segments || []).forEach((segment) => {
      const row = document.createElement("tr");
      row.dataset.segmentId = segment.id;

      const selectCell = document.createElement("td");
      const checkbox = document.createElement("input");
      checkbox.type = "checkbox";
      checkbox.className = "row-select";
      checkbox.value = segment.id;
      checkbox.setAttribute("aria-label", `选择 ${segment.id}`);
      checkbox.addEventListener("change", updateSelectionCount);
      selectCell.append(checkbox);

      const idCell = document.createElement("td");
      const id = document.createElement("span");
      id.className = "translation-id";
      id.textContent = segment.id;
      const time = document.createElement("span");
      time.className = "translation-time";
      time.style.display = "block";
      time.textContent = `${Number(segment.start).toFixed(2)} → ${Number(segment.end).toFixed(2)}`;
      const speaker = document.createElement("input");
      speaker.className = "speaker-input";
      speaker.dataset.id = segment.id;
      speaker.dataset.field = "speaker_id";
      speaker.value = segment.speaker_id || "SPEAKER_00";
      speaker.setAttribute("aria-label", `修改 ${segment.id} 说话人`);
      speaker.addEventListener("input", markRevisionDirty);
      idCell.append(id, time, speaker);

      const sourceCell = document.createElement("td");
      const source = document.createElement("textarea");
      source.dataset.id = segment.id;
      source.dataset.field = "source_text";
      source.value = segment.source_text || "";
      source.setAttribute("aria-label", `校正 ${segment.id} 中文识别结果`);
      source.addEventListener("input", markRevisionDirty);
      sourceCell.append(source);

      const translationCell = document.createElement("td");
      const translation = document.createElement("textarea");
      translation.dataset.id = segment.id;
      translation.dataset.field = "translation";
      translation.value = segment.translation || "";
      translation.setAttribute("aria-label", `编辑 ${segment.id} 英文译文`);
      translation.addEventListener("input", markRevisionDirty);
      translationCell.append(translation);

      const audioCell = document.createElement("td");
      audioCell.className = "segment-audio";
      const sourceLabel = document.createElement("label");
      sourceLabel.append("原声 / 分离人声");
      const sourceAudio = document.createElement("audio");
      sourceAudio.controls = true;
      sourceAudio.preload = "none";
      sourceAudio.src = segmentAudioUrl(segment.id, "source");
      sourceLabel.append(sourceAudio);
      const sourceLink = document.createElement("a");
      sourceLink.href = segmentAudioUrl(segment.id, "source");
      sourceLink.textContent = "打开/下载原声";
      sourceLink.target = "_blank";
      sourceLink.rel = "noreferrer";
      sourceLabel.append(sourceLink);
      audioCell.append(sourceLabel);

      if (segment.tts_audio) {
        const ttsLabel = document.createElement("label");
        ttsLabel.append("已生成英文 TTS");
        const ttsAudio = document.createElement("audio");
        ttsAudio.controls = true;
        ttsAudio.preload = "none";
        ttsAudio.src = segmentAudioUrl(segment.id, "tts");
        ttsLabel.append(ttsAudio);
        const ttsLink = document.createElement("a");
        ttsLink.href = segmentAudioUrl(segment.id, "tts");
        ttsLink.textContent = "打开/下载 TTS";
        ttsLink.target = "_blank";
        ttsLink.rel = "noreferrer";
        ttsLabel.append(ttsLink);
        audioCell.append(ttsLabel);
      } else {
        const unavailable = document.createElement("span");
        unavailable.className = "audio-unavailable";
        unavailable.textContent = "英文 TTS 尚未生成";
        audioCell.append(unavailable);
      }

      row.append(selectCell, idCell, sourceCell, translationCell, audioCell);
      body.append(row);
    });
    $("#select-all-segments").checked = false;
    updateSelectionCount();
    $("#translation-panel").classList.remove("hidden");
    await loadSpeakers();
    await refreshVersions();
    $("#translation-panel").scrollIntoView({ behavior: "smooth", block: "start" });
  } catch (error) {
    showToast(error.message, "error");
  }
}

function renderSpeakers(data) {
  state.speakers = data;
  const container = $("#speaker-rows");
  container.replaceChildren();
  const available = data.available_references || [];
  (data.speakers || []).forEach((speaker) => {
    const row = document.createElement("div");
    row.className = "speaker-row";
    row.dataset.speakerId = speaker.speaker_id;
    const head = document.createElement("div");
    head.className = "speaker-row-head";
    const name = document.createElement("strong");
    name.textContent = speaker.speaker_id;
    const count = document.createElement("span");
    count.textContent = `${speaker.segment_ids.length} 句`;
    head.append(name, count);
    row.append(head);

    const referenceLabel = document.createElement("label");
    referenceLabel.append("参考音");
    const select = document.createElement("select");
    select.dataset.field = "reference_audio";
    const none = document.createElement("option");
    none.value = "";
    none.textContent = "无参考音 / 普通 TTS";
    select.append(none);
    const paths = new Set(available.map((item) => item.path));
    if (speaker.reference_audio && !paths.has(speaker.reference_audio)) {
      const current = document.createElement("option");
      current.value = speaker.reference_audio;
      current.textContent = `${speaker.reference_audio}（当前）`;
      select.append(current);
    }
    available.forEach((item) => {
      const option = document.createElement("option");
      option.value = item.path;
      option.textContent = item.path;
      select.append(option);
    });
    select.value = speaker.reference_audio || "";
    referenceLabel.append(select);
    row.append(referenceLabel);

    const textLabel = document.createElement("label");
    textLabel.append("参考音文本（克隆所需）");
    const text = document.createElement("input");
    text.type = "text";
    text.dataset.field = "reference_text";
    text.value = speaker.reference_text || "";
    textLabel.append(text);
    row.append(textLabel);

    const upload = document.createElement("div");
    upload.className = "speaker-upload";
    const file = document.createElement("input");
    file.type = "file";
    file.accept = "audio/*,.wav,.mp3,.m4a,.flac,.ogg";
    const uploadButton = document.createElement("button");
    uploadButton.type = "button";
    uploadButton.className = "button button-quiet";
    uploadButton.textContent = "上传并使用";
    uploadButton.addEventListener("click", () => uploadSpeakerReference(uploadButton));
    upload.append(file, uploadButton);
    row.append(upload);

    const audit = document.createElement("div");
    const auditInfo = data.audit || {};
    const speakerErrors = (auditInfo.errors || []).filter((message) => message.includes(speaker.speaker_id));
    audit.className = `speaker-audit ${speakerErrors.length ? "error" : "ok"}`;
    audit.textContent = speakerErrors.length
      ? speakerErrors.join("；")
      : speaker.reference_audio
        ? "未发现该参考音与其他说话人区间重叠；仍需人工试听确认。"
        : "当前无参考音，将使用普通 TTS 或降级音色。";
    row.append(audit);
    container.append(row);
  });

  const saveRow = document.createElement("div");
  saveRow.className = "speaker-save-row";
  const save = document.createElement("button");
  save.type = "button";
  save.className = "button button-secondary";
  save.textContent = "保存说话人映射";
  save.addEventListener("click", saveSpeakerMappings);
  saveRow.append(save);
  container.append(saveRow);
}

async function loadSpeakers() {
  if (!state.jobId) return;
  try {
    const data = await apiRequest(`/api/jobs/${state.jobId}/speakers`);
    renderSpeakers(data);
  } catch (error) {
    showToast(`说话人信息加载失败：${error.message}`, "error");
  }
}

async function saveSpeakerMappings() {
  if (!state.jobId) return;
  const mappings = {};
  $$(".speaker-row[data-speaker-id]").forEach((row) => {
    const speakerId = row.dataset.speakerId;
    mappings[speakerId] = {
      reference_audio: $( '[data-field="reference_audio"]', row).value || null,
      reference_text: $('[data-field="reference_text"]', row).value,
    };
  });
  try {
    const data = await apiRequest(`/api/jobs/${state.jobId}/speakers`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ speakers: mappings }),
    });
    renderSpeakers(data);
    showToast("说话人映射已保存；请选择对应句子并重合成", "success");
  } catch (error) {
    showToast(error.message, "error");
  }
}

async function uploadSpeakerReference(button) {
  const row = button.closest(".speaker-row");
  const fileInput = $('input[type="file"]', row);
  const file = fileInput.files?.[0];
  if (!file) {
    showToast("请先选择参考音文件", "error");
    return;
  }
  const form = new FormData();
  form.append("speaker_id", row.dataset.speakerId);
  form.append("file", file, file.name);
  button.disabled = true;
  try {
    const data = await apiRequest(`/api/jobs/${state.jobId}/references`, { method: "POST", body: form });
    renderSpeakers(data);
    showToast("参考音已上传并绑定", "success");
  } catch (error) {
    showToast(error.message, "error");
  } finally {
    button.disabled = false;
  }
}

function getRowEdits(onlyIds = null, includeTranslation = true) {
  const edits = [];
  let invalid = null;
  $$("#translation-rows tr[data-segment-id]").forEach((row) => {
    const id = row.dataset.segmentId;
    if (onlyIds && !onlyIds.has(id)) return;
    const original = state.originalSegments.get(id);
    if (!original) return;
    const edit = { id };
    const fields = ["source_text", "speaker_id"];
    if (includeTranslation) fields.push("translation");
    fields.forEach((field) => {
      const input = $(`[data-field="${field}"]`, row);
      if (!input) return;
      const value = input.value.trim();
      if (value !== String(original[field] || "").trim()) edit[field] = value;
    });
    if (("source_text" in edit && !edit.source_text) || ("translation" in edit && !edit.translation)) {
      invalid = id;
    }
    if (Object.keys(edit).length > 1) edits.push(edit);
  });
  if (invalid) {
    showToast(`${invalid} 的文本不能为空`, "error");
    const input = $(`#translation-rows [data-id="${invalid}"][data-field="source_text"], #translation-rows [data-id="${invalid}"][data-field="translation"]`);
    input?.focus();
    return null;
  }
  return edits;
}

async function submitRevision(payload, successMessage) {
  if (!state.jobId) return;
  setRevisionBusy(true);
  try {
    await apiRequest(`/api/jobs/${state.jobId}/revise`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    $("#translation-panel").classList.add("hidden");
    state.dirty = false;
    showToast(successMessage, "success");
    schedulePoll(300);
  } catch (error) {
    showToast(error.message, "error");
  } finally {
    setRevisionBusy(false);
  }
}

async function saveTranslationsAndResume() {
  const edits = getRowEdits();
  if (!edits) return;
  if (!edits.length) {
    showToast("没有需要保存的修改；可勾选句子后直接重合成", "error");
    return;
  }
  const ids = edits.map((edit) => edit.id);
  await submitRevision(
    { segments: edits, regenerate_tts_ids: ids, reason: "Manual text/speaker correction" },
    "修改已保存，旧成品已归档；正在局部重合成并全局重对齐"
  );
}

async function retranslateSelected() {
  const selected = new Set(selectedSegmentIds());
  if (!selected.size) {
    showToast("请先勾选要重新翻译的句子", "error");
    return;
  }
  if (!window.confirm("重新翻译会覆盖选中行的英文译文；中文校正和说话人修改仍会保留。继续吗？")) return;
  const edits = getRowEdits(selected, false);
  if (!edits) return;
  const ids = [...selected];
  await submitRevision(
    {
      segments: edits,
      retranslate_ids: ids,
      regenerate_tts_ids: ids,
      reason: "Selected segment retranslation",
    },
    "选中句正在重新翻译与合成，其余句子保留"
  );
}

async function resynthesizeSelected() {
  const selected = new Set(selectedSegmentIds());
  if (!selected.size) {
    showToast("请先勾选要重新合成的句子", "error");
    return;
  }
  const edits = getRowEdits(selected, true);
  if (!edits) return;
  const ids = [...selected];
  await submitRevision(
    { segments: edits, regenerate_tts_ids: ids, reason: "Selected segment TTS regeneration" },
    "选中句正在重新合成，随后执行全局对齐与混音"
  );
}

async function realignAll() {
  if (state.dirty && !window.confirm("仅全局重对齐不会应用尚未提交的文本修改。继续吗？")) return;
  await submitRevision(
    { align_only: true, reason: "Global realignment requested by user" },
    "正在使用现有 TTS 重新进行全局对齐、混音和封装"
  );
}

async function cancelCurrentJob() {
  if (!state.jobId) return;
  if (!window.confirm("确定取消当前任务？已完成阶段和 Checkpoint 会保留。")) return;
  try {
    await apiRequest(`/api/jobs/${state.jobId}/cancel`, { method: "POST" });
    showToast("已请求取消；工作线程会在安全检查点停止", "success");
    schedulePoll(300);
  } catch (error) {
    showToast(error.message, "error");
  }
}

async function refreshVersions() {
  if (!state.jobId) return;
  try {
    const data = await apiRequest(`/api/jobs/${state.jobId}/versions`);
    state.versions = data.versions || [];
    renderVersions();
  } catch (error) {
    console.warn("version history unavailable", error);
  }
}

function renderVersions() {
  const details = $("#version-history");
  const list = $("#version-list");
  list.replaceChildren();
  $("#version-count").textContent = state.versions.length ? `(${state.versions.length})` : "";
  details.classList.toggle("hidden", !state.versions.length);
  state.versions.forEach((version) => {
    const item = document.createElement("div");
    item.className = "version-item";
    const name = document.createElement("span");
    name.className = "version-name";
    name.textContent = version.version;
    const meta = document.createElement("div");
    meta.className = "version-meta";
    const reason = document.createElement("strong");
    reason.textContent = version.reason || "Manual revision";
    const time = document.createElement("span");
    time.textContent = `${version.created_at || ""} · ${(version.selected_ids || []).length} 个选中句`;
    meta.append(reason, time);
    const links = document.createElement("div");
    links.className = "version-links";
    const labels = {
      video: "视频",
      subtitles: "字幕",
      timeline: "时间轴",
      report: "报告",
      quality_report: "质量 JSON",
      quality_report_md: "质量 MD",
    };
    Object.entries(version.downloads || {}).forEach(([key, artifact]) => {
      if (!labels[key]) return;
      const link = document.createElement("a");
      link.href = `${artifact.url}?download=true`;
      link.textContent = labels[key];
      links.append(link);
    });
    item.append(name, meta, links);
    list.append(item);
  });
}


function restoreLastJob() {
  const params = new URLSearchParams(window.location.search);
  const queryJob = params.get("job") || params.get("job_id");
  const jobId = queryJob || localStorage.getItem("dubber:lastJobId");
  if (!jobId) return;
  state.jobId = jobId;
  localStorage.setItem("dubber:lastJobId", jobId);
  $("#job-id").textContent = `#${jobId.slice(0, 8)}`;
  pollJob(true);
}

function bindEvents() {
  const dropzone = $("#dropzone");
  const fileInput = $("#file-input");
  $("#choose-file").addEventListener("click", (event) => {
    event.stopPropagation();
    fileInput.click();
  });
  dropzone.addEventListener("click", (event) => {
    if (event.target.closest("#remove-file")) return;
    fileInput.click();
  });
  dropzone.addEventListener("keydown", (event) => {
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      fileInput.click();
    }
  });
  fileInput.addEventListener("change", () => setFile(fileInput.files?.[0]));
  $("#remove-file").addEventListener("click", (event) => {
    event.stopPropagation();
    clearFile();
  });
  ["dragenter", "dragover"].forEach((name) => {
    dropzone.addEventListener(name, (event) => {
      event.preventDefault();
      event.stopPropagation();
      dropzone.classList.add("dragging");
    });
  });
  ["dragleave", "drop"].forEach((name) => {
    dropzone.addEventListener(name, (event) => {
      event.preventDefault();
      event.stopPropagation();
      dropzone.classList.remove("dragging");
    });
  });
  dropzone.addEventListener("drop", (event) => setFile(event.dataTransfer?.files?.[0]));
  window.addEventListener("dragover", (event) => event.preventDefault());
  window.addEventListener("drop", (event) => event.preventDefault());

  $("#job-form").addEventListener("submit", submitJob);
  $("#job-form").addEventListener("input", updatePolicyNote);
  $("#job-form").addEventListener("change", updatePolicyNote);
  $("#resume-btn").addEventListener("click", () => resumeJob($("#resume-btn").dataset.stage));
  $("#edit-translations-btn").addEventListener("click", openTranslationEditor);
  $("#save-translations").addEventListener("click", saveTranslationsAndResume);
  $("#retranslate-selected-btn").addEventListener("click", retranslateSelected);
  $("#resynth-selected-btn").addEventListener("click", resynthesizeSelected);
  $("#align-all-btn").addEventListener("click", realignAll);
  $("#cancel-job-btn").addEventListener("click", cancelCurrentJob);
  $("#select-all-segments").addEventListener("change", (event) => {
    $$("#translation-rows .row-select").forEach((input) => {
      input.checked = event.target.checked;
    });
    updateSelectionCount();
  });
  $("#cancel-translations").addEventListener("click", () => $("#translation-panel").classList.add("hidden"));
  $("#toggle-logs").addEventListener("click", () => {
    const log = $("#log-view");
    const collapsed = log.classList.toggle("hidden");
    $("#toggle-logs").textContent = collapsed ? "展开" : "折叠";
  });
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && state.jobId && state.job && ["queued", "running", "cancelling"].includes(state.job.status)) {
      schedulePoll(200);
    }
  });
}

bindEvents();
loadHealth().then(restoreLastJob);
