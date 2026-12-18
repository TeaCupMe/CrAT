from importlib.metadata import version

from fastapi import FastAPI

from crat_contracts.health import HealthResponse
from crat_contracts.rest import API_PREFIX, SUPPORTED, ApiVersions

from .rest import install_rest, public_responses

app = FastAPI(title="CrAT API", version=version("crat-server"))
install_rest(app)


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
