# Reader / 书籍同步旧接口检查与收敛

**本次范围：Mac 阅读页、音频播放和双向电子书同步。** 管理页及批量合成的远端矩阵另由对应专题维护。局域网外部 API 不因为本地 JS 未引用就删除；活跃旧调用统一 SQL 当前快照和精确句位置核验。

```mermaid
flowchart TD
 A["旧/新 Reader HTTP"] --> B["reader_row 当前 SQL header"]
 B --> C["注册索引与按修订章句缓存"]
 C --> D["音色、索引、当前文件 Range"]
 C --> E["local-sentence-audio / 兼容 sentence-audio"]
 E --> F{"真实本地音频？"}
 F -- 是 --> D
 F -- 否 --> G["已核验历史优先 / 独立精确句缓存"]
 G --> H{"用户允许、确实缺失？"}
 H -- 是 --> J["远端缺失语料合成"]
 H -- 否 --> K["明确不可用或浏览器朗读"]
 S["双端旧书籍同步API"] --> T["单一只读SQL事务"]
 T --> U["书ID、MD5、正文和章内容一致"]
```

## 1. 活跃调用审计

| 入口 / 调用者 | 旧问题 | 当前规则 |
|---|---|---|
| Reader loadShelf / 旧远端 /api/v1/reader/shelf | 等待远端TXT书架才能显示本地 | 先渲染SQL本地目录，本机 canonical 书架无需旧TXT目录；明确连接的外部远端仍可兼容，4s请求预算 |
| GET /api/library/books/{id}/readaloud/voices、/index.json | 全局锁、重复解析索引、未知目录全扫描 | canonical 共用 reader_row/注册索引缓存，拒绝不同分句；完整旧JSON保留。Reader 使用 voices?with_indexes=1 合并音色与精简索引，不再逐音色N+1 |
| ds2V2.html:playFrom | 点击先等整本音色索引（遮天单索引5.1MB） | 托管本地点句不等整书索引，按当前章句实际核验；后台音色列表不得打断播放 |
| 当前 GET /readaloud/{file} / 清单 | 旧调用持全局锁且可能绕开当前书指纹 | canonical 普通旧GET与新增 revision GET共用当前注册索引、章MD5、文件归属、路径验证。历史有独立入口 |
| POST /sentence-audio（手动章增量、旧客户端、修复） | 每句重新解析整本、ClipIndex.refresh 扫全库 | canonical 使用同一修订章句缓存与 lookup_prepared；保留单句修复、增量合成、响应 key/URL/start/end 和错误语义。修复提交仍校验修订 |
| 旧无索引跨书精确句缓存 | 全库扫描、另一版本文件可能冒充当前章 | 只作为独立精确句缓存：voice/profile/speed/text key、实际片段及文件 stamp 一致；独立 cache-clip URL。显式老兼容调用仅在目标无索引目录最多检查1024项或1秒；现代播放只查既有缓存 |
| refreshCurrentChunks / decorateChapterParts | 正文渲染时主动走旧远端章块接口，即使未选择朗读音色 | 托管仅使用当前已有本地数据；历史独立按句。独立文件/外部兼容模式仍需旧块接口，不删公共URL |
| book_sync.catalog / export_book | 持全局锁；正文和附加章节可能分两个事务 | 当前SQL头、仅缺身份才只读解析目标。导出正文、ID、MD5、章节、任务状态同一个只读SQL事务，网络不持 writer lock |
| 私有不可达JS分支 | readerLibraryServiceId、activeLibrarySyncJob、libraryVoiceJobCoversDownload、startLibraryVoiceDownloadJob、waitLibraryVoiceJob、reloadLibraryAudioForReader 只有内部互相引用，无其他调用者；含旧15分钟轮询/旧全统计读取 | 移除这段私有JS；公开同步和工作台 job 路由不因此废弃 |

## 2. 缓存和并发安全

- 权威当前 revision 从 reader_row SQL header 传给 Shelf.resolve_audio(canonical_header=...)，不会再获取 canonical_summary 的共享 writer lock。远端新分句 pin 以当前书ID推导当前audio root，不能附着旧JSON镜像。
- local_occurrence.remember_edition 最多两个当前edition缓存章句文本及紧凑MD5。修订变化重建；未命中只读目标当前快照。正式块读取不扫描所有语料或全库正文。
- ClipIndex 旧独立句缓存不把另一本书的章句位置作为当前章；实际精确文本和语音配置完全一致才复用。
- 并发编辑时同步导出可以返回开始读取时的完整旧快照，不能混出新版章节和旧ID。expected MD5 不符合事务所读版本即拒绝；下一次读取当前版本。

代码定位：reader_app/local_occurrence.py: current_voices,current_index,lookup_prepared,resolve_current_file,chapter_geometry；reader_app/shelf.py: edition,sentence_audio,resolve_audio；reader_app/clips.py: find_compatible,resolve_cache_file；reader_app/server.py audio GET、reader_app/routes.py 旧/新句接口；reader_app/ds2V2.html: loadShelf,tryLoadLibraryAudio,playFrom；ebook_crawler/book_sync.py: catalog,export_book。

## 3. 验收

```sh
PYTHONPATH="$PWD:$PWD/synthesis/src" .venv/bin/python -B -m unittest \
  tests.test_reader_legacy_fast_routes tests.test_reader_local_first \
  tests.test_historical_readaloud tests.test_reader_shelf tests.test_remote_manage_integration \
  tests.test_book_sync tests.test_book_sync_bidi -v
```

本次最终专项：

- tests.test_reader_legacy_fast_routes 2/2通过（3.068s）：持有全局writer锁，同时禁止旧get_book_raw/public、整本重解析、全目录及ClipIndex.refresh，四个真实旧HTTP（voices、index、sentence-audio、Range）合计13.3ms。双端HTTP握手及并发实际SQL编辑期间旧导出章节和book_id完全一致，随后读取新版。
- 旧跨书精确句缓存合同与实际Chrome当前/历史播放等相关3/3通过（5.573s）。不同音色、语速及model profile仍不能冒充命中。
- tests.test_book_sync_bidi 中Mac真实Chromium检测改用现有 manage_cdp，实际执行 /static/sync.html 双端上传与下载；测试通过。旧peer兼容、修订和会话错误、无重复同步等原协议验证通过。
- 测试均为TEMP及随机端口，不改真实语料、正文、服务或Windows。历史/本地优先另见 [reader-local-first](reader-local-first.md)。

## 4. 保留及后续边界

合成服务器 /api/v1/reader/...、/api/v1/tts、LAN书目同步和人工合成任务、单句修复均为跨端公开契约，不能依据静态搜索删除。独立临时TXT仍有用户手动预览及远端旧服务兼容场景。已登记几何不完整的旧历史范围不能猜测整书对应；独立缓存不能伪装当前正式语料。

本次未把通用 list_services 的其他只读调用改为无锁，其他管理读路径由对应代理处理。真实长时间LAN故障/服务断开时各个兼容请求的超时及恢复仍需独立实测；不能用小样本HTTP证明全部生产负载。
