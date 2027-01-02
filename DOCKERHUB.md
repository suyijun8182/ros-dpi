# ROS-DPI

RouterOS 终端流量、应用统计与上网审计面板。按 今日 / 昨日 / 本周 / 本月 统计每台终端、每个人的流量和应用使用情况（类似 Panabit / 维盟），记录访问日志并按规则告警（参照深信服 AC）；分家庭和企业两种场景。

Per-device and per-person traffic, per-application (DPI-style) statistics and access auditing for MikroTik RouterOS, built on IPFIX + DNS / SNI sniffing.

Source & docs: https://github.com/suyijun8182/ros-dpi

## 两种部署方式 / Two ways to deploy

**Linux 一键安装（无需 Docker，SQLite 零配置起步，网页一键升级）**：

```bash
curl -fsSL https://raw.githubusercontent.com/suyijun8182/ros-dpi/main/install.sh | sudo bash
```

**Docker Compose（自带 MySQL 的模板见仓库）**：

```yaml
services:
  ros-dpi:
    image: suyijun8182/ros-dpi:latest
    restart: unless-stopped
    ports:
      - "8080:8080/tcp"
      - "2055:2055/udp"
      - "37008:37008/udp"
    environment:
      TZ: Asia/Shanghai
      LAN_CIDRS: 192.168.88.0/24
    volumes:
      - ./data:/app/data
```

前提：已有 MySQL 5.7+（建库语句见仓库 README）；还没有 MySQL 用仓库里的 `docker-compose.with-mysql.yml`。镜像同时发布在 GHCR，支持 amd64 / arm64，每次发版带版本标签。

## What's new

- **0.8.18** · 外部数据源改为按需多选；新增 OxiDNS、SmartDNS、Technitium DNS 支持。Pick only the external sources you use; new OxiDNS, SmartDNS and Technitium DNS support.
- **0.8.17** · 每台终端分清 IPv4 / IPv6（新标签页、列表列、终端详情）；支持 sbwml 版 MosDNS；修复用户名未填导致的 HTTP 400、JSONDecodeError、WAN IP 被当成终端；自检可提示 SNI 收不到握手。Per-host IPv4 / IPv6 breakdown; sbwml MosDNS support; fixes for empty RouterOS username, control characters in REST data and the WAN IP shown as a host; new SNI self-check.
- **0.8.16** · 安全更新：vue-i18n 升级到 11.4.29，界面和功能不变。Security update: vue-i18n 11.4.29, no functional changes.
- **0.8.15** · 总流量区分 IPv4 / IPv6 上下行；新增自定义监控，可按协议、源 / 目的 IP 和端口统计流量、趋势和通信明细。IPv4 / IPv6 totals are now split, and custom monitors track traffic by protocol, source / destination IP and port.
- **0.8.14** · 页面大幅提速：再次打开的页面立即显示并在后台更新，修复单台终端日志查询用错索引；首次启动会重建日志索引，数据多时需几分钟。Much faster pages: revisited pages show instantly and refresh in the background, and per-host log queries use the right index; the first start rebuilds a log index and may take a few minutes.
- **0.8.13** · Linux 一键安装版可开启自动更新（默认关闭），新版本反复启动失败时自动退回旧版本；Docker 部署不受影响。Optional automatic updates for the Linux one-line install (off by default), with automatic rollback if a new version keeps failing to start; Docker deployments are unaffected.
- **0.8.12** · 图表库 echarts 升级到 6.1，修复提示框 XSS 漏洞，外观不变。Upgrades echarts to 6.1 to fix a tooltip XSS advisory; charts look the same.
- **0.8.11** · 识别规则分页并把未识别域名放在最前；全部站点用红黄绿标出状态；请求日志导入附格式示例；列表支持键盘操作；调低保留天数前先确认。Tabbed rules page, colour-coded site status, import format example, keyboard-friendly lists, and a confirmation before shortening retention.
- **0.8.10** · 提高浅色与深色模式的文字对比度；总览文案与数据保留天数显示实际值；弹窗支持 Esc 关闭。Better text contrast in both themes, accurate overview and retention figures, and dialogs that close with Esc.
- **0.8.9** · 修复一批页面问题：访问日志可按终端和应用名称搜索，加载失败可重试；审计规则显示并可选择生效站点；内网 HTTP 下可正常复制命令和令牌；流向图补上香港、澳门、新加坡。Fixes page issues: access log search by host and app name with retry, audit rule site scope, copying over plain HTTP, and Hong Kong, Macao and Singapore on the flow map.
- **0.8.8** · 从根本降低内存：社区库、自学习库、ASN 和域名索引改为紧凑结构，投票与社区库流式处理，识别结果不变；同等规模模拟下进程内存约 288 → 168 MB。Much lower memory: compact indexes and streamed community sync with identical classification results (about 288 → 168 MB in a simulated workload).
- **0.8.7** · 修复多站点流量误记、规则串站、sing-box 重启后重复计量和多 WAN 合计速率；访问日志改为分批导出，过期数据按站点分批清理，降低内存和磁盘开销；普通用户始终按站点授权访问。**升级前请备份数据库。** Fixes multi-site misattribution, cross-site rules, duplicate sing-box accounting after restart and multi-WAN rates; streams access log exports, purges expired data per site, and always enforces site grants for regular users. **Back up the database before upgrading.**
- **0.8.6** · 启动时每个识别库只载入一次，重任务依序执行，ASN 索引改为紧凑结构（本机载入耗时约 22 → 6 秒、内存增量约 72 → 24 MiB），启动期间网页仍可访问；`[job]` 日志只记录耗时或内存变化较大的任务。Startup loads each library once, heavy jobs run one at a time, compact ASN index, quieter job logs.
- **0.8.5** · 修正内存随运行时间持续增长：缓存上限按物理内存计算、规则未变更时不重载、社区库分块载入、定时回收内存，新增 `MEMORY_BUDGET_MB` 与 compose `mem_limit` 示例；系统设置外部数据源改为卡片分组，并提高说明文字对比度。Fixes memory growth over time (memory-sized caches, skip unchanged rule reloads, chunked community library, periodic reclaim, `MEMORY_BUDGET_MB`); settings page cleanup and better text contrast.
- **0.8.3** · 社区共享库默认主站改为 `http://198.55.109.62:8080`，使用内置地址的实例升级后自动切换，自定义地址继续优先；降低长时间运行的内存保留与后台任务峰值。Default community hub moved to `http://198.55.109.62:8080` (custom hub URLs still take precedence); lower long-running memory retention and background-task peaks.
- **0.8.2** · 多站点增加 API / IPFIX / TZSP 诊断和规则作用域筛选；流量流向新增请求路径日志，可按站点导入应用或代理 JSONL、去重并查询同期请求。HTTPS / WSS 路径需由应用或终止 TLS 的代理提供。降低规则加载内存峰值及整合轮询重复加载证书的 CPU 开销。**升级前备份数据库；首次启动创建请求日志表，从 0.6.x 升级还会迁移多站点结构。** Adds site diagnostics, rule scope filters and imported request-path logs; reduces rule-loading memory peaks and repeated TLS initialization during polling. Encrypted request paths require application or TLS-terminating proxy logs. **Back up the database before upgrading.**
- **0.7.0** · **多站点**：一个平台管多台 RouterOS（家里、公司），顶部切换站点、数据分开，「全部站点」总览；按源 IP 认站点，两地用 WireGuard 互通；普通用户可按站点授权；新增 LocalDNS 数据源。**升级会迁移表结构，请先备份数据库。** Multiple sites: one platform for several RouterOS with a site switcher, separate data and an all-sites overview; sites are told apart by source IP; per-site access for viewers; LocalDNS source. **Back up the database before upgrading: the schema is migrated on first start.**
- **0.6.30** · 管理员可从概览页进入 **系统设置 → RouterOS API**，测试并保存只读账号，立即生效。Admins can open **Settings → RouterOS API** from Overview, test the read-only connection and apply changes without restarting.
- **0.6.29**: 识别规则页新增「识别校验」（选终端和应用，开始 / 结束或回看最近几分钟，算出命中 / 同类 / 笼统 / 认错的比例）和「抓包采样」（实验：存 pcap + 每条连接的识别结果，配合 `scripts/ndpi_eval.py` 用 nDPI 离线对照）。Accuracy check (known-answer probes per device and app) and packet sampling (beta: pcap plus per-connection labels for offline comparison with nDPI). 同时修复 Linux 单文件二进制缺识别规则文件、启动即崩的问题 / Fixed the Linux single-file binary crashing at startup because rule yaml files were not bundled.
- **0.6.28**: 保存规则立即返回，历史改算在后台排队；按主域名加索引；认证库换成 PyJWT + bcrypt（旧密码和登录状态继续有效）；CI 加依赖漏洞扫描。Rule saves return immediately with history re-attributed in the background; base-domain index; PyJWT + bcrypt (existing passwords and sessions keep working); dependency audit in CI.
- **0.6.27**: 重做「未识别域名 Top」的归类——点「归类」弹窗选应用（可搜索、有推荐），可选主域名 / 只这个域名（共用 CDN 默认后者），保存后立即改算近 31 天历史；规则可编辑，修改 / 删除同样改算历史；新增「忽略」与批量处理；手动归类默认不上报社区，可勾选贡献。Reworked "Classify" for unidentified domains: an in-place dialog with search and suggestions, scope choice, immediate history re-attribution, rule editing, ignore and bulk actions; manual rules are not shared with the community unless opted in.
- **0.6.26**: 降低「其他」占比——完全没有域名的国内流量按远端 ASN 推断（家宽 → P2P/PCDN 加速，IDC → 国内云/IDC）；视频站域名兜底；CDN 云服务、广告统计移到「常用协议」；新增「自建服务」小类；识别规则页新增未匹配流量诊断（远端类型 / 端口 / 终端，保留 30 天）；一台终端占大部分流量时提示双重 NAT。Lower "Other" share: no-domain traffic inferred from the remote ASN (broadband → P2P/PCDN, IDC → cloud/IDC), video-site hostname fallback, CDN and ads moved to Common protocols, unmatched-traffic diagnostics and a double-NAT hint.
- **0.6.25**: 只读 API 令牌（系统设置 → 用户管理），给 Home Assistant 等外部程序长期读取；新增汇总接口 `/api/ha/summary`（流量、在线、识别率、健康指数、应用构成、终端及其主要应用）。Read-only API tokens and a `/api/ha/summary` endpoint for Home Assistant.
- **0.6.24**: Linux 一键安装改为专用账号 `ros-dpi` 运行（不再是 root），systemd 加固；审计规则的按天累计和“已提醒”在重启后接着算，不再重复提醒；系统设置 → 外部数据源 打开时就加载社区共享库状态；CI 的 action 全部钉到 commit SHA。Linux service now runs as a dedicated non-root user; audit rule progress survives restarts; CI actions pinned to commit SHAs.
- **0.6.23**: 内置社区主站改为有公网 IPv4 的 VPS（`https://rosdpi.vviip.dpdns.org:8443`），Docker 实例不用再开 IPv6。Built-in community hub moved to an IPv4-reachable VPS.
- **0.6.22**: 全站审计修复（落库容错、采集端口防护 `COLLECTOR_ALLOWED`、管控脚本防注入、一键更新校验 SHA256、arm64 二进制等）；社区主站地址可在网页填写，新增 VPS 主站部署模板（`deploy/hub/`，Docker + Caddy 自动 HTTPS）；接入向导与文档补上 IPv6 嗅探（`/ipv6 firewall mangle` 4 条）和 FastTrack（IPv4 / IPv6）命令；自检检查 IPv6 的 FastTrack。Setup guide and docs now include IPv6 sniff rules and FastTrack commands for both families; the self-check also flags IPv6 FastTrack without a connection-bytes limit.
- **0.6.21**: 社区共享库重做——项目自带社区主站，不再需要 WebDAV / 第三方存储：令牌注册、按来源网络计票（≥2 个不同网络一致才发布，防伪造实例刷票）、ETag 增量拉取、本地缓存；修复 0.6.20 部署量接口 500、共享任务从未运行、开关保存不上。接入自检新增 IPv6 嗅探规则检查，FastTrack 已限定 connection-bytes 时不再误报，并直接给出修改命令。Community library rebuilt around a built-in hub (no WebDAV/third-party storage): per-instance tokens, votes counted per source network, ETag pulls, local cache; fixes the 0.6.20 deployments 500 and the never-running share job. Self-check now flags missing IPv6 sniff rules.
- **0.6.12 / 0.6.11 / 0.6.10 / 0.6.9 / 0.6.8**: 自学习与共享系列。**本地自学习库**：本网络实测的「IP → 应用」（IPv6 按 /64 前缀聚合）与「域名 → 应用」长期记忆，每小时重建，DNS 缓存过期、DoH、裸 IP 流量都能按记忆归类；**社区共享库**：各部署实例把实测结论匿名共享（中转聚合、至少 2 个实例见过才发布），本地实测优先、社区只补空白；**全球部署量**：实例心跳上报，中转公开已部署 / 在线 / 离线数量；共享总开关默认打开；**一键自更新**：Linux 二进制部署在网页上检测并一键升级（自动下载、替换、重启服务）；**Linux 单文件二进制部署**：`install.sh` 一键安装 systemd 服务（SQLite 零配置起步）；修复落库卡死（代理长域名撑爆 access_log.remote 列导致每分钟落库失败、在线终端归零）；组播 / 广播流量不再计入统计；17 个 DPI 大类配色互异。
- **0.6.7**: fixes for the 0.6.5 / 0.6.6 history reclassification and rule auto-registration. Reclassification now only touches days before today and only upgrades vague rows (HTTPS / Chinese websites / unknown / CDN) to a specific app — it no longer downgrades apps identified live by IP range, port or ASN. New upstream blackmatrix7 directories are downloaded first and then assigned by a vote of the existing libraries. The manual dark theme now uses the 17 distinct group colors, and the AdGuard Home password is masked in the operation log.
- **0.6.6**: AdGuard Home's newer query-log format (`{"data": [...]}`) is now read (0.6.5 always got 0 answers); new upstream rule directories / lists are registered automatically; history reclassification looks up the DNS cache for IP-only rows and runs automatically after library updates.
- **0.6.5**: AdGuard Home as an external DNS source (for double-NAT setups where the router can't see downstream DNS); ASN ranges for Chinese first-party content providers (ByteDance, Bilibili, iQIYI, miHoYo, JD, Taobao, NetEase…); "Reclassify history" on the Rules page re-assigns the last 31 days with current rules; 17 distinct DPI group colors.
- **0.6.4**: app-group colors now match WayOS's DPI pie, and the traffic-mix pie is drawn in the fixed group order like WayOS; the rule-library panel is grouped by tier with a one-line explanation per tier; the four official IP-range feeds are merged into one row.
- **0.6.3**: app groups now follow WayOS's 17 DPI classes, always listed in that order; new categories HTTPS/QUIC, databases (by port), mining pools and PCDN. Category ids are unchanged, so history is kept; saved analysis settings and group-based audit rules are migrated automatically. "Details" now opens a WayOS-style "DPI protocol details" dialog.
- **0.6.2**: fixes external sources (sing-box / MosDNS) showing "not enabled" after 0.6.0; three more rule sources downloaded at runtime: **blackmatrix7** per-app rules (GPL-2.0, weekly), **Hagezi** (GPL-3.0) and **UT1** (CC BY-SA 4.0) category lists; notification channels now match EasySub exactly — 14 channels; the scenario (Home / Business) is a global setting.
- **0.6.1**: much higher identification rate: dnsmasq-china-list (~110k Chinese domains), official Google / Cloudflare / AWS / GitHub IP ranges plus Apple's 17.0.0.0/8, and China IP ranges (chnroutes2) as fallbacks. Purely additive — existing rules always take priority.
- **0.6.0**: reliability & hardening: a failed database write no longer loses that minute's data (kept in memory and retried for up to 2 hours); login rate limiting; immediate token revocation on password change; batched retention cleanup; destination ranking aggregated in SQL.
- **0.6.0 之前 / earlier**: 0.5.x added people & scenarios (home / business), audit system with 13 notification channels, per-visit access log and reports; 0.4.x added the WayOS-style DPI drill-down, sing-box integration, IP→ASN identification; 0.2.x–0.3.x added the WayOS 4.0-style UI, 2800+ apps from v2fly, per-connection SNI from TLS and QUIC handshakes.

## Features

- IPFIX / NetFlow v9 collector (udp/2055), TZSP sniffer for DNS answers and TLS/QUIC handshakes (udp/37008), optional read-only RouterOS REST polling
- 2900+ apps in 50 categories under 17 app groups (WayOS-style DPI classes), plus Hagezi / UT1 category lists, China lists and IP-range fallbacks; custom domain / CIDR / port rules
- **Self-learning library**: your network's observed IP→app and domain→app mappings as long-term memory (hourly rebuild, IPv6 aggregated by /64)
- **Community sharing**: pool anonymous IP→app and domain→app votes across deployments through a relay; mappings seen by 2+ instances are published; global deployment counter (total / online / offline)
- **Self-update**: Linux binary deployments detect new releases and update with one click from the UI
- Per-connection SNI from TLS and QUIC handshakes mirrored via TZSP
- Audit: access log, per-host timeline, alert rules with push notifications (14 channels), daily / weekly reports, operation log
- People and departments (home / business scenarios), behaviour tags, device-type detection
- Admin and read-only user accounts; zh/en UI, light/dark themes

## Quick start

**Linux one-line install / 一键安装（无需 Docker）**

```bash
curl -fsSL https://raw.githubusercontent.com/suyijun8182/ros-dpi/main/install.sh | sudo bash
```

SQLite out of the box; upgrades are one click in the UI. 想用 MySQL：设 `DATABASE_URL` 后重启服务。

**Docker Compose（已有 MySQL / with your MySQL）**

前提：已有 MySQL 5.7+（建库语句见仓库 README）。Set `LAN_CIDRS`, then `docker compose up -d`.

```yaml
services:
  ros-dpi:
    image: suyijun8182/ros-dpi:latest
    restart: unless-stopped
    ports:
      - "8080:8080/tcp"
      - "2055:2055/udp"
      - "37008:37008/udp"
    environment:
      TZ: Asia/Shanghai
      LAN_CIDRS: 192.168.88.0/24
    volumes:
      - ./data:/app/data
```

**No MySQL yet? / 还没有 MySQL？** Use `docker-compose.with-mysql.yml` from the repo. 这个文件会同时启动 MySQL 并且已配置好连接，不需要建库，也不需要在网页上填写。

## First run / 首次使用

Open `http://<host>:8080`. The setup wizard has two steps. 打开网页后按两步完成：

1. **Connect MySQL / 连接数据库**: host, port, user, password, database, with a connection test. Tables are created automatically. MySQL 在本机时填局域网 IP，不要填 127.0.0.1。
2. **Create admin / 设置管理员密码**.

- Change database later: delete `./data/db_config.json` and restart. 更换数据库：删除该文件后重启容器。
- RouterOS commands: **Settings → Setup & check / 系统设置 → 接入与自检**. Full guide: https://github.com/suyijun8182/ros-dpi
- 推荐在 **系统设置 → RouterOS API** 填写地址和只读账号，也可以用环境变量 `ROS_URL` / `ROS_USER` / `ROS_PASSWORD`。网页填写的值优先。 We recommend entering the router address and read-only credentials under **Settings → RouterOS API**. Environment variables supply the defaults.
- Then choose the scenario under **Settings → Scenario & network**, assign devices to people, and set up notifications under **Audit → Notifications**.

## Ports

| Port | Use |
|---|---|
| 8080/tcp | Web UI |
| 2055/udp | IPFIX / NetFlow v9 |
| 37008/udp | TZSP (DNS answers + TLS/QUIC handshakes) |

## Environment

| Variable | Default | Description |
|---|---|---|
| `DATABASE_URL` | set in compose | `mysql+pymysql://user:pass@host:3306/rosdpi?charset=utf8mb4`；二进制部署留空则用 SQLite |
| `LAN_CIDRS` | private ranges | LAN ranges, comma separated |
| `ADMIN_PASSWORD` | empty | initial password for `admin` |
| `ROS_URL` / `ROS_USER` / `ROS_PASSWORD` | empty | Default RouterOS REST address and read-only credentials. Web settings take precedence. |
| `SINGBOX_URL` / `MOSDNS_URL` / `LOCALDNS_URL` / `ADGUARD_URL` | empty | external sources (Clash API, MosDNS audit, LocalDNS query log, AdGuard Home query log) |
| `SHARE_HUB_URL` | `http://198.55.109.62:8080` | community hub (built in); point it at your own hub for a private community |
| `SHARE_HUB` | `false` | run this instance as the community hub (only the hub sets `true`) |
| `SHARE_VERIFY_TLS` | `true` | verify the hub certificate; set `false` only for a private hub with a self-signed cert |
| `COLLECTOR_ALLOWED` | empty | accept IPFIX / TZSP only from these IPs / CIDRs (usually the router); empty = any |
| `SHARE_TRUSTED_PROXIES` | empty | hub only: trusted reverse proxies whose `X-Forwarded-For` is honoured; empty = private / loopback |
| `TZ` | `Asia/Shanghai` | statistics time zone (weeks start Monday) |

Full list: https://github.com/suyijun8182/ros-dpi#环境变量
