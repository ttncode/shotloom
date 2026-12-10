"""What a calling agent does, as a script: send each shot's narration, submit the video, wait, save the result.

Usage: python examples/submit_video.py film.json output_folder [sheet|final]
Needs SHOTLOOM_API_KEY, and SHOTLOOM_URL when the service is not on this machine.
film.json is a video spec in which every shot carries "audio_file" (path to its wav) instead of "audio_id".
"""
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

SERVICE = os.environ.get("SHOTLOOM_URL", "http://127.0.0.1:8300")
API_KEY = os.environ["SHOTLOOM_API_KEY"]
WAIT_SECONDS = 60


def main() -> None:
    film_path, output_folder, quality = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3] if len(sys.argv) > 3 else "sheet"
    spec = {**json.loads(film_path.read_text()), "quality": quality}

    for shot in spec["shots"]:
        shot["audio_id"] = send_audio(film_path.parent / shot.pop("audio_file"))
    video = wait_for_video(submit_video(spec))
    if video["status"] != "ready":
        sys.exit(f"failed: {video['error']}")

    output_folder.mkdir(parents=True, exist_ok=True)
    for url in filter(None, [video["video_url"], *video["sheet_urls"]]):
        save_result(url, output_folder, quality)
    print(json.dumps({key: video[key] for key in ("video_id", "seconds", "checks")}))


def send_audio(wav_path: Path) -> str:
    receipt = call("/audio", wav_path.read_bytes())
    for warning in receipt["warnings"]:
        print(f"{wav_path.name}: {warning}")
    return receipt["audio_id"]


def submit_video(spec: dict) -> str:
    try:
        return call("/videos", json.dumps(spec).encode(), "application/json")["video_id"]
    except urllib.error.HTTPError as refusal:
        sys.exit(json.dumps(json.loads(refusal.read()), indent=1, ensure_ascii=False))


def wait_for_video(video_id: str) -> dict:
    while True:
        video = call(f"/videos/{video_id}?wait={WAIT_SECONDS}")
        if video["status"] in ("ready", "failed"):
            return video
        print(f"{video['status']} {video['progress']:.0%}")


def save_result(url: str, output_folder: Path, quality: str) -> None:
    name = "video.mp4" if url.endswith("/file") else f"sheet_{quality}_{url.rsplit('/', 1)[1]}.jpg"
    request = urllib.request.Request(SERVICE + url, headers={"X-API-Key": API_KEY})
    with urllib.request.urlopen(request) as response:
        (output_folder / name).write_bytes(response.read())


def call(path: str, body: bytes | None = None, content_type: str = "application/octet-stream") -> dict:
    request = urllib.request.Request(SERVICE + path, data=body, headers={"Content-Type": content_type, "X-API-Key": API_KEY})
    with urllib.request.urlopen(request, timeout=WAIT_SECONDS + 30) as response:
        return json.loads(response.read())


if __name__ == "__main__":
    main()
