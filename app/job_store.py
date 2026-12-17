"""Folder-per-job persistence: ``<root>/jobs/<id>/job.json`` plus its log.

Plain JSON/text files only. ``job.json`` is written atomically (temp file in
the same folder, then ``os.replace``) so a crash mid-write never leaves a
half-written record behind.
"""

import json
import logging
import os
import shutil
import tempfile

from app.job_manager import Job, JobStatus

logger = logging.getLogger(__name__)

_JOB_FILE = "job.json"
_LOG_FILE = "handbrake.log"
_PROBE_FILE = ".write-probe"
# Fields persisted as-is (``job_id`` and ``status`` are handled separately).
_PLAIN_FIELDS = (
    "progress",
    "message",
    "error",
    "error_code",
    "output_path",
    "encoder_used",
    "created_at",
    "started_at",
    "finished_at",
    "staging_path",
)


class JobStore:
    def __init__(self, root: str | None) -> None:
        # The temp dir this process created, if any. Never a configured root.
        self._owned_tmp: str | None = None
        if root is None:
            self.root = tempfile.mkdtemp(prefix="hbenc-jobs-")
            self._owned_tmp = self.root
            self.persistent = False
        else:
            self.root = root
            self.persistent = True
        self._jobs_dir = os.path.join(self.root, "jobs")
        try:
            os.makedirs(self._jobs_dir, exist_ok=True)
            probe = os.path.join(self._jobs_dir, _PROBE_FILE)
            with open(probe, "w") as fh:
                fh.write("ok")
            os.remove(probe)
        except OSError as exc:
            raise RuntimeError(
                f"ENCODER_DATA_DIR {root!r} is not writable: {exc}"
            ) from exc

    def cleanup_temp(self) -> None:
        """Best-effort removal of the temp dir created for a non-persistent
        store. A configured ENCODER_DATA_DIR is never touched."""
        if self._owned_tmp is not None:
            shutil.rmtree(self._owned_tmp, ignore_errors=True)

    def job_dir(self, job_id: str) -> str:
        return os.path.join(self._jobs_dir, job_id)

    def log_path(self, job_id: str) -> str:
        return os.path.join(self.job_dir(job_id), _LOG_FILE)

    def save(self, job: Job) -> None:
        folder = self.job_dir(job.id)
        os.makedirs(folder, exist_ok=True)
        data = job.to_dict()
        data.pop("eta_seconds", None)
        data.pop("has_log", None)
        data["staging_path"] = job.staging_path
        fd, tmp = tempfile.mkstemp(dir=folder, prefix=".job-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh)
            os.replace(tmp, os.path.join(folder, _JOB_FILE))
        except BaseException:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise

    def load_all(self) -> list[Job]:
        jobs: list[Job] = []
        try:
            names = sorted(os.listdir(self._jobs_dir))
        except FileNotFoundError:
            return jobs
        for name in names:
            folder = os.path.join(self._jobs_dir, name)
            if not os.path.isdir(folder):
                continue
            try:
                with open(os.path.join(folder, _JOB_FILE), encoding="utf-8") as fh:
                    data = json.load(fh)
                job = Job(
                    id=name,  # the folder is the identity, never the file contents
                    status=JobStatus(data.get("status", JobStatus.QUEUED.value)),
                )
                for key in _PLAIN_FIELDS:
                    if key in data:
                        setattr(job, key, data[key])
            except (FileNotFoundError, ValueError, AttributeError, TypeError) as exc:
                # No record, or one that can never be read back (corrupt
                # JSON, bad status): the folder is not a job any more.
                logger.warning("Dropping unusable job folder %s: %s", folder, exc)
                shutil.rmtree(folder, ignore_errors=True)
                continue
            except OSError as exc:
                # Possibly transient (permissions after a PUID change, a
                # flaky volume): keep the record and its log for next start.
                logger.warning("Skipping unreadable job folder %s: %s", folder, exc)
                continue
            jobs.append(job)
        return jobs

    def delete(self, job_id: str) -> None:
        shutil.rmtree(self.job_dir(job_id), ignore_errors=True)
