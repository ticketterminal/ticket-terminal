import { apiJson, withWorkspace } from "./api.js";
import { state } from "./state.js";
import { createAgentTrailView } from "./agent-trail.js";
import { el } from "./dom-utils.js";
import { routeHash } from "./workspaces.js";
import { reloadBoard } from "./polling.js";
import { saveBoardState } from "./board-state.js";

let active = null;
let statsTimer = null;

function detachWorkspaceChat(){
  const previous = active;
  active = null;
  clearInterval(statsTimer);
  previous?.view.shell.disposeTicketTerminal?.();
}

function visibleTicketSnapshot(){
  const views = ["searchResults", state.viewMode === "workflow" ? "workflowView" : state.viewMode === "status" ? "statusBoardView" : state.viewMode === "flat" ? "allTicketsView" : "lanes"];
  const host = views.map(id => document.getElementById(id)).find(node => node && !node.hidden);
  const keys = new Set([...(host?.querySelectorAll(".ticketrow[data-ticket-key]") || [])]
    .filter(row => !row.hidden && !row.closest("[hidden]"))
    .map(row => row.dataset.ticketKey));
  const docs = state.lastTicketDocs.map(doc => typeof doc.data === "function" ? doc.data() : doc);
  return docs.filter(ticket => keys.has(ticket.key)).slice(0, 100).map(ticket => ({
    key:ticket.key, summary:ticket.summary || "", status:ticket.jiraStatus || "",
  }));
}

async function prepareContext(shareTickets, key){
  return apiJson("/api/workspace-agent/context?session=" + encodeURIComponent(key), {
    method:"POST", headers:{"Content-Type":"application/json"},
    body:JSON.stringify({shareTickets, tickets:shareTickets ? visibleTicketSnapshot() : []}),
  });
}

function costText(row){
  if (!row) return "Cost pending";
  const parts = ["$" + Number(row.cost || 0).toFixed(2)];
  if (row.models?.length) parts.push(row.models.join(", "));
  if (row.calls != null) parts.push(row.calls + " calls");
  const tokens = Number(row.inputTokens || 0) + Number(row.outputTokens || 0);
  if (tokens) parts.push(tokens.toLocaleString() + " tokens");
  return parts.join(" · ");
}

function renderStats(host, response){
  host.replaceChildren();
  host.appendChild(el("strong", null, costText(response.cost)));
  const memory = Object.entries(response.memory || {}).sort((a,b) => b[1] - a[1]);
  if (!memory.length){
    host.appendChild(el("span", "workspaceagent-muted", "No memory reads recorded yet"));
    return;
  }
  const chips = el("div", "workspaceagent-memorychips");
  memory.forEach(([id,count]) => {
    const button = el("button", "agenttrail-resource memory", "Memory · " + id + " ×" + count);
    button.type = "button";
    button.addEventListener("click", () => { location.hash = routeHash("#/memory/" + encodeURIComponent(id)); });
    chips.appendChild(button);
  });
  host.appendChild(chips);
}

async function moveConversationToWorkflow(result, provider){
  const generation = state.boardGeneration;
  state.viewMode = "workflow";
  state.searchQuery = "";
  state.filterPerson = "";
  state.filterInProgress = false;
  state.selectedStatuses?.add(result.ticket.jiraStatus || "");
  state.selectedTeams?.add("");
  state.selectedAssignees?.add("");
  state.expandedTickets.add(result.ticket.key);
  state.terminalPanels[result.ticket.key + ":" + provider] = {visible:true};
  saveBoardState();
  try { localStorage.setItem("wmp.viewMode", "workflow"); } catch (_) { /* unavailable */ }
  const search = document.getElementById("ticketSearch");
  if (search) search.value = "";
  document.getElementById("workspaceAgent").open = false;
  document.getElementById("ticketsSection").open = true;
  await reloadBoard();
  if (generation !== state.boardGeneration) return;
  const workflow = document.getElementById("workflowView");
  const row = workflow.hidden ? null : [...workflow.querySelectorAll(".ticketrow")].find(item => item.dataset.ticketKey === result.ticket.key);
  if (row) row.scrollIntoView?.({behavior:"smooth", block:"center"});
  else location.hash = routeHash("#/terminal/" + encodeURIComponent(result.ticket.key) + "/" + provider);
}

function promotionProgress(host, provider, tracker){
  host.hidden = false;
  host.classList.remove("workspaceagent-proposal-created");
  host.replaceChildren();
  const title = el("span", "workspaceagent-kicker", "Creating ticket from " + (provider === "codex" ? "Codex" : "Claude") + " workspace session");
  const list = el("div", "workspaceagent-promotionsteps");
  const labels = ["Read the conversation", "Write title and description", "Create ticket in " + tracker, "Move and reopen the agent session"];
  const rows = labels.map((label,index) => {
    const row = el("div", "workspaceagent-promotionstep", "○ " + label);
    row.dataset.index = index;
    list.appendChild(row);
    return row;
  });
  const detail = el("div", "workspaceagent-promotiondetail");
  host.append(title, list, detail);
  function at(index, copy=""){
    rows.forEach((row,rowIndex) => {
      row.classList.toggle("done", rowIndex < index);
      row.classList.toggle("active", rowIndex === index);
      row.textContent = (rowIndex < index ? "✓ " : rowIndex === index ? "● " : "○ ") + labels[rowIndex];
    });
    if (copy) detail.textContent = copy;
  }
  function fail(copy){
    rows.forEach(row => row.classList.remove("active"));
    detail.className = "workspaceagent-promotiondetail error";
    detail.textContent = copy;
  }
  return {at,fail,detail};
}

export async function initWorkspaceAgent(){
  const details = document.getElementById("workspaceAgent");
  if (!details) return;
  details.open = localStorage.getItem("wmp.workspaceAgentOpen") === "true";
  const controls = document.getElementById("workspaceAgentControls");
  const chat = document.getElementById("workspaceAgentChat");
  const stats = document.getElementById("workspaceAgentStats");
  const proposal = document.getElementById("workspaceAgentProposal");
  const share = document.getElementById("workspaceAgentShareTickets");
  const send = document.getElementById("workspaceAgentSendTickets");
  const history = document.getElementById("workspaceAgentHistory");
  const status = document.getElementById("workspaceAgentStatus");
  const save = document.getElementById("workspaceAgentSave");
  const create = document.getElementById("workspaceAgentCreateTicket");
  const stop = document.getElementById("workspaceAgentStop");
  const recover = document.getElementById("workspaceAgentRecover");
  let selected = null;
  let rows = [];
  let trackers = [];
  let busy = false;

  details.addEventListener("toggle", () => {
    localStorage.setItem("wmp.workspaceAgentOpen", String(details.open));
    if (details.open) {
      if (selected && !active && !busy) {
        run(current => openChat(selected.provider, selected, current, {focus:false}));
      }
      return;
    }
    if (active) {
      detachWorkspaceChat();
      controls.querySelector(".agenttrail-toggle")?.remove();
      chat.replaceChildren();
      paintHistory();
    }
  });

  function paintHistory(){
    history.replaceChildren();
    for (const session of rows){
      const name = session.provider === "codex" ? "Codex" : "Claude";
      const date = session.savedAt || session.createdAt;
      const title = session.title || ((session.key === "__workspace__" ? "Previous " : "") + name + " session");
      const label = [title, date && new Date(date).toLocaleString(), session.savedAt && "Saved"].filter(Boolean);
      const row = el("div", "workspaceagent-historyentry");
      const button = el("button", "refreshbtn", label.join(" · "));
      button.type = "button";
      button.disabled = busy;
      button.setAttribute("aria-pressed", String(selected?.key === session.key && selected?.provider === session.provider));
      button.addEventListener("click", () => run(current => openChat(session.provider, session, current)));
      const rename = historyAction("✎", "Rename " + title, () => {
        const value = window.prompt("Rename session", session.title || "");
        if (value === null || !value.trim()) return;
        run(async current => {
          const result = await apiJson(historyUrl(session), {method:"PATCH", body:JSON.stringify({title:value})});
          if (!current()) return;
          if (!result.ok) throw new Error(result.error || "Could not rename session.");
          await refreshHistory();
        });
      });
      const remove = historyAction("×", "Delete " + title, () => {
        if (!window.confirm("Delete “" + title + "” from Session history? This closes its terminal and keeps the saved provider transcript.")) return;
        run(async current => {
          const result = await apiJson(historyUrl(session), {method:"DELETE"});
          if (!current()) return;
          if (!result.ok) throw new Error(result.error || "Could not delete session.");
          if (selected?.key === session.key && selected?.provider === session.provider) resetChat();
          await refreshHistory();
          status.textContent = "Session deleted from history.";
        });
      });
      remove.classList.add("workspaceagent-delete");
      row.append(button, rename, remove);
      history.appendChild(row);
    }
    if (!rows.length) history.appendChild(el("span", "workspaceagent-muted", "No workspace sessions yet."));
    save.disabled = busy || !selected;
    recover.disabled = busy || !selected;
    create.disabled = busy || !selected || !trackers.length;
    send.disabled = stop.disabled = busy || !active;
    controls.querySelectorAll("[data-provider]").forEach(button => { button.disabled = busy; });
  }

  function historyAction(icon, label, action){
    const button = el("button", "refreshbtn workspaceagent-historyaction", icon);
    button.type = "button";
    button.title = label;
    button.setAttribute("aria-label", label);
    button.disabled = busy;
    button.addEventListener("click", action);
    return button;
  }

  async function refreshHistory(){
    const generation = state.boardGeneration;
    const info = await apiJson("/api/workspace-agent");
    if (generation !== state.boardGeneration) return;
    rows = info.history || [];
    trackers = info.trackers || [];
    paintHistory();
  }

  async function run(action){
    if (busy) return;
    const generation = state.boardGeneration;
    busy = true;
    status.textContent = "";
    paintHistory();
    try {
      await action(() => generation === state.boardGeneration);
    } catch (error) {
      if (generation === state.boardGeneration) status.textContent = error.message;
    } finally {
      if (generation === state.boardGeneration){
        busy = false;
        paintHistory();
      }
    }
  }

  async function openChat(provider, session, current = () => true, {focus = true} = {}){
    const available = await fetch(withWorkspace("/api/terminal-providers")).then(response => response.json());
    if (!current()) return;
    if (!available.providers?.includes(provider)) throw new Error("Cannot open session. " + provider + " executable was not found.");
    let prompt = "";
    if (!session){
      const result = await post("/api/workspace-agent/sessions", {provider});
      if (!current()) return;
      if (!result.ok) throw new Error(result.error);
      session = result.session;
      const context = await prepareContext(share.checked, session.key);
      if (!current()) return;
      if (!context.ok) throw new Error(context.error);
      prompt = context.prompt;
    }
    detachWorkspaceChat();
    selected = session;
    if (!details.open) return;
    proposal.hidden = true;
    const {key} = session;
    const view = createAgentTrailView(key, provider, {key, summary:"Workspace conversation"});
    view.summaryToggle.remove();
    chat.replaceChildren(view.shell);
    controls.querySelector(".agenttrail-toggle")?.remove();
    controls.appendChild(view.toggle);
    active = {view};
    window.openTicketTerminal(view.terminal, key, prompt, {provider, workspace:state.workspaceSlug, focus, onClose:() => {
      if (active?.view !== view) return;
      view.shell.disposeAgentTrail?.();
      clearInterval(statsTimer);
      active = null;
      paintHistory();
    }});
    view.activate();
    const query = sessionQuery(session);
    const refreshStats = async () => {
      const response = await apiJson("/api/workspace-agent/stats" + query);
      if (active?.view !== view) return;
      renderStats(stats, response);
      const row = rows.find(item => item.key === key && item.provider === provider);
      if (response.title && row && !row.title && !busy){
        row.title = response.title;
        paintHistory();
      }
    };
    const pollStats = () => { if (!document.hidden) refreshStats().catch(() => {}); };
    stats.textContent = "Loading session usage…";
    pollStats();
    statsTimer = setInterval(pollStats, 10000);
    await refreshHistory();
  }

  controls.querySelectorAll("[data-provider]").forEach(button => button.addEventListener("click", () =>
    run(current => openChat(button.dataset.provider, null, current))));
  save.addEventListener("click", () => run(async current => {
    const {key, provider} = selected;
    const result = await post("/api/workspace-agent/sessions/" + encodeURIComponent(key) + "/save?provider=" + provider);
    if (!current()) return;
    if (!result.ok) throw new Error(result.error || "Could not save session.");
    status.textContent = "Session saved.";
    await refreshHistory();
  }));
  send.addEventListener("click", () => run(async current => {
    const terminal = active?.view.terminal;
    const context = await prepareContext(true, selected.key);
    if (!current()) return;
    if (!context.ok || !terminal?.sendTicketTerminalText?.(context.prompt, true)){
      throw new Error(context.error || "The terminal is not connected yet.");
    }
    status.textContent = "Sent " + context.ticketCount + " tickets.";
  }));
  create.addEventListener("click", () => run(async current => {
    const session = selected;
    const {provider, key} = session;
    const source = trackers.includes("jira") ? "jira" : trackers[0];
    const tracker = source === "jira" ? "Jira" : "Notion";
    const progress = promotionProgress(proposal, provider, tracker);
    try {
      progress.at(0, "Reading the saved conversation…");
      const drafted = await post("/api/workspace-agent/ticket-draft" + sessionQuery(session));
      if (!current()) return;
      if (!drafted.ok) throw new Error(drafted.error || "Could not draft the ticket.");
      progress.at(2, "Creating “" + drafted.draft.summary + "” in " + tracker + "…");
      const result = await post("/api/workspace-agent/tickets", {
        ...drafted.draft, source, provider, session:key, moveConversation:true,
      });
      if (!current()) return;
      if (!result.ok) throw new Error(result.error || "Could not create the ticket.");
      if (!result.conversationMoved){
        progress.fail("Created " + result.ticket.key + ". The conversation could not be moved.");
        return;
      }
      progress.at(3, "Created " + result.ticket.key + ". Reopening the session in Workflow…");
      resetChat();
      status.textContent = "Created " + result.ticket.key + ".";
      await moveConversationToWorkflow(result, provider);
      if (current()) await refreshHistory();
    } catch (error) {
      if (current()) progress.fail(error.message || "Ticket creation failed.");
    }
  }));
  stop.addEventListener("click", () => run(async () => {
    const {key, provider} = selected;
    const wireKey = provider === "codex" ? "codex:" + key : key;
    const result = await post("/api/running-processes/" + encodeURIComponent(wireKey) + "/kill");
    if (!result.ok) throw new Error(result.error || "No workspace session is running.");
  }));
  recover.addEventListener("click", () => run(async current => {
    const session = selected;
    status.textContent = "Recovering the saved conversation…";
    const result = await post("/api/workspace-agent/sessions/" + encodeURIComponent(session.key) + "/recover?provider=" + session.provider);
    if (!current()) return;
    if (!result.ok) throw new Error(result.error || "Could not recover the session.");
    await openChat(session.provider, session, current);
    if (current()) status.textContent = "";
  }));

  function resetChat(){
    detachWorkspaceChat();
    selected = null;
    controls.querySelector(".agenttrail-toggle")?.remove();
    chat.replaceChildren(el("div", "empty-state", "Start a new session or select one from history."));
    stats.textContent = "Open a Claude or Codex workspace chat to see cost and memory access.";
    proposal.hidden = true;
  }
  document.addEventListener("wmp:workspace-change", () => {
    busy = false;
    rows = [];
    trackers = [];
    share.checked = false;
    status.textContent = "";
    resetChat();
    paintHistory();
    refreshHistory().catch(error => { status.textContent = error.message; });
  });
  paintHistory();
  await refreshHistory().catch(error => { status.textContent = error.message; });
}

function sessionQuery({key, provider}){
  return "?provider=" + provider + "&session=" + encodeURIComponent(key);
}

function historyUrl({key, provider}){
  return "/api/workspace-agent/sessions/" + encodeURIComponent(key) + "?provider=" + provider;
}

function post(url, body){
  return apiJson(url, {method:"POST", ...(body && {
    headers:{"Content-Type":"application/json"}, body:JSON.stringify(body),
  })});
}
