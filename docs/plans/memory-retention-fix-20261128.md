# 长时间运行内存修正

修正基于 v0.8.2，已于 2026-11-29 04:09 UTC 部署到 192.168.88.240，部署版本 0.8.3，未发布公开 Release 或镜像。该主机上一轮实测运行约 10 小时后进程 RSS 约 592 MiB、可用内存约 43–58 MiB、无 swap；部署前最后采样主进程 RSS 已约 633 MiB，可用内存最低约 15 MiB。现有采样不包含 Python 对象归属，因此不能把全部增长归因到本次修正，也不能保证长期 OOM 已消除。

## 工具与来源

- 按 find-skills 流程检查 skills.sh，再执行 `npx --yes skills find "python memory profiling"`。最直接的 `rudolfolah/profiling-code@python-memory-profiling` 当时只有 2 次安装，没有据此引入额外技能。
- [Bloomberg Memray](https://github.com/bloomberg/memray)：检索时约 15.4k stars，可分析 Python 与原生配置；适合后续 Linux 上的深入采样。本轮没有往内存紧张的生产程序注入分析器。
- 使用内建 [tracemalloc](https://docs.python.org/3.12/library/tracemalloc.html) 做可重复的合成数据前后比较。
- [CPython OrderedDict 实现](https://github.com/python/cpython/blob/3.12/Objects/odictobject.c)：结合本机复现，确认逐项删除后仍保留底层容量，完整清空或重建可回收容器容量。
- [SQLAlchemy 固定缓冲流式查询](https://docs.sqlalchemy.org/en/20/core/connections.html#streaming-with-a-fixed-buffer-via-yield-per)：用于只读的自学习与 DNS 恢复。历史重算会交替读写，因此使用有限页的主键续查，在写入前关闭查询结果，避免 MySQL 未消费流式结果与新语句冲突。

## 修正内容

1. DNS / 连接域名快取为空时 clear；明显稀疏时保留现有顺序重建。所有替换都在原有锁内，保留 TTL、容量上限和识别优先级。
2. 启动恢复 DNS 采用有限缓冲，恢复过程也执行容量上限；按到期时间排序，超限时优先留下到期较晚的项。读取下一批数据库结果时不持有采集锁。
3. 过期内存项每 5 分钟清理，数据库保留期清理仍每小时执行。没有缩短 6 / 12 / 48 小时的既有保留窗口。
4. 自学习按域名聚合后流式处理，一次仅保留一个域名的投票，保留 IPv6 /64 合并投票以及按总字节挑选上限数量的语义。
5. 历史重算按不变的 `(site, ts, host, domain)` 主键续查，每批 1000 行；应用字段更新不会使后续页跳行。每批标记和最后的流量搬移仍在同一事务，失败整轮回滚。汇总字典仍按站点 / 天 / 终端 / 应用规模占用内存，并非整项任务绝对恒定内存。
6. `/api/system` 新增 `memory_counts`；每小时 `[memory]` 日志记录站点及快取、连接、访问和缓冲区笔数。只输出数值，不输出域名、IP、访问内容或凭证；这些计数不是深层对象字节数，也不是原子堆快照。

## 实测

Windows / Python 3.12，旧版与新版各用独立进程，5 万笔合成数据。数值是 tracemalloc 记录的 Python 配置量，不包含所有原生内存或数据库内部缓存。

| 项目 | 修改前 | 修改后 |
| --- | ---: | ---: |
| 两张连接域名表全过期后的容器容量 | 7,340,336 bytes | 256 bytes |
| 自学习峰值 | 28.715 MiB | 14.385 MiB |
| 历史重算峰值 | 80.611 MiB | 1.982 MiB |

自学习 50,000 个域名的映射结果 SHA-256 前后一致：`b97b280f81d95a040bbef27ef9f29e003e443b6c9b3664500ee6bd2e2dceeba1`。重算前后均扫描 / 标记 50,000 行，搬移 500,000 bytes、50,000 个流，目标汇总 1 行。计时是在同时运行测试的环境下取得，不用来证明速度变化。

验证包括缓存容量回收和存活项保留、DNS 恢复上限、并发写入/查询/清理、自学习峰值预算、IPv6 票数和数量上限、分页筛选/多站点/幂等、后续页失败时整轮回滚、重算峰值预算，以及诊断计数不包含流量内容。

- 后端完整套件：258 passed，3 个既有依赖/测试警告。
- 独立本机 MySQL 8.4.13 完整套件：9 passed，2 个既有依赖警告，包含新增流式聚合、分页与回滚测试。
- `git diff --check` 通过。

## 重跑

```powershell
backend/.venv/Scripts/python.exe scripts/bench_memory_retention.py caches
backend/.venv/Scripts/python.exe scripts/bench_memory_retention.py learning
backend/.venv/Scripts/python.exe scripts/bench_memory_retention.py reclass
```

`--source` 可分别指定可信旧版 dnsmap.py、classify/local.py、reclass.py；脚本不连接生产 API 或数据库、不下载识别库，也不读取生产访问记录。

部署后需将每小时的对象计数与 RSS 对齐，至少跨过 12 小时连接对缓存窗口及多次清理周期，再判断是否趋稳；DNS 最长保留 48 小时，因此不能仅凭 12 小时判定所有缓存已稳定。若对象笔数稳定而 RSS 继续增长，再用 Memray / 堆快照区分原生配置、碎片和对象泄漏。

## 192.168.88.240 部署记录

- 代码修正提交 `8d03941`；部署提交 `7ab14e74025ad705ccc7222574e605168a962f0a`，增加版本 0.8.3，并限制功能分支构建不得覆盖公开镜像版本标签。原有未提交的社区地址草稿未进入构建。
- [GitHub Actions 46223009287](https://github.com/suyijun8182/ros-dpi/actions/runs/46223009287) 全部必需工作通过，包括后端 / MySQL / 依赖检查、前端构建、amd64 / arm64 二进制及实际启动检查；公开镜像和 Release 工作跳过。
- amd64 产物 ZIP 的 GitHub SHA-256 已核对：`1f74c6bac379714611c843fdeb475b54dc0e284fedffd2065cc8aaae20fd0a07`；解包二进制验证为 ELF64 x86_64，SHA-256 `7d86480781a46ea19cd73856be55705bd82b7b2bc6e0eb3e936e8d18de48c93e`。
- 停服一致备份位于 `/var/backups/ros-dpi/pre-0.8.3-20261129T040748Z`，包含旧二进制、data、环境文件、systemd 单元、manifest 和回退说明；数据库副本哈希与源文件一致。
- 04:09:28 UTC 新服务启动。健康端点回报 0.8.3，首页和带认证系统诊断接口成功，数据库 quick_check 通过。原有站点 1、账号 1、终端 132 均保留，访问记录从 1,413,551 增至 1,413,760，分钟流量时间戳从 1795925220 增至 1795925400。
- 04:11:34 UTC 现场：流量采集正常，NRestarts=0，主进程 RSS 266,828 KiB（约 261 MiB），MemAvailable 354,368 KiB（约 346 MiB）。DNS 11,237、连接域名 532、终端/目标对 1,626，说明恢复与新流量均已进入缓存。这是刚启动后的基线，不可与运行 10 小时的旧进程直接计算优化百分比。
- 服务器 `/opt/ros-dpi/deployment.json` 保存版本、提交、哈希、备份路径及前后计数。部署时原 `/var/tmp/rosdpi-diagnostics-20261128/resources.jsonl` 采样进程继续运行，额外快照在同目录 `deployment-083.jsonl`。后续已替换为下述 48 小时采样，旧文件保留。

## 后续观测与磁盘运行目录：2026-11-29 06:45–06:51 UTC

0.8.3 运行约 2 小时 36 分钟后主进程 RSS 约 517 MiB，仍在增长；无自动重启、OOM、ERROR、Traceback 或后台任务错误。04:59 进程合计 RSS 464.1 MiB，05:59 为 490.3 MiB，06:44 为 518.1 MiB。这仍处于 6 / 12 小时连接缓存窗口内，不能仅凭这段曲线断言无限泄漏或已收敛。

每小时缓存计数显示，连接域名从 1,588 → 17,026 → 32,969，06:45 即时值为 40,357；终端/目标对从 2,303 → 6,754 → 11,452，即时值为 12,539。快取确实在累积，但这些笔数不能解释每个 RSS 字节的归属。

现场另确认一个独立的内存压力来源：单文件 PyInstaller 的 473 个运行文件、合计 109,438,306 bytes，被解压到 `/tmp/_MEI...`；此机 `/tmp` 是 tmpfs，`/var/tmp` 所在根分区是 ext4 且允许执行。服务 `memory.stat` 的 shmem 为 110,575,616 bytes（约 105.45 MiB），没有 swap 时这些 tmpfs 页不能像磁盘文件缓存那样回收。

依据 [PyInstaller 临时目录说明](https://pyinstaller.org/en/stable/usage.html#using-environment-variables)，添加独立 systemd 覆盖文件 `/etc/systemd/system/ros-dpi.service.d/90-disk-runtime.conf`：

```ini
[Service]
Environment=TMPDIR=/var/tmp
```

保留原有 `PrivateTmp=yes`、`ProtectSystem=strict` 和读写路径限制；[systemd 文档](https://www.freedesktop.org/software/systemd/man/latest/systemd.exec.html#PrivateTmp=)说明 PrivateTmp 为服务提供隔离的临时目录。配置备份及回退说明在 `/var/backups/ros-dpi/runtime-tmp-20261129T064730Z`。程序二进制 SHA-256 与前一节一致，未变更业务数据、数据库结构或缓存保留时间。

06:47:55 UTC 验证新进程运行文件位于 `/var/tmp/_MEI...`，shmem 从 110,575,616 bytes 降到 4,096 bytes。运行文件改为磁盘文件缓存，仍会按需占 RAM，但允许在压力下回收；不能将重启后 anon / RSS 的下降全部计为本次优化效果。

06:50:41 UTC 验证：健康接口与认证系统接口正常，flow_ok=true，已接收 8,297 条流，分钟流量最新时间戳 1795934940；NRestarts=0，无新增错误或 OOM。DNS 已恢复 12,465 条。主进程 RSS 338,160 KiB，MemAvailable 374,160 KiB，仍是启动阶段基线。

### 延长监测

- 复用脚本 [`scripts/sample_server_memory.py`](../../scripts/sample_server_memory.py)，仅使用 Linux 标准接口和 journal；记录 CPU、RSS、可用内存、OOM、cgroup anon/file/shmem，以及已有 `[memory]` 日志中的数值，不记录流量内容、域名、IP 或凭证。
- 真实服务器上用 1 秒间隔、约 3.6 秒时长验证了 4 个样本，CPU 差分及 shmem 字段正常。
- `rosdpi-memory-observe.service` 为临时 systemd 服务，自 06:49:59 UTC 起每分钟采样，计划约 48 小时，服务内存上限 64 MiB；启动时实际约 6.2 MiB。重启主机会中止此临时服务，不保证跨重启继续。
- 结果：`/var/tmp/rosdpi-diagnostics-20261128/resources-after-disk-runtime.jsonl`。旧 sampler PID 11403 在确认新服务写出首条记录后停止，旧 `resources.jsonl` 完整保留。
- 此次重启重置了连接缓存窗口，应从 06:47 的新进程起重新计算 6 / 12 / 48 小时观察期。采样服务仅记录数据，不会自动判定故障、改配置或重启应用。
