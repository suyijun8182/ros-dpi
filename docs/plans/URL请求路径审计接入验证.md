# URL 请求路径审计接入验证

Issue #3 希望从流量流向看到访问过的具体页面。2026-11-28 在本机使用 Nginx 1.30.8、临时 TLS 证书和测试应用验证了请求日志可以提供的字段。适用范围是经过该代理、由它终止 HTTP 或 TLS 的应用。普通终端直连外部 HTTPS 站点时，这个代理没有对应记录。[需求讨论](https://github.com/suyijun8182/ros-dpi/issues/3)

## 验证结果

| 发送的请求 | 专用审计日志中的结果 |
| --- | --- |
| HTTP 访问带查询参数的 `/catalog/a%2Fb` | 保留原始路径 `/catalog/a%2Fb` 和非标准端口 |
| 同一客户端在同一秒发出两次相同的 HTTPS 请求 | 两条 `/search` 明细，各有独立请求 ID |
| WS 和 WSS 分别访问 `/events` | 两次成功的 HTTP/1.1 升级均记录状态 101，协议分别为 `ws` 和 `wss` |

五个请求均带测试查询参数、Cookie 和 Authorization 头。生成的专用 JSON 行中没有这些字段或测试值。路径本身仍可能含用户标识或密钥，接入具体应用时需要检查它的路由格式。

一条实测记录如下。时间为请求结束时的 Unix 秒数，客户端与代理在同一台测试机上。

```json
{"id":"092c2ac3c4768b516c9694ef0f132b12","ts":"1795881832.030","client":"127.0.0.1","method":"GET","scheme":"https","authority":"app.example.test:59284","path":"/search","status":204}
```

## 测试使用的日志格式

以下指令位于 Nginx 的 `http` 配置块。路径从原始请求 URI 的第一个字面问号处截断，因此编码的斜线保留原样。WebSocket 协议取决于本次连接的 TLS 状态、101 响应和双方的 Upgrade 头。[Nginx 变量说明](https://nginx.org/en/docs/http/ngx_http_core_module.html#variables) · [WebSocket 代理](https://nginx.org/en/docs/http/websocket.html)

```nginx
map $request_uri $audit_path {
    ~^(?<audit_original_path>[^?]+) $audit_original_path;
    default "";
}
map "$scheme:$status:$http_upgrade:$sent_http_upgrade" $audit_scheme {
    default $scheme;
    ~*^http:101:websocket:websocket$ ws;
    ~*^https:101:websocket:websocket$ wss;
}
log_format rosdpi escape=json
    '{"id":"$request_id","ts":"$msec","client":"$remote_addr",'
    '"method":"$request_method","scheme":"$audit_scheme","authority":"$http_host",'
    '"path":"$audit_path","status":$status}';
```

在目标应用的 `server` 块使用 `access_log logs/rosdpi-requests.jsonl rosdpi;`。此格式只作用于指定日志文件。默认的 combined 日志使用不同的格式。[Nginx 访问日志](https://nginx.org/en/docs/http/ngx_http_log_module.html)

## 面板接入条件

- **站点和终端**。由管理员将日志源绑定到站点。示例中的 `client` 是代理看到的对端 IP。若多台设备经 NAT 或上游代理后共用地址，记录只支持归属到该地址。识别具体终端需要在实际拓扑中验证客户端字段。
- **请求与访问汇总**。ROS-DPI 现有访问日志把同一终端、目标和应用的连接按时间聚合。一条访问可以对应多个路径。建议按站点、日志源和请求 ID 保存独立明细，按客户端、域名和时间查询候选请求。只有证据足以关联时才在流量记录中展示对应路径。

## 导入和查询

管理员先切换到日志所属站点，打开「流量流向 → 请求路径」，展开导入表单。为每个代理或应用分配固定的日志源标识，例如 `nginx-office`。文件使用 UTF-8 编码，每行一条上例格式的 JSON。每次最多 1 MiB、2000 条请求。记录格式有误时，整批取消并提示行号。应用日志也可以转换为相同格式，时间戳使用 Unix 秒，请求 ID 在同一来源内唯一。

重新导入时沿用相同的来源标识，已有请求保留首次导入的值。平台会在存储前去掉路径中的查询参数和片段，只保存查询所需字段。记录按访问日志保留天数清理。

程序可使用管理员登录令牌，向 `POST /api/audit/requests/import?site=office&source=nginx-office` 提交原始 JSONL，内容类型为 `application/x-ndjson`。成功响应中的 `processed` 是处理的行数，含重复行。授权用户可通过 `GET /api/audit/requests?site=office` 查询。可选筛选项有 `client`、`hostname`、`page`，以及成对使用的 `start` 和 `end`（Unix 秒，含起点、不含终点）。

## 集成验证记录

2026-11-28 使用独立的本机 MySQL 8.4.13 实例运行 `backend/tests_mysql`，6 项测试通过。请求日志测试与 SQLite 测试复用相同的 API 用例，覆盖以下行为。

- 同一请求可分别归属两个站点，查询受站点授权限制，普通用户不能导入。
- 相同来源和请求 ID 重复导入保留首次内容；来源不同的记录分别保存。
- IPv6 完整写法和缩写能够匹配，返回的 URL 保留导入时的写法。
- 65 条记录分批写入，在第二批模拟失败后，第一批记录及成功操作日志均回滚。重试两次最终保留 65 条。

该测试目录还验证了旧版多站点表结构迁移和安装向导建库流程。GitHub Actions 在发布前执行此目录，包含本版新增的请求日志用例。

前端已在 Chromium 中使用模拟 API 验证导入成功、错误后重试，以及等待导入时切换站点。实际部署中的日志来源、客户端 IP 归属和持续日志输送仍需按应用拓扑验收。当前接入方式为手动文件导入或调用批量 API。
