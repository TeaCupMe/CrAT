from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from crat_runner import pa1_trial
from crat_runner.jlink_program import END, ORIGIN
from crat_runner.pa1_exchange import IMAGE


def approval() -> dict[str, Any]:
    now = datetime.now(UTC)
    return {
        "schema": "crat.blackpill.pa1.trial/1",
        "decision": "PROGRAM_AND_TEST_64K",
        "engineer": "owner",
        "pcb": "WeAct V3.0",
        "target": "STM32F411CEU6",
        "wiring": "SWD_NRST_USART1_PA1_1K_BCM27",
        "exclusive": True,
        "bootloader_absent": True,
        "common_ground_levels_no_backfeed": True,
        "valid_from": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "valid_until": (now + timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "kit_id": str(uuid4()),
        "target_id": str(uuid4()),
        "request_id": str(uuid4()),
        "role": "reference",
        **{
            f"{key}_sha256": "a" * 64
            for key in ("uid", "options", "host", "jlink", "cp2102", "openocd", "image")
        },
    }


def test_single_trial_window() -> None:
    raw = approval()
    grant = pa1_trial.Approval.model_validate(raw, strict=True)
    permit = grant.permit(UUID(raw["request_id"]))
    assert (permit.flash_start, permit.flash_end_exclusive) == (ORIGIN, END)
    assert END - ORIGIN == 65536
    with pytest.raises(PermissionError, match="wrong_request"):
        grant.permit(uuid4())


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("exclusive", False),
        ("exclusive", 1),
        ("bootloader_absent", False),
        ("common_ground_levels_no_backfeed", False),
        ("valid_until", "2000-01-01T00:00:00Z"),
        ("valid_until", "2099-01-01T00:00:00Z"),
        ("decision", "ALLOW_H2_READ_ONLY"),
        ("request_id", str(UUID(int=0))),
        ("role", "fake"),
        ("flash_start", ORIGIN),
        ("pcb", "V2.0"),
        ("image_sha256", ""),
    ],
)
def test_unsafe_trial(key: str, value: object) -> None:
    raw = approval()
    raw[key] = value
    with pytest.raises((PermissionError, ValidationError)):
        pa1_trial.Approval.model_validate(raw, strict=True).permit(UUID(raw["request_id"]))


def test_moodle_grant_is_bound_to_one_attempt_and_image() -> None:
    raw = approval()
    attempt = UUID(raw["request_id"])
    raw.update(image_sha256=IMAGE)
    local = pa1_trial.Approval.model_validate(raw, strict=True)
    with pytest.raises(PermissionError, match="moodle_approval_required"):
        local.permit(attempt, moodle=True)
    raw.update(decision="RUN_MOODLE_REFERENCE_64K")
    remote = pa1_trial.Approval.model_validate(raw, strict=True)
    assert remote.permit(attempt, moodle=True).request_id == attempt
    with pytest.raises(PermissionError, match="local_approval_required"):
        remote.permit(attempt)
    with pytest.raises(PermissionError, match="wrong_request"):
        remote.permit(uuid4(), moodle=True)
    for change in ({"role": "partial"}, {"image_sha256": "b" * 64}):
        with pytest.raises(PermissionError, match="moodle_approval_required"):
            remote.model_copy(update=change).permit(attempt, moodle=True)


def test_partial_assignment_cannot_reach_devices() -> None:
    with pytest.raises(PermissionError, match="local_only"):
        pa1_trial.trial(uuid4(), image=b"untrusted")
    with pytest.raises(PermissionError, match="incomplete_job"):
        pa1_trial.trial(uuid4(), run_id=uuid4())
