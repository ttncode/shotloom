"""The work queue: one video or drawing at a time, each job a folder with job.json, safe against a restart midway.

`enqueue`/`take_next` are the only doors to the queue, so its backing can change without touching the callers.
"""
import fcntl
import hashlib
import itertools
import json
import logging
import os
import queue
import shutil
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from pydantic import TypeAdapter

from shotloom import art, storage
from shotloom.catalog import Catalog, load_catalog
from shotloom.render import render_video
from shotloom.spec import VideoSpec

logger = logging.getLogger("shotloom.jobs")

FINISHED = ("ready", "failed")
# Counts failures and crashes alike: a job that was running at two crashes is more likely their cause than their victim.
MOST_ATTEMPTS = 2
KEEP_FILES_SECONDS = float(os.environ.get("SHOTLOOM_KEEP_DAYS", "7")) * 86_400

# A video takes minutes and a list of drawings many hours, so a waiting video always goes before waiting drawings.
VIDEO, ART = "video", "art"
PRIORITY = {VIDEO: 0, ART: 1}

_waiting_jobs: queue.PriorityQueue[tuple[int, int, str]] = queue.PriorityQueue()
_arrival = itertools.count()
_job_changed = threading.Condition()
_progress: dict[str, float] = {}


# ------------------------------------------------------------------ submit and read

def submit_video(spec: VideoSpec, catalog: Catalog) -> str:
    """Queues a render and returns its id. The same spec on the same catalog is the same job; a failed one runs again."""
    return submit_job(identify_video(spec, catalog.version), VIDEO, catalog_version=catalog.version, spec=spec.model_dump())


def submit_art(request: art.ArtRequest) -> str:
    """Queues a drawing and returns its id. The same request is the same drawing; another seed gives another one."""
    canonical = json.dumps(request.model_dump(mode="json"), sort_keys=True, ensure_ascii=False)
    return submit_job(hashlib.sha256(canonical.encode()).hexdigest()[:16], ART, request=request.model_dump(mode="json"), accepted=False)


def submit_job(job_id: str, kind: str, **details) -> str:
    with _job_changed:
        job = read_job(job_id)
        if job and job["status"] != "failed":
            return job_id
        write_job({"video_id": job_id, "kind": kind, "status": "queued", "attempts": 0, "created": time.time(), **details})

    enqueue(job_id, kind)
    return job_id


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


def describe_art(job: dict) -> dict:
    """What a caller is told about a drawing."""
    art_id, ready = job["video_id"], job["status"] == "ready"
    return {
        "art_id": art_id,
        "status": job["status"],
        "accepted": job["accepted"],
        "picture_url": f"/art/{art_id}/picture" if ready else None,
        "warnings": job.get("warnings", []),
        "error": job.get("error"),
    }


def list_jobs() -> list[dict]:
    """The job being made, then the waiting ones in the order they will run, then the finished ones, newest first."""
    jobs = read_all_jobs()
    rendering = [job for job in jobs if job["status"] == "rendering"]
    queued = sorted((job for job in jobs if job["status"] == "queued"), key=lambda job: (PRIORITY[kind_of(job)], job["created"]))
    finished = sorted((job for job in jobs if job["status"] in FINISHED), key=lambda job: job["created"], reverse=True)
    return [summarize_job(job) for job in (*rendering, *queued, *finished)]


def summarize_job(job: dict) -> dict:
    is_video = kind_of(job) == VIDEO
    return {
        "job_id": job["video_id"],
        "kind": kind_of(job),
        "title": title_video(job["spec"]) if is_video else title_art(job["request"]),
        "status": job["status"],
        "progress": describe_job(job)["progress"] if is_video else None,
        "accepted": None if is_video else job["accepted"],
        "created": job["created"],
        "started": job.get("started"),
        "error": job.get("error"),
    }


def title_video(spec: dict) -> str:
    first_shot = spec["shots"][0]
    return first_shot.get("title") or first_shot["text"] or "Untitled video"


def title_art(request: dict) -> str:
    return f"{request['asset']}: {request['pose']}" if request["kind"] == "pose" else request["name"]


def retry_job(job_id: str) -> dict | None:
    """Queues a failed job again with all its attempts. None if it is not failed, for example because it was retried already."""
    with _job_changed:
        job = read_job(job_id)
        if job["status"] != "failed":
            return None
        # A video is tied to the catalog it was sent for; without this a changed catalog would fail it forever.
        catalog = {"catalog_version": load_catalog().version} if kind_of(job) == VIDEO else {}
        return requeue_job(job, attempts=0, error=None, **catalog)


def requeue_job(job: dict, **changes) -> dict:
    """Puts a job at the end of the line; its new `created` time keeps that place after a restart."""
    job = update_job(job["video_id"], status="queued", created=time.time(), **changes)
    enqueue(job["video_id"], kind_of(job))
    return job


def accept_art(job: dict) -> dict:
    """Adds the drawing to the catalog. Accepting twice changes nothing."""
    if not job["accepted"]:
        art.add_to_catalog(read_art_request(job), storage.job_folder(job["video_id"]))
        job = update_job(job["video_id"], accepted=True)
    return job


def read_art_request(job: dict) -> art.ArtRequest:
    return TypeAdapter(art.ArtRequest).validate_python(job["request"])


def kind_of(job: dict) -> str:
    """Jobs written before drawings existed carry no kind; they are videos."""
    return job.get("kind", VIDEO)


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

def enqueue(job_id: str, kind: str) -> None:
    _waiting_jobs.put((PRIORITY[kind], next(_arrival), job_id))


def take_next() -> str:
    return _waiting_jobs.get()[2]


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
            enqueue(job["video_id"], kind_of(job))


def release_running_job() -> None:
    """On a normal stop the job that is cut off waits again, and the attempt does not count."""
    with _job_changed:
        for job in read_all_jobs():
            if job["status"] == "rendering":
                update_job(job["video_id"], status="queued", attempts=job["attempts"] - 1)


def read_all_jobs() -> list[dict]:
    if not storage.jobs_folder().is_dir():
        return []
    jobs = (read_job(folder.name) for folder in storage.jobs_folder().iterdir())
    return [job for job in jobs if job]


def work_forever() -> None:
    while True:
        run_job(take_next())
        remove_expired_files()


def run_job(video_id: str) -> None:
    job = update_job(video_id, status="rendering", attempts=read_job(video_id)["attempts"] + 1, started=time.time(), error=None)
    try:
        with machine_lock():
            result = draw_requested_art(job) if kind_of(job) == ART else render_requested_video(job)
    except Exception as error:  # the worker is the only one; whatever a job raises, it must live to take the next one
        logger.exception("job %s failed", video_id)
        retry_or_fail(job, error)
        return
    finally:
        _progress.pop(video_id, None)

    update_job(video_id, status="ready", **result)


def retry_or_fail(job: dict, error: Exception) -> None:
    message = str(error) or type(error).__name__
    if isinstance(error, art.CannotSucceed) or job["attempts"] >= MOST_ATTEMPTS:
        update_job(job["video_id"], status="failed", error=message)
    else:
        requeue_job(job, error=message)


def render_requested_video(job: dict) -> dict:
    video_id, catalog = job["video_id"], load_catalog()
    if catalog.version != job["catalog_version"]:
        raise art.CannotSucceed("the catalog changed after this video was submitted; submit it again")
    return render_video(VideoSpec.model_validate(job["spec"]), catalog, storage.job_folder(video_id),
                        lambda progress: _progress.__setitem__(video_id, progress))


def draw_requested_art(job: dict) -> dict:
    return art.draw_art(read_art_request(job), load_catalog(), storage.job_folder(job["video_id"]))


@contextmanager
def machine_lock():
    """Held while rendering or drawing. Other heavy work on this machine can take turns through the same file: the CPU fits one."""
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
