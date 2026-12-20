"""设置里的「预处理脚本」：读取 deal_e_book 下的 Python 文件并按顺序执行。

每个清洗脚本都是一个普通 Python 文件，必须继承抽象类 ``PreprocessScript``
（见 ``deal_e_book/_base.py``），并实现三个方法：

    get_docs() -> str
        说明这个文件做了什么。
    get_target() -> str | list[str]
        说明脚本要清洗的字段。新协议返回字段名列表，字段只有三个：
        ``title_level_1``（卷标题）、``title_level_2``（章标题）、``content``（正文）。
        旧的 ``"title"`` / ``"content"`` 字符串协议仍然兼容。
    do_clean(lines: list) -> list
        接收数据列表，返回清洗后的同结构列表。

新协议（``get_target()`` 返回列表）的数据结构跟随数据库的卷 / 章 / 正文：

    {"title_level_1": "第一卷 风起", "title_level_2": "第一章 初来",
     "content": ["第一段。", "第二段。"]}

数据只包含 ``get_target()`` 点名要修改的字段。作用域规则：

* 只清洗卷（``get_target() == ["title_level_1"]``）：列表里一卷一条数据。
* 只要包含章标题或正文（其余任何组合）：列表里一章一条数据，卷标题会为
  这一卷下面的每一章重复一次，所以每一章连着的卷 / 章 / 正文恰好 1:1。
  ``do_clean`` 必须返回同样数量的数据；不同卷 / 章之间不能交换顺序。

旧协议（``get_target()`` 返回字符串）：标题脚本一次接收整本书的全部卷 /
章标题；正文脚本每次只接收一章的正文行。脚本属于本地可信代码；这里不缓存
模块，每次列出 / 执行都会重新读取文件，修改脚本后无需重启服务。
"""

from __future__ import annotations

import difflib
import importlib.util
import json
import logging
import re
import sys
import threading
import uuid
from abc import ABC, abstractmethod
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any, Iterator


logger = logging.getLogger(__name__)

PREPROCESS_SETTINGS_KEY = "preprocess_script_settings"
TITLE_TARGET = "title"
CONTENT_TARGET = "content"
TITLE_LEVEL_1_TARGET = "title_level_1"
TITLE_LEVEL_2_TARGET = "title_level_2"
TITLE_FIELDS = (TITLE_LEVEL_1_TARGET, TITLE_LEVEL_2_TARGET)
STRUCTURED_FIELDS = (*TITLE_FIELDS, CONTENT_TARGET)
TARGET_LABELS = {
    TITLE_TARGET: "卷章标题",
    CONTENT_TARGET: "正文",
    TITLE_LEVEL_1_TARGET: "卷标题",
    TITLE_LEVEL_2_TARGET: "章标题",
}

# 对齐新旧标题时用：去掉「第X卷」「第X章」这类编号标记和空白。清洗脚本经常
# 只改编号（renumber_chapters / renumber_volumes）或补空格，如果按原文对齐，
# 整本书的标题都会变，SequenceMatcher 很容易把标题对错位、误判成删除章节。
_TITLE_ALIGN_MARKER_RE = re.compile(
    r"^\s*第\s*[0-9０-９零〇一二三四五六七八九十百千万萬两兩"
    r"壹贰貳叁參肆伍陆陸柒捌玖拾佰仟]+\s*[卷部篇集章回节節话話]\s*"
)

_TARGET_ALIASES: dict[str, tuple[str, ...]] = {
    "title": TITLE_FIELDS,
    "titles": TITLE_FIELDS,
    "heading": TITLE_FIELDS,
    "headings": TITLE_FIELDS,
    "标题": TITLE_FIELDS,
    "卷章": TITLE_FIELDS,
    "卷章标题": TITLE_FIELDS,
    TITLE_LEVEL_1_TARGET: (TITLE_LEVEL_1_TARGET,),
    "title-level-1": (TITLE_LEVEL_1_TARGET,),
    "titlelevel1": (TITLE_LEVEL_1_TARGET,),
    "level_1": (TITLE_LEVEL_1_TARGET,),
    "title1": (TITLE_LEVEL_1_TARGET,),
    "title_1": (TITLE_LEVEL_1_TARGET,),
    "volume_title": (TITLE_LEVEL_1_TARGET,),
    "卷": (TITLE_LEVEL_1_TARGET,),
    "卷标题": (TITLE_LEVEL_1_TARGET,),
    "卷名": (TITLE_LEVEL_1_TARGET,),
    TITLE_LEVEL_2_TARGET: (TITLE_LEVEL_2_TARGET,),
    "title-level-2": (TITLE_LEVEL_2_TARGET,),
    "titlelevel2": (TITLE_LEVEL_2_TARGET,),
    "level_2": (TITLE_LEVEL_2_TARGET,),
    "title2": (TITLE_LEVEL_2_TARGET,),
    "title_2": (TITLE_LEVEL_2_TARGET,),
    "chapter_title": (TITLE_LEVEL_2_TARGET,),
    "章": (TITLE_LEVEL_2_TARGET,),
    "章标题": (TITLE_LEVEL_2_TARGET,),
    "章名": (TITLE_LEVEL_2_TARGET,),
    "content": (CONTENT_TARGET,),
    "contents": (CONTENT_TARGET,),
    "body": (CONTENT_TARGET,),
    "text": (CONTENT_TARGET,),
    "正文": (CONTENT_TARGET,),
    "章节正文": (CONTENT_TARGET,),
}
_SCRIPT_LOAD_LOCK = threading.RLock()


class PreprocessError(RuntimeError):
    """预处理脚本无法加载、校验或执行。"""


class PreprocessScript(ABC):
    """所有清洗脚本都必须继承的抽象类。"""

    @abstractmethod
    def get_docs(self) -> str:
        """返回这个文件做了什么的说明字符串。"""

    @abstractmethod
    def get_target(self) -> str | list[str]:
        """返回要清洗的字段（列表），旧的 "title" / "content" 字符串仍然兼容。"""

    @abstractmethod
    def do_clean(self, lines: list) -> list:
        """接收行列表，返回清洗后的行列表。

        新协议返回字段名列表时，lines 是与 get_target 作用域对应的数据列表：
        只清洗卷时一卷一条；包含章标题 / 正文时一章一条（卷标题按章重复）。
        必须返回同样长度、同样字段的列表。旧字符串协议保持原来的语义。
        """

    @abstractmethod
    def get_changed_line_count(self) -> int:
        """返回最近一次 do_clean() 调用修改 / 删除 / 新增了多少行文本。"""


def count_changed_lines(before: list, after: list) -> int:
    """按行比较统计改动行数：替换按较长的一边计，删除 / 新增按对应行数计。

    这是给清洗脚本 ``get_changed_line_count()`` 使用的公共工具，脚本可以
    在 ``do_clean`` 里保存 ``self._changed = count_changed_lines(lines, result)``。
    """
    if before == after:
        return 0
    matcher = difflib.SequenceMatcher(
        None,
        [_comparable_item(item) for item in before],
        [_comparable_item(item) for item in after],
        autojunk=False,
    )
    changed = 0
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        changed += max(i2 - i1, j2 - j1)
    return changed


def _comparable_item(item: Any) -> Any:
    """把 dict / list 也变成可比较、可放进 set 的值（供 difflib 使用）。"""
    if isinstance(item, dict):
        return tuple(
            sorted((str(key), _comparable_item(value)) for key, value in item.items())
        )
    if isinstance(item, (list, tuple)):
        return tuple(_comparable_item(value) for value in item)
    return item


def normalize_target(raw: Any) -> list[str]:
    """把 get_target() 的返回值规范成字段列表。

    ``"title"`` 这类旧写法等价于 ``["title_level_1", "title_level_2"]``，
    ``"content"`` 等价于 ``["content"]``。传入列表时逐项展开并去重。
    """
    if isinstance(raw, str):
        values: list[Any] = [raw]
    elif isinstance(raw, (list, tuple)):
        values = list(raw)
    else:
        raise PreprocessError(
            "get_target() 必须返回字符串或字符串列表（title_level_1 / "
            "title_level_2 / content）。"
        )
    if not values:
        raise PreprocessError("get_target() 不能返回空列表。")
    fields: list[str] = []
    for item in values:
        if not isinstance(item, str):
            raise PreprocessError(
                "get_target() 必须返回字符串或字符串列表，收到："
                f"{item!r}"
            )
        mapped = _TARGET_ALIASES.get(item.strip().lower())
        if mapped is None:
            raise PreprocessError(
                "get_target() 只能返回 title_level_1 / title_level_2 / content "
                f"（或旧的 \"title\" / \"content\"），收到：{item!r}"
            )
        for field in mapped:
            if field not in fields:
                fields.append(field)
    return fields


def target_kind(fields: list[str]) -> str:
    """把字段列表压成一个向后兼容的 target 名称（给设置页分组用）。"""
    if list(fields) == [TITLE_LEVEL_1_TARGET, TITLE_LEVEL_2_TARGET]:
        return TITLE_TARGET
    if list(fields) == [CONTENT_TARGET]:
        return CONTENT_TARGET
    if list(fields) == [TITLE_LEVEL_1_TARGET]:
        return TITLE_LEVEL_1_TARGET
    if list(fields) == [TITLE_LEVEL_2_TARGET]:
        return TITLE_LEVEL_2_TARGET
    return "+".join(fields)


def script_target_info(script: "PreprocessScript") -> tuple[list[str], bool]:
    """返回 (规范后的目标字段列表, 是否使用旧的字符串（扁平行）协议)。"""
    cached_fields = getattr(script, "_preprocess_target_fields", None)
    cached_legacy = getattr(script, "_preprocess_target_legacy", None)
    if cached_fields is not None and cached_legacy is not None:
        return list(cached_fields), bool(cached_legacy)
    try:
        raw = script.get_target()
    except PreprocessError:
        raise
    except Exception as exc:  # noqa: BLE001 - 用户脚本的错误要显示出来
        raise PreprocessError(f"get_target() 执行失败：{_safe_error(exc)}") from exc
    return normalize_target(raw), isinstance(raw, str)


def script_paths(directory: Path) -> list[Path]:
    """按文件名排序列出目录下所有清洗脚本（不含子目录和 _ 开头的公共模块）。"""
    try:
        entries = list(Path(directory).iterdir())
    except OSError:
        return []
    paths = [
        entry
        for entry in entries
        if entry.is_file()
        and entry.suffix.lower() == ".py"
        and not entry.name.startswith(("_", "."))
    ]
    return sorted(paths, key=lambda item: item.name.casefold())


def _safe_error(exc: BaseException) -> str:
    text = str(exc).strip()
    if text:
        return f"{type(exc).__name__}: {text}"
    return type(exc).__name__


def _instantiate_script(module: Any) -> PreprocessScript:
    """在脚本模块里找到一个继承 PreprocessScript 的具体类并实例化。"""
    classes: list[type] = []
    for value in vars(module).values():
        if (
            isinstance(value, type)
            and issubclass(value, PreprocessScript)
            and value is not PreprocessScript
            and value.__module__ == module.__name__
            and value not in classes
        ):
            classes.append(value)
    if not classes:
        raise PreprocessError(
            "脚本必须定义一个继承 PreprocessScript 的类，"
            "并实现 get_docs()、get_target()、do_clean(lines)。"
        )
    if len(classes) > 1:
        names = "、".join(item.__name__ for item in classes)
        raise PreprocessError(
            f"一个脚本只能定义一个 PreprocessScript 子类，发现了：{names}"
        )
    cls = classes[0]
    abstract_methods = sorted(getattr(cls, "__abstractmethods__", ()) or ())
    if abstract_methods:
        raise PreprocessError(
            f"清洗类 {cls.__name__} 还有抽象方法未实现：{'、'.join(abstract_methods)}"
        )
    try:
        return cls()
    except Exception as exc:  # noqa: BLE001 - 用户脚本的错误要原样告诉用户
        raise PreprocessError(
            f"清洗类 {cls.__name__} 实例化失败：{_safe_error(exc)}"
        ) from exc


@contextmanager
def _load_script_unlocked(path: Path) -> Iterator[PreprocessScript]:
    """执行脚本文件并交出清洗实例，结束后从 sys.modules 移除。"""
    module_name = f"_ebook_preprocess_{uuid.uuid4().hex}"
    directory = str(path.parent)
    added_path = False
    if directory not in sys.path:
        # 让脚本可以使用同目录下的 _base.py 或辅助模块。
        sys.path.insert(0, directory)
        added_path = True
    try:
        try:
            spec = importlib.util.spec_from_file_location(module_name, path)
        except Exception as exc:  # noqa: BLE001 - 脚本路径可能包含奇怪字符
            raise PreprocessError(f"无法读取脚本：{_safe_error(exc)}") from exc
        if spec is None or spec.loader is None:
            raise PreprocessError("无法读取脚本文件。")
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        try:
            try:
                spec.loader.exec_module(module)
            except Exception as exc:  # noqa: BLE001 - 用户脚本的错误要原样告诉用户
                raise PreprocessError(f"脚本加载失败：{_safe_error(exc)}") from exc
            yield _instantiate_script(module)
        finally:
            sys.modules.pop(module_name, None)
    finally:
        if added_path:
            try:
                sys.path.remove(directory)
            except ValueError:
                pass


@contextmanager
def _loaded_script(path: Path) -> Iterator[PreprocessScript]:
    """串行加载 / 执行脚本，避免并发线程同时改动 sys.path。"""
    with _SCRIPT_LOAD_LOCK:
        with _load_script_unlocked(path) as script:
            yield script


def describe_script(path: Path) -> dict[str, Any]:
    """返回一个脚本的说明和目标；加载失败时带 error，供设置页展示。"""
    try:
        with _loaded_script(path) as script:
            try:
                fields, legacy = script_target_info(script)
            except PreprocessError:
                raise
            except Exception as exc:  # noqa: BLE001 - 用户脚本的错误要显示出来
                raise PreprocessError(
                    f"get_target() 执行失败：{_safe_error(exc)}"
                ) from exc
            try:
                docs = script.get_docs()
            except Exception as exc:  # noqa: BLE001 - 用户脚本的错误要显示出来
                raise PreprocessError(f"get_docs() 执行失败：{_safe_error(exc)}") from exc
            if not isinstance(docs, str):
                raise PreprocessError("get_docs() 必须返回字符串。")
        return {
            "name": path.name,
            "description": docs.strip(),
            # target 保留旧的单值分类（title / content）给设置页分组用；
            # targets 是新协议真正要清洗的字段列表。
            "target": target_kind(fields),
            "targets": fields,
            "legacy": legacy,
            "error": None,
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "name": path.name,
            "description": "",
            "target": None,
            "targets": [],
            "legacy": False,
            "error": _safe_error(exc),
        }


def _parse_saved(raw: str | None) -> tuple[list[str], set[str]]:
    """解析数据库里保存的 {order, enabled}，坏数据退回默认值。"""
    if not raw:
        return [], set()
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        logger.warning("预处理脚本设置不是有效的 JSON，已忽略。")
        return [], set()
    if isinstance(data, list):
        order = [item for item in data if isinstance(item, str)]
        return order, set()
    if not isinstance(data, dict):
        return [], set()
    order: list[str] = []
    raw_order = data.get("order")
    if isinstance(raw_order, list):
        for item in raw_order:
            if isinstance(item, str) and item not in order:
                order.append(item)
    enabled: set[str] = set()
    raw_enabled = data.get("enabled")
    if isinstance(raw_enabled, list):
        enabled = {item for item in raw_enabled if isinstance(item, str)}
    return order, enabled


def serialize_settings(order: list[str], enabled: list[str]) -> str:
    return json.dumps(
        {"order": list(order), "enabled": list(enabled)},
        ensure_ascii=False,
    )


def compose_scripts(directory: Path, raw: str | None) -> list[dict[str, Any]]:
    """把磁盘上的脚本和保存的顺序 / 勾选状态合成列表。"""
    order, enabled = _parse_saved(raw)
    paths = script_paths(directory)
    existing = [path.name for path in paths]
    existing_set = set(existing)

    ordered: list[str] = []
    for name in order:
        if name in existing_set and name not in ordered:
            ordered.append(name)
    for name in existing:
        if name not in ordered:
            ordered.append(name)

    by_name = {path.name: path for path in paths}
    scripts: list[dict[str, Any]] = []
    for name in ordered:
        info = describe_script(by_name[name])
        info["enabled"] = name in enabled
        scripts.append(info)
    return scripts


def enabled_scripts_by_target(
    directory: Path, raw: str | None
) -> dict[str, list[str]]:
    """按目标分组返回已勾选的脚本名（保持保存的顺序）。

    已勾选但无法加载 / 缺少方法的脚本会抛错，避免导入时悄悄跳过。
    """
    scripts = compose_scripts(directory, raw)
    result: dict[str, list[str]] = {TITLE_TARGET: [], CONTENT_TARGET: []}
    for item in scripts:
        if not item["enabled"]:
            continue
        if item.get("error"):
            raise PreprocessError(
                f"预处理脚本「{item['name']}」无法使用：{item['error']}"
            )
        result.setdefault(item["target"], []).append(item["name"])
    return result


def enabled_script_names(directory: Path, raw: str | None) -> list[str]:
    """按保存的顺序返回所有已勾选的脚本名（不再按 title / content 分组）。

    已勾选但无法加载 / 缺少方法的脚本会抛错，避免导入时悄悄跳过。
    """
    scripts = compose_scripts(directory, raw)
    names: list[str] = []
    for item in scripts:
        if not item["enabled"]:
            continue
        if item.get("error"):
            raise PreprocessError(
                f"预处理脚本「{item['name']}」无法使用：{item['error']}"
            )
        names.append(item["name"])
    return names


def _resolve_script(directory: Path, name: str) -> Path:
    if (
        not isinstance(name, str)
        or not name
        or Path(name).name != name
        or not name.lower().endswith(".py")
    ):
        raise PreprocessError(f"脚本名称无效：{name!r}")
    path = Path(directory) / name
    if not path.is_file():
        raise PreprocessError(f"脚本不存在：{name}")
    return path


@contextmanager
def loaded_scripts(
    directory: Path, names: list[str], *, target: str | list[str] | None = None
) -> Iterator[list[tuple[str, PreprocessScript]]]:
    """一次加载多个脚本，供逐章 / 逐书重复调用（不重复读文件）。

    ``target`` 为空时不限目标；给了目标只接受目标字段是它的子集的脚本
    （``"title"`` 视为 ["title_level_1", "title_level_2"]）。
    """
    loaded: list[tuple[str, PreprocessScript]] = []
    wanted = normalize_target(target) if target is not None else None
    with ExitStack() as stack:
        for name in names:
            path = _resolve_script(directory, name)
            try:
                script = stack.enter_context(_loaded_script(path))
                script_fields, legacy = script_target_info(script)
                script._preprocess_target_fields = script_fields
                script._preprocess_target_legacy = legacy
                if wanted is not None and not set(script_fields) <= set(wanted):
                    script_target = target_kind(script_fields)
                    raise PreprocessError(
                        f"它是{TARGET_LABELS.get(script_target, script_target)}清洗脚本，"
                        f"不能用于{TARGET_LABELS.get(str(target), target)}清洗。"
                    )
            except PreprocessError as exc:
                raise PreprocessError(f"预处理脚本「{name}」：{exc}") from exc
            loaded.append((name, script))
        yield loaded


def run_loaded_scripts(
    scripts: list[tuple[str, PreprocessScript]], lines: list
) -> tuple[list, int]:
    """用已加载的脚本依次清洗 lines，返回 (清洗后列表, 修改行数合计)。

    lines 可以是旧的字符串行列表，也可以是新协议的数据对象列表。
    """
    current = list(lines)
    changed_total = 0
    for name, script in scripts:
        try:
            result = script.do_clean(list(current))
        except Exception as exc:  # noqa: BLE001
            raise PreprocessError(
                f"预处理脚本「{name}」：do_clean() 执行失败：{_safe_error(exc)}"
            ) from exc
        if not isinstance(result, list):
            raise PreprocessError(
                f"预处理脚本「{name}」：do_clean(lines) 必须返回列表，"
                f"实际返回了 {type(result).__name__}。"
            )
        expects_string = all(isinstance(item, str) for item in current)
        for index, item in enumerate(result):
            if expects_string and not isinstance(item, str):
                raise PreprocessError(
                    f"预处理脚本「{name}」：do_clean(lines) 返回的第 {index + 1} 项"
                    f"不是字符串（是 {type(item).__name__}）。"
                )
            if not expects_string and not isinstance(item, dict):
                raise PreprocessError(
                    f"预处理脚本「{name}」：do_clean(lines) 返回的第 {index + 1} 项"
                    f"不是数据对象 dict（是 {type(item).__name__}）。"
                )
        try:
            changed = script.get_changed_line_count()
        except Exception as exc:  # noqa: BLE001
            raise PreprocessError(
                f"预处理脚本「{name}」：get_changed_line_count() 执行失败："
                f"{_safe_error(exc)}"
            ) from exc
        if (
            isinstance(changed, bool)
            or not isinstance(changed, int)
            or changed < 0
        ):
            raise PreprocessError(
                f"预处理脚本「{name}」：get_changed_line_count() 必须返回"
                f"大于等于 0 的整数，实际返回了 {changed!r}。"
            )
        changed_total += changed
        current = result
    return current, changed_total


def run_scripts(
    directory: Path,
    names: list[str],
    lines: list[str],
    *,
    target: str,
) -> tuple[list[str], int]:
    """按 names 的顺序依次执行同一目标的脚本，返回 (最终行列表, 修改行数)。"""
    with loaded_scripts(directory, names, target=target) as scripts:
        return run_loaded_scripts(scripts, lines)


# ------------------------------------------------------------------ 标题清洗
def _split_heading_lines(text: str) -> tuple[list[str], list[int], list[str]]:
    """找出文本里的卷 / 章标题行，返回 (所有行, 标题行下标, 标题文本)。"""
    from .parser import _local_heading_kind

    lines = text.split("\n")
    positions: list[int] = []
    titles: list[str] = []
    for index, line in enumerate(lines):
        stripped = line.strip()
        if stripped and _local_heading_kind(stripped):
            positions.append(index)
            titles.append(stripped)
    return lines, positions, titles


def _title_align_key(title: str) -> str:
    """用于对齐新旧标题的键：忽略空白和标题编号，只保留标题文字。"""
    without_space = re.sub(r"\s+", "", title)
    return _TITLE_ALIGN_MARKER_RE.sub("", without_space)


def title_replacements(
    old_titles: list[str], new_titles: list[str]
) -> tuple[dict[int, list[str]], dict[int, list[str]]]:
    """按顺序对齐新旧标题列表，返回 (每个旧标题的替换段, 插入到位置前的标题)。"""
    # 对齐时忽略标题里的空白和编号差异：清洗脚本经常只是补 / 删空格，或把
    # 跳号的「第X章」/「第X卷」重新编号。如果直接比较原文，整本书的标题都
    # 会变，SequenceMatcher 的替换块就会错位，甚至把有正文的章节当成被删除。
    # 先按「去掉编号标记、去掉空白」的正文找对齐，再把原文变化写回去。
    old_keys = [_title_align_key(title) for title in old_titles]
    new_keys = [_title_align_key(title) for title in new_titles]
    matcher = difflib.SequenceMatcher(
        None, old_keys, new_keys, autojunk=False
    )
    replacements: dict[int, list[str]] = {}
    insertions: dict[int, list[str]] = {}
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            for offset in range(i2 - i1):
                old_index = i1 + offset
                new_index = j1 + offset
                if old_titles[old_index] == new_titles[new_index]:
                    continue
                replacements[old_index] = [new_titles[new_index].strip()]
            continue
        if tag == "insert":
            insertions.setdefault(i1, []).extend(new_titles[j1:j2])
            continue
        if tag == "delete":
            for index in range(i1, i2):
                replacements[index] = []
            continue
        old_count = i2 - i1
        new_count = j2 - j1
        # 一个标题被拆成多个（或少变多）时，把属于这个位置的几个新标题
        # 顺序放到原来那一行的地方；反过来（多个变一个）则依次缩小。
        previous = 0
        for offset in range(old_count):
            end = (new_count * (offset + 1) + old_count - 1) // old_count
            replacements[i1 + offset] = [
                title.strip() for title in new_titles[j1 + previous : j1 + end]
            ]
            previous = end
    return replacements, insertions


def _rewrite_heading_lines(
    lines: list[str],
    positions: list[int],
    old_titles: list[str],
    new_titles: list[str],
) -> str:
    """把清洗后的标题列表按顺序写回原来的标题行。"""
    replacements, insertions = title_replacements(old_titles, new_titles)

    rank_by_line = {line_index: rank for rank, line_index in enumerate(positions)}
    last_rank = len(positions) - 1
    result: list[str] = []
    for line_index, line in enumerate(lines):
        rank = rank_by_line.get(line_index)
        if rank is None:
            result.append(line)
            continue
        result.extend(insertions.get(rank, []))
        if rank in replacements:
            result.extend(title for title in replacements[rank] if title)
        else:
            result.append(line)
        if rank == last_rank:
            # 清洗脚本在标题列表末尾新增了标题。
            result.extend(insertions.get(len(positions), []))
    return "\n".join(result)


def rewrite_rows_for_titles(
    rows: list[dict[str, Any]],
    new_titles: list[str],
    *,
    book_id: str,
    changed_at: str | None = None,
) -> list[dict[str, Any]]:
    """把清洗后的标题列表应用到书库的卷 / 章记录上（保留正文和已有链接）。

    标题数量发生变化时（拆分 / 删除 / 新增），会尽量把原记录分配到新的标题
    上：带正文的章节保留正文，卷条目不占正文；新增的标题用合成链接。调用方
    负责把返回的记录写回数据库并按需要重排 idx。

    ``changed_at`` 是这次标题清洗的修改时间：标题真的变了的行会更新
    ``title_updated_at``；拆出来的新行同时带上 ``content_updated_at``；
    标题没变的行原样保留自己的更新时间。新行没有原 ``id``，数据库会分配
    新 id。
    """
    from .database import now_utc, now_utc_precise
    from .parser import _local_heading_kind

    old_titles = [str(row.get("title") or "") for row in rows]
    if new_titles == old_titles:
        return [dict(row) for row in rows]
    replacements, insertions = title_replacements(old_titles, new_titles)
    used_urls = {
        str(row.get("url") or "") for row in rows if row.get("url")
    }
    now = now_utc()
    stamp = changed_at or now_utc_precise()

    def fresh_url() -> str:
        while True:
            candidate = f"preprocess://{book_id}/{uuid.uuid4().hex}"
            if candidate not in used_urls:
                used_urls.add(candidate)
                return candidate

    def extra_row(title: str, kind: str) -> dict[str, Any]:
        content = "" if kind == "volume" else None
        return {
            "idx": 0,
            "title": title,
            "url": fresh_url(),
            "kind": kind,
            "content": content,
            "word_count": 0,
            "crawled_at": now if kind == "volume" else None,
            "volume_title_override": None,
            "title_updated_at": stamp,
            "content_updated_at": stamp,
        }

    structure_changed = bool(insertions)
    result: list[dict[str, Any]] = []
    for index, row in enumerate(rows):
        for title in insertions.get(index, []):
            result.append(extra_row(title, _local_heading_kind(title) or "chapter"))
        segment = replacements.get(index)
        if segment is None:
            result.append(dict(row))
            continue
        if len(segment) != 1:
            structure_changed = True
        if not segment:
            if (row.get("kind") or "chapter") == "volume":
                continue
            # 标题清洗绝不能删除章节。卷名和章节名相同、或书里有重复标题时，
            # 对齐结果可能把某章误判成「被删掉」，这里一律拒绝而不是静默丢数据。
            if str(row.get("content") or "").strip():
                raise PreprocessError(
                    f"标题清洗要删除有正文的章节「{old_titles[index]}」，已中止。"
                )
            raise PreprocessError(
                f"标题清洗不能删除章节「{old_titles[index]}」，已中止。"
            )
        if len(segment) == 1:
            item = dict(row)
            item["title"] = segment[0]
            if segment[0] != old_titles[index]:
                item["title_updated_at"] = stamp
            result.append(item)
            continue
        # 一个标题被拆成多个（例如「第一卷第一章 初来」→「第一卷」「第一章 初来」）。
        kinds = [
            _local_heading_kind(title) or "chapter" for title in segment
        ]
        target = max(
            (pos for pos, kind in enumerate(kinds) if kind != "volume"),
            default=len(segment) - 1,
        )
        for pos, (title, kind) in enumerate(zip(segment, kinds)):
            item = dict(row)
            item["title"] = title
            item["kind"] = kind
            old_kind = row.get("kind") or "chapter"
            if title != old_titles[index] or kind != old_kind:
                item["title_updated_at"] = stamp
            if kind == "volume":
                item["content"] = ""
                item["word_count"] = 0
                item["crawled_at"] = row.get("crawled_at") or now
            elif pos == target:
                item["content"] = row.get("content")
                item["word_count"] = int(row.get("word_count") or 0)
                item["crawled_at"] = row.get("crawled_at")
            else:
                item["content"] = None
                item["word_count"] = 0
                item["crawled_at"] = None
            if pos != target:
                # 拆分出来的新行必须分配新的 id，不能和原行共用同一个 id。
                item.pop("id", None)
                item["url"] = fresh_url()
                item["volume_title_override"] = None
                item["title_updated_at"] = stamp
                item["content_updated_at"] = stamp
            result.append(item)
    for title in insertions.get(len(rows), []):
        result.append(extra_row(title, _local_heading_kind(title) or "chapter"))

    if structure_changed or len(result) != len(rows):
        for pos, row in enumerate(result, start=1):
            row["idx"] = pos
    return result


def apply_title_scripts_to_text(
    text: str, directory: Path, names: list[str]
) -> tuple[str, int]:
    """一次性把整本书识别到的全部卷 / 章标题交给标题清洗脚本。

    返回 (清洗后的文本, 修改行数)。
    """
    if not names:
        return text, 0
    lines, positions, titles = _split_heading_lines(text)
    if not titles:
        return text, 0
    cleaned_titles, changed = run_scripts(
        directory, names, titles, target=TITLE_TARGET
    )
    if cleaned_titles == titles:
        return text, changed
    return (
        _rewrite_heading_lines(lines, positions, titles, cleaned_titles),
        changed,
    )


# ------------------------------------------------------------------ 正文清洗
def content_lines(text: str) -> list[str]:
    """把一章正文拆成非空文本行（空行忽略）。"""
    normalized = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    return [line for line in normalized.split("\n") if line.strip()]


def clean_chapter_content(
    content: str, directory: Path, names: list[str]
) -> tuple[str, int]:
    """按顺序用正文清洗脚本处理一章正文，返回 (正文文本, 修改行数)。"""
    if not names or not (content or "").strip():
        return content, 0
    lines = content_lines(content)
    if not lines:
        return content, 0
    cleaned, changed = run_scripts(
        directory, names, lines, target=CONTENT_TARGET
    )
    return "\n\n".join(cleaned), changed


# ------------------------------------------------------------ 卷 / 章 / 正文 结构
# 新协议直接使用数据库里的卷 / 章 / 正文结构：rows 是 get_all_chapters() 返回的
# 扁平行列表（kind == "volume" 的是卷，其余是章）。下面的函数负责把 rows 按
# get_target() 的作用域变成 do_clean 的入参，再把返回值写回 rows。


def _row_kind(row: dict[str, Any]) -> str:
    return str(row.get("kind") or "chapter")


def _volume_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [row for row in rows if _row_kind(row) == "volume"]


def _chapter_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [row for row in rows if _row_kind(row) != "volume"]


def chapter_volume_map(
    rows: list[dict[str, Any]],
) -> list[dict[str, Any] | None]:
    """返回与 _chapter_rows(rows) 对齐的「这一章属于哪一条卷记录」。

    ``get_all_chapters`` 的章行有 volume_id / volume_title；内存里刚解析出来
    的行可能只有顺序关系（卷行后面跟着它的章），所以两种都支持。
    """
    volumes = _volume_rows(rows)
    by_id: dict[Any, dict[str, Any]] = {}
    for volume in volumes:
        if volume.get("id") is not None:
            by_id[volume["id"]] = volume
        if volume.get("_temp_volume_id") is not None:
            by_id[volume["_temp_volume_id"]] = volume
    by_title: dict[str, dict[str, Any] | None] = {}
    for volume in volumes:
        title = str(volume.get("title") or "")
        by_title[title] = None if title in by_title else volume
    result: list[dict[str, Any] | None] = []
    current: dict[str, Any] | None = None
    for row in rows:
        if _row_kind(row) == "volume":
            current = row
            continue
        volume_id = row.get("volume_id")
        if "volume_id" in row:
            # 数据库行里 volume_id 是权威的：NULL 就表示这一章没有卷，不能
            # 因为前面刚好有一条卷记录就把它归到那个卷。
            volume = by_id.get(volume_id)
            if volume is None and volume_id is None:
                volume_title = str(row.get("volume_title") or "")
                if volume_title:
                    volume = by_title.get(volume_title)
            result.append(volume)
        else:
            result.append(current)
    return result


def _volume_title_for(
    row: dict[str, Any], volume: dict[str, Any] | None
) -> str:
    if volume is not None:
        return str(volume.get("title") or "")
    return str(row.get("volume_title") or "")


def build_script_records(
    rows: list[dict[str, Any]], targets: list[str]
) -> list[dict[str, Any]]:
    """按 get_target() 的字段列表，把数据库行变成 do_clean 的入参。

    * 只清洗卷（targets == ["title_level_1"]）：一卷一条数据。
    * 其余（只要包含 title_level_2 或 content）：一章一条数据；
      卷标题为这一卷下面的每一章重复一次；数据里只包含 targets 点名的字段。
    """
    targets = normalize_target(list(targets))
    if targets == [TITLE_LEVEL_1_TARGET]:
        return [
            {TITLE_LEVEL_1_TARGET: str(volume.get("title") or "")}
            for volume in _volume_rows(rows)
        ]
    volume_map = chapter_volume_map(rows)
    records: list[dict[str, Any]] = []
    for row, volume in zip(_chapter_rows(rows), volume_map):
        record: dict[str, Any] = {}
        if TITLE_LEVEL_1_TARGET in targets:
            record[TITLE_LEVEL_1_TARGET] = _volume_title_for(row, volume)
        if TITLE_LEVEL_2_TARGET in targets:
            record[TITLE_LEVEL_2_TARGET] = str(row.get("title") or "")
        if CONTENT_TARGET in targets:
            record[CONTENT_TARGET] = content_lines(str(row.get("content") or ""))
        records.append(record)
    return records


def _validate_script_records(
    name: str, targets: list[str], cleaned: Any, expected: int
) -> list[dict[str, Any]]:
    if not isinstance(cleaned, list):
        raise PreprocessError(
            f"预处理脚本「{name}」：do_clean(lines) 必须返回列表，"
            f"实际返回了 {type(cleaned).__name__}。"
        )
    if len(cleaned) != expected:
        raise PreprocessError(
            f"预处理脚本「{name}」：do_clean(lines) 必须返回和入参同样数量的数据"
            f"（应为 {expected} 条，实际 {len(cleaned)} 条）。"
        )
    for index, item in enumerate(cleaned):
        if not isinstance(item, dict):
            raise PreprocessError(
                f"预处理脚本「{name}」：do_clean(lines) 返回的第 {index + 1} 项"
                f"必须是数据对象 dict，实际是 {type(item).__name__}。"
            )
        for field in targets:
            if field not in item:
                raise PreprocessError(
                    f"预处理脚本「{name}」：do_clean(lines) 返回的第 {index + 1} 项"
                    f"缺少字段 {field}。"
                )
            value = item[field]
            if field == CONTENT_TARGET:
                if not isinstance(value, list) or any(
                    not isinstance(line, str) for line in value
                ):
                    raise PreprocessError(
                        f"预处理脚本「{name}」：第 {index + 1} 项的 content 必须是"
                        "字符串列表。"
                    )
            elif not isinstance(value, str):
                raise PreprocessError(
                    f"预处理脚本「{name}」：第 {index + 1} 项的 {field} 必须是字符串。"
                )
    return cleaned


def _sync_volume_titles(rows: list[dict[str, Any]]) -> None:
    """把卷记录的新标题同步到每一章行的 volume_title（供后续脚本读取）。"""
    volume_map = chapter_volume_map(rows)
    for row, volume in zip(_chapter_rows(rows), volume_map):
        if "volume_title" in row or volume is not None:
            row["volume_title"] = (
                str(volume.get("title") or "") if volume is not None else ""
            )


def apply_script_records(
    rows: list[dict[str, Any]],
    targets: list[str],
    cleaned: list[dict[str, Any]],
    *,
    changed_at: str | None = None,
) -> list[dict[str, Any]]:
    """把 do_clean 的返回值写回数据库行，返回新的 rows 列表。

    只写 get_target() 点名的字段；标题 / 正文真的变了才更新对应的
    title_updated_at / content_updated_at。数量或字段不合法时抛 PreprocessError。
    """
    from .database import now_utc, now_utc_precise

    targets = normalize_target(list(targets))
    now = now_utc()
    stamp = changed_at or now_utc_precise()

    if targets == [TITLE_LEVEL_1_TARGET]:
        volumes = _volume_rows(rows)
        if len(cleaned) != len(volumes):
            raise PreprocessError(
                f"do_clean(lines) 必须返回和入参同样数量的卷数据"
                f"（应为 {len(volumes)} 条，实际 {len(cleaned)} 条）。"
            )
        for volume, item in zip(volumes, cleaned):
            value = item[TITLE_LEVEL_1_TARGET]
            if value != str(volume.get("title") or ""):
                volume["title"] = value
                volume["title_updated_at"] = stamp
        _sync_volume_titles(rows)
        return rows

    chapters = _chapter_rows(rows)
    if len(cleaned) != len(chapters):
        raise PreprocessError(
            f"do_clean(lines) 必须返回和入参同样数量的章节数据"
            f"（应为 {len(chapters)} 条，实际 {len(cleaned)} 条）。"
        )
    volume_map = chapter_volume_map(rows)
    volume_titles: dict[int, str] = {}
    new_volume_titles: dict[int, str] = {}
    for index, (row, volume, item) in enumerate(zip(chapters, volume_map, cleaned)):
        if TITLE_LEVEL_2_TARGET in targets:
            value = item[TITLE_LEVEL_2_TARGET]
            if value != str(row.get("title") or ""):
                row["title"] = value
                row["title_updated_at"] = stamp
        if CONTENT_TARGET in targets:
            new_content = "\n\n".join(item[CONTENT_TARGET])
            old_content = row.get("content")
            if new_content != str(old_content or ""):
                row["content"] = new_content
                row["word_count"] = len(re.sub(r"\s", "", new_content))
                row["content_updated_at"] = stamp
        if TITLE_LEVEL_1_TARGET in targets:
            value = item[TITLE_LEVEL_1_TARGET]
            if volume is not None:
                old_title = str(volume.get("title") or "")
                previous = volume_titles.get(id(volume))
                if previous is not None and previous != value:
                    raise PreprocessError(
                        "同一个卷下的多章返回了不同的 title_level_1"
                        f"（{previous!r} 和 {value!r}）；"
                        "卷标题必须对同一卷的所有章保持一致。"
                    )
                volume_titles[id(volume)] = value
            else:
                old_title = str(row.get("volume_title") or "")
                if value != old_title:
                    new_volume_titles[index] = value
    for volume in _volume_rows(rows):
        value = volume_titles.get(id(volume))
        if value is not None and value != str(volume.get("title") or ""):
            volume["title"] = value
            volume["title_updated_at"] = stamp

    if new_volume_titles:
        # 原来没有卷的章节被脚本填上了卷标题：按连续的章分组，新建卷记录
        # 插在这些章前面（replace_chapters 按行的先后关系把章归到卷）。
        rebuilt: list[dict[str, Any]] = []
        chapter_index = 0
        pending_run: dict[str, Any] | None = None
        pending_volume: dict[str, Any] | None = None
        for row in rows:
            if _row_kind(row) == "volume":
                rebuilt.append(row)
                pending_run = None
                pending_volume = None
                continue
            wanted = new_volume_titles.get(chapter_index)
            if wanted:
                if pending_run is None or pending_run["title"] != wanted:
                    pending_run = {"title": wanted}
                    temp_volume_id = f"__new_volume_{chapter_index}__"
                    pending_volume = {
                        "idx": 0,
                        "title": wanted,
                        "kind": "volume",
                        "content": "",
                        "url": "",
                        "word_count": 0,
                        "crawled_at": now,
                        "title_updated_at": stamp,
                        "volume_title_override": None,
                        "_temp_volume_id": temp_volume_id,
                    }
                    rebuilt.append(pending_volume)
                # 章属于新建的卷
                row["volume_id"] = pending_volume["_temp_volume_id"]
                row["volume_title"] = wanted
            else:
                pending_run = None
                pending_volume = None
            rebuilt.append(row)
            chapter_index += 1
        for position, row in enumerate(rebuilt, start=1):
            row["idx"] = position
        rows = rebuilt
    _sync_volume_titles(rows)
    return rows


def run_script_on_rows(
    name: str,
    script: PreprocessScript,
    rows: list[dict[str, Any]],
    *,
    book_id: str = "",
    changed_at: str | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """用单个脚本清洗数据库行（新协议按 get_target 作用域，旧协议照旧）。"""
    fields, legacy = script_target_info(script)
    if legacy:
        if fields == list(TITLE_FIELDS):
            titles = [str(row.get("title") or "") for row in rows]
            new_titles, changed = run_loaded_scripts([(name, script)], titles)
            if new_titles != titles:
                rows = rewrite_rows_for_titles(
                    rows, new_titles, book_id=book_id, changed_at=changed_at
                )
            _sync_volume_titles(rows)
            return rows, changed
        # 旧的 "content"：只清洗有正文的章节，每章单独调用。
        if fields == [CONTENT_TARGET]:
            return _run_legacy_content_on_rows(
                name, script, rows, changed_at=changed_at
            )
        raise PreprocessError(
            f"预处理脚本「{name}」：旧协议的 get_target() 只能是 title 或 content。"
        )
    records = build_script_records(rows, fields)
    cleaned, changed = run_loaded_scripts([(name, script)], records)
    cleaned = _validate_script_records(name, fields, cleaned, len(records))
    rows = apply_script_records(rows, fields, cleaned, changed_at=changed_at)
    return rows, changed


def _run_legacy_content_on_rows(
    name: str,
    script: PreprocessScript,
    rows: list[dict[str, Any]],
    *,
    changed_at: str | None = None,
) -> tuple[list[dict[str, Any]], int]:
    from .database import now_utc_precise

    changed_total = 0
    stamp = changed_at or now_utc_precise()
    for row in _chapter_rows(rows):
        content = row.get("content")
        if not content or not content.strip():
            continue
        lines = content_lines(content)
        if not lines:
            continue
        cleaned, changed = run_loaded_scripts([(name, script)], lines)
        changed_total += changed
        new_content = "\n\n".join(cleaned)
        if new_content != content:
            row["content"] = new_content
            row["word_count"] = len(re.sub(r"\s", "", new_content))
            row["content_updated_at"] = stamp
    return rows, changed_total


def run_scripts_on_rows(
    directory: Path,
    names: list[str],
    rows: list[dict[str, Any]],
    *,
    book_id: str = "",
) -> tuple[list[dict[str, Any]], int]:
    """按顺序用 names 清洗一组数据库行（新 / 旧两种协议都支持）。"""
    with loaded_scripts(directory, names) as scripts:
        current = [dict(row) for row in rows]
        changed_total = 0
        for name, script in scripts:
            current, changed = run_script_on_rows(
                name, script, current, book_id=book_id
            )
            changed_total += changed
        return current, changed_total


def rows_from_text_chapters(chapters: list[Any]) -> list[dict[str, Any]]:
    """把解析出来的 TextChapter 列表变成数据库形状的 rows（供新协议使用）。

    只补出卷 / 章 / 正文的关系，不改内容；用于上传 TXT 或爬取整本 TXT 后、
    写入数据库之前的预处理。
    """
    from .database import now_utc_precise

    rows: list[dict[str, Any]] = []
    current_volume: dict[str, Any] | None = None
    volume_id = 0
    temp_id: str | None = None
    for chapter in chapters:
        kind = getattr(chapter, "kind", None) or "chapter"
        title = str(getattr(chapter, "title", "") or "")
        content = str(getattr(chapter, "content", "") or "")
        if kind == "volume":
            volume_id += 1
            temp_id = f"__parsed_volume_{volume_id}__"
            current_volume = {
                "idx": int(chapter.index),
                "title": title,
                "kind": "volume",
                "content": "",
                "url": "",
                "word_count": 0,
                "crawled_at": None,
                "title_updated_at": now_utc_precise(),
                "volume_title_override": None,
                "_temp_volume_id": temp_id,
            }
            rows.append(current_volume)
            continue
        rows.append(
            {
                "idx": int(chapter.index),
                "title": title,
                "kind": "chapter",
                "content": content,
                "url": "",
                "word_count": len(re.sub(r"\s", "", content)),
                "crawled_at": None,
                "title_updated_at": now_utc_precise(),
                "content_updated_at": now_utc_precise(),
                "volume_title_override": None,
                "volume_id": temp_id,
                "volume_title": str(current_volume.get("title") or "")
                if current_volume is not None
                else "",
            }
        )
    return rows


def apply_rows_to_text_chapters(
    chapters: list[Any], rows: list[dict[str, Any]]
) -> None:
    """把预处理后的 rows 的标题 / 正文写回 TextChapter 列表（就地修改）。"""
    chapter_objects = [
        chapter
        for chapter in chapters
        if (getattr(chapter, "kind", None) or "chapter") != "volume"
    ]
    volume_objects = [
        chapter
        for chapter in chapters
        if (getattr(chapter, "kind", None) or "chapter") == "volume"
    ]
    row_chapters = _chapter_rows(rows)
    row_volumes = _volume_rows(rows)
    if len(row_chapters) != len(chapter_objects) or len(row_volumes) != len(
        volume_objects
    ):
        raise PreprocessError(
            "预处理后的章节数量和解析结果对不上，无法写回。"
        )
    for chapter, row in zip(chapter_objects, row_chapters):
        chapter.title = str(row.get("title") or "")
        chapter.content = str(row.get("content") or "")
    for chapter, row in zip(volume_objects, row_volumes):
        chapter.title = str(row.get("title") or "")
