from importlib.metadata import version

from fastapi import FastAPI

from crat_contracts.health import HealthResponse
from crat_contracts.rest import API_PREFIX, SUPPORTED, ApiVersions

from .catalog import Json, describe
from .lms_http import router as lms_router
from .rest import install_rest, public_responses
from .runner_http import router as runner_router
from .staff_access import router
from .staff_benches import router as benches_router
from .staff_content import router as content_router
from .staff_measurements import router as measurements_router
from .staff_queue import router as queue_router
from .staff_recalculations import router as recalculations_router
from .staff_retention import router as retention_router
from .staff_trials import router as trials_router


class Server(FastAPI):
    def openapi(self) -> Json:
        if self.openapi_schema is None:
            self.openapi_schema = describe(super().openapi(), planned=False)
        return self.openapi_schema


app = Server(title="CrAT API", version=version("crat-server"))
install_rest(app)
app.include_router(router)
app.include_router(benches_router)
app.include_router(queue_router)
app.include_router(content_router)
app.include_router(trials_router)
app.include_router(retention_router)
app.include_router(measurements_router)
app.include_router(recalculations_router)
app.include_router(lms_router)
app.include_router(runner_router)


@app.get(API_PREFIX + "/system/health", tags=["system"], responses=public_responses())
def health() -> HealthResponse:
    return HealthResponse(service="crat-api", status="ok")


@app.get(
    API_PREFIX + "/system/versions",
    tags=["system"],
    operation_id="getApiVersions",
    responses=public_responses(),
)
def versions() -> ApiVersions:
    return SUPPORTED
