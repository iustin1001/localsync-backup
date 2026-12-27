// The page and the service are updated together, but only a restart loads the new service.
const PAGE_VERSION = new URL(document.currentScript.src).searchParams.get("v");

const elements = {
  updateNotice: document.querySelector("#update-notice"),
  storageSummary: document.querySelector("#storage-summary"),
  storageDevices: document.querySelector("#storage-devices"),
  storageWarning: document.querySelector("#storage-warning"),
  storageUpdated: document.querySelector("#storage-updated"),
  storageRefresh: document.querySelector("#storage-refresh"),
  newGroup: document.querySelector("#new-group"),
  welcomeNewGroup: document.querySelector("#welcome-new-group"),
  groupList: document.querySelector("#group-list"),
  noGroups: document.querySelector("#no-groups"),
  welcome: document.querySelector("#welcome"),
  form: document.querySelector("#group-form"),
  groupName: document.querySelector("#group-name"),
  deleteGroup: document.querySelector("#delete-group"),
  savedIndicator: document.querySelector("#saved-indicator"),
  pathsA: document.querySelector("#paths-a"),
  pathsB: document.querySelector("#paths-b"),
  addPathA: document.querySelector("#add-path-a"),
  addPathB: document.querySelector("#add-path-b"),
  addSftpB: document.querySelector("#add-sftp-b"),
  aRole: document.querySelector("#a-role"),
  bRole: document.querySelector("#b-role"),
  flowSymbol: document.querySelector("#flow-symbol"),
  pathRule: document.querySelector("#path-rule"),
  mirrorOption: document.querySelector("#mirror-option"),
  deleteExtras: document.querySelector("#delete-extras"),
  conflictOption: document.querySelector("#conflict-option"),
  conflictPolicy: document.querySelector("#conflict-policy"),
  exclusions: document.querySelector("#exclusions"),
  snapshotMode: document.querySelector("#snapshot-mode"),
  versionsToKeep: document.querySelector("#versions-to-keep"),
  verifyCopies: document.querySelector("#verify-copies"),
  catchUpMissed: document.querySelector("#catch-up-missed"),
  groupStatus: document.querySelector("#group-status"),
  groupStatusDot: document.querySelector("#group-status-dot"),
  groupStatusTitle: document.querySelector("#group-status-title"),
  groupStatusDetail: document.querySelector("#group-status-detail"),
  groupStatusLast: document.querySelector("#group-status-last"),
  groupStatusNext: document.querySelector("#group-status-next"),
  runNow: document.querySelector("#run-now"),
  monitoringEnabled: document.querySelector("#monitoring-enabled"),
  monitorSettings: document.querySelector("#monitor-settings"),
  monitorScheduleType: document.querySelector("#monitor-schedule-type"),
  intervalSchedule: document.querySelector("#interval-schedule"),
  calendarSchedule: document.querySelector("#calendar-schedule"),
  monitorTime: document.querySelector("#monitor-time"),
  monitorWeekdays: [...document.querySelectorAll('input[name="monitor-weekday"]')],
  monitorInterval: document.querySelector("#monitor-interval"),
  monitorPermanent: document.querySelector("#monitor-permanent"),
  durationRow: document.querySelector("#duration-row"),
  monitorDuration: document.querySelector("#monitor-duration"),
  monitorDeleteConfirm: document.querySelector("#monitor-delete-confirm"),
  monitorConfirmDeletions: document.querySelector("#monitor-confirm-deletions"),
  formMessage: document.querySelector("#form-message"),
  saveGroup: document.querySelector("#save-group"),
  preview: document.querySelector("#preview-button"),
  sync: document.querySelector("#sync-button"),
  liveProgress: document.querySelector("#live-progress"),
  liveProgressTitle: document.querySelector("#live-progress-title"),
  liveProgressStatus: document.querySelector("#live-progress-status"),
  liveProgressBar: document.querySelector("#live-progress-bar"),
  liveProgressCount: document.querySelector("#live-progress-count"),
  liveProgressOperation: document.querySelector("#live-progress-operation"),
  liveProgressSpeed: document.querySelector("#live-progress-speed"),
  stopRun: document.querySelector("#stop-run"),
  resultPanel: document.querySelector("#result-panel"),
  resultKicker: document.querySelector("#result-kicker"),
  resultTitle: document.querySelector("#result-title"),
  resultStatus: document.querySelector("#result-status"),
  summary: document.querySelector("#summary"),
  deletionConfirmation: document.querySelector("#deletion-confirmation"),
  confirmDeletions: document.querySelector("#confirm-deletions"),
  message: document.querySelector("#message-box"),
  operations: document.querySelector("#operation-list"),
  empty: document.querySelector("#empty-state"),
  historyPanel: document.querySelector("#history-panel"),
  historyList: document.querySelector("#history-list"),
  refreshHistory: document.querySelector("#refresh-history"),
  historyPageSize: document.querySelector("#history-page-size"),
  historyPagination: document.querySelector("#history-pagination"),
  historyPrevious: document.querySelector("#history-previous"),
  historyNext: document.querySelector("#history-next"),
  historyPageLabel: document.querySelector("#history-page-label"),
  runDetails: document.querySelector("#run-details"),
  closeRunDetails: document.querySelector("#close-run-details"),
  runDetailTitle: document.querySelector("#run-detail-title"),
  runDetailMeta: document.querySelector("#run-detail-meta"),
  runDetailSummary: document.querySelector("#run-detail-summary"),
  runDetailMessage: document.querySelector("#run-detail-message"),
  runDetailOperations: document.querySelector("#run-detail-operations"),
  runDetailEmpty: document.querySelector("#run-detail-empty"),
  directoryBrowser: document.querySelector("#directory-browser"),
  closeDirectoryBrowser: document.querySelector("#close-directory-browser"),
  cancelDirectoryBrowser: document.querySelector("#cancel-directory-browser"),
  selectDirectory: document.querySelector("#select-directory"),
  directoryRoots: document.querySelector("#directory-roots"),
  directoryUp: document.querySelector("#directory-up"),
  directoryAddressForm: document.querySelector("#directory-address-form"),
  directoryAddress: document.querySelector("#directory-address"),
  directoryEntries: document.querySelector("#directory-entries"),
  directoryBrowserMessage: document.querySelector("#directory-browser-message"),
  toast: document.querySelector("#toast"),
};

const state = {
  groups: [],
  remoteEndpoints: [],
  currentId: null,
  isNew: false,
  dirty: false,
  previewCurrent: false,
  previewHasDeletions: false,
  revision: 0,
  historyPage: 1,
  historyPageSize: 10,
  defaultMonitorInterval: 10,
  previewTimeoutSeconds: 120,
  progressSource: null,
  progressInitialized: false,
  progressRunId: null,
  progressVersion: -1,
  progressHideTimer: null,
  storageLoading: false,
  toastTimer: null,
  directoryTargetInput: null,
  directoryCurrentPath: null,
  directoryParentPath: null,
  directoryRootView: false,
  directoryLoading: false,
};

function selectedMode() {
  return document.querySelector('input[name="mode"]:checked').value;
}

function selectMode(mode) {
  const input = document.querySelector(`input[name="mode"][value="${mode}"]`);
  if (input) input.checked = true;
}

async function api(path, options = {}) {
  const request = { ...options, headers: { ...(options.headers || {}) } };
  if (request.body !== undefined && typeof request.body !== "string") {
    request.headers["Content-Type"] = "application/json";
    request.body = JSON.stringify(request.body);
  }
  const response = await fetch(path, request);
  if (response.status === 401) {
    window.LocalSyncAuth.requireLogin();
    throw new Error("Your session expired. Please sign in again.");
  }
  if (response.status === 204) return null;
  let data;
  try {
    data = await response.json();
  } catch {
    throw new Error(`The server returned an invalid response (${response.status}).`);
  }
  if (!response.ok) {
    const detail = Array.isArray(data.detail)
      ? data.detail.map(item => item.msg.replace(/^Value error, /, "")).join("; ")
      : data.detail;
    throw new Error(detail || `Request failed (${response.status}).`);
  }
  return data;
}

function showToast(message, isError = false) {
  clearTimeout(state.toastTimer);
  elements.toast.textContent = message;
  elements.toast.classList.toggle("error", isError);
  elements.toast.classList.remove("hidden");
  state.toastTimer = setTimeout(() => elements.toast.classList.add("hidden"), 4200);
}

function disconnectGroupProgress() {
  if (state.progressSource) state.progressSource.close();
  state.progressSource = null;
  state.progressInitialized = false;
  state.progressRunId = null;
  state.progressVersion = -1;
  clearTimeout(state.progressHideTimer);
  elements.liveProgress.classList.add("hidden");
}

function progressActionLabel(action) {
  return {
    copy: "Copying",
    mkdir: "Creating folder",
    delete_file: "Removing file",
    delete_dir: "Removing folder",
  }[action] || "Processing";
}

const HEALTH_LABELS = {
  ok: "Protected",
  running: "Running now",
  retrying: "Did not finish, trying again soon",
  failing: "Failed, needs attention",
  incomplete: "Incomplete, needs attention",
  warning: "Completed with warnings",
  overdue: "Overdue",
  new: "No run yet",
};
const STATUS_LABELS = {
  running: "Running",
  success: "Completed",
  warning: "Completed with warnings",
  partial: "Incomplete",
  failed: "Failed",
  cancelled: "Stopped",
  interrupted: "Interrupted",
};

function relativeTime(timestamp) {
  if (!timestamp) return "Never";
  const seconds = Math.max(0, Date.now() / 1000 - timestamp);
  if (seconds < 90) return "Just now";
  if (seconds < 5400) return `${Math.round(seconds / 60)} min ago`;
  if (seconds < 129600) return `${Math.round(seconds / 3600)} h ago`;
  return `${Math.round(seconds / 86400)} days ago`;
}

function shortMoment(timestamp) {
  if (!timestamp) return "Not scheduled";
  const moment = new Date(timestamp * 1000);
  const time = moment.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  if (moment.toDateString() === new Date().toDateString()) return `Today, ${time}`;
  return `${moment.toLocaleDateString([], { weekday: "short", day: "numeric", month: "short" })}, ${time}`;
}

function formatDuration(seconds) {
  if (seconds === null || seconds === undefined) return "";
  const total = Math.max(0, Math.round(seconds));
  if (total < 60) return `${total} s`;
  const minutes = Math.floor(total / 60);
  if (minutes < 60) return `${minutes} min ${total % 60} s`;
  return `${Math.floor(minutes / 60)} h ${minutes % 60} min`;
}

function healthDetail(group) {
  if (group.health === "running") return "Progress is shown below.";
  if (group.health === "retrying") return `Next attempt: ${shortMoment(group.retry_at)}. ${group.last_run?.message || ""}`;
  if (["failing", "incomplete", "warning"].includes(group.health)) {
    return group.last_run?.message || "Open the latest run below for details.";
  }
  if (group.health === "overdue") return "There has been no successful run for longer than the schedule allows.";
  if (group.health === "new") return group.monitoring_enabled ? "The first scheduled run is still ahead." : "Preview the group or start the first run.";
  return group.monitoring_enabled
    ? "Automatic runs are active."
    : "Automatic runs are off. Turn on monitoring below to keep this backup current.";
}

function renderGroupStatus() {
  const group = state.groups.find(item => item.id === state.currentId);
  elements.groupStatus.classList.toggle("hidden", state.isNew || !group);
  if (state.isNew || !group) return;
  elements.groupStatus.className = `group-status ${group.health}`;
  elements.groupStatusDot.className = `health-dot ${group.health}`;
  elements.groupStatusTitle.textContent = HEALTH_LABELS[group.health] || group.health;
  elements.groupStatusDetail.textContent = healthDetail(group);
  elements.groupStatusLast.textContent = relativeTime(group.last_success_at);
  elements.groupStatusLast.title = group.last_success_at ? new Date(group.last_success_at * 1000).toLocaleString() : "";
  elements.groupStatusNext.textContent = shortMoment(group.monitoring_enabled ? group.retry_at || group.next_run_at : null);
  elements.runNow.disabled = state.dirty || group.health === "running";
  elements.runNow.title = state.dirty ? "Save the group first." : "Run with the saved settings, without a preview";
}

async function runNow() {
  if (!state.currentId || state.dirty) return;
  elements.runNow.disabled = true;
  try {
    await api(`/api/groups/${state.currentId}/run`, { method: "POST" });
    showToast("The run was started.");
    setTimeout(refreshGroups, 700);
  } catch (error) {
    showToast(error.message, true);
    renderGroupStatus();
  }
}

async function stopRun() {
  if (!state.currentId) return;
  if (!window.confirm("Stop this run? Finished files stay, the file being copied keeps its previous version.")) return;
  elements.stopRun.disabled = true;
  try {
    await api(`/api/groups/${state.currentId}/cancel`, { method: "POST" });
  } catch (error) {
    showToast(error.message, true);
  }
}

function describeSpeed(progress) {
  if (!progress.bytes_total) return "";
  const parts = [`${formatBytes(progress.bytes_done)} of ${formatBytes(progress.bytes_total)}`];
  if (progress.bytes_per_second) parts.push(`${formatBytes(progress.bytes_per_second)}/s`);
  if (progress.seconds_left) parts.push(`about ${formatDuration(progress.seconds_left)} left`);
  return parts.join(" · ");
}

function renderLiveProgress(progress) {
  if (progress.version === state.progressVersion) return;
  state.progressVersion = progress.version;

  if (!state.progressInitialized) {
    state.progressInitialized = true;
    state.progressRunId = progress.run_id;
    if (!progress.active) {
      elements.liveProgress.classList.add("hidden");
      return;
    }
  }

  const isNewRun = progress.run_id && progress.run_id !== state.progressRunId;
  if (isNewRun) {
    state.progressRunId = progress.run_id;
    loadHistory(1);
  }

  clearTimeout(state.progressHideTimer);
  elements.liveProgress.classList.remove("hidden", "failed");
  elements.stopRun.classList.toggle("hidden", !progress.active);
  elements.stopRun.disabled = Boolean(progress.stopping);
  elements.liveProgressSpeed.textContent = progress.active ? describeSpeed(progress) : "";
  const automatic = progress.trigger_type === "monitor";

  if (progress.active) {
    const scanning = progress.status === "scanning" || !progress.total;
    elements.liveProgressTitle.textContent = scanning
      ? `${automatic ? "Automatic" : "Manual"} sync is scanning`
      : `${automatic ? "Automatic" : "Manual"} sync in progress`;
    const waiting = progress.message?.startsWith("Waiting for");
    elements.liveProgressStatus.textContent = scanning ? "Scanning" : waiting ? "Waiting" : `${progress.percent}%`;
    elements.liveProgressBar.classList.toggle("indeterminate", scanning);
    elements.liveProgressBar.style.width = scanning ? "35%" : `${progress.percent}%`;
    elements.liveProgressCount.textContent = scanning
      ? "Preparing and comparing the file list..."
      : `${progress.current} of ${progress.total} planned operations`;
    const operation = progress.current_operation;
    if (progress.stopping) {
      elements.liveProgressOperation.textContent = "Stopping safely...";
    } else if (operation && (!progress.message || progress.message === operation.reason)) {
      elements.liveProgressOperation.textContent = `${progressActionLabel(operation.action)}: ${operation.relative_path}`;
      elements.liveProgressOperation.title = operation.destination || operation.source || "";
    } else {
      elements.liveProgressOperation.textContent = progress.message || "";
      elements.liveProgressOperation.title = "";
    }
    return;
  }

  elements.liveProgressBar.classList.remove("indeterminate");
  const unsuccessful = ["failed", "partial", "cancelled", "interrupted"].includes(progress.status);
  elements.liveProgressBar.style.width = unsuccessful ? `${progress.percent}%` : "100%";
  if (unsuccessful) {
    elements.liveProgress.classList.toggle("failed", progress.status !== "cancelled");
    elements.liveProgressTitle.textContent = {
      failed: "Synchronization failed",
      partial: "Some files could not be copied",
      cancelled: "The run was stopped",
      interrupted: "The run was interrupted",
    }[progress.status];
    elements.liveProgressStatus.textContent = STATUS_LABELS[progress.status];
    elements.liveProgressCount.textContent = progress.message || "The run could not be completed.";
  } else if (progress.status === "no_change") {
    elements.liveProgressTitle.textContent = "Folders are already synchronized";
    elements.liveProgressStatus.textContent = "No changes";
    elements.liveProgressCount.textContent = "Nothing needed to be added, updated, or removed.";
  } else {
    elements.liveProgressTitle.textContent = progress.status === "warning"
      ? "Synchronization completed with warnings"
      : "Synchronization completed";
    elements.liveProgressStatus.textContent = progress.status === "warning" ? "Warning" : "Completed";
    elements.liveProgressCount.textContent = progress.message || "All planned operations completed.";
  }
  elements.liveProgressOperation.textContent = "";
  loadHistory(1);
  refreshGroups();
  state.progressHideTimer = setTimeout(
    () => elements.liveProgress.classList.add("hidden"),
    unsuccessful ? 15000 : 4000,
  );
}

function connectGroupProgress(groupId) {
  disconnectGroupProgress();
  state.progressSource = new EventSource(`/api/groups/${groupId}/events`);
  state.progressSource.addEventListener("progress", event => {
    try {
      renderLiveProgress(JSON.parse(event.data));
    } catch {
      // Ignore a malformed event and allow the next state update to recover.
    }
  });
}

function setLoading(button, loading) {
  button.classList.toggle("loading", loading);
  button.disabled = loading;
}

function showWelcome() {
  disconnectGroupProgress();
  state.currentId = null;
  state.isNew = false;
  elements.welcome.classList.remove("hidden");
  elements.form.classList.add("hidden");
  renderGroupList();
}

function groupSubtitle(group) {
  const arrow = { a_to_b: "A → B", b_to_a: "B → A", two_way: "A ↔ B" }[group.mode];
  const status = ["ok", "warning"].includes(group.health)
    ? relativeTime(group.last_success_at)
    : (HEALTH_LABELS[group.health] || "").split(",")[0];
  return `${arrow} · ${status}`;
}

function renderGroupList() {
  elements.groupList.replaceChildren();
  elements.noGroups.classList.toggle("hidden", state.groups.length !== 0);
  state.groups.forEach(group => {
    const button = document.createElement("button");
    button.type = "button";
    button.className = `group-item${group.id === state.currentId ? " active" : ""}`;
    const avatar = document.createElement("span");
    avatar.className = "group-avatar";
    avatar.textContent = group.name.slice(0, 2);
    const text = document.createElement("span");
    const name = document.createElement("strong");
    name.textContent = group.name;
    const subtitle = document.createElement("small");
    subtitle.textContent = groupSubtitle(group);
    text.append(name, subtitle);
    const monitor = document.createElement("i");
    monitor.className = `health-dot ${group.health}${group.monitoring_enabled ? "" : " manual"}`;
    monitor.title = `${HEALTH_LABELS[group.health]} · ${group.monitoring_enabled ? "Monitoring enabled" : "Monitoring disabled"}`;
    button.append(avatar, text, monitor);
    button.addEventListener("click", () => selectGroup(group.id));
    elements.groupList.append(button);
  });
}

function setDirectoryBrowserLoading(loading) {
  state.directoryLoading = loading;
  elements.directoryBrowser.classList.toggle("loading", loading);
  elements.directoryRoots.disabled = loading || state.directoryRootView;
  elements.directoryUp.disabled = loading || !state.directoryParentPath;
  elements.selectDirectory.disabled = loading || !state.directoryCurrentPath;
}

function renderDirectoryBrowser(result) {
  state.directoryCurrentPath = result.current_path;
  state.directoryParentPath = result.parent_path;
  state.directoryRootView = Boolean(result.root_view);
  elements.directoryAddress.value = result.current_path || "";
  elements.directoryUp.disabled = !result.parent_path;
  elements.directoryRoots.disabled = Boolean(result.root_view);
  elements.selectDirectory.disabled = !result.current_path;
  elements.directoryEntries.replaceChildren();

  result.entries.forEach(entry => {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "directory-entry";
    const icon = document.createElement("span");
    icon.className = "directory-entry-icon";
    icon.textContent = "DIR";
    const label = document.createElement("span");
    const name = document.createElement("strong");
    name.textContent = entry.name;
    const path = document.createElement("small");
    path.textContent = entry.path;
    label.append(name, path);
    button.append(icon, label);
    button.addEventListener("click", async () => {
      try {
        await loadDirectory(entry.path);
      } catch {
        // The directory browser displays the actionable error.
      }
    });
    elements.directoryEntries.append(button);
  });

  if (!result.entries.length) {
    const empty = document.createElement("p");
    empty.className = "directory-empty";
    empty.textContent = "This directory has no subfolders.";
    elements.directoryEntries.append(empty);
  }
  elements.directoryBrowserMessage.classList.remove("error");
  elements.directoryBrowserMessage.textContent = result.truncated
    ? "Only the first 1,000 subfolders are displayed. Enter a more specific path above."
    : result.root_view
      ? "Choose a server drive or enter an absolute path."
      : `${result.entries.length} subfolder${result.entries.length === 1 ? "" : "s"}`;
}

async function loadDirectory(path) {
  if (state.directoryLoading) return;
  setDirectoryBrowserLoading(true);
  try {
    const result = await api("/api/browse-directories", {
      method: "POST",
      body: { path: path || null },
    });
    renderDirectoryBrowser(result);
  } catch (error) {
    elements.directoryBrowserMessage.textContent = error.message;
    elements.directoryBrowserMessage.classList.add("error");
    throw error;
  } finally {
    setDirectoryBrowserLoading(false);
  }
}

async function openDirectoryBrowser(input) {
  state.directoryTargetInput = input;
  elements.directoryBrowser.showModal();
  const initialPath = input.value.trim() || null;
  try {
    await loadDirectory(initialPath);
  } catch (error) {
    if (initialPath) {
      try {
        await loadDirectory(null);
        elements.directoryBrowserMessage.textContent = `${error.message} Showing server roots instead.`;
        elements.directoryBrowserMessage.classList.add("error");
      } catch {
        // The original server error is already visible in the dialog.
      }
    }
  }
  elements.directoryAddress.focus();
}

function closeDirectoryBrowser() {
  elements.directoryBrowser.close();
  state.directoryTargetInput = null;
}

function createPathRow(side, value = "") {
  const row = document.createElement("div");
  row.className = "path-row";
  const input = document.createElement("input");
  input.type = "text";
  input.value = value;
  input.spellcheck = false;
  input.autocomplete = "off";
  input.placeholder = side === "A" ? "C:\\Data\\Source" : "D:\\Backups\\Destination";
  input.dataset.side = side;
  const browse = document.createElement("button");
  browse.type = "button";
  browse.className = "browse-path";
  browse.textContent = "Browse…";
  browse.title = "Browse folders on the LocalSync server";
  browse.addEventListener("click", () => openDirectoryBrowser(input));
  const remove = document.createElement("button");
  remove.type = "button";
  remove.className = "remove-path";
  remove.textContent = "×";
  remove.title = "Remove path";
  remove.addEventListener("click", () => {
    const container = side === "A" ? elements.pathsA : elements.pathsB;
    if (container.children.length === 1) {
      showToast("Each side needs at least one path.", true);
      return;
    }
    row.remove();
    updateModeUI();
    markDirty();
  });
  row.append(input, browse, remove);
  return row;
}

function parseSftpValue(value) {
  const match = /^sftp:\/\/(\d+)(\/.*)$/.exec(value || "");
  return match ? { endpointId: Number(match[1]), path: match[2] } : null;
}

function createSftpPathRow(value = "") {
  const parsed = parseSftpValue(value);
  const row = document.createElement("div");
  row.className = "path-row remote-path-row";
  row.dataset.transport = "sftp";

  const endpoint = document.createElement("select");
  endpoint.className = "remote-endpoint-select";
  endpoint.setAttribute("aria-label", "SFTP connection profile");
  state.remoteEndpoints.forEach(item => {
    const option = document.createElement("option");
    option.value = String(item.id);
    option.textContent = `${item.name} · ${item.username}@${item.host}`;
    endpoint.append(option);
  });
  if (parsed) endpoint.value = String(parsed.endpointId);

  const input = document.createElement("input");
  input.type = "text";
  input.value = parsed?.path || "/backups";
  input.placeholder = "/absolute/remote/path";
  input.spellcheck = false;
  input.autocomplete = "off";
  input.dataset.side = "B";

  const badge = document.createElement("span");
  badge.className = "remote-path-badge";
  badge.textContent = "SFTP";
  badge.title = "Encrypted SFTP profile with pinned host key";

  const remove = document.createElement("button");
  remove.type = "button";
  remove.className = "remove-path";
  remove.textContent = "×";
  remove.title = "Remove SFTP destination";
  remove.addEventListener("click", () => {
    if (elements.pathsB.children.length === 1) {
      showToast("Each side needs at least one path.", true);
      return;
    }
    row.remove();
    updateModeUI();
    markDirty();
  });
  row.append(endpoint, input, badge, remove);
  return row;
}

function renderPaths(side, values) {
  const container = side === "A" ? elements.pathsA : elements.pathsB;
  container.replaceChildren(...values.map(value =>
    side === "B" && parseSftpValue(value) ? createSftpPathRow(value) : createPathRow(side, value)
  ));
}

function pathValues(side) {
  const container = side === "A" ? elements.pathsA : elements.pathsB;
  return [...container.children].map(row => {
    const input = row.querySelector("input");
    if (row.dataset.transport !== "sftp") return input.value.trim();
    const endpointId = row.querySelector("select").value;
    const remotePath = input.value.trim();
    return `sftp://${endpointId}${remotePath.startsWith("/") ? remotePath : `/${remotePath}`}`;
  });
}

function updateModeUI() {
  const mode = selectedMode();
  const twoWay = mode === "two_way";
  elements.mirrorOption.classList.toggle("hidden", twoWay);
  elements.conflictOption.classList.toggle("hidden", !twoWay);
  if (twoWay) elements.deleteExtras.checked = false;

  if (mode === "a_to_b") {
    elements.aRole.textContent = "Single source";
    elements.bRole.textContent = "One or more destinations";
    elements.flowSymbol.textContent = "→";
    elements.pathRule.textContent = "A → B uses exactly one A source and supports multiple B destinations.";
  } else if (mode === "b_to_a") {
    elements.aRole.textContent = "One or more destinations";
    elements.bRole.textContent = "Single source";
    elements.flowSymbol.textContent = "←";
    elements.pathRule.textContent = "B → A uses exactly one B source and supports multiple A destinations.";
  } else {
    elements.aRole.textContent = "One or more synchronized paths";
    elements.bRole.textContent = "One or more synchronized paths";
    elements.flowSymbol.textContent = "↔";
    elements.pathRule.textContent = "Two-way mode converges every A and B path without propagating deletions.";
  }
  elements.addPathA.disabled = mode === "a_to_b" && elements.pathsA.children.length >= 1;
  elements.addPathB.disabled = mode === "b_to_a" && elements.pathsB.children.length >= 1;
  elements.addSftpB.classList.toggle("hidden", mode === "two_way");
  elements.addSftpB.textContent = mode === "b_to_a"
    ? "＋ Use SFTP as B source"
    : "＋ Add SFTP destination";
  elements.addSftpB.disabled = mode === "b_to_a" && Boolean(
    elements.pathsB.querySelector('[data-transport="sftp"]')
  );
  updateMonitorUI();
}

function updateMonitorUI() {
  const enabled = elements.monitoringEnabled.checked;
  const calendarSchedule = elements.monitorScheduleType.value === "calendar";
  elements.monitorSettings.classList.toggle("disabled", !enabled);
  elements.intervalSchedule.classList.toggle("hidden", calendarSchedule);
  elements.calendarSchedule.classList.toggle("hidden", !calendarSchedule);
  elements.durationRow.classList.toggle("hidden", elements.monitorPermanent.checked);
  const automaticDeletes = enabled && selectedMode() !== "two_way" && elements.deleteExtras.checked;
  elements.monitorDeleteConfirm.classList.toggle("hidden", !automaticDeletes);
  if (!automaticDeletes) elements.monitorConfirmDeletions.checked = false;
}

function updateSavedIndicator(group = null) {
  if (state.dirty || state.isNew) {
    elements.savedIndicator.classList.add("hidden");
    return;
  }
  const current = group || state.groups.find(item => item.id === state.currentId);
  elements.savedIndicator.textContent = current?.monitoring_enabled ? "Saved · Monitoring" : "Saved";
  elements.savedIndicator.classList.remove("hidden");
}

function markDirty() {
  state.revision += 1;
  state.dirty = true;
  state.previewCurrent = false;
  state.previewHasDeletions = false;
  elements.preview.disabled = true;
  elements.sync.disabled = true;
  elements.deletionConfirmation.classList.add("hidden");
  elements.confirmDeletions.checked = false;
  updateSavedIndicator();
  renderGroupStatus();
}

function blankGroup() {
  return {
    name: "Untitled sync group",
    paths_a: [""],
    paths_b: [""],
    mode: "a_to_b",
    delete_extras: false,
    conflict_policy: "newer",
    exclusions: [],
    monitoring_enabled: false,
    monitor_schedule_type: "interval",
    monitor_weekdays: [0, 1, 2, 3, 4, 5, 6],
    monitor_time: "02:00",
    monitor_interval_seconds: state.defaultMonitorInterval,
    monitor_permanent: true,
    monitor_duration_minutes: 60,
    monitor_confirm_deletions: false,
    catch_up_missed: false,
    snapshot_mode: "auto",
    verify_copies: false,
    versions_to_keep: 0,
  };
}

function populateForm(group, isNew = false) {
  state.revision += 1;
  state.currentId = isNew ? null : group.id;
  state.isNew = isNew;
  state.dirty = isNew;
  state.previewCurrent = false;
  state.previewHasDeletions = false;
  state.historyPage = 1;
  elements.welcome.classList.add("hidden");
  elements.form.classList.remove("hidden");
  elements.groupName.value = group.name;
  renderPaths("A", group.paths_a);
  renderPaths("B", group.paths_b);
  selectMode(group.mode);
  elements.deleteExtras.checked = group.delete_extras;
  elements.conflictPolicy.value = group.conflict_policy;
  elements.exclusions.value = group.exclusions.join("\n");
  elements.snapshotMode.value = group.snapshot_mode;
  elements.versionsToKeep.value = group.versions_to_keep;
  elements.verifyCopies.checked = group.verify_copies;
  elements.catchUpMissed.checked = group.catch_up_missed;
  elements.monitoringEnabled.checked = group.monitoring_enabled;
  elements.monitorScheduleType.value = group.monitor_schedule_type || "interval";
  elements.monitorTime.value = group.monitor_time || "02:00";
  const monitorWeekdays = new Set(group.monitor_weekdays || [0, 1, 2, 3, 4, 5, 6]);
  elements.monitorWeekdays.forEach(input => { input.checked = monitorWeekdays.has(Number(input.value)); });
  elements.monitorInterval.value = group.monitor_interval_seconds;
  elements.monitorPermanent.checked = group.monitor_permanent;
  elements.monitorDuration.value = group.monitor_duration_minutes;
  elements.monitorConfirmDeletions.checked = group.monitor_confirm_deletions;
  elements.deleteGroup.classList.toggle("hidden", isNew);
  elements.saveGroup.textContent = isNew ? "Create group" : "Save changes";
  elements.preview.disabled = isNew;
  elements.sync.disabled = true;
  elements.formMessage.textContent = isNew ? "Save the group before previewing or synchronizing." : "";
  elements.resultPanel.classList.add("hidden");
  elements.historyPanel.classList.toggle("hidden", isNew);
  updateModeUI();
  updateMonitorUI();
  updateSavedIndicator(group);
  renderGroupStatus();
  renderGroupList();
  if (!isNew) loadHistory(1);
  if (isNew) disconnectGroupProgress();
  else connectGroupProgress(group.id);
  setTimeout(() => elements.groupName.select(), 0);
}

function newGroup() {
  if (state.dirty && !window.confirm("Discard the current unsaved changes and create a new group?")) return;
  populateForm(blankGroup(), true);
}

async function selectGroup(groupId) {
  if (state.dirty && !state.isNew) {
    const discard = window.confirm("This group has unsaved changes. Discard them?");
    if (!discard) return;
  }
  try {
    const group = await api(`/api/groups/${groupId}`);
    populateForm(group, false);
  } catch (error) {
    showToast(error.message, true);
  }
}

function collectPayload() {
  return {
    name: elements.groupName.value.trim(),
    paths_a: pathValues("A"),
    paths_b: pathValues("B"),
    mode: selectedMode(),
    delete_extras: selectedMode() !== "two_way" && elements.deleteExtras.checked,
    conflict_policy: elements.conflictPolicy.value,
    exclusions: elements.exclusions.value.split(/\r?\n/).map(value => value.trim()).filter(Boolean),
    monitoring_enabled: elements.monitoringEnabled.checked,
    monitor_schedule_type: elements.monitorScheduleType.value,
    monitor_weekdays: elements.monitorWeekdays.filter(input => input.checked).map(input => Number(input.value)),
    monitor_time: elements.monitorTime.value,
    monitor_interval_seconds: Number(elements.monitorInterval.value),
    monitor_permanent: elements.monitorPermanent.checked,
    monitor_duration_minutes: Number(elements.monitorDuration.value),
    monitor_confirm_deletions: elements.monitorConfirmDeletions.checked,
    catch_up_missed: elements.catchUpMissed.checked,
    snapshot_mode: elements.snapshotMode.value,
    verify_copies: elements.verifyCopies.checked,
    versions_to_keep: Number(elements.versionsToKeep.value),
  };
}

async function refreshGroups() {
  state.groups = await api("/api/groups");
  renderGroupList();
  if (state.currentId && !state.groups.some(group => group.id === state.currentId)) showWelcome();
  if (!state.dirty && state.currentId) updateSavedIndicator();
  renderGroupStatus();
}

async function saveGroup(event) {
  event.preventDefault();
  elements.formMessage.textContent = "";
  setLoading(elements.saveGroup, true);
  try {
    const path = state.isNew ? "/api/groups" : `/api/groups/${state.currentId}`;
    const method = state.isNew ? "POST" : "PUT";
    const group = await api(path, { method, body: collectPayload() });
    state.currentId = group.id;
    state.isNew = false;
    state.dirty = false;
    await refreshGroups();
    populateForm(group, false);
    loadStorageDashboard(true);
    showToast("Group saved locally.");
  } catch (error) {
    elements.formMessage.textContent = error.message;
    showToast(error.message, true);
  } finally {
    elements.saveGroup.classList.remove("loading");
    elements.saveGroup.disabled = false;
  }
}

async function deleteCurrentGroup() {
  if (!state.currentId) return;
  const group = state.groups.find(item => item.id === state.currentId);
  if (!window.confirm(`Delete the group “${group?.name || "this group"}” and its run history? No synchronized files will be deleted.`)) return;
  try {
    await api(`/api/groups/${state.currentId}`, { method: "DELETE" });
    state.currentId = null;
    await refreshGroups();
    loadStorageDashboard(true);
    if (state.groups.length) await selectGroup(state.groups[0].id);
    else showWelcome();
    showToast("Group and its saved history were deleted.");
  } catch (error) {
    showToast(error.message, true);
  }
}

function formatBytes(bytes) {
  if (!bytes) return "0 B";
  const units = ["B", "KB", "MB", "GB", "TB"];
  const index = Math.min(Math.floor(Math.log(bytes) / Math.log(1024)), units.length - 1);
  const value = bytes / (1024 ** index);
  return `${value >= 10 || index === 0 ? value.toFixed(0) : value.toFixed(1)} ${units[index]}`;
}

function formatPowerOnHours(hours) {
  if (hours === null || hours === undefined) return "Not reported";
  if (hours < 48) return `${hours} h`;
  const days = hours / 24;
  if (days < 730) return `${Math.round(days)} d`;
  return `${(days / 365).toFixed(1)} y`;
}

function formatCount(value) {
  return value === null || value === undefined ? "Not reported" : new Intl.NumberFormat().format(value);
}

function storageDeviceTone(device) {
  if (!device.available) return "unavailable";
  if (["healthy", "warning", "critical"].includes(device.alert_level)) return device.alert_level;
  const hardwareTone = storageHardwareTone(device);
  if (hardwareTone !== "healthy") return hardwareTone;
  if (device.percent_used >= 90) return "warning";
  return "healthy";
}

function storageErrorCount(item) {
  if (item.disk_errors_total !== null && item.disk_errors_total !== undefined) {
    return item.disk_errors_total;
  }
  if (item.read_errors_total === null && item.write_errors_total === null) return null;
  return (item.read_errors_total || 0) + (item.write_errors_total || 0);
}

function storageHardwareTone(item) {
  if (["healthy", "warning", "critical"].includes(item.alert_level)) return item.alert_level;
  const health = String(item.health_status || "unknown").toLowerCase();
  const errors = storageErrorCount(item) || 0;
  if (["unhealthy", "critical", "failed", "warning"].includes(health) || errors > 0 || (item.temperature_c !== null && item.temperature_c >= 65)) return "critical";
  if ((health !== "healthy" && health !== "unknown") || (item.temperature_c !== null && item.temperature_c >= 55) || (item.wear_percent !== null && item.wear_percent >= 80)) return "warning";
  return "healthy";
}

function hasStorageAlert(item, code) {
  return (item.alerts || []).some(alert => alert.code === code);
}

function createStorageAlertList(alerts) {
  const list = document.createElement("div");
  list.className = "storage-alert-list";
  (alerts || []).forEach(alert => {
    const item = document.createElement("div");
    item.className = `storage-alert-item ${alert.severity}`;
    const severity = document.createElement("b");
    severity.textContent = alert.severity;
    const message = document.createElement("span");
    message.textContent = alert.message;
    item.append(severity, message);
    list.append(item);
  });
  return list;
}

function createStorageMetric(value, label, hot = false) {
  const metric = document.createElement("div");
  metric.className = `storage-metric${hot ? " hot" : ""}`;
  const number = document.createElement("strong");
  number.textContent = value;
  const caption = document.createElement("span");
  caption.textContent = label;
  metric.append(number, caption);
  return metric;
}

function createPhysicalDiskCard(member, index) {
  const tone = storageHardwareTone(member);
  const card = document.createElement("div");
  card.className = `storage-member ${tone}`;

  const heading = document.createElement("div");
  heading.className = "storage-member-heading";
  const identity = document.createElement("div");
  const position = document.createElement("span");
  position.textContent = member.device_id !== null && member.device_id !== undefined
    ? `Windows disk ${member.device_id}`
    : `Physical disk ${index + 1}`;
  const name = document.createElement("strong");
  name.textContent = member.name;
  identity.append(position, name);
  const health = document.createElement("b");
  health.textContent = tone === "healthy" ? member.health_status : tone;
  heading.append(identity, health);

  const serial = document.createElement("div");
  serial.className = "storage-member-serial";
  serial.textContent = `Serial: ${member.serial || "Not reported"}`;
  serial.title = member.physical_location || serial.textContent;

  const facts = document.createElement("div");
  facts.className = "storage-member-facts";
  [
    member.media_type,
    member.bus_type,
    member.size_bytes === null ? null : formatBytes(member.size_bytes),
    member.usage && member.usage !== "Unknown" ? member.usage : null,
  ].filter(Boolean).forEach(value => {
    const fact = document.createElement("span");
    fact.textContent = value;
    facts.append(fact);
  });

  const metrics = document.createElement("div");
  metrics.className = "storage-member-metrics";
  const memberErrorCount = storageErrorCount(member);
  const errors = memberErrorCount === null ? "Not reported" : String(memberErrorCount);
  metrics.append(
    createStorageMetric(member.temperature_c === null ? "Not reported" : `${member.temperature_c} °C`, "Temperature", hasStorageAlert(member, "temperature")),
    createStorageMetric(formatPowerOnHours(member.power_on_hours), "Power-on time"),
    createStorageMetric(formatCount(member.power_cycle_count), "Power cycles"),
    createStorageMetric(errors, "Disk errors", errors !== "Not reported" && errors !== "0"),
  );

  const footer = document.createElement("small");
  const smartSource = member.smart_source
    ? `SMART: ${member.smart_source}${member.smart_updated_at ? ` (${member.smart_updated_at})` : ""}`
    : null;
  footer.textContent = [member.operational_status, member.firmware_version ? `Firmware ${member.firmware_version}` : null, smartSource].filter(Boolean).join(" · ");
  card.append(heading, serial, facts, metrics);
  if (member.alerts?.length) card.append(createStorageAlertList(member.alerts));
  card.append(footer);
  return card;
}

function createStorageDeviceCard(device) {
  const tone = storageDeviceTone(device);
  const card = document.createElement("article");
  card.className = `storage-device-card ${tone}${device.is_redundant ? " redundant" : ""}`;

  const heading = document.createElement("div");
  heading.className = "storage-device-heading";
  const icon = document.createElement("span");
  icon.className = "storage-device-icon";
  icon.textContent = device.storage_layout === "Mirror" ? "MIR" : device.is_redundant ? "RAID" : ({ SSD: "SSD", HDD: "HDD", Network: "NET" }[device.media_type] || "DISK");
  const title = document.createElement("div");
  title.className = "storage-device-title";
  const name = document.createElement("strong");
  name.textContent = device.name || device.roots.join(", ");
  name.title = device.serial ? `${device.name || "Disk"} · Serial ${device.serial}` : name.textContent;
  const metadata = document.createElement("small");
  metadata.textContent = [
    device.roots.join(" + "),
    device.storage_layout,
    device.physical_disk_count ? `${device.physical_disk_count} physical disk${device.physical_disk_count === 1 ? "" : "s"}` : null,
    device.is_redundant && device.raw_capacity_bytes ? `${formatBytes(device.raw_capacity_bytes)} raw` : null,
    device.bus_type,
    device.media_type,
    device.smart_source ? `SMART: ${device.smart_source}` : null,
  ].filter(Boolean).join(" · ");
  title.append(name, metadata);
  const health = document.createElement("span");
  health.className = "storage-health";
  health.textContent = !device.available ? "Unavailable" : tone !== "healthy" ? tone : device.health_status === "Unknown" ? "Capacity only" : device.health_status;
  heading.append(icon, title, health);

  const capacity = document.createElement("div");
  capacity.className = "storage-capacity";
  const capacityText = document.createElement("div");
  capacityText.className = "storage-capacity-text";
  const capacityUsed = document.createElement("strong");
  capacityUsed.textContent = device.available ? `${formatBytes(device.used_bytes)} used` : "Capacity unavailable";
  const capacityFree = document.createElement("span");
  capacityFree.textContent = device.available ? `${formatBytes(device.free_bytes)} free of ${formatBytes(device.total_bytes)}${device.is_redundant ? " usable" : ""}` : "Check drive connection and permissions";
  capacityText.append(capacityUsed, capacityFree);
  const capacityBar = document.createElement("div");
  capacityBar.className = "storage-capacity-bar";
  const capacityFill = document.createElement("i");
  capacityFill.style.width = `${Math.min(100, Math.max(0, device.percent_used))}%`;
  capacityBar.append(capacityFill);
  capacity.append(capacityText, capacityBar);

  const metrics = document.createElement("div");
  metrics.className = "storage-metrics";
  const temperature = device.temperature_c === null ? "Not reported" : `${device.temperature_c} °C`;
  const wear = device.wear_percent === null ? "Not reported" : `${device.wear_percent}% used`;
  const reportedErrorCount = storageErrorCount(device);
  const errorCount = reportedErrorCount === null ? "Not reported" : String(reportedErrorCount);
  metrics.append(
    createStorageMetric(temperature, device.is_redundant ? "Hottest disk" : "Temperature", hasStorageAlert(device, "temperature")),
    createStorageMetric(wear, device.is_redundant ? "Highest wear" : "SSD wear", hasStorageAlert(device, "wear")),
    createStorageMetric(formatPowerOnHours(device.power_on_hours), device.is_redundant ? "Longest runtime" : "Power-on time"),
    createStorageMetric(formatCount(device.power_cycle_count), device.is_redundant ? "Highest cycles" : "Power cycles"),
    createStorageMetric(errorCount, device.is_redundant ? "Member errors" : "Disk errors", errorCount !== "Not reported" && errorCount !== "0"),
  );

  const members = document.createElement("section");
  members.className = "storage-members";
  if (device.is_redundant || device.physical_disks.length > 1) {
    const memberHeading = document.createElement("div");
    memberHeading.className = "storage-members-heading";
    const memberTitle = document.createElement("strong");
    memberTitle.textContent = device.storage_layout === "Mirror" ? "Physical mirror members" : "Physical disk members";
    const memberDescription = document.createElement("span");
    memberDescription.textContent = device.physical_disks.length
      ? [
          device.storage_layout || "Multi-disk volume",
          `${device.physical_disks.length} detected`,
          device.raw_capacity_bytes ? `${formatBytes(device.raw_capacity_bytes)} raw` : null,
          device.usable_capacity_bytes ? `${formatBytes(device.usable_capacity_bytes)} usable` : null,
        ].filter(Boolean).join(" · ")
      : "Windows did not expose the individual member disks.";
    memberHeading.append(memberTitle, memberDescription);
    const memberGrid = document.createElement("div");
    memberGrid.className = "storage-member-grid";
    memberGrid.append(...device.physical_disks.map(createPhysicalDiskCard));
    members.append(memberHeading, memberGrid);
  }

  const volumes = document.createElement("div");
  volumes.className = "storage-volume-list";
  device.volumes.forEach(volume => {
    const chip = document.createElement("span");
    chip.className = `storage-volume${volume.available ? "" : " unavailable"}`;
    chip.textContent = [volume.root, volume.label, volume.filesystem].filter(Boolean).join(" · ");
    chip.title = volume.error || `${formatBytes(volume.free_bytes)} free`;
    volumes.append(chip);
  });

  const groupList = document.createElement("div");
  groupList.className = "storage-group-list";
  const groupLabel = document.createElement("b");
  groupLabel.textContent = `${device.path_count} path${device.path_count === 1 ? "" : "s"} in`;
  groupList.append(groupLabel);
  device.groups.forEach(group => {
    const tag = document.createElement("span");
    tag.className = "storage-group-tag";
    tag.textContent = `${group.name} (${group.path_count})`;
    tag.title = group.paths.join("\n");
    groupList.append(tag);
  });

  card.append(heading, capacity, metrics);
  const visibleDeviceAlerts = device.is_redundant ? device.own_alerts : device.alerts;
  if (visibleDeviceAlerts?.length) card.append(createStorageAlertList(visibleDeviceAlerts));
  if (members.childElementCount) card.append(members);
  card.append(volumes, groupList);
  return card;
}

function renderStorageDashboard(snapshot) {
  const summary = snapshot.summary;
  const summaryValues = [
    [String(summary.physical_device_count ?? summary.device_count), "Physical disks"],
    [formatBytes(summary.total_bytes), "Referenced space"],
    [formatBytes(summary.free_bytes), "Free space"],
    [summary.max_temperature_c === null ? "Not reported" : `${summary.max_temperature_c} °C`, "Highest temperature"],
    [String(summary.health_alerts), "Health alerts"],
  ];
  elements.storageSummary.replaceChildren(...summaryValues.map(([value, label], index) => {
    const item = document.createElement("div");
    if (index === 4 && summary.health_alerts) item.className = "has-alerts";
    const number = document.createElement("strong");
    number.textContent = value;
    const caption = document.createElement("span");
    caption.textContent = label;
    item.append(number, caption);
    return item;
  }));

  if (snapshot.devices.length) {
    elements.storageDevices.replaceChildren(...snapshot.devices.map(createStorageDeviceCard));
  } else {
    const empty = document.createElement("div");
    empty.className = "storage-empty";
    empty.textContent = "No saved group paths are available yet. Add a group to begin monitoring its drives.";
    elements.storageDevices.replaceChildren(empty);
  }
  elements.storageWarning.classList.toggle("hidden", !snapshot.warnings.length);
  elements.storageWarning.textContent = snapshot.warnings.length
    ? `${snapshot.warnings.join(" ")} Capacity and free-space monitoring remain available.`
    : "";
  elements.storageUpdated.textContent = `Updated ${new Date(snapshot.generated_at * 1000).toLocaleTimeString()}`;
}

async function loadStorageDashboard(force = false) {
  if (state.storageLoading) return;
  state.storageLoading = true;
  elements.storageRefresh.disabled = true;
  elements.storageUpdated.textContent = force ? "Refreshing hardware data…" : "Reading hardware data…";
  try {
    const snapshot = await api(`/api/storage${force ? "?refresh=true" : ""}`);
    renderStorageDashboard(snapshot);
  } catch (error) {
    elements.storageUpdated.textContent = "Storage update failed";
    elements.storageWarning.textContent = error.message;
    elements.storageWarning.classList.remove("hidden");
  } finally {
    state.storageLoading = false;
    elements.storageRefresh.disabled = false;
  }
}

function summaryCard(value, label) {
  const card = document.createElement("div");
  card.className = "summary-item";
  const number = document.createElement("b");
  number.textContent = value;
  const caption = document.createElement("span");
  caption.textContent = label;
  card.append(number, caption);
  return card;
}

function addOperationRow(action, relativePath, reason, size) {
  const row = document.createElement("tr");
  const actionCell = document.createElement("td");
  const badge = document.createElement("span");
  const labels = { copy: "Copy", mkdir: "Create folder", delete_file: "Delete file", delete_dir: "Delete folder", conflict: "Conflict", failure: "Not done" };
  badge.className = `action-badge ${action}`;
  badge.textContent = labels[action] || action;
  actionCell.append(badge);
  const pathCell = document.createElement("td");
  pathCell.textContent = relativePath;
  const reasonCell = document.createElement("td");
  reasonCell.textContent = reason;
  const sizeCell = document.createElement("td");
  sizeCell.textContent = ["copy", "delete_file"].includes(action) ? formatBytes(size) : "—";
  row.append(actionCell, pathCell, reasonCell, sizeCell);
  elements.operations.append(row);
}

function showResultMessage(text, isError = false) {
  elements.message.textContent = text;
  elements.message.classList.toggle("error", isError);
  elements.message.classList.toggle("hidden", !text);
}

function renderResult(data, completed) {
  const failures = data.failures || [];
  const incomplete = completed && ["partial", "failed"].includes(data.status);
  elements.resultPanel.classList.remove("hidden");
  elements.resultKicker.textContent = !completed ? "PREVIEW" : incomplete ? "NEEDS ATTENTION" : "COMPLETE";
  elements.resultTitle.textContent = !completed
    ? "Changes ready to review"
    : incomplete ? "Some files could not be copied" : "Synchronization finished";
  elements.resultStatus.textContent = completed ? STATUS_LABELS[data.status] || "Completed" : "Ready";
  elements.summary.replaceChildren(
    summaryCard(data.summary.copies, "Files copied"),
    summaryCard(data.summary.directories_created, "Folders created"),
    summaryCard(data.summary.files_deleted + data.summary.directories_deleted, "Items deleted"),
    summaryCard(data.summary.conflicts, "Conflicts"),
    summaryCard(formatBytes(data.summary.bytes_to_copy), completed ? "Data copied" : "Data to copy"),
  );
  elements.operations.replaceChildren();
  failures.forEach(failure => addOperationRow("failure", failure.relative_path, failure.message, 0));
  data.operations.forEach(operation => addOperationRow(operation.action, operation.relative_path, operation.reason, operation.size));
  data.conflicts.forEach(conflict => addOperationRow("conflict", conflict.relative_path, conflict.reason, 0));
  elements.empty.classList.toggle("hidden", data.operations.length + data.conflicts.length + failures.length !== 0);

  const messages = [];
  if (failures.length) messages.push(completed
    ? `${failures.length} item(s) could not be processed. Their previous copies were kept.`
    : `${failures.length} item(s) cannot be read and will be skipped.`);
  if (data.summary.deletions_postponed) messages.push(`${data.summary.deletions_postponed} old item(s) were kept until every file has been copied.`);
  if (data.summary.conflicts) messages.push(`${data.summary.conflicts} unresolved conflict(s) were skipped.`);
  if (data.items_omitted) messages.push(`${data.items_omitted} additional item(s) are not displayed.`);
  if (data.warnings?.length) messages.push(...data.warnings);
  showResultMessage(messages.join(" "), incomplete);

  state.previewCurrent = !completed;
  state.previewHasDeletions = !completed && data.summary.files_deleted + data.summary.directories_deleted > 0;
  elements.deletionConfirmation.classList.toggle("hidden", !state.previewHasDeletions);
  elements.confirmDeletions.checked = false;
  elements.sync.disabled = completed || state.previewHasDeletions;
  elements.resultPanel.scrollIntoView({ behavior: "smooth", block: "start" });
}

function renderResultError(error) {
  elements.resultPanel.classList.remove("hidden");
  elements.resultKicker.textContent = "NEEDS ATTENTION";
  elements.resultTitle.textContent = "The operation could not be prepared";
  elements.resultStatus.textContent = "Failed";
  elements.summary.replaceChildren();
  elements.operations.replaceChildren();
  elements.empty.classList.add("hidden");
  showResultMessage(error.message, true);
}

async function previewChanges() {
    if (!state.currentId || state.dirty) return;
    const previewRevision = state.revision;
    const controller = new AbortController();
    const browserTimeout = setTimeout(
      () => controller.abort(),
      (state.previewTimeoutSeconds + 10) * 1000,
    );
    setLoading(elements.preview, true);
    try {
      const data = await api(`/api/groups/${state.currentId}/preview`, {
        method: "POST",
        signal: controller.signal,
      });
    if (previewRevision !== state.revision) return;
    renderResult(data, false);
    } catch (error) {
      if (previewRevision !== state.revision) return;
      if (error.name === "AbortError") {
        renderResultError(
          new Error(
            "Preview timed out. Exclude very large folders or increase the preview timeout in the admin panel."
          )
        );
      } else {
        renderResultError(error);
      }
    } finally {
      clearTimeout(browserTimeout);
    elements.preview.classList.remove("loading");
    elements.preview.disabled = state.dirty;
  }
}

async function synchronize() {
  if (!state.currentId || !state.previewCurrent) return;
  if (state.previewHasDeletions && !elements.confirmDeletions.checked) return;
  setLoading(elements.sync, true);
  try {
    const data = await api(`/api/groups/${state.currentId}/sync`, {
      method: "POST",
      body: { confirm_deletions: elements.confirmDeletions.checked },
    });
    renderResult(data, true);
    await Promise.all([refreshGroups(), loadHistory(1)]);
  } catch (error) {
    renderResultError(error);
  } finally {
    elements.sync.classList.remove("loading");
    elements.sync.disabled = true;
  }
}

function runDescription(run) {
  const source = run.trigger_type === "monitor" ? "Automatic run" : "Manual run";
  const attempt = run.attempt > 1 ? ` (attempt ${run.attempt})` : "";
  if (!run.summary) return source + attempt;
  const parts = [source + attempt, `${run.summary.copies} copied`];
  const removed = run.summary.files_deleted + run.summary.directories_deleted;
  if (removed) parts.push(`${removed} deleted`);
  if (run.summary.failures) parts.push(`${run.summary.failures} not done`);
  return parts.join(" · ");
}

async function openRunDetails(runId) {
  if (!state.currentId) return;
  try {
    const run = await api(`/api/groups/${state.currentId}/runs/${runId}`);
    elements.runDetailTitle.textContent = runDescription(run);
    const duration = run.finished_at ? formatDuration(run.finished_at - run.started_at) : "";
    elements.runDetailMeta.textContent = [
      new Date(run.started_at * 1000).toLocaleString(),
      STATUS_LABELS[run.status] || run.status,
      duration,
      run.summary?.snapshot ? "read from a snapshot" : "",
      run.summary?.verified ? `${run.summary.verified} copies verified` : "",
      run.summary?.versions_saved ? `${run.summary.versions_saved} previous versions kept` : "",
    ].filter(Boolean).join(" · ");
    const summary = run.summary || {
      copies: 0,
      directories_created: 0,
      files_deleted: 0,
      directories_deleted: 0,
      conflicts: 0,
      bytes_to_copy: 0,
    };
    elements.runDetailSummary.replaceChildren(
      summaryCard(summary.copies || 0, "Files copied"),
      summaryCard(summary.directories_created || 0, "Folders created"),
      summaryCard((summary.files_deleted || 0) + (summary.directories_deleted || 0), "Items deleted"),
      summaryCard(summary.conflicts || 0, "Conflicts"),
      summaryCard(formatBytes(summary.bytes_to_copy || 0), "Data copied"),
    );
    elements.runDetailOperations.replaceChildren();
    (run.failures || []).forEach(failure => {
      const row = document.createElement("tr");
      const badge = document.createElement("span");
      badge.className = "action-badge failure";
      badge.textContent = "Not done";
      const cells = [badge, failure.relative_path, failure.path || "—", failure.message, failure.size ? formatBytes(failure.size) : "—"];
      cells.forEach(content => {
        const cell = document.createElement("td");
        cell.append(content);
        row.append(cell);
      });
      elements.runDetailOperations.append(row);
    });
    (run.operations || []).forEach(operation => {
      const row = document.createElement("tr");
      const actionCell = document.createElement("td");
      const badge = document.createElement("span");
      const labels = { copy: "Added / updated", mkdir: "Folder added", delete_file: "File removed", delete_dir: "Folder removed" };
      badge.className = `action-badge ${operation.action}`;
      badge.textContent = labels[operation.action] || operation.action;
      actionCell.append(badge);
      const pathCell = document.createElement("td");
      pathCell.textContent = operation.relative_path;
      const destinationCell = document.createElement("td");
      destinationCell.textContent = operation.destination || "—";
      const reasonCell = document.createElement("td");
      reasonCell.textContent = operation.reason || "—";
      const sizeCell = document.createElement("td");
      sizeCell.textContent = operation.size ? formatBytes(operation.size) : "—";
      row.append(actionCell, pathCell, destinationCell, reasonCell, sizeCell);
      elements.runDetailOperations.append(row);
    });
    (run.conflicts || []).forEach(conflict => {
      const row = document.createElement("tr");
      const actionCell = document.createElement("td");
      const badge = document.createElement("span");
      badge.className = "action-badge conflict";
      badge.textContent = "Conflict";
      actionCell.append(badge);
      const pathCell = document.createElement("td");
      pathCell.textContent = conflict.relative_path;
      const destinationCell = document.createElement("td");
      destinationCell.textContent = `${conflict.path_a} ↔ ${conflict.path_b}`;
      const reasonCell = document.createElement("td");
      reasonCell.textContent = conflict.reason;
      const sizeCell = document.createElement("td");
      sizeCell.textContent = "—";
      row.append(actionCell, pathCell, destinationCell, reasonCell, sizeCell);
      elements.runDetailOperations.append(row);
    });
    elements.runDetailEmpty.classList.toggle(
      "hidden", (run.operations?.length || 0) + (run.conflicts?.length || 0) + (run.failures?.length || 0) !== 0
    );
    // The message already contains the warnings of runs recorded by version 4 and later.
    const detailMessages = [run.message, ...(run.warnings || []).filter(text => !run.message?.includes(text))].filter(Boolean);
    if (run.details_omitted) detailMessages.push(`${run.details_omitted} additional details were omitted by the configured logging limit.`);
    elements.runDetailMessage.textContent = detailMessages.join(" ");
    elements.runDetailMessage.classList.toggle("hidden", detailMessages.length === 0);
    elements.runDetails.showModal();
  } catch (error) {
    showToast(error.message, true);
  }
}

async function loadHistory(page = state.historyPage) {
  if (!state.currentId) return;
  const requestedGroupId = state.currentId;
  try {
    const result = await api(`/api/groups/${requestedGroupId}/runs?page=${page}&page_size=${state.historyPageSize}`);
    if (requestedGroupId !== state.currentId) return;
    state.historyPage = result.page;
    elements.historyPanel.classList.remove("hidden");
    elements.historyList.replaceChildren();
    if (!result.items.length) {
      const empty = document.createElement("div");
      empty.className = "history-empty";
      empty.textContent = "No synchronization runs recorded yet.";
      elements.historyList.append(empty);
    }
    result.items.forEach(run => {
      const row = document.createElement("button");
      row.type = "button";
      row.className = "history-item";
      const status = document.createElement("i");
      status.className = `run-status ${run.status}`;
      const details = document.createElement("span");
      const title = document.createElement("strong");
      title.textContent = run.status === "running" ? "Synchronization in progress" : runDescription(run);
      const message = document.createElement("small");
      message.textContent = run.message || STATUS_LABELS[run.status] || run.status;
      details.append(title, message);
      const time = document.createElement("time");
      time.className = "run-time";
      time.textContent = new Date(run.started_at * 1000).toLocaleString();
      row.append(status, details, time);
      row.addEventListener("click", () => openRunDetails(run.id));
      elements.historyList.append(row);
    });
    elements.historyPagination.classList.toggle("hidden", result.total === 0);
    elements.historyPageLabel.textContent = `Page ${result.page} of ${result.pages} · ${result.total} run${result.total === 1 ? "" : "s"}`;
    elements.historyPrevious.disabled = result.page <= 1;
    elements.historyNext.disabled = result.page >= result.pages;
  } catch (error) {
    showToast(error.message, true);
  }
}

async function initialize() {
  try {
    const [config, groups, remoteEndpoints] = await Promise.all([
      api("/api/config"),
      api("/api/groups"),
      api("/api/remote-endpoints"),
    ]);
    elements.updateNotice.classList.toggle("hidden", config.version === PAGE_VERSION);
    state.historyPageSize = config.default_history_page_size;
    state.defaultMonitorInterval = config.default_monitor_interval_seconds;
    state.previewTimeoutSeconds = config.preview_timeout_seconds;
    state.remoteEndpoints = remoteEndpoints;
    elements.historyPageSize.value = String(state.historyPageSize);
    state.groups = groups;
    renderGroupList();
    // Reading disk telemetry can take several seconds and must not hide the groups.
    loadStorageDashboard();
    if (state.groups.length) await selectGroup(state.groups[0].id);
    else showWelcome();
  } catch (error) {
    showToast(`Could not load saved groups: ${error.message}`, true);
  }
}

elements.newGroup.addEventListener("click", newGroup);
elements.storageRefresh.addEventListener("click", () => loadStorageDashboard(true));
elements.welcomeNewGroup.addEventListener("click", newGroup);
elements.form.addEventListener("submit", saveGroup);
elements.deleteGroup.addEventListener("click", deleteCurrentGroup);
elements.addPathA.addEventListener("click", () => {
  elements.pathsA.append(createPathRow("A"));
  updateModeUI();
  markDirty();
});
elements.addPathB.addEventListener("click", () => {
  elements.pathsB.append(createPathRow("B"));
  updateModeUI();
  markDirty();
});
elements.addSftpB.addEventListener("click", () => {
  if (!state.remoteEndpoints.length) {
    showToast("Create and test an SFTP profile in the admin panel first.", true);
    return;
  }
  if (selectedMode() === "b_to_a" && elements.pathsB.children.length === 1) {
    const current = elements.pathsB.querySelector("input")?.value.trim();
    if (current && !window.confirm("Replace the current local B source with an SFTP source?")) return;
    elements.pathsB.replaceChildren(createSftpPathRow());
  } else {
    elements.pathsB.append(createSftpPathRow());
  }
  updateModeUI();
  markDirty();
});
elements.form.addEventListener("input", event => {
  if (event.target === elements.confirmDeletions) return;
  if (event.target.matches('input[name="mode"]')) updateModeUI();
  if ([elements.monitoringEnabled, elements.monitorPermanent, elements.monitorScheduleType, elements.deleteExtras].includes(event.target)) updateMonitorUI();
  markDirty();
});
elements.confirmDeletions.addEventListener("change", () => {
  elements.sync.disabled = !(state.previewCurrent && elements.confirmDeletions.checked);
});
elements.preview.addEventListener("click", previewChanges);
elements.runNow.addEventListener("click", runNow);
elements.stopRun.addEventListener("click", stopRun);
elements.sync.addEventListener("click", synchronize);
elements.refreshHistory.addEventListener("click", () => loadHistory(state.historyPage));
elements.historyPageSize.addEventListener("change", () => {
  state.historyPageSize = Number(elements.historyPageSize.value);
  loadHistory(1);
});
elements.historyPrevious.addEventListener("click", () => loadHistory(Math.max(1, state.historyPage - 1)));
elements.historyNext.addEventListener("click", () => loadHistory(state.historyPage + 1));
elements.closeRunDetails.addEventListener("click", () => elements.runDetails.close());
elements.runDetails.addEventListener("click", event => {
  if (event.target === elements.runDetails) elements.runDetails.close();
});
elements.closeDirectoryBrowser.addEventListener("click", closeDirectoryBrowser);
elements.cancelDirectoryBrowser.addEventListener("click", closeDirectoryBrowser);
elements.directoryBrowser.addEventListener("close", () => {
  state.directoryTargetInput = null;
});
elements.directoryBrowser.addEventListener("click", event => {
  if (event.target === elements.directoryBrowser) closeDirectoryBrowser();
});
elements.directoryAddressForm.addEventListener("submit", async event => {
  event.preventDefault();
  try {
    await loadDirectory(elements.directoryAddress.value.trim());
  } catch {
    // The directory browser displays the actionable error.
  }
});
elements.directoryRoots.addEventListener("click", async () => {
  try {
    await loadDirectory(null);
  } catch {
    // The directory browser displays the actionable error.
  }
});
elements.directoryUp.addEventListener("click", async () => {
  if (!state.directoryParentPath) return;
  try {
    await loadDirectory(state.directoryParentPath);
  } catch {
    // The directory browser displays the actionable error.
  }
});
elements.selectDirectory.addEventListener("click", () => {
  if (!state.directoryTargetInput || !state.directoryCurrentPath) return;
  state.directoryTargetInput.value = state.directoryCurrentPath;
  markDirty();
  closeDirectoryBrowser();
});

window.LocalSyncAuth.initialize(async () => {
  await initialize();
  setInterval(async () => {
    try {
      await refreshGroups();
      if (state.currentId) await loadHistory(state.historyPage);
    } catch {
      // A temporary server restart should not disrupt form editing.
    }
  }, 5000);
  setInterval(() => loadStorageDashboard(), 15000);
});
