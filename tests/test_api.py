import os
import time
import uuid

import pytest
from fastapi.testclient import TestClient

from app import encoders, main, ops
from app.job_manager import Job, JobStatus
from app.main import app

PRESET_DOC = {
    "PresetList": [{"PresetName": "P1", "VideoEncoder": "x264", "FileFormat": "av_mkv"}]
}

_TERMINAL = ("completed", "failed", "cancelled")


def _poll_until_terminal(c, job_id, attempts=50, interval=0.02):
    body = None
    for _ in range(attempts):
        body = c.get(f"/jobs/{job_id}").json()
        if body["status"] in _TERMINAL:
            break
        time.sleep(interval)
    return body


@pytest.fixture
def client(tmp_path, monkeypatch):
    media = tmp_path / "media1"
    media.mkdir()
    (media / "movie.mkv").write_text("x")
    monkeypatch.setattr(main.config, "ALLOWED_ROOTS", [str(media)])
    monkeypatch.setattr(ops.config, "ALLOWED_ROOTS", [str(media)])
    monkeypatch.setattr(encoders, "available_encoders", lambda: ["x264"])
    # Default to "could not determine", the fail-open case, so tests that are
    # not about speed presets never spawn a real HandBrakeCLI probe. Tests
    # that do care override this.
    monkeypatch.setattr(encoders, "encoder_presets", lambda _e: [])
    monkeypatch.setattr(ops, "run_encode", lambda *a, **k: None)
    # Uses the real lifespan (manager.start()/shutdown(), the encoder
    # warm-up thread, the sweep loop) rather than hand-rolling
    # manager.start()/shutdown() around a bare TestClient(app): the latter
    # never runs the lifespan at all, since TestClient only triggers it as
    # a context manager.
    with TestClient(app) as c:
        yield c, media


def test_health_reports_ok_with_roots_and_encoders(client, monkeypatch):
    c, _ = client
    monkeypatch.setattr(
        main,
        "handbrake_info",
        lambda: {"available": True, "version": "1.9.2", "path": "/x"},
    )
    monkeypatch.setattr(main, "detect_gpu_name", lambda: "NVIDIA GeForce RTX 4070")
    monkeypatch.setattr(encoders, "encoder_presets", lambda _e: ["medium", "slow"])
    body = c.get("/health").json()
    assert body["status"] == "ok"
    assert body["encoders"] == ["x264"]
    assert body["handbrake_version"] == "1.9.2"
    assert body["gpu_name"] == "NVIDIA GeForce RTX 4070"
    assert body["encoder_presets"] == {"x264": ["medium", "slow"]}


def test_health_is_degraded_without_handbrake(client, monkeypatch):
    c, _ = client
    monkeypatch.setattr(
        main, "handbrake_info", lambda: {"available": False, "version": "", "path": ""}
    )
    body = c.get("/health").json()
    assert body["status"] == "degraded"
    assert any("HandBrake" in r for r in body["reasons"])


def test_health_remains_available_when_gpu_detection_fails(client, monkeypatch):
    c, _ = client
    monkeypatch.setattr(
        main,
        "handbrake_info",
        lambda: {"available": True, "version": "1.9.2", "path": "/x"},
    )
    monkeypatch.setattr(
        main,
        "detect_gpu_name",
        lambda: (_ for _ in ()).throw(RuntimeError("gpu probe failed")),
    )

    response = c.get("/health")

    assert response.status_code == 200
    assert response.json()["gpu_name"] is None


def test_post_jobs_returns_202_with_a_job_id(client):
    c, media = client
    r = c.post(
        "/jobs",
        json={
            "source_path": str(media / "movie.mkv"),
            "preset_json": PRESET_DOC,
            "preset_name": "P1",
        },
    )
    assert r.status_code == 202
    assert "job_id" in r.json()


def test_post_jobs_rejects_a_path_outside_the_roots(client, tmp_path):
    c, _ = client
    outside = tmp_path / "elsewhere.mkv"
    outside.write_text("x")
    r = c.post(
        "/jobs",
        json={
            "source_path": str(outside),
            "preset_json": PRESET_DOC,
            "preset_name": "P1",
        },
    )
    assert r.status_code == 403
    assert r.json()["code"] == "path_not_allowed"


def test_post_jobs_reports_a_missing_source_distinctly(client, tmp_path, monkeypatch):
    c, media = client
    r = c.post(
        "/jobs",
        json={
            "source_path": str(media / "absent.mkv"),
            "preset_json": PRESET_DOC,
            "preset_name": "P1",
        },
    )
    assert r.status_code == 404
    assert r.json()["code"] == "source_not_found_on_encoder"


def test_post_jobs_rejects_an_unknown_preset_name(client):
    c, media = client
    r = c.post(
        "/jobs",
        json={
            "source_path": str(media / "movie.mkv"),
            "preset_json": PRESET_DOC,
            "preset_name": "Nope",
        },
    )
    assert r.status_code == 400
    assert r.json()["code"] == "preset_not_found"


def test_post_jobs_rejects_an_unavailable_encoder(client, monkeypatch):
    c, media = client
    monkeypatch.setattr(encoders, "available_encoders", lambda: ["x265"])
    r = c.post(
        "/jobs",
        json={
            "source_path": str(media / "movie.mkv"),
            "preset_json": PRESET_DOC,
            "preset_name": "P1",
        },
    )
    assert r.status_code == 409
    assert r.json()["code"] == "encoder_unavailable"
    assert "x264" in r.json()["reason"]


def test_get_unknown_job_is_404(client):
    c, _ = client
    assert c.get("/jobs/nope").status_code == 404
    assert c.get("/jobs/nope").json()["code"] == "job_not_found"


def test_delete_unknown_job_is_404(client):
    c, _ = client
    assert c.delete("/jobs/nope").status_code == 404


def test_delete_unknown_job_404_has_reason(client):
    c, _ = client
    r = c.delete("/jobs/nope")
    assert r.status_code == 404
    assert r.json() == {"code": "job_not_found", "reason": "No job nope"}


def test_get_unknown_job_404_has_reason(client):
    c, _ = client
    assert c.get("/jobs/nope").json()["reason"] == "No job nope"


def _stored_job(status=JobStatus.COMPLETED):
    # Unique id: the module-level manager's store outlives each test.
    job = Job(id=f"logjob-{uuid.uuid4().hex[:8]}")
    job.status = status
    main.manager._jobs[job.id] = job
    return job


def _write_log(job, data: bytes):
    path = main.manager.store.log_path(job.id)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(data)


def test_get_log_returns_plain_text(client):
    c, _ = client
    job = _stored_job()
    _write_log(job, b"line one\nbad \xff byte\n")
    r = c.get(f"/jobs/{job.id}/log")
    assert r.status_code == 200
    assert r.headers["content-type"] == "text/plain; charset=utf-8"
    assert "line one" in r.text
    assert "bad \ufffd byte" in r.text


def test_get_log_while_running_returns_partial_log(client):
    c, _ = client
    job = _stored_job(JobStatus.RUNNING)
    _write_log(job, b"encoding 10%\n")
    r = c.get(f"/jobs/{job.id}/log")
    assert r.status_code == 200
    assert r.text == "encoding 10%\n"


def test_get_log_unknown_job_404_with_reason(client):
    c, _ = client
    r = c.get("/jobs/nope/log")
    assert r.status_code == 404
    assert r.json() == {"code": "job_not_found", "reason": "No job nope"}


def test_get_log_missing_file_404_log_not_found(client):
    c, _ = client
    job = _stored_job()
    r = c.get(f"/jobs/{job.id}/log")
    assert r.status_code == 404
    assert r.json() == {"code": "log_not_found", "reason": f"No log for job {job.id}"}


def test_job_payload_has_error_code_and_has_log(client):
    c, _ = client
    job = _stored_job(JobStatus.FAILED)
    job.error_code = "interrupted"
    body = c.get(f"/jobs/{job.id}").json()
    assert body["error_code"] == "interrupted"
    assert body["has_log"] is False
    # Recomputed at request time: the log appears after the last persist.
    _write_log(job, b"x")
    assert c.get(f"/jobs/{job.id}").json()["has_log"] is True


def test_health_reports_persistence(client, monkeypatch):
    c, _ = client
    body = c.get("/health").json()
    assert body["persistent"] is False
    assert body["data_dir"] == ""
    monkeypatch.setattr(main.manager.store, "persistent", True)
    monkeypatch.setattr(main.manager.store, "root", "/data")
    body = c.get("/health").json()
    assert body["persistent"] is True
    assert body["data_dir"] == "/data"


def test_post_jobs_returns_503_when_the_manager_is_not_running(client):
    """manager.submit() marks a job FAILED without storing it when the
    manager is not running (during/after shutdown). The route must surface
    this synchronously as a 503 rather than returning a job_id that
    GET /jobs/{id} would immediately 404 on.
    """
    c, media = client
    main.manager.shutdown()
    r = c.post(
        "/jobs",
        json={
            "source_path": str(media / "movie.mkv"),
            "preset_json": PRESET_DOC,
            "preset_name": "P1",
        },
    )
    assert r.status_code == 503
    assert r.json()["code"] == "service_unavailable"


def test_post_jobs_rejects_an_unsupported_container(client):
    """FileFormat outside {av_mkv, av_mp4, av_webm} is decidable at the
    route via preset_extension, same as encoder/path. It must not become an
    async job failure the caller has to poll to discover.
    """
    c, media = client
    preset = {
        "PresetList": [
            {"PresetName": "P1", "VideoEncoder": "x264", "FileFormat": "av_avi"}
        ]
    }
    r = c.post(
        "/jobs",
        json={
            "source_path": str(media / "movie.mkv"),
            "preset_json": preset,
            "preset_name": "P1",
        },
    )
    assert r.status_code == 400
    assert r.json()["code"] == "preset_not_found"


def test_post_jobs_returns_202_for_a_stored_job_that_is_already_failed(
    client, monkeypatch
):
    """A STORED job that happens to already be FAILED (the worker claimed and
    failed it before the route re-reads it) must still get 202 with a
    pollable id - not the 503 reserved for jobs the manager never accepted.

    This is deterministic, unlike timing the real worker race: manager.submit
    is monkeypatched with a fake that stores a real, already-FAILED Job in
    the manager's own store (so manager.get(job.id) finds it, matching
    exactly what a real worker leaves behind) and returns it. No sleeps, no
    retries - the "already failed by the time the route reads it" case is
    constructed directly instead of hoped for.

    Non-vacuity check (see fix report): reverting the production check in
    app/main.py from `manager.get(job.id) is None` back to
    `job.status is JobStatus.FAILED` makes this test fail with a 503,
    confirming it actually exercises the distinction.
    """
    c, media = client

    def fake_submit(fn):
        job = Job(id="stored-and-failed")
        # finished_at before status, matching the single-writer ordering
        # invariant documented on Job/_worker.
        job.finished_at = time.time()
        job.error = "boom"
        job.status = JobStatus.FAILED
        with main.manager._lock:
            main.manager._jobs[job.id] = job
        return job

    monkeypatch.setattr(main.manager, "submit", fake_submit)
    r = c.post(
        "/jobs",
        json={
            "source_path": str(media / "movie.mkv"),
            "preset_json": PRESET_DOC,
            "preset_name": "P1",
        },
    )
    assert r.status_code == 202
    body = r.json()
    assert body["job_id"] == "stored-and-failed"

    poll = c.get("/jobs/stored-and-failed")
    assert poll.status_code == 200
    assert poll.json()["status"] == "failed"


def test_post_jobs_returns_503_for_a_job_the_manager_never_stored(client, monkeypatch):
    """An UNSTORED job (submit()'s not-running case) must get 503 with the
    job's own error message surfaced as ``reason``.

    Deterministic via a monkeypatched manager.submit, mirroring exactly what
    the real submit() does when the manager is not running: builds a FAILED
    Job and returns it without inserting it into the store.

    Non-vacuity check (see fix report): reverting the production check back
    to `job.status is JobStatus.FAILED` still passes this particular test
    (an unstored FAILED job satisfies both checks) - the pairing with the
    test above is what pins the two signals apart.
    """
    c, media = client

    def fake_submit(fn):
        job = Job(id="never-stored")
        job.finished_at = time.time()
        job.error = "Service is shutting down; job not accepted"
        job.status = JobStatus.FAILED
        return job  # deliberately not inserted into main.manager._jobs

    monkeypatch.setattr(main.manager, "submit", fake_submit)
    r = c.post(
        "/jobs",
        json={
            "source_path": str(media / "movie.mkv"),
            "preset_json": PRESET_DOC,
            "preset_name": "P1",
        },
    )
    assert r.status_code == 503
    body = r.json()
    assert body["code"] == "service_unavailable"
    assert body["reason"] == "Service is shutting down; job not accepted"


def test_unknown_route_returns_a_top_level_code(client):
    """Framework-raised 404s (plain starlette.exceptions.HTTPException, not
    routed through any handler in main.py) must still carry a top-level
    ``code`` - the calling service branches on it unconditionally.
    """
    c, _ = client
    r = c.get("/this-route-does-not-exist")
    assert r.status_code == 404
    assert "code" in r.json()


def test_post_jobs_with_a_malformed_body_returns_422_invalid_request(client):
    c, media = client
    r = c.post(
        "/jobs",
        json={
            "source_path": str(media / "movie.mkv"),
            "preset_json": PRESET_DOC,
            # preset_name omitted
        },
    )
    assert r.status_code == 422
    assert r.json()["code"] == "invalid_request"


def test_get_returns_the_job_with_a_derived_output_path(client):
    c, media = client
    r = c.post(
        "/jobs",
        json={
            "source_path": str(media / "movie.mkv"),
            "preset_json": PRESET_DOC,
            "preset_name": "P1",
        },
    )
    job_id = r.json()["job_id"]

    body = _poll_until_terminal(c, job_id)
    assert body["job_id"] == job_id
    assert body["status"] == "completed"
    output_path = body["output_path"]
    assert output_path is not None
    # Derived, not caller-supplied: a hidden sibling of the source, never
    # e.g. the source path itself or anything else the request carried.
    assert os.path.basename(output_path).startswith(".hbenc-")
    assert os.path.dirname(output_path) == str(media)


def test_delete_removes_an_existing_job(client):
    c, media = client
    r = c.post(
        "/jobs",
        json={
            "source_path": str(media / "movie.mkv"),
            "preset_json": PRESET_DOC,
            "preset_name": "P1",
        },
    )
    job_id = r.json()["job_id"]

    assert c.delete(f"/jobs/{job_id}").status_code == 204
    assert c.get(f"/jobs/{job_id}").status_code == 404


# ---- speed-preset validation ----------------------------------------------
#
# A preset pairing an x264 speed preset with a QSV encoder is internally
# inconsistent and fails on ANY machine, so it is a 400 rather than the 409
# used for "this machine cannot do that". Caught before queueing because the
# alternative -- discovered only when the worker runs -- is exactly what bit
# the first real QSV encode: HandBrake dies with
# "hb_qsv_param_default_preset: invalid preset 'veryfast'".


def _doc(encoder="x264", video_preset=None):
    leaf = {"PresetName": "P1", "VideoEncoder": encoder, "FileFormat": "av_mkv"}
    if video_preset is not None:
        leaf["VideoPreset"] = video_preset
    return {"PresetList": [leaf]}


def _post(c, media, doc):
    return c.post(
        "/jobs",
        json={
            "source_path": str(media / "movie.mkv"),
            "preset_json": doc,
            "preset_name": "P1",
        },
    )


def test_post_jobs_rejects_a_speed_preset_the_encoder_does_not_accept(
    client, monkeypatch
):
    c, media = client
    monkeypatch.setattr(
        encoders, "encoder_presets", lambda _e: ["speed", "balanced", "quality"]
    )
    r = _post(c, media, _doc(video_preset="veryfast"))
    assert r.status_code == 400
    body = r.json()
    assert body["code"] == "invalid_video_preset"
    # The caller must be able to correct itself without guessing.
    assert body["valid_presets"] == ["speed", "balanced", "quality"]
    assert "veryfast" in body["reason"]


def test_post_jobs_accepts_a_valid_speed_preset(client, monkeypatch):
    c, media = client
    monkeypatch.setattr(
        encoders, "encoder_presets", lambda _e: ["speed", "balanced", "quality"]
    )
    assert _post(c, media, _doc(video_preset="balanced")).status_code == 202


def test_post_jobs_accepts_a_preset_with_no_speed_preset(client, monkeypatch):
    """Omitting VideoPreset is legal -- HandBrake uses the encoder default."""
    c, media = client
    monkeypatch.setattr(
        encoders, "encoder_presets", lambda _e: ["speed", "balanced", "quality"]
    )
    assert _post(c, media, _doc()).status_code == 202


def test_post_jobs_fails_open_when_the_preset_probe_is_empty(client, monkeypatch):
    """An encoder with no presets (theora) and a failed probe are
    indistinguishable, so an unknown answer must not block the encode."""
    c, media = client
    monkeypatch.setattr(encoders, "encoder_presets", lambda _e: [])
    assert _post(c, media, _doc(video_preset="anything")).status_code == 202


def test_post_jobs_checks_the_preset_against_its_own_encoder(client, monkeypatch):
    """The probe must be for the preset's encoder, not a hardcoded one."""
    asked: list[str] = []

    def _presets(encoder):
        asked.append(encoder)
        return ["speed", "balanced", "quality"]

    c, media = client
    monkeypatch.setattr(encoders, "available_encoders", lambda: ["x264", "qsv_h265"])
    monkeypatch.setattr(encoders, "encoder_presets", _presets)
    _post(c, media, _doc(encoder="qsv_h265", video_preset="balanced"))
    assert asked == ["qsv_h265"]


# ---- capacity and body limits ----------------------------------------------


def test_post_jobs_returns_503_queue_full_when_the_backlog_is_full(client, monkeypatch):
    """Saturation must be an immediate, retryable refusal rather than an
    ever-growing backlog. Distinct from the shutdown 503: the service is
    healthy here, just busy."""
    c, media = client
    monkeypatch.setattr(main.manager, "_max_queue", 1)
    monkeypatch.setattr(main.manager, "_pending", 1)  # already at the limit
    r = c.post(
        "/jobs",
        json={
            "source_path": str(media / "movie.mkv"),
            "preset_json": PRESET_DOC,
            "preset_name": "P1",
        },
    )
    assert r.status_code == 503
    assert r.json()["code"] == "queue_full"
    assert r.headers["Retry-After"] == "60"


def test_a_refused_submission_leaves_no_job_behind(client, monkeypatch):
    c, media = client
    monkeypatch.setattr(main.manager, "_max_queue", 1)
    monkeypatch.setattr(main.manager, "_pending", 1)
    before = len(main.manager._jobs)
    c.post(
        "/jobs",
        json={
            "source_path": str(media / "movie.mkv"),
            "preset_json": PRESET_DOC,
            "preset_name": "P1",
        },
    )
    assert len(main.manager._jobs) == before


def test_an_oversized_body_is_rejected_before_the_route_runs(client, monkeypatch):
    """preset_json is an unbounded dict; without a cap it is parsed into memory
    before any path or encoder check can reject it."""
    c, media = client
    huge = {
        "PresetList": [
            {
                "PresetName": "P1",
                "VideoEncoder": "x264",
                "FileFormat": "av_mkv",
                "pad": "x" * 2_000_000,
            }
        ]
    }
    r = c.post(
        "/jobs",
        json={
            "source_path": str(media / "movie.mkv"),
            "preset_json": huge,
            "preset_name": "P1",
        },
    )
    assert r.status_code == 413
    assert r.json()["code"] == "request_too_large"


def test_a_normal_body_is_unaffected(client):
    c, media = client
    r = c.post(
        "/jobs",
        json={
            "source_path": str(media / "movie.mkv"),
            "preset_json": PRESET_DOC,
            "preset_name": "P1",
        },
    )
    assert r.status_code == 202


# --- virtual encoders (SVT-AV1-HDR build) -------------------------------------

from tests.hdr_fakes import fake_binaries, write_map  # noqa: E402

_REAL_AVAILABLE = encoders.available_encoders
_REAL_PRESETS = encoders.encoder_presets

STOCK_HELP = """\
   -e, --encoder <string>  Select video encoder:
                               x264
                               svt_av1
   -q, --quality <float>   Set video quality
"""

HDR_PRESET_DOC = {
    "PresetList": [
        {"PresetName": "HDR", "VideoEncoder": "svt_av1_hdr_10bit", "FileFormat": "av_mkv",
         "VideoPreset": "veryfast"}
    ]
}


@pytest.fixture
def real_probes(monkeypatch):
    """Undo the client fixture's stubs so the real encoder probing runs."""
    encoders.reset_cache()
    monkeypatch.setattr(encoders, "available_encoders", _REAL_AVAILABLE)
    monkeypatch.setattr(encoders, "encoder_presets", _REAL_PRESETS)
    monkeypatch.setattr(main, "detect_gpu_name", lambda: None)
    monkeypatch.setattr(
        main,
        "handbrake_info",
        lambda binary=None: {"available": True, "version": "1.11.2", "path": binary or "/x"},
    )
    yield
    encoders.reset_cache()


def test_health_lists_virtual_encoders_and_their_presets(client, real_probes, tmp_path, monkeypatch):
    c, _ = client
    write_map(tmp_path, monkeypatch)
    fake_binaries(monkeypatch, stock_help=STOCK_HELP)
    body = c.get("/health").json()
    assert body["status"] == "ok"
    assert body["encoders"] == ["x264", "svt_av1", "svt_av1_hdr", "svt_av1_hdr_10bit"]
    assert body["encoder_presets"]["svt_av1_hdr"] == ["-1", "0", "4", "13"]
    assert body["virtual_encoders"] == {
        "svt_av1_hdr": "svt_av1", "svt_av1_hdr_10bit": "svt_av1_10bit",
    }
    assert body["handbrake_hdr_available"] is True
    assert body["handbrake_hdr_version"] == "1.11.2"
    assert body["svt_av1_hdr_version"] == "4.3.1"


def test_health_degraded_when_encoder_map_broken(client, real_probes, tmp_path, monkeypatch):
    c, _ = client
    write_map(tmp_path, monkeypatch, content="{not json")
    fake_binaries(monkeypatch, stock_help=STOCK_HELP)
    body = c.get("/health").json()
    assert body["status"] == "degraded"
    assert any("encoders.json" in r for r in body["reasons"])
    assert body["encoders"] == ["x264", "svt_av1"]
    assert body["virtual_encoders"] == {}


def test_health_without_map_keeps_its_old_shape(client, real_probes, monkeypatch):
    c, _ = client
    fake_binaries(monkeypatch, stock_help=STOCK_HELP)
    body = c.get("/health").json()
    assert body["status"] == "ok"
    assert body["virtual_encoders"] == {}
    assert body["handbrake_hdr_available"] is False


def test_job_with_virtual_encoder_and_missing_hdr_binary_is_409(client, real_probes, tmp_path, monkeypatch):
    c, media = client
    write_map(tmp_path, monkeypatch)
    fake_binaries(monkeypatch, stock_help=STOCK_HELP, hdr_missing=True)
    r = c.post("/jobs", json={
        "source_path": str(media / "movie.mkv"),
        "preset_json": HDR_PRESET_DOC,
        "preset_name": "HDR",
    })
    assert r.status_code == 409
    assert r.json()["code"] == "encoder_unavailable"
    assert r.json()["encoder"] == "svt_av1_hdr_10bit"


def test_job_with_virtual_encoder_rejects_speed_preset_not_in_hdr_list_400(
    client, real_probes, tmp_path, monkeypatch
):
    c, media = client
    write_map(tmp_path, monkeypatch)
    fake_binaries(monkeypatch, stock_help=STOCK_HELP)
    r = c.post("/jobs", json={
        "source_path": str(media / "movie.mkv"),
        "preset_json": HDR_PRESET_DOC,
        "preset_name": "HDR",
    })
    assert r.status_code == 400
    assert r.json()["code"] == "invalid_video_preset"
    assert r.json()["valid_presets"] == ["-1", "0", "4", "13"]
