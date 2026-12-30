/* Embedded terminal: opens a real PTY running `claude` for one ticket, over
   a WebSocket to the local server (see server/main.py). This is the whole
   reason this stopped being a Claude Artifact — a sandboxed page can never
   spawn a local process. */
async function copyTerminalText(text) {
  if (!text) return false;
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch (_) {
    // Clipboard permission can be unavailable on file:// or older browsers.
    // The user gesture is still active, so the textarea fallback can work.
  }
  const textarea = document.createElement("textarea");
  textarea.value = text;
  textarea.setAttribute("readonly", "");
  textarea.className = "terminal-copy-fallback";
  document.body.appendChild(textarea);
  textarea.select();
  let copied = false;
  try { copied = document.execCommand("copy"); } catch (_) { /* unsupported */ }
  textarea.remove();
  return copied;
}

function installTerminalCopy(term, container) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = "terminal-copy-button";
  button.textContent = "Copy selection";
  button.title = "Copy selected terminal text (⌘C / Ctrl+C / Ctrl+Shift+C)";
  button.hidden = true;
  container.appendChild(button);

  const copySelection = async () => {
    const text = term.getSelection();
    if (!text) return false;
    const copied = await copyTerminalText(text);
    button.textContent = copied ? "Copied" : "Copy failed";
    button.title = copied ? "Terminal selection copied" : "Clipboard access failed";
    return copied;
  };

  term.onSelectionChange(() => {
    button.hidden = !term.hasSelection();
    button.textContent = "Copy selection";
    button.title = "Copy selected terminal text (⌘C / Ctrl+C / Ctrl+Shift+C)";
  });
  button.addEventListener("click", (event) => {
    event.preventDefault();
    event.stopPropagation();
    copySelection();
  });

  // xterm owns keyboard input, so browser copy shortcuts do not reliably reach the system
  // clipboard. Keep Ctrl+C as SIGINT when nothing is selected; with a selection it copies,
  // matching integrated terminals. Cmd+C and Ctrl+Shift+C are always copy-only shortcuts.
  term.attachCustomKeyEventHandler((event) => {
    if (event.type !== "keydown" || String(event.key).toLowerCase() !== "c") return true;
    const macCopy = event.metaKey && !event.ctrlKey;
    const terminalCopy = event.ctrlKey && event.shiftKey;
    const selectedCtrlCopy = event.ctrlKey && !event.shiftKey && term.hasSelection();
    if (!macCopy && !terminalCopy && !selectedCtrlCopy) return true;
    if (term.hasSelection()) copySelection();
    return false;
  });
}

window.openTicketTerminal = function (container, ticketKey, promptText, opts) {
  opts = opts || {};
  if (container.disposeTicketTerminal) container.disposeTicketTerminal();
  container.replaceChildren();
  const term = new Terminal({
    convertEol: true,
    fontFamily: '"IBM Plex Mono", monospace',
    fontSize: 13,
    theme: { background: "#0d1b24", foreground: "#dce8ea" },
  });
  const fitAddon = new FitAddon.FitAddon();
  term.loadAddon(fitAddon);
  term.open(container);
  installTerminalCopy(term, container);
  fitAddon.fit();
  const reconnect = document.createElement("button");
  reconnect.type = "button";
  reconnect.className = "terminal-copy-button";
  reconnect.textContent = "Reconnect terminal";
  reconnect.hidden = true;
  reconnect.addEventListener("click", () => {
    window.openTicketTerminal(container, ticketKey, promptText, {...opts, focus:true});
  });
  container.appendChild(reconnect);

  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  const workspaceParam = opts.workspace ? "&w=" + encodeURIComponent(opts.workspace) : "";
  const ws = new WebSocket(proto + "//" + location.host + "/ws/terminal/" + encodeURIComponent(ticketKey) + "?provider=" + encodeURIComponent(opts.provider || "claude") + workspaceParam);
  const pendingInjectedInput = [];
  let injectedInputReady = false;
  let pendingTyping = "";
  let lastSize = "";
  let disposed = false;
  let inputTimer;
  let suspendTimer;
  let redrawTimer;
  const suspendAfterMs = 30000;

  function onVisibilityChange(){
    clearTimeout(suspendTimer);
    if (!document.hidden) return;
    suspendTimer = setTimeout(() => {
      if (disposed || !document.hidden || ws.readyState !== WebSocket.OPEN) return;
      const restoreFocus = Boolean(term.textarea && document.activeElement === term.textarea);
      dispose();
      // Route changes and collapsed panels can still cancel this pending resume.
      const cancelResume = () => {
        document.removeEventListener("visibilitychange", resume);
        delete container.disposeTicketTerminal;
      };
      const resume = () => {
        if (document.hidden) return;
        cancelResume();
        if (container.isConnected) {
          const canFocus = restoreFocus && document.activeElement === document.body;
          window.openTicketTerminal(container, ticketKey, promptText, {...opts, focus:canFocus});
        }
      };
      container.disposeTicketTerminal = cancelResume;
      document.addEventListener("visibilitychange", resume);
    }, suspendAfterMs);
  }

  function sendSize(redraw = false){
    if (ws.readyState !== WebSocket.OPEN || !container.getClientRects().length) return;
    fitAddon.fit();
    const size = term.rows + ":" + term.cols;
    if (!redraw && size === lastSize) return;
    ws.send(JSON.stringify({type:"resize", rows:term.rows, cols:term.cols, ...(redraw ? {redraw:true} : {})}));
    lastSize = size;
  }

  function flushPendingInput(){
    if (ws.readyState !== WebSocket.OPEN) return;
    while (pendingInjectedInput.length){
      ws.send(JSON.stringify({type:"input", data:pendingInjectedInput.shift()}));
    }
  }

  ws.binaryType = "arraybuffer";
  ws.addEventListener("open", () => {
    ws.send(JSON.stringify({ type: "start", prompt: promptText }));
    sendSize();
    if (pendingTyping) ws.send(JSON.stringify({type:"input", data:pendingTyping}));
    pendingTyping = "";
    // A programmatic action can be clicked while the socket and CLI are still starting.
    // Let the normal opening prompt reach the new provider session first, then deliver the
    // queued action. Reconnects tolerate the small delay; new sessions need it so the PTY's
    // startup redraw does not swallow or interleave the injected request.
    inputTimer = setTimeout(() => { injectedInputReady = true; flushPendingInput(); }, 1800);
    onVisibilityChange();
  });
  ws.addEventListener("message", (ev) => {
    if (disposed) return;
    if (document.hidden) onVisibilityChange();
    if (ev.data instanceof ArrayBuffer) {
      clearTimeout(redrawTimer);
      reconnect.hidden = true;
      term.write(new Uint8Array(ev.data));
    } else {
      term.write(ev.data);
      if (ev.data === "[Reconnected to background session]\r\n"){
        // Some CLIs miss the first resize after a tab wakes. Retry once without
        // sending keystrokes or replacing the agent process.
        redrawTimer = setTimeout(() => {
          sendSize(true);
          redrawTimer = setTimeout(() => { reconnect.hidden = false; }, 2000);
        }, 1000);
      }
    }
  });
  ws.addEventListener("close", () => {
    if (disposed) return;
    term.write("\r\n\x1b[90m[session ended]\x1b[0m\r\n");
    document.removeEventListener("visibilitychange", onVisibilityChange);
    clearTimeout(suspendTimer);
    clearTimeout(inputTimer);
    clearTimeout(redrawTimer);
    pendingTyping = "";
    pendingInjectedInput.length = 0;
    resizeObserver.disconnect();
    if (opts.onClose) opts.onClose();
  });

  term.onData((data) => {
    if (ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify({ type: "input", data }));
    else if (ws.readyState === WebSocket.CONNECTING && pendingTyping.length + data.length <= 65536) pendingTyping += data;
  });

  const resizeObserver = new ResizeObserver(() => {
    if (!disposed) sendSize();
  });
  resizeObserver.observe(container);

  // Board-level chats can explicitly inject a freshly opted-in ticket snapshot after the
  // session is already running. Keep this narrow: callers supply the text and decide whether
  // to submit it; ordinary board data is never sent merely because the terminal is open.
  container.sendTicketTerminalText = (text, submit) => {
    const data = String(text || "") + (submit ? "\r" : "");
    if (ws.readyState === WebSocket.OPEN && injectedInputReady) ws.send(JSON.stringify({type:"input", data}));
    else if (ws.readyState === WebSocket.OPEN || ws.readyState === 0) pendingInjectedInput.push(data);
    else return false;
    return true;
  };
  function dispose(){
    if (disposed) return;
    disposed = true;
    document.removeEventListener("visibilitychange", onVisibilityChange);
    clearTimeout(suspendTimer);
    clearTimeout(inputTimer);
    clearTimeout(redrawTimer);
    resizeObserver.disconnect();
    pendingTyping = "";
    pendingInjectedInput.length = 0;
    delete container.sendTicketTerminalText;
    delete container.disposeTicketTerminal;
    ws.close();
    term.dispose();
    container.replaceChildren();
  }
  container.disposeTicketTerminal = dispose;
  document.addEventListener("visibilitychange", onVisibilityChange);
  if (opts.focus !== false) term.focus();
};
