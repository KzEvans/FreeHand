// The main Bot is another conversation surface in Freehand, not a project or a second app. The
// form, send button, welcome, message renderers, keyboard conventions and theme belong to app.js.
// Only its text draft and transcript are separate: an ordinary session may still be streaming.
(() => {
  'use strict';
  const log = $('bot-log'), field = $('bot-input'), actions = $('bot-actions'), model = $('bot-model');
  const draftKey = 'freehand.mainBot.draft', routeKey = 'freehand.mainBot.route';
  const entries = new Map();
  let active = false, loaded = false, loading = false, writing = false, earlier = null, epoch = 0;
  let notice = '', readError = '', request = null, pin = true, wantRead = false, capRun = 0;
  let caps = [], route = recall(routeKey, {}) || {}, hasCaps = false, confirmRoute = false;
  const endpoint = name => '/api/hybrid/' + name;
  const good = cap => cap?.text_only === true && ['configured', 'policy-gated'].includes(cap.status);
  const visible = () => active && !document.hidden;
  const button = (text, action, cls = 'chip') => {
    const b = el('button', cls, text); b.type = 'button'; b.addEventListener('click', action); return b;
  };
  field.value = recall(draftKey, '') || '';
  actions.append(icon('plus'));

  function drawSend() {
    if (!active) return;
    const send = $('send'), empty = !field.value.trim();
    send.classList.remove('stop', 'stopping');
    send.classList.toggle('empty', empty || writing); send.disabled = empty || writing || confirmRoute || (!hasCaps && (Boolean(route.model || route.effort) || Boolean(route.runtime && route.runtime !== 'claude')));
    send.title = 'Send (Enter)'; send.setAttribute('aria-label', 'Send');
    if (send.dataset.botIcon !== 'yes') { send.replaceChildren(icon('send')); send.dataset.botIcon = 'yes'; }
  }
  function save() { keep(draftKey, field.value); if (active) { fitComposerInput(field); drawSend(); } }
  function status() {
    const box = $('bot-notice'), text = notice || readError;
    if (box.dataset.text === text) return;
    box.replaceChildren(); box.dataset.text = text; box.hidden = !text;
    if (!text) return;
    box.append(el('span', '', text));
    if (readError && !notice) box.append(button('Try again', () => read()));
    else box.append(button('Dismiss', () => { notice = ''; status(); }, 'quiet'));
  }
  function textOnlyNotice() { notice = 'The main Bot accepts text. Use a session for files.'; status(); }
  function models(cap) {
    const list = good(cap) ? cap.models : null;
    return (Array.isArray(list) ? list.map(m => typeof m === 'string' ? {id:m} : m)
      : Object.entries(list || {}).map(([id, v]) => ({...v, id}))).filter(m => typeof m?.id === 'string' && m.id);
  }
  function choices(normalize = false) {
    const routes = ['claude', ...['native', 'auto'].filter(id => good(caps.find(c => c.id === id)))];
    if (normalize && !routes.includes(route.runtime)) route = {runtime:'claude'};
    const id = route.runtime || 'claude', cap = caps.find(c => c.id === id), list = models(cap);
    if (normalize && !list.some(m => m.id === route.model)) delete route.model;
    const selected = list.find(m => m.id === (route.model || cap?.default_model));
    const efforts = selected?.efforts || (list.length ? cap?.efforts : []) || [];
    const allowed = Array.isArray(efforts) ? efforts.filter(e => typeof e === 'string' && e) : [];
    if (normalize && !allowed.includes(route.effort)) delete route.effort;
    return {routes, id, cap, list, selected, allowed};
  }
  const routeName = id => ({claude:'Claude Code', native:'Freehand Native', auto:'Automatic'})[id] || id;
  function drawModel() {
    const {id, selected} = choices();
    model.replaceChildren(modelName(selected?.id || (id === 'claude' ? 'claude' : ''), selected?.label || selected?.id || routeName(id)));
    if (route.effort) model.append(el('span', 'effort', route.effort));
    model.append(icon('down'));
  }
  async function refreshCaps() {
    const turn = ++capRun;
    try {
      const result = await api(endpoint('capabilities'));
      if (turn !== capRun || !Array.isArray(result.runtimes)) return;
      caps = result.runtimes; hasCaps = true;
      const saved = {runtime:route.runtime || 'claude', model:route.model || '', effort:route.effort || ''};
      choices(true);
      if (saved.runtime !== route.runtime || saved.model !== (route.model || '') || saved.effort !== (route.effort || '')) {
        confirmRoute = true; notice = 'Choose an available runtime or model before sending.'; status();
      }
      drawModel(); drawSend();
    } catch { /* A missing attestation is never a reason to offer a paid or unverified route. */ }
  }
  function settings() { void openSettings('account'); }
  function pickModel() {
    const {routes, id, cap, list, allowed} = choices();
    const rows = [], radio = [];
    function item(kind, value, title, current, update) {
      const label = el('span', 'bot-choice'); label.append(el('span', 'menu-label', title));
      if (current) label.append(icon('check'));
      rows.push([label, () => { update(); if (confirmRoute) { confirmRoute = false; notice = ''; status(); }
        keep(routeKey, route); drawModel(); drawSend(); field.focus(); }]);
      radio.push([kind, value, current]);
    }
    rows.push('Runtime');
    routes.forEach(r => item('runtime', r, routeName(r), id === r, () => { if (r !== id) route = {runtime:r}; }));
    if (!good(cap)) rows.push('Not verified on this device');
    if (list.length) {
      rows.push('-', 'Model');
      item('model', '', 'Runtime default', !route.model, () => { delete route.model; delete route.effort; });
      list.forEach(m => item('model', m.id, m.label || m.id, route.model === m.id, () => { route.model = m.id; delete route.effort; }));
    }
    if (allowed.length) {
      rows.push('-', 'Reasoning effort');
      item('effort', '', 'Runtime default', !route.effort, () => { delete route.effort; });
      allowed.forEach(e => item('effort', e, e, e === route.effort, () => { route.effort = e; }));
    }
    rows.push('-', 'Subscription only · Fast off', ['Model settings…', settings]);
    const pop = popMenu(model, rows, 'bot-route-menu');
    pop?.querySelectorAll('button').forEach((b, i) => {
      if (!radio[i]) { b.id = 'bot-model-settings'; return; }
      const [kind, value, checked] = radio[i]; b.dataset.kind = kind; b.dataset.value = value;
      b.setAttribute('role', 'menuitemradio'); b.setAttribute('aria-checked', String(checked));
    });
  }
  async function plan() {
    const turn = epoch; let projects;
    try { projects = (await api(endpoint('projects'))).projects; if (!Array.isArray(projects)) throw new Error('No project list returned.'); }
    catch (error) { if (active && turn === epoch) { notice = error.message; status(); } return; }
    if (!active || turn !== epoch) return;
    // Nothing selected by default, no mutation, no copy of chat history. Only this draft enters the review form.
    const target = await choose('Choose a project', projects.length ? 'Only the current draft will go into the plan form. Nothing is submitted yet.'
      : 'Create a project before drafting a plan. Your Bot conversation stays here.',
      projects.length ? projects.map(p => ({value: p.id, label: p.name})) : [{value:'', label:'Create a project…'}]);
    if (target === null || !active || turn !== epoch) return;
    if (target !== '' && !projects.some(p => p.id === target)) return;
    window.dispatchEvent(new CustomEvent('freehand-bot-plan', {detail: {project:target, text:field.value.trim()}}));
  }
  actions.addEventListener('click', () => {
    const pop = popMenu(actions, [['Draft a plan…', plan], ['Task Overview', () => $('open-project-workbench').click()]], 'bot-action-menu');
    if (pop) { pop.children[0].id = 'bot-plan'; pop.children[1].id = 'bot-show-tasks'; }
  });
  model.addEventListener('click', pickModel);

  const stateLabel = {queued:'Waiting for a reply…', running:'Writing a reply…', quota_limited:'Waiting for quota',
    waiting_user:'Needs your input', failed:'Reply failed', cancelled:'Cancelled', waiting_resource:'Waiting for the runtime'};
  function drawRow(row) {
    let node;
    if (row.role === 'user') {
      node = userNode({text:row.text}, true);
      const state = stateLabel[row.status];
      if (state || row.reason) {
        const msg = el('div', 'bot-turn-state');
        if (state) msg.append(el('span', ['running','queued'].includes(row.status) ? 'bot-pending' : '', state));
        if (row.reason) msg.append(el('span', 'raw', row.reason));
        if (row.status === 'quota_limited' && row.task_id) msg.append(button('Retry when ready', () => write('main-chat-retry',{task_id:row.task_id}), 'quiet'));
        node.append(msg);
      }
    } else {
      // Text-only Bot replies cannot resolve paths or images against a background session's filesystem.
      node = sayNode(row.text, 'say', null);
      for (const path of node.querySelectorAll('.file-link')) path.replaceWith(el('code','',path.querySelector('.file-open')?.textContent || ''));
      const at = typeof row.created === 'number' ? row.created * (row.created < 1e11 ? 1000 : 1) : Date.parse(row.created);
      answerFoot(node, null, Number.isFinite(at) ? at : 0);
    }
    node.dataset.cursor = row.cursor; return node;
  }
  const older = button('Earlier messages', () => read(true)); older.id = 'bot-older';
  function render(rows, hasMore, prepend) {
    const top = log.scrollTop, height = log.scrollHeight;
    const stick = !loaded || pin || height - top - log.clientHeight < 40;
    if (!loaded || prepend || !entries.size) earlier = hasMore && Number.isSafeInteger(rows[0]?.cursor) ? rows[0].cursor : null;
    for (const row of rows) {
      if (!Number.isSafeInteger(row.cursor) || typeof row.text !== 'string' || !['assistant','user'].includes(row.role)) continue;
      const fingerprint = JSON.stringify(row), prev = entries.get(row.cursor);
      if (prev?.fingerprint === fingerprint) continue;
      log.querySelector('.welcome')?.remove();
      const node = drawRow(row);
      if (prev) prev.node.replaceWith(node);
      else {
        const next = [...log.querySelectorAll(':scope > [data-cursor]')].find(n => Number(n.dataset.cursor) > row.cursor);
        log.insertBefore(node, next || null); if (loaded && !prepend) freshly(node);
      }
      entries.set(row.cursor, {fingerprint, node});
    }
    if (!entries.size && !log.querySelector('.welcome')) log.append(welcome(false, true));
    if (earlier !== null && !older.isConnected) log.prepend(older);
    if (earlier === null) older.remove();
    if (prepend) log.scrollTop = top + log.scrollHeight - height;
    else if (stick) log.scrollTop = log.scrollHeight;
    pin = false;
  }
  async function read(prepend = false) {
    if (!visible() || (prepend && earlier === null)) return;
    if (loading) { if (!prepend) wantRead = true; return; }
    const run = epoch; loading = true; older.disabled = true;
    try {
      const data = await api(endpoint('main-chat') + (prepend ? '?before=' + encodeURIComponent(earlier) : ''));
      if (run !== epoch || !visible()) return;
      if (!Array.isArray(data.messages)) throw new Error('No message history returned.');
      const wasLoaded = loaded;
      render(data.messages, data.has_more, prepend); loaded = true; readError = ''; status();
      if (wasLoaded && !prepend && data.messages.some(row => row.role === 'assistant' && row.cursor > announced)) announce('The model is done.');
      announced = Math.max(announced, ...data.messages.filter(row => Number.isSafeInteger(row.cursor)).map(row => row.cursor));
    } catch (err) { if (run === epoch && active) { readError = err.message; status(); } }
    finally { loading = false; older.disabled = false; if (wantRead) { wantRead = false; void read(); } }
  }
  let announced = 0;
  async function write(name, payload) {
    if (!active || writing) return;
    writing = true; notice = ''; drawSend(); status();
    try {
      const result = await api(endpoint(name), payload);
      if (name === 'main-chat') {
        if (field.value.trim() === payload.text) { field.value = ''; save(); }
        request = null; pin = true;
      }
      notice = result.reason || '';
      if (active) { await read(); if (document.activeElement === $('send') || document.activeElement === document.body) field.focus(); }
    } catch (error) {
      // Retain the same id for deliberate manual retry of this exact turn; never resend on polling/navigation.
      notice = error.message;
    } finally { writing = false; if (active) { drawSend(); status(); } }
  }
  function send() {
    const text = field.value.trim(); if (!active || !text || writing || $('send').disabled) return;
    if (Array.from(text).length > 12000) { notice = 'Messages can contain up to 12,000 characters.'; status(); return; }
    const safe = hasCaps ? route : {runtime:'claude'}, routing = {runtime:safe.runtime || 'claude',
      ...(safe.model ? {model:safe.model} : {}), ...(safe.effort ? {effort:safe.effort} : {})};
    const signature = JSON.stringify([text, routing]);
    if (request?.signature !== signature) request = {signature, id:crypto.randomUUID()};
    void write('main-chat', {text, request_id:request.id, ...routing});
  }
  field.addEventListener('input', save);
  field.addEventListener('keydown', event => {
    if (event.key !== 'Enter' || composing(event) || event.shiftKey) return;
    event.preventDefault(); send();
  });
  field.addEventListener('paste', event => { if (event.clipboardData?.files?.length) { event.preventDefault(); textOnlyNotice(); } });
  function open(focus = true) {
    if (active) return; active = true; epoch++; closeMenus(); hidePopup();
    for (const n of [log, field, actions, model, $('bot-hint')]) n.hidden = false;
    $('input').hidden = true;
    drawModel(); drawSend(); fitComposerInput(field); status();
    if (focus) field.focus({preventScroll:true});
    void refreshCaps(); void read();
  }
  function close() {
    if (!active) return; active = false; epoch++; closeMenus();
    for (const n of [log, field, actions, model, $('bot-hint')]) n.hidden = true;
    $('input').hidden = false; $('bot-notice').hidden = true; delete $('bot-notice').dataset.text;
    delete $('send').dataset.botIcon; drawSendButton();
  }
  $('dialog').addEventListener('close', () => { if (active && $('dialog').classList.contains('settings')) void refreshCaps(); });
  document.addEventListener('visibilitychange', () => { if (visible()) void read(); });
  setInterval(() => { if (visible()) void read(); }, 2500);
  window.freehandBotConversation = {get active() { return active; }, open, close, drawSend, send, textOnlyNotice, refreshCaps};
})();
