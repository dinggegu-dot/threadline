"""允许直接执行 python3 -B -m threadline。"""
from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
