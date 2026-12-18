from importlib.metadata import version
from subprocess import run


def test_installed_runner_reports_version_without_hardware() -> None:
    result = run(["crat-runner", "--version"], capture_output=True, text=True, check=True)
    assert result.stdout.strip() == version("crat-runner")
