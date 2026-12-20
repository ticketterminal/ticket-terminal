// The embedded terminal's lazy-start/close lifecycle. It mutates the shared
// liveTerminalCount gate that pauses full board reloads while a terminal is
// open, and starts the lightweight activity/cost polling used by mounted rows.
import { state } from "./state.js";
import { apiJson, withWorkspace } from "./api.js";
import { startAgentActivityPoll, startLiveStatsPoll, stopLiveStatsPoll } from "./polling.js";
import { el, categoryLabel } from "./dom-utils.js";
import { createAgentTrailView } from "./agent-trail.js";
import { getAgentPanelMode, getTerminalPanel, setTerminalPanel, setTicketExpanded } from "./board-state.js";

// Wires a ticket row's expand button so the embedded Claude terminal starts
// automatically the first time the row is expanded — no separate button.
// liveTerminalCount pauses reloadBoard() (see polling.js) for as long as this
// connection is actually live, decremented only when the WebSocket really
// closes — not when the panel is just collapsed, since collapsing shouldn't
// kill an in-progress Claude session.
export function attachTerminal(termHost, expandBtn, expandPanel, doc, data){
  expandBtn.setAttribute("aria-controls", expandPanel.id);
  expandBtn.setAttribute("aria-expanded", "false");
  const controls = document.createElement("div");
  controls.className = "terminal-controls";
  termHost.before(controls);
  termHost.hidden = true;
  // Demo tickets (see demo-data.js) never spawn a real PTY — there is no real
  // ticket behind them to run a session against. The expand/collapse wiring
  // below is unaffected (it isn't terminal-specific).
  if (data.isDemo){
    controls.appendChild(el("p", "demoterminalnote",
      "Demo tickets don't open real sessions. Connect Jira or Notion, then open a real ticket to start a Claude or Codex session."));
  } else for (const provider of ["claude", "codex"]){
    const view = createAgentTrailView(data.key, provider, data);
    const panel = view.shell;
    panel.hidden = true;
    termHost.parentElement.appendChild(panel);
    const button = document.createElement("button");
    button.type = "button";
    button.className = "refreshbtn";
    button.dataset.terminalProvider = provider;
    button.dataset.terminalStarted = "false";
    button.textContent = "Open " + (provider === "codex" ? "Codex" : "Claude");
    controls.appendChild(button);
    view.toggle.hidden = true;
    view.summaryToggle.hidden = true;
    controls.appendChild(view.toggle);
    controls.appendChild(view.summaryToggle);
    let started = false;
    const agentName = provider === "codex" ? "Codex" : "Claude";

    function detachEmbedded(){
      if (!started) return;
      panel.disposeTicketTerminal?.();
      releaseTerminal(panel);
      started = false;
      button.dataset.terminalStarted = "false";
      button.textContent = "Resume " + agentName;
      view.toggle.hidden = true;
      view.summaryToggle.hidden = true;
      panel.hidden = true;
    }
    button.detachEmbedded = detachEmbedded;

    // The actual spawn/attach, split out from the click handler so "hand the
    // session back" (bigger-tab close) can force it open without depending
    // on the button's current hidden/started state the way a plain click does.
    async function openEmbedded({focus = true} = {}){
      if (button.disabled || started) return;
      button.disabled = true;
      try {
        const response = await fetch(withWorkspace("/api/terminal-providers"));
        if (response.status === 404) throw new Error("Restart the Ticket Terminal server to load agent support.");
        if (!response.ok) throw new Error("Could not check installed agents (HTTP " + response.status + ").");
        const available = await response.json();
        if (!available.providers.includes(provider)) throw new Error(provider + " executable was not found. Set WMP_" + provider.toUpperCase() + "_BIN to its full path and restart the server.");
      } catch (error) {
        if (!panel.isConnected || expandPanel.hidden) return;
        panel.hidden = true;
        setTerminalPanel(data.key, provider, null);
        alert("Cannot open session. " + error.message);
        return;
      } finally {
        button.disabled = false;
      }
      if (!panel.isConnected || expandPanel.hidden) return;
      panel.hidden = false;
      view.toggle.hidden = false;
      view.summaryToggle.hidden = false;
      view.activate();
      started = true;
      button.dataset.terminalStarted = "true";
      state.openTerminals.add(panel);
      button.textContent = "Show / hide " + (provider === "codex" ? "Codex" : "Claude");
      state.liveTerminalCount++;
      startAgentActivityPoll();
      startLiveStatsPoll();
      const savedPanel = getTerminalPanel(data.key, provider);
      setTerminalPanel(data.key, provider, {visible:savedPanel ? savedPanel.visible : !panel.hidden});
      panel.hidden = savedPanel ? !savedPanel.visible : panel.hidden;
      const savedAgentMode = getAgentPanelMode(data.key, provider);
      if (savedAgentMode) view.setOpen(true, savedAgentMode);
      const cats = (data.categories || []).map(categoryLabel).join(", ") || "uncategorized";
      const promptText = "Work on " + data.key + " (" + cats + "): " + data.summary + "\n" + (data.url || "");
      window.openTicketTerminal(view.terminal, doc.id, promptText, {
        provider,
        // Two workspaces can both hold a DATAFLINT-7652 and both sessions have
        // to stay alive at once, so the socket says which workspace it is for.
        workspace: state.workspaceSlug,
        focus,
        onClose: () => {
          started = false;
          button.dataset.terminalStarted = "false";
          button.textContent = "Reopen " + (provider === "codex" ? "Codex" : "Claude");
          view.shell.disposeAgentTrail?.();
          releaseTerminal(panel);
        }
      });
    }
    button.addEventListener("click", event => {
      if (started){
        setTerminalPanel(data.key, provider, {visible:false});
        detachEmbedded();
        return;
      }
      setTerminalPanel(data.key, provider, {visible:true});
      openEmbedded({focus:event.isTrusted});
    });
    const stop = document.createElement("button");
    stop.type = "button";
    stop.className = "refreshbtn";
    stop.textContent = "Stop " + (provider === "codex" ? "Codex" : "Claude");
    stop.addEventListener("click", async () => {
      setTerminalPanel(data.key, provider, null);
      const key = provider === "codex" ? "codex:" + data.key : data.key;
      const result = await apiJson("/api/running-processes/" + encodeURIComponent(key) + "/kill", {method:"POST"});
      if (!result.ok) alert(result.error || "Could not stop session");
    });
    controls.appendChild(stop);

    // Pop the same session out into its own, full-size browser tab — the WS
    // endpoint already evicts cleanly on a second connection, so this needs no
    // server support. Release this panel's own hold first so the popup is the
    // sole owner from the start, then poll for the tab closing and reopen the
    // embedded panel automatically — the "hands back on close" behavior.
    const biggerTab = document.createElement("button");
    biggerTab.type = "button";
    biggerTab.className = "refreshbtn";
    biggerTab.textContent = "Open in bigger tab";
    biggerTab.addEventListener("click", () => {
      setTerminalPanel(data.key, provider, null);
      detachEmbedded();
      const path = "/terminal/" + encodeURIComponent(data.key) + "/" + provider;
      const hash = state.workspaceSlug ? "#/w/" + encodeURIComponent(state.workspaceSlug) + path : "#" + path;
      const popup = window.open(location.origin + location.pathname + hash, "_blank");
      if (!popup){ alert("Couldn't open a new tab — check your browser's popup blocker."); return; }
      const poll = setInterval(() => {
        if (!popup.closed) return;
        clearInterval(poll);
        setTerminalPanel(data.key, provider, {visible:true});
        if (!started) openEmbedded({focus:false});
      }, 700);
    });
    controls.appendChild(biggerTab);

    // Hand off to the real app. Releases this ticket's tracked process (same
    // as Stop), then either opens the ChatGPT desktop app on this workspace —
    // a shared session, safe to come back from — or deep-links into the real
    // Claude app, which FORKS a one-time copy of the conversation with no way
    // back (verified live: the app's own imported copy isn't a valid
    // `--resume` id). Either way: full fidelity (images, diffs, everything
    // this embedded plain-text terminal can't do) that Ticket Terminal never
    // reimplements.
    const appHandoff = document.createElement("button");
    appHandoff.type = "button";
    appHandoff.className = "refreshbtn";
    appHandoff.textContent = provider === "codex" ? "Open in ChatGPT app" : "Open in Claude app (one-way)";
    appHandoff.addEventListener("click", async () => {
      if (provider === "claude" && !confirm("This opens a one-time copy of the conversation in the Claude app. New work there stays there — it won't come back to this ticket. Continue?")) return;
      appHandoff.disabled = true;
      try {
        const result = await apiJson("/api/tickets/" + encodeURIComponent(data.key) + "/handoff?provider=" + provider, {method:"POST"});
        if (!result.ok){ alert(result.error || "Could not hand off session"); return; }
        setTerminalPanel(data.key, provider, null);
        if (result.url) window.location.href = result.url;
      } catch (error) {
        alert("Could not hand off session: " + error.message);
      } finally {
        appHandoff.disabled = false;
      }
    });
    controls.appendChild(appHandoff);
  }
  expandBtn.addEventListener("click", (event) => {
    event.preventDefault();
    event.stopPropagation();
    const expanded = expandBtn.getAttribute("aria-expanded") !== "true";
    expandPanel.toggleAttribute("hidden", !expanded);
    expandBtn.textContent = expanded ? "▾" : "▸";
    expandBtn.setAttribute("aria-expanded", String(expanded));
    expandBtn.setAttribute("aria-label", expanded ? "Collapse ticket details" : "Expand ticket details");
    setTicketExpanded(data.key, expanded);
    if (expanded){
      expandPanel.changeRequestView?.start();
      expandPanel.ticketCommentsView?.start();
      [...controls.querySelectorAll("button[data-terminal-provider]")].forEach(button => {
        if (button.dataset.terminalStarted === "true") return;
        if (getTerminalPanel(data.key, button.dataset.terminalProvider)?.visible) button.click();
      });
    } else {
      expandPanel.changeRequestView?.stop();
      expandPanel.ticketCommentsView?.stop();
      controls.querySelectorAll("button[data-terminal-provider]").forEach(button => button.detachEmbedded?.());
    }
    // On the Jira-style board, give the terminal-bearing column two grid
    // tracks while any ticket inside it is open. The ordinary click cannot be
    // delegated because this handler deliberately stops it from bubbling
    // through collapsible category lanes.
    const statusColumn = expandBtn.closest(".statuscolumn");
    if (statusColumn){
      statusColumn.closest(".statusboard")?.classList.remove("statusboard-reset-columns");
      const hasExpandedTicket = !!statusColumn.querySelector('.rowtri[aria-expanded="true"]');
      statusColumn.classList.toggle("statuscolumn-expanded", hasExpandedTicket);
    }
  });
}


// Give up one terminal's claim on the shared live-terminal gate.
// `ws.close()` is asynchronous, so a panel's close can arrive long after a
// workspace switch already let that panel go — by which time the count may
// belong to a terminal opened in the NEW workspace. Membership of
// openTerminals is the ownership token: detachAllTerminals() clears the set,
// so a late close finds nothing and decrements nothing.
export function releaseTerminal(panel){
  if (!state.openTerminals.delete(panel)) return false;
  state.liveTerminalCount = Math.max(0, state.liveTerminalCount - 1);
  if (!state.liveTerminalCount) stopLiveStatsPoll();
  return true;
}

// Let go of every open terminal, for when the board is about to be rebuilt
// wholesale (switching workspace). This closes the WebSockets only: the server
// drops a process from its registry solely once that process has actually
// exited, so each agent keeps running in the background and reconnects on
// reopen — the same thing that already happens when a terminal is collapsed.
// Returns how many were detached, so the caller can say so.
export function detachAllTerminals(){
  const panels = Array.from(state.openTerminals);
  panels.forEach(panel => {
    try { panel.disposeTicketTerminal?.(); } catch (e) { /* already gone */ }
  });
  // The close events are asynchronous, so settle the shared gate here rather
  // than waiting for them; their handlers clamp at zero and are idempotent.
  state.openTerminals.clear();
  state.liveTerminalCount = 0;
  stopLiveStatsPoll();
  return panels.length;
}
