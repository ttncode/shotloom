import io
import json
import queue
import shutil
import subprocess

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from shotloom import art, audio, jobs, stage, storage, text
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
        shot = stage.stage_shot(shots_as_drawn(spec)[0], 0, spec.style, stage.FRAMES[spec.frame], load_catalog())
        return render_frame(shot, spec.style, 0)

    captioned, plain = first_frame(spec), first_frame(spec.model_copy(update=change))
    frame = stage.FRAMES[spec.frame]
    below_ground = (0, frame.ground_y + 20, frame.width, frame.height)
    return captioned.crop(below_ground).tobytes() != plain.crop(below_ground).tobytes()


def test_a_cutout_that_leaves_the_frame_is_refused(catalog):
    audio_id = audio.store_audio(make_wav()).audio_id
    two_lying = [{"asset": "hero", "pose": "lying"}, {"asset": "lamp"}]
    spec = VideoSpec.model_validate(make_spec(audio_id, layout="duo", cast=two_lying))

    errors = find_spec_errors(spec, load_catalog())

    assert [error["field"] for error in errors] == ["cast.0"]
    assert "too wide" in errors[0]["message"]


@pytest.mark.parametrize(("frame", "background"), [("wide", "hall"), ("square", "room"), ("portrait", "room")])
def test_every_frame_renders_at_its_own_size(catalog, frame, background):
    audio_id = audio.store_audio(make_wav()).audio_id
    spec = VideoSpec.model_validate({**make_spec(audio_id, background=background), "frame": frame})

    assert find_spec_errors(spec, load_catalog()) == []
    shot = stage.stage_shot(spec.shots[0], 0, spec.style, stage.FRAMES[frame], load_catalog())
    assert render_frame(shot, spec.style, 0).size == {"wide": (1920, 1080), "square": (1080, 1080), "portrait": (1080, 1350)}[frame]


def test_a_background_is_refused_in_a_frame_it_was_not_drawn_for(catalog):
    audio_id = audio.store_audio(make_wav()).audio_id
    tall_in_wide = VideoSpec.model_validate({**make_spec(audio_id, background="room"), "frame": "wide"})
    wide_in_vertical = VideoSpec.model_validate(make_spec(audio_id, background="hall"))

    [wide_error], [tall_error] = find_spec_errors(tall_in_wide, load_catalog()), find_spec_errors(wide_in_vertical, load_catalog())

    assert (wide_error["allowed"], tall_error["allowed"]) == (["hall"], ["room"])
    assert "no wide picture" in wide_error["message"] and "no tall picture" in tall_error["message"]


def test_a_three_line_title_stays_inside_every_frame(catalog):
    audio_id = audio.store_audio(make_wav()).audio_id
    for name, frame in stage.FRAMES.items():
        background = "hall" if name == "wide" else "room"
        spec = VideoSpec.model_validate(make_spec(audio_id, background=background, layout="empty", cast=[], title="One\nTwo\nThree"))
        shot = stage.stage_shot(spec.shots[0], 0, spec.style, frame, load_catalog())
        _, height = text.measure_title(shot.title, frame.title_size)
        assert stage.title_centre_y(shot) - height / 2 >= stage.TITLE_TOP, name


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


def write_drawing_job(job_id: str, **details) -> None:
    jobs.write_job({"video_id": job_id, "kind": "art", "status": "queued", "attempts": 0, "created": 1.0, "accepted": False,
                    "request": make_pose(), **details})


@pytest.fixture
def empty_queue(monkeypatch) -> None:
    monkeypatch.setattr(jobs, "_waiting_jobs", queue.PriorityQueue())


def test_a_failed_job_runs_once_more_unless_it_can_never_succeed(empty_queue, monkeypatch):
    def fail_with(error: Exception) -> dict:
        def draw(*_):
            raise error
        monkeypatch.setattr(art, "draw_art", draw)
        jobs.run_job("drawing")
        return jobs.read_job("drawing")

    monkeypatch.setattr(jobs, "load_catalog", lambda: None)
    write_drawing_job("drawing")
    first = fail_with(RuntimeError("out of memory"))
    assert (first["status"], first["error"], jobs.take_next()) == ("queued", "out of memory", "drawing")
    assert fail_with(RuntimeError("out of memory"))["status"] == "failed"

    write_drawing_job("drawing")
    assert fail_with(art.CannotSucceed("nothing stands out"))["status"] == "failed"
    assert jobs._waiting_jobs.empty()


def test_a_normal_stop_does_not_count_as_an_attempt():
    write_drawing_job("drawing", status="rendering", attempts=2)

    jobs.release_running_job()

    assert (jobs.read_job("drawing")["status"], jobs.read_job("drawing")["attempts"]) == ("queued", 1)


def test_a_failed_job_can_be_retried_by_hand(catalog, monkeypatch):
    with TestClient(app, headers={"X-API-Key": API_KEY}) as client:
        enqueued = []
        monkeypatch.setattr(jobs, "enqueue", lambda job_id, kind: enqueued.append(job_id))
        write_drawing_job("drawing", status="failed", attempts=2, error="interrupted twice")
        jobs.write_job({"video_id": "film", "status": "failed", "attempts": 1, "created": 1.0, "catalog_version": "old", "spec": make_spec("clip")})

        retried = client.post("/jobs/drawing/retry")
        assert (retried.status_code, retried.json()["status"], retried.json()["error"]) == (202, "queued", None)
        assert client.post("/jobs/drawing/retry").status_code == 409
        assert client.post("/jobs/nothing/retry").status_code == 404
        assert client.post("/jobs/film/retry").status_code == 202

    assert enqueued == ["drawing", "film"]
    assert jobs.read_job("drawing")["attempts"] == 0
    assert jobs.read_job("film")["catalog_version"] == load_catalog().version


def test_every_path_but_health_needs_the_api_key():
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        assert client.get("/catalog").status_code == 401
        assert client.get("/guide.md", headers={"X-API-Key": "wrong"}).status_code == 401
        assert client.get("/catalog", headers={"X-API-Key": API_KEY}).status_code == 200


def test_the_studio_page_is_open_but_what_it_shows_needs_the_key(catalog):
    with TestClient(app) as client:
        assert "Shotloom Studio" in client.get("/studio").text
        for path in ("/studio/options", "/catalog/pictures/e_v1/poses/hero/default"):
            assert client.get(path).status_code == 401


def test_the_start_page_is_open_but_the_job_list_needs_the_key():
    with TestClient(app) as client:
        page = client.get("/").text
        assert all(link in page for link in ('href="#catalog"', 'href="#jobs"', 'href="/studio"'))
        assert client.get("/jobs").status_code == 401


def test_jobs_are_listed_in_the_order_they_run_then_newest_finished():
    drawing = {"kind": "art", "attempts": 0, "accepted": False, "request": make_pose()}
    film = {"attempts": 0, "spec": make_spec("clip")}
    with TestClient(app, headers={"X-API-Key": API_KEY}) as client:
        assert client.get("/jobs").json() == []

        # Written after the start, so the worker never takes them.
        for job_id, status, created, details in (("old", "ready", 1, drawing), ("new", "failed", 2, film), ("waiting_drawing", "queued", 3, drawing),
                                                 ("waiting_film", "queued", 4, film), ("running", "rendering", 5, drawing)):
            jobs.write_job({"video_id": job_id, "status": status, "created": created, **details})
        listed = client.get("/jobs").json()

    assert [job["job_id"] for job in listed] == ["running", "waiting_film", "waiting_drawing", "new", "old"]
    assert (listed[0]["title"], listed[0]["progress"], listed[0]["accepted"]) == ("guest: waving", None, False)
    assert (listed[1]["kind"], listed[1]["title"], listed[1]["progress"]) == ("video", "Sáu giờ sáng. Chuông báo thức reo.", 0)


def test_the_docs_page_opens_in_the_style_of_the_studio():
    with TestClient(app) as client:
        page = client.get("/docs").text
        assert "openapi.json" in page and "--accent" in page and "shotloom-theme" in page


def test_the_studio_reads_choices_and_pictures(catalog):
    with TestClient(app, headers={"X-API-Key": API_KEY}) as client:
        options = client.get("/studio/options").json()
        assert (list(options["frames"]), list(options["actions"])) == (list(stage.FRAMES), list(stage.ACTIONS))
        assert options["layouts"]["duo"]["cast"] == 2

        pictures = "/catalog/pictures/e_v1"
        assert client.get(f"{pictures}/poses/hero/default").headers["content-type"] == "image/png"
        assert client.get(f"{pictures}/backgrounds/wide/hall").status_code == 200
        for missing in ("poses/hero/flying", "poses/..%2F..%2Fcatalog/default", "backgrounds/wide/room", "backgrounds/tall/hall"):
            assert client.get(f"{pictures}/{missing}").status_code == 404, missing


def test_a_draft_is_checked_before_its_voice_is_recorded(catalog):
    with TestClient(app, headers={"X-API-Key": API_KEY}) as client:
        assert client.post("/studio/check", json=make_spec("AUDIO_ID_1")).json() == {"errors": []}

        [too_wide] = client.post("/studio/check", json=make_spec("AUDIO_ID_1", cast=[{"asset": "hero", "pose": "lying"}], layout="closeup")).json()["errors"]
        assert (too_wide["shot"], too_wide["field"]) == (0, "cast.0")


def test_agent_guide_names_every_layout_and_action_the_code_has():
    with TestClient(app, headers={"X-API-Key": API_KEY}) as client:
        index, guide = client.get("/llms.txt").text, client.get("/guide.md").text
        schema = client.get("/openapi.json").json()["components"]["schemas"]

    assert "/guide.md" in index and "/catalog" in index
    for name in [*stage.LAYOUTS, *stage.ACTIONS, *stage.FRAMES]:
        assert f"| `{name}` |" in guide, name
    assert schema["VideoSpec"]["properties"]["frame"]["enum"] == list(stage.FRAMES)
    assert schema["ShotSpec"]["properties"]["layout"]["enum"] == list(stage.LAYOUTS)
    assert schema["CastMember"]["properties"]["action"]["enum"] == list(stage.ACTIONS)
    assert set(schema["SpecError"]["properties"]) == {"shot", "field", "value", "allowed", "message"}


def test_sheet_then_final_through_the_api(catalog):
    with TestClient(app, headers={"X-API-Key": API_KEY}) as client:
        audio_id = client.post("/audio", content=make_wav()).json()["audio_id"]
        art = client.get("/catalog").json()["styles"]["e_v1"]
        assert "hero" in art["assets"]
        assert (list(art["backgrounds"]), list(art["wide_backgrounds"])) == (["room"], ["hall"])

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

        wide_film = submit_and_wait(client, {**make_spec(audio_id, background="hall"), "quality": "final", "frame": "wide"})
        assert wide_film["status"] == "ready", wide_film["error"]

    stream = probe_video(storage.job_folder(film["video_id"]) / "video.mp4")
    assert (stream["width"], stream["height"], stream["color_space"]) == (1080, 1920, "bt709")
    wide_stream = probe_video(storage.job_folder(wide_film["video_id"]) / "video.mp4")
    assert (wide_stream["width"], wide_stream["height"]) == (1920, 1080)
    assert abs(float(stream["duration"]) - film["seconds"]) < 0.1


def make_pose(**changes) -> dict:
    return {"kind": "pose", "style": "e_v1", "asset": "guest", "pose": "waving", "description": "Two guests wave.", "height": 800, **changes}


def test_a_drawing_becomes_usable_once_it_is_accepted(catalog, drawing):
    with TestClient(app, headers={"X-API-Key": API_KEY}) as client:
        art_id = client.post("/art", json=make_pose(references=[{"asset": "hero", "pose": "default"}])).json()["art_id"]
        drawn = client.get(f"/art/{art_id}", params={"wait": 60}).json()
        assert (drawn["status"], drawn["accepted"], drawn["warnings"]) == ("ready", False, []), drawn["error"]
        assert "guest" not in client.get("/catalog").json()["styles"]["e_v1"]["assets"]
        assert client.get(f"/videos/{art_id}").status_code == 404

        picture = Image.open(io.BytesIO(client.get(drawn["picture_url"]).content))
        assert picture.size == (327, 707) and picture.getpixel((4, 4))[3] == 255 and picture.getpixel((160, 300))[3] == 0

        assert client.post(f"/art/{art_id}/accept").json()["accepted"]
        assert client.post(f"/art/{art_id}/accept").status_code == 200
        assert client.post("/art", json=make_pose(seed=7)).json()["errors"][0]["field"] == "pose"

        hall = {"kind": "background", "style": "e_v1", "name": "room", "shape": "wide", "description": "The same room."}
        hall_id = client.post("/art", json=hall).json()["art_id"]
        assert client.get(f"/art/{hall_id}", params={"wait": 60}).json()["status"] == "ready"
        assert client.post(f"/art/{hall_id}/accept").json()["accepted"]
        assert client.get("/catalog").json()["styles"]["e_v1"]["backgrounds"] == {"room": "A grey room."}

        audio_id = client.post("/audio", content=make_wav()).json()["audio_id"]
        spec = make_spec(audio_id, background="room", cast=[{"asset": "guest", "pose": "waving"}])
        assert submit_and_wait(client, {**spec, "frame": "wide"})["status"] == "ready"


def test_e_v2_takes_wide_backgrounds_like_e_v1(catalog, drawing):
    shutil.copytree(storage.catalog_folder() / "e_v1" / "poses", storage.catalog_folder() / "e_v2" / "poses")
    room = {"kind": "background", "style": "e_v2", "name": "room", "shape": "wide", "description": "The same room."}

    with TestClient(app, headers={"X-API-Key": API_KEY}) as client:
        assert client.get("/catalog").json()["styles"]["e_v2"]["wide_backgrounds"] == {}
        art_id = client.post("/art", json=room).json()["art_id"]
        assert client.get(f"/art/{art_id}", params={"wait": 60}).json()["status"] == "ready"
        assert client.post(f"/art/{art_id}/accept").json()["accepted"]
        assert list(client.get("/catalog").json()["styles"]["e_v2"]["wide_backgrounds"]) == ["room"]

        audio_id = client.post("/audio", content=make_wav()).json()["audio_id"]
        film = submit_and_wait(client, {**make_spec(audio_id), "style": "e_v2", "frame": "wide", "quality": "final"})
        assert film["status"] == "ready", film["error"]

    stream = probe_video(storage.job_folder(film["video_id"]) / "video.mp4")
    assert (stream["width"], stream["height"]) == (1920, 1080)


def test_art_requests_that_cannot_be_drawn_are_refused(catalog, drawing):
    with TestClient(app, headers={"X-API-Key": API_KEY}) as client:
        def refused_field(**changes) -> str:
            answer = client.post("/art", json=make_pose(**changes))
            assert answer.status_code == 422
            return answer.json()["errors"][0]["field"]

        assert refused_field(asset="../../etc/x").endswith("asset")
        assert refused_field(description="<lora:/etc/passwd:1>").endswith("description")
        assert refused_field(asset="hero", pose="default") == "pose"
        assert refused_field(references=[{"asset": "hero", "pose": "flying"}]) == "references.0"

        (storage.drawing_folder() / art.MODEL).unlink()
        assert client.post("/art", json=make_pose()).status_code == 503


def test_a_waiting_video_goes_before_waiting_drawings(monkeypatch):
    monkeypatch.setattr(jobs, "_waiting_jobs", queue.PriorityQueue())
    for job_id, kind in (("drawing_1", jobs.ART), ("drawing_2", jobs.ART), ("film", jobs.VIDEO)):
        jobs.enqueue(job_id, kind)

    assert [jobs.take_next() for _ in range(3)] == ["film", "drawing_1", "drawing_2"]


def submit_and_wait(client: TestClient, spec: dict) -> dict:
    accepted = client.post("/videos", json=spec)
    assert accepted.status_code == 202, accepted.text
    return client.get(f"/videos/{accepted.json()['video_id']}", params={"wait": 120}).json()


def probe_video(path) -> dict:
    report = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_streams", "-of", "json", str(path)],
                            check=True, capture_output=True, text=True).stdout
    return json.loads(report)["streams"][0]
