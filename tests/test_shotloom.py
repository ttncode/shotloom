import json
import subprocess

from fastapi.testclient import TestClient

from shotloom import audio, jobs, stage, storage, text
from shotloom.api import app
from shotloom.catalog import load_catalog
from shotloom.render import render_frame
from shotloom.spec import VideoSpec, find_spec_errors, shots_as_drawn
from tests.conftest import API_KEY, make_wav


def make_spec(audio_id: str, **shot_changes) -> dict:
    shot = {"text": "Sáu giờ sáng. Chuông báo thức reo.", "audio_id": audio_id, "background": "room",
            "layout": "solo", "cast": [{"asset": "hero"}], **shot_changes}
    return {"spec_version": 1, "style": "e_v1", "quality": "sheet", "shots": [shot]}


def test_captions_never_cross_a_sentence_end_or_leave_a_lone_word():
    captions = text.split_captions("Sáu giờ sáng. Chuông báo thức của bạn reo, rồi im.")

    assert captions == ["Sáu giờ sáng.", "Chuông báo thức", "của bạn reo,", "rồi im."]
    assert text.split_captions("một hai ba bốn") == ["một hai", "ba bốn"]


def test_unknown_names_come_back_with_what_is_allowed(catalog):
    audio_id = audio.store_audio(make_wav()).audio_id
    spec = VideoSpec.model_validate(make_spec(audio_id, background="moon", cast=[{"asset": "hero", "pose": "flying"}]))

    errors = {error["field"]: error for error in find_spec_errors(spec, load_catalog())}

    assert errors["background"]["allowed"] == ["room"]
    assert errors["cast.0.pose"]["allowed"] == ["default", "lying"]
    assert errors["cast.0.pose"]["shot"] == 0


def test_captions_can_be_switched_off_and_then_text_is_optional(catalog):
    audio_id = audio.store_audio(make_wav()).audio_id
    without_text = make_spec(audio_id, text="")

    refused = find_spec_errors(VideoSpec.model_validate(without_text), load_catalog())
    silent = VideoSpec.model_validate({**without_text, "captions": False})
    spoken = VideoSpec.model_validate(make_spec(audio_id))

    assert [error["field"] for error in refused] == ["text"]
    assert find_spec_errors(silent, load_catalog()) == []
    assert frame_without_caption_differs(spoken, {"captions": False})


def frame_without_caption_differs(spec: VideoSpec, change: dict) -> bool:
    def first_frame(spec: VideoSpec):
        shot = stage.stage_shot(shots_as_drawn(spec)[0], 0, spec.style, load_catalog())
        return render_frame(shot, spec.style, 0)

    captioned, plain = first_frame(spec), first_frame(spec.model_copy(update=change))
    below_ground = (0, stage.GROUND_Y + 20, stage.WIDTH, stage.HEIGHT)
    return captioned.crop(below_ground).tobytes() != plain.crop(below_ground).tobytes()


def test_a_cutout_that_leaves_the_frame_is_refused(catalog):
    audio_id = audio.store_audio(make_wav()).audio_id
    two_lying = [{"asset": "hero", "pose": "lying"}, {"asset": "lamp"}]
    spec = VideoSpec.model_validate(make_spec(audio_id, layout="duo", cast=two_lying))

    errors = find_spec_errors(spec, load_catalog())

    assert [error["field"] for error in errors] == ["cast.0"]
    assert "too wide" in errors[0]["message"]


def test_audio_warnings_flag_a_shot_that_flashes_by(catalog):
    assert "shorter than" in audio.store_audio(make_wav(seconds=0.5)).warnings[0]
    assert audio.store_audio(make_wav(seconds=2.0)).warnings == []


def test_restart_requeues_an_interrupted_job_once_then_fails_it(catalog):
    for video_id, attempts in (("first", 1), ("second", 2)):
        jobs.write_job({"video_id": video_id, "status": "rendering", "attempts": attempts, "created": 1.0})

    jobs.requeue_unfinished_jobs()

    assert jobs.read_job("first")["status"] == "queued"
    assert jobs.take_next() == "first"
    assert jobs.read_job("second") == {"video_id": "second", "status": "failed", "attempts": 2, "created": 1.0,
                                       "error": "interrupted twice"}


def test_every_path_but_health_needs_the_api_key():
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        assert client.get("/catalog").status_code == 401
        assert client.get("/guide.md", headers={"X-API-Key": "wrong"}).status_code == 401
        assert client.get("/catalog", headers={"X-API-Key": API_KEY}).status_code == 200


def test_agent_guide_names_every_layout_and_action_the_code_has():
    with TestClient(app, headers={"X-API-Key": API_KEY}) as client:
        index, guide = client.get("/llms.txt").text, client.get("/guide.md").text
        schema = client.get("/openapi.json").json()["components"]["schemas"]

    assert "/guide.md" in index and "/catalog" in index
    for name in [*stage.LAYOUTS, *stage.ACTIONS]:
        assert f"| `{name}` |" in guide, name
    assert schema["ShotSpec"]["properties"]["layout"]["enum"] == list(stage.LAYOUTS)
    assert schema["CastMember"]["properties"]["action"]["enum"] == list(stage.ACTIONS)
    assert set(schema["SpecError"]["properties"]) == {"shot", "field", "value", "allowed", "message"}


def test_sheet_then_final_through_the_api(catalog):
    with TestClient(app, headers={"X-API-Key": API_KEY}) as client:
        audio_id = client.post("/audio", content=make_wav()).json()["audio_id"]
        assert "hero" in client.get("/catalog").json()["styles"]["e_v1"]["assets"]

        refused = client.post("/videos", json=make_spec(audio_id, layout="sideways"))
        assert refused.status_code == 422
        assert refused.json()["errors"][0]["allowed"] == ["empty", "wide", "solo", "duo", "closeup"]

        sheet_spec = make_spec(audio_id, title="2015", cast=[{"asset": "hero", "action": "hop", "then_pose": "lying"}])
        sheet_spec["shots"][0]["layout"] = "wide"
        sheet = submit_and_wait(client, sheet_spec)
        assert sheet["status"] == "ready", sheet["error"]
        assert sheet["video_url"] is None
        assert client.get(sheet["sheet_urls"][0]).headers["content-type"] == "image/jpeg"
        assert client.post("/videos", json=sheet_spec).json()["video_id"] == sheet["video_id"]

        film = submit_and_wait(client, {**sheet_spec, "quality": "final"})
        assert film["status"] == "ready", film["error"]
        assert abs(film["checks"]["lufs"] - audio.TARGET_LUFS) < 1.5
        assert film["checks"]["true_peak_dbtp"] <= -1.5

    stream = probe_video(storage.job_folder(film["video_id"]) / "video.mp4")
    assert (stream["width"], stream["height"], stream["color_space"]) == (1080, 1920, "bt709")
    assert abs(float(stream["duration"]) - film["seconds"]) < 0.1


def submit_and_wait(client: TestClient, spec: dict) -> dict:
    accepted = client.post("/videos", json=spec)
    assert accepted.status_code == 202, accepted.text
    return client.get(f"/videos/{accepted.json()['video_id']}", params={"wait": 120}).json()


def probe_video(path) -> dict:
    report = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_streams", "-of", "json", str(path)],
                            check=True, capture_output=True, text=True).stdout
    return json.loads(report)["streams"][0]
