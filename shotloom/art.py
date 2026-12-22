"""Drawing: turns a description into a catalog picture with a local image model, and adds it to the catalog once accepted.

The model runs as a separate program on the CPU, about 13 minutes a picture and 24 with a reference, so it never draws
during a render. The caller looks at every drawing before it becomes usable: the model miscounts people and fingers.
"""
import json
import shutil
import subprocess
import sys
import threading
from importlib.util import find_spec
from pathlib import Path
from typing import Annotated, Literal

import cv2
import numpy as np
from PIL import Image
from pydantic import BaseModel, ConfigDict, Field

from shotloom import storage
from shotloom.catalog import TALL, WIDE, WHITE_LIGHT, Catalog, load_catalog

PROGRAM, MODEL, TEXT_MODEL, DECODER = "sd-cli", "flux-2-klein-4b-Q8_0.gguf", "Qwen3-4B-Q8_0.gguf", "flux2-vae.safetensors"
# Pixel sizes the model was tried at; larger ones take far longer on a CPU.
CANVASES = {TALL: (576, 1024), WIDE: (1024, 576), "square": (768, 768)}
LOOKS = {
    "e_v1": "Hand-drawn 2D cartoon, thick black outlines, flat colours, warm palette, no gradients, no 3D shading",
    "e_v2": "Smooth glossy 3D render with no drawn outlines, stylized 3D animated film look, saturated colours, "
            "lit by strong warm sunlight from the upper left",
}
ON_GREEN = "Isolated on a flat solid pure bright green chroma key background, no shadow on the background, no floor, no text"
SAME_AS_REFERENCE = "The same characters and things as in the reference images, with the same faces, hair and clothes"
EMPTY_SET = "Flat empty ground in the lower part. No people, no text"
# Where the floor of a drawn background is taken to lie; feet stand there.
GROUND = {TALL: 0.73, WIDE: 0.85}
REFERENCE_HEIGHT = 560
LONGEST_DRAWING_SECONDS = 2 * 3600

# How much greener than red and blue a pixel must be: below LOW it is kept, above HIGH it is removed.
GREEN_EXCESS_LOW, GREEN_EXCESS_HIGH = 20.0, 70.0
# Neighbouring background pixels differ by less than this per channel; a subject edge jumps by more.
BACKGROUND_SMOOTHNESS = 5
REDDER_THAN_BACKGROUND = 10
CUTOUT_MARGIN = 4
# People in a group stand apart, so every large piece belongs to the subject; smaller ones are leftovers of the background.
SMALLEST_PIECE = 0.05

Name = Annotated[str, Field(pattern=f"^{storage.SAFE_NAME.pattern}$")]
# The drawing program reads <...> in a prompt as the name of a file to load.
Description = Annotated[str, Field(min_length=1, max_length=800, pattern=r"^[^<>]*$")]

_catalog_change = threading.Lock()


class Reference(BaseModel):
    model_config = ConfigDict(extra="forbid")

    asset: str
    pose: str


class PoseArt(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["pose"]
    style: str
    asset: Name
    pose: Name
    description: Description
    shape: Literal["tall", "wide", "square"] = "tall"
    height: int = Field(ge=50, le=1200, description="Height on the vertical frame in pixels; a standing adult is about 940.")
    references: list[Reference] = Field(default_factory=list, max_length=3)
    asset_kind: Literal["character", "prop"] = "character"
    asset_description: str = Field(default="", max_length=200)
    seed: int = Field(default=42, ge=0, le=2**31 - 1)


class BackgroundArt(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["background"]
    style: str
    name: Name
    description: Description
    shape: Literal["tall", "wide"]
    light: tuple[Annotated[int, Field(ge=0, le=255)], Annotated[int, Field(ge=0, le=255)], Annotated[int, Field(ge=0, le=255)]] = WHITE_LIGHT
    seed: int = Field(default=42, ge=0, le=2**31 - 1)


ArtRequest = Annotated[PoseArt | BackgroundArt, Field(discriminator="kind")]


class NameTaken(Exception):
    """The catalog already has this picture; approved art is never replaced."""


class CannotSucceed(Exception):
    """The same request fails the same way every time, so running it again is a waste."""


def list_missing_parts(request: ArtRequest) -> list[str]:
    """What is not installed yet for this drawing; empty when Shotloom can draw it."""
    files = [name for name in (PROGRAM, MODEL, TEXT_MODEL, DECODER) if not (storage.drawing_folder() / name).is_file()]
    needs_depth_map = isinstance(request, BackgroundArt)
    return files + [package for package in ("torch", "transformers") if needs_depth_map and find_spec(package) is None]


def is_in_catalog(request: ArtRequest, catalog: Catalog) -> bool:
    if isinstance(request, PoseArt):
        return catalog.pose_path(request.style, request.asset, request.pose).is_file()
    return catalog.background_path(request.style, request.name, request.shape).is_file()


# ------------------------------------------------------------------ draw

def draw_art(request: ArtRequest, catalog: Catalog, folder: Path) -> dict:
    """Writes picture.png into the folder, plus picture.nearness.png for a background. Returns what looks wrong with it."""
    if isinstance(request, BackgroundArt):
        run_model(write_background_prompt(request), request.shape, request.seed, [], folder / "picture.png")
        write_nearness(folder / "picture.png")
        return {"warnings": []}

    references = [write_reference(catalog.pose_path(request.style, reference.asset, reference.pose), folder / f"reference_{number}.png")
                  for number, reference in enumerate(request.references)]
    run_model(write_pose_prompt(request), request.shape, request.seed, references, folder / "drawn.png")
    drawn = cv2.imread(str(folder / "drawn.png"))
    subject = find_subject(drawn)
    cv2.imwrite(str(folder / "picture.png"), cut_out(drawn, subject))
    return {"warnings": list_cut_edges(subject)}


def write_background_prompt(request: BackgroundArt) -> str:
    composition = "wide" if request.shape == WIDE else "vertical"
    return f"{request.description}. {EMPTY_SET}. {LOOKS[request.style]}, rich detailed set, {composition} composition"


def write_pose_prompt(request: PoseArt) -> str:
    sentences = [SAME_AS_REFERENCE] if request.references else []
    return ". ".join([*sentences, request.description, LOOKS[request.style], ON_GREEN])


def write_reference(cutout_path: Path, reference_path: Path) -> Path:
    """The approved cutout on white: the model takes no transparency, and a larger picture only slows it down."""
    cutout = Image.open(cutout_path).convert("RGBA")
    cutout.thumbnail((REFERENCE_HEIGHT, REFERENCE_HEIGHT), Image.LANCZOS)
    picture = Image.new("RGBA", cutout.size, WHITE_LIGHT + (255,))
    picture.alpha_composite(cutout)
    picture.convert("RGB").save(reference_path)
    return reference_path


def run_model(prompt: str, shape: str, seed: int, references: list[Path], picture_path: Path) -> None:
    width, height = CANVASES[shape]
    files = storage.drawing_folder()
    command = [
        str(files / PROGRAM), "--diffusion-model", str(files / MODEL), "--llm", str(files / TEXT_MODEL), "--vae", str(files / DECODER),
        # The three models do not fit in memory together, so they are mapped or read from disk.
        # "te=disk" would copy the text model instead, and stop unless 4.1 GB is free.
        "--params-backend", "vae=disk", "--mmap", "--vae-tiling",
        *(argument for reference in references for argument in ("-r", str(reference))),
        "-p", prompt, "--cfg-scale", "1.0", "--steps", "4", "-W", str(width), "-H", str(height), "-s", str(seed), "-o", str(picture_path)]
    run_program(command, picture_path.with_suffix(".log"))
    if not picture_path.is_file():
        raise RuntimeError("the drawing program wrote no picture")


def write_nearness(background_path: Path) -> None:
    run_program([sys.executable, "-m", "shotloom.nearness", str(background_path)], background_path.with_suffix(".nearness.log"))
    if not background_path.with_suffix(".nearness.png").is_file():
        raise RuntimeError("no depth map was written")


def run_program(command: list[str], log_path: Path) -> None:
    # setpriv ends the program when the service dies; a forgotten one would draw on beside the next.
    # Its own session keeps Ctrl-C in the service's terminal from failing the drawing.
    with open(log_path, "wb") as log:
        finished = subprocess.run(["setpriv", "--pdeathsig", "TERM", "nice", "-n", "19", *command],
                                  stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, timeout=LONGEST_DRAWING_SECONDS,
                                  start_new_session=True)
    if finished.returncode != 0:
        raise RuntimeError(f"{Path(command[0]).name} stopped with exit code {finished.returncode}; see {log_path.name} in the job folder")


# ------------------------------------------------------------------ cut out of the green

def find_subject(drawn: np.ndarray) -> np.ndarray:
    """Opacity of every pixel, 0..1: the drawing without its green background."""
    blue, green, red = cv2.split(drawn.astype(np.float32))
    green_excess = green - np.maximum(red, blue)
    opacity = 1.0 - np.clip((green_excess - GREEN_EXCESS_LOW) / (GREEN_EXCESS_HIGH - GREEN_EXCESS_LOW), 0.0, 1.0)
    # Wood and gold are redder than they are green; the lit background never is, so the fill cannot eat them.
    opacity[find_lit_background(drawn) & (green > red - REDDER_THAN_BACKGROUND)] = 0.0

    _, labels, measures, _ = cv2.connectedComponentsWithStats((opacity > 0.5).astype(np.uint8))
    areas = measures[1:, cv2.CC_STAT_AREA]
    if not len(areas):
        raise CannotSucceed("nothing stands out from the green background; change the description or the seed")
    large_pieces = 1 + np.flatnonzero(areas >= areas.max() * SMALLEST_PIECE)
    opacity[(labels != 0) & ~np.isin(labels, large_pieces)] = 0.0
    return opacity


def find_lit_background(drawn: np.ndarray) -> np.ndarray:
    """The background reached from the corners; the model lights parts of it yellow, which the green test keeps."""
    height, width = drawn.shape[:2]
    reached = np.zeros((height + 2, width + 2), np.uint8)
    step = (BACKGROUND_SMOOTHNESS,) * 3
    for corner in [(0, 0), (width - 1, 0), (0, height - 1), (width - 1, height - 1)]:
        cv2.floodFill(drawn.copy(), reached, corner, 0, step, step, 4 | (1 << 8) | cv2.FLOODFILL_MASK_ONLY)
    return reached[1:-1, 1:-1] == 1


def cut_out(drawn: np.ndarray, opacity: np.ndarray) -> np.ndarray:
    blue, green, red = cv2.split(drawn.astype(np.float32))
    # The background also tints the subject green; halfway between "no greener than red or blue" and their
    # average removes that tint and still leaves gold and yellow alone.
    green = np.minimum(green, (np.maximum(red, blue) + (red + blue) / 2) / 2)
    cutout = cv2.merge([blue, green, red, opacity * 255]).astype(np.uint8)

    rows, columns = np.nonzero(opacity > 0.5)
    top, left = max(rows.min() - CUTOUT_MARGIN, 0), max(columns.min() - CUTOUT_MARGIN, 0)
    return cutout[top:rows.max() + CUTOUT_MARGIN, left:columns.max() + CUTOUT_MARGIN]


def list_cut_edges(opacity: np.ndarray) -> list[str]:
    solid = opacity > 0.5
    edges = {"top": solid[0], "bottom": solid[-1], "left": solid[:, 0], "right": solid[:, -1]}
    return [f"the drawing touches the {edge} edge, so part of it may be cut off" for edge, pixels in edges.items() if pixels.any()]


# ------------------------------------------------------------------ add to the catalog

def add_to_catalog(request: ArtRequest, folder: Path) -> None:
    """Makes an accepted drawing usable by every later video."""
    with _catalog_change:
        catalog = load_catalog()
        if is_in_catalog(request, catalog):
            raise NameTaken

        # The manifest first and the picture last: a name counts as taken once its picture is there, so a crash can be retried.
        if isinstance(request, PoseArt):
            describe_pose(catalog.manifest, request)
            write_manifest(catalog)
            copy_picture(folder / "picture.png", catalog.pose_path(request.style, request.asset, request.pose))
        else:
            describe_background(catalog.manifest, request)
            write_manifest(catalog)
            copy_picture(folder / "picture.nearness.png", catalog.nearness_path(request.style, request.name, request.shape))
            copy_picture(folder / "picture.png", catalog.background_path(request.style, request.name, request.shape))


def describe_pose(manifest: dict, request: PoseArt) -> None:
    """Styles share one entry per pose, so what another style already says about it stays."""
    asset = manifest["assets"].setdefault(request.asset, {"kind": request.asset_kind, "description": request.asset_description, "poses": {}})
    asset["poses"].setdefault(request.pose, {"height": request.height, "description": request.description})


def describe_background(manifest: dict, request: BackgroundArt) -> None:
    entry = manifest["backgrounds"].setdefault(request.name, {})
    described = entry.setdefault("wide", {}) if request.shape == WIDE else entry
    if "ground" not in described:
        described.update(ground=GROUND[request.shape], light=list(request.light), description=request.description)


def copy_picture(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    # Copied beside and renamed, so a render never reads half a picture.
    unfinished = destination.with_suffix(".part")
    shutil.copyfile(source, unfinished)
    unfinished.replace(destination)


def write_manifest(catalog: Catalog) -> None:
    unfinished = catalog.folder / "catalog.json.part"
    unfinished.write_text(json.dumps(catalog.manifest, indent=2, ensure_ascii=False) + "\n")
    unfinished.replace(catalog.folder / "catalog.json")
