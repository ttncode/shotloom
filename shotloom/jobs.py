"""The render queue: one job at a time, each job a folder with job.json, safe against a restart mid-render.

`enqueue`/`take_next` are the only doors to the queue, so its backing can change without touching the callers.
"""
import fcntl
import hashlib
import json
import logging
import os
import queue
import shutil
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from shotloom import storage
from shotloom.catalog import Catalog, load_catalog
from shotloom.render import render_video
from shotloom.spec import VideoSpec

logger = logging.getLogger("shotloom.jobs")

FINISHED = ("ready", "failed")
# A job interrupted twice by a restart is more likely to be the cause of the restart than its victim.
MOST_ATTEMPTS = 2
KEEP_FILES_SECONDS = float(os.environ.get("SHOTLOOM_KEEP_DAYS", "7")) * 86_400

_waiting_jobs: queue.Queue[str] = queue.Queue()
_job_changed = threading.Condition()
_progress: dict[str, float] = {}


# ------------------------------------------------------------------ submit and read

def submit_video(spec: VideoSpec, catalog: Catalog) -> str:
    """Queues a render and returns its id. The same spec on the same catalog is the same job; a failed one runs again."""
    video_id = identify_video(spec, catalog.version)
    with _job_changed:
        job = read_job(video_id)
        if job and job["status"] != "failed":
            return video_id
        write_job({"video_id": video_id, "status": "queued", "attempts": 0, "created": time.time(),
                   "catalog_version": catalog.version, "spec": spec.model_dump()})

    enqueue(video_id)
    return video_id


def identify_video(spec: VideoSpec, catalog_version: str) -> str:
    canonical = json.dumps(spec.model_dump(), sort_keys=True, ensure_ascii=False) + catalog_version
    return hashlib.sha256(canonical.encode()).hexdigest()[:16]


def wait_for_job(video_id: str, seconds: float) -> dict | None:
    """The job as soon as it is ready or failed, or as it stands when the wait runs out. None if unknown."""
    deadline = time.monotonic() + seconds
    with _job_changed:
        while True:
            job = read_job(video_id)
            remaining = deadline - time.monotonic()
            if job is None or job["status"] in FINISHED or remaining <= 0:
                return job
            _job_changed.wait(remaining)


def describe_job(job: dict) -> dict:
    """What a caller is told about a job."""
    video_id, ready = job["video_id"], job["status"] == "ready"
    has_film = ready and job["spec"]["quality"] == "final"
    return {
        "video_id": video_id,
        "status": job["status"],
        "progress": 1.0 if ready else round(_progress.get(video_id, 0.0), 3),
        "seconds": job.get("seconds"),
        "video_url": f"/videos/{video_id}/file" if has_film else None,
        "sheet_urls": [f"/videos/{video_id}/sheets/{number}" for number in range(job.get("sheets", 0))] if ready else [],
        "checks": job.get("checks", {}),
        "error": job.get("error"),
    }


def read_job(video_id: str) -> dict | None:
    try:
        return json.loads(job_file(video_id).read_text())
    except (FileNotFoundError, ValueError):
        return None


def write_job(job: dict) -> None:
    path = job_file(job["video_id"])
    path.parent.mkdir(parents=True, exist_ok=True)
    # Written beside and renamed, so a restart never finds half a job.json.
    unfinished = path.with_suffix(".json.part")
    unfinished.write_text(json.dumps(job, ensure_ascii=False))
    unfinished.replace(path)


def update_job(video_id: str, **changes) -> dict:
    with _job_changed:
        job = {**read_job(video_id), **changes}
        write_job(job)
        _job_changed.notify_all()
    return job


def job_file(video_id: str) -> Path:
    return storage.job_folder(video_id) / "job.json"


# ------------------------------------------------------------------ queue

def enqueue(video_id: str) -> None:
    _waiting_jobs.put(video_id)


def take_next() -> str:
    return _waiting_jobs.get()


# ------------------------------------------------------------------ worker

def start_worker() -> None:
    requeue_unfinished_jobs()
    threading.Thread(target=work_forever, name="shotloom-worker", daemon=True).start()


def requeue_unfinished_jobs() -> None:
    """After a restart: queued jobs wait again, the interrupted one starts over, unless it was interrupted before."""
    for job in sorted(read_all_jobs(), key=lambda job: job["created"]):
        if job["status"] == "rendering" and job["attempts"] >= MOST_ATTEMPTS:
            update_job(job["video_id"], status="failed", error="interrupted twice")
        elif job["status"] in ("queued", "rendering"):
            update_job(job["video_id"], status="queued")
            enqueue(job["video_id"])


def read_all_jobs() -> list[dict]:
    if not storage.jobs_folder().is_dir():
        return []
    jobs = (read_job(folder.name) for folder in storage.jobs_folder().iterdir())
    return [job for job in jobs if job]


def work_forever() -> None:
    while True:
        render_job(take_next())
        remove_expired_files()


def render_job(video_id: str) -> None:
    job = update_job(video_id, status="rendering", attempts=read_job(video_id)["attempts"] + 1, error=None)
    try:
        spec = VideoSpec.model_validate(job["spec"])
        catalog = load_catalog(spec.channel)
        if catalog.version != job["catalog_version"]:
            raise RuntimeError("the catalog changed after this video was submitted; submit it again")
        with machine_lock():
            result = render_video(spec, catalog, storage.job_folder(video_id), lambda progress: _progress.__setitem__(video_id, progress))
    except Exception as error:  # the worker is the only one; whatever a render raises, it must live to take the next job
        logger.exception("render of %s failed", video_id)
        update_job(video_id, status="failed", error=str(error) or type(error).__name__)
        return
    finally:
        _progress.pop(video_id, None)

    update_job(video_id, status="ready", **result)


@contextmanager
def machine_lock():
    """Held while rendering. Drawing new catalog art (`flock data/machine.lock ...`) takes the same lock: the CPU fits one."""
    storage.machine_lock_path().parent.mkdir(parents=True, exist_ok=True)
    with open(storage.machine_lock_path(), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def remove_expired_files() -> None:
    oldest_kept = time.time() - KEEP_FILES_SECONDS
    for job in read_all_jobs():
        if job["status"] in FINISHED and job["created"] < oldest_kept:
            shutil.rmtree(storage.job_folder(job["video_id"]))

    if storage.audio_folder().is_dir():
        for clip in storage.audio_folder().glob("*.wav"):
            if clip.stat().st_mtime < oldest_kept:
                clip.unlink()
