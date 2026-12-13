"""Where every file of the service lives. The only module that builds paths, so storage can move later."""
import os
import re
from pathlib import Path


# Names arrive from the network and become folder names, so nothing but these characters is accepted.
SAFE_NAME = re.compile(r"[a-z0-9_]{1,64}")


def catalog_folder() -> Path:
    return data_folder() / "catalog"


def audio_folder() -> Path:
    return data_folder() / "audio"


def audio_path(audio_id: str) -> Path:
    return audio_folder() / f"{require_safe_name(audio_id)}.wav"


def jobs_folder() -> Path:
    return data_folder() / "jobs"


def job_folder(video_id: str) -> Path:
    return jobs_folder() / require_safe_name(video_id)


def machine_lock_path() -> Path:
    return data_folder() / "machine.lock"


def drawing_folder() -> Path:
    """The image model and its program; large, so it may live outside the data folder."""
    return Path(os.environ.get("SHOTLOOM_DRAWING") or data_folder() / "drawing").resolve()


def require_safe_name(name: str) -> str:
    if not SAFE_NAME.fullmatch(name):
        raise ValueError(f"unsafe name: {name!r}")
    return name


def data_folder() -> Path:
    return Path(os.environ.get("SHOTLOOM_DATA", "data")).resolve()
