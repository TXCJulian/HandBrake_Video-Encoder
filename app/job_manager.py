"""Thread-safe job store with a bounded worker pool and TTL eviction.

One worker by default: sequential encodes prevent GPU thrashing, and NVENC
enforces a limit on concurrent encode sessions.
"""

import logging
import os
import queue
import re
import threading
import time
import uuid
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import TYPE_CHECKING, Callable

from app import config
from app.paths import OUTPUT_PREFIX, is_within_allowed_roots
from app.handbrake_runner import HandBrakeCancelled

if TYPE_CHECKING:
    from app.job_store import JobStore

logger = logging.getLogger(__name__)


class JobStatus(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


_TERMINAL = {JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.CANCELLED}
_ETA_MAX_AGE_SECONDS = 30
_INTERRUPTED_MESSAGE = "Encoder restarted during this job"


class QueueFull(RuntimeError):
    """Raised by :meth:`JobManager.submit` when the backlog is at its limit.

    An exception rather than a FAILED job (the shape used for "not running"),
    because this is a transient capacity condition the caller should retry —
    not an outcome worth storing and polling.
    """


@dataclass
class Job:
    """Concurrency invariant: single-writer — only the worker thread owning
    this job mutates its fields, including ``status``; the terminal writes in
    ``_worker`` are made *without* ``JobManager._lock``. Their visibility to
    other threads rests on CPython's GIL (each attribute store is atomic and
    globally ordered) rather than on any explicit lock — a free-threaded
    (no-GIL) build would need real locking here, since a plain attribute
    store then carries no cross-thread ordering guarantee. Lock-free reads of
    all fields (by ``GET /jobs/{id}``) are safe *because* of the
    single-writer invariant; do not add a second writer without revisiting
    it. ``_claim`` and ``submit`` are the two exceptions that write ``status``
    (and, in ``_claim``'s case, ``started_at``) under ``JobManager._lock`` — both do so before the job has (or, for
    submit's synthetic FAILED case, ever will have) a worker thread touching
    it, so there is no second concurrent writer at that point either.
    """

    id: str
    status: JobStatus = JobStatus.QUEUED
    progress: float = 0.0
    eta_seconds: int | None = None
    eta_updated_at: float | None = None
    message: str = ""
    error: str | None = None
    output_path: str | None = None
    encoder_used: str | None = None
    created_at: float = field(default_factory=time.time)
    # When a worker claimed the job: the encode itself, not time spent queued.
    started_at: float | None = None
    finished_at: float | None = None
    cancel_event: threading.Event = field(default_factory=threading.Event)
    error_code: str | None = None
    # Persisted by the job store, but not client-facing (so not in to_dict).
    staging_path: str | None = None
    has_log: bool = False

    def set_eta(self, seconds: int | None) -> None:
        self.eta_seconds = seconds
        self.eta_updated_at = time.monotonic() if seconds is not None else None

    def to_dict(self) -> dict:
        """Client-facing view.

        ``output_path`` is where the finished file was written. The caller
        needs it to perform the swap, and it is derived here rather than
        supplied by the caller.
        """
        eta = self.eta_seconds
        if (
            self.status != JobStatus.RUNNING
            or self.eta_updated_at is None
            or time.monotonic() - self.eta_updated_at > _ETA_MAX_AGE_SECONDS
        ):
            eta = None
        # Gated on a terminal status, not just finished_at: _worker writes
        # finished_at *before* the status, so a reader in between would
        # otherwise see a RUNNING job that already reports a duration.
        encode_seconds = None
        if (
            self.status in _TERMINAL
            and self.started_at is not None
            and self.finished_at is not None
        ):
            encode_seconds = round(self.finished_at - self.started_at)
        return {
            "job_id": self.id,
            "status": self.status.value,
            "progress": round(self.progress, 1),
            "eta_seconds": eta,
            "message": self.message,
            "error": self.error,
            "error_code": self.error_code,
            "has_log": self.has_log,
            "output_path": self.output_path,
            "encoder_used": self.encoder_used,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "encode_seconds": encode_seconds,
        }


class JobManager:
    def __init__(
        self,
        workers: int | None = None,
        ttl_seconds: int | None = None,
        max_queue: int | None = None,
        store: "JobStore | None" = None,
    ):
        self._workers = workers if workers is not None else config.WORKERS
        self._ttl = ttl_seconds if ttl_seconds is not None else config.JOB_TTL_SECONDS
        self._max_queue = max_queue if max_queue is not None else config.MAX_QUEUE
        if store is None:
            # Imported here: job_store imports Job/JobStatus from this module.
            from app.job_store import JobStore

            store = JobStore(config.DATA_DIR)
        self.store = store
        self._jobs: dict[str, Job] = {}
        self._lock = threading.Lock()
        # Deliberately unbounded, with the limit enforced by _pending in
        # submit() instead. A queue.Queue(maxsize=...) would make shutdown()'s
        # sentinel put() block behind a full backlog and hang the lifespan --
        # the sentinels must always get through.
        self._queue: "queue.Queue[tuple[Job, Callable[[Job], None]] | None]" = (
            queue.Queue()
        )
        # Jobs enqueued but not yet picked up by a worker. Running jobs are not
        # counted: they are already bounded by the worker count.
        self._pending = 0
        self._threads: list[threading.Thread] = []
        self._running = False
        self._shutting_down = False

    def persist(self, job: Job) -> None:
        """Save *job* now (public hook for job functions); never raises."""
        self._persist(job)

    def _persist(self, job: Job) -> None:
        """Write *job* to the store; never raises.

        Runs under ``_lock`` and only for jobs still registered, so a
        ``delete()``/``sweep()`` cannot be undone by a worker re-creating the
        folder of a job that was removed while it ran. A disk error is
        logged: it must not kill the worker or fail a finished job.
        """
        try:
            with self._lock:
                if self._jobs.get(job.id) is not job:
                    return
                job.has_log = os.path.exists(self.store.log_path(job.id))
                self.store.save(job)
        except Exception:  # noqa: BLE001
            logger.exception("Could not persist job %s", job.id)

    @staticmethod
    def _mark_interrupted(job: Job) -> None:
        # finished_at before status, as everywhere else.
        job.finished_at = time.time()
        job.error = _INTERRUPTED_MESSAGE
        job.error_code = "interrupted"
        job.status = JobStatus.FAILED

    @staticmethod
    def _is_own_staging(job: Job) -> bool:
        """True only for a path ``derive_staging_path`` could have produced
        for this job. ``job.json`` is not trusted: anything else read from a
        job record is not ours to delete.

        - absolute and already normalised (no ``..``, no relative path);
        - named exactly ``.hbenc-<id>-<token>.<ext>``;
        - in the same folder as the job's ``.hbenc-<id>.<ext>`` output, with
          the same extension (both are siblings of the source);
        - that folder, symlinks resolved, inside ``ENCODER_ALLOWED_ROOTS``,
          which comes from the environment rather than the record.
        """
        staging, output = job.staging_path, job.output_path
        if not isinstance(staging, str) or not isinstance(output, str):
            return False
        if not os.path.isabs(staging) or os.path.normpath(staging) != staging:
            return False
        folder, name = os.path.split(staging)
        match = re.fullmatch(
            rf"{re.escape(OUTPUT_PREFIX + job.id)}-[A-Za-z0-9_-]+\.(?P<ext>[A-Za-z0-9_-]+)",
            name,
        )
        if not match:
            return False
        if output != os.path.join(folder, f"{OUTPUT_PREFIX}{job.id}.{match['ext']}"):
            return False
        return is_within_allowed_roots(folder)

    def recover(self) -> int:
        """Load persisted jobs; call before :meth:`start`.

        Jobs that were queued or running when the previous process died can
        never finish: mark them failed (``interrupted``) and drop their
        partial staging file. Returns how many were interrupted.
        """
        interrupted = 0
        for job in self.store.load_all():
            if job.status not in _TERMINAL:
                interrupted += 1
                staging = job.staging_path
                if staging and not self._is_own_staging(job):
                    logger.warning(
                        "Ignoring staging path of unexpected shape for %s: %r",
                        job.id,
                        staging,
                    )
                elif staging and os.path.lexists(staging):
                    try:
                        os.remove(staging)
                    except OSError:
                        logger.warning("Could not remove staging file %s", staging)
                self._mark_interrupted(job)
            with self._lock:
                self._jobs[job.id] = job
            if job.status is JobStatus.FAILED and job.error_code == "interrupted":
                self._persist(job)
            else:
                job.has_log = os.path.exists(self.store.log_path(job.id))
        return interrupted

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        for i in range(max(1, self._workers)):
            thread = threading.Thread(
                target=self._worker, name=f"encoder-worker-{i}", daemon=True
            )
            thread.start()
            self._threads.append(thread)

    def shutdown(self) -> None:
        """Stop the workers, killing any HandBrake still running.

        Cancelling every non-terminal job first is load-bearing: the
        sentinels queue up *behind* pending work, the workers are daemons,
        and join(timeout) gives up long before a real encode finishes.
        Without setting the cancel events, a running encode's child process
        survives the process that spawned it and keeps writing a partial
        file nobody will collect.

        ``_running`` is cleared under ``_lock`` *before* the pending snapshot
        is taken, in the same critical section, so it cannot interleave with
        ``submit()``: either ``submit()`` sees ``_running`` still True and
        enqueues the job (in which case it is present in ``self._jobs`` and
        this snapshot will catch it), or it sees ``_running`` False and
        rejects the job itself without ever reaching the queue. There is no
        window where a job is enqueued but excluded from `pending`.
        """
        with self._lock:
            self._running = False
            self._shutting_down = True
            pending = [j for j in self._jobs.values() if j.status not in _TERMINAL]
        for job in pending:
            job.cancel_event.set()
        for _ in self._threads:
            self._queue.put(None)
        for thread in self._threads:
            thread.join(timeout=2.0)
        self._threads.clear()
        # A worker that outlived the join may still be unwinding its encode.
        # Record the interruption on disk from a copy (the worker stays the
        # only writer of the live Job); a worker that finishes later also
        # records "interrupted", so the two agree.
        for job in pending:
            if job.status in _TERMINAL:
                continue
            snapshot = replace(job)
            self._mark_interrupted(snapshot)
            try:
                with self._lock:
                    if self._jobs.get(job.id) is job:
                        self.store.save(snapshot)
            except Exception:  # noqa: BLE001
                logger.exception("Could not persist job %s", job.id)

    def submit(self, fn: Callable[[Job], None]) -> Job:
        """Queue *fn* to run against a fresh job, unless the manager is not
        running (never started, or already shut down).

        In the not-running case the job is marked FAILED immediately rather
        than silently enqueued: with no worker consuming the queue it would
        stay QUEUED forever, invisible to ``sweep()`` (which only evicts
        terminal jobs) and reported as perpetually queued by ``GET
        /jobs/{id}``. Returning a FAILED job keeps the caller's contract
        simple — no exception to catch — while making the condition visible.
        """
        job = Job(id=uuid.uuid4().hex)
        with self._lock:
            if not self._running:
                job.finished_at = time.time()
                job.error = "Service is shutting down; job not accepted"
                job.status = JobStatus.FAILED
                return job
            if self._max_queue > 0 and self._pending >= self._max_queue:
                # Refused before the job is stored, so nothing is left behind
                # to poll, sweep, or leak.
                raise QueueFull(
                    f"{self._pending} job(s) already waiting for a worker "
                    f"(limit {self._max_queue})"
                )
            self._pending += 1
            self._jobs[job.id] = job
        self._persist(job)
        self._queue.put((job, fn))
        return job

    def get(self, job_id: str) -> Job | None:
        with self._lock:
            return self._jobs.get(job_id)

    def delete(self, job_id: str) -> bool:
        """Remove a job, cancelling it first if it is still running.

        Removes the job's folder (record and log). The published output
        beside the source is never touched; the job function removes its own
        partial on cancellation or failure.
        """
        with self._lock:
            job = self._jobs.pop(job_id, None)
            if job is None:
                return False
            job.cancel_event.set()
            self.store.delete(job_id)
        return True

    def sweep(self) -> int:
        """Evict finished jobs older than the TTL. Returns the number removed.

        The ``finished_at is None`` check is defensive: ``_worker`` writes
        ``finished_at`` *before* the terminal status, so any thread observing
        a terminal status already sees a populated ``finished_at``. If that
        ordering is ever changed, this guard prevents a crash — but the real
        fix would belong in ``_worker``, not here.
        """
        now = time.time()
        expired: list[str] = []
        with self._lock:
            for job_id, job in self._jobs.items():
                if job.status not in _TERMINAL or job.finished_at is None:
                    continue
                if now - job.finished_at >= self._ttl:
                    expired.append(job_id)
            for job_id in expired:
                self._jobs.pop(job_id, None)
                self.store.delete(job_id)
        return len(expired)

    def _claim(self, job: Job) -> bool:
        """Atomically decide whether this worker may run *job*.

        Serialised under the same lock ``delete()`` uses, so a job deleted
        while queued is never started.
        """
        with self._lock:
            if job.cancel_event.is_set():
                return False
            job.started_at = time.time()
            job.status = JobStatus.RUNNING
        self._persist(job)
        return True

    def _worker(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                return
            job, fn = item
            # The job has left the backlog: free its slot before running it,
            # so the bound covers work *waiting*, not work in progress.
            with self._lock:
                self._pending -= 1
            if not self._claim(job):
                # finished_at before status, so any thread observing a
                # terminal status also observes a populated finished_at.
                if self._shutting_down:
                    self._mark_interrupted(job)
                else:
                    job.finished_at = time.time()
                    job.status = JobStatus.CANCELLED
                self._persist(job)
                continue
            try:
                fn(job)
            except HandBrakeCancelled:
                if self._shutting_down:
                    self._mark_interrupted(job)
                else:
                    job.finished_at = time.time()
                    job.status = JobStatus.CANCELLED
                self._persist(job)
            except Exception as exc:  # noqa: BLE001 - surfaced to the client
                if self._shutting_down and job.cancel_event.is_set():
                    # The kill at shutdown surfaced as a runner error.
                    self._mark_interrupted(job)
                    self._persist(job)
                    continue
                logger.exception("Job %s failed", job.id)
                job.finished_at = time.time()
                job.error = str(exc)
                job.error_code = getattr(exc, "error_code", None)
                job.status = JobStatus.FAILED
                self._persist(job)
            except BaseException as exc:
                # SystemExit/KeyboardInterrupt/etc. would otherwise propagate
                # out of _worker and silently kill this thread — with the
                # mandated single-worker default that stops the whole
                # service without a trace. Mark the job FAILED so it is at
                # least observable, then re-raise to preserve normal
                # interpreter-level semantics for these exceptions.
                logger.exception("Job %s failed with BaseException", job.id)
                job.finished_at = time.time()
                job.error = str(exc)
                job.error_code = getattr(exc, "error_code", None)
                job.status = JobStatus.FAILED
                self._persist(job)
                raise
            else:
                job.finished_at = time.time()
                job.progress = 100.0
                job.status = JobStatus.COMPLETED
                self._persist(job)


manager = JobManager()
