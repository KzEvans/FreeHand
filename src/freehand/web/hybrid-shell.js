// Navigation belongs to the Freehand shell. Bot is a native conversation; only project indexes/boards
// need the workspace frame. Visiting a destination never creates a session, sends a turn or runs a task.
(() => {
  'use strict';
  const get = id => document.getElementById(id), panel = get('project-workbench'), frame = get('project-workbench-frame');
  const main = panel.parentElement, heading = get('project-workbench-heading'), setup = get('project-workbench-setup');
  const enable = get('enable-project-workbench'), status = get('project-workbench-status'), bot = window.freehandBotConversation;
  const buttons = {bot:get('open-project-bot'), sessions:get('show-conversations'), tasks:get('open-project-workbench'),
    library:get('open-project-library'), members:get('open-project-members')};
  const titles = {bot:'Bot Chat', tasks:'Task Overview', library:'Library', members:'Members'};
  let active = 'sessions', enabled = false, loading = false, pendingPlan = null, userNavigated = false;
  main.dataset.pane = active;
  window.freehandCurrentPane = () => active;
  const paneKey = 'freehand.navigation.pane';
  const remember = pane => { try { sessionStorage.setItem(paneKey,pane); } catch { /* per-window only */ } };
  const previous = () => { try { return sessionStorage.getItem(paneKey); } catch { return ''; } };

  async function request(enableNow = false) {
    const headers = {...window.freehandAuthHeaders()}; if (enableNow) headers['Content-Type'] = 'application/json';
    const response = await fetch('/api/hybrid-status', {headers, method:enableNow ? 'POST' : 'GET', cache:'no-store',
      redirect:'error', ...(enableNow ? {body: JSON.stringify({enabled:true})} : {})});
    if (!response.ok) throw new Error('The local workspace is unavailable.');
    return (await response.json()).enabled === true;
  }
  function syncTheme() {
    try {
      const root = frame.contentDocument?.documentElement;
      if (!root || frame.contentWindow.location.pathname !== '/hybrid.html') return;
      const theme = getComputedStyle(document.documentElement);
      const tokens = {paper:'bg',card:'raised',ink:'ink',muted:'muted',line:'hair',quiet:'hover',accent:'accent',
        'accent-bg':'press',button:'ink','button-ink':'bg',grid:'hair',shadow:'shadow'};
      root.style.colorScheme = theme.colorScheme;
      for (const [key, host] of Object.entries(tokens)) root.style.setProperty('--'+key, theme.getPropertyValue('--'+host).trim());
      root.style.fontFamily = getComputedStyle(document.body).fontFamily;
      root.dataset.motion = matchMedia('(prefers-reduced-motion: reduce)').matches ? 'reduce' : 'auto';
    } catch { /* Only same-origin embedded assets are styled. */ }
  }
  function syncFrame() {
    if (panel.hidden || frame.hidden || !['tasks','library','members'].includes(active)) return;
    frame.dataset.pane = active;
    if (!frame.hasAttribute('src')) { frame.src = '/hybrid.html?embedded=1'; return; }
    try {
      if (frame.contentWindow.location.pathname !== '/hybrid.html') return;
      frame.contentDocument.dispatchEvent(new Event('freehand-hybrid-pane')); syncTheme();
      if (pendingPlan && active === 'tasks' && frame.contentWindow.freehandWorkspace) {
        const plan = pendingPlan; pendingPlan = null; void frame.contentWindow.freehandWorkspace.draftPlan(plan);
      }
    } catch { /* An older/mismatched or cross-origin frame cannot accept a plan. */ }
  }
  function transition(node) {
    if (!node || matchMedia('(prefers-reduced-motion: reduce)').matches) return;
    node.getAnimations?.().filter(a => a.id === 'pane-enter').forEach(a => a.cancel());
    node.animate?.([{opacity:.4,transform:'translateY(4px)'},{opacity:1,transform:'translateY(0)'}],
      {id:'pane-enter',duration:180,easing:'cubic-bezier(.2,.75,.25,1)'});
  }
  function show(pane, focus = false, force = false) {
    if (!Object.hasOwn(buttons, pane)) return;
    const changed = active !== pane;
    if (!changed && !force) return;
    if (pane !== 'tasks') pendingPlan = null;
    if (changed && !get('findbar').hidden) closeFind();
    active = pane; main.dataset.pane = pane;
    const sessions = pane === 'sessions', nativeBot = pane === 'bot' && enabled, embedded = !sessions && !nativeBot;
    if (!nativeBot) bot.close();
    if (changed) { closeMenus(); if (!sessions && view.drawer) closeDrawer(); }
    // Hashes identify real sessions, never the Bot or a project. replaceState does not disturb its stream.
    if (!sessions && location.hash) history.replaceState(null,'',location.pathname + location.search);
    else if (sessions && view.session && !location.hash) history.replaceState(null,'','#' + view.session);
    main.classList.toggle('project-workbench-open', !sessions);
    get('log').hidden = !sessions; get('dock').hidden = embedded;
    heading.hidden = sessions;
    if (!sessions) get('project-workbench-title').textContent = titles[pane];
    panel.hidden = !embedded; setup.hidden = !embedded || enabled; frame.hidden = !embedded || !enabled;
    if (frame.hidden) delete frame.dataset.pane;
    for (const [name,b] of Object.entries(buttons)) {
      if (name === pane) b.setAttribute('aria-current','page'); else b.removeAttribute('aria-current');
    }
    // Match the normal session row behaviour on a narrow window: the menu yields the reading area.
    if (get('app').classList.contains('nav') && sideOver()) { get('app').classList.remove('nav'); drawSideButtons(); }
    if (nativeBot) { bot.open(focus); if (focus) get('bot-input').focus({preventScroll:true}); }
    else if (sessions) { fitComposerInput(get('input')); if (focus) get('input').focus({preventScroll:true}); }
    else if (enabled) syncFrame();
    if (changed) transition(sessions ? get('log') : nativeBot ? get('bot-log') : panel);
  }
  for (const [pane,b] of Object.entries(buttons)) b.addEventListener('click', () => { userNavigated = true; remember(pane); show(pane,true); });
  document.addEventListener('click', e => {
    if (e.target.closest?.('#new,#new-conversation,#sessions .row,#quick,#inbox')) { userNavigated = true; remember('sessions'); show('sessions'); }
  }, true);
  window.addEventListener('freehand-open-session', () => { userNavigated = true; remember('sessions'); show('sessions'); });
  window.addEventListener('freehand-bot-plan', e => {
    if (active !== 'bot' || typeof e.detail?.project !== 'string' || typeof e.detail?.text !== 'string') return;
    pendingPlan = {project:e.detail.project, text:e.detail.text}; remember('tasks'); show('tasks');
  });
  frame.addEventListener('load', syncFrame);
  new MutationObserver(syncTheme).observe(document.documentElement, {attributes:true,attributeFilter:['data-theme']});
  matchMedia('(prefers-color-scheme: dark)').addEventListener('change', syncTheme);
  matchMedia('(prefers-reduced-motion: reduce)').addEventListener('change', syncTheme);
  document.addEventListener('keydown', event => {
    if (active !== 'sessions' && !document.querySelector('dialog[open]') && (event.metaKey || event.ctrlKey)
      && ((event.key.toLowerCase()==='n' && !event.shiftKey) || (event.key.toLowerCase()==='o' && event.shiftKey))) {
      userNavigated = true; remember('sessions'); show('sessions');
    }
  },true);
  enable.addEventListener('click', async () => {
    if (loading || enabled) return; loading = true; enable.disabled = true;
    try { enabled = await request(true); if (!enabled) throw new Error('This service could not enable the workspace.');
      enable.hidden = true; show(active,true,true);
    } catch (e) { status.textContent = e.message; } finally { loading = false; enable.disabled = false; }
  });
  request().then(async value => {
    if (!value && window.freehandDesktop) value = await request(true).catch(() => false);
    enabled = value; for (const b of Object.values(buttons)) b.hidden = false;
    enable.hidden = enabled; status.textContent = 'Enable the Bot and project tasks in this local service. Your conversation stays here.';
    const saved = previous();
    const destination = userNavigated ? active : initialSessionHash ? 'sessions' : enabled && Object.hasOwn(buttons,saved) ? saved
      : enabled && window.freehandDesktop ? 'bot' : 'sessions';
    show(destination, destination === 'bot', true);
  }).catch(() => { /* An older or unauthorised service retains the ordinary Freehand UI. */ });
})();
