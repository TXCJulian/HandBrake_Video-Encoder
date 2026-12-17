"""The encode operation: validate, build argv, run, clean up on failure."""

import json
import logging
import os
import secrets
import tempfile
from collections.abc import Callable
from datetime import datetime, timezone

from app import config, encoder_map
from app.handbrake_runner import (
    HandBrakeError,
    build_encode_command,
    run_encode,
)
from app.job_manager import Job
from app.models import EncodeRequest
from app.paths import (
    PathNotAllowed,
    derive_output_path,
    derive_staging_path,
    validate_source_path,
)
from app.presets import (
    PresetError,
    find_preset,
    preset_encoder,
    preset_extension,
    with_encoder,
)

logger = logging.getLogger(__name__)

_CLOSED = -1


def run_encode_job(
    job: Job,
    req: EncodeRequest,
    *,
    log_path: str,
    persist: Callable[[Job], None] | None = None,
) -> None:
    """Encode one file. Raises on failure; the job manager records the outcome.

    The source is validated a second time here even though the route already
    did it. Defence in depth: the op must be safe when invoked outside a
    route, and the gap between the route's check and the worker actually
    running is not zero.

    *log_path* receives a header and then HandBrake's full stderr. Its folder
    belongs to the job store; it is created here if an earlier persist failed.
    Logging is best-effort: if the header cannot be written the encode runs
    without a log.
    """
    src = validate_source_path(req.source_path)
    preset = find_preset(req.preset_json, req.preset_name)
    encoder = preset_encoder(preset)
    # A virtual encoder (svt_av1_hdr) runs on its own HandBrake build, which
    # only knows the real name (svt_av1): hand that build a copy of the
    # document with the name translated. Stock encoders pass through as-is.
    target = encoder_map.resolve(encoder)
    document = (
        req.preset_json
        if target.encoder == encoder
        else with_encoder(req.preset_json, req.preset_name, target.encoder)
    )
    extension = preset_extension(preset)
    dst = derive_output_path(src, job.id, extension)

    if os.path.realpath(dst) == src:
        # Unreachable through the API today (job.id is a fresh uuid4), but
        # run_encode_job is explicitly callable outside a route with a
        # caller-chosen id. Were this to collide, HandBrakeCLI's -o would
        # truncate the source in place, and a subsequent failure would then
        # have _remove_partial delete it outright. Caught where the claim on
        # dst is made, before anything touches disk.
        raise PathNotAllowed("Derived output collides with the source")

    # Encode to a name the caller cannot predict, then publish by rename.
    #
    # dst is derivable by anyone holding the job id, which the caller receives
    # in the 202. A symlink pre-created there is followed by HandBrakeCLI's -o,
    # writing the encode through it to an arbitrary target -- outside the
    # allowed roots included. Verified against the real binary: a decoy file
    # went from 26 bytes to 5018 bytes of video. The realpath(dst) == src check
    # above only covers the case where that target is the source itself.
    #
    # The staging token is fresh randomness that never leaves this process, so
    # the path actually handed to HandBrake cannot be pre-empted. os.replace()
    # then swaps the finished file into place; rename replaces a symlink at the
    # destination instead of writing through it.
    staging = derive_staging_path(src, job.id, extension, secrets.token_hex(8))

    # Recorded before the file exists, so a crash right after the claim still
    # leaves a record recovery can clean up from. output_path goes with it:
    # recovery only removes a staging file that sits next to the job's own
    # output. The path the finished file will occupy does not exist until
    # the encode completes and is published -- callers must key off the
    # job's terminal status, not the presence of this file.
    job.output_path = dst
    job.staging_path = staging
    _persist(persist, job)

    # O_EXCL|O_NOFOLLOW so the claim fails rather than follows if anything at
    # all already sits there -- belt and braces, in case the staging name ever
    # becomes guessable.
    #
    # The descriptor is deliberately held open for the whole encode rather than
    # closed here. It is the anchor for the tamper check below: an inode with
    # an open descriptor cannot be freed, so if the path is unlinked and
    # replaced, the new file is guaranteed a different inode. Comparing a
    # stat() taken before and after instead would miss the swap outright --
    # Linux readily reuses a just-freed inode number for the next file created
    # in the same directory, which is exactly what a replacement is.
    try:
        fd = os.open(
            staging,
            os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0),
            # Let the process umask choose between the default 0644 (022)
            # and shared-group 0664 (002). A requested 0644 mode could never
            # gain group-write because umask only removes permission bits.
            0o666,
        )
    except OSError as exc:
        # Not ours: whatever sits there must never be removed on our behalf.
        # No output will ever exist either, as before this was recorded early.
        job.staging_path = None
        job.output_path = None
        _persist(persist, job)
        raise PathNotAllowed(
            f"Could not claim the staging output path: {exc.strerror}"
        ) from exc

    job.encoder_used = encoder
    job.message = "Encoding"

    # The preset document is written to a temp file because HandBrakeCLI can
    # only import a preset from a path. delete=False + explicit removal
    # rather than a context manager: on Windows a still-open NamedTemporaryFile
    # cannot be reopened by another process, and the test suite runs there.
    handle = tempfile.NamedTemporaryFile(
        mode="w", suffix=".json", encoding="utf-8", delete=False
    )
    try:  # noqa: PLR1702 - the claimed fd must outlive the encode; see os.close below
        # close() lives in its own finally, separate from the outer one that
        # unlinks: if json.dump raises (non-serialisable document, ENOSPC),
        # the handle must still be closed here, or os.unlink below raises
        # PermissionError on Windows (an OSError, silently swallowed by the
        # existing handler) and the temp file leaks.
        try:
            json.dump(document, handle)
        finally:
            handle.close()
        cmd = build_encode_command(
            src, staging, handle.name, req.preset_name, binary=target.binary
        )
        try:
            try:
                if job.cancel_event.is_set():
                    # Deleted between claim and here: its folder is gone, and
                    # creating the header would bring it back as an orphan.
                    log_path = None
                else:
                    os.makedirs(os.path.dirname(log_path) or ".", exist_ok=True)
                    _write_log_header(
                        log_path, target.binary, target.encoder, encoder,
                        req.preset_name, src,
                    )
            except OSError:
                # Logging is best-effort: never fail the encode over it.
                logger.warning(
                    "Could not write the log header %s; encoding without a log",
                    log_path,
                    exc_info=True,
                )
                log_path = None
            run_encode(
                cmd,
                on_progress=lambda pct: setattr(job, "progress", pct),
                on_eta=job.set_eta,
                cancel_event=job.cancel_event,
                log_path=log_path,
            )
            # samestat against the still-open descriptor, not against a stat
            # captured earlier: holding the descriptor keeps the original inode
            # alive, so a file that replaced ours cannot have inherited its
            # inode number.
            if not os.path.samestat(os.fstat(fd), os.stat(staging)):
                # The claimed file was unlinked and replaced while HandBrake
                # ran. Whatever is there now is not what this job produced, so
                # it must not be published under the job's output path.
                raise PathNotAllowed(
                    "Staging output was replaced during the encode; refusing to publish"
                )
            # Released only now: the check above needed it, and Windows -- where
            # the test suite runs, though the service itself does not -- refuses
            # to rename a file that still has an open descriptor.
            os.close(fd)
            fd = _CLOSED
            os.replace(staging, dst)
            job.staging_path = None
            _persist(persist, job)
        except BaseException:
            # Covers failure and cancellation alike: a partial output must
            # never be left behind for the caller to mistake for a finished
            # encode. The source is untouched either way.
            #
            # The claim is dropped first: Windows refuses to unlink a file that
            # still has an open descriptor, which would turn a clean failure
            # into a leaked staging file.
            if fd != _CLOSED:
                os.close(fd)
                fd = _CLOSED
            _remove_partial(staging)
            job.staging_path = None
            _persist(persist, job)
            raise
    finally:
        # Already released on the success path, just before the rename.
        if fd != _CLOSED:
            os.close(fd)
        try:
            os.unlink(handle.name)
        except OSError:
            logger.warning("Could not remove temp preset file %s", handle.name)


def _persist(persist: Callable[[Job], None] | None, job: Job) -> None:
    if persist is not None:
        persist(job)


def _write_log_header(
    log_path: str, binary: str, real: str, requested: str, preset: str, src: str
) -> None:
    started = datetime.now(timezone.utc).isoformat(timespec="seconds")
    header = (
        f"binary: {binary}\n"
        f"encoder: {real} (requested: {requested})\n"
        f"preset: {preset}\n"
        f"source: {src}\n"
        f"started: {started}\n"
        "\n"
    )
    with open(log_path, "a", encoding="utf-8", errors="replace") as fh:
        fh.write(header)


def _remove_partial(path: str) -> None:
    # lexists, not isfile: isfile() follows symlinks, so a link to a
    # directory or a dangling link would be silently left behind. os.remove
    # does not follow, so a link is unlinked rather than its target touched.
    try:
        if os.path.lexists(path):
            os.remove(path)
    except OSError:
        logger.warning("Could not remove partial output %s", path)
