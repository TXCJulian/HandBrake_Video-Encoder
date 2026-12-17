import threading
import time

import pytest

from app.handbrake_runner import HandBrakeCancelled
from app.job_manager import Job, JobManager, JobStatus, QueueFull


def _wait_for(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def test_submit_runs_the_job_and_marks_it_completed():
    manager = JobManager(workers=1, ttl_seconds=3600)
    manager.start()
    try:
        job = manager.submit(lambda j: None)
        assert _wait_for(lambda: job.status is JobStatus.COMPLETED)
        assert job.progress == 100.0
        assert job.finished_at is not None
    finally:
        manager.shutdown()


def test_a_raising_job_is_marked_failed_with_the_message():
    manager = JobManager(workers=1, ttl_seconds=3600)
    manager.start()
    try:
        def boom(_job):
            raise RuntimeError("encoder exploded")

        job = manager.submit(boom)
        assert _wait_for(lambda: job.status is JobStatus.FAILED)
        assert job.error == "encoder exploded"
    finally:
        manager.shutdown()


def test_a_cancelled_job_is_marked_cancelled_not_failed():
    manager = JobManager(workers=1, ttl_seconds=3600)
    manager.start()
    try:
        def cancelled(_job):
            raise HandBrakeCancelled("Cancelled")

        job = manager.submit(cancelled)
        assert _wait_for(lambda: job.status is JobStatus.CANCELLED)
        assert job.error is None
    finally:
        manager.shutdown()


def test_delete_sets_the_cancel_event_and_removes_the_job():
    manager = JobManager(workers=1, ttl_seconds=3600)
    manager.start()
    try:
        started = threading.Event()

        def slow(job):
            started.set()
            job.cancel_event.wait(timeout=5)
            raise HandBrakeCancelled("Cancelled")

        job = manager.submit(slow)
        assert started.wait(timeout=5)
        assert manager.delete(job.id) is True
        assert job.cancel_event.is_set()
        assert manager.get(job.id) is None
    finally:
        manager.shutdown()


def test_delete_of_an_unknown_job_returns_false():
    manager = JobManager(workers=1, ttl_seconds=3600)
    assert manager.delete("nope") is False


def test_a_job_deleted_before_it_runs_never_executes():
    # submit() now requires the manager to be running (see the
    # submit()-after-shutdown fix below), so this can no longer submit
    # before start() to guarantee the job sits unclaimed in the queue.
    # Instead: keep the single worker busy with a blocker job, submit and
    # delete the real job while the worker can't possibly have reached it
    # yet, then release the blocker and let the worker dequeue the deleted
    # job.
    manager = JobManager(workers=1, ttl_seconds=3600)
    manager.start()
    try:
        blocker_started = threading.Event()
        release_blocker = threading.Event()

        def blocker(_job):
            blocker_started.set()
            release_blocker.wait(timeout=5)

        blocker_job = manager.submit(blocker)
        assert blocker_started.wait(timeout=5)

        ran = threading.Event()
        job = manager.submit(lambda j: ran.set())
        assert manager.delete(job.id) is True

        release_blocker.set()
        assert _wait_for(lambda: blocker_job.status is JobStatus.COMPLETED)

        # Assert the positive first: this proves the worker actually
        # dequeued the deleted item and _claim rejected it, rather than
        # merely observing that a fixed sleep wasn't long enough for it to
        # run (which would pass vacuously on a loaded test runner).
        assert _wait_for(lambda: job.status is JobStatus.CANCELLED)
        assert not ran.is_set()
    finally:
        manager.shutdown()


def test_sweep_evicts_only_finished_jobs_past_the_ttl():
    manager = JobManager(workers=1, ttl_seconds=0)
    manager.start()
    try:
        job = manager.submit(lambda j: None)
        assert _wait_for(lambda: job.status is JobStatus.COMPLETED)
        assert manager.sweep() == 1
        assert manager.get(job.id) is None
    finally:
        manager.shutdown()


def test_sweep_keeps_jobs_inside_the_ttl():
    manager = JobManager(workers=1, ttl_seconds=3600)
    manager.start()
    try:
        job = manager.submit(lambda j: None)
        assert _wait_for(lambda: job.status is JobStatus.COMPLETED)
        assert manager.sweep() == 0
        assert manager.get(job.id) is not None
    finally:
        manager.shutdown()


def test_shutdown_cancels_a_running_job_before_queueing_sentinels():
    manager = JobManager(workers=1, ttl_seconds=3600)
    manager.start()
    try:
        started = threading.Event()

        def slow(job):
            started.set()
            job.cancel_event.wait(timeout=5)
            raise HandBrakeCancelled("Cancelled")

        job = manager.submit(slow)
        assert started.wait(timeout=5)
        manager.shutdown()
        assert job.cancel_event.is_set()
    finally:
        manager.shutdown()


def test_submit_after_shutdown_returns_a_failed_job_and_does_not_enqueue():
    manager = JobManager(workers=1, ttl_seconds=3600)
    manager.start()
    manager.shutdown()

    ran = threading.Event()
    job = manager.submit(lambda j: ran.set())

    assert job.status is JobStatus.FAILED
    assert job.error == "Service is shutting down; job not accepted"
    assert job.finished_at is not None
    # Nothing was ever started to consume the queue, so if the job had been
    # enqueued instead of rejected up front, this would still catch it.
    time.sleep(0.2)
    assert not ran.is_set()


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_a_job_raising_base_exception_is_marked_failed():
    # BaseException (SystemExit here, standing in for
    # SystemExit/KeyboardInterrupt) is re-raised out of _worker after the
    # job is marked FAILED, per the fix's contract: interpreter-level
    # semantics are preserved, so this deliberately kills the worker thread.
    # We only assert on the job reaching FAILED, not on the thread's own
    # demise; the resulting PytestUnhandledThreadExceptionWarning is the
    # expected, intentional side effect of that re-raise and is silenced
    # here rather than treated as a test failure.
    manager = JobManager(workers=1, ttl_seconds=3600)
    manager.start()
    try:
        def boom(_job):
            raise SystemExit("bail out")

        job = manager.submit(boom)
        assert _wait_for(lambda: job.status is JobStatus.FAILED)
        assert job.error == "bail out"
    finally:
        manager.shutdown()


def test_to_dict_exposes_the_client_contract():
    job = Job(id="abc")
    job.output_path = "/media1/.hbenc-abc.mkv"
    job.encoder_used = "nvenc_h264"
    data = job.to_dict()
    assert data["job_id"] == "abc"
    assert data["status"] == "queued"
    assert data["output_path"] == "/media1/.hbenc-abc.mkv"
    assert data["encoder_used"] == "nvenc_h264"
    assert data["progress"] == 0.0


def test_completed_job_reports_encode_seconds_from_claim_to_finish():
    manager = JobManager(workers=1, ttl_seconds=3600)
    manager.start()
    try:
        job = manager.submit(lambda j: time.sleep(0.05))
        assert _wait_for(lambda: job.status is JobStatus.COMPLETED)
        assert job.started_at is not None
        assert job.started_at >= job.created_at
        data = job.to_dict()
        assert data["started_at"] == job.started_at
        assert data["encode_seconds"] == round(job.finished_at - job.started_at)
    finally:
        manager.shutdown()


def test_encode_seconds_is_null_until_finished_and_for_never_started_jobs():
    job = Job(id="abc")
    assert job.to_dict()["encode_seconds"] is None  # queued
    job.started_at = 100.0
    job.status = JobStatus.RUNNING
    assert job.to_dict()["encode_seconds"] is None  # running
    # _worker writes finished_at before the terminal status; a reader in
    # that window must still see a running job without a duration.
    job.finished_at = 160.4
    assert job.to_dict()["encode_seconds"] is None
    job.status = JobStatus.COMPLETED
    assert job.to_dict()["encode_seconds"] == 60
    never = Job(id="x", finished_at=200.0, status=JobStatus.CANCELLED)
    assert never.to_dict()["encode_seconds"] is None


# ---- queue bound -----------------------------------------------------------
#
# Unbounded submission is a self-inflicted outage even without an attacker: a
# looping caller queues jobs faster than one worker drains them, and each one
# pins a Job in the store until the TTL sweep. Bounding the backlog turns that
# into an immediate, retryable refusal.


def test_submit_refuses_once_the_backlog_is_full():
    m = JobManager(workers=1, max_queue=2)
    m._running = True          # queue work without starting a worker to drain it
    m.submit(lambda _j: None)
    m.submit(lambda _j: None)
    with pytest.raises(QueueFull):
        m.submit(lambda _j: None)


def test_a_refused_job_is_not_stored():
    """A rejected submission must leave no trace to poll or sweep."""
    m = JobManager(workers=1, max_queue=1)
    m._running = True
    m.submit(lambda _j: None)
    before = len(m._jobs)
    with pytest.raises(QueueFull):
        m.submit(lambda _j: None)
    assert len(m._jobs) == before


def test_draining_the_queue_frees_capacity():
    """The bound is on work *waiting*, so a drained job must free its slot."""
    m = JobManager(workers=1, max_queue=1)
    m.start()
    try:
        done = threading.Event()
        m.submit(lambda _j: done.set())
        assert done.wait(timeout=5)
        for _ in range(50):
            try:
                m.submit(lambda _j: None)
                break
            except QueueFull:
                time.sleep(0.05)
        else:
            pytest.fail("capacity was never released after the job drained")
    finally:
        m.shutdown()


def test_shutdown_still_completes_with_a_full_backlog():
    """Regression: bounding the queue must not let shutdown's sentinels block
    behind pending work and hang the lifespan."""
    m = JobManager(workers=1, max_queue=2)
    m._running = True
    m.submit(lambda _j: None)
    m.submit(lambda _j: None)
    m.shutdown()   # must return, not block


@pytest.mark.parametrize("status", list(JobStatus))
def test_eta_is_only_exposed_for_running_jobs(status):
    job = Job(id="eta", status=status)
    job.set_eta(120)
    assert job.to_dict()["eta_seconds"] == (120 if status == JobStatus.RUNNING else None)


def test_eta_expires_if_handbrake_stops_reporting(monkeypatch):
    monkeypatch.setattr(time, "monotonic", lambda: 100)
    job = Job(id="eta", status=JobStatus.RUNNING)
    job.set_eta(120)
    monkeypatch.setattr(time, "monotonic", lambda: 105)
    assert job.to_dict()["eta_seconds"] == 120
    monkeypatch.setattr(time, "monotonic", lambda: 160)
    assert job.to_dict()["eta_seconds"] is None
    job.set_eta(80)
    assert job.to_dict()["eta_seconds"] == 80


# --- persistence ---------------------------------------------------------

import json
import os

from app.job_store import JobStore
from app import config


def _write_job(root, job_id, **fields):
    folder = os.path.join(root, "jobs", job_id)
    os.makedirs(folder, exist_ok=True)
    data = {"job_id": job_id, "status": "queued", "created_at": time.time()}
    data.update(fields)
    with open(os.path.join(folder, "job.json"), "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    return folder


def test_transitions_are_persisted(tmp_path):
    root = str(tmp_path)
    store = JobStore(root)
    manager = JobManager(workers=1, ttl_seconds=3600, store=store)
    seen = []

    def fn(j):
        with open(store.job_dir(j.id) + "/job.json", encoding="utf-8") as fh:
            seen.append(json.load(fh)["status"])

    manager.start()
    try:
        job = manager.submit(fn)
        assert _wait_for(lambda: job.status is JobStatus.COMPLETED)
    finally:
        manager.shutdown()
    assert seen == ["running"]
    reloaded = {j.id: j for j in JobStore(root).load_all()}
    assert reloaded[job.id].status is JobStatus.COMPLETED
    assert reloaded[job.id].finished_at is not None


def test_failed_job_persists_error_code_from_exception(tmp_path):
    store = JobStore(str(tmp_path))
    manager = JobManager(workers=1, ttl_seconds=3600, store=store)
    manager.start()
    try:
        def boom(_j):
            exc = RuntimeError("x")
            exc.error_code = "oom"
            raise exc

        job = manager.submit(boom)
        assert _wait_for(lambda: job.status is JobStatus.FAILED)
    finally:
        manager.shutdown()
    assert job.error_code == "oom"
    assert store.load_all()[0].error_code == "oom"


def _media(tmp_path, monkeypatch):
    """An allowed root holding a source folder, as in production."""
    media = tmp_path / "media"
    (media / "Film").mkdir(parents=True)
    monkeypatch.setattr(config, "ALLOWED_ROOTS", [str(media)])
    return media / "Film"


def _running(root, job_id, folder, staging_name, output_name=None):
    staging = folder / staging_name
    output = folder / (output_name or f".hbenc-{job_id}.mkv")
    _write_job(root, job_id, status="running", staging_path=str(staging),
               output_path=str(output))
    return staging


def test_recover_marks_running_and_queued_interrupted_and_removes_staging(
    tmp_path, monkeypatch
):
    root = str(tmp_path / "data")
    folder = _media(tmp_path, monkeypatch)
    staging = _running(root, "a", folder, ".hbenc-a-0123abcd.mkv")
    staging.write_bytes(b"x")
    _write_job(root, "b", status="queued")
    manager = JobManager(workers=1, ttl_seconds=3600, store=JobStore(root))
    assert manager.recover() == 2
    assert not staging.exists()
    for jid in ("a", "b"):
        job = manager.get(jid)
        assert job.status is JobStatus.FAILED
        assert job.error_code == "interrupted"
        assert job.error == "Encoder restarted during this job"
        assert job.finished_at is not None
    on_disk = {j.id: j for j in JobStore(root).load_all()}
    assert on_disk["a"].status is JobStatus.FAILED
    assert on_disk["a"].error_code == "interrupted"


def test_recover_ignores_staging_path_of_the_wrong_shape(tmp_path, monkeypatch):
    root = str(tmp_path / "data")
    folder = _media(tmp_path, monkeypatch)
    victim = folder / "Film.mkv"
    victim.write_bytes(b"precious")
    other = folder / ".hbenc-other-0123abcd.mkv"
    other.write_bytes(b"x")
    trailing = folder / ".hbenc-c-0123abcd.mkv.bak"
    trailing.write_bytes(b"x")
    published = folder / ".hbenc-d.mkv"
    published.write_bytes(b"x")
    _running(root, "a", folder, "Film.mkv")
    _running(root, "b", folder, ".hbenc-other-0123abcd.mkv")
    _running(root, "c", folder, ".hbenc-c-0123abcd.mkv.bak")
    _running(root, "d", folder, ".hbenc-d.mkv")
    manager = JobManager(workers=1, ttl_seconds=3600, store=JobStore(root))
    assert manager.recover() == 4
    for path in (victim, other, trailing, published):
        assert path.exists()


def test_recover_keeps_staging_outside_the_allowed_roots(tmp_path, monkeypatch):
    root = str(tmp_path / "data")
    _media(tmp_path, monkeypatch)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    staging = _running(root, "a", elsewhere, ".hbenc-a-0123abcd.mkv")
    staging.write_bytes(b"precious")
    manager = JobManager(workers=1, ttl_seconds=3600, store=JobStore(root))
    manager.recover()
    assert staging.exists()


def test_recover_keeps_staging_outside_the_output_folder(tmp_path, monkeypatch):
    root = str(tmp_path / "data")
    folder = _media(tmp_path, monkeypatch)
    other = folder.parent / "Other"
    other.mkdir()
    staging = other / ".hbenc-a-0123abcd.mkv"
    staging.write_bytes(b"precious")
    _write_job(root, "a", status="running", staging_path=str(staging),
               output_path=str(folder / ".hbenc-a.mkv"))
    _write_job(root, "b", status="running",
               staging_path=str(folder / ".hbenc-b-0123abcd.mkv"))
    (folder / ".hbenc-b-0123abcd.mkv").write_bytes(b"precious")
    manager = JobManager(workers=1, ttl_seconds=3600, store=JobStore(root))
    manager.recover()
    assert staging.exists()
    assert (folder / ".hbenc-b-0123abcd.mkv").exists()


def test_recover_keeps_staging_with_dot_dot_or_relative_path(tmp_path, monkeypatch):
    root = str(tmp_path / "data")
    folder = _media(tmp_path, monkeypatch)
    outside = tmp_path / ".hbenc-a-0123abcd.mkv"
    outside.write_bytes(b"precious")
    dotted = f"{folder}/../../.hbenc-a-0123abcd.mkv"
    _write_job(root, "a", status="running", staging_path=dotted,
               output_path=f"{folder}/../../.hbenc-a.mkv")
    _write_job(root, "b", status="running", staging_path=".hbenc-b-0123abcd.mkv",
               output_path=".hbenc-b.mkv")
    manager = JobManager(workers=1, ttl_seconds=3600, store=JobStore(root))
    manager.recover()
    assert outside.exists()


def test_recover_keeps_staging_behind_a_symlinked_folder(tmp_path, monkeypatch):
    root = str(tmp_path / "data")
    folder = _media(tmp_path, monkeypatch)
    outside = tmp_path / "outside"
    outside.mkdir()
    target = outside / ".hbenc-a-0123abcd.mkv"
    target.write_bytes(b"precious")
    link = folder / "link"
    try:
        os.symlink(outside, link, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not available")
    _running(root, "a", link, ".hbenc-a-0123abcd.mkv")
    manager = JobManager(workers=1, ttl_seconds=3600, store=JobStore(root))
    manager.recover()
    assert target.exists()


def test_job_id_comes_from_the_folder_name_not_job_json(tmp_path):
    root = str(tmp_path)
    folder = _write_job(root, "real")
    with open(os.path.join(folder, "job.json"), "w", encoding="utf-8") as fh:
        json.dump({"job_id": "../evil", "status": "completed",
                   "finished_at": time.time()}, fh)
    jobs = JobStore(root).load_all()
    assert [j.id for j in jobs] == ["real"]
    manager = JobManager(workers=1, ttl_seconds=3600, store=JobStore(root))
    manager.recover()
    assert manager.delete("real")
    assert not os.path.exists(os.path.join(root, "jobs", "real"))


def test_recover_keeps_terminal_jobs_collectable(tmp_path):
    root = str(tmp_path)
    _write_job(root, "done", status="completed", finished_at=time.time(),
               output_path="/m/x.mkv")
    manager = JobManager(workers=1, ttl_seconds=3600, store=JobStore(root))
    assert manager.recover() == 0
    job = manager.get("done")
    assert job.status is JobStatus.COMPLETED
    assert job.output_path == "/m/x.mkv"


def test_ttl_counts_from_persisted_finished_at(tmp_path):
    root = str(tmp_path)
    folder = _write_job(root, "old", status="completed",
                        finished_at=time.time() - 7200)
    manager = JobManager(workers=1, ttl_seconds=3600, store=JobStore(root))
    manager.recover()
    assert manager.sweep() == 1
    assert not os.path.exists(folder)
    assert manager.get("old") is None


def test_delete_removes_job_folder(tmp_path):
    store = JobStore(str(tmp_path))
    manager = JobManager(workers=1, ttl_seconds=3600, store=store)
    manager.start()
    try:
        job = manager.submit(lambda j: None)
        assert _wait_for(lambda: job.status is JobStatus.COMPLETED)
        assert os.path.isdir(store.job_dir(job.id))
        assert manager.delete(job.id)
    finally:
        manager.shutdown()
    assert not os.path.exists(store.job_dir(job.id))


def test_recover_loads_job_json_with_missing_keys(tmp_path):
    root = str(tmp_path)
    folder = os.path.join(root, "jobs", "m")
    os.makedirs(folder)
    with open(os.path.join(folder, "job.json"), "w") as fh:
        json.dump({"job_id": "m", "status": "completed", "finished_at": time.time(),
                   "future_key": 1}, fh)
    manager = JobManager(workers=1, ttl_seconds=3600, store=JobStore(root))
    manager.recover()
    job = manager.get("m")
    assert job.status is JobStatus.COMPLETED
    assert job.error_code is None and job.staging_path is None


def test_save_failure_does_not_fail_the_job(tmp_path):
    store = JobStore(str(tmp_path))
    manager = JobManager(workers=1, ttl_seconds=3600, store=store)

    def broken(_job):
        raise OSError("disk full")

    store.save = broken
    manager.start()
    try:
        job = manager.submit(lambda j: None)
        assert _wait_for(lambda: job.status is JobStatus.COMPLETED)
    finally:
        manager.shutdown()


def _assert_interrupted(j):
    assert j.status is JobStatus.FAILED
    assert j.error_code == "interrupted"
    assert j.error == "Encoder restarted during this job"
    assert j.finished_at is not None


def test_shutdown_records_running_and_queued_jobs_as_interrupted(tmp_path):
    root = str(tmp_path)
    manager = JobManager(workers=1, ttl_seconds=3600, store=JobStore(root))
    manager.start()
    started = threading.Event()

    def blocker(j):
        started.set()
        j.cancel_event.wait(10)
        raise HandBrakeCancelled()

    running = manager.submit(blocker)
    assert started.wait(5)
    queued = manager.submit(lambda j: None)
    manager.shutdown()
    on_disk = {j.id: j for j in JobStore(root).load_all()}
    _assert_interrupted(on_disk[running.id])
    _assert_interrupted(on_disk[queued.id])


def test_shutdown_interrupts_a_job_that_outlives_the_join(tmp_path):
    root = str(tmp_path)
    manager = JobManager(workers=1, ttl_seconds=3600, store=JobStore(root))
    manager.start()
    started, release = threading.Event(), threading.Event()

    def stubborn(_j):
        started.set()
        release.wait(10)

    job = manager.submit(stubborn)
    assert started.wait(5)
    manager.shutdown()
    try:
        _assert_interrupted(JobStore(root).load_all()[0])
    finally:
        release.set()


def test_delete_still_yields_cancelled_not_interrupted(tmp_path):
    manager = JobManager(workers=1, ttl_seconds=3600, store=JobStore(str(tmp_path)))
    manager.start()
    started = threading.Event()

    def blocker(j):
        started.set()
        j.cancel_event.wait(10)
        raise HandBrakeCancelled()

    job = manager.submit(blocker)
    assert started.wait(5)
    manager.delete(job.id)
    assert _wait_for(lambda: job.status is JobStatus.CANCELLED)
    manager.shutdown()
