# 工作台替换历史

入口：电子书工作台 `/#library` → 设置 → 替换 → 历史。功能服务于反复使用相同的正文替换规则，不是自动清洗计划，也不是历史正文版本或撤销记录。总体流程见 [采集台说明](crawler.md)。

## 1. 流程

```mermaid
flowchart TD
 A["替换表单：模式 / 查找内容 / 替换为"] --> B["查找：生成预览与 revision"]
 B --> C{"用户逐本确认所选 / 全部匹配?"}
 C -->|否| D["不记录"]
 C -->|是| E{"revision、任务状态、表达式与正文检查"}
 E -->|拒绝| D
 E -->|通过| F{"正文实际变化?"}
 F -->|否| D
 F -->|是| G["先备份；SQLite 事务更新正文及历史"]
 G --> H{"三元组已存在?"}
 H -->|是| I["更新时间与 use_seq；保留备注"]
 H -->|否| J["新历史；空备注"]
 I --> K["再次打开历史，最近使用优先"]
 J --> K
 K --> L["编辑备注 → 保存备注"]
 K --> M["应用 → 仅回填三项、清除旧预览"]
 M --> A
```

## 2. 规则与接口

| 行为 | 实现与依据 | 边界 / 异常 |
| --- | --- | --- |
| 文字 vs 正则 | `mode` 只支持 `literal`（文字）或 `regex`（正则）；查找必须非空，替换允许空字符串（删除匹配） | 多行正则使用 MULTILINE；替换引用如 `\1` 原样持久化 |
| 查找/实际确认 | 先预览，书籍及匹配条件 revision 用于防止过期写入；实际替换逐本确认 | 失败、取消、只查找及未改变正文都不登记；先备份 |
| 持久化 | 本机工作台 SQLite 表 `replacement_history`，正文提交事务内 upsert；唯一约束 `(mode, pattern, replacement)` | 此数据库重启及同服务的不同本机浏览器共享；相同三项仅更新 `last_used`、单调 `use_seq`，不覆盖已有备注 |
| 历史列表 | `POST /api/text/replacement-history/list`；可通过 `before` 游标每次加载 50 项 | 按最新实际使用的 `use_seq` 倒序，下一页游标为当前最后一项；仅回环地址可访问 |
| 备注 | `POST /api/text/replacement-history/note`，参数 `id`、`note`；保存按钮确认提交 | 最大 1000 字；无效 ID 与超过限制返回错误，不修改历史使用排序 |
| 应用 | 点击对应行的“应用”，回填匹配方式、查找内容、替换为；清除旧预览 | 不执行替换、不更新最近实际使用时间，必须重新查找和确认；文本通过 DOM textContent/value 写入 |
| 旧版迁移 | 首次启动自动建表 | 旧版本没有记录替换三元组，不能从备份正文可靠反推规则；历史初始为空，不补造记录 |

## 3. 代码定位

行号按本次文档核查，未来变更以文件和函数名定位。

- `web/index.html:863`：设置“替换”面板、历史对话框、列表四个业务字段及操作列。
- `web/static/replacement-history.js:15`：`append` 渲染规则、备注及应用；:38 `load` 加载历史页及错误提示。
- `web/static/app.js:1906`：`setupTextTool`；:2169 `applyReplacement` 执行逐本确认和正文替换。
- `ebook_crawler/server.py:561`：`AdminHandler.do_POST` 的历史列表和备注分支，限制本机请求并校验参数。
- `ebook_crawler/text_tools.py:116`：`search_book` 匹配、预览、revision；:181 `run` 确认、备份及修改写入。
- `ebook_crawler/database.py:302`：`replacement_history` 建表；:2533 `replacement_history_page`；:2543 `update_replacement_note`；:2548 `save_chapter_cleaning_results` 同事务更新正文和历史。

## 4. 测试

`python -m unittest tests.test_replacement_history tests.test_text_tools -v`，只能在隔离临时书库执行。覆盖真实 HTTP 列表和备注、失败与无改动不登记、正则反向引用、空替换、重复使用保留备注并置顶、分页和重新打开数据库。另曾用独立 Edge 临时配置验证真实 `/#library` 设置 → 替换 → 历史 → 保存备注 → 应用，不触发改书。任何测试不得在正式 8111 书目上执行替换。

## 5. 未来扩展（未实现）

- **P2：历史检索与筛选。** 当前每页按最近使用排序；若规则数量很多，可增加模式、查找内容及备注筛选。验收：全量结果不遗漏；保留备注与实际使用顺序；跨重启一致。
- **P2：并发备注提示。** 当前通过显式保存提交；若同一规则在两个窗口同时改备注，可考虑版本冲突检测。验收：跨窗修改不能让用户误以为自己的说明仍是最新。
- 过去没有保存的规则无法准确追溯，不将猜测的历史当作后续功能承诺。
