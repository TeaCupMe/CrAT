"""Compare the exported v1 catalogue with the independently reviewed wire signatures."""

import argparse
import json
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from typing import Any, cast

from tools.export_contracts import export

BASELINE = Path(__file__).resolve().parents[1] / "tests/compatibility/v1.json"
type Json = dict[str, Any]
type Signatures = dict[str, str]


def canonical(value: Any, key: str = "") -> Any:
    if isinstance(value, dict):
        # Keep properties named "title", "description", etc. (their values are schemas).
        return {
            name: canonical(item, name)
            for name, item in cast(Json, value).items()
            if not (
                isinstance(item, str)
                and name in {"title", "description", "summary", "x-implementation-status"}
            )
        }
    if isinstance(value, list):
        items = [canonical(item) for item in cast(list[Any], value)]
        if key in {"required", "enum", "parameters", "oneOf", "anyOf", "allOf"}:
            return sorted(items, key=lambda item: json.dumps(item, sort_keys=True))
        return items
    return value


def fingerprint(value: Any) -> str:
    data = json.dumps(canonical(value), sort_keys=True, separators=(",", ":"), allow_nan=False)
    return sha256(data.encode()).hexdigest()


def _runner_v10(path: str, operation: Json) -> Json | None:
    """Project only the reviewed, additive X-Runner-Protocol request-header change."""
    if not path.startswith("/api/v1/runner/"):
        return None
    original = deepcopy(operation)
    for header in original.get("parameters", []):
        if header.get("in") == "header" and header.get("name") == "X-Runner-Protocol":
            schema = header.get("schema", {})
            if schema.get("enum") in (["1.0", "1.1"], ["1.1", "1.0"]):
                schema["enum"] = ["1.0"]
                return original
    return None


def signatures(documents: dict[str, Json]) -> Signatures:
    result = {
        name: fingerprint(document)
        for name, document in documents.items()
        if name != "openapi.json"
    }
    api = documents["openapi.json"]
    result["openapi"] = fingerprint(
        {key: value for key, value in api.items() if key not in {"info", "paths", "components"}}
    )
    for group, definitions in api["components"].items():
        for name, definition in definitions.items():
            result[f"components/{group}/{name}"] = fingerprint(definition)
    for path, operations in api["paths"].items():
        for method, operation in operations.items():
            key = "operation/" + operation["operationId"]
            if key in result:
                raise ValueError(f"Duplicate {key}")
            legacy = _runner_v10(path, operation)
            if legacy is not None:
                # Keep the entire expanded wire definition under its own independent signature.
                result["runner-1.1/" + key] = fingerprint([method, path, operation])
            result[key] = fingerprint([method, path, legacy or operation])
    return result


def differences(previous: Signatures, current: Signatures) -> list[str]:
    return [
        f"{'changed' if name in current else 'removed'}: {name}"
        for name in sorted(previous)
        if current.get(name) != previous[name]
    ]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate", action="store_true", help="Print signatures for review")
    parser.add_argument("--base", type=Path, help="Also enforce the target branch's v1 signatures")
    args = parser.parse_args()
    current = signatures(export())
    if args.candidate:
        print(json.dumps(current, indent=2, sort_keys=True))
        return 0
    previous: Signatures = json.loads(BASELINE.read_bytes())
    changes = differences(previous, current)
    if args.base:
        changes.extend(differences(json.loads(args.base.read_bytes()), previous))
    if changes:
        print("Incompatible v1 contract. See docs/compatibility.md", *changes, sep="\n")
        return 1
    additions = sorted(current.keys() - previous.keys())
    if additions:
        print("Review new v1 signatures. See docs/compatibility.md", *additions, sep="\n")
        return 1
    print(f"Verified {len(previous)} v1 signatures")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
