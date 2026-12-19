"""No hardware. Exercise the untimed PA1 boundary separately from general timing analysis."""

import pytest
from tests.integration.test_uart_blocks import synthetic_capture

from crat_server import pa1
from crat_server.analysis.pa1_functional import analyze_pa1


@pytest.mark.parametrize(
    "fault", ["loss", "short", "stale", "mismatch", "wrong_tx", "missing", "failed"]
)
def test_pa1_functional_rejects_partial_or_unrelated_data(fault: str) -> None:
    report, _, lab = synthetic_capture()
    report.image_sha256 = pa1.IMAGE
    data = report.to_dict()
    assert analyze_pa1(lab, data).status == "ok"
    readings = {s["measurement"]: s["reading"] for s in data["steps"] if s["measurement"]}
    if fault == "loss":
        readings["first_on.trace"]["quality"]["complete"] = False
    if fault == "short":
        readings["first_on.trace"]["end_ns"] = readings["first_on.sample"]["end_ns"]
    if fault == "stale":
        readings["first_on.reply"]["start_ns"] = readings["first_on.tx"]["end_ns"]
    if fault == "mismatch":
        readings["first_on.sample"]["value"] = False
    if fault == "wrong_tx":
        readings["first_on.tx"]["data_hex"] = b"OFF\r\n".hex()
    if fault == "missing":
        data["steps"].pop()
    if fault == "failed":
        data["status"] = "technical_error"
    result = analyze_pa1(lab, data)
    assert result.status == "technical_error"
    assert all(m.value is None and m.elapsed_ns is None for m in result.metrics)
