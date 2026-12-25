const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const html = fs.readFileSync('reader_app/ds2V2.html', 'utf8');
const block = html.slice(html.indexOf('  function bookmarkKey()'),html.indexOf('  function formatBookmarkTime('));
const records = new Map(), requests = [];
const status = {};
const context = vm.createContext({
 state:{chapters:[{}],libraryId:'a'}, LIB:{bookmarks:{}},
 BOOKMARK_LS_PREFIX:'b.',BOOKMARK_BACKUP_PREFIX:'backup.',BOOKMARK_TOMBSTONE_PREFIX:'gone.',
 localStorage:{getItem:k=>records.get(k)??null,setItem:(k,v)=>records.set(k,v),removeItem:k=>records.delete(k)},
 libraryApi:p=>p, $:()=>status, setTimeout, clearTimeout, AbortController,
 fetch:(url,opts)=>new Promise(resolve=>requests.push({url,opts,resolve})),
 renderBookmarkList:()=>{}, console
});
vm.runInContext(block,context);
const run = expr => vm.runInContext(expr,context);
const tick=()=>new Promise(r=>setImmediate(r));
const make=(id)=>({id,chapter:0,sentence:0,text:id,createdAt:'2026-01-01'});
const respond=(r,bms)=>r.resolve({ok:true,json:async()=>({bookmarks:bms})});
(async()=>{
 let one=run('hydrateBookmarks()');await tick();
 assert.equal(requests.length,1);
 requests.shift().resolve({ok:false,status:503});await one;
 assert.match(status.textContent,/同步失败/);
 let two=run('hydrateBookmarks()'); await tick(); respond(requests.shift(),[make('saved')]);await two;
 assert.equal(run('loadBookmarks()[0].id'),'saved');
 assert.equal(status.textContent,''); assert.equal(requests.length,0);
 // Reopen while old GET in flight; old response cannot overwrite newer GET.
 let three=run('hydrateBookmarks()'); await tick();
 let four=run('hydrateBookmarks()'); respond(requests.shift(),[make('stale')]);await tick();await three;
 respond(requests.shift(),[make('saved'),make('fresh')]);await four;
 assert.equal(run('loadBookmarks().length'),2);
 // Book changes before an old response returns; ignore it.
 let five=run('hydrateBookmarks()');await tick();
 run("state.libraryId='b'");let six=run('hydrateBookmarks()');await tick();
 const first=requests.shift(), second=requests.shift();
 respond(second,[make('other')]);await six;respond(first,[make('stale')]);await five;
 assert.equal(run('loadBookmarks()[0].id'),'other');
 console.log('PASS bookmark failure retry, request serialization, stale response, book switch and no redundant upload');
})().catch(e=>{console.error(e);process.exitCode=1});
