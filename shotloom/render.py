"""Renders a checked spec: frames with a moving camera, cutouts, title and captions, then the mp4 or the review sheets.

The result depends only on the spec, the audio clips and the catalog, so the same request always gives the same film.
"""
import subprocess
from functools import lru_cache
from pathlib import Path
from typing import Callable

import cv2
import numpy as np
from PIL import Image, ImageChops, ImageDraw, ImageFilter

from shotloom import audio, text
from shotloom.catalog import STYLES, WHITE_LIGHT, Catalog
from shotloom.spec import VideoSpec, shots_as_drawn
from shotloom.stage import ACTIONS, FRAMES, Actor, CameraMove, FrameShape, StagedShot, stage_shot, title_centre_y

# Hides the frame edges that the parallax shift would otherwise pull into view.
SAFETY_ZOOM = 1.03
FOCUS_NEARNESS = 0.5
# Cutouts stand in front of most of the set, so they slide with the near layer.
CUTOUT_NEARNESS = 0.85
NEARNESS_FULL_SCALE = 65535
# The sun stands upper left, so a silhouette shadow lies flat on the ground and leans to the right.
SHADOW_FLATTENING, SHADOW_LEAN, SHADOW_COLOUR = 0.22, 1.1, (14, 10, 30, 105)
# A review sheet shows every shot twice: early, and after a mid-shot pose swap.
SHEET_MOMENTS = (0.3, 0.8)
SHEET_COLUMNS, SHEET_ROWS, SHEET_SHRINK = 3, 2, 3
CRF, AUDIO_BITRATE = "17", "160k"


def render_video(spec: VideoSpec, catalog: Catalog, folder: Path, report_progress: Callable[[float], None]) -> dict:
    """Writes sheet_N.jpg into the folder, plus video.mp4 for final quality. Returns what was written and measured."""
    shots = [stage_shot(shot, number, spec.style, FRAMES[spec.frame], catalog) for number, shot in enumerate(shots_as_drawn(spec))]
    seconds = round(sum(shot.seconds for shot in shots), 3)

    if spec.quality == "sheet":
        sheet_frames = [render_frame(shot, spec.style, number) for shot in shots for number in sheet_frame_numbers(shot)]
        return {"seconds": seconds, "sheets": write_sheets(sheet_frames, folder), "checks": {}}

    sheet_frames = render_film(spec, shots, folder, report_progress)
    return {"seconds": seconds, "sheets": write_sheets(sheet_frames, folder),
            "checks": audio.measure_loudness(folder / "video.mp4")}


def render_film(spec: VideoSpec, shots: list[StagedShot], folder: Path, report_progress: Callable[[float], None]) -> list[Image.Image]:
    audio.join_narration([shot.audio_id for shot in spec.shots], folder / "narration.wav")
    audio.master_narration(folder / "narration.wav", folder / "mastered.wav")

    unfinished_film = folder / "video.mp4.part"
    encoder = open_encoder(folder / "mastered.wav", unfinished_film, FRAMES[spec.frame])
    frame_total, frames_done, sheet_frames = sum(shot.frame_count for shot in shots), 0, []
    for shot in shots:
        for number in range(shot.frame_count):
            frame = render_frame(shot, spec.style, number)
            encoder.stdin.write(frame.tobytes())
            if number in sheet_frame_numbers(shot):
                sheet_frames.append(frame)
            frames_done += 1
            report_progress(frames_done / frame_total)

    encoder.stdin.close()
    if encoder.wait() != 0:
        raise RuntimeError("ffmpeg could not encode the film")
    # Renamed only when complete, so a file called video.mp4 is always a whole film.
    unfinished_film.rename(folder / "video.mp4")
    return sheet_frames


def sheet_frame_numbers(shot: StagedShot) -> list[int]:
    return [int(moment * (shot.frame_count - 1)) for moment in SHEET_MOMENTS]


def render_frame(shot: StagedShot, style: str, number: int) -> Image.Image:
    progress = number / max(shot.frame_count - 1, 1)
    camera_progress = ease(progress)
    seconds = number / audio.FPS

    background, nearness = crop_background(shot.background_path, shot.nearness_path, shot.background_zoom, shot.ground, shot.frame)
    plate = move_camera(background, nearness, shot.move, camera_progress)
    picture = Image.fromarray(cv2.cvtColor(plate, cv2.COLOR_BGR2RGB)).convert("RGBA")

    for actor in shot.actors:
        place_actor(picture, actor, shot, STYLES[style], progress)
    if shot.title:
        text.draw_title(picture, shot.title, shot.frame.title_size, (shot.frame.width / 2, title_centre_y(shot)))
    if shot.text:
        captions = text.time_captions(shot.text, shot.seconds - audio.PAUSE_AFTER_SHOT)
        text.draw_caption(picture, text.caption_at(captions, seconds), (shot.frame.width / 2, shot.frame.caption_y))
    return picture.convert("RGB")


def ease(progress: float) -> float:
    return progress * progress * (3 - 2 * progress)


# ------------------------------------------------------------------ background and camera

@lru_cache(maxsize=4)
def crop_background(background_path: Path, nearness_path: Path, zoom: float, ground: float,
                    frame: FrameShape) -> tuple[np.ndarray, np.ndarray]:
    """The part of the background a layout uses, in the shape of the frame, placed so the picture's ground line meets the feet."""
    picture = cv2.imread(str(background_path))
    nearness = cv2.imread(str(nearness_path), cv2.IMREAD_UNCHANGED).astype(np.float32) / NEARNESS_FULL_SCALE
    height, width = picture.shape[:2]

    crop_width = min(width, height * frame.width / frame.height) / zoom
    crop_height = min(height, width * frame.height / frame.width) / zoom
    left = round((width - crop_width) / 2)
    top = round(min(max(ground * height - frame.ground_y / frame.height * crop_height, 0), height - crop_height))
    box = (slice(top, top + round(crop_height)), slice(left, left + round(crop_width)))
    return (cv2.resize(picture[box], (frame.width, frame.height), interpolation=cv2.INTER_LANCZOS4),
            cv2.resize(nearness[box], (frame.width, frame.height), interpolation=cv2.INTER_CUBIC))


def move_camera(background: np.ndarray, nearness: np.ndarray, move: CameraMove, camera_progress: float) -> np.ndarray:
    """2.5D push-in: near things slide more than far things."""
    height, width = background.shape[:2]
    columns, rows = pixel_grid(width, height)
    magnification = SAFETY_ZOOM + move.zoom * camera_progress
    source_x = (columns - width / 2) / magnification + width / 2
    source_y = (rows - height / 2) / magnification + height / 2

    # The camera starts half the travel to one side and ends half to the other.
    source_x += move.travel_x * (camera_progress - 0.5) * (nearness - FOCUS_NEARNESS)
    return cv2.remap(background, source_x, source_y, cv2.INTER_LANCZOS4, borderMode=cv2.BORDER_REFLECT)


@lru_cache(maxsize=1)
def pixel_grid(width: int, height: int) -> tuple[np.ndarray, np.ndarray]:
    return tuple(np.meshgrid(np.arange(width, dtype=np.float32), np.arange(height, dtype=np.float32)))


# ------------------------------------------------------------------ cutouts

def place_actor(picture: Image.Image, actor: Actor, shot: StagedShot, shadow_kind: str, progress: float) -> None:
    camera_progress = ease(progress)
    pose = actor.pose_at(progress)
    motion = ACTIONS[actor.action][1](progress * shot.seconds, progress)
    magnification = (SAFETY_ZOOM + shot.move.zoom * camera_progress) / SAFETY_ZOOM
    foot_x, foot_y = through_camera(actor.foot_x + motion.shift_x, shot.frame.ground_y + motion.shift_y, shot.frame, shot.move, camera_progress)

    art = load_art(pose.art_path, pose.height, shot.light)
    art = art.resize((round(art.width * magnification), round(art.height * magnification)), Image.LANCZOS)
    if motion.tilt:
        art = art.rotate(motion.tilt, resample=Image.BICUBIC, expand=True)

    visible = visible_box(art, foot_x, foot_y, shot.frame)
    if visible[0] >= visible[2] or visible[1] >= visible[3]:
        return
    if actor.casts_shadow:
        CAST_SHADOW[shadow_kind](picture, art, foot_x, foot_y)
    picture.alpha_composite(art, (max(round(foot_x - art.width / 2), 0), max(round(foot_y - art.height), 0)), visible)


def through_camera(x: float, y: float, frame: FrameShape, move: CameraMove, camera_progress: float) -> tuple[float, float]:
    """Where a point of the staged scene lands on screen for this camera position (inverse of move_camera)."""
    magnification = (SAFETY_ZOOM + move.zoom * camera_progress) / SAFETY_ZOOM
    slide = (camera_progress - 0.5) * (CUTOUT_NEARNESS - FOCUS_NEARNESS)
    return (frame.width / 2 + (x - frame.width / 2 - move.travel_x * slide) * magnification,
            frame.height / 2 + (y - frame.height / 2) * magnification)


@lru_cache(maxsize=32)
def load_art(art_path: Path, height: int, light: tuple[int, int, int]) -> Image.Image:
    """A cutout at its staged size, tinted by the light of the scene so it belongs to the set."""
    art = Image.open(art_path).convert("RGBA")
    art = art.resize((round(art.width * height / art.height), height), Image.LANCZOS)
    if light == WHITE_LIGHT:
        return art
    return ImageChops.multiply(art, Image.new("RGBA", art.size, light + (255,)))


def visible_box(art: Image.Image, foot_x: float, foot_y: float, frame: FrameShape) -> tuple[int, int, int, int]:
    """The part of the art that falls inside the picture; alpha_composite cannot paste at negative positions."""
    left, top = round(foot_x - art.width / 2), round(foot_y - art.height)
    return (max(-left, 0), max(-top, 0), min(art.width, frame.width - left), min(art.height, frame.height - top))


def cast_oval_shadow(picture: Image.Image, art: Image.Image, foot_x: float, foot_y: float) -> None:
    shadow = Image.new("RGBA", picture.size, (0, 0, 0, 0))
    half_width = art.width * 0.38
    ImageDraw.Draw(shadow).ellipse([foot_x - half_width, foot_y - half_width * 0.13, foot_x + half_width, foot_y + half_width * 0.13],
                                   fill=SHADOW_COLOUR)
    picture.alpha_composite(shadow)


def cast_silhouette_shadow(picture: Image.Image, art: Image.Image, foot_x: float, foot_y: float) -> None:
    shadow = Image.new("RGBA", picture.size, (0, 0, 0, 0))
    flat_height = max(round(art.height * SHADOW_FLATTENING), 1)
    lean = round(flat_height * SHADOW_LEAN)

    silhouette = art.getchannel("A").resize((art.width, flat_height), Image.BILINEAR)
    leaning = silhouette.transform((art.width + lean, flat_height), Image.AFFINE, (1, SHADOW_LEAN, -lean, 0, 1, 0))
    darkness = leaning.point(lambda opacity: opacity * SHADOW_COLOUR[3] // 255)
    shadow.paste(SHADOW_COLOUR[:3] + (255,), (round(foot_x - art.width / 2), round(foot_y - flat_height)), darkness)
    picture.alpha_composite(shadow.filter(ImageFilter.GaussianBlur(6)))


CAST_SHADOW = {"oval": cast_oval_shadow, "silhouette": cast_silhouette_shadow}


# ------------------------------------------------------------------ output

def write_sheets(frames: list[Image.Image], folder: Path) -> int:
    """Lays the frames out as contact sheets, sheet_0.jpg onward, and returns how many sheets there are."""
    per_sheet = SHEET_COLUMNS * SHEET_ROWS
    frame_width, frame_height = (side // SHEET_SHRINK for side in frames[0].size)
    sheet_starts = range(0, len(frames), per_sheet)

    for sheet_number, start in enumerate(sheet_starts):
        sheet = Image.new("RGB", (SHEET_COLUMNS * frame_width, SHEET_ROWS * frame_height))
        for position, frame in enumerate(frames[start:start + per_sheet]):
            corner = (position % SHEET_COLUMNS * frame_width, position // SHEET_COLUMNS * frame_height)
            sheet.paste(frame.resize((frame_width, frame_height), Image.LANCZOS), corner)
        sheet.save(folder / f"sheet_{sheet_number}.jpg", quality=88)
    return len(sheet_starts)


def open_encoder(narration_path: Path, film_path: Path, frame: FrameShape) -> subprocess.Popen:
    return subprocess.Popen(
        ["ffmpeg", "-y", "-loglevel", "error",
         "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{frame.width}x{frame.height}", "-r", str(audio.FPS), "-i", "-",
         "-i", str(narration_path),
         # Converted and tagged as BT.709; untagged HD video is shown with shifted colours by some phones.
         "-vf", "scale=out_color_matrix=bt709:out_range=tv",
         "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709",
         "-c:v", "libx264", "-profile:v", "high", "-crf", CRF, "-preset", "medium", "-pix_fmt", "yuv420p",
         "-c:a", "aac", "-b:a", AUDIO_BITRATE, "-movflags", "+faststart", "-shortest", "-f", "mp4", str(film_path)],
        # Its own session keeps Ctrl-C in the service's terminal from failing the film.
        stdin=subprocess.PIPE, start_new_session=True)
