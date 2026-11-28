from contextlib import asynccontextmanager
from pathlib import Path
from fastapi import FastAPI
from fastapi.responses import FileResponse
from app import models  # noqa: F401
from app.core.config import settings
from app.core.db import Base, engine
from app.core.redis import create_arq_pool
from app.modules.channels.widget import router as widget_router
from app.modules.routing.router import router as routing_router

DEMO_FILE = Path(__file__).resolve().parent / "static" / "widget-demo.html"


@asynccontextmanager
async def lifespan(app: FastAPI):
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    app.state.arq_pool = await create_arq_pool()
    try:
        yield
    finally:
        if app.state.arq_pool is not None:
            await app.state.arq_pool.aclose()
        await engine.dispose()


app = FastAPI(title=settings.APP_NAME, lifespan=lifespan)
app.include_router(widget_router, prefix="/api/v1/webhooks")
app.include_router(routing_router, prefix="/api/v1")


@app.get("/demo")
async def serve_demo():
    return FileResponse(DEMO_FILE)


@app.get("/health")
async def health_check():
    return {
        "status": "ok",
        "service": settings.APP_NAME,
        "redis_connected": app.state.arq_pool is not None,
    }