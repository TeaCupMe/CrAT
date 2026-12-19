"""No Docker access. Deliberately exercise stale releases with all services running."""

import json
from pathlib import Path
from unittest.mock import patch

import pytest
from deploy import check_release as audit


def test_source_fingerprint(tmp_path: Path) -> None:
    path = tmp_path / "logic.py"
    path.write_bytes(b"line1\r\nline2\r\n")
    previous = audit.fingerprint(tmp_path)
    path.write_bytes(b"line1\nline2\n")
    assert audit.fingerprint(tmp_path) == previous
    path.rename(tmp_path / "other.py")
    assert audit.fingerprint(tmp_path) != previous
    path.write_bytes(b"different\n")
    assert audit.fingerprint(tmp_path) != previous


def fixture(*args: str, source: str = "", stale: str = "") -> str:
    images = {name: {"image": f"{name}:local"} for name in audit.CORE + audit.OPTIONAL}
    if "config" in args:
        return json.dumps({"services": images})
    if "--services" in args:
        return "\n".join(audit.CORE + ("virtual-runner",))
    if "ps" in args:
        return args[-1]
    if "inspect" in args:
        if args[0] == "container" and stale == args[-1]:
            return "sha256:obsolete"
        return "sha256:prepared"
    if args[-1] == "php":
        assert args[-3:] == ("www-data", "moodle", "php")
        assert "isReadable" in source and "versiondisk" in source
        php = (audit.PLUGIN / "version.php").read_text(encoding="utf8")
        target = php.split("$plugin->version = ")[1].split(";")[0]
        return json.dumps([target, target if stale != "plugin" else None])
    assert "exec" in args and "--inside-api" in args and "get_current_heads" in source
    return json.dumps({"migration": "0026", "packages": dict.fromkeys(audit.PACKAGES, "source")})


@pytest.mark.parametrize("service", audit.CORE + ("virtual-runner",))
def test_container_left_behind(service: str) -> None:
    with (
        patch.object(
            audit, "docker", side_effect=lambda *a, **kw: fixture(*a, stale=service, **kw)
        ),
        pytest.raises(ValueError, match=service + " uses a different image"),
    ):
        audit.check()


def test_tag_without_rebuild() -> None:
    with patch.object(audit, "docker", side_effect=fixture):
        with patch.object(audit, "fingerprint", return_value="source"):
            audit.check()
        with (
            patch.object(audit, "fingerprint", return_value="edited"),
            pytest.raises(ValueError, match="crat_server"),
        ):
            audit.check()


def test_moodle_plugin_missing_even_with_matching_image() -> None:
    with (
        patch.object(
            audit, "docker", side_effect=lambda *a, **kw: fixture(*a, stale="plugin", **kw)
        ),
        patch.object(audit, "fingerprint", return_value="source"),
        pytest.raises(ValueError, match="local_cratprobe"),
    ):
        audit.check()
