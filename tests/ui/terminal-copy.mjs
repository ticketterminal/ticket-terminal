import {parseHTML} from 'linkedom';
import assert from 'node:assert/strict';
import {fileURLToPath} from 'node:url';

const root=fileURLToPath(new URL('../..',import.meta.url));
const {window,document}=parseHTML('<html><body><div class="termhost" id="host"></div></body></html>');
const copied=[];

class FakeTerminal {
  constructor(){ this.rows=24; this.cols=80; this.selection=''; FakeTerminal.latest=this; }
  loadAddon(){}
  open(container){ container.appendChild(document.createElement('div')); }
  onData(callback){ this.dataHandler=callback; }
  onSelectionChange(callback){ this.selectionHandler=callback; }
  attachCustomKeyEventHandler(callback){ this.keyHandler=callback; }
  getSelection(){ return this.selection; }
  hasSelection(){ return Boolean(this.selection); }
  setSelection(value){ this.selection=value; this.selectionHandler(); }
  write(){}
  focus(){ this.focused=true; }
  dispose(){}
}
class FakeWebSocket {
  static CONNECTING=0;
  static OPEN=1;
  static nextReadyState=FakeWebSocket.OPEN;
  constructor(){ this.readyState=FakeWebSocket.nextReadyState; this.listeners={}; this.sent=[]; FakeWebSocket.latest=this; }
  addEventListener(type,callback){ this.listeners[type]=callback; }
  send(data){ this.sent.push(JSON.parse(data)); }
  open(){ this.readyState=FakeWebSocket.OPEN; this.listeners.open?.(); }
  close(){}
}
class FakeResizeObserver { observe(){} disconnect(){} }
window.HTMLElement.prototype.getClientRects = () => [{}];

Object.assign(globalThis,{
  window,document,
  location:{protocol:'http:',host:'localhost:4173'},
  Terminal:FakeTerminal,
  FitAddon:{FitAddon:class {fit(){}}},
  WebSocket:FakeWebSocket,
  ResizeObserver:FakeResizeObserver,
});
Object.defineProperty(globalThis,'navigator',{configurable:true,value:{clipboard:{writeText:async text=>copied.push(text)}}});

await import(root+'/public/terminal.js');
const host=document.getElementById('host');
window.openTicketTerminal(host,'OPS-1','work on it',{provider:'claude'});
const term=FakeTerminal.latest;
const button=host.querySelector('.terminal-copy-button');

assert(button,'terminal includes an explicit copy-selection control');
assert.equal(button.hidden,true,'copy control stays out of the way without a selection');
term.setSelection('first line\nsecond line');
assert.equal(button.hidden,false,'selecting terminal output reveals the copy control');

button.click();
await new Promise(resolve=>setTimeout(resolve,0));
assert.equal(copied.at(-1),'first line\nsecond line','copy button writes the exact xterm selection');
assert.equal(button.textContent,'Copied','copy button confirms success');

assert.equal(term.keyHandler({type:'keydown',key:'c',metaKey:true,ctrlKey:false,shiftKey:false}),false,'Cmd+C is handled as copy');
await new Promise(resolve=>setTimeout(resolve,0));
assert.equal(copied.at(-1),'first line\nsecond line');
assert.equal(term.keyHandler({type:'keydown',key:'c',metaKey:false,ctrlKey:true,shiftKey:false}),false,'Ctrl+C copies when text is selected');

term.setSelection('');
assert.equal(button.hidden,true);
assert.equal(term.keyHandler({type:'keydown',key:'c',metaKey:false,ctrlKey:true,shiftKey:false}),true,'Ctrl+C still reaches the PTY as interrupt without a selection');
assert.equal(term.keyHandler({type:'keydown',key:'c',metaKey:false,ctrlKey:true,shiftKey:true}),false,'Ctrl+Shift+C remains a copy-only shortcut');

const connectingHost=document.body.appendChild(document.createElement('div'));
FakeWebSocket.nextReadyState=0;
window.openTicketTerminal(connectingHost,'OPS-2','opening context',{provider:'claude',focus:false});
const connectingSocket=FakeWebSocket.latest;
assert.equal(FakeTerminal.latest.focused,undefined,'restoring a terminal leaves keyboard focus alone');
FakeTerminal.latest.dataHandler('who');
FakeTerminal.latest.dataHandler('ami');
assert.equal(connectingHost.sendTicketTerminalText('create a ticket',true),true,'programmatic input is accepted while the session is connecting');
assert.equal(connectingSocket.sent.length,0,'queued input is not written before the socket opens');
const realSetTimeout=globalThis.setTimeout;
globalThis.setTimeout=callback=>{ callback(); return 1; };
connectingSocket.open();
globalThis.setTimeout=realSetTimeout;
assert.deepEqual(connectingSocket.sent.map(message=>message.type),['start','resize','input','input'],'queued input follows the normal session startup messages');
assert.equal(connectingSocket.sent[2].data,'whoami','keystrokes are retained while connecting');
assert.equal(connectingSocket.sent[3].data,'create a ticket\r');
connectingHost.disposeTicketTerminal();
assert.equal(connectingHost.childNodes.length,0,'detaching releases the terminal DOM');

const backgroundHost=document.body.appendChild(document.createElement('div'));
window.openTicketTerminal(backgroundHost,'OPS-3','',{focus:false});
const backgroundSocket=FakeWebSocket.latest;
backgroundSocket.open();
let suspend;
globalThis.setTimeout=(callback, delay) => {
  assert.equal(delay,30000);
  suspend=callback;
};
document.hidden=true;
document.dispatchEvent(new window.Event('visibilitychange'));
globalThis.setTimeout=realSetTimeout;
suspend();
assert.equal(backgroundHost.childNodes.length,0,'an idle background tab releases the terminal');
document.hidden=false;
document.dispatchEvent(new window.Event('visibilitychange'));
assert.notEqual(FakeWebSocket.latest,backgroundSocket,'returning reconnects to the session');
assert.equal(FakeTerminal.latest.focused,undefined,'the reconnect preserves keyboard focus');
const resumedSocket=FakeWebSocket.latest;
resumedSocket.open();
let redraw;
globalThis.setTimeout=(callback, delay) => {
  assert.equal(delay,1000);
  redraw=callback;
};
resumedSocket.listeners.message({data:'[Reconnected to background session]\r\n'});
globalThis.setTimeout=realSetTimeout;
redraw();
assert.deepEqual(resumedSocket.sent.at(-1),{type:'resize',rows:24,cols:80,redraw:true},
  'a quiet reconnect requests a fresh redraw without sending input');
backgroundHost.disposeTicketTerminal();
host.disposeTicketTerminal();

console.log('terminal-copy.mjs OK');
