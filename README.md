# DSH `session_projcache` Host OOM — Out-of-Band Mitigation

> 面向 **DSH Desktop NEXT / DeepSeek Harness** 的根因说明与低侵入规避方案：不修改 `app.asar`，用官方 headless 一次性分块 + 每轮归档派生投影缓存 + 外部确定性监督器，避免历史投影缓存全量常驻把宿主 V8 堆撑爆。

## 问题是什么

DSH Desktop 的宿主进程（`app.asar/lib/host.js`）在长期自动化生产中出现真正的 V8 堆 OOM：

- `CALL_AND_RETRY_LAST Allocation failed - JavaScript heap out of memory`，退出码 134；
- 操作系统仍有大量空闲物理内存/提交额度，甚至**刚启动、未打开旧主会话、没有生产任务**也能在约 20 秒内 OOM；
- 新建一个干净会话仍会复现。

根因不是上下文长度，而是持久会话投影缓存 **`session_projcache`**：

1. 每个会话持久化一条投影记录，其中包含每会话重复的静态 `systemSections`（工具 SDK、插件提示等，单条可达约 480KB；一个样本里 `systemSections` 共 466,467 字符，子会话目录行另约 446KB JSON）。
2. 每次宿主启动，`storageDomain.open()` 调用 `unit.loadAll()`，把该域**全部历史记录**解码并常驻内存 Map；没有按需加载，没有容量上限，没有淘汰。
3. 实测一个数据目录在故障前积累到 **4,961 条 / ≈1.342GB JSON**，其中 **2,506 条 >400KB**；解析后的 JS 对象/UTF-16 字符串将宿主堆推至约 3GB 并被顶穿。重启 Desktop 或新建会话不会清除磁盘上的历史缓存。
4. 当前安装版和上游最新源码的包 README 都明确写着：**无淘汰或保留接口；清理已存储检查点属于带外维护**。这不是配置错误，不能指望通过一个隐藏开关解决。

> 详细证据（版本、源码路径、实测体积、Electron 堆上限实验）见 [docs/root-cause.md](docs/root-cause.md)。

## 方案概览

不修安装包，不重建业务控制面；只改变**生产宿主的生命周期与缓存归属**：

- 用**官方 `dsh --profile headless --json`** 的一次性进程承载一个有限生产分块；每轮新进程、新主 Session，分块结束进程退出，所有 JS 对象、常驻 Map 与子进程随进程释放。
- 为生产使用**专用 DSH 数据目录**，保留持久会话日志 `sessions/`，但轮末把派生投影缓存 `storages/session_projcache/sessions/` 整体移入归档目录；下一轮从**空投影缓存**启动。
- 用外部确定性监督器（Python）负责：独占锁 → 空缓存启动 → 固定 `maxLaunches`/`maxMs` 硬预算 → 采集 OS/V8/cache/队列指标 → 退出后执行业务侧的 `advance/rebuild/checkpoint` → 核对队列 → 归档缓存 → 记录事件；连续失败到达阈值就写暂停门并退出，不无限重启。
- 业务控制面（SQLite 任务/租约/校验/独立盲解/审核/哈希绑定）保持原样。监督器只调用既有恢复接口，不直接手改 SQLite 状态。

```text
┌────────────────────────── external guard (Python) ──────────────────────────┐
│ lock → archive previous cache → launch headless one-shot → sample OS/V8/DB  │
│ → wait exit → deterministic post steps → verify queue → archive this cache  │
│ → persist events/metrics → pause gate / retry / circuit breaker              │
└──────────────────────────────────┬───────────────────────────────────────────┘
                                   │ official CLI; fresh process & fresh Session
                         ┌─────────▼─────────┐
                         │ dsh --profile     │
                         │     headless      │
                         │  (bounded chunk)  │
                         └─────────┬─────────┘
                                   │ uses
              shared durable session logs  +  per-chunk empty projection cache
                                   │ on exit
                    archive derived cache → next chunk starts empty
```

## 为什么选这个方案

| 方案 | 结论 | 原因 |
|---|---|---|
| 等官方容量限制/淘汰 | 不能等 | 当前安装版与上游 master 均未提供；README 明确需带外维护 |
| 申请更大的 V8 堆（6/8GB） | 在本机 Electron 不可行，也不是根治 | Electron 44 内置 Node 24.22.3 把 `heap_size_limit` 钳制在 **4,192MB**；`--max-old-space-size=6144/8192` 和 `NODE_OPTIONS` 实测不生效；即便生效也只是延后 OOM |
| 修改 `app.asar` 做 LRU/按需加载 | 不采用 | 需要重打包、跟进上游升级、容易引入不可控行为；对普通用户不可维护 |
| 只切官方 headless 但共用旧数据目录 | 不充分 | 缓存仍跨轮累积，下次启动仍全量载入 |
| GUI 点击/要求主会话永久存活来重启 | 不采用 | 脆弱、依赖桌面、不可无人值守 |
| **官方 headless 分块 + 隔离 home/cache 轮末归档 + 外部监督器** | **采用** | 不改上游二进制，保留原始日志与业务状态，缓存常驻规模被限制在单轮；进程退出天然释放 |

### 设计边界

- 这是带外缓解方案与参考实现，不修改官方安装包，重点在让生产宿主生命周期与派生缓存规模有界。
- 已验证的是分块级有界性与恢复闭环；多天/多周持续 Soak 与真实业务质量 A/B 的验证范围见 [docs/validation.md](docs/validation.md)。

## 真实验证摘要

在 32GB Windows x64、DSH Desktop NEXT **2.0.29-next** / `@deepseek-ai/dsh` **0.3.0-rc.3** / Electron **44.11.5** / Node **24.22.3** 上，对一个真实长期内容生产控制面做了 5 个有界生产分块（约1小时29分钟窗口，其中监督器有效执行83.5分钟）：

| 指标 | 修复前 Desktop 宿主（加载旧缓存） | 修复后 headless 分块（5轮范围/峰值） |
|---|---:|---:|
| 启动上下文 | 4,961条缓存 / 1.342GB，2,506条 >400KB | 每轮从空缓存启动；轮末归档回0条 |
| 宿主 Working Set | 约 3,191–3,291MB（OS 可再裁剪工作集，但 Private 仍 3.7GB） | **462–536MB** 峰值 |
| 宿主 Private Bytes | 约 3,738–3,920MB | **420–502MB** 峰值 |
| V8 `heap_size_limit` | 4,192MB（未设堆 flag） | 4,192MB（如实记录，不虚报6/8GB） |
| V8 `heapUsed` 峰值 | 旧故障存活堆约 2.65–2.95GB 后 OOM | **160–207MB** |
| 强制 GC 后存活堆末值 | 无探针/无法取得 | **99–121MB** |
| 活动投影缓存（每轮） | 4,961条 / 1.342GB | **27–31条 / 0.98–1.13MB / 0条 >400KB**；归档后0 |
| headless 宿主异常退出 | 历史多次 exit 134 | **0 / 5** |

- 5轮内启动 **144 个真实子 Agent**，峰值并发保持既有硬上限 **20**（没有靠降并发换取稳定）；最终轮 **28/28** 子任务成功、无查找错误。
- 早期迭代暴露出 PTC 子运行时会清空自定义环境变量，从而找不到隔离会话根/当前 mainId；改为**项目内文件发布会话指针**后，最后两轮零 `NO_SESSION`。实现细节与通用文件会合思路见 [docs/root-cause.md](docs/root-cause.md) 与 [scripts/README.md](scripts/README.md)。
- 历史会话日志保留：备份前后约 4,997 个日志文件校验，4,996 个历史文件字节级一致（唯一变化是正在记录的报告会话自身）；清空派生缓存后隔离启动 Desktop 仍可列出历史会话，打开旧长会话时按需重建其缓存（993,870B）。冷启动旧缓存被清后的隔离 Desktop 稳态约 **400MB WS / 343MB Private**。
- 关键提醒：**“清理派生投影缓存”会影响首次打开历史列表时的标题回退/重建**（可能短暂显示“未命名”，点击/加载后重建），原始日志不会丢失；如果在意旧列表显示体验，可在停机窗口先整体备份再切换，并可保留最近少量主会话缓存，而不是直接永久删除。

完整指标见 [docs/validation.md](docs/validation.md)。

## 仓库内容

| 路径 | 说明 |
|---|---|
| [docs/root-cause.md](docs/root-cause.md) | 根因、源码路径、上游核对、Electron 堆 flag 实测、PTC 集成注意事项 |
| [docs/validation.md](docs/validation.md) | 5轮真实验证、采样口径、资源曲线基准、缓存/恢复验证与限制 |
| [scripts/archive_projection_cache.py](scripts/archive_projection_cache.py) | 安全的带外投影缓存归档脚本（默认 dry-run；校验条数/字节；可回滚） |
| [scripts/host_probe.cjs](scripts/host_probe.cjs) | 轻量 V8 探针 preload（每3s 写 heapUsed/heapTotal/limit，每45s 强制 GC） |
| [scripts/dsh_headless_guard.py](scripts/dsh_headless_guard.py) | 通用化参考监督器：空缓存分块、超时/失败熔断、指标/事件、缓存归档、可选 post 命令 |
| [scripts/README.md](scripts/README.md) | 脚本参数、接入步骤、PTC 文件会合补丁建议、WMI detached 启动与暂停门 |

## 快速开始（参考脚本）

> 下列路径使用占位符：`<DSH_HOME>` 是运行用 DSH 数据目录（隔离副本），`<GUARD_HOME>` 是稳定的归档/状态目录，`<DSH_INSTALL>` 是安装目录。

1. 准备专用 profile（以官方 `headless` 模板为底，挂载你需要的 provider、工具和 PTC 根）：

```powershell
# 概念示例：在隔离 home 下由 DSH 自己生成 headless profile
$env:DSH_HOME = '<DSH_HOME>'
& '<DSH_INSTALL>\DSH NEXT.exe' --expose-internals '<DSH_INSTALL>\resources\app.asar\node_modules\@deepseek-ai\dsh\lib\bin.js' --profile headless --help
# 然后编辑 <DSH_HOME>\profiles\headless\cordis.patch.yml（见 scripts/README.md）
```

2. 先 dry-run 归档当前缓存并浏览脚本参数：

```powershell
python scripts\archive_projection_cache.py --dsh-home '<DSH_HOME>' --archive-root '<GUARD_HOME>\archive\projcache' --dry-run
python scripts\dsh_headless_guard.py --help
```

3. 写一个任务提示文件，让主 Agent 在一轮里调用你自己的有界 `drive`（仅一次，预算固定）。通用监督器负责启动官方 headless、监控、排空与轮末归档；业务侧 `advance/rebuild/checkpoint` 通过 `--post-command` 接入，例如：

```powershell
python scripts\dsh_headless_guard.py `
  --dsh-exe '<DSH_INSTALL>\DSH NEXT.exe' `
  --dsh-cli '<DSH_INSTALL>\resources\app.asar\node_modules\@deepseek-ai\dsh\lib\bin.js' `
  --dsh-home '<DSH_HOME>' --runtime-user-home '<ISOLATED_USER_HOME>' --workspace '<WORKSPACE>' `
  --profile headless --prompt-file '<PROMPT.txt>' `
  --cycles 1 --chunk-timeout-sec 1800 `
  --archive-root '<GUARD_HOME>\archive\projcache' `
  --state-dir '<GUARD_HOME>\state' --log-dir '<GUARD_HOME>\logs' `
  --pause-file '<WORKSPACE>\var\guards\production-pause.json' `
  --post-command '["node","scripts/orchestrator.mjs","advance"]' `
  --post-command '["node","scripts/orchestrator.mjs","rebuild"]' `
  --post-command '["node","scripts/orchestrator.mjs","checkpoint"]' `
  --pause-on-exit
```

> 将 `--post-command` 替换为你的确定性恢复/摄取命令。监督器不直接写任务状态，也不处理原始会话日志。先运行 `--cycles 1 --pause-on-exit` 验证并检查 `metrics/runs/*.json`。

4. 报告确认后再启动长期循环：使用工作调度器（Windows 可用 WMI `Win32_Process.Create` 或 Task Scheduler）在 DSH 宿主之外启动监督器，与 GUI 主会话解耦，保持一个**显式暂停门**，连续失败达到阈值熔断退出。详见 [scripts/README.md](scripts/README.md)。

## 已知限制

- 该 Electron 版本的 host 堆上限实测为 4,192MB，设置 `NODE_OPTIONS=--max-old-space-size=6144` 仍为 4,192MB；PTC 子进程有独立的 512MB 限制。
- 清理派生投影缓存后，首次打开历史列表时标题可能短暂回退并在加载后重建；原始日志保留，归档目录用于回滚。
- 并发子 Agent 每个都会带来 PTC worker 子进程，整棵树的内存可能远高于 host.js 本身；实际并发由驱动预算限制，并按总物理内存设置资源暂停阈值。
- 不同 DSH 版本的 profile 字段、PTC 可用方式、session JSON 格式可能不同；升级后在隔离 home 跑一轮 smoke 与压测再切换。
- 通用监督器只提供分块生命周期、缓存归档和 post-command 挂点；具体业务驱动和恢复命令由接入方实现。

## License

MIT
