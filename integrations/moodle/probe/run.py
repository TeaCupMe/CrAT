"""Run M1/M2 in an unconfigured Moodle archive and disposable PostgreSQL cluster."""

import argparse
import os
import secrets
import shutil
import socket
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

HERE = Path(__file__).resolve().parent


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--php", type=Path, required=True)
    parser.add_argument("--bin", type=Path, required=True)
    args = parser.parse_args()
    root = args.root.resolve()
    php = args.php.resolve()
    pg = args.bin.resolve()
    config = root / "config.php"
    plugin = root / "public/local/cratprobe"
    if (
        config.exists()
        or config.is_symlink()
        or plugin.exists()
        or plugin.resolve() != plugin
        or not (root / "vendor/autoload.php").exists()
        or not (root / "admin/cli/install_database.php").is_file()
    ):
        parser.error("Expected a clean Moodle checkout with Composer dependencies")
    with TemporaryDirectory(prefix="crat-moodle-") as name:
        base = Path(name)
        data = base / "postgres"
        moodledata = base / "data"
        moodledata.mkdir()
        password = secrets.token_hex(24)
        pw = base / "password"
        pw.write_text(password + "\n", encoding="ascii")
        subprocess.run(
            [
                pg / "initdb",
                "-D",
                data,
                "--no-locale",
                "-E",
                "UTF8",
                "-U",
                "crat",
                "--auth=scram-sha-256",
                "--pwfile",
                pw,
            ],
            check=True,
            stdout=subprocess.DEVNULL,
        )
        pw.unlink()
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = str(sock.getsockname()[1])
        options = f"-h 127.0.0.1 -p {port}"
        if os.name == "nt":
            options += " -c unix_socket_directories="
        control = [pg / "pg_ctl", "-D", data, "-w"]
        env = dict(
            os.environ,
            CRAT_MOODLE_PORT=port,
            CRAT_MOODLE_PASSWORD=password,
            CRAT_MOODLE_DATA=moodledata.as_posix(),
            PATH=str(php.parent) + os.pathsep + os.environ["PATH"],
        )
        installed = False
        configured = False
        try:
            subprocess.run([*control, "-l", base / "db.log", "-o", options, "start"], check=True)
            shutil.copytree(HERE / "local_cratprobe", plugin)
            installed = True
            with config.open("xb") as handle:
                configured = True
                handle.write((HERE / "config.php").read_bytes())
            result = subprocess.run(
                [
                    php,
                    root / "admin/cli/install_database.php",
                    "--agree-license",
                    "--adminpass=" + secrets.token_hex(20) + "Aa2!",
                    "--adminemail=admin@example.invalid",
                    "--fullname=CrAT",
                    "--shortname=CrAT",
                ],
                cwd=root,
                env=env,
                capture_output=True,
            )
            print(
                (result.stdout + result.stderr).decode("utf8", "replace")[-1600:]
                if result.returncode
                else "Moodle installed",
                flush=True,
            )
            if result.returncode:
                raise SystemExit(result.returncode)
            subprocess.run([php, HERE / "probe.php", root], env=env, cwd=root, check=True)
        finally:
            if (data / "postmaster.pid").exists():
                subprocess.run([*control, "-m", "fast", "stop"], check=True)
            if configured:
                config.unlink(missing_ok=True)
            if (
                installed
                and plugin.is_dir()
                and plugin.resolve() == root / "public/local/cratprobe"
            ):
                shutil.rmtree(plugin)


if __name__ == "__main__":
    main()
