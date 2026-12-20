import re
import sys
from pathlib import Path

NUM = r'(?:[一兩二三四五六七八九十零][十百千]?)+'

# 已有“第xxx章”
chapter_pattern = re.compile(rf'第{NUM}章')

# 混合匹配：
# group(1) = 已有“第xxx章”
# group(2) = 缺少“第”的“xxx章”
mixed_chapter_pattern = re.compile(rf'(第{NUM}章)|({NUM}章)')

# 匹配“第x更”，x 可以是中文数字或阿拉伯数字
update_pattern = re.compile(r'第\s*(?:[0-9]+|[一二三四五六七八九十百千万零两]+)\s*更')


def process_line(line: str):
    """返回 (处理后行, 修改次数)"""
    count = 0

    # 1) 缺少“第”的章节，补上“第”
    def add_di(match):
        nonlocal count
        if match.group(1):          # 已经有“第”
            return match.group(1)
        count += 1
        return '第' + match.group(2)

    line = mixed_chapter_pattern.sub(add_di, line)

    # 2) “第xxx章”后面缺空格，补一个空格
    def repl(match):
        nonlocal count
        end = match.end()
        if end < len(line) and not line[end].isspace():
            count += 1
            return match.group(0) + ' '
        return match.group(0)

    new_line = chapter_pattern.sub(repl, line)
    return new_line, count


def add_space_after_chapter(file_path: str, encoding: str = 'utf-8'):
    src = Path(file_path)
    if not src.is_file():
        print(f"文件不存在: {src}", file=sys.stderr)
        sys.exit(1)

    with open(src, 'r', encoding=encoding) as f:
        lines = f.readlines()

    new_lines = []
    total_count = 0
    modified_line_count = 0
    delete_indices = set()
    delete_lines = []

    # 最近一个非空行的索引
    last_nonempty_idx = -1

    for i, line in enumerate(lines):
        new_line, cnt = process_line(line)
        new_lines.append(new_line)

        if cnt > 0:
            modified_line_count += 1
            total_count += cnt

        # 当前行是章节行
        if mixed_chapter_pattern.search(line):
            # 只看章节行前面“最近的一个非空行”
            if last_nonempty_idx != -1:
                prev_line = lines[last_nonempty_idx]
                if update_pattern.search(prev_line):
                    delete_indices.add(last_nonempty_idx)
                    delete_lines.append(str(last_nonempty_idx)+":"+prev_line)
                    # 注意：这里不再往前找别的“第x更”行
                # 若最近的非空行不匹配，就什么都不删

        # 更新“最近非空行”（放在最后，保证章节行处理时 last_nonempty_idx 指向它前面那一行）
        if line.strip():
            last_nonempty_idx = i

    # 过滤掉要删除的“第x更”行
    output_lines = []
    deleted_count = 0
    for i, new_line in enumerate(new_lines):
        if i in delete_indices:
            deleted_count += 1
            continue
        output_lines.append(new_line)

    if total_count == 0 and deleted_count == 0:
        print("没有需要修改的内容，不生成新文件。")
        return

    dst = src.with_name(f"{src.stem}_add_space{src.suffix}")

    with open(dst, 'w', encoding=encoding) as f:
        f.writelines(output_lines)

    print(f"已生成新文件: {dst}")
    print(f"共修改 {total_count} 处，涉及 {modified_line_count} 行。")
    if deleted_count:
        print(f"删除 {deleted_count} 行（第x更）。")
        for di in delete_lines:
            print(di)


if __name__ == '__main__':
    if len(sys.argv) != 2:
        print("用法: python script.py <文件地址>", file=sys.stderr)
        sys.exit(1)
    add_space_after_chapter(sys.argv[1])