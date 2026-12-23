# Scripts — 参数与接入说明

这些脚本是**通用参考实现**。建议先在隔离 DSH home / 测试工作区执行 `--help` 与单轮 `--pause-on-exit` 验证。

## 1. `archive_projection_cache.py`

只操作派生的 `<DSH_HOME>/storages/session_projcache/sessions`；原始 `sessions`、profile 与数据库保持不动。

```powershell
# 默认 dry-run（也可以显式写 --dry-run）
python scripts\archive_projection_cache.py --dsh-home '<DSH_HOME>' --archive-root '<GUARD_HOME>\archive\projcache'

# 真正归档：先停止使用该 home 的 DSH 宿主/CLI；随后自动核对记录数与字节并写 *.manifest.json
python scripts\archive_projection_cache.py --dsh-home '<DSH_HOME>' --archive-root '<GUARD_HOME>\archive\projcache' --execute

# 回滚：把归档目录移回空的原 cache 路径（要求目标为空，且相关 DSH 已停止）
python scripts\archive_projection_cache.py --dsh-home '<DSH_HOME>' --archive-root '<GUARD_HOME>\archive\projcache' --restore '<ARCHIVE_DIR>' --execute
```

- 默认通过 `psutil` 检查是否有任何 DSH 进程；若在同一台机器有独立 Desktop UI 使用**另一个** home，且你已确认本 cache 所属的隔离 home 没有活跃宿主，可显式加 `--ignore-process-check` 仅针对该次调用跳过检查。
- 归档后脚本会创建空的 `sessions/` 目录；下一次 DSH 启动时 `storage-json` 会按需重建记录。
- 回滚后旧历史列表标题/缓存会恢复；归档 manifest 保留在 archive 同级目录。

## 2. `host_probe.cjs`

- 作用：通过 `NODE_OPTIONS=--require ".../host_probe.cjs" --expose-gc` 注入；仅当进程 argv 是 DSH CLI `dsh/lib/bin.js` 或 Desktop `resources/app.asar/lib/host.js` 时才写指标；PTC worker 等其他子进程不写。
- 环境变量：
  - `DSH_GUARD_METRICS_FILE`：JSONL 输出路径（必填才启用）；
  - `DSH_GUARD_SAMPLE_MS`：采样间隔，默认 3000ms；
  - `DSH_GUARD_GC_SAMPLES`：每 N 个采样强制 GC 后记录一次，默认 15（约45秒）。
- 字段：`type,pid,seq,t,rssMB,heapUsedMB,heapTotalMB,externalMB,arrayBuffersMB,heapSizeLimitMB,forcedGc`。

## 3. `dsh_headless_guard.py`

通用有界分块监督器（Python 3.10+；建议安装 `psutil` 以采集 OS 进程内存，缺失时仍可运行但进程指标为空）。

核心行为：

1. `state-dir/guard.lock` 独占锁；若 `pause-file` 存在且 `paused=true`，直接返回 exit 3，不启动任何 headless。
2. 每轮开始前把已有 `session_projcache/sessions` 移到 `archive-root`（若为空则跳过）。
3. 用 **官方 DSH CLI** 启动 one-shot headless：
   - `dsh --profile headless --json --permission-mode danger-full-access --approval-policy never <prompt>`；
   - 或指定 `--dsh-exe`（Electron/DSH exe）与 `--dsh-cli`（`.../node_modules/@deepseek-ai/dsh/lib/bin.js`），以 `ELECTRON_RUN_AS_NODE=1` 运行。
4. 读取 stdout NDJSON 的 `{"type":"session","sessionId":"..."}`，可选写入 `--chunk-pointer-file`（`{active,pending,chunkId,mainId}`）；可选写入 `--session-pointer-file`（`{sessionsRoot,dshHome}`）供业务 helper 解析隔离日志。
5. 监控：每 `--poll-sec` 采样 host 进程与递归子进程树 RSS/Private、系统可用物理内存、缓存条数/字节、V8 探针（若 probe 可用）；当 `heapUsed>=--heap-guard-mb` 或 `WorkingSet>=--ws-guard-mb` 时写 `runtime_resource_guard` 暂停门但不强杀当前在途子任务；超过 `--chunk-timeout-sec` 才杀自有进程树（Windows taskkill /T /F；POSIX psutil terminate）。
6. 进程退出后依次运行可重复的 `--post-command`（每个参数为 JSON 字符串数组，例如 `'["node","scripts/orchestrator.mjs","advance"]'`），环境额外提供 `DSH_GUARD_CHUNK_ID`、`DSH_CHUNK_SESSION_ID`、`DSH_HOME`。
7. 归档当轮缓存并核对；写 `log-dir/runs/<chunk>.json`、`samples.jsonl`、`*.stdout.jsonl`、`*.stderr.log`、`events.jsonl`、`state-dir/guard_state.json`。
8. 退出码：0=本轮/全部轮成功；1=有失败；3=暂停门阻止；连续失败达到 `--max-failures` 会写 `guard_failure_circuit_breaker` 暂停门并退出。
9. `--pause-on-exit`：跑完本次 cycles 后写 `chunk_run_complete_awaiting_review` 暂停门，避免误进入长期无人值守生产。

### 推荐接入步骤

- **Prompt 必须要求主 Agent 只做有界事情**：例如一轮只调用一次业务驱动，设置本轮的 `maxMs` / 子任务启动上限；之后只输出简短完成状态。主 Agent 在单次 headless 中只执行一个有界任务。
- `--post-command` 用你的**幂等、确定性**恢复命令：`advance`（摄取已完成子会话）→（如果存在已完结但错误标记 `NO_SESSION` 的任务，调用你的 `salvage` 接口补录，并在正确环境下设当前 chunk mainId）→ `rebuild` → `checkpoint`。任何改变任务状态的逻辑应在你自己的业务控制面里，guard 不直接写数据库。
- `--chunk-pointer-file` 和 `--session-pointer-file` 的格式是通用的；你需要在业务驱动和日志解析 helper 中读取它们。

### 关于 PTC 与文件会合（重要）

DSH 的 `dsh-headless` 默认没有 PTC 的 `run_code`。若业务驱动依赖 PTC，在隔离 headless profile 里：

1. 保留 `@deepseek-ai/dsh-base` 与 `@deepseek-ai/dsh-headless` 的基础上，用户 patch 中启用 provider/账号适配器、PTC 根注册表：
   - `tool-registry-native`: `disabled: true`
   - `tool-registry-ptc`: `disabled: false`（按需 `maxSubCallsPerMinute`/`maxParallelSubCalls`）
   - 如使用子代理默认路由：接入 `subagent-model-selection-settings` 并在 `tool-subagent` 开 `modelSelection: true`。
2. **PTC runtime 会清洗自定义环境变量**：`run_code` 内部可能读不到 `DSH_HOME` / `USERPROFILE` / `PATH` / `DSH_SESSION_ID` / `DSH_CHUNK_*` 等。因此通过文件指针或受信参数传递。 
   - `--session-pointer-file` 让日志 helper 显式读到 `sessionsRoot`，而不是猜 `os.homedir()/.dsh/sessions`；
   - `--chunk-pointer-file` 发布的 `mainId` 必须同时被外层驱动和内部 orchestrator 子命令读取；只在驱动外层修是不够的，内层子进程回退旧 `current-session.json` 会导致 `NO_SESSION`；
   - prompt 发出后模型至少还需一个 LLM 往返才调用工具，监督器读取 `session` 事件后马上原子写指针足够早；稳健起见驱动读取 pending 指针时可等待最多 10–30 秒。
3. PTC 子进程（以及若干其他工具）是独立 OS 进程。20 个并发子 Agent 时整棵进程树内存可能达到数 GB；设置合理并发和主机内存监控，实际并发目标通过驱动预算限制。

### 单轮命令示例（占位符）

```powershell
python scripts\dsh_headless_guard.py `
  --dsh-exe '<DSH_INSTALL>\DSH NEXT.exe' `
  --dsh-cli '<DSH_INSTALL>\resources\app.asar\node_modules\@deepseek-ai\dsh\lib\bin.js' `
  --dsh-home '<DSH_HOME>' --runtime-user-home '<ISOLATED_USER_HOME>' --workspace '<WORKSPACE>' `
  --profile headless --prompt-file '<PROMPT.txt>' `
  --cycles 1 --chunk-timeout-sec 1800 --archive-root '<GUARD_HOME>\archive\projcache' `
  --state-dir '<GUARD_HOME>\state' --log-dir '<GUARD_HOME>\logs' `
  --pause-file '<GUARD_HOME>\state\production-pause.json' `
  --session-pointer-file '<WORKSPACE>\var\guards\runtime-home.json' `
  --chunk-pointer-file '<WORKSPACE>\var\guards\active-chunk.json' `
  --post-command '["node","scripts/orchestrator.mjs","advance"]' `
  --post-command '["node","scripts/orchestrator.mjs","rebuild"]' `
  --post-command '["node","scripts/orchestrator.mjs","checkpoint"]' `
  --pause-on-exit
```

（上例中的行尾反引号是 PowerShell 续行符；也可以把命令写成一行。）

### 长期运行与外部启动

- 在确认单轮验证和本报告后，再由外部进程管理器启动 `--cycles N` 长循环，与 DSH GUI 会话解耦。
- Windows 可用 WMI detached 启动（`Invoke-CimMethod -ClassName Win32_Process -MethodName Create`）或 Task Scheduler。示例：

```powershell
$guard = '<GUARD_HOME>\scripts\dsh_headless_guard.py'
$log = '<GUARD_HOME>\logs\external_console.log'
$cmd = 'powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -Command "& python ''' + $guard + ''' --dsh-home ''<DSH_HOME>'' --workspace ''<WORKSPACE>'' --prompt-file ''<PROMPT.txt>'' --archive-root ''<GUARD_HOME>\archive\projcache'' --state-dir ''<GUARD_HOME>\state'' --log-dir ''<GUARD_HOME>\logs'' --cycles 1000000 *>> ''' + $log + '''"'
Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{ CommandLine = $cmd; CurrentDirectory = '<WORKSPACE>' }
```

- 暂停：写 `{"paused":true,"reason":"operator_request"}` 到 `--pause-file`（或重新运行外部管理员脚本）。监督器在每轮开始前检查暂停门；在途子任务不会在轮中被强杀，除非超过 `--chunk-timeout-sec`。
- 同一 `state-dir` 的 `guard.lock` 防止双 guard；同一业务队列由单一主会话/guard 驱动。
- 监控 `state-dir/guard_state.json`、`log-dir/events.jsonl`、`log-dir/runs/*.json` 的 `problems`。任务状态由业务控制面维护，guard 不直接写数据库。

## 4. 已知限制

- 脚本提供通用监督器与缓存归档工具；具体业务驱动、profile 和恢复命令通过 `--post-command` 接入。
- 升级 DSH 后重新验证 profile 字段、PTC 启用方式和 session JSON 格式。
- 投影缓存采用带外归档清理（这是官方文档描述的维护方式），归档在相关 DSH 进程停止时进行。
- 运行 `--cycles 1 --pause-on-exit` 只是验证；若要长时间持续生产，必须自行提供额外的监督器存活检查（本脚本仅负责进程内循环与失败熔断）与定期运行日志巡检。
