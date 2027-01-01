# TTS 性能与可靠性：架构、操作和验收规约

适用：2026-12-24 本机项目当前实现（CustomVoice 0.6b 已实测；其他模型和硬件须重新验证）。本文件供开发、运维及代理接手时定位机制和判断性能。**先读第 1–7 节的现行规约，再按问题查历史附录 A；附录保留当时的条件、测量与结论，不代表现行实现。** 数据保护遵循根目录 [AGENTS.md](../AGENTS.md)：正式书库、运行状态和录音不是测试数据，未经授权不可删除、迁移、停止服务或修改生产配置。

配音工作室复用本文的分句、纠音自检与批量合成能力，接入边界见[工作室管道第 7–8 节](voice-pipeline.md#7-复用已有分句纠音和自检)。独立入口当前仍逐遍生成，本文书籍批量的补位条件、语料发布和历史吞吐不可直接当作工作室现状。

历史记录见[已终止的拼音拼接实验](hanzi-unit-tts.md)。实验代码和试听入口已移除，SenseVoice 识别模型单独保留。

## 1. 当前主线与分支地图

阅读库、清洗工作台、Batch共用 crawler SQL 当前正文与同一分句/内容ID契约；TTS 派生只读句位置快照仅为时轴和语料业务，不是第二份可编辑正文权威。业务章块、GPU槽位、可复用资产是不同组织层。

```mermaid
flowchart TD
    A["清洗工作台 / 阅读库 / 上传"] --> B["唯一SQL current：work_id内部关联<br/>book_md5几何、book-id-v2公开内容ID"]
    B --> C["登记不可变TTS句位置派生快照<br/>钉住book-id-v2、revision及分句v5≤160"]
    C --> D{"原句及实际引擎输入合法？"}
    D -->|否| E["按书/章/句记录失败；原文不丢失"]
    D -->|是| F["SpeechPart + 配置/语气/slot 指纹"]
    F --> G{"可验证的历史或本次同句资产？"}
    G -->|命中| H["复用已存在资产；保留出现位置"]
    G -->|未命中| I{"批量任务还是实时阅读？"}
    I -->|Batch| J["任务窗口；按兼容 seed 分桶及长度调度"]
    I -->|实时| K["一个 ≤32 句整窗；去重、一次调度冷 misses"]
    J --> L{"合法且 Graph / VRAM 预算充足？"}
    K --> L
    L -->|可补位| M["物理 B32；有界连续补位；共享 KV 多档 Graph"]
    L -->|普通或不支持补位| N["固定 B32 普通 Graph / B1 单句"]
    L -->|图不可用或超预算| O["按显存预算官方分片；不足则拒绝"]
    M --> P{"真实 EOS 后音频解码、每句 QC？"}
    N --> P
    O --> P
    P -->|失败| Q{"可归因单句且仍有重试？"}
    Q -->|是| L
    Q -->|否| E
    P -->|通过| R["有界 2-worker 编码/校验；SQL pending 引用"]
    H --> R
    R --> S{"所需片段全部持久化并校验？"}
    S -->|否| T["保留合格断点；停止/失败后可续跑"]
    S -->|是| U["metadata-only 组装；整数采样点 + gain"]
    U --> V["发布 owner/generation → 原子 manifest/summary → 释放 pending"]
    V --> W["实时按需 WAV / 正式章块读取 / ZIP 导出"]
    E --> X["失败表 → 精准重试 / 预览确认删除及版本同步"]
```

| 分支 | 当前规则 | 不能等价为 |
|---|---|---|
| 正文、规则版本或显示元数据变化 | SQL current决定公开book-id-v2；相同几何+规则ID可复用句时轴、单独更新metadata revision；内容ID变化保留旧派生语料，按句级安全复用 | 用内部work_id、标题、旧裸md5或最近更新时间冒充当前公开内容ID |
| 分句超长或 OCR 标点异常 | 后端容错切分，标点自然停顿优先；无切点硬切。遗留越界输入拒绝 GPU | 删除正文、放行1800字异常句 |
| 语料命中 | 校验完整配置、语气、变体及资产；引用既有录音 | 按裸文本/整书MD5覆盖全部录音 |
| GPU 逻辑宽度不足32 | 2–31 通常补齐物理32；单句例外；Custom 才按条件连续补位 | 逻辑 B4 实际只分配4槽 |
| 预算不够 | 优先安全降级或拒绝，按真实 driver 剩余显存判断 | 强撑共享显存、无限重复同批 |
| 单句 QC失败 | 有界重试、精确失败定位；其他句继续；未完整块保留断点 | 将失败算100%、发布空白/截尾音频 |
| 停止 | 安全批边界停止调度；已合格片段 drain 并落盘 | 立即抢占运行中的 CUDA kernel |
| 实时冷窗 | 整窗≤32，等待 complete 后播放；已有缓存可立即取 WAV | 首句强制独立 B1、首 EOS 等同 WAV 可播 |
| 删除旧记录或失败正文 | 仅授权目标，核验版本/位置；正文删除先预览确认并同步 | 修改正文、释放其他共享引用、后台清库 |

## 2. 正文身份、分句、复用

1. **唯一正文和版本身份。** 本机 crawler SQL 的章正文是唯一可编辑权威；阅读库/清洗/Batch 以 SQL current 快照和相同书号查询，内部稳定 work_id 仅关联同作品，不能当公开书目ID。TTS 保存的是已登记内容的不可变派生 book.json（章节、原句位置、句几何、时轴与语料引用必需的元数据），不另写永久全书TXT；正在合成钉住开始时的 content-id、book_md5、revision。更新正文/分句规则时生成新公开ID，运行中的旧任务、旧语料和引用不改名、不重解析、不清除。旧缓存源文件修改或算法升级时读操作不得 purge 旧时轴。
   
   | 字段/身份 | 当前规则 |
   |---|---|
   | 内部 work_id | 稳定SQL作品关联；公开当前书目随内容及分句规则变化，不用它做音频缓存键 |
   | book_md5 | 保留兼容摘要：按章顺序，句文本strip、句间换行、章间双换行后 MD5；实际分句边界/章顺序影响摘要，**不含显式规则版本或显示书名** |
   | book_id = tts_book_id | [identity.py L104](../synthesis/src/novel_tts/services/identity.py#L104) book_id_from_md5：bk_ + MD5(UTF8紧凑canonical JSON ["book-id-v2", lowercase book_md5, MD5_VERSION, SPLITTER_VERSION, {"max_segment_chars":DEFAULT_MAX_SEGMENT_CHARS}])，当前4 / 5 / 160。即使实际句子几何未变，规则版本或长度配置变化也生成新ID |
   | canonical_revision / content_sha256 | SQL revision独立保护当前正文/规则/标题元数据并用于CAS与同步；content_sha256独立校验网关转发的完整UTF8正文。仅标题/格式引起revision变化而句几何及规则不变时，安全更新metadata；不重新合成或覆盖运行任务的钉住快照 |
   | 历史旧ID | 旧bk_<book_md5>及历史规则版本按原ID继续读取，不能当新规则v2别名覆盖/重命名；注册新v2建立独立派生句位置快照，不复制完整TXT或自动删除历史资产 |
   | sentence/part / 资产指纹 | 仍由实际原句、实际引擎输入与完整朗读配置、语气、变体及资产指纹确定，与work_id/book_id变更脱钩；允许跨版按验证通过的实际片段复用，不把不同规则或不一致的句位置直接当同一个时轴 |

   内部 [api/reader.py L423](../synthesis/src/novel_tts/api/reader.py#L423) import_book 接收 canonical_ref / expected_md5 / canonical_revision / expected_book_id / content_sha256 五项，仅本机网关用SQL渲染正文登记；逐一校验UTF8字节SHA、解析book_md5与规则ID，一次原子发布不可变几何，不信任浏览器提交的身份。worker目录可列历史与同几何不同规则ID；本机公开列表必须由SQL当前ref/id/revision聚合、匹配已登记状态，否则该当前版registered=false，不因历史语料较多选择旧内容。QC失败正文删除仍按精确位置CAS提交唯一SQL正文，不需要新旧完整TXT副本。
2. **后端分句权威。** 当前契约 v5，默认160字符硬上限。优先句号、问/叹号、分号，闭引号随句末标点，次选逗号/顿号/冒号等；保护小数、缩写、文件名。引号和括号不平衡仅软保护，无标点兜底硬切，原文字符不修订、不丢失、不重复，segment 元数据保留。前端 JS 镜像仅为显示/离线切分，版本与后端一致；不是独立业务权威。规范化/标注后超限亦拒收并报告实际长度、位置；不得让旧异常分句绕过。
3. **缓存独立于公开书号。** 原句及 part key 用于定位；语义 reuse key 用实际引擎输入、模型/版本、音色/速度、采样、情绪/类别等影响发音配置产生 SHA256 并按变体区分。保留问号、感叹号及有效停顿；仅实际朗读输入一致的装饰差异才可能复用，不改正文。原文相同不等于相同发音。本次同一 key 重复共享 leader；不同出现位置有独立引用/时轴。
4. **默认四个变体槽**（语料变体，不是GPU四槽），NOVEL_TTS_SENTENCE_VARIANTS=4，0–8（0 禁用语义变体复用）。批量 slot=(章索引+块索引+原句索引+片段索引)%4；合法历史记录的 slot 优先保持。基本顺序：已持久断点 → 精确/语义历史（含安全旧录音候选）→ 重复 leader → 未命中才生成，四个是上限，不预生成所有变体。基础 seed+slot，独立失败再换 seed；不能混合不兼容 seed 来凑物理批。实时无精确位置时可使用合规现有备用槽，不篡改已指定的 occurrence。
5. **重生成边界。** 已实现按失败记录选定书/章/原句/part 的精确重试，成功才解决，旧合格片段继续复用；独立 TTS 缓存支持 regenerate/rollback。不要把按 sentence_md5/text/voice 的缓存重生成接口误认为已有通用「成功章块中任意指定 occurrence 的原位替换」。该场景仍须实施并验收引用隔离和时轴更新后才算完成。

### 2.1 管理页旧语料 Update（按已登记内容版本迁移）

仅存在真实旧音频的书显示 Update；资格扫描只读取旧 manifest、summary、文件属性和身份，不在书单轮询解码。点击操作才启动本机 worker 的异步迁移，先确认工作区无活跃生成，按 exact book_id/book_md5、chapter/chunk 与原始 sample start/count 逐句解码、独立编码、QC 和配置校验，然后暂存池引用，先原子发布 owner/generation，再更新 manifest 与 summary，核验完整重构及原件指纹，最后删除可证明已被替代的旧音频/关联 .part。失败、停止、播放租约、缺确切采样点或关联歧义均保留原件；中断后可从持久证据恢复，且不删除其他书的共享资产。每个兼容句键最多4个可复用变体；超过时仍保留该历史出现位置的独立音频，不改变原时轴。迁移不运行模型，不更改正文/书号。实现 [pool_migration.py](../synthesis/src/novel_tts/services/pool_migration.py) 的 prepare_legacy_recipe、_scan、迁移 worker；[api/reader.py](../synthesis/src/novel_tts/api/reader.py) 的 /pool-migration 查询/启动/停止。

实际独立 TEMP 人工 Qwen 测试语料：旧 Opus 375120 样本，迁移后的重构同为375120；4句+间隔共7个独立资产，新旧均通过实际 QC，旧43569 B、新44340 B（+771 B）。独立句Opus允许二次有损编码，不承诺波形逐样本一致或一定省空间；显示实际 BLOB 与SQLite物理页增量、已释放旧文件字节。迁移相关测试实际19/19通过；未转换正式用户语料。

### 2.2 模型驻留、懒加载与任务终态释放

```mermaid
flowchart TD
    A["服务启动 / GET 信息 / 缓存命中"] --> B{"是否真有模型推理 miss？"}
    B -->|否| C["不加载权重和 Graph；继续使用CPU/SQLite资产"]
    B -->|是| D["任务租约；按需加载所需模型并捕获实际形状Graph"]
    D --> E["同一任务所有子批/解码共享模型；并发任务有独立租约"]
    E --> F["成功 / 失败 / 停止均终结自己的租约"]
    F --> G{"还有任一活跃租约？"}
    G -->|有| E
    G -->|无| H["2秒空闲计时；新任务取消旧计时"]
    H --> I["无活跃并确认同一epoch：模型/图/提示tensor解除引用"]
    I --> J["同步、gc、empty_cache；保留CPU持久语料及历次统计"]
```

| 开关 | 当前默认 | 语义 |
|---|---|---|
| NOVEL_TTS_PRELOAD | none | 启动不加载；仅显式 auto/custom/base/both 请求预加载 |
| NOVEL_TTS_WARMUP_SYNTH | 0 | 不额外运行假句，首个真实 miss 承担模型加载与图捕获；1仅显式预热 |
| NOVEL_TTS_AUTO_UNLOAD | 1 | 活跃租约为零后自动卸载；设0才明确保留模型 |
| NOVEL_TTS_IDLE_SECONDS | 2 | 空闲回收延迟，避免相邻任务短间隔重复加载 |

[engines/lifecycle.py](../synthesis/src/novel_tts/engines/lifecycle.py) task/scoped/resident/_expire 通过进程内锁及 epoch 保护迟到计时器；[qwen3tts.py](../synthesis/src/novel_tts/engines/qwen3tts.py) _load/_unload_models、[mlx_engine.py](../synthesis/src/novel_tts/engines/mlx_engine.py) 对应方法按需登记释放。library._run_batch/_run_single_job_thread、实时整窗、工作台和全部底层合成入口持有嵌套租约；非最终子批和编码仍在任务中时不卸载。API lifespan 默认不预热；估算 GET 只查历史/计算不探针合成。真实失败异常同样退出租约，回收延迟让异常堆栈释放临时 tensor。持久提示 .pt、SQLite 句资产和性能汇总不删除。/system/info 与 /system/performance 观测 loaded/resident_backends、active_scopes（嵌套计数非GPU并发数）、release_pending/due、last_release_ms、graph_used_bytes、Torch allocated/reserved MiB，与全系统 nvidia-smi used/free 分列。**卸载后不保证整机显存0**：桌面、驱动、CUDA context、其他程序均可能驻留；性能轮询不初始化 CUDA context，system/info 的设备查询可能初始化少量 context。生命周期并发/异常/缓存隔离及实时 HTTP CPU 回归14/14通过，真实显存验收：RTX5070Ti 16GB，本机旧生产 idle driver10152 MiB、Torch allocated6143/reserved8124 MiB、graph4798283776 B；停止旧进程后整机1701 MiB。隔离 TEMP 新 HTTP lifespan：

| 实测时点 | 整机 driver used MiB | Torch allocated/reserved MiB | 权重 / Graph |
|---|---:|---:|---|
| 新服务启动及查询 | 1822–1969 | 0 / 0 | 未加载 / 0 |
| 32短句正常任务完成后回收 | 2410–2439 | 160 / 452 | 已卸载 / 0 |
| 重启独立窗口协调器后读32条持久缓存 | 2445 | 160 / 452 | 未重载 / 0 |
| 4短句真实运行时取消，安全边界后回收 | 2299 | 128 / 420 | 已卸载 / 0 |
| 取消后再次冷载，2句全部通过QC后再回收 | 2735 | 288 / 580 | 已卸载 / 0 |

首冷32正常用时28.328s（模型6.112s，另一次28.36s/6.346s），2句重新加载1.733s；空闲2秒后卸载执行140–156ms，不计2秒等待。两次最终实验采样安全最低 free 6824/7139 MiB，峰值 used 9174/8859 MiB（15%保留均未触发）。32条合格缓存全部命中，不再加载；4短句取消后再合成2句通过。另一次混长取消测试的30秒脚本等待较短，仍在当前实际GPU块中，租约正确阻止提前卸载；不将该次观察算终态通过。实际卸载后重复gc/empty_cache无更大收益，Python GC 未找到≥1MiB 的残留 CUDA Tensor，观察仍保留128–288MiB torch allocated（可能为库工作区，不能据此断言它的确切归属）；后续应考察更多次反复冷载的残余趋势，若持续增长再单独验证安全释放 cuBLAS stream 工作区。隔离GPU测试未处理正式语料，错误路径为 CPU 注入；Mac实机未验。

## 3. 物理 Batch、共享 KV 与真实 EOS

| 控制 | 当前默认 / 语义 | 操作约束 |
|---|---|---|
| 物理 Batch | 32；Graph frame budget=40,000 | 2–31 逻辑句通常填充至32；B1为独立物理1；不要按字数自动降生产批宽 |
| 字符硬上限 | ≤160（原文和规范化引擎输入） | 不因优化取消；max_new_tokens=max(96,min(1024,len(text)*16)) 是生成硬上限，不是字符上限 |
| 排序 | duration_score，兼容 slot/seed 分桶 | 启发式而非精确秒数；尾部优先长句可减长尾，不能为排序丢句 |
| 字符窗口 | NOVEL_TTS_READER_WINDOW_CHARS 默认0（任务级范围）；GPU refill 独立有界 | NOVEL_TTS_REFILL_QUEUE_BATCHES 默认4，允许2–8；默认取消1280 padded字符限制，仅显式配置可设 |
| VRAM | NOVEL_TTS_VRAM_RESERVE_PERCENT=15，绝对 floor 默认512 MiB取更大 | 比例5–50，10需明确设置；用 driver free/total，非torch reserved；额外256 MiB捕获余量，动态官方分片工作区默认1024 MiB/1.35安全系数 |
| KV 档位 | 256/512/768/1024，按实际 capture/预算可用 | 主KV共享；每帧按活跃槽最大位置选最小安全档，补位后可降档；不能把已结束槽计成长历史 |
| EOS | 普通每8帧检查，完成≥75%时每2帧；连续默认4（可2/4/8） | GPU记录首次真实EOS；仅到已有检查边界D2H，非CPU每帧查询 |
| Codec | GPU 批量帧预算 NOVEL_TTS_CODEC_MAX_FRAMES=320；codec_sort 默认关闭、主界面隐藏 | 按条数×最长帧，超预算单句单独；仅实验中显式开启，排序后组数不增且总对齐帧严格下降才采用；见A.17 |

```mermaid
flowchart TD
    A["兼容 seed 的未命中队列"] --> B{"manual Graph + continuous + incremental_penalty<br/>且 N > B、Custom 条件符合？"}
    B -->|否| C["普通 B32 / B1"]
    B -->|是| D["按 B×2–8 包切窗；末包 ragged"]
    D --> E["首包 Prefill；下一包有界 scratch"]
    E --> F{"全部活跃槽 max_pos 所需安全档可用？"}
    F -->|是| G["Talker 主码 → SubTalker 整帧16码本"]
    G --> H{"真实 EOS / 生成上限 / 继续？"}
    H -->|继续| F
    H -->|真实 EOS| I["保存当前句 frame codes；按原 ID 恢复序列"]
    I --> J{"待接入句存在？"}
    J -->|是| K["替换该槽 KV前缀、mask、RoPE、hidden、trailing、采样状态"]
    K --> F
    J -->|否| L["完成后批量 codec 解码与 QC"]
    F -->|否| M["按预算普通 Graph / 官方动态分片"]
    H -->|硬上限无真实EOS| M
    C --> L
    M --> N{"真实EOS且可归因？"}
    N -->|合格| L
    N -->|未结束| O["明确失败索引，不解码截断结果"]
```

原≤24字、max_new_tokens≤384、至少两个完整批且整数倍的门槛已解除。现 Custom 真实合法混长/短至160字，可有界65/96/128句；末包 scratch 可以填充，但不生成/返回伪句。Graph 容量准入 prompt+min(requested_max_new,512)+4；实际生成上限仍受图容量和请求上限，**不是把语音强截为512帧**。逐槽 EOS 后按有效长度保存；无 EOS 到限明确 GraphIncompleteError，安全回退普通/官方；官方也验证自然 EOS，必要时返回 OfficialGenerationIncompleteError 的索引供业务隔离。不同采样路径并不保证同随机种子逐样本一致。预热故意短 cap 属内部专用，不能用于正式结果。Base/ICL 语音克隆不在本轮 Custom 连续补位真实验收范围。

## 4. QC、压缩事务、持久断点与播放

```mermaid
flowchart LR
    A["GPU返回PCM"] --> B{"每个part QC通过？"}
    B -->|否| C["精准重试 / 记录失败"]
    B -->|是| D["有界编码worker<br/>2线程、完整批量最多8个独立leader合批；RAM限额自适应"]
    E["已校验可复用资产"] --> D
    D --> F["锁外 Opus 编码/解码校验"]
    F --> G["短SQL事务：BLOB/asset + pending pin"]
    G --> H{"本块所有part已持久？"}
    H -->|否| I["保留 pending；进度仅计真实提交"]
    H -->|是| J["metadata-only：count/raw_peak/gain/start"]
    J --> K["publish generation refs"]
    K --> L["原子 manifest、summary 发布"]
    L --> M["释放 pending / 已安全替换的旧 refs"]
    L --> N["需求时校验、解码并物化 WAV / 导出"]
```

- 共享池路径为数据目录的 readaloud/asset-pool/pool.sqlite3。独立 SpeechPart 编码为不可变BLOB（默认Opus24kbps/24kHz，支持WAV/FLAC profile）；content SHA、PCM指纹、采样数需校验，不重复编码已有资产。新清单 storage_kind=pool_manifest_v1，recipe = asset_id + 整数 start/count + sample_rate + gain + 总sample count。沉默区间按整数位置恢复。正式块发布前不允许虚构PCM或假成功。
- **现行新 Batch 不再产生 raw .part。** QC成功通过有界异步 worker 持久 pending，压缩与验证在SQL短事务外，pin与资产登记原子。默认2 worker；现完整批量最多8个独立leader合批，按可用RAM选择64–256片和32–128MiB硬限并动态收紧有效水位（含暂存、在途和已持久未消费PCM）；非批量仍64/32MiB。容量满或低RAM保留有限安全背压，非无限积压。在途工作需 drain，实际提交后才推进持久进度。老 .part 仅兼容读取/恢复或经授权处置；共享池关闭时现行 Batch 明确拒绝创建旧 raw .part，不自动降回旧写法。已有有效旧实体音频读路径保留；池关闭不是批量撤销迁移的办法。
- 完整组 metadata-only 以已验证 asset、sample count、raw peak 推导准确 -3dBFS gain（静音保护），不再次解码/编码Opus，不分配假PCM。仅正式持久提交成功后发布同一 generation 的 chunk manifest 与 summary；若失败，已有资产和 pending 保留以续跑。旧引用不得早于新清单安全发布释放。GC 必须无 refs/staging/pending 等保护才可回收，不能按裸MD5或清理旧文件猜测。
- 阅读播放时按需恢复WAV，不永久保存整章WAV；导出请求 Opus 可能发生额外有损编码，ZIP 应为可独立使用文件而非引用本地数据库。临时播放缓存受TTL与软容量上限约束，读取仍验证资产存在；正式BLOB不等于临时缓存。
- 实时 API POST /api/v1/tts/prefetch 接受 session_id/最多32项 id/text 与音色/采样等；GET 窗口状态、GET /audio?session_id=&item_id=、DELETE 取消。冷 miss 由单 dispatcher 一次整窗提交，不拆“首句+尾巴”；complete 表示所有项 ready/failed；已有持久或预先 ready 的项标 available_immediately，页面可提前取其音频。冷窗新 ready 不提前打断整窗等待。窗口改动/跳章取消旧未调度任务，不保证强制打断在跑的 kernel。已完成持久缓存可重用；真实 GPU 实测见第6节。
- QC不通过进入有界换seed重试，其余非异常内容继续。无EOS、时长异常等单句可归因问题记录具体书/章/句/part/配置/诊断；系统性OOM、文件系统和安全预算问题不伪装成单句QC。失败组不发布不完整manifest，任务可 completed_with_failures。选择重试只针对仍匹配原版本的失败记录；成功复用已有合格资产并解决相应失败。删除原句要求预览、版本/原文/精确位置核验、一次性确认token；规范书籍提交old/new ID与MD5、位置、内部work_id，由唯一SQL正文CAS创建新revision与公开book-id-v2。只保留TTS历史派生语料几何/资产，不因每次修订写永久TXT；工作台/阅读库引用随SQL current生效，本机持久journal可幂等重试。sync_pending 独立处理，不重复删除正文或重跑旧失败位置。

### SenseVoice 分句自检与复核（2026-12-29）

首页合成工具、朗读台、批量合成和语料管理均提供两个入口。选择「分句自检」进入 `/tts/sense` 核对整句录音，选择「纠音自检」进入 `/tts/pronunciation` 按词典处理读音。两页顶部并列显示两个入口并高亮当前页。临时浏览器回归 `tests/test_sense_ui.py` 已验证从分句页切换到纠音页、当前页标识和返回链接。

```mermaid
flowchart TD
    A["批量合成发布新块，或手选多本书与音色"] --> B{"有模型、依赖和有效共享池清单？"}
    B -->|缺依赖或模型| C["页面提示，常规合成照常"]
    B -->|不支持的块| D["跳过并计数"]
    B -->|有效| E{"同一版本、句片、文本和资产已有结果？"}
    E -->|含音频结论或已人工处理| F["沿用已有结果，保留替换任务"]
    E -->|无或旧版仅核对文字| G["校验并解码原句片，CPU 分组识别，检查音频与语速"]
    G --> H{"允许漏儿化尾音后读音匹配，且音频质检通过？"}
    H -->|是| I["通过"]
    H -->|否| J["标为疑似不合格，查看应读与识别文字，试听"]
    J -->|人工合格| K["保留原音并记录放行"]
    J -->|忽略所选| Q["移出待复核，保留原音和检查结果，不计入合格"]
    J -->|勾选或跨页全选| J1["按勾选的书籍与音色组合筛选待复核项"]
    J1 --> L{"原版本、配置、引用仍可验证？"}
    L -->|否| M["拒绝替换，保留原音"]
    L -->|是| L1{"已发布朗读输入与自检记录一致？"}
    L1 -->|否| M
    L1 -->|是| N["按自检保存的朗读输入重合成，保留合成前纠音"]
    N --> N1{"可使用连续补位？"}
    N1 -->|是| N2[共享物理批并连续补位]
    N1 -->|否| N3[普通批推理]
    N2 --> O{"音频质检、语速及识别均通过？"}
    N3 --> O
    O -->|是| P["仅替换选中位置，更新配方、时间轴及章摘要"]
    O -->|未通过且次数未用完| Q1[本轮结束后只对失败片段再组批]
    Q1 --> N
    O -->|次数耗尽或异常| M
    M --> R["本批结束后仅列出仍需复核的失败项"]
    R -->|查看全部待复核| J
```

**重合成批处理与自检（2026-12-30）**　`quality_regen._windows` 和 `_generate_window` 供分句和纠音共用，沿用 `synth.settings.batch_size`、填充字符预算、连续补位开关及音色兼容判断。B32 且配置四批补位时，兼容的 Qwen CustomVoice 可将最多 128 片作为一组交给引擎。内存余量允许时调用 `synthesize_batch_stream`，仅在尚未开始返回数据且引擎拒绝准入时回到 `_generate_isolated`。不兼容、尾批或重试不足时送入量可能更小。页面显示的送入量是逻辑片数，物理槽位见吞吐速度页。

`quality_regen._check_window` 给出识别文字和音频检查结果。`sense_check._check_chunk` 将音频问题保存在 `detail.qc_issue`，空字符串表示通过。文字匹配但有噪声、静音、时长、语速或循环异常仍进入分句复核。旧版未人工处理、未提交过替换的记录在再次扫描时补检。纠音页的命中录音由 `pronunciation.inspect` 检查，单条候选需手动试听。分句自检同配置重试共用新种子，独立人工质检仍沿用原种子序列。批量页顺序见下文「批量合成的分句自检与音频质检」。

**纠音批量任务**

```mermaid
flowchart TD
 A[多书全选，按配置组批] --> B{任务控制}
 B -->|暂停| C[等待继续或停止]
 C --> B
 B -->|停止| D[保留已提交替换，结束未完成工作]
 B -->|运行| E[预取下一窗口，当前窗口送入推理]
 E --> S{系统临时盘有余量吗}
 S -->|有| T[临时保存窗口，独立进程识别，主进程核验]
 S -->|无| U[等待积压排空，必要时内存处理一窗]
 T --> F{读音、整句与音频通过吗}
 U --> F
 F -->|通过| G[送入独立写入线程，分组编码并按顺序复验身份及发布]
 F -->|未通过且还有次数| H[本轮各组检测完成后集中重试]
 H --> B
 F -->|已达上限且有有效录音| I[设置待复核标记]
 I --> G
 F -->|没有有效录音且次数耗尽| J[保留原音，列出失败原因]
 G -->|发布冲突| J
 G -->|成功| K[更新已替换数和复核列表]
```

**识别与推理的等待**　旧任务在 32 个物理槽、128 片窗口下，累计生成 1152 片、检测 640 片时积压了四个窗口。连续约 30 秒 GPU 利用率为 4% 至 16%，进度在检测完成后才前进。引擎统计的平均 RTF 约 0.026，未包含全部排队和写入时间。

纠音页对超过一批的同配置句片复用 `synth._batch_order`。保留纠音独立的候选核验与发布流程，普通批量合成不启用此处并行识别。`pronunciation._recognize_window` 按音频时长从长到短分配独立的单线程 CPU 识别器，按原位置取回结果。并发上限取逻辑核数的三分之一、可用内存扣除 3 GiB 后每 GiB 一路和 6 三者的最小值。内存信息缺失、只能开一路或不足 8 片时沿用原识别，单片异常仅回退该片。编码移到发布线程，页面分别记录推理、识别、质检、编码与写入耗时。

**隔离验证**　临时目录、只读本机 SenseVoice int8 模型，16 段 24 kHz 测试波形，每段为幅度 0.03、每采样点相位增加 0.08 弧度的正弦波，3 至 10 秒各两段。原识别器已加载时共 4.900 秒，6 路首次运行 2.913 秒，再测 1.115 秒。仅验证吞吐和结果编号，不验证自然人声准确率。用 `test_batch_shutdown.py` 中的 `test_pronunciation_asr_window` 验证低内存回退、乱序映射和单片异常隔离。后续用相同书籍、音色和合成配置对比实际端到端 RTF。

`pronunciation._run_batch` 经 `quality_regen._pipeline` 预取、推理、检查与顺序发布。纠音窗口使用系统临时文件，累计最多 128 窗、12 GiB，预留 3 GiB。识别与发布之间最多两个已读入窗口。子进程 `_recognize_file` 仅接收路径和片号、采样率等参数，读完由主进程关闭临时文件。进程强制退出可能遗留临时文件，不能跨重启续跑。独立进程实测临时文件的 8 段 16 kHz 测试波形全部回传正确编号，关闭后文件已释放。识别后由 `asset_pool._prepare_checkpoint_batch` 每组最多 8 片编码验证，Opus 复用批编码。发布时仍在锁内核对资产、配置、增益和位置。任务期间保留空闲 SQLite 连接以减少反复关闭 WAL 的开销，每条替换独立提交。重试无需等待无关成功录音全部写完。

`synthesis/web/pronunciation.html` 保存任务编号，返回页面先查询 `GET /api/v1/reader/pronunciation/batch`，再按编号恢复进度和书籍选择。对 `/batch/{job}/{action}` 提交 pause、resume、stop。当前引擎调用和已开始的原子写入可能稍后才结束。暂停保留合成槽，停止后释放。任务存在服务进程内，最多保留最近 8 个任务，服务重启不能续跑。各阶段用时可重叠，包含阶段内的等待。

**临时库实测**　按 `python -m unittest discover -s tests -t . -v -p test_batch_shutdown.py -k all_books_pronunciation_timing`，两本书 95 加 1 片，模拟每批推理 25 毫秒及识别，真实临时 WAV 资产写入。改动前后各一次均送入 32、32、32 片，三次启动时间从 0.131、0.792、1.496 秒变为 0.172、0.350、0.667 秒，任务用时从 2.531 秒变为 2.291 秒。计时受机器负载影响，不作为 GPU 吞吐保证。另测暂停时停止、切页恢复、识别匹配但噪声不合格、失败重试与发布重叠。后续可在隔离 GPU 环境对比长任务各阶段时间和显存占用。

**验证范围**　`tests/test_batch_shutdown.py::test_pronunciation_pipeline_and_sense_windows` 使用 8119 个模拟任务验证分组、乱序返回、CPU 与推理重叠、8 路识别；`tests/test_sense_ui.py` 验证 8119 条跨窗口滚动、回看、全选与提交。未在真实书库或 GPU 长任务测量吞吐，CPU 写入、短尾批及模型兼容性仍可能限制利用率。

**多书多音色复核（2026-12-30）**　`synthesis/web/sense.html` 的 `checkedBooks()` 同时限定检测、复核分页与跨页选择。未勾选时浏览全部，启动检测需要勾选。切换范围清空旧选项。多组时 `pageData()` 使用 `POST /api/v1/reader/sense/page`，`sense_check.page` 按完整的书籍与音色二元组过滤，避免将未选择的组合纳入。单组继续使用 GET。

**联动验证**　临时库 `tests/test_quality_review.py::test_sense_ignore_all_pages` 验证交叉组合不命中、1563 条跨页选择及末页 13 条。`tests/test_batch_shutdown.py::test_pronunciation_selected_batch` 验证两本书同音色、三句片共用一次纠音任务，待复核录音按全局位置对应到各自书籍。`tests/test_sense_ui.py` 在随机本机端口模拟多书检测、合并清单与批量提交。未连接真实书库或测量大规模多书 GPU 吞吐。

**双选时重试沿用纠音（2026-12-30）**　在独立分句自检页回查已发布语料时，`sense_check._check_chunk` 将已发布片段的 `n_text` 保存到自检记录的 `detail.text`。`quality_regen.target` 在生成与替换前核对已发布朗读输入，旧记录不一致时停止并提示重新检测。`quality_review._part_plan` 用原文定位分片，用保存的朗读输入验证句片键。每轮重试使用同一输入，不重读当前浏览器词典。已跳过的历史块沿用其实际合成文本。

临时库 `tests/test_batch_shutdown.py::test_pronunciation_sense_retries_keep_spoken_text` 同时启用两项，模拟首次自检和第一次重试都识别失败，第二次重试通过。实测两轮模型输入均包含「沐猴罐」，发布后 `n_text` 保持纠音，`raw_text` 仍为「实为沐猴冠。」。未验证真实 GPU 与语音识别模型。

**分句重合成（2026-12-30）**　`synthesis/web/sense.html` 的次数按句片计算，含第一次，默认 3 次，可填 1–20。单片与跨页提交共用此值。POST `/api/v1/reader/sense` 的 `max_attempts` 随任务写入共享池 SQLite 的 `sense_runs`，旧调用未传时沿用质检配置。`quality_regen.run_pending` 在调用引擎前记录本轮尝试，异常中断也可能消耗一次。识别不符、语速或音频质检未通过才按余量重试，配置失效等异常可提前终止。通过即发布，失败保留原音，有可试听候选时允许人工采用。

页面用 sessionStorage 保留本标签页最近提交的 `run_id`。`sense_check.page` 按批次和请求编号统计已结束、已替换和未成功片数，进度按已结束片数计算。结束后自动切到 `failed_only=true`，跨页选择也只覆盖该范围。人工放行、忽略或另行提交的项不再列入原批次待复核。可切回全部查看其他疑似项。

**使用与范围**　从合成语料工作台、批量合成或语料管理打开 `/tts/sense`。合成环境需要 `sherpa-onnx>=2.0.4,<3`，Windows 项目环境可用 `.venv\Scripts\python.exe -m pip install "sherpa-onnx>=2.0.4,<3"`。把 `model.int8.onnx` 和 `tokens.txt` 放在合成数据目录的 `models/sensevoice-zh-en-ja-ko-yue-2024-07-17-int8/` 下，或设置 `SENSEVOICE_MODEL_DIR`。依赖和模型齐备时默认自动检查，开关保存于合成数据目录的 `sense-auto.json`。不下载模型、不上传语音。仅覆盖已发布的独立共享池句片，旧物理整块、未发布断点和未合成位置不参与。没有原始断点身份的句片只能试听、放行。

**调用与数据**　以下服务路径相对 `synthesis/src/novel_tts/services/`。在 `library._save_chunk` 完成发布后，`sense_check.on_publish` 只调度后台任务。手选检测经 `api/reader.py` 中的 `POST /api/v1/reader/sense` 提交书籍与音色对。单个后台线程按章读取清单，用 `asset_pool.AssetPool._read_asset` 验证音频，识别器使用 CPU 两线程。应读文本优先取 `segments.n_text`，两侧做 NFKC、大小写折叠并仅保留字母和数字。`sense_check.matches` 对不同字取 pypinyin 全部带调读音与补充读音的并集，双方有交集即通过，包括生僻读音。`_optional_er` 允许省略汉字后的儿化尾音，按前后字排除儿童、儿子、女儿等用法。其他漏字、增字、未知读音和不同的非汉字不会通过同音规则。自检、重合成复检和差异高亮使用同一读音规则。识别结果不能证明音色、语调或发音全部正确。

共享池 SQLite 新增 `sense_checks`，记录位置、资产和状态，疑似项另存应读、识别文本和重合成依据。GET 同一路径按当前引用统计并分页，每页 50 条。旧疑似项通过 `_VERDICT` 对保存文本只读复判，同音项计入通过并排除在全选和提交范围之外，无需重跑识别。已排队、运行中或待发布的请求不变。跨页全选取得当前筛选下可提交的令牌快照，已排队项不会重复提交。人工放行只更新检查状态。重合成沿用 `quality_regen.run_pending` 与现有生成锁，批任务运行时提交的独立请求在批次写入终态后由独立线程按请求范围执行。新清单带 `sense_config`，旧清单按原任务参数恢复配置并核对断点摘要及句片哈希。新候选先检查 PCM，再经 SenseVoice 校验，成功后使用原有 prepared 发布恢复流程。其他引用不随本次操作改变。后台扫描队列在进程退出时丢失，可重新选书续查，已提交的检查结果保留。关闭自动检查只影响之后发布的块。

**验证与限制**　使用系统临时数据目录，运行 `python -m unittest discover -s tests -t . -v -p test_quality_review.py` 和同入口的 `test_sense_ui.py`。临时 WAV 与模拟识别覆盖旧配置恢复、原音试听、放行、失败保持原音、仅替换选中片和重扫去重。Chromium 随机回环端口模拟 51 条，跨页放行一条后重合成请求精确包含其余 50 条。隔离安装 sherpa-onnx 2.0.4，使用本机 Huihui Desktop 合成 22050 Hz 的“今天天气很好，我们一起去公园散步。”，本机 int8 模型识别文字匹配，去掉“一起”的对照不匹配。未验证真实书库、GPU 重合成、长时间 CPU 吞吐或误报率。后续应以授权标注样本分别统计漏字、重复和同音误报，评估字典中罕见读音对复核量的影响。

**项目环境复测**　经授权在 Windows 项目 `.venv` 离线安装 sherpa-onnx 和 sherpa-onnx-core 2.0.4。只读加载项目现有模型，另用系统临时目录把上述中文样本重采样至 24000 Hz、写入 24 kbps Opus 共享池并读回，整句匹配、删词对照不匹配。测试未重启正在运行的实例。页面差异高亮、当前句片直接重合成和批量勾选均通过浏览器用例。

**同音复判回归**　隔离测试 test_quality_review.py 和 test_sense_ui.py 共通过 18 项。行与型、行与衡、一会儿与一会放行，妈与马、我儿子与我子仍提示。基于字典和邻字的判定可能放过不符合语境的读法。覆盖单音同调、多音字双向替换、声调差异、同一句混合错字、增漏字、旧标记只读复判及全选排除。未在真实书库批量统计误报率。

#### 检测进度、暂停和批量忽略（2026-12-29）

```mermaid
flowchart TD
    A["手选书籍或新发布块"] --> B["统计有效清单中的句片，缓存命中计入已完成"]
    B --> C{"收到暂停请求？"}
    C -->|是| D["完成当前片后等待，继续时从下一片处理"]
    D -->|继续| C
    C -->|否| E{"有待识别句片？"}
    E -->|有| F["校验音频、识别并提交结果，更新进度和耗时"]
    F --> C
    E -->|无| G{"还有新加入的批次？"}
    G -->|有| B
    G -->|无| H["显示最终进度和异常数"]
```

- `services/sense_check.py` 中的 `_plan` 统计已发布且匹配当前正文的共享池句片，跳过无效块，保留待识别位置。`_check_chunk` 再次核对清单版本和章节。批次中途加入的任务单列为待统计，下一批统计后更新分母。
- `GET /api/v1/reader/sense/progress` 提供已处理数、总数、百分比和预计剩余秒数。已处理包括缓存命中、检测成功和处理失败的片，100% 仅表示已处理完毕，异常另列。统计期间显示已统计数量。首个有效样本完成后，以未处理片数乘以本轮实际检测的平均耗时，含解码、识别与提交，排除缓存命中和暂停等待。首次模型加载、长短句分布和机器负载会影响估时。
- `POST /api/v1/reader/sense` 的 `pause` 和 `resume` 控制本机检测线程，统计和识别期间均可暂停。刷新页面仍可继续。暂停期间新发布的块留在队列内，不暂停语音合成、已排队重合成或其他服务。服务退出后需重新选书检测，已有结果可以复用。
- “跨页全选”覆盖当前筛选范围中未锁定的待复核项，含无合成配置的句片。“仅选可重合成项”排除缺配置的句片。`ignore` 经确认后在一个事务中将选中记录改为 `ignored`，任何记录失效或正在重合成时整批拒绝。保留检查详情与原音，不申请生成资源，不放行、不重合成。相同录音重扫保持忽略，替换为新资产后独立判断。
- 以上临时环境的两组回归覆盖 3 片暂停在第 1 片后显示 33.3%，继续后到 100%，全缓存重扫、忽略失效回滚与无模型忽略。Chromium 用 25% 和 65 秒样例检查进度、暂停与继续，另验证取消和确认忽略 50 片。真实长书的估时精度尚待测量。

**跨页全选兼容性**　旧服务返回完整令牌字符串数组，仅包含可重合成项。新服务在请求 `include_unavailable=true` 时返回令牌与可重合成标志组成的二元组。页面 `synthesis/web/sense.html` 先区分两种结构，再用完整令牌去重。直接解构字符串会截取首字符，使十六进制编号最多只剩 16 个。隔离 Chromium 用例 `test_sense_ui.py` 模拟旧接口返回 1,563 条 64 位十六进制编号，验证全选后提交到模拟服务的全部编号逐一相同。实际服务仅只读核对页面版本与编号数量。

**忽略提交与列表刷新**　旧服务可能能提供新版静态页面，却不识别 `ignore`。此时必须保留选择并提示重启合成子服务，不得用人工合格替代。页面收到匹配的提交数量后重新读取列表，再显示完成提示，进度轮询错误不能覆盖操作失败原因。隔离测试 `test_sense_ignore_all_pages` 验证实际 FastAPI 及临时 SQLite 的 1,563 条待复核全部变为已忽略、待复核和全选均为空；`test_sense_ui.py` 验证 Chromium 中同样数量的模拟列表清空。

sense_check.matches 先用 _numbers 统一全角数字、整数、小数及四位年份的常见读法，再执行同音比对。例：三百年与 300 年通过，30 年或 301 年仍待复核。带前导零的编号逐位比较，普通连续数字按数量读。sense.html 按接口返回的数字范围对齐原文高亮。只改变检查与旧疑似复判，不改写合成输入。隔离运行 test_quality_review.py 和 test_sense_ui.py，覆盖《昆仑》示例、不同数值、混合错字。未覆盖全部日期、分数及口语省略读法。

### 纠音替换与独立纠音自检（现行）

```mermaid
flowchart TD
 A[批量页提交选章] --> B{勾选纠音替换吗}
 B -->|否| C[沿用原合成路径]
 B -->|是| D{词典通过校验吗}
 D -->|否| E[拒绝启动并提示修改]
 D -->|是| D1[优先保护本书合格词及上下文规则命中位置]
 D1 --> F[按章节、块、句、片核对断点，只替换缺失位置]
 F --> G[按实际朗读文本计算句片键并合成]
 G --> H[保存原文与合成输入]
 I[独立纠音自检页] --> J[多选书籍与音色，按组合查询并合并清单]
 J -->|忽略当前改字| J1[确认整句命中规则并保存至本书合格列表]
 J1 -->|成功| J2[前端移除已放行行并保留原音]
 J1 -->|其他页面已修改| J3[拒绝覆盖并提示重新加载]
 J --> K{能对齐已发布共享池录音吗}
 K -->|否| L[仅展示替换预览]
 K -->|是| K1{人工已确认且当前输入仍符合目标？}
 K1 -->|是| K2[默认隐藏，勾选显示已纠音可回查]
 K1 -->|否| M[用户启动检测或试听]
 K2 -->|回查| M
 M -->|检测命中录音| M1[按可检测句片更新总进度与各书音色明细]
 M1 -->|停止| M2[等待当前请求结束并保留已完成计数]
 M1 -->|请求异常| M3[显示中断位置与错误]
 M1 -->|全部返回| M4[显示完成组数和待复核数]
 K -->|批量勾选并确认| BA[同音色和配置跨书合批，逐片核对来源]
 BA --> BB{音频、语速、目标读音及整句识别均通过？}
 BB -->|通过并复验原资产| U
 BB -->|未通过且次数有余| BA
 BB -->|达到上限且末次音频有效| BD[采用末次录音并标为待复核]
 BD --> U
 BB -->|末次无有效录音或位置失效| BC[保留原音，列出未替换项]
 M --> N{目标读音与识别字的关系}
 N -->|无共同读音| O[提示读音不符]
 N -->|多音或无法对齐| P[建议试听]
 N -->|唯一匹配| Q[提示目标读音匹配]
 K -->|用户按目标重合成| R[校验原配置并生成内存候选]
 R --> S{试听后确认且原音未变吗}
 S -->|否| T[原音不变]
 S -->|是| U[更新单片清单和变更日志]
 U --> V{增量重发时原文、位置、音色和配置仍匹配？}
 V -->|是| W[发布前保留确认资产，重算时间轴并验证引用]
 V -->|否| X[使用新合成计划]
```

**多书多音色（2026-12-30）**　`synthesis/web/pronunciation.html` 默认勾选第一组，支持逐组勾选和全选。清单、检测、试听和替换保留每行的书籍与音色。合格列表单独选书编辑，忽略操作只影响该书各音色。`POST /api/v1/reader/pronunciation/batch` 接受单组对象或多组数组，`pronunciation.start_batch` 一次取得合成槽位，同音色和次数上限的任务允许跨书合批，以全局行号汇总进度、错误和新资产。重复位置按书籍、音色、章、句和片联合判断。

**检测进度（2026-12-30）**　`synthesis/web/pronunciation.html` 的 `scan.onclick` 按当前清单中有录音位置的全部句片统计，重新合成复选框不影响检测范围。每收到一条识别结果就更新总进度、书籍与音色明细及待复核数。无可检测录音的组合单独标出。预计剩余时间按已完成句片的平均耗时计算，仅供参考。临时浏览器测试 `tests/test_sense_ui.py` 使用两本书各一条录音，阻塞第二条模拟响应时验证 50%、当前书名、组号及估时，放行后验证 100% 和两条待复核。未测实际模型耗时。

**清单计数**　`synthesis/web/pronunciation.html` 的 `setItems()` 按完整清单计数，含仅有预览的句片。`renderWindow()` 只挂载最多 500 张卡片，双向滚动时保留重叠卡片，勾选、检测状态和序号由完整清单管理。浏览器内存仍需保存清单数据。按钮显示总条数，卡片右上角显示从 1 开始的序号与总数。切换「显示已纠音」、忽略或替换移除卡片时重新编号。临时浏览器测试 `tests/test_sense_ui.py` 已验证默认 3 条、忽略后 1 条、恢复规则并显示已纠音后 4 条、隐藏已纠音并替换后 2 条。

**批量纠音（2026-12-30）**　全选覆盖当前清单中有录音位置的句片，纯预览不参与。确认提交后，`POST /api/v1/reader/pronunciation/batch` 接收位置、原资产、目标文本和每片次数上限（含首轮，默认 3，可选 1–20）。`pronunciation.start_batch` 占用合成槽位，`_run_batch` 按配置批大小分窗，同模型、配置、语速和采样率共用一轮随机种子。只重试未通过项，位置、配置失效或系统异常可提前终止。通过即调用 `quality_regen._replace`。达到上限仍未通过时，仅使用最后一次生成的有效音频，写入 `pronunciation_review` 并更新试听位置。即使音频质检或语速未通过也采用末次录音。若末次无有效音频，保留原音，不回退到较早候选。页面轮询 `GET /api/v1/reader/pronunciation/batch/{job}`，按已结束句片显示进度，完成后列出待复核及未替换项。单条重合成仍需试听后手动替换。

**验证与限制**　临时库 `tests/test_batch_shutdown.py::test_pronunciation_selected_batch` 用模拟引擎验证两片首轮合批、次轮仅重试一片、两轮都未通过时试听返回末轮的 50000 个采样点，首轮为 49000 个采样点。浏览器回归 `tests/test_sense_ui.py` 验证全选、次数、进度及失败清单。进度仅保留在服务进程最近 8 次任务中，关闭页面不取消任务，刷新后需重新查清单。后续可增加跨刷新进度恢复。未验证真实 GPU 吞吐和读音识别准确率。

**确认与增量复用（2026-12-30）**　`pronunciation.inspect` 仅在句片标记 `corrected`、无待复核标记且实际合成输入等于归一化目标时返回 `confirmed=true`。纠音页默认隐藏这些句片，勾选「显示已纠音」可回查。词典目标改变后重新显示。普通合成前套用词典、仅试听候选和无录音预览不标为已纠音。

确认后 `quality_regen._manifest_replacement` 写入实际输入、配置与资产键。章节失效前，`pronunciation.preserve_chapter` 在对应音色的 `pronunciation-confirmed/<章>-<块>.json` 保存确认片段的引用与文本。持久共享池重发时，`library._save_chunk` 优先读取现有清单，无清单时读取快照。`pool_corpus.prepare` 校验断点后调用 `restore_choices`，仅在清单归属、音色、配置、采样率、句片位置、切分及原文一致时沿用原资产并修正时间轴，发布前再次校验配方。旧物理录音、移位或改写的句子不自动套用。已被覆盖且没有确认记录的历史录音无法据此恢复。

**回归与边界**　系统临时目录运行 `python -m unittest discover -s tests -t . -v -k test_sense -k test_pronunciation_before_batch`。模拟引擎验证「沐猴冠」改为「沐猴贯」后清空内存缓存、同章追加一句、重发后资产编号保持且可试听。分句用例验证上限 2 次、首轮成功即停、失败筛选和候选采用，浏览器模拟跨页提交和进度。未在真实书库、生产服务重启或 GPU 上验证。后续可补充跨位置迁移和多批进度历史。

synthesis/web/batch.html 的「纠音替换（合成前）」默认关闭，只在启动前设置。synthesis/web/pronunciation.html 位于 /tts/pronunciation。编辑器每行填写原词 = 替身，保存至当前浏览器同源 localStorage 的 tts.pronunciation.v1。未保存时批量页使用服务端默认词典或上次保存的版本。本地词组优先，下述长度与数量限制仅适用于本地规则。api/reader.py 的 /api/v1/reader/pronunciation 提供 GET 默认词典、POST 清单和按位置复听或检测，/validate 校验规则。每组 2 至 32 个等长汉字，最多 500 条，变字须共享带调读音。长词优先，单次匹配，替换结果不再递归替换。

外部数据来自 [@aiti-ai/tts-polyphone 0.2.18](https://registry.npmjs.org/@aiti-ai/tts-polyphone/-/tts-polyphone-0.2.18.tgz)，核对 npm SHA-512 后从 defaults.mjs 提取，services/tts_polyphone.json 保存 MIT 许可及全部规则。GET /api/v1/reader/pronunciation/library 可查看。Rewriter 按上游顺序应用 177 条文字和 19 条正则规则。另有 5 条实验规则只展示。该词库用于生成目标文字与勾选纠音的新批次，不回写已发布录音。

POST /api/v1/reader/batch/job 携带 pronounce_rules 快照。library._run_batch 按书籍调用 pronunciation.compile_rules，synth.synthesize_groups_streaming 按句片位置核对同一配置的断点后应用规则。保留原始 groups，历史已纠音的断点必须通过原键校验，规则不匹配时报告错误并保留原音。清单的 raw_text、sentence_text、md5 对应原文，n_text 对应实际朗读输入。quality_review._part_plan 复验原文及实际输入生成的既有键。已发布块仍按原有规则跳过，编辑词典不会覆盖现有录音。

独立检查按当前词典重新识别命中片段，不写普通分句自检的结果。停止后结束当前请求，关闭页面不保留检测进度。这里比较识别文字的读音集合，无法直接测量声调，出现生僻多音或长度不符时建议人工试听。后续可增加跨设备词典同步和多次检查记录。

临时目录运行 unittest discover 的 test_batch_shutdown*.py、test_quality_review.py 和 test_sense_ui.py，37、17、1 项通过。test_pronunciation_before_batch 在模拟引擎入口确认「沐猴冠」变为「沐猴罐」，原文不变，使用共享池录音及模拟转写验证官、冠、罐三个分支。浏览器测试覆盖保存词典、查看清单和独立检测。未在真实 GPU、真实书库或大规模词典上验证发音和性能。

pronunciation.regenerate 持有合成槽位，按原配置和新种子生成候选，通过音频质检后最多在服务进程内保留 16 条，30 分钟后失效。用户试听并确认后，quality_regen._replace 复验旧资产、更新朗读键和时长并记录变更。原始正文仍保留。消费端 audio_updates.validate 仅在明确标记纠音且原片文字和句子摘要一致时允许朗读文字变化。test_pronunciation_before_batch 在临时库验证词库数量、上下文规则、候选采纳、重复提交拒绝和正文保留。尚未验证全部规则在真实模型中的发音。

纠音自检页的「忽略当前改字」按整句收集规则，确认后对本书各音色生效。混合命中时仍展示未放行的改字。普通词按原词保护，外部上下文规则按完整表达式放行，不执行用户输入的任意正则。合格列表优先于本地词组和外部词库，移除后恢复匹配。api/reader.py 的 GET 和 POST /api/v1/reader/pronunciation/approved 通过 pronunciation.save_approved 校验旧快照并原子保存至本书目录 pronunciation-approved.json。只影响后续生成的清单与合成计划，不改变在途任务、普通分句自检或已发布录音。临时库 test_batch_shutdown.py 的 test_pronunciation_before_batch 验证多词放行、上下文规则、旧快照拒绝与恢复后资产位置不变，test_sense_ui.py 验证忽略、清空和即时刷新，均通过。接口必须指定 book。旧全局文件保留且不再自动应用。批量合成按书生成映射并按块选用，临时双书测试验证相同句子只在未放行的书中替换。未在真实书库写入验证。

pronunciation.html 的「忽略当前改字」保存成功后在当前页面执行 dropHits，不重新请求整书清单。混合行仅更新剩余目标，未受影响的行保留试听和检测状态。手动修改合格列表仍会重新查找以恢复被移除的条目。test_sense_ui.py 在临时浏览器环境验证三条记录移除两条后，剩余节点未重建且清单请求总数仍为一次。

纠音自检页 [pronunciation.html](../synthesis/web/pronunciation.html) 的 `redo.onclick` 先通过 `loadOriginal` 取得或复用本句原音，再请求候选。成功后 `track` 在操作按钮下方纵向展示「原版」和「重新合成语料」，无需先点试听。原音加载失败时提示错误并停止本次合成。播放候选并确认替换后移除两个播放器。临时浏览器回归 `tests/test_sense_ui.py::SenseBrowserTest::test_select_and_review` 已用模拟响应验证直接重合成后的标签、音源和上下位置，未验证真实模型音质。

### 批量合成的分句自检与音频质检（现行）

```mermaid
flowchart TD
 S[所选书籍、章节和未完成分块] --> P{当前句片有匹配断点吗}
 P -->|已完成| R[只引用原音参与拼接]
 P -->|缺失且在选择范围内| A[应用可选纠音词典]
 A --> B[批量合成新录音]
 B --> C{启用分句自检吗}
 C -->|是| D{SenseVoice 与朗读文本匹配吗}
 C -->|否| E{音频质检通过吗}
 D -->|通过| E
 D -->|识别异常| X[停止并报错，取消关机]
 D -->|不通过| F{还有自检重试次数吗}
 E -->|不通过| G{还有质检重试次数吗}
 F -->|有| H[沿用纠音文本，进入批量重试队列]
 G -->|有| H
 H --> B
 F -->|没有| I[记入失败清单，跳过该片]
 G -->|没有| I
 E -->|通过| J[保存片段，整块就绪后发布]
 R --> J
 J --> K[写入本批终态，不追加整块自检]
 K --> L{期间另有手工提交吗}
 L -->|有且正常收尾| M[独立线程只执行该请求的 nonce 集合]
 L -->|没有或已停止| N[释放合成槽位，保留历史队列]
```

**增量范围与进度（2026-12-31，现行）**　定位到 synthesis/src/novel_tts/services 下的 library._run_contexts、synth.synthesize_groups_streaming 和 failure_store.resolve_chunk。已发布块直接跳过。未完成块内按配置、原文摘要、句和片序号核对断点，同文的不同位置分别处理。只统计缺失位置的纠音命中，复用音频不进识别与音频质检。整块发布后只核销本次新生成位置的失败记录，指定失败重试按选择的记录核销。未完成的慢速择优仍属于缺口。输入长度上限及拒绝策略不变。

| 场景 | 执行与验收 |
|---|---|
| 本批自动重试 | GET /api/v1/reader/batch/job 的 retry_phase 为 retry 时，批量页显示 retry_total、硬失败及慢速待处理数、已处理差额和尝试次数。 |
| 独立分句或质检重生成 | sense_check.act 和 quality_regen.queue 提交明确位置。review_coord 在批次收尾前冻结请求，quality_regen.run_pending 仅恢复、领取及发布所传 nonce。GET /api/v1/reader/batch/regeneration-progress 只统计当前或最近一次独立请求的成功、失败与剩余，待发布仍计入剩余。 |
| 中断或历史积压 | 新批次不接管 queued、running、prepared，也不清除旧数据。生成槽位空闲时可显式继续选中记录。关机前仍保留全局未发布安全检查。 |

**断点兼容（2026-12-31）**　asset_pool.AssetPool 启动时用 CREATE TABLE IF NOT EXISTS 增加 pending_readings。pool_corpus.PendingChunk.write_info 仅对实际改字的句片传入朗读文本，按 owner、generation、sentence、part 与 pending_parts 同事务保存。原始音频与旧断点不回填。续传时先校验保存的朗读输入和原片段键，关闭或修改词典仍可沿用已保存的读法。正常发布释放断点时由外键级联释放辅助记录。旧版只有哈希的纠音片段如无法匹配，停止并提示核对原规则，不覆盖旧音。

**验证及边界**　临时 SQLite、模拟引擎和模拟识别执行 python -m unittest discover -s tests -t . -v -k test_durable_synth_checkpoint。100 句同文每句 100 字，预存前 99 句，只对最后一句执行一次纠音、推理、识别和质检。另一用例核对历史三种状态均不被本次领取。第三例先纠音再关闭词典续传，旧录音资产 ID 不变，断点释放后辅助记录为零。三例通过。node tests/test_batch_dashboard.js 的 18 项检查通过，其中重生成示例共 10 片、剩余 3 片、已尝试 14 次，显示已处理 7 片。未实测真实 GPU 与长时任务，后续可用隔离书库核对大队列下的进度轮询开销。

`synthesis/web/batch.html` 在启动前提交 `POST /api/v1/reader/batch/job`。分句自检 `sense_after` 默认关闭。两个额外重试次数 `sense_retries`、`qc_retries` 分别默认 1 和 3，可填 0 至 20 的整数，运行中锁定。旧版在发布后扫描全书、运行中修改开关的流程已停用。复用的历史录音可从分句自检页检查。

`library._run_batch` 只编译本批词典。在 `synth.synthesize_groups_streaming` 的 `deliver_window` 中，`sense_check.recognize_many` 先核对该窗口新录音，再让匹配的片段进入 `quality.check_audio`。重试生成的新录音重复这一顺序。每个句片的失败账本用 `sense_failures` 分离两类消耗，某一项用尽即停止该片。批量页慢速超标同样受质检上限约束，不再超限追加 Qwen 单条补救。引擎图容量不足时的同种子恢复仍属原生成步骤。独立人工复核沿用原流程。

`library._save_batch` 保存纠音命中句数、SenseVoice 不通过次数和质检失败次数。页面在运行时限频记录变化，结束时汇总。后两项按实际失败尝试累计，含后来重试成功的录音。自检未通过不计入音频质检失败。自动关机仍需 `shutdown_completion.verify_qc_skips` 核对失败凭据，自检失败不能当作音频质检耗尽的凭据。

**实测与边界**　使用系统临时书库，通过 `python -m unittest discover -s tests -t . -v -p 文件名` 分别运行 `test_batch_shutdown.py`、`test_batch_progress_layout.py`、`test_cross_window_service.py` 和 `test_quality_review.py`，共 71 项通过。模拟两句先各自识别失败一次，再各自质检失败一次，最后通过，验证两项计数分别为 2 和 2，三轮使用相同纠音文本。另测识别耗尽不触发质检、质检重试为 0、默认值和浏览器运行日志。未测真实 GPU 吞吐和模型准确率，后续可在隔离样本上测识别等待时间。

**独立分句自检页的手动复核**

quality_regen.run_pending 在既有次数上限内换种子。重试耗尽时只保留最后一个通过基础音频与慢速检查、识别不匹配的版本。asset_pool.py 的 sense_candidates 按 token 存请求 nonce、采样率、种子、识别文字及压缩浮点录音。synthesis/web/sense.html 通过候选参数试听，单条确认后 POST /api/v1/reader/sense 的 adopt 操作调用 sense_check.adopt，复核请求并沿用原发布和变更日志。重新排队、放行原音或忽略会撤销该候选。大量未处理候选会增加共享池占用。

验证入口为临时数据目录下 unittest discover 的 test_quality_review.py 和 test_batch_shutdown.py。模拟识别不一致，验证原音保持、试听、人工采纳只记录一个位置、旧请求不可重复使用。通过模拟关机计时器核对自检阶段，检测异常时不得启动倒计时。未执行真实关机或真实 GPU 大批量推理。后续可评估候选空间统计与按失败原因筛选。

### 分句发布记录（现行）

```mermaid
flowchart TD
 A[重新生成] --> B{成功发布共享池录音吗}
 B -->|失败| C[不新增成功变更]
 B -->|成功| D[按书籍正文摘要和音色记录变更位置]
 D --> E{消费端游标连续吗}
 E -->|是| F[分页返回位置并按需核对音频]
 E -->|否| G[返回断档标记等待人工核验]
```

synthesis/src/novel_tts/services/asset_pool.py 新增 audio_heads 和 audio_changes，记录序号、前序、章节、块、片位置、发布代次与时间。quality_regen._finish_prepared 将成功状态和记录写在同一数据库事务中。library._save_chunk 对已有共享池块的再次发布通过 audio_changes.republish 比对资产。文件与 SQLite 无法跨介质原子提交，异常退出后可手动核验。

api/reader.py 的 POST /api/v1/reader/books/{book_id}/audio-changes 由 audio_changes.request 提供增量位置、核验水位、分句信息和单片下载。首次请求补查可追溯的历史质检记录。旧记录缺失、外部直接改文件等情况无法保证增量覆盖，后续可增加发布日志完整性巡检。

隔离验证使用 unittest discover 的 test_quality_review.py，16 项通过。test_sense_published_review_and_replace 模拟失败再成功，确认失败无事件、成功只记录第 0 章第 0 块位置 1 和对应代次。未在真实 GPU 服务上复测。

## 5. 代码定位与维护检查

以下 L 行号按 **2026-12-24 当前代码**读取，为定位导航；后续行号漂移时搜索所列函数。路径均从项目根开始。核心源码前缀 S = synthesis/src/novel_tts/，不要误把前端渲染脚本当后端源。

| 域 | 文件及关键函数（当日起始行） | 修改时必须保持 |
|---|---|---|
| 分句权威 | [S/frontend/segment.py](../synthesis/src/novel_tts/frontend/segment.py#L245) L245 split_text_to_segments；L183 _soft_split_text；L161 _is_protected_punctuation | v5、160上限、原字符/元数据 |
| JS镜像 | [synthesis/web/sentence-splitter.js](../synthesis/web/sentence-splitter.js#L308) L308 splitTextToSegments；L255 softSplitText；L375 SPLITTER_VERSION | 与后端同样输入输出；只作镜像 |
| 唯一正文/公开ID | [ebook_crawler/canonical.py](../ebook_crawler/canonical.py#L33) L33 _snapshot、L99 list_books、L176 import_book；[S/services/identity.py](../synthesis/src/novel_tts/services/identity.py#L104) L63 book_md5、L91 book_id_contract、L104 book_id_from_md5、L124 splitter_signature；[S/api/reader.py](../synthesis/src/novel_tts/api/reader.py#L423) L423 import_book | SQL正文权威、规则显式版本签名、几何摘要兼容 |
| 书籍派生快照/章清单与队列 | [S/services/library.py](../synthesis/src/novel_tts/services/library.py#L5115) L5115 import_canonical_text、L4823 register、L549 _ensure_identity、L1621 _prepare_book_job、L2829 start_batch_job、L3039 _reader_window_chars、L3562 _run_contexts、L3058 _previous_audio、L7408 list_books | 不可变content几何、独立快照、旧版引用/断点与时轴 |
| 加工与语义索引 | [S/services/synth.py](../synthesis/src/novel_tts/services/synth.py#L1578) L81 _engine_text_limit；L85 _check_engine_texts；L97 _padded_budget；L1563 streaming_config_signature；L1578 synthesize_groups_streaming；L1805 variation_key；L2465 queue_key；L159 _generate_isolated | 配置一致、位置独立、同seed才可合并 |
| 历史素材索引 | [S/services/reuse_index.py](../synthesis/src/novel_tts/services/reuse_index.py#L64) L64 PartIndex；L103 refresh；L180 lookup；L203 lookup_occurrences | 保留真实旧配置和有效位置；可重建派生索引 |
| Graph 准入/动态分片 | [S/engines/qwen3tts.py](../synthesis/src/novel_tts/engines/qwen3tts.py#L417) L261 _max_new_tokens；L329 _ensure_vram_headroom；L373 _official_batch_limit；L417 _run_chunked_batches；L1121 synthesize_batch；L1216 _warm_synth | 物理B32、驱动预算、正式EOS严格 |
| 共享KV/补位 | [S/engines/qwen3tts_graph.py](../synthesis/src/novel_tts/engines/qwen3tts_graph.py#L674) L674 _Refill；L712 _prepare_next；L773 _close；L841 collect；L956 _graphs；L1009 GraphTalker.generate；L1458 fast_generate | 完整槽位隔离、真实EOS、原序、Graph最小档 |
| 显存预算 | [S/engines/vram_budget.py](../synthesis/src/novel_tts/engines/vram_budget.py#L14) L7 reserve_percent；L14 reserve_bytes；L25 official_batch_limit | 统一15%与绝对floor，不每帧采集 |
| QC与断点 | [S/services/quality.py](../synthesis/src/novel_tts/services/quality.py#L233) L233 check_audio；[S/services/checkpoint_adapter.py](../synthesis/src/novel_tts/services/checkpoint_adapter.py#L18) L18 PendingEncoder；L60 wait_capacity；L70 submit；[S/services/synth.py](../synthesis/src/novel_tts/services/synth.py#L1974) L1974 _assemble_group；L2337 _drain_pending | 每片QC、有界队列、metadata-only、失败不推进 |
| 资产事务 | [S/services/asset_pool.py](../synthesis/src/novel_tts/services/asset_pool.py#L322) L322 checkpoint_put；L444 checkpoint_release；L576 validate；L593 publish；L629 release；L646 lookup；L717 gc；[S/services/pool_corpus.py](../synthesis/src/novel_tts/services/pool_corpus.py#L126) L67 PendingChunk；L126 prepare；L199 release | 原子pin、真实采样数、保护引用 |
| 章块读取/导出 | [S/services/library.py](../synthesis/src/novel_tts/services/library.py#L4444) L4444 _save_chunk；L6105 chapter_manifest；L6137 chunk_audio_file；L6349 export_zip；[S/services/pool_corpus.py](../synthesis/src/novel_tts/services/pool_corpus.py#L261) L261 materialize；L283 public_manifest | 仅发布完整清单，物化真实PCM、不重编码持久资产 |
| 实时整窗 | [S/api/speech.py](../synthesis/src/novel_tts/api/speech.py#L581) L581 create_prefetch、L621 prefetch_status、L630 cancel_prefetch、L639 prefetch_audio；[S/services/live_prefetch.py](../synthesis/src/novel_tts/services/live_prefetch.py#L175) L175 _pick、L200 _loop；[S/services/live_synth.py](../synthesis/src/novel_tts/services/live_synth.py#L224) L115 _lookup_live、L139 _publish_live、L224 live_synthesize | 冷整窗、旧缓存立即读；无独立B1队列 |
| 停止/失败及新版本 | [S/services/library.py](../synthesis/src/novel_tts/services/library.py#L3243) L3000 stop_batch_job；L3243 list_failures；L3290 retry_failures；L3356 preview_failure_delete；L3442 apply_failure_delete；L3424 retry_failure_sync；[ebook_crawler/local_revision.py](../ebook_crawler/local_revision.py#L205) L205 commit；[S/services/failure_store.py](../synthesis/src/novel_tts/services/failure_store.py#L57) L57 record、L164 prepare_sync | 精准失败指向、正文预览确认、幂等同步 |
| 性能看板 | [S/engines/performance.py](../synthesis/src/novel_tts/engines/performance.py#L384) L152 gpu_sample、L249 record_pipeline、L278 checkpoint_queue_state、L299 checkpoint_event、L384 snapshot；[S/api/system.py](../synthesis/src/novel_tts/api/system.py#L43) L43 performance；[synthesis/web/batch.html](../synthesis/web/batch.html#L2695) L2695 renderCheckpointQueue | 采样限频、口径真实、异步阶段不相加 |

**运维检查流程（先判断、再干预）：**

| 现象 | 先看真实指标 | 快速定位 |
|---|---|---|
| GPU Busy高但产出低 | 每16帧抽样的Talker/SubTalker ms/step、有效帧/s、有效帧率、Graph tier、EOS等待 | Busy不等于SM/Tensor饱和；避免盲增Batch或提前开启 profiler |
| 频繁大档、KV效率低 | 各档步数及样本覆盖、活跃KV估算、补位/尾部帧 | 检查容量选档、槽重置、最长句及slot分桶 |
| 解码耗时高 | codec实际GPU批数、有效/对齐帧、GPU Event覆盖、D2H次数/逻辑字节 | 先做同码本同长度、质量/显存/时间 A/B |
| 写入或99.5%停滞 | 生产/提交实际事件速率、队列项/PCM字节水位、writer阶段、失败列表、真实提交进度 | 低GPU占用+队列满才查编码/DB背压；若失败则精准处理相关记录 |
| required reserve接近、fallback | driver free、dedicated、WDDM shared、Torch allocated/reserved、回退原因 | 保护15%优先；核对异常长句与budget |
| 停止后恢复 | job与batch状态、pending refs、manifest/summary、失败位置 | 不强停CUDA、不删真实数据；等待边界提交后再续跑 |

页面4秒轮询，硬件后台至少5秒限频，WDDM共享显存约15秒，池统计约30秒；每16帧已有 CUDA Event 样本用于实际GPU ms/step，不增加逐帧查询。所有耗时明确 engine/任务wall/解码，以及覆盖率、估算或实测；有效帧率 ≠ GPU Busy ≠ KV上下文容量估算，D2H逻辑字节 ≠ PCIe硬件带宽。SubTalker整帧包含采样、Embedding及组帧。并发编码/写入和GPU墙钟重叠，不可相加；缺失数据显示待采样而不是0。真实SM/Tensor/DRAM计数器不默认在线查询。

### Batch 页面窗口与待完成口径（2026-12-24）

- 质检不合格清单只请求/渲染当前100条（不是下载全量；统一实际待重试、待择优和终态失败）：[batch.html L1678](../synthesis/web/batch.html#L1678) FAILURE_WINDOW_LIMIT / FAILURE_SELECTION_LIMIT；L1890 renderFailureRecords 用后台 total 定位；L1953 总量滑条按100条窗定位；L2006 moveFailureWindow 与L2014滚动监听，上/下触发邻窗，保留跨窗选中集合、最多200个ID。后端 [api/reader.py L268](../synthesis/src/novel_tts/api/reader.py#L268) 旧 get_batch_failures 保留终态查询；新 get_quality_issues 增加 kind 类型筛选，支持 offset/limit/status/book_id/task_id（API 默认50、上限200；本页显式100）；FailureSelectionRequest L283 同样最多200，删除仍需预览确认。
- [batch.html L1971](../synthesis/web/batch.html#L1971) maybeLoadFailures：面板关闭或页面不可见时不自动查询，同请求去重，运行态同筛选15秒限频、明确操作可主动刷新，刷新只保留当前窗。任务进度 /jobs/active 为 L2210 schedulePoll / L2236 pollJob 的1.5秒；L735 maybeLoadSynthStats 和 L2874 refreshDiagnostics（L3006定时器）为4秒统计/性能刷新，不将4秒误称所有任务进度刷新间隔。状态不明不显示假0。
- [batch.html L974](../synthesis/web/batch.html#L974) chapterPendingSummary 按当前音色/已选章节：未完成章数依据 chunks_done<chunks_total，待完成字数按 max(0, chars-done_chars) 聚合；已成功正式manifest计入done，已有历史句和SQL pending断点会自动复用，故待完成字数**不是精确GPU缺失字数**。勾选变化即时更新分书头部，加载/状态缺失或音色不匹配显示待完成量未知。L1123标题提示口径。
- 静态寻优区已移除，当前看真实性能采样及失败/队列/显存；不要将建议表当实时自动调参。「按帧数重排解码」常用UI已隐藏但后端实验flag默认off，真实A/B见A.17。UI主要行为回归入口 [tests/test_batch_window_ui.py L8](../tests/test_batch_window_ui.py#L8) BatchWindowUITest.test_window_selection_and_chapter_pending，以Node执行页面窗口与章节统计逻辑，属于CPU UI单测而非GPU或浏览器真机实测。

### 5. 合成进度页面如何读（现行版式）

```mermaid
flowchart TD
  A["/tts/batch → 5. 合成进度"] --> B["总览：合格字数占比、当前书章、执行/剩余时间、两种 RTF"]
  B --> C{"要回答什么问题？"}
  C -->|"进度或失败"| D["分书进度 / 速度与断点明细 / 最终质检失败清单"]
  C -->|"哪里可能慢"| E["当前判断 → 吞吐速度 / GPU与显存 / 推理与补位 / CPU与I/O"]
  C -->|"质量或配置"| F["质量与复用 / 优化开关"]
  E --> G{"是否有对应样本？"}
  G -->|"无"| H["显示缺失或等待；无活跃任务不推断当前卡住"]
  G -->|"有"| I["对比同口径列与阶段；累计墙时可能重叠，不能求和"]
```

- **总览分母不同**：大百分比按任务已合格字数 / 目标字数；旁列保留句数、字数两种计量。端到端 RTF 用任务已执行秒数 × 1000 / `rtf_audio_ms`；推理 RTF 优先用本任务 `rtf`，无可用任务记录时明确注明「最近记录」。两者都是比值，越小越快，不是播放倍率。无有效音频分母不显示伪零。预计总时间、每千字耗时与重试明细可展开。
- **操作日志位置（2026-12-25）**：在开始合成/停止合成/语句预切分/完成后关机复选框所在操作行正下方放置唯一操作日志折叠卡，位于速度和断点明细之前。保留原 `#log`、最多80行缓存、190px内部滚动、跟随底部/用户停留与选区保护；日志区可键盘聚焦，默认折叠。实际 DOM [batch.html L340 operationLog](../synthesis/web/batch.html#L340)、[L904 addLog](../synthesis/web/batch.html#L904)；隔离真实 Chromium 检查紧邻按钮组、无重复ID及长日志局部滚动，截图已核查。
- **完成后自动关机复选框**　本机空闲且 `GET /api/v1/reader/batch/shutdown` 返回 `can_preselect=true` 时，可在批量页预选或取消。预选只保留在当前页面，点击开始时一次性随 `POST /api/v1/reader/batch/job` 提交 `shutdown_after`。仅新建任务在工作线程启动前绑定关机计划。无需合成、接入已有任务或创建失败均不会凭预选开启关机。运行中仍按任务编号单独修改。自然完成且重试、质检清单和有效语料持久保存、任务收尾均结束后，由服务端判定能否进入60秒可取消倒计时；仅已核实并保存的正常最终质检跳过不阻止关机，手动停止、真实异常、写入失败或未知缺失不触发。即使主合成已结束或页面重载，也可取消服务端已确认的倒计时。新任务不继承；无本地存储恢复或默认勾选。

  空闲预选回归使用临时书库运行 `test_batch_shutdown.py` 和 `test_batch_shutdown_ui.py`，共 47 项通过，覆盖键盘预选与反选、新建时绑定、运行中取消和远程拒绝。测试使用模拟关机执行器，未执行系统关机。

  ```mermaid
  flowchart TD
    S["读取服务端身份与状态"] --> P{"本机、当前运行任务匹配？"}
    P -->|"是"| C["允许勾选 / 取消"]
    P -->|"否"| G{"已有服务端倒计时且可取消？"}
    G -->|"否"| L["只读并解释原因"]
    G -->|"是"| C
    C --> M["POST 精确 task_id + armed；锁复选框且保持上次确认值"]
    M --> A{"响应身份 / 状态 / 本地任务代际都匹配？"}
    A -->|"是"| Y["显示已设置或已取消，追加操作日志"]
    A -->|"否"| N["不报告成功；明确未确认，读取真实状态"]
    Y --> R["再次 GET；实时状态为准"]
    N --> R
    R --> S
  ```

  前端实现 [batch.html L333 shutdownOption](../synthesis/web/batch.html#L333)、[L3474 shutdownSnapshot / L3484 shutdownCanChange](../synthesis/web/batch.html#L3474)、[L3491 shutdownCancelableReason / L3495 renderShutdown / L3528 acceptShutdownSnapshot](../synthesis/web/batch.html#L3491)、[L3544 observeShutdownJobs](../synthesis/web/batch.html#L3544)、[L3561 readShutdown / L3583 changeShutdown](../synthesis/web/batch.html#L3561)、[batch-progress.css L32–45](../synthesis/web/batch-progress.css#L32)。开始/停止任务同步设置本地锁，丢弃过时的 GET/POST 响应；服务端仍为最终权威。提交中不乐观勾选，成功后才在行内和日志给出“已设置合成完成后关机”/“已取消自动关机”。请求失败不自动重发 POST；读回状态且标明未确认。其他标签页改动时清除过期确认提示；读取断连会锁定并隐藏旧成功回执。独立控制面轮询：任务运行/已设置约4秒、空闲约10秒、旧接口约15秒，单在途 GET；倒计时每秒仅本地显示由服务端返回的剩余时间计算，不增加推理、SQL/覆盖率读取或GPU同步；GET/POST 超时5/8秒。最终关机只由服务端行为决定，前端计时不触发关机。可编辑空闲、已设置、倒计时状态优先显示服务端原始 `reason`，其中最终跳过数量只采用服务端真实确认值，不从页面质检计数推断；补充反选取消提示。旧后端未返回新说明时使用保守通用文案，绝不擅自承诺质检跳过后仍会关机。

  验证：[test_batch_shutdown_ui.py](../tests/test_batch_shutdown_ui.py) `BatchShutdownBrowserTest.test_browser` 真实 Windows Chromium 随机端口模拟服务（本次20.768秒），通过桌面1280×960及390×844窄屏截图、键盘原生勾选、保存期间防重复、成功日志、拒绝与错误任务响应、停止竞态、其他标签变化与临时读取失败、自然完成且服务端确认最终质检跳过10条的真实原因展示、旧后端无原因通用回退、写盘异常或未知缺失禁止操作、自然完成后重载/倒计时取消、新任务及重启不继承、远程/旧接口/单书锁。原看板、底端切换28次零跳动、目录及操作日志4项联合隔离回归通过（77.417秒，首25章68.8ms，六书包含错误重试1061.2ms，慢覆盖10秒不阻塞目录）。所有关机变更请求仅命中模拟数据，未执行真实系统关机或正式合成操作。
- **一次看一个问题**：性能诊断的六个页签共享现有快照，点击或方向键切换都不发请求；收起整个诊断或页面不可见时继续沿用原有性能请求门控（4 秒定时检查）。编辑优化开关仍由原服务权限控制；质检清单维持原来的窗口与操作规则。鼠标悬停整行高亮并显示列名与值，数字/表头右对齐；窄屏每张长表可独立横向滚动，首列固定。
- **标签稳定浏览（2026-12-25，现行）**：原来各页签按内容自然增高，切换长、短页签会改变整页高度，浏览器在页面底端被迫重新定位。现在诊断六项统一高度：桌面 `clamp(168px,100svh - 320px,620px)`（6等宽标签），窄屏 ≤680px 为 `clamp(168px,100svh - 360px,550px)`（3列两行，均兼容 `vh`）；预算包含顶部粘性复制工具栏及页底安全空间，避免标签被挡。面板本身上下滚动，长表格仍在各自容器内横向滚动、首列固定，稳定滚动条槽位。首次进入页签从顶部开始；切出记录该页签的 `scrollTop`，再返回恢复其位置（内容变短时由浏览器按可滚范围限制）。同页重复点击不重置位置，方向键/Home/End 使用 `preventScroll`，不会主动调用整页滚动；快照不重建面板或请求新接口。实现 [batch-progress.css L64–80](../synthesis/web/batch-progress.css#L64)、[移动版 L127–132](../synthesis/web/batch-progress.css#L127)、[batch-progress.js L8 activate](../synthesis/web/batch-progress.js#L8)，[batch-optimization.js L75 hide / L94 position / L117 show](../synthesis/web/batch-optimization.js#L75) 随可见滚动边界定位浮层，滚出锚点时关闭，Escape 明确关闭后不会因指针未移动而立即重新打开。
- **质检清单归组（2026-12-25）**：上方慢速合格候选/尾部择优与质检不合格清单是同一个 `#qcReviewCard` 外框内的先后两块，而非“质量与复用”指标页签的一部分。后端缺少慢速统计时只隐藏 `#softRetryPanel` 指标区，历史清单仍可展开。原有失败清单每窗最多 100 条（低于500条显示上限）、跨窗选中最多200条，保留高度限额与分页/滑条、试听、标合格以及原有重试、删除、预约再生授权路径。分书进度保留在共享卡片下方；“质量与复用”页签只展示指标并提示上方清单。定位 [batch.html L346 qcReviewCard](../synthesis/web/batch.html#L346)、[renderSoftRetry L2788](../synthesis/web/batch.html#L2788)、[batch-progress.css L239](../synthesis/web/batch-progress.css#L239)。
- **质检试听按实际分句片段（2026-12-25，现行）**：`qualityPartPresentation` 仅依据服务端实际配置与句片 key 唯一核实的 `part_text_verified=true`、`part_text`、零基 `part_index`、正数 `part_count`、`preview_scope` 决定显示，不从章节序号、音频时长或全文字符串猜测。`part_count>1` 且有效片段索引 + `preview_scope=part` 时，主文本显示实际问题片段、标题标注“片段 1/2”等，完整原句独立可展开；试听按钮与播放器说明音频仅覆盖该片段。已验证单片 `part_count=1`、索引0、`preview_scope=sentence` 维持原句和普通试听按钮，播放器说明已核实整句；缺字段、未知或不一致证据一律标“范围未知”，全文仅为原文上下文，不能声称整句试听。审批只确认本条记录的现有音频，重试/删除整句/引用/再生仍用原身份和值守权限，未改删除目标。入口 [batch.html L2530 qualityPartPresentation](../synthesis/web/batch.html#L2530)、[L2548 renderQualityPreviewInfo](../synthesis/web/batch.html#L2548)、[L2560 renderFailureRecordsVisual](../synthesis/web/batch.html#L2560)；后端 [quality_issues.py L138 _verified_part](../synthesis/src/novel_tts/services/quality_issues.py#L138)、L156 _display_part、L189 _display_hard、L202 display_approved_part、L362 _hard_pending、L380 _slow_pending、L408 list_issues 与 [quality_regen.py L31 page](../synthesis/src/novel_tts/services/quality_regen.py#L31)。实际只读核对：第77章第224句为片段1/2，当前音频约4.56秒仅覆盖11字片段，另一片段尚无音频；第90章第14句为单片。后端20项隔离回归全过，57条列表冷0.146s/热0.054s；浏览器独立快照验证多片段主文/原句展开、单片整句、旧字段与未知现有音频的明确范围、原音试听/人工认可/再生/选择不回归。不作整句重新合成，未改变实际用户数据。
- **浏览器验收（2026-12-25）**：Win Chromium 从临时目录和随机端口的真实 `/tts/batch` 路由读取同一前端、API 为独立模拟快照。修改前在 1280×960/390×844 的页面最底，从 CPU / I/O 切至吞吐速度，窗口纵向位移分别为 -2605px / -4093px；修改后 1280×960、1366×680、390×844、360×640 四视口合计28次依次切换的 `window.scrollY`、文档高度、标签顶部及面板高度变化均为 **0px**。实测鼠标滚轮只滚面板、切回恢复内滚位置、方向键切换、窄屏表格横滚与首列固定、4秒性能更新期间不跳动；550条模拟质检记录逐窗仅渲染100条，后一窗从第101条开始，旧版无指标仍可查看历史。检查桌面/窄屏与归组合并截图；完整既有浏览器回归验证选择复制、优化问号真实悬停/Enter/Escape 及独立面板内裁剪锚点后关闭、原质检试听操作。本轮20项JS、两项真实Chromium和一项句级窗口回归全过（Python三项合计59.057秒，2026-12-25含新权限锁/片段试听场景）。验证入口 [tests/test_batch_diagnostic_scroll.py](../tests/test_batch_diagnostic_scroll.py) `BatchDiagnosticScrollTest.test_browser`。正式8111只读 GET 新 HTML、CSS、导航 JS、优化说明 JS 四文件均 200、`no-store`、与磁盘字节一致，纯前端改版刷新即生效；未中断正式任务或修改数据，不是 GPU 性能试验。
- **实现定位（2026-12-24）**：[总览与页签 HTML](../synthesis/web/batch.html#L297)，同文件 `renderJob`（约 L2123）、`diagnosticRow`（约 L2788）、`refreshDiagnostics`（约 L3024）；[局部样式](../synthesis/web/batch-progress.css)、[activate 与键盘导航](../synthesis/web/batch-progress.js#L5)。`novel_tts/api/app.py:tts_batch_page` 每次返回静态文件，无需重启模型或工作线程。
- **队列不能混为一谈**：CPU / I/O 页签先显示整块写入队列；独立的句级压缩/SQL 有界流程分别报告保留片段、编码提交任务、原 PCM 三项当前用量 / 容量与百分比。服务端 `engines/performance.py:checkpoint_queue_state` 明确包含已经完成却尚未被上游回收的 future；因此句级保留量满了不代表 SQL 积压。另显示逻辑产出减持久提交的片数、已提交减回收的片数；累计产出、提交、峰值、等待时间放在历史明细中。
- **压力显示分支**：当前已知项 ≥75%（接近）或 ≥95%（高水位）为橙，并逐项列出真正触发的分子分母；新版服务当前生产者阶段为 `checkpoint_wait`（容量准入）且持续 ≥4 秒才显示红色实际背压提示（不代表写入失败）。超预算单资产受控例外及真实提交异常仍单独警示。停止任务、历史峰值、历史累计等待不触发当前红色背压。无容量数据不显示伪百分比；没有活跃任务时明确标为上次观测。回归中复现整块 0/32、句级 64/64、任务 62/64、PCM 9.56/32 MiB，显示两项橙而不是整块告警。只调整展示，未修改队列容量、worker、GPU 或持久化逻辑。
- **批处理和内存预算观测**：同一页面的「最近窗口 · 容量背压」直接使用 `pipeline.checkpoint.window_wait_ms / window_wait_ratio`，窗口最长 10 秒、包含当前未结束的 `checkpoint_wait` 容量等待、排除正常冲刷/收尾；`window_wait_complete=false` 或无有效窗口显示 —，旧服务没有字段则明确说明，任务结束后展示最后窗口。该实时占比不从累计等待反推。另展示还在拼批的 leader 数 / 单次批上限（与逻辑在途量重叠）、系统最近采样可用 RAM（MiB 转 GiB）、启动配置 PCM 硬限额与当前有效准入限额。RAM 保护收紧时标橙，已经接纳的缓存可能暂时超出收紧后的准入限额，显示待排空而非写入错误；没有 RAM 样本不伪造数值。
- **批阶段子集**：阶段表把 `checkpoint_enqueue_wait`（新版仅容量准入）与 `checkpoint_drain_wait`（正常冲刷/收尾）分列，历史明细分别显示 `capacity_wait_ms`、`drain_wait_ms`。旧 `producer_wait_ms` 合计仅供参考。当前 `checkpoint_drain` 不当作容量背压；旧后端混合等待即使长时间也只提示旧口径，不判红。阶段表还加入 `checkpoint_codec_batch_encode`、`checkpoint_codec_batch_verify`、`checkpoint_tx_batch` 的实际成功批调用次数、累计墙时、覆盖条目与条目/调用均值，以及 `checkpoint_codec_batch_fallback`、`checkpoint_tx_batch_fallback` 的批失败回退事件；这些子集墙时不可再次叠加总耗时。不单独统计子集字节、不将批调用换算成句数。兼容旧服务字段缺失，未观测值显示 —。前端仅消化原性能快照，无额外 API 调用。
- **128 句窗口交接诊断**：性能判断区、GPU 硬件区、CPU/I/O 当前阶段使用服务端 `pipeline.phases.producer.phase`；`engine_infer` 为整次引擎返回窗口（含预填充、生成、解码、D2H 和隔离），`quality_delivery` 是引擎返回后的 CPU 质检与结果/回调交接，容量等待、冲刷即时覆盖。旧 `engine_qc` 明确为混合阶段，不据此推断 GPU 或质检瓶颈。CPU/I/O 的近期表读取 `pipeline.window_stages`（限事件数的窗口，非固定 10s），任务累计取 `pipeline.stages`；分别列引擎窗口、质检/交接、实际 PCM 和语速质检子集、最终重试结果交接的调用数、条目和墙时，近期还显示墙时/次。引擎条目含可归属失败；质检条目是实际 PCM 输入，交接总墙时可能嵌套质检/提交等待，不能将行直接求和。独立 GPU 采样时间和生产者阶段不强行配对；无近期样本不使用累积值替代。仍使用原 4 秒性能轮询。
- **共享语料轻量摘要**：批量页只调用 `GET /api/v1/reader/pool/stats/summary`，稳态 30 秒取一次缓存样本；首次采样/刷新中或陈旧时利用已有 4 秒性能轮询（没有新轮询定时器），刷新失败至少退避 10 秒，旧服务不支持接口时至少退避 60 秒。单页同时只允许一个请求；超时会中止该请求，失败保留上次有时间戳的成功样本并明确陈旧状态。状态用服务端 `sampled_at`、`age_sec`、`stale`、`refreshing`、`refresh_failed`，尚无可用样本不伪造 0；只显示实际摘要字段（资产/引用/包、压缩 BLOB、SQLite+WAL 文件空间、持久断点），不自动请求精确去重节省、独占空间或回收等全量审计。管理页显式精确查询保持原入口。
- **异步质检的两个所有者与三个等待**：CPU/I/O 增加 `pipeline.qc`，当前 `phases.producer` 和 `phases.qc` 分开；QC 线程局部 `checkpoint_wait` 单独提示，不等同主 GPU 阻塞。主生产者 `qc_dispatch` 冻结快照交接，`qc_capacity_wait` 是实际原始窗口/内存准入阻塞，`qc_drain` 为正常排空，`qc_slow_wait` 为候选择优屏障，次数和累计墙时独立。运行态显示保留窗口/条目、在处理线程、冻结PCM加慢速候选对有效准入上限、系统 RAM，以及引擎窗口与 QC 活跃窗口时间交集（含当前活跃区间；不是 GPU 内核占用），无后端字段明确不可用。明细展示未释放返回 PCM、实际保留 PCM（含编码队列）、保守未来输出预留和各自独立峰值，汇总/预留不可再加，也非进程总内存。生成/接纳/完整交付单位为实际结果行（含可归属异常，非别名逻辑句），另列失败窗/涉及行、未交付行、同步保护回退窗和已完成窗口入队到交付的累计/均值/最长延迟（不同窗可交叠）。这些指标全部使用原低频性能快照，不增加请求。
- **慢速候选尾部择优：区分持久覆盖、任务完成与最终失败**：[batch.html](../synthesis/web/batch.html) 的 `softRetryPresentation/renderSoftRetry` 读取 batch 顶层 `retry_soft_pending`（本任务已识别尚未定稿的持久候选位置数）、`retry_soft_attempted`（实际尾部尝试涉及的出现位置 × 种子次数，含别名）、`retry_soft_finalized`（本任务已定稿出现位置数，含保留原候选及替换）。仍以 `retry_pending/retry_attempted` 单独显示硬失败重试；已通过基本质检但语速偏慢的候选不等同最终失败，主进度 `task_chars_done/task_sentences_done` 只计已定稿，待择优候选留在持久断点，非可播放完成。任务结束或停止时保留末次观测，旧后端缺字段不伪造 0。CPU/I/O 的 `softTailStageRows` 显示 `soft_resume_pending`、`soft_candidate_commit`、`soft_tail_finalized`、`soft_tail_replaced` 逻辑出现位置计数（事件本身未单独计时），`soft_tail_attempt` 是实际引擎返回行（去重 leader，含可归属异常）与引擎墙时子集，不能再计入总耗时；条目不等同位置级重试次数。质量/复用共享池摘要单列全库 `pending_soft_refs`（已有持久片段引用子集，跨任务），不据此替代当前任务待择优数量。第4节 `chapterBadge/chapterPendingSummary` 对同一正文、音色、配置的 `checkpoint_soft_parts/checkpoint_soft_chars` 单列“已持久 · 待尾部择优”，覆盖率含其字数分摊但即使100%仍需择优后才能发布；没有软候选且覆盖齐全才显示“待组装发布”，只有 `ready` 才显示“跳过合成”。待补齐缺失字数不重复计算已持久候选。缺失数据与其他配置不视为零，本次 UI 仍沿用原 job/章节/性能/共享池请求频率及框选视觉锁。
- **验收**：Windows Chromium 真浏览器从隔离的真实 `/tts/batch` 路由打开页面，以模拟 API 快照覆盖空闲、合成中、终态质检失败；1280×960 与 390×844 下验证四位小数 RTF、六页签、键盘切换、表格隔行底色、整行悬停、表头/数字对齐及窄屏局部滚动。可运行 `python -m unittest tests.test_batch_progress_layout` 复核（需要 Chromium 和可选 TTS 环境）。正式 8111 只读 GET 核对页面、CSS、JS 均为 200、`no-store` 且与磁盘逐字节一致。该测试验证展示与交互，不是新的一轮 GPU 性能测试。

- **新增 UI 验收**：12 个 JS 回归和 4 个 Python 回归（含真实 Chromium /tts/batch 路由）全部通过。使用隔离模拟快照验证共享池首次无样本、有效缓存、旧服务 404、单页并发去重/失败退避与无全量查询回退；异步 QC 场景分别验证 2 窗保留、独立线程与主生产者阶段、PCM 实际/预留所有权、真实交叠、三类等待及旧服务缺字段。浏览器还验证无横向溢出及日期/状态/表格交互，不代表 GPU 性能压测。

- **优化开关对照台账**：[batch-optimization-evidence.js](../synthesis/web/batch-optimization-evidence.js) 为本轮静态可复查 A/B 记录，每项区分作用阶段与完整任务；时间差 = 关闭秒数 − 开启秒数，完整任务比例以关闭时完整任务墙时为分母。实测、抽样外推估算、带假设的条件上界与缺独立对照（—）分别展示；无收益证据不按开关命中率反推。停用时显示「开启时预期节省」，不是当前收益；不同项目交叠不可相加。真实测定详见末尾对应 A/B 专节，单轮差值和首尾基线波动不能当可保证的稳态加速。[batch-optimization.js](../synthesis/web/batch-optimization.js) 的 `comparison` 只消费静态证据，问号提供机制、触发、边界/回退、关闭/开启时间、样本与代码定位，悬停、键盘焦点/Enter/Escape、触屏点击均可打开（浮层限定视窗）。原服务开关 POST 与本机权限不变；过时 GET 不覆盖已确认的新状态，失败还原，只读/未知状态不能被其它开关写入后误启用。
- **优化开关的只读状态（2026-12-25，现行）**：启动入口先锁开关再请求创建任务 → 活跃任务（含另一个客户端任务）依据已知 `jobs/active` 或服务端许可保持只读 → 请求停止立即锁住 → 即使任务页面已显示停止/结束，也需新的 `GET /api/v1/system/performance` 证实 `editable=true` 且页面任务状态为空闲，才解锁有真实布尔配置的开关。初始加载/读取失败/未知状态按只读处理；旧API许可字段缺失不放开，旧API虽 editable=true 但仍报告流水线活跃/引擎租约也保守锁定。`editable_reason` 用作明确服务端禁改提示。保存期间所有开关与本页开始按钮有互斥保护；快照按 `flagRevision`、`flagReadSeq` 和本地任务生命周期作废陈旧响应，单次POST后成功/409/其它拒绝均重新GET权威配置，失败恢复最后已确认值，不主动清空统计或假报保存成功；仅安全控制的disabled状态即时更新，既有复制保护、样式、效果台账、问号说明仍可用。定时性能查询仍4秒，只有状态迁移/明确保存动作追加一次确认，不做逐帧查询。实现 [batch.html L632 flagAccess](../synthesis/web/batch.html#L632)、[L3460 flagLockPresentation](../synthesis/web/batch.html#L3460)、[L3470 renderFlagControls](../synthesis/web/batch.html#L3470)、[L3508 observedActiveJobs](../synthesis/web/batch.html#L3508)、[L3540 applyFlagSnapshot](../synthesis/web/batch.html#L3540)、[L4341 readPerformanceOnce](../synthesis/web/batch.html#L4341)、[L3145 startJob](../synthesis/web/batch.html#L3145) / [L3213 stopJob](../synthesis/web/batch.html#L3213)，服务端原子护栏详见本专题“服务优化开关：仅空闲可修改”一节。真实 Chromium 隔离入口验证延迟初始状态、快速两次操作只提交1次、409拒绝回读且性能统计未清、启动前旧GET晚到仍只读、运行/请求停止/实际收尾均禁用、空闲确认后恢复、旧字段缺失与旧服务活跃时只读、问号可点击；未触碰生产任务。
- **不打断文本复制**：[batch-stable-dom.js](../synthesis/web/batch-stable-dom.js) 的 `setText` 在文本有实际变化时改既有 Text 节点；`tableRows`/`patchKeyed` 按阶段、图档、书、章节、失败记录 ID 更新而不重建整个表/卡，未变化的行、复选框、展开详情与焦点保持。轮询若碰到选区里的文字，缓存该叶节点最新值，选区结束再补更；选区横跨待增删/重排行时仅暂延该容器的结构调整，未选项继续刷新。滚动切换失败窗口在复制期间不自行触发；过期行按钮不可操作。显存提示、章节提示、日志和诊断 chips 同样使用差量更新。明确点击滤镜/换页等操作仍允许切换内容；此改动不改变服务端任务。
- **第 4 节目录与本地已有数据分离（2026-12-25）**：先读实际内容ID的 `GET /api/v1/reader/books/<id>/chapters` 纯元数据目录，旧后端404/405或不提供目录字段时回退 `/status?include_checkpoints=false`，仅采用章序、标题、字/句数和MD5；不把该回退的发布数据当作全部本地语料。最多3个轻目录请求并发，各本一返回即渲染（不等其他书、更不等覆盖查询）。完成预选目录才允许启动，固定正文和MD5的目录缓存最多24项；默认全选，同时保留任务续跑的明确章选择、全选/取消全选对稍后加载目录的意图。切换音色/语料配置不重读目录，不清章勾选；未登记规范书仍走实际正文登记。目录10秒请求超时或错误有“重试目录”，不混入覆盖失败。

  | 覆盖/选择分支 | 页面结果与调度 |
  |---|---|
  | 已有目录，覆盖冷缓存未返回 | 章列表、字数和选择即时可操作；显示“已有语料加载中…”和待完成量未知，不能虚报0%；已完成所有选择目录即可开始合成，不等覆盖。 |
  | 当前正文/音色/生成类型的覆盖请求 | 原 `/status?voice=<variant>&include_checkpoints=true&profile=<配置>` 全量精确口径；每页全局最多1个重查询，当前合成书、视口可见/已选/展开书优先。同书同配置请求合并；正常每本自上次完成后至少10秒，异常30秒退避且允许主动“重试覆盖”。后台逐书更新，任务进度1.5秒轮询不 await 覆盖；不可见页面不启动新的覆盖。 |
  | 同范围更新中、覆盖请求失败 | 先前已核实的同范围真实值保留并标“更新中”/“上次核对”；无上一样本显示未知/失败，目录和选择仍可用。60秒异常超时后再准入重查询至少15秒。 |
  | 移除书本/正文版本改变/切换音色 | 取消轻目录请求或核对身份；活跃的重查询不因切换而并行启动另一重查询，等待返回后丢弃过期范围，排队新范围；校验 book_id/MD5、每章索引与字句数、覆盖 variant/profile，结果只更新当前行的语料字段，旧目录字段优先但不会把历史覆盖覆写新覆盖。 |
  | 已核实完整块、持久句级片段或候选 | 原有 `coverage_chars/sentences`、`checkpoint_*`、`ready` 语义均保留；已有100%持久但未发布标“待组装发布”或“待尾部择优”，仅ready标跳过合成；旧/不匹配覆盖不假冒全量。 |

  实现 [batch.html L1268 applyDirectoryRows](../synthesis/web/batch.html#L1268)、[L1279 applyStatusRows](../synthesis/web/batch.html#L1279)、[L1330 chapterBadge](../synthesis/web/batch.html#L1330)、[L1354 chapterPendingSummary](../synthesis/web/batch.html#L1354)、[L1631 readChapterDirectory](../synthesis/web/batch.html#L1631)、[L1644 pumpDirectories](../synthesis/web/batch.html#L1644)、[L1707 queueCoverage](../synthesis/web/batch.html#L1707)、[L1726 pumpCoverage](../synthesis/web/batch.html#L1726)、[L1766 refreshAllStatus](../synthesis/web/batch.html#L1766)，[reader.py L606 book_chapter_catalog](../synthesis/src/novel_tts/api/reader.py#L606) / [library.py L6229 chapter_catalog](../synthesis/src/novel_tts/services/library.py#L6229) 不进行变体/音频/覆盖审计，真实后端隔离CPU HTTP测试18项通过，3本3000章9万句冷目录并发约79–82ms。后端详见本专题“章节目录先显示，语料状态独立加载”一节。正式运行中仅只读测一次旧后端无断点目录状态，25章11.8KB约3ms（缓存已热，不请求完整覆盖）；未干预真实GPU。真实 Chromium [test_batch_chapter_directory.py](../tests/test_batch_chapter_directory.py)：6本目录、首本25章在68.9ms显示，全6本含一次目录失败与重试在1054.2ms完成，故意10秒覆盖仍未结束；实际目录并发峰3、重覆盖峰1。切音色旧结果丢弃、选择DOM保留、覆盖失败重试、同正文目录缓存与旧接口回退通过；原全套浏览器覆盖实时14.6%→20%更新及旧六页签稳定均通过。测时为隔离模拟数据与旧轻接口只读实测，不冒充正式冷覆盖性能。
- **本轮 UI 验收**：15 个 JS 回归、4 个 Python 回归（含真实 Chromium 路由）全部通过。使用隔离快照模拟章节 14.6% → 20% 并核对同一个章 badge 节点、100% 未发布待组装；真实浏览器跨两行选择，后台轮询未选值更新而选区与 Text 节点保留；Ctrl+C 事件在隔离页面截获，文本逐字一致（未写系统剪贴板），取消选择后补最新值；真实增删重排行保持其余节点。另验收开关成功/拒绝回退、九条证据台账、桌面 hover / 键盘 Enter/Escape、390px 移动点按浮层边界；未用于 GPU 性能压测。


- **新版整区复制保护（替代原仅保护选中叶节点的策略）**：鼠标在第5节普通文字处按下即抓住展示保护，而不等已有非折叠 Selection。因为同一页上方状态/章列表、阶段警示换行、卡片高度及表格列宽的变化会使尚在拖动的选区位置偏移，即使选中文字的 Text 节点未重建。保护期间第5节及会改变其纵向位置的上游视觉刷新一并冻结；任务与性能 API 原频率继续采样，每种渲染通道只保留最后一次数据。按键/鼠标释放后若选区仍存在则继续冻结，复制不破坏选区；选区清除/移出、正常鼠标释放、pointercancel、丢失捕获或窗口失焦会按实际状态释放。顶部「暂停看板刷新」可手动冻结；「恢复看板刷新」或 Escape 清除锁并一次应用最新快照。明确点击操作按钮（含停止）先恢复最新状态再执行，不冻结业务动作；普通页签/说明仍可在手动模式查看。实现 `batch-stable-dom.js:visualCommit/locked/selectedIn` 与 `batch.html:renderDiagnosticsSnapshot` 等；本机选择/复制锁仅影响展示，不停止合成、不断后台采样、不新增轮询。
- **最近批次的三种计数**：吞吐速度页分别显示 `count`（最近一次引擎调用的真实逻辑条目数，包含连续补位前后接入的语料）、`batch`（最近一次调用实际 Graph 物理槽位，非 Graph 时应为 —）和 `batch_size`（服务配置物理 Batch）。例如 B32 默认4包窗口可返回128条，但物理槽仍32；5/32表示真实输入5条、固定图形状32槽（不足批/尾窗/分配置/复用后等），不表示每帧恰好5个活跃槽。真正逐步占用以 Graph 有效槽统计判断。代码 `engines/qwen3tts.py:run/measured`、`engines/performance.py:record/snapshot`、`api/system.py:performance`、`batch.html:describeBatchShape`。
- **复制保护实测**：真实 Chromium 隔离 /tts/batch 路由，鼠标按下后尚未形成选区，经过一次真实性能轮询：所有测量区域几何及未选文字不动、接口仍实际返回；随后连续鼠标移动形成跨行选区，鼠标释放后再跨轮询、真实 Ctrl+C 事件拦截文本逐字一致。取消选区一次补最新两轮数据，手动模式跨页签不刷新，恢复应用最后值；模拟 pointercancel 后无残留锁。另核对128逻辑/32实际槽及尾窗5逻辑/32槽的分别显示。原 keyed 行和节点复用仍保留；测试使用临时模拟快照，不写系统剪贴板。


- **引擎内部细粒度定位（2026-12-25，实时已闭合阶段）**：性能快照 `pipeline.engine_detail`（`source=host_exclusive_wall`）只记录正式任务开启统计后真实互斥宿主阶段。顶部显示当前未闭合阶段/停留时间、观测调用 ID/输入数/耗时；新版引擎在长运行调用中即可反馈已闭合阶段和实际完成的解码交付，不用等待整个引擎调用返回。阶段表的本窗与任务累计是两个口径，不相加。

  | 快照条件 | 阶段表本窗列 / 返回与解码列表 |
  |---|---|
  | `current.stages` 存在（可为空） | 只用正在运行调用的已闭合区间，缺值显式 —，空不回填上一次；`current.phase_ms` 只展示当前停留；累计直接用后端 `totals`（已含当前已闭合区间） |
  | 无 current、有 `unreturned.stages` | 未返回冻结观测，保留已闭合子阶段，不计已结束调用 |
  | 旧后端没有实时 map | 最近已真实返回的 `last.stages` 和旧版 `totals`；未返回首窗则明确旧数据不足 |
  | `recent/completed` | 只计正常/异常真实结束调用，最近8个；运行/冻结不列为返回 |
  | `codec_recent/codec_completed/codec_last/codec_totals` | 单独展示最近8次实际已完成解码交付，累计事件数、对应调用ID及相对该调用开始的时点、组数/条目/最大批、有效/补齐帧、padding、D2H次数与字节、宿主墙时、CUDA Event实际样本数/预期数；最新事件与任务汇总分别显示。最大批和帧预算取已观测最大值，其余计数、字节、计时累计；旧版无交付字段，仅保留最近调用的解码统计，不将调用次数当作交付次数。 |

  实现 [batch.html L4030 engineDetailPresentation](../synthesis/web/batch.html#L4030)、[L4114 renderEngineDetail](../synthesis/web/batch.html#L4114)、[L476 已完成解码交付表](../synthesis/web/batch.html#L476)，服务端 `engines/engine_observation.py:snapshot/profile/stage/codec`、`engines/performance.py:_pipeline_snapshot_locked`。宿主阶段次数不是GPU kernel数；阶段墙时含先前提交/GPU等待，不能与CUDA Event耗时或其它重叠流水线指标相加；两窗口间隔不等于GPU实际闲置。原4秒快照频率不变，无新增轮询。实际 Chromium 模拟首个512条调用运行中保持真实返回0次，解码交付3→10次、最近8个事件为#3–#10、自回归已闭合阶段本窗及任务累计同为3→10次、600→2000ms，证明前端未对累计双计、未虚报返回；行 DOM 节点复用且实时更新外页/内窗位置不变。Node 回归 [tests/test_batch_dashboard.js](../tests/test_batch_dashboard.js) 另覆盖空 current map、旧版、未返回冻结和计数口径。实际后端事件测试见本专题后续对应节；浏览器为隔离快照，不将其当真机 GPU 性能结果。
- **细粒度新UI验收**：16 JS 回归 + 4 Python 回归（含真实 Chromium /tts/batch）通过。隔离样本演示当前 Codec 解码415ms、最近/累计表、43ms前序间隔、分组直方图、CUDA Event 2/5=40%覆盖、无数据/旧服务不填0；复制保护仍跨真实轮询保持几何和文本，并验证操作按钮点击前恢复最新状态（隔离页拦截模拟停止，不触动生产）。此处仅验证展示与交互，真机阶段采样证据另见后端专项。


## 6. 已实现功能与实测证据索引

以下仅选关键结果，完整条件、全部数字及实验限制在附录原编号。冷启动、直接引擎、正式任务端到端、历史A/B不可混比。

| 验收点 | 状态及直接证据 | 详细附录 |
|---|---|---|
| 规范SQL书籍ID/派生缓存 | 实际CPU/ASGI 8项通过：五项校验、旧ID与v2隔离、同几何规则版本/max变更改ID、标题SHA变更保留音频及钉住任务、无永久TXT、QC SQL CAS重试、旧源变更不purge；历史/版本同句共享池及occurrence既有回归4项通过 | [tests/test_tts_canonical_snapshot.py](../tests/test_tts_canonical_snapshot.py)；本节为身份正确性测试，未重新做GPU基准 |
| 分句与异常拒收 | v5、合法≤160、后端权威；分句统计与字符无损应持续回归 | A.1、A.8 |
| B32显存保护 | 实测短64/中32/长32共128/128 QC通过；最低free5,916MiB以上。持续B16/24/32/40/48共3,240句零QC，B48仅较B32快约9–11%且余量下降，默认32不变 | A.7、A.11 |
| 长短混合连续补位 | 65/96/128条合法混长全通过；同96热态OFF→ON为76.84→56.38s、有效帧/s 324.73→446.91、效率46.31%→70.81% | A.12 |
| EOS检查/Codec预算 | 2/4/8帧间隔真实greedy编码一致的专门短样本测试；2无速度优势、8增等待，因此默认4。codec320 vs480/640收益不足且高预算显存/波形差，保留320 | A.8续测 |
| Codec 按帧重排 | 现行/已测：主界面隐藏、后端实验flag保留，默认OFF；已有时长分桶的实际顺序对齐帧仅−0.25%、解码wall +0.09%（无显著收益），无排序输入decoder约−4.4%但波形并非逐位相同 | A.17 |
| 共享池、四变体与旧语料 | 真实旧库调查、迁移试算无净节省；用户【当时明确授权】删除旧音频后重新入池，旧迁移方案未上线；非后续自动清理许可 | A.9 |
| 直接Opus pending/背压 | 128短句全通过30.260s、96混句全通过126.396s，跨书11句2.426s/10旧资产复用；2个worker足够，真实partial为SQL pending，无raw.part | A.14 |
| metadata-only组装 | 同短128任务30.260→27.164s（−10.2%），组装4,893→32ms，128句/454.64秒、编码字节/引用/时间轴相同；非独立再编码文件逐字节相同的承诺 | A.15 |
| 整窗实时 | 160字首句+31混长冷窗32/32，物理B32单次，32.627s complete/32.626s首WAV、模型28.354s、有效帧44.11%、636.88s有效音频。新dispatcher同32缓存0.160s complete、首WAV0.107s、零GPU调用且WAV哈希、资产/ref/压缩字节相同；取消200。15%保留安全 | A.16 |
| 质检、停止、失败重试与版本同步 | 精准part重试、未完成块不发布、已有SQL pending保留；正文删除二次确认及本机引用同步、安全边界需回归 | A.13–16 |

## 7. 未来展望、验证和安全门槛

以下是待解决或未验证的方向，不是已完成功能：

| 优先 | 待解决 | 实施前必须取得的证据 |
|---|---|---|
| P0 | 长greedy无EOS根因、Graph/官方 suppress_tokens 与 min_new_tokens 等采样语义差异；Base/ICL连续补位 | 同一次padded prompt逐槽独立对照首帧logits/hidden、次帧KV/RoPE/mask、中段序列、末帧真实EOS及16码本。既有B8 19/19首两帧相同但双路径皆到1024无EOS，**完整确定性未通过**；独立普通官方对照，异常必须拒绝 |
| P0 | 任意成功语料 occurrence 单句替换，而非仅失败part精准重试或L1缓存更新 | 目标位置、章版本、原资产及其他引用隔离，候选QC后原子发布新generation、重算后续时轴，失败回滚 |
| P1 | 有界队列扩大到整个长任务的滚动 lookahead、异步提前Tokenize/Prefill | 保持当前一包scratch与15%预算；长任务跨书/章/窗口确切顺序、无无限hidden/PCM驻留、停止/QC回归；真正异步开销与GPU竞争A/B |
| P1 | 四变体/seed分桶下的真实吞吐改善 | 不为满批破坏独立seed/语义；优先有界兼容队列，真实业务同句/混长同库对照（A.14混96复用后仅82新句，补位0；不是A.12引擎96对照） |
| P2 | 每句独立无状态随机数（稳定ID+seed+帧+码本）、动态物理Batch按KV档、EOS间隔曲线 | 保证调度独立随机语义、贪心对照；固定B32默认不随意变，候选需覆盖物理图形状/内存/WDDM峰/QC/真实端到端，2/4/8间隔已有依据而非盲优化；逐位浮点一致不能只靠独立随机状态保证 |
| P2 | Talker/SubTalker整合、多帧Graph、算子融合与权重量化 | 先固定样本获得真实GPU事件毫秒和离线硬件计数；量化需独立声音质量/码本/EOS回归，不破坏缓存身份 |
| P3 | codec torch.compile/Graph、动态批解码、流水线重叠及更准长度预测 | 对同码本记录padding、GPU/CPU传输、实际GPUEvent、分桶峰值与质检；现320帧默认实测安全。异步可能争抢GPU，不预设一定更快；预测器是调度辅助而非硬安全决策 |
| P3 | Nsight 离线SM/Tensor/DRAM实际利用率、真实GB/s和吞吐曲线 | 现RTX5070Ti WDDM GPM计数不可用；选隔离稳定负载短时profile，不常驻生产；Busy、显存控制器忙碌率不是实际SM/Tensor利用率或带宽。实际GB/s来自硬件读写字节/耗时 |

**变更验收清单：** 按 AGENTS.md，仅在系统TEMP新目录（明确EBOOK_DATA_DIR）和独立端口测试；CPU自动测试用项目约定 unittest discover，GPU实测前需用户明确授权及确认真实任务空闲，结束恢复原B32/40,000/15%，确认health、Graph预热及无active job。分句必须覆盖OCR混引号/无标点/超长正常文本，输出数量、均长、P50/P95/P99、最大/超限；原句、变体、不同音色/QC异常不串。Graph 真实EOS、短档降级、末包ragged、不同seed、失败索引、VRAM安全和停止后续跑均应观察。存储故障注入覆盖 asset/pending→publish→manifest→release、GC并发、跨书复用与时轴整数点校验；旧库永不作为测试清理目标。实时整窗核验冷32一次真实批、持久命中0GPU、缓存波形/引用不变、跳章取消/失败终态。所有基准带实际配置、样本、分母和测量方式，禁止伪造尚未实测数据。

---

## 附录 A：历史记录与完整实验原始说明（原编号 1–16；新增实验 17）

**以下保留原文各阶段记录，编号只用于溯源。** 各阶段中的“当前”“本轮”“仍需”等是当时表述；后续实现可改变该状态。例如原第5节的24字限制已由第12节解除；第9节旧存储转换建议后经用户另行授权清理；第13节仍写raw .part的旧说明已由第14–15节取代；第16节首句优先试验取消后的最终策略为整窗。旧“共享池关闭可恢复新整块写法”也不再适用于现行批任务（当前拒绝创建旧raw .part）。本附录不是授权实际清理或回退生产的操作指令；现行规则以本文第1–7节及当前源码为准。

### 原始历史标题：TTS 性能优化：触发条件、判定与验证

2026-12-24。本文记录当前实现及实测边界，作为后续开发依据；不同显卡、模型、音色、语料和配置需要重新实测，不把估算当成实测。

### 1. 分句和书籍身份

- 后端 `synthesis/src/novel_tts/frontend/segment.py` 是分句的权威入口，默认硬上限 `DEFAULT_MAX_SEGMENT_CHARS = 160`。前端阅读器/合成页应走同一后端规则，不能独立决定另一套切分。显示、章节顺序、原文位置和时间轴必须保持对应。
- 句号、问号、感叹号、分号等主标点优先；引号内句末标点后紧跟闭引号时尽量在闭引号之后断开。长度超限时在合法的主、次标点（逗号、顿号、冒号等）附近寻找切点，再考虑其他自然边界；保护小数、缩写、文件名中的标点。引号、括号不匹配时容错，引号混用不允许导致整段直接返回。保护是软约束，160 是硬约束，找不到任何自然位置才强制截断；不得改写、漏掉或重复正文字符。
- 注册过的旧分句也必须验长：超限的历史输入或规范化后仍超限的引擎输入不能进入 GPU，错误需标明具体位置、实际长度和上限；不是删除小说正文。应重新分句/登记后重试，不能让 1800 字的遗留输入长时间堵塞 GPU。常规切分覆盖无标点和超长对话。
- book_md5 用于标识整书版本，不是每句话的音频缓存键。清洗/阅读/共享库应标注各自实际的 book_md5；短 MD5 显示仅为缩写。判断版本不同须确认比较的是同一规范化算法、同一正文范围和完整值，而不只是标题相同。重新编辑整书不应使所有未变语句录音失效。

### 2. 语料复用和单句替换

- 保留书籍、章节、原文位置及原有 part 指纹用于恢复和组装；另建实际朗读内容的语义指纹索引，用于同批和跨任务复用。指纹必须包含音色、模型和影响采样/发音的配置及有效输入等必要维度，不能仅以裸文本或整书 MD5 作为音频键。保留问号、感叹号和有效停顿符号；纯装饰符是否可去除必须以实际模型输入一致为前提，不随意统一原文或将不同语气视为同句。
- `NOVEL_TTS_SENTENCE_VARIANTS` 默认 4，范围 0–8，0 关闭语义复用。不同变体槽与基础种子区分；语义指纹按槽区分，同一槽优先查已通过质检的历史记录和本次重复项的 leader；共享生成结果并回填各原位置，不必为每个位置调用模型。数量是变体上限，不应将无需要求的种子全部生成一遍。已写入 partial 的变体计划保持兼容，避免恢复时错配。
- 已完成的历史/中间语料通过索引查询，只有未命中项进入合成排序；中断后已通过 QC 的片段仍可复用。整书修改后应按实际句子、音色、语气和配置匹配未变语料，即使 book_md5 改变。
- 单句重新合成以具体书、章和句子位置为目标；候选通过 QC 后才替换目标、重建/更新后续时间轴和相应索引，失败保留旧音频。必须避免覆盖共享语料使其他同句位置意外改变；此流程须持续通过回归测试保证位置隔离（不能仅以缓存键判断替换范围）。

### 3. Batch 与长度约束

默认物理 Batch 为 32；短尾和不足整批时逻辑条数可少于物理宽度，不意味着 Graph/KV 分配随之同比缩小。从 `synthesis/src/novel_tts/services/synth.py` 到引擎须区分三个不同的长度：

| 长度指标 | 作用 |
| --- | --- |
| 原文/模型输入字符数 | 单句安全硬限制 160；不能因提高批处理效率取消 |
| duration_score | 排序启发式；受标点、英文词、可读字符影响，不是精确秒数或硬限制 |
| max_new_tokens | 每句生成帧上限，当前 `max(96,min(1024,len(text)*16))`；防止异常续写，批内按照最大上限规划 |

默认不再按 1280 个 padded 字符缩减逻辑批，因为固定宽 CUDA Graph 的真实分配不因此下降。必要时可显式设置 `NOVEL_TTS_BATCH_MAX_PADDED_CHARS=1280` 恢复类似限制；正数限制逻辑条数×最长字符数，空值/0 不限制。实际 GPU 容量由 KV、捕获预算、临时分配和驱动剩余显存判定。

### 4. 显存硬保护和降级

- 每次合成及 Graph 申请前使用 CUDA driver 的 `mem_get_info()` 读取实时 free/total，不能只看 torch reserved 或共享 GPU 内存。默认要求保留总量的 15%，与 `NOVEL_TTS_VRAM_FLOOR_MB`（默认 512 MiB）取较大值并向上取整到 MiB。
- `NOVEL_TTS_VRAM_RESERVE_PERCENT=10` 可明确将比例调至 10%，默认仍为 15%；比例限定 5–50%，非法值恢复默认。预警还包括硬下限外的 256 MiB 余量。硬下限是准入/降级判据，不是对其他进程瞬时抢占或所有 CUDA 临时分配的形式保证。
- Graph 使用实际物理 Batch、prefill 宽度、生成上限、KV 层及 heads/head_dim/dtype、捕获和工作区所需字节判断。当前捕获额外预留 256 MiB 临时块；ready pool/独立 scratch prefill/storage 的预算也应计入，不能用文本字数等代替。预算不足跳过可选短档；必要 Graph 预算不足走小批普通路径或官方实现，不盲目扩大缓存、不无限重试或静默依靠共享内存继续。
- 官方动态 KV fallback 要按实时 free - reserve - 工作区（默认 1024 MiB）计算剩余字节，按每行最坏 KV 估计乘 1.35 安全系数决定可承载行数；不足 1 行应拒绝并明确报告，不能再次提交同样 OOM 的大批。回退事件必须记录，不能算作 Graph 成功。

### 5. 共享 KV 多档 Graph 与连续补位

容量档位 256 / 512 / 768 / 1024 共享主 KV Cache，而不是每档复制一份 Cache。准备完整容量 Graph 作为后备，只捕获当前请求实际可能用到且预算允许的子容量。实际可用档由已捕获 Graph 决定；位置是从零开始的物理 KV 写入索引（左 padding 有 mask），必须满足 max_pos < capacity。每轮使用所有活跃槽最大写位置选择最小可用安全档位，不依据已结束句或累计历史帧数永远保持长图。补位后重新设置对应槽的 KV 有效范围、mask、RoPE/位置、hidden、trailing state 和采样相关状态；其他活跃槽保持独立，再计算 max_pos 并允许降档。短图不得截断任何仍活跃槽的有效历史。

保守连续补位触发：
- Qwen3TTS manual Graph 路径，continuous 和 incremental_penalty 均启用；固定 Batch >1；当前队列至少两个整批，条数为物理宽度的整数倍；同一语义变体采样配置。
- max_new_tokens ≤384（当前长度公式对应不超过 24 字），且 prefill + 最大生成 token + 安全余量可落入稳定容量，驱动显存满足预算；其他情况走普通批处理，而非强行连续补位。
- `NOVEL_TTS_REFILL_QUEUE_BATCHES` 默认 4，范围 2–8；提交有限整批窗口，ready pool 只需一整批独立 scratch prefill，不为整本书预分配 GPU KV。EOS 或安全生成上限后保存当前句的完整编码、按槽独立重置并接入下一句；原文 ID 不随槽移动而改变，结果恢复原顺序。较长候选优先以减少最后一批长尾。
- 这不是已经验证的无限队列或 GPU 并行 prefill 流水线。必须先保证补位正确性，后续扩大窗口、提前 tokenize/prefill、降低 EOS 检测延迟均需要独立 benchmark。

P0 历史正确性实验：Batch 2、关闭随机采样、6 句，16 个码本及前两帧 logits 对照一致；steps 488→332，256/512 档降级得到验证。不能据此承诺随机采样下所有 Batch、所有音色逐样本 WAV 一致；应重点对比新句第一帧 logits（prefill/hidden）、第二帧（KV/RoPE/mask）、中段（位置递增/历史隔离）、尾段（EOS/长度上限）。

### 6. 音频解码、停止与质量保护

GPU 音频解码按帧预算分小批，`NOVEL_TTS_CODEC_MAX_FRAMES` 默认 320；判定为解码条数×批内最长帧数，不是每句最长字数。320 帧约 26 秒，用小批控制解码激活峰值而非一次大批填充。超出预算的单句单独处理；需要记录 GPU 解码批数、估算耗时与 padding，之后再评估分桶与传输优化。禁止将音频解码耗时全部归入 Talker 或 SubTalker。

停止应在安全批/窗口边界生效，已完成且通过 QC 的 PCM/索引须持久化；拒收异常超长输入和生成帧硬限制避免无限续写。QC 失败不入可复用索引，按受限种子重试，仍失败时保留日志与原始音频并报告真正的章节、句子位置、失败原因（例如 duration_too_long）及待处理状态。进度 99.5% 本身不代表某句实际合成成功；停止请求也不等同当前 CUDA kernel 已立即中断。

### 7. 本机实测（2026-12-24，固定 Batch32）

驱动总显存 16,303 MiB（torch 读取总量 16,275 MiB，此处测试保留底线 2,442 MiB）；本次共 128 句，零 QC 失败，无降级。数值来自本轮真实 GPU 检查，不是全书端到端性能保证。

| 样本 | 句数 | 字数 | 连续补位数 | 有效帧 | 驱动峰值使用 MiB | 最低 free MiB | GPU 解码批数 | RTF |
| --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | --- |
| 短 | 64 | 12–18 | 32 | 78.8% | 10,387 | 5,916 | 14 | 0.0525 含首启 / 0.0213 记录值 |
| 中 | 32 | 59–82 | 0 | 75.7% | 10,346 | 5,957 | 32 | 0.0237 |
| 长 | 32 | 129–137 | 0 | 92.5% | 10,189 | 6,114 | 32 | 0.0218 |

RTF = 耗时 / 音频时长，越低越好。不同阶段 RTF 计量口径可能不同，不宜直接比较含首次启动与已热身记录。有效帧按活跃槽实际帧相对其物理槽帧数计，不等同 GPU 利用率；无效帧=1−有效帧。Graph 短档帧占比也不是有效帧占比。需分别记录模型性能、GPU memory、质量异常、降级次数和解码批数，禁止只优化单一占比。

### 8. 后续工作与验证清单

仍需研发/实测而不能标记完成：无限队列调度、提前 tokenize/prefill 的异步流水线、进一步降低 EOS 同步延迟、无状态逐句随机采样（全局 seed + 稳定句 ID + 帧索引 + 码本索引）、Talker/SubTalker 合并 Graph、多帧 Graph、算子融合、权重量化、音频解码 torch.compile/CUDA Graph 与并行流水线。随机采样调度独立不代表浮点结果必然逐位一致。先确保 P0 无缓存污染，再测性能。

需要用 CUDA Events（或等价经过同步的独立计时）获取 Talker、SubTalker、codec 的实际绝对毫秒及 GPU 计算/显存带宽利用率。现有“估算”中的 SubTalker 整帧路径可能包含采样、Embedding 和帧组装，不能将百分比当作纯 Transformer 耗时。GPU→CPU 传输、padding、异步 overlap 和吞吐须分别量化；流水线可能争抢同一 GPU，应做 A/B 实测。

回归检查：前后端分句一致、160 硬限制、原文字符无损、正常与 OCR 引号、标点优先；记录修改前后分句数、均长、P50/P95/P99、最大长度、超限数；同句同配置只合成一次、跨书版本复用、语气差异不串用、单句替换隔离；不同 Batch 和档位输出编码对照、降级和 OOM 防护、停止后续跑、QC 日志位置准确、时间轴原顺序与持续一致。

 
#### 2026-12-24 续测：EOS、解码预算与页面指标

- 分句契约升级至 v5。句末标点与紧随闭引号视作一个自然停顿；若 160 字上限正好落在 ？！” 之间，优先退回此前逗号等自然切点，无法找到自然停顿才强切，保持原字符无损拼接。更新两个页面脚本缓存版本；版本号不参与原文 MD5。
- 连续补位仍在 GPU 每帧记录首次 EOS 真实结束帧，不用 CPU 每帧轮询。普通批次默认每 8 帧同步一次，至少 75% 槽位完成后改每 2 帧。补位通过 NOVEL_TTS_REFILL_EOS_INTERVAL=2/4/8 配置，默认 4，EOS 与过期状态合并传输。正常结束且已完成所有结尾记录时跳过冗余最终 D2H；异常退出才执行最终查收。
- EOS 真实测试：32 物理槽、64 个固定文本，关闭两级随机采样。剔除首次热身，4 帧两轮 25.35/25.07 秒、144 次检查、实际替换等待 10 帧（单次最大 3）；2 帧两轮 25.52/25.26 秒、288 次检查、等待 4 帧（最大 1）；8 帧一轮 24.99 秒、72 次检查、等待 30 帧（最大 7）。所有 64 条完整码本结果与同一对照完全一致；有效帧率均 84.08%。该贪心样本每轮均有 52 条质检失败（包括基线），只用于验证调度正确性，不能宣称生产语料质量。此前随机采样的 128 条全通过。2 帧没有速度收益，8 帧收益小且增加等待，默认仍 4 帧。EOS 同步墙钟包含已排队 GPU 运算，不等于 D2H 传输净耗时。
- 解码 A/B 真机：同一份 32 条混合长短（62–137 字，9521 帧）编码，不重新推理。320 帧预算 32 批 2.560/2.568 秒、PyTorch 峰值 reserved 8564 MiB、driver 最低 free 5945/5990 MiB；480 预算 28 批 2.616 秒、8840 MiB、5689 MiB；640 预算 19 批 2.505 秒、10066 MiB、4462 MiB。音频长度均相等且质检无异常，但增大批后波形最大绝对差 0.0527/0.1088；640 提升约 2%，显存额外约 1.5 GiB。默认继续 320，只在有实际优势且质量验证后显式调参。
- Batch 页面现显示：逻辑语料数/物理槽数、满批率、有效帧率、补位数与平均/最大等待、EOS 检查次数/间隔分布/同步墙耗时、KV 档位帧数/切换/降级、SubTalker 整帧 Graph 命中、Talker/SubTalker 每采样步 CUDA event 毫秒、音频解码实际 GPU 批次/平均每批条数/帧预算/padding/有效帧吞吐和 GPU 流耗时、复用分类（批内同句、历史、断点）、节省推理比例、实时/采样峰值专用显存、PyTorch 峰值 reserved、15% 保留线。Windows 共享显存每 15 秒异步调用 typeperf，匹配 NVIDIA 专用显存最接近的适配器；是采样值，不是每个瞬时峰值，不在逐帧推理中查询。GPU 显存控制器利用率不是显存实际带宽 GB/s。
- 本轮生产配置恢复固定 Batch 32，15% total 驱动显存保留（16GB 卡约 2.4GiB，最低绝对值由 floor 配置决定），默认不再根据 1280 padded 字符缩小逻辑批；压力实测支持此配置。纯官方动态 fallback 才按剩余显存/KV 上限分片，不补回固定 Graph 宽度。
- 尚未推广的项目：任意合法长句连续补位/无限逻辑窗口，需证明长句自然 EOS 完整性和存储实际峰值；真正异步提前 tokenize/prefill、独立每句随机流、Talker 与 SubTalker 合图、多帧图、codec 并发流水线、量化及真实 GB/s 硬件计数器仍是独立优化任务。不能将未实测功能宣称完成。

 
### 9. 分句物理共享资产池（2026-12-24）

#### 存储和引用规则

- Batch 32 是 GPU 调度宽度，原先每 10 句构成的块仅是播放/同步的组织层。新存储单位是实际送 TTS 的 SpeechPart（分句或带风格的子片段），不是合成块。默认 NOVEL_TTS_SHARED_POOL=1；设为 0 可恢复新任务原有整块文件方式，已经保存的共享清单仍可读。默认 4 个有效语料变体、按实际文本/模型/音色/速度/采样/情绪/变体区分。
- SQLite 文件位于 NOVEL_TTS_DATA_DIR/readaloud/asset-pool/pool.sqlite3。每个独立语音片段单独编码为当前语料 profile（默认 Opus），存不可变 BLOB（WAV/FLAC profile 亦支持）。不将多个独立资产编码成连续大流，不创建海量独立小音频文件。SQLite 中 asset_id/content SHA、raw/decoded/partial PCM 指纹防止同一实际录音重复存储；语义 key 负责先查询复用，不把不同录音强行合并。
- 旧 PCM 断点量化往返后仍可命中同一资产；合成结果保留 peak normalization 前 PCM 与精确 gain。新块 JSON storage_kind=pool_manifest_v1，pool recipe 含每个出现位置的 asset_id、整数采样点 start/count、rate、gain、总长度。零静音间隙直接从位置恢复；书籍文本、语气、毫秒时间轴均保留。未成功质检、offset/gap不一致或编码异常不会发布虚拟语料；回退传统块文件，不丢正文或已通过音频。
- SQLite staging pin → 校验真实压缩BLOB → 发布 owner/generation/occurrence refs → 原子写章块清单；owner 绑定物理清单的规范路径而非书名。清单替换成功前绝不释放旧引用。不同书共享资产时只增加引用；明确删除虚拟清单并确认文件确实不存在后释放其 generation。只有 assets 无 refs、无 staging pin 时 GC 才可删；其他引用继续存在。历史修订归档保留引用。崩溃导致不确定的 staging/旧引用保守保留待核对，不能按裸 MD5 直接删除。GC 只操作新池数据库，不触及旧 Ogg、TXT/EPUB。
- 存储资产仍为 Opus，不永久保存 WAV 章块。播放器按需从 BLOB 解码并临时重组 WAV（缓存有 TTL、最近使用保护及软容量上限），避免额外有损编码；显式同步/导出指定 Opus 时按时间轴物化成独立文件，标注可能的有损重编码。完整 ZIP 不包含依赖本机数据库的引用。老实体块不改格式、不搬移、不删除，旧阅读器仍然可读。
- Batch 面板 GET /api/v1/reader/pool/stats 为只读同一快照：资产数/引用数、logical_reference_bytes、unique_blob_bytes、saved_reference_bytes（独立资产压缩引用节省，不是对旧整块的直接节省）、db_physical_bytes（含 WAL）、可回收资产字节、临时播放缓存体积。CPU 解码采用默认 64MiB 有界 LRU。使用的缓存资产必须先通过数据库存在性及完整性检查。

#### 旧语料清洗结论与复核

- 只读盘点 13 个登记目录、6,921 个有效 Ogg 块、1,372,862,166 bytes（约1.279 GiB）、85,164 个可定位片段。旧 full key 额外重复4,896个片段、约4.43小时，按原块压缩体积折算理论重复约44.52MiB（3.4%）。旧清单没有新的 reuse_key，不能用文本相同去猜测过去的模型/采样配置。只读复核：python -B scripts/audit_shared_corpus.py --data-dir data --json（读元数据、无正文输出、无写操作）。
- 真实旧 Opus 抽样模拟：刻意挑选3本书12个高重复块，143个语音片/81个旧key；原文件合计2,046,995 B，模拟独立压缩2,055,412 B、SQLite物理2,465,792 B（+20.46%）。旧有损压缩使同key解码波形不同，实质重复资产节省0。12/12块sample count相同，但二次有损重编码 max absolute error 0.388824，单块 RMS差0.01208–0.01649；11/12块原有gap解码带非零残留，不能假定为纯静音。
- 因抽样已证实整体负收益、且二次有损编码改变录音，本轮不把旧语料批量转换或删掉。旧录音仍作为历史复用源，只有使用新池的后续语料才从源头物理去重。未来若做老数据迁移，必须以独立无损/原码流方式验证每个引用、真实物理净节省、音频时长和质量；无法满足就保留原件。

- 补充旧变体策略：旧独立录音无需 PCM 逐样本相同。只要旧完整合成配置指纹相同、原记录已通过 QC 且源偏移有效，解码后的不同录音可补充缺失的最多4个变体（显式配置仍支持1–8）。先查已存在的精确/语义变体及已占用的槽，再按不同可验证旧录音补空缺，最后才调用 GPU。旧源保留且不将不同音色/语言风格/配置仅凭原文 MD5 合并；不为凑满上限而提前生成不需要的变体。

 
#### 按用户允许的四个旧代表变体重新评估迁移

- 完整旧位置索引已建立，6,921个 manifest、85,164 个 occurrence。按完整 legacy key + rate 统计，超过4槽的组只有161、额外1,233片、约1,378.8秒；按块真实体积比例，理论节省约4,003,966 B（约3.8MiB；按保留不同代表的理论边界约3.55至4.03MiB）。这不是全部同字文本的裸MD5计数，旧音色/语气/配置未知的组不可据此安全归并。
- 代表变体模拟：4本书20块重复较集中的旧数据，268原语音引用，实际选择16个超额录音使用已存在代表，保留原非零gap，并按新录音真实sample count重组。旧文件2,129,939 B；独立Opus BLOB唯一2,099,896 B（减少30,043 B，约1.41%）；SQLite物理2,818,048 B（净增加688,109 B，约32.31%），不含新manifest或临时缓存。总336引用/320资产，逻辑引用2,152,146 B；新总17,754,240样本、原17,808,000，24kHz减少2.24s，20/20重建长度符合新时间轴。
- 即使允许不同旧录音替代且从源中选择重复最集中的块，抽样中0/20得到可验证的物理净节省。已完成模拟，并没有实际删除任何旧音频。若目标是节省空间，默认保留旧块，不为统一管理强制迁移；如果明确接受旧库体积增加、可能二次Opus损失及时间轴变化，可另行执行带备份、逐块校验、原子发布及最后回收的离线迁移。新合成仍直接入独立Opus资产池，不再产生重复长块。

 
#### 最终用户决定：删除旧合成音频，重新生成至共享池

2026-12-24 用户明确授权直接删除旧合成语料并重新生成。执行前确认批任务已经停止、全库没有新虚拟清单且新共享池为空，仅通过项目既有的每书 corpus/delete 与 corpus/partials/delete 接口处理旧音色语料；没有调用删除书籍或源小说的接口。清理 13 本登记书的 6,921 个旧块（1,372,862,166 B），912 个旧PCM断点及其辅助文件（共921个文件，1,334,203,708 B）。失效历史索引由正常refresh清除，空的派生索引SQLite由102,600,704 B压至53,248 B。最终核验13个book.json与13本登记仍存在，旧物理音频、旧块manifest、part文件、历史索引行均为0，新共享池未删除且仍启用。此前无损原始Ogg BLOB方案及迁移模拟仅为研究，没有将旧语料额外复制入正式共享池。后续用户重新生成时直接使用独立分句Opus BLOB、4个变体、固定Batch32。


### 10. Batch 性能诊断看板（2026-12-24）

#### 指标口径与刷新频率

- 页面继续每 4 秒轮询现有性能接口；驱动 GPU、显存、功耗、温度、SM/显存时钟和显存控制器忙碌率采用后台线程按最小 5 秒间隔限频（4 秒页面轮询触发，实际可能更长），Windows 共享 GPU 内存最小间隔 15 秒，资产池统计每 30 秒。不在 Graph 逐帧循环查询显存或启动外部进程，界面不等待硬件查询完成。采样时间及过期状态可见；首次无值显示待采样。
- 推理绝对时间采用既有每 16 帧 CUDA Event 抽样（按实际采样步数计算 ms/step，覆盖率可见）；GPU Event 只读于已有的同步边界。SubTalker 整帧 Graph 包含采样、Embedding 及部分组帧，不等同纯 Transformer。初始/提前 Prefill 分别记录 GPU Event 与阶段墙钟耗时，Graph capture 记录墙钟耗时；不可将重叠阶段相加当作任务耗时。
- 每个 KV 档位 256/512/768/1024 独立显示执行步数、Talker 抽样毫秒/步与样本覆盖。KV 上下文利用率是有效 prompt + audio context token 占每槽物理 KV 容量的估算值；区别于有效音频槽帧率、短图占比与显存控制器忙碌率；不据此声称真实 DRAM 带宽。
- 音频解码显示 GPU 批数、平均/最大批规模、有效/对齐帧、padding、纯 GPU Event RTF（有完整样本才显示）、解码阶段墙钟 RTF、用户真实音频时长、D2H 次数与逻辑 float32 输出字节量。参考/占位输出与真实结果时长分列。D2H 字节并非 PCIe 实测流量，亦不把 CPU/队列同步算成纯传输。
- 主任务流水线只在书/块/批次边界按 perf_counter 计时。记录历史索引扫描、共享池查找（历史查找的子阶段）、引擎/QC、音频拼接、生产者队列等待、写入、独立资产编码、旧块编码、manifest 发布、尾部 drain；任务累计及近期有界窗口（128 条阶段记录）分开。并发生产者与写入线程墙钟有重叠。队列当前深度/容量/峰值、生产者阻塞 ms、writer busy ms、两 lane 的当前阶段与停留时间用于辨别当前瓶颈；结束后冻结为上次任务，正常等待队列不报警。卡点提示是检查线索，非自动调参或故障证明。
- RTF P50/P95、帧利用率、复用率、多级 Graph 与显存保留应联合观察。任务未生成新数据时显示无样本，不把缺失计数器当 0。

#### 如何判断卡点

1. GPU Busy 高且 Talker/SubTalker ms/step 持续偏高：进一步区分计算、内存、kernel launch，不能仅凭 GPU Busy 判断 SM 饱和。
2. 有效帧低或补位等待长：查看 EOS、补位、KV 档切换和 Prefill。若 KV 上下文利用率低且大档耗时异常，先看长尾槽位而非盲目加大 batch。
3. 解码 RTF 或 padding 高：比较实际批量解码频次、GPU Event 覆盖与 D2H；禁止没经质量/显存 A/B 就增大 codec 帧预算。
4. GPU Busy 不高、生产者等待 writer 队列且队列趋满：核对池编码、manifest、磁盘；writer 等待且生产者卡在历史查找/引擎/QC 则沿对应阶段排查。
5. GPU 显存接近保留线、共享内存升高或出现降级：优先处理异常输入和显存预算，不以增大 Batch 或提高满批率掩盖风险。

#### 高级 GPU 计数器（离线）

本机 RTX 5070 Ti / WDDM 驱动 617.42，nvidia-smi GPM 的 SM Active、SM occupancy、Tensor activity、DRAM activity 测试返回不可用，页面明确显示需离线 profiler。普通 GPU Busy、memory controller busy 不可替代它们，更不是 GB/s。持续在线 profiler 会影响实际合成，不默认启用；需要时对独立固定样本运行短时 Nsight Systems trace（CUDA/NVTX、Graph node），看 kernel launch/间隙/GPU stream，使用 Nsight Compute 查询本机支持的 SM/warps/tensor/DRAM bytes 与 kernel duration 指标。仅在独立基准任务热身后采样，停止剖析后再比较吞吐和显存；真实带宽用硬件计数的读写字节与时间计算。


#### 统计开关本机 A/B 验证

热身后固定 Batch32、32 条短句、同一随机种子，独立临时目录测试，输出均为 32 段、127.44 秒音频。关闭既有 graph_metrics：2.8212 秒；打开新增指标后的 graph_metrics：2.8192 秒，差约 −0.07%（单轮比较，测量噪声内，不作零耗时保证）。冷启动 10.2606 秒含模型加载和 4 次 Graph capture，不与热身速度比较。打开后真实事件 Talker 14.39 ms/步、SubTalker 整帧 17.77 ms/步、GPU 解码 RTF 0.00434，4/66 步采样覆盖约 6.1%；KV256 有效上下文比例估算 13.86%。79 项隔离回归（78 通过、1 CUDA 条件跳过）及页面 JS 语法检查通过，实际 GPU 单独验证。更新部署后固定 Batch32 和 15% 显存保留未变。

### 11. RTX 5070 Ti Batch 长时压测（2026-12-24）

#### 测试条件与可比性

- 本机 RTX 5070 Ti / Windows WDDM、CUDA0 bfloat16；Qwen3-TTS CustomVoice 0.6b，Vivian，固定 seed=42，统一输入文本模板和长度分布（短句 13–19 字；混合句 13–144 字，故意混合短、中、长而非生产相近时长分桶）。采样顺序随 Batch 变化可能改变随机波形，比较吞吐及质检，不要求波形逐字节一致。
- Batch16/24/32/40/48 各自独立 Python 进程、每档两种负载也独立进程；先完成冷图捕获和预热，再持续约 55 秒以上且至少两次批合成，稳定窗口包含批间 QC；短句每次 2×Batch、连续补位一轮，混合句每次 Batch（当前长句连续补位仍未启用）。
- 仅基准环境统一最大物理 KV=1024，Graph frame budget=Batch×1024（16,384/24,576/32,768/40,960/49,152），Graph bytes budget=7 GiB，排除生产默认 40,000 容量预算对不同 Batch 的自动档位限制；驱动可用显存仍始终执行 15% 预留（2,442 MiB）。生产 Batch32 / 40,000 frame budget 未改。生产40,000 下 Batch40/48 可用固定图最高768，不能把本次1024上限结果当作该配置的实测。
- 实际所有短句 replay 都是256档；长短混合 replay 的实际档位为256/512/768，未进入1024档。记录每16帧已存在的 CUDA Event 采样，Talker 和 SubTalker 是绝对 GPU ms/step；GPU Busy、功耗、温度、memory-controller busy 每2秒低频采样，WDDM共享显存约14秒采样。表中峰值和最低free为观测到的采样值（混合 nvidia-smi 驱动计数与阶段边界 CUDA mem_get_info），不是所有 GPU 瞬间的精确高水位；不是 Nsight profiler 结果。
- RTF=引擎合成秒数/实际音频秒数，亦包含引擎音频解码及后处理，不含真实书库数据库读写、HTTP/保存资产、额外业务层调用或质检墙钟；有效帧/s=有效音频帧/同一引擎秒数，有效率=有效音频帧/(物理槽数×推理步数)。温度/功耗/Busy可能包含批间QC空隙。没有接触原书库、语料或生产数据库，测试只用系统TEMP，未在真实服务上压测。

#### 吞吐与计算结果

| Batch | 负载 | 批数 | 句数 | 引擎秒 | 有效帧/s | RTF | 有效帧% | Talker ms/step | SubTalker ms/step | 循环墙钟 ms/step | Event样本 | 补位 | QC失败 |
|---:|:---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 16 | 短句补位 | 13 | 416 | 56.58 | 396.03 | 0.03156 | 85.4 | 10.49 | 17.77 | 28.93 | 104 | 208 | 0 |
| 16 | 混合 | 4 | 64 | 69.27 | 212.93 | 0.05871 | 46.6 | 14.30 | 17.56 | 32.36 | 124 | 0 | 0 |
| 24 | 短句补位 | 11 | 528 | 55.78 | 507.50 | 0.02463 | 83.3 | 12.61 | 18.20 | 31.60 | 88 | 264 | 0 |
| 24 | 混合 | 3 | 72 | 60.99 | 289.18 | 0.04323 | 50.4 | 18.57 | 18.36 | 37.55 | 91 | 0 | 0 |
| 32 | 短句补位 | 9 | 576 | 52.93 | 592.87 | 0.02108 | 85.1 | 14.89 | 20.02 | 35.77 | 72 | 288 | 0 |
| 32 | 混合 | 3 | 96 | 70.46 | 319.94 | 0.03907 | 49.1 | 23.02 | 20.09 | 43.73 | 90 | 0 | 0 |
| 40 | 短句补位 | 8 | 640 | 57.54 | 598.76 | 0.02088 | 79.2 | 17.61 | 22.30 | 40.84 | 70 | 320 | 0 |
| 40 | 混合 | 2 | 80 | 55.58 | 342.94 | 0.03645 | 48.7 | 27.39 | 22.30 | 50.21 | 61 | 0 | 0 |
| 48 | 短句补位 | 7 | 672 | 56.06 | 648.06 | 0.01929 | 79.2 | 19.85 | 23.65 | 44.33 | 60 | 336 | 0 |
| 48 | 混合 | 2 | 96 | 65.73 | 354.76 | 0.03523 | 48.3 | 32.43 | 24.09 | 57.33 | 63 | 0 | 0 |
#### 驱动显存及硬件遥测

| Batch | 负载 | 峰值dedicated MiB | 最低free MiB | 高于安全线 MiB | WDDM共享峰 MiB | GPU Busy均值% | 功耗均值W | 温度峰℃ | Memory controller busy% | 遥测样本 |
|---:|:---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 16 | 短句补位 | 8218 | 7780 | 5338 | 188.3 | 90.3 | 139.5 | 62 | 35.6 | 29 |
| 16 | 混合 | 6672 | 9326 | 6884 | 166.4 | 92.8 | 151.4 | 56 | 42.4 | 35 |
| 24 | 短句补位 | 9411 | 6587 | 4145 | 165.6 | 88.0 | 152.2 | 57 | 38.4 | 28 |
| 24 | 混合 | 9001 | 6997 | 4555 | 166.4 | 91.1 | 165.5 | 58 | 46.3 | 31 |
| 32 | 短句补位 | 9771 | 6227 | 3785 | 173.0 | 86.1 | 156.1 | 55 | 38.6 | 28 |
| 32 | 混合 | 9672 | 6326 | 3884 | 158.1 | 88.6 | 169.7 | 58 | 46.8 | 36 |
| 40 | 短句补位 | 11070 | 4928 | 2486 | 163.4 | 88.0 | 165.3 | 60 | 44.8 | 30 |
| 40 | 混合 | 11058 | 4940 | 2498 | 202.0 | 92.9 | 181.1 | 59 | 51.6 | 28 |
| 48 | 短句补位 | 12328 | 3670 | 1228 | 145.1 | 86.3 | 169.9 | 59 | 44.3 | 30 |
| 48 | 混合 | 12040 | 3958 | 1516 | 156.8 | 93.5 | 187.7 | 58 | 54.1 | 33 |
#### 结论与生产配置建议

- 共10组稳定测量、3,240句，累计约600.9秒引擎计时（未计冷启动），全部通过QC，Graph零退化，实际物理 Batch 与设定一致；无显存保护触发、WDDM共享峰仅约145–202 MiB，未观察到大幅共享显存上涨。全部组峰值温度≤62℃。
- 以Batch32为基准，Batch40短句吞吐仅+1.0%，混合+7.2%；Batch48短句+9.3%，混合+10.9%。24提高至32仍有明显收益（短句+16.8%/混合+10.6%），32之后边际收益明显下降。
- Batch32→48最低观测空闲从6,227/6,326 MiB（短/混合）降至3,670/3,958 MiB；超出15%保留线的额外余量缩小至约1.2/1.5 GiB。短句负载的有效帧率从85.1%降至79.2%，Talker每步14.89→19.85 ms；混合Talker每步23.02→32.43 ms、SubTalker20.09→24.09 ms。更高GPU Busy并不一定代表更高吞吐；Memory controller busy也不是实际GB/s带宽或SM占用。
- **生产保持Batch32、15%预留。** Batch48是本次受控隔离配置的最高吞吐档，但只有约9–11%收益且显存余量明显下降。可将40/48作为维护窗口中的候选，先按真实生产图预算、实际书籍长度分布/多色音与共享池读写做持续验证，再考虑改默认；不因本次压测直接切生产。
- 压测结束后使用项目启动脚本恢复服务，HTTP /healthz=200，实际API确认Batch32、Graph frame 40,000、15%预留（2,442 MiB）、连续补位/REAL_EOS/短图均启用，CustomVoice模型已加载并预热、Graph未禁用、无 active job，批任务状态stopped。原生产配置未修改。
- 实验原始JSON、逐档 worker 日志、低频遥测和控制脚本均在系统TEMP临时目录 `qwen-sustained-73b12ee6`（非项目书库目录）；后续可用相同参数重跑并比较。

### 12. 长短句混合连续补位验收（2026-12-24）

#### 卡点、修改与安全约束

原连续补位被三处人为门槛限制：业务调度只收≤24字、引擎要求 max_new_tokens≤384 且调用数为物理Batch的整倍数、Graph准入使用完整生成上限而非普通Graph现有容量判断。现以物理Batch固定32，合法≤160字可混合进入同一有界窗口；任意总队列按默认4包、可配置2–8包拆成独立窗口，末包仅对 scratch prefill 物理形状补齐、不生成或返回虚假句。逐槽恢复KV前缀、整行mask、RoPE位置、hidden/logits、trailing、采样历史；同一个物理KV分配供不同档位Graph共享。活跃槽位最大本地位置决定可用档；不在每帧额外做GPU同步。

新图容量准入统一 prompt + min(requested_max_new, 512) + 4，实际生成上限仍受固定图容量与请求上限双重约束，并非强制截成512帧。EOS按槽位有效帧逐帧记录；达到硬限但未见真实EOS的句子不送音频解码或QC，记录失败索引与计数，改走预算安全的普通批或官方分片。官方路径也查主codec EOS；若仍未结束则明确报错，便于业务层隔离失败句，不把截断当成功。回退在异常块退出后运行，避免Python traceback保留旧请求GPU张量。提前准备只有一包prompt scratch；显存准入还核算完整有界窗口的hidden clone/stack/pad及vendor concat峰值预算，保持15%预留。生产Base/ICL语音克隆不是这次CustomVoice连续补位验收范围。

#### 真实混合长度测试

测试环境：RTX 5070 Ti / CustomVoice 0.6b / Vivian / seed42 / 同采样参数，生产固定Batch32、Graph frame budget 40,000、15%显存预留、EOS检测4。独立TEMP数据目录、人工测试文本14/24/64/130/160字、实际非padding prompt20–128 token；不访问正式书库及共享语料池。连续补位在65/96/128条调度上保持物理32，B32冷普通组作为预热，不作为直接速度基线。

| 逻辑句数 | 模式 | 物理Batch | 冷捕获次数 | 引擎秒 | 有效帧/s | RTF | 有效帧% | 实际补位 | QC失败 | cap/fallback | Torch峰reserved MiB | 结束free MiB |
|---:|:---|:---|---:|---:|---:|---:|---:|---:|---:|:---|---:|---:|
| 32 | 普通冷预热 | 32 | 5 | 45.63 | 176.99 | 0.07063 | 46.22 | 0 | 0 | 0/0 | 7986 | 8219 |
| 65 | 连续（末包1条） | 32 | 4 | 42.67 | 402.23 | 0.03108 | 62.36 | 33 | 0 | 0/0 | 9538 | 7361 |
| 96 | 连续热态 | 32 | 0 | 56.38 | 446.91 | 0.02797 | 70.81 | 64 | 0 | 0/0 | 9698 | 7333 |
| 128 | 连续热态 | 32 | 0 | 69.25 | 478.97 | 0.02610 | 77.13 | 96 | 0 | 0/0 | 9670 | 7305 |
| 96 | 普通热态对照 | 32×3 | 0 | 76.84 | 324.73 | 0.03849 | 46.31 | 0 | 0 | 0/0 | 7988 | 8215 |

真正的同文本96句热态对照：OFF三批普通、ON一组连续，两边graph capture均为0，QC均96/96、EOS上限与回退均0。连续补位使引擎时间76.84→56.38秒（约少26.6%）、有效帧吞吐324.73→446.91/s（约+37.6%）、有效帧率46.31%→70.81%（+24.5个百分点）。固定seed在不同Batch/槽位调度及共享随机数序列下可能生成不同音频长度，故使用实际音频帧和RTF比较，不声称随机波形完全相同。RTF只计引擎，不含真实书库数据库、编码保存、HTTP或业务QC。

驱动显存2秒采样：ON整个32/65/96/128测试阶段dedicated峰11,301 MiB，最低free4,697 MiB；OFF含32预热+96测量阶段峰10,099 MiB，最低free5,899 MiB。两阶段均高于2,442 MiB的15%保留线、未触发外部保护。以上为阶段整体采样，不是单个96句窗口的精确瞬时峰；表中各窗口Torch reserved峰与结束free分别记录。真实长短句测试当前使用256/512/768档位，动态回到短档本次未观察到长→短切换，因为最后仍存在长槽；不以此虚构实际下降次数。

#### 关闭随机采样的独立对照

B8，19句、同一真实padded prompt，禁主码及SubTalker随机采样、repetition penalty=1，对照普通Graph各pack与连续补位（short-KV OFF，固定最长Graph）。19/19句的局部第一/第二帧logits及hidden最大绝对差均为0，argmax一致，包含后接入的11句（19-8）。但是两条路径所有19句均到1024帧未生成EOS，已被硬上限异常拒绝，因此完整codec序列/EOS一致性没有通过，不能宣称完整确定性验证成功。第二轮short-KV ON重复长greedy测试中止，以优先运行生产随机长混测试，无完整结果。现有Graph主码采样与官方采样在 suppress_tokens/min_new_tokens 处理存在区别；是否导致无EOS仍需单独对照，不能把本次greedy不终止归因于补位，也不能将它混入实际随机合成QC统计。

CPU回归：ragged末包、多个包原序、有效EOS边界及迟到伪EOS拒绝、槽位状态重置、KV容量降档、引擎有界队列、真实EOS硬限异常与普通/官方回退已通过独立测试。阶段结束使用正式脚本恢复服务；HTTP健康200，实际Batch32、reserve15%、continuous/REAL_EOS启用，未改变生产默认或真实数据。实验JSON和遥测日志在系统TEMP目录 long-refill-real-90359bb9，包括 greedy-off.json、mixed-b32.json、mixed-b32-off.json 与阶段遥测。

### 13. 批量任务质检失败及书籍修订（2026-12-24）

- 合成时每句独立质检和有界换种子重试；结构化的 Graph/官方生成上限无EOS错误先按其真实局部索引及逐句隔离定位，不把无EOS的截断编码当有效音频，不为凑齐块写入假音频。可归因到单句的质量/内容错误耗尽重试后跳过、记录；正常句仍继续合成，同句别名按每个实际出现位置登记。系统性 CUDA/OOM、文件系统等异常不伪装成QC失败，不无限拆批，保留断点并安全停止。
- 任务完成但存在未解决句子使用 completed_with_failures；合格句的断点保存，失败块不发布不完整正式manifest，其他块/章/书继续。进度只计真实通过的句/字/块，不能将失败计成100%。失败清单 SQLite 持久化，含原任务、书ID/名称、版本、章节、块、绝对句位置、原句、片段、原因、重试次数、诊断路径和解决状态。普通进度接口只返回摘要，不重复发送整张失败列表；Batch展开列表以分页（默认50），运行中限频约15秒，支持书/状态筛选和跨页多选。
- 勾选重试只对选定且仍匹配正文版本的记录提交精准 part 目标；已合格的断点/历史语料恢复，无关待失败句不重试。整块全部通过后才发布正式音频；正常重试成功将对应失败记录标已解决。多种音色变体由各自合成配置隔离。
- 勾选删除属于修改正文，先做服务端预览、核对书/章MD5与绝对位置及精确原句，对重复文字的不同位置独立校验，多个失败part对应同一句仅删一次；一次性有期限确认token、明确用户二次确认后才建立新规范TXT及新整书MD5/new book_id。重解析不能严格还原剩余句列表、原源变化、对整章造成不受支持的空章或版本过期时拒绝操作，不误删相同文本的其他位置。旧内容ID、历史语料及原始源保留，不在后台主动删任何实际书。
- 经过认证且仅本机的合成worker→主服务RPC同步当前引用；按真实旧规范MD5核对本机阅读库与清洗工作台，不依据同名猜测。保留本地稳定数据库/书架行ID，新正文引用改为新内容ID/文件；书签按实际删除位置重定位、被删除锚点保留原文字提示；阅读进度仅近似保持原章节比例。SQLite事务、JSON原子发布与持久journal保障异常回滚及幂等同步重试。协调失败标 sync_pending，保留新版ID和错误，禁止重复删正文或重合成旧失败句，可用独立同步重试。只有同步成功才解决该删除任务；不修改远端库/其他设备。
- Batch TXT/TEXT/MD 上传复用工作台 LibraryService.import_txt_book 的清洗、拆章接口。公共网关单次请求先工作台入库再传其规范TXT到本地合成worker，校验书本MD5一致；工作台来源为固定「IP上传」标签，不保存实际IP。相同规范内容重试不重复登记；若合成worker不可用，明确工作台已保存可继续重试。ZIP或已经登记的本地清洗/阅读库来源沿用原元数据流程。
- 原有 .part 仍作为未完全合格块的PCM断点；完整块发布后正常回收。独立Opus资产池已实现去重，但本轮不能直接删.part或停写。后续若取消，应增加池内持久pending occurrence refs（作用域、章、块、原文/配置哈希、句/part、asset ID、seed、variant、rate、count、gain/profile），QC成功立即事务编码并钉住资产，恢复优先查pool pending、兼容旧.part；完整manifest以有序已有asset引用发布后释放pending ref，不二次Opus编码。故障注入需覆盖prepare→ref、ref→manifest、manifest→release，以及GC、跨书共享及并发。未完成此验证前保留现有安全断点。
- 变体默认4：slot=(章索引+块索引+原句索引+片段索引)%4。断点使用记录原slot，随后精确历史键、语义复用键、合规旧录音填空，最后只为未命中的所需slot合成。相同任务内同文本/配置/slot折叠共享；基础seed+slot，失败独立seed重试。不同音色、引擎/版本、语速、情绪、采样配置不得串用；4个是上限不是预先生成数量。

### 14. 直接Opus持久池与背压端到端验收（2026-12-24）

#### 方法

2026-12-24真实本机CustomVoice 0.6b / Vivian / seed42 / Batch32 / Graph 40,000 / 15%显存预留 / Opus 24 kbps / 24 kHz。用系统TEMP全新数据库执行正式library.register → start_batch_job → synthesize_groups_streaming → checkpoint SQL/Opus资产 → manifest/summary writer；不调用真实书库、不使用生产共享池。默认2编码worker、64个队列项、32MiB滞留PCM字节上限；开启连续补位及4音频变体。模型预热22.975秒单列，不混入任务耗时。短句128含1–5字及13–19字，混合96句含14/24/64/130/160字；另注册一个内容不完全相同的新书，包含已有完整块10句及1句新文，核验跨书复用。独立CPU样本均用于测试，无业务音频交付。

#### 当前实现：真实产出、压缩持久化和背压

| 场景 | 请求/完整句 | 任务实测秒 | 完整音频秒 | 端到端RTF | 全任务产出/提交片/s | 10s窗口实测采样峰产出/提交片/s | 新Opus/复用资产 | QC重试/最终失败 |
|:---|---:|---:|---:|---:|:---|:---|:---|:---|
| 短句 | 128/128 | 30.260 | 454.64 | 0.06656 | 4.23/4.23 | 10.22/10.22 | 126/2 | 9/0 |
| 混合 | 96/96 | 126.396 | 1989.20 | 0.06354 | 0.76/0.76 | 2.40/2.40 | 82/14 | 3/0 |
| 跨书复用 | 11/11 | 2.426 | 207.60 | 0.01169 | 4.53/4.53 | 6.14/6.14 | 1/10 | 0/0 |

| 场景 | 生产者等待ms/任务占比 | 峰任务/片 | 峰PCM MiB / 上限 | 压缩worker | 末尾未提交/未消费/在途 | writer队列峰 |
|:---|---:|---:|---:|---:|:---|---:|
| 短句 | 107.17 / 0.35% | 31/31 | 10.27/32 | 2 | 0/0/0 | 1 |
| 混合 | 163.43 / 0.13% | 12/14 | 31.86/32 | 2 | 0/0/0 | 1 |
| 跨书复用 | 176.58 / 7.28% | 9/9 | 18.28/32 | 2 | 0/0/0 | 1 |

| 场景 | 实际编码耗时s（累计） | 解码验证s（累计） | SQL短事务s（累计） | checkpoint persist s（累计） | 组装重复解码/拼装s | writer忙s | save_chunk s |
|:---|---:|---:|---:|---:|---:|---:|---:|
| 短句 | 7.725 | 4.738 | 0.728 | 13.728 | 4.893 | 0.370 | 0.251 |
| 混合 | 13.775 | 5.228 | 0.623 | 20.825 | 4.500 | 0.236 | 0.161 |
| 跨书复用 | 0.066 | 0.066 | 0.051 | 0.253 | 0.111 | 0.061 | 0.038 |

- 两worker的编码/验证/persist为累计服务耗时，可互相重叠、与GPU重叠，不可加总为任务墙钟。SQL事务短句平均5.69ms/片，混合6.49ms/片；这次SQL提交不是吞吐瓶颈。全任务吞吐使用稳定任务墙钟，10秒滑窗峰值为实际事件时间戳统计的4秒轮询采样结果，不是单帧推算。尾端滑窗速率会因等待最后提交而自然降低。
- 短句/混合/跨书分别提交128/96/11且全部被组装消费，最终pending_refs增量均0；三场景累计235个完整句，不存在假成功。本次跨书10个相同key逐一确认原Opus asset_id完全相同，实际新编码只1条，未重复Opus；每个最终manifest和summary持有同一有效generation，解码样本数、采样率、整数start/count、gain和引用校验全部通过，成功发布后无残留pending引用，TEMP库全程没有raw .part。
- 实测GPU驱动2秒采样全测试dedicated峰10,801 MiB，最低free5,197 MiB，高于15%预留2,442 MiB；未触发外部保护。Torch peak reserved短/混/复用分别8,476/8,978/7,484 MiB。未把采样峰声称瞬时绝对峰值。
- 目前均无需提高编码worker到4：短句等待仅0.35%，混合长句虽达到字节水位上限但等待仅0.13%；跨书复用阶段0.177秒等待在很短的2.426秒任务中比例偏大，并非持续背压。应保留2worker、32MiB限制，监测实际生产/提交滑窗及滞留队列，再按业务压力调整。
- 发现两个独立性能点。其一，已提交且已验证的Opus在durable _assemble_group中再解码一次，短句组装4.893秒、混合4.500秒，最终manifest实际仅需要准确的sample_count、gain、segments和asset_ids；后续可改为metadata-only组装，避免再次解码，不可用假PCM或损坏时轴。其二，真实4种变体slot按seed分桶影响物理Batch填充：本次短句7次Graph有效率44.51%、仅实际补位2句，混合4次Graph有效率29.38%且实际补位0；引擎单独长混连续补位测试的96句不能作为此次业务链路的公平速度对照。这是独立调度问题，不是SQL或压缩不足。
- engine snapshot中mean_rtf短/混/复用为0.04205/0.06955/0.34235，rtf字段采用有效Graph观测口径（0.11820/0.34634/0.34235），复用只有1条实际新生成；不要将这些不同分母的统计同端到端RTF混为一谈。

#### CPU对照与恢复

隔离CPU对照24段、114.6秒数值PCM、三组×8、模拟GPU每组1s：旧part+writer总3.854s，若改成生产者同步Opus持久化则5.499s（+42.7%），无part异步writer原型3.835s。1/2/4个CPU独立Opus encode+verify worker分别9.93/18.90/30.27 clips/s（47.4/90.3/144.6音频秒/s）。原型结果用于说明并行写入的必要性，不冒充新真实API的A/B结果。真实端到端基准本次仅使用新代码，未为了比较而切换生产版本。

完整报告和各阶段4秒dashboard遥测、2秒驱动采样、复用asset_id断言及验收数据库均位于系统TEMP目录 real-pending-reader-51722009/report.json。CPU方法报告位于 pending-pool-bench-3c7eb8d4/report.json。测试结束原服务恢复并通过HTTP200，实际Batch32、Graph 40,000、15%预留、CustomVoice已预热，continuous/REAL_EOS=true，Graph enabled且last_error=null，当前无活动合成。未经授权未接触正式书籍/语料。

### 15. Metadata-only组装去重复解码：真实同短128对照（2026-12-24）

#### 测试结果

在第14节真实链路发现已编码和质检验证的Opus资产被durable组装无必要地再解码一次。现使用真实sample_count、raw_peak、asset_id与原始整数偏移构造metadata-only结果，只有实际需要播放/下载音频的接口才按recipe解码；正式持久化不分配假PCM，不重新编码。保留所有manifest、summary、原句索引、时间轴及引用语义。

同一台GPU、全新隔离库、最初完全相同的 benchmark.py SHA256 EBD55358EFD8EFCC5B1FDDFBE528A2D46626F45073AF91C14F094057943F8BAF、同样128句1–5/13–19字、Vivian、seed42、2编码worker、64项/32MiB、物理Batch32、Graph40000/15%保留。两次都是模型预热后使用正式library.start_batch_job，不计预热、事后实际PCM/manifest完整性检查，不掺入之前不同负载。此次为一轮同条件对照，不冒充多次统计的置信区间。

| 指标 | 原durable组装 | metadata-only组装 |
|:---|---:|---:|
| 独立模型预热（非任务） | 22.975s | 23.243s |
| 任务墙钟 | 30.260s | 27.164s |
| 实际完整音频时长 | 454.64s | 454.64s |
| 端到端RTF | 0.06656 | 0.05975 |
| 组装阶段累计墙钟 | 4,893ms | 32ms |
| 完整句数 / 请求 | 128/128 | 128/128 |
| 新Opus编码 / 复用 | 126/2 | 126/2 |
| 编码BLOB字节数 | 1,253,624 | 1,253,624 |
| SQL事务累计 | 728ms | 727ms |
| 编码 / 解码验证累计 | 7,725/4,738ms | 7,692/4,809ms |
| 生产者累计等待 | 107ms（0.35%） | 422ms（1.55%） |
| 队列PCM峰值 | 10.27MiB | 10.00MiB |
| 任务产出/持久化均速 | 4.23片/s | 4.71片/s |
| Torch peak reserved | 8,476MiB | 8,476MiB |
| 真实任务结束driver free | 7,561MiB | 7,561MiB |
| 中间QC重试 / 最终失败 | 9/0 | 9/0 |
| 生成cap / Graph回退/降级 | 0/0 | 0/0 |
| 最终pending / 在途 / raw .part | 0/0/0 | 0/0/0 |

端到端耗时减少约10.2%，组装阶段累计墙钟减少99.35%；由于其他CPU/GPU阶段重叠，不能把组装节省4.861秒直接加到总墙钟节省3.096秒。生产者等待略增加但仅占1.55%，不构成持续背压，仍保留2编码worker。此次metadata-only独立预热+短句阶段的外部driver采样峰9,983MiB、最低free6,015MiB，未触发15%预留保护；第14节外部driver峰包含后续混长与跨书阶段，不能当作相同短句窗口峰值对比。

实际两库逐项只读核验：同14个最终manifest的segments、reusable_parts、duration_ms、sample_rate、hash/md5、first/count、format/bitrate、logical_bytes及recipe count/gain/parts（含asset_id）完全相同，整数时轴和源句顺序未变。各126个资产/128 occurrence refs；126/126原生Opus pack各自SHA256校验通过，所有资产raw/decoded/partial PCM hashes相同。独立重新生成的Ogg容器pack SHA ID不完全相同，未宣称独立容器字节相同；第14节同一共享池跨书10/10 exact asset_id复用仍证明复用时不二次Opus编码。metadata-only新路径的完整实际PCM解码验证在任务计时后单独执行，真实样本总数一致。

#### 下一处独立调度瓶颈：兼容seed分桶

只读复核：library._reader_window_chars 默认0，_run_contexts已将同任务跨书/章节flatten后送入一个全局业务window。synthesize_groups_streaming按 (variant_slot, 是否retry, 实际batch_seed) 排队，并在同一兼容key剩余大于物理B时启用最多4包（可配置2–8）的连续补位；同seed队列不会因为章节/书籍边界人为截断。四个变体槽且去重后的新句不足约128时，每槽平均不足32，无法触发连续补位并仍按固定B32 padding；稀疏的重试seed同理。这正是第14节真实混96（82新句）refill=0、有效帧29.38%的原因，不能与第12节不经过业务seed分桶的直接engine混96 ON耗时对照。

真实大任务在默认全局window且每个兼容key大于32时已自然跨书/章补位，不应为了合并不同seed而破坏已有随机变体语义。如果用户显式设置有限NOVEL_TTS_READER_WINDOW_CHARS，当前相邻业务window并不继承队列；以后可做有界文本lookahead，按相同兼容key积聚至B+1并限制每key最多B×max_packs，携带稳定书/章节/句索引和QC/停止状态，队尾/停止/字节限额及时flush，不积聚未消费PCM，不混合不同seed。默认全局文字元数据本身也可进一步有界化。此项只做诊断和设计建议，本次未改推理调度；逐句独立随机数状态仍是未来不同方向。

报告路径：系统TEMP real-pending-metadata-36131be4/report.json；之前基线 real-pending-reader-51722009/report.json。两次脚本字节一致。正式服务恢复原Batch32/Graph40000/15%及持续补位、REAL_EOS；未改写真实语料。

### 16. 阅读器整窗批量：首句延迟与真实HTTP验收（2026-12-24）

用户最终选择一次提交最多32句，冷缓存等待整窗全部进入ready/failed终态再播放；若已有共享池语料则可直接播放，无需等待其余未命中句。不再为首句强制启动独立B1。仅调度与播放策略改变，质检、词句身份、语料持久化及GPU安全预算不变。

#### 16.1 首句独立宽度对照（用户取消前保留的数据）

RTX 5070 Ti / Qwen3-TTS 0.6B CustomVoice Vivian / seed42 / B32 / Graph40000 / 15%保留。每行同一固定首句、后续为同一混长队列的嵌套前缀，缓存未参与；预热23.53秒不计入。实际宽度B1为1，逻辑B4/8/16/32为物理32。首句时间为整个batch返回且首句QC通过，并不是模型第一帧或EOS的时间。

| 首句 | 逻辑B1 | 逻辑B4 | 逻辑B8 | 逻辑B16 | 逻辑B32 |
|---|---:|---:|---:|---:|---:|
| 3字 | 0.68s | 8.59s | 20.29s | 22.85s | 26.31s |
| 16字 | 1.49s | 7.92s | 19.97s | 24.86s | 28.99s |
| 64字 | 5.99s | 未测 | 21.01s | 25.27s | 28.93s |

14组179/179句QC通过；3字首句对应各档有效帧70.83%、4.91%、9.44%、约23%、约43%，有效音频RTF约0.50/0.30/0.18/0.07/0.04。B1可降低短首句等待，却不能让任意长首句瞬时生成；小逻辑批填充到物理32并未减少计算。用户改变方向后在第14组批次完成写盘时主动停止，剩余64字B4与160字全档、旧首句优先API未执行，未将其填造为数据。外部driver实测峰值10,517MiB/最低free5,481MiB，未触发保护。原始报告：系统TEMP first-ready-bench-647ba15b/report.json。

#### 16.2 最终整窗32真实HTTP验收

在独立系统TEMP库与localhost随机高端口运行实际FastAPI路由/真实模型，共32句（首句160字，后续14/24/64/130/160字混合），固定Vivian/seed42，物理B32，Graph40000，15%预算，2个压缩worker。23.34秒模型/图预热不计入请求时间。每50ms轮询窗口；冷缓存仅在complete后获取首WAV，缓存available_immediately可提前取音。

| 实测数据 | 冷缓存32句 | 重建dispatcher后持久缓存32句 |
|---|---:|---:|
| HTTP创建 | 45.8ms | 5.6ms |
| 首WAV实际可读取（含HTTP） | 32.626s | 0.107s |
| 窗口complete且客户端观测 | 32.627s | 0.160s |
| 合格ready | 32/32 | 32/32 |
| 引擎调用/物理Graph | 1次/32 | 0次/无GPU调用 |
| 引擎耗时 | 28.354s | 0 |
| 有效帧比例 | 44.11% | 不适用 |
| 合格音频总时长 | 636.88s | 636.88s |
| 端到端RTF（complete/音频秒） | 0.05123 | 0.000252 |
| 所有WAV顺序取回结束 | 34.563s | 0.484s |
| 共享池资产/引用/累计压缩字节 | 32/32/1,811,641 | 完全相同 |

冷窗首句WAV为真实24kHz单声道39.76秒，HTTP200。冷窗只一次逻辑32=物理32，无额外B1开销；32条live recipe引用均完整，32个原Opus BLOB SHA256校验通过。随后关闭隔离dispatcher并重新创建、以新会话提交同样32句，全部32缓存命中/available_immediately，逐句WAV SHA256、asset/pack IDs、32个refs与压缩字节均相同，未二次编码、无pending或raw.part。另对新窗口DELETE获HTTP200且状态cancelled。取消仅表示终止后续待调度工作，不主张强行抢占已运行的CUDA Graph。

全程外部driver峰值10,450MiB，最低free5,548MiB（15%预留门限约2,442MiB），guard未触发；隔离测试进程正常退出0，总63.55秒含预热和验证。恢复原8111，healthz200，Batch32、Graph40000、15%预留、Custom预热完成、Graph enabled无错误；真实书籍和语料未写入。新prefetch路由已注册及工作台HTTP200。未将已经完成的EOS误作播放时刻。原始测试：系统TEMP full-window-bench-e546bec7/report.json、stage.json、driver.csv。

### 17. Codec 排序开关实测与主界面决策（2026-12-24）

**现行/已验证：** Batch 主界面移除「按帧数重排解码」开关，保留后端可显式开启的实验 flag NOVEL_TTS_CODEC_SORT（默认0，不变）。这不是删除GPU批量解码、320帧安全预算、跳过纯补位解码组或业务预计时长分桶。后端 [_codec_plan](../synthesis/src/novel_tts/engines/qwen3tts.py#L159) 先按原序、条数×组内最长帧≤320分组，单条超预算单独处理；开启后另计算帧数降序规划，仅在新组数≤原组数且 Σ(组内最长帧×条数) **严格下降**时采用排序结果，否则原序。[_install_codec_limit](../synthesis/src/novel_tts/engines/qwen3tts.py#L175) 对12Hz list-of-dict codec 分组真实解码，并按原下标还原PCM顺序；[performance.enabled](../synthesis/src/novel_tts/engines/performance.py#L92) 默认off，其运行期开关由 [api/system.py:set_performance](../synthesis/src/novel_tts/api/system.py#L28) 提供，常规页面[优化开关区域](../synthesis/web/batch.html#L455)不再显示codec_sort。不要误用UI隐藏来关闭常规codec分组保护。

**真实GPU A/B条件。** RTX5070Ti / 同一已安装12Hz speech_tokenizer bfloat16 / 固定320帧预算，15%显存保护。只复制先前TEMP full-window-bench-e546bec7的32个人工测试Opus资产，新TEMP解压后逐项一次性codec encode生成固定16码本音频代码（48–563帧、累计7,961有效帧），不是重新Talker/SubTalker合成；固定codes SHA全部保存。独立codec模型加载1.419s、获得codes18.253s均不计入解码时间。三种输入顺序保留同一批代码：原始混长、按实际duration_score升序预分桶、长短极端交错；每种OFF/ON各独立预热一次，再平衡各3轮（共18有效比较），GPU Event在每次实际model.decode调用边界记录，墙钟含真实外层分组、GPU执行及输出搬运。结果均为同一次真实解码阶段A/B，**不是整本合成的速度或精确原始TTS codes的再现**；用户授权的TEMP样本一次性重新codec encode不会修改正式数据。

| 输入顺序 | 实际解码批数 OFF→ON | 对齐总帧 OFF→ON | GPU Event中位 OFF→ON | 墙钟中位 OFF→ON | 真采用排序？ |
|---|---:|---:|---:|---:|---|
| 原始混合 | 25→22 | 8,211→8,047 | 2,384.26→2,281.90ms | 2.40729→2.30062s（−4.43%） | 是 |
| 当前预计时长分桶 | 22→22 | 8,067→8,047 | 2,285.46→2,285.88ms | 2.30778→2.30992s（+0.09%） | 是 |
| 短长极端交错 | 32→32 | 7,961→7,961 | 2,449.49→2,388.67ms | 2.46891→2.40761s | 否；同计划波动，不能算排序收益 |

各条件32/32长度和采样数保持；相同配置下所有输出QC均零失败。原序混长重排18/32 WAV PCM逐样本相同，最大绝对样本差0.021484、全样本RMS差0.00027936；预计时长分桶重排23/32相同，最大差0.019531、RMS差0.00021450；极端交错未采用重排，32/32完全一致。改变卷积批形状可能产生浮点差异；不能把QC通过写成重排后位级确定性或听感无差异保证。各轮Torch峰reserved均2,166MiB，排序被采用时峰allocated 1,100→1,137MiB（+37MiB）；独立codec全过程driver dedicated峰4,280MiB、最小free11,718MiB、未触保护。此显存数不含完整TTS模型或Graph常驻，不能当作真实业务全过程显存上限。

**决策依据：** 原始未分桶混长可减少约2%对齐帧、decoder墙钟约4.4%，不等于合成整体4.4%的提升；实际业务常见的预计时长分桶已将对齐帧接近最优，启用codec_sort只少20个对齐帧（约0.25%），未见速度改善且有波形数值变化。极端交错的原序单解码虽组数多却没有padding，新方案成本可能更高，所以保护分支不采用。保留后端flag用于独立特殊负载诊断，以现行OFF隐藏常规UI；若未来证明确有持续端到端收益，再测试更多真实负载、原生完整codes、质量与显存，按相同预算多轮回归后决定是否恢复常用开关。不依据同计划下时间噪声或旧320/480/640帧预算A/B判断排序收益。

报告：系统TEMP codec-sort-bench-4be9ad07/report.json、fixed_codes.npz、stage.json；本次控制器正常退出0，总92.36s含编码、热身、测量。原生产服务恢复health200、Batch32、Graph40000、15%预留、custom warmed、Graph未禁用、driver free6799MiB，job=null/batch stopped；未对真实书籍或录音作任何更改。

### 2026-12-24 GPU 利用率回归：预算降级与 EOS 局部隔离

实测运行中的任务 B32、有效批 6.54（20.4%），连续补位申请 512、回退 4、已记录补位成功 0；Graph disabled 在回退期间可见，未发现捕获错误；GPU 约 17–22% 与 97–100% 交替。writer 等待队列、生命周期活动作用域 4 且释放次数 0，排除闲置卸载和写盘主瓶颈。production 数据为修改前观测，不是修改后速度结论。

- `qwen3tts.py::_run_chunked_batches`：GraphBudgetExceeded 且 runner 未被 CUDA 捕获异常标停 → 本次临时预算安全的官方分片 → 恢复健康 Graph 后续批可用；真正捕获异常仍全局禁用，保留显存 15% 条件。
- `qwen3tts_graph.py::GraphTalker.generate/install`：仅 batch engine 的受控作用域允许传出缺 EOS 行索引；任何缺 EOS 行即使 vendor 解码出波形也立即丢弃，绝不补 EOS、保存或发布截断音频。真实 EOS 行保持原顺序。
- `qwen3tts.py::_run_chunked_batches/Qwen3TTSEngine.synthesize_batch`：生成后按原位置携带合法行，抛出含失败索引的结构化结果；`services/synth.py::_generate_isolated` 将有效行交给原 QC / checkpoint，其他行仅走原逐句失败及重试。单句、无此元数据的异常仍严格失败。缺 EOS 行不计有效帧。
- 不改 Batch32、最大文本长度、采样规则、KV档位、预测上限、真实EOS、显存保留和任务结束释放。可进一步分析各句请求/实际最大帧差，按真实显存验证长句容量档，避免全批抬升。
- 验证：`python -B -m unittest tests.test_refill_long_dispatch tests.test_long_refill_review tests.test_vram_budget -v` 使用系统临时数据目录，不创建真实语料；真机 A/B 尚未验证（运行中服务不重启）。

补充生产任务修改前的 733 秒快照：合格 GPU leader 1006、alias 2280，3286/3286 已持久化，未提交 0，持久待消费 54；累计背压 39.147 秒（约占总墙钟 5.34%）；面板曾显示 checkpoint_wait 17.2 秒，但近 10 秒没有生成和提交，属于旧 phase 滞留，不能依据该数字判断写盘瓶颈。连续补位申请 1024、6 次回退、成功窗口 logical 256/192 有真实补位；Graph cap 69、official cap 45、降级 39；近 32 批有效帧 27.6%、平均有效 batch 8.8；RTF P50 .088 / P95 .369；端到端 RTF .2129、16.4 字/秒。各流水阶段可能重叠，不能把阶段累计墙时直接相加。

背压显示修复：`services/checkpoint_adapter.py::PendingEncoder._pop` 仅在 future 尚未完成且实际等待 `future.result()` 时进入 `engines/performance.py::pipeline_phase`，finally 恢复前一 phase；已完成 future 计零等待，队列占用不等于阻塞时间。

离线 A/B：确认停止真实服务后执行 `.venv/Scripts/python.exe -B scripts/benchmark_eos_salvage.py --confirm-offline --count 96 --cap 120`。使用合成短长文本、受控上限、相同 seed/B32/15%安全线、独立子进程与 TEMP 数据；A 臂禁用仅本批 EOS salvage，B 臂启用；两者保持新预算回退策略相同。输出逐句通过/失败索引、累计样本、连续时间轴、墙钟、批调用、峰值与有效帧统计。合成数据不能直接推算整书提速。未获得空闲 GPU 授权时不执行。CPU回归：`python -B -m unittest tests.test_synthesis_performance tests.test_refill_long_dispatch tests.test_long_refill_review tests.test_vram_budget tests.test_durable_synth_checkpoint -v`，41/41 通过。

补充：图预选仍为 prompt + min(请求上限,512) + 安全位，**512 不是输出硬上限**；图内真实可用容量是固定 KV 档减 prompt/安全位，实际 EOS 提前到达就直接成功。若某一具体行确实到实际图容量上限仍无 EOS，且该行原始请求帧数大于实际 cap，则只对这类行临时切至完整原请求帧数的安全官方分片（包括单行也通过动态 KV + 15% 预留预算检查），保留其他行，不永久停用 Graph。若显存预算不足，保留其失败索引进入原逐句 retry ledger；若原始上限已足或完整预算仍无 EOS，也进入原换 seed / 质检流程。此策略不改文本硬上限、不统一抬高短句请求帧数、不改变四档 KV 或其他参数。回归同时验证逆序连续补位中 row5 因图容量裁短走完整预算，row4 原本 cap 已足则保持失败，其他四行不重跑。

最终 CPU 定向回归 43/43（新增局部完整预算恢复和单句安全预算不足保留已完成行）；现有停止/续跑的持久化测试通过。生产真实合成应先点击停止并等待 stopped 后再重启；batch 页面会恢复上次书籍章节，保持音色、种子及输出配置不变，再点击开始继续。已质检并持久化的语料不会重复生成，尚未持久化的在途行不保证保留。

### 2026-12-24 独占 GPU 受控 EOS 验证（停服务后执行）

真实 GPU 使用相同 96 句人工合成文本、B32、15% 预留、seed42、测试专属 cap120（每16句中的长句故意触顶，仅测试不改生产上限），两个臂独立进程与 TEMP 数据。旧臂实际确认六个 cap 索引 15/31/47/63/79/95，整个 refill 窗口重跑普通批，再重跑官方路径，再 bisect；采样官方低谷16–21%、图阶段约99%，最高采样显存12927MiB（剩3071MiB）。四分钟仍未完成，241.06秒时仅终止隔离测试父子进程；该数字包含初始化，是进程时间下界，不能当完整合成时间或计算精确倍数加速。新臂实测合成墙钟6.878秒（不含初始化），一次96句调用；90句真实 QC 通过、非EOS 6句恰为上述索引、其他质量失败0、拒绝行无有效PCM。90段的连续时间轴逐样本核验无重叠、无空位（测试拼接，不是书库标点停顿），末尾3784320样本/157.68秒。refill64，Graph hit 1/1，fallback0、downgrades0、official cap0，ready Prefill2次、256图172帧，平均有效batch11.459、有效帧35.8103%；KV valid/slot 2691/5504，按合成墙钟约391.27 valid frames/s，合格13.086句/s。Torch峰值保留8126MiB，新臂驱动采样最高10115MiB（尚余5883MiB），合成采样97%/99%/60%，结束后GPU空闲，未写入真实书库。旧臂未完整结束，不能声称完整 A/B 提升百分比，也不能把测试短文本速率套入整书。


### 实际硬失败集中重试（2026-12-24）

```mermaid
flowchart TD
  A["全书批量：按模型/seed/采样/markup/采样率分配置"] --> B["所有配置逐一首轮；相同配置内部连续补位"]
  B --> C{"已有正式语料或合格checkpoint？"}
  C -- 是 --> D["复用；清除残留失败记录"]
  C -- 否 --> E{"相同片段已经实际硬失败？"}
  E -- 是 --> F["首轮略过，尾部再处理"]
  E -- 否 --> G["GPU合成+QC"]
  G -- 合格 --> H["正常异步压缩入SQL checkpoint"]
  G -- "QC通过但偏慢" --> I["原slow候选择优策略"]
  G -- "hard/EOS/cap" --> J["仅记录已实际失败的身份/seed/次数/原因"]
  D --> K{"所有配置首轮结束？"}
  F --> K
  H --> K
  I --> K
  J --> K
  K -- 否 --> B
  K -- 是 --> L["根据实际失败位置构建临时尾窗口；配置隔离/seed+长度排序"]
  L --> M{"重试通过或耗尽预算？"}
  M -- 通过 --> N["成功持久checkpoint后清除实际失败记录"]
  M -- "未通过且尚有预算" --> O["更新已发生失败；下一尾轮"]
  O --> L
  M -- "耗尽预算" --> P["同一事务：发布最终质检失败、清除待重试记录"]
  N --> Q["仅全部片段齐备时发布朗读块"]
  P --> Q
```

- **作用域**：完整书籍批量任务。单句直播、独立单书任务、用户手动勾选失败句重试维持原即时策略。首轮 QC 通过但语速偏慢仍走原 slow 择优，不改变质量阈值。超长非法输入仍立即报告，不进入 GPU retry。
- **只记录实际尝试**：SQLite `retry_failures` 只在发生硬失败后写入，身份由 checkpoint scope、章节/块、group hash、config key、句段位置、part key组成，记录实际 seed 历史、原重试预算、原因/指标。未尝试的新句不写计划表；尾部窗口是内存临时列表。同文别名保留各实际位置；同配置、语义键、seed历史和剩余预算一致时才复用重试结果。
- **触发与预算**：全部配置首轮结束后才开始尾部；不同配置隔离，各自按下一 seed 和长度调度，稀疏尾窗口由现有字符窗口扩至最多4倍、2,000,000字上限，保持GPU批大小/显存和Graph安全约束。原 `NOVEL_TTS_QC_SEED_RETRIES` 不变，默认2即初次失败加最多2次重试（尝试3次）。硬失败重试如果产出合格但偏慢，仍用剩余原预算择优，有序停止保存已找到的最佳合格候选。
- **一致性**：开启上下文自动标注的完整批量任务，首尾轮都使用原章真实前后相邻句，避免稀疏尾窗口或已缓存块省略导致情绪标签/part key变化；章界不伪造邻句。无自动标注的常用Qwen配置不改变规则。少量旧窗口边缘标签可能因此校正并产生新缓存键，旧资产不删除、不覆盖；直播、手动重试、独立单书行为不变。尾阶段严格校验真实失败身份，不匹配报错而非假完成。
- **停止/异常**：正式 checkpoint 持久成功后才能清除残留失败；最终失败和对应 pending 删除在同一个 `BEGIN IMMEDIATE` 事务内，重放同终态不会重复计数。停止时保留实际失败，不提前进入终态。下次扫描实际 checkpoint 后先处理新句，再回放实际失败；不重算已持久合格片段。骤然断电发生在 GPU 结果与持久提交之间的未提交音频仍可能重新生成，不能声称能恢复未写入结果。尾部重复读取已有 checkpoint 不重复累计成功字符/句数；未经终态解释却未发布齐所有块，不允许任务显示完成。
- **看板**：`/api/v1/reader/jobs/active` batch 字段 `retry_phase=first_pass|retry|idle`，`retry_pending`（选定范围实际未解决失败句段数），`retry_attempted`（本次任务尾部实际逻辑句段尝试数，含共享别名，不等于物理GPU行数；跨配置累计）。停止后 phase idle 但 pending 保留，失败不计合格进度。实际失败和清理时只更新内存字段，摘要在窗口边界保存，不在逐帧路径统计。

| 实现路径（以符号为准） | 职责 |
|---|---|
| `services/failure_store.py:RetryFailures, record` | 实际失败存储、按书块索引、批量事务、终态原子转移 |
| `services/synth.py:synthesize_groups_streaming, defer_hard, report_exhausted, batch_seed` | 首尾轮过滤、实际seed、已有checkpoint清理、终态预算判断 |
| `services/synth.py:_retry_failed_pieces` | 保持慢候选择优，尾部有序停止保留最佳有效候选 |
| `services/library.py:_run_batch, _run_contexts, _public_batch` | 全任务所有配置先首轮后尾部，真实上下文，不虚报完成和统计 |

**验证**：隔离 TEMP 业务入口 mock 测试覆盖跨书、多窗口固定B32、同文别名、结构化partial EOS/cap、暂停/重开、预算耗尽、正常checkpoint不重算；SQLite触发器故障注入证明终态INSERT后DELETE异常会一起回滚，重放同终态attempts/retry_count/occurrences不重复；有效慢候选中途停止保留最佳已合格值。针对本次调度未额外启动GPU合成真实书，性能应在业务任务中结合首轮/尾部耗时、有效帧和实际吞吐评估。


**真机小型综合验证（2026-12-24）**：正式8111停止，无生产数据写入，`scripts/benchmark_tail_retry.py --confirm-offline` 使用独立 TEMP、RTX5070 Ti、真实 Qwen3-TTS 0.6B、B32、4变体、Opus 24kbps、显存保留15%。92条合成用例/2本/2个seed配置；首轮cap120、尾轮cap240，刻意注入两条首轮hard QC失败（其他QC为真实）。本轮没有出现真实EOS触顶；真实EOS收敛另见此前96句A/B。总耗时25.853s（含加载），8次首轮调用全部完成后2次尾轮调用，真实成功句不重算，尾重试2/2通过；46/46块发布、待重试0、终态失败0、无重复发布、无.part。PyTorch peak reserved 7474 MiB，结束时free8379/total16275 MiB；有效帧85.29/s，有效率16.81%，有效槽5.38。本样本刻意稀疏且按variant/配置分组，并非B32满载吞吐基准，不能与先前96句连续补位压力测试的帧率直接比较。完整测试出口：`tests.test_tail_retry_markup_config_review` 独立5项及相关59项CPU/mock均通过。

### 正式批量长任务 RTF 目标验收（2026-12-24）

**真实 GPU / 已验证历史基线（逐条编码，后续批8复验见末节）**：此次不缩短生成上限、不注入失败、不降低质检或显存保留，不使用原有语料作为吞吐分母。独占停服窗口进行，三本虚构书、各两章，576 句（512 条不同正文 + 8 个常用短句各重复 8 次），17,833 字；句长均值 30.96、P50 30、P95 67.25、P99 73.25、最大 79 字，≤10 字 144 句、11–40 字 224 句、>40 字 208 句。输入 SHA256 `4a85953e4d8d78ec1a4a7a55326edfeded66ed40173ede60486974050cd0b4d4`。正式库入口 `library.register → library.start_batch_job → _run_batch → _run_contexts → synthesize_groups_streaming → 共享池 checkpoint → manifest/summary`，非直接模型短样本。默认字符窗口 0（整任务），实际 seed/补位拆为 8 个引擎窗口，不为凑测试缩短业务窗口。

配置：RTX 5070 Ti / CustomVoice 0.6b / Vivian / seed42（4 变体按 seed42–45 调度）/ 24 kHz / Opus 24kbps / B32 / Graph 帧预算 40,000 / continuous + REAL_EOS / 4 包补位、EOS 检测间隔 4；15% 显存预留，CUDA 安全线 2,442 MiB；两个编码工人、64 片/32MiB 有界队列；原 QC hard/slow 预算保持 2。只读使用本地模型权重，临时书、语料、失败索引及缓存均在系统 TEMP；实际墙钟以任务入口到 generation_busy=false 为准，含调度/QC/持久化，后置全量校验不计入。

```mermaid
flowchart LR
    A["8111停止；隔离TEMP空库；CUDA显存准入"] --> B{"符合安全条件？"}
    B -- 否 --> Z["不开始压测"]
    B -- 是 --> C["加载并实际预热（单列秒数）"]
    C --> D["注册三本原创书；同配置全局排队；正式batch入口"]
    D --> E["Graph推理 → 真实QC → 异步Opus/校验/短SQL事务"]
    E --> F{"真实状态结束？"}
    F -- 否 --> E
    F -- 是 --> G["逐清单检查summary、引用、实际PCM采样数及时间轴"]
    G --> H{"新合格唯一资产RTF < 0.05 且质量/安全通过？"}
    H -- 是 --> I["接受当前配置，不因估计盲目增大Batch"]
    H -- 否 --> J["定位真实耗时阶段，保持同负载/质量/安全复测"]
```

| 指标 | 实测 | 说明 |
|:---|---:|:---|
| 真实新合格唯一资产 | 542 条 / 4,565.68 秒 | SQLite 空库，按实际发布资产 ID 去重的精确采样数；不计重复引用 |
| 完整逻辑句 / 书 / 发布块 | 576/576；3/3；60/60 | 34 条同批共享引用；0 历史命中；逻辑音频 4,612.48 秒单列 |
| 模型引擎真实墙时及 RTF | 117.507 秒 / **0.025737** | 每次真实引擎调用墙时之和，包含解码、引擎内降级/重试若发生；分母新资产时长，不计 QC/SQL 墙时 |
| 热态完整端到端及 RTF | 146.883 秒 / **0.032171** | 正式 batch 完整流程；0.05 门槛通过，较目标低 35.66% |
| 真实首次预热 | 23.531 秒 | 实际加载及合成预热，独立计时；不是无预热首次点击路径的直接测量 |
| 预热 + 完整任务及 RTF | 170.414 秒 / **0.037325** | 同次实测两个实际阶段相加，含启动口径仍小于 0.05 |
| 逻辑音频口径 RTF | 0.031845 | 仅展示，不用于目标验收，避免重复引用虚增音频分母 |
| QC / tail | 542/542 合格；0 尾重试 / 0 最终失败 / 0 未处理失败 | 无人为失败注入；有失败的真实性另见独立尾重试与EOS验收 |
| 图补位与有效帧 | 8 窗，8 replay；512 申请/准入，384 实际补位；57,071/88,128 有效帧 64.76%，有效槽 20.72/32 | 0 fallback、0 降级、Graph/Official EOS cap 均 0 |
| 显存 / 驱动 | Torch峰 reserved 9,576 MiB；驱动2秒采样最低 free 4,608 MiB；GPU利用均值75.85%，≥90%样本占67.61% | 安全线2,442 MiB未触发；采样最低并非绝对瞬时最小值，不等同SM占用或显存带宽 |
| Talker / SubTalker / GPU解码 | 15.952 / 18.482 ms/采样步；解码17.303 秒，解码 RTF 0.003790，CUDA Event解码 RTF 0.003746 | 173/2,754步（约6.28%）实际Event采样；SubTalker整帧含采样/Embedding辅助，非全Transformer前向 |
| KV/动态容量 | 256档 2,451步；512档59步；1024档244步；切换8次、降档2次 | 有效上下文/KV容量估算比21.61%，不是显存带宽；EOS检测572次、补位检查439次 |
| 资产 / 断点 | 542个资产，576个有效引用，12,990,652字节Opus BLOB；0 pending_refs、0 staged、0 .part | 每个最终清单与summary一致，逐块实际解码PCM验证采样率、采样数、有限值及整数时间轴，所有句位置无重复 |

**当前卡点有实际证据，而非再猜测GPU负载。** 四个主 128 句窗总 76.45s / 4,033.12s 音频，RTF 0.01896；四个按变体 seed 尾窗仅 8/8/10/4 个长句，总 41.06s / 532.56s 音频，RTF 0.07710。主窗贡献约 88.34% 新音频，短小尾窗却消耗约 34.94% 引擎墙时；固定物理 B32 下不足32槽的长句尾包效率低，不应误认为连续补位整体失效。合成后有界编码队列水位触达64片、32MiB，生产者实际等待 20.155 秒（整任务墙的13.72%）。压缩累计49.862秒、解码校验23.526秒、SQL事务3.352秒，两个工人并发并可与GPU重叠；不可把累计服务时间相加作为任务墙。writer队列峰18，writer忙1.721秒，组装0.112秒、清单发布0.642秒、真正writer队列阻塞约0.001秒。当前长任务 RTF 已满足 0.05，保持正式B32、15%预留、真实QC与2工人；不为显示更高GPU占用降低安全余量或强行改变生产参数。看板仍应分开观察末包占用、有效帧、编码反压及全任务新音频吞吐。

**复测入口**：[`scripts/benchmark_long_rtf.py`](../scripts/benchmark_long_rtf.py)，需要用户已授权且正式服务确实停止，使用新建系统 TEMP 子目录（不可用生产data目录）。后续脚本默认使用现行批8和可用RAM限额；复现本节旧逐条64/32MiB时额外传 `--codec-batch-size 1 --queue-items 64 --queue-mib 32`。脚本在真实任务前做端口/marker、CUDA可用显存与空池校验；运行时2秒采样驱动、4秒采样看板，显存低于保留线附近或超时请求有序停止。Windows PowerShell 示例：

```powershell
$bench = Join-Path $env:TEMP ('ebook-rtf-' + [guid]::NewGuid())
New-Item -ItemType Directory -Path $bench | Out-Null
.\.venv\Scripts\python.exe -X utf8 -B scripts/benchmark_long_rtf.py --folder $bench --confirm-offline
```
实际原始报告、驱动/看板遥测、合格清单、原始测试脚本与输入在系统TEMP `ebook-ultra-long-1bec1043-38e8-428a-a6a8-f61dd384f5a1/report.json`；原始测试进程exit0。独立CPU回归与真实GPU本节分开验证。代码定位：[`services/library.py:start_batch_job, _run_batch, _run_contexts`](../synthesis/src/novel_tts/services/library.py)、[`services/synth.py:synthesize_groups_streaming, _safe_slot`](../synthesis/src/novel_tts/services/synth.py)、[`engines/qwen3tts.py:_run_chunked_batches`](../synthesis/src/novel_tts/engines/qwen3tts.py)、[`services/asset_pool.py:AssetPool.stats`](../synthesis/src/novel_tts/services/asset_pool.py)、[`engines/performance.py:record, snapshot`](../synthesis/src/novel_tts/engines/performance.py)。本次为一轮真实长任务，不外推为所有书、所有语音或未知WDDM共享显存条件的绝对保证。


### 句级压缩批处理与正常背压消除：现场定位及真实 CPU 突发验收（2026-12-24）

**现行实现 / 已验证隔离压测**：正常情况下尽量实现上游GPU不停等CPU，而非删除容量保护。原64片/32MiB队列、2编码工人、逐句独立FFmpeg压缩/验证、逐片SQL事务，保留单句兼容入口；本次仅完整书籍批量任务采用独立Opus多流合批、短事务合批、适度有界RAM缓冲。直播、手动重试、独立单书维持原低延迟逐条策略，所有原QC、采样率、码率、语料哈希、独立容器与引用语义均不变。

#### 现场定位，不把累计服务时间当墙钟

对运行中的8111仅做只读API和nvidia-smi同步采样。累计快照505.24秒：真实生产者等待153.72秒（30.4%）；5864个新资产Opus编码268.127秒（45.72ms/资产）、10098片校验210.026秒（20.8ms/片）、10098次SQL短事务45.093秒（4.47ms/片），累计持久服务550.278秒；SQL约占8.2%，编码与校验的每句子进程及文件创建才是主要代价。CPU两工人累计阶段可能重叠，禁止直接相加作GPU等待或整任务耗时。

23:18:08–23:18:31现场25次约1秒同步采样：`checkpoint_wait` 7次全部GPU 0%且未提交64/64；`engine_qc` 18次平均89.6%，14次≥90%。在三次周期里，GPU忙时已持久未消费可达到64（不是数据库迟滞）；引擎刚返回时新结果填满队列，GPU降至0%直到有槽消费，随后98–99%继续。实测23.27秒窗口新增315真实提交、容量等待增长6.17秒（约26.5%）；无新增Graph回退、显存降级或EOS上限。报告TEMP `ebook-live-phase-a7aa0703-94c6-4fc7-8f9e-5b5d20c6a172/samples.json`。该现场证据解释周期性空闲，不代表利用率低一定由同一种原因导致。

```mermaid
flowchart TD
    A["GPU完成窗口；原QC通过"] --> B{"CPU RAM/片数/字节可准入？"}
    B -- 是 --> C["预留并复制独立PCM，聚合最多8个leader"]
    B -- 否 --> D["优先提交暂存包；等待实际持久结果释放所有权；低RAM先排空"]
    D --> B
    C --> E{"8个 / 80ms / 窗口末 / 停止 / 容量边界？"}
    E -- 否 --> C
    E -- 是 --> F["查询真实已持久断点和可验证资产；找出新资产"]
    F --> G["一次FFmpeg多输入多输出，独立Opus容器/独立编码器状态"]
    G --> H["一次FFmpeg多输出解码，逐条采样数/率/PCM哈希验证"]
    H -- 批进程失败 --> I["原逐条真实编码验证，隔离实际失败"]
    H -- 通过 --> J["最多8行短SQLite事务：压缩BLOB + 资产 + 精确位置引用"]
    I --> J
    J -- 可归因冲突 --> K["整事务回滚；原逐条事务隔离，保留其它真实好项"]
    J -- 成功 --> L["提交后返回各独立meta；alias只追加真实引用"]
    K --> L
    L --> M["主线程消费，完整块发布；释放对应pending"]
    D -- RAM严重不足或系统写入故障 --> N["显式错误/停止，不假成功，不删除已提交素材"]
```

#### 触发条件与安全边界

| 判定 | 动作 |
|---|---|
| 完整批量任务且 `NOVEL_TTS_CHECKPOINT_BATCH_SIZE > 1`（默认8，硬范围1–8） | 组包的是独立leader而非10句阅读块；同PCM alias只编码/验证一个独立资产，再合批写引用。每个新输入单独WAV、一一精确映射、Opus独立编码状态、同`libopus`/24kbps/VBR参数，一次最多8个输入/8个独立输出。批量解码始终原FFmpeg单声道24kHz PCM16路径，不能用不同解码器假定近似哈希相等。 |
| 达8 leader、80ms残包超时（`NOVEL_TTS_CHECKPOINT_BATCH_WAIT_MS` 10–500ms）、窗口末、容量边界或停止 | 有界包立即提交。实际定时器在无后续enqueue也冲刷；过期timer不误提交新包。暂存、运行中、已持久未消费均持续计入任务/片/PCM字节，不能隐藏队列压力。 |
| 可用物理RAM≥8GiB / 4–8GiB / <4GiB或无法采样 | 开始完整批量任务默认256片/128MiB、128片/64MiB、64片/32MiB。显式环境变量 `NOVEL_TTS_CHECKPOINT_QUEUE_ITEMS` / `NOVEL_TTS_CHECKPOINT_QUEUE_MIB` 可限流但硬上限256/128MiB。非批量默认64/32MiB。 |
| 运行中每2秒RAM观察 | 降至<8GiB/4GiB/2GiB时有效字节准入水位立即收紧到64/32/8MiB（不超过配置硬限），既有在途所有权不丢弃，先等真实完成/消费。恢复扩大需3次稳定样本、512MiB滞回，避免反复跳变。低于max(512MiB, 当前PCM四倍)先排空重测仍不足则明确MemoryError；合法单句可超过降低后的软字节水位，但仅独占、绝对RAM检查通过才允许。库写满/IO系统异常不能虚报成功或取消已提交数据。 |
| SQLite / 编码 | 压缩及逐条全量解码验证在BEGIN IMMEDIATE之外。每事务最多8个真实位置、严格预检查与事务内重新确认immutable asset、owner/generation、config/part key、seed/variant、引用。整事务回滚不返回成功meta；可归因约束冲突才逐条隔离；系统性数据库错误传播。已合格但尚未提交因骤然断电可以重算；已提交精确checkpoint不可重算或丢失。 |
| 正常完成或有序停止 | 已QC合格的暂存包也必须提交并释放所有权；停止/异常时已持久断点留作真实恢复，未完整块不发布假音频。容量背压和最后正常收尾等待分别统计，不能以最后2秒必要写盘判断GPU被长期节流。 |

#### 真实编码及事务一致性验收

24条人工数值PCM（共57.884秒，包含任意非20ms对齐的精确采样数）采用原版FFmpeg逐条压缩/解码与多输入多独立输出A/B。逐条48个子进程、合批2/4/8分别24/12/6个；所有24条Opus有效包逐包一致，所有解码PCM逐采样一致（不仅时长相同）。压缩+解码验证累计墙时2,077.78ms→1431.57/740.62/478.18ms；合批8含输入WAV与输出核对约559.81ms。另测 in-process PyAV 16条：编码包16/16一致、解码有3条差1个PCM量化级，故**不采用替换解码器或放宽旧哈希校验**。 补测32条精确同PCM的8/16/32多流对照：全批完成680.3/503.1/407.9ms，单包返回约165–177/246–257/408ms，均逐包与PCM全相同。32纯CPU吞吐更高，但单包首批结果延迟与失败隔离域更大；批8已经在相符GPU突发负载中消除全部容量等待，保持2工人/8流不盲目加大。报告TEMP `ebook-codec-8-16-32-b4af1bf9-ce61-4504-aa1b-01cff7561048/report.json`。真实记录TEMP `ebook-codec-batch-743f8f75-d22d-4078-8233-c5e23cce047c/batch-codec-report.json`。

#### 正式入口的CPU突发同负载三档（GPU模拟，真实Opus/验证/SQL/清单）

低优先级独立进程，正式 `library.register → start_batch_job → _run_batch → synthesize_groups_streaming → PendingEncoder → AssetPool`，模拟相符的GPU主窗每5.5秒125–128个物理句；三本576逻辑片/512个不同合格PCM、64跨书alias，4语料变体、不访问生产语料或GPU。三档使用完全同一数值PCM，用mock引擎和QC结果固定模拟，**不是新真实GPU RTF或声音主观质量试验**。编码/解码校验、事务、引用、清单均真实执行，所有三档独立资产/解码哈希指纹相同：`091493a444a1121cf4d37cb79ceffaf0a6e04f158edc4d9a9cd5fc93beb7d70c`。

| 指标 | 原逐条+64片32MiB | 批8+64片32MiB | 批8+256片128MiB |
|---|---:|---:|---:|
| 完整任务墙时 | 41.320s | 29.504s | **25.292s**（−38.8%） |
| 真正上游容量等待 | 15.157s | 5.414s | **0.000s** |
| 必要正常收尾 | 3.366s | 0.990s | 2.154s |
| 四个主窗真实CPU逻辑提交速率 | 18.8–20.3片/s | 54.1–70.2片/s | **56.3–71.9片/s** |
| 窗口CPU持续服务墙时 | 6.93–7.64s | 2.01–2.61s | 1.96–2.56s |
| 队列实测峰片数 / PCM MiB | 64 / 12.02 | 64 / 11.78 | 149 / **23.62**（硬限128） |
| 压缩累计墙时 | 28.739s | 8.010s | 8.284s |
| 解码校验累计墙时（含alias） | 23.558s | 6.978s | 6.641s |
| SQL事务累计墙时 | 3.567s | 0.792s | 0.745s |
| 实际多流压缩批数 / 覆盖新资产 | 0 / 0 | 66 / 508 | 66 / 512 |
| 批事务数 / 实际批事务行 | 0 / 0 | 74 / 571 | 74 / 575 |
| 生产 / 持久 / 消费 | 576/576/576 | 576/576/576 | 576/576/576 |
| 唯一资产 / 引用 / 未发布引用 | 512/576/0 | 512/576/0 | 512/576/0 |
| 实际Opus BLOB字节总数 | 2,791,902 | 2,791,902 | 2,791,902 |

三档都退出0、无 `.part`、无任何质量或事务回退。在新档5.4–5.54秒模拟GPU间隔内，CPU仅约1.96–2.56秒完成整次真实写入，下一窗无需为容量等待；改进不是只靠提高缓冲掩盖持续不足。峰值仅23.62MiB，本机约31.84GiB物理RAM、可用约12.78GiB，128MiB上限约为该可用量1%。**不启用磁盘PCM缓冲**：当前真实CPU回放已消除循环容量背压，额外裸PCM写盘/回读会增加I/O及断电恢复复杂度。保留安全背压：若运行中10秒真实容量等待持续出现，先检查实际提交率、批填充与批失败、空闲RAM和卡点，不能无限增RAM或把尚未持久的音频当完成；现有结果不保证任意负载无限长均为零。真实生产GPU是否持续零容量等待需在可安全重启、同负载实测时验收，不伪称已验证线上零背压。

回归：[tests/test_checkpoint_batch_codec.py](../tests/test_checkpoint_batch_codec.py) 覆盖独立容器/解码PCM一致、重复引用、批SQL故障整事务回滚和实际失败恢复、批进程失败逐条核实、无下一次enqueue时残包定时器冲刷、运行时RAM收紧排空而不丢数据、真实等待采样。复测脚本 [scripts/benchmark_checkpoint_bursts.py](../scripts/benchmark_checkpoint_bursts.py)，每档须单独新建系统TEMP子目录，禁用GPU、不访问真实书库。实测报告及精确CPU负载构造脚本：TEMP `ebook-cpu-burst-e4317a61-4fa5-4484-9e79-a2ed5ae82618/{old,batch8,batch8ram}/report.json`。

代码定位：[`services/checkpoint_adapter.py:PendingEncoder,submit_batched,_timer_flush,wait_capacity`](../synthesis/src/novel_tts/services/checkpoint_adapter.py)（有界RAM、动态水位及独立定时包），[`platform/audio.py:encode_verify_opus_batch`](../synthesis/src/novel_tts/platform/audio.py)（多输入多独立输出编码/全量PCM验证），[`services/asset_pool.py:_prepare_checkpoint,_commit_checkpoint,checkpoint_put_many`](../synthesis/src/novel_tts/services/asset_pool.py)（准备与提交分离、事务和错误隔离），[`services/synth.py:synthesize_groups_streaming,commit_shared,persist_checkpoint_batch`](../synthesis/src/novel_tts/services/synth.py)（真实入口和alias扇出），[`engines/performance.py:checkpoint_queue_state,_checkpoint_snapshot_locked`](../synthesis/src/novel_tts/engines/performance.py)（实际10秒容量等待区间及当前正在等待部分；`capacity_wait_ms` vs `drain_wait_ms`；合批执行实际 `calls/items/elapsed_ms` 子集不与总阶段重复相加）。


#### 隔离真实Qwen GPU复验：同576句达到0容量背压（2026-12-24）

用户确认停止当前正式任务后，先验证原任务已产出=提交=消费23,271片、未提交0、待消费0、写入失败0；正式8111停止，再以独立TEMP空库运行实际 `scripts/benchmark_long_rtf.py`。重用先前完全相同576句/三本书/17,833字/SHA `4a85953e4d8d78ec1a4a7a55326edfeded66ed40173ede60486974050cd0b4d4`。真实RTX 5070 Ti、Qwen3-TTS CustomVoice 0.6b、Vivian、B32、4变体、Graph 40,000、15%显存预留、Opus24kbps/24kHz、原QC与模型参数不动。本轮批8，2工人，自动RAM准入256片/128MiB。测试过程实际GPU采样每2秒、管线每4秒；后置完整PCM/manifest/summaries校验不计GPU/任务墙时。

| 指标 | 旧逐条（长任务基线） | 新批8 + 自适应RAM |
|---|---:|---:|
| 实际新合格音频秒 / 独立资产 | 4565.68 / 542 | **4565.68 / 542** |
| 全部逻辑句 / 清单块 / 有效引用 | 576 / 60 / 576 | 576 / 60 / 576 |
| 热态整任务墙 / 严格新音频RTF | 146.883s / 0.032171 | **142.670s / 0.031248**（−2.87%） |
| 引擎实际墙 / RTF | 117.507s / 0.025737 | 131.005s / 0.028693 |
| 实际预热 + 热态任务RTF | 0.037325 | **0.036466**，小于0.05验收线 |
| GPU容量背压与正常收尾 | 原合计持久等待20.155s，旧版未拆分 | **真实容量等待0.000ms；正常收尾318.345ms** |
| GPU利用率驱动采样均值 / ≥90%占比 | 75.85% / 67.61% | **88.10% / 78.26%** |
| 有效帧率 / 实际补位 / Graph回退 | 64.76% / 384 / 0 | 64.76% / 384 / 0 |
| 真正Opus压缩累计墙时 | 49.862s | 19.503s（−60.9%） |
| 全量解码校验累计墙时 | 23.526s | 8.955s（−61.9%） |
| SQLite短事务累计墙时 | 3.352s | 1.450s（−56.8%） |
| 实际独立压缩批数 / 覆盖资产 | 0 / 0（542逐条） | 116 / 539（其余3独立单条） |
| 实际批事务数 / 覆盖引用 | 0 / 0（576逐片） | 121 / 571（其余5单条） |
| 队列真实峰 / PCM峰 | 64片 / 32.0MiB | 71片 / **51.0MiB**（适度扩容有实际作用） |
| 显存安全 | Torch峰reserved9576MiB；最低驱动free4608MiB | Torch峰reserved9576MiB；最低驱动free4331MiB，仍高于2442MiB安全线 |
| QC / EOS / 共享池 | 542通过、0终态失败、0待提交、0待消费、0 EOS cap、0 .part | **全部相同** |

对两个独立真实GPU试验SQLite资产按 `(id, raw_hash, decoded_hash, partial_hash, count)` 排序进行只读逐条比较，542/542 完全相同；完整指纹均为 `c787ecc50f710da1fd802f2f851a2c6ac7a044039e98d5b9dfc71e08b79eb3b1`，576引用、0 pending，Opus BLOB总字节均12,990,652。不是仅凭抽样音质主观判断。当前压缩/事务批处理未改变新语料PCM、独立资产或引用，也无需重新生成旧合格语料。

真实长任务达到容量背压0且GPU忙占比提升；与前次热态比较实际整体时间改善2.87%，**不把旧累计等待全部换算为节省墙时**。本轮模型实际GPU Event采样 Talker 15.95→17.93ms/步、SubTalker18.48→20.45ms/步，单轮引擎墙时偏高13.50秒；模型推理算法未改，不能依据单次实测认定根因。真实CPU服务速率提升和零容量等待有独立CPU突发对照、现场采样和新真实GPU试验三类证据。保持2编码工人、批8及RAM安全边界，不启动磁盘PCM二级缓存，不声称任意未知长书负载均永久零等待。若正式运行连续多个10秒窗口出现真实容量等待且未提交队列增长，先用实际CPU提交率/批填充/失败/可用RAM定位瓶颈，同输入实测后再调整。正常任务最后必要冲刷及历史累计等待不算上游实时背压。

最终CPU相关回归86项：85通过、1条件跳过、exit0，新增7项包含独立Opus及SQL批事务故障、系统磁盘满不循环重试、正式流式入口真实合批、残包定时与低RAM排空；页面7项JS+4项Python回归独立通过。新版真实GPU脚本进程exit0，真实服务数据未写入；原始新试验报告TEMP `ebook-real-batch8-rtf-c57f68c4-ed26-4432-a23d-22a161540d0d/report.json`。旧同输入基线报告见上节原始TEMP。恢复正式服务/用户任务由用户已授权的主流程协调，本文只记录上述确已完成的独立验收。



### 共享池统计：批量看板取快照，管理页保留精确审计（2026-12-25）

```mermaid
flowchart TD
 A["/tts/batch 展开诊断"] --> B["GET /api/v1/reader/pool/stats/summary"]
 B --> C{"已有当前语料库的快照？"}
 C -->|是| D["立即返回样本和采样时间；满30秒才后台刷新"]
 C -->|否| E["返回 available=false，不把未知写为0"]
 D --> F{"需要刷新且没有后台读者？"}
 E --> F
 F -->|是| G["只读 SQLite 一次取计数与压缩字节；不读音频、引用树或播放缓存"]
 G -->|成功| H["替换快照"]
 G -->|失败| I["保留上次快照，标为陈旧，10秒后可重试"]
 F -->|否| J["等待下一次已有页面轮询，不启动第二个读者"]
 K["管理页按需查询 /pool/stats"] --> L["精确统计引用、待完成块、可回收空间；不运行回收"]
```

| 读数 | 口径与边界 |
|---|---|
| assets / references | 独立句级资产数 / 已发布的出现位置引用数；一个资产可以有多个引用 |
| pending_chunks / pending_refs | 仍由未完成块持有的断点块数 / 片段引用数，不计入正式引用 |
| bytes / db_physical_bytes | packs 中压缩数据的总字节；数据库主文件与 WAL 的文件大小快照，不能与 BLOB 字节相加 |
| available / sampled_at / age_sec | 当前库是否已有成功样本 / 采样完成的 Unix 秒数 / 样本年龄秒数。库确实不存在时计数为 0，不创建空库；首次未完成、读取出错却从未有过成功样本时没有计数字段 |
| stale / refreshing / refresh_failed | 样本已逾 30 秒、未知或读取失败 / 同池唯一读者正在刷新 / 上次读取失败。路径变更不带出旧库样本；不因每个句级写入而频繁失效 |
| 不包含的统计 | 快接口不宣称知道节省、可回收、仅断点占用、播放缓存大小。不要用缺失字段补 0；需要精确值调用原审计接口 |

实现入口：[api/reader.py 的 pool_stats_summary](../synthesis/src/novel_tts/api/reader.py#L45) → [pool_corpus.dashboard_stats](../synthesis/src/novel_tts/services/pool_corpus.py#L297) → [pool_summary.DashboardSnapshot.get / _refresh](../synthesis/src/novel_tts/services/pool_summary.py#L51) → [read_counts](../synthesis/src/novel_tts/services/pool_summary.py#L18)。只读连接；每次后台采样仅一条 SQL 获取六个同快照指标，随后 stat 两个文件。所有完备的逻辑/物理审计字段仍由 [asset_pool.AssetPool.stats](../synthesis/src/novel_tts/services/asset_pool.py#L840) 提供，不修改 GC 条件。既有库在正常初始化时幂等增加 [assets(pack,id)、packs(bytes) 覆盖索引](../synthesis/src/novel_tts/services/asset_pool.py#L79)，不改语料或引用。前者将逐包找资产由相关子查询全表扫描改为索引查找；后者让总压缩大小走窄索引，而不必扫描装有音频的主表页。

**隔离验证：** Windows 用户机，系统临时 SQLite/WAL 库，20,000 包、20,000 个资产、20,000 条正式引用，每包 64 个占位字节。未使用正式语料、未启动模型。

| 指标 | 结果 |
|---|---|
| 同一精确「已引用数据字节」查询 | 旧计划 `SCAN a`，运行 650 ms 主动中断（不是完整耗时）；新计划 `SEARCH a USING COVERING INDEX assets_pack_id (pack=?)`，11.24 ms，答 1,280,000 B |
| 加索引后完整审计 / 轻量只读 SQL 快照 | 3 次分别 71.81/80.84/87.26 ms 和 3.18/2.21/2.96 ms；两边资产、引用、压缩总量一致。首次不是清空操作系统页缓存的冷读 |
| 快照服务函数返回 | 初次冷缓存请求 0.793 ms（尚无样本，后台开始采样）；另一连接持有写事务时，8 个并发读者共 200 次热调用 P50 0.0104 ms、P95 0.0319 ms，不含 HTTP 传输和页面渲染 |
| 索引成本 | 临时库一次建索引 16.35 ms；每千项插入同事务且不含提交，3 次中位数 5.93 → 7.50 ms。此数据不能代替真实音频写入压测或证明整书提速 |

复核：[test_pool_dashboard_stats.py](../tests/test_pool_dashboard_stats.py)。覆盖缺库不写盘、合法 0、已提交/未提交事务隔离、混合正式/断点计数与精确审计、重开迁移保留 BLOB、并发单飞、过期读旧、失败重试和切换数据根目录。统计修复消除了看板定期启动重审计的路径，不能据此断言 GPU 利用率的低谷由 SQL 造成。

## CPU 质检异步交接：消除每个推理窗口的串行空档（2026-12-25）

### 现场证据与真正卡点

新压缩/批提交版本运行中做了 80 秒、约 1 秒一次 GPU 实际采样，GPU 均值 80.31%，≥90% 为 50/80，低于 50% 为 12/80，≤10% 为 10/80（含三次 0%）。12 个低谷两两对应 6 次 128 句连续补位窗口返回，CPU 正在逐句 QC/交接；当时压缩队列仅约 12–30 MiB、256/128 MiB 配额未满，容量背压和收尾等待均没有增加，历史检索次数没有增加，下一窗口随即恢复 94–99%。不是 Graph 降级、显存不足或压缩背压复发。引擎仍按既有 B32、连续补位及 EOS 检查运行。

旧 QC 对同一音频的 80ms 帧（40ms hop）为重复度、边缘静音/噪声分别计算相同 FFT，再按 lag 逐帧 Python 循环求最长连续 True。复用一次相同特征矩阵，按 False 位置计算连续 True 长度；不调整任何 QC 阈值、指标、语速政策或缓存版本。隔离以此前真实 Qwen 合成资产（解码后的固定输入；不读取生产语料）按长度分层取 128 句、1079.92 秒，低优先级 ABBA：FFT 次数 256→128，QC 窗墙时中位 2.496→1.581 秒（约 −36.7%；生产任务运行中 CPU 资源有波动，不冒称整机收益）。128/128 完整 QualityReport JSON 逐字一致；另外 160 组空音频、短帧、长句、重复、静音、饱和值、NaN/Inf 及检查开关组合一致。

### 实际异步流程及所有权

```mermaid
flowchart TD
    A[断点、历史、别名、语音配置、seed 静态计划] --> G[唯一 GPU 生产者：现有引擎连续补位]
    G --> R[返回窗口实际 PCM及行身份]
    R --> Q{最多两窗及 RAM 配额允许？}
    Q -- 是 --> S[冻结只读 CPU 快照]
    S --> G
    S --> C[唯一 FIFO CPU 质检及结果交付工人]
    Q -- 旧窗未完或内存不足 --> W[有界等待、排空；单超大窗原 PCM 同步应急]
    W --> C
    C --> D{QC 结果}
    D -- 合格 --> E[现有独立句 Opus 批8 / SQL批8 durable提交]
    D -- 真正硬失败 --> F[按精确身份记录已尝试 seed；全书首轮完成后集中重试]
    D -- 合格但偏慢 --> B[先压缩候选与待择优标记原子提交；所有书首轮结束后主GPU尾部择优]
    E --> H[持久化后才计完成、块清单发布]
    G -- 停止/故障 --> T[停止发新 GPU 窗；排空已完成QC窗并 join]
    T --> H
```

- 入口：`services/synth.py:synthesize_groups_streaming` 仅正式全书 durable、非直播/精准手动任务启用，`NOVEL_TTS_ASYNC_QC=0` 可恢复同步交接。历史查询及去重在进入异步前确定独立 leader、seed、别名等计划；GPU 线程不读 QC 正修改的进度、失败账本或 checkpoint 状态。上一窗 QC 正运行时下一窗 GPU 可立即启动；不引入第二个 GPU 模型调用线程。进度、块提交、真实失败存储仍由单一按序 CPU 所有者调用现有逻辑；历史与缓存身份不变。
- `services/quality_pipeline.py:OrderedQualityQueue` 最多两个已返回窗口（1 个正在 QC、1 个待接入）；正常情况下不等待 QC。根据可用 RAM：≥8GiB 256MiB、≥4GiB 128MiB、≥2GiB 64MiB、低内存 16MiB。另有 GPU 最大输出 reservation（Qwen 每句最多 1024 80ms 帧，按语速保守计算），不把它当作已申请内存；生成前保证尚有内存容纳该最大输出和快照。返回原始 PCM、QC 只读快照、慢候选及编码器实际所有权各自计数，返回释放后取消该项，慢候选移交时原窗口释放；合计与预留合计分别显示。物理极限仅有界应急等待，单巨型窗不再复制、先排空前窗再同步交付，RAM 不足以安全发下一窗则停止而不丢已有持久结果。
- 正常 QC 合格依旧按原序提交 `commit_shared`（含别名映射）。真正硬失败行仍使用原真实失败持久账本，未尝试行不写失败；慢候选已通过硬 QC，正式全书批量将首个有效版本与待择优标记原子压缩写入 SQL，释放原始 PCM；不再按32条、16批或内存阈值在正常首轮中插入择优。所有选中书籍/配置首轮结束后，主 GPU 依据真实持久候选和剩余种子预算执行尾部择优，保留最佳有效版本；非正式旧路径保留有界满批、实际内存保护及自然尾部择优。停止后不再发 seed 重试。
- `engines/performance.py:producer_lane/qc_queue_state` 让 QC 工人拥有独立 phase；局部 checkpoint 等待绝不覆盖 GPU producer 状态。GPU 真正 raw 质量缓冲容量等待、正常收尾、慢候选屏障分别统计；`gpu_qc_overlap_ms` 为引擎调用与 QC 工人活跃的真实墙时相交量，不是 CUDA kernel 时间。异常时先前已提交仍可复用；已经发出的 GPU 调用允许返回，未能交付的行明确计数并需断点恢复，禁止假完成/清空未提交语料。
- CPU 验证：`tests/test_quality_equivalence.py`、`tests/test_async_quality_pipeline.py`（FIFO 不可变快照、第二 GPU 开始时第一 QC 阻塞、stop 时已发 8 句均落持久盘/恢复仅生成余下 2 句、低内存超窗应急、worker 错误明确未交付）；与原连续补位、跨书/配置、尾批真实尝试、语料编码、持久断点回归共计 85 项（84 通过，1 条 CUDA 条件 skip）。

### 真机对照：相同 576 句，同一新版 QC，关闭/开启异步

用户允许暂停正式服务、独占 RTX 5070 Ti 测试。正式任务停止时已生成 = 已持久提交 = 已消费 11,954 条，未提交 0；停止正式服务后，两组分别在全新 TEMP 隔离库运行 `scripts/benchmark_long_rtf.py --confirm-offline --async-qc 0/1 --folder <各自新目录>`。两组均 B32、四变体、连续窗口最多四包、15% VRAM 保留、Opus 24kbps、批压缩8、正式书库入口，3 本书×2 章，文本 576 句 17,833 字，真实 QC 全部启用（不借历史缓存放大分母）。相同 fixture SHA256 `4a85953e4d8d78ec1a4a7a55326edfeded66ed40173ede60486974050cd0b4d4`。

| 指标 | 同步优化 QC | 异步 QC | 判定 |
|---|---:|---:|---|
| 暖机后的端到端任务墙时 | 132.884 s | 126.809 s | −4.57% |
| 纯引擎调用墙时 | 125.600 s | 125.094 s | 模型计算基本不变 |
| 严格 RTF（新独立合格音频） | 0.029105 | 0.027774 | 均 < 0.05 |
| 含暖机严格 RTF | 0.034286 | 0.032999 | 均 < 0.05 |
| 8 个引擎窗之间 7 次交接累计空档 | 5,576.209 ms | 104.316 ms | −98.13% |
| 交接空档 P50 | 1,151.345 ms | 21.467 ms | GPU 下一窗口无需等 QC |
| 交接空档最大 | 1,369.815 ms | 24.611 ms | 冻结+调度开销 |
| QC 检查累计墙时 | 5,341.108 ms | 5,857.432 ms | 异步与引擎并行，非照搬耗时差 |
| 整体 CPU QC/交付累计 | 6,032.015 ms | 6,614.528 ms | 异步的 6,116.538 ms 与引擎重叠（92.47%） |
| GPU 平均利用率（驱动实际采样） | 90.27% | 92.15% | +1.88 个百分点 |
| GPU <50% 采样占比 | 6.25% | 3.28% | 低谷减少 |
| GPU ≤10% 采样占比 | 4.69% | 0% | 本次未见接近空转样本 |
| GPU ≥90% 采样占比 | 81.25% | 78.69% | 个别采样区间波动，不把占用率等同实际吞吐 |
| 显存峰（PyTorch reserved） | 9,576 MiB | 9,576 MiB | 相同 |
| QC 队列实际容量等待 | 不适用 | 0 ms | 无新 GPU 背压 |
| 编码器容量等待 | 0 ms | 0 ms | 持久化仍跟得上 |
| 正常 QC 尾部收尾 | 不适用 | 498.127 ms | 正常末窗排空，非背压 |
| 正常编码持久收尾 | 328.702 ms | 294.825 ms | 无残留 |
| 实际 QC 峰值 | 不适用 | 1 窗 / 128 句 / 96.95 MiB | 2 窗上限未触发 |
| QC + 原输出 + 编码器实际 PCM 峰值 | 不适用 | 209.25 MiB | 已计实际所有权 |
| 合格新独立音频 | 542 个 / 4565.68 s | 542 个 / 4565.68 s | 分母、语料完全相同 |
| 逻辑句、失败 / 重试 / pending / .part | 576；0/0/0/0 | 576；0/0/0/0 | 通过 |

7 次交接逐次墙时：同步 `1151.345,222.932,1178.295,139.970,1350.067,163.785,1369.815` ms；异步 `24.545,3.084,24.260,2.745,21.467,3.604,24.611` ms。端到端实际收益主要来自消除这段交接空档，不追求让 GPU 数字好看而额外计算。

一致性逐项验证：542 个资产的 ID、raw/decoded/partial hash 及采样数完全相同，共同 fingerprint `c787ecc50f710da1fd802f2f851a2c6ac7a044039e98d5b9dfc71e08b79eb3b1`；542 个完整 QualityReport 和原始 PCM SHA256 按相同顺序逐项一致，共同 `d1089eb0b91e1dd2d759d0ea1923eccc87303d6f9428439df9139f40d860c54c`；60/60 清单配方、音轨起点、采样长度、变体槽一致，分别以各自独立库真实 owner/generation 核查共 576 个引用，与清单逻辑位置逐项吻合；BLOB 总 12,990,652 字节相等。两组有效帧64.76%、有效 Batch20.72、补位384、Graph 8个窗口，推理语义相同。两个隔离项目的报告位于系统 TEMP `ebook-real-async-qc-ab-2fffab74-1819-403b-96e2-fafa1581971b/{sync,async}/report.json`，完整交叉校验 `comparison.json`。

实际 A/B 之后仅追加 CPU 安全上界：`quality_pipeline.raw_window_reservation` 从普通 Graph 各行上界求和，保守改为整窗最大生成 cap × 行数，以覆盖官方 fallback 可能共用最大 cap 的情况。这不是实际内存申请，也不会降低 B32 或更改模型输出；例如 128 行上限约 962 MiB，预留 + 副本 + 额外余量在本次 13.6–14.2 GiB 可用 RAM 下不会触发阻塞。官方上限与真实 `qwen3tts._max_new_tokens` 对照、1.5GiB RAM 安全拦截、12GiB 正常预约不等待等专项 15 项全通过。此前 A/B 实测的峰值 actual PCM 不变，旧预留统计不能充当最终安全上限实测；此后未重复 GPU A/B，业务/推理代码没有变化。

实现定位（本次修改时行号，后续以函数名为准）：`services/quality.py:174,218,290`（特征复用/连续匹配）；`services/quality_pipeline.py:24,40,140,164,303`（最大预留/队列拥有者/容量/只读快照/排空）；`services/synth.py:1621,2814,2839,2951,2964,3063`（正式入口/异步启用/唯一交付所有者/慢候选屏障/GPU单生产者/停止保留合格候选）；`engines/performance.py:45,247,258,312`（独立通道/真实重叠/所有权计数/快照）；`scripts/benchmark_long_rtf.py:106,207`（A/B 开关及原始 PCM/QC 严格比对）。


### 优化开关的局部和全流程对照（2026-12-25）

界面 [batch-optimization-evidence.js](../synthesis/web/batch-optimization-evidence.js) 保存一次低频、独立可追溯的证据，不在合成时动态开启/关闭模型或采额外 GPU 数据；显示层按开关 ID 绑定。两项时间分别是本地流程 OFF−ON，以及实际任务从开始到合格资产、清单发布与终态的完整时间差；后者比例以 OFF 全程为分母。开关互有依赖，**不能相加，也不把未实测值填作0**。

#### 服务优化开关：仅空闲可修改（2026-12-25）

**现行实现/已验证（CPU 隔离 HTTP，待正式实例自然完成后加载）：** 运行中不能修改进程级性能开关；单个跨窗口连续补位引擎可能保持同一会话数万句，开关读取点不统一，旧的“点击后等待后续批次”容易错误混合新标签与旧执行。正式服务必须从任务准备、运行、取消请求、QC/压缩/持久化收尾到完全结束保持一致，而不是只看某次 GPU 忙闲。不会为了修改开关强制打断任务、释放已捕获图或重置合成进度。

```mermaid
flowchart TD
    A["GET /system/performance"] --> L{"本机及 Origin 权限？"}
    L -- "否" --> X["editable=false：仅允许本机"]
    L -- "是" --> G{"有任务槽预约或生命周期活动作用域？"}
    G -- "是" --> Y["editable=false + 运行/收尾原因"]
    G -- "否" --> Z["editable=true"]
    P["POST {key,value}"] --> Q{"本机、合法键和 bool？"}
    Q -- "权限否/参数错" --> E["403/400，不修改"]
    Q -- "是" --> R["同一配置/任务准入短锁"]
    R --> S{"与实际开关值相同？"}
    S -- "是" --> N["200 实际 flags；不清统计"]
    S -- "否" --> T{"有任务槽或活动作用域？"}
    T -- "是" --> K["409，原因；开关/统计均不改变"]
    T -- "否" --> U["修改进程 override，重开最近指标窗口"]
    B["批/单书预约任务槽；即时朗读/预览/模型调用进作用域"] --> R2["使用同一准入短锁登记，随后执行"]
    R2 --> D["运行/停止后的写盘收尾"]
    D --> F["最后释放任务槽并退出活动作用域"]
```

| 场景 | 后端依据与实际行为 |
|---|---|
| 任务尚未启动工作线程，正在登记书/配置/准备 | 持有统一语料生成任务槽（包括合成及共享语料维护），即已锁定 |
| 批合成、单书合成及正在停止的任务 | 从槽预约到后台线程写入完成、最终任务记录保存；即使 GPU 不忙、当前引擎调用已返回、前端进度为停止中也不提前解锁 |
| 不占 reader 槽的即时朗读、普通 TTS、音色预览/工作室、预热/直接支持引擎调用 | 生命周期 `active_scopes>0` 锁定；嵌套或并行作用域全部退出后解锁 |
| 空闲、仅模型还驻留或等待闲置回收 | 无上述预约/作用域可修改，不为改开关强制清显存 |
| 与现值相同的本机合法 POST | 200 返回服务实际 `flags`，不产生修改、不会清近期统计；权限错误依然403 |
| 并发开始任务和修改 | 共用短临界区；修改先提交则新任务读取新值，任务先预约/登记则修改409。无按帧锁，不在该锁内 CUDA 或模型卸载；本机 GET 只提供当前快照，不是修改授权 |
| 真正空闲时修改 | 保留原 `performance.configure` 的进程内覆盖规则；清最近32个性能样本窗口以便下一轮对照，不清已有任务累计或语料。没有落盘，服务重启恢复启动环境配置 |

**接口和实现：** `GET /api/v1/system/performance` 保留原 `flags`、`editable`、生命周期和统计字段，新增 `editable_reason: string | null`（仅允许修改时为 null）；`POST` 合法成功继续返回原 flags map，冲突失败409 detail，非本机或不许可的 Origin 仍403，非法参数400。后端 [api/system.py:_performance_local/_performance_lock_reason/set_performance/performance L27–102](../synthesis/src/novel_tts/api/system.py#L27-L102) 以真实任务槽和作用域为权威而非页面状态。 [engines/lifecycle.py:configuration_guard/task L60–90](../synthesis/src/novel_tts/engines/lifecycle.py#L60-L90) 的配置准入锁与现有生命周期计数共同登记；生命周期本身的回收锁不在配置入口取得。 [services/library.py:try_acquire_generation_slot/generation_slot_reserved/release_generation_slot L1343–1362](../synthesis/src/novel_tts/services/library.py#L1343-L1362) 是统一预约/释放，`start_job` L2013 与 `start_batch_job` L2968 都在启动线程前经此预约，人工再生成、语料维护沿用同一入口。`_run_batch` 与 `_run_single_job_thread` 在停止/收尾后释放预约并退出外层生命周期； [engines/qwen3tts.py:synthesize_batch L1304–1306](../synthesis/src/novel_tts/engines/qwen3tts.py#L1304-L1306) 的直接批量入口也具备独立作用域，嵌套调用不会提前卸载。锁定只在配置检查、任务开始/结束时执行，不新增推理热路锁、采样或 GPU 同步。

**验证：** Windows 项目 Python/系统 TEMP 目录、Mock TTS、`CUDA_VISIBLE_DEVICES=-1`、FastAPI TestClient（不连接正式服务），`python -m unittest tests.test_performance_flag_lock tests.test_gpu_lifecycle tests.test_synthesis_performance tests.test_engine_observation -v` 共35项，34通过、1项原有 CUDA 条件跳过，8.059秒。6项新用例覆盖合法空闲修改/非本机权限/非法值、十项运行中拒绝和同值幂等（近期指标不清）、单独及嵌套引擎作用域、reader 与即时任务准入的两种确定性竞态。实际 reader POST 开启 mock 批任务（两句、真实持久化），通过测试屏障暂停实际后台 `_save_chunk`，POST 停止后已设置 stop_event 且生产者为 `drain`，配置仍拒绝409；解除屏障完成写入、释放槽并退出作用域后自动恢复可修改。未在真实 GPU 或当前正式任务发送任何配置 POST；运行中正式实例只读曾见跨窗口 #2 含67496句且仍在执行，旧接口 editable=true，需待新后端加载再核实。真实引擎无需重新 A/B，因为本次不改模型、采样、码本或推理路径，只封闭任务期间的配置入口。 扩展组合回归在相同隔离环境加入 `tests.test_reader_failures tests.test_quality_review tests.test_cross_window_service tests.test_rolling_refill_engine`，共75项，74通过、1项同一CUDA条件跳过，31.783秒，验证既有断点、人工认可/尾部再生、跨窗口补位及未返回引擎实时观测未回归。

#### 历史局部与全流程对照（同一固定任务的独立运行）

```mermaid
flowchart TD
 A["同一合成任务、固定输入及其余配置"] --> B开关有风险/依赖？
 B -->|是| C["维持约束；只改目标开关，无法隔离则声明未测"]
 B -->|否| D["先 ON 基线，再 OFF 单开关，再 ON 复测"]
 C --> D
 D --> E真实全句合格、路径生效、无降级？
 E -->|否| F["拒绝作为速度结论；保留验证限制"]
 E -->|是| G该阶段有独立实际计时？
 G -->|是| H["局部墙时差 + 全流程实际差"]
 G -->|仅抽样GPU event| I["按该图采样帧和实际步数外推（估算）"]
 G -->|没有| J["条件估计/上界或缺证据，非相同任务则不拼接"]
 H --> K["显示基准、波动、适用范围"]
 I --> K
 J --> K
```

**真机方法：** 2026-12-25 RTX 5070 Ti / CustomVoice 0.6b / Vivian / seed42、43 / 物理 B32 / 两变体 / 15% VRAM预留 / Opus24kbps批压缩8 / 异步QC。测试语料为相同96句2988字（29短、29中、38长，最大79字），fixture SHA256 `eee9fc021c513cffb7435c124961bd96ebb390c6b5bef97aa3c1bb519c7099a4`。通过原正式书库合成入口运行，六组各独立进程、全新系统TEMP数据及缓存，仅只读加载模型权重。首尾普通基线 `continuous=0`，两变体队列分别47/45新句、普通B32的2个满批和2个补齐尾批。普通路径下仅关闭 full_sub、short_kv、codec_trim 各一组，以隔离各自效果；另开启 continuous，验证相同96句真实端到端。两变体是本次触发普通尾批与连续补位的实验设置，正式默认四变体未改。生产任务安全停止并在测试完成后交回服务。

| 条件 | 初始暖机s（不计任务） | 任务内捕获次/秒 | 引擎调用s | 自回归循环s | 解码s | 完整任务s | 新独立音频s / RTF | 最低driver free MiB |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| on-first | 23.350 | 2 / 0.322 | 32.358 | 28.327 | 3.033 | 33.294 | 760.00 / 0.04381 | 5400 |
| off-full_sub | 23.016 | 2 / 0.277 | 34.534 | 30.654 | 2.984 | 35.548 | 760.00 / 0.04677 | 6404 |
| off-short_kv | 23.580 | 0 / 0.000 | 50.090 | 46.518 | 2.874 | 51.224 | 760.00 / 0.06740 | 6301 |
| off-codec_trim | 23.722 | 2 / 0.279 | 34.793 | 28.184 | 5.573 | 35.718 | 760.00 / 0.04700 | 5715 |
| on-continuous | 22.637 | 4 / 0.557 | 21.958 | 17.562 | 3.215 | 23.691 | 773.68 / 0.03062 | 5164 |
| on-last | 23.796 | 2 / 0.279 | 34.158 | 29.833 | 3.320 | 35.100 | 760.00 / 0.04618 | 5497 |


所有六组96/96句，92个新独立资产，质检失败和最终失败均0，无容量背压、生成触顶或Graph回退。普通对照臂的92条原始PCM SHA256、文本与QC状态逐项多重集合摘要完全相同；连续补位因共享随机采样序列及槽调度改变，音频773.68s vs 普通760s（+1.8%），不能声称波形一致。所有正式任务计时含该任务内Graph捕获，不含初次模型暖机、完整后验清单/资产核验。首尾普通基线全程33.294/35.100s（波动1.806s），以均值34.197s为ON估值基准。单轮OFF减两次ON均值只是本次实测结果，首尾范围不是统计置信区间。

| 优化 | 局部时间比较（关闭→开启，按96句） | 完整任务节省秒 / OFF全程比例 | 证据性质 |
|---|---|---|---|
| SubTalker整帧图 | 17.558→15.886s，省约1.672s（实循环30.654→约29.080s） | 35.548→34.197s，1.351s / 3.80%；首尾范围0.448–2.254s | 局部CUDA事件外推，实际全程单独测量；波动较大 |
| 短序列KV | 31.045→12.734s，省约18.311s | 51.224→34.197s，17.027s / 33.24%；首尾范围16.124–17.930s | Talker CUDA事件外推；实际全程，收益显著超首尾波动 |
| 纯占位尾部解码组裁剪 | 5.573→3.177s，省2.396s | 35.718→34.197s，1.521s / 4.26%；首尾范围0.618–2.424s | 实际解码累计墙时，关闭128条解码，开启92条 |
| 连续补位 | 29.080→17.562s，循环省11.518s | 34.197→23.691s，10.506s / 30.72%；首尾范围9.603–11.409s | 真实循环及真实端到端；同文字但不同音频生成时长；实际补位28次、有效槽帧36.38→60.44% |
| 预计时长排序 | 此样本估0s：按实际已完成92句及两seed重排，按字数/按时长预计顺序完全一致；静态帧模拟809→809 | 条件估0（仅该样本、固定生成路径） | 非独立OFF臂；复杂标点/英语或其他语料可不同 |
| 批末智能结束检测 | 固定同一真实EOS，普通批理论824→816步，约0.269s潜在计算节省 | 在其余阶段不变假设约0.8%上界，非净收益 | 4批最长PCM推算158/239/152/260帧，真实循环160/240/154/262步；固定8步检查理论160/240/160/264步。未扣额外同步成本，不指连续补位的独立4帧参数 |
| 增量重复惩罚 / 只等待真实句EOS | 无可归因的独立OFF局部实测 | 暂无 | 前者是连续补位准入依赖，后者对满批无收益；不拿缺数据作零或把EOS局部救援实测误归本开关 |
| GPU阶段统计 | 既有32句固定seed暖态2.8212→2.8192s的2ms差在噪声内 | 不计提速 | 观测而非加速开关 |

整帧图、短KV的阶段估算为每张Graph的阶段CUDA event累计毫秒 / 该Graph样本数 × 实际 replay 步数，再累加并折算秒数。普通各臂总51/816步采样（6.25%覆盖），因此不是整段连续绝对计时；解码和自回归循环则有真实墙钟计时。不要把其它阶段相加或用GPU busy/Graph命中替代时间差。未做真实OFF的预计排序和结束检查仅展示当前可复核的条件估计，不以此替代其他文本实际运行结果。

测试工具 [scripts/benchmark_long_rtf.py](../scripts/benchmark_long_rtf.py) 保留默认576句/4变体；新增实验参数 `--fixture-count 96 --variants 2 --flag continuous=0 --flag short_kv=0` 等，需要生产独占授权、全新系统 TEMP、`--confirm-offline` 和原有保护。原始六臂 report.json、qc.json 与 comparison.json 保存在本次临时测试目录 `ebook-toggle-ab-55bc7f0e-e6de-4455-8530-e16d73e31d18`；不将测试音频或目录当成生产库。静态见证字段独立于开关当前值，页面不按用户点击触发性能实验。

## 章节选择的本地已有进度：完整块 + 持久句级断点（2026-12-25）

### 章节目录先显示，语料状态独立加载（2026-12-25）

**现行实现 / CPU HTTP 已验证，待正式后端加载：** 旧 `/status?include_checkpoints=false` 虽不读句级覆盖，仍调用所有音色版本的 `list_variants/variant_stats`，冷缓存会验证已发布块，不能用作纯目录即时入口。第4节选择章节的正文目录与本地语料进度不是同一件事，应先呈现已登记的准确目录，后台仍用原音色/生成类型的完整状态请求更新覆盖，不为提速改成假0%。

```mermaid
flowchart TD
    A["已登记书籍：实际内容ID"] --> B["GET /books/{id}/chapters"]
    B --> C["注册索引 → 固定 book.json 正文快照"]
    C --> D{"存在且身份头有效？"}
    D -- "否" --> E["404/400，不返回其他书目录"]
    D -- "是" --> F["按章节编号排序，仅已存标题/字数/句数/MD5"]
    F --> G["立即可显示目录、勾选及所选总字数；语料状态未知"]
    A --> H["独立后台 status?voice=…&include_checkpoints=true&profile=…"]
    H --> I["已发布块 + 匹配的持久化句级覆盖"]
    I --> J["同正文ID/音色/profile 匹配后补充已完成与待合成"]
```

| 接口/分支 | 数据与约束 |
|---|---|
| `GET /api/v1/reader/books/{book_id}/chapters` | 返回 `directory_only:true, book_id, tts_book_id, name, book_md5, md5, work_id, canonical_ref, canonical_revision, total, total_chapters, chapters:[{index,title,chars,sentences,md5}]`。字段与原状态的目录部分一致，不返回 ready/done/chunks 或语料覆盖假值。|
| 当前规范 SQL 已登记 | 一次注册索引定位、读取/复用现有固定 TTS 书籍快照（SQL 派生、非另一个正文权威）；只验证已存MD5和分句合同导出的内容ID，原文字数/章节MD5是已有元数据，句数取既有列表长度。冷缓存解析该书现有JSON，暖缓存不重复解析；不从全文重新分句、重新算书/章节MD5。|
| 旧相容记录 | 使用实际登记章节，不触发旧身份迁移或修改文件；存量MD5缺失则如实为空。非法ID/身份头400、缺失/不可读登记404，与原状态接口对应。|
| 尚未登记的新书 | 仍需统一正文登记形成实际 TTS 分句布局；不拿爬虫原始章序或字数伪造分卷/规范化后的目录。旧后端没有新路由时可兼容使用原 `status?include_checkpoints=false`。|
| 后台语料状态 | 仍由原 `status?include_checkpoints=true` 检查精确音色、profile、正文版本及发布/断点状态，选中文字总量与实际待合成量分别表示；无覆盖数据不是0%。|

**代码定位：** [api/reader.py:book_chapter_catalog L607–617](../synthesis/src/novel_tts/api/reader.py#L607-L617) 独立只读路由；[services/library.py:chapter_catalog L6229–6265](../synthesis/src/novel_tts/services/library.py#L6229-L6265) 读取现有 `_read_book` 注册快照，复用 [`_validate_canonical_snapshot_header` L620](../synthesis/src/novel_tts/services/library.py#L620) 的固定内容ID合同验证（同原 `_ensure_identity` 规范分支，但无迁移、文本重算和文件写入）。 [api/reader.py:book_status L619](../synthesis/src/novel_tts/api/reader.py#L619) 及 `library.status` L6268 保持完整语料状态；代理 `reader_app/tts_proxy.py:is_tts_api_path` 在 L26 已按 `/api/v1/` 前缀转发，不新增权限。两种请求没有语料数据库写入或 GPU 同步；纯目录不触碰任何音色、manifest、资产、checkpoint 或数据库连接。

**隔离实测：** `tests.test_chapter_catalog` 四项实际 FastAPI TestClient 用例，Windows 系统TEMP、低优先级CPU、Mock配置、CUDA不可见，4/4通过、0.734s。真实规范正文登记的目录与旧status的每章 index/title/chars/sentences/md5 和书/版本身份逐项一致；旧记录不补MD5、不改原字节，错误/缺失书及非法规范身份头安全拒绝。冷缓存并发请求3本各1000章×30句，共3000章90000句，每本 HTTP 75.33–77.86ms，3本并发总78.92ms，每本115245字节；第二轮并发81.99ms。测试强制任何语料/变体/manifest/断点、SQLite连接、音频读取、全文hash/分句重算、写入即抛异常；实际只读1次注册索引和3份原书JSON。扩展 `python -m unittest tests.test_chapter_catalog tests.test_tts_canonical_snapshot tests.test_chapter_checkpoint_coverage -v` 共18/18通过、1.356s。此为隔离目录API墙时，非真实生产GPU吞吐测试；无新增 GPU 路径、无语料查询、无生产数据写入。此次不重启正在运行的服务。


旧批量页第4节从 `GET /api/v1/reader/books/{book_id}/status?voice=...` 的 `done_chars` 显示比例。该值只按已完成并发布的10句音轨块 summary 统计，而连续补位按长度跨块生成，很多块虽已累计数个经过质检、压缩并 SQL 提交的原句片段，尚未凑齐整块，旧章统计可持续为0。该值不能代替任务的已持久字数。

```mermaid
flowchart TD
    A[批量页：当前正文ID + 选中音色版本 + profile] --> B[旧已发布章状态与有效块句子位置范围]
    A --> C[精确 scope/config/rate/format/bitrate 的 pending SQL 元数据]
    C --> D{本章当前块hash及owner/generation一致？}
    D -- 否 --> X[排除]
    D -- 是 --> E[复用合成正常分句/上下文/part key/reuse key/slot/原文字数份额]
    E --> F{提交片段身份及资产采样几何有效?}
    F -- 否 --> X
    F -- 是 --> G[按原句位置+片段位置计入；原句全片段才记完成句]
    B --> H[取位置并集；未释放断点不能重复计完整块]
    G --> H
    H --> I[coverage_chars / 总字数；coverage_sentences / 总句数]
    I --> J{ready 已发布整块?}
    J -- 是 --> K[可跳过块合成]
    J -- 否 --> L[已有句级数据仍可断点复用；100%不等于块已发布]
```

- 批量页专用 `include_checkpoints=true&profile=<预设ID>`。原阅读 API 默认不加此参数，旧 `done_chars/done_sentences/chunks_done/ready` 保持发布口径。新增逐章 `coverage_chars`（字数份额含已持久但句未齐片段，和任务的字数计算一致）、`coverage_sentences`（原句所有片段齐才计）、`checkpoint_chars/checkpoint_sentences/checkpoint_parts/checkpoint_partial_sentences`（仅未发布位置），`coverage_known`；顶层 `coverage_variant_id/coverage_profile` 供前端检查。显式请求未登记音色版本不回退其他音色；SQL/配置无法确认显示未知而非假0%。全局其他书历史共享池不能冒充本书已有数据。
- 已发布同音色版本块沿用原任务跳过规则；pending 必须匹配当前 profile/rate/format/bitrate 及实际续跑 config。每个真实 checkpoint 关联提交时已压缩/校验的不可变 asset，状态查询仅以索引和采样几何确认有效引用，不重新解码音频或做全库 BLOB 审计。原句 part key、reuse key、合法已有变体槽0–7及字数份额调用合成使用的同一套规则，重复文本不同原文位置分别计算。
- 每笔 SQL 真实提交或 release 后，仅更新该 scope 的内存 revision；无新增或释放时直接返回缓存。scope index 查询改变的 owner/generation 个数，只重新校验变化块，句式计划复用 LRU（最多65536），scope缓存最多12个，外部编辑60秒强制重新读快照；冷查询计算串行防止多本大书同时抢CPU。已发布版 revision 变化重新做位置并集，不重复计尚未清除的旧断点。UI 不需要轮询完整音频数据。
- 本机停服务后只读七个 scope 共44,747片段逐一核对（未修改任何生产SQL或语料、未加载GPU模型）：听雪楼99518字、两部遮天分别14541/412258字、震旦1/2/3分别25502/28280/22647字、灵飞经54286字，全部等于各自已持久任务的 `partial_chars`。冷计算合计3.10秒（最大的26225条约1.72秒），同revision热查询七书合计7.82ms。《震旦2·星之子》原来章列表可全显示0%，现在局部持久覆盖28280/192212字（14.71%）、完整原句1171、部分句834、片段2005；9章实际15.08/16.54/14.41/16.47/15.38/12.22/15.18/13.44/14.16%。
- 隔离36项回归全部通过：`tests/test_chapter_checkpoint_coverage.py` 实际SQL提交、同文重复位置、拆分片段份额、配置/码率/音色错误排除、scope增量刷新、完整块与断点重叠去重及release；原共享池/持久断点/流式重试/章选择/只读估算兼容测试。未改变GPU模型或异步QC架构。
- 代码定位：`api/reader.py:527`；`services/library.py:1294,5558,6185`（旧发布口径、有效范围、status）；`services/chapter_coverage.py:22,37,78,99,157`（计划、身份、配置、增量查询/覆盖输出）；`services/asset_pool.py:464,475,627`（scope revision 与只读查询）；`services/pool_corpus.py:67`（相同持久身份）；`services/synth.py:1605,1611,1627`（实际分句上下文、片段哈希、字数分摊）。


### GPU 周期低谷二次追踪与引擎边界观测（2026-12-25）

异步 QC 已正式运行后，用户仍观察到间歇 GPU 低利用率。Windows RTX5070 Ti 正式长任务上，仅调用轻量性能 API 与 nvidia-smi 每约1秒一次；不暂停任务、不解码已有语料、不扫描共享池。

| 实际追踪 | 82 点/81 秒 | 180 点/179 秒 |
|---|---:|---:|
| GPU 采样平均利用率 | 89.89% | 89.99% |
| GPU <50% 的采样点 | 5 | 8 |
| 上一128句窗口结束、下一引擎调用初段 | 5点，新窗0.313–1.330s | 7点，新窗0.225–0.880s |
| 慢速候选同步等待 | 0次新增 | 1点GPU 0%，等待累计+1.192s，随后9条候选重采样 |
| QC/持久提交容量等待增量 | 0/0 | 0/0 |
| 历史/共享池检索新增 | 0 | 0 |
| 观察限制 | NV driver 采样，非逐kernel、非Windows任务管理器某个引擎计数 | 低于50%连续最多1个采样点；核心时钟2895–2917MHz，**未复现用户所述15秒连续42%** |

82秒的四个完整128句窗口引擎墙时21.45–23.12s；解码阶段4.15–4.74s、GPU事件4.096–4.676s、51–56个小解码批、128次逐条D2H，前一窗收尾GPU通常70–86%、显存较高。换窗低值伴随专用显存下降约1–2GiB，QC异步消费与下一窗重叠。4窗Graph新增捕获为0，初始Prefill宿主时间0.130–0.224s、ready Prefill0.293–0.351s，不能由这些指标直接推出宽度1s的空档分别由何操作造成。180秒追踪中另实际捕捉到5→9个已通过硬QC的慢速候选，宿主进入 `qc_slow_wait`（GPU 0%），同步等待1.192s；9/32重采样窗结束后继续128句正常窗口。这是慢速重选的小批事件，不等同硬失败，也不是所有GPU低谷的原因。

同一正式任务后续轻量快照：codec帧预算320，最近3610条解码1614批，实际最大每批3条；有效375280/对齐400658帧（无效6.33%）、GPU event累计115.88s/实际解码117.32s、D2H逻辑有效负载2.882GB/3610次。事件覆盖包括模型内部等待，不能以差值替代PCIe实测。driver阶段观测峰12492 MiB、总16303 MiB，保留15%=2446 MiB，最窄额外余量约1365MiB。既有640帧预算实验额外显存约1.5GiB且少量收益；故本次不提高正式decoder帧预算、不改推理或CUDA Graph参数。

#### 新的可对齐引擎阶段

```mermaid
flowchart TD
 A["一次真正的生产批量引擎调用"] --> B["engine_setup / model_load_or_get"]
 B --> C["cache_release_before / engine_lock / dispatch"]
 C --> D["vendor_call: tokenize_h2d"]
 D --> E["vendor_prepare: 模型提示构造"]
 E --> F["graph_setup → prefill_ready / prefill_initial"]
 F --> G["autoregression（补位ready预填充分开记录）"]
 G --> H["graph_result → vendor_extract"]
 H --> I["codec_decode（实际分组 / CUDA events / CPU wall）"]
 I --> J["cache_release_after → pcm_postprocess"]
 J --> K["记录本窗互斥宿主时间、下窗前gap、最近8窗"]
```

[engine_observation.py](../synthesis/src/novel_tts/engines/engine_observation.py) 的 profile/stage/mark/codec/snapshot 只在正式任务、graph_metrics 开启且非独立实时请求时工作；CPU/IO/QC原有相位、真实GPU Event不改变。使用每个外部流程的宿主单调时钟，不在每帧追加同步或事件。 [qwen3tts.py](../synthesis/src/novel_tts/engines/qwen3tts.py) 由 synthesize_batch 包装并在 `_observe_vendor_calls` 临时观测 **当前持锁实例** 的 tokenize/generate，退出即恢复原方法（含异常）；不修改第三方包或模型计算结果。 [qwen3tts_graph.py](../synthesis/src/novel_tts/engines/qwen3tts_graph.py) 的 generate 与 _prepare_next 标记图准备、初/ready预填充、解码循环、返回整理。独立实时、未开启graph_metrics或旧服务没有新字段时，不显示为0。

| pipeline.engine_detail 字段 | 口径 |
|---|---|
| current | id、逻辑行数 rows、当前未闭合 phase/phase_ms、整体 elapsed_ms、gap_ms；另含当前调用已闭合 stages、已经实际获得的codec/counters。gap为上一引擎函数结束→当前启动，不是GPU核闲置。 |
| last、recent、completed | 最后一个已结束引擎API调用（含异常status）、最近最多8条、任务完成调用数。每窗阶段互斥；calls计区间次数、elapsed_ms计宿主墙钟，包括原有GPU等待/提交；不是CUDA核时间 |
| totals | 当前任务各阶段已闭合的独占宿主区间时间（已返回调用 + 当前尚未返回调用的已闭合区间），不把开放阶段提前计为结束，不加到异步QC/编码墙时间上；两种指标相互重叠 |
| codec | group_sizes实际物理解码批条数分布、groups/items/frame_budget/max_batch、valid_frames/padded_frames、D2H逻辑次数/字节；model_host_ms为模型调用的宿主墙时间，tokenizer_wall_ms为外层解码时间，差值包含预处理、传回、计划等宿主段及既有同步；cuda_ms与cuda_samples/expected只复用现存Event，禁止将其等同独占GPU算子时间或纯D2H |
| counters.actual_cuda_cache_releases | 真正执行既有cuda缓存清理的次数，可能含清理前已有同步；不增加清理触发条件 |
| codec_recent、codec_last、codec_completed | 独立于引擎API返回历史的最近8个真实完成codec交付、最新交付和任务内实际交付数。每条 id 为任务内递增事件序号，call_id 指明所属引擎调用，at_ms 为该调用开始至实际数据记入处的相对宿主毫秒，codec 为该次已有实际分组/条目/帧/传输/Event数据。错误-only无解码交付不生成事件。 |
| codec_totals | 任务内实际交付跨调用求和：组大小直方图、groups/items、有效/补齐帧、D2H次数/字节、model_host_ms/tokenizer_wall_ms、CUDA样本/预期及已有Event时间；max_batch、frame_budget表示已观测最大值（不是合计）。 |
| unreturned | 极罕见任务统计在外部提前冻结时保留未返回调用的最后已闭合区间/真实codec及冻结时的当前phase停留；state=observation_frozen，current=null，不增加completed、不伪装已返回。正常结束为空。 |


其他路径单句标 single_request，Base 声音提示准备单列 voice_prompt_prepare；官方回退的 vendor_prepare 可包含官方生成，不能当成纯prompt构建。普通 Graph vendor_extract 是Graph返回后的代码收集/整理，可能含等待已提交的GPU命令。依次看这些实际指标及完成窗前后，不靠GPU利用率直接认定哪段卡住。

**代码验证：** [test_engine_observation.py](../tests/test_engine_observation.py) 的3项假时钟/CPU模拟与现有Graph观测、长混补位及性能回归共39/39通过；覆盖嵌套互斥区间求和、错误复位、关闭/独立请求排除、历史上限、真实方法恢复及分组统计。不执行真实生产推理、未部署新观察字段；后续正式启动才能采其真实时间，不能把代码验证当作实际速度提升。



#### 连续跨窗口长调用：运行中显示真实内部阶段及解码交付（2026-12-25）

```mermaid
flowchart TD
    A["正式任务 engine_profile：调用开始"] --> B["现有 mark/stage 记录互斥宿主区间"]
    B --> C{"阶段真正闭合？"}
    C -- 否 --> D["current.phase/phase_ms 实际当前停留；不增加已结束次数"]
    C -- 是 --> E["当前调用 stages 记录实际次数/墙时"]
    E --> F["轮询读取 current + 已结束调用累计 = totals 临时快照"]
    B --> G["rolling _flush 完成实际解码、CPU结果整理"]
    G --> H["_record 原有 engine_codec 调用：写入实际分组/条目/传输数据"]
    H --> I["最近8交付事件 + 实际codec累计；不等待引擎返回"]
    I --> F
    F --> J{"引擎真正返回？"}
    J -- 否 --> B
    J -- 是 --> K["合并当前区间到已结束累计一次；recent/completed 增一"]
    J -- "任务观察提前冻结" --> L["保存未返回快照，completed/recent 不增加"]
```

**根因与实际证据**：原 engine_observation.profile 的 finally 才把当前 stages/codec/counters 合并到已结束汇总及最近8次调用，snapshot 只暴露当前 phase/elapsed；跨窗口一次调用会处理整段有限但很大的队列。正式服务只读观察 active=true、当前调用 #2 输入 **67,496** 条，已运行30.853秒，仍处于 autoregression，completed=1/recent仅1条；原接口没有 codec_last。旧表只能等本次大调用完全退出，无法展示内部已发生的真实解码交付。新的 current.stages/codec/counters 从现有trace复制实际已闭合内容；totals 读时合并，而不写入持久已结束累加器，调用真正返回时才合并该调用一次。开放区间只在当前停留字段展示。独立 codec_recent 容量8 与引擎 recent 容量8 各自统计，绝不让一次解码交付假扮引擎调用返回。

**实现定位与成本**：engines/engine_observation.py L23 reset、L39 finish、L64 profile、L152 codec、L190 snapshot；engines/qwen3tts_stream.py L486 _record、L538 _flush 已原有实际解码交付记录点，engines/qwen3tts.py L1261 synthesize_batch_stream 延续现有 profile，performance.py L519 _pipeline_snapshot_locked，api/system.py L43 GET /api/v1/system/performance。不修改模型、Slot、KV、Graph、解码和CUDA event策略，不增加同步、GPU↔CPU复制或额外轮询；仅在已有实际codec调用聚合标量/直方图、追加有界队列。原轮询取短锁并复制有限数据，现有phase事件频率原封不动。纯CPU隔离微测4000次标量调用：旧codec聚合约1.33µs/次、新约3.95µs/次，增加约2.62µs/真实解码交付（非每帧）；500次快照约4.55µs/次，示例JSON 4959字节、最近事件严格8条。该微测并非实际GPU影响或吞吐增幅的结论。

**验证**：tests/test_engine_observation.py（单调假时钟）和 tests/test_rolling_refill_engine.py 共14项5.818s通过。实际 _Roller 64句 CPU mock 滚动循环沿用真实 _record 与 profile，在每个实际解码交付调用真正 HTTP /api/v1/system/performance（硬件采样禁用、神经模型mock），引擎尚未返回时 completed=0/recent=[]，已有AR闭合区间及真实交付事件/行数/有效帧累计逐次精确匹配实际mock结果，D2H真实为0，recent始终最多8条；结束仅计1次真实返回，totals==last.stages、codec_totals==last.codec，无重复。假时钟另覆盖连续十次事件有界、当前开放区间绝不计入闭合、两调用累计精确一次、消费快照不能篡改状态、异常提前冻结后数据不增长及reset、开关关闭/独立请求。测试未占用GPU、未修改实际生产语料，也未重启正式服务；后端字段随下一次授权部署生效。 扩展组合回归共73项、23.091秒，72项通过、1项明确CUDA条件性跳过（本次不占用户GPU），覆盖性能指标、Graph分档、长/小尾混合补位、跨窗调度及异步QC保护；以上与14项有重叠，不相加。

### 正式全书语速软择优统一推迟至真正任务尾部（2026-12-25）

**测得触发原因**：独立实时采样捕捉正常128句窗口中候选仅5→9条，却进入 `qc_slow_wait`（GPU 0%，累计+1.192s），然后9/32重采样，打断下一完整窗。旧“每16批”策略属于同步择优屏障，不是硬QC失败。现在正式全书不等待软质检择优后才补位；保持硬质检和原慢语速阈值、初候选选择规则及种子预算（默认软2次，硬转软仅消费原硬预算余额）。

```mermaid
flowchart TD
  A[正常推理窗口 / EOS立刻补位] --> B[已返回结果异步CPU质检]
  B --> C{硬QC通过?}
  C -- 否 --> D[真实硬失败账本，保留已实际seed]
  C -- 是 --> E{语速偏慢且有剩余预算?}
  E -- 否 --> F[正常句级压缩与持久引用]
  E -- 是 --> G[有效初候选单句Opus与pending_slow标记同一事务]
  G --> H[释放PCM，继续正常窗口；候选不进入全局历史索引、不发布整块]
  D --> I{所有选中书/配置首轮完成?}
  H --> I
  F --> I
  I -- 否 --> A
  I -- 是 --> J[按配置/种子/真实文本预算的硬失败和软候选尾部集合]
  J --> K{软候选新音频硬QC通过且更快?}
  K -- 是 --> L[仅替换当前未发布的精确出现位置；资产不可变]
  K -- 否 --> M[保留已有有效候选]
  L --> N{正常语速或预算耗尽?}
  M --> N
  N -- 否 --> J
  N -- 是 --> O[原子定稿; 仅无已存同key其他版本时登记全局复用]
  O --> P[按原顺序完成块清单; 释放对应pending引用]
```

- `services/asset_pool.py:119,466`：本次新增 `pending_slow`，用 `(owner,generation,sentence,part)` FK 绑定已有 `pending_parts`，保存 base_seed、预算、实际尝试数、最佳语速与定稿状态，无待办假记录。候选 PCM 不长期驻留内存。原子性：候选 BLOB 完整编码/解码验证后，仅事务提交时标记有效；真实尝试的引用更换、计数与定稿同一事务，故障/回滚不改变已有候选。暂停及崩溃恢复不重做已提交的种子，尚未提交的物理试验无法在断电后保证恢复。
- `services/synth.py:2345,2350,2355,2704,3092`：同任务内可按完全一致的 pool、config/声线、音频profile、实际语义复用键、variant slot、base seed 链接已验证有效候选，别名拥有各自精确出现位置。禁止未定稿候选成为普通全局跨任务缓存；不同seed/配置不能借用。`asset_pool.py:658` 对源与目标精确身份进行事务CAS，不覆盖其他已持久引用。
- `services/synth.py:3272,3349`、`services/asset_pool.py:716,779`：所有配置首轮结束后的尾窗仍按原4倍字符预算有界；跨尾窗别名只保留已识别 SQL 行元数据，以候选资产、base seed、attempts/budget、rate 完全相同为条件，共用同次物理试验和原子更新各自引用。其他窗首次扫描定稿行才补报对应逻辑句/字进度，避免重计。新音频硬QC不合格或未改善，只增加已实际尝试的预算且保留最佳有效候选。正常语速或剩余预算耗尽即定稿；若其他活跃资产已占同 variant key，候选只用于该出现位置，不登记额外全局变体，不改其他书或共享资产。整块发布要求全部候选已定稿，故失败/停止不产生虚假完成。内存不足则停止安全保留已持久候选，未发出下一试验。
- `services/library.py:2619,2926,4053,4080`：沿用 first_pass/retry/idle 两阶段调度，硬失败计数独立。`retry_soft_pending` 是本任务已匹配尚待择优出现位置；`retry_soft_attempted` 是实际种子试验涉及逻辑位置（含别名），`soft_tail_attempt` 阶段条目是实际物理引擎返回行；`retry_soft_finalized` 包括保留旧有效版与更快版。`checkpoint_soft_parts/chars` 是真实已持久覆盖的子集，不是可播放 ready。池 `pending_soft_refs` 为未决标记总数。

**隔离验证**：`tests/test_durable_soft_tail.py` 新增原子初候选/尾部更新故障注入、兼容别名/变体冲突及旧引用GC保护、超过16物理批不插播、35慢句B32（首轮72句结束后才32+3重试且两次硬QC失败仍保留原版）、跨两个独立尾窗/跨书同句seed43后停止重开只补44一次、章节覆盖在引用数不变时准确取消待择优标记。旧硬失败转软中途停止也验证仅剩预算种子重试。该部分为隔离CPU业务入口测试，当前生产任务未中断，真实GPU收益仍须同采样条件对比，无虚构GPU成绩。


#### 同576句真实性能诊断基准：低谷与空槽不同（2026-12-25）

正式任务安全停止并获得独占GPU授权后，使用 `scripts/benchmark_long_rtf.py --confirm-offline --fixture-count 576 --variants 4 --engine-diagnostic`，同历史异步QC基准的固定fixture（SHA `4a85953e4d8d78ec1a4a7a55326edfeded66ed40173ede60486974050cd0b4d4`）、同B32/四变体/四包窗口/真实Opus和SQL；额外只在隔离脚本内记录**已有宿主边界时钟**的起止，低频driver约1秒，不增加CUDA同步。独立TEMP，未读写真实书籍或语料。

| seed | 逻辑句 / 物理槽 | 字符范围 | 引擎s | 自回归s | 解码s | 合格音频s | 有效槽帧 | driver采样均值 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| 42 | 128 / 32 | 2–66 | 20.646 | 15.322 | 4.231 | 967.20 | 90.8% | 90.4% |
| 42 | 8 / 32 | 67–74 | 12.862 | 12.027 | 0.619 | 148.32 | 21.5% | 98.5% |
| 43 | 128 / 32 | 2–52 | 21.608 | 16.711 | 4.281 | 976.48 | 85.9% | 94.5% |
| 43 | 8 / 32 | 52–72 | 10.829 | 9.873 | 0.616 | 136.88 | 23.0% | 94.9% |
| 44 | 128 / 32 | 2–52 | 22.231 | 16.983 | 4.440 | 1030.48 | 89.9% | 91.8% |
| 44 | 10 / 32 | 52–75 | 11.783 | 10.515 | 0.938 | 167.60 | 27.3% | 96.1% |
| 45 | 128 / 32 | 2–71 | 23.017 | 17.723 | 4.527 | 1058.96 | 92.3% | 92.0% |
| 45 | 4 / 32 | 71–79 | 12.218 | 11.556 | 0.336 | 79.76 | 12.2% | 98.8% |

四个普通窗512新资产共87.503s；4个余批仅30新资产，却占47.692s（引擎总时间35.28%），其中43.972s是自回归。**余批 GPU driver 读数反而满载：43个窗内采样平均97.14%、没有<50%；这不是已观察到持续42%的直接证据，而是高利用率下空算浪费。** 剩余最长句落在末批：业务先同长度分桶再稳定按变体/seed分组（synth.py _batch_order / queue_key / 窗口规划），引擎仅对窗内反转（qwen3tts.py _run_chunked_batches）。四组各128+8、+8、+10、+4，真实尾部宽度不足但按物理32图运行。不要为提高占用增加冗余槽帧。

另外原driver日志的3个<50%窗内样本对应正常128句启动边界（实际时间线，以driver采样时刻前约1秒的重叠估算，非逐kernel）：
- 39%：首窗Graph准备527ms、vendor prompt135ms（首窗捕获4次）。
- 33%：此前小窗codec尾264ms、新窗vendor prompt366ms、prefill与循环启动。
- 46%：此前小窗codec尾193ms、新窗vendor prompt288ms、prefill与循环启动。

全8窗 tokenize/H2D仅0.186s、cache清理前后约0.087s、普通窗的vendor prompt1.025s、解码共19.989s；7个窗间宿主引擎API间隔0.106s。不能将GPU低谷全部归给Tokenizer、显存释放或QC；没有发现持续15秒的低driver利用率。

本轮任务137.027s，暖机23.692s，严格RTF0.030012；同旧异步QC对照126.809s、RTF0.027774，542个新独立资产/4565.68s、576/576、完整QualityReport及原始PCM hash逐项一致。单轮时间有所波动且driver采样频率不同，不归因于诊断开关。最低driver free3679MiB、峰reserved9576MiB、无QC/编码容量等待、未遇自然慢速候选（重试/失败/EOS cap/fallback均0）；此臂不验证自然慢速重选性能。报告和宿主时间线保存在隔离临时目录 `ebook-engine-diagnostic-54f6f66a-e12f-45b4-98e3-538af2cad385`。

新增基准CLI `--refill-queue-batches 5` 仅设置隔离实验既有逻辑窗口cap，默认仍4、生产配置不改，fixture-only 验证同SHA。其真实收益需要同语料另臂验证，不能把预计少4个尾窗直接当作净提速。


### 同配置最后小余批的自适应连续补位（2026-12-25）

**已验收**：正式物理Batch32和配置默认四包（128逻辑句）不变；只有该兼容 seed/config/voice 组的**最后**不足一物理批的余数（129–159条总数）才在安全条件下合并到一窗。没有全局提高所有窗口、混合不同音色/seed或修改 CUDA 模型。默认内部开关 `NOVEL_TTS_REFILL_TAIL_MERGE=1`（设0恢复原分窗；不新增页面开关）。

```mermaid
flowchart TD
 A["按预计时长和原有变体/seed分组"] --> B{"在本组尾部？base < N < base+B 且 N<=160"}
 B -->|否| C["原配置窗口（B32物理槽 / 默认128逻辑句）"]
 B -->|是| D{"正式异步QC、明确seed、同Custom音色/指令、全为未命中且字符预算允许？"}
 D -->|否| C
 D -->|是| E{"实际可用RAM ≥ max(512MiB,2×预计原PCM+128MiB)？"}
 E -->|否或未知| C
 E -->|是| F["按实际N建立QC最大预约和本线程TailPlan授权"]
 F --> G{"实际图类型/宽度一致，既有Graph/显存准入通过？"}
 G -->|是| H["既有B32连续补位（实际逻辑N），原序恢复"]
 G -->|明确未生成前准入拒绝| I["释放预约、退出原try/traceback，本start禁再次合并；重回原窗口和stop检查"]
 I --> C
 G -->|EOS/实际推理等其他故障| J["沿既有真实失败隔离和partial PCM保留逻辑"]
 H --> K["原QC、SQL持久提交、原文出现位置与时间轴"]
 C --> K
```

实现：[engines/refill_windows.py](../synthesis/src/novel_tts/engines/refill_windows.py) `candidate` 只接受窗口超出的1..B−1个尾行、逻辑总量≤160；`compatible_voices` 比较实际的voice_id/content_hash/speaker/instruct；线程本地 `approve` 和 `matches` 限定生产调用的准确行数、物理宽度与原始cap，异常自动复位。直接/实时/手动/seed=None/未知RAM/普通图均保持原调度。不扩充原分组，不变更语料键。 [services/synth.py](../synthesis/src/novel_tts/services/synth.py) `synthesize_groups_streaming` 窗口选择、预检及 `rejected_tail_starts` 在同seed队列剩余量检查候选，依然遵守实际输入字数预算、stop、已有合格语料和异步QC唯一交付所有权。 [quality_pipeline.py](../synthesis/src/novel_tts/services/quality_pipeline.py) `adaptive_tail_ram_ok`、`InsufficientWindowRAM` 在已获取和预检后复核实际RAM；不会将QC worker其他MemoryError误认为扩大窗口拒绝。 [qwen3tts.py](../synthesis/src/novel_tts/engines/qwen3tts.py) `_run_chunked_batches` 独立执行相同授权，防止业务合并而引擎再次按128拆开。 [qwen3tts_graph.py](../synthesis/src/novel_tts/engines/qwen3tts_graph.py) `GraphAdmissionExceeded` 仅标记已有图容量/显存确定的生成前检查，保留原GraphBudgetExceeded和真实EOS错误类型；仅这一种无已生成PCM的拒绝从引擎返回业务原窗口，使用相同明确 seed 重新调用（原有 `_apply_seed` 语义），不吞掉实际生成/质量失败，不扩大物理图或放宽15%保留线。

**三臂真机验证**：使用前述同576句、四变体、同一文本SHA、正式完整入口、真实QC、24kbps Opus、异步流水线和15% VRAM保留；每臂独立TEMP和进程，初始暖机与后验审计不计入本表任务时长。实验B设现有四包上限→五包；实验C为实际提交自适应代码、配置仍四包、仅早期小余合并，非永久五包。

| 指标 | 原4包基线 | 固定5包实验 | 实际自适应（默认4） |
|---|---:|---:|---:|
| 物理Batch | 32 | 32 | 32 |
| 逻辑窗 | 128+8 / 128+8 / 128+10 / 128+4 | 136 / 136 / 138 / 132 | 136 / 136 / 138 / 132 |
| 实际引擎调用s | 135.195 | 101.109 | 98.690 |
| 完整任务s | 137.027 | 105.965 | 103.098 |
| 合格独立音频秒 | 4565.68 | 4590.80 | 4590.80 |
| 严格端到端RTF | 0.030012 | 0.023082 | 0.022458 |
| 含暖机RTF | 0.035202 | 0.028462 | 0.027622 |
| 有效槽帧 / 平均有效B | 64.76%, 20.72 | 91.87%, 29.40 | 91.87%, 29.40 |
| 真实补位次数 | 384 | 414 | 414 |
| QC通过/独立资产/逻辑句 | 542/542/576 | 542/542/576 | 542/542/576 |
| QC/压缩容量等待 | 0/0 | 0/0 | 0/0 |
| 失败 / 重试 / cap / fallback / 降级 | 0/0/0/0/0 | 0/0/0/0/0 | 0/0/0/0/0 |
| torch峰reserved（MiB） | 9576 | 9902 | 9902 |
| driver最低free（MiB，CUDA保留2442） | 3679 | 3591 | 3802 |
| 原PCM最大未来预约（十进制GB） | 1.009 | 1.087 | 1.087 |
| 实际综合PCM峰（十进制MB，含多阶段） | 219.4 | 304.1 | 314.3 |
| GPU driver均值 | 92.66% | 87.32% | 87.91% |

正式自适应同样本较原基线**少33.929秒（24.76%）**，引擎少36.505秒，严格RTF改善25.17%。两新臂同542条原句+原始PCM SHA256+完整QualityReport逐项顺序完全相等，共同摘要 `899171a494364ab1e5102076802052ae9f4fb0b16a1cec6dc9ad877a65f41f25`；与原分窗基线不是相同PCM（共享随机流、补位顺序改变），均逐条真实QC通过。3书均192句/20块，共576正式引用、60块全核验及无持久pending，原语料所有权/位置不变。自适应计数 requested=4/windows=4/rows=542，CPU RAM/Graph拒绝均0。显存峰增326 MiB，最低实际driver余量仍比保留线多1360 MiB；综合PCM统计与单个QC队列限制并非同口径。不要以GPU满载为性能指标：本次均值略降同时实际严格RTF与有效帧显著优化。上面为该特殊小尾占比较高的固定样本的实测，不承诺所有长书都快25%；若实际大队列整128窗比例更高，收益取决于真实小余批。

CPU回归 [tests/test_adaptive_refill_tail.py](../tests/test_adaptive_refill_tail.py) + 既有长补位、EOS、性能、async QC、观测 **47/47**：覆盖最后129..159、排除160、不同音色、未知/不足RAM、direct136仍旧128+8、scoped136单窗、确定生成前拒绝→旧128+8且136句精确仅一次提交、停止边界及异常复位。GPU三臂原始报告：`ebook-engine-diagnostic-54f6f66a-e12f-45b4-98e3-538af2cad385`、`ebook-engine-refill5-ab-89d26c18-ac35-4008-a6b3-f60c3552548c`、`ebook-adaptive-tail-final-47e9059e-94aa-40c9-bef7-44201485a1bb`（系统TEMP，未接触生产语料）。所有测试进程已退出，正式服务由主代理恢复。


### 跨原128句窗口连续补位：正式批量服务层契约（2026-12-25）

旧路径中，`library._reader_window_chars()` 默认0，已为同配置的选择范围建立全书文本身份、历史语料和别名计划；但 `synth.py` 原每个固定四包（默认4×B32=128句）调用一次引擎，必须等待这一逻辑窗所有槽位收尾、音频返回，再开始下一窗。**跨窗补位只针对该推理调用边界**，不是取消书籍/章节身份、物理B32、每句生成上限或安全预算。已配置外层字符窗口仍相互独立，避免擅改用户的显式内存边界。

```mermaid
flowchart TD
  A[正式首轮：原文位置/分句/哈希/seed/变体及历史检索] --> B{新流式开关启用且适配的长组?}
  B -- 否 --> Z[原有128窗与已验证末余合并策略]
  B -- 是 --> C[同实际声线style/配置/seed的稳定ordinal计划；长预计时长先行]
  C --> D[引擎有限ready token/Prefill + 固定GPU槽连续EOS补位]
  D --> E[有界解码包需要的PCM内存预检 before_decode]
  E --> F[结果携带原稳定ordinal，乱序完成也可]
  F --> G[独立CPU QC队列 → 原batch8编码/SQLite事务]
  G --> H[句级提交、别名附着、原序组装；硬/软真实失败候选留到整体尾部]
  D --> I{用户停止/阅读优先/后续安全准入拒绝?}
  I -- 否 --> D
  I -- 是 --> J[停止新增槽位，已接入安全收尾并交付；释放模型锁]
  J --> K{停止原因}
  K -- 阅读优先 --> L[等待阅读请求结束，只续未接入的稳定后缀] --> D
  K -- 后续预算拒绝 --> Z
  K -- 用户停止 --> M[排空已返回结果与QC/SQL，未接入不记失败]
```

**实际准入条件（真机验证通过，正式全书批处理 默认启用；环境变量0可退出）**：`NOVEL_TTS_CROSS_WINDOW_REFILL=1`，引擎具备 `synthesize_batch_stream` 能力、Qwen3-TTS、正式全书首轮、异步QC+句级持久化、continuous 与 incremental_penalty 开关、物理 batch>1；确定 seed、同 resolved voice_id/content_hash/speaker/instruct 与原 seed/variant bucket、满足原 padded 字符预算。长组至少达到 `batch_size×(configured_refill_packs+1)`（默认160），保留已验证旧128及129–159末余合并路径；无合格长组、未打开开关、直播/手动/硬软尾部仍原逻辑。服务提供只引用既有计划的惰性 `Sequence`，未把全部文本转换为在 GPU/CPU 驻留的 token/PCM 数据。

**接口与边界**：`engines/refill_windows.py:12,17,25` 的 `StreamUnavailable` 明确仅允许在尚未接入任何slot、没有返回PCM/错误前拒绝；`StreamResult(admitted,emitted,interrupted,reason)` 的前两项为实际连续接入前缀/上报结果数，按提供顺序接入不跳号。`services/synth.py:3003,3206,3227,3237` 负责精确分桶、有限文本序列及会话。引擎每次回调最多物理B32结果，携原序ordinal，允许EOS顺序不同。服务核对所有回调ID恰好覆盖接入前缀且唯一，重复同状态与长度的ordinal首结果唯一权威，不重复计数/写盘；冲突、越界、晚拒绝、声称未接入却返回记录等为明示错误，不能回退重复整组。只有明确未接入的后缀可进入旧路径，或阅读交互释放后再续流；用户停止不发新槽位，已返回结果正常排空。突发系统故障仍只保证已提交的真实成果，未提交行下次基于持久断点恢复，绝无假失败计划。

`services/synth.py:3263,3278,3300,3372` 的 admission 查询无业务锁；解码前 `before_decode(indices)` 按实际有界包及最高音频长度保守预留现有QC内存配额，解码结果须同稳定ID预留相符（纯错误包可无PCM预留），有异常或取消均释放预约。QC继承原两个保留窗/真实容量等待/应急同步保护，不把所有已接入推理文本当作PCM占用，也不在正常情况下为每个句子等待SQL。线程故障不重播已提交结果，不把未处理行标成硬QC失败。`services/synth.py:3011,3039,3134` 的页面批次进度为原安全计划的已完成等价值，避免每个小结果包四舍五入虚增；字/句完成仍由原实际QC/持久提交路径决定，跨书原序清单、音频样本长度与播放时序不变。

**隔离验证**：`tests/test_cross_window_service.py` 的正式 `_run_batch` 路径 mock覆盖579个物理生成位置跨三书/两seed、同句别名、反序结果及重复回调、硬失败/有效慢候选集中尾部；416句中停止实际67句（64已成块、3已持久但尚未成块），重开仅新生成349句；阅读请求释放/续未接入64+64，再因后续预算拒绝把288个未接入位置交旧引擎；零接入拒绝可回旧路、晚拒绝不重播；CPU worker故障、低RAM、未预留PCM/错误前缀不产生假失败；4个seed各160句且144句旧末余合并保留，历史已命中排除、开关关闭路径保持原128+64。音频为隔离 mock数值PCM，不代表真实Qwen音色或GPU性能。上述服务mock验证阶段未默认启用；后续真实 GPU、greedy、内存与长队列效率验收结果见下方，验收通过后正式全书批量默认启用。


**Graph容量提前触顶的同种子官方恢复**：滚动引擎实际无EOS且图容量 `limit < requested_limit` 时才能设置 `full_budget_recovery`（`engines/qwen3tts_stream.py:385`），与句子真正达到请求上限的硬失败区分。`services/synth.py:154,2531,2796,2800,2904,3141,3534` 将真实失败写入原精确身份的 SQLite 账本，新增一次待官方完整预算恢复标记；所有书首轮结束后同原seed、原引擎输入独立批次，通过 `engines/refill_windows.py:30` `force_full_budget()` 令旧引擎仅进入原显存安全的官方完整预算路径（`qwen3tts.py:764,1315`），不再插入首轮或重做成功句。实际失败的同seed恢复不消费换seed预算，例如首轮42、官方42失败、再正常43/44；终态尝试数仍记录全部实际尝试。一旦真实官方结果提交失败账本，恢复标记消耗一次，重开不得重做42；合格或慢合格则原持久候选路径继续（慢合格仍保留原换seed余额）。真正达到上限不做同seed恢复。`tests/test_cross_window_service.py` 额外3项验证零换seed预算仍完成一次合法官方恢复、真正上限不冒充容量、官方失败后停止恢复只执行43、官方慢合格仍有43/44；30项相关CPU隔离回归全通过，21.367s。未单独占用GPU测试这一补丁。


#### GPU 引擎滚动状态机与真实验收（2026-12-25）

`engines/qwen3tts.py:1263` 的 `synthesize_batch_stream` 只允许正式服务明确选择的、同声线/配置/seed 的长 CustomVoice cohort；`engines/refill_windows.py` 管理 `NOVEL_TTS_CROSS_WINDOW_REFILL`（正式批量默认 `1`）开关，`0` 随时恢复原 128 窗及已验证的自适应小尾合并，不改变朗读/单句/旧同步调用。`engines/qwen3tts_stream.py:36,128,162,230,280,325,373,398,487,546,572,604` 分别负责 vendor 输入截获（独占模型实例、finally 恢复）、固定 Graph 准入、滚动槽位、下一包 Prefill、槽位补充、整帧 AR、真实 EOS / cap、解码、指标、异步 QC 交付、循环、入口。`engines/refill_stream.py` 的 CPU ordinal ledger 是原句归属与本地位置的唯一权威，提交队列只认提交后回调，不能把顺序完成误当成原文顺序。

```mermaid
flowchart TD
  A[同配置和 seed 的稳定序号队列] --> B{首个 B32 和工作区通过预算?}
  B -- 否 --> C[未接入任何句: 原安全路径]
  B -- 是 --> D[固定槽位 KV 初始 Prefill; 仅一包待接入 token / scratch KV]
  D --> E[Talker + Full SubTalker 共享多档 KV Graph; 每4帧 EOS 检测]
  E --> F{到 EOS 或真实 cap?}
  F -- 否 --> E
  F -- 是 --> G[保存本句16码本; 排除 EOS 帧; cap只返回错误]
  G --> H{停止准入或显存/容量不足?}
  H -- 否 --> I[立即替换空槽全状态; 保留其他在途槽位]
  I --> J{完成码缓存达到16句/等待64帧?}
  H -- 是 --> K[余下已接入句安全收尾; 未接入序号留给外层]
  K --> J
  J -- 否 --> E
  J -- 是 --> L[预留CPU PCM; 同一GPU按现有320帧预算解码≤B句]
  L --> M[真实PCM + ordinal独立包; 后台QC/压缩/SQL]
  M --> E
```

边界：只有首个 B32 与后续一个 ready pack，不保留整个 cohort 的 latent/hidden tensor；每槽单独 prompt width、年龄和实际 cap，复制该槽位 KV 前缀后清除整行注意力 mask，重置 RoPE delta、logits、hidden、trailing、EOS、采样 history 和位置；用 CPU 的活跃最大位置选择共享 KV 档，允许短图降级；退出时最多2B的已完成码缓冲，PCM交付最多B，实测包远小于旧128/136；同 GPU 上 AR 与 codec 按有界节拍串行，**不是**双 GPU stream 同时计算。15%显存 reserve、CPU RAM 与QC预留全部保留；编码途中出现未满足资源约束时停止接新槽，排空已接入，不将未接入的后缀计为失败。真实 cap与请求全部预算区分，容量不足只对该失败句同原seed尾部官方恢复一次。异常不重放已经回调成功句。随机采样的全局 RNG 消费次序因 slot 调度改变，不能保证新旧 WAV 哈希一致；逐句定位可复现性须明确为相同调度条件。关闭随机采样的真实首二帧编码一致性是验收门槛。

**真实 greedy**：`scripts/benchmark_rolling_greedy.py --folder <全新系统TEMP目录> --confirm-offline --width 8`。本机 0.6B CustomVoice，关闭主/副码采样，24 synthetic 句子（3包），独立 ordinary batch vs rolling：24/24首帧、第二帧完整 logits 最大差均0.0，24/24各16码本编码前缀全等；5/5自然 EOS 句完整编码、EOS与精确解码输入码一致，19句双路径共同到达真实请求上限，不视为合格音频或完整EOS成功。24/24原序号唯一、乱序完成可还原。声明：该诊断截获**内部编码**，不运行codec或输出音频。峰值GPU reserved 4602MiB，结果报告 `rolling-greedy-20261225-023420/greedy-report.json`（系统TEMP）。

**同文全链路配对**：`scripts/benchmark_long_rtf.py --folder <全新系统TEMP目录> --confirm-offline --fixture-count 576 --variants 1 --engine-diagnostic --timeout 180`，仅测试进程分别 `NOVEL_TTS_CROSS_WINDOW_REFILL=0/1`。固定seed42、相同576句文本SHA256 `4a85953e4d8d78ec1a4a7a55326edfeded66ed40173ede60486974050cd0b4d4`、同24000Hz Opus24kbps、B32、真实520独立素材、3书各192句，模型预热后计时，均通过同一QC、异步SQL、完整复原/索引校验。

| 真实指标 | 旧128+自适应尾合并 | 跨窗连续补位 | 口径 |
|---|---:|---:|---|
| GPU会话实际准入 | 128/128/128/136 | 512 + 安全退回8 | 物理B始终32，后者31次已完成PCM包、另1次旧路径 |
| 热模型全流程(s) | 91.160 | 82.803 | -9.17%，新旧均含QC/压缩SQL收尾 |
| 严格RTF（新资产合格时长） | 0.020176 | 0.018287 | -9.36%，均小于0.05 |
| 引擎调用墙时(s) | 85.220 | 81.028 | -4.92% |
| Autoregression 互斥墙时(s) | 65.233 | 60.475 | -7.29% |
| Codec 解码墙时(s) | 16.635 | 17.590 | +5.74%，小包输出的代价，不是解码提速 |
| 真实新合格音频(s) | 4518.24 | 4527.92 | 约+0.21%，随机调度PCM哈希允许不同 |
| 有效帧 / 平均有效GPU槽位 | 88.78% / 28.41 | 95.71% / 30.63 | +6.93个百分点 |
| GPU AR 总步数 / 补位 | 1988 / 392 | 1848 / 480 | 总调用内聚合，不是图捕获次数 |
| Driver GPU平均 / <50%采样率 | 85.87% / 9.30% | 90.23% / 1.28% | 约1s采样，不能替代RTF |
| 峰值 torch reserved / 最少driver free(MiB) | 9760 / 4009 | 10578 / 3397 | +818MiB；均高于2442MiB安全floor |
| QC峰值PCM / QC+编解码综合峰值 (十进制MB) | 178.84 / 431.98 | 28.15 / 83.07 | 实际内存，不等于预算上界 |
| 编码队列峰值片数 / QC尾等待(ms) | 185 / 2668.7 | 64 / 15.3 | 两组容量等待均0 |
| QC通过/新资产/完成原句/最终失败 | 520/520/576/0 | 520/520/576/0 | 60块全文引用和音频核验，零未处理断点 / 零.part |

新组确实在第512句后 `ready_vram` 保守工作区预留不足；此时仍保留系统15%显存余量，已接入句安全完成并准确提交，唯一未接入的最后8句由原路径0.982s补足。该测试证明**资源拒绝后的精确后缀接管**，并非废弃安全阈值或重算512句。系统TEMP报告 `rolling-ab0-20261225-023037/report.json` 与 `rolling-ab1-20261225-023511/report.json`（附原始质量、采样及每回调IDs）；两组520条实际原PCM+质检摘要分别 `00c10334a1aaf1dd840103ed250a6e659754c6074ad2bc627c97b6760710a83d` / `eacfc775bfd2f709bcffcaee0201f8b3215595028ef0a023e7924b2b7ba44a3c`；实际random调度不同而 greedy 真机一致，不能混为一谈。新物理图统计记录按每次PCM交付计，不能把32条记录当作32次捕获或32个独立GPU session。

**回归**：`tests/test_rolling_refill_engine.py`、`tests/test_cross_window_service.py`、旧adaptive、dispatch、EOS、性能观察、异步QC合计67/67 CPU-only通过；实际Fake模型401句的完整编码和第一/第二帧、不同prompt宽度及256/512/768/1024多档升降、超限、stop精确前缀、提前承认拒绝、编码异常取消预留、同seed官方恢复并清理ContextVar均测试。以上A/B为本机实际工作负载，不保证所有长书同样收益；同seed/声线兼容队列不足或RAM/VRAM不安全时继续旧路径。下一个可验证对象为 codec 17.59s 的320帧分组、解码后D2H、工作区预留的精确成本，不能在未做同参质量/显存对照时随意解除保护或谎称并行。


### 质检不合格清单：统一实际异常候选与按需试听

```mermaid
flowchart TD
  A[批量页展开质检不合格清单] --> B[按范围/状态/类型请求当前100条元数据]
  B --> C{真实数据来源}
  C --> D[实际失败账本：硬质检待重试]
  C --> E[已持久 soft marker：语速待尾部择优]
  C --> F[旧终态失败/解决记录]
  D --> G[核对真实书章/块/原句位置]
  E --> G
  F --> H[沿用原版本校验与操作规则]
  G --> I[只读显示类别、原因、当前状态及实际尝试次数]
  H --> I
  I --> J{用户点击试听且已有合法音频?}
  J -- 是 --> K[单条只读音频响应：现有候选或日志WAV]
  J -- 否 --> L[无可试听音频，或继续浏览；不合成不自动播放]
  H --> M{终态可操作且未被待择优有效候选保护?}
  M -- 是 --> N[原勾选重试或预览确认删句]
  M -- 否 --> L
```

| 清单类型 | 实际凭证 / 标签 | 状态与操作 |
|---|---|---|
| `hard_pending` | `retry_failures` 已实际失败的精确身份（非未尝试计划） / 硬质检不合格 | 待尾部重试；已有失败日志可试听。真实完整PCM及精确身份校验通过可人工确认，否则禁用；正常批量运行中也可审批 |
| `slow_pending` | `pending_slow.state=pending` + 已持久 `pending_parts` / 语速不合格 | 已通过基础质检，等待尾部择优；可试听当下已提交有效候选；正常批量运行中也可人工保留，不可按旧失败操作重试/删句 |
| `terminal` | 原 `failures` / 最终质检失败 | 未解决/已解决/本机同步待重试，原64位记录ID及操作协议不变；可用日志音频按需试听，具有准确音频出处的终态才可人工确认 |

- `services/quality_issues.py:list_issues`（L244）以只读 WAL 元数据分页，待择优软→待处理硬→终态的稳定顺序（优先展示真实可试听慢候选，类型筛选仍可单独查看硬失败）；同一失败数据库快照完成终态/待重试计数和查询。通过只读 ATTACH 与精确 scope、group/config hash、句片索引、part key 对账，若已提交有效 checkpoint 却因骤停残留旧硬失败记录，不重复展示。`_scope_rules`（L41）本次/上次范围是该批选定书、音色版本、章节中尚未解决的候选（包括恢复的旧断点，不伪造另一个 task_id）；历史范围可单书筛选。`_location`（L98）只加载当前页相关书章，块内容 hash 匹配才显示原句/位置；旧版本不匹配提示不可定位，不拿新书句子替代。
- `api/reader.py` L340 `/api/v1/reader/batch/quality-issues?offset&limit&status&book_id&task_id&kind`，API默认50/上限200，页面100条滚动/范围滑块；L351 `/batch/quality-issues/{issue_id}/audio` 仅对实际记录只读返回已有音频，候选已定稿/清理或日志缺失返回404，不启动模型，不合成、不新写失败语料。`quality_issues.py:_read_soft`（L314）按 owner/generation/sentence/part 及 pending 状态获取精确资产，核对压缩BLOB摘要及样本范围；独立压缩句直接返回现有Opus/WAV/FLAC，如历史合并包切片则在系统TEMP解码并验证准确片段。只允许记录真正指向当前数据目录 `logs/tts-failed/` 下的WAV，路径穿越、外部文件、无效头/超出64MiB安全界限均拒绝，不接受任意客户端路径。列表不读取BLOB、只检查元数据与文件存在性，按键才有音频I/O。
- `terminal_soft_conflicts`（L173）以及 `library._selected_failure_rows`：若旧终态同一原始句已有待择优持久候选，统一清单标记不可操作，实际重试/删除后端也拒绝；普通终态仍走原版本检查/预览确认，待重试和待择优用独立非旧ID格式，即使直接调用旧动作API也不可能误删这些记录。最终跳过计数、首检/重试计数、软候选数量以及原质检/连续补位状态机完全不改。
- `synthesis/web/batch.html` L351、L1934、L1943、L2155、L2174、L2262：原稳定DOM、100条分页、最多200个可操作终态勾选保留；展开且页面可见的运行中面板同筛选15秒限频，无重新生成和音频预读。独立共享播放器（`preload=none`），仅明确点击试听请求一个音频；列表刷新无自动播放，切换筛选/关闭面板停止播放器。类别徽标、原因、原文、待处理状态及类型过滤分开显示，最终跳过徽标仍然只计原最终失败。

**隔离验证**：`tests/test_quality_issues.py` 4项覆盖三类分页、真实书章哈希/选章筛选、SQL authorizer 禁止读 BLOB 仍能查询、实际已有 WAV HTTP 试听与样本一致性、外部路径拒绝、定稿后不可试听、待处理与旧冲突终态动作保护；`tests/test_batch_window_ui.py` 实际JS窗口交互验证900条仍100条当前DOM、三类徽标/筛选、仅终态勾选、点击试听及刷新不重播。另16项既有看板JS统计全通过。所有测试独立临时数据，不中断生产任务，不读/改用户真实语料。

`tests/test_batch_progress_layout.py` 真实隔离 Chromium（独立临时服务端口、无生产数据）18.849秒通过：打开三类型清单，实际DOM确认仅终态可勾选，可信鼠标点击偏慢候选后才发出单次音频请求并载入静音测试WAV，关闭播放器后移除src。结合4项统一API、7项原失败流程、6项软尾部持久、1项前端窗口回归，共19项Python/真实浏览器测试通过，另16项JS统计测试通过。


#### 真实失败音频的异步留存与精确阈值说明

**已核实的正式服务问题（本次修复前，只读查询）**：统一API共164条，其中99条硬质检待重试全部没有可试听音频，60条慢候选及5条终态失败全部有音频。旧列表先展示硬待重试，首100条几乎都是不可试听；真实失败日志目录只有11个WAV/11个JSON，最近WAV为2026-12-24 22:03:59。原因是正式首轮 `defer_hard` 原先只保存实际失败账本、未留存返回的失败PCM，非播放器故障。历史未保留PCM不能重建，真正无EOS/无PCM的错误也永远不能试听本次不存在的音频。正式运行任务未被本次操作打断。

```mermaid
flowchart TD
  A[当前真实硬QC不通过] --> B{实际返回非空PCM?}
  B -- 否 --> C[实际失败账本 + 未返回PCM说明]
  B -- 是 --> D{有界诊断队列可直接准入?}
  D -- 否 --> E[实际失败账本 + 明确未留存原因]
  D -- 是 --> F[先提交失败账本及精确出现位置的诊断链]
  F --> G[后台独立单worker写既有PCM的诊断WAV]
  G --> H{实际文件完整且有磁盘额度?}
  H -- 否 --> I[明确无可试听/保留此前实际失败音频]
  H -- 是 --> J[独立索引关联真实失败尝试和音频文件]
  J --> K[待重试或已原子转终态均可试听]
  F --> L[GPU继续正常连续补位；不等待诊断写入]
```

- `services/synth.py:2912 defer_hard`：只对真实硬失败并且实际PCM已返回的当前尝试进行捕获；一次物理生成只写一份WAV。每个逻辑出现位置拥有独立诊断链，所有同物理失败别名共用此文件；若之后分开重试，各链只关联自己的实际种子/尝试，避免串音。现有同seed容量恢复、硬软尾部预算、成功合成/持久句、进度与GPU调度不改变。实际失败账本先提交，再非阻塞提交诊断任务；失败、无PCM和未获容量不新增虚假音频引用。
- `services/failure_audio.py:35,44,85,101,168`：独立后台单worker，默认最多8个实际失败包、32MiB（float32 PCM与别名元数据预留合计），超限直接跳过诊断而不阻塞GPU/普通编码队列；配置 `NOVEL_TTS_QC_AUDIO_QUEUE_ITEMS`/`NOVEL_TTS_QC_AUDIO_QUEUE_MIB`，各自有硬上下限。实际失败PCM保留为诊断WAV（不是新常规语料或重新合成），日志总额度 `NOVEL_TTS_QC_AUDIO_LOG_MIB` 默认512MiB（0关闭），现有WAV/JSON也计入额度；跨连续任务后台worker的磁盘额度统一串行，仅后台扫描日志metadata最多每60秒一次，保留至少256MiB磁盘余量。达到限额明确显示未留存，绝不自动删旧文件。写入后才登记真实路径，失败/无效PCM/队列拒绝再现实际不可试听原因；任务末尾最多等待1秒正常收尾，余下已准入由有界daemon继续，不延迟无限等待。`failure_store.py:44,60,86,260` 新增独立 `quality_audio` 链索引，终态原子转移保留诊断链，文件晚写成功仍准确关联；不改正常语料索引、合成计数或失败预算。
- `services/quality_issues.py:228,311,417` 列表优先显示可试听的语速候选；按实际记录的诊断链或原合法WAV判断音频可用，明确显示保存中、队列容量、磁盘额度、历史记录未留存、无PCM等；若当前失败无音频但之前某次实际失败保存过，试听注明它的实际尝试序号和seed。仅明确点击试听读取已有文件，无自动预读，无模型调用。
- **精确软语速原因**：`services/synth.py:542 _SlowRate` 在实际QC判断处获取阈值（不是在以后查询时猜历史），`_slow_assessment` L556 保存候选实际秒/字、实际通过阈值、超出绝对差与百分比、总时长/可发声字数及原 QC 实测硬质检时长上限等。`asset_pool.py:130,679,744` 新增 `pending_slow_quality` 同一出现位置外键表，候选初次提交、别名关联、最佳有效候选替换的同一事务保存该候选实际评估；非改善/失败保留旧证据，释放引用级联清理元数据。原有 `pending_slow` 字段和旧数据无损迁移，不把缺失的历史阈值填成当前默认值。
- `quality_issues.py:253,286` 新候选例：候选 **0.440 秒/字，实际通过阈值≤0.400，超0.040 秒/字（10.0%）**；同时展示实际总时长÷可发声字数及原硬质检总时长上限（按短句/显式停顿宽容后的有效上限，并与硬质检基础秒/字阈值区分）。旧候选没有保存的阈值，则明确「历史阈值未记录；按当前规则对照」，只将已存实际语速与当前规则比较，不宣称历史阈值；旧硬阈值未知则显示未记录。硬失败时长过长/过短或生成触顶依据已持久的实际QC指标/限额显示，不编造其他阈值。

**验证**：44项组合业务/QC/长队列回归通过；18项包含实际 `_run_batch` 同文失败别名、HTTP/真实隔离Chromium、SQL语料查询、异步QC通过；最后21项针对性回归5.818s通过，包括实际0.440对0.400记录/历史对照、优化后替换/定稿FK清理、队列阻塞时非阻塞准入、巨量别名拒绝、物理文件只写一次而独立链后续不串音、终态晚写仍可试听，与源PCM一致性。真实浏览器实际渲染候选语速/阈值/差值及无PCM提示，点击时才请求音频。未改用户真实生产数据，下一次明确授权重启后启用。

### 人工质检认可与合格句语速对照（初版历史实现）

> 下方初版验证保留用于追踪差异。当前正在运行的正常批次可以手工确认，新的实际流程见下一节；初版“需暂停任务”的限制已取消。

```mermaid
flowchart TD
    A["质检不合格清单 · 用户明确点击"] --> B{"试听合格 / 标记为合格"}
    B -- "试听合格" --> C["按当前书、音色、速度及已知模型配置抽查实际已完成句"]
    C --> D{"真实持久音频，整句单片≥10个可发声字，当前语速合格？"}
    D -- 否 --> E["继续有界抽取；无样本明确提示"]
    D -- 是 --> F["显示原句、字数、秒数、秒/字；按需请求试听"]
    B -- "标记合格" --> G{"生成/维护锁空闲、用户确认当前音频版本？"}
    G -- 否 --> H["拒绝变更，可继续试听"]
    G -- 是 --> I{"待择优候选 / 硬失败"}
    I -- "慢候选" --> J["验证确切位置、原候选资产及CAS状态"]
    I -- "硬失败" --> K{"最后真实PCM、seed/尝试/配置/句片一致，且正常完成生成？"}
    K -- 否 --> H
    K -- 是 --> L["读取原始WAV，验证几何与可播放性，按原输出配置编码"]
    J --> M["池内同一事务定稿/提交此句 + 审计；不注册全局复用键"]
    L --> M
    M --> N["硬失败账本按原指纹核对退休；异常可重放"]
    N --> O["恢复任务直接使用此句，不再重试；整块齐全才发布"]
```

| 分支 | 判定、数据安全与用户可见结果 |
|---|---|
| 任务运行中 | 共用 library 非阻塞生成锁，人工确认后端返回409并显示原因。原音/参考试听仍可用。不会自动停止任务、插入一次GPU重试或与尾部择优争引用。 |
| 慢候选 | 令牌绑定当前候选资产、seed、实际尝试/预算、语速；二次核对书籍、块、分句、变体槽位、PCM及候选状态。同一事务 state=final、保留现有音频、原尝试计数不变，附人工审计。只影响所选出现位置，其他书共享候选仍待择优。 |
| 硬失败 | 仅允许时长过长/短、循环、边缘静音、宽带噪声等可人工判定的质检指标；最新真实诊断链的尝试、seed、采样数/率、确切配置、句片须一致。无EOS/引擎错误、无PCM、旧尝试、配置未知、非法/静音/超90秒等拒绝。保留原失败日志，以原输出格式写入精确SQL断点，不生成音频、不覆盖已发布块及其他有效断点。 |
| 旧终态 | 须有确切 approval_identity 及可核对的真实最后失败链；已有旧WAV仍可试听，但不可把历史不确定配置/种子/片段写进新书。旧待重试有匹配失败链且原同块唯一配置断点才可校验恢复。 |
| 重复点击/异常 | issue_id+音频指纹唯一；池内定稿和审计同事务，故障全部回滚；池与失败账本分库，先持久音频再按原账本指纹清理，异常可重放。旧硬待重试列表以真实池断点为准；旧终态不能覆盖待择优或已人工认可的有效同句。只有整块齐全、实际发布才计整块完成。 |
| 语料复用/空间保护 | quality_approvals 持久审计时间、原原因/尝试/配置/位置/原音摘要和资产；审计元数据不增加音频引用、不阻止孤立资产GC。人工认可配方保留原身份但全局 key/reuse_key 置空、标记 manual_qc；同一音频已有其他合格引用不受影响，不绕过4变体上限。 |

**合格句随机对照规则**：同书、同音色/速度、已知原模型配置优先；同书未找到才有界抽查最多8本同音色、速度、引擎的其他书。利用章节索引与已发布摘要随机挑选实际完成区域和字数相近位置；参考必须为当前整句对应的已定稿单片资产、至少10个可发声字，真实秒/字＝PCM采样数÷采样率÷可发声字数，且不超当前软语速阈值；人工豁免不当正常参考，未抽中允许换句。只读元数据、无全表随机排序、不遍历解码大池、常规15秒清单查询不执行抽取。返回原句、实际字数、时长、秒/字及5分钟有效的不透明ID，换句排除上次位置。试听时才重新核对当前句、精确引用、资产BLOB摘要，过期或删除返回404；原音仅旧尝试可试听而本次质检速度与原音无法对应时，明确不计算错误差值。历史模型细配置未记录的参考明确标注按音色/语速/引擎匹配。

**源码定位（2026-12-25）**：services/quality_review.py L23 _diag_exact、L99 _part_plan 使用原分句哈希复核、L189/211 验证失败原配置和现有PCM、L241 _retire_hard、L261 approve、L379/442/519 参考抽样/预览；asset_pool.py L132 审计表与索引、L817 checkpoint_compose 排除全局复用；synth.py L2912 原失败尝试记录准确配置、key/slot/文本，failure_store.py L90 终态转移保留身份；quality_issues.py L173 保护旧终态、L323 元数据分页。HTTP api/reader.py L367 POST /batch/quality-issues/{issue_id}/approve、L378 GET /batch/quality-issues/{issue_id}/reference、L389 GET /batch/quality-references/{token}/audio；synthesis/web/batch.html L2167/L2196 同面板对照与明确确认。模型推理、质检阈值、随机种子及正常尾部策略不变。

**实测与边界**：正式任务只读观察当时117条慢候选均有真实音频，100条硬待重试仅1条有实际失败音频，5条旧终态均有旧日志WAV但缺精确片段配置，保留试听、不直接批准。隔离56项相关CPU回归26.535秒全部通过，其中 tests/test_quality_review.py 7项覆盖真实 streaming 入口首轮3片（1硬失败、1慢候选、1正常），人工认可两片后原配置续跑零引擎调用、发布3句，人工片不入全局键、从实际已发布语料抽样与音频接口；事务故障回滚、跨书别名隔离、分库中断重放、无EOS/旧attempt/静音/历史证据不足拒绝、任务互斥。最终针对性16项22.829秒全过，包含真实隔离 Chromium 验证0.440与0.250秒/字差+0.190、换样、显式试听与确认POST及原分页。以上测试集合有重叠，不相加；系统临时目录、随机高端口、CPU mock，未改生产数据、未暂停或重启正式服务，未调用GPU。

### 运行中人工合格、保留历史与任务尾部定向重新生成（现行）

```mermaid
flowchart TD
 A["运行中的批量页 · 质检不合格清单"] --> B{"用户标记合格并确认当前音频"}
 B --> C{"真实音频 + 原句/书版本/配置/处置状态匹配？"}
 C -- 否 --> D["拒绝，无音频/未EOS/过期均不伪造"]
 C -- 是 --> E["验证原候选或实际最后失败PCM；不等待GPU"]
 E --> F["短事务 CAS：同一出现位置定稿、写入人工审计，清理实际失败账本"]
 F --> G["已标记合格历史仍展示，可试听，不再自动重试"]
 F --> H["通知当前合成所有者，交接点只计一次进度"]
 H --> I{"自动重试已在GPU中？"}
 I -- 是 --> J["丢弃该出现位置过期结果；未认可别名仍正常完成"]
 I -- 否 --> K["从后续自动重试队列过滤"]
 G --> L["用户勾选独立预约定向重新生成"]
 L --> M["持久队列 · 正常首轮和自动尾重试/已有写入先完成"]
 M --> N{"停止？"}
 N -- 是 --> O["队列保留，原音保留，后续续跑"]
 N -- 否 --> P["仅按原配置重生成用户所选句片"]
 P --> Q{"新PCM实际通过硬/软质检且原引用CAS仍一致？"}
 Q -- 否 --> R["保留原认可音频，显示真实失败/待恢复"]
 Q -- 是 --> S{"当前句在SQL断点或已发布？"}
 S -- 断点 --> T["新资产及该出现位置、审计当前指针同事务替换"]
 S -- 已发布 --> U["新配方、独立新引用和待发布计划同事务钉住"]
 U --> V["原子换manifest、更新时间轴/summary；成功后才退原引用"]
 V --> W["认可历史保留，状态已重生成，可再次试听"]
 T --> W
```

| 当前决策 | 触发和精确机制 |
|---|---|
| 不停GPU审批 | 仅正常全书批任务注册 review_coord.active；正常无人工操作时不增加逐帧/逐句数据库查询。API线程独立做合法音频验证/必要压缩，只有实际批准事务和失败账本交接使用短协调锁；无GPU推理在锁内。其他维护或非协调合成仍共用生成锁拒绝冲突。候选令牌绑定资产、seed、预算/实际尝试、语速；读取期间二次CAS，硬失败实际最新诊断链/ledger指纹重验。 |
| 已在飞的自动重试 | API事务一完成即成为已合格；合成状态所有者在QC交接/选择前同步通知，不由HTTP线程改内存进度。跨窗口之前的真实待重试标记与待择优集合清理；已经进入GPU的旧结果不能覆盖批准资产，允许其他尚未认可的同文别名独立完成。硬失败返回时过滤已批准出现位置，不二次产生失败；编码批次若lead已被人工接受，不将其手工资产传给其他别名，新原始结果仍独立写其他位置。单次实际批准或已有断点只计一次出现位置，整块齐全才发布。 |
| 保留历史 | active_review 默认未解决/待自动处理加人工记录；manual_approved 单独筛选。批准行 ID 为 approved-加审计token，状态、批准时间和原原因保留，按钮显示已标记合格且禁用，当前真实音频单独试听。原终态的手工解决不再重复显示两行。再生后参考当前资产真实采样时长，不拿历史指标冒充当前音频。元数据分页不读BLOB；历史资产已删除时明确无音频。 |
| 定向再生预约 | 对人工认可行独立勾选、ID及当前资产/队列版本令牌；一次1–200条。SQL quality_regenerations 队列状态 queued/running/prepared/succeeded/failed。重复预约幂等；不与终态删句/旧重试混选。运行中只排队，首轮、自动硬/软尾部全部及正常写入完成后才开始；空闲由独立后台线程持生成锁开始，明确停止批任务时不继续入GPU，未执行任务仍可续跑。 |
| 重新生成条件 | 逐条核对当前书+章revision、原句、片段变体、身份、模型版本/原采样参数/音色/语速的配置签名；按原配置仅改实际生成seed，兼容同seed/模型/配置组批（每包≤32条），没有历史复用替代新合成。新音必须通过基本及语速质检；失败/不匹配不替换。新seed失败后保存seed，暂停/恢复从下一个实际seed继续。未得到新音或不满足安全条件仍保留原人工认可音频，可再次预约。 |
| 替换与可靠恢复 | SQL句片原资产CAS后新asset引用+审计当前资产+再生结果同事务。已发布精确句片配方，只更换目标asset/count，其他句的资产ID与原音不变；按样本数重算时间轴，保持其余句原增益（如新音过响仅限制新音峰值）；用新generation持久钉所有配方引用，同时保存待发布计划，旧generation仍受保护。原子更换manifest、更新受影响章节summary/variant后才原子更新认可指针、再生状态并退旧引用。若JSON发布故障，prepared计划可恢复且零新增模型调用，旧引用未被误删。用户书已改版或原引用不再一致则拒绝覆盖。此功能不改正文和book_md5，不增人工通过的全局复用键，不删任何未确认历史音频。 |

**代码定位（2026-12-25）**：review_coord.py L13/33/42 任务间通知和唯一状态所有者；quality_review.py L261 approve/L347 _commit_approval 运行批次精确CAS；synth.py L2580 _sync_manual_local/L2609 manually_skipped，L2939/2962 自动失败过滤，asset_pool.py L763 advance_slow 在飞候选保留人工结果；library.py L2813 注册正常批任务、L2857 正常写入/自动尾部结束后启动定向再生。quality_issues.py L323/L454 历史分页及真实已有音频，quality_regen.py L31/81 历史与音频，L93 exact target，L147预约，L180原模型配置，L209/238样本时间轴和替换，L291待发布重放，L338真实尾队 worker、L426任务结束边界补接队列；asset_pool.py L139持久队列状态表、L132人工审计；api/reader.py L372 POST /batch/quality-issues/regenerate、L385 approve；synthesis/web/batch.html L1957/1964权限、L1995独立选择、L2242/2249审批后旧GET防回退及保持历史、L2258/2279审核与预约、L2303轻量轮询。旧普通已解决/待同步动作仍兼容；用户请求的人工保留及再生是分开的业务记录。

**实际证据**：改造前正式8111只读状态 running/first_pass，300条软候选抽样100条均有实际音频但旧审批全禁用，106条硬待重试（前100条6个有原音）、5条旧终态，未读正文或播放。隔离CPU-only综合60项回归29.413s全通过，包括真实 library._run_batch 跨窗口（后续正常句推理在飞，HTTP审批后预约；正常4句各一次，审批原句不再自动重试；最后只执行1句用户预约再生，进度4/4，任务done），实际硬+软在飞尾部审批、两书共享候选只批准A但B继续正常择优、原音历史与真实试听，以及失败重生成保留旧资产、成功仅选中句变更、另外两句资产完全一致、故障注入manifest换后summary失败时旧引用仍钉住，重放0引擎调用完成发布。前端代理2项真实隔离Chromium/JS验收19.886s通过：真实批页面运行时可批准、409竞态刷新、已标记历史/原音/混选及预约，旧GET返回不恢复过期候选；这组浏览器测试为隔离fixture API，实际后端由上述TestClient/SQL真实业务回归单独验证。系统临时目录、随机测试端口、mock模型；未暂停正式任务、未重启、未改真实语料或调用用户GPU。此功能不保证全部历史无音频/老配置缺失的记录可以人工认可，不取消现有无EOS、原文版本、存储完整性等硬安全保护。

最终针对性回归（含随后补足的候选GET与点击之间CAS、待再生真正停止/恢复）22项、25.826秒全部通过：候选令牌旧版本不批准且不写审计；暂停时队列仍queued、原认可资产不动，实际失败seed43后停止，下一次只从seed44续跑，成功仅更新原待发布句资产，不伪造整块完成。包含最终版的真实Chromium及JS窗口测试。与上面60项有重叠，不相加。对于现有老终态中已经不在本次批任务任何待处理块的手工认可，先真实持久相应句片并取消该记录的待处理资格；整块若仍未齐全，后续恢复该书任务时消费断点，不假装已发布。


## 生产任务约65.6秒GPU低谷：章节覆盖率统计去周期性全量重算（2026-12-25）

### 实际现象、证据边界

用户发现真实长任务中每约1分05秒 Windows“3D”利用率掉至5%。在原任务继续运行且**不修改任务、不开额外GPU合成、不暂停、不重启、不使用CUDA profiler或附加同步**的条件下，本机13:18:52至13:23:03同步采集249个NVIDIA 1秒样本、242个WDDM GPU Engine 1秒样本、350个原性能API样本、209个实际计算子进程CPU及IO样本。Windows 3D口径为同一物理3D节点所有进程利用率合计的最大值，不与NVIDIA驱动的 GPU active 指标混同。WDDM样本时间使用`typeperf`计数器实际时间而非进程读取输出的滞后时间；API阶段以返回时刻校准响应耗时。以下均为同一跨窗连续GPU会话（逻辑67496句计划）中的重复低谷，不是128句窗口结束。

| 真实低谷起点（本地） | 与上一谷间隔 | NVIDIA连续利用率样本 | WDDM 3D低点 | GPU主机阶段冻结 |
|---|---:|---|---|---|
| 13:19:29.346 | — | 9%、4%、4%、3% | 5.17%、4.32%、3.34% | engine_lock 标签连续至少3.64s |
| 13:20:34.954 | 65.608s | 5%、5%、0% | 4.71%、4.76%、4.36% | engine_lock→autoregression，后者2.54s |
| 13:21:40.601 | 65.646s | 5%、0%、5%、5% | 7.00%、3.39%、4.84% | engine_lock 标签3.32s |
| 13:22:46.155 | 65.554s | 5%、1%、5% | 4.68%、2.81%、4.81% | engine_lock 标签3.51s |

四分钟WDDM平均86.56%、NVIDIA平均85.26%；全部12个真实WDDM<20%样本集中在四组周期谷。其间真实句级完成增加1181，QC容量等待累计4057.416ms、持久提交容量等待7258.244ms**均未增加**；谷内实际计算进程约95–112% CPU（约一个逻辑核心），第四谷连续三次100%，同时GPU和接入/合格交付计数冻结。第二谷用户态CPU每秒约0.94–0.98 CPU秒、系统态约0.02秒、进程读写I/O两秒均为0、磁盘IO接近0。谷内API原18.55ms中位延迟增至824–1499ms；显存allocated/reserved稳定，driver free约4.6–4.8GiB，无Graph重新捕获、无解码阶段长时间驻留，温度43–47°C及P0→P3转换跟随GPU缺少工作，不像热/功耗节流。旧`engine_lock`是外层未细分的阶段标签，**不能据此指认互斥锁等待**。

源码排查最强吻合对象为`web/batch.html`实际路径`synthesis/web/batch.html:1562,1572,1583–1584,2832`，每10秒刷新多本书`/status?include_checkpoints=true`；`services/library.py:6226,6247–6251`进入`chapter_coverage.augment`。旧`chapter_coverage.pending_counts`每60秒强制全量复核已持久断点（仅按in-memory revision、块引用数/待择优数不能识别同数量替换），重新对全部行做Python分句、原文/生成键SHA、完整性匹配，长任务待引用累积超过`_expected_parts` LRU 65536后尤重，周期约60s加请求节拍，与上述65.6s精确重复相符。同时当前计算路径默认禁用自动GC，显存回收代码没有每60秒定时循环，QC/SQL容量无增量。结论：**已证明真实长周期是主机端供料停顿，章节覆盖全量刷新是强关联且可由源码解释的高置信候选，不是假称已获取Python栈**。现有Chrome无可用tab bridge/请求Resource Timing，未切换页面或主动发全量覆盖GET；未获得实际每路由堆栈或请求耗时；后续同口径250秒真机复测已完成（见本节末尾），四组周期谷及API秒级迟滞均未复现。`services/corpus_inventory.py:44`的管理页独立盘点也有60秒复核，但当前batch状态路径不调用它，本次不扩大修改范围。

### 当前实现与判定逻辑（隔离验证与部署后同口径实机复测均已完成）

```mermaid
flowchart TD
  A[原10秒书籍覆盖请求; 原书/config/profile] --> B[SQLite只读单快照; 用scope及owner/generation索引]
  B --> C[按原位置有序聚合有效引用的精确JSON元数据token]
  C --> D{与该块上次内容完全相同?}
  D -- 是 --> E[复用已验证的原文匹配; 不重分句或重新hash]
  D -- 否 --> F[仅解开真实变化的块; 校验原句/part/key/reuse/slot/有效资产]
  E --> G{发布范围或有效块有变化?}
  F --> G
  G -- 是 --> H[仅重算受影响章节及发布交集; 移除旧引用]
  G -- 否 --> I[直接复用已验证章节统计]
  H --> J[当次精确覆盖率]
  I --> J
```

- `services/asset_pool.py:923` `checkpoint_coverage_exact_snapshot` 新增仅覆盖率使用的精确元数据读取；同一个只读SQLite事务内，基于scope、config、rate、format、bitrate过滤，并由owner/generation/sentence/part索引确定排序。对有效`pending_parts`行检查asset、pack、边界、样本/格式/码率，再用SQLite原生有序`json_array`+`group_concat`聚合稳定字符串。包含句/片段、两个文本key、slot、真实样本数、待择优状态和实际asset身份，JSON转义使控制字符、NULL及分隔符不歧义；**不是count相等就认为内容未变**。原始token完整字符串比较，无基于短哈希/计数的近似猜测。不选取/解码音频BLOB，无每行Python UDF；读连接先关闭再解析真正变化的块，WAL写入不等待Python匹配。SQLite索引结构不变，无schema变更/触发器迁移；旧`checkpoint_coverage_snapshot(...,audio_metadata=True)`库存读取保持独立。
- `services/chapter_coverage.py:144–235` `pending_counts`取消每60秒强制Python全量复核：每次真实GET读取原生token，未变块沿用上次已验证matches；同数量外部SQLite修改、换asset、错误key/样本、软状态、删除或改generation均被实际内容/存在性发现。按正文md5、updated_at、chunk_size、实际config/profile、最大文本限制区分缓存；重启自然冷计算。`_legacy_chunks`（:124）只枚举仍存在的历史.part头，不读PCM，旧引号版本变化即使SQLite未变也重匹配该块；`_match_chunk`（:56）保持原文双key和owner/generation真实性校验。
- 原书已发布范围改变、块交接/删除、同一Python范围对象内容改变均在真实范围值比较中识别，只重算受影响章节聚合；已发布与未释放断点不双计。活动/空闲都使用同一逻辑，不降低覆盖率准确性、不停止刷新。`:21–39`维持12个scope LRU，同时设置256MiB保守缓存权重上限，包含实际token字符串、匹配 tuple 与按项额外开销估算；异常超大单scope仍精确计算、但不保留无限缓存，旧范围/数据不可用按原未知规则报告。缓存之外的瞬时SQLite元数据内存和原`_expected_parts` LRU不等于此权重。

### 隔离实测与风险验收

`tests/test_chapter_checkpoint_coverage.py`覆盖真实相同计数的外部替换、实际asset更换、错误/非文本key、非法asset样本、pending→final，错generation/删除，合并已发布范围、旧.part头切换，正常/活动状态、并发冷缓存、重启及缓存限制。共享池、断点、慢候选、库存和看板既有回归共 **39/39** CPU测试通过（8.986s）；未访问生产DB或CUDA。

复测 `scripts/benchmark_chapter_coverage.py --refs 150000 --books 6 --rounds 3` 将完全模拟的15万引用（每书25000）、1.5万块、5万各异资产放入全新系统TEMP低优先级测试数据库（124.47MiB；占位音频BLOB仅供数据库元数据验证，不当作真实语料）。六书合计：旧强制完整元数据746.3ms（**尚未包含旧全部Python文本匹配**）；旧常规count头200.2ms；新token冷610.1ms；热无变化三轮524.6/399.3/411.2ms，平均445.0ms，Python逐句匹配0；同计数外改仅6块60引用需重算，395.8ms。新精确原生查询每10秒多约0.245s墙时（首测不同缓存状态差0.2–0.45s），是保真识别外部修改的代价，非免费。`EXPLAIN QUERY PLAN`命中scope、pending位置主键、asset/pack/slow主键，非无索引全表扫描。31.743MiB原始token（此规模全部scope加保守匹配权重估约86MiB）会跨SQLite→Python，单轮瞬时还可持有新的token字符串，一般受12 scope/256MiB已留存权重上限控制。六路并发GET以真实cache串行锁模拟，408.5ms；独立WAL writer24次，提交P50 0.607ms、最大4.212ms、0错误；热查询CPU心跳间隔最大19.2/16.7/16.2ms（普通线程时序代理、并非GIL分析器）。上述隔离测试只证明原生增量路径的数据正确、开销和写入隔离；真实生产GPU低谷的部署后观测结果见下方同口径复测。

### 部署后同口径生产实机复测（2026-12-25 13:37–13:41）

用户主动暂停旧任务、授权重启并自行继续合成；新服务上线后，在启动预填、历史断点检索、模型加载与Graph捕获结束、实际连续补位进入稳定阶段后，取13:37:19.615–13:41:29.615连续250秒。同前一采样区间匹配时长与口径，按`typeperf`实际计数时间对齐；各248个NVIDIA、242个WDDM样本，API前350、后356个稳定段样本。无额外GPU任务、CUDA同步、全量覆盖请求、任务暂停或参数修改。

| 实机稳定段可比指标 | 修改前13:18–13:23 | 修改后13:37–13:41 |
|---|---:|---:|
| Windows WDDM 3D平均利用率 | 86.56% | **93.35%** |
| Windows WDDM 3D最低利用率 | 2.81% | **79.72%** |
| 3D低于20% / 50%样本（各242点） | 12 / 17 | **0 / 0** |
| NVIDIA GPU平均 / 最低 | 85.23% / 0% | 92.93% / 61% |
| NVIDIA GPU低于20% / 50%样本（各248点） | 18 / 23 | 0 / 0 |
| API响应中位 / 最大 | 18.55ms / 1499.91ms | 17.02ms / **75.54ms** |
| API响应≥500ms样本 | 13 | **0** |
| 引擎外层engine_lock单次最大采样驻留 | 3643.47ms | **3.14ms** |
| 稳定段新完成的实际句级结果 | 1181 | 1410 |
| QC / 持久提交容量等待增量 | 0 / 0ms | 0 / 0ms |
| NVIDIA最少driver free | 4591MiB | 3802MiB（保留≥2442MiB安全底线） |

新阶段同一真实52910句计划连续补位会话，已有157563次历史断点复用，稳定段QC新完成1410句、没有产生 generation cap，实际计算进程3D利用率均值89.54%、最低75.78%；采样末端QC交付/完成1426=1426、未交付0、未持久提交0、已经持久化尚未消费15。当前实时引擎统计可明确观察AR墙时186.46s、codec解码55.83s、prepare2.12s、ready prefill1.83s，外层阶段累计1.96s，无2.5–3.6秒单次长供料停顿。原四组65.6秒周期性低谷和秒级API长尾在本轮真实稳定250秒（跨约3.8个原周期）**均未复现**。

限制：这是用户同书任务停止后续跑的连续生产观测，剩余句长/seed分桶、缓存和文本分布有变化，同时发布了其他已验证的看板/质量路径改动，不能把平均3D提高6.79个百分点、新完成句数差或窗口RTF变化全部归因于单个覆盖率改动；周期性低谷及API秒级迟滞未复现是直接实机证据，未声称获得原始Python栈或所有未来任务绝不会掉负载。用户任务复测结束仍正常运行。若后续重新出现同类周期谷，新增最小范围的status/coverage原生查询、Python匹配、章节聚合、请求序列ID及慢回调互斥计时，再定位确切函数；不得为了制造满载而关质检、丢统计或取消内存硬保护。

原始纯统计采样位于系统TEMP `tts-gpu-live-20261225-131852` 和 `tts-gpu-after-coverage-20261225-133652`，均无书籍正文/音频。


## 批量合成自然完成后正常关机（2026-12-25）

**现行实现 / 隔离真实HTTP与虚拟计时器已验证：** 第5节合成进度只在用户主动勾选「合成任务完成后关机」并且后端确认时启用。默认不勾选，不落盘，不跨批次、不跨服务重启；Windows 专用，其他系统禁用。只有该任务真实自然处理完毕、所有可合格的语料和最终失败清单均已持久保存、尾部处理全部结束且相关任务退出，才开启应用层60秒可取消倒计时。已耗尽实际重试及适用最后救援的已知单句质检不合格（包括真实生成上限无EOS）允许作为最终跳过，不等同于运行异常；用户停止、未知遗漏、系统/写入异常、待处理重试或人工再生仍禁止关机。计划不追溯重新触发已经结束的旧任务。

```mermaid
flowchart TD
    P[本机空闲预选] --> T{同源提交并成功创建新批次？}
    T -->|是| B
    T -->|否| U[不启用新计划]
    A["勾选或反选：POST 精确当前批任务ID"] --> B{"本机回环、同源及当前任务？"}
    B -- "否" --> C["403/409：不改变任何关机计划"]
    B -- "是，主动勾选且任务运行中" --> D["armed；回传实际状态/确认提示"]
    B -- "是，反选" --> E["cancelled；应用内取消"]
    D --> F{"真正的批量工作线程已返回且作用域退出？"}
    F -- "尚未" --> D
    F -- "人工停/系统异常/不同ID" --> E
    F -- "自然处理结束" --> G{"批及子任务持久记录、尾部再生与任务槽/模型作用域均确认？"}
    G -- "否" --> E
    G -- "是，全部done" --> H["countdown：60秒，本地进程单调计时"]
    G -- "是，completed_with_failures" --> Q{"全部计划块 = 已发布块 + 存在确切终态QC跳过块？"}
    Q -- "否 / 缺失或未知" --> E
    Q -- "是" --> V{"真实耗尽预算及救援；失败记录和本块其余句片引用已保存，无待重试/择优？"}
    V -- "否" --> E
    V -- "是" --> H
    H --> I{"反选、服务退出、新合成/朗读/维护？"}
    I -- "是" --> E
    I -- "否，时间未到" --> H
    I -- "否，时间到" --> J{"与任务准入同锁，最终检查仍空闲且计时代际有效？"}
    J -- "否" --> E
    J -- "是" --> K["一次正常Windows关机请求，不强制程序"]
    K --> L{"系统命令返回成功？"}
    L -- "否或结果未知" --> M["failed：提示，不自动再试"]
    L -- "是" --> N["requested：已请求关机，非证明机器已断电"]
```

| 分支/状态 | 实际规则 |
|---|---|
| `idle` / `armed` | 只有当前内存中拥有批量任务槽、未请求停止、所有已知子任务未停止/异常中断的运行中批次可实际启用关机计划；已自然处理完但存在最终QC失败的书不阻止其他尚在运行书籍勾选，最终仍需严格检查。后端返回精确 task_id+armed+state+reason，重复勾选不新建计划；用户反选收到 `cancelled,armed=false` 的同任务确认。 |
| `countdown` | 原始 `_run_batch` 已返回（包括其模型生命周期退出），不是按99.9%或页面状态估算。原任务必须自然 `done` 或确切QC跳过的 `completed_with_failures`，无 stop_event/stop_requested/shared_error/待硬重试/待软择优。逐书本次task_id、status、总数与已完成块数、失败数、finished_at经持久记录回读核验，批终态ID、items、finished_at也需匹配；若有QC跳过还要逐块证明。共享语料池必须可检查，人工定向再生 queued/running/prepared 或本次期间 failed 则否决。通过后60秒应用层倒计时仍armed、可取消，reason 中包含实际最终跳过片段数，并明确失败清单已保存。 |
| `cancelled` | 批停止、单书停止、任务异常、未确认终态或缺失语料、任意未知引擎错误、部分定向重试未选中缺失句片、尾部失败或待发布、任务开始/结束竞态与服务退出均采取安全分支，不执行系统命令；新工作包括新批/单书、维护槽预约及独立朗读/预览/预热生命周期入口。仅当前仍可正常运行且未停的任务可再次主动勾选。 |
| `requested` / `failed` | 计时真正到期后再在共享准入锁内检查空闲并领取单次执行权；不会因为同一回调重复、旧计时器届时触发、刷新页面或失败而再次执行。系统命令失败/超时结果未知，提示手工检查，不自动重试；请求已发出后组件不尝试撤销系统中其他人的关机任务。 |

**正常终态质检跳过的持久证据（仅武装且发生最终失败才执行额外检查）：**
1. 每次真实分块发布、解决旧错误、释放断点、更新章节状态均完成后，在原写入锁中记录一次 `ctx.published_chunks` 的实际块编号。只存小的编号集合，不新增每帧、每句数据库查询。最终按每本书固定 `ctx.tasks` 校验：发布集合和实际 `failed_chunks` 互斥，其并集必须等于精确任务集合；发布数等于已保存job.done，失败ID集合与持久失败数、正式批ID/子task_id/书及音色版本完全一致。仅有失败数量相加、界面进度或字符串提示并不足够。
2. 终态失败SQL事务一起发布 `failures`、退休实际 `retry_failures` 行。复用实际尝试seed历史、预算、同seed官方全预算恢复和最后B1救援完成记录，新增 `detail.terminal_retry_proof`（来源引擎、实际QC类别、预算和救援信息）；按计划记录 `detail.terminal_group_parts` 精确句片键与变体。终态缺证据、未耗尽、救援待处理、仅短Graph容量不足、非可归属实际QC、任意系统错误均不得关机。旧行不造证据，无法核对时保守取消。
3. 每个失败块的全部预期句片必须恰好分为真实终态失败片段与持久引用片段。核对正文/章节/句/块hash、原scope/config/profile、part键/复用键/slot、owner/generation，以及SQL中现存引用对应资产/pack的实际采样数、范围和格式；成功块使用真实写入收据，不额外检查整库音频；只通过索引和必要的元数据读取，不读音频BLOB、不重新解码合成。真实失败记录仍保留可查看、可手动重试；并不删除语料或清空质检清单。选中任务仍有待硬重试或待软择优记录（即使内存计数错误为零）或人工再生失败/未发布均否决。
4. 整个判断在实际任务线程返回后，与新任务的统一准入锁序列化；状态异常、读取/SQL超时或未知均取消。此读回只发生一次，不随页面轮询；普通未武装合成不做终态审计，正常全成功沿用已有轻量读回。

**历史排查（已替代的旧规则）**：实际批次 `batch-1798184046240` 于2026-12-25 18:10:39自然结束，6本书中4本done，另2本确切最终QC失败共10片（9次终态时长不合格、1片真实1024帧无EOS），其余成功句片已保存，无剩余硬/软重试和人工再生。旧版一律拒绝 completed_with_failures，API明确返回 cancelled，故未请求Windows关机；不是操作系统命令失败。用户随后确认正常终态质检跳过也应关机，旧任务仍保持已取消。

**关机接口/安全：** `GET /api/v1/reader/batch/shutdown` 只返回进程内 `{editable,task_id,armed,state,remaining_seconds,reason}`，非本机只返回禁用状态。POST 同路径严格 JSON `{task_id:string,armed:boolean}`（拒绝额外字段）；本机直接或正式回环代理（真实转发IP整链都需为回环）、可信 Host、与实际外层页面完全一致的 Origin（协议、主机和端口）、浏览器 `Sec-Fetch-Site: same-origin` 均需满足，缺少安全头/非JSON/跨站/远端403，不匹配批ID或不合法当前态409，参数无效422。浏览器同源fetch正常自动带安全头；不开放局域网远程关机。服务确认和每次取消写普通日志（仅任务ID/原因，不记录敏感IP），保证显示不是点击即假成功。历史公共ID仍是 `batch-数字`，同毫秒/时钟回拨也在BATCH锁中递增避碰；同时以实际内存批对象和计时器epoch核对，启动新任务默认未武装，旧页面和取消的旧timer不能重绑新计划。

**并发、退出和命令边界：** 批锁→书任务锁贯穿资格判断与确认提交，单书stop不能夹在检查/写入之间；计时到期、生成槽预约及生命周期入口则用同一配置准入锁，完成后新任务与最终命令只能先后发生。锁内没有新增推理热路逐帧操作；只在任务准入/退出与用户交互时处理。计划只保存在进程内，FastAPI lifespan退出明确取消，强制终止进程也会终止daemon计时器，不遗留OS计时任务。60秒使用monotonic，不调用Windows延迟关机参数（Windows /t 大于0会隐式强制程序）。到期后由固定Windows系统目录定位 `shutdown.exe /s /t 0`，`shell=False`，不加 /f、不接受外界命令参数、不使用 `shutdown /a`；系统自身仍可因未保存程序等阻止正常关机。测试模式真实命令函数额外拒绝执行。

**代码定位（2026-12-25）**：
- [api/reader.py L325–400](../synthesis/src/novel_tts/api/reader.py#L325-L400) `BatchShutdownRequest/_shutdown_local/get_batch_shutdown/set_batch_shutdown` 严格权限和真实确认。
- [services/batch_shutdown.py L28](../synthesis/src/novel_tts/services/batch_shutdown.py#L28) `_request_windows_shutdown` 唯一固定命令；[L52–229](../synthesis/src/novel_tts/services/batch_shutdown.py#L52-L229) `ShutdownPlan`、`configure`、`start_countdown`、`_fire`、`new_work/service_exit` 单次计划状态机。
- [services/library.py:_new_batch_id L2178](../synthesis/src/novel_tts/services/library.py#L2178) 公共ID保留数字格式，[_shutdown_batch_eligibility/configure_batch_shutdown/_shutdown_final_reason/_shutdown_tail_reason/_run_batch_worker L2992–3125](../synthesis/src/novel_tts/services/library.py#L2992-L3125) 真实任务与收尾、持久终态检查；`start_batch_job` L3127 传入真实线程，`stop_batch_job` L3303、`stop_job` L1655 自动反选。统一预约 `try_acquire_generation_slot` L1346 与 [engines/lifecycle.py:task L71](../synthesis/src/novel_tts/engines/lifecycle.py#L71) 进入工作时取消倒计时；[api/app.py:lifespan L24–40](../synthesis/src/novel_tts/api/app.py#L24-L40) 服务退出取消。

- [library.py:_run_contexts/_save_worker 已发布收据 L4113](../synthesis/src/novel_tts/services/library.py#L4113)、[shutdown_completion.py:_valid_exhaustion L27 / _failed_chunk_plan L94 / verify_qc_skips L129](../synthesis/src/novel_tts/services/shutdown_completion.py#L27) 是新增的终态QC资格核验；[failure_store.py:record L100](../synthesis/src/novel_tts/services/failure_store.py#L100) 同事务复制实际重试证据，[synth.py:_report_terminal L2958 / _defer_hard_locked L3018](../synthesis/src/novel_tts/services/synth.py#L2958) 提供实际计划和QC来源；[batch_shutdown.py:start_countdown L170](../synthesis/src/novel_tts/services/batch_shutdown.py#L170) 返回实际跳过数。

**隔离验收（初版历史记录）**：Windows 低优先级CPU、独立系统TEMP、Mock合成、真实FastAPI TestClient和真实批后台线程；绝不执行系统关机。虚拟monotonic时钟/可强制触发旧回调的fake timer/注入runner验证60秒、提前触发延期、单次命令、失败不重试、新工作及服务退出、重复请求、同源/跨站/远程/伪造转发头、多任务ID和时钟回拨。真实mock批次经实际QC、压缩、持久化、写块，受控门控验证停止合成/单书停止/写盘阶段/单书停止与arm竞态、正常尾部延迟、最终QC失败/后台写盘异常/批或子任务终态文件未保存/人工再生失败及未发布时不关机。固定OS命令参数测试完全patch subprocess，显式禁用测试环境的真实关机。最终下面组合 **66/66通过，11.981s**：`python -m unittest tests.test_batch_shutdown tests.test_performance_flag_lock tests.test_gpu_lifecycle tests.test_reader_failures tests.test_quality_review tests.test_chapter_catalog tests.test_tts_canonical_snapshot tests.test_engine_observation -v`。20项新关机安全测试，其余验证旧任务代际、停止恢复、性能锁、人工认可尾部再生、章节目录和实时统计。此处证据是模拟操作系统调用与真实Mock业务链路，通过后方可部署；未在生产执行关机、勾选关机或变更实时合成任务。

**更新后验证（2026-12-25）**：实际FastAPI TestClient两书混合10条最终失败和正常发布分块，计时器从实际工作线程结束才开始，虚拟60秒单次调用；模拟新服务进程清空内存、保持真实隔离SQLite，原批不能重新设置关机，真实质量清单API仍返回10条；真实重试入口重试其中一条成功解决，剩余9条。另验证实际noEOS、源引擎系统错误、未知缺失块、失败块缺失成功句片、终态证明丢失、硬/软待重试数据存在但内存计数为0、最终SQL提交/批保存/子任务保存失败、停止/重启/尾部工作等均正确处理。针对最终B1救援证明测试其实际唯一seed、同seed全预算恢复及普通预算完整，待提交/未执行/错误B/未知来源不能通过。另以Qwen3TTS名称的CPU假引擎（模型调用及显存探测均被替换）通过真实批量API验证2条失败耗尽额外B1 full-budget救援后，真实终态证明才满足关闭资格。最终实测组合79/79（14.450秒），其中33项关机专项；此轮未执行真实系统关机或正式服务操作。


## 批量合成无待处理数据的快速返回（2026-12-26；现行）

```mermaid
flowchart TD
    A["POST /api/v1/reader/batch/job"] --> B{"没有勾选 / 明确空章节列表？"}
    B -- 是 --> N["no_op: empty_selection"]
    B -- 否 --> C{"正在运行或手动指定重试 / 覆盖？"}
    C -- 是 --> D["保持原任务互斥、接续、重试或覆盖逻辑"]
    C -- 否 --> E["只读锁内按当前书目与音色语速版本检查正式发布凭证"]
    E --> F{"章块范围、正文 hash、真实索引和资产引用全部吻合？"}
    F -- 否 --> D
    F -- 是 --> G{"本次范围还有待处理质检/断点/定向再生，或结果未知？"}
    G -- 是 --> D
    G -- 否 --> H["no_op: already_complete"]
    H --> I["保留上次任务/统计，不取生成槽，不开模型，不建立关机计划"]
    N --> I
```

| 条件 | 判定及边界 |
|---|---|
| 空选 | `books=[]` 或批任务项明确 `chapters=[]` 是未选择；省略/null 仍表示整本。不创建任务。页面未勾选时按钮继续禁用。 |
| 整批已发布 | 不采信 UI 100% 或总句数。精准校验当前书籍/章节/voice+speed variant、原分块范围和组 hash；原始版 chapter summary 写在 manifest 后，是已发布凭证；检查 manifest 实际存在和异常更新，旧物理块检查实体文件，虚拟块以 SQLite owner+generation 的全部 position/资产和 pack 样本边界/格式/实际长度核验。不会解码、读取音频 BLOB 或调用模型。 |
| 已有语料配置 | 沿用原业务：同一音色+语速的已合格发布音频不会因切换输出格式或默认采样设置而自动覆盖。不把其他音色/语速、另一书相同文本的全局可复用资产、不曾发布的持久断点当作已完成。明确覆盖或精准重试必须走原入口。 |
| 未完成/未知 | 发现缺块、引用缺损、未解决质检、硬/软待处理断点或人工定向再生，不返回 no_op；保留原处理流程。已确认损坏的正式块强制纳入原计划，防止旧 TTL 覆盖真实缺损。 |
| 缓存 | 仅缓存一个已成功验证的范围（最多 65536 块）；长连接 SQLite `PRAGMA data_version` 核实实际外部提交版本 + 当前书/章块读取与 summary/manifest stat 凭证。真实 SQL 修改即失效，不能仅凭计数不变判断；首次或库变更进行完整冷校验。待处理状态每次重新核实。 |
| 返回与关机 | 200 JSON `status:"noop",no_op:true,reason,message,book_count,chapter_count,published_chunks,running:false`，没有新任务 ID。此前任务记录、统计、关机计划保持原状态。前端真实请求期间显示“正在检查已有语料”；无任务则显示“无需合成”，不清空上次日志、不进入轮询或关机流程。 |

实现定位（2026-12-26）：`synthesis/src/novel_tts/api/reader.py` `BatchJobRequest/start_batch_job`；`synthesis/src/novel_tts/services/library.py:3154 start_batch_job` 在显存查询/任务准备前，通过注册与生命周期的只读互斥调用 `services/batch_admission.py:inspect`，`_published_refs/_scan_refs` 只读批量验证。原 `_batch_plan_item/_prepare_book_job/_build_tasks` 接收明确损坏块以确保其进入正常处理。页面 `synthesis/web/batch.html:3208 startJob` 识别 no_op 回执。

**隔离实测**：Windows，mock 引擎实际发布共享池资产及真实 FastAPI/Chromium，`tests.test_batch_noop`、`tests.test_batch_noop_ui` 等；包含已发布2书2章（约6.6ms，不进入前端/模型/显存查询/保存任务路径）、前端显示覆盖率未知仍由后端正确判定、另一书同句未发布不跳过、不同音色、显式覆盖和精准重试、同一数据量下替换 refs position 后热缓存失效、manifest 丢失、待处理状态、关机保护。生产仅只读抽查：《听雪楼》109章/2937块约1.206s首次核验；《遮天》1821章/20778块冷校验7.742s，连续复查489.2ms，两次共一次完整 SQL 引用扫描。超大书首次或实际库变更仍有元数据核验成本，不承诺首次瞬时完成；不执行合成、不修改生产语料、不触发关机。

## CUDA 编译缓存路径（2026-12-31）

```mermaid
flowchart TD
    A[启动脚本或测试进程] --> B{指定非 C 盘 GPU 缓存？}
    B -->|是| C[使用指定目录]
    B -->|否| D[Windows 启动器先探测业务缓存，直接测试默认项目 .cache/tts-gpu]
    D --> E{解析后的编译路径位于 C 盘？}
    C --> E
    E -->|是| F[拒绝并提示更换路径]
    E -->|否| G[配置进程环境后导入 torch]
```

现行规则见 `start.bat:probe_gpu_cache` 和 `synthesis/src/novel_tts/__init__.py:configure_gpu_cache`。启动器跳过 C 盘候选，业务缓存探测失败再尝试项目 `.cache/tts-gpu`。Python 使用 `EBOOK_TTS_GPU_CACHE` 统一设置 CUDA、Inductor、扩展、Triton、PyTorch 内核及 Numba 子目录，指定 C 盘时改用项目默认值。基准测试可跨进程复用编译缓存，冷启动测量需指定独立空目录。测试数据仍使用系统临时目录。

验证记录：`python -B -m unittest discover -s tests -t . -v -p test_gpu_cache.py`，自定义路径和继承 C 盘路径两例通过。后续需在离线 GPU 测试中核对实际文件写入，当前未覆盖驱动内部缓存和编译器临时文件。
