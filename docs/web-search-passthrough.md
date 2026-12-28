# Web 搜索透传（/v1/tools/search）

## 这是什么

下游客户端可用同一把面板密钥调用聊天和搜索。面板负责鉴权、分组和版本校验，将请求转给相应的搜索服务，并把结果记入请求日志。

搜索有独立的服务端配额。收到搜索配额耗尽、登录拒绝或限流时，本次请求到此结束。请遵守响应中的 `Retry-After`，不要连续重发。

## 协议

### 请求

```http
POST /v1/tools/search
Authorization: Bearer <wbk_ 密钥>
Content-Type: application/json

{
  "query": "Go release notes",
  "max_results": 5,
  "allowed_domains": ["go.dev"],
  "freshness": "m1"
}
```

只有 `query` 必填，参数名用小写。若指定 `type`，只能填 `text2text`。

- `max_results` 默认为 5，取值为 1 至 20 的整数。
- `allowed_domains` 和 `blocked_domains` 都是域名字符串数组。后者会在搜索词中追加 `-site:` 条件。
- `freshness` 可填 `d1`、`m1` 或 `y1`，分别表示一天、一月或一年内。
- `realm` 可填 `cn` 或 `global`，须与密钥的版本限制一致。

### 成功响应示例

```json
{
  "code": 0,
  "msg": "",
  "results": [{ "title": "...", "url": "...", "snippet": "..." }],
  "total_results": 3,
  "response_time_ms": 616,
  "provider": "1"
}
```

### 错误

| HTTP | 场景 | body 形态 |
|---|---|---|
| 400 | 无效的 JSON、缺少搜索词或参数不合法 | `invalid_body`、`empty_query` 或 `invalid_search_params` |
| 401/403/429 | 密钥无效、IP 规则拦截或触发频控 | OpenAI 错误格式 |
| 429 | 上游搜索配额耗尽 | `15001` 或 `quota_web_search`，取决于处理请求的分组 |
| 502 | 上游不可达，或配套网关收到其他非零搜索业务码 | 查看错误信息和业务码 |
| 503 | 分组或账号暂不可用，或旧版网关不支持限定版本的搜索 | 查看错误原因及等待时间 |

## 鉴权与版本

搜索不带模型名，独立搜索端点不按模型白名单筛选。密钥的有效期、启停、IP 规则、频控、分组及版本限制仍然生效。限定版本时，面板会把版本传给对应分组。旧网关不支持时，请同时更新面板和网关，不会退回不限定版本的请求。

配套网关收到 `15001` 时，会采用服务端给出的等待时间。未给出时默认冷却 10 分钟。此信号针对本次请求使用的账号，不能据此判定整个分组都已耗尽配额。

## 下游接入示例（DeepSeek Harness）

DSH 的 `dsh-web-search-workbuddy` 插件（npm：[`dsh-web-search-workbuddy`](https://www.npmjs.com/package/dsh-web-search-workbuddy)、
GitHub：[WaveBird/dsh-web-search-workbuddy](https://github.com/WaveBird/dsh-web-search-workbuddy)）
把这个端点注册成 DSH web seam 的 search provider。插件 0.4.1 起支持
`modelControlled: true`：模型可以在一次 `web_search` 调用里自主选择
`allowedDomains` / `blockedDomains` / `freshness` / `maxResults`，插件把这些
字段透传进 `ctx.web.search()` 的请求对象，经 seam 原样到达本路由。

```yaml
# ~/.dsh/profiles/web/cordis.patch.yml —— 零配置 + 模型可控过滤
# baseURL 与 apiKeyEnv 自动从会话当前模型 provider 路由派生
# （读 llm-pi-ai 路由 profile，与模型共用同一把 wbk_ 密钥）。
- insert:
    - id: web-search-workbuddy
      name: 'dsh-web-search-workbuddy'
      config:
        modelControlled: true
- id: web
  name: '@deepseek-ai/dsh-web'
  config:
    fetchProvider: http
    searchProvider: workbuddy-gateway         # 插件注册的 provider id
- id: tool-web
  name: '@deepseek-ai/dsh-tool-web'
  # 每个 agent preset 里的 tool-web 也要同步改 search: false
  config: { fetch: true, search: false, searchTimeoutMs: 60000 }
```

`modelControlled: false`（默认）时使用官方 `web_search` 工具，上述四项为
部署级默认值：`config: { fetch: true, search: true, searchTimeoutMs: 60000 }`。

安装：

```bash
cd ~/.dsh/profiles/web && pnpm add dsh-web-search-workbuddy@^0.4.1
# 重启 dsh web 后，新会话的模型工具目录里出现带过滤参数的 web_search
```

任意 OpenAI 兼容客户端也可以直接 HTTP 调（见上文协议节）。

### 实测效果

模型在会话中自主传入全部过滤参数：

```json
{
  "queries": ["Go generics official tutorial"],
  "allowedDomains": ["go.dev"],
  "blockedDomains": ["reddit.com"],
  "freshness": "y1",
  "maxResults": 3
}
```

manager 收到的 wire body（轨迹抓包）为：

```json
{"query":"Go generics official tutorial","type":"text2text","max_results":3,
 "allowed_domains":["go.dev"],"blocked_domains":["reddit.com"],"freshness":"y1"}
```

返回 3 条全部来自 `go.dev`，manager `200`、0057 网关 `search ok results=3`。

![对话中的 web_search 调用卡片与 3 条 go.dev 结果](images/web-search-full-params-conversation.jpg)

![工具详情：参数、结果、Schema 与计时](images/web-search-full-params-tool-detail.jpg)

另有一组参数组合实测：单/多 query 合并、`maxResults` 分别设 5/3/4、
`allowedDomains` 限定 `arxiv.org`、`blockedDomains` 排除 `deepseek.com`、
`freshness: y1`。其中 `blockedDomains` 部分生效但仍有个别该域结果返回，属
0057 网关的 `-site:` 拼接语义/上游检索行为，manager 不改写 body、也不做结果
侧过滤。

![参数组合测试矩阵：queries / maxResults / allowedDomains / blockedDomains / freshness](images/web-search-params-matrix.jpg)

## 测试

```bash
python3 -m pytest server/tests/test_gateway_tools_search.py -q
# 12 例 + 8 subtests：鉴权 / 空 query / 坏 body / 成功透传 / 429 配额 /
# 200 业务码 / 502 / 503 / agenttool 全参数原样转发 / 非法参数早失败 /
# freshness 空串 / 未知字段放行
```
