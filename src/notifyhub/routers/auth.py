import hmac
import os

from fastapi import APIRouter, Cookie, Depends, HTTPException, Request, Response

from ..auth import LoginRequest, PasswordChangeRequest, SESSION_COOKIE
from ..store import enabled


def build_auth_router(ctx) -> APIRouter:
    """构建管理后台登录、登出、会话状态与密码修改路由。"""
    router = APIRouter(prefix="/api/admin")

    @router.post("/login")
    def admin_login(payload: LoginRequest, response: Response, request: Request):
        client = request.client.host if request.client else "unknown"
        if ctx.auth.login_blocked(client):
            raise HTTPException(429, "登录尝试过多，请5分钟后重试", headers={"Retry-After": "300"})
        if not ctx.auth.valid_admin(payload.username, payload.password):
            ctx.auth.login_failed(client)
            raise HTTPException(401, "用户名或密码错误")
        ctx.auth.login_succeeded(client)
        response.set_cookie(
            SESSION_COOKIE,
            ctx.auth.session_token(payload.username),
            max_age=86400 * 30,
            httponly=True,
            samesite="lax",
            secure=enabled(os.environ.get("COOKIE_SECURE", "0")),
        )
        return {
            "authenticated": True,
            "username": payload.username,
            "password_change_required": ctx.auth.password_change_required(),
        }

    @router.post("/logout")
    def admin_logout(response: Response):
        response.delete_cookie(SESSION_COOKIE)
        return {"authenticated": False}

    @router.get("/session")
    def admin_session(notify_session: str | None = Cookie(default=None)):
        return {
            "authenticated": ctx.auth.valid_session(notify_session),
            "username": ctx.auth.admin_user(),
            "password_change_required": ctx.auth.password_change_required(),
        }

    @router.post("/password", dependencies=[Depends(ctx.auth.admin_auth)])
    def change_admin_password(payload: PasswordChangeRequest):
        if not ctx.auth.valid_admin(ctx.auth.admin_user(), payload.current_password):
            raise HTTPException(400, "当前密码错误")
        if len(payload.new_password) < 8:
            raise HTTPException(400, "新密码至少需要 8 个字符")
        if payload.new_password != payload.confirm_password:
            raise HTTPException(400, "两次输入的新密码不一致")
        if hmac.compare_digest(payload.current_password, payload.new_password):
            raise HTTPException(400, "新密码不能与当前密码相同")
        ctx.auth.persist_admin_password(payload.new_password)
        ctx.auth.login_failures.clear()
        return {
            "code": 0,
            "message": "管理员密码已更新",
            "password_change_required": False,
            "session_invalidated": True,
        }

    return router
