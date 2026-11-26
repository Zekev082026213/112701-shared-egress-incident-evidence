"""统一入口。

用法::

    python3 main.py check     # 运行全部 unittest（等价 python3 -m unittest）
    python3 main.py demo      # 标准值班场景，生成 out/report.json（默认）
    python3 main.py web       # 启动 Web 工作台（可带 --port/--host）
    python3 main.py cli ...   # service.py 命令行，例如 cli overview --state out/state.json
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    command = argv.pop(0) if argv else "demo"

    if command == "demo":
        import scenario
        return scenario.main()
    if command == "check":
        result = unittest.TextTestRunner(verbosity=1).run(
            unittest.defaultTestLoader.discover(str(Path(__file__).parent))
        )
        return 0 if result.wasSuccessful() else 1
    if command == "web":
        sys.argv = [sys.argv[0], *argv]
        import webapp
        return webapp.main()
    if command == "cli":
        from service import _cli_main
        return _cli_main(argv)
    print(f"未知命令: {command}（可选 demo/check/web/cli）", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
