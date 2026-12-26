# 历史分句朗读：旧实体音频与 Update 后的共享池

**范围：本机 Reader / 历史分句显式选择及本地优先自动朗读；已通过隔离 HTTP 与 Chromium。** 不把旧语料自动套到当前书籍，不复制旧正文至当前权威 SQL，不替用户自动执行 Update，也不改写远端。迁移语料规则另见 [local-reader-pool-migration](local-reader-pool-migration.md)。

```mermaid
flowchart TD
  R["打开当前 SQL 电子书"] --> C["正常当前正文和当前语料"]
  R --> H["独立读取此书已关联旧音频索引"]
  H --> S{"用户选择旧音色，或当前真实本地句音频缺失？"}
  S -- 否 --> C
  S -- 是 --> V["逐章、整书MD5、逐句片段、采样时间轴与资产引用核验"]
  V -- 不完整或不一致 --> E["拒绝读取旧版，原数据与当前正文不改"]
  V -- 核验通过 --> M{"旧章与当前章按顺序标题、正文严格对应？"}
  M -- 否 --> E
  M -- 是 --> P["当前章/卷目录与正文，使用经验证的历史句边界"]
  P --> A{"旧实体或已迁移虚拟？"}
  A -- 实体 --> O["历史音频本地 Range"]
  A -- 虚拟 --> Q["检查SQLite owner/refs，按需 PCM/WAV Range"]
  O --> P
  Q --> P
  P -- 返回当前 --> C
```

## 1. 判断与界面

历史音色直接列在原有朗读条 `#ttsVoice` → **本地朗读数据（按音色切换）** 中，明确标注历史分句、旧音色、旧候选章数及 MD5 短串；**不增加顶部选择控件、不改变阅读页布局**。只有这个稳定 work 的当前关联音频目录、已保存 previous_audio_dirs 或同一 canonical_ref 的隐藏旧视图中存在不同整书 MD5 的旧索引才出现候选。目录阶段不把候选章数当作已核验覆盖数，不按书名寻找其他书的语料。

手动选择或当前句无兼容本地音频时自动匹配才进行深核验；当前有效语料仍更优先于旧版。逐章比较旧章节序、标题和去除排版空白后的当前规范原文与旧分句拼接，必须逐一对应。若仅标点差异，则仍可以按旧句精确播放，音色标签明确标注「旧标点差异」；非标点内容变化、章标题或章数不对应一律拒绝。不会为了播放历史语料改变当前书籍的章名、卷名、顺序或层次。渲染保留 canonical 正文字段、卷、目录和当前章结构，按旧句的源字符位置放回当前段落；旧句若跨段则该旧音频单元不能拆开，保留在起始段落。

选择旧音色后仍可在**同一语音下拉**选其他已有当前音色/浏览器音色或「当前分句（返回）」，回到当前正文分句。按单调规范字符前缀映射同一章内阅读位置，保留已展开/折叠的卷。历史模式进度仅保存本浏览器独立 `history:<work>:<token>` 记录，不写当前服务端进度；禁编辑、合成、书签写入及自动预取。切回当前后按经证明的同章源字符位置恢复正常阅读，不猜测正文变化后的旧位置；明确返回当前时暂停，下一次点击再执行本地优先。最新点击策略见 [reader-local-first](reader-local-first.md)。缺失或校验错误时停止并明确提示，不自动调用当前正文逐句合成或浏览器语音。

## 2. 接口及数据安全

| 请求 | 行为 |
|---|---|
| GET `/api/library/books/{work}/readaloud/history` | 轻量列举当前书实际归属的旧索引候选，返回不暴露路径的 token、旧 book ID/MD5、音色、候选章数 |
| GET `.../history/{token}/edition` | 完整校验旧句几何及音频是否可读，按当前 canonical 章/卷/正文构建历史 edition，返回当前修订与精简音色索引，无内部资产 owner/pool 路径 |
| GET `.../history/{token}/sentence?chapter=N&position=P&revision=R` | 在指定历史分片定位该完整原句的开始及结束毫秒，逐次复核片段和音频引用；返回本机历史 URL |
| GET `.../history/{token}/audio/{filename}?revision=R` | 文件必须在已校验旧索引且位于该书管理的音频目录；实体文件直读，Update 后虚拟清单通过标准池解码缓存；Range206；不读任意文件 |

深核验由旧章节原句重建旧 chapter MD5，再从所有顺序章节重建整书 MD5；必须完整。各块旧原句、part_count/order、实际整数采样时间、音色、文件位置和大小与清单一致。虚拟版本还需已发布的 pool owner/generation、资产数量、采样率及有序 refs；如中间状态保留实体与有效虚拟并存，选择已核验的虚拟资产，不借未核验同名文件替代。每次历史句/音频请求还必须携带当前目录修订，当前正文已更新即409。缓存限8个已校验历史视图，索引改变必须重新验证，每次播放再校验该块，不因缓存而访问不再归属该书的目录。

没有为此功能保存额外 TXT 或另一套 SQLite 正文；只在内存中按需还原。旧音频 Update 保持原旧清单几何及 token，用户之后仍能选择旧分句。当前语料通过独立的当前 book ID/MD5 读，不混用。

## 3. 实现与验收入口

- `reader_app/historical_audio.py:listing,_scope,_prove,edition,sentence,audio`：旧版本归属、完整几何证明、历史原句与文件白名单。
- `reader_app/local_pool_migration.py:_chapter_plan,_groups`：复用旧语料转换前已存在的严格原句及时间轴证明。
- `reader_app/server.py`：历史 GET 路由、`_resolve_readaloud_corpus_file` 共享播放实现，普通不同分句 index 仍409。
- `reader_app/ds2V2.html`：`renderVoiceOptions,changeHistoricalVoice,applyReadingAnchor,loadHistoricalChoices,openBook,playIndexed,saveProgress,bookmarkKey`；显式切换及禁止历史写路径。
- `tests/test_historical_readaloud.py`：独立实际 HTTP + Chromium，使用 TEMP 合成旧 AAC，调用真实 Update 入口转换成 SQLite，再测试相同历史 token、旧原句及完整句时间轴。篡改后拒绝、任意文件不允许；验证浏览器真实 Audio currentTime 前进，历史播放不发当前进度、书签或合成写请求。

macOS 本次联合回归：

```sh
PYTHONPATH="$PWD:$PWD/synthesis/src" .venv/bin/python -B -m unittest \
  tests.test_historical_readaloud tests.test_remote_manage_integration \
  tests.test_reader_progress_read_only tests.test_local_reader_migration -v
```

修正后15/15通过（13.432秒），其中独立历史联调3/3（6.075秒）：两卷两章同正文异分句，实际 Chrome 从现有音色下拉选择旧音色、保留目录 DOM 结构及第二章位置、试听旧实体/Update 后虚拟并切回；验证同正文不同边界、仅标点差异、实际正文或章名不符拒绝以及修订变化409。真实用户旧《昆仑》只读核验旧 index/manifest 与 SQLite 权威正文：309章、7卷、1,974块、18,347原句，旧MD5 d9370de67178bb158b88993a76e25137。309/309标题、去空白当前原文及旧分句拼接一致；新 layout 输出每章 title/vol/text 完全相等，标点差异0章，布局映射0.211秒。未修改、解码、上传、转换真实音频或启动/停止真实服务。

## 4. 当前限制与待验证

- 只有能重建完整历史书目摘要的旧范围可作为历史阅读版；不完整历史语料不伪造成完整旧正文，可后续增加只播放已证明的章，但不能缺失正文时自动填入当前版本冒充旧版。
- 旧实体文件在旧清单缺少源音频散列时只能验证安全路径、存在、大小和时间轴元数据，实际解码器错误在播放阶段报告；不声称对历史音频实际内容做 ASR 或全量重新质检。
- 真实跨机器、真实用户 Update 后的完整旧大书播放尚待用户发布后验收；隔离 fixture 实测了两种实际格式、身份、安全和播放，未触生产。
