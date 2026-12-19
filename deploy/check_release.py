"""Read-only cross-check of the working tree, Compose containers and migrated database."""

import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
CORE = ("api", "worker", "scheduler", "moodle", "cron", "web")
OPTIONAL = ("demo-worker", "virtual-runner")
PLUGIN = HERE.parent / "integrations/moodle/probe/local_cratprobe"
PLUGIN_CHECK = r"""<?php
define('CLI_SCRIPT', true);
require '/var/www/html/config.php';
$plugin = core_plugin_manager::instance()->get_plugin_info('local_cratprobe');
if (!$plugin || $plugin->get_status() !== 'uptodate') {
    exit(1);
}
$root = $CFG->dirroot . '/local/cratprobe';
$files = new RecursiveIteratorIterator(new RecursiveDirectoryIterator($root));
foreach ($files as $file) {
    if ($file->isFile() && !$file->isReadable()) {
        exit(1);
    }
}
echo json_encode([(string)$plugin->versiondb, (string)$plugin->versiondisk]);
"""
PACKAGES = {
    "crat_server": "apps/server",
    "crat_runner": "apps/runner",
    "crat_contracts": "packages/contracts",
    "crat_scenario": "packages/scenario",
}


def fingerprint(root: Path) -> str:
    """Include names and content. Git may supply CRLF on Windows and LF on the Pi."""
    entries = []
    for path in root.rglob("*"):
        if path.is_file() and path.suffix in {".py", ".json"}:
            data = path.read_bytes().replace(b"\r\n", b"\n")
            entries.append((path.relative_to(root).as_posix(), hashlib.sha256(data).hexdigest()))
    if not entries:
        raise ValueError("Package sources unavailable")
    return hashlib.sha256(json.dumps(sorted(entries)).encode()).hexdigest()


def inside_api() -> None:
    from importlib import import_module

    from alembic.runtime.migration import MigrationContext
    from alembic.script import ScriptDirectory

    from crat_server.database import database, migration_config

    with database().connect() as db:
        actual = MigrationContext.configure(db).get_current_heads()
        target = ScriptDirectory.from_config(migration_config(db)).get_heads()
        if len(target) != 1 or tuple(target) != actual:
            raise ValueError("Migration required")
    hashes = {name: fingerprint(Path(import_module(name).__file__).parent) for name in PACKAGES}
    print(json.dumps({"packages": hashes, "migration": actual[0]}))


def docker(*args: str, source: str = "") -> str:
    # Config is parsed in memory only. Never print Compose environment or inspect JSON.
    return subprocess.run(
        ["docker", *args],
        cwd=HERE,
        input=source,
        capture_output=True,
        check=True,
        timeout=60,
        text=True,
        encoding="utf8",
    ).stdout.strip()


def check() -> None:
    compose = ("compose", "--profile", "virtual", "--profile", "demo")
    services = json.loads(docker(*compose, "config", "--format", "json"))["services"]
    active = set(docker(*compose, "ps", "--services", "--status", "running").splitlines())
    images: dict[str, str] = {}
    for name in CORE + OPTIONAL:
        if name not in active:
            if name in OPTIONAL:
                continue
            raise ValueError(f"{name} is not running")
        ref = services[name]["image"]
        if ref not in images:
            images[ref] = docker("image", "inspect", "--format", "{{.Id}}", ref)
        containers = docker(*compose, "ps", "-q", name).splitlines()
        if not containers:
            raise ValueError(f"{name} stopped during verification")
        for cid in containers:
            running = docker("container", "inspect", "--format", "{{.Image}}", cid)
            if not running or images[ref] != running:
                raise ValueError(f"{name} uses a different image from {ref}")
        print(f"OK {name} {ref} {images[ref][7:19]}")
    source = Path(__file__).read_text("utf8")
    report = json.loads(
        docker(*compose, "exec", "-T", "api", "python", "-B", "-", "--inside-api", source=source)
    )
    for name, package in PACKAGES.items():
        local = fingerprint(HERE.parent / package / "src" / name)
        if local != report["packages"].get(name):
            raise ValueError(f"{name} in API differs from checkout")
    print("OK package sources, Alembic", report["migration"])
    version = re.search(
        r"^\$plugin->version\s*=\s*([0-9]+);", (PLUGIN / "version.php").read_text("utf8"), re.M
    )
    if not version:
        raise ValueError("Missing local_cratprobe version")
    try:
        installed = docker(
            *compose, "exec", "-T", "--user", "www-data", "moodle", "php", source=PLUGIN_CHECK
        )
        if json.loads(installed) != [version[1], version[1]]:
            raise ValueError("local_cratprobe version mismatch")
    except (subprocess.SubprocessError, json.JSONDecodeError):
        raise ValueError("Check local_cratprobe permissions and Moodle upgrade") from None
    print("OK local_cratprobe files readable by www-data, Moodle version", version[1])


if __name__ == "__main__":
    if sys.argv[1:] == ["--inside-api"]:
        inside_api()
    elif sys.argv[1:]:
        raise SystemExit("Usage: python3 deploy/check_release.py")
    else:
        try:
            check()
        except subprocess.SubprocessError:
            raise SystemExit("Docker or database verification failed. Check migrations.") from None
        except (KeyError, json.JSONDecodeError, OSError):
            raise SystemExit("Missing release files or Docker metadata") from None
        except ValueError as error:
            raise SystemExit(str(error)) from None
