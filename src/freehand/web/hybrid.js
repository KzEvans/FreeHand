// This view only changes runtime state after an explicit form submission or task control.
// Zoom, layout, filtering and ordinary inspection never dispatch model or tool work.
(() => {
  "use strict";
  const ROOT = "", W = 226, H = 79, DX = 282, DY = 106;
  const labels = {
    queued: "待开始", pending: "待开始", running: "执行中", waiting_user: "等待用户",
    waiting_resource: "等待资源", waiting_dependency: "等待依赖", quota_limited: "等待额度",
    paused: "已暂停", partial: "部分完成", cancel_requested: "取消中", cancelled: "已取消",
    failed: "失败", verified: "已验收", completed: "已完成", succeeded: "成功", complete: "已完成"
  };
  const statusText = s => labels[s] || String(s || "状态未知");
  const planLabel = {pending:"待审阅", approved:"已批准", rejected:"已驳回"};
  const workerMode = mode => mode === "text" ? "无工具 · 批准后可调度"
    : mode === "workflow" ? "本机工具流程 · 批准后自动调度"
    : mode === "manual" ? "手动任务 · 需另行确认" : "执行方式未确认";
  const workerStatus = (task, mode) => task?.status === "partial" ? "待人工验收"
    : mode==="workflow" && task?.status==="verified" ? "已完成规则核对" : statusText(task?.status);
  const automatic = node => node.mode==="text" || node.mode==="workflow";
  const planRequiresReview = plan => plan.nodes.some(node=>node.workflow?.mutating===true);
  const memoryStatus = {pending:"待审阅", publishing:"待核对保存结果", applied:"已发布", rejected:"已驳回",
    dismissed:"已停止审阅", proposed:"候选", verified:"已验收", confirmed:"已确认", hypothesis:"假设"};
  const memoryCategory = {decision:"决定", evidence:"证据", fact:"事实", hypothesis:"假设", preference:"偏好",
    role:"角色", skill:"技能"};
  const key = s => String(s == null ? "" : s);
  function edgeData(data) {
    const tasks = data.tasks || [], ids = new Set(tasks.map(t => key(t.id)));
    const children = new Map([[ROOT, []]]), taskBy = new Map(), parentOf = new Map();
    for (const t of tasks) {
      const id = key(t.id);
      if (!id || taskBy.has(id)) continue;
      const p = key(t.parent_id);
      taskBy.set(id, t); parentOf.set(id, p && p !== id && ids.has(p) ? p : ROOT);
      children.set(id, []);
    }
    for (const [id, parent] of parentOf) children.get(parent).push(id);
    return {children, taskBy, parentOf};
  }
  function ageMs(t) {
    if (typeof t === "number") return t < 1e11 ? t * 1000 : t;
    return Date.parse(t);
  }
  function labelDate(t) {
    const n = ageMs(t);
    return Number.isFinite(n) ? new Date(n).toLocaleString("zh-CN", {hour12:false}) : "";
  }
  function scene(data, filter = {}, folded = new Set(), now = Date.now()) {
    const {children, taskBy, parentOf} = edgeData(data);
    const needle = String(filter.q || "").trim().toLocaleLowerCase();
    const restricted = Boolean(needle || filter.status || filter.role || filter.days);
    const visible = new Set([ROOT]), matches = new Set();
    for (const [id, t] of taskBy) {
      if (needle && ![id, t.title || ""].some(x => x.toLocaleLowerCase().includes(needle))) continue;
      if (filter.status && filter.status !== t.status) continue;
      if (filter.role && filter.role !== (t.role || "")) continue;
      if (filter.days && !(ageMs(t.updated || t.created) >= now - Number(filter.days) * 86400000)) continue;
      matches.add(id);
      for (let x = id; x && !visible.has(x); x = parentOf.get(x)) visible.add(x);
    }
    const rows = [], pos = new Map(), stack = [[ROOT, 0, false]], visited = new Set();
    let slot = 0, maxDepth = 0;
    while (stack.length) {
      const [id, depth, exit] = stack.pop(), kids = children.get(id) || [];
      if (exit) {
        const childYs = kids.filter(x => pos.has(x)).map(x => pos.get(x).y);
        const y = childYs.length ? (childYs[0] + childYs[childYs.length - 1]) / 2 : 35 + slot++ * DY;
        pos.set(id, {x: 35 + depth * DX, y});
        continue;
      }
      if (visited.has(id) || !visible.has(id)) continue;
      visited.add(id); maxDepth = Math.max(depth, maxDepth);
      rows.push({id, depth, matched: matches.has(id), childCount:kids.length});
      stack.push([id, depth, true]);
      if (restricted || !folded.has(id)) {
        for (let i = kids.length - 1; i >= 0; --i) stack.push([kids[i], depth+1, false]);
      }
    }
    const hierarchy = rows.filter(r => r.id && pos.has(parentOf.get(r.id)))
      .map(r => [parentOf.get(r.id), r.id]);
    const dependencies = (data.dependencies || [])
      .map(d => [key(d.depends_on), key(d.task_id)]).filter(([a,b]) => pos.has(a) && pos.has(b));
    return {rows, pos, hierarchy, dependencies, taskBy, restricted, matches, parentOf, children,
      width:maxDepth * DX + W + 70, height:Math.max(170, slot * DY + 54)};
  }
  function safeHref(value) {
    try { const u = new URL(value); return ["https:", "http:"].includes(u.protocol) ? u.href : null; }
    catch { return null; }
  }
  if (typeof module !== "undefined" && module.exports) module.exports = {scene, safeHref, statusText};
  if (typeof document === "undefined") return;

  const embedded = window.parent !== window && new URLSearchParams(location.search).get("embedded") === "1";
  if (embedded) document.documentElement.dataset.embedded = "true";
  let shellPane = null, taskDetail = false, indexRead = 0;
  const mainThread = "@main";
  const indexModes = {
    tasks:["task-overview","任务全景","跨项目查看最近更新的任务；点任务进入所在项目。","还没有任务。"],
    library:["library-index","资料库","只显示已登记的产物，不扫描其他本地文件。","还没有已登记的资料。"],
    members:["member-index","成员","主 Bot 负责与你对接。下方显示按项目登记、仍可指派的角色。","还没有项目成员。"],
  };
  const botVisible = () => shellPane === "bot";
  const paneVisible = () => !document.hidden && !(embedded && window.frameElement?.closest("[hidden]"));


  const $ = id => document.getElementById(id);
  const el = (tag, text, cls) => {
    const n = document.createElement(tag);
    if (text != null) n.textContent = String(text);
    if (cls) n.className = cls;
    return n;
  };
  const ns = (tag, attrs = {}, txt) => {
    const n = document.createElementNS("http://www.w3.org/2000/svg", tag);
    for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, String(v));
    if (txt != null) n.textContent = String(txt);
    return n;
  };
  const option = (v, title) => new Option(title, v);
  const limited = (s, n) => {
    const chars = [...String(s || "")]; return chars.length > n ? chars.slice(0,n-1).join("")+"…" : chars.join("");
  };
  const ui = {
    projects:[], project:null, selected:ROOT, board:null, drawn:null, caps:[], snap:"", epoch:0, read:0,
    after:null, formPending:false, pending:false, suppress:false, pausedRefresh:false, modalProject:null,
    folded:new Set(), positions:{}, camera:null, list:matchMedia("(max-width:660px)").matches, viewUserSet:false,
    direct:null, directObserver:null, chat:null, chatWrites:new Set(),
  };
  const known = id => ui.board?.tasks?.some(t => key(t.id) === key(id));
  function prefsKey() { return "freehand:hybrid:layout:v1:"+ui.project; }
  function saveView() {
    if (!ui.project) return;
    try {
      localStorage.setItem(prefsKey(), JSON.stringify({
        folded:[...ui.folded], positions:ui.positions, camera:ui.camera, list:ui.viewUserSet ? ui.list : null
      }));
    } catch { /* storage may be disabled */ }
  }
  function restoreView() {
    let o = {};
    try { o = JSON.parse(localStorage.getItem(prefsKey()) || "{}"); } catch { /* no saved layout */ }
    ui.folded = new Set(Array.isArray(o?.folded) ? o.folded.filter(v => typeof v==="string") : []);
    ui.positions = Object.create(null);
    for (const [id,p] of Object.entries(o?.positions || {})) {
      if (p && [p.x,p.y].every(v => Number.isFinite(v) && Math.abs(v) <= 1e6)) ui.positions[id] = p;
    }
    const c = o?.camera;
    ui.camera = c && [c.x,c.y,c.scale].every(Number.isFinite) && c.scale >= .05 && c.scale <= 3 ? c : null;
    ui.viewUserSet = typeof o?.list === "boolean";
    ui.list = ui.viewUserSet ? o.list : matchMedia("(max-width:660px)").matches;
  }
  async function api(path, data) {
    const headers = {...(window.freehandAuthHeaders?.() || {})};
    if (data !== undefined) headers["Content-Type"] = "application/json";
    const r = await fetch("/api/hybrid/" + path, {
      method:data === undefined ? "GET" : "POST", headers, cache:"no-store", redirect:"error",
      ...(data !== undefined ? {body:JSON.stringify(data)} : {})
    });
    const result = await r.json().catch(() => ({}));
    if (!r.ok) {
      if (r.status === 401 || (r.status === 403 && !result.error)) {
        throw new Error("此会话未获授权。请从 Freehand 启动时提供的本机链接重新打开。");
      }
      throw new Error(result.error || result.message || "请求未完成（HTTP " + r.status + "）。");
    }
    return result;
  }
  function report(message, error = false) {
    $("notice-text").textContent = message; $("notice").classList.toggle("error", error); $("notice").hidden = false;
  }
  function connection(ok) {
    $("sync").dataset.ok = String(ok); $("sync").textContent = ok ? "已连接" : "已断开 · 显示最后一次记录";
    $("add-task").disabled = !ui.project || !ok || !ui.board;
    $("open-chat").disabled = !ui.project || !ok || !ui.board;
  }
  function renderBot() {
    if (!embedded) return;
    const inline = botVisible(), index = !inline && (shellPane !== "tasks" || !taskDetail);
    $("bot-pane").hidden = !inline;
    $("global-index").hidden = !index;
    $("task-pane").hidden = inline || index;
    $("project-mast").hidden = inline || index;
    $("bot-empty").hidden = $("chat-dialog").open;
    $("chat-dialog").hidden = !inline;
    if (inline && !$("chat-dialog").open && !$("dialog").open) openChat();
    $("bot-empty").hidden = $("chat-dialog").open;
  }
  async function openTaskDetail(id, task=null) {
    if (!id) return;
    taskDetail=true;
    $("project").value=id;
    renderBot();
    if (ui.project !== id) await switchProject(id);
    if (task && ui.project===id && known(task)) reveal(task);
    viewbox();
  }
  async function updateIndex(mode, quiet=false) {
    if (!mode || mode==="bot" || (mode==="tasks" && taskDetail)) return;
    const ticket=++indexRead;
    const [endpoint,title,help,empty]=indexModes[mode];
    $("index-title").textContent=title;
    $("index-help").textContent=help;
    $("index-new-project").hidden=mode!=="tasks";
    const rows=$("index-rows");
    if (!quiet) rows.replaceChildren(el("p","正在读取…","muted"));
    try {
      const {items,has_more}=await api(endpoint);
      if (ticket!==indexRead || shellPane!==mode || (mode==="tasks" && taskDetail)) return;
      const signature=JSON.stringify([mode,items,has_more,mode==="tasks"?ui.projects:[]]);
      if (quiet && (rows.dataset.signature===signature || rows.contains(document.activeElement))) return;
      rows.dataset.signature=signature;
      rows.replaceChildren();
      if (mode==="members") {
        const root=el("article",null,"index-entry");
        root.append(el("strong","主 Bot"),el("span","全局对接 · 跨项目会话","muted"));
        rows.append(root);
      }
      if (mode==="tasks" && ui.projects.length) {
        const projects=el("div",null,"index-projects");
        for (const p of ui.projects) projects.append(bttn(p.name,()=>openTaskDetail(p.id)));
        rows.append(projects);
      }
      if (!items.length) rows.append(el("p",empty,"muted"));
      for (const item of items) {
        const row=el("article",null,"index-entry");
        if (mode==="tasks") row.append(bttn(item.title,()=>openTaskDetail(item.project_id,item.id)),
          el("span",[item.project_name,statusText(item.status),item.role].filter(Boolean).join(" · "),"muted"));
        else if (mode==="library") row.append(
          bttn(item.path||item.id, async ()=>{
            if (ui.project!==item.project_id) await switchProject(item.project_id);
            if (shellPane===mode && ui.project===item.project_id) artifactManifest(item.task_id,item.id);
          }),
          el("span",[item.project_name,item.version?.slice(0,16)].filter(Boolean).join(" · "),"muted"));
        else row.append(el("strong",item.name),
          el("span",[item.project_name,item.kind==="temporary"?"临时角色":"固定角色",item.preferred_model].filter(Boolean).join(" · "),"muted"));
        rows.append(row);
      }
      if (has_more) rows.append(el("p","已显示最近 200 条；可进入项目查看更多。","muted"));
    } catch(e) {
      if (!quiet && ticket===indexRead && shellPane===mode) rows.replaceChildren(el("p",e.message,"muted"));
    }
  }
  function selectShellPane() {
    const mode = window.frameElement?.dataset.pane;
    if (mode !== "bot" && !Object.hasOwn(indexModes,mode)) return;
    const changed = mode !== shellPane;
    shellPane = mode;
    document.documentElement.dataset.pane = mode;
    if (changed && $("dialog").open && !ui.formPending) $("dialog").close();
    if (changed && $("plan-destination").open) $("plan-destination").close();
    renderBot();
    if (mode==="tasks" && taskDetail) {
      viewbox();
      if (ui.direct && !ui.direct.sent) render();
    } else if (mode!=="bot") updateIndex(mode);
    else if (changed && chatIsCurrent(ui.chat)) readChat(ui.chat);
  }
  function busyControls() {
    const locked = ui.pending || ui.formPending;
    $("submit").disabled = locked;
    $("dismiss").disabled = ui.formPending;
    $("reject-plan").disabled = locked;
    $("refresh").disabled = locked;
    for (const b of document.querySelectorAll("#inspector button[data-mutation]")) {
      b.disabled = locked || $("sync").dataset.ok !== "true";
    }
  }
  function dictOptions(id, all, vals, label) {
    const n = $(id), current = n.value;
    n.replaceChildren(option("", all), ...[...new Set(vals.filter(Boolean))].sort()
      .map(v => option(v,label ? label(v) : v)));
    if ([...n.options].some(x=>x.value===current)) n.value=current;
  }
  async function loadProjects(wanted = ui.project) {
    const epoch = ++ui.epoch;
    try {
      const data = await api("projects");
      if (epoch !== ui.epoch) return;
      ui.projects = data.projects || [];
      const preferred = ui.projects.find(p => key(p.id) === key(wanted)) || ui.projects[0];
      $("project").replaceChildren(...(ui.projects.length ? ui.projects.map(p=>option(key(p.id),p.name))
        : [option("","尚无项目")]));
      $("project").disabled = !ui.projects.length;
      if (preferred) {
        $("project").value = key(preferred.id);
        if (key(preferred.id) !== ui.project) await switchProject(key(preferred.id));
        else await loadBoard();
      } else {
        if (!embedded) closeChat();
        ui.project = null; ui.board = null; ui.selected=ROOT; connection(true); render();
      }
    } catch (e) {
      if (epoch !== ui.epoch) return;
      connection(false); report(e.message,true); render();
    }
    if (embedded) updateIndex(shellPane);
  }
  async function switchProject(id) {
    if (!embedded) closeChat();
    ++ui.epoch; ++ui.read; ui.project = id; ui.board = null; ui.snap=""; ui.selected=ROOT;
    ui.direct=null;
    for (const k of ["search","status-filter","role-filter","time-filter"]) $(k).value="";
    restoreView(); render(); await loadBoard();
  }
  async function loadBoard() {
    if (!ui.project) return;
    const id = ui.project, epoch = ui.epoch, request = ++ui.read;
    try {
      const data = await api("board?project_id="+encodeURIComponent(id));
      if (id !== ui.project || epoch !== ui.epoch || request !== ui.read) return;
      if (key(data.project?.id) !== id || !Array.isArray(data.tasks)) throw new Error("项目数据未完整返回。");
      const snap = JSON.stringify(data), wasOff = $("sync").dataset.ok!=="true";
      connection(true); ui.board=data;
      if (snap !== ui.snap || wasOff) {
        ui.snap = snap;
        if (ui.selected && !known(ui.selected)) ui.selected=ROOT;
        dictOptions("status-filter","全部状态",data.tasks.map(t=>t.status),statusText);
        dictOptions("role-filter","全部负责人",data.tasks.map(t=>t.role));
        render();
      }
    } catch (e) {
      if (id !== ui.project || epoch !== ui.epoch || request !== ui.read) return;
      const wasOn=$("sync").dataset.ok!=="false"; connection(false); if (wasOn) report(e.message,true); render();
    }
  }
  async function capabilities() {
    try { const d = await api("capabilities"); ui.caps = d.runtimes || []; }
    catch { ui.caps=[]; }  // Capability lookup is advisory; no optimistic guesses about models or quotas.
    if (chatIsCurrent(ui.chat)) updateChatModelOptions();
    if (ui.after?.type==="bot" && $("dialog").open) textRouting($("f-runtime"),$("f-model"),$("f-effort"));
  }
  function filterSpec() {
    return {q:$("search").value, status:$("status-filter").value,role:$("role-filter").value,days:$("time-filter").value};
  }
  function bttn(label, fn, cls = "", mutation = false) {
    const b = el("button",label,cls); b.type="button";
    if (mutation) b.dataset.mutation="1";
    b.addEventListener("click", fn);
    return b;
  }
  function centerpoint() {
    const r = $("map").getBoundingClientRect();
    return {w:Math.max(100,r.width),h:Math.max(100,r.height)};
  }
  function viewbox() {
    if (!ui.camera || !ui.board) return;
    const {w,h}=centerpoint(); const c=ui.camera;
    $("map").setAttribute("viewBox", [c.x-w/(2*c.scale),c.y-h/(2*c.scale),w/c.scale,h/c.scale].join(" "));
  }
  function fit(save = true) {
    if (!ui.drawn || ui.list) return;
    const {pos} = ui.drawn;
    if (!pos.size) return;
    let x=Infinity,y=Infinity,xx=-Infinity,yy=-Infinity;
    for (const p of pos.values()) { x=Math.min(x,p.x); y=Math.min(y,p.y); xx=Math.max(xx,p.x+W); yy=Math.max(yy,p.y+H); }
    const {w,h}=centerpoint();
    const k = Math.max(.05,Math.min(1.15,(w-48)/Math.max(1,xx-x),(h-90)/Math.max(1,yy-y)));
    ui.camera = {x:(x+xx)/2, y:(y+yy)/2 + 12/k, scale:k}; viewbox(); if (save) saveView();
  }
  function jump(id) {
    const target=ui.drawn?.pos.get(id);
    if (target && !ui.list) {
      ui.camera={x:target.x+W/2,y:target.y+H/2,scale:Math.max(.8,ui.camera?.scale || 1)};
      viewbox(); saveView();
    } else if (ui.list) {
      [...$("tree").querySelectorAll("button[data-id]")].find(n=>n.dataset.id===id)?.scrollIntoView({block:"nearest"});
    }
  }
  function zoom(f) {
    if (!ui.camera) return;
    ui.camera.scale=Math.min(3,Math.max(.05,ui.camera.scale*f)); viewbox(); saveView();
  }
  function nodeText(row) {
    const t=ui.drawn.taskBy.get(row.id);
    const att=(ui.board.attempts||[]).filter(a=>key(a.task_id)===row.id);
    const active=att.find(a=>a.id===t?.active_attempt) || att[att.length-1];
    const childTag= row.childCount ? (ui.folded.has(row.id) && !ui.drawn.restricted ? "▸ " : "▾ ") : "";
    if (!t) return [childTag+"项目", ui.board.project.name, (ui.board.tasks.length)+" 个任务"];
    const meta=[t.role || "未分派", active?.model || active?.runtime].filter(Boolean).join(" · ");
    return [childTag+statusText(t.status), t.title || t.id, meta];
  }
  function shape() {
    const g=ui.drawn, svg=$("map");
    const defs=ns("defs"),marker=ns("marker",{id:"dep-arrow",viewBox:"0 0 9 9",refX:8,refY:4.5,
      markerWidth:6,markerHeight:6,orient:"auto-start-reverse"});
    marker.append(ns("path",{d:"M0,0 L9,4.5 L0,9 z",class:"dep-tip"})); defs.append(marker);
    const frag=document.createDocumentFragment(); frag.append(defs);
    for (const [a,b] of g.hierarchy) {
      const p=g.pos.get(a),q=g.pos.get(b),m=(p.x+W+q.x)/2;
      frag.append(ns("path",{class:"link",d:`M${p.x+W} ${p.y+H/2} C ${m} ${p.y+H/2}, ${m} ${q.y+H/2}, ${q.x} ${q.y+H/2}`}));
    }
    if ($("show-deps").checked) for (const [a,b] of g.dependencies) {
      const p=g.pos.get(a),q=g.pos.get(b),mx=Math.max(p.x+W,q.x+W)+31;
      frag.append(ns("path",{class:"link dep", "marker-end":"url(#dep-arrow)",
        d:`M ${p.x+W} ${p.y+H*.69} C ${mx} ${p.y+H*.69}, ${mx} ${q.y+H*.69}, ${q.x+W+2} ${q.y+H*.69}`}));
    }
    for (const row of g.rows) {
      const [kind,title,meta]=nodeText(row), p=g.pos.get(row.id), active=row.id===ui.selected;
      const cls="node"+(!row.id?" root":"")+(active?" active":"")+(row.id&&!row.matched?" is-context":"");
      const n=ns("g",{class:cls,role:"button",tabindex:"0","aria-label":title+"，"+kind,
        "aria-pressed":String(active),"data-id":row.id,transform:`translate(${p.x} ${p.y})`});
      n.append(ns("title",{},[title,kind,meta].join(" · ")),ns("rect",{width:W,height:H,rx:10,class:"node-card"}));
      const s=key(g.taskBy.get(row.id)?.status);
      if (row.id) n.append(ns("circle",{cx:17,cy:16,r:3.5,class:"node-led "+(s.startsWith("waiting_")?"wait":s)}));
      n.append(ns("text",{x:row.id?26:14,y:21,class:"node-kind"},kind),
        ns("text",{x:14,y:45,class:"node-title"},limited(title,14)),ns("text",{x:14,y:65,class:"node-meta"},limited(meta,23)));
      frag.append(n);
    }
    svg.replaceChildren(frag);
  }
  function treeView() {
    const frag=document.createDocumentFragment();
    for (const row of ui.drawn.rows) {
      const [kind,title]=nodeText(row), line=el("div",null,"tree-line");
      const b=bttn("",()=>select(row.id));
      b.dataset.id=row.id; b.setAttribute("aria-pressed",String(row.id===ui.selected));
      if (row.id===ui.selected) b.classList.add("active");
      const indent=el("span","· ".repeat(Math.min(row.depth,9)),"prefix");
      indent.setAttribute("aria-hidden","true");
      b.append(indent,el("span", title,"tree-title"),el("span",kind,"tag")); line.append(b); frag.append(line);
    }
    $("tree").replaceChildren(frag);
  }
  function select(id, locate = false) {
    ui.selected=id; render();
    if (locate) jump(id);
  }
  function render() {
    const b=ui.board, total=b?.tasks?.length ?? 0;
    $("project-title").textContent=b?.project?.name || "项目工作台";
    $("subtitle").textContent=b ? "任务按项目归档。实线表示归属，虚线箭头指向依赖它的任务。"
      : "以项目为起点，查看任务、执行记录和交付证据。";
    $("summary").replaceChildren();
    const count = pred => (b?.tasks || []).filter(t=>pred(t.status)).length;
    for (const [v,label] of [[total,"全部任务"],[count(s=>s==="running"),"执行中"],
      [count(s=>s==="quota_limited"||String(s).startsWith("waiting_")),"等待中"],
      [count(s=>s==="verified"),"已验收"]]) {
      const stat=el("span",null,"stat"); stat.append(el("b",b ? v : "—"),document.createTextNode(label)); $("summary").append(stat);
    }
    const filters=filterSpec(); const focus=document.activeElement;
    const focusID = focus?.dataset?.id, beforeFocus=focus?.closest("#map, #tree");
    const g=b ? scene(b,filters,ui.folded) : null; ui.drawn=g;
    if (g) for (const id of g.pos.keys()) if (ui.positions[id]) g.pos.set(id,ui.positions[id]);
    const noMatch=Boolean(g?.restricted && !g.matches.size), hasScene=Boolean(b) && !noMatch;
    $("map-wrap").hidden=!hasScene || ui.list; $("tree").hidden=!hasScene || !ui.list;
    $("canvas-bottom").hidden=!hasScene || ui.list; $("empty").hidden=hasScene;
    $("clear").hidden = !(filters.q || filters.role || filters.days || filters.status);
    $("view").setAttribute("aria-pressed",String(ui.list)); $("view").textContent=ui.list?"切换到导图":"层级列表";
    $("add-task").disabled=!b || $("sync").dataset.ok!=="true";
    $("open-chat").disabled=!b || $("sync").dataset.ok!=="true";
    if (!hasScene) {
      const offline=$("sync").dataset.ok==="false";
      const ready=$("sync").dataset.ok==="true";
      $("empty-title").textContent=noMatch?"没有匹配的任务":offline?"本机服务未连接":ui.project || !ready?"正在加载项目":"从一个项目开始";
      $("empty-copy").textContent=noMatch?"清除条件后可查看项目的完整层级。":offline?"恢复连接后可继续查看任务。":
        ui.project || !ready?"":"先建立项目，再把任务、要求与产物放到同一张图上。";
      $("empty-action").hidden=!noMatch && (!ready || Boolean(ui.project));
      $("empty-action").textContent=noMatch?"清除筛选":"新建第一个项目";
    } else {
      if (ui.list) treeView(); else {
        shape();
        if (!ui.camera) fit(false); else viewbox();
      }
    }
    if (beforeFocus && focusID != null && hasScene) {
      const scope=ui.list?$("tree"):$("map");
      [...scope.querySelectorAll("[data-id]")].find(n=>n.dataset.id===focusID)?.focus({preventScroll:true});
    }
    inspector(); busyControls(); renderBot();
  }
  function block(host, label, entries) {
    host.append(el("h4",label)); const ul=el("ul");
    for(const n of entries) { const li=el("li"); if (n instanceof Node) li.append(n); else li.textContent=String(n); ul.append(li); }
    host.append(ul);
  }
  function dataRow(parent,k,v) {
    if (v==null || v==="") return;
    const d=el("div",null,"datum"); d.append(el("span",k,"datum-label"),el("span",v)); parent.append(d);
  }
  function plans() { return (ui.board?.plans || []).filter(p=>p?.id && Array.isArray(p.nodes)); }
  function planFor(id) {
    return plans().find(p=>key(p.origin_task_id)===id || Object.values(p.task_ids||{}).includes(id));
  }
  function canDispatch(plan) {
    if (plan.status!=="approved") return false;
    const tasks=ui.drawn.taskBy, ids=plan.task_ids||{};
    if (Object.values(ids).some(id=>["running","cancel_requested"].includes(tasks.get(key(id))?.status))) return false;
    return plan.nodes.some(node=>automatic(node)
      && (node.mode==="workflow" ? ["queued","waiting_resource"] : ["queued","quota_limited"])
        .includes(tasks.get(key(ids[node.id]))?.status)
      && (node.depends_on||[]).every(d=>tasks.get(key(ids[d]))?.status==="verified"));
  }
  function dispatchNote(result, verb) {
    const d=result?.dispatch||{}, started=d.started?.length||0, held=d.held||[];
    if (started || held.length) return verb+`。已启动 ${started} 项；暂缓 ${held.length} 项。`
      +(held[0]?.reason ? " "+held[0].reason : "");
    return verb+"。没有可立即启动的自动任务。";
  }
  function presentDirect(plan, item, outline) {
    const armed=ui.direct;
    if (!armed || armed.sent || planRequiresReview(plan) || !Number.isInteger(plan.revision) || !plan.digest) return;
    function visible(n) {
      const r=n.getBoundingClientRect();
      return r.width>0 && r.height>0 && n.contains(document.elementFromPoint(r.x+r.width/2,r.y+r.height/2));
    }
    function afterPaint() {
      requestAnimationFrame(()=>requestAnimationFrame(async ()=>{
        if (ui.direct!==armed || armed.sent || ui.pending || armed.project!==ui.project || ui.selected!==ROOT
          || !item.isConnected || !paneVisible() || $("dialog").open || !visible(item.querySelector("h5"))
          || !visible(outline.firstElementChild)) return;
        armed.sent=true; ui.pending=true; busyControls(); ui.directObserver?.disconnect();
        try {
          const r=await api("plan-presented",{project_id:armed.project,plan_id:plan.id,
            revision:plan.revision,digest:plan.digest});
          if (ui.project===armed.project) { report(dispatchNote(r,"计划已展示并提交调度")); await loadBoard(); }
        } catch(e) {
          if (ui.project===armed.project) report(e.message+" 请刷新后手动审阅，不会自动重试。",true);
        } finally {
          if (ui.direct===armed) ui.direct=null;
          ui.pending=false; busyControls();
          if (item.isConnected) render();
        }
      }));
    }
    if (typeof IntersectionObserver!=="undefined") {
      ui.directObserver=new IntersectionObserver(afterPaint,{threshold:[0,.5,1]});
      ui.directObserver.observe(item.querySelector("h5")); ui.directObserver.observe(outline.firstElementChild);
    }
    if (!armed.scrolled) {
      armed.scrolled=true; item.scrollIntoView({block:"start"});
    }
    afterPaint();
  }
  function projectPlans(host) {
    const rows=plans().sort((a,b)=>ageMs(b.updated) - ageMs(a.updated));
    const planner=[...ui.board.tasks].reverse().find(t=>key(t.id).startsWith("bot-"));
    const section=el("section",null,"plans"), heading=el("h4","主 bot 计划");
    heading.id="plan-heading"; section.setAttribute("aria-labelledby",heading.id); section.append(heading);
    if (planner && !rows.some(p=>key(p.origin_task_id)===key(planner.id))) {
      const msg=el("p","最近规划请求："+statusText(planner.status),"muted");
      section.append(msg,bttn("查看规划请求",()=>reveal(key(planner.id))));
    }
    if (!rows.length && !planner) section.append(el("p","先生成草案，核对任务与依赖后再批准。","muted"));
    const pending=rows.filter(p=>p.status==="pending"), history=rows.filter(p=>p.status!=="pending");
    function card(plan) {
      const item=el("article",null,"plan-card"), title=el("h5",plan.title || "未命名计划"), actions=el("div",null,"actions");
      item.dataset.planId=key(plan.id); item.dataset.planStatus=key(plan.status);
      const state=el("span",planLabel[plan.status]||"状态未确认","tag");
      const mode=plan.nodes.filter(automatic).length;
      item.append(state,title,el("p",`${plan.nodes.length} 项 · ${mode} 项可自动调度`,"kind"));
      const pending=plan.status==="pending", manualReview=planRequiresReview(plan);
      if (manualReview) item.append(el("p",pending?"包含写入 · 必须手动审阅":"包含已审阅的写入步骤","kind"));
      const present=pending && !manualReview && plan.revision===1 && plan.dispatch_options?.direct===true
        && plan.nodes.length && ui.direct?.project===ui.project
        && ui.direct.task===key(plan.origin_task_id) && !ui.direct.sent;
      if (present) {
        const list=el("ol",null,"direct-outline"), nodes=new Map(plan.nodes.map(n=>[n.id,n.title]));
        item.classList.add("direct-plan");
        item.append(el("p","你已选择展示后调度；只启动纯文本任务和项目中已配置的只读工具流程。","muted"));
        for (const node of plan.nodes) {
          const li=el("li",null,"direct-node");
          li.append(el("strong",node.title||node.id),el("span",workerMode(node.mode),"kind"));
          const deps=(node.depends_on||[]).map(d=>nodes.get(d)||d);
          if (deps.length) li.append(el("span","前置："+deps.join("、"),"kind"));
          for (const step of node.workflow?.steps||[]) li.append(el("p",step,"kind"));
          list.append(li);
        }
        item.append(list);
        requestAnimationFrame(()=>{if(item.isConnected)presentDirect(plan,item,list);});
      }
      const open=bttn(pending?"审阅计划":"查看计划",()=>openPlan(key(plan.id)),pending?"primary":"");
      open.dataset.openPlan="1"; open.setAttribute("aria-label",open.textContent+"："+title.textContent);
      actions.append(open); item.append(actions); return item;
    }
    for (const plan of pending) section.append(card(plan));
    if (history.length) {
      const entries=[...history]; section.append(card(entries.shift()));
      if (entries.length) {
        const archive=el("details"); archive.append(el("summary","更多已审计划（"+entries.length+"）"));
        for (const plan of entries) archive.append(card(plan));
        section.append(archive);
      }
    }
    host.append(section);
  }
  function openPlan(id) {
    // The previous dialog may be closed while its final board refresh settles. Inspection is still safe.
    if ($("dialog").open || ui.pending) return;
    const plan=plans().find(p=>key(p.id)===id);
    if (!plan) return;
    if (ui.direct?.task===key(plan.origin_task_id) && !ui.direct.sent) ui.direct=null;
    const pending=plan.status==="pending" && Number.isInteger(plan.revision) && Boolean(plan.digest);
    const dispatch=canDispatch(plan), nodes=plan.nodes, roles=new Map((ui.board.roles||[]).map(r=>[r.id,r.name]));
    const names=new Map(nodes.map(n=>[n.id,n.title])), fields=$("fields");
    const wrapper=el("section",null,"plan-preview");
    $("dialog-title").textContent=plan.title||"项目计划";
    const manualReview=planRequiresReview(plan);
    $("dialog-help").textContent=pending
      ? manualReview ? "此计划包含写入。请核对下方具体目标与路径；确认后只执行批准范围内的操作。"
        : "批准会启动符合条件的纯文本任务与下方列出的只读工具流程。手动任务不会启动。"
      : dispatch ? manualReview ? "再次调度只尝试已明确批准且依赖满足的任务，可能执行下方已批准的受限写入。"
        : "确认后只尝试已批准且依赖满足的自动任务。不走付费通道。"
        : "查看计划记录不会启动任务。工具流程只确认实际核对结果；手动任务需单独运行。";
    wrapper.append(el("span",planLabel[plan.status]||"状态未确认","tag"));
    dataRow(wrapper,"审阅版本",plan.revision); dataRow(wrapper,"内容指纹",plan.digest);
    if (known(plan.origin_task_id)) wrapper.append(bttn("查看原始规划请求",()=>{
      $("dialog").close(); reveal(key(plan.origin_task_id));
    }));
    const list=el("ol",null,"plan-nodes"), evidence=[];
    for (const node of nodes) {
      const item=el("li",null,"plan-node"), task=ui.drawn.taskBy.get(key(plan.task_ids?.[node.id]));
      item.append(el("h3",node.title||node.id),el("span",workerMode(node.mode),"tag"));
      dataRow(item,"所属节点",node.parent_id ? (names.get(node.parent_id)||node.parent_id) : "计划顶层");
      dataRow(item,"前置依赖",(node.depends_on||[]).map(d=>names.get(d)||d).join("、")||"无");
      dataRow(item,"角色",node.role_id ? roles.get(node.role_id)||node.role_id : "未指定");
      dataRow(item,"角色版本",plan.role_versions?.[node.role_id]);
      dataRow(item,"优先级",node.priority); dataRow(item,"验收条件",node.acceptance);
      item.append(el("p",node.instruction || "未提供任务要求","plan-instruction"));
      if (node.workflow) {
        dataRow(item,"工具流程",node.workflow.title);
        dataRow(item,"流程指纹",node.workflow.digest);
        dataRow(item,"操作范围",node.workflow.mutating===true?"已批准后执行受限写入":"只读");
        for (const step of node.workflow.steps||[]) {
          const row=el("div",null,"datum"), scope=el("code",step);
          scope.style.whiteSpace="pre-wrap";
          row.append(el("span","批准范围","datum-label"),scope); item.append(row);
        }
      }
      for (const id of node.artifact_ids||[]) {
        const row=el("div",null,"datum"), value=el("code",id);
        row.append(el("span","任务材料","datum-label"),value); item.append(row);
        evidence.push([id,value]);
      }
      if (task) item.append(bttn("查看任务 · "+workerStatus(task,node.mode),()=>{
        $("dialog").close(); reveal(key(task.id));
      }));
      list.append(item);
    }
    wrapper.append(list);
    if (plan.status==="approved") wrapper.append(bttn("继续这项计划",()=>{
      $("dialog").close(); showForm("bot",id);
    }));
    fields.replaceChildren(wrapper);
    $("form-error").hidden=true; $("reject-plan").textContent="驳回计划"; $("reject-plan").hidden=!pending;
    $("submit").hidden=!pending && !dispatch; $("submit").className="primary";
    $("submit").textContent=pending?(manualReview?"确认写入范围并批准":"批准并调度"):"确认调度待办";
    ui.after=pending||dispatch ? {type:pending?"plan-review":"plan-dispatch",project:ui.project,
      planId:id,revision:plan.revision,digest:plan.digest} : null;
    $("dialog").showModal(); $("dismiss").focus({preventScroll:true});
    if (evidence.length) {
      const project=ui.project;
      api("artifacts?project_id="+encodeURIComponent(project)).then(r=>{
        if (!wrapper.isConnected || !$("dialog").open || ui.project!==project) return;
        const receipts=new Map((r.artifacts||[]).filter(a=>!a.project_id || key(a.project_id)===project)
          .map(a=>[key(a.id),a]));
        for (const [id,cell] of evidence) {
          const file=receipts.get(key(id));
          if (file) {
            cell.textContent=[file.path,file.version].filter(Boolean).join(" · ")||id;
            cell.title=id;
          }
        }
      }).catch(()=>{}); // Keep the exact receipt ID even if its metadata is unavailable.
    }
  }
  function wrappedAction(action) { return () => taskControl(action); }
  function inspector() {
    const box=$("inspector"), b=ui.board;
    ui.directObserver?.disconnect(); ui.directObserver=null;
    box.replaceChildren(el("p","NODE INSPECTOR","kicker"));
    if (!b) { box.append(el("h3","项目详情"),el("p","加载项目后，在图中选择一个节点。","muted")); return; }
    const g=ui.drawn, id=ui.selected,t=g?.taskBy.get(id);
    const allEvents=b.timeline||b.events||[];
    const events=Array.isArray(allEvents)?allEvents.filter(e=>!t || key(e.task_id)===id):[];
    const nodes=g.children.get(id)||[];
    box.append(el("h3",t?.title||b.project.name),el("span",t?statusText(t.status):"项目根节点","tag"));
    if (!t) dataRow(box,"项目编号",b.project.id);
    if (!t && !b.tasks.length) box.append(el("p","还没有任务。添加第一个任务后，进展会出现在图上。","muted"));
    const nav=el("div",null,"actions");
    if (nodes.length) nav.append(bttn(ui.folded.has(id)?"展开子任务":"收起子任务",()=>{
      if(ui.folded.has(id)) ui.folded.delete(id); else ui.folded.add(id);
      saveView(); render(); if (g.restricted) report("筛选期间自动展开匹配路径；清除筛选后应用折叠状态。");
    }));
    nav.append(bttn(t?"＋ 子任务":"＋ 添加任务",()=>showForm("task"),"",true));
    if(!t) nav.append(bttn("聊天",openChat),bttn("让主 bot 拟计划",()=>showForm("bot"),"primary",true),
      bttn("仅记录留言",()=>showForm("message"),"",true), bttn("用量与时间线",projectHistory),
      bttn("项目记忆",projectMemory), bttn("项目产物",()=>artifactManifest()),
      bttn("新建固定角色",()=>showForm("role"),"",true));
    box.append(nav);
    if (t) {
      const plan=planFor(id), origin=id.startsWith("bot-"), chatTurn=id.startsWith("chat-");
      const worker=plan?.nodes?.find(n=>key(plan.task_ids?.[n.id])===id);
      dataRow(box,"负责人",t.role||"未分派"); dataRow(box,"指令版本",t.revision);
      dataRow(box,"更新",labelDate(t.updated)); dataRow(box,"任务编号",id); dataRow(box,"优先级",t.priority); dataRow(box,"等待原因",t.reason||t.wait_reason);
      if (t.instruction) { box.append(el("h4","当前要求"),el("p",t.instruction,"note-body")); }
      if (t.acceptance) { box.append(el("h4","验收条件"),el("p",t.acceptance,"note-body")); }
      const deps=(b.dependencies||[]).filter(d=>key(d.task_id)===id);
      if (deps.length) block(box,"依赖项",deps.map(d => {
        const target=g.taskBy.get(key(d.depends_on));
        return target? bttn(target.title+" · "+statusText(target.status),()=>reveal(key(target.id))) : key(d.depends_on);
      }));
      const actions=el("div",null,"actions");
      if (plan) actions.append(bttn("查看关联计划",()=>openPlan(key(plan.id))));
      if (chatTurn) {
        actions.append(bttn("查看项目聊天",openChat));
        box.append(el("p","聊天回合只生成文字，不在导图上单独运行。","muted"));
      } else if (origin) {
        actions.append(bttn("回到项目计划",()=>reveal(ROOT)));
        if (t.status==="quota_limited") actions.append(bttn("重试生成计划",()=>showForm("bot-retry"),"",true));
      } else if (worker) {
        box.append(el("p",workerMode(worker.mode)+"。已批准的要求与依赖保持原样。","muted"));
        if(t.status==="partial") box.append(el("p","已有候选输出，等你核查证据后再验收。","muted"));
      } else {
        actions.append(bttn("补充要求",()=>showForm("revise"),"",true),
          bttn("调整优先级",()=>showForm("priority"),"",true),
          bttn("指派角色",()=>showForm("assign"),"",true), bttn("新建临时角色",()=>showForm("role"),"",true));
        if(t.status==="queued") actions.append(bttn("设置依赖",()=>showForm("dependency"),"",true));
      }
      if (!origin && !chatTurn && (!worker||worker.mode==="manual")
        && !["running","cancel_requested","verified","cancelled"].includes(t.status)) {
        actions.append(bttn("运行任务",()=>showForm("run"),"primary",true));
      }
      if (!chatTurn && ["running","queued","waiting_resource","quota_limited","waiting_user"].includes(t.status)) {
        actions.append(bttn("暂停",wrappedAction("pause"),"",true));
      }
      if (!chatTurn && t.status==="paused") actions.append(bttn("继续",wrappedAction("resume"),"",true));
      if (!chatTurn && !["verified","cancelled","cancel_requested"].includes(t.status)) {
        actions.append(bttn("取消任务",()=>showForm("cancel"),"risk",true));
      }
      if (!origin && !chatTurn && t.status==="partial") {
        actions.append(bttn("记录验收",()=>showForm("verify"),"",true));
      }
      if (!origin && !chatTurn && t.status==="verified") {
        actions.append(bttn("提议项目记忆",()=>showForm("memory-candidate-stage"),"",true));
      }
      if (!origin && !chatTurn) {
        const worktree=t.worktree||(Array.isArray(b.worktrees)
          ? b.worktrees.find(w=>key(w.task_id)===id):b.worktrees?.[id]);
        if (worktree) {
          dataRow(box,"隔离目录",worktree.path); dataRow(box,"任务分支",worktree.branch);
          dataRow(box,"基线提交",worktree.base);
        } else if (!worker || worker.mode==="manual") {
          actions.append(bttn("创建隔离工作树",()=>showForm("task-worktree"),"",true));
        }
        actions.append(bttn("登记产物",()=>showForm("register-artifact"),"",true),
          bttn("查看登记产物",()=>artifactManifest(id)));
      }
      box.append(el("h4","任务操作"),actions);
      const attempts=(b.attempts||[]).filter(a=>key(a.task_id)===id);
      if (attempts.length) {
        box.append(el("h4","执行历史"));
        for (const a of [...attempts].reverse()) {
          const det=el("details"); det.append(el("summary",[a.runtime,a.model,statusText(a.status)].filter(Boolean).join(" · ")));
          dataRow(det,"执行编号",a.id); dataRow(det,"阶段",a.phase); dataRow(det,"请求模型",a.requested_model||a.model);
          dataRow(det,"实际模型",a.effective_model||"未报告"); dataRow(det,"思考程度",a.effective_effort||a.effort||"未报告");
          dataRow(det,"加速状态",a.effective_fast==null?"未报告":a.effective_fast?"开启":"关闭");
          dataRow(det,"账户",a.account); dataRow(det,"会话",a.session_id); box.append(det);
        }
      }
      const outputs=(b.artifacts||[]).filter(a=>key(a.task_id)===id);
      const artifacts=[...outputs];
      for (const e of events) if (e.kind==="artifact" && e.payload) artifacts.push(e.payload);
      if (artifacts.length) block(box,"产物与来源",artifacts.map(a=>{
        const url=safeHref(a.url || a.href || ""),name=a.title||a.name||a.path||a.id||"查看产物";
        if (!url) return name;
        const link=el("a",name); link.href=url; link.rel="noopener noreferrer"; link.target="_blank"; return link;
      }));
    } else {
      projectPlans(box);
      dataRow(box,"项目编号",b.project.id); dataRow(box,"创建",labelDate(b.project.created));
      dataRow(box,"直属任务",nodes.length); dataRow(box,"全部任务",b.tasks.length);
    }
    if (nodes.length) block(box,"直属任务",nodes.map(child=>{
      const t=g.taskBy.get(child); return bttn(t.title+" · "+statusText(t.status),()=>reveal(child));
    }));
    if (events.length) {
      box.append(el("h4","最近记录"));
      const ol=el("ul");
      for (const e of events.slice(-15).reverse()) {
        const li=el("li"), details=el("details"),payload=e.payload || {};
        const preview=payload.text || payload.message || payload.reason || payload.evidence || payload.instruction || "";
        details.append(el("summary",String(e.kind||"事件")+" · "+limited(typeof preview==="string"?preview:labelDate(e.created),42)),
          el("div",JSON.stringify(payload,null,2),"note-body")); li.append(details); ol.append(li);
      }
      box.append(ol);
    }
  }
  function reveal(id) {
    if (id===ROOT) {select(ROOT,true); return;}
    if (!known(id)) return;
    if (!ui.drawn?.pos.has(id)) {
      for(const k of ["search","status-filter","role-filter","time-filter"]) $(k).value="";
      const {parentOf}=edgeData(ui.board); const seen=new Set();
      for(let p=parentOf.get(id);p!=null&&!seen.has(p);p=parentOf.get(p)) { seen.add(p); ui.folded.delete(p); }
    }
    select(id,true);
  }
  function field(name,label,kind="input",settings={}) {
    const wrap=el("label"), nameEl=el("span",label), input=el(kind);
    input.name=name; input.id="f-"+name; input.required=Boolean(settings.required);
    if (kind==="select") {
      for(const row of settings.options||[]) input.add(option(row[0],row[1]));
    } else {
      input.maxLength=settings.max||4096;
      if (settings.placeholder) input.placeholder=settings.placeholder;
    }
    if (settings.value!=null) input.value=settings.value;
    if (settings.disabled) input.disabled=true;
    wrap.append(nameEl,input); $("fields").append(wrap); return input;
  }
  function runForm(t) {
    const routes=ui.caps.length ? ui.caps.map(c=>[c.id,c.label || c.id])
      : [["claude","Claude Code"],["agy","Antigravity"],["native","Freehand Native"]];
    const route=field("runtime","运行时","select",{options:routes, value:"claude"});
    const model=field("model","请求模型（本次任务）","input",
      {value:"claude-opus-5-5",placeholder:"留空则采用已验证配置",max:200});
    const effort=field("effort","请求思考程度","select",{options:[["","跟随运行时默认"]]});
    const fast=field("fast","服务加速","select",
      {options:[["","关闭 · 仅订阅不使用额外 credits"]],disabled:true});
    const plan=planFor(key(t.id));
    const workspace=field("workspace","服务启动目录内的相对工作目录","input",{
      required:true,value:plan?.dispatch_options?.workspace||".",placeholder:"例如 . 或 apps/demo",max:1000
    });
    const instruction=field("instruction","本次要求","textarea",{required:true,value:t.instruction||t.title,max:16000});
    workspace.readOnly=instruction.readOnly=Boolean(plan);
    const inherit=el("input"), sourceLabel=el("label",null,"direct-choice");
    inherit.type="checkbox"; inherit.name="inherit_sources"; inherit.id="f-inherit_sources";
    sourceLabel.append(inherit,el("span","复用本任务此前明确选择的材料"));
    $("fields").append(sourceLabel,el("p","默认不复用。本次另选材料时，只使用本次选择，并重新核对版本。","muted"));
    const desc=el("p","","muted"); $("fields").append(desc);
    function refreshRoute(initial=false) {
      const cap=ui.caps.find(c=>c.id===route.value);
      if (!initial) model.value=cap?.default_model || (route.value==="claude"?"claude-opus-5-5":"");
      const models=cap?.models||[], spec=Array.isArray(models) ? models.find(m=>m.id===model.value) : models[model.value];
      const allowed=spec?.efforts || (Array.isArray(cap?.efforts) ? cap.efforts : []);
      const prev=effort.value;
      effort.replaceChildren(option("","跟随运行时默认"),...allowed.filter(v=>typeof v==="string").map(v=>option(v,v)));
      effort.disabled=!allowed.length;
      if (allowed.includes(prev)) effort.value=prev;
      fast.options[0].textContent=cap?.fast_control?.reason
        ? "关闭 · "+cap.fast_control.reason : "关闭 · 仅订阅不使用额外 credits";
      desc.textContent=cap ? [cap.label||route.value, cap.status, cap.reason].filter(Boolean).join(" · ")
        : "该运行时的本机能力尚未验证。未验证或额度受限时应保留任务等待，不改走付费通道。";
    }
    route.addEventListener("change",()=>refreshRoute());
    model.addEventListener("input",()=>refreshRoute(true)); refreshRoute(true);
  }

  function chatIsCurrent(view) {
    return view && view===ui.chat && (view.project===mainThread || view.project===ui.project) && $("chat-dialog").open;
  }
  function textRouting(route, model, effort, reset = false) {
    const caps=new Map(ui.caps.filter(c=>c?.text_only===true).map(c=>[c.id,c]));
    const available=c=>c && ["configured","policy-gated"].includes(c.status);
    const previous=reset?"claude":route.value;
    const configured=available(caps.get("claude"));
    const choices=[["claude",configured?caps.get("claude").label||"Claude Code":"Claude Code（待本机核验）"]];
    for (const [id,label] of [["native","Freehand Native"],["auto","自动选择合规订阅"]]) {
      if (available(caps.get(id))) choices.push([id,caps.get(id).label||label]);
    }
    route.replaceChildren(...choices.map(([id,label])=>option(id,label)));
    route.value=choices.some(([id])=>id===previous)?previous:"claude";

    function models(resetChoices) {
      const cap=caps.get(route.value), previousModel=resetChoices?"":model.value;
      const supplied=available(cap)?cap.models:null;
      const rows=Array.isArray(supplied) ? supplied.map(m=>typeof m==="string"?{id:m}:m)
        : Object.entries(supplied||{}).map(([id, value])=>({...value,id}));
      const choices=rows.filter(m=>typeof m?.id==="string" && m.id);
      model.replaceChildren(option("","使用本机默认"),...choices.map(m=>option(m.id,m.label||m.id)));
      model.value=choices.some(m=>m.id===previousModel)?previousModel:"";
      model.disabled=!choices.length;

      function efforts(resetChoice) {
        const old=resetChoice?"":effort.value;
        const selected=choices.find(m=>m.id===(model.value||cap?.default_model));
        const allowed=selected?.efforts||(choices.length?cap?.efforts:[])||[];
        const names=Array.isArray(allowed)?allowed.filter(e=>typeof e==="string" && e):[];
        effort.replaceChildren(option("","使用默认"),...names.map(e=>option(e,e)));
        effort.value=names.includes(old)?old:"";
        effort.disabled=!names.length;
      }
      model.onchange=()=>efforts(true); efforts(resetChoices);
    }
    route.onchange=()=>models(true); models(reset||route.value!==previous);
  }
  function updateChatModelOptions(reset = false) {
    let route=$("chat-runtime");
    if (!route) {
      route=el("select"); route.id="chat-runtime"; route.name="runtime";
      const label=el("label","运行时"); label.append(route);
      $("chat-model").closest(".chat-settings").prepend(label);
    }
    textRouting(route,$("chat-model"),$("chat-effort"),reset);
  }
  function textRouteFields(values) {
    return {runtime:values.runtime||"claude",...(values.model?{model:values.model}:{}),
      ...(values.effort?{effort:values.effort}:{})};
  }
  function chatControls(view) {
    if (!chatIsCurrent(view)) return;
    const busy=ui.chatWrites.has(view.project);
    $("chat-send").disabled=busy;
    $("chat-refresh").disabled=view.reading;
    $("chat-older").hidden=view.before==null;
    $("chat-older").disabled=view.reading;
    for (const b of $("chat-messages").querySelectorAll("button")) b.disabled=busy;
    const idle=view.started && !view.messages.size ? "还没有聊天消息。" : "";
    const status=busy ? "正在提交消息…" : view.readError||view.notice||idle;
    if ($("chat-state").textContent!==status) $("chat-state").textContent=status;
  }
  function chatRow(view,row) {
    const item=el("li",null,"chat-turn "+(row.role==="user"?"chat-user":"chat-assistant"));
    item.dataset.cursor=String(row.cursor);
    const head=el("div",null,"chat-meta");
    head.append(el("strong",row.role==="user"?"你":"项目助手"),el("span",labelDate(row.created),"kind"));
    const status={queued:"等待回复",running:"正在生成回复",partial:"回复已记录"}[row.status];
    if (row.role==="user" && row.status) head.append(el("span",status||statusText(row.status),"tag"));
    item.append(head,el("p",row.text,"chat-copy"));
    if (row.reason) item.append(el("p",row.reason,"muted"));
    if (row.role==="user" && row.status==="quota_limited" && row.task_id) {
      item.append(bttn("有额度后重试",()=>writeChat(view,"chat-retry",{task_id:row.task_id})));
    }
    return item;
  }
  function showChatRows(view, newRows, older) {
    const box=$("chat-scroll"), list=$("chat-messages");
    const top=box.scrollTop, height=box.scrollHeight;
    const pin=!view.started || view.scrollLatest || height-top-box.clientHeight<32;
    const active=document.activeElement?.closest(".chat-turn")?.dataset.cursor;
    for (const row of newRows) {
      if (!["user","assistant"].includes(row.role) || typeof row.text!=="string"
        || !Number.isSafeInteger(row.cursor)) continue;
      if (JSON.stringify(row)===JSON.stringify(view.messages.get(row.cursor))) continue;
      view.messages.set(row.cursor,row);
      const node=chatRow(view,row), previous=view.elements.get(row.cursor);
      if (previous) previous.replaceWith(node);
      else {
        const after=[...list.children].find(n=>Number(n.dataset.cursor)>row.cursor);
        list.insertBefore(node,after||null);
      }
      view.elements.set(row.cursor,node);
    }
    if (older) box.scrollTop=top+box.scrollHeight-height;
    else if (pin) box.scrollTop=box.scrollHeight;
    if (active && !document.activeElement?.closest(".chat-turn")) {
      view.elements.get(Number(active))?.querySelector("button")?.focus({preventScroll:true});
    }
    view.scrollLatest=false;
  }
  async function readChat(view, older=false) {
    if (!chatIsCurrent(view) || view.reading || (older && view.before==null)) return;
    view.reading=true; chatControls(view);
    try {
      const q=new URLSearchParams();
      const global=view.project===mainThread;
      if (!global) q.set("project_id",view.project);
      if (older) q.set("before",view.before);
      const data=await api((global?"main-chat":"chat")+(q.size?"?"+q:""));
      if (!chatIsCurrent(view)) return;
      if (!Array.isArray(data.messages)) throw new Error("未返回本项目的聊天消息。");
      const rows=data.messages;
      if ((!view.started && rows.length) || older || (!view.messages.size && rows.length)) {
        const cursor=rows[0]?.cursor;
        view.before=data.has_more && Number.isSafeInteger(cursor) ? cursor : null;
      }
      showChatRows(view,rows,older);
      if (!view.started) view.notice="";
      view.started=true; view.readError="";
    } catch(e) {
      if (chatIsCurrent(view)) view.readError="暂时读不到聊天记录："+e.message;
    } finally {
      view.reading=false; chatControls(view);
    }
  }
  async function writeChat(view, endpoint, payload) {
    if (!chatIsCurrent(view) || ui.chatWrites.has(view.project)) return;
    const project=view.project, composer=$("chat-text");
    ui.chatWrites.add(project); view.notice=""; chatControls(view);
    let result, error;
    try { result=await api((project===mainThread?"main-":"")+endpoint,payload); }
    catch(e) { error=e; }
    finally { ui.chatWrites.delete(project); }
    const current=ui.chat;
    if (!chatIsCurrent(current) || current.project!==project) return;
    if (error) {
      current.notice=error.message+" 请刷新核对；不会自动重发。";
    } else {
      if (current===view && endpoint==="chat") {
        // Edits made while waiting are the next message, not part of the in-flight turn.
        if (composer.value.trim()===payload.text) composer.value="";
        current.request=null; current.scrollLatest=true;
      }
      current.notice=result.reason || "";
    }
    chatControls(current);
    if (!error) await readChat(current);
  }
  function openChat() {
    if ((!embedded && !ui.board) || ui.pending || ui.formPending || $("dialog").open || $("chat-dialog").open) return;
    const project=embedded?mainThread:ui.project;
    if (!project) return;
    const view={project,messages:new Map(),elements:new Map(),before:null,notice:"正在读取聊天记录…"};
    ui.chat=view;
    $("chat-title").textContent=embedded?"主 Bot":ui.board.project.name+" · 聊天";
    $("chat-messages").replaceChildren(); $("chat-text").value="";
    updateChatModelOptions(true);
    if (embedded) $("chat-dialog").show();
    else { $("chat-dialog").showModal(); $("chat-text").focus(); }
    readChat(view);
  }
  function clearChat() {
    ui.chat=null;
    $("chat-messages").replaceChildren(); $("chat-title").textContent="";
    $("chat-state").textContent=""; $("chat-text").value="";
  }
  function closeChat() {
    clearChat();
    if ($("chat-dialog").open) $("chat-dialog").close();
  }
  function submitChat(event) {
    event.preventDefault();
    const view=ui.chat, text=$("chat-text").value.trim();
    if (!chatIsCurrent(view) || ui.chatWrites.has(view.project)) return;
    if (!text) { view.notice="请输入非空消息。"; chatControls(view); return; }
    const routing=textRouteFields({runtime:$("chat-runtime").value,model:$("chat-model").value,
      effort:$("chat-effort").value});
    const signature=JSON.stringify([text,routing]);
    if (view.request?.signature!==signature) view.request={signature,id:crypto.randomUUID()};
    writeChat(view,"chat",{...(view.project===mainThread?{}:{project_id:view.project}),text,request_id:view.request.id,...routing});
  }

  async function projectMemory() {
    const project=ui.project, dlg=$("dialog");
    if(!project || dlg.open || ui.pending || ui.formPending)return;
    $("dialog-title").textContent="项目记忆";
    $("dialog-help").textContent="仅查看当前项目专用目录。候选要经你核对后才发布到 Obsidian。";
    const query="?project_id="+encodeURIComponent(project), pane=el("div",null,"memory-view");
    const nav=el("div",null,"actions"), listNotes=bttn("已保存笔记",()=>list(false));
    const listCandidates=bttn("记忆候选",()=>list(true));
    nav.append(listNotes,listCandidates); $("fields").replaceChildren(nav,pane); dlg.showModal();
    function begin(text) {
      ui.after=null; $("submit").hidden=true; $("reject-plan").hidden=true; $("form-error").hidden=true;
      const n=el("div",text,"memory-page"); pane.replaceChildren(n); return n;
    }
    const alive=n=>dlg.open && n.isConnected && ui.project===project;
    async function list(candidates) {
      if(ui.formPending)return;
      listNotes.setAttribute("aria-pressed",String(!candidates));
      listCandidates.setAttribute("aria-pressed",String(candidates));
      const n=begin("正在读取…");
      try {
        const d=await api((candidates?"memory-candidates":"memory")+query);
        if(!alive(n))return;
        const rows=candidates ? d.candidates||[] : d.notes||[];
        n.textContent=rows.length ? "" : candidates ? "当前没有记忆候选。" : "当前没有已索引的笔记。";
        for(const r of rows){
          const title=memoryCategory[r.category] || r.category || "笔记";
          const status=memoryStatus[r.status] || r.status;
          const row=el("article",null,"memory-row");
          row.append(el("strong",title+" · "+status),el("p",r.source,"muted"));
          const details=bttn(candidates?"核对候选":"查看笔记",()=>inspect(r.id,candidates));
          details.dataset.memoryId=r.id; row.append(details); n.append(row);
        }
      } catch(e) { if(alive(n))n.textContent="项目记忆不可读："+e.message; }
    }
    async function inspect(id, candidate) {
      if(ui.formPending)return;
      const n=begin("正在读取…"), endpoint=candidate ? "memory-candidates" : "memory";
      try {
        const d=await api(endpoint+query+(candidate?"&candidate_id=":"&note_id=")+encodeURIComponent(id));
        if(!alive(n))return;
        const m=candidate?d.candidate:d.note;
        if(!m || key(m.id)!==key(id))throw new Error("未返回这份笔记。");
        n.replaceChildren(el("h3",memoryCategory[m.category]||m.category||"项目笔记"));
        dataRow(n,"状态",memoryStatus[m.status]||m.status); dataRow(n,"来源",m.source);
        dataRow(n,"候选状态",memoryStatus[m.proposed_status]||m.proposed_status);
        dataRow(n,"基准版本",m.base_version); dataRow(n,"内容指纹",m.digest||m.version);
        if (m.evidence?.length) block(n,"证据",m.evidence);
        n.append(el("p",m.body,"plan-instruction"));
        if (candidate && m.status==="pending" && m.digest) {
          n.append(el("p",m.kind==="update" ? "发布此版本会替换匹配的当前笔记，并保留历史。"
            : "发布会新增一份项目笔记，不会覆盖已有内容。","muted"));
          ui.after={type:"memory-candidate-apply",project,candidateId:id,digest:m.digest};
          $("submit").textContent="确认发布"; $("submit").className="primary"; $("submit").hidden=false;
          $("reject-plan").textContent="驳回候选"; $("reject-plan").hidden=false;
        } else if (candidate && m.status==="publishing") {
          n.append(el("p","上次保存尚待核对，请先检查本机 Vault。此视图不会重复写入。","muted"));
        }
      } catch(e) { if(alive(n))n.textContent="笔记不可读："+e.message; }
    }
    await list(false);
  }

  async function artifactManifest(taskId=null, selectedId=null) {
    const project=ui.project, dlg=$("dialog"), task=taskId && ui.drawn?.taskBy.get(taskId);
    if (!project || dlg.open || (!embedded && $("chat-dialog").open) || ui.pending || ui.formPending) return;
    const query="?project_id="+encodeURIComponent(project);
    $("dialog-title").textContent=task ? "任务产物 · "+task.title : "项目产物清单";
    $("dialog-help").textContent="清单只显示已登记的文件与指纹。选择预览才读取文本，不会调用模型。";
    $("form-error").hidden=true; $("submit").hidden=true; $("reject-plan").hidden=true;
    const pane=el("div",null,"artifact-pane");
    $("fields").replaceChildren(pane); dlg.showModal();
    const alive=node=>dlg.open && node.isConnected && ui.project===project;

    async function list() {
      const host=el("div","正在读取产物清单…"); pane.replaceChildren(host);
      try {
        const data=await api("artifacts"+query);
        if (!alive(host)) return;
        if (!Array.isArray(data.artifacts)) throw new Error("未收到已登记的项目文件。");
        const rows=data.artifacts.filter(a=>a?.id && (!taskId || key(a.task_id)===taskId) && (!selectedId || a.id===selectedId));
        host.textContent=rows.length?"":"没有已登记产物。";
        for (const file of rows) {
          const item=el("article",null,"artifact-entry");
          item.append(el("strong",file.path||file.id));
          dataRow(item,"任务",ui.drawn?.taskBy.get(key(file.task_id))?.title||file.task_id);
          dataRow(item,"大小",Number.isSafeInteger(file.size)?file.size+" B":null);
          dataRow(item,"指纹",file.version);
          item.append(bttn("预览文本",()=>preview(file)));
          host.append(item);
        }
      } catch(e) { if (alive(host)) host.textContent="无法读取产物清单："+e.message; }
    }

    function preview(file) {
      const host=el("div"), label=el("h3",file.path||file.id), body=el("pre",null,"artifact-text");
      const status=el("p",null,"muted"), more=bttn("下一段",()=>readPage());
      status.setAttribute("role","status");
      const back=bttn("返回产物清单",list), nav=el("div",null,"actions"); nav.append(back,more);
      host.append(label); dataRow(host,"指纹",file.version); host.append(body,status,nav); pane.replaceChildren(host);
      let offset=0;
      async function readPage() {
        more.disabled=true; status.textContent="正在核对版本并读取…";
        try {
          const result=await api("artifacts"+query+"&artifact_id="+encodeURIComponent(file.id)
            +"&excerpt=1&offset="+offset);
          if (!alive(host)) return;
          const {artifact,page}=result;
          if (key(artifact?.id)!==key(file.id) || artifact?.version!==file.version
            || typeof page?.text!=="string") throw new Error("文件版本或预览不匹配，请重新读取清单。");
          body.textContent=page.text; status.textContent="从字节 "+offset+" 开始 · "+(page.has_more?"还有下一段":"已到末尾");
          more.hidden=!page.has_more;
          if (page.has_more) {
            if (!Number.isSafeInteger(page.next_offset) || page.next_offset<=offset) {
              throw new Error("下一段位置未返回。");
            }
            offset=page.next_offset; more.disabled=false;
          }
        } catch(e) { if(alive(host)) status.textContent="无法确认预览："+e.message; }
      }
      readPage();
    }
    await list();
  }

  async function projectHistory() {
    const project=ui.project, dlg=$("dialog");
    if(!project || ui.pending || dlg.open)return;
    const params="?project_id="+encodeURIComponent(project);
    $("dialog-title").textContent="项目时间线与用量"; $("dialog-help").textContent="各供应商的计数独立展示，不把缺失值视为零。";
    $("fields").replaceChildren(); $("form-error").hidden=true; $("submit").hidden=true; $("reject-plan").hidden=true;
    dlg.showModal();
    const list=el("ol"), more=bttn("读取下一页",()=>readPage()), note=el("p","正在读取…","muted");
    let cursor=0;
    const wrap=$("fields"); wrap.append(note,list,more);
    const current=()=>dlg.open && ui.project===project && more.isConnected;
    async function readPage(){
      more.disabled=true;
      try {
        const d=await api("timeline"+params+"&after="+cursor);
        if(!current())return;
        const rows=d.timeline||[];
        for(const e of rows){
          const item=el("li"), info=el("details"), hits=e.payload?.source_cache_hits;
          const meta=[labelDate(e.created),e.kind,Number.isSafeInteger(hits)?"本机材料缓存命中 "+hits+" 项":""];
          info.append(el("summary",meta.filter(Boolean).join(" · ")),
            el("p",JSON.stringify(e.payload ?? {},null,2),"note-body"));
          item.append(info);list.append(item);
        }
        if(rows.length) cursor=rows.at(-1).cursor;
        more.disabled=false;more.hidden=rows.length<100;
      } catch(err){if(current()){more.disabled=false; report(err.message,true);}}
    }
    try {
      const {usage}=await api("usage"+params);
      if(current()){
        note.textContent=usage?.length?"已记录的用量（按来源）":"当前没有可展示的用量记录。";
        if(usage?.length) note.after(el("div",JSON.stringify(usage,null,2),"note-body"));
      }
    } catch(err){if(current())note.textContent="用量暂不可读："+err.message;}
    if(current())await readPage();
  }
  function botArtifactPicker(opened) {
    const chooser=el("details"), heading=el("summary","附带已登记的项目产物（可选）"), hint=el("p",null,"muted");
    heading.id="bot-artifact-title";
    hint.textContent="最多 4 项。选中的文本片段会随请求交给运行时；未选的不会发送。";
    const list=el("div"), count=el("p","正在读取项目清单…","muted");
    count.setAttribute("role","status");
    list.id="bot-artifact-choices"; list.setAttribute("role","group"); list.setAttribute("aria-labelledby",heading.id);
    chooser.append(heading,hint,list,count); $("fields").append(chooser);
    const active=()=>ui.after===opened && !ui.formPending && $("dialog").open && ui.project===opened.project;
    api("artifacts?project_id="+encodeURIComponent(opened.project)).then(r=>{
      if (!active()) return;
      const choices=[], seen=new Set();
      for (const file of r.artifacts||[]) {
        const id=key(file?.id);
        if (!id || seen.has(id) || (file.project_id!=null && key(file.project_id)!==opened.project)) continue;
        seen.add(id);
        const label=el("label",null,"direct-choice"), checkbox=el("input");
        checkbox.type="checkbox"; checkbox.name="artifact_ids"; checkbox.value=id;
        const version=key(file.version);
        const name=[file.path||id,version?version.slice(0,19):""].filter(Boolean).join(" · ");
        label.append(checkbox,el("span",name)); list.append(label); choices.push(checkbox);
        checkbox.addEventListener("change",renderSelection);
      }
      function renderSelection() {
        const selected=choices.filter(c=>c.checked).length;
        for (const checkbox of choices) checkbox.disabled=!checkbox.checked && selected>=4;
        count.textContent=choices.length?"已选 "+selected+" / 4 项":"这个项目还没有已登记产物。";
      }
      renderSelection();
    }).catch(e=>{if (active()) count.textContent="暂时读不到产物清单："+e.message;});
  }

  async function showForm(type, priorPlanId = null) {
    if(ui.pending||ui.formPending||$("dialog").open) return;
    $("submit").hidden=false; $("reject-plan").hidden=true;
    const task=ui.selected, t=ui.drawn?.taskBy.get(task);
    const descriptions={
      project:["新建项目","项目是任务图的根节点；创建项目不会调用模型。","创建项目"],
      task:["新建任务","先保存到项目导图，运行是一个单独的操作。","创建任务"],
      dependency:["添加依赖","此任务需等待所选任务。层级关系不会因此改变。","保存依赖"],
      revise:["补充任务要求","将要求作为新指令版本保存，原记录可追溯。","保存新要求"],
      run:["运行任务","仅本次尝试使用下列设置。验证不通过时不应降级或自动付费。","开始执行"],
      cancel:["取消此任务？","已发生的外部动作不会自动撤销。","确认取消"],
      verify:["记录人工验收", "写明所查证据与结果。通过验收可能解锁同一计划的后续无工具任务。", "提交验收"]
    };
    descriptions.role=[t?"新建临时角色":"新建固定角色",t?"仅该任务使用此角色。":"固定角色可重复指派，不会自动启动。","创建角色"];
    descriptions.assign=["指派项目角色","只变更当前任务，不为查看角色启动模型。","保存指派"];
    descriptions.priority=["任务优先级","修改任务的优先级数值，不会打断正在运行的尝试。","保存优先级"];
    descriptions.bot=["让项目主 bot 拟计划", "使用已验证订阅生成草案，不调用本机工具或额外付费。", "生成计划"];
    if (type==="bot" && priorPlanId) {
      const prior=plans().find(p=>key(p.id)===priorPlanId && p.status==="approved");
      if (!prior) { report("找不到可继续的已批准计划。请刷新后重试。",true); return; }
      descriptions.bot=["继续这项计划", "仅参考该计划已验收的材料来拟草案，不继承此前的调度授权。", "生成后续计划"];
    }
    descriptions["bot-retry"]=["重试规划", "只重新获取原请求的计划，不运行任务。", "确认重试"];
    descriptions["memory-candidate-stage"]=["提议项目记忆", "只暂存候选；需人工核对后才能发布。请勿录入密钥。", "保存候选"];
    descriptions.message=["项目留言","写入项目时间线，不向运行时发送任务或启动模型。","保存留言"];
    descriptions["plan-workflow"]=["新建工具流程","只创建待审计划。批准后按所列步骤运行，不会调用模型。","生成待审计划"];
    descriptions["task-worktree"]=["创建任务的隔离工作树",
      "从指定提交创建独立 Git 工作树，不切换原工作区的分支，不调用模型。", "确认创建"];
    descriptions["register-artifact"]=["登记任务产物",
      "登记所选文件的内容指纹，不上传、不修改原文件。请勿选取密钥或账户文件。", "确认登记"];
    const [title,help,accept]=descriptions[type];
    $("fields").replaceChildren(); $("form-error").hidden=true; $("dialog-title").textContent=title;
    $("dialog-help").textContent=help; $("submit").textContent=accept; $("submit").className=type==="cancel"?"risk":"primary";
    if(type==="project") field("name","项目名称","input",{required:true,max:180});
    else if(type==="task") {
      field("title","任务标题","input",{required:true,max:200});
      field("parent_id","所属节点","select",{options:[["",ui.board.project.name+"（项目）"],
        ...ui.board.tasks.map(x=>[key(x.id),x.title+" · "+limited(x.id,8)])],value:task});
      field("role","负责人（可选）","input",{max:140,placeholder:"例如：代码验证"});
    } else if(type==="dependency") {
      const deps=new Set((ui.board.dependencies||[]).filter(x=>key(x.task_id)===task).map(x=>key(x.depends_on)));
      const choices=ui.board.tasks.filter(x=>key(x.id)!==task&&!deps.has(key(x.id)));
      if(!choices.length) { report("没有其他可添加的前置任务。"); return; }
      field("depends_on","前置任务","select",{required:true,options:choices.map(x=>[key(x.id),x.title])});
    } else if(type==="role") {
      field("name","角色名","input",{required:true,max:160});
      field("description","职责","textarea",{max:2000});
    } else if(type==="priority") {
      const f=field("priority","优先级","input",{required:true,value:String(t.priority??0)});
      f.type="number"; f.step="1"; f.min="0";
    } else if(type==="assign") {
      const p=ui.project, selected=ui.selected;
      try {
        const d=await api("roles?project_id="+encodeURIComponent(p));
        if(p!==ui.project||selected!==ui.selected||$("dialog").open)return;
        const opts=(d.roles || []).filter(r=>!r.archived && (r.kind==="fixed"||r.task_id===selected));
        field("role_id","角色","select",{options:[["","未分派"],...opts.map(r=>[r.id,r.name])],
          value:t.role_id || ""});
      } catch(e){report(e.message,true);return;}
    }
    else if(type==="plan-workflow") {
      const project=ui.project;
      try {
        const result=await api("workflows?project_id="+encodeURIComponent(project));
        if(project!==ui.project||$("dialog").open)return;
        const choices=(result.workflows||[]).map(r=>[r.id,r.title+(r.mutating===true?"（含写入）":"")]);
        if(!choices.length) {report("当前项目还没有配置可用的工具流程。");return;}
        field("workflow","本机工具流程","select",{required:true,options:choices});
      } catch(e) {report(e.message,true);return;}
    }
    else if(type==="message"||type==="bot") {
      field("text",type==="bot"?"目标、约束与期望产物":"留言","textarea",{required:true,max:16000});
      if (type==="bot") {
        const route=field("runtime","规划运行时","select"), model=field("model","请求模型","select");
        const effort=field("effort","思考程度","select");
        textRouting(route,model,effort,true);
        const label=el("label",null,"direct-choice"), checkbox=el("input");
        checkbox.type="checkbox"; checkbox.name="direct"; checkbox.id="f-direct";
        label.append(checkbox,el("span","展示后自动调度纯文本任务与已配置的只读工具流程")); $("fields").append(label,
          el("p","默认待审。含写入的计划始终须手动审阅；手动任务不会自动执行。","muted"));
      }
    }
    else if(type==="revise") field("instruction","新要求","textarea",{required:true,max:16000});
    else if(type==="verify") {
      field("evidence","验收证据","textarea",{required:true,max:8000});
      field("memory_body","可复用的记忆（可选，须开启本机维护设置）","textarea",{max:4000});
      field("memory_category","记忆类别","select",{options:Object.entries(memoryCategory),value:"evidence"});
    }
    else if(type==="memory-candidate-stage") {
      field("category","类别","select",{options:Object.entries(memoryCategory),value:"evidence"});
      field("text","已核查的内容与适用范围","textarea",{required:true,max:16000});
    }
    else if(type==="task-worktree"||type==="register-artifact") {
      field("workspace","相对工作目录","input",{required:true,value:".",max:1000});
      if(type==="task-worktree") {
        const base=field("base","基线完整提交号","input",{required:true,max:64});
        base.pattern="[a-fA-F0-9]{40}|[a-fA-F0-9]{64}"; base.spellcheck=false;
      } else field("path","该工作目录内的单个文件路径","input",{required:true,max:1000});
    }
    else if(type==="run") runForm(t);
    ui.after={type,task,project:ui.project,revision:t?.revision,version:t?.version,
      requestId:crypto.randomUUID(),priorPlanId};
    $("dialog").showModal(); ($("fields").querySelector("input,textarea,select")||$("dismiss")).focus();
    if(type==="bot") botArtifactPicker(ui.after);
    if(type==="run") {
      const opened=ui.after;
      api("artifacts?project_id="+encodeURIComponent(opened.project)).then(r=>{
        if (ui.after!==opened || ui.formPending || !$("dialog").open || ui.project!==opened.project) return;
        const choices=(r.artifacts||[]).slice(0,50).map(a=>[key(a.id),a.path+" · "+String(a.version).slice(0,14)]);
        if(choices.length) {
          const source=field("artifact_id","附带已登记的证据（可选）","select",{
            options:[["","不另选材料"],...choices]
          });
          source.onchange=()=>{$("f-inherit_sources").disabled=Boolean(source.value);};
        }
      }).catch(()=>{}); // The task may still run without an attachment.
    }
  }
  async function submitForm(e, decision = "approved") {
    e.preventDefault();
    if(ui.formPending||ui.pending || !ui.after) return;
    const {type,task,project,revision,version,requestId,planId,digest,candidateId,priorPlanId}=ui.after;
    if(project!==ui.project) { $("dialog").close(); report("项目已切换，请在目标项目重新打开操作。",true); return; }
    const form=new FormData($("form"));
    const values=Object.fromEntries([...form].map(([k,v])=>[k,String(v).trim()]));
    const artifactIds=type==="bot"?[...new Set(form.getAll("artifact_ids").map(key).filter(Boolean))]:[];
    if (artifactIds.length>4) {
      $("form-error").textContent="最多附带 4 项产物。"; $("form-error").hidden=false; return;
    }
    const missing=[...$("fields").querySelectorAll("[required]")].find(x=>!values[x.name]);
    if(missing) {missing.focus(); $("form-error").textContent="请填写非空内容。"; $("form-error").hidden=false; return;}
    ui.formPending=true; busyControls();
    try {
      let res;
      if(type==="project") res=await api("projects",values);
      if(type==="task") res=await api("tasks",{...values,project_id:project,parent_id:values.parent_id||null,role:values.role||null});
      if(type==="message") res=await api(type,{...values,project_id:project});
      if(type==="bot") res=await api(type,{text:values.text,project_id:project,
        direct:values.direct==="on",request_id:requestId,artifact_ids:artifactIds,...textRouteFields(values),
        ...(priorPlanId?{prior_plan_id:priorPlanId}:{})});
      if(type==="bot-retry") { ui.direct=null; res=await api(type,{task_id:task}); }
      if(type==="plan-workflow") res=await api(type,{project_id:project,workflow:values.workflow,request_id:requestId});
      if(type==="plan-review") res=await api(type,{project_id:project,plan_id:planId,decision,revision,digest});
      if(type==="plan-dispatch") res=await api(type,{project_id:project,plan_id:planId});
      if(type==="memory-candidate-stage") res=await api(type,{...values,project_id:project,task_id:task});
      if(type==="memory-candidate-apply") res=await api(decision==="rejected"?"memory-candidate-reject":type,
        {project_id:project,candidate_id:candidateId,expected_digest:digest,reviewer:"本机操作者"});
      if(type==="role") res=await api("roles",{...values,project_id:project,
        kind:task?"temporary":"fixed",task_id:task||null});
      if(type==="priority") res=await api("priority",{task_id:task,priority:Number(values.priority),version});
      if(type==="assign") res=await api("assign-role",{task_id:task,role_id:values.role_id||null,version});
      if(type==="run") {
        const {artifact_id,inherit_sources,...run}=values;
        res=await api("run",{...run,artifact_ids:artifact_id?[artifact_id]:[],
          inherit_sources:!artifact_id && inherit_sources==="on",task_id:task,request_id:requestId});
      }
      if(type==="task-worktree"||type==="register-artifact") res=await api(type,{...values,task_id:task});
      if(type==="revise"||type==="dependency") res=await api(type,{...values,task_id:task});
      if(type==="verify") {
        const {evidence,memory_body,memory_category}=values;
        res=await api(type,{evidence,task_id:task,revision,...(memory_body ?
          {memory_candidates:[{kind:"create",category:memory_category,source:"人工验收 "+task,body:memory_body}]}:{})});
      }
      if(type==="cancel") res=await api("control",{task_id:task,action:"cancel"});
      $("dialog").close(); ui.after=null;
      let notice="已保存。";
      if(type==="run") notice=res?.reason||"已提交执行请求，请以任务状态和证据为准。";
      if(type==="bot"||type==="bot-retry") notice=res?.reason||"已提交规划请求，草案会显示在项目根节点。";
      if(type==="cancel") notice="已提交取消请求。";
      if(type==="verify" && values.memory_body) {
        const review=res?.maintenance;
        notice=review?.writes ? "任务已验收，已保存有版本的项目记忆。"
          : "任务已验收；此次未写入记忆。"+(review?.reason ? " "+review.reason : "");
      }
      if(type==="plan-review") notice=decision==="rejected"?"计划已驳回，未分派任何任务。"
        : dispatchNote(res,"计划已批准");
      if(type==="plan-dispatch") notice=dispatchNote(res,"已检查可调度任务");
      if(type==="memory-candidate-stage") notice="已暂存，请在项目记忆中核查并决定是否发布。";
      if(type==="memory-candidate-apply") notice=decision==="rejected"?"已停止审阅此候选。"
        : res?.note?"已发布到当前项目的 Obsidian 目录。":"已保存审阅结果，请查看项目记忆。";
      if(type==="task-worktree") notice=res?.worktree?.path ? "隔离工作树已创建："+res.worktree.path
        : "已提交创建，请在任务详情核对工作树。";
      if(type==="register-artifact") notice="文件指纹已登记。可在产物清单中核对。";
      if(type==="project") await loadProjects(key(res?.project?.id??res?.id) || undefined);
      else {
        if(type==="task") ui.selected=key(res?.task?.id??res?.id);
        if(type==="bot") {
          ui.selected=ROOT;
          const origin=key(res?.task?.id);
          ui.direct=values.direct==="on" && origin ? {project,task:origin,sent:false,scrolled:false} : null;
          if (embedded && botVisible()) {
            taskDetail=true;
            window.frameElement?.dispatchEvent(new Event("freehand-show-tasks"));
          }
        }
        if(type==="bot-retry"||type==="plan-workflow") ui.selected=ROOT;
        await loadBoard();
        if(type==="task" && ui.selected) reveal(ui.selected);
      }
      report(notice);
    } catch(err) {
      $("form-error").textContent=err.message+" 请先刷新确认状态，不会自动重试。"; $("form-error").hidden=false;
    } finally { ui.formPending=false;busyControls(); }
  }
  async function taskControl(action) {
    if(ui.pending||ui.formPending||!ui.selected) return;
    const id=ui.selected; ui.pending=true; busyControls();
    try { await api("control",{task_id:id,action}); report("已提交，请以最新任务状态为准。"); await loadBoard(); }
    catch(e){report(e.message+" 不会自动重试。",true);}
    finally {ui.pending=false;busyControls();}
  }
  function clearFilters() {
    for (const id of ["search","status-filter","role-filter","time-filter"]) $(id).value="";
    render();
  }
  $("form").addEventListener("submit",submitForm);
  $("open-chat").onclick=openChat;
  $("close-chat").onclick=closeChat;
  $("chat-dialog").addEventListener("close",()=>{if (!$("chat-dialog").open) clearChat();});
  $("chat-form").addEventListener("submit",submitChat);
  $("chat-refresh").onclick=()=>readChat(ui.chat);
  $("chat-older").onclick=()=>readChat(ui.chat,true);
  $("chat-plan").onclick=()=>{
    if (!embedded) { closeChat(); showForm("bot"); return; }
    if (!ui.projects.length) {
      report("先创建一个项目作为计划归属。聊天记录保持不变。");
      showForm("project");
      return;
    }
    $("plan-project").replaceChildren(option("","请选择项目"),...ui.projects.map(p=>option(p.id,p.name)));
    $("plan-destination").showModal();
  };
  $("cancel-plan-destination").onclick=()=>$("plan-destination").close();
  $("plan-destination-form").onsubmit=async event=>{
    event.preventDefault();
    const id=$("plan-project").value;
    if (!ui.projects.some(p=>p.id===id)) return;
    $("plan-destination").close();
    $("project").value=id;
    if (ui.project!==id) await switchProject(id);
    if (botVisible() && ui.project===id && ui.board) {
      await showForm("bot");
      if (ui.after?.type==="bot" && ui.after.project===id) $("f-text").value=$("chat-text").value.trim();
    }
  };
  $("index-new-project").onclick=()=>showForm("project");
  $("back-overview").onclick=()=>{taskDetail=false; renderBot(); updateIndex("tasks");};
  if (embedded) {
    $("chat-help").textContent="这是你和主 Bot 的固定对话，不属于任何项目。拟定计划时再选择项目。";
    $("back-overview").hidden=false;
    $("open-chat").hidden=true;
    $("close-chat").hidden=true;
    $("bot-model-settings").hidden=false;
    $("bot-model-settings").onclick=()=>window.frameElement?.dispatchEvent(new Event("freehand-model-settings"));
    $("bot-show-tasks").hidden=false;
    $("bot-show-tasks").onclick=()=>window.frameElement?.dispatchEvent(new Event("freehand-show-tasks"));
    $("bot-pane").append($("chat-dialog"));
    document.addEventListener("freehand-hybrid-pane",selectShellPane);
    selectShellPane();
  }
  $("reject-plan").onclick=e=>{
    if(["plan-review","memory-candidate-apply"].includes(ui.after?.type))submitForm(e,"rejected");
  };
  $("dialog").addEventListener("cancel",e=>{if(ui.formPending)e.preventDefault();});
  $("dialog").addEventListener("close",()=>{
    if (!$("dialog").open) { ui.after=null; renderBot(); }
  });
  $("dismiss").onclick=()=>{if(!ui.formPending)$("dialog").close();};
  document.addEventListener("visibilitychange",()=>{if(!document.hidden && ui.direct && !ui.direct.sent)render();});
  $("notice-close").onclick=()=>{$("notice").hidden=true;};
  $("add-project").onclick=()=>showForm("project"); $("add-task").onclick=()=>showForm("task");
  $("refresh").onclick=()=>loadProjects(); $("project").onchange=e=>switchProject(e.target.value);
  $("empty-action").onclick=()=>{if(ui.board)clearFilters();else showForm("project");};
  $("clear").onclick=clearFilters;
  for (const id of ["search","status-filter","role-filter","time-filter","show-deps"]) {
    $(id).addEventListener(id==="search"?"input":"change",render);
  }
  $("view").onclick=()=>{ui.list=!ui.list;ui.viewUserSet=true;saveView();render();};
  $("zoom-in").onclick=()=>zoom(1.22); $("zoom-out").onclick=()=>zoom(1/1.22);
  $("fit").onclick=()=>fit(); $("locate").onclick=()=>{if(ui.selected)reveal(ui.selected);else jump(ROOT);};
  const svg=$("map");
  svg.addEventListener("keydown",e=>{
    const n=e.target.closest("[data-id]"); if(!n) return; const id=n.dataset.id;
    if(["Enter"," "].includes(e.key)){e.preventDefault();select(id);}
    if(["ArrowDown","ArrowUp","ArrowLeft","ArrowRight","Home","End"].includes(e.key)){
      e.preventDefault();const g=ui.drawn,ids=g.rows.map(r=>r.id),i=ids.indexOf(id);
      const target={ArrowDown:ids[Math.min(ids.length-1,i+1)],ArrowUp:ids[Math.max(0,i-1)],
        ArrowLeft:g.parentOf.get(id)??ROOT,ArrowRight:g.children.get(id)?.[0]??id,Home:ROOT,End:ids.at(-1)}[e.key];
      reveal(target); [...svg.querySelectorAll("g.node")].find(node=>node.dataset.id===target)?.focus();
    }
  });
  let gesture=null;
  svg.addEventListener("pointerdown",e=>{
    if(!ui.camera||e.button!==0||!e.isPrimary)return;
    const n=e.target.closest("[data-id]"),id=n?.dataset.id;
    gesture={pid:e.pointerId,sx:e.clientX,sy:e.clientY,camera:{...ui.camera},id,p:id!=null?{...ui.drawn.pos.get(id)}:null,
      moving:false};
    svg.setPointerCapture(e.pointerId);
  });
  svg.addEventListener("pointermove",e=>{
    if(!gesture||e.pointerId!==gesture.pid)return;
    const f=gesture.camera.scale,rawX=e.clientX-gesture.sx,rawY=e.clientY-gesture.sy;
    if(!gesture.moving && Math.abs(rawX)+Math.abs(rawY)<5) return;
    gesture.moving=true;svg.classList.add("moving");
    if(gesture.id==null) {
      ui.camera={...gesture.camera,x:gesture.camera.x-rawX/f,y:gesture.camera.y-rawY/f}; viewbox();
    } else {
      const p={x:gesture.p.x+rawX/f,y:gesture.p.y+rawY/f};
      ui.positions[gesture.id]=p; ui.drawn.pos.set(gesture.id,p);shape();
    }
  });
  function endGesture(e) {
    if(!gesture||e.pointerId!==gesture.pid)return;
    const {moving,id}=gesture; gesture=null; svg.classList.remove("moving");
    if(svg.hasPointerCapture(e.pointerId))svg.releasePointerCapture(e.pointerId);
    if(moving)saveView();
    else if(e.type==="pointerup"&&id!=null){
      select(id);[...svg.querySelectorAll("g.node")].find(n=>n.dataset.id===id)?.focus({preventScroll:true});
    }
  }
  svg.addEventListener("pointerup",endGesture); svg.addEventListener("pointercancel",endGesture);
  svg.addEventListener("click",e=>{
    // AT or keyboard can dispatch a click without pointer events.
    const n=e.target.closest("[data-id]"); if(!e.detail && n)select(n.dataset.id);
  });
  svg.addEventListener("wheel",e=>{if(e.ctrlKey || e.metaKey) {e.preventDefault();zoom(e.deltaY<0?1.1:1/1.1);}},
    {passive:false});
  new ResizeObserver(()=>viewbox()).observe($("map-wrap"));
  matchMedia("(max-width:660px)").addEventListener("change",e=>{if(!ui.viewUserSet){ui.list=e.matches;render();}});
  setInterval(()=>{
    if (paneVisible() && !$("dialog").open && (embedded || !$("chat-dialog").open)
      && !ui.pending && !ui.formPending && !gesture) {
      if (embedded && shellPane!=="bot" && (shellPane!=="tasks" || !taskDetail)) updateIndex(shellPane, true);
      else loadBoard();
    }
  },9000);
  setInterval(()=>{ if(paneVisible() && (!embedded || botVisible()) && chatIsCurrent(ui.chat))readChat(ui.chat); },2500);
  Promise.all([loadProjects(),capabilities()]);
})();
