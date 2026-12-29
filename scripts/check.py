#!/usr/bin/env python3
"""运行 Threadline 离线回归。使用标准库、临时项目和模拟的助手。"""
from __future__ import annotations

from pathlib import Path
import sys
import unittest


def main() -> int:
    repo_root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(repo_root))
    suite = unittest.defaultTestLoader.discover(str(repo_root / "tests"), pattern="test_*.py")
    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
