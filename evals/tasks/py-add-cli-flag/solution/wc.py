"""统计文本文件的单词数或行数。"""

import argparse
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser(description="统计文本文件的单词数")
    parser.add_argument("file", type=Path, help="要统计的文件")
    parser.add_argument("-l", "--lines", action="store_true", help="改为输出行数")
    args = parser.parse_args()
    text = args.file.read_text(encoding="utf-8")
    if args.lines:
        print(f"lines: {len(text.splitlines())}")
    else:
        print(f"words: {len(text.split())}")


if __name__ == "__main__":
    main()
