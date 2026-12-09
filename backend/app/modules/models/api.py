import os

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from app.modules.models import cuda
from app.modules.operations import technical_logs

technical_logs.configure_logging("model")

app = FastAPI(title="CXO 本地模型服务")

if os.environ.get("CXO_MODEL_RUNTIME") == "1":
    from app.modules.models.local_api import router

    app.include_router(router)


@app.get("/health/ready")
def readiness():
    gpu_required = os.environ.get("CXO_REQUIRE_GPU", "0") == "1"
    devices = cuda.visible_device_count() if gpu_required else 0
    ready = not gpu_required or devices > 0
    return JSONResponse(
        {
            "status": "ok" if ready else "unavailable",
            "accelerator": "cuda" if gpu_required else "cpu",
            "cuda_devices": devices,
        },
        status_code=200 if ready else 503,
    )


technical_logs.install_http_logging(app, "model")
