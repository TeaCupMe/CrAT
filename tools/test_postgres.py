"""Run tests in a disposable, password-protected loopback PostgreSQL cluster."""

import argparse
import os
import secrets
import shutil
import socket
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory


def run_tests(url: str, full: bool) -> int:
    cli = Path(sys.executable).with_name("crat-db.exe" if os.name == "nt" else "crat-db")
    for action in ("upgrade", "current"):
        subprocess.run([str(cli), action], check=True, env={**os.environ, "CRAT_DATABASE_URL": url})
    targets = [] if full else ["tests/integration/test_postgres.py"]
    # Tests also invoke installed entry points when Python is run without activation.
    path = os.pathsep.join((str(cli.parent), os.environ.get("PATH", "")))
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "--tb=short", *targets],
        env={**os.environ, "PATH": path, "CRAT_TEST_DATABASE_URL": url},
    ).returncode


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--bin", type=Path, help="Directory containing initdb and pg_ctl")
    source.add_argument(
        "--service",
        action="store_true",
        help="Migrate and test a disposable CRAT_TEST_DATABASE_URL",
    )
    parser.add_argument("--all", action="store_true", help="Run the full Python suite")
    args = parser.parse_args()
    if args.service:
        url = os.getenv("CRAT_TEST_DATABASE_URL")
        if not url:
            parser.error("--service requires CRAT_TEST_DATABASE_URL")
        return run_tests(url, args.all)
    installed = shutil.which("initdb")
    if not args.bin and not installed:
        parser.error("Укажите --bin с путём к каталогу PostgreSQL bin")
    binaries = Path(args.bin) if args.bin else Path(str(installed)).parent
    suffix = ".exe" if os.name == "nt" else ""
    with TemporaryDirectory(prefix="crat-pg-") as temp:
        base = Path(temp)
        data = base / "data"
        password = secrets.token_hex(24)
        password_file = base / "password"
        password_file.write_text(password + "\n", encoding="ascii")
        initdb = str(binaries / ("initdb" + suffix))
        control = [str(binaries / ("pg_ctl" + suffix)), "-D", str(data)]
        subprocess.run(
            [
                initdb,
                "-D",
                str(data),
                "--no-locale",
                "-E",
                "UTF8",
                "-U",
                "crat",
                "--auth=scram-sha-256",
                "--pwfile",
                str(password_file),
            ],
            check=True,
        )
        password_file.unlink()
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        log = base / "postgres.log"
        options = f"-h 127.0.0.1 -p {port}"
        if os.name != "nt":
            options += " -c unix_socket_directories="
        try:
            subprocess.run([*control, "-l", str(log), "-o", options, "-w", "start"], check=True)
            url = f"postgresql://crat:{password}@127.0.0.1:{port}/postgres"
            return run_tests(url, args.all)
        except subprocess.CalledProcessError:
            if log.exists():
                print(log.read_text(encoding="utf8", errors="replace"), file=sys.stderr)
            raise
        finally:
            if (data / "postmaster.pid").exists():
                subprocess.run([*control, "-m", "fast", "-w", "stop"], check=True)


if __name__ == "__main__":
    sys.exit(main())
