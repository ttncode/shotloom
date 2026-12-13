"""A tiny drawn-by-code catalog, so the tests need no real art."""
import io
import json
import math
import struct
import wave

import numpy as np
import pytest
from PIL import Image

MANIFEST = {
    "assets": {
        "hero": {"kind": "character", "description": "A red block.",
                 "poses": {"default": {"height": 800}, "lying": {"height": 300}}},
        "lamp": {"kind": "prop", "casts_shadow": False, "poses": {"default": {"height": 300}}},
    },
    "backgrounds": {"room": {"ground": 0.73, "light": [255, 232, 214], "description": "A grey room."},
                    "hall": {"wide": {"ground": 0.8, "description": "A grey hall, drawn wide only."}}},
}
API_KEY = "test-key"
POSE_SIZES = {("hero", "default"): (300, 600), ("hero", "lying"): (900, 300), ("lamp", "default"): (200, 200)}


@pytest.fixture(autouse=True)
def api_key(monkeypatch) -> None:
    monkeypatch.setenv("SHOTLOOM_API_KEY", API_KEY)


@pytest.fixture
def catalog(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("SHOTLOOM_DATA", str(tmp_path))
    folder = tmp_path / "catalog"
    (folder / "e_v1" / "backgrounds").mkdir(parents=True)
    (folder / "catalog.json").write_text(json.dumps(MANIFEST))

    for (asset, pose), size in POSE_SIZES.items():
        (folder / "e_v1" / "poses" / asset).mkdir(parents=True, exist_ok=True)
        Image.new("RGBA", size, (200, 40, 40, 255)).save(folder / "e_v1" / "poses" / asset / f"{pose}.png")

    for backdrop, (width, height) in {"room": (576, 1024), "hall.wide": (1024, 576)}.items():
        Image.new("RGB", (width, height), (120, 120, 130)).save(folder / "e_v1" / "backgrounds" / f"{backdrop}.png")
        nearness = np.linspace(0, 65535, height, dtype=np.uint16)[:, None].repeat(width, axis=1)
        Image.fromarray(nearness).save(folder / "e_v1" / "backgrounds" / f"{backdrop}.nearness.png")


def make_wav(seconds: float = 1.0, pitch: float = 220.0) -> bytes:
    """A quiet tone, 16-bit mono 48 kHz, like a narration clip."""
    rate = 48000
    samples = [round(6000 * math.sin(math.tau * pitch * position / rate)) for position in range(round(seconds * rate))]
    file = io.BytesIO()
    with wave.open(file, "wb") as clip:
        clip.setnchannels(1)
        clip.setsampwidth(2)
        clip.setframerate(rate)
        clip.writeframes(struct.pack(f"<{len(samples)}h", *samples))
    return file.getvalue()
