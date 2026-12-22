# Shotloom agent guide

Shotloom renders a cartoon video (vertical, wide, square or portrait, captions burned in) from a spec you write and narration clips you record. You name things; the service decides every position, the camera move and the caption timing. You never send coordinates or pictures: art that the catalog lacks is drawn by the service when you describe it.

Shotloom does not write scripts, record voices, check facts or upload. Those are yours.

Send the header `X-API-Key: <your key>` with every request, downloads included. Without it the answer is `401`. Only `/health` is open.

## Call order

1. `GET /catalog` — learn which art exists. To see a picture: `GET /catalog/pictures/{style}/poses/{asset}/{pose}` or `GET /catalog/pictures/{style}/backgrounds/{tall or wide}/{name}`. Do this before every script; the art changes (`catalog_version` in the answer changes with it).
2. Write the script as shots: one sentence of narration per shot. If it needs art the catalog lacks, have it [drawn](#missing-art) and accept it before step 5.
3. Record one wav per shot with your voice service.
4. `POST /audio` once per wav. Keep each `audio_id`.
5. `POST /videos` with `"quality": "sheet"`. The answer is `202 {"video_id": "..."}`. Takes seconds.
6. `GET /videos/{video_id}?wait=60` until `status` is `ready`, then look at every image in `sheet_urls`.
7. Fix the spec and repeat from step 5 until the sheets look right.
8. `POST /videos` with the same spec and `"quality": "final"`. Takes several minutes.
9. `GET /videos/{video_id}?wait=60` until `ready`, then download `video_url`.

Videos render one at a time. A second request waits in the queue with `status: "queued"`. A video goes before waiting drawings, but a drawing that has started is finished first, which can take 25 minutes.

## Missing art

The service can draw a new pose, prop or background in the look of a style. It is slow: about 13 minutes a picture, 24 with a reference. So ask for everything a script needs first, and make the video when the art is accepted.

1. `POST /art` once per picture. The answer is `202 {"art_id": "..."}`.
2. `GET /art/{art_id}?wait=120` until `status` is `ready`, then look at `picture_url`, a PNG.
3. If it is right, `POST /art/{art_id}/accept`. The name is now in `/catalog`.
4. If it is wrong, send the same request with another `seed`, or a clearer `description`. A picture you do not accept is never used.

Accept all art before you submit a video: every accepted picture changes `catalog_version`, and a video still waiting in the queue then fails with `the catalog changed`.

A pose or prop:

```json
{"kind": "pose", "style": "e_v1", "asset": "caveman", "pose": "pointing",
 "description": "The caveman, full body from hair to feet, standing, points to the right with one straight arm, serious face. Exactly two arms and two legs",
 "references": [{"asset": "caveman", "pose": "puzzled"}], "height": 940}
```

A background:

```json
{"kind": "background", "style": "e_v1", "name": "train", "shape": "wide",
 "description": "Inside a commuter train car, daytime city in the windows, hanging straps, empty seats along the wall. No signs"}
```

| Field | Rule |
|---|---|
| `asset`, `pose`, `name` | Small letters, digits and `_`. A name that already exists in the style is refused; approved art is never replaced. |
| `description` | What the picture shows, at most 800 characters, without `<` and `>`. The look of the style is added for you. It also becomes the description in `/catalog`. |
| `shape` | Pose: `tall` (default, one standing figure), `wide` (a group, someone lying down) or `square` (a prop). Background: `wide` for the frame `wide`, `tall` for all others. |
| `height` | Poses only: height in pixels on the vertical frame. A standing adult is about 940, someone sitting 680, lying 380, a small prop 360. |
| `references` | Poses only, at most 3 poses of the same style. Always give one for a character that already exists, or the face and clothes will change. |
| `asset_kind`, `asset_description` | Poses only, used when the asset is new: `character` (default) or `prop`, and one line about it. |
| `light` | Backgrounds only: the colour of the light as `[red, green, blue]`, default white. For example `[176, 190, 236]` at night, `[255, 232, 214]` at dawn. |
| `seed` | Another number gives another drawing. Default 42. |

For a group, say how many people there are and describe each one fully, from left to right: age, skin, hair, clothes. "Four adults of different ages" was drawn as three people; "Exactly four adults. From left to right: first, an old man with dark brown skin, short grey hair, a white T-shirt; second, ..." works much better. What you say once for everybody is often missed for one of them.

Before you accept, check:

- Every person has two arms, two legs and normal hands, and the number of people is right.
- A known character has the same face, hair and clothes as in the other poses. Check a new character's first pose most carefully: the later ones copy it.
- Nothing is cut off; `warnings` says when the drawing touches an edge.
- There is no readable text, logo or real person's face.
- Nothing green is missing: poses are drawn on green, which is then removed, so do not ask for green clothes or plants in a pose. In a background, green is fine.

`503` means drawing is not set up on this machine; tell the operator. Drawings you did not accept are deleted with old videos after 7 days.

## Sending audio

`POST /audio` with the raw bytes of one wav as the request body. Any `Content-Type` is accepted; `audio/wav` is the honest one.

- 16-bit PCM wav, at most 60 s and 20 MB.
- All clips of one video must have the same sample rate and channel count.
- Answer: `{"audio_id": "...", "seconds": 2.48, "warnings": []}`.
- A warning is advice, not a refusal. Act on it: re-record a `silent` or `clipped` clip; split a sentence that is `longer than 7.0 s`; merge or lengthen one that is `shorter than 1.5 s`.
- The same bytes always give the same `audio_id`. Clips are deleted after 7 days unless the operator changed that, so send them again if a video is refused for `unknown audio`.

A shot lasts as long as its clip plus a 0.22 s pause, rounded up to a whole frame (1/24 s). The video's length is the sum of its shots.

## The spec

```json
{
  "spec_version": 1,
  "style": "e_v1",
  "quality": "sheet",
  "frame": "vertical",
  "captions": true,
  "shots": [
    {
      "text": "Six in the morning. Your alarm rings.",
      "audio_id": "3f9a1c0b5d2e7a44",
      "background": "bedroom",
      "layout": "duo",
      "cast": [
        {"asset": "caveman", "pose": "puzzled", "action": "sway"},
        {"asset": "alarm_clock", "action": "ring"}
      ],
      "title": ""
    }
  ]
}
```

| Field | Rule |
|---|---|
| `spec_version` | Always `1`. |
| `style` | A style from `/catalog`. One style for the whole video. `e_v1` is a flat hand-drawn look with black outlines; `e_v2` is a glossy 3D look. A name is usable only in the styles that list it. |
| `quality` | `sheet` or `final`. |
| `frame` | Optional, default `vertical`. The shape of the whole video; one of the frames below. |
| `captions` | Optional, default `true`. `false` renders the whole video without captions; titles are still drawn. Most viewers of shorts watch muted, so leave captions on unless you were asked for a video without them. |
| `shots` | 1 to 60 shots, played in order. |
| `shots[].text` | The exact words spoken in this shot's clip, at most 400 characters. Captions are cut from it. Required unless `captions` is `false`; then it is ignored and may be left out. |
| `shots[].audio_id` | From `POST /audio`. One clip per shot. |
| `shots[].background` | A background of the chosen style from `/catalog`: a name under `wide_backgrounds` when `frame` is `wide`, under `backgrounds` for every other frame. |
| `shots[].layout` | One of the layouts below. |
| `shots[].cast` | Exactly as many members as the layout takes, in slot order. Later members are drawn in front. |
| `shots[].cast[].asset` | An asset of the chosen style from `/catalog`. |
| `shots[].cast[].pose` | A pose of that asset. Defaults to `default`; characters usually have no `default`, so name one. |
| `shots[].cast[].action` | One of the actions below. Defaults to `still`. |
| `shots[].cast[].then_pose` | Optional second pose. The cutout switches to it halfway through the shot. |
| `shots[].title` | Optional large text near the top: a year, a name, a number. At most 3 lines, broken with `\n`. The letters are large: a line fits about 11 letters in `vertical` and `portrait` (so "Jerome Siegel" needs two lines), 13 in `square`, 24 in `wide`. |

Unknown fields are refused. There is no field for positions, sizes, camera or caption timing.

## Frames

| Frame | Size | Use it for | Backgrounds from |
|---|---|---|---|
| `vertical` | 1080x1920 | Phone shorts: YouTube Shorts, TikTok, Reels. The default | `backgrounds` |
| `wide` | 1920x1080 | Normal YouTube, television, laptop | `wide_backgrounds` |
| `square` | 1080x1080 | Instagram and Facebook feed | `backgrounds` |
| `portrait` | 1080x1350 | Instagram feed, taller than square | `backgrounds` |

- The layouts and actions are the same in every frame. The frame `wide` and the layout `wide` are two different things.
- `/catalog` describes the two shapes of a background separately, because the pictures differ. A name may be in one list, or in both.
- `square` and `portrait` show less of the top and bottom of a background than `vertical`; check on the sheet that nothing important is cut off.

## Layouts

| Layout | Cast | Use it for |
|---|---|---|
| `empty` | 0 | The place alone: a title card, or the first look at a new place |
| `wide` | 1 | One figure at four fifths size, with more of the place around it. Leaves room for a title above a standing figure |
| `solo` | 1 | One figure in the centre, medium shot. The default choice |
| `duo` | 2 | Two side by side; the first cast member stands left |
| `closeup` | 1 | One small prop shown large in the centre |

- Wide cutouts (a figure lying down) only fit a centre slot: use `solo` or `wide`, not `duo`.
- Tall figures do not fit `closeup`; it is for props.

## Actions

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

## Writing good shots

- One sentence per shot, 1.5 to 7 s when spoken. Split long sentences into two shots.
- Change the picture between neighbouring shots: another pose, layout or background. Two identical shots in a row read as a frozen video.
- Use a title only for a fact worth reading: a year, a place, a number. A title above a standing figure in `solo` or `duo` is usually refused, because the figure reaches the title; use `wide` or `empty` for that shot, or a sitting or lying pose.
- Read each background's description in `/catalog`: it says when something bright sits where titles go.
- Use `then_pose` for a change inside one sentence, for example asleep then awake.
- Pick the pose whose description in `/catalog` matches the sentence. Do not invent names; ask for [missing art](#missing-art) instead.

## When a spec is refused

`POST /videos` answers `422` with every problem at once:

```json
{"errors": [
  {"shot": 3, "field": "cast.0.pose", "value": "flying",
   "allowed": ["startled", "puzzled", "sleeping"], "message": "not in the catalog"}
]}
```

`shot` is the shot's position counted from 0, or `null` for a problem of the whole spec.

| Message says | Do this |
|---|---|
| `not in the catalog` | Replace `value` with one of `allowed`. |
| `this background has no ... picture` | It exists, but not in the shape this frame needs. Pick one of `allowed`, or another `frame`. |
| `unknown frame` | Use one of `allowed`. |
| `layout ... takes exactly N cast` | Give that shot N cast members, or pick another layout. |
| `unknown audio` | Send the wav to `POST /audio` and use the returned id. |
| `too wide for this slot` | Move that cutout to a layout with a centre slot: `solo` or `wide`. |
| `too tall for this layout` | Use `wide`, or another pose. |
| title `covers the cast` | Drop or shorten the title, or use `wide` or `empty`. |
| `captions need the spoken words` | Put the shot's sentence in `text`, or set `"captions": false` for the whole video. |
| title or caption `too wide for the frame` | Shorten it; break a title into lines with `\n`. |
| `channels and sample rate differ` | Record all clips with the same settings. |

Repair every listed error, then submit again.

## Reading the result

`GET /videos/{video_id}?wait=60` holds the answer up to 60 s (at most 120) and returns:

```json
{"video_id": "a9e11402460ee7be", "status": "ready", "progress": 1.0, "seconds": 61.875,
 "video_url": "/videos/a9e11402460ee7be/file",
 "sheet_urls": ["/videos/a9e11402460ee7be/sheets/0"],
 "checks": {"lufs": -16.5, "true_peak_dbtp": -1.9}, "error": null}
```

- `status`: `queued`, `rendering`, `ready` or `failed`. Keep asking while it is `queued` or `rendering`.
- `queued` with an `error`: the first attempt failed and Shotloom is trying again by itself; keep asking.
- `failed`: read `error`. Submitting the same spec again retries it. `interrupted twice` means the service crashed during the render two times; retry once, then report it.
- `video_url` is `null` for `sheet` quality. `sheet_urls` is filled for both qualities once `ready`; each is a JPEG.
- While `queued` or `rendering`: `seconds` is `null`, `sheet_urls` is `[]`, `checks` is `{}`.
- `checks` (filled for final only, `{}` for sheet): loudness should be near -16 LUFS and the true peak at or below -1.5 dBTP.
- The same spec always gives the same `video_id` and is not rendered twice. Results are deleted after 7 days unless the operator changed that; download what you need.

## Reviewing a sheet

Each sheet image holds up to six frames, read left to right, top to bottom. Every shot gives two frames in order: one early in the shot, one late (after a `then_pose` switch).

Before asking for `final`, check on every frame:

- The pose fits the sentence in the caption.
- No figure is cut by the frame edge or hidden behind another.
- A title is readable against the background behind it; the service does not check this.
- Neighbouring shots do not look the same.
- The caption has no spelling mistake; it comes straight from `text`.

The sheet shows pictures only. It cannot show motion or sound.
