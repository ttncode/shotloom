"""Staging: turns the names in one shot (layout, cast, action) into exact positions, and says what cannot fit.

The caller of the service never sends coordinates. It picks a layout and fills its slots; this module owns the pixels.
"""
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from PIL import Image

from shotloom import audio, text
from shotloom.catalog import TALL, WIDE, Catalog

SAFE_SIDE = 60
# No title starts higher than this, however many lines it has.
TITLE_TOP = 60
# A cutout may leave the frame sideways by this much before it reads as a mistake.
EDGE_TOLERANCE = 20
MOST_TITLE_LINES = 3
POSE_SWAP_AT = 0.5
CAMERA_TRAVEL = 18
RISE_FROM_BELOW = 900


@dataclass(frozen=True)
class FrameShape:
    description: str
    width: int
    height: int
    backdrop: str        # which drawn shape of a background fills this frame
    ground_y: int        # feet stand on this line
    caption_y: int
    title_y: int         # centre of a one-line title
    title_size: int
    safe_top: int        # no cutout reaches higher
    figure_scale: float  # catalog heights are for the vertical frame
    slot_spread: float   # how much further apart than in the vertical frame a layout's slots stand


FRAMES = {
    # Captions and titles stay clear of the buttons a phone app draws over a full-screen short.
    "vertical": FrameShape("Phone shorts: YouTube Shorts, TikTok, Reels.", 1080, 1920, TALL,
                           ground_y=1400, caption_y=1500, title_y=430, title_size=150, safe_top=220, figure_scale=1.0, slot_spread=1.0),
    "wide": FrameShape("Normal YouTube, television, laptop.", 1920, 1080, WIDE,
                       ground_y=920, caption_y=1000, title_y=130, title_size=120, safe_top=60, figure_scale=0.85, slot_spread=1.6),
    "square": FrameShape("Instagram and Facebook feed.", 1080, 1080, TALL,
                         ground_y=900, caption_y=990, title_y=130, title_size=120, safe_top=60, figure_scale=0.85, slot_spread=1.0),
    "portrait": FrameShape("Instagram feed, taller than square.", 1080, 1350, TALL,
                           ground_y=1110, caption_y=1210, title_y=170, title_size=150, safe_top=60, figure_scale=1.0, slot_spread=1.0),
}


@dataclass(frozen=True)
class Slot:
    from_centre: int  # pixels right of the middle of the vertical frame
    scale: float


@dataclass(frozen=True)
class Layout:
    description: str
    background_zoom: float
    camera_zoom: float
    slots: tuple[Slot, ...]


LAYOUTS = {
    "empty": Layout("The place alone, no cast. Use it for a title or to open a new place.", 1.15, 0.08, ()),
    "wide": Layout("One figure at four fifths size, with more of the place around it.", 1.0, 0.08, (Slot(0, 0.8),)),
    "solo": Layout("One figure in the centre, medium shot.", 1.2, 0.08, (Slot(0, 1.0),)),
    "duo": Layout("Two side by side; the first cast member stands left.", 1.3, 0.08, (Slot(-230, 0.9), Slot(230, 0.9))),
    "closeup": Layout("One small prop shown large in the centre.", 1.5, 0.14, (Slot(0, 2.0),)),
}


@dataclass(frozen=True)
class Motion:
    shift_x: float = 0.0
    shift_y: float = 0.0
    tilt: float = 0.0


def swing(seconds: float, per_second: float) -> float:
    return math.sin(seconds * per_second * math.pi)


def rise(seconds: float, progress: float) -> Motion:
    still_below = 1 - min(progress / 0.15, 1.0) ** 2
    return Motion(shift_y=RISE_FROM_BELOW * still_below - 30 * abs(swing(seconds, 2.6)))


# name -> (what the caller reads in the catalog, motion at a moment of the shot)
ACTIONS: dict[str, tuple[str, Callable[[float, float], Motion]]] = {
    "still": ("Stands still.", lambda seconds, progress: Motion()),
    "sway": ("Leans gently side to side: thinking, content.", lambda seconds, progress: Motion(tilt=2.5 * swing(seconds, 0.75))),
    "bob": ("Slow breathing movement: sleeping, sitting.", lambda seconds, progress: Motion(shift_y=5 * swing(seconds, 0.5))),
    "hop": ("Small happy bounces.", lambda seconds, progress: Motion(shift_y=-14 * abs(swing(seconds, 1.0)))),
    "shiver": ("Fast trembling: cold, afraid.", lambda seconds, progress: Motion(shift_x=6 * swing(seconds, 12))),
    "ring": ("Fast rattling tilt: an alarm clock, a phone.", lambda seconds, progress: Motion(tilt=7 * swing(seconds, 12.7))),
    "flicker": ("Quick small tilt: a fire, a candle.", lambda seconds, progress: Motion(tilt=2.5 * swing(seconds, 3.5))),
    "rise": ("Shoots up from below the frame, then bounces: startled, waking.", rise),
}


@dataclass(frozen=True)
class CameraMove:
    zoom: float      # extra magnification reached at the last frame, e.g. 0.08 = 8 % push-in
    travel_x: float  # pixels the nearest point slides sideways over the whole shot


@dataclass(frozen=True)
class Pose:
    name: str
    art_path: Path
    height: int


@dataclass(frozen=True)
class Actor:
    pose: Pose
    then_pose: Pose | None
    action: str
    foot_x: int
    casts_shadow: bool
    may_leave_frame: bool

    def pose_at(self, progress: float) -> Pose:
        return self.then_pose if self.then_pose and progress >= POSE_SWAP_AT else self.pose


@dataclass(frozen=True)
class StagedShot:
    frame: FrameShape
    text: str
    title: str
    background_path: Path
    nearness_path: Path
    ground: float
    background_zoom: float
    light: tuple[int, int, int]
    move: CameraMove
    actors: tuple[Actor, ...]
    seconds: float

    @property
    def frame_count(self) -> int:
        return round(self.seconds * audio.FPS)


def stage_shot(shot, number: int, style: str, frame: FrameShape, catalog: Catalog) -> StagedShot:
    """Expects a shot whose names were already checked against the catalog."""
    layout = LAYOUTS[shot.layout]
    # Alternating the direction keeps two shots of the same place from looking like one long drift.
    travel = CAMERA_TRAVEL if number % 2 == 0 else -CAMERA_TRAVEL

    return StagedShot(
        frame=frame,
        text=shot.text,
        title=shot.title,
        background_path=catalog.background_path(style, shot.background, frame.backdrop),
        nearness_path=catalog.nearness_path(style, shot.background, frame.backdrop),
        ground=catalog.ground(shot.background, frame.backdrop),
        background_zoom=layout.background_zoom,
        light=catalog.light(shot.background, frame.backdrop),
        move=CameraMove(layout.camera_zoom, travel),
        actors=tuple(stage_actor(member, slot, style, frame, catalog) for member, slot in zip(shot.cast, layout.slots)),
        seconds=audio.shot_seconds(shot.audio_id),
    )


def stage_actor(member, slot: Slot, style: str, frame: FrameShape, catalog: Catalog) -> Actor:
    def scaled_pose(pose: str) -> Pose:
        height = round(catalog.pose_height(member.asset, pose) * slot.scale * frame.figure_scale)
        return Pose(f"{member.asset} {pose}", catalog.pose_path(style, member.asset, pose), height)

    return Actor(
        pose=scaled_pose(member.pose),
        then_pose=scaled_pose(member.then_pose) if member.then_pose else None,
        action=member.action,
        foot_x=frame.width // 2 + round(slot.from_centre * frame.slot_spread),
        casts_shadow=catalog.casts_shadow(member.asset),
        may_leave_frame=catalog.may_leave_frame(member.asset),
    )


def find_staging_problems(shot: StagedShot) -> list[tuple[str, str]]:
    """(field of the shot, what is wrong) for everything that would look broken on screen."""
    return find_cast_problems(shot) + find_title_problems(shot) + find_caption_problems(shot)


def find_cast_problems(shot: StagedShot) -> list[tuple[str, str]]:
    problems = []
    for position, actor in enumerate(shot.actors):
        for pose in filter(None, (actor.pose, actor.then_pose)):
            left, top, right = cutout_edges(pose, actor.foot_x, shot.frame)
            leaves_frame = left < -EDGE_TOLERANCE or right > shot.frame.width + EDGE_TOLERANCE
            if leaves_frame and not actor.may_leave_frame:
                problems.append((f"cast.{position}", f"{pose.name} is too wide for this slot; use a layout with a centre slot"))
            if top < shot.frame.safe_top:
                problems.append((f"cast.{position}", f"{pose.name} is too tall for this layout; use a wider layout"))
    return problems


def find_title_problems(shot: StagedShot) -> list[tuple[str, str]]:
    if not shot.title:
        return []
    if shot.title.count("\n") >= MOST_TITLE_LINES:
        return [("title", f"at most {MOST_TITLE_LINES} lines")]

    width, height = text.measure_title(shot.title, shot.frame.title_size)
    title_bottom = title_centre_y(shot) + height / 2
    highest_cutout = min((cutout_edges(pose, actor.foot_x, shot.frame)[1]
                          for actor in shot.actors for pose in filter(None, (actor.pose, actor.then_pose))), default=shot.frame.ground_y)

    problems = []
    if width > shot.frame.width - 2 * SAFE_SIDE:
        problems.append(("title", "too wide for the frame; shorten it or break it into lines"))
    if title_bottom > highest_cutout:
        problems.append(("title", "covers the cast; drop the title, shorten it, or use a layout with a smaller figure"))
    return problems


def title_centre_y(shot: StagedShot) -> float:
    """The frame's title line, or lower when a tall title would otherwise run off the top."""
    _, height = text.measure_title(shot.title, shot.frame.title_size)
    return max(shot.frame.title_y, TITLE_TOP + height / 2)


def find_caption_problems(shot: StagedShot) -> list[tuple[str, str]]:
    too_wide = [caption for caption in text.split_captions(shot.text) if text.measure_caption(caption) > shot.frame.width - 2 * SAFE_SIDE]
    return [("text", f"caption {caption!r} is too wide for the frame; use shorter words") for caption in too_wide]


def cutout_edges(pose: Pose, foot_x: int, frame: FrameShape) -> tuple[float, float, float]:
    """Left, top and right of a cutout standing on the ground line."""
    with Image.open(pose.art_path) as art:
        width = art.width * pose.height / art.height
    return foot_x - width / 2, frame.ground_y - pose.height, foot_x + width / 2
