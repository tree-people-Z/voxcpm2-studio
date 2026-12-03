"""``python -m voxcpm_studio`` 入口（真正的实现在 cli.py）。"""

from __future__ import annotations

from .cli import main


if __name__ == "__main__":
    raise SystemExit(main())
