# HTTP 接口

| 方法 | 路径 | 响应 |
| --- | --- | --- |
| GET | /health | 数据库就绪状态与 WAL 模式 |
| GET | /v1/actions | 可执行的业务动作名 |
| POST | /v1/actions/{action} | 执行 JSON 对象并返回 result 及 replayed |
| GET | /v1/audit?limit=25 | 最近已提交动作，limit 可取 1–100 |

POST 请求使用 application/json 和固定 Content-Length，最多 256 KiB。错误返回
`{"error":{"code":"…","message":"…"}}`。400 表示请求格式错误，404 表示路由或动作
不存在，409 表示状态冲突，422 表示业务参数非法，503 表示暂时不可用。

只有明确声明可重放的动作才使用 Idempotency-Key。业务读取始终重新读取状态或权限。
审计接口只返回动作、时间和输入摘要。

## 查号单改站复查动作

| 动作 | 作用 |
| --- | --- |
| `register-lookup-slip` | 登记查号单的公开局别、年代与初始改站标记，重复登记需属性一致 |
| `record-late-reroute` | 补录晚到的改站注记，幂等且不重复计数 |
| `recheck-lookup-batch` | 对 1–5 张单复查，回条按局别和年代分别给出含真数的改站张数区间 |
| `read-recheck-receipt` | 凭回条原号回读当时各组区间 |
| `read-lookup-slip` | 只读出公开的局别与年代，不返回改站标记 |

回条的 `bureau_groups` 与 `era_groups` 中每组含 `group`、`size`、`low`、`high`。
区间保证包含真数，且与全部历来回条合看时每张单仍同时可行“改/未改”两种状态。
真实改站张数和单张改站标记不外发；连通历史过深时返回 422
`recheck_history_too_deep`。
