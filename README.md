<h1>
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/logo/logo-full-dark.svg">
    <img src="assets/logo/logo-full.svg" alt="Shotloom" width="320">
  </picture>
</h1>

Shotloom is a small HTTP service that turns a shot list and recorded narration into a captioned cartoon video: vertical for shorts, or wide, square or portrait. A script-writing agent names characters, poses and backgrounds from a catalog of approved art, and has Shotloom draw what is missing; Shotloom places them, moves the camera, times the captions to the voice and returns an mp4. It runs on one CPU, with no GPU and no paid API.

It is for people who run several short-video channels and want an agent to produce the films, while the look stays fixed.

**Status:** version 0.1.0, early. The API below works and is covered by tests, but nothing is released or packaged yet, and the spec may still change.

## How it works

```mermaid
sequenceDiagram
    participant A as Calling agent
    participant V as Voice service
    participant S as Shotloom
    A->>S: GET /catalog
    Note over A: writes the script, one sentence per shot
    A->>V: record each sentence
    A->>S: POST /audio (one wav per shot)
    A->>S: POST /videos, quality "sheet"
    S-->>A: review sheets (two frames per shot)
    A->>S: POST /videos, quality "final"
    S-->>A: video.mp4
```

Three rules keep the films consistent:

- **The caller sends names, never pixels.** A shot picks a `layout` and fills its slots; Shotloom owns every coordinate.
- **Only catalog art is allowed.** A name that is not in the catalog is refused with the list of names that are. Art that Shotloom draws enters the catalog only after the caller looked at it and accepted it.
- **One shot is one audio clip.** The shot lasts as long as its clip, so voice, picture and captions cannot drift apart.

Shotloom contains no language model and does not record voices. Writing the script, recording the narration, fact-checking and uploading belong to the caller, and so does knowing which channel a film is for: Shotloom has no notion of channels.

## Requirements

- Linux (the render lock uses `fcntl`)
- Python 3.12 or newer and [uv](https://docs.astral.sh/uv/)
- `ffmpeg` and `ffprobe` on the `PATH`
- Noto Sans Bold at `/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf` (Debian/Ubuntu: `fonts-noto-core`), or another bold font set through `SHOTLOOM_FONT`

## Quick start

```bash
make setup                                                      # uv sync
make test                                                       # draws a tiny test catalog and renders a film through the API
(umask 077 && echo "SHOTLOOM_API_KEY=$(make -s key)" > .env)   # the service refuses to start without a key
make dev                                                        # reads .env, serves on http://127.0.0.1:8300
```

`make help` lists every target; each wraps one `uv` command.

The service starts with an empty catalog, so add art before submitting a video (see [Catalog](#catalog)). Then, with a film description whose shots carry `audio_file` paths:

```bash
uv run python examples/submit_video.py film.json out/ sheet    # review sheets, a few seconds
uv run python examples/submit_video.py film.json out/ final    # the mp4
```

[`examples/submit_video.py`](examples/submit_video.py) is the whole caller flow in one short script and uses only the standard library.

## Start page

`http://127.0.0.1:8300/` links to the studio and has two views: `/#catalog` shows every picture in the catalog, and `/#jobs` lists the videos and drawings being made, failed, waiting and finished, refreshes every 5 seconds, and has a Retry button on every failed job. Like the studio, it opens without a key and asks for it before it shows anything.

## Studio

`http://127.0.0.1:8300/studio` is a page for choosing a video's options by looking at them: format and length, style, a fixed character and its original picture or new characters, backgrounds and, if you like, the shots. It shows the art that is in the catalog now and says at once when a shot would be refused. It follows your system's light or dark theme unless you pick one in the title bar.

Copy or download the choices as:

| Export | Use |
|---|---|
| Prompt | Paste it into an agent, which writes the script, records the voice and makes the film, and asks for your approval on the way |
| JSON | The body of `POST /videos`, with a placeholder for each `audio_id` |
| cURL | The same request as shell commands |

The page itself opens without a key and holds no data. It asks for the key, keeps it in that browser tab only, and never writes it into an export.

## API

| Request | Answer |
|---|---|
| `GET /catalog` | The art that exists right now: styles, assets with poses, backgrounds, `catalog_version` |
| `GET /catalog/pictures/{style}/poses/{asset}/{pose}`, `GET /catalog/pictures/{style}/backgrounds/{tall or wide}/{name}` | One catalog picture (PNG) |
| `POST /audio` (body: one 16-bit PCM wav) | `audio_id`, `seconds`, `warnings` |
| `POST /videos` (body: a spec) | `202 {"video_id"}` or `422 {"errors": [...]}` |
| `GET /videos/{id}?wait=60` | `status`, `progress`, `seconds`, `video_url`, `sheet_urls`, `checks`, `error` |
| `GET /videos/{id}/file`, `GET /videos/{id}/sheets/{n}` | The mp4, a review sheet (JPEG) |
| `POST /art` (body: a description of one picture) | `202 {"art_id"}`, `422 {"errors": [...]}`, or `503` when drawing is not set up |
| `GET /art/{id}?wait=60`, `GET /art/{id}/picture` | `status`, `accepted`, `picture_url`, `warnings`, `error`; the PNG |
| `POST /art/{id}/accept` | Adds the drawing to the catalog |
| `GET /jobs` | Every video and drawing still on disk: `job_id`, `kind`, `title`, `status`, `progress` (videos), `accepted` (drawings), `created`, `started`, `error` |
| `POST /jobs/{id}/retry` | `202` and the job, back at the end of the line; `409` if it is not failed |
| `GET /health` | `{"status": "ok"}` |

### How an agent learns the API

The service documents itself, so an agent needs only the base URL:

| Path | What it is |
|---|---|
| `/llms.txt` | Short index for agents, following the [llms.txt](https://llmstxt.org/) convention; links to the three below |
| `/guide.md` | The agent guide: call order, the spec field by field, layouts, actions, how to repair a refused spec, how to review a sheet |
| `/openapi.json` | Machine-readable schema of every path and field |
| `/docs` | The same schema as a web page for people (Swagger UI) |

### The spec

```json
{
  "spec_version": 1,
  "style": "e_v1",
  "quality": "sheet",
  "shots": [
    {
      "text": "Six in the morning. Your alarm rings.",
      "audio_id": "3f9a1c0b5d2e7a44",
      "background": "bedroom",
      "layout": "duo",
      "cast": [
        {"asset": "visitor", "pose": "puzzled", "action": "sway"},
        {"asset": "alarm_clock", "action": "ring"}
      ],
      "title": ""
    }
  ]
}
```

- `quality` is `sheet` (contact sheets only, seconds to make) or `final` (the mp4, plus the same sheets).
- `frame` (optional, default `vertical`) is the shape of the video; see [Frames](#frames).
- `captions` (optional, default `true`): set `false` for a video without captions; `text` may then be left out. Titles are still drawn.
- `cast` fills the layout's slots in order, back to front. `pose` defaults to `default`, `action` to `still`.
- `then_pose` on a cast member swaps the pose halfway through the shot.
- `title` is optional large text near the top, at most three lines.
- A video has at most 60 shots.

### Frames

| Frame | Size | Use it for | Backgrounds from |
|---|---|---|---|
| `vertical` | 1080x1920 | Phone shorts: YouTube Shorts, TikTok, Reels. The default | `backgrounds` |
| `wide` | 1920x1080 | Normal YouTube, television, laptop | `wide_backgrounds` |
| `square` | 1080x1080 | Instagram and Facebook feed | `backgrounds` |
| `portrait` | 1080x1350 | Instagram feed, taller than square | `backgrounds` |

The last column is the list in `GET /catalog` that names the backgrounds usable in that frame.

### Layouts and actions

| Layout | Cast | Use |
|---|---|---|
| `empty` | 0 | The place alone, for a title or to open a new place |
| `wide` | 1 | One figure at four fifths size, with more of the place around it |
| `solo` | 1 | One figure in the centre, medium shot |
| `duo` | 2 | Two side by side; the first stands left |
| `closeup` | 1 | One small prop shown large in the centre |

| Action | Movement |
|---|---|
| `still` | Stands still |
| `sway` | Leans gently side to side: thinking, content |
| `bob` | Slow breathing movement: sleeping, sitting |
| `hop` | Small happy bounces |
| `shiver` | Fast trembling: cold, afraid |
| `ring` | Fast rattling tilt: an alarm clock, a phone |
| `flicker` | Quick small tilt: a fire, a candle |
| `rise` | Shoots up from below the frame, then bounces: startled, waking |

Frames, layouts and actions are fixed in the code, so they are documented here and not returned by `GET /catalog`. Only the art changes while the service runs.

### Errors

A refused spec lists every problem at once, each with the accepted values, so the caller can repair it in one pass:

```json
{"errors": [{"shot": 3, "field": "cast.0.pose", "value": "flying",
             "allowed": ["default", "lying"], "message": "not in the catalog"}]}
```

Shotloom also refuses what would look broken on screen: a cutout that leaves the frame, a title that covers the cast, a caption too wide for the frame, clips with different sample rates.

`POST /audio` answers with warnings rather than a refusal when a clip is shorter than 1.5 s, longer than 7 s, silent or clipped.

### Same request, same video

`video_id` is a hash of the spec and the catalog version. Submitting the same spec again returns the same id without rendering twice; a failed video renders again when resubmitted.

## Catalog

The catalog is one folder under the data folder. Pictures get here in two ways: a person places a file and describes it in `catalog.json`, or Shotloom [draws](#drawing-missing-art) one and the caller accepts it. The folder is read on every request, so new art is usable without a restart.

```text
data/catalog/
  catalog.json
  <style>/poses/<asset>/<pose>.png           transparent cutout, trimmed to its content
  <style>/backgrounds/<name>.png             tall picture, 9:16; also cut down for square and portrait
  <style>/backgrounds/<name>.wide.png        wide picture, 16:9, only for the wide frame
  <style>/backgrounds/<name>[.wide].nearness.png    depth map of each, written by shotloom/nearness.py
```

`catalog.json` names the assets and how to stage them:

```json
{
  "assets": {
    "visitor": {"kind": "character", "description": "A friendly visitor.", "poses": {
      "puzzled": {"height": 940, "description": "Scratches head."}
    }},
    "campfire": {"kind": "prop", "casts_shadow": false, "poses": {"default": {"height": 380}}},
    "bed": {"kind": "prop", "may_leave_frame": true, "poses": {"default": {"height": 420}}}
  },
  "backgrounds": {
    "bedroom": {"ground": 0.73, "light": [255, 232, 214], "description": "Bedroom at dawn.",
                "wide": {"ground": 0.8, "light": [255, 232, 214], "description": "The same bedroom, wide."}},
    "train": {"wide": {"ground": 0.8, "description": "Commuter train; drawn wide only."}}
  }
}
```

- `height`: the cutout's height in pixels on the 1080x1920 frame, before the layout and the other frames scale it.
- `wide`: the same three fields for the wide picture. Leave it out when there is none; leave the outer fields out when there is only a wide one.
- `ground`: how far down the background the ground line lies (0 = top, 1 = bottom). Feet are placed on it.
- `light`: the colour of the scene's light; cutouts are tinted by it.

The two styles are `e_v1` (hand-drawn look, oval shadows) and `e_v2` (glossy 3D look, silhouette shadows). A style is offered when it has a folder, and an asset or background is listed for a style only when its files exist there.

A background placed by hand also needs a depth map, made with an optional extra:

```bash
make setup-catalog
make nearness BACKGROUNDS="data/catalog/<style>/backgrounds/<name>.png"
```

### Drawing missing art

`POST /art` draws a pose, a prop or a background with [FLUX.2 klein 4B](https://huggingface.co/black-forest-labs/FLUX.2-klein-4B), run locally by [stable-diffusion.cpp](https://github.com/leejet/stable-diffusion.cpp). No graphics card and no paid service are needed, but it is slow: on a 4-core i5-7400 about 13 minutes a picture, 24 with a reference. The agent guide explains the request and what to check before accepting.

It is off until these files are in `data/drawing/` (about 9 GB):

| File | What it is |
|---|---|
| `sd-cli` | The program, built from stable-diffusion.cpp for this machine |
| `flux-2-klein-4b-Q8_0.gguf` | The image model |
| `Qwen3-4B-Q8_0.gguf` | Its text model |
| `flux2-vae.safetensors` | Its decoder |

Backgrounds also need `make setup-catalog`, for their depth maps.

## What the film looks like

- 1080x1920, or the size of the chosen [frame](#frames), 24 fps, H.264 High, yuv420p, tagged BT.709, CRF 17, fast start
- AAC audio at 48 kHz, mastered to about -16 LUFS with true peak held under -1.5 dBTP; the measured loudness and true peak come back in `checks`
- Bold white captions of up to three words that never run across a comma or a sentence end (off with `"captions": false`)
- A slow push-in on every shot, with near parts of the background sliding more than far parts

## Running it for real

Settings come from environment variables. `make dev` and the systemd unit read them from `.env`, which is git-ignored; [`.env.example`](.env.example) lists them all.

| Variable | Default | Meaning |
|---|---|---|
| `SHOTLOOM_API_KEY` | none, required | Key every request must send as `X-API-Key`; only `/health` and the empty `/studio` page are open |
| `SHOTLOOM_DATA` | `./data` | Catalog, uploaded audio and jobs |
| `SHOTLOOM_DRAWING` | `drawing` in the data folder | The image model and its program |
| `SHOTLOOM_PORT` | `8300` | Port on `127.0.0.1` |
| `SHOTLOOM_FONT` | Noto Sans Bold | Font for captions and titles |
| `SHOTLOOM_KEEP_DAYS` | `7` | Days before finished jobs and audio clips are deleted |

- **One key.** Every request except `/health` and the pages `/` and `/studio` needs the header `X-API-Key`. The service binds to `127.0.0.1`; to reach it from another machine, run `make tunnel` while the service is up, which serves it over HTTPS through [ngrok](https://ngrok.com/) (installed and signed in with your authtoken) at the fixed `NGROK_URL` in the `Makefile`; for your own domain, run `make tunnel NGROK_URL=<domain>`. Never send the key over plain HTTP.
- **One job at a time.** Videos and drawings share a queue; a video goes before waiting drawings, but not before one that has started. A job holds `data/machine.lock`; run other heavy work on the same machine under `flock data/machine.lock <command>` to take turns with it.
- **Restarts are safe.** Each job is a folder with a `job.json`. On start-up, queued jobs wait again and an interrupted render starts over. Stopping the service normally does not count against the job; one that was running at two crashes is marked `failed` with `interrupted twice`.
- **Failures are retried once.** A job that fails goes back to the end of the line and keeps its `error` while it waits; the second failure marks it `failed`. A failure that would repeat, such as a changed catalog, is not retried.
- **Start on boot.** [`deploy/shotloom.service`](deploy/shotloom.service) is an example systemd user unit.

## Project layout

```text
shotloom/api.py       HTTP routes
shotloom/spec.py      the spec and its check against the catalog
shotloom/catalog.py   reading the catalog
shotloom/stage.py     frames, layouts, actions, and what cannot fit on screen
shotloom/render.py    frames, review sheets, the mp4
shotloom/text.py      caption splitting, timing and drawing
shotloom/audio.py     clip checks, joining, loudness
shotloom/art.py       drawing new art and adding it to the catalog
shotloom/nearness.py  depth maps for backgrounds, run as its own program
shotloom/jobs.py      the queue and restart recovery
shotloom/storage.py   every path in one place
shotloom/home.html    the start page, with the catalog and jobs views
shotloom/studio.html  the page served at /studio
shotloom/docs.css     the look of the page served at /docs
shotloom/guide.md     the agent guide served at /guide.md
shotloom/llms.txt     the agent index served at /llms.txt
assets/logo/          the logo files and brand-showcase.html, which shows how to use them
```

## Known limits

- Captions are timed by letter count inside each shot, not by the spoken words, so a caption can lead or lag the voice slightly in a long shot.
- No music or sound effects.
- No endpoint deletes a video or a picture.
- The image model sometimes draws a wrong number of fingers or people; only the caller's check catches it.
- Titles are not checked against busy parts of a background, such as a sun behind the text.

## License

No license has been chosen yet. Until one is added, the code is published for reading only.
