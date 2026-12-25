import shutil
import subprocess
import unittest
from pathlib import Path

class ModelLifecycleUITest(unittest.TestCase):
    @unittest.skipUnless(shutil.which('node'), 'Node required')
    def test_real_lifecycle_states_and_process_memory(self):
        h=(Path(__file__).resolve().parents[1]/'synthesis/web/batch.html').read_text('utf8')
        ui=h.split('/* MODEL_LIFECYCLE_BEGIN */',1)[1].split('/* MODEL_LIFECYCLE_END */',1)[0]
        prelude=r'''
const assert=require('node:assert/strict');
const measured=n=>n!==null&&n!==undefined&&n!==''&&Number.isFinite(Number(n));
const metric=(n,digits=0,unit='')=>measured(n)?Number(n).toFixed(digits)+unit:'—';
const stableText=(el,v)=>{el.textContent=String(v??'')};
const els=new Map();const $=id=>{if(!els.has(id))els.set(id,{});return els.get(id);};
'''
        checks=r'''
const base={auto_unload:true,idle_seconds:2,active_scopes:0,resident_backends:[],
 loaded:{base:false,custom:false},release_pending:false,releases:0,last_release_ms:null};
const memory={torch_allocated_mb:0,torch_reserved_mb:0};
const m=(life,vram=memory)=>modelLifecyclePresentation({lifecycle:{...base,...life},vram});
assert.equal(m({}).state,'未加载');
assert.equal(m({active_scopes:1}).state,'任务处理中 · 模型未加载');
assert.equal(m({active_scopes:1,resident_backends:['qwen3tts']}).state,'模型加载中');
assert.equal(m({active_scopes:1,loaded:{base:false,custom:true},resident_backends:['qwen3tts']}).state,'忙（任务处理中）');
assert.equal(m({loaded:{custom:true},resident_backends:['qwen3tts'],release_pending:true,release_due_in_seconds:0.7}).state,'空闲 · 等待释放');
assert(m({loaded:{custom:true},resident_backends:['qwen3tts'],release_pending:true,release_due_in_seconds:.7}).detail.includes('0.7'));
assert.equal(m({releases:1,last_release_ms:10}).state,'已释放');
assert.equal(m({auto_unload:false,loaded:{base:true},resident_backends:['qwen3tts']}).state,'空闲 · 模型驻留');
assert.equal(m({},{torch_allocated_mb:512,torch_reserved_mb:1024}).memory,'0.50 GiB / 1.00 GiB');
assert.equal(m({}).memory,'0.00 GiB / 0.00 GiB');
assert.equal(modelLifecyclePresentation({gpu:{used:9999,total:10000}}).memory,'— / —');
renderModelLifecycle(null);assert.equal($('#modelLifecycleState').textContent,'—');
console.log('ok');
'''
        result=subprocess.run(['node','-'],input=(prelude+ui+checks).encode(),capture_output=True,timeout=15)
        self.assertEqual(result.returncode,0,result.stderr.decode(errors='replace'))
        self.assertIn(b'ok',result.stdout)
