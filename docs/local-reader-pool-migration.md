# Mac 阅读库本机旧语料 Update（不依赖合成 Worker）

状态：**现行代码已实现，隔离真实编码/API 验证通过；尚未对真实书库执行转换**。核对日期：2026-12-26。适用入口为本机 `/manage` 的旧语料 Update 卡片，特别是 Mac 仅部署 Reader 服务的环境。不改变电子书正文、book_md5 或分句算法，不触发 TTS 合成，不使用远端服务的迁移写接口。Windows 合成 Worker 原迁移路径独立保留。

## 1. 整体流程

```mermaid
flowchart TD
  A["管理页后台轻量扫描物理文件与旧索引"] --> B{"本机拥有、旧索引可核验？"}
  B -- 否 --> C["不允许转换；保留原件"]
  B -- 是 --> D["Update；异步读取单书预览"]
  D --> E["重算旧章 MD5；查原句/现句唯一精确匹配；显示预计时长"]
  E --> F{"用户确认移除已验证的原件？"}
  F -- 否 --> G["不写库、不转换"]
  F -- 是 --> H["后台逐章/逐块验证原语料"]
  H --> I{"旧时轴连续、解码采样数精确、源SHA与所有权一致？"}
  I -- 否 --> J["记录失败，保留原文件，处理下一安全块"]
  I -- 是 --> K["每个历史原句独立压缩/完整Opus直接入SQLite"]
  K --> L["发布旧版本虚拟清单、原MD5/位置不变"]
  L --> M{"当前章标题+全文唯一精确匹配？"}
  M -- 是 --> N["新增当前版本索引与同资产引用"]
  M -- 否 --> O["仅保留旧版本；不贴到当前正文"]
  N --> P["验证持久化新旧清单/索引、引用及源SHA"]
  O --> P
  P --> Q{"检查无变化、仍归本书？"}
  Q -- 否 --> J
  Q -- 是 --> R["只移除这一确认为已转换的旧物理音频"]
  R --> S{"停止或结束？"}
  S -- 否 --> H
  S -- 是 --> T["报告已验证、移除、当前匹配、仅旧版与失败"]
```

## 2. 判定规则

| 场景 | 动作 |
|---|---|
| 已经是共享池语料，仅有旁路物理物化副本 | 不是可迁移旧原件，不显示本机 Update。 |
| 本机独占 Reader 朗读目录，旧索引存在可核实身份和块关联 | 显示 Update，点击先进行单书元数据预检，无音频解码或入库。 |
| 旧章覆盖完整，按旧原句全文序列重算章 MD5 与旧索引一致 | 接受历史几何。必须核验旧 index→chapter→chunk→manifest→音频文件归属、variant 和 voice。 |
| 旧 PCM 时间戳能换算整数样本（24 kHz），每片顺序/part count/句子MD5正确，完整覆盖，无空洞、重叠，实际解码采样数精确一致 | 以每个历史原句为一个独立音频资产；该句所有旧子片及原音频暂停一并保存，旧分句与旧章时间轴不变。 |
| 单句完整独立 Opus/Ogg 文件 | 在验证真实采样数后，原压缩 BLOB 直接写共享池，不重复编码。 |
| M4A/AAC、多个句子的旧压缩块等 | 解码一次后按已核验的原句边界切分，再以独立 Opus 24 kbps 编码。不得假设 AAC 无二次有损；原停顿不被擅自重定义。 |
| 现版同一章序号、标题一致，原句全文（含标点）在旧章和现章都只出现一次，原片 raw_text 可无损拼回整句 | 当前 MD5 对应独立音色目录创建该句的虚拟引用，重新定位现句序号，使用同一旧句 BLOB，不重复储存。 |
| 当前句已改变、拆合、不唯一、章标题/序号不符或原片文本不完整 | 仅保存旧版本资产和旧位置，不建立当前版本引用，不标记当前句合成完成。 |
| 缺失清单、源文件尺寸/SHA/采样几何不符、文件有硬/软链接、同目录由其他书使用、当前正文/目录变化、已有冲突的新索引等 | 保留原件并报告；不覆盖，不自动降级。 |

**历史音频不等于当前正确语料。** 当前索引只记录已精确映射的句子；未命中不填空、不生成、不猜配。旧 index.json 继续携带原 book_id、book_md5、章节 MD5 和句子序号；在当前正文分句不同的情况下不允许播放器使用旧索引的历史位置。若将来拥有对应旧正文，仍可通过旧几何核对引用，不丢历史音频。旧音色的训练/采样配置和完整原始质检信息未必可证明，因而不创建普通 TTS 缓存 key/reuse_key，不把这批音频伪装成新合成并推广到其他正文。

## 3. 数据契约与安全顺序

- `data/reader/readaloud/<书>.readaloud[/voices/<音色>]/index.json` 与原 `c...json` 仍是 Reader 的索引；原虚拟块清单加入 `storage_kind=pool_manifest_v1`、`pool`、`pool_owner`、`pool_generation`、`legacy_reader_migration`。旧虚拟播放由共享池 resolver 处理，不再需要完整物理 M4A。
- 语料实际存入同一配置的 `data/synthesis/readaloud/asset-pool` SQLite；精确 schema 见 [阅读与同步](reader.md) 和 [语料规则](narration.md)。当前派生音色目录 `voices/legacy-migrated-<20位来源/旧版本/当前MD5 SHA>` 使用同一个共享块资产的独立引用；各句 `first=current_sentence_index,count=1`。相同 BLOB 不重复存储，引用是独立所有权。
- 原路径的物理文件、历史证据、分句清单只在明确确认后处理。先压缩/原生写入和解码校验、SQL 引用提交、虚拟清单原子发布、当前索引按严格匹配发布、旧索引更新并读回，再校验当前身份与原始文件 SHA、尺寸/mtime/inode。仅移除这一确认为完整转换的单链接文件。软/硬链接、目录共享、已被外部变更的数据拒绝移除。
- 后台任务可停止；检查完当前安全块后退出。中断发生在虚拟清单发布后、原件删除前时，旧源还在；下一次 Update 根据同一旧源 SHA/虚拟代次复用已写 BLOB，继续发布未完成索引，不能重复压缩或删除其他数据。共享文件释放只按目标 manifest owner/generation，别的历史或当前引用仍保护 BLOB。
- 本机转换任务运行中禁止其他 Reader 同步、语料清理等冲突操作。无 TTS Worker 也能执行，仅需 `requirements-pool-reader.txt` 轻量 CPU 解码依赖。预览和状态 GET 不触发迁移、模型加载或远端请求。

## 4. 入口和代码定位（2026-12-26）

| 文件 / 实现 | 作用 |
|---|---|
| `reader_app/web/manage.html` · `migrationCardHtml`、`startLegacyMigration`（约 2135/2245 行） | 显示旧块、在点击后异步请求预览，确认弹窗显示匹配/仅旧版/粗估时间，确认后才 POST；进度与结束反馈显示两类句数。 |
| `reader_app/routes.py` · `ReaderRequest._route` | GET `/api/library/audio-migration`；单书 GET `/api/library/books/{work_id}/audio-migration?preview=1&book_id=...&book_md5=...`；POST 要求显式 remove_originals=true，当前书 ID/MD5 校验；DELETE 停止。 |
| `reader_app/audio_migration.py` · `Gateway.status`、`preview_local`、`_start_local`、`_run_local`（149、233、306、322） | 本地/Worker 分开判定；元数据的当前书身份校验；本地独立任务、日志、进度和取消。 |
| `reader_app/local_pool_migration.py` · `inventory`、`_groups`、`_chapter_plan`（86、137、179）、`_convert`、`_map_current`（269、326）、`preview`、`run`（387、435） | 扫描、源证明、精准时间轴、原句资产、现句索引，最终 N 引用后安全清除。 |
| `synthesis/src/novel_tts/services/asset_pool.py` · `import_legacy(... allow_unkeyed_full=True)`（992） | 只有确定完整单句的原生 Opus 流允许空语义 key 原样保留；原默认行为不变。 |

## 5. 实测与验收

- Mac 真实《昆仑 全集》只读旧索引及分句核对：1974/1974 块、309/309 章，旧源累计 1,117,186,054 字节，74.85 小时。重算旧章 MD5 全部一致；从原句重算的旧 book_md5 与历史索引相同（d9370de67178bb158b88993a76e25137），当前为 ee8a5799a9a6e1598d4bc59e0d3f49ac。18,347 个历史原句，当前 30,429 句。真实新版 preview 1.348 秒，11,153 句可建立当前版精确引用、7,194 句仅旧版本，0 个元数据验证失败块。未解码真实全集，后续实际每块仍会做 PCM 校验。
- 两个真实旧 AAC 的 68.76s/329.48s、各10原句，在临时池只读源测试：实际解码样本 1,650,240 / 7,907,520 与24kHz清单完全相符，解码＋独立Opus准备与验证 1.754s/5.402s。基于两样本的粗略估算：0.08 秒/句 + 0.014 秒/源音频秒，保守上界 ×1.8；《昆仑》88–158 分钟，仅预估 CPU 时间，非完成实测/保证。
- `python -B -m unittest tests.test_local_reader_migration tests.test_audio_migration_gateway.GatewayTests.test_authority_multiple_targets_and_stop tests.test_corpus_transfer tests.test_asset_pool tests.test_manage_legacy_update_ui -q`：Mac 21 项，20 通过、1 跳过（Reader-only 无 FastAPI 的 Worker API 用例），11.416 秒。测试使用系统临时库、临时随机端口；含真 AAC→Opus、历史/当前双索引、HTTP播放、跨引用保护、无 key、错误时间轴/解码长度、隔离目录冲突保留、模拟中断重试不新增 BLOB、原生Opus原字节验证、预览与显式确认。
- **未执行真实昆仑转换、真实文件删除或全本耗时验收。** 点击 Update 后以实际成功的独立资产和最终原文件清除数为准，失败/停止保留对应原件。

