# VOSR2-Flash 审查与恢复报告

## 审查基线与结论摘要

**结论：未确认 P0；崩溃恢复的关键 P1 与已识别的 P2 恢复问题已按方案 A 修复并通过假引擎回归，但真实 GPU、浏览器与桌面安装仍未验证。** 当前主要剩余风险是非回环暴露的认证门禁、协作式取消的关闭边界、上传/限流的纵深防御，以及极端数据库写入失败下的 task/record 状态不一致（证据：`config.yaml:96-110`、`app/integrated_app/task_queue.py:54-70`、`app/integrated_app/routes/restore/upload.py:364-396`、`app/integrated_app/middleware/rate_limit.py:40-44`、`app/integrated_app/routes/restore/upload.py:196-220`）。

| 基线项 | 结果 | 证据 |
|---|---|---|
| 审查基线 | `main` HEAD = `04e88de59614e670dc9d1720176f9f20440529cf`；137 commits | `.git/refs/heads/main:1`；提交元数据 `git rev-list --count HEAD` |
| 远端关系 | `main` 比 `origin/main` 超前 2 commits | `.git/refs/heads/main:1`、`.git/refs/remotes/origin/main:1`；`git rev-list --left-right --count origin/main...HEAD` = `0 2` |
| 工作树 | 审查前无已跟踪改动；唯一既有未跟踪文件为 `desktop/package-lock.json`，予以保留 | `git status --short`；该锁文件根名见 `desktop/package-lock.json:2` |
| 文档统计 | 本报告入库后：tracked Markdown 26、现行 21、`docs/` 14 | `docs/INDEX.md:70-74`；目录计数由 `git ls-files '*.md'` 与本报告路径核算 |
| 严重度口径 | P0：未确认；P1/P2 分列已修与开放，不以测试通过替代未验证边界 | 已修实现与测试：`app/integrated_app/orphan_recovery.py:108-227`、`tests/test_recovery_failures.py:122-946`、`tests/test_orphan_recovery.py:74-371`；开放项：第三节 |

本报告只覆盖静态审查、假引擎/临时目录测试和已记录的探针结果；不把真实推理、UI 或安装验收表述为已完成。

## 一、代码审查

### 1.1 已修问题

| ID / 严重度 | 状态 | 位置与证据 | 原因 | 修法 / 建议 |
|---|---|---|---|---|
| R-01 / P1 | 已修 | `app/integrated_app/orphan_recovery.py:125-160`、`:183-213`；`tests/test_recovery_failures.py:442-474` | 进程退出后内存执行现场消失，`processing` 若只标失败会丢失可重做任务 | 扫描 `pending/processing`：输入丢失则失败；完整 PNG 直接补完成；其余清空旧终态字段，按**原 task_id** 任务级重放。保留“非瓦片级续跑”的明确边界（`app/integrated_app/orphan_recovery.py:4-15`） |
| R-02 / P1 | 已修 | `app/integrated_app/routes/restore/upload.py:91-100`；`app/integrated_app/orphan_recovery.py:159-176`；`tests/test_recovery_failures.py:477-539` | 仅按文件存在判断会把半文件当成果 | 用 Pillow `verify()` 校验完整 PNG；最终文件完整才恢复 `completed`，`.part` 不算完成（`docs/恢复与排障.md:94-100`） |
| R-03 / P1 | 已修 | `app/integrated_app/routes/restore/upload.py:80-88`；`tests/test_recovery_failures.py:702-746` | 直接写最终名，崩溃/写盘失败会留下可被误读的半文件 | 同目录写 `<最终名>.png.part`，显式 PNG 编码，成功后 `os.replace()`；异常清理临时文件。强杀残留的 `.part` 由启动对账忽略 |
| R-04 / P1 | 已修 | 当前 `app/integrated_app/routes/restore/upload.py:71-77`；测试 `tests/test_recovery_failures.py:122-136`；基线 `04e88de:app/integrated_app/routes/restore/upload.py:173` | 基线输出名只取 `task_id[:8]`；同名输入下 10,000 个任务的生日碰撞概率约 `1-exp(-10000×9999/(2×2^32))≈1.16%` | 输出名使用完整 16 位 task_id，正常上传与恢复共用同一路径函数，避免覆盖与错认成果 |
| R-05 / P1 | 已修 | `app/integrated_app/task_queue.py:75-114`、`:154-160`；`tests/test_recovery_failures.py:542-594` | 队列只按 FIFO 存放，重复提交同一 ID 会重复推理 | 在首次 `await` 前预留 task_id；排队/运行/等待空位期间重复提交返回 `False`，终态后释放。HTTP 重试仍缺幂等键，见 S-04 |
| R-06 / P1 | 已修 | `app/integrated_app/task_queue.py:94-108`、`:149-152`；`app/integrated_app/orphan_recovery.py:188-208`；`tests/test_recovery_failures.py:650-699` | 启动时大量遗留任务可能把 lifespan 同步卡在满队列 | 恢复使用 `wait_for_space=True`；普通上传仍保持队列满立即 503（`app/integrated_app/task_queue.py:94-98`） |
| R-07 / P1 | 已修 | `app/integrated_app/app_server.py:142-174`、`:198-212`；`tests/test_recovery_failures.py:884-929` | 恢复若在 lifespan 内同步执行，会拖延服务就绪 | 先启动 worker，再创建独立 `orphan-recovery` 后台任务；关闭时先取消并等待恢复协程，再停止队列与数据库 |
| R-08 / P1 | 已修 | `app/integrated_app/routes/restore/upload.py:160-222`、`:283-333`；`tests/test_recovery_failures.py:139-268` | 输出已原子发布后，DB 终态写入失败可能把完整成果删除或误标失败 | 优先补记 `completed`；补记失败保持 `processing` 供重启对账。若任务已写 completed、仅历史补记失败，则尝试回退 `processing`，并记录回退失败风险（`app/integrated_app/routes/restore/upload.py:196-220`） |
| R-09 / P1 | 已修 | `app/integrated_app/routes/restore/upload.py:329-361`；`app/integrated_app/model_manager.py:189-195`；`tests/test_recovery_failures.py:749-779` | CUDA/OOM 后上下文可能被污染，残留输出也会污染后续判断 | 未发布输出先清理；检测到 CUDA/out-of-memory 时卸载引擎，后续任务重新懒加载；失败终态写入任务与历史。此为假引擎注入验证，非 CUDA 实机验证 |
| R-10 / P1 | 已修 | `app/integrated_app/routes/restore/upload.py:160-222`、`:283-333`；`app/integrated_app/task_queue.py:194-202`；`tests/test_recovery_failures.py:139-268`、`:271-439` | published 后取消、超时或 DB 写入收到 `CancelledError`，旧分支可能删除 PNG 或写 `failed`/`cancelled` | 统一调用 `_complete_published_restore()` 补记 `completed`；task 写入重试一次，补记失败保持或回退 `processing`。覆盖 shield 等待、`cancel_event`、completed 写入取消与超时路径，PNG 不删除、不写失败终态 |
| R-11 / P2 | 已修 | `app/integrated_app/orphan_recovery.py:159-181`；`app/integrated_app/routes/restore/upload.py:71-77`；`tests/test_orphan_recovery.py:162-235` | 旧版 8 位输出名与数据库历史 `output_path` 可能被新规则漏识别 | 依次检查数据库 `output_path`、完整 16 位路径和旧 8 位路径；旧完整输出直接 `completed`，损坏旧输出保留原文件并按完整 ID 路径重放 |
| R-12 / P2 | 已修 | `app/integrated_app/orphan_recovery.py:144-149`、`:214-221`；`tests/test_orphan_recovery.py:238-290`、`:344-371` | `params_json` 非对象或解析失败会回退默认参数；单条恢复异常可能中断整批 | 非法参数直接标记该任务 `failed`；逐条捕获恢复异常并尽量写失败状态后继续，单条失败不再阻断同批其他任务 |

### 1.2 审查判断

- 恢复机制已从“中断即失败”变为“任务级重放 + 原子成果对账”，且正常上传、启动恢复与输出完整性检查共用规则（`app/integrated_app/orphan_recovery.py:159-181`、`app/integrated_app/routes/restore/upload.py:71-100`）。
- 单 worker 串行仍是控制 GPU 并发的核心约束；队列没有引入第二个推理执行器（`app/integrated_app/task_queue.py:179-211`）。
- 完整任务重放会重复消耗已经执行过的算力，不能称为精确续跑；引擎当前没有瓦片/阶段 latent checkpoint（`app/integrated_app/orphan_recovery.py:11-12`、`docs/恢复与排障.md:165-169`）。

## 二、功能开发

### 2.1 恢复方案比较与选择

| 方案 | 能力 | 代价 / 风险 | 影响与结论 |
|---|---|---|---|
| **A：任务级重放 + 原子输出 + 队列幂等** | 中断后从原输入重跑整项任务；完整最终 PNG 直接恢复完成；同 ID 不重复入队 | 已完成的瓦片/阶段不能复用；重跑消耗时间与算力；旧 8 位完整输出可识别，损坏旧输出保留并重放（`docs/恢复与排障.md:100-102`、`app/integrated_app/orphan_recovery.py:159-181`） | **已选**。改动集中在恢复、输出与队列，兼容现有任务模型，影响最小、可回退（`app/integrated_app/orphan_recovery.py:108-227`、`app/integrated_app/task_queue.py:75-114`） |
| B：瓦片/阶段 latent checkpoint | 保存编码结果、latent、采样状态与阶段元数据，可近似精确续跑 | 必须改引擎、存储格式和版本兼容；需处理瓦片拼接、随机种子、模型/参数指纹、磁盘占用与损坏恢复 | 影响大；当前未实现，不能以任务级重放冒充该能力（`app/integrated_app/orphan_recovery.py:11-12`） |
| C：外部持久队列 + worker lease | 队列与执行解耦，租约、心跳、重投与多 worker 调度更稳健 | 新增服务/依赖、部署运维、数据库迁移与租约失效语义；与当前单 GPU 串行模型冲突更多 | 影响最大；当前未引入外部队列，执行现场仍随进程消失（`app/integrated_app/orphan_recovery.py:4-15`、`app/integrated_app/task_queue.py:30-42`） |

### 2.2 已交付功能闭环

1. **上传与入库**：校验扩展名、读 16 字节魔数、按 basename 落盘并累计限长，然后创建 history/tasks 并入队（`app/integrated_app/routes/restore/upload.py:364-434`）。
2. **串行执行**：单 worker 获取任务，在线程池运行同步推理；取消通过事件协作（`app/integrated_app/task_queue.py:179-211`、`app/integrated_app/routes/restore/upload.py:112-144`、`:283-327`）。
3. **原子成果**：完整 PNG 原子替换最终路径后才标记 `published`（`app/integrated_app/routes/restore/upload.py:80-88`、`:261-279`）。
4. **终态与恢复**：成功补记 completed；失败清理并卸载 OOM 引擎；启动时按原 ID 重放或直接恢复完成（`app/integrated_app/routes/restore/upload.py:160-222`、`:283-361`、`app/integrated_app/orphan_recovery.py:108-227`）。
5. **结果读取**：媒体路径经 PathGuard 白名单与真实文件检查，越界返回 403（`app/integrated_app/routes/restore/media.py:64-81`）。

## 三、安全审计

### 3.1 开放风险

| ID / 严重度 | 状态 | 风险与证据 | 加固建议 | 影响面 |
|---|---|---|---|---|
| S-01 / P1 | 开放 | 非回环 host 无强制 Auth/CSRF 门禁：中间件仅按配置开关挂载（`app/integrated_app/app_server.py:302-318`），默认均为关（`config.yaml:96-110`）；端口探测硬编码 `127.0.0.1`（`app/integrated_app/app_server.py:326-337`） | 启动时若 host 非回环，强制 Auth + CSRF 或拒绝启动；端口探测改用实际 host，并补充非回环负控测试 | 局域网/公网/容器暴露时，未授权调用推理、上传、关闭与媒体接口 |
| S-02 / P1 | 开放 | 协作式取消不是硬超时：`request_cancel()` 只置事件（`app/integrated_app/task_queue.py:116-127`）；`stop()` 会等待当前 worker（`app/integrated_app/task_queue.py:66-71`），线程不退出即可无限等待 | 增加可硬截止的关闭/超时策略；明确卡死任务的隔离、进程退出与恢复语义，避免把“已取消”误当“线程已停” | 卡死推理导致队列阻塞、应用无法关闭、重启发布受影响 |
| S-03 / P1 | 开放 | `verify-relaunch.yml` 下载步骤只取 `.exe`（`.github/workflows/verify-relaunch.yml:38-50`），校验步骤却要求 `.exe.sha256`（`.github/workflows/verify-relaunch.yml:52-64`） | 下载 pattern 同时包含安装包与 `.exe.sha256`，或从 Release API 明确获取校验文件；增加缺文件时的清晰失败用例 | 自更新/自动重启验收 workflow 无法完成 SHA256 校验 |
| S-04 / P1 | 开放 | HTTP 上传重试无 `Idempotency-Key`：每次进入路由都生成新 task_id（`app/integrated_app/routes/restore/upload.py:374-410`），队列幂等只对同 ID 生效（`app/integrated_app/task_queue.py:83-88`） | 接受客户端幂等键，校验同键同内容并返回原 task_id；冲突内容返回 409；为网络重试加集成测试 | 上传成功后响应丢失再重试，会创建重复历史、上传与推理任务 |
| S-05 / P2 | 开放 | multipart 大小限制在 `UploadFile` 解析后、落盘读取循环中才执行（`app/integrated_app/routes/restore/upload.py:364-396`）；落盘前只查魔数，未做完整解码（`app/integrated_app/routes/restore/upload.py:374-380`） | 在 ASGI/代理层限制请求体与流式字节数；落盘后做受限完整解码/像素上限检查，异常样本隔离 | 超大请求可能先消耗解析内存；损坏/解压炸弹图片可进入队列后才失败 |
| S-06 / P2 | 开放 | RateLimit 无条件信任 `X-Forwarded-For` 首值（`app/integrated_app/middleware/rate_limit.py:40-44`） | 仅对显式可信代理使用转发头，否则采用 socket 对端；规范化 IP 并限制桶数量 | 直连或错误代理配置下可伪造 IP 绕过限流或制造桶膨胀 |
| S-07 / P2 | 开放 | 进度回调用 `run_coroutine_threadsafe()` 但不等待结果（`app/integrated_app/routes/restore/upload.py:121-142`），异常被吞掉 | 使用有界有序提交、序号/阶段过滤与终态屏障；关闭时 drain 或取消未执行回调，记录写入失败 | 进度可能乱序、终态后被旧进度覆盖、丢进度且无告警 |
| S-09 / P2 | 开放 | Python lock 只有精确版本、无哈希（`requirements-lock.txt:8-66`） | 生成带 `--generate-hashes` 的锁文件并在安装侧启用哈希校验；保持直接依赖规格与 lock 同步 | 传输或索引被篡改时缺少端到端完整性校验 |
| S-10 / P2 | 开放 | npm lock 根包名为旧品牌 `vosr2lite-desktop`（`desktop/package-lock.json:2`、`:8`），而 package.json 为 `vosr2flash-desktop`（`desktop/package.json:2`）；该 lock 尚未跟踪 | 在获批的依赖维护窗口校正根名并纳入版本控制；保留当前未跟踪文件，不由文档任务修改 | 工具链品牌元数据不一致；新 clone 缺少已解析的 npm 锁入口 |
| S-11 / P2 | 开放 | `AGENTS.md` workflow 清单写“共 8 条”（`AGENTS.md:73-81`），实际为 10 条；新增的 installer 与 verify-relaunch 未列入（`.github/workflows/desktop-installer.yml:1`、`.github/workflows/verify-relaunch.yml:1`） | 更新 workflow 清单与数量，并增加目录计数守卫 | 维护者遗漏安装包产线和自动重启验收入口 |
| S-12 / P2 | 开放 | task 已写 `completed` 后，若 record `completed` 写入失败且随后 task 回退 `processing` 也失败，会留下 task/record 状态不一致；启动扫描只处理 `pending/processing`，不会再对账该 task。PNG 仍保留，且有明确错误日志（`app/integrated_app/routes/restore/upload.py:196-220`、`app/integrated_app/orphan_recovery.py:125-127`） | 将 task/record 终态写入设计为可原子协调的事务或持久化补偿队列；回退失败时写入可被启动扫描识别的异常标记，并增加 task/record 一致性巡检 | 极端数据库故障下界面与历史状态可能长期不一致，完整成果无法自动恢复为双方 completed |

### 3.2 安全正向证据

| 控制 | 证据 | 结论 |
|---|---|---|
| 默认回环绑定 | `config.yaml:1-8` | 默认仅监听 `127.0.0.1:7871`，CORS 也默认限定本机 origin；但非回环门禁缺口仍为开放 P1 |
| 上传扩展名与魔数 | `app/integrated_app/security/magic_check.py:9-45`、`app/integrated_app/routes/restore/upload.py:374-380` | 扩展名与文件头双重检查；WebP 还校验 `WEBP` 标识。完整解码限制尚未实现 |
| 上传累计大小与 basename | `app/integrated_app/routes/restore/upload.py:382-396` | 落盘累计超过 50 MB（默认）即删除并返回 413；文件名经 `os.path.basename()`，配置见 `config.yaml:90` |
| 媒体路径白名单 | `app/integrated_app/security/path_guard.py:11-30`、`app/integrated_app/routes/restore/media.py:73-81` | 解析路径并限制在允许根目录内，越界返回 403；允许目录见 `config.yaml:91-95` |
| Auth / CSRF 中间件 | `app/integrated_app/middleware/basic_auth.py:129-199`、`app/integrated_app/middleware/csrf.py:40-129` | 实现存在，Auth 含常量时间比较与失败封禁，CSRF 为签名双提交；默认关闭（`config.yaml:96-110`） |
| 前端 CSRF 对接 | `app/integrated_app/static/js/app.js:21-27` | 启用后前端读取 cookie 并回传 `X-CSRF-Token`，无需改前端协议 |
| 中间件回归 | `tests/test_security_middleware.py:64-79`、`:86-131`、`:207-263` | 覆盖默认关闭、401/403、可信 token、伪造 token 与安全方法等路径 |

### 3.3 依赖结论

| 检查 | 结论 | 证据 / 边界 |
|---|---|---|
| Python 直接依赖 | `requirements.txt` 的 20 个直接依赖均被 `requirements-lock.txt` 满足，`pyproject.toml` 依赖规格一致 | 直接依赖：`requirements.txt:15-36`；对应规格：`pyproject.toml:9-31`；锁文件：`requirements-lock.txt:8-66` |
| Python 环境 | `pip check` 通过 | 审查轮实跑结果；未升级依赖 |
| Rust | `cargo metadata --locked --offline --no-deps` 通过 | 审查轮实跑结果；不等于完成 Cargo 构建或桌面安装 |
| npm | `npm ls --package-lock-only` 通过；`@tauri-apps/cli` 锁到 2.12.6，符合 package.json `^2.12.0` | `desktop/package-lock.json:14-17`、`desktop/package.json:11-13`；根名不一致仍为 S-10 |
| CVE | 未做联网 CVE 扫描 | 不能由 `pip check`、metadata 或 `npm ls` 推导“无已知漏洞”；本轮未下载、未升级依赖 |

## 四、结构梳理与文档

### 4.1 app / data 职责树

```text
VOSR2-Flash/
├── app/integrated_app/
│   ├── app_server.py             # FastAPI 装配、lifespan、后台恢复、端口顺延
│   ├── task_queue.py             # 单 worker 有界队列、取消、幂等、空位等待
│   ├── orphan_recovery.py        # pending/processing 对账与原 ID 任务级重放
│   ├── history_db.py             # SQLite history/tasks，WAL 与参数化更新
│   ├── model_manager.py          # 权重完整性检查、引擎懒加载与卸载
│   ├── engines/                  # 推理引擎；真实推理需要 CUDA 与权重
│   ├── routes/restore/           # 上传、PNG 原子保存、进度、结果与媒体
│   ├── middleware/               # Auth、CSRF、限流、请求 ID、安全头、错误处理
│   ├── security/                 # 魔数、PathGuard、服务端密钥
│   └── static/、templates/、locales/  # HTMX 前端、Jinja2 模板与三语言文案
├── data/                         # 本机运行数据，不入库
│   ├── history.db                # 任务与历史数据库
│   ├── history.db-wal/-shm       # SQLite WAL 边车文件，运行中勿删
│   ├── uploads/                  # 以 task_id 为前缀的上传输入
│   ├── cache/                    # 缩略图、预览与导出缓存
│   ├── checkpoints/              # 允许的检查点目录之一
│   └── .vosr2_secret             # 本地 CSRF 签名密钥，勿外传
├── outputs/                      # 最终 PNG 与原子保存临时 .part
├── model/                        # 模型权重与配套文件，不入库
├── logs/app.log                  # 默认轮转应用日志
├── desktop/                      # Tauri v2 桌面壳
├── tests/                        # pytest 单测、失败注入与浏览器 E2E
└── docs/                         # 入库文档
```

职责依据：应用入口与生命周期 `app/integrated_app/app_server.py:161-213`；队列 `app/integrated_app/task_queue.py:30-42`；数据库表与 WAL `app/integrated_app/history_db.py:69-110`；默认数据路径 `config.yaml:73-75`、`:82-86`；目录说明 `docs/恢复与排障.md:5-30`。

### 4.2 关键入口

| 入口 | 职责 | 证据 |
|---|---|---|
| `start.bat` | Windows 启动，优先项目 venv，最终执行应用模块 | `start.bat:13-44`、`:62-66` |
| `scripts/start_portable.py` | 桌面/便携启动，支持 host/port，禁止自动打开浏览器 | `scripts/start_portable.py:49-82` |
| `app/integrated_app/app_server.py` | 装配 FastAPI、启动队列与后台恢复、关闭清理 | `app/integrated_app/app_server.py:161-213`、`:216-323` |
| `POST /api/restore/` | 上传、入库、提交队列并返回 task_id | `app/integrated_app/routes/restore/upload.py:364-434` |
| `orphan_recovery.recover_orphans()` | 启动对账、完整成果补完成、原 ID 重放 | `app/integrated_app/orphan_recovery.py:108-227` |

### 4.3 运行、测试与构建命令

以下均在仓库根目录执行；桌面相关命令在对应子目录执行。**构建命令未实际运行，构建产物与安装结果未验证。**

```bat
:: 运行（需已安装依赖；真实推理另需 CUDA 与权重）
start.bat
.venv\Scripts\python.exe -m app.integrated_app.app_server

:: 恢复 / API / 安全聚焦测试（假引擎与临时目录，不加载 GPU）
.venv\Scripts\python.exe -m pytest tests/test_recovery_failures.py tests/test_orphan_recovery.py tests/test_api_extended.py tests/test_security_middleware.py -q

:: 静态检查
.venv\Scripts\python.exe -m ruff check .
.venv\Scripts\python.exe -m black --check app scripts tests
.venv\Scripts\python.exe -m mypy
.venv\Scripts\python.exe scripts/ci_import_smoke.py
.venv\Scripts\python.exe -m pip check
```

```powershell
# Rust 元数据（在 desktop/src-tauri 下；未执行构建）
cargo metadata --locked --offline --no-deps

# npm 锁一致性（在 desktop 下）
npm ls --package-lock-only

# 桌面瘦包（未运行）
pwsh -File scripts/build_desktop_bundle.ps1 -Mode slim

# 单文件安装包（未运行；输入数据卷与壳 exe 需先准备）
pwsh -File scripts/installer/build_setup.ps1 `
  -DataVolume dist/desktop-release/VOSR2Flash-Data.7z.001 `
  -ShellExe scripts/installer/VOSR2Flash.exe
```

安装包构建口径见 `docs/安装包构建与溯源.md:19-34`，数据卷路径见 `:21-25`；恢复测试不需要下载模型或构建发布包（`docs/恢复与排障.md:47-49`）。

## 验证结果与未验证边界

### 5.1 审查轮真实结果

| 验证命令 / 项目 | 真实结果 | 说明与证据 |
|---|---|---|
| 聚焦 recovery / API / security | **147 passed in 13.85s** | 测试定义见 `tests/test_recovery_failures.py:122-946`、`tests/test_orphan_recovery.py:74-371`、`tests/test_api_extended.py:113-665`、`tests/test_security_middleware.py:64-304` |
| 非 E2E 全套 pytest | **424 passed in 22.26s** | 不含浏览器 E2E；不能替代真实推理 |
| 全量 pytest 中的 9 个 E2E | **9 项 collect-only 成功，未运行** | 仅完成测试收集，不启动 E2E 服务或浏览器；定义见 `tests/e2e/test_restore_batch.py:82`、`:171`、`:259`、`tests/e2e/test_restore_journey.py:63`、`:134`、`:157`、`tests/e2e/test_restore_pixel_diff.py:81`、`tests/e2e/test_csrf_mode.py:75`、`:141` |
| 关闭代理后的真实 uvicorn 探针 | **`/restore` = HTTP 200** | 仅验证服务可应答，不验证真实模型或完整浏览器旅程 |
| `ruff check .` | 通过 | 审查轮实跑 |
| `black --check app scripts tests` | **91 files unchanged** | 审查轮实跑 |
| `mypy` | **65 source files 通过** | 范围为 `app`、`scripts`，排除 vendored `vosr/`（`pyproject.toml:83-92`） |
| `scripts/ci_import_smoke.py` | 通过 | 导入与端点冒烟，不启动真实推理 |
| `pip check` | 通过 | 依赖关系一致，不等于无 CVE |
| `cargo metadata --locked --offline --no-deps` | 通过 | 仅锁与元数据检查，未执行桌面构建 |
| `npm ls --package-lock-only` | 通过 | lock 依赖可满足；根名问题仍开放 |
| 文档收尾 `git -c core.whitespace=cr-at-eol diff --check` | **通过（无输出，退出码 0）** | 仅检查空白错误，不代表功能验收 |

### 5.2 明确未验证

| 边界 | 状态 | 原因 / 后续要求 |
|---|---|---|
| 真实 GPU 推理与输出质量 | **未验证** | 本轮不启动 GPU、不加载权重；发布前需在目标 NVIDIA CUDA 环境执行真实超分与质量评估 |
| CUDA OOM 实机恢复 | **未验证** | 当前仅假引擎注入 `RuntimeError("CUDA out of memory")`（`tests/test_recovery_failures.py:749-779`）；需实机验证显存释放与后续任务 |
| 浏览器 E2E | **未验证** | 9 项仅 collect-only 成功，未运行测试、未启动 E2E 服务或浏览器（`tests/e2e/test_restore_batch.py:82`、`:171`、`:259`、`tests/e2e/test_restore_journey.py:63`、`:134`、`:157`、`tests/e2e/test_restore_pixel_diff.py:81`、`tests/e2e/test_csrf_mode.py:75`、`:141`） |
| 桌面安装 / 覆盖安装 | **未验证** | 未执行安装包构建、安装、升级或自更新验收；安装包工具链问题见 S-03 |
| 依赖 CVE 与升级 | **未验证 / 未执行** | 未联网扫描、未下载、未升级依赖；不能把本地一致性检查当作漏洞审计 |
| UI / 截图验收 | **未验证** | 本报告不包含虚构截图、视觉走查或 UI 验收结论 |
