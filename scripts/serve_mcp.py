"""四种宿主共用的启动入口。由安装器以 python3 -I -B -X utf8 启动。"""
from pathlib import Path
import sys


def serve() -> int:
    # 保留当前项目作为工作目录。只将安装时选择的源码目录加入 Python 搜索路径。
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from threadline.mcp_server import main

    return main()


if __name__ == "__main__":
    raise SystemExit(serve())
