"""
edgetunnel-proxy-platform 后端
FastAPI + Supabase + Payssion
"""

import os
import hashlib
import uuid
import time
import json
import httpx
from datetime import datetime, timedelta
from typing import Optional

from fastapi import FastAPI, HTTPException, Request, Depends, Form
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic_settings import BaseSettings
from supabase import create_client, Client


# ============================================================
# 配置
# ============================================================
class Settings(BaseSettings):
    supabase_url: str = ""
    supabase_key: str = ""
    payssion_api_key: str = ""
    payssion_merchant_code: str = ""
    payssion_callback_url: str = ""
    edgetunnel_base_url: str = "https://violet-czj.pages.dev"
    subscription_secret_key: str = "change-me-in-production"

    class Config:
        env_file = ".env"


settings = Settings()
supabase: Client = create_client(settings.supabase_url, settings.supabase_key)


# ============================================================
# FastAPI 应用
# ============================================================
app = FastAPI(title="edgetunnel Proxy Platform", version="1.0.0")


# ============================================================
# 套餐定义
# ============================================================
PLANS = {
    "basic": {
        "name": "基础版",
        "name_en": "Basic",
        "price": 9.9,
        "days": 30,
        "traffic_gb": 100,
        "description": "30天 / 100GB流量"
    },
    "premium": {
        "name": "高级版",
        "name_en": "Premium",
        "price": 19.9,
        "days": 30,
        "traffic_gb": -1,  # 无限
        "description": "30天 / 无限流量"
    },
    "annual": {
        "name": "年费版",
        "name_en": "Annual",
        "price": 199,
        "days": 365,
        "traffic_gb": -1,
        "description": "365天 / 无限流量"
    },
}


# ============================================================
# 工具函数
# ============================================================
def generate_subscription_token(user_id: str) -> str:
    """生成订阅 token（用于验证订阅链接合法性）"""
    raw = f"{user_id}:{settings.subscription_secret_key}:{int(time.time() // 86400)}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def generate_vless_uuid(user_id: str) -> str:
    """为用户生成固定的 VLESS UUID"""
    raw = f"{user_id}:{settings.subscription_secret_key}"
    md5 = hashlib.md5(raw.encode()).hexdigest()
    return f"{md5[:8]}-{md5[8:12]}-4{md5[13:16]}-{md5[17:20]}-{md5[20:32]}"


def get_user_subscription(user_id: str) -> Optional[dict]:
    """获取用户当前订阅状态"""
    try:
        response = supabase.table("subscriptions").select("*").eq("user_id", user_id).eq("status", "active").execute()
        if response.data:
            sub = response.data[0]
            if datetime.fromisoformat(sub["expires_at"]) > datetime.now():
                return sub
    except Exception:
        pass
    return None


def check_user_exists(email: str) -> Optional[str]:
    """检查用户是否已存在，返回 user_id"""
    try:
        response = supabase.table("users").select("id").eq("email", email).execute()
        if response.data:
            return response.data[0]["id"]
    except Exception:
        pass
    return None


def create_payment_order(user_id: str, plan_id: str) -> dict:
    """创建 Payssion 支付订单"""
    plan = PLANS.get(plan_id)
    if not plan:
        raise ValueError("无效的套餐")

    # 生成订单号
    order_id = f"EDT-{user_id[:8]}-{int(time.time())}"

    # 保存订单到数据库
    expires_at = (datetime.now() + timedelta(days=plan["days"])).isoformat()
    try:
        supabase.table("orders").insert({
            "id": order_id,
            "user_id": user_id,
            "plan_id": plan_id,
            "amount": plan["price"],
            "currency": "CNY",
            "status": "pending",
            "expires_at": expires_at,
        }).execute()
    except Exception as e:
        print(f"创建订单失败: {e}")

    # 调用 Payssion API 创建支付
    payment_data = {
        "api_key": settings.payssion_api_key,
        "merchant_code": settings.payssion_merchant_code,
        "transaction_id": order_id,
        "amount": str(plan["price"]),
        "currency": "CNY",
        "description": f"edgetunnel {plan['name']}",
        "return_url": f"{settings.payssion_callback_url.replace('/payment/callback', '')}/payment/success",
        "notify_url": settings.payssion_callback_url,
    }

    try:
        async with httpx.AsyncClient() as client:
            resp = await client.post(
                "https://www.payssion.com/api/v1/payment/create",
                data=payment_data,
                timeout=10.0
            )
            result = resp.json()
            if result.get("success") and result.get("data", {}).get("payment_url"):
                return {
                    "order_id": order_id,
                    "payment_url": result["data"]["payment_url"],
                }
    except Exception as e:
        print(f"Payssion API 调用失败: {e}")

    # 如果 Payssion 不可用，返回模拟支付链接（开发测试用）
    return {
        "order_id": order_id,
        "payment_url": f"/payment/mock/{order_id}",
    }


# ============================================================
# API 路由
# ============================================================

@app.get("/")
async def root():
    """前端页面入口"""
    return RedirectResponse(url="/index.html")


@app.get("/api/plans")
async def get_plans():
    """获取所有套餐"""
    plans_list = []
    for plan_id, plan in PLANS.items():
        plans_list.append({
            "id": plan_id,
            **plan,
        })
    return {"plans": plans_list}


@app.post("/api/user/register")
async def register_user(email: str = Form(...), password: str = Form(...)):
    """
    注册用户（使用邮箱密码）
    实际认证由 Supabase Auth 处理，此处仅做数据库记录
    """
    # 检查是否已存在
    existing = check_user_exists(email)
    if existing:
        raise HTTPException(status_code=400, detail="用户已存在")

    # 创建 Supabase Auth 用户
    try:
        auth_response = supabase.auth.sign_up({
            "email": email,
            "password": password,
        })
        if auth_response.user:
            # 保存到 users 表
            supabase.table("users").insert({
                "id": auth_response.user.id,
                "email": email,
                "created_at": datetime.now().isoformat(),
            }).execute()
            return {"success": True, "user_id": auth_response.user.id}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

    raise HTTPException(status_code=400, detail="注册失败")


@app.post("/api/user/login")
async def login_user(email: str = Form(...), password: str = Form(...)):
    """用户登录"""
    try:
        auth_response = supabase.auth.sign_in_with_password({
            "email": email,
            "password": password,
        })
        if auth_response.user and auth_response.session:
            return {
                "success": True,
                "user_id": auth_response.user.id,
                "email": auth_response.user.email,
                "access_token": auth_response.session.access_token,
            }
    except Exception as e:
        raise HTTPException(status_code=401, detail="邮箱或密码错误")

    raise HTTPException(status_code=401, detail="登录失败")


@app.get("/api/user/me")
async def get_current_user(request: Request):
    """获取当前登录用户信息"""
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="未登录")

    token = auth_header[7:]
    try:
        user_response = supabase.auth.get_user(token)
        user = user_response.user
        subscription = get_user_subscription(user.id)
        return {
            "user_id": user.id,
            "email": user.email,
            "subscription": subscription,
        }
    except Exception:
        raise HTTPException(status_code=401, detail="Token无效或已过期")


@app.post("/api/payment/create")
async def create_payment(request: Request, plan_id: str = Form(...)):
    """创建支付订单"""
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="未登录")

    token = auth_header[7:]
    try:
        user_response = supabase.auth.get_user(token)
        user = user_response.user
    except Exception:
        raise HTTPException(status_code=401, detail="Token无效")

    try:
        result = await create_payment_order(user.id, plan_id)
        return result
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/payment/callback")
async def payment_callback(request: Request):
    """
    Payssion 支付回调
    https://www.payssion.com/docs/webhooks
    """
    form = await request.form()
    transaction_id = form.get("transaction_id", "")
    status = form.get("status", "")  # pending / completed / failed / expired

    print(f"[支付回调] 订单: {transaction_id}, 状态: {status}")

    if status == "completed":
        try:
            # 更新订单状态
            supabase.table("orders").update({
                "status": "paid",
                "paid_at": datetime.now().isoformat(),
            }).eq("id", transaction_id).execute()

            # 查询订单获取用户和套餐信息
            order_response = supabase.table("orders").select("*").eq("id", transaction_id).execute()
            if order_response.data:
                order = order_response.data[0]
                user_id = order["user_id"]
                plan_id = order["plan_id"]
                expires_at = order["expires_at"]

                # 更新或创建用户订阅
                existing_sub = supabase.table("subscriptions").select("id").eq("user_id", user_id).eq("status", "active").execute()
                if existing_sub.data:
                    # 累加时间
                    current_sub = supabase.table("subscriptions").select("expires_at").eq("user_id", user_id).eq("status", "active").execute()
                    if current_sub.data:
                        old_expires = datetime.fromisoformat(current_sub.data[0]["expires_at"])
                        new_expires = max(old_expires, datetime.now()) + timedelta(days=PLANS[plan_id]["days"])
                        supabase.table("subscriptions").update({
                            "expires_at": new_expires.isoformat(),
                            "plan_id": plan_id,
                            "updated_at": datetime.now().isoformat(),
                        }).eq("user_id", user_id).eq("status", "active").execute()
                else:
                    supabase.table("subscriptions").insert({
                        "user_id": user_id,
                        "plan_id": plan_id,
                        "status": "active",
                        "expires_at": expires_at,
                        "created_at": datetime.now().isoformat(),
                    }).execute()

            return JSONResponse({"success": True})
        except Exception as e:
            print(f"[支付回调处理失败] {e}")
            return JSONResponse({"success": False, "error": str(e)}, status_code=500)

    return JSONResponse({"success": True})


@app.get("/subscription/{token}")
async def get_subscription(token: str, request: Request):
    """
    获取订阅内容（供客户端使用）
    用户通过此链接获取其专属的代理节点配置
    """
    # 验证 token 并获取用户
    try:
        # token 格式: base64(user_id:date_hash)
        import base64
        decoded = base64.b64decode(token).decode()
        user_id, date_hash = decoded.split(":")
        expected_hash = hashlib.sha256(f"{user_id}:{settings.subscription_secret_key}".encode()).hexdigest()[:8]
        if date_hash != expected_hash:
            raise HTTPException(status_code=403, detail="订阅链接无效或已过期")
    except Exception:
        raise HTTPException(status_code=403, detail="订阅链接无效")

    # 检查用户订阅是否有效
    subscription = get_user_subscription(user_id)
    if not subscription:
        raise HTTPException(status_code=403, detail="您还没有订阅或订阅已过期")

    # 生成 VLESS 配置
    vless_uuid = generate_vless_uuid(user_id)
    base_url = settings.edgetunnel_base_url

    # 生成 Clash 格式订阅
    clash_config = f"""# edgetunnel 订阅配置
# 过期时间: {subscription['expires_at']}
# 套餐: {PLANS.get(subscription['plan_id'], {}).get('name', 'Unknown')}

proxies:
  - name: "CF-最优节点"
    type: vless
    server: {base_url.replace('https://', '')}
    port: 443
    uuid: {vless_uuid}
    network: ws
    tls: true
    sni: {base_url.replace('https://', '')}
    skip-cert-verify: true
    udp: true
    ws-opts:
      path: "/?ed=2048"
      headers:
        Host: {base_url.replace('https://', '')}

proxy-groups:
  - name: "🚀 节点选择"
    type: select
    proxies:
      - "CF-最优节点"

rules:
  - GEOIP,CN,DIRECT
  - MATCH,🚀 节点选择
"""

    # 同时生成原始 VLESS 链接
    vless_url = f"vless://{vless_uuid}@{base_url.replace('https://', '')}:443?encryption=none&flow=xtls-rprx-vision&security=tls&sni={base_url.replace('https://', '')}&fp=chrome&type=ws&path=/?ed=2048#edgetunnel"

    return JSONResponse({
        "subscription": subscription,
        "plan": PLANS.get(subscription["plan_id"], {}),
        "vless_url": vless_url,
        "clash_config": clash_config,
        "clash_meta": clash_config,
    })


@app.get("/api/subscription/link")
async def get_subscription_link(request: Request):
    """获取当前用户的订阅链接"""
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="未登录")

    token = auth_header[7:]
    try:
        user_response = supabase.auth.get_user(token)
        user = user_response.user
    except Exception:
        raise HTTPException(status_code=401, detail="Token无效")

    # 检查订阅状态
    subscription = get_user_subscription(user.id)
    if not subscription:
        return {
            "has_subscription": False,
            "message": "您还没有订阅",
        }

    # 生成订阅链接
    import base64
    date_hash = hashlib.sha256(f"{user.id}:{settings.subscription_secret_key}".encode()).hexdigest()[:8]
    subscribe_token = base64.b64encode(f"{user.id}:{date_hash}".encode()).decode()
    subscribe_url = f"{settings.payssion_callback_url.replace('/payment/callback', '')}/subscription/{subscribe_token}"

    return {
        "has_subscription": True,
        "subscription": subscription,
        "plan": PLANS.get(subscription["plan_id"], {}),
        "subscribe_url": subscribe_url,
        "expires_at": subscription["expires_at"],
    }


@app.get("/payment/success")
async def payment_success():
    """支付成功页面"""
    return HTMLResponse("""
    <!DOCTYPE html>
    <html lang="zh">
    <head>
        <meta charset="UTF-8">
        <title>支付成功 - edgetunnel</title>
        <style>
            body { font-family: system-ui; display: flex; align-items: center; justify-content: center; min-height: 100vh; margin: 0; background: #0f172a; color: #e2e8f0; }
            .card { background: #1e293b; border-radius: 16px; padding: 48px; text-align: center; max-width: 480px; }
            .icon { font-size: 64px; margin-bottom: 16px; }
            h1 { color: #4ade80; margin-bottom: 16px; }
            p { color: #94a3b8; margin-bottom: 24px; }
            a { background: #3b82f6; color: white; padding: 12px 32px; border-radius: 8px; text-decoration: none; display: inline-block; }
            a:hover { background: #2563eb; }
        </style>
    </head>
    <body>
        <div class="card">
            <div class="icon">✅</div>
            <h1>支付成功！</h1>
            <p>您的订阅已激活，请前往控制台获取订阅链接</p>
            <a href="/index.html">前往控制台</a>
        </div>
    </body>
    </html>
    """)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
