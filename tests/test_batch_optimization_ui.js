const {test}=require('node:test');
const assert=require('node:assert/strict');
const {comparison,toggleLabel}=require('../synthesis/web/batch-optimization.js');

test('measured stage delta and total percentage use distinct disabled baselines',()=>{
 const stage=comparison({kind:'measured',disabled_sec:76.84,enabled_sec:56.38,note:'same engine fixture'});
 assert.equal(stage.value,'节省 20.46 s');
 assert.equal(stage.kind,'measured');
 assert.match(stage.baseline,/关闭 76.84 s → 开启 56.38 s/);
 const total=comparison({kind:'measured',disabled_sec:100,enabled_sec:90},true);
 assert.equal(total.value,'节省 10.00 s · 10.00%');
 assert.equal(total.ratio,'10.00%');
});
test('estimated bound and increased cost are labeled without unsupported zeros',()=>{
 const cost=comparison({kind:'measured',disabled_sec:4,enabled_sec:5},true);
 assert.match(cost.value,/增加 1.00 s · 25.00%/);
 const estimate=comparison({kind:'estimated',disabled_sec:100,saved_sec:13},true);
 assert.equal(estimate.value,'节省 约 13.00 s · ≈ 13.00%');
 assert.equal(estimate.badge,'估算');
 const bound=comparison({kind:'bound',disabled_sec:100,saved_sec:15},true);
 assert.equal(bound.value,'节省 ≤ 15.00 s · ≤ 15.00%');
 assert.equal(bound.badge,'条件上界');
 const conditional=comparison({kind:'bound',saved_sec:20.4636,share_pct:26.63,note:'same other work'},true);
 assert.equal(conditional.value,'节省 ≤ 20.47 s · ≤ 26.63%');
 assert.equal(conditional.baseline,'没有可用的关闭基准');
 const noTotal=comparison({kind:'estimated',saved_sec:2,note:'unknown job denominator'},true);
 assert.match(noTotal.value,/节省 约 2.00 s · —/);
});
test('unknown and unpaired measurement do not claim a gain; true measured zero remains distinct',()=>{
 for(const invalid of [undefined,{},null,{kind:'unknown',disabled_sec:10,enabled_sec:0},{kind:'measured',saved_sec:3},{kind:'measured',disabled_sec:-1,enabled_sec:2}]) {
   const result=comparison(invalid,true);assert.equal(result.value,'—');assert.equal(result.kind,'unknown');
 }
 assert.equal(comparison({kind:'measured',disabled_sec:10,enabled_sec:10}).value,'节省 0.00 s');
 assert.match(toggleLabel(true,false,false,true),/开启时预期节省/);
 assert.match(toggleLabel(true,true,false,false),/已开启.*只读/);
 assert.match(toggleLabel(false,true,false,false),/状态不可用/);
 assert.match(toggleLabel(true,false,true,true),/正在提交/);
});
