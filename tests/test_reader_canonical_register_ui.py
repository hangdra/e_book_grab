"""Reader's exact v2 ID and same-origin SQL registration; no live service writes."""
import json
from pathlib import Path
import shutil
import subprocess
import unittest

from reader_app import bookid
from synthesis.src.novel_tts.services import book_import,identity

ROOT=Path(__file__).resolve().parents[1]

@unittest.skipUnless(shutil.which("node"),"Node required")
class ReaderCanonicalRegisterUITest(unittest.TestCase):
    def node(self,script):
        r=subprocess.run(["node","-"],input=script.encode("utf8"),capture_output=True,timeout=20)
        self.assertEqual(r.returncode,0,r.stderr.decode("utf8",errors="replace"));self.assertIn(b"PASS",r.stdout)
    def test_shared_versioned_id_and_geometry(self):
        samples=["第一章 测试\n    甲说：‘你好。’乙答？\n\n第二章 远方\n    Dr. Lee 有 3.14 元。", "第一章 测试\n    "+"甲乙丙丁"*350+"！\n    “引号未结束。", "序章\n    文本😀，文件 test.txt。\n    他转身。"]; cases=[]
        for text in samples:
            local=bookid.parse_book_identity(text);remote=book_import.chapters_for_register(book_import.parse_book(text))
            self.assertEqual(local["chapters"],remote)
            self.assertEqual(local["book_id"],identity.book_id_from_md5(local["summary"]["book_md5"]))
            cases.append(dict(chapters=local["parsed"]["chapters"],sentences=[r["sentences"] for r in local["chapters"]],md5=local["summary"]["book_md5"],id=local["book_id"]))
        js=json.dumps(str(ROOT/"synthesis/web/sentence-splitter.js"));html=(ROOT/"reader_app/ds2V2.html").read_text("utf8")
        helper=html.split("  function bookMd5For(chapters)",1)[1].split("  let toastTimer",1)[0]
        script="const assert=require('node:assert/strict');const SentenceSplitter=require("+js+");const cases="+json.dumps(cases,ensure_ascii=False)+";\nconst chapterSentences=ch=>SentenceSplitter.chapterSentenceLines(ch.text).flat();\nfunction bookMd5For(chapters)"+helper+"""
for(const item of cases){
 assert.deepEqual(item.chapters.map(chapterSentences),item.sentences);
 assert.equal(bookMd5For(item.chapters),item.md5);assert.equal(bookIdFor('name',item.chapters),item.id);
 assert.notEqual(item.id,'bk_'+item.md5);
}
assert.equal(SentenceSplitter.MD5_VERSION,4);assert.equal(SentenceSplitter.SPLITTER_VERSION,5);assert.equal(SentenceSplitter.DEFAULT_MAX_SEGMENT_CHARS,160);
console.log('PASS');
""";self.node(script)

    def test_local_canonical_gateway_and_remote_compatibility(self):
        html=(ROOT/"reader_app/ds2V2.html").read_text("utf8")
        block=html.split("/* CANONICAL_READER_REGISTER_BEGIN */",1)[1].split("/* CANONICAL_READER_REGISTER_END */",1)[0]
        pre=r"""
const assert=require('node:assert/strict');
const LIB={};const location={href:'http://localhost:8111/reader',origin:'http://localhost:8111'};
const svc={base:location.origin,online:true,registered:false,registerTask:null,status:null};
const state={bookId:'bk_v2',bookMd5:'digest',canonicalWorkId:'work',revision:'rev',chapters:[{title:'甲',sentences:['甲。']},{title:'乙',sentences:['乙。']}],bookName:'测试'};
let requests=[],readResult=null,postResult=null,postReject=null,holdPost=null;
const statusUrl=()=>'/api/v1/reader/books/'+state.bookId+'/status';
const apiJsonSafe=async path=>{requests.push({path,method:'GET'});return readResult;};
const apiJson=async(path,options)=>{
 requests.push({path,...options});if(postReject)throw new Error(postReject);if(holdPost)await holdPost;return postResult;
};
const chapterSentences=ch=>ch.sentences;
const buildStatusExtras=()=>{},updatePregenUI=()=>{};
const good={book_id:'bk_v2',book_md5:'digest',canonical_ref:'work',canonical_revision:'rev',id_version:2,chapters:[{index:0},{index:1}]};
function reset(){svc.base=location.origin;svc.registered=false;svc.status=null;svc.registerTask=null;state.bookId='bk_v2';state.bookMd5='digest';state.canonicalWorkId='work';state.revision='rev';state.canonicalIncomplete=false;requests=[];postResult=good;readResult=null;postReject=null;holdPost=null;}
"""
        checks=r"""
(async()=>{
 reset();let progress=null;await ensureRegistered((n,t)=>progress=[n,t]);assert.deepEqual(progress,[2,2]);
 assert.equal(requests.length,2);const req=requests[1];assert.equal(req.method,'POST');assert.equal(req.body.length,0);
 const u=new URL(req.path,location.href);assert.equal(u.pathname,'/api/v1/reader/import');
 assert.equal(u.searchParams.get('canonical_ref'),'work');assert.equal(u.searchParams.get('expected_book_id'),'bk_v2');assert.equal(u.searchParams.get('expected_md5'),'digest');
 await ensureRegistered();assert.equal(requests.length,2);
 reset();svc.base='http://127.0.0.1:8111';readResult={...good,canonical_ref:null,work_id:'work'};await ensureRegistered();assert.equal(requests[1].method,'POST');
 reset();readResult=good;await ensureRegistered();assert.equal(requests.length,1);
 reset();readResult={...good,canonical_revision:'old'};postResult={...good,canonical_revision:'old'};await assert.rejects(ensureRegistered(),/未确认/);assert(!svc.registered&&requests.every(r=>r.method!=='PUT'));
 reset();postReject='409: changed';await assert.rejects(ensureRegistered(),/409/);assert(requests.every(r=>r.method!=='PUT'));
 reset();state.canonicalWorkId='';await assert.rejects(ensureRegistered(),/临时 TXT/);assert.equal(requests.length,0);
 reset();state.canonicalIncomplete=true;await assert.rejects(ensureRegistered(),/尚未完成/);assert.equal(requests.length,0);
 reset();svc.base='http://remote.example:9000';postResult={chapters:[{index:0},{index:1}]};await ensureRegistered();assert.equal(requests[1].method,'PUT');assert(requests[1].path.endsWith('/bk_v2'));
 assert.deepEqual(JSON.parse(requests[1].body).chapters.map(c=>c.sentences),state.chapters.map(c=>c.sentences));
 reset();svc.base='http://remote.example:9000';readResult={book_id:'bk_old',chapters:[{index:0},{index:1}]};await assert.rejects(ensureRegistered(),/不同正文/);assert.equal(requests.length,1);
 reset();let unblock;holdPost=new Promise(resolve=>unblock=resolve);const task=ensureRegistered();await Promise.resolve();await Promise.resolve();state.bookId='new-book';unblock();await assert.rejects(task,/已切换/);assert(!svc.registered);
 assert(!canonicalStatusMatches({...good,canonical_ref:null,work_id:'work'}, {bookId:'bk_v2',md5:'digest',workId:'work',revision:'rev',chapters:state.chapters}));
 console.log('PASS');
})().catch(e=>{console.error(e);process.exitCode=1;});
"""
        self.node(pre+block+checks)

if __name__=="__main__":unittest.main()
