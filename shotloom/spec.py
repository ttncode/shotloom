"""The video spec a caller submits, and the check of that spec against the catalog."""
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from shotloom import art, audio, stage, storage
from shotloom.catalog import TALL, WIDE, Catalog

MOST_SHOTS = 60


class CastMember(BaseModel):
    model_config = ConfigDict(extra="forbid")

    asset: str
    pose: str = "default"
    # Kept as plain strings so a wrong name is answered with our own error, which lists what is allowed;
    # the enum is only published in the OpenAPI schema.
    action: str = Field(default="still", json_schema_extra={"enum": list(stage.ACTIONS)})
    then_pose: str | None = None


class ShotSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(default="", max_length=400)
    audio_id: str
    background: str
    layout: str = Field(json_schema_extra={"enum": list(stage.LAYOUTS)})
    cast: list[CastMember] = Field(default_factory=list)
    title: str = Field(default="", max_length=60)


class VideoSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    spec_version: Literal[1]
    style: str
    quality: Literal["sheet", "final"]
    frame: str = Field(default="vertical", json_schema_extra={"enum": list(stage.FRAMES)})
    captions: bool = True
    shots: list[ShotSpec] = Field(min_length=1, max_length=MOST_SHOTS)


def find_spec_errors(spec: VideoSpec, catalog: Catalog) -> list[dict]:
    """Every reason the spec cannot be rendered, each with the values that would have been accepted."""
    if spec.style not in catalog.styles():
        return [describe_error(None, "style", spec.style, catalog.styles())]
    if spec.frame not in stage.FRAMES:
        return [describe_error(None, "frame", spec.frame, list(stage.FRAMES), "unknown frame")]

    frame, errors = stage.FRAMES[spec.frame], []
    for number, shot in enumerate(shots_as_drawn(spec)):
        if spec.captions and not shot.text.strip():
            errors.append(describe_error(number, "text", shot.text, None, "captions need the spoken words; or set captions to false"))
        name_errors = find_name_errors(shot, number, spec.style, frame, catalog)
        errors += name_errors or find_staging_errors(shot, number, spec.style, frame, catalog)
    return errors + find_mixed_audio_errors(spec)


def shots_as_drawn(spec: VideoSpec) -> list[ShotSpec]:
    """The shots with their text blanked when the video has no captions, so nothing downstream draws or measures it."""
    if spec.captions:
        return spec.shots
    return [shot.model_copy(update={"text": ""}) for shot in spec.shots]


def find_name_errors(shot: ShotSpec, number: int, style: str, frame: stage.FrameShape, catalog: Catalog) -> list[dict]:
    errors = []
    if not audio_exists(shot.audio_id):
        errors.append(describe_error(number, "audio_id", shot.audio_id, None, "unknown audio; send the wav to POST /audio first"))
    errors += find_background_errors(shot, number, style, frame, catalog)
    if shot.layout not in stage.LAYOUTS:
        return errors + [describe_error(number, "layout", shot.layout, list(stage.LAYOUTS))]

    slot_count = len(stage.LAYOUTS[shot.layout].slots)
    if len(shot.cast) != slot_count:
        errors.append(describe_error(number, "cast", len(shot.cast), [slot_count], f"layout {shot.layout} takes exactly {slot_count} cast"))
    for position, member in enumerate(shot.cast):
        errors += find_cast_member_errors(member, f"cast.{position}", number, catalog.assets(style))
    return errors


def find_background_errors(shot: ShotSpec, number: int, style: str, frame: stage.FrameShape, catalog: Catalog) -> list[dict]:
    allowed = catalog.backgrounds(style, frame.backdrop)
    if shot.background in allowed:
        return []

    other_backdrop = TALL if frame.backdrop == WIDE else WIDE
    if shot.background in catalog.backgrounds(style, other_backdrop):
        return [describe_error(number, "background", shot.background, allowed, f"this background has no {frame.backdrop} picture, which this frame needs")]
    return [describe_error(number, "background", shot.background, allowed)]


def find_cast_member_errors(member: CastMember, field: str, number: int, assets: dict[str, list[str]]) -> list[dict]:
    if member.asset not in assets:
        return [describe_error(number, f"{field}.asset", member.asset, list(assets))]

    errors = []
    poses = assets[member.asset]
    if member.pose not in poses:
        errors.append(describe_error(number, f"{field}.pose", member.pose, poses))
    if member.then_pose is not None and member.then_pose not in poses:
        errors.append(describe_error(number, f"{field}.then_pose", member.then_pose, poses))
    if member.action not in stage.ACTIONS:
        errors.append(describe_error(number, f"{field}.action", member.action, list(stage.ACTIONS)))
    return errors


def find_staging_errors(shot: ShotSpec, number: int, style: str, frame: stage.FrameShape, catalog: Catalog) -> list[dict]:
    staged = stage.stage_shot(shot, number, style, frame, catalog)
    return [describe_error(number, field, read_field(shot, field), None, problem)
            for field, problem in stage.find_staging_problems(staged)]


def read_field(shot: ShotSpec, field: str):
    """The value at a dotted field such as `cast.1`."""
    name, _, position = field.partition(".")
    value = getattr(shot, name)
    return value[int(position)] if position else value


def find_art_errors(request: art.ArtRequest, catalog: Catalog) -> list[dict]:
    """Every reason a drawing cannot be asked for."""
    if request.style not in catalog.styles():
        return [describe_error(None, "style", request.style, catalog.styles())]
    if art.is_in_catalog(request, catalog):
        field, name = ("pose", request.pose) if isinstance(request, art.PoseArt) else ("name", request.name)
        return [describe_error(None, field, name, None, "already in the catalog; use it, or choose another name")]
    if isinstance(request, art.BackgroundArt):
        return []

    drawn = catalog.assets(request.style)
    return [describe_error(None, f"references.{position}", reference.model_dump(), drawn.get(reference.asset, list(drawn)))
            for position, reference in enumerate(request.references) if reference.pose not in drawn.get(reference.asset, [])]


def find_mixed_audio_errors(spec: VideoSpec) -> list[dict]:
    known = [(number, shot.audio_id) for number, shot in enumerate(spec.shots) if audio_exists(shot.audio_id)]
    if not known:
        return []

    first_format = audio.wav_format(known[0][1])
    return [describe_error(number, "audio_id", audio_id, None, "channels and sample rate differ from the first shot's audio")
            for number, audio_id in known if audio.wav_format(audio_id) != first_format]


def audio_exists(audio_id: str) -> bool:
    return bool(storage.SAFE_NAME.fullmatch(audio_id)) and storage.audio_path(audio_id).is_file()


def describe_error(shot: int | None, field: str, value, allowed: list | None, message: str = "not in the catalog") -> dict:
    return {"shot": shot, "field": field, "value": value, "allowed": allowed, "message": message}
