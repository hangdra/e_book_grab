import re
import sys
from pathlib import Path

NUM = r'(?:[一兩二三四五六七八九十零][十百千]?)+'

# 已有“第xxx章”
chapter_pattern = re.compile(rf'第{NUM}章')

# 混合匹配：group(1)=已有“第xxx章”，group(2)=缺少“第”的“xxx章”
mixed_chapter_pattern = re.compile(rf'(第{NUM}章)|({NUM}章)')

# 匹配“第x更”，x 可以是中文数字或阿拉伯数字
update_pattern = re.compile(r'第\s*(?:[0-9]+|[一二三四五六七八九十百千万零两]+)\s*更')

# 匹配括号：全角（）或半角()，括号内 1~30 个非括号字符
bracket_pattern = re.compile(r'[（(][^（）()]{3,30}[）)]')
skip_delete_bracket_pattern = ["第一更", "第二更", "第三更"]
direct_delete_bracket_pattern = ["新章節", "看書來", "1６κ", "16k", "16Ｋ", "手機閱讀", "欲知後事如何",
                                 "收藏本書", "更新最快", "電子書", "手機用戶", "Guan",
                                 "第二&泡&書", "國慶快樂", "月票", "一章", "com"]


def process_line(line: str):
    """返回 (处理后行, 修改次数)"""
    count = 0

    # 1) 缺少“第”的章节，补上“第”
    def add_di(match):
        nonlocal count
        if match.group(1):  # 已经有“第”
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


def _getch() -> str:
    """读取单个字符，无需回车。Windows 用 msvcrt，Linux/macOS 用 termios。"""
    try:
        import msvcrt
        ch = msvcrt.getch()
        if isinstance(ch, bytes):
            try:
                return ch.decode('utf-8')
            except UnicodeDecodeError:
                return ch.decode('mbcs', errors='ignore')
        return ch
    except ImportError:
        import termios, tty
        fd = sys.stdin.fileno()
        old = termios.tcgetattr(fd)
        try:
            tty.setraw(fd)
            ch = sys.stdin.read(1)
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old)
        # raw 模式屏蔽了 Ctrl-C 的 SIGINT，手动还原
        if ch == '\x03':
            raise KeyboardInterrupt
        return ch


def ask_delete(text: str, line: str) -> bool:
    """询问用户是否删除括号内容（单字符输入，y 返回 True，其他 False）"""
    for d_t in direct_delete_bracket_pattern:
        if d_t in text:
            return True
    for nd_t in skip_delete_bracket_pattern:
        if nd_t in text:
            return False
    print(f"发现括号内容: {text} in {line} 是否删除？(y/n): ", end='', flush=True)
    answer = _getch()
    print(answer)  # 回显并按下的字符并换行
    return answer.lower() == 'y'


def process_brackets(line: str):
    """对一行内的括号匹配逐个询问删除，返回 (新行, 删除次数)"""
    matches = list(bracket_pattern.finditer(line))
    if not matches:
        return line, 0

    to_delete = []
    for m in matches:
        if ask_delete(m.group(0), line):
            to_delete.append((m.start(), m.end()))

    if not to_delete:
        return line, 0

    new_line = line
    # 从后往前删，避免索引偏移
    for start, end in reversed(to_delete):
        new_line = new_line[:start] + new_line[end:]
    return new_line, len(to_delete)


def deal_method(all_lines_list: list):
    # 第一步：行级别处理（补“第”、补空格、标记要删除的“第x更”行）
    processed_lines = []
    total_count = 0
    modified_line_count = 0
    delete_line_indices = set()
    last_nonempty_idx = -1
    delete_lines = []
    for i, line in enumerate(all_lines_list):
        new_line, cnt = process_line(line)
        processed_lines.append(new_line)
        if cnt > 0:
            modified_line_count += 1
            total_count += cnt

        # 当前行是章节行
        if mixed_chapter_pattern.search(line):
            # 只看章节行前面“最近的一个非空行”
            if last_nonempty_idx != -1:
                prev_line = all_lines_list[last_nonempty_idx]
                if update_pattern.search(prev_line):
                    delete_line_indices.add(last_nonempty_idx)
                    delete_lines.append(str(last_nonempty_idx) + "::" + prev_line)

        if line.strip():
            last_nonempty_idx = i

    # 第二步：行内括号询问删除（跳过已被标记删除的行）
    final_lines = []
    bracket_deleted = 0
    for i, line in enumerate(processed_lines):
        if i in delete_line_indices:
            continue
        new_line, cnt = process_brackets(line)
        bracket_deleted += cnt
        final_lines.append(new_line)

    return total_count, modified_line_count, delete_line_indices, last_nonempty_idx, final_lines, bracket_deleted, delete_lines


def add_space_after_chapter(file_path: str, encoding: str = 'utf-8'):
    src = Path(file_path)
    if not src.is_file():
        print(f"文件不存在: {src}", file=sys.stderr)
        sys.exit(1)

    with open(src, 'r', encoding=encoding) as f:
        lines = f.readlines()

    total_count, modified_line_count, delete_line_indices, last_nonempty_idx, final_lines, bracket_deleted, delete_lines = deal_method(
        lines)

    if total_count == 0 and len(delete_line_indices) == 0 and bracket_deleted == 0:
        print("没有需要修改的内容，不生成新文件。")
        return

    dst = src.with_name(f"{src.stem}_add_space{src.suffix}")

    with open(dst, 'w', encoding=encoding) as f:
        f.writelines(final_lines)

    print(f"已生成新文件: {dst}")
    print(f"共修改 {total_count} 处，涉及 {modified_line_count} 行。")
    if delete_line_indices:
        print(f"删除 {len(delete_line_indices)} 行（第x更）。")
        for di in delete_lines:
            if len(di.split("::")[1] > 6):
                print(di)
    if bracket_deleted:
        print(f"删除 {bracket_deleted} 处括号内容。")


if __name__ == '__main__':
    if len(sys.argv) != 2:
        print("用法: python script.py <文件地址>", file=sys.stderr)
        sys.exit(1)
    add_space_after_chapter(sys.argv[1])
