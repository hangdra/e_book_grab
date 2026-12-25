import shutil
import subprocess
import unittest
from pathlib import Path

class ManageLegacyUpdateUITest(unittest.TestCase):
    @unittest.skipUnless(shutil.which('node'), 'Node required')
    def test_server_confirmed_visibility_progress_and_retry(self):
        text=(Path(__file__).resolve().parents[1]/'reader_app/web/manage.html').read_text('utf8')
        ui=text.split('/* LEGACY_UPDATE_BEGIN */',1)[1].split('/* LEGACY_UPDATE_END */',1)[0]
        prelude=r'''
const assert=require('node:assert/strict');
const book={id:'stable',name:'synthetic',book_id:'bk_content',book_md5:'content-md5'};
const S={data:{books:[book]}};
let dragBook=null;
const slot={dataset:{legacySlot:'stable'},innerHTML:''};
const $$=()=>[slot],esc=x=>String(x),fmtBytes=x=>String(x);
const document={hidden:false,addEventListener(){}};
const notices=[];const toast=(msg,err)=>notices.push({msg,err});
const window={notifyBookCatalogChanged(){}};
const load=async()=>{};
let confirmValue=true;const confirm=()=>confirmValue;
let list={books:[{work_id:'stable',book_id:'bk_content',target_book_id:'bk_legacy',book_md5:'content-md5',old_count:10,has_legacy:true,legacy_chunks:10,eligible_chunks:10,legacy_bytes:100,can_start:true}]};
let job=null,calls=0,posts=0;
const api=async path=>{calls++;return path.endsWith('/audio-migration')?list:{job};};
const jsonApi=async(path,method,body)=>{
 posts++;assert.equal(path,'/api/library/books/stable/audio-migration');
 assert.equal(method,'POST');assert.equal(body.book_md5,'content-md5');
 assert.equal(body.book_id,'bk_legacy');assert.equal(body.current_book_id,'bk_content');assert.equal(body.remove_originals,true);
 job={id:'j'+posts,status:'running',total:10,processed:0,verified:0,removed_files:0};return {job};
};
'''
        checks=r'''
(async()=>{
 assert.equal(migrationCardHtml(book),''); // no evidence means no button
 legacyMigration.rows.set(book.id,{has_legacy:false,legacy_chunks:0,can_start:true});
 assert.equal(migrationCardHtml(book),''); // new pool only
 legacyMigration.rows.set(book.id,{has_legacy:true,legacy_chunks:10,eligible_chunks:0,can_start:false,blockers:[{reason:'unsafe'}]});
 assert(!migrationCardHtml(book).includes('data-act="legacy-update"'));
 await refreshLegacyMigrationList(true);
 assert(migrationCardHtml(book).includes('data-act="legacy-update"'));
 confirmValue=false;await startLegacyMigration(book);assert.equal(posts,0);
 confirmValue=true;await Promise.all([startLegacyMigration(book),startLegacyMigration(book)]);
 assert.equal(posts,1);assert(migrationCardHtml(book).includes('disabled'));clearTimeout(legacyMigration.timer);
 job={...job,processed:3,verified:2,removed_files:2};await pollLegacyMigration();clearTimeout(legacyMigration.timer);
 assert(migrationCardHtml(book).includes('aria-valuenow="30"'));
 // Failure: retain legacy, actionable retry, show reason and no false success.
 job={...job,status:'completed_with_errors',converted:2,verified:2,errors:[{reason:'bad-manifest'}]};
 await pollLegacyMigration();await legacyMigration.listPromise;clearTimeout(legacyMigration.timer);
 assert(!legacyMigration.active.size);assert(migrationCardHtml(book).includes('bad-manifest'));
 assert(migrationCardHtml(book).includes('data-act="legacy-update"'));
 await startLegacyMigration(book);clearTimeout(legacyMigration.timer);
 assert.equal(posts,2);
 job={...job,status:'completed',target_done:2,target_total:2,total:10,processed:10,converted:10,verified:10,removed_files:20,errors:[]};
 list={books:[{work_id:'stable',has_legacy:false,legacy_chunks:0,can_start:false,job}]};
 await pollLegacyMigration();await legacyMigration.listPromise;clearTimeout(legacyMigration.timer);
 assert(!legacyMigration.active.size);assert.equal(migrationCardHtml(book),'');
 assert(notices.some(x=>!x.err));console.log('ok');
})().catch(e=>{console.error(e);process.exitCode=1;});
'''
        result=subprocess.run(['node','-'],input=(prelude+ui+checks).encode(),capture_output=True,timeout=15)
        self.assertEqual(result.returncode,0,result.stderr.decode(errors='replace'))
        self.assertIn(b'ok',result.stdout)
