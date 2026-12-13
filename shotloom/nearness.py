"""Writes the depth map a background needs before the service will list it: <name>.nearness.png beside <name>.png.

Usage: python -m shotloom.nearness data/catalog/<style>/backgrounds/*.png
Needs the `catalog` extra (torch, transformers); the first run downloads the depth model (about 100 MB).
Run as its own process, also by the service, so the model leaves the memory when it is done.
"""
import sys
from pathlib import Path

import cv2
import numpy as np
import torch
from PIL import Image
from transformers import pipeline

DEPTH_MODEL = "depth-anything/Depth-Anything-V2-Small-hf"
# Depth edges are softened so the foreground stretches smoothly instead of tearing when the camera moves.
DEPTH_BLUR_SIGMA = 6
NEARNESS_FULL_SCALE = 65535
CPU_THREADS = 4


def main() -> None:
    torch.set_num_threads(CPU_THREADS)
    estimator = pipeline("depth-estimation", model=DEPTH_MODEL, device="cpu")

    backgrounds = [Path(argument) for argument in sys.argv[1:] if not argument.endswith(".nearness.png")]
    for background_path in backgrounds:
        nearness = estimate_nearness(estimator, background_path)
        nearness_path = background_path.with_suffix(".nearness.png")
        cv2.imwrite(str(nearness_path), np.round(nearness * NEARNESS_FULL_SCALE).astype(np.uint16))
        print(nearness_path)


def estimate_nearness(estimator, background_path: Path) -> np.ndarray:
    """A float map the size of the picture: 1.0 = nearest to the camera, 0.0 = farthest."""
    picture = Image.open(background_path).convert("RGB")

    depth = np.asarray(estimator(picture)["depth"], dtype=np.float32)
    depth = cv2.resize(depth, picture.size, interpolation=cv2.INTER_CUBIC)
    depth = cv2.GaussianBlur(depth, (0, 0), DEPTH_BLUR_SIGMA)
    return (depth - depth.min()) / (depth.max() - depth.min())


if __name__ == "__main__":
    main()
