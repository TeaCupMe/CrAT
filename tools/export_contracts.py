"""Export the contract catalog without mounting future endpoints."""

import json

from crat_server.catalog import DOCUMENTS, INTERNAL_DOCUMENTS, Json, describe
from crat_server.main import app


def openapi_document() -> Json:
    return describe(app.openapi(), planned=True)


def export() -> dict[str, Json]:
    documents = {
        f"{model.__name__}.schema.json": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            **model.model_json_schema(mode="validation"),
        }
        for model in (*DOCUMENTS, *INTERNAL_DOCUMENTS)
    }
    return {**documents, "openapi.json": openapi_document()}


if __name__ == "__main__":
    print(json.dumps(export(), sort_keys=True, allow_nan=False))
