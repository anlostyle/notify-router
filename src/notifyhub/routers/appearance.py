from fastapi import APIRouter, Body, Depends, File, HTTPException, UploadFile
from fastapi.responses import FileResponse

_BACKGROUND_ERROR_MESSAGES = {
    "background image must be no larger than 5 MB": "背景图不能超过 5 MB",
    "background must be a PNG, JPEG, WebP, GIF or AVIF image": "背景图必须是 PNG、JPEG、WebP、GIF 或 AVIF 格式",
}


def build_appearance_router(ctx) -> APIRouter:
    """构建外观配置与背景图库的公开与管理路由。"""
    router = APIRouter()

    @router.get("/api/appearance", include_in_schema=False)
    def public_appearance():
        return ctx.store.appearance

    @router.get("/api/appearance/background/{filename}", include_in_schema=False)
    def appearance_background(filename: str):
        path = ctx.store.appearance_background_path(filename)
        if not path:
            raise HTTPException(404, "背景图不存在")
        return FileResponse(path, headers={"Cache-Control": "public, max-age=31536000, immutable"})

    @router.get("/api/admin/appearance", dependencies=[Depends(ctx.auth.admin_auth)])
    def admin_appearance():
        return ctx.store.appearance

    @router.put("/api/admin/appearance", dependencies=[Depends(ctx.auth.admin_auth)])
    def save_admin_appearance(payload: dict = Body(...)):
        try:
            return ctx.store.save_appearance(payload)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @router.post("/api/admin/appearance/backgrounds", dependencies=[Depends(ctx.auth.admin_auth)])
    async def upload_admin_background(background: UploadFile = File(...)):
        content = await background.read(5 * 1024 * 1024 + 1)
        try:
            return ctx.store.save_appearance_background(content)
        except ValueError as exc:
            raise HTTPException(400, _BACKGROUND_ERROR_MESSAGES.get(str(exc), str(exc))) from exc
        finally:
            await background.close()

    @router.delete("/api/admin/appearance/backgrounds/{filename}", dependencies=[Depends(ctx.auth.admin_auth)])
    def delete_admin_background(filename: str):
        try:
            return ctx.store.delete_appearance_background(filename)
        except FileNotFoundError as exc:
            raise HTTPException(404, "背景图不存在") from exc
        except ValueError as exc:
            raise HTTPException(400, "背景图名称无效") from exc

    return router
