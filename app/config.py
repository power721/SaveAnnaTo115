"""全局配置：路径、常量，以及环境变量覆盖。

所有可用环境变量覆盖的项都以 ``SAVEANNA_`` 开头，便于部署时不动代码。
"""

from __future__ import annotations

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


def _env(name: str, default: str) -> str:
    value = os.environ.get(name)
    return default if value is None or value == "" else value


# ---- 路径 ----------------------------------------------------------------
DATA_DIR = Path(_env("SAVEANNA_DATA_DIR", str(BASE_DIR / "data")))
DB_PATH = DATA_DIR / "saveanna.db"
COOKIE_FILE = Path(_env("SAVEANNA_COOKIE_FILE", str(BASE_DIR / "115_cookie.txt")))

# ---- 数据源 --------------------------------------------------------------
SAVEANNA_DATA_URL = _env("SAVEANNA_DATA_URL", "https://101.saveanna.ru/save-progress/data.json")

# 站点定义：死种 = 0 做种，濒危 = 1–2 做种。
# 注意 data.json 里 1–2 做种的字段值是 danger="critical"，
# 而 danger="endangered" 是 3–5 做种，站点并不展示。
FOCUS_DANGER: tuple[str, ...] = ("dead", "critical")
DANGER_LABEL = {"dead": "死种", "critical": "濒危"}

# ---- 115 任务列表拉取 ----------------------------------------------------
DEFAULT_PAGE_SIZE = 500
DEFAULT_MAX_PAGES = 3
AUTO_MAX_PAGES = 50  # 自动模式（拉到某页没有 SaveAnna 任务为止）的硬上限
PAGE_SIZE_RANGE = (1, 1000)
MAX_PAGES_RANGE = (1, 50)
PAGE_DELAY = 0.5  # 翻页间隔（秒）

# ---- 提交 ----------------------------------------------------------------
ADD_BATCH = 115  # 115 一次最多接受 115 条链接
SUBMIT_LIMIT = 2000  # 单次提交上限（与站点一致）
BATCH_DELAY = 1.0  # 批间间隔（秒）
CLAIM_BATCH = 2000  # SaveAnna「批量认领」每批最多 2000 个不同种子

# ---- 链接分享 ------------------------------------------------------------
# 每个分享放多少个种子（默认 10）。上限 100：115 限制单个分享的文件总数（约 10 万），一个种子最多 1000 个文件
SHARE_BATCH = 10
SHARE_BATCH_RANGE = (1, 100)
# 分享提取码的默认值；留空 = 不修改，沿用 115 自动生成的提取码
SHARE_CODE = _env("SAVEANNA_SHARE_CODE", "").strip()
SHARE_DURATION = -1  # -1 = 长期有效
SHARE_LINK_BASE = "https://115cdn.com/s/"  # 分享链接 = 这个前缀 + 分享码（115 的 updateshare 响应里不给链接）
SHARE_MAX_ERRORS = 30  # 创建分享失败这么多次就中止（整批失败会对半拆分重试，防止全局性错误无限拆下去）
SHARE_LIST_MAX = 5000  # 刷新分享状态时最多翻阅多少条 115 分享记录
# 115 对短时间内大量建分享会限制整个账号的分享（实测一天建了 136 个后被限制）：两次 share/send 之间至少隔
# SHARE_DELAY 秒（含整批被拒后拆分重试的那几次），每天（本地日期）最多建 SHARE_DAILY_LIMIT 个
SHARE_DELAY = float(_env("SAVEANNA_SHARE_DELAY", "10"))
SHARE_DAILY_LIMIT = int(_env("SAVEANNA_SHARE_DAILY_LIMIT", "100"))

# 默认保存目录（115 目录 id）；留空 = 115 默认离线目录。网页设置可覆盖。
WP_PATH_ID = _env("SAVEANNA_WP_PATH_ID", "").strip()

# ---- 服务 ----------------------------------------------------------------
HOST = _env("SAVEANNA_HOST", "127.0.0.1")
PORT = int(_env("SAVEANNA_PORT", "8000"))

# ---- 115 请求头与磁力链接 --------------------------------------------------
UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/159.0.0.0 Safari/537.36"
)
# 与 SaveAnna 站点生成的磁力链接一致的 tracker 列表
TRACKERS: tuple[str, ...] = (
    "udp://tracker.opentrackr.org:1337/announce",
    "udp://open.tracker.cl:1337/announce",
    "udp://tracker.torrent.eu.org:451/announce",
    "udp://open.stealth.si:80/announce",
    "udp://tracker-udp.gbitt.info:80/announce",
    "udp://tracker.evergarden.uk:1914/announce",
    "udp://tracker.ducks.party:1984/announce",
    "udp://open.ftorrent.com:443/announce",
)


def clamp(value: int, lo: int, hi: int) -> int:
    return max(lo, min(hi, value))
