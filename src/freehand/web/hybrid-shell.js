// The original conversation shell owns focus, navigation and the appearance of the optional project pane.
(() => {
  "use strict";
  const get = id => document.getElementById(id);
  const conversations=get("show-conversations");
  const buttons = { bot:get("open-project-bot"), tasks:get("open-project-workbench"),
    library:get("open-project-library"), members:get("open-project-members") };
  const labels = { bot:"Bot Chat", tasks:"Task Overview", library:"Library", members:"Members" }, closeButton = get("close-project-workbench");
  const panel = get("project-workbench"), frame = get("project-workbench-frame");
  const main = panel.parentElement, setup = get("project-workbench-setup");
  const enable = get("enable-project-workbench"), status = get("project-workbench-status");
  let active = null, enabled = false, loading = false;

  async function request(enableNow = false) {
    const headers = { ...window.freehandAuthHeaders() };
    if (enableNow) headers["Content-Type"] = "application/json";
    const response = await fetch("/api/hybrid-status", {
      headers, method: enableNow ? "POST" : "GET", cache: "no-store", redirect: "error",
      ...(enableNow ? { body: JSON.stringify({ enabled: true }) } : {}),
    });
    if (!response.ok) throw new Error("Project workbench is unavailable in this local service.");
    return (await response.json()).enabled === true;
  }

  function syncTheme() {
    try {
      const root = frame.contentDocument?.documentElement;
      if (!root || frame.contentWindow.location.pathname !== "/hybrid.html") return;
      const theme = getComputedStyle(document.documentElement);
      const tokens = {
        paper:"bg", card:"raised", ink:"ink", muted:"muted", line:"hair", quiet:"hover",
        accent:"accent", "accent-bg":"press", button:"ink", "button-ink":"bg", grid:"hair",
        shadow:"shadow",
      };
      root.style.colorScheme = theme.colorScheme;
      for (const [local, host] of Object.entries(tokens)) {
        const value = theme.getPropertyValue("--" + host).trim();
        if (value) root.style.setProperty("--" + local, value);
      }
      root.style.fontFamily = getComputedStyle(document.body).fontFamily;
    } catch { /* The host never needs to read a cross-origin frame. */ }
  }

  function syncPane() {
    if (!active) return;
    frame.dataset.pane = active;
    try {
      if (frame.contentWindow.location.pathname === "/hybrid.html") {
        frame.contentDocument.dispatchEvent(new Event("freehand-hybrid-pane"));
      }
    } catch { /* The optional pane can only be controlled at its own origin. */ }
  }

  function showFrame() {
    if (!active || !enabled) return;
    setup.hidden = true;
    frame.hidden = false;
    syncPane();
    if (!frame.hasAttribute("src")) frame.src = "/hybrid.html?embedded=1";
    syncTheme();
  }

  function show(pane) {
    if (active === pane) return;
    active = pane;
    conversations.removeAttribute("aria-current");
    get("project-workbench-title").textContent = labels[pane];
    panel.hidden = false;
    get("project-workbench-heading").hidden = false;
    closeButton.hidden = false;
    main.classList.add("project-workbench-open");
    for (const [name, button] of Object.entries(buttons)) {
      if (name === pane) button.setAttribute("aria-current", "page");
      else button.removeAttribute("aria-current");
    }
    showFrame();
  }

  function close(restoreFocus = false) {
    if (!active) return;
    const restore = buttons[active];
    active = null;
    panel.hidden = true;
    get("project-workbench-heading").hidden = true;
    closeButton.hidden = true;
    main.classList.remove("project-workbench-open");
    delete frame.dataset.pane;
    restore.removeAttribute("aria-current");
    conversations.setAttribute("aria-current", "page");
    if (restoreFocus) restore.focus();
  }

  for (const [pane, button] of Object.entries(buttons)) {
    button.addEventListener("click", () => show(pane));
  }
  conversations.addEventListener("click", () => close());
  frame.addEventListener("freehand-model-settings", () => {
    if (active === "bot") void openSettings("account");
  });
  frame.addEventListener("freehand-show-tasks", () => {
    if (active === "bot") { show("tasks"); buttons.tasks.focus(); }
  });
  closeButton.addEventListener("click", () => close(true));
  document.addEventListener("click", event => {
    if (event.target.closest?.("#new,#new-conversation,#sessions .row,#quick,#inbox")) close();
  }, true);
  window.addEventListener("freehand-session-created", () => close());
  document.addEventListener("keydown", event => {
    if (active && (event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "n") close();
    if (active && event.key === "Escape" && !document.querySelector("dialog[open]")) close(true);
  });
  frame.addEventListener("load", () => { syncTheme(); syncPane(); });
  new MutationObserver(syncTheme).observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme"] });
  matchMedia("(prefers-color-scheme: dark)").addEventListener("change", syncTheme);

  enable.addEventListener("click", async () => {
    if (loading || enabled) return;
    loading = true;
    enable.disabled = true;
    try {
      enabled = await request(true);
      if (!enabled) throw new Error("The local service did not enable the workbench.");
      showFrame();
    } catch (error) {
      status.textContent = error.message;
    } finally {
      loading = false;
      enable.disabled = false;
    }
  });
  request().then(async result => {
    // A matching CLI server may already be running. Enable in place without stopping its sessions.
    if (!result && window.freehandDesktop) result = await request(true).catch(() => false);
    enabled = result;
    for (const button of Object.values(buttons)) button.hidden = false;
    status.textContent = "Enable the Bot and project tasks in this local service. Your conversation stays here.";
    conversations.hidden = false;
    conversations.setAttribute("aria-current", "page");
    enable.hidden = enabled;
    if (enabled && window.freehandDesktop && !location.hash) show("bot");
  }).catch(() => { /* Older desktop services and unauthorised pages keep the ordinary UI. */ });
})();
