import re

pattern = re.compile(r'第(?:[一兩二三四五六七八九十零][十百千]?)+章')


def add_space_after_chapter(file_path: str, encoding: str = 'utf-8'):
    """
    逐行处理文件：
    匹配“第...章”，如果“章”后面紧跟着非空白字符，
    则在“章”后插入一个空格；如果章后面是行尾/换行/已有空格，则不变。
    会原地修改文件。
    """
    with open(file_path, 'r', encoding=encoding) as f:
        lines = f.readlines()

    def process_line(line: str) -> str:
        def repl(match):
            end = match.end()
            # 章字后面还有字符，并且不是空白字符（空格、Tab、换行等）
            if end < len(line) and not line[end].isspace():
                return match.group(0) + ' '
            return match.group(0)

        return pattern.sub(repl, line)

    with open(file_path, 'w', encoding=encoding) as f:
        for line in lines:
            f.write(process_line(line))


if __name__ == '__main__':
    add_space_after_chapter('你的文件.txt')