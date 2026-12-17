import json
import os
import tempfile
import threading

import pytest

from app import ops
from app.job_manager import Job
from app.models import EncodeRequest

PRESET_DOC = {
    "PresetList": [
        {"PresetName": "P1", "VideoEncoder": "x264", "FileFormat": "av_mkv"}
    ]
}


def _run_job(job, req, log_path=None):
    if log_path is None:
        log_path = os.path.join(tempfile.mkdtemp(), "handbrake.log")
    ops.run_encode_job(job, req, log_path=log_path)


@pytest.fixture
def source(tmp_path, monkeypatch):
    media = tmp_path / "media1"
    media.mkdir()
    movie = media / "movie.mkv"
    movie.write_text("source bytes")
    monkeypatch.setattr(ops.config, "ALLOWED_ROOTS", [str(media)])
    return movie


def test_writes_the_preset_to_a_temp_file_and_removes_it(source, monkeypatch):
    seen: dict = {}

    def fake_run(cmd, *, on_progress, cancel_event, timeout=0, on_eta=None, log_path=None):
        preset_file = cmd[cmd.index("--preset-import-file") + 1]
        seen["path"] = preset_file
        seen["content"] = json.loads(open(preset_file).read())
        on_progress(50.0)
        on_eta(120)

    monkeypatch.setattr(ops, "run_encode", fake_run)
    job = Job(id="abc123")
    _run_job(job, EncodeRequest(
        source_path=str(source), preset_json=PRESET_DOC, preset_name="P1"
    ))
    assert seen["content"] == PRESET_DOC
    assert not os.path.exists(seen["path"]), "temp preset file must be cleaned up"
    assert job.progress == 50.0
    assert job.eta_seconds == 120


def test_sets_output_path_and_encoder_used(source, monkeypatch):
    monkeypatch.setattr(ops, "run_encode", lambda *a, **k: None)
    job = Job(id="abc123")
    _run_job(job, EncodeRequest(
        source_path=str(source), preset_json=PRESET_DOC, preset_name="P1"
    ))
    assert os.path.basename(job.output_path) == ".hbenc-abc123.mkv"
    assert job.encoder_used == "x264"


def test_staging_file_requests_group_write_for_umask_control(source, monkeypatch):
    """The process umask must be able to produce shared-group 0664 output.

    Requesting 0644 here would permanently omit group-write: umask can only
    remove permission bits, never add them. 0666 lets the configured mask
    select 0644 (022) or 0664 (002) as documented.
    """
    real_open = ops.os.open
    requested_modes = []

    def recording_open(path, flags, mode=0o777, *, dir_fd=None):
        if os.path.basename(path).startswith(".hbenc-"):
            requested_modes.append(mode)
        if dir_fd is None:
            return real_open(path, flags, mode)
        return real_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(ops.os, "open", recording_open)
    monkeypatch.setattr(ops, "run_encode", lambda *a, **k: None)

    job = Job(id="abc123")
    _run_job(job, EncodeRequest(
        source_path=str(source), preset_json=PRESET_DOC, preset_name="P1"
    ))

    assert requested_modes == [0o666]


def test_removes_the_partial_output_when_the_encode_fails(source, monkeypatch):
    def fail(cmd, *, on_progress, cancel_event, timeout=0, on_eta=None, log_path=None):
        dst = cmd[cmd.index("-o") + 1]
        open(dst, "w").write("partial")
        raise ops.HandBrakeError("boom")

    monkeypatch.setattr(ops, "run_encode", fail)
    job = Job(id="abc123")
    with pytest.raises(ops.HandBrakeError):
        _run_job(job, EncodeRequest(
            source_path=str(source), preset_json=PRESET_DOC, preset_name="P1"
        ))
    assert not os.path.exists(os.path.join(os.path.dirname(str(source)), ".hbenc-abc123.mkv"))


def test_never_touches_the_source_file(source, monkeypatch):
    monkeypatch.setattr(ops, "run_encode", lambda *a, **k: None)
    job = Job(id="abc123")
    _run_job(job, EncodeRequest(
        source_path=str(source), preset_json=PRESET_DOC, preset_name="P1"
    ))
    assert source.read_text() == "source bytes"


def test_rejects_an_unknown_preset_name(source):
    job = Job(id="abc123")
    with pytest.raises(ops.PresetError):
        _run_job(job, EncodeRequest(
            source_path=str(source), preset_json=PRESET_DOC, preset_name="Nope"
        ))


def test_rejects_a_job_id_that_makes_the_output_collide_with_the_source(source, monkeypatch):
    """run_encode_job is callable outside a route with a caller-chosen job
    id. A colliding derived output would let HandBrakeCLI's -o truncate the
    source in place, so this must raise before anything touches disk rather
    than silently overwriting/deleting the source file.
    """
    from app.paths import OUTPUT_PREFIX

    # The source's own name is engineered to equal what derive_output_path
    # would produce for job id "JOBID" and the P1 preset's "mkv" extension.
    colliding_source = source.parent / f"{OUTPUT_PREFIX}JOBID.mkv"
    colliding_source.write_text("source bytes")
    monkeypatch.setattr(ops.config, "ALLOWED_ROOTS", [str(source.parent)])

    job = Job(id="JOBID")
    with pytest.raises(ops.PathNotAllowed):
        _run_job(job, EncodeRequest(
            source_path=str(colliding_source), preset_json=PRESET_DOC, preset_name="P1"
        ))
    assert colliding_source.read_text() == "source bytes"


# ---- output-path hijacking -------------------------------------------------
#
# The output path is derived rather than accepted precisely so a caller cannot
# aim writes wherever it likes. A symlink pre-created at the derived path hands
# that primitive straight back: HandBrake's -o follows it and writes through.
# Reproduced against the real binary before this guard existed -- a 26-byte
# decoy OUTSIDE the allowed roots was overwritten with 5018 bytes of video.
#
# Two layers guard it now: the encode goes to a staging name the caller cannot
# predict, and publishing uses rename(), which replaces a symlink at the
# destination instead of following it.


def _encode_writing(content="encoded"):
    def _run(cmd, *, on_progress, cancel_event, timeout=0, on_eta=None, log_path=None):
        dst = cmd[cmd.index("-o") + 1]
        with open(dst, "w") as fh:
            fh.write(content)
    return _run


def test_encode_writes_to_an_unpredictable_staging_name(source, monkeypatch):
    """The path handed to HandBrake must not be the published one: knowing the
    job id must not be enough to pre-place a symlink there."""
    seen = {}

    def _run(cmd, *, on_progress, cancel_event, timeout=0, on_eta=None, log_path=None):
        seen["dst"] = cmd[cmd.index("-o") + 1]
        open(seen["dst"], "w").write("encoded")

    monkeypatch.setattr(ops, "run_encode", _run)
    job = Job(id="abc123")
    _run_job(job, EncodeRequest(
        source_path=str(source), preset_json=PRESET_DOC, preset_name="P1"
    ))
    staged = os.path.basename(seen["dst"])
    assert staged != ".hbenc-abc123.mkv"
    assert staged.startswith(".hbenc-abc123-")   # sweep-by-prefix still holds
    assert staged.endswith(".mkv")
    # ...and the finished file lands at the published path.
    assert os.path.basename(job.output_path) == ".hbenc-abc123.mkv"
    assert open(job.output_path).read() == "encoded"


def test_a_symlink_at_the_published_path_is_replaced_not_written_through(
    source, monkeypatch
):
    """The attack Codex described, end to end."""
    victim = source.parent / "victim.txt"
    victim.write_text("PRECIOUS")
    published = source.parent / ".hbenc-abc123.mkv"
    try:
        os.symlink(str(victim), str(published))
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not available on this platform/account")

    monkeypatch.setattr(ops, "run_encode", _encode_writing())
    job = Job(id="abc123")
    _run_job(job, EncodeRequest(
        source_path=str(source), preset_json=PRESET_DOC, preset_name="P1"
    ))

    assert victim.read_text() == "PRECIOUS", "symlink target must be untouched"
    assert not os.path.islink(str(published)), "publish must replace the link"
    assert published.read_text() == "encoded"


def test_a_symlink_at_the_staging_path_is_refused(source, monkeypatch):
    """Belt and braces: even if the staging name leaks, claiming it with
    O_EXCL|O_NOFOLLOW refuses a pre-existing symlink rather than following it."""
    victim = source.parent / "victim.txt"
    victim.write_text("PRECIOUS")

    monkeypatch.setattr(ops.secrets, "token_hex", lambda _n: "fixedtoken")
    staged = source.parent / ".hbenc-abc123-fixedtoken.mkv"
    try:
        os.symlink(str(victim), str(staged))
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not available on this platform/account")

    monkeypatch.setattr(ops, "run_encode", _encode_writing())
    job = Job(id="abc123")
    with pytest.raises(ops.PathNotAllowed):
        _run_job(job, EncodeRequest(
            source_path=str(source), preset_json=PRESET_DOC, preset_name="P1"
        ))
    assert victim.read_text() == "PRECIOUS"


@pytest.mark.skipif(
    os.name == "nt",
    reason=(
        "Windows refuses to unlink a file with an open descriptor, so the swap "
        "this test simulates cannot happen there -- the OS blocks it outright. "
        "The service only runs on Linux, where the unlink succeeds and the "
        "held descriptor is what makes the swap detectable."
    ),
)
def test_a_swapped_staging_file_is_detected(source, monkeypatch):
    """Closes the residual race: if the claimed file is unlinked and replaced
    mid-encode, the result must not be published as if it were ours.

    The detection rests on the descriptor being held open across the encode,
    not on comparing a stat() before and after: Linux readily hands a freshly
    created file the inode number it just freed, so a before/after comparison
    misses precisely the case it is meant to catch. Verified -- this test
    failed on Linux against that earlier implementation while passing on
    Windows, whose inode numbers differ.
    """
    monkeypatch.setattr(ops.secrets, "token_hex", lambda _n: "fixedtoken")
    staged = source.parent / ".hbenc-abc123-fixedtoken.mkv"

    def _swap(cmd, *, on_progress, cancel_event, timeout=0, on_eta=None, log_path=None):
        os.remove(str(staged))          # attacker unlinks our claimed file
        open(str(staged), "w").write("attacker's file")

    monkeypatch.setattr(ops, "run_encode", _swap)
    job = Job(id="abc123")
    with pytest.raises(ops.PathNotAllowed):
        _run_job(job, EncodeRequest(
            source_path=str(source), preset_json=PRESET_DOC, preset_name="P1"
        ))
    assert not os.path.exists(str(source.parent / ".hbenc-abc123.mkv"))


def test_a_failed_encode_leaves_no_staging_or_published_file(source, monkeypatch):
    def fail(cmd, *, on_progress, cancel_event, timeout=0, on_eta=None, log_path=None):
        open(cmd[cmd.index("-o") + 1], "w").write("partial")
        raise ops.HandBrakeError("boom")

    monkeypatch.setattr(ops, "run_encode", fail)
    job = Job(id="abc123")
    with pytest.raises(ops.HandBrakeError):
        _run_job(job, EncodeRequest(
            source_path=str(source), preset_json=PRESET_DOC, preset_name="P1"
        ))
    leftovers = [p for p in os.listdir(str(source.parent)) if p.startswith(".hbenc-")]
    assert leftovers == []


# --- virtual encoders ---------------------------------------------------------

HDR_BIN = "/usr/local/bin/HandBrakeCLI-hdr"

HDR_DOC = {
    "PresetList": [
        {
            "Folder": True,
            "PresetName": "Mine",
            "ChildrenArray": [
                {"PresetName": "HDR", "VideoEncoder": "svt_av1_hdr_10bit", "FileFormat": "av_mkv"},
                {"PresetName": "Other", "VideoEncoder": "svt_av1_hdr_10bit", "FileFormat": "av_mkv"},
            ],
        }
    ]
}


@pytest.fixture
def hdr_map(tmp_path, monkeypatch):
    from app import encoder_map

    path = tmp_path / "encoders.json"
    path.write_text(json.dumps({
        "schema": 1,
        "virtual_encoders": {
            "svt_av1_hdr": {"binary": HDR_BIN, "encoder": "svt_av1"},
            "svt_av1_hdr_10bit": {"binary": HDR_BIN, "encoder": "svt_av1_10bit"},
        },
    }))
    monkeypatch.setattr(ops.config, "ENCODER_MAP_PATH", str(path))
    encoder_map.reset_cache()


def _capture(seen):
    def fake_run(cmd, *, on_progress, cancel_event, timeout=0, on_eta=None, log_path=None):
        seen["cmd"] = cmd
        preset_file = cmd[cmd.index("--preset-import-file") + 1]
        seen["content"] = json.loads(open(preset_file).read())

    return fake_run


def test_virtual_encoder_runs_hdr_binary_with_real_name(source, hdr_map, monkeypatch):
    seen: dict = {}
    monkeypatch.setattr(ops, "run_encode", _capture(seen))
    _run_job(Job(id="abc123"), EncodeRequest(
        source_path=str(source), preset_json=HDR_DOC, preset_name="HDR"
    ))
    assert seen["cmd"][0] == HDR_BIN
    leaves = seen["content"]["PresetList"][0]["ChildrenArray"]
    assert leaves[0]["VideoEncoder"] == "svt_av1_10bit"
    assert leaves[1]["VideoEncoder"] == "svt_av1_hdr_10bit"


def test_rewrite_leaves_request_document_untouched(source, hdr_map, monkeypatch):
    import copy

    monkeypatch.setattr(ops, "run_encode", lambda *a, **k: None)
    req = EncodeRequest(source_path=str(source), preset_json=copy.deepcopy(HDR_DOC), preset_name="HDR")
    _run_job(Job(id="abc123"), req)
    assert req.preset_json == HDR_DOC


def test_stock_preset_argv_is_unchanged(source, hdr_map, monkeypatch):
    seen: dict = {}
    monkeypatch.setattr(ops, "run_encode", _capture(seen))
    _run_job(Job(id="abc123"), EncodeRequest(
        source_path=str(source), preset_json=PRESET_DOC, preset_name="P1"
    ))
    assert seen["cmd"][0] == ops.config.HANDBRAKE_BIN
    assert seen["content"] == PRESET_DOC


def test_encoder_used_reports_virtual_name(source, hdr_map, monkeypatch):
    monkeypatch.setattr(ops, "run_encode", lambda *a, **k: None)
    job = Job(id="abc123")
    _run_job(job, EncodeRequest(
        source_path=str(source), preset_json=HDR_DOC, preset_name="HDR"
    ))
    assert job.encoder_used == "svt_av1_hdr_10bit"


def test_log_starts_with_header(source, hdr_map, tmp_path, monkeypatch):
    monkeypatch.setattr(ops, "run_encode", lambda *a, **k: None)
    log = tmp_path / "handbrake.log"
    _run_job(Job(id="abc123"), EncodeRequest(
        source_path=str(source), preset_json=HDR_DOC, preset_name="HDR"
    ), log_path=str(log))
    lines = log.read_text(encoding="utf-8").split("\n")
    assert lines[0] == f"binary: {HDR_BIN}"
    assert lines[1] == "encoder: svt_av1_10bit (requested: svt_av1_hdr_10bit)"
    assert lines[2] == "preset: HDR"
    assert lines[3] == f"source: {os.path.realpath(source)}"
    assert lines[4].startswith("started: 20") and lines[4].endswith("+00:00")
    assert lines[5] == ""


def test_staging_path_recorded_during_encode_and_cleared_after(source, monkeypatch):
    seen: dict = {}

    def fake_run(cmd, **kwargs):
        seen["during"] = job.staging_path

    monkeypatch.setattr(ops, "run_encode", fake_run)
    job = Job(id="abc123")
    _run_job(job, EncodeRequest(
        source_path=str(source), preset_json=PRESET_DOC, preset_name="P1"
    ))
    assert os.path.basename(seen["during"]).startswith(".hbenc-abc123")
    assert job.staging_path is None


def test_staging_path_cleared_after_failure(source, monkeypatch):
    def fail(*a, **k):
        raise ops.HandBrakeError("boom")

    monkeypatch.setattr(ops, "run_encode", fail)
    job = Job(id="abc123")
    with pytest.raises(ops.HandBrakeError):
        _run_job(job, EncodeRequest(
            source_path=str(source), preset_json=PRESET_DOC, preset_name="P1"
        ))
    assert job.staging_path is None


def test_staging_path_is_persisted_while_running(source, tmp_path, monkeypatch):
    import json as _json

    from app.job_manager import JobManager
    from app.job_store import JobStore

    manager = JobManager(workers=1, store=JobStore(str(tmp_path / "store")))
    job = Job(id="abc123")
    manager._jobs[job.id] = job
    seen: dict = {}

    def fake_run(cmd, **kwargs):
        record = os.path.join(manager.store.log_path(job.id)[: -len("handbrake.log")], "job.json")
        seen["during"] = _json.load(open(record))["staging_path"]

    monkeypatch.setattr(ops, "run_encode", fake_run)
    log = manager.store.log_path(job.id)
    os.makedirs(os.path.dirname(log))
    ops.run_encode_job(job, EncodeRequest(
        source_path=str(source), preset_json=PRESET_DOC, preset_name="P1"
    ), log_path=log, persist=manager.persist)
    record = os.path.join(os.path.dirname(log), "job.json")
    assert os.path.basename(seen["during"]).startswith(".hbenc-abc123")
    assert _json.load(open(record))["staging_path"] is None


def test_unwritable_log_does_not_fail_the_encode(source, tmp_path, monkeypatch):
    seen: dict = {}

    def fake_run(cmd, **kwargs):
        seen["log_path"] = kwargs.get("log_path")

    monkeypatch.setattr(ops, "run_encode", fake_run)
    blocker = tmp_path / "afile"
    blocker.write_text("x")
    job = Job(id="abc123")
    _run_job(job, EncodeRequest(
        source_path=str(source), preset_json=PRESET_DOC, preset_name="P1"
    ), log_path=str(blocker / "sub" / "handbrake.log"))
    assert seen["log_path"] is None


def test_missing_log_folder_is_created(source, tmp_path, monkeypatch):
    monkeypatch.setattr(ops, "run_encode", lambda *a, **k: None)
    log = tmp_path / "missing" / "handbrake.log"
    _run_job(Job(id="abc123"), EncodeRequest(
        source_path=str(source), preset_json=PRESET_DOC, preset_name="P1"
    ), log_path=str(log))
    assert log.read_text(encoding="utf-8").startswith("binary: ")


def test_cancelled_job_does_not_recreate_its_log_folder(source, tmp_path, monkeypatch):
    """DELETE between claim and header removes the job's folder and sets the
    cancel event: the header must not bring the folder back."""
    seen: dict = {}

    def fake_run(cmd, **kwargs):
        seen["log_path"] = kwargs.get("log_path")

    monkeypatch.setattr(ops, "run_encode", fake_run)
    log = tmp_path / "jobs" / "abc123" / "handbrake.log"
    job = Job(id="abc123")
    job.cancel_event.set()
    _run_job(job, EncodeRequest(
        source_path=str(source), preset_json=PRESET_DOC, preset_name="P1"
    ), log_path=str(log))
    assert not (tmp_path / "jobs" / "abc123").exists()
    assert seen["log_path"] is None


def test_staging_path_is_persisted_before_the_file_is_claimed(source, monkeypatch):
    """A crash right after the claim must leave a record recovery can use:
    staging and output paths are persisted before the file exists."""
    seen: list = []
    real_open = os.open

    def spy_open(path, *a, **k):
        if os.path.basename(str(path)).startswith(".hbenc-abc123-"):
            seen.append(("claim", os.path.exists(path)))
        return real_open(path, *a, **k)

    def persist(job):
        if job.staging_path and not seen:
            seen.append(("persist", job.staging_path, job.output_path,
                         os.path.exists(job.staging_path)))

    monkeypatch.setattr(ops.os, "open", spy_open)
    monkeypatch.setattr(ops, "run_encode", lambda *a, **k: None)
    job = Job(id="abc123")
    ops.run_encode_job(job, EncodeRequest(
        source_path=str(source), preset_json=PRESET_DOC, preset_name="P1"
    ), log_path=os.path.join(tempfile.mkdtemp(), "handbrake.log"), persist=persist)
    assert seen[0][0] == "persist"
    _, staging, output, existed = seen[0]
    assert os.path.basename(staging).startswith(".hbenc-abc123-")
    assert output == os.path.join(os.path.dirname(staging), ".hbenc-abc123.mkv")
    assert existed is False
    assert seen[1] == ("claim", False)


def test_failed_claim_clears_the_persisted_staging_path(source, monkeypatch):
    records: list = []

    def refuse(path, *a, **k):
        raise FileExistsError(17, "File exists")

    monkeypatch.setattr(ops.os, "open", refuse)
    job = Job(id="abc123")
    with pytest.raises(ops.PathNotAllowed):
        ops.run_encode_job(job, EncodeRequest(
            source_path=str(source), preset_json=PRESET_DOC, preset_name="P1"
        ), log_path=os.path.join(tempfile.mkdtemp(), "handbrake.log"),
            persist=lambda j: records.append(j.staging_path))
    assert job.staging_path is None
    assert job.output_path is None
    assert records[-1] is None
