"""模块入口：`python -m agent_runtime ...` → `cli.main()`。"""
from __future__ import annotations

import sys

from agent_runtime.cli import main

if __name__ == "__main__":
    sys.exit(main())
