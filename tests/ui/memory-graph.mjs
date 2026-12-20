import {parseHTML} from 'linkedom';
import fs from 'node:fs';
import assert from 'node:assert/strict';
import {fileURLToPath} from 'node:url';

const root=fileURLToPath(new URL('../..',import.meta.url));
const {window,document}=parseHTML(fs.readFileSync(root+'/public/index.html','utf8'));
const saved=new Map();
Object.assign(globalThis,{window,document,location:{hash:''},Event:window.Event,
  localStorage:{getItem:k=>saved.get(k)||null,setItem:(k,v)=>saved.set(k,v)}});
globalThis.vis={
  DataSet:class{constructor(items){this.items=items||[];}},
  Network:class{constructor(){} on(){} once(){} setOptions(){} setData(){} getSelectedNodes(){return [];} destroy(){} selectNodes(){} focus(){}},
};
const nodes=[
  {id:'sample-main-map',description:'Main system object',type:'reference',isHub:true,linkCount:10,createdAt:'2026-09-01T00:00:00Z',searchText:'main system object'},
  {id:'influx-change',description:'Influx capacity work',type:'project',isHub:false,createdAt:'2026-11-10T00:00:00Z',searchText:'influx capacity production',ticketRefs:[{key:'DEMO-123',url:'https://jira.example.com/browse/DEMO-123'}]},
  {id:'vpn-change',description:'VPN access work',type:'project',isHub:false,createdAt:'2026-10-10T00:00:00Z',searchText:'vpn access ship'},
];
const edges=[{from:'sample-main-map',to:'influx-change'},{from:'sample-main-map',to:'vpn-change'}];
globalThis.fetch=async url=>({ok:true,status:200,json:async()=>url==='/api/memory-graph'
  ? {ok:true,nodes,edges,source:'git'}
  : url==='/api/memory-graph/influx-change'
    ? {ok:true,content:'---\ndescription: Influx capacity work\n---\nCapacity notes.'}
    : {ok:true}});

const {renderMemoryGraph}=await import(root+'/public/memory-graph.js');
await renderMemoryGraph(null);
assert.match(document.getElementById('memoryGraphSub').textContent,/Git repository history/);
const search=document.querySelector('.memorysearch');
assert(search,'search is present in the memory section');
const timeline=[...document.querySelectorAll('.memoryviewtoggle button')].find(button=>button.textContent==='Timeline');
timeline.click();
assert(document.querySelector('.memorytimeline'),'timeline mode renders');
assert.equal(document.querySelectorAll('.memorytimeline-object').length,1,'repository hub is the main object');
assert(document.querySelector('.memorytimeline-overlay'),'main objects live in a fixed overlay that follows timeline scrolling');
assert.equal(document.querySelectorAll('.memorytimeline-memory').length,2,'memories are dated events');
assert.equal(document.querySelectorAll('.memorytimeline-link').length,2,'hub relationships connect to memory events');
assert.equal(document.querySelector('.memoryticketlink').textContent,'DEMO-123 ↗','ticket-backed memories link to their tracker issue');
assert(document.querySelector('[aria-label="Memory timeline window"]'),'timeline has a date-window filter');
assert.equal(saved.get('wmp.memoryView'),'timeline','view choice persists');

search.value='influx';
search.dispatchEvent(new window.Event('input'));
await new Promise(resolve=>setTimeout(resolve,160));
assert.equal(document.querySelectorAll('.memorytimeline-memory').length,1,'search filters timeline memories by full content');
assert.equal(document.querySelectorAll('.memorytimeline-object').length,1,'matching memory keeps its related main object');
assert.match(document.getElementById('memorySearchResult').textContent,/1 matching memory/);

await renderMemoryGraph('influx-change');
const diagramExpand=[...document.querySelectorAll('.panelminorbtn')].find(button=>button.textContent.includes('Expand'));
assert(diagramExpand,'memory diagram exposes its expand control');
diagramExpand.click();
assert(document.querySelector('.memorywrap').classList.contains('expanded'),'diagram can expand');
const backToMemory=document.querySelector('.memoryexpandexit');
assert.equal(backToMemory.textContent,'← Back to memory view','expanded diagram has an explicit return control');
backToMemory.click();
assert(!document.querySelector('.memorywrap').classList.contains('expanded'),'return control restores the regular memory layout');
diagramExpand.click();
await renderMemoryGraph(null);
assert(!document.querySelector('.memorywrap').classList.contains('expanded'),'returning to the memory screen restores the regular split layout');

console.log('PASS: memory graph — Git timeline, hub connections, persistent view switch, and full-content search');
