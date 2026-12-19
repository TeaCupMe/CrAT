"""K5 virtual authorization fixture. No live boards."""

from uuid import uuid4

from sqlalchemy import text
from tests.integration.test_instrument_health import Rig
from tests.integration.test_instrument_health import engine as engine
from tests.integration.test_instrument_health import rig as rig

from crat_contracts import staff


def test_virtual_provenance_requires_moodle_and_teacher(rig: Rig) -> None:
    path = rig.path + "/evidence"
    assert rig.client.get(path).status_code == 401
    assert rig.user.get(path).json()["runs"] == []
    job = rig.ready()
    response = rig.user.get(path)
    assert response.headers["cache-control"] == "no-store"
    assert "lease" not in response.text and "object_id" not in response.text
    evidence = staff.AttemptEvidence.model_validate(response.json())
    assert evidence.run_id is None and evidence.evaluation_id is None
    (run,) = evidence.runs
    assert run.run_id == job.run.id and run.mode == "virtual" and run.profile == job.profile
    assert run.accepted_at is None and run.manifest_sha256 is None
    assert rig.user.get(rig.path + "/measurements").status_code == 404
    with rig.engine.begin() as db:
        db.execute(text("UPDATE lab_members SET roles=ARRAY['engineer']"))
    assert rig.user.get(path).status_code == 403
    with rig.engine.begin() as db:
        db.execute(text("UPDATE lab_members SET roles=ARRAY['teacher']"))
        db.execute(text("UPDATE moodle_firmware_access SET checked_at=now()-interval '5 minutes'"))
    for url in (path, rig.path + "/measurements", rig.path):
        denied = rig.user.get(url)
        assert denied.status_code == 404
        assert job.profile.sha256 not in denied.text and str(job.run.id) not in denied.text
    assert rig.user.get(path.replace(str(rig.attempt.id), str(uuid4()))).status_code == 404
