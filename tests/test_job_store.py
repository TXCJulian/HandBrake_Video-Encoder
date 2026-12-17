import json
import os

import pytest

from app.job_manager import Job, JobStatus
from app.job_store import JobStore


def test_save_then_load_roundtrips_fields(tmp_path):
    store = JobStore(str(tmp_path))
    job = Job(
        id="abc",
        status=JobStatus.FAILED,
        error="boom",
        error_code="oom",
        output_path="/out/a.mkv",
        staging_path="/stage/a.mkv",
        created_at=100.5,
        started_at=101.5,
        finished_at=150.25,
    )
    store.save(job)

    (loaded,) = JobStore(str(tmp_path)).load_all()

    assert loaded.id == "abc"
    assert loaded.status is JobStatus.FAILED
    assert loaded.error == "boom"
    assert loaded.error_code == "oom"
    assert loaded.output_path == "/out/a.mkv"
    assert loaded.staging_path == "/stage/a.mkv"
    assert loaded.created_at == 100.5
    assert loaded.started_at == 101.5
    assert loaded.finished_at == 150.25
    assert not loaded.cancel_event.is_set()


def test_save_is_atomic_no_temp_files_left(tmp_path):
    store = JobStore(str(tmp_path))
    store.save(Job(id="abc"))
    store.save(Job(id="abc", status=JobStatus.COMPLETED))

    assert os.listdir(store.job_dir("abc")) == ["job.json"]


def test_load_ignores_unknown_and_defaults_missing_keys(tmp_path):
    store = JobStore(str(tmp_path))
    folder = tmp_path / "jobs" / "abc"
    folder.mkdir(parents=True)
    (folder / "job.json").write_text(
        json.dumps({"job_id": "abc", "status": "completed", "future": 1})
    )

    (loaded,) = store.load_all()

    assert loaded.id == "abc"
    assert loaded.status is JobStatus.COMPLETED
    assert loaded.error_code is None


def test_corrupt_job_json_folder_is_removed(tmp_path):
    store = JobStore(str(tmp_path))
    folder = tmp_path / "jobs" / "bad"
    folder.mkdir(parents=True)
    (folder / "job.json").write_text("{not json")

    assert store.load_all() == []
    assert not folder.exists()


def test_delete_removes_folder_and_log(tmp_path):
    store = JobStore(str(tmp_path))
    store.save(Job(id="abc"))
    with open(store.log_path("abc"), "w") as fh:
        fh.write("log")

    store.delete("abc")

    assert not os.path.exists(store.job_dir("abc"))


def test_no_root_uses_temp_dir_and_is_not_persistent():
    store = JobStore(None)

    assert store.persistent is False
    assert os.path.isdir(os.path.join(store.root, "jobs"))
    assert "hbenc-jobs-" in os.path.basename(store.root)


def test_unwritable_root_raises_naming_the_dir(tmp_path):
    blocker = tmp_path / "afile"
    blocker.write_text("x")

    with pytest.raises(RuntimeError) as exc:
        JobStore(str(blocker))

    assert repr(str(blocker)) in str(exc.value)


def test_cleanup_temp_removes_only_the_owned_temp_dir(tmp_path):
    temp_store = JobStore(None)
    root = temp_store.root
    temp_store.cleanup_temp()
    assert not os.path.exists(root)

    configured = JobStore(str(tmp_path / "data"))
    configured.cleanup_temp()
    assert os.path.isdir(os.path.join(configured.root, "jobs"))


def test_folder_without_job_json_is_removed(tmp_path):
    store = JobStore(str(tmp_path))
    orphan = os.path.join(store.root, "jobs", "orphan")
    os.makedirs(orphan)
    with open(os.path.join(orphan, "handbrake.log"), "w") as fh:
        fh.write("x")
    assert store.load_all() == []
    assert not os.path.exists(orphan)


def test_unreadable_job_json_is_kept_not_deleted(tmp_path, monkeypatch):
    """A transient read error (permissions after a PUID change) must not wipe
    the record and its log: skip the folder and keep it for next time."""
    store = JobStore(str(tmp_path))
    store.save(Job(id="keep", status=JobStatus.COMPLETED, finished_at=1.0))
    real_open = open

    def deny(path, *a, **k):
        if str(path).endswith("job.json"):
            raise PermissionError(13, "Permission denied")
        return real_open(path, *a, **k)

    monkeypatch.setattr("builtins.open", deny)
    assert store.load_all() == []
    monkeypatch.undo()
    assert os.path.isdir(store.job_dir("keep"))
    assert [j.id for j in store.load_all()] == ["keep"]
