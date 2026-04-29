"""
lingxing-proxy — 领星 ERP API 代理服务

架构：
  同事电脑（lingxing-mcp.js）─→ 本服务（Zeabur，IP 已加领星白名单）─→ 领星 OpenAPI

为什么要这层：
  1. 同事 IP 不需要进领星 API 白名单（白名单数量有限）
  2. appId/appSecret 不下发到同事电脑（凭证集中管理）
  3. access_token 服务端缓存，所有同事共享，减少 lingxing 调用

请求协议（同事 → 代理）：
  POST /api/lingxing/<lingxing_path>
  Header:
    Authorization: Bearer <PROXY_TOKEN>
  Body (JSON):
    {
      "method": "GET" | "POST",
      "params": {...}   # 业务参数，跟原 apiCall(method, path, businessParams) 的 businessParams 一致
    }
  Response: 透传领星 OpenAPI 的 JSON 响应

环境变量：
  LX_APP_ID, LX_APP_SECRET, PROXY_TOKEN — 必填
  PORT — Zeabur 自动注入

健康检查：
  GET /healthz
  GET /diagnose-token  （需 Bearer auth，验证能否拿到 lingxing token）
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import time
from typing import Any

import httpx
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse

# AES-128-ECB 用 Python 的 cryptography 库
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives import padding as sym_padding

# ----------------- 配置 -----------------
LX_APP_ID = os.environ.get("LX_APP_ID", "")
LX_APP_SECRET = os.environ.get("LX_APP_SECRET", "")
PROXY_TOKEN = os.environ.get("PROXY_TOKEN", "")
LX_HOST = "https://openapi.lingxing.com"

if not LX_APP_ID or not LX_APP_SECRET or not PROXY_TOKEN:
    raise RuntimeError(
        "Missing required env vars: LX_APP_ID, LX_APP_SECRET, PROXY_TOKEN. "
        "Set them in Zeabur environment."
    )

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("lingxing-proxy")

app = FastAPI(title="Lingxing API Proxy", version="1.0.0")

# ----------------- access_token 服务端缓存 -----------------
_token_cache: dict[str, Any] = {"access_token": None, "expires_at": 0.0}
_token_lock = asyncio.Lock()


async def _fetch_access_token() -> str:
    """从 lingxing OAuth 拿 access_token，with 60s safety margin."""
    async with httpx.AsyncClient(timeout=15) as client:
        # 领星要求 multipart/form-data
        files = {
            "appId": (None, LX_APP_ID),
            "appSecret": (None, LX_APP_SECRET),
        }
        r = await client.post(f"{LX_HOST}/api/auth-server/oauth/access-token", files=files)
        try:
            data = r.json()
        except Exception:
            raise HTTPException(502, f"Lingxing token endpoint returned non-JSON: {r.text[:300]}")
        if data.get("code") != "200":
            raise HTTPException(502, f"Lingxing token error: code={data.get('code')} msg={data.get('msg')}")
        d = data["data"]
        return {
            "access_token": d["access_token"],
            "expires_at": time.time() + int(d.get("expires_in", 7200)) - 60,
        }


async def get_lx_token() -> str:
    async with _token_lock:
        if _token_cache["access_token"] and _token_cache["expires_at"] > time.time() + 30:
            return _token_cache["access_token"]
        log.info("refreshing lingxing access_token...")
        new = await _fetch_access_token()
        _token_cache.update(new)
        log.info("lingxing token refreshed, expires_at=%s", _token_cache["expires_at"])
        return _token_cache["access_token"]


# ----------------- 签名 (复刻 lingxing-common.js makeSign) -----------------
def make_sign(params: dict[str, Any], app_id: str) -> str:
    """
    1. 过滤空值
    2. key 排序 → 拼 k=v&k=v
    3. MD5 → hex 大写
    4. AES-128-ECB(key=appId padded/truncated to 16 bytes) → base64
    """
    filtered = {k: v for k, v in params.items() if v not in ("", None)}
    sorted_kv = "&".join(f"{k}={filtered[k]}" for k in sorted(filtered))
    md5_hex = hashlib.md5(sorted_kv.encode("utf-8")).hexdigest().upper()
    key = app_id.encode("utf-8")
    if len(key) < 16:
        key = key + bytes(16 - len(key))
    elif len(key) > 16:
        key = key[:16]
    cipher = Cipher(algorithms.AES(key), modes.ECB())
    encryptor = cipher.encryptor()
    padder = sym_padding.PKCS7(128).padder()
    padded = padder.update(md5_hex.encode("utf-8")) + padder.finalize()
    encrypted = encryptor.update(padded) + encryptor.finalize()
    return base64.b64encode(encrypted).decode("ascii")


# ----------------- 鉴权 -----------------
def check_auth(authorization: str | None) -> None:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "Missing or malformed Authorization header")
    token = authorization[len("Bearer ") :].strip()
    if token != PROXY_TOKEN:
        raise HTTPException(403, "Invalid proxy token")


# ----------------- 路由 -----------------
@app.get("/healthz")
async def healthz():
    return {"ok": True, "service": "lingxing-proxy", "version": "1.0.0"}


@app.get("/diagnose-token")
async def diagnose_token(authorization: str | None = Header(None)):
    """运维诊断：验证服务端能否拿到 lingxing access_token。"""
    check_auth(authorization)
    token = await get_lx_token()
    return {
        "ok": True,
        "token_prefix": token[:8] + "...",
        "expires_at": _token_cache["expires_at"],
        "expires_in_sec": int(_token_cache["expires_at"] - time.time()),
    }


@app.post("/api/lingxing/{path:path}")
async def proxy_call(
    path: str,
    request: Request,
    authorization: str | None = Header(None),
):
    """
    透传调用。同事 lingxing-mcp.js 调本端点，本端点签名后转发到 lingxing。

    body schema:
      {"method": "GET"|"POST", "params": {业务参数}}
    """
    check_auth(authorization)
    body = await request.json()
    method = (body.get("method") or "GET").upper()
    business_params = body.get("params") or {}

    if method not in ("GET", "POST"):
        raise HTTPException(400, f"Unsupported method: {method}")

    token = await get_lx_token()
    timestamp = str(int(time.time()))
    common_params = {
        "access_token": token,
        "app_key": LX_APP_ID,
        "timestamp": timestamp,
    }
    api_path = "/" + path  # 路径前缀 / 必须有
    target_url = f"{LX_HOST}{api_path}"

    async with httpx.AsyncClient(timeout=30) as client:
        if method == "GET":
            all_params = {**common_params, **business_params}
            sign = make_sign(all_params, LX_APP_ID)
            qs = {**all_params, "sign": sign}
            try:
                resp = await client.get(target_url, params=qs)
            except httpx.RequestError as e:
                log.error("GET %s failed: %s", api_path, e)
                raise HTTPException(502, f"Upstream request failed: {e}")
        else:  # POST
            # POST 时业务参数也参与签名（按 lingxing-common.js 的逻辑：对象/数组先 stringify）
            sign_params = {**common_params}
            for k, v in business_params.items():
                if isinstance(v, (dict, list)):
                    sign_params[k] = json.dumps(v, separators=(",", ":"), ensure_ascii=False)
                else:
                    sign_params[k] = str(v)
            sign = make_sign(sign_params, LX_APP_ID)
            qs = {**common_params, "sign": sign}
            try:
                resp = await client.post(
                    target_url,
                    params=qs,
                    json=business_params,
                    headers={"Content-Type": "application/json"},
                )
            except httpx.RequestError as e:
                log.error("POST %s failed: %s", api_path, e)
                raise HTTPException(502, f"Upstream request failed: {e}")

    # 透传 lingxing 响应
    try:
        return JSONResponse(content=resp.json(), status_code=resp.status_code)
    except json.JSONDecodeError:
        return JSONResponse(
            content={"raw": resp.text, "status_code": resp.status_code},
            status_code=resp.status_code,
        )


@app.get("/")
async def root():
    return {
        "service": "lingxing-proxy",
        "endpoints": {
            "GET /healthz": "health check (no auth)",
            "GET /diagnose-token": "diagnose lingxing token (Bearer auth)",
            "POST /api/lingxing/<path>": "proxy lingxing API call (Bearer auth)",
        },
    }
