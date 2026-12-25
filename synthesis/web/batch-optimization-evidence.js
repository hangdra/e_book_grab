/* Historical and independently verified evidence. Seconds unless otherwise specified. Do not sum gains across interacting switches. */
window.BATCH_OPTIMIZATION_EVIDENCE = {
  "duration_sort": {
    "title": "预计时长分桶",
    "mechanism": "由按字符数排序升级为估算朗读长度：汉字/其他字符1，逗号、顿号、分号等0.7，句末停顿1.5，成串英文按词长估算，部分装饰符号不计。把预测相近的句子安排在一起；连续窗口先长后短，减少最后等待长句的空槽。输出仍按原句ID复原，不改正文。",
    "trigger": "批量缺失语料在同一可兼容变体/seed内排序；关闭时仍按字数排序，并非不分桶。",
    "limits": "不同文本和随机采样的真实时长不等于预测值；单句、相同形状、已命中语料通常无收益。连续补位也能降低预测误差导致的空槽，两个效果不是简单相加。",
    "code": "services/synth.py:61–80 (_duration_score/_batch_order), 2384, 2628–2634；engines/qwen3tts.py:617–619；docs/tts-performance.md §3、附录A.11",
    "evidence": "2026-12-24 长混真机实验说明分桶的重要性，但没有相同语料、同batch单独切换本开关的对照；不同句长分布的RTF不可直接相减。\n2026-12-25 用96句正式ON基准实际92条合格PCM按seed42/43分别重排，字数与时长评分的排序序列完全一致（47/45条，普通B32边界46→47字）；固定波形时长模拟最大批帧合计809步对809步。未执行真实关臂。",
    "stage": {
      "kind": "estimated",
      "disabled_sec": null,
      "enabled_sec": null,
      "saved_sec": 0.0,
      "note": "此样本两种排序完全相同；固定波形与批顺序的推理时间预计无差。复杂标点、英文或不同分布可能有影响；没有测CPU排序净开销。"
    },
    "total": {
      "kind": "estimated",
      "disabled_sec": null,
      "enabled_sec": null,
      "saved_sec": 0.0,
      "share_pct": 0.0,
      "note": "相同批序和固定输出的条件估计，无额外GPU工作节省；非正式关开A/B，不保证其他语料。"
    }
  },
  "incremental_penalty": {
    "title": "增量重复惩罚",
    "mechanism": "重复惩罚生效时，以每槽固定大小布尔 token 出现掩码增量记录本轮生成历史，避免每帧拼接增长的历史张量，再扫描全历史计算已出现的 token。",
    "trigger": "Qwen Graph 的随机主码采样且 repetition_penalty>1.000001；连续补位依赖增量掩码，槽替换时清空本槽历史。关闭恢复完整历史；也会禁用连续补位准入。",
    "limits": "贪心或惩罚=1时不走该分支。不能将关闭时失去连续补位的整体耗时全部归给惩罚算子；隔离本项应在两臂均关闭连续补位。",
    "code": "engines/qwen3tts_graph.py:181–205, 1149–1150, 1278–1285, 822–823；engines/qwen3tts.py:612–613；docs/tts-performance.md §3",
    "evidence": "2026-12-24/25 已启用条件下最近采样主码采样占墙时估算约0.6%，含其它运算，不是关闭方案的耗时；无单项净收益。",
    "stage": {
      "kind": "unknown",
      "disabled_sec": null,
      "enabled_sec": null,
      "saved_sec": null,
      "note": "当前采样只覆盖已启用路径，无法由0.6%推出节省时间。"
    },
    "total": {
      "kind": "unknown",
      "disabled_sec": null,
      "enabled_sec": null,
      "saved_sec": null,
      "note": "连续补位依赖本项，必须在普通批模式独立测试。"
    }
  },
  "adaptive_eos": {
    "title": "批末智能结束检测",
    "mechanism": "普通批默认每8帧宿主检查真实完成状态；达到至少75%后改为每2帧检查，尽量减少最后句实际已EOS却继续执行空帧的情况。每帧仍在GPU检测真实EOS。",
    "trigger": "物理Batch>1并且未走连续补位时；连续补位使用独立默认4帧检查间隔。关闭恢复固定8。",
    "limits": "额外检查带来同步成本，净收益有正有负；EOS/生成上限安全校验始终存在。",
    "code": "engines/qwen3tts_graph.py:1146–1155,1286–1315；docs/tts-performance.md §3、附录A.365–369",
    "evidence": "2026-12-24 RTX5070Ti 普通热态3×B32共96混长句，循环69.163s/1684步=41.07ms/步。代码上相同生成帧的尾检查最多提前6步。曾经4/2/8帧连续补位A/B是另一开关，不能混用。\n2026-12-25 96句ON基准普通四批：真实音频最长158/239/152/260帧（12.5Hz，不含EOS），实际循环160/240/154/262步；假设同一EOS、改固定8步检查，理论160/240/160/264步，即824→816步。按相应已测循环均步时估0.269秒，未计额外同步代价。连续4帧调度非本开关。",
    "stage": {
      "kind": "bound",
      "disabled_sec": null,
      "enabled_sec": null,
      "saved_sec": 0.269,
      "note": "该96句同输出若固定8步检查，理论多6+2=8步；按实测均步时约多0.269秒。条件计算时间上界、非净节省，额外同步可能抵消。"
    },
    "total": {
      "kind": "bound",
      "disabled_sec": null,
      "enabled_sec": null,
      "saved_sec": 0.269,
      "share_pct": 0.8,
      "note": "按96句实测ON全程33.294s加上潜在多出的0.269s，且其它阶段不变的假设，上界≈0.8%，非真实OFF；不同输出、检查开销会改变净结果。"
    }
  },
  "short_kv": {
    "title": "短序列 KV 优化",
    "mechanism": "固定物理槽位共享主KV缓存。逐帧按最大活跃槽KV位置选足够覆盖的已捕获容量档（256/512/768/1024或原完整容量），减少短上下文注意力对长缓存的计算。补位会重置局部位置，允许从长图切回短图。",
    "trigger": "Manual Talker CUDA Graph、Batch>1、已捕获相应档且显存预算允许。关闭使用完整容量图；额外图若不可用保留原档或安全回退。",
    "limits": "某一长句仍活跃时无法降档；带宽、缓存和计算核效率非线性。各档平均耗时是不同帧的观测值，不能直接当同一帧开关因果差值。",
    "code": "engines/qwen3tts_graph.py:381–385,1058–1067,1250–1267；engines/graph_tiers.py (select_capacity)；docs/tts-performance.md §3、附录A.12",
    "evidence": "2026-12-24 RTX5070Ti B32 96句混长连续热态：256/512/768档各8/16/46个CUDA Event，Talker均值13.21/21.82/29.95ms/步。非同帧同输入对照。\n新增独立真机开关对照：2026-12-25，RTX 5070 Ti / Qwen3-TTS CustomVoice 0.6b / Vivian / 96句2988字（短、中、长29/29/38，最大79）/ B32 / 两变体seed42、43 / 15%显存预留 / 8片压缩 / 异步QC。普通批continuous=0，两首尾ON基线、一OFF臂，正式任务入口、全新隔离库；96/96通过，92资产760s，原始PCM hash一致。 关闭/开启阶段/整流程见下；OFF RTF 0.06740，ON首尾 0.04381/0.04618。",
    "stage": {
      "kind": "estimated",
      "disabled_sec": 31.04472909450531,
      "enabled_sec": 12.733746030318738,
      "saved_sec": 18.310983064186573,
      "note": "Talker阶段：51/816帧CUDA Event（6.25%）逐图按实帧数外推；实循环OFF46.518s，ON28.327/29.833s，OFF无任务内捕获；ON首尾实测或估算 12.461/13.007s，OFF单轮 31.045s；相对两次基线节省 18.038–18.584s。"
    },
    "total": {
      "kind": "measured",
      "disabled_sec": 51.22375679999823,
      "enabled_sec": 34.19710474999738,
      "saved_sec": 17.02665205000085,
      "note": "96句/92新资产、760s有效音频完全相同；完整任务OFF单轮 51.224s、ON首尾 33.294/35.100s（均值34.197s），相对两次基线节省16.124–17.930s；首尾波动1.806s，不是置信区间。均含任务内Graph捕获，排除离线初始暖机和后验审计。"
    }
  },
  "full_sub": {
    "title": "SubTalker 整帧图",
    "mechanism": "把一帧次级码本子模型预填充、15个后续码本采样和嵌入计算等捕获为一个CUDA Graph回放，减少逐步Python调度与kernel提交间隙。关闭使用逐步SubTalker执行。",
    "trigger": "Manual后端、Batch>1且16码本；整帧图成功捕获、采样参数匹配及预算足够。每种批大小保留一套采样参数；失败或参数变更回退逐步路径。",
    "limits": "首次捕获开销不应计进热态收益；整帧统计包括采样和嵌入，不只是Transformer前向。",
    "code": "engines/qwen3tts_graph.py:528–552,1086–1098,1192–1236；README.md:120；docs/tts-performance.md §3",
    "evidence": "2026-12-25 现场最近32次调用中31个Graph窗口全部命中整帧图；已启用路径的绝对SubTalker抽样约18.25ms/步，无同条件逐步关闭对照。\n新增独立真机开关对照：2026-12-25，RTX 5070 Ti / Qwen3-TTS CustomVoice 0.6b / Vivian / 96句2988字（短、中、长29/29/38，最大79）/ B32 / 两变体seed42、43 / 15%显存预留 / 8片压缩 / 异步QC。普通批continuous=0，两首尾ON基线、一OFF臂，正式任务入口、全新隔离库；96/96通过，92资产760s，原始PCM hash一致。 关闭/开启阶段/整流程见下；OFF RTF 0.04677，ON首尾 0.04381/0.04618。",
    "stage": {
      "kind": "estimated",
      "disabled_sec": 17.557689098119734,
      "enabled_sec": 15.885841034746171,
      "saved_sec": 1.671848063373563,
      "note": "整帧子码本阶段：51/816帧CUDA Event（6.25%）逐图按实帧数外推；实循环OFF30.654s，ON28.327/29.833s；ON首尾实测或估算 15.471/16.301s，OFF单轮 17.558s；相对两次基线节省 1.257–2.087s。"
    },
    "total": {
      "kind": "measured",
      "disabled_sec": 35.547818899998674,
      "enabled_sec": 34.19710474999738,
      "saved_sec": 1.350714150001295,
      "note": "96句/92新资产、760s有效音频完全相同；完整任务OFF单轮 35.548s、ON首尾 33.294/35.100s（均值34.197s），相对两次基线节省0.448–2.254s；首尾波动1.806s，不是置信区间。均含任务内Graph捕获，排除离线初始暖机和后验审计。"
    }
  },
  "codec_trim": {
    "title": "尾部补位解码裁剪",
    "mechanism": "普通Graph为复用物理Batch有时追加占位句。只删除完全由占位项组成的尾部codec解码组；包含最后一条真实句子的解码组完整保留，避免因卷积批形状改变真实输出。",
    "trigger": "物理补齐数量>真实句数，Qwen 12Hz decoder有效帧预算计划可用；若没有整组纯占位或本身满批，则没有裁剪。",
    "limits": "不是去除真实重复句；不删真人语料、参考码或EOS有效部分。关闭时尾部占位也解码但不发表为书籍音频；不靠跳过条数直接推算不同帧长的耗时。",
    "code": "engines/qwen3tts.py:151–156,450–462 (_codec_keep,timed_decode)；README.md:121；docs/tts-performance.md §3",
    "evidence": "历史576句正式入口真机基准，已启用时跳过98个占位项、解码542条，解码阶段共19.417s；不同组长度和参考帧使均值不等于被跳过组耗时。\n新增独立真机开关对照：2026-12-25，RTX 5070 Ti / Qwen3-TTS CustomVoice 0.6b / Vivian / 96句2988字（短、中、长29/29/38，最大79）/ B32 / 两变体seed42、43 / 15%显存预留 / 8片压缩 / 异步QC。普通批continuous=0，两首尾ON基线、一OFF臂，正式任务入口、全新隔离库；96/96通过，92资产760s，原始PCM hash一致。 关闭/开启阶段/整流程见下；OFF RTF 0.04700，ON首尾 0.04381/0.04618。",
    "stage": {
      "kind": "measured",
      "disabled_sec": 5.572670699999435,
      "enabled_sec": 3.1766619500049273,
      "saved_sec": 2.3960087499945075,
      "note": "解码阶段累计真实墙钟，图仍全相同且ON跳过36个纯占位项；OFF保留全部128项；ON首尾实测或估算 3.033/3.320s，OFF单轮 5.573s；相对两次基线节省 2.253–2.539s。"
    },
    "total": {
      "kind": "measured",
      "disabled_sec": 35.71802529999695,
      "enabled_sec": 34.19710474999738,
      "saved_sec": 1.5209205499995733,
      "note": "96句/92新资产、760s有效音频完全相同；完整任务OFF单轮 35.718s、ON首尾 33.294/35.100s（均值34.197s），相对两次基线节省0.618–2.424s；首尾波动1.806s，不是置信区间。均含任务内Graph捕获，排除离线初始暖机和后验审计。"
    }
  },
  "real_eos": {
    "title": "仅等待真实句子结束",
    "mechanism": "普通Graph末批的不足B32会补齐占位行；只把实际用户句子的EOS计入完成条件，占位还没结束也可停止自回归。连续补位自身按已分配真实槽和每句EOS处理。",
    "trigger": "有普通补齐批且最后一些占位句的EOS晚于实际句；Graph传入真实count。关闭时会等待物理行。",
    "limits": "满批或占位EOS并未拖尾时基本无收益。不是禁用/启用EOS质量安全：真实句达到生成上限无EOS仍必须隔离错误、尾轮重试。",
    "code": "engines/qwen3tts.py:521–523；engines/qwen3tts_graph.py:1146–1148,1302–1315,1347；README.md:127；docs/tts-performance.md §3、2026-12-24 独占GPU EOS验收",
    "evidence": "受控EOS salvage实验验证的是无EOS截断与全批重试隔离，不是此real_eos开关；现存日志未记录关闭时占位延迟。",
    "stage": {
      "kind": "unknown",
      "disabled_sec": null,
      "enabled_sec": null,
      "saved_sec": null,
      "note": "最晚真实行和最晚占位行的结束差值没有同条件对照。"
    },
    "total": {
      "kind": "unknown",
      "disabled_sec": null,
      "enabled_sec": null,
      "saved_sec": null,
      "note": "满批无收益，余批实际收益待测。"
    }
  },
  "continuous": {
    "title": "连续补位",
    "mechanism": "固定物理B32槽位，在一个有界多包窗口内，每句首次真实EOS收尾后，不等待其他槽位全部完成，就从待接入队列补入新句；复制隔离Prefill的KV、mask、RoPE、hidden、trailing、采样状态并恢复原句顺序。",
    "trigger": "CustomVoice、Manual Graph、incremental_penalty启用、兼容seed/音色，逻辑句数>B且安全预算通过；默认4×B有界窗口（可2–8包），EOS默认每4帧回读。",
    "limits": "常规/官方安全回退、显存15%预留和真实EOS硬限不取消；相同seed下改变调度会改变随机序列。正常业务时序/CPU质检和落盘不包含在旧引擎层A/B。",
    "code": "services/synth.py:2975–2993；engines/qwen3tts.py:590–630；engines/qwen3tts_graph.py:681–846,1266–1301；docs/tts-performance.md §3、附录A.12",
    "evidence": "2026-12-24 RTX5070Ti/CustomVoice 0.6b/Vivian/B32/同seed42、96句14–160字混长，普通3批与连续1窗均热态0捕获，96/96通过QC、无cap/fallback。原始记录mixed-b32-off.json和mixed-b32.json，音频分别1996.24与2015.68秒；引擎全调用76.8416→56.3780秒（省20.4636s、26.63%）。\n新增正式端到端同文字对照：2026-12-25，RTX 5070 Ti / Qwen3-TTS CustomVoice 0.6b / Vivian / 96句2988字（短、中、长29/29/38，最大79）/ B32 / 两变体seed42、43 / 15%显存预留 / 8片压缩 / 异步QC。两首尾OFF基线，另开continuous=1，正式任务入口、全新隔离库；96/96通过，92资产，普通760s、连续773.68s；相同seed但调度随机结果不同，不能承诺波形一致。；4普通图→2补位窗、实际补位28条、有效槽帧36.38%→60.44%，RTF 0.04381/0.04618→0.03062。",
    "stage": {
      "kind": "measured",
      "disabled_sec": 29.079940399999032,
      "enabled_sec": 17.562102700016112,
      "saved_sec": 11.51783769998292,
      "note": "同96句实测自回归循环：关闭两次28.327/29.833s，取均值；开启17.562s。不同调度音频有效时长增加1.8%，非逐码等价。"
    },
    "total": {
      "kind": "measured",
      "disabled_sec": 34.19710474999738,
      "enabled_sec": 23.691325699997833,
      "saved_sec": 10.505779049999546,
      "note": "同96句真实完整任务、关闭两次33.294/35.100s取平均，开启23.691s；实际时间少9.603–11.409s，全部成功。包含任务内Graph捕获（OFF2次、ON4次），不含暖机。音频760→773.68s，另看真实音频RTF。"
    }
  },
  "graph_metrics": {
    "title": "GPU 分阶段计时与帧统计",
    "mechanism": "采集图档位、帧、有效槽位、解码padding与少量CUDA Event，定位瓶颈；正常运行只做低频抽样/元数据统计，非全帧同步Profiler。",
    "trigger": "启用时生成细分指标。关闭保留合成功能及必要安全校验，但失去细粒度诊断。",
    "limits": "仅观测开关，不负责加速；单轮微小正负差为噪声，不能与真正优化项相加。",
    "code": "engines/performance.py:108–126,549–605；engines/qwen3tts_graph.py:1013,1157–1180,1271–1274；engines/qwen3tts.py:511–518；docs/tts-performance.md 附录A.10",
    "evidence": "2026-12-24 RTX5070Ti B32热身后同32条短句/固定seed，共127.44秒音频。旧指标OFF 2.8212s，新增指标ON 2.8192s，差2毫秒（−0.07%）在单轮噪声内；冷启动含加载/Graph捕获未混比。",
    "stage": {
      "kind": "unknown",
      "disabled_sec": null,
      "enabled_sec": null,
      "saved_sec": null,
      "note": "仅统计，无可证实提速；2ms差在测量噪声内。"
    },
    "total": {
      "kind": "unknown",
      "disabled_sec": null,
      "enabled_sec": null,
      "saved_sec": null,
      "note": "仅统计，不计提速。"
    }
  }
};
