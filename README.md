# SaveAnna × 115 救援面板

把 [SaveAnna 保存进度](https://101.saveanna.ru/save-progress) 里的**死种 / 濒危种子**和 **115 网盘离线下载**任务放到一个页面里对照管理：

- 拉取 saveanna `data.json`，只保留死种（0 做种）与濒危（1–2 做种）
- 拉取 115 离线任务列表，**只保存属于 SaveAnna 的磁力**（按 info_hash 匹配），你以前的个人下载任务不会入库
- 页面上按健康度 / 领域 / 来源 / 115 状态 / 未保存 筛选，支持导出 JSON
- 一键把**从未提交过**的种子提交到 115，或把**失败**的任务先删再加重新提交；每批 115 条，自动分批
- 下载完成后，导出「认领用磁力」粘贴到 SaveAnna 批量认领，汇总保存进度
- 把 **115 已 100% 下载完成**的种子按批创建 **115 分享链接**（长期有效 + 自定义提取码），每个种子的分享状态和链接都记在库里
- 页头常驻显示 115 离线配额

技术栈：Python 3.11+ · FastAPI · SQLite（stdlib）· 原生 HTML/JS（无构建）。

## 快速开始

```bash
# 1. 把 115 的登录 cookie 存到项目根目录的 115_cookie.txt（一行，形如 k=v; k=v; ...）
#    需要包含 UID、CID、SEID 三项。浏览器开发者工具 → 115.com 的任意请求 → Cookie 请求头复制即可。
$ echo 'UID=...; CID=...; SEID=...; ...' > 115_cookie.txt

# 2. 安装依赖并启动
$ uv sync
$ uv run python -m app
# → http://127.0.0.1:8000
```

首次启动会自动拉一次种子数据；115 任务需要点页面上的「获取 115 任务」。cookie 过期后直接改 `115_cookie.txt`，不用重启。

## 页面说明

| 区域 | 功能 |
|---|---|
| 页头 | **115 离线配额**（每次同步 115 后刷新）；**账号**（头像、昵称、uid）与**网盘空间**用量条 |
| 同步种子数据 | 重新拉取 saveanna 数据，整体替换种子表 |
| 获取 115 任务 | **按状态拉取**：`stat=12`（下载中 / 等待中）和 `stat=9`（失败 / 违规）列表不长，全部拉完；`stat=11`（成功）列表很长（大半是个人任务），拉到某一页没有 SaveAnna 任务为止。这样每次都能拿到进行中 / 失败任务的全量最新状态，且不依赖列表顺序。库里的进行中任务和刚提交 / 重试的任务是"必须找到"的目标，没在新状态里找到之前会继续往后翻。勾选「全量同步」则不分状态重新拉取全部并清理 115 上已不存在的任务（只生效一次）。「每页条数」默认 500，「最大页数」默认 3（每个列表的上限）；**自动模式**默认开启：上限改为 50 页。以上设置都保存在浏览器 localStorage |
| 保存目录 | 新提交 / 重试的任务都提交到这个目录。若设置了环境变量 `SAVEANNA_WP_PATH_ID` 则固定使用它；否则点「选择目录」从 115 目录树中浏览选择（结果保存在 localStorage） |
| 统计条 | 死种 / 濒危 / 未保存 / 各 115 状态的数量，点 115 状态可快速筛选 |
| 筛选 | 健康度、来源、115 状态、只看未保存、搜索（名称 / 哈希）、排序；**领域**为彩色多选 chips |
| 选择 | 勾选单行、全选本页、「全选筛选结果」；可复制磁力、导出选中 |
| 提交选中到 115 | 未提交的 → 直接添加；**失败的**、**不完整的**（115 标记已完成但进度不足 100%）→ 先删除任务再重新添加；其它状态跳过。确认框会列出分类明细和配额提醒，提交过程逐批显示进度 |
| **认领用磁力** | 用于 SaveAnna「批量认领」：只取 115 **已 100% 下载完成**的种子，生成每行一条的精简磁力 `magnet:?xt=urn:btih:<哈希>`，按站点上限每批 2000 个分批复制，也可下载 `.txt`。范围可选「符合当前筛选」或「已选中」。站点会自动跳过本账号已认领和重复的种子；认领后点「同步种子数据」刷新保存状态 |
| **创建分享** | 先预演（只读）：列出保存目录里**可分享**的种子——info_hash 在种子库、115 已完成且 100%、下载结果在保存目录里、当前没有有效分享——以及被排除的条目（下载中 / 不完整 / 非 SaveAnna 下载 / 不在任务列表 / 已分享）。确认后按**添加时间先后**每批（默认 100 个，可改 1–100）创建一个分享：`share/send` → `updateshare`（长期 + 提取码）→ 回读实际状态入库。整批被 115 拒绝时自动对半拆分重试（文件数超限会被拆小，个别有问题的种子只跳过它自己），登录失效或失败次数过多则中止，已建成的保留。提取码留空则沿用 115 自动生成的 |
| **分享链接** | 本工具创建的全部分享：链接（点击复制「链接?password=提取码」）、提取码、状态、种子数、大小、时间，可展开看种子。「刷新状态」用 115 的分享列表更新处理中 / 正常 / 违规 / 已取消 / 已过期，不会碰你在 115 网页上手动创建的其它分享 |
| **复制提交内容** | SaveAnna「批量上传」要求说明分享里包含哪些种子：每个有效分享生成一段文本——链接、提取码、`info_hash  种子文件夹名` 清单（文件夹名是 115 上的实际名字）。可单个分享「复制清单」、「复制提交内容」（全部）或下载 `.txt`。本工具只创建分享链接，不移动、不重命名任何文件夹和文件 |
| 导出 JSON | 导出当前筛选条件的全部结果（不只当前页），含种子信息、115 任务、带 tracker 的完整磁力和分享信息 |

列表里的「分享」列显示每个种子的分享状态：未分享、链接徽标（新建后 115 会先审核，显示「审核中」）、或 **已失效**（所在分享被取消 / 违规 / 过期，下次「创建分享」时会自动重新分享）。可按分享状态筛选，统计条上也有「已分享」数。

## 关于「濒危」的对应关系

saveanna 站点定义：**死种 = 0 做种，濒危 = 1–2 做种**。`data.json` 里 1–2 做种的字段值是 `danger="critical"`，而 `danger="endangered"` 是 3–5 做种，站点并不展示。本工具默认关注 `dead + critical`，可在 `app/config.py` 的 `FOCUS_DANGER` 调整。

## 115 接口说明

| 操作 | 接口 | 备注 |
|---|---|---|
| 任务列表 | `POST clouddownload.115.com/web/?ac=task_lists` | 无需 sign |
| 获取 sign | `GET 115.com/?ct=clouddownload&ac=space` | 写接口需要的 `sign` / `time` 由服务端下发，不需要本地计算 |
| 删除任务 | `POST clouddownload.115.com/web/?ac=task_del` | `flag=0` 只删任务，不删已下载文件 |
| 添加任务 | `POST clouddownload.115.com/web/?ac=add_task_urls` | 一次最多 115 条 |
| 目录列表 | `GET webapi.115.com/files?nf=1&stdir=1...` | 只列文件夹，返回面包屑 |
| 创建分享 | `POST webapi.115.com/share/send` | `user_id` 取 UID cookie 前缀，`file_ids` 逗号分隔；同一批须在同一目录 |
| 修改分享 | `POST webapi.115.com/share/updateshare` | `share_duration=-1` 长期，`receive_code` 自定义提取码 |
| 分享信息 / 列表 | `GET webapi.115.com/share/shareinfo`、`/share/slist` | 回读单个分享的实际状态；`slist` 用于刷新状态 |

## 配置（环境变量）

| 变量 | 默认 | 说明 |
|---|---|---|
| `SAVEANNA_COOKIE_FILE` | `./115_cookie.txt` | cookie 文件路径 |
| `SAVEANNA_DATA_DIR` | `./data` | SQLite 数据库目录 |
| `SAVEANNA_DATA_URL` | `https://101.saveanna.ru/save-progress/data.json` | 种子进度数据地址 |
| `SAVEANNA_WP_PATH_ID` | 空 | 固定保存目录 id；设置后页面不可更改 |
| `SAVEANNA_SHARE_CODE` | 空 | 分享提取码的默认值（4 位字母或数字）；留空则沿用 115 自动生成的 |
| `SAVEANNA_HOST` / `SAVEANNA_PORT` | `127.0.0.1` / `8000` | 监听地址 |

## API

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/sync/saveanna` | 同步种子数据 |
| POST | `/api/sync/115?page_size=&max_pages=&auto=` | 拉取 115 任务 |
| GET | `/api/meta` | 领域 / 来源 / 上次同步 / 配额等 |
| GET | `/api/stats` | 统计 |
| GET | `/api/account` | 115 账号昵称 / uid / 头像与网盘空间（5 分钟缓存，`refresh=true` 强制刷新） |
| GET | `/api/torrents` | 列表（`danger` `domain` `source` `status` `share` `unsaved` `q` `sort` `page` `page_size`）；`share` = `unshared` / `shared` / `invalid` |
| GET | `/api/torrents/ids` | 同筛选条件下的全部 btih |
| GET / POST | `/api/export` | 导出筛选结果 / 选中项 |
| POST | `/api/submit/preview` | 预览提交分类 |
| POST | `/api/submit` | 提交，NDJSON 事件流 |
| POST | `/api/share/preview` | 分享预演（只读）：`{wp_path_id, per_share}` |
| POST | `/api/share` | 创建分享，NDJSON 事件流：`{wp_path_id, receive_code, per_share}` |
| GET | `/api/shares` | 本工具创建的分享列表 |
| POST | `/api/shares/refresh` | 从 115 刷新分享状态 |
| GET | `/api/shares/{share_code}/torrents` | 某个分享里的种子 |
| GET | `/api/shares/text`、`/api/shares/{share_code}/text` | 提交文本（链接 + 提取码 + 种子清单），`?download=true` 作为附件下载 |
| GET | `/api/folders?cid=&offset=&limit=` | 目录浏览 |
| GET | `/api/logs` | 提交日志 |

## 测试

```bash
$ uv run pytest
```

## 注意

- cookie 文件与 `data/` 目录已在 `.gitignore` 中，请勿提交。
- 本工具只调用 115 网页版接口，请遵守 115 的使用条款，批量提交请自行控制节奏。
