# 阅读页点击 / 续读：本地语料优先

**现行规则（macOS 隔离实际 HTTP、Chromium 和 Node 测试通过）**：点击当前正文句子、开始/继续朗读，每句先检查真实本地音频；历史分句经来源及目录完整核验后，也优先于远程合成。没有新增控件，沿用原音色下拉。旧阅读版不可冒充当前分句；用户明确手动选择浏览器音色仍被尊重。

```mermaid
flowchart TD
    A["点击 / 开始 / 下一句 / 恢复"] --> B{"明确使用浏览器语音？"}
    B -- 是 --> Browser["浏览器朗读"]
    B -- 否 --> V{"当前句、当前书/章分句MD5、音色和实际片段有效？"}
    V -- 是 --> L["当前本地语料 / 该句修复音频"]
    V -- 否 --> H{"关联历史音色与当前章/全文严格对应，目标句有旧音频？"}
    H -- 是 --> M["同章按源字符位置切旧分句 / 原有音色选项"]
    M --> L2["历史本地音频；不登记或合成历史正文"]
    H -- 否 --> C{"已有单句缓存？"}
    C -- 是 --> Local["已缓存单句"]
    C -- 否 --> D{"用户原有 AI 模式且服务在线？"}
    D -- 否 --> Browser
    D -- 是 --> G["最多32个连续已确认缺失的句子；遇下一真实本地句截断"]
    G --> R["远端缺失语料"]
    L --> A
    L2 --> A
    Local --> A
    R --> A
```

## 1. 已修正问题

旧代码 `beginReadingSession(idx)` 将传入的句位置错当作章位置，`localChunkAt` 也以句号读取章节，导致点击某个句子时本地语料未被正确选中。另一个问题是托管书籍播放走全书库 `ClipIndex.refresh/find`，没有先用当前书当前块定位，导致大书点击时可能扫描大量无关清单并转用浏览器或远端。

现在从当前 edition 保存紧凑的每章 MD5 和每句 MD5（4个最近版本的内存上限），本地 index.json 采用文件签名缓存（24个索引上限）。只验证目标章/目标块/实际 sentence_text、part_count、时间轴、实体文件大小或虚拟资产有序refs，无需全书库扫描、无需解码所有音频。允许块内存在未合成的句位置（例如纯标点），但绝不把覆盖范围内缺失的 segment 当作真实音频。

## 2. 选择及缺失语料

| 条件 | 动作 |
|---|---|
| 当前版本有选定本地音色的有效音频 | 同音色先播放|
| 音色设置是远端 AI，但本机有同音色/其他已验证当前音色 | 当前本地先播放，音色下拉同步；仍记住明确选择的远端音色以备后续实际缺失 |
| 当前句未合成，已验证完整历史范围符合当前规范正文/章卷 | 自动从原有音色下拉进入历史分句，以规范源字符前缀对应点击位置；保持当前目录/章/卷结构，不合成旧版 |
| 历史存在但章、正文、时间轴或资产不匹配 | 明确拒绝旧版；不按标题、旧句号或索引范围猜测。未完成历史发现时不先抢跑远端 |
| 当前及历史均无可用音频 | 查询实际单句修复/缓存，未命中时只在明确的现有 AI 在线模式发远端请求，否则浏览器朗读 |
| 远端预取将遇已存在本地句 | 只发送截止此前的连续缺失句；最多32，第一句已本地则零远端请求。实际进入后续句再次优先查询本地 |
| 已明确回到当前分句 | 保留映射位置并停止旧音频；不立即自动重回旧分句，下一次实际点击仍执行本地优先规则 |

历史具体来源核验、版式和目录对应见 [historical-readaloud](historical-readaloud.md)。目前完整历史版可以自动选择；历史索引不完整、不能重建完整旧章/整书及当前来源对应的历史范围不能冒充可读版本。局部当前语料可逐句播放及保留断点；不能以块范围冒充真实句音频。

阅读页顶栏旧「📂 打开文件」是离线 TXT 临时预览入口，已移除该重复按钮；保留欢迎页「选择文件」入口及隐藏的 file input 和实际处理流程，正式书籍导入在书库/工作台。

## 3. 接口及实际数据保护

- `POST /api/library/books/{work}/local-sentence-audio`：传递当前 revision、章、句、音色、可选本地 corpus；只读返回 `found:true`、精确起止毫秒和本地播放URL（或已有修复 key），或 `found:false`。可用 `until` 限定连续最多32位置的预取查漏，返回第一真实本地位置。该接口不触发GPU、合成或全库扫描。
- `GET /.../readaloud/{file}?voice=...&local_revision=...`：实际 Range 请求重新核验当前 revision、当前书的索引、章节 MD5、块所有权及路径；不读不属于当前索引的历史清单。虚拟块仍使用原共享池按需物化。
- `POST /.../sentence-audio`：现有修复/单句缓存兼容入口；本地优先播放已进行精确定位后，使用 `skip_formal_clip=true`，不再扫描所有正式块并从不相干版本补猜。正常单句修复流程不变。

实现锚点：`reader_app/local_occurrence.py:remember_edition,lookup,_clip,gap,resolve_current_file`；`reader_app/shelf.py:edition,sentence_audio`；`reader_app/routes.py` 和 `reader_app/server.py` HTTP入口；`reader_app/ds2V2.html:beginReadingSession,playFrom,playIndexed,probeCurrentLocal,autoHistoricalFor,openPrefetchWindow`、原有 `#ttsVoice`、`#ttsPlay`。

## 4. 实测

```sh
PYTHONPATH="$PWD:$PWD/synthesis/src" .venv/bin/python -B -m unittest \
  tests.test_live_prefetch_ui tests.test_reader_local_first tests.test_historical_readaloud \
  tests.test_remote_manage_integration tests.test_reader_progress_read_only \
  tests.test_local_reader_migration -v
```

联合18项通过（19.610秒）；最后实际Chrome暂停/继续与 Range 安全增强后相关独立3/3（5.393秒）。隔离实际 Chrome 点击当前已有SQLite句→缺失句→自动选择同章历史合句→真实Audio播放→通过朗读按钮暂停/继续，无远端合成请求。真实HTTP缺失窗口定位，Node 检验连续缺失最多32与第一本地句零远端请求。旧历史测试、真实Update、读取状态及远端模拟沿用原隔离服务，未触生产。

真实Mac只读元数据核查：当前《遮天》1821章、20778块，当前book ID/MD5与当前SQL一致。抽第一章句位0/5/20/25/27/29均通过当前句/块/实际池有序引用核验；真实缺失26明确无语料，未将范围误当覆盖。上述7句核验共25.48ms，不包含读整书初始 identity、真实 HTTP、波形解码或网络，未调用GPU、未读取/播放私人音频内容。旧《昆仑》旧版整书MD5不同，保留当前7卷309章目录，经先前逐章原文等价核验可在当前本地缺失时自动切换。

## 5. 限制

对没有完整历史文本和章/书指纹证明的旧语料不自动配对；后续可按完整历史章的严格独立证明支持仅部分旧章节，但绝不能将未知几何标成完整历史正文或生成旧分句。尚未验证真实长时间LAN在线合成与本地库同时写入的吞吐；远端实际生产测试应继续遵守部署、隔离端口及真实数据保护。以上测试未修改用户实际书库或重启服务。
