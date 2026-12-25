import shutil
import subprocess
import unittest
from pathlib import Path

class CanonicalBatchUITest(unittest.TestCase):
    @unittest.skipUnless(shutil.which('node'), 'Node required')
    def test_work_key_content_revision_and_lazy_registration(self):
        html=(Path(__file__).resolve().parents[1]/'synthesis/web/batch.html').read_text('utf8')
        helper=html.split('/* CANONICAL_BATCH_BEGIN */',1)[1].split('/* CANONICAL_BATCH_END */',1)[0]
        register=html.split('  async function ensureCanonicalRegistered(',1)[1].split('  function removePickedBook(',1)[0]
        select=html.split('  function selectedBooksForJob() {',1)[1].split('  const splitDialog',1)[0]
        script=r'''
const assert=require('node:assert/strict');
const S={running:false,uploading:false,picked:new Map(),selectedChapters:new Map()};
const pickedEntries=()=>Array.from(S.picked.values());
const selectedIndicesFor=id=>Array.from(S.selectedChapters.get(id)||[]);
const old={work_id:'stable',canonical_ref:'stable',book_id:'bk_old',tts_book_id:'bk_old',book_md5:'old',registered:false};
let calls=0;
const api=async(url,opts)=>{calls++;assert(url.includes('canonical_ref=stable'));assert(url.includes('expected_md5=old'));assert(url.includes('expected_book_id=bk_old'));assert.equal(opts.body.size,0);return old};
'''+helper+'\nasync function ensureCanonicalRegistered('+register+'\nfunction selectedBooksForJob(){'+select+r'''
(async()=>{
 const entry=makePickedEntry(old);
 S.picked.set(entry.bookId,entry);entry.loading=false;
 S.selectedChapters.set(entry.bookId,new Set([1,2]));
 assert.equal(entry.bookId,'stable');assert.equal(entry.ttsBookId,'bk_old');
 assert.equal(selectedBooksForJob().length,0);
 await Promise.all([ensureCanonicalRegistered(entry),ensureCanonicalRegistered(entry)]);
 assert.equal(calls,1);assert.equal(selectedBooksForJob()[0].book_id,'bk_old');
 const fresh={...old,book_id:'bk_new',tts_book_id:'bk_new',book_md5:'new',registered:true};
 S.running=true;reconcileCanonicalSelection([fresh]);
 assert.equal(entry.ttsBookId,'bk_old');assert.equal(selectedBooksForJob()[0].book_id,'bk_old');
 S.running=false;reconcileCanonicalSelection([fresh]);
 assert.equal(entry.bookId,'stable');assert.equal(entry.ttsBookId,'bk_new');
 assert.equal(entry.revisionChanged,true);assert.equal(S.selectedChapters.get('stable').size,0);
 assert.equal(selectedBooksForJob().length,0);
 console.log('ok');
})().catch(e=>{console.error(e);process.exitCode=1;});
'''
        result=subprocess.run(['node','-'],input=script.encode(),capture_output=True,timeout=15)
        self.assertEqual(result.returncode,0,result.stderr.decode(errors='replace'))
        self.assertIn(b'ok',result.stdout)
