// The real memory corpus (~/.claude/projects/.../memory/) as a graph — see
// server/memory_analysis.py. Fetched fresh on every visit (cheap: reading ~30
// small local files) rather than cached, so an edit saved from the panel below
// is reflected immediately. Uses the vis-network CDN global.
import { state } from "./state.js";
import { el, mdLite, jiraHref } from "./dom-utils.js";
import { apiJson } from "./api.js";
import { renderMermaidInto, extractMermaidFence } from "./diagram-utils.js";
import { routeHash } from "./workspaces.js";

const memoryCanvasEl = document.getElementById("memoryCanvas");
const memoryPanelEl = document.getElementById("memoryPanel");
const memoryGraphSubEl = document.getElementById("memoryGraphSub");

const MEMORY_TYPE_COLOR = { user: "#4E79A7", feedback: "#F28E2B", project: "#59A14F", reference: "#B07AA1" };
const SELECTED_BORDER = "#ffd76a";
let visNetworkInstance = null;
let memoryGraphState = {
  focusNode: null,
  visibleTypes: { user: true, feedback: true, project: true, reference: true },
  springLength: 180,
  viewMode: localStorage.getItem("wmp.memoryView") === "timeline" ? "timeline" : "graph",
  searchQuery: "",
  timelineDays: localStorage.getItem("wmp.memoryTimelineDays") || "all",
};

// Shared by the initial render and every filter/spacing re-apply, so a selected node's
// highlight border and a type's fill color are never defined in two places that could drift.
function nodeSpec(n){
  const bg = MEMORY_TYPE_COLOR[n.type] || "#8A8F98";
  return {
    id: n.id,
    label: n.id,
    title: n.description || "",
    color: { background: bg, border: "rgba(255,255,255,.18)", highlight: { background: bg, border: SELECTED_BORDER } },
  };
}

function networkOptions(springLength){
  return {
    autoResize: true,
    physics: {
      enabled: true,
      stabilization: { iterations: 200 },
      barnesHut: { springLength, springConstant: 0.03, avoidOverlap: 0.4, gravitationalConstant: -2200, damping: 0.15 },
    },
    nodes: { shape: "ellipse", borderWidth: 2, borderWidthSelected: 4, margin: 10, font: { face: "IBM Plex Mono, monospace", size: 11, color: "#ffffff" } },
    edges: { arrows: "to", color: { color: "rgba(140,140,140,.55)" }, smooth: { type: "continuous" } },
    interaction: { hover: true },
  };
}

// At ~45 nodes/150 edges, the old physics tuning (weak springs + strong repulsion) never
// converged — the simulation ran forever instead of settling, which read as the graph
// "constantly spinning" with no way to stop it. Freezing physics the moment vis-network's own
// stabilized event fires locks the layout in place; re-enabling it (see the spacing slider) is
// what makes a later re-layout possible, and each re-enable needs its own one-shot freeze to
// lock again once THAT round settles. A fixed timeout freeze runs alongside "stabilized" as a
// hard backstop — some parameter combinations may never actually fire that event, and the
// whole point of this function is that the layout is GUARANTEED to stop, not just usually.
function freezeOnceStable(network){
  let frozen = false;
  const freeze = () => { if (!frozen){ frozen = true; network.setOptions({ physics: false }); } };
  network.once("stabilized", freeze);
  setTimeout(freeze, 4000);
}

// A memory's diagram is a plain ```mermaid fenced block inside its own markdown body (see
// MEMORY_FORMAT.md) — not a separate field, so it stays one portable file. vis-network (above)
// stays scoped to the node-to-node overview graph; Mermaid (see diagram-utils.js) renders a
// single memory's own diagram, since its declarative flowchart/graph syntax is the better fit
// for hand-edited or LLM-drafted content than driving vis-network's DataSet API per node.

function debounce(fn, ms){
  let timer = null;
  return (...args) => { clearTimeout(timer); timer = setTimeout(() => fn(...args), ms); };
}

function filteredMemoryGraph(){
  const { focusNode, visibleTypes } = memoryGraphState;
  const types = ["user", "feedback", "project", "reference"];
  const shownTypes = types.filter(t => visibleTypes[t]);

  let nodesToShow = state.lastMemoryNodes.filter(n => shownTypes.includes(n.type || "reference"));
  let edgesToShow = state.lastMemoryEdges;

  const query = memoryGraphState.searchQuery.trim().toLocaleLowerCase();
  if (query){
    const matches = new Set(nodesToShow
      .filter(n => (n.searchText || `${n.id} ${n.description || ""} ${n.type || ""}`).toLocaleLowerCase().includes(query))
      .map(n => n.id));
    // Keep directly-related hubs visible so a search result still answers "what main object
    // does this belong to?" instead of turning into an isolated dot/card.
    state.lastMemoryEdges.forEach(edge => {
      const from = state.lastMemoryNodes.find(n => n.id === edge.from);
      const to = state.lastMemoryNodes.find(n => n.id === edge.to);
      if (matches.has(edge.from) && to?.isHub) matches.add(edge.to);
      if (matches.has(edge.to) && from?.isHub) matches.add(edge.from);
    });
    nodesToShow = nodesToShow.filter(n => matches.has(n.id));
  }

  if (memoryGraphState.viewMode === "timeline" && memoryGraphState.timelineDays !== "all"){
    const days = Math.max(1, Number(memoryGraphState.timelineDays) || 30);
    const cutoff = Date.now() - days * 86400000;
    nodesToShow = nodesToShow.filter(n => n.isHub || Date.parse(n.createdAt || "") >= cutoff);
  }

  if (focusNode){
    const focusSet = new Set([focusNode]);
    state.lastMemoryEdges.forEach(e => {
      if (e.from === focusNode) focusSet.add(e.to);
      if (e.to === focusNode) focusSet.add(e.from);
    });
    nodesToShow = nodesToShow.filter(n => focusSet.has(n.id));
    edgesToShow = edgesToShow.filter(e => focusSet.has(e.from) && focusSet.has(e.to));
  }

  const visibleIds = new Set(nodesToShow.map(n => n.id));
  edgesToShow = edgesToShow.filter(e => visibleIds.has(e.from) && visibleIds.has(e.to));
  return { nodes: nodesToShow, edges: edgesToShow };
}

function formatMemoryDate(value, withYear = true){
  const date = new Date(value);
  if (!Number.isFinite(date.getTime())) return "Undated";
  return new Intl.DateTimeFormat(undefined, withYear
    ? { day: "numeric", month: "short", year: "numeric" }
    : { day: "numeric", month: "short" }).format(date);
}

function ticketUrl(ref){
  if (ref.url) return ref.url;
  const doc = state.lastTicketDocs.find(candidate => {
    const data = candidate.data?.() || {};
    return (data.key || candidate.id || "").toUpperCase() === ref.key;
  });
  const data = doc?.data?.() || {};
  return data.url || jiraHref(ref.key);
}

function appendTicketLinks(container, memory, compact = false){
  const refs = memory.ticketRefs || [];
  if (!refs.length) return;
  const row = el("div", compact ? "memoryticketlinks compact" : "memoryticketlinks");
  refs.forEach(ref => {
    const href = ticketUrl(ref);
    if (!href) return;
    const link = el("a", "memoryticketlink", `${ref.key} ↗`);
    link.href = href;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    link.title = `Open ${ref.key} in the ticket tracker`;
    link.addEventListener("click", event => event.stopPropagation());
    row.appendChild(link);
  });
  if (row.children.length) container.appendChild(row);
}

function renderMemoryTimeline(nodesToShow, edgesToShow, focusId = null){
  if (visNetworkInstance){ visNetworkInstance.destroy(); visNetworkInstance = null; }
  memoryCanvasEl.innerHTML = "";
  memoryCanvasEl.classList.add("timeline-mode");

  const hubs = nodesToShow.filter(n => n.isHub);
  const memories = nodesToShow.filter(n => !n.isHub).sort((a, b) => {
    const aTime = Date.parse(a.createdAt || "");
    const bTime = Date.parse(b.createdAt || "");
    if (!Number.isFinite(aTime) && !Number.isFinite(bTime)) return a.id.localeCompare(b.id);
    if (!Number.isFinite(aTime)) return 1;
    if (!Number.isFinite(bTime)) return -1;
    return aTime - bTime || a.id.localeCompare(b.id);
  });
  if (!memories.length){
    const message = memoryGraphState.searchQuery
      ? "No memories match this search in the selected time window."
      : "No memories fall in the selected time window.";
    memoryCanvasEl.appendChild(el("div", "empty-state", message));
    return;
  }

  const viewport = el("div", "memorytimeline");
  viewport.setAttribute("aria-label", "Memory repository timeline");
  const width = Math.max(memoryCanvasEl.clientWidth || 900, memories.length * 150 + 120);
  const baselineY = 355;
  const lanes = [];
  const eventPositions = new Map();
  const datedTimes = memories.map(n => Date.parse(n.createdAt || "")).filter(Number.isFinite);
  const windowDays = memoryGraphState.timelineDays === "all" ? null : Math.max(1, Number(memoryGraphState.timelineDays) || 30);
  const now = Date.now();
  const minTime = windowDays ? now - windowDays * 86400000 : (datedTimes.length ? Math.min(...datedTimes) : now);
  // Keep "today" on the ruler so the user can see how old the newest knowledge is, rather
  // than stretching the newest memory to the far edge and implying it happened now.
  const maxTime = Math.max(now, datedTimes.length ? Math.max(...datedTimes) : now);
  const span = Math.max(maxTime - minTime, 1);
  memories.forEach((memory, index) => {
    const time = Date.parse(memory.createdAt || "");
    const x = Number.isFinite(time)
      ? 70 + ((time - minTime) / span) * (width - 140)
      : width - 70;
    let lane = lanes.findIndex(lastX => x - lastX >= 138);
    if (lane < 0){ lane = lanes.length; lanes.push(-Infinity); }
    lanes[lane] = x;
    eventPositions.set(memory.id, { x, lane });
  });
  const height = baselineY + 108 + Math.max(0, lanes.length - 1) * 78;
  const stage = el("div", "memorytimeline-stage");
  stage.style.width = `${width}px`;
  stage.style.height = `${height}px`;

  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("class", "memorytimeline-lines");
  svg.setAttribute("width", String(width));
  svg.setAttribute("height", String(height));
  const axis = document.createElementNS("http://www.w3.org/2000/svg", "line");
  axis.setAttribute("x1", "36"); axis.setAttribute("x2", String(width - 36));
  axis.setAttribute("y1", String(baselineY)); axis.setAttribute("y2", String(baselineY));
  axis.setAttribute("class", "memorytimeline-axis");
  svg.appendChild(axis);

  // A real ruler: weekly/fortnightly/monthly tick density follows the selected span, and
  // today remains explicit. The axis is intentionally muted; event markers carry the color.
  const spanDays = span / 86400000;
  const tickEveryDays = spanDays <= 45 ? 7 : (spanDays <= 120 ? 14 : 30);
  const tickDates = [];
  const cursor = new Date(minTime);
  cursor.setHours(0, 0, 0, 0);
  while (cursor.getTime() <= maxTime){
    tickDates.push(new Date(cursor));
    cursor.setDate(cursor.getDate() + tickEveryDays);
  }
  tickDates.forEach(date => {
    const x = 70 + ((date.getTime() - minTime) / span) * (width - 140);
    if (x < 36 || x > width - 36) return;
    const tick = document.createElementNS("http://www.w3.org/2000/svg", "line");
    tick.setAttribute("x1", String(x)); tick.setAttribute("x2", String(x));
    tick.setAttribute("y1", String(baselineY - 5)); tick.setAttribute("y2", String(baselineY + 5));
    tick.setAttribute("class", "memorytimeline-tick"); svg.appendChild(tick);
    const label = el("span", "memorytimeline-month", new Intl.DateTimeFormat(undefined, { day: "numeric", month: "short" }).format(date));
    label.style.left = `${x}px`; label.style.top = `${baselineY - 27}px`; stage.appendChild(label);
  });
  const todayX = 70 + ((now - minTime) / span) * (width - 140);
  if (todayX >= 36 && todayX <= width - 36){
    const todayTick = document.createElementNS("http://www.w3.org/2000/svg", "line");
    todayTick.setAttribute("x1", String(todayX)); todayTick.setAttribute("x2", String(todayX));
    todayTick.setAttribute("y1", String(baselineY - 11)); todayTick.setAttribute("y2", String(baselineY + 11));
    todayTick.setAttribute("class", "memorytimeline-tick today"); svg.appendChild(todayTick);
    const todayLabel = el("span", "memorytimeline-month today", "Today");
    todayLabel.style.left = `${todayX}px`; todayLabel.style.top = `${baselineY - 46}px`; stage.appendChild(todayLabel);
  }
  stage.prepend(svg);

  memories.forEach(memory => {
    const position = eventPositions.get(memory.id);
    const marker = el("span", "memorytimeline-marker", "");
    marker.style.left = `${position.x}px`; marker.style.top = `${baselineY - 5}px`;
    marker.style.background = MEMORY_TYPE_COLOR[memory.type] || "#8A8F98";
    stage.appendChild(marker);
    const card = el("div", "memorytimeline-memory", "");
    card.tabIndex = 0;
    card.setAttribute("role", "button");
    card.dataset.memoryId = memory.id;
    if (memory.id === focusId) card.classList.add("selected");
    card.style.left = `${position.x}px`;
    card.style.top = `${baselineY + 18 + position.lane * 78}px`;
    card.title = `${memory.description || memory.id}\nCreated ${formatMemoryDate(memory.createdAt)} from repository history`;
    card.appendChild(el("span", "memorytimeline-date", formatMemoryDate(memory.createdAt, false)));
    card.appendChild(el("span", "memorytimeline-name", memory.id.replaceAll("-", " ")));
    appendTicketLinks(card, memory, true);
    const selectMemory = () => {
      stage.querySelectorAll(".memorytimeline-memory.selected").forEach(item => item.classList.remove("selected"));
      card.classList.add("selected");
      openMemoryPanel(memory.id);
    };
    card.addEventListener("click", selectMemory);
    card.addEventListener("keydown", event => {
      if (event.key === "Enter" || event.key === " "){ event.preventDefault(); selectMemory(); }
    });
    stage.appendChild(card);
  });
  viewport.appendChild(stage);
  memoryCanvasEl.appendChild(viewport);

  // The object rail lives outside the scrolling stage, so the main objects follow along as
  // the timeline moves. Its connection paths are recalculated against the current scrollLeft
  // and only shown for memory points in view; this keeps the relationship readable instead of
  // leaving the object node thousands of pixels behind.
  const overlay = el("div", "memorytimeline-overlay");
  const overlaySvg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  overlaySvg.setAttribute("class", "memorytimeline-overlay-lines");
  overlay.appendChild(overlaySvg);
  const visibleHubs = hubs.filter(hub => edgesToShow.some(edge =>
    (edge.from === hub.id && eventPositions.has(edge.to)) || (edge.to === hub.id && eventPositions.has(edge.from))));
  const overlayWidth = memoryCanvasEl.clientWidth || 900;
  const compactObjects = overlayWidth < 620;
  const hubPositions = new Map();
  visibleHubs.forEach((hub, index) => {
    const x = compactObjects ? 104 : ((index + 1) / (visibleHubs.length + 1)) * overlayWidth;
    const y = compactObjects ? 38 + index * 58 : 42;
    hubPositions.set(hub.id, { x, y });
    const button = el("button", "memorytimeline-object", hub.id.replaceAll("-", " "));
    button.type = "button";
    button.title = `${hub.description || hub.id}\nStays visible while the timeline scrolls`;
    button.style.left = `${x}px`; button.style.top = `${y}px`;
    button.addEventListener("click", () => openMemoryPanel(hub.id));
    overlay.appendChild(button);
  });
  const connections = [];
  edgesToShow.forEach(edge => {
    const hubId = hubPositions.has(edge.from) ? edge.from : (hubPositions.has(edge.to) ? edge.to : null);
    if (!hubId) return;
    const memoryId = hubId === edge.from ? edge.to : edge.from;
    if (!eventPositions.has(memoryId)) return;
    const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
    path.setAttribute("class", "memorytimeline-link");
    overlaySvg.appendChild(path);
    connections.push({ path, hubId, memoryId });
  });
  function updateStickyConnections(){
    const viewportWidth = viewport.clientWidth || overlayWidth;
    connections.forEach(connection => {
      const from = hubPositions.get(connection.hubId);
      const event = eventPositions.get(connection.memoryId);
      const x = event.x - viewport.scrollLeft;
      const y = baselineY - viewport.scrollTop;
      const onScreen = x >= 0 && x <= viewportWidth && y >= 0 && y <= memoryCanvasEl.clientHeight;
      connection.path.style.display = onScreen ? "" : "none";
      if (onScreen) connection.path.setAttribute("d", `M ${from.x} ${from.y + 23} C ${from.x} ${from.y + 100}, ${x} ${Math.max(from.y + 100, y - 80)}, ${x} ${y}`);
    });
  }
  viewport.addEventListener("scroll", updateStickyConnections, { passive: true });
  memoryCanvasEl.appendChild(overlay);
  updateStickyConnections();
  if (focusId){
    const focused = stage.querySelector(`[data-memory-id="${focusId}"]`);
    if (focused?.scrollIntoView) focused.scrollIntoView({ behavior: "smooth", block: "nearest", inline: "center" });
  }
}

function renderMemoryNetwork(nodesToShow, edgesToShow, focusId = null){
  memoryCanvasEl.classList.remove("timeline-mode");
  memoryCanvasEl.innerHTML = "";
  const nodes = new vis.DataSet(nodesToShow.map(nodeSpec));
  const edges = new vis.DataSet(edgesToShow.map(e => ({ from: e.from, to: e.to })));
  if (visNetworkInstance) visNetworkInstance.destroy();
  visNetworkInstance = new vis.Network(memoryCanvasEl, { nodes, edges }, networkOptions(memoryGraphState.springLength));
  freezeOnceStable(visNetworkInstance);
  visNetworkInstance.on("click", (params) => {
    if (params.nodes.length) openMemoryPanel(params.nodes[0]);
  });
  if (focusId && nodesToShow.some(n => n.id === focusId)){
    visNetworkInstance.once("afterDrawing", () => {
      visNetworkInstance.selectNodes([focusId]);
      visNetworkInstance.focus(focusId, { scale: 1.1, animation: true });
    });
  }
}

function renderMemoryVisualization(focusId = null){
  const filtered = filteredMemoryGraph();
  if (memoryGraphState.viewMode === "timeline") renderMemoryTimeline(filtered.nodes, filtered.edges, focusId);
  else renderMemoryNetwork(filtered.nodes, filtered.edges, focusId);
  const resultEl = document.getElementById("memorySearchResult");
  if (resultEl){
    const count = filtered.nodes.filter(n => !n.isHub).length;
    resultEl.textContent = memoryGraphState.searchQuery ? `${count} matching ${count === 1 ? "memory" : "memories"}` : "";
  }
}

export function applyMemoryGraphFilters(){
  const filtered = filteredMemoryGraph();
  if (memoryGraphState.viewMode === "timeline" || !visNetworkInstance){
    renderMemoryVisualization();
    return;
  }

  const nodes = new vis.DataSet(filtered.nodes.map(nodeSpec));
  const edges = new vis.DataSet(filtered.edges.map(e => ({ from: e.from, to: e.to })));
  visNetworkInstance.setData({ nodes, edges });
  const resultEl = document.getElementById("memorySearchResult");
  if (resultEl){
    const count = filtered.nodes.filter(n => !n.isHub).length;
    resultEl.textContent = memoryGraphState.searchQuery ? `${count} matching ${count === 1 ? "memory" : "memories"}` : "";
  }
}

export async function renderMemoryGraph(focusId){
  // Diagram expansion is a detail-panel state, not a memory-page preference. The same
  // `.memorywrap` element survives hash-route changes, so leaving this class behind makes
  // the next plain memory render look like an empty full-width panel with the graph pushed
  // underneath it. Always return to the canonical split layout before rebuilding the page.
  const memoryWrapEl = memoryPanelEl.closest(".memorywrap");
  if (memoryWrapEl) memoryWrapEl.classList.remove("expanded");
  memoryPanelEl.scrollTop = 0;
  memoryPanelEl.innerHTML = "";
  memoryPanelEl.appendChild(el("div","empty-state","Click a node to view or edit it."));
  memoryGraphSubEl.textContent = "loading…";
  const res = await apiJson("/api/memory-graph").catch(() => null);
  if (!res || !res.ok){
    memoryCanvasEl.innerHTML = "";
    memoryCanvasEl.appendChild(el("div","empty-state","Couldn't load the memory graph: " + ((res && res.error) || "server unreachable")));
    memoryGraphSubEl.textContent = "";
    return;
  }
  state.lastMemoryNodes = res.nodes;
  state.lastMemoryEdges = res.edges;
  memoryGraphSubEl.textContent = `${res.nodes.length} memories, ${res.edges.length} links · ${res.source === "git" ? "Git repository history" : "unversioned source"}`;

  // Search and view controls remain mounted in both graph and timeline mode. Search covers
  // full memory content returned by the local repository endpoint, not only visible labels.
  const controlsEl = document.getElementById("memoryControls");
  controlsEl.innerHTML = "";
  const searchGroup = el("div", "controlgroup memorysearchgroup");
  const searchInput = document.createElement("input");
  searchInput.type = "search";
  searchInput.className = "memorysearch";
  searchInput.placeholder = "Search memories, systems, tickets…";
  searchInput.setAttribute("aria-label", "Search memory repository");
  searchInput.value = memoryGraphState.searchQuery;
  const searchResult = el("span", "memorysearchresult", "");
  searchResult.id = "memorySearchResult";
  searchInput.addEventListener("input", debounce(() => {
    memoryGraphState.searchQuery = searchInput.value;
    memoryGraphState.focusNode = null;
    renderMemoryVisualization();
  }, 120));
  searchGroup.appendChild(searchInput);
  searchGroup.appendChild(searchResult);
  controlsEl.appendChild(searchGroup);

  const viewGroup = el("div", "controlgroup memoryviewtoggle");
  viewGroup.setAttribute("aria-label", "Memory view");
  [["graph", "Graph"], ["timeline", "Timeline"]].forEach(([mode, label]) => {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "typefilter" + (memoryGraphState.viewMode === mode ? " active" : "");
    btn.textContent = label;
    btn.addEventListener("click", () => {
      memoryGraphState.viewMode = mode;
      localStorage.setItem("wmp.memoryView", mode);
      viewGroup.querySelectorAll("button").forEach(item => item.classList.toggle("active", item === btn));
      renderMemoryVisualization();
      expandBtn.hidden = mode === "timeline";
      spacingGroup.hidden = mode === "timeline";
      timelineGroup.hidden = mode !== "timeline";
    });
    viewGroup.appendChild(btn);
  });
  controlsEl.appendChild(viewGroup);

  const timelineGroup = el("div", "controlgroup memorytimelinefilter");
  timelineGroup.appendChild(el("span", "controllabel", "Window:"));
  const windowSelect = document.createElement("select");
  windowSelect.setAttribute("aria-label", "Memory timeline window");
  [["all", "All history"], ["7", "Last 7 days"], ["30", "Last 30 days"], ["90", "Last 90 days"],
   ["180", "Last 180 days"], ["custom", "Last n days…"]].forEach(([value, label]) => {
    const option = document.createElement("option");
    option.value = value; option.textContent = label;
    if (value === memoryGraphState.timelineDays || (value === "custom" && !["all", "7", "30", "90", "180"].includes(memoryGraphState.timelineDays))) option.selected = true;
    windowSelect.appendChild(option);
  });
  const customDays = document.createElement("input");
  customDays.type = "number";
  customDays.min = "1"; customDays.max = "3650";
  customDays.className = "memorytimelinedays";
  customDays.setAttribute("aria-label", "Number of days in memory timeline");
  customDays.value = ["all", "7", "30", "90", "180"].includes(memoryGraphState.timelineDays) ? "30" : memoryGraphState.timelineDays;
  customDays.hidden = windowSelect.value !== "custom";
  const applyTimelineDays = value => {
    memoryGraphState.timelineDays = value;
    localStorage.setItem("wmp.memoryTimelineDays", value);
    renderMemoryVisualization();
  };
  windowSelect.addEventListener("change", () => {
    customDays.hidden = windowSelect.value !== "custom";
    if (windowSelect.value === "custom") applyTimelineDays(customDays.value || "30");
    else applyTimelineDays(windowSelect.value);
  });
  customDays.addEventListener("change", () => applyTimelineDays(String(Math.max(1, Number(customDays.value) || 30))));
  timelineGroup.appendChild(windowSelect);
  timelineGroup.appendChild(customDays);
  timelineGroup.hidden = memoryGraphState.viewMode !== "timeline";
  controlsEl.appendChild(timelineGroup);

  const group = el("div","controlgroup");
  group.appendChild(el("span","controllabel","Type:"));
  ["user", "feedback", "project", "reference"].forEach(type => {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "typefilter active";
    btn.textContent = type[0].toUpperCase() + type.slice(1);
    btn.style.borderColor = MEMORY_TYPE_COLOR[type];
    btn.style.color = MEMORY_TYPE_COLOR[type];
    btn.classList.toggle("active", memoryGraphState.visibleTypes[type]);
    btn.addEventListener("click", () => {
      memoryGraphState.visibleTypes[type] = !memoryGraphState.visibleTypes[type];
      btn.classList.toggle("active");
      applyMemoryGraphFilters();
    });
    group.appendChild(btn);
  });
  const expandBtn = document.createElement("button");
  expandBtn.type = "button";
  expandBtn.textContent = memoryGraphState.focusNode ? "Show all" : "Focus mode";
  expandBtn.style.marginLeft = "auto";
  expandBtn.addEventListener("click", () => {
    if (memoryGraphState.focusNode){
      memoryGraphState.focusNode = null;
      expandBtn.textContent = "Focus mode";
    } else if (visNetworkInstance){
      const selected = visNetworkInstance.getSelectedNodes();
      if (selected.length){
        memoryGraphState.focusNode = selected[0];
        expandBtn.textContent = "Show all";
      }
    }
    applyMemoryGraphFilters();
  });
  group.appendChild(expandBtn);
  controlsEl.appendChild(group);

  const spacingGroup = el("div","controlgroup");
  spacingGroup.appendChild(el("span","controllabel","Spacing:"));
  const spacingSlider = document.createElement("input");
  spacingSlider.type = "range";
  spacingSlider.min = "100"; spacingSlider.max = "420"; spacingSlider.step = "10";
  spacingSlider.value = String(memoryGraphState.springLength);
  spacingSlider.className = "spacingslider";
  spacingSlider.addEventListener("input", () => {
    memoryGraphState.springLength = Number(spacingSlider.value);
    if (visNetworkInstance){
      visNetworkInstance.setOptions(networkOptions(memoryGraphState.springLength));
      freezeOnceStable(visNetworkInstance);
    }
  });
  spacingGroup.appendChild(spacingSlider);
  spacingGroup.hidden = memoryGraphState.viewMode === "timeline";
  controlsEl.appendChild(spacingGroup);
  expandBtn.hidden = memoryGraphState.viewMode === "timeline";
  renderMemoryVisualization(focusId);
  if (focusId && res.nodes.some(n => n.id === focusId)){
    await openMemoryPanel(focusId);
  }
}

async function openMemoryPanel(memoryId){
  memoryPanelEl.innerHTML = "";
  const meta = state.lastMemoryNodes.find(n => n.id === memoryId) || {};
  memoryPanelEl.appendChild(el("h3",null,memoryId));
  if (meta.type) memoryPanelEl.appendChild(el("div","memorypaneltype",meta.type));
  if (meta.description) memoryPanelEl.appendChild(el("div","memorypaneldesc",meta.description));
  appendTicketLinks(memoryPanelEl, meta);

  // Show categories that reference this memory
  const usingCats = state.categories.filter(c => c.memories && c.memories.includes(memoryId));
  if (usingCats.length){
    memoryPanelEl.appendChild(el("div","memorypanellabel","Used by"));
    const catChips = el("div","chiprow");
    usingCats.forEach(c => {
      const chip = el("span","chip", c.name);
      chip.style.cursor = "pointer";
      chip.addEventListener("click", () => { location.hash = routeHash("#/category/" + c.id); });
      catChips.appendChild(chip);
    });
    memoryPanelEl.appendChild(catChips);
  }

  // Connected memories are shown via the graph's own edges (vis-network
  // highlights them on select) rather than parsed here — that would require
  // re-parsing this doc's body for [[wikilinks]], which the graph already did
  // server-side to build the edge list in the first place.

  const res = await apiJson("/api/memory-graph/" + encodeURIComponent(memoryId)).catch(() => null);
  if (!res || !res.ok){
    memoryPanelEl.appendChild(el("div","empty-state","Couldn't load this memory's content."));
    return;
  }

  const diagramHeader = el("div","panelsectionhead");
  diagramHeader.appendChild(el("span","memorypanellabel","Diagram"));
  const expandBtn = document.createElement("button");
  expandBtn.type = "button";
  expandBtn.className = "panelminorbtn";
  const wrapEl = memoryPanelEl.closest(".memorywrap");
  const exitExpandedBtn = document.createElement("button");
  exitExpandedBtn.type = "button";
  exitExpandedBtn.className = "memoryexpandexit";
  exitExpandedBtn.textContent = "← Back to memory view";
  exitExpandedBtn.title = "Restore the regular graph and memory panel layout";
  memoryPanelEl.prepend(exitExpandedBtn);

  const setExpanded = expanded => {
    wrapEl.classList.toggle("expanded", expanded);
    expandBtn.textContent = expanded ? "Collapse ⤡" : "Expand ⤢";
    if (!expanded){
      memoryPanelEl.scrollTop = 0;
      if (wrapEl.scrollIntoView) wrapEl.scrollIntoView({ behavior: "smooth", block: "start" });
    }
  };
  setExpanded(wrapEl.classList.contains("expanded"));
  expandBtn.addEventListener("click", () => setExpanded(!wrapEl.classList.contains("expanded")));
  exitExpandedBtn.addEventListener("click", () => setExpanded(false));
  diagramHeader.appendChild(expandBtn);
  memoryPanelEl.appendChild(diagramHeader);

  const diagramEl = el("div","memorydiagram");
  memoryPanelEl.appendChild(diagramEl);

  const genBar = el("div","memorygenbar");
  const genBtn = document.createElement("button");
  genBtn.type = "button";
  const genMsg = el("span","memorygenmsg","");
  genBar.appendChild(genBtn);
  genBar.appendChild(genMsg);
  memoryPanelEl.appendChild(genBar);

  function showDiagramFrom(body){
    const source = extractMermaidFence(body);
    genBtn.textContent = source ? "Regenerate diagram" : "Generate diagram";
    if (source){
      renderMermaidInto(diagramEl, source);
    } else {
      diagramEl.innerHTML = "";
      diagramEl.appendChild(el("div","empty-state","No diagram yet — click Generate, or write a ```mermaid fence below."));
    }
  }

  const contentHeader = el("div","panelsectionhead");
  contentHeader.appendChild(el("span","memorypanellabel","Content"));
  const viewToggleBtn = document.createElement("button");
  viewToggleBtn.type = "button";
  viewToggleBtn.className = "panelminorbtn";
  contentHeader.appendChild(viewToggleBtn);
  memoryPanelEl.appendChild(contentHeader);

  // Rendered view (headers/bullets/code/wikilinks via the same mdLite this app already uses
  // for doc content — reused here rather than syntax-highlighting inside the raw textarea,
  // which a plain <textarea> can't do) is the default; the textarea is the actual edit/save
  // surface, toggled into view on demand.
  const readView = el("div","docbody memoryreadview");
  memoryPanelEl.appendChild(readView);

  const textarea = document.createElement("textarea");
  textarea.className = "memoryedit";
  textarea.value = res.content;
  textarea.hidden = true;
  memoryPanelEl.appendChild(textarea);

  function stripFrontmatter(text){
    if (!text.startsWith("---")) return text;
    const end = text.indexOf("\n---", 3);
    return end === -1 ? text : text.slice(end + 4).replace(/^\s+/, "");
  }
  function renderReadView(){
    readView.innerHTML = mdLite(stripFrontmatter(textarea.value)) || "<p><em>(empty)</em></p>";
    readView.querySelectorAll("[data-memory-ref]").forEach(refEl => {
      refEl.addEventListener("click", () => { location.hash = routeHash("#/memory/" + encodeURIComponent(refEl.dataset.memoryRef)); });
    });
  }
  function setEditing(editing){
    textarea.hidden = !editing;
    readView.hidden = editing;
    viewToggleBtn.textContent = editing ? "View" : "Edit source";
    if (!editing) renderReadView();
  }
  setEditing(false);
  viewToggleBtn.addEventListener("click", () => setEditing(textarea.hidden));

  showDiagramFrom(textarea.value);
  // Live preview: edit the fence, watch the diagram redraw — this is what makes the diagram
  // "editable/annotatable" without a separate node-drag editor (see MEMORY_FORMAT.md).
  textarea.addEventListener("input", debounce(() => showDiagramFrom(textarea.value), 400));

  async function triggerGenerate(){
    genBtn.disabled = true;
    genMsg.textContent = "Generating…";
    try {
      const genRes = await apiJson("/api/memory-graph/" + encodeURIComponent(memoryId) + "/diagram", { method: "POST" });
      if (!genRes.ok) throw new Error(genRes.error || "failed");
      textarea.value = genRes.content;
      showDiagramFrom(textarea.value);
      if (textarea.hidden) renderReadView();
      genMsg.textContent = "Generated ✓ (saved)";
    } catch (e) {
      genMsg.textContent = "Couldn't generate: " + e.message;
    } finally {
      genBtn.disabled = false;
    }
  }
  genBtn.addEventListener("click", triggerGenerate);

  // A memory with no diagram yet drafts one automatically on first open, rather than making
  // every memory require a manual click before it shows anything — this is a one-time cost per
  // memory: once drafted, the fence is persisted in the file, so reopening the same memory
  // later finds it immediately and never re-triggers this.
  if (!extractMermaidFence(textarea.value)) triggerGenerate();

  const saveBar = el("div","memorysavebar");
  const saveBtn = document.createElement("button");
  saveBtn.type = "button";
  saveBtn.textContent = "Save";
  const saveMsg = el("span","memorysavemsg","");
  saveBar.appendChild(saveBtn);
  saveBar.appendChild(saveMsg);
  memoryPanelEl.appendChild(saveBar);

  saveBtn.addEventListener("click", async () => {
    saveBtn.disabled = true;
    saveMsg.textContent = "Saving…";
    try {
      const putRes = await apiJson("/api/memory-graph/" + encodeURIComponent(memoryId), {
        method: "PUT", body: JSON.stringify({ content: textarea.value })
      });
      if (!putRes.ok) throw new Error(putRes.error || "failed");
      saveMsg.textContent = "Saved ✓";
      // Frontmatter/links may have changed — re-render the graph, keeping this node focused.
      await renderMemoryGraph(memoryId);
    } catch (e) {
      saveMsg.textContent = "Couldn't save: " + e.message;
    } finally {
      saveBtn.disabled = false;
    }
  });
}
