"""``python -m app`` 启动服务。"""

from __future__ import annotations

import uvicorn

from . import config


def main() -> None:
    print(f"SaveAnna × 115 面板：http://{config.HOST}:{config.PORT}")
    uvicorn.run("app.main:app", host=config.HOST, port=config.PORT, log_level="info")


if __name__ == "__main__":
    main()
