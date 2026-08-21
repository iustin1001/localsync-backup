(function () {
  const elements = {
    screen: document.querySelector("#auth-screen"),
    content: document.querySelector("#app-content"),
    form: document.querySelector("#auth-form"),
    kicker: document.querySelector("#auth-kicker"),
    title: document.querySelector("#auth-title"),
    description: document.querySelector("#auth-description"),
    username: document.querySelector("#auth-username"),
    password: document.querySelector("#auth-password"),
    message: document.querySelector("#auth-message"),
    submit: document.querySelector("#auth-submit"),
    currentUsername: document.querySelector("#current-username"),
    logout: document.querySelector("#logout-button"),
  };

  let setupMode = false;
  let authenticatedCallback = null;
  let callbackHasRun = false;

  async function request(path, options = {}) {
    const response = await fetch(path, {
      ...options,
      headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    });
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

  function configureScreen(status) {
    setupMode = status.setup_required;
    elements.kicker.textContent = setupMode ? "FIRST-TIME SETUP" : "SECURE ACCESS";
    elements.title.textContent = setupMode ? "Create the administrator" : "Sign in to LocalSync";
    elements.description.textContent = setupMode
      ? "No password is required to reach this initial setup. Choose the credentials that will protect LocalSync from now on."
      : "Enter the administrator credentials for this computer.";
    elements.submit.textContent = setupMode ? "Create administrator" : "Sign in";
    elements.password.autocomplete = setupMode ? "new-password" : "current-password";
    elements.message.textContent = "";
    elements.password.value = "";
    elements.content.classList.add("hidden");
    elements.screen.classList.remove("hidden");
    elements.username.focus();
  }

  async function showApplication(status) {
    elements.screen.classList.add("hidden");
    elements.content.classList.remove("hidden");
    if (elements.currentUsername) elements.currentUsername.textContent = status.user?.username || "";
    if (authenticatedCallback && !callbackHasRun) {
      callbackHasRun = true;
      await authenticatedCallback(status);
    }
  }

  async function checkStatus() {
    try {
      const status = await request("/api/auth/status");
      if (status.authenticated) await showApplication(status);
      else configureScreen(status);
    } catch (error) {
      configureScreen({ setup_required: false });
      elements.message.textContent = error.message;
    }
  }

  async function submitCredentials(event) {
    event.preventDefault();
    elements.message.textContent = "";
    elements.submit.disabled = true;
    try {
      const data = await request(setupMode ? "/api/auth/setup" : "/api/auth/login", {
        method: "POST",
        body: JSON.stringify({
          username: elements.username.value.trim(),
          password: elements.password.value,
        }),
      });
      await showApplication({ authenticated: true, setup_required: false, user: data.user });
    } catch (error) {
      elements.message.textContent = error.message;
    } finally {
      elements.submit.disabled = false;
    }
  }

  async function logout() {
    try {
      await request("/api/auth/logout", { method: "POST" });
    } finally {
      window.location.href = "/";
    }
  }

  function requireLogin() {
    checkStatus();
  }

  function initialize(callback) {
    authenticatedCallback = callback;
    elements.form.addEventListener("submit", submitCredentials);
    if (elements.logout) elements.logout.addEventListener("click", logout);
    checkStatus();
  }

  window.LocalSyncAuth = { initialize, logout, requireLogin };
})();
