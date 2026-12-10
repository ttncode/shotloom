"""A channel's catalog: the characters, props and backgrounds a video of that channel may use.

On disk, under the data folder:
    catalog/<channel>/catalog.json
    catalog/<channel>/<style>/poses/<asset>/<pose>.png            transparent cutout
    catalog/<channel>/<style>/backgrounds/<name>.png              9:16 picture
    catalog/<channel>/<style>/backgrounds/<name>.nearness.png     depth map from tools/estimate_nearness.py

catalog.json names what exists and how to stage it; a name is usable in a style only when its files are there.
"""
import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

from shotloom import storage

# The looks the renderer knows; the value is how a cutout's shadow is drawn in that look.
STYLES = {"e_v1": "oval", "e_v2": "silhouette"}
WHITE_LIGHT = (255, 255, 255)


class UnknownChannel(Exception):
    pass


@dataclass(frozen=True)
class Catalog:
    channel: str
    folder: Path
    manifest: dict
    version: str

    def styles(self) -> list[str]:
        return [style for style in STYLES if (self.folder / style).is_dir()]

    def assets(self, style: str) -> dict[str, list[str]]:
        """Asset name -> the poses drawn for this style."""
        drawn = {}
        for asset, entry in self.manifest["assets"].items():
            poses = [pose for pose in entry["poses"] if self.pose_path(style, asset, pose).is_file()]
            if poses:
                drawn[asset] = poses
        return drawn

    def backgrounds(self, style: str) -> list[str]:
        return [name for name in self.manifest["backgrounds"]
                if self.background_path(style, name).is_file() and self.nearness_path(style, name).is_file()]

    def pose_path(self, style: str, asset: str, pose: str) -> Path:
        return self.folder / style / "poses" / asset / f"{pose}.png"

    def pose_height(self, asset: str, pose: str) -> int:
        """Height in pixels of the cutout on a 1080x1920 frame, before the layout scales it."""
        return self.manifest["assets"][asset]["poses"][pose]["height"]

    def casts_shadow(self, asset: str) -> bool:
        return self.manifest["assets"][asset].get("casts_shadow", True)

    def may_leave_frame(self, asset: str) -> bool:
        """Set dressing such as a bed may run off the side of the frame; a character may not."""
        return self.manifest["assets"][asset].get("may_leave_frame", False)

    def background_path(self, style: str, name: str) -> Path:
        return self.folder / style / "backgrounds" / f"{name}.png"

    def nearness_path(self, style: str, name: str) -> Path:
        return self.folder / style / "backgrounds" / f"{name}.nearness.png"

    def ground(self, background: str) -> float:
        """How far down the background picture the ground line lies, 0 = top, 1 = bottom."""
        return self.manifest["backgrounds"][background]["ground"]

    def light(self, background: str) -> tuple[int, int, int]:
        return tuple(self.manifest["backgrounds"][background].get("light", WHITE_LIGHT))


def load_catalog(channel: str) -> Catalog:
    try:
        folder = storage.channel_folder(channel)
        manifest_text = (folder / "catalog.json").read_text()
    except (ValueError, FileNotFoundError) as error:
        raise UnknownChannel(channel) from error

    return Catalog(channel, folder, json.loads(manifest_text), fingerprint_catalog(folder, manifest_text))


def fingerprint_catalog(folder: Path, manifest_text: str) -> str:
    """Changes whenever the manifest or any picture changes, so a video id never points at stale art."""
    digest = hashlib.sha256(manifest_text.encode())
    for picture in sorted(folder.rglob("*.png")):
        status = picture.stat()
        digest.update(f"{picture.relative_to(folder)}:{status.st_size}:{status.st_mtime_ns}".encode())
    return digest.hexdigest()[:12]
