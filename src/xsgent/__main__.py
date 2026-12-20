# 支持 `python -m xsgent ...`：直接运行这个包时，调用 CLI 的 main 函数
from xsgent.cli import main

# 只有“直接执行本文件”时才进入 main；被其他模块 import 时不会执行
if __name__ == "__main__":
    main()
