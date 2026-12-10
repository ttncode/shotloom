"""The HTTP face of the service: read a channel's catalog, send narration clips, submit a video, fetch the result."""
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse

from shotloom import audio, jobs, stage, storage
from shotloom.catalog import Catalog, UnknownChannel, load_catalog
from shotloom.spec import MOST_SHOTS, VideoSpec, describe_error, find_spec_errors

LARGEST_AUDIO_BYTES = 20 * 1024 * 1024
LONGEST_WAIT_SECONDS = 120


@asynccontextmanager
async def lifespan(app: FastAPI):
    jobs.start_worker()
    yield


app = FastAPI(title="Shotloom", lifespan=lifespan)


@app.get("/health")
def check_health() -> dict:
    return {"status": "ok"}


@app.get("/channels/{channel}/catalog")
def read_catalog(channel: str) -> dict:
    """Everything a caller may name in a spec for this channel."""
    catalog = find_catalog(channel)
    return {
        "channel": channel,
        "catalog_version": catalog.version,
        "spec_version": 1,
        "styles": {style: describe_style(catalog, style) for style in catalog.styles()},
        "layouts": {name: {"cast": len(layout.slots), "description": layout.description} for name, layout in stage.LAYOUTS.items()},
        "actions": {name: description for name, (description, _) in stage.ACTIONS.items()},
        "limits": {"most_shots": MOST_SHOTS, "most_title_lines": stage.MOST_TITLE_LINES,
                   "best_shot_seconds": [audio.SHORT_CLIP_SECONDS, audio.LONG_CLIP_SECONDS]},
    }


def describe_style(catalog: Catalog, style: str) -> dict:
    assets, backgrounds = catalog.manifest["assets"], catalog.manifest["backgrounds"]
    return {
        "assets": {asset: {"kind": assets[asset].get("kind", "prop"),
                           "description": assets[asset].get("description", ""),
                           "poses": {pose: assets[asset]["poses"][pose].get("description", "") for pose in poses}}
                   for asset, poses in catalog.assets(style).items()},
        "backgrounds": {name: backgrounds[name].get("description", "") for name in catalog.backgrounds(style)},
    }


@app.post("/audio")
async def send_audio(request: Request) -> dict:
    """Body: the bytes of one 16-bit PCM wav, the narration of one shot."""
    try:
        receipt = audio.store_audio(await read_body_up_to(request, LARGEST_AUDIO_BYTES))
    except audio.UnusableAudio as error:
        raise HTTPException(422, str(error)) from error
    return {"audio_id": receipt.audio_id, "seconds": receipt.seconds, "warnings": receipt.warnings}


async def read_body_up_to(request: Request, most_bytes: int) -> bytes:
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > most_bytes:
            raise HTTPException(413, f"larger than {most_bytes} bytes")
    return bytes(body)


@app.post("/videos", status_code=202)
def submit_video(spec: VideoSpec):
    catalog = find_catalog(spec.channel)
    errors = find_spec_errors(spec, catalog)
    if errors:
        return JSONResponse({"errors": jsonable_encoder(errors)}, status_code=422)
    return {"video_id": jobs.submit_video(spec, catalog)}


@app.exception_handler(RequestValidationError)
async def answer_malformed_request(request: Request, error: RequestValidationError) -> JSONResponse:
    """A malformed spec gets the same error shape as one that names things the catalog lacks."""
    return JSONResponse({"errors": jsonable_encoder([describe_malformed_field(problem) for problem in error.errors()])},
                        status_code=422)


def describe_malformed_field(problem: dict) -> dict:
    path = [part for part in problem["loc"] if part != "body"]
    in_shot = len(path) > 1 and path[0] == "shots" and isinstance(path[1], int)
    shot, field_path = (path[1], path[2:]) if in_shot else (None, path)
    return describe_error(shot, ".".join(map(str, field_path)), problem.get("input"), None, problem["msg"])


@app.get("/videos/{video_id}")
def read_video(video_id: str, wait: float = 0) -> dict:
    """With ?wait=N the answer is held up to N seconds, until the video is ready or failed."""
    return jobs.describe_job(find_job(video_id, min(max(wait, 0), LONGEST_WAIT_SECONDS)))


@app.get("/videos/{video_id}/file")
def download_video(video_id: str) -> FileResponse:
    find_job(video_id)
    return send_job_file(video_id, "video.mp4", "video/mp4")


@app.get("/videos/{video_id}/sheets/{number}")
def download_sheet(video_id: str, number: int) -> FileResponse:
    find_job(video_id)
    return send_job_file(video_id, f"sheet_{number}.jpg", "image/jpeg")


def send_job_file(video_id: str, name: str, media_type: str) -> FileResponse:
    path = storage.job_folder(video_id) / name
    if not path.is_file():
        raise HTTPException(404, f"no {name} for this video")
    return FileResponse(path, media_type=media_type)


def find_catalog(channel: str) -> Catalog:
    try:
        return load_catalog(channel)
    except UnknownChannel as error:
        raise HTTPException(404, f"unknown channel {channel!r}") from error


def find_job(video_id: str, wait_seconds: float = 0) -> dict:
    job = jobs.wait_for_job(video_id, wait_seconds) if storage.SAFE_NAME.fullmatch(video_id) else None
    if job is None:
        raise HTTPException(404, "unknown video")
    return job
