# 实时语料预取：不可发音输入与单条持久化故障隔离

范围：现有 POST /api/v1/tts/prefetch，仍使用原生最多32条请求、现有分句/规范化、滚动批合成、质量检查与共享压缩语料持久化。此次仅修复通用实时朗读/预取的故障传播；正式电子书合成、单句 API、质量规则和音色/模型配置不改变，不为无可发音片段制造静音/假语料。

## 故障与修复流程

~~~mermaid
flowchart TD
    A["原生预取窗口最多32条"] --> B["现有文字清洗、规范化、标记、SpeechUnit"]
    B --> C{"该组有可发音片段？"}
    C -- 否 --> D["该条 empty_spoken_text；零尝试，不创建音频"]
    C -- 是 --> E["正常原生批：查询持久断点或音频复用，再引擎合成"]
    E --> F{"本组分片完成、质量合格？"}
    F -- 否 --> G["原有单条质量失败/停止；其它组继续"]
    F -- 是 --> H["按真实资产组合精确配方"]
    H --> I{"组合、校验成功？"}
    I -- 否 --> J["该条 live_recipe_assemble_failed；已有持久断点保留"]
    I -- 是 --> K["提交 pool 引用，然后提交 live recipe 元数据"]
    K --> L{"已持久验证？"}
    L -- 否 --> M["该条 live_publish_failed；已有持久断点保留"]
    L -- 是 --> N["释放该条 pending；只返回可验证配方 ready"]
    D --> O["剩余条目继续，不抛整窗异常"]
    G --> O
    J --> O
    M --> O
    N --> O
~~~

原故障：实际文字前端 frontend/speech.py:27–98 对没有可发音字符的孤立标点返回 None；合成组的 part 数为0，原先 streaming 的 group_remaining==0 直接执行 on_group。没有真实 part 的结果无 pool_recipe 与 pending_checkpoint，live_synth._publish_live 拒绝并抛异常。异常越过回调，导致窗口调度器把其它仍 running 项标为 synthesis_failed。全标点窗口还可能直接抛“文本为空”。

## 精确接口语义

| 结果 | 处理 |
|---|---|
| empty_spoken_text | 以现有实际规范化和 SpeechUnit parts 为准，单条 failed，attempts=0，未进入 GPU；不生成占位、不缓存空 WAV、不返回 ready。调用方可明确跳过，不应无限重试。 |
| live_recipe_assemble_failed | 单条真实组装/配方验证异常。该条 failed，其已有 SQLite pending 数据不会被当前失败清除；其它正常组继续。在配置、文本与上下文相同条件下，重试可使用原持久断点。 |
| live_publish_failed | 真实配方或本条发布异常。只有 pool refs 与 live metadata 可靠提交后才可报告 ready；失败不报告音频，不释放其待发布断点。重复同一生成/文本的提交仍遵循既有 owner/generation 幂等语义。 |
| 其它质量失败 | 既有音频质量退避/变体规则，保持原有状态，不掩盖或误报成功。 |
| 真正系统级错误 | 引擎调用中断、全局检查点编码/数据库故障的既有安全处理保留，不把所有不可恢复系统故障假装成功。 |
| 正式书籍合成 | 非 live_mode 路径不吞组装异常，正式任务的原有失败、断点和结构语义不变。 |

## 真实故障与隔离验证

用户报告原生批预取窗口有失败。只读定位真实日志四次相同的 live_synth._publish_live ValueError，回调前发音片段为空；客户端失败位置聚合中，5个无可发音字符的唯一输入涉及588位置，123个含发音字符的唯一输入涉及136位置，均在 synthesis_failed 类别。其余独立质量/下载失败不因本次修复自动成为成功；本功能只修实际被该异常连带的通用窗口问题，不读取或输出用户的原句。

- 原版使用自编非版权测试文本，32条混5孤立标点，确定复现同一 ValueError 及相同函数调用栈；全标点窗口亦复现文本为空。
- 修复后原生窗口27正常生产一批、5明确 empty_spoken_text，27条均得到真实压缩配方与非空音频，标点没有创建持久语料。全标点组零引擎调用、零池创建。
- 注入单条 SQL 元数据提交故障（已有 pool 引用）、单条配方 assemble/compose 故障，其他组正常；失败项保留1个 pending，精确重试零新增引擎调用，最终 pending 清零且没有额外重复 refs。正式非 live 路径仍传播预期异常。
- 实际 HTTP/dispatcher 测试：混合32窗口正确完成27、5标点 failed（音频 GET 409），随后的全正常32窗口仍完整生成；原生实际批大小27、32，不改接口或回退逐句。
- 项目相关隔离回归55/55通过：live synth、live prefetch API、正式持久断点、part 文件、历史变体与语料管理回归。独立 reviewer 复验15/15且追加真实dispatcher混32、发布故障、同项重试与后续32正常窗口全通过。

## 源码定位与部署

- synthesis/src/novel_tts/frontend/speech.py:27–98 真实前端可发音语义。
- synthesis/src/novel_tts/services/synth.py:1849 (_report_empty_live)、2321 (_emit_group)；空组与本组组装异常的实时模式限定隔离。
- synthesis/src/novel_tts/services/live_synth.py:141 (_publish_live)、317 (completed)；只提交真实配方，单条发布故障不传播到其它项。
- tests/test_live_synth.py:142,161,171,205；tests/test_live_prefetch_api.py:159。
- 仅在系统临时隔离数据目录、使用测试引擎与实际 SQLite/HTTP 路径验证；不对正式用户语料执行重试、写入或模型调用。此第二次通用修复的代码准备完成，需用户确认安全时机重启本机服务后才加载；不擅自重启已经成功发布的语料管理组件。
