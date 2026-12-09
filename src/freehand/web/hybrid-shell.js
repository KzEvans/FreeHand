// The original conversation shell owns focus, navigation and the appearance of the optional project pane.
(() => {
  "use strict";
  const get = id => document.getElementById(id);
  const openButton = get("open-project-workbench"), closeButton = get("close-project-workbench");
  const panel = get("project-workbench"), frame = get("project-workbench-frame");
  const main = panel.parentElement, setup = get("project-workbench-setup");
  const enable = get("enable-project-workbench"), status = get("project-workbench-status");
  let opened = false, enabled = false, loading = false;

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

  function showFrame() {
    if (!opened || !enabled) return;
    setup.hidden = true;
    frame.hidden = false;
    if (!frame.hasAttribute("src")) frame.src = "/hybrid.html?embedded=1";
    syncTheme();
  }

  async function show() {
    if (opened) return;
    opened = true;
    panel.hidden = false;
    get("project-workbench-heading").hidden = false;
    closeButton.hidden = false;
    main.classList.add("project-workbench-open");
    openButton.setAttribute("aria-current", "page");
    closeButton.focus();
    showFrame();
  }

  function close(restoreFocus = false) {
    if (!opened) return;
    opened = false;
    panel.hidden = true;
    get("project-workbench-heading").hidden = true;
    closeButton.hidden = true;
    main.classList.remove("project-workbench-open");
    openButton.removeAttribute("aria-current");
    if (restoreFocus) openButton.focus();
  }

  openButton.addEventListener("click", () => { if (opened) close(true); else void show(); });
  closeButton.addEventListener("click", () => close(true));
  document.addEventListener("click", event => {
    if (event.target.closest?.("#new,#new-conversation,#sessions .row,#quick,#inbox")) close();
  }, true);
  window.addEventListener("freehand-session-created", () => close());
  document.addEventListener("keydown", event => {
    if (opened && (event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "n") close();
    if (opened && event.key === "Escape" && !document.querySelector("dialog[open]")) close(true);
  });
  frame.addEventListener("load", syncTheme);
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
  request().then(result => {
    enabled = result;
    openButton.hidden = false;
    status.textContent = "Enable project tasks and automation in this local service. Your conversation stays here.";
    enable.hidden = enabled;
  }).catch(() => { /* Older desktop services and unauthorised pages keep the ordinary UI. */ });
})();
