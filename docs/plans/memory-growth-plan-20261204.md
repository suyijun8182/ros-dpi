# 内存随运行时间增长：原因分析与改善计划（交给 Codex 执行）

记录日期：2026-12-04。对象：192.168.88.240（Debian 13，4 核，947 MiB 内存，无 swap），Linux 单文件二进制部署。

## 1. 现象（证据）

- v0.8.3（含 `8d03941` 内存修正）上线后仍然**约每 24 小时被 OOM killer 杀一次**：11-30 06:03、12-01 07:35、12-02 11:55、12-03 13:07（EST），每次 `anon-rss` 约 760–773 MB。
- 12-04 12:12 没有触发 OOM，而是整机内存耗尽卡死：SSH 与 8080 能建立 TCP 但不回应；journal 只剩 `Under memory pressure, flushing caches` 与 APScheduler 的 `missed by` / `skipped`。用户只能手动重启。
- 重启后约 7 分钟，服务的 `memory peak` 已达 689 MB（`systemctl` 停服时的统计）。
- 采样 `/var/tmp/rosdpi-diagnostics-20261128/resources-after-disk-runtime.jsonl`（每分钟一次，11-29 06:49 至 12-01 06:49 UTC）中主进程 RSS 的走势：

| 运行时长 | RSS（PID 37011） | MemAvailable |
| --- | ---: | ---: |
| 启动 | 278 MiB | 406 MiB |
| 1 h | 469 MiB | 248 MiB |
| 7 h | 621 MiB | 83 MiB |
| 14 h | 733 MiB | 14 MiB |
| 14–27 h | 731–751 MiB（顶在天花板） | 0–7 MiB |
| 约 28 h | 被 OOM 杀 | |

第二个进程（PID 39395）的走势相同：启动 211 MiB，1 h 后 412 MiB，19 h 后 662 MiB。

- 同一份采样里每小时的 `[memory]` 计数：

| 时间（UTC） | RSS | conn_names | pair_names | lan_cache | classifier_cache |
| --- | ---: | ---: | ---: | ---: | ---: |
| 11-29 07:17 | 444 | 7,812 | 4,490 | 6,487 | 7,443 |
| 11-29 13:17 | 550 | 79,529 | 19,062 | 43,443 | 10,410 |
| 11-29 17:17 | 661 | 96,902 | 25,991 | 62,135 | 6,734 |
| 11-29 19:17 | 711 | 85,843 | 27,413 | 65,493 | **99,394** |
| 11-29 23:18 | 742 | 51,163 | 28,062 | 69,193 | 4,315 |

## 2. 原因分析

以下按证据强度排序。前三项有数据直接支持；后三项是推断，需要第 3 节阶段 A 的测量确认。

1. **缓存上限是按「条数」设的，远超这台机器能承受的大小。**
   - `dnsmap.ConnNames`：`max_conn=200_000`、`max_pair=300_000`，保留 6 h / 12 h。实测 conn_names 在 12 小时内涨到约 97k 才开始被时间淘汰。每条是 `OrderedDict` 中的 tuple 键（多个 IP 字符串 + 端口）加 tuple 值，粗估每条 300–500 字节。照上限算，单这两张表就可能到 100–200 MB。
   - `classify.Classifier._cache`：上限 200k，实测会瞬间冲到 99k（11-29 19:17）。
   - `engine._lan_cache`：**所有**查询过的 IP（包括外网 IP）都会被缓存，上限 100k。实测**只增不减**，两次运行分别从 6k 涨到 69k、从 3.6k 涨到 55k。
2. **条数减少后，RSS 不会回落（分配器高水位 / 碎片）。** conn_names 从 97k 降到 51k，RSS 反而从 661 涨到 742。CPython 的 pymalloc arena 和 glibc 多线程 malloc arena 只要还有零星存活对象就不会归还操作系统。服务有 APScheduler 多线程、uvicorn、采集线程，glibc 默认每个线程最多可开 8×CPU 个 arena，碎片更严重。结果是：**RSS 等于历史峰值，而不是当前用量。**
3. **周期任务造成阶梯式峰值，每次都把高水位推高一截。** 采样中 RSS 会在某一小时突然跳升 40–70 MB（13:17→14:17 +74 MB，17:17→19:17 +50 MB 并伴随 classifier_cache 99k）。相关任务：
   - `rules-update` 每 6 h 重新载入约 62 万条第三方分类规则。新表建好后才替换旧表，期间新旧两份同时存在。
   - `auto-reclass`、`local-db` 每小时一次：历史改算与自学习重建。
   - `share` 每 30 分钟一次：社区库 JSON 约 4 MB，解析成 dict 后放大数倍。
   - `reload_classifier()` 会清空 `_cache`，之后集中重新填满。
4. **启动阶段峰值过高**（7 分钟内达 689 MB）：从数据库恢复 DNS、载入规则表、ip2asn、社区库缓存、自学习库都挤在同一时间。
5. **常驻基线偏大**：刚启动约 210–280 MB，主要是规则哈希表（约 55 万域名）、ip2asn 和 PyInstaller 运行时。在 947 MiB、无 swap 的机器上，剩给缓存和峰值的空间只有约 400 MB。
6. **主机层没有任何保护**：服务没有 `MemoryHigh` / `MemoryMax`，主机没有 swap。内存一满就是整机冻结，而不是只重启 ros-dpi，SSH 也一起失去响应。

结论：增长不是单一泄漏。它是「条数上限过大的缓存」、「周期任务峰值」与「分配器不归还内存」三者叠加。第 2 项让第 1、3 项的每一次峰值都变成永久占用，所以 RSS 只会上升，直到撞上物理内存。

## 3. 改善计划

### 阶段 0：先止血（主机配置，不改代码，可立即做）

目标：内存满了时只重启 ros-dpi，不让整机卡死。

1. 加 systemd 覆盖文件 `/etc/systemd/system/ros-dpi.service.d/95-memory.conf`：
   ```ini
   [Service]
   MemoryHigh=600M
   MemoryMax=700M
   Environment=MALLOC_ARENA_MAX=2
   ```
   `Restart=always` 已存在，超过上限会只杀 ros-dpi 并在 3 秒后拉起。
2. 建议加 1 GiB swapfile 或 zram，让内核在压力下有缓冲，不至于连 sshd 都无法调度。
3. 同步更新 `install.sh` 生成的 unit（按内存总量计算 `MemoryMax`，例如物理内存的 70%），以及 `docker-compose.yml` 的 `mem_limit` 示例与 README 说明。

### 阶段 A：精确测量（先测量，后修改）

1. 新增环境变量 `ROSDPI_MEMPROFILE=1`：开启 `tracemalloc`（25 帧），每小时把 top 30 分配点（按文件:行号聚合）写入 `[memprofile]` 日志，并对比上一个快照的差值。默认关闭。
2. `[memory]` 日志增加：进程 RSS、`gc.get_count()`、`sys.getallocatedblocks()`，以及各缓存的**估算字节数**（抽样 `sys.getsizeof` × 条数），不再只有条数。
3. 每个周期任务（rules-update、auto-reclass、local-db、share、reload_classifier）记录执行前后的 RSS 与耗时，写入同一行日志，用来直接看出谁造成了阶梯峰值。
4. 在测试机或 Docker 中用 `memray run --native` 跑 2–4 小时的回放流量，产生火焰图，区分 Python 对象与原生分配。
5. 交付：在 `docs/plans/` 写一份测量结果，列出前 5 名增长来源与各自占比，再进入阶段 B。

### 阶段 B：按内存预算重新设计缓存

1. 新增 `MEMORY_BUDGET_MB`（默认按物理内存自动计算，例如 `min(total*0.5, 1024)`），各缓存按比例分配上限。947 MiB 的机器上，`conn` 建议上限约 30k、`pair` 约 50k、classifier 约 20k、lan 约 5k；大内存机器自动放宽。
2. `_lan_cache` 改为只缓存**内网判定**需要的部分，或改用 `functools.lru_cache(maxsize=4096)`。外网 IP 判定可以用预编译的网段整数区间加二分查找，不需要缓存。
3. `ConnNames` 的键改成紧凑表示：IP 转为 `int`（`ipaddress.ip_address(x)._ip`）、端口为 int，组成一个整数元组，或打包成 `bytes`。域名用 `sys.intern()` 去重（同一个 CDN 域名会重复出现上万次）。粗估可省 50–70% 内存。
4. classifier `_cache` 改为真正的 LRU（`OrderedDict` + `move_to_end`），避免「满了就整个 clear 再集中填满」造成的抖动。

### 阶段 C：削平周期任务峰值

1. 规则重载：不改变时跳过（比对文件 hash / mtime）；需要重载时先释放旧表引用再建新表（接受短暂降级），或改用磁盘上的 SQLite / mmap 只读索引，不再把 55 万域名都放在 Python dict 中。这一项对基线和峰值都最有效，但改动也最大，需要先评估查询延迟。
2. 社区库：改用流式解析（`ijson` 或分块的 JSONL 格式），按 ETag 增量合并，不再整份载入。
3. 历史改算 / 自学习：维持 `8d03941` 的分页做法，并加上每页结束后 `del` 中间结构；整轮结束后调用 `gc.collect()` 与 `malloc_trim(0)`（`ctypes.CDLL("libc.so.6").malloc_trim`，只在 glibc 上调用）。
4. 启动错峰：DNS 恢复、规则载入、社区库、自学习依序执行而不是同时执行；首次社区同步延后 5 分钟。

### 阶段 D：归还内存与防回归

1. `cleanup_memory`（每 5 分钟）结束时调用 `gc.collect()` 并在 glibc 上执行 `malloc_trim(0)`；记录 trim 前后的 RSS。
2. 新增 `scripts/soak_memory.py`：用合成的 IPFIX / DNS 流量以 10 倍速回放 24 小时等效负载，断言 RSS 在第 6 小时之后的斜率小于设定阈值（例如每小时 < 2 MiB），并纳入 CI（可以只跑缩短版）。
3. 每个缓存加单元测试：超过预算后条数与估算字节数不得超过上限。

## 4. 验收标准

1. 在 192.168.88.240 连续运行 72 小时：无 OOM、无整机卡死，NRestarts 为 0。
2. 运行 12 小时后主进程 RSS 稳定在 450 MiB 以下，之后 48 小时的增长少于 30 MiB。
3. 启动后 10 分钟内的峰值低于 500 MiB。
4. 识别率、流量统计与改动前一致（用 `scripts/ndpi_eval.py` 或现有识别校验对比同时段数据）。

## 5. 给 Codex 的注意事项

- 先做阶段 0 与 A，提交测量结果后再改缓存结构。不要在没有测量的情况下一次改完所有项。
- 每个阶段单独提交，标题写明阶段，并附上前后对比数据。
- 不得降低识别准确度：缩小缓存上限后，要确认 `ConnNames.lookup` 的命中率（新增命中 / 未命中计数）没有明显下降。
- 生产主机内存很小，部署前先备份（参照 `/var/backups/ros-dpi/pre-v0.8.3-release-20261204T172330Z/README.txt` 的做法）。
- 旧采样服务 `rosdpi-memory-observe.service` 在 12-01 已结束；验收时需要重新启动 `scripts/sample_server_memory.py` 采样。
