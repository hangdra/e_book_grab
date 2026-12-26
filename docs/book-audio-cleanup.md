# 整书删除的本机朗读数据清理（Mac Reader）

状态：2026-12-26，独立音频模块与隔离测试已验证。整书删除的用户确认、当前权威电子书MD5/修订、清洗书籍SQL及阅读登记由管理端上层统一负责；本模块只做本机音频及音频索引。默认删除所选书全部新旧语料范围，保留其他书的共享音频。禁止向Windows/远端合成服务发送隐式删除。

## 1. 流程与数据边界

```mermaid
flowchart TD
  A["上层确认指定当前work/book_id/book_md5/revision及唯一匹配的旧独立Reader ID"] --> B["精确枚举本书当前、previous、legacy_audio_views目录"]
  B --> C{"同目录被其他书使用，外部源，或未知文件？"}
  C -- 是 --> D["安全拒绝，保留全部数据"]
  C -- 否 --> E["逐scope验证index→chapter→chunk→manifest，原句/音色、source book/chapter、采样和所有权"]
  E --> F["SQL精确核验owner/generation/position，目标pending scope，Reader clip/speech引用"]
  F --> G["统计同书内部合并、其他书保留、目标独占BLOB、实体/清单及独占派生缓存"]
  G --> H{"上层明确确认且获得同步/登记/阅读及非阻塞音频锁？"}
  H -- 否 --> D
  H -- 是 --> I["复核目录文件枚举、SHA/stamp、pool和Reader引用快照"]
  I --> J{"完整一致？"}
  J -- 否 --> D
  J -- 是 --> K["只暂存已核验的精确文件；不递归删除任何目录"]
  K --> L["短事务释放目标发布/pending引用；只回收无任何其他owner/staged/pending的目标资产、pack；删除Reader音频索引"]
  L --> M{"SQL与暂存成功？"}
  M -- 否 --> N["回滚SQL及文件，保留正文/阅读登记"]
  M -- 是 --> O["逐个收尾已提交的暂存文件、尝试移除明确为空的目录"]
  O --> P{"有未清理的错误？"}
  P -- 是 --> Q["上层保留书籍；呈现失败和可重试精确提交记录"]
  P -- 否 --> R["上层继续删除目标权威正文/清洗库和Reader记录"]
```

### 核心判定

| 范围 | 验证方式和失败行为 |
|---|---|
| 书目所有权 | 当前 `work_id/book_id/book_md5/revision`；旧独立视图仅在上层已经完整验证正文MD5及唯一清洗匹配、且显式传入 `matched_reader_ids` 时纳入。不能按同名或关联至其他canonical_ref。 |
| 根目录 | 仅本书在Reader库内的 audio_dir、previous_audio_dirs、与同一work精确对应的 legacy_audio_views；不同书根/源路径重叠、链接、未登记的文件、非Reader专属根或Worker独立登记均明确阻塞。 |
| 当前/历史 scope | index声明的书ID/MD5/音色/章/块路径。旧格式逐原句几何完整；现代已钉住 source_book_id/source_chapter_md5 的已生成块允许在声明范围内有QC跳句，须核对每个实际句/part次序、MD5与完整音频采样范围。这是删除所有权证明，不是 playback 覆盖率。 |
| 历史实体与虚拟 | 明确 index 所引用的物理音频、清单、源SHA及不可共享硬链接；虚拟精确匹配已发布SQL owner/generation/position/asset，验证asset/sample rate/范围。 |
| 同书内部多个版本共用资产 | 合并全部选定scope的引用后重新计算独占资产。若其他书、其他代次、外部pending或无法归属的staged引用仍在，资产/pack保留。 |
| 断点 | 只归属本书根的规范 partial scope，并重算 checkpoint owner/generation 后释放其pending_chunks及级联parts/slow/status；明确关联质量审批记录跟随该代次，其他记录保留。 |
| Reader索引 | 精确选定Reader ID及经核验同work的历史别名；删除clip_files及级联clips、shelf_speech、shelf_sentence_audio。全局 narration WAV/speech_assets 缺乏逐书引用证明，若不能证实独占仅释放Reader关联，保留并报告候选cache键；实际Mac检查这两类引用均0。 |
| 实体派生缓存 | 精确按当前源路径推导的Safari转码缓存，或含目标独占资产的配方物化WAV，可随书清理；共享或无法证实的全局缓存不动。 |
| 暂存故障 | 未提交SQL的暂存尝试回滚，不覆盖新出现的原路径；若SQL已提交但文件收尾失败，上层保留书籍；下一次确认通过journal身份、原路径、剩余文件inode/size/mtime及SHA和已释放的owner/pending复核后仅收尾对应文件，永不恢复已合法删除的语料。无法证明提交或有外来文件，继续保留等待核验。 |

## 2. 代码定位与契约（2026-12-26）

- `reader_app/book_audio_cleanup.py:plan(shelf,book,identity,reader_ids=...,matched_reader_ids=...)`：只读产生精确范围文件、目录快照、SQL/clip引用、hash stamp和用户统计。scope、reader_ids和匹配旧ID均进入stamp。
- 同模块 `_root_plan`/ `_scope`/ `_deletion_geometry`：当前旧版语料精确绑定、时代独立来源与QC缺句允许规则；`_worker_guard` 拒绝未处理的本机Worker注册范围（实际Mac当前没有独立Worker登记）。
- 同模块 `_pool_report`/ `_clip_report`/ `_pending`：有界的目标 SQL 集合、同书内外引用、待提交及断点归属、全局未证实缓存保护。
- `auxiliary_guard` 与 `apply(plan, auxiliary_held=True/False)`：非阻塞Clip/narration锁和目标范围重新枚举，短事务定向删除 + 暂存/回滚/已提交重试。上层可持有 `auxiliary_guard` 至阅读/清洗正式登记亦提交。
- 复用 `reader_app/historical_audio_cleanup.py` 的精确文件、owner/refs、SQLite目标集合等判定；不改变历史单独删除及历史播放规则。

用户预览字段包括 `audio_roots,current_scopes,historical_scopes,audio_chunks,physical_files,physical_bytes,metadata_files,metadata_bytes,cache_files,cache_bytes,partial_files,asset_refs,unique_assets,shared_assets,reclaimable_assets,reclaimable_packs,reclaimable_blob_bytes,pending_chunks,pending_refs,staged_preserved,clip_files,clip_rows,speech_refs,sentence_audio_refs,narration_cache_preserved,prior_cleanup_files,prior_cleanup_bytes`。返回实际 removed files/bytes、released refs/pending、reclaimed assets/packs/blob bytes、preserved shared、删除过的Reader索引数及 `cleanup_pending/cleanup_errors`。语料和块索引状态不被伪造为100%。

压缩BLOB清除是真实DELETE行，空闲数据库页可复用；Mac 真实共享库为 WAL、auto_vacuum=INCREMENTAL、4096字节页。物理SQLite文件大小未必立即缩减，不执行全池GC或全库VACUUM来伪装本书回收字节。

## 3. 真实只读预检和隔离测试

Mac 15本实际电子书全部15/15通过整书音频范围预检，未删除任何生产数据；所有旧语料5本原先严格核验通过。当前8本语料范围中发现灵飞经、听雪楼、遮天、震旦2有合成跳过的句子，已按现代源ID/章MD5及独立资产引用校验后确认全部可删除，非将该范围视为全覆盖可播放。

| 书籍 | 当前/旧scope | 块数 | 目标已发布引用 | 仍共享其他书资产 |
|---|---:|---:|---:|---:|
| 三体 | 0/1 | 436 | 0 | 0 |
| 三体2黑暗森林 | 0/1 | 899 | 0 | 0 |
| 昆仑 全集 | 0/1 | 1974 | 0 | 0 |
| 三体3死神永生 | 1/1 | 2277 | 9766 | 0 |
| 绝世唐门 | 0/0 | 0 | 0 | 0 |
| 大主宰_SHORT | 1/1 | 69 | 132 | 0 |
| 腥风血雨 | 0/0 | 0 | 0 | 0 |
| 灵飞经 | 1/0 | 1462 | 19830 | 187 |
| 听雪楼(全集) | 1/0 | 2937 | 34246 | 358 |
| 遮天 | 1/0 | 20778 | 207402 | 442 |
| 震旦3·龙之鳞 | 1/0 | 706 | 8601 | 337 |
| 震旦2·星之子 | 1/0 | 777 | 9644 | 331 |
| 震旦1·仙之隐 | 1/0 | 740 | 9010 | 297 |
| 英雄志 | 0/0 | 0 | 0 | 0 |
| 凡人修仙传 | 0/0 | 0 | 0 | 0 |

大主宰实际整书音频预览0.214秒（旧7+当前62虚拟块共132引用、70独立资产均仅由本书新旧版本引用，因此整书删除可释放70独占BLOB共2,612,732字节，另71索引/清单263,624字节、7条clip_files/70条clips）。注意这与仅删除大主宰旧版本不同：后者必须保留同书当前的62共享资产，整书删除经明确确认才同时解除这些版本引用。

遮天巨大范围的完整只读安全预检150.72秒、测试峰值内存约1GiB；需后台显示准备状态、不要以短HTTP超时伪造零覆盖/成功，实际用户操作耗时仍需观察。真实池refs=298631，assets/packs=277915，staged/pending_chunks/pending_parts/pending_slow/pending_slow_quality/quality_approvals/quality_regenerations均0，Reader无旧partial实体目录。任务状态日志有两个已完成项目，需由上层按work清理。

`python -B -m unittest tests.test_book_audio_cleanup -q`：Mac 10项都通过、6.285秒；使用系统临时数据目录随机端口与真实AAC/Opus迁移夹具。覆盖历史/当前联合资产释放、其他书共享/断点/staged保护、Reader音频索引删除、目录与clip新增竞态阻断、其他书共有目录阻断、暂存中途SQL与文件回滚、锁忙拒绝、已提交遗留文件重试、精确旧独立阅读配对（外来canonical拒绝）、当前QC跳句语料所有权可删。未执行生产删除、转换、下载或服务重启。

