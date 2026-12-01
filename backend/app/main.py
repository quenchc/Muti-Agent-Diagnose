from fastapi import FastAPI

from app.modules.operations.health import router

app = FastAPI(title="CXO 诊断智能体 API")
app.include_router(router)
