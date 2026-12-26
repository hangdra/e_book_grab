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
- **历史基线（已替代）**：两个真实旧 AAC 的 68.76s/329.48s、各10原句，临时池测试的实际解码样本 1,650,240 / 7,907,520 与24kHz清单完全相符；旧逐句策略解码＋独立Opus准备与验证 1.754s/5.402s。旧估计88–158分钟，已由下文批量策略的新估时替代。
- `python -B -m unittest tests.test_local_reader_migration tests.test_audio_migration_gateway.GatewayTests.test_authority_multiple_targets_and_stop tests.test_corpus_transfer tests.test_asset_pool tests.test_manage_legacy_update_ui -q`：Mac 21 项，20 通过、1 跳过（Reader-only 无 FastAPI 的 Worker API 用例），11.416 秒。测试使用系统临时库、临时随机端口；含真 AAC→Opus、历史/当前双索引、HTTP播放、跨引用保护、无 key、错误时间轴/解码长度、隔离目录冲突保留、模拟中断重试不新增 BLOB、原生Opus原字节验证、预览与显式确认。
- **未执行真实昆仑转换、真实文件删除或全本耗时验收。** 点击 Update 后以实际成功的独立资产和最终原文件清除数为准，失败/停止保留对应原件。

## 6. 当前 Update 编解码批量优化（已验证）

```mermaid
flowchart TD
  A["一个经验证的旧音频块；只解码一次"] --> B["逐原句整数 PCM 切片、完整PCM SHA"]
  B --> C{"确切同哈希、独立同配置资产可用？"}
  C -- 是 --> D["复用已验证资产，不重编码"]
  C -- 否 --> E["有界编码组：最多5句，PCM总量≤240秒；超限单句独立处理"]
  E --> F["同时最多2个codec组；复用独立Opus多流压缩/解码验证"]
  F --> G{"整组全部验证通过？"}
  G -- 否 --> H["逐独立流复验；失败则不提交该旧块"]
  G -- 是 --> I["生成压缩BLOB、精确采样数、解码PCM SHA"]
  H --> I
  I --> D
  D --> J["一次短SQLite事务提交所有staging引用，编码期间不占写锁"]
  J --> K["完整虚拟旧块与匹配现句原资产引用、读回验真"]
```

实现：`synthesis/src/novel_tts/services/asset_pool.py:321 AssetPool.prepare_migration_opus`，仅本机 Update 的 `reader_app/local_pool_migration.py:_convert` 调用，既有 TTS 合成、普通 `prepare` 及单句原生 Opus 导入逻辑不变。组内不是把句子拼成整段音频，而是由 `platform/audio.py:encode_verify_opus_batch` 同一 FFmpeg 进程各自建立独立容器/编码器，批验证真实样本；最多两个任务同时运行，每个流限制一个codec线程，并用原有64MiB有界不可变PCM缓存保存已验真解码结果。SQLite 实际读取仍核对 BLOB SHA、解码PCM hash、引用及采样几何，缓存不替代持久化验证。仅精确 raw/decoded hash 和独立同配置资产复用；不注册任何全局语义复用 key。任一压缩/校验失败，先在同一块内回退逐流，仍失败不提交旧块、更不会移除原件。

**真实 Mac A/B（隔离临时池，不写生产书库）：** 从《昆仑》1974块按源时长P10/25/50/75/90抽取五块，交替使用旧逐句与新策略，包含源解码、验证、独立BLOB入库、旧虚拟清单发布、现句全匹配引用和最终读回。冷启动重开共享池重新解码的PCM SHA逐块100%与旧策略一致；压缩总字节每块相同。

| 源音频时长 / 原句数 | 旧端到端(s) | 新端到端(s) | 压缩BLOB字节 |
|---|---:|---:|---:|
| 72.08秒 / 7 | 1.721 | 0.544 | 212949 |
| 96.06秒 / 10 | 2.092 | 0.892 | 282668 |
| 129.62秒 / 10 | 2.539 | 0.743 | 380055 |
| 170.60秒 / 10 | 3.269 | 0.935 | 498373 |
| 210.68秒 / 10 | 3.816 | 1.176 | 614214 |
| 五样本合计 | 13.437 | 4.290 | 1,988,259 |

总耗时降低68.1%，吞吐约3.13倍。额外长短样本完整端到端：68.76秒10句 1.833→0.604秒；329.48秒10句 5.445→2.379秒。为保守覆盖长尾，当前预览估算改为0.014秒/原句 + 0.0068秒/源音频秒，再提供×1.8上界；《昆仑》74.85小时、18,347原句预计约35–63分钟，实际全书运行尚未做，不能当成保证。

新增回归：`python -B -m unittest tests.test_migration_codec_batch tests.test_local_reader_migration tests.test_asset_pool tests.test_corpus_transfer -q`，Mac 23项22通过、1跳过（Mac Reader-only无FastAPI），7.973秒。实测编码期间第二SQL写事务可用、热/冷解码一致、损坏BLOB即使有热缓存仍拒绝、批失败独立回退、错误验证零入库、精确重复资产无额外codec和BLOB、原Update双索引及安全移除不回退。

Update 完成后，如果不再需要旧分句朗读，可从管理页历史版本区域单独预览并确认清理；确切删除规则和共享引用保护见 [历史朗读范围清理](historical-audio-cleanup.md)。系统不会未确认自动丢弃只属于旧分句的内容。
