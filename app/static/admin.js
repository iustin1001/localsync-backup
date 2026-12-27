const elements = {
  systemSummary: document.querySelector("#system-summary"),
  systemFacts: document.querySelector("#system-facts"),
  serviceLog: document.querySelector("#service-log"),
  serviceLogPath: document.querySelector("#service-log-path"),
  serviceLogLines: document.querySelector("#service-log-lines"),
  refreshLog: document.querySelector("#refresh-log"),
  retryAttempts: document.querySelector("#retry-attempts"),
  retryDelay: document.querySelector("#retry-delay"),
  lockWait: document.querySelector("#lock-wait"),
  deleteLimit: document.querySelector("#delete-limit"),
  alertRepeat: document.querySelector("#alert-repeat"),
  databaseBackups: document.querySelector("#database-backups"),
  settingsForm: document.querySelector("#settings-form"),
  historyRetention: document.querySelector("#history-retention"),
  defaultPageSize: document.querySelector("#default-page-size"),
  maxLogOperations: document.querySelector("#max-log-operations"),
  previewTimeout: document.querySelector("#preview-timeout"),
  sessionDuration: document.querySelector("#session-duration"),
  defaultMonitorInterval: document.querySelector("#default-monitor-interval"),
  temperatureSsdWarning: document.querySelector("#temperature-ssd-warning"),
  temperatureSsdCritical: document.querySelector("#temperature-ssd-critical"),
  temperatureHddWarning: document.querySelector("#temperature-hdd-warning"),
  temperatureHddCritical: document.querySelector("#temperature-hdd-critical"),
  temperatureWarning: document.querySelector("#temperature-warning"),
  temperatureCritical: document.querySelector("#temperature-critical"),
  wearWarning: document.querySelector("#wear-warning"),
  wearCritical: document.querySelector("#wear-critical"),
  usedWarning: document.querySelector("#used-warning"),
  usedCritical: document.querySelector("#used-critical"),
  errorThreshold: document.querySelector("#error-threshold"),
  alertCheckInterval: document.querySelector("#alert-check-interval"),
  settingsMessage: document.querySelector("#settings-message"),
  saveSettings: document.querySelector("#save-settings"),
  telegramForm: document.querySelector("#telegram-form"),
  telegramEnabled: document.querySelector("#telegram-enabled"),
  telegramToken: document.querySelector("#telegram-token"),
  telegramTokenStatus: document.querySelector("#telegram-token-status"),
  telegramChatId: document.querySelector("#telegram-chat-id"),
  telegramStorageAlerts: document.querySelector("#telegram-storage-alerts"),
  telegramRecovery: document.querySelector("#telegram-recovery"),
  telegramSyncFailures: document.querySelector("#telegram-sync-failures"),
  telegramSyncWarnings: document.querySelector("#telegram-sync-warnings"),
  telegramSyncSuccess: document.querySelector("#telegram-sync-success"),
  telegramClearToken: document.querySelector("#telegram-clear-token"),
  telegramMessage: document.querySelector("#telegram-message"),
  saveTelegram: document.querySelector("#save-telegram"),
  testTelegram: document.querySelector("#test-telegram"),
  remoteForm: document.querySelector("#remote-form"),
  remoteProfileSelect: document.querySelector("#remote-profile-select"),
  newRemoteProfile: document.querySelector("#new-remote-profile"),
  remoteName: document.querySelector("#remote-name"),
  remoteHost: document.querySelector("#remote-host"),
  remotePort: document.querySelector("#remote-port"),
  remoteUsername: document.querySelector("#remote-username"),
  remoteAuthType: document.querySelector("#remote-auth-type"),
  remotePasswordRow: document.querySelector("#remote-password-row"),
  remotePassword: document.querySelector("#remote-password"),
  remoteKeyRow: document.querySelector("#remote-key-row"),
  remoteKeyPath: document.querySelector("#remote-key-path"),
  remotePassphraseRow: document.querySelector("#remote-passphrase-row"),
  remotePassphrase: document.querySelector("#remote-passphrase"),
  remoteTimeout: document.querySelector("#remote-timeout"),
  remoteRetries: document.querySelector("#remote-retries"),
  remoteBandwidth: document.querySelector("#remote-bandwidth"),
  remoteFingerprint: document.querySelector("#remote-fingerprint"),
  remoteTestPath: document.querySelector("#remote-test-path"),
  remoteMessage: document.querySelector("#remote-message"),
  probeRemoteKey: document.querySelector("#probe-remote-key"),
  testRemote: document.querySelector("#test-remote"),
  deleteRemote: document.querySelector("#delete-remote"),
  saveRemote: document.querySelector("#save-remote"),
  credentialsForm: document.querySelector("#credentials-form"),
  adminUsername: document.querySelector("#admin-username"),
  currentPassword: document.querySelector("#current-password"),
  newPassword: document.querySelector("#new-password"),
  confirmPassword: document.querySelector("#confirm-password"),
  credentialsMessage: document.querySelector("#credentials-message"),
  saveCredentials: document.querySelector("#save-credentials"),
  toast: document.querySelector("#toast"),
};

let toastTimer = null;
let remoteEndpoints = [];
let currentRemoteId = null;

function showToast(message, error = false) {
  clearTimeout(toastTimer);
  elements.toast.textContent = message;
  elements.toast.classList.toggle("error", error);
  elements.toast.classList.remove("hidden");
  toastTimer = setTimeout(() => elements.toast.classList.add("hidden"), 4000);
}

async function api(path, options = {}) {
  const response = await fetch(path, {
    ...options,
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
  });
  if (response.status === 401) {
    window.LocalSyncAuth.requireLogin();
    throw new Error("Your session expired. Please sign in again.");
  }
  let data = null;
  if (response.status !== 204) data = await response.json();
  if (!response.ok) {
    const detail = Array.isArray(data?.detail)
      ? data.detail.map(item => item.msg.replace(/^Value error, /, "")).join("; ")
      : data?.detail;
    throw new Error(detail || `Request failed (${response.status}).`);
  }
  return data;
}

function moment(timestamp) {
  return timestamp ? new Date(timestamp * 1000).toLocaleString() : "Not yet";
}

async function loadSystemStatus() {
  try {
    const system = await api("/api/system");
    const facts = [
      ["Version", `LocalSync ${system.version}`],
      ["Running since", moment(system.started_at)],
      ["Scheduler", system.scheduler_healthy ? "Working" : "Not responding", !system.scheduler_healthy],
      ["Administrator rights", system.elevated ? "Yes" : "No", !system.elevated],
      ["Snapshots of files in use", system.snapshots_available ? "Available" : system.snapshots_problem, !system.snapshots_available],
      ["Last database backup", moment(system.last_database_backup_at)],
      ["System", `${system.platform} · Python ${system.python}`],
    ];
    elements.systemFacts.replaceChildren(...facts.map(([label, value, problem]) => {
      const item = document.createElement("div");
      if (problem) item.className = "problem";
      const term = document.createElement("dt");
      term.textContent = label;
      const description = document.createElement("dd");
      description.textContent = value;
      item.append(term, description);
      return item;
    }));
    const problems = facts.filter(fact => fact[2]).length;
    elements.systemSummary.textContent = problems
      ? "Some features are limited. The marked items explain why."
      : "Everything LocalSync needs is available.";
  } catch (error) {
    elements.systemSummary.textContent = error.message;
  }
}

async function loadServiceLog() {
  try {
    const log = await api("/api/admin/log?lines=300");
    elements.serviceLogPath.textContent = log.path;
    elements.serviceLogLines.textContent = log.lines.join("\n") || "The log is empty.";
    elements.serviceLogLines.scrollTop = elements.serviceLogLines.scrollHeight;
  } catch (error) {
    elements.serviceLogLines.textContent = error.message;
  }
}

elements.serviceLog.addEventListener("toggle", () => {
  if (elements.serviceLog.open) loadServiceLog();
});
elements.refreshLog.addEventListener("click", loadServiceLog);

async function initialize(status) {
  elements.adminUsername.value = status.user.username;
  loadSystemStatus();
  try {
    const [settings, telegram, endpoints] = await Promise.all([
      api("/api/admin/settings"),
      api("/api/admin/telegram"),
      api("/api/remote-endpoints"),
    ]);
    elements.historyRetention.value = settings.history_retention_days;
    elements.defaultPageSize.value = settings.default_history_page_size;
    elements.maxLogOperations.value = settings.max_logged_operations;
    elements.previewTimeout.value = settings.preview_timeout_seconds;
    elements.sessionDuration.value = settings.session_duration_hours;
    elements.defaultMonitorInterval.value = settings.default_monitor_interval_seconds;
    elements.temperatureSsdWarning.value = settings.storage_temperature_ssd_warning_c;
    elements.temperatureSsdCritical.value = settings.storage_temperature_ssd_critical_c;
    elements.temperatureHddWarning.value = settings.storage_temperature_hdd_warning_c;
    elements.temperatureHddCritical.value = settings.storage_temperature_hdd_critical_c;
    elements.temperatureWarning.value = settings.storage_temperature_warning_c;
    elements.temperatureCritical.value = settings.storage_temperature_critical_c;
    elements.wearWarning.value = settings.storage_wear_warning_percent;
    elements.wearCritical.value = settings.storage_wear_critical_percent;
    elements.usedWarning.value = settings.storage_used_warning_percent;
    elements.usedCritical.value = settings.storage_used_critical_percent;
    elements.errorThreshold.value = settings.storage_error_warning_count;
    elements.alertCheckInterval.value = settings.storage_alert_check_interval_seconds;
    elements.retryAttempts.value = settings.retry_attempts;
    elements.retryDelay.value = settings.retry_delay_minutes;
    elements.lockWait.value = settings.lock_wait_seconds;
    elements.deleteLimit.value = settings.mirror_delete_limit_percent;
    elements.alertRepeat.value = settings.alert_repeat_hours;
    elements.databaseBackups.value = settings.database_backups_to_keep;
    applyTelegramSettings(telegram);
    remoteEndpoints = endpoints;
    renderRemoteProfiles();
    resetRemoteForm();
  } catch (error) {
    showToast(error.message, true);
  }
}

elements.settingsForm.addEventListener("submit", async event => {
  event.preventDefault();
  elements.settingsMessage.textContent = "";
  elements.saveSettings.disabled = true;
  try {
    await api("/api/admin/settings", {
      method: "PUT",
      body: JSON.stringify({
        history_retention_days: Number(elements.historyRetention.value),
        session_duration_hours: Number(elements.sessionDuration.value),
        default_history_page_size: Number(elements.defaultPageSize.value),
        default_monitor_interval_seconds: Number(elements.defaultMonitorInterval.value),
        max_logged_operations: Number(elements.maxLogOperations.value),
        preview_timeout_seconds: Number(elements.previewTimeout.value),
        storage_temperature_ssd_warning_c: Number(elements.temperatureSsdWarning.value),
        storage_temperature_ssd_critical_c: Number(elements.temperatureSsdCritical.value),
        storage_temperature_hdd_warning_c: Number(elements.temperatureHddWarning.value),
        storage_temperature_hdd_critical_c: Number(elements.temperatureHddCritical.value),
        storage_temperature_warning_c: Number(elements.temperatureWarning.value),
        storage_temperature_critical_c: Number(elements.temperatureCritical.value),
        storage_wear_warning_percent: Number(elements.wearWarning.value),
        storage_wear_critical_percent: Number(elements.wearCritical.value),
        storage_used_warning_percent: Number(elements.usedWarning.value),
        storage_used_critical_percent: Number(elements.usedCritical.value),
        storage_error_warning_count: Number(elements.errorThreshold.value),
        storage_alert_check_interval_seconds: Number(elements.alertCheckInterval.value),
        retry_attempts: Number(elements.retryAttempts.value),
        retry_delay_minutes: Number(elements.retryDelay.value),
        lock_wait_seconds: Number(elements.lockWait.value),
        mirror_delete_limit_percent: Number(elements.deleteLimit.value),
        alert_repeat_hours: Number(elements.alertRepeat.value),
        database_backups_to_keep: Number(elements.databaseBackups.value),
      }),
    });
    showToast("Application settings saved.");
  } catch (error) {
    elements.settingsMessage.textContent = error.message;
  } finally {
    elements.saveSettings.disabled = false;
  }
});

function applyTelegramSettings(settings) {
  elements.telegramEnabled.checked = settings.enabled;
  elements.telegramChatId.value = settings.chat_id || "";
  elements.telegramStorageAlerts.checked = settings.notify_storage_alerts;
  elements.telegramRecovery.checked = settings.notify_recovery;
  elements.telegramSyncFailures.checked = settings.notify_sync_failures;
  elements.telegramSyncWarnings.checked = settings.notify_sync_warnings;
  elements.telegramSyncSuccess.checked = settings.notify_sync_success;
  elements.telegramToken.value = "";
  elements.telegramClearToken.checked = false;
  elements.telegramTokenStatus.textContent = settings.bot_token_configured
    ? "A token is saved. Leave this field blank to keep it."
    : "No token is saved. Create one with Telegram's @BotFather.";
}

async function saveTelegramSettings(showSuccess = true) {
  const settings = await api("/api/admin/telegram", {
    method: "PUT",
    body: JSON.stringify({
      enabled: elements.telegramEnabled.checked,
      bot_token: elements.telegramToken.value.trim() || null,
      chat_id: elements.telegramChatId.value.trim(),
      notify_storage_alerts: elements.telegramStorageAlerts.checked,
      notify_recovery: elements.telegramRecovery.checked,
      notify_sync_failures: elements.telegramSyncFailures.checked,
      notify_sync_warnings: elements.telegramSyncWarnings.checked,
      notify_sync_success: elements.telegramSyncSuccess.checked,
      clear_bot_token: elements.telegramClearToken.checked,
    }),
  });
  applyTelegramSettings(settings);
  if (showSuccess) showToast("Telegram settings saved.");
  return settings;
}

elements.telegramForm.addEventListener("submit", async event => {
  event.preventDefault();
  elements.telegramMessage.textContent = "";
  elements.saveTelegram.disabled = true;
  elements.testTelegram.disabled = true;
  try {
    await saveTelegramSettings();
  } catch (error) {
    elements.telegramMessage.textContent = error.message;
  } finally {
    elements.saveTelegram.disabled = false;
    elements.testTelegram.disabled = false;
  }
});

elements.testTelegram.addEventListener("click", async () => {
  elements.telegramMessage.textContent = "";
  elements.saveTelegram.disabled = true;
  elements.testTelegram.disabled = true;
  try {
    await saveTelegramSettings(false);
    await api("/api/admin/telegram/test", { method: "POST" });
    showToast("Telegram test notification sent.");
  } catch (error) {
    elements.telegramMessage.textContent = error.message;
  } finally {
    elements.saveTelegram.disabled = false;
    elements.testTelegram.disabled = false;
  }
});

function updateRemoteAuthFields() {
  const password = elements.remoteAuthType.value === "password";
  const privateKey = elements.remoteAuthType.value === "private_key";
  elements.remotePasswordRow.classList.toggle("hidden", !password);
  elements.remoteKeyRow.classList.toggle("hidden", !privateKey);
  elements.remotePassphraseRow.classList.toggle("hidden", !privateKey);
}

function renderRemoteProfiles(selectedId = currentRemoteId) {
  elements.remoteProfileSelect.replaceChildren();
  const blank = document.createElement("option");
  blank.value = "";
  blank.textContent = "New profile";
  elements.remoteProfileSelect.append(blank);
  remoteEndpoints.forEach(endpoint => {
    const option = document.createElement("option");
    option.value = String(endpoint.id);
    option.textContent = `${endpoint.name} · ${endpoint.username}@${endpoint.host}:${endpoint.port}`;
    elements.remoteProfileSelect.append(option);
  });
  elements.remoteProfileSelect.value = selectedId ? String(selectedId) : "";
}

function resetRemoteForm() {
  currentRemoteId = null;
  elements.remoteForm.reset();
  elements.remotePort.value = "22";
  elements.remoteTimeout.value = "15";
  elements.remoteRetries.value = "2";
  elements.remoteBandwidth.value = "0";
  delete elements.remoteFingerprint.dataset.host;
  delete elements.remoteFingerprint.dataset.port;
  elements.remoteAuthType.value = "password";
  elements.remoteProfileSelect.value = "";
  elements.remoteMessage.textContent = "";
  elements.deleteRemote.classList.add("hidden");
  updateRemoteAuthFields();
}

function applyRemoteProfile(endpoint) {
  currentRemoteId = endpoint.id;
  elements.remoteProfileSelect.value = String(endpoint.id);
  elements.remoteName.value = endpoint.name;
  elements.remoteHost.value = endpoint.host;
  elements.remotePort.value = String(endpoint.port);
  elements.remoteUsername.value = endpoint.username;
  elements.remoteAuthType.value = endpoint.auth_type;
  elements.remotePassword.value = "";
  elements.remotePassword.placeholder = endpoint.password_configured
    ? "Password saved · leave blank to keep it"
    : "Enter the SFTP password";
  elements.remoteKeyPath.value = endpoint.private_key_path || "";
  elements.remotePassphrase.value = "";
  elements.remotePassphrase.placeholder = endpoint.private_key_passphrase_configured
    ? "Passphrase saved · leave blank to keep it"
    : "Optional key passphrase";
  elements.remoteFingerprint.value = endpoint.host_key_fingerprint;
  elements.remoteFingerprint.dataset.host = endpoint.host;
  elements.remoteFingerprint.dataset.port = String(endpoint.port);
  elements.remoteTimeout.value = String(endpoint.timeout_seconds);
  elements.remoteRetries.value = String(endpoint.max_retries);
  elements.remoteBandwidth.value = String(endpoint.bandwidth_limit_kbps);
  elements.remoteMessage.textContent = "";
  elements.deleteRemote.classList.remove("hidden");
  updateRemoteAuthFields();
}

function remotePayload() {
  return {
    name: elements.remoteName.value.trim(),
    host: elements.remoteHost.value.trim(),
    port: Number(elements.remotePort.value),
    username: elements.remoteUsername.value.trim(),
    auth_type: elements.remoteAuthType.value,
    password: elements.remotePassword.value || null,
    private_key_path: elements.remoteKeyPath.value.trim(),
    private_key_passphrase: elements.remotePassphrase.value || null,
    host_key_fingerprint: elements.remoteFingerprint.value.trim(),
    timeout_seconds: Number(elements.remoteTimeout.value),
    max_retries: Number(elements.remoteRetries.value),
    bandwidth_limit_kbps: Number(elements.remoteBandwidth.value),
    clear_password: false,
    clear_private_key_passphrase: false,
  };
}

async function probeRemoteFingerprint() {
  const host = elements.remoteHost.value.trim();
  const port = Number(elements.remotePort.value);
  if (!host) throw new Error("Enter the SFTP server address before probing its host key.");
  const result = await api("/api/remote-endpoints/probe-host-key", {
    method: "POST",
    body: JSON.stringify({
      host,
      port,
      timeout_seconds: Number(elements.remoteTimeout.value),
    }),
  });
  elements.remoteFingerprint.value = result.fingerprint;
  elements.remoteFingerprint.dataset.host = host;
  elements.remoteFingerprint.dataset.port = String(port);
  elements.remoteMessage.textContent = `${result.key_type} key received. Verify ${result.fingerprint} against the server before saving.`;
  return result;
}

async function ensureRemoteFingerprint() {
  if (elements.remoteFingerprint.value.trim()) return;
  const result = await probeRemoteFingerprint();
  const accepted = window.confirm(
    `The server reported this SSH host-key fingerprint:\n\n${result.fingerprint}\n\nVerify it through the server console or administrator. Trust and save this key?`
  );
  if (!accepted) throw new Error("The server key was read but has not been trusted or saved.");
}

async function refreshRemoteProfiles(selectedId = currentRemoteId) {
  remoteEndpoints = await api("/api/remote-endpoints");
  renderRemoteProfiles(selectedId);
  const selected = remoteEndpoints.find(endpoint => endpoint.id === selectedId);
  if (selected) applyRemoteProfile(selected);
}

async function saveRemoteProfile(showSuccess = true) {
  await ensureRemoteFingerprint();
  const endpoint = await api(
    currentRemoteId ? `/api/remote-endpoints/${currentRemoteId}` : "/api/remote-endpoints",
    {
      method: currentRemoteId ? "PUT" : "POST",
      body: JSON.stringify(remotePayload()),
    },
  );
  currentRemoteId = endpoint.id;
  await refreshRemoteProfiles(endpoint.id);
  if (showSuccess) showToast("SFTP profile saved securely.");
  return endpoint;
}

elements.remoteProfileSelect.addEventListener("change", () => {
  const id = Number(elements.remoteProfileSelect.value);
  const endpoint = remoteEndpoints.find(item => item.id === id);
  if (endpoint) applyRemoteProfile(endpoint);
  else resetRemoteForm();
});
elements.newRemoteProfile.addEventListener("click", resetRemoteForm);
elements.remoteAuthType.addEventListener("change", updateRemoteAuthFields);
[elements.remoteHost, elements.remotePort].forEach(input => {
  input.addEventListener("input", () => {
    const fingerprintHost = elements.remoteFingerprint.dataset.host;
    const fingerprintPort = elements.remoteFingerprint.dataset.port;
    if (
      fingerprintHost
      && (elements.remoteHost.value.trim() !== fingerprintHost
        || elements.remotePort.value !== fingerprintPort)
    ) {
      elements.remoteFingerprint.value = "";
      delete elements.remoteFingerprint.dataset.host;
      delete elements.remoteFingerprint.dataset.port;
      elements.remoteMessage.textContent = "Server address changed. Probe its host key again before saving.";
    }
  });
});

elements.remoteForm.addEventListener("submit", async event => {
  event.preventDefault();
  elements.remoteMessage.textContent = "";
  elements.saveRemote.disabled = true;
  try {
    await saveRemoteProfile();
  } catch (error) {
    elements.remoteMessage.textContent = error.message;
  } finally {
    elements.saveRemote.disabled = false;
  }
});

elements.probeRemoteKey.addEventListener("click", async () => {
  elements.remoteMessage.textContent = "";
  elements.probeRemoteKey.disabled = true;
  try {
    await probeRemoteFingerprint();
  } catch (error) {
    elements.remoteMessage.textContent = error.message;
  } finally {
    elements.probeRemoteKey.disabled = false;
  }
});

elements.testRemote.addEventListener("click", async () => {
  elements.remoteMessage.textContent = "";
  elements.testRemote.disabled = true;
  elements.saveRemote.disabled = true;
  try {
    const endpoint = await saveRemoteProfile(false);
    const result = await api(`/api/remote-endpoints/${endpoint.id}/test`, {
      method: "POST",
      body: JSON.stringify({ remote_path: elements.remoteTestPath.value.trim() || null }),
    });
    elements.remoteMessage.textContent = `Connected successfully. Accessible directory: ${result.path}`;
    showToast("SFTP connection test succeeded.");
  } catch (error) {
    elements.remoteMessage.textContent = error.message;
  } finally {
    elements.testRemote.disabled = false;
    elements.saveRemote.disabled = false;
  }
});

elements.deleteRemote.addEventListener("click", async () => {
  if (!currentRemoteId || !window.confirm("Delete this SFTP profile? Groups using it must be changed first.")) return;
  elements.deleteRemote.disabled = true;
  try {
    await api(`/api/remote-endpoints/${currentRemoteId}`, { method: "DELETE" });
    remoteEndpoints = await api("/api/remote-endpoints");
    renderRemoteProfiles();
    resetRemoteForm();
    showToast("SFTP profile deleted.");
  } catch (error) {
    elements.remoteMessage.textContent = error.message;
  } finally {
    elements.deleteRemote.disabled = false;
  }
});

elements.credentialsForm.addEventListener("submit", async event => {
  event.preventDefault();
  elements.credentialsMessage.textContent = "";
  if (elements.newPassword.value !== elements.confirmPassword.value) {
    elements.credentialsMessage.textContent = "The new passwords do not match.";
    return;
  }
  elements.saveCredentials.disabled = true;
  try {
    await api("/api/admin/credentials", {
      method: "PUT",
      body: JSON.stringify({
        current_password: elements.currentPassword.value,
        username: elements.adminUsername.value.trim(),
        new_password: elements.newPassword.value || null,
      }),
    });
    window.location.href = "/admin";
  } catch (error) {
    elements.credentialsMessage.textContent = error.message;
  } finally {
    elements.saveCredentials.disabled = false;
  }
});

window.LocalSyncAuth.initialize(initialize);
