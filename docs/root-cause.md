# 根因与实现核对

> 本文保留技术事实与可复现的通用路径。占位符：`<DSH_HOME>`、`<DSH_INSTALL>`、`<WORKSPACE>`。

## 1. 故障表现

- 宿主进程为 DSH Desktop 的 `app.asar/lib/host.js`；致命错误为 `CALL_AND_RETRY_LAST Allocation failed - JavaScript heap out of memory`，退出码 134。
- 六次已确认事件中，宿主存活堆约 2.65–2.95GB 时无法再完成 old-space 分配；同一时刻 Windows 仍有约 14.6GB 可用物理内存、21.8GB 可用提交，排除系统内存耗尽。
- 甚至在没有生产任务、没有打开旧主会话的情况下，宿主曾在启动 21.6 秒后 OOM；新建干净会话也无法持久稳定，说明主要负担在**全局持久投影缓存**而非单个会话上下文。

## 2. 核对版本

| 组件 | 安装版（复现与验证） | 上游 master 核对（2026-12-23） |
|---|---|---|
| DSH Desktop NEXT | `2.0.29-next` | `2.0.30-next` |
| `@deepseek-ai/dsh` | `0.3.0-rc.3` | 同系列 rc.4（核对时上游 manifest） |
| Electron / Node | Electron `44.11.5` / Node `24.22.3` | 同类 Electron 内核约束 |
| 目标包 | `@deepseek-ai/dsh-session-projection-cache` `0.3.0-rc.3` | master 同包 README / Config 仍无淘汰字段 |

核对安装源码（都在 `<DSH_INSTALL>/resources/app.asar` 内）：

- `node_modules/@deepseek-ai/dsh-session-projection-cache`：每会话一个记录，写入节流只有 `writeEveryEvents`、`writeIntervalMs`；记录中包含完整投影行（`systemSections`、`subagentCatalog` 等）。
- `node_modules/@deepseek-ai/dsh-storage-domain`：`storageDomain.open()` 打开域时一次性载入所有记录；`dsh-storage-json` 的 per-record 后端把每个会话保存成 `storages/session_projcache/sessions/<id>.json`。
- `node_modules/@deepseek-ai/dsh-session-persistence-jsonl`：原始会话日志（`sessions/.../session.v4.jsonl.zstd`）才是权威；投影缓存只是可从日志重折叠的派生检查点，记录可能陈旧但不会领先于日志。**缓存可丢弃/归档，日志不可丢。**

官方 README 的关键句（安装版与上游一致）：

> 无淘汰或保留接口——记录按会话持续累积；清理已存储检查点属于带外维护，与会话持久化采用相同策略。

> 缓存侧不做冷重折叠——缓存只服务并刷新自己的记录，从不读取会话日志；需要保证冷快照的消费方自行从日志重新折叠。

## 3. 实测数据

### 3.1 磁盘规模（故障前）

- 缓存目录：`<DSH_HOME>/storages/session_projcache/sessions`
- **4,961 条 JSON，合计 1,342,155,295 字节（约 1.342GB）**
- **2,506 条 >400KB**，总计 1,211,422,468 字节；最大单条 993,870 字节
- 逐条拆解一个长会话投影记录：
  - `systemSections` 共 32 段，466,467 字符；其中 `tools:sdk` 一段 396,548 字符
  - `subagentCatalog` 行 445,865 字节 JSON
  - 其他大行（`messageFeedback`、`titleInput`、`inbox` 等）进一步放大解析后内存对象数量
- 原始 `sessions` 目录约 4,997 个文件 / 3.337GB；其中会话日志是必须保留的权威数据，而 1.34GB 的 `session_projcache` 是可以归档重建的派生数据。

### 3.2 宿主堆上限实验（Windows Electron 内置 Node）

被测可执行文件：`<DSH_INSTALL>/DSH NEXT.exe`，`ELECTRON_RUN_AS_NODE=1`，Node `24.22.3`，V8 `15.2.124.45-electron.0`。

| 传入方式 | 参数 | `v8.getHeapStatistics().heap_size_limit` |
|---|---|---:|
| 默认 | 无 | **4,192MB** |
| 直接参数 | `--max-old-space-size=1024` | 1,120MB |
| 直接参数 | `--max-old-space-size=2048` | 2,144MB |
| 直接参数 | `--max-old-space-size=3072` | 3,168MB |
| 直接参数 | `--max-old-space-size=6144` | **4,192MB（钳制）** |
| 直接参数 | `--max-old-space-size=8192` | **4,192MB（钳制）** |
| 环境变量 | `NODE_OPTIONS=--max-old-space-size=6144/8192` | **4,192MB（钳制）** |
| 直接参数 | `--js-flags=--max-old-space-size=6144` | 报 bad option（此 Electron Node 构建不接受） |

补充证据：

- PTC 工具子进程（`dsh-ptc-runtime-node/process.js`）明确带 `--max-old-space-size=512`（独立子进程）；它是工具运行时，不是 OOM 的 `host.js`，两者在调优时需区分。
- 系统普通 Node 24.23（非 Electron）可以接受 `--max-old-space-size=6144` 并得到约 6,336MB；但 Desktop 的 `host.js` 是 Electron 以 Node 模式启动的内嵌 V8，在本机不能通过该开关突破 4,192MB。**因此“把 Desktop host 堆调到6/8GB”不是本环境可行的根治方案。**

### 3.3 内存占用链条

- 4,961 条记录在磁盘上约 1.34GB JSON；解析后每个大字符串/对象/Map 行以 UTF-16 和 JS 对象形式驻留，线性放大到约 2.5–3GB 宿主存活堆。
- 宿主启动瞬间加载完全部记录，几乎没有给正常会话/工具结果/新子 Agent 留下余量；每个新子 Agent 结束又留下约 480KB 的记录，最终在启动后几十秒或生产中途 OOM。
- OOM 前故障报告只有原生栈，没有 JS 调用栈或 `.heapsnapshot`，因此无法从现有证据进一步精确到“最后一次 256MB 分配是哪一个对象”；但源码路径、上游文档、磁盘数据、启动时间线、干净新会话对照与操作系统排除项已相互印证。

## 4. 方案边界与取舍

- 不等待官方修复：当前包和上游 README 都明确无淘汰接口，清理是带外维护。
- 不修改 `app.asar` / Electron 二进制：避免重打包、升级冲突与不可控行为；保留原生安装完整性。
- 不把“更高堆上限”当根治：此平台不可突破 4,192MB，也不消除无界增长。
- 不重写业务生产控制面：保持 SQLite 队列、任务租约、确定性校验、独立盲解、审核/绑定、提示词版本等原有设计；仅将宿主执行模式改为**官方 headless 一次性进程**并新增外部缓存生命周期监督。
- 每轮分块结束后进程必须退出：常驻 Map 和 V8 堆随进程销毁；原始会话日志和业务数据库持久化在磁盘；下一轮新 Session 从最新持久状态继续，不依赖旧主 Agent 的记忆。

## 5. 集成注意事项（PTC 与 headless）

1. **Headless profile 默认只有全局 native 工具，不会自动暴露 `run_code`。** 若业务生产依赖 PTC（程序化调用工具/子 Agent），需要在隔离 profile 的用户 patch 中显式启用 PTC 根注册表，并关闭 native 根注册表，否则工具注册冲突：
   - `tool-registry-native` 禁用；
   - `tool-registry-ptc` 启用（按需配置 `maxSubCallsPerMinute` / `maxParallelSubCalls`）。
   - 如果还要还原 Desktop 的子代理默认模型路由，启用 `subagent-model-selection-settings` 并在 `tool-subagent` 上开 `modelSelection: true`；保留 `agent-default-model` 的主默认路由。
2. **PTC 子进程会清洗环境变量。** 实际测试中，在 `run_code` 内 `process.env` 可能看不到自定义 `DSH_HOME`、`USERPROFILE`、`PATH`、分块 ID 等。因此通过**项目内文件指针**让子进程定位隔离会话和当前 mainId；PTC 内环境变量不适合作为传递通道：
   - `runtime-home.json`：记录 `sessionsRoot`，供会话日志解析 helper 使用；
   - `active-chunk.json`：监督器在 headless 输出 `{"type":"session","sessionId":"…"}` 后立即原子写入 `{active:true,pending:false,chunkId,mainId}`；主驱动和内部 orchestrator 子命令都从这里解析当前 mainId，分块结束写 `active:false`。
   - 监督器同时设置 `DSH_HOME`、`USERPROFILE`/`HOME` 给 headless 根进程及其非 PTC 子命令；PTC 子进程则以文件指针为准。
3. **内部 orchestrator 子命令的 mainId 必须一致。** 驱动外层即使拿到了正确 `mid`，其 `advance/salvage` 等子命令也有自己的 `getMainId()`；要一起更新读取 `active-chunk.json`，否则子命令会回退到旧的 `current-session.json` 或缺失环境变量，导致“子会话明明已结束却报 `NO_SESSION`”。
4. **一个分块一个外部 mainId。** 监督器写 `active-chunk.json` 的时机必须早于模型调用工具（headless 的 `session` 事件在首轮模型响应前就会输出）；文件更新用临时文件 + `os.replace` 原子替换；驱动在读取 pending 指针时可等待至多 10–30 秒。
5. **会话日志路径不能只靠 `os.homedir()`。** 如果使用隔离用户目录/独立 `DSH_HOME`，日志解析 helper 必须接受显式 `--sessions-root`（由 `runtime-home.json` 指向），否则会读默认 home 下的旧日志，看不到 headless 新会话。
6. **捕获 sessionId，退出后做确定性摄取。** headless NDJSON stdout 的 `session` 事件含 `sessionId`；监督器保存它，并在进程退出后用同一 id 调用 `advance`（必要时 `salvage`）→ `rebuild` → `checkpoint`，再检查队列 `running=0`。缓存移动与重启安排在 headless 进程退出、子任务持久化之后。
7. **缓存是派生数据。** 使用官方 `host.js`/storage 语义：日志是 authority，缓存只是一份 fold shortcut；清理/移动缓存前先保留原始 `sessions` 日志，移动后用条数/字节核对归档，失败时可原样移回。首次打开历史列表时标题可能短暂显示“未命名”，加载会话后可按需重建缓存；这不等于原始会话丢失。
8. **长期守护进程与 GUI 主会话解耦。** 外部监督器/调度器启动守护进程（Windows 下可 `Win32_Process.Create` 的 WMI detached 进程或 Task Scheduler），并提供显式暂停门和失败熔断；报告/人工审阅期间保持暂停门为 `paused=true`。

## 6. 官方源码位置（便于交叉核对）

- `https://github.com/deepseek-ai/deepseek-harness`
  - `packages/session/session-projection-cache/`
  - `packages/storage/storage-domain/`、`packages/storage/storage-json/`
- `https://github.com/anywhere-labs/dsh-desktop`（Desktop NEXT 部署/进程入口；实际安装包可能略有版本差异）
