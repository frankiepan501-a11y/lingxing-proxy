# lingxing-proxy

Zeabur 上跑的领星 ERP API 代理服务。让公司同事的电脑**不需要进领星 IP 白名单**就能调领星 OpenAPI。

## 架构

```
同事电脑 lingxing-mcp.js
   ↓ POST /api/lingxing/<path>  (Bearer <PROXY_TOKEN>)
本服务 (Zeabur 固定出站 IP，已加白名单)
   ↓ 服务端 sign + access_token cache
领星 OpenAPI (openapi.lingxing.com)
```

## 端点

- `GET /healthz` — 健康检查（无鉴权）
- `GET /diagnose-token` — 验证服务端能拿 lingxing token（Bearer 鉴权）
- `POST /api/lingxing/<path>` — 透传调用（Bearer 鉴权）
  - body: `{"method": "GET"|"POST", "params": {...}}`

## 环境变量（Zeabur 设置）

| 变量 | 说明 |
|---|---|
| `LX_APP_ID` | 领星 OpenAPI appId |
| `LX_APP_SECRET` | 领星 OpenAPI appSecret |
| `PROXY_TOKEN` | 同事 → 代理的 Bearer token（自定义强密码）|
| `PORT` | Zeabur 自动注入 |

## 本地测试

```bash
export LX_APP_ID=...
export LX_APP_SECRET=...
export PROXY_TOKEN=test123
pip install -r requirements.txt
uvicorn main:app --reload --port 8000

# 测试
curl http://localhost:8000/healthz
curl -H "Authorization: Bearer test123" http://localhost:8000/diagnose-token
```

## Zeabur 部署

```bash
# Zeabur GraphQL 创建 service（参考 ~/.claude/CLAUDE.md 中 Zeabur 部署流程）
# 重要：env vars 必须在首次构建前设好
```

## 同事 lingxing-mcp.js 改造

原来：
```js
// 直接签 + 调 lingxing
const raw = await httpsViaProxy('GET', `${apiPath}?${qs}`, {});
```

改造后：
```js
// 调代理（无需 appId/appSecret/sign）
const r = await httpsRequest({
  method: 'POST',
  url: `${PROXY_BASE}/api/lingxing${apiPath}`,
  headers: { 'Authorization': `Bearer ${PROXY_TOKEN}`, 'Content-Type': 'application/json' },
  body: JSON.stringify({ method: 'GET', params: businessParams })
});
```

## 安全模型

- 同事电脑：只持 `PROXY_TOKEN`（一旦泄露 → 改 Zeabur env 立即生效）
- 服务端：持 `LX_APP_ID + LX_APP_SECRET`（轮换需要重启服务）
- 领星：只信任 Zeabur 出站 IP

## 故障排查

| 现象 | 原因 |
|---|---|
| 401 Missing Authorization | 同事 client 没传 Bearer token |
| 403 Invalid proxy token | 同事的 token 跟 Zeabur env 不一致 |
| 502 Lingxing token error | Zeabur IP 没加白名单 / appSecret 错 |
| 502 Upstream request failed | 网络问题 / lingxing 故障 |
