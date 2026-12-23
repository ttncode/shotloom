"""The HTTP face of the service: read the catalog, send narration clips, submit a video, fetch the result."""
import os
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

from fastapi import Depends, FastAPI, HTTPException, Request, Security
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.security import APIKeyHeader
from pydantic import BaseModel

from shotloom import art, audio, jobs, stage, storage
from shotloom.catalog import TALL, WIDE, Catalog, load_catalog
from shotloom.spec import MOST_SHOTS, VideoSpec, describe_error, find_art_errors, find_spec_errors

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


class JobSummary(BaseModel):
    job_id: str
    kind: Literal["video", "art"]
    title: str
    status: Literal["queued", "rendering", "ready", "failed"]
    progress: float | None
    accepted: bool | None
    created: float
    started: float | None
    error: str | None


class ArtAccepted(BaseModel):
    art_id: str


class ArtAnswer(BaseModel):
    art_id: str
    status: Literal["queued", "rendering", "ready", "failed"]
    accepted: bool
    picture_url: str | None
    warnings: list[str]
    error: str | None


API_KEY_VARIABLE = "SHOTLOOM_API_KEY"
# The pages hold no data: they ask for the key and then read everything through the protected paths.
OPEN_PATHS = ("/", "/health", "/studio")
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
    jobs.release_running_job()


app = FastAPI(title="Shotloom", lifespan=lifespan, dependencies=[Depends(require_api_key)], docs_url=None)


@app.get("/", include_in_schema=False)
def open_home() -> FileResponse:
    """The start page for people: links to the studio, and shows the catalog and the background jobs."""
    return FileResponse(PACKAGE_FOLDER / "home.html", media_type="text/html; charset=utf-8")


@app.get("/health")
def check_health() -> dict:
    return {"status": "ok"}


# The theme menu of the studio also decides here; Swagger UI has a dark mode but no setting that turns it on.
DOCS_THEME = """<script>
const theme = localStorage.getItem("shotloom-theme") || "light dark", dark = matchMedia("(prefers-color-scheme: dark)");
const showTheme = () => document.documentElement.classList.toggle("dark-mode", theme === "dark" || theme === "light dark" && dark.matches);
dark.addEventListener("change", showTheme);
showTheme();
</script>"""


def open_docs(request: Request) -> HTMLResponse:
    """FastAPI's own Swagger UI page, in Shotloom's colours."""
    page = get_swagger_ui_html(openapi_url="openapi.json", title="Shotloom API").body.decode()
    style = (PACKAGE_FOLDER / "docs.css").read_text(encoding="utf-8")
    return HTMLResponse(page.replace("</head>", f"<style>{style}</style>{DOCS_THEME}</head>"))


# add_route, as FastAPI does for its own docs page: a browser cannot send the key, so app.get would lock the page.
app.add_route("/docs", open_docs, include_in_schema=False)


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


@app.get("/catalog/pictures/{style}/poses/{asset}/{pose}", response_class=FileResponse, responses={200: {"content": {"image/png": {}}}})
def show_pose(style: str, asset: str, pose: str) -> FileResponse:
    catalog = load_catalog()
    if style not in catalog.styles() or pose not in catalog.assets(style).get(asset, []):
        raise HTTPException(404, "not in the catalog")
    return FileResponse(catalog.pose_path(style, asset, pose), media_type="image/png")


@app.get("/catalog/pictures/{style}/backgrounds/{shape}/{name}", response_class=FileResponse, responses={200: {"content": {"image/png": {}}}})
def show_background(style: str, shape: Literal["tall", "wide"], name: str) -> FileResponse:
    catalog = load_catalog()
    if style not in catalog.styles() or name not in catalog.backgrounds(style, shape):
        raise HTTPException(404, "not in the catalog")
    return FileResponse(catalog.background_path(style, name, shape), media_type="image/png")


@app.get("/studio", include_in_schema=False)
def open_studio() -> FileResponse:
    """The page on which a person picks options and copies them as a prompt or a request."""
    return FileResponse(PACKAGE_FOLDER / "studio.html", media_type="text/html; charset=utf-8")


@app.get("/studio/options", include_in_schema=False)
def read_studio_options() -> dict:
    """The choices that are fixed in the code, so the page never keeps its own copy of them."""
    return {
        "most_shots": MOST_SHOTS,
        "frames": {name: {"description": frame.description, "width": frame.width, "height": frame.height, "backdrop": frame.backdrop}
                   for name, frame in stage.FRAMES.items()},
        "layouts": {name: {"description": layout.description, "cast": len(layout.slots)} for name, layout in stage.LAYOUTS.items()},
        "actions": {name: description for name, (description, _) in stage.ACTIONS.items()},
    }


@app.post("/studio/check", include_in_schema=False)
def check_draft(spec: VideoSpec) -> dict:
    """What POST /videos would refuse once the voice is recorded; until then a silent clip stands in for every sentence."""
    silence = audio.store_audio(audio.make_silent_clip()).audio_id
    shots = [shot.model_copy(update={"audio_id": silence}) for shot in spec.shots]
    return {"errors": jsonable_encoder(find_spec_errors(spec.model_copy(update={"shots": shots}), load_catalog()))}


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


@app.get("/jobs", response_model=list[JobSummary])
def list_jobs() -> list[dict]:
    """Every video and drawing still on disk: the one being made, then the waiting ones in their order, then the newest finished."""
    return jobs.list_jobs()


@app.post("/jobs/{job_id}/retry", status_code=202, response_model=JobSummary)
def retry_job(job_id: str) -> dict:
    """Puts a failed video or drawing back at the end of the line."""
    if not storage.SAFE_NAME.fullmatch(job_id) or jobs.read_job(job_id) is None:
        raise HTTPException(404, "unknown job")
    job = jobs.retry_job(job_id)
    if job is None:
        raise HTTPException(409, "only a failed job can be retried")
    return jobs.summarize_job(job)


@app.post("/art", status_code=202, response_model=ArtAccepted, responses={422: {"model": SpecRefused}})
def request_art(request: art.ArtRequest):
    """Asks for one new picture. It takes many minutes, and is usable only after it was accepted."""
    missing = art.list_missing_parts(request)
    if missing:
        raise HTTPException(503, f"drawing is not set up on this machine; missing: {', '.join(missing)}")
    errors = find_art_errors(request, load_catalog())
    if errors:
        return JSONResponse({"errors": jsonable_encoder(errors)}, status_code=422)
    return {"art_id": jobs.submit_art(request)}


@app.get("/art/{art_id}", response_model=ArtAnswer)
def read_art(art_id: str, wait: float = 0) -> dict:
    """With ?wait=N the answer is held up to N seconds, until the drawing is ready or failed."""
    return jobs.describe_art(find_job(art_id, limit_wait(wait), jobs.ART))


@app.get("/art/{art_id}/picture", response_class=FileResponse, responses={200: {"content": {"image/png": {}}}})
def download_art(art_id: str) -> FileResponse:
    find_job(art_id, kind=jobs.ART)
    return send_job_file(art_id, "picture.png", "image/png")


@app.post("/art/{art_id}/accept", response_model=ArtAnswer)
def accept_art(art_id: str) -> dict:
    """Adds a drawing that was looked at to the catalog."""
    job = find_job(art_id, kind=jobs.ART)
    if job["status"] != "ready":
        raise HTTPException(409, f"this drawing is {job['status']}, not ready")
    try:
        return jobs.describe_art(jobs.accept_art(job))
    except art.NameTaken as error:
        raise HTTPException(409, "another drawing with this name is already in the catalog") from error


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
    return jobs.describe_job(find_job(video_id, limit_wait(wait)))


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


def limit_wait(seconds: float) -> float:
    return min(max(seconds, 0), LONGEST_WAIT_SECONDS)


def find_job(job_id: str, wait_seconds: float = 0, kind: str = jobs.VIDEO) -> dict:
    job = jobs.wait_for_job(job_id, wait_seconds) if storage.SAFE_NAME.fullmatch(job_id) else None
    if job is None or jobs.kind_of(job) != kind:
        raise HTTPException(404, f"unknown {kind}")
    return job
