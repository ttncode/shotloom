"""The HTTP face of the service: read the catalog, send narration clips, submit a video, fetch the result."""
import os
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

from fastapi import Depends, FastAPI, HTTPException, Request, Security
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.security import APIKeyHeader
from pydantic import BaseModel

from shotloom import audio, jobs, storage
from shotloom.catalog import TALL, WIDE, Catalog, load_catalog
from shotloom.spec import VideoSpec, describe_error, find_spec_errors

LARGEST_AUDIO_BYTES = 20 * 1024 * 1024
LONGEST_WAIT_SECONDS = 120
PACKAGE_FOLDER = Path(__file__).parent
WAV_BODY = {"requestBody": {"required": True, "content": {"audio/wav": {"schema": {"type": "string", "format": "binary"}}}}}


class AudioAnswer(BaseModel):
    audio_id: str
    seconds: float
    warnings: list[str]


class VideoAccepted(BaseModel):
    video_id: str


class SpecError(BaseModel):
    shot: int | None
    field: str
    value: Any
    allowed: list | None
    message: str


class SpecRefused(BaseModel):
    errors: list[SpecError]


class VideoAnswer(BaseModel):
    video_id: str
    status: Literal["queued", "rendering", "ready", "failed"]
    progress: float
    seconds: float | None
    video_url: str | None
    sheet_urls: list[str]
    checks: dict[str, float]
    error: str | None


API_KEY_VARIABLE = "SHOTLOOM_API_KEY"
OPEN_PATHS = ("/health",)
api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)


def require_api_key(request: Request, given_key: str | None = Security(api_key_header)) -> None:
    if request.url.path in OPEN_PATHS:
        return
    # compare_digest takes the same time however much of the key matches, so the key cannot be guessed letter by letter.
    if not given_key or not secrets.compare_digest(given_key.encode(), os.environ[API_KEY_VARIABLE].encode()):
        raise HTTPException(401, "missing or wrong X-API-Key header")


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Refusing to start is safer than serving openly: the service may be behind a public tunnel.
    if not os.environ.get(API_KEY_VARIABLE):
        raise RuntimeError(f"set {API_KEY_VARIABLE} before starting Shotloom")
    jobs.start_worker()
    yield


app = FastAPI(title="Shotloom", lifespan=lifespan, dependencies=[Depends(require_api_key)])


@app.get("/health")
def check_health() -> dict:
    return {"status": "ok"}


@app.get("/llms.txt", include_in_schema=False)
def read_agent_index() -> FileResponse:
    """The llms.txt convention: a short index that tells an agent where the guide, the schema and the catalog are."""
    return FileResponse(PACKAGE_FOLDER / "llms.txt", media_type="text/markdown; charset=utf-8")


@app.get("/guide.md", include_in_schema=False)
def read_agent_guide() -> FileResponse:
    return FileResponse(PACKAGE_FOLDER / "guide.md", media_type="text/markdown; charset=utf-8")


@app.get("/catalog")
def read_catalog() -> dict:
    """The art a spec may name right now. Layouts, actions and limits never change at runtime; they are in /guide.md."""
    catalog = load_catalog()
    return {
        "catalog_version": catalog.version,
        "styles": {style: describe_style(catalog, style) for style in catalog.styles()},
    }


def describe_style(catalog: Catalog, style: str) -> dict:
    assets = catalog.manifest["assets"]
    return {
        "assets": {asset: {"kind": assets[asset].get("kind", "prop"),
                           "description": assets[asset].get("description", ""),
                           "poses": {pose: assets[asset]["poses"][pose].get("description", "") for pose in poses}}
                   for asset, poses in catalog.assets(style).items()},
        "backgrounds": describe_backgrounds(catalog, style, TALL),
        "wide_backgrounds": describe_backgrounds(catalog, style, WIDE),
    }


def describe_backgrounds(catalog: Catalog, style: str, backdrop: str) -> dict[str, str]:
    return {name: catalog.backdrop_entry(name, backdrop).get("description", "") for name in catalog.backgrounds(style, backdrop)}


@app.post("/audio", response_model=AudioAnswer, openapi_extra=WAV_BODY)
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


@app.post("/videos", status_code=202, response_model=VideoAccepted, responses={422: {"model": SpecRefused}})
def submit_video(spec: VideoSpec):
    catalog = load_catalog()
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


@app.get("/videos/{video_id}", response_model=VideoAnswer)
def read_video(video_id: str, wait: float = 0) -> dict:
    """With ?wait=N the answer is held up to N seconds, until the video is ready or failed."""
    return jobs.describe_job(find_job(video_id, min(max(wait, 0), LONGEST_WAIT_SECONDS)))


@app.get("/videos/{video_id}/file", response_class=FileResponse, responses={200: {"content": {"video/mp4": {}}}})
def download_video(video_id: str) -> FileResponse:
    find_job(video_id)
    return send_job_file(video_id, "video.mp4", "video/mp4")


@app.get("/videos/{video_id}/sheets/{number}", response_class=FileResponse, responses={200: {"content": {"image/jpeg": {}}}})
def download_sheet(video_id: str, number: int) -> FileResponse:
    find_job(video_id)
    return send_job_file(video_id, f"sheet_{number}.jpg", "image/jpeg")


def send_job_file(video_id: str, name: str, media_type: str) -> FileResponse:
    path = storage.job_folder(video_id) / name
    if not path.is_file():
        raise HTTPException(404, f"no {name} for this video")
    return FileResponse(path, media_type=media_type)


def find_job(video_id: str, wait_seconds: float = 0) -> dict:
    job = jobs.wait_for_job(video_id, wait_seconds) if storage.SAFE_NAME.fullmatch(video_id) else None
    if job is None:
        raise HTTPException(404, "unknown video")
    return job
