---
name: earthzoom
description: Turn a photo of any place into a "zoom from space" video. The video starts on a spinning 3D Earth, dives through real satellite imagery as close as the imagery allows, tilts into a 3D orbit around the spot, and the photo swings up out of the map like a postcard. Use when the user runs /earthzoom, or asks for an Earth zoom, a Google-Earth-style zoom, a "zoom from space/satellite to this place" video, or a globe-to-location intro for a photo.
argument-hint: "<photo path> [place name or lat,lon]"
---

# earthzoom

Makes an MP4 (its shape follows the photo: portrait, landscape or square) in four parts, about 16 s:

1. **Globe** (3 s): an Earth with stars and atmosphere rotates toward the place while it grows.
2. **Satellite dive** (5 s): a seamless handover to real satellite tiles that zoom straight down to the deepest real imagery at the place (detected automatically, usually zoom 19, about 25 cm per pixel).
3. **3D orbit** (5.5 s): the camera tilts from top-down into a perspective view and turns around the place while moving closer still. It ends facing the direction the photo was taken.
4. **Photo**: the photo appears lying flat on the map at the place, swings upright facing the camera like a postcard, fills the frame, then holds with a slow push-in. The place name and location (no coordinates) fade in.

The renderer is `scripts/earthzoom.py` in this skill's folder. It needs `python3`, `numpy`, `Pillow` and `ffmpeg`. Imagery is Esri World Imagery (no API key). Tiles are cached in `~/.cache/earthzoom`.

## Workflow

### 1. Get the photo
Use the image path from the arguments. If the user only pasted an image into the chat and no file exists, ask them for the file path, because the renderer needs a file on disk.

### 2. Find the exact coordinates (the most important step)
The zoom lands on whatever coordinates you pass, so they must be right to within about 20 m. Try these in order:

1. **EXIF GPS**: run `python3 "${CLAUDE_SKILL_DIR}/scripts/exif_gps.py" PHOTO`. If it prints `lat lon`, use that. Phone photos often have it.
2. **The user gave a place name or coordinates**: use them. Geocode a name as in step 3.
3. **Recognise the place in the photo.** Look at the image for landmarks, signs, flags, architecture and script. Then pin it down precisely:
   - If you can search the web, look up the landmark's coordinates (Wikipedia/Wikidata pages list them). Don't rely on memory alone for the decimals.
   - If you can't search, give your best coordinates and say they come from memory.
4. **Not sure which place it is?** Ask the user. Don't guess. Show the place you think it is and ask them to confirm.

**Verify against the imagery before rendering.** Remembered coordinates are often 100–300 m off. Render a top-down check of the real satellite view and look at it:
```bash
python3 - <<'PY'
import sys, os; sys.path.insert(0, "${CLAUDE_SKILL_DIR}/scripts")
import earthzoom as ez
from PIL import ImageDraw
st = ez.TileStore(ez.DEFAULT_URL, os.path.expanduser("~/.cache/earthzoom"))
lat, lon, z = LAT, LON, 18
st.prefetch(ez.map_tiles(lat, lon, z, 19, 800, 800))
im = ez.render_map_level(st, lat, lon, z, 19, 800, 800)
ImageDraw.Draw(im).ellipse([392, 392, 408, 408], outline="red", width=3)
im.save("/tmp/ez_target.jpg")
PY
```
If the red circle isn't on the subject, find it in the image (use nearby landmarks: squares, wide avenues, domes, shadows of tall structures), convert the pixel offset to metres (zoom 18 ≈ 0.6 m/px × cos(lat)), and check again.

The final frames centre on the coordinates. Aim them at the subject of the photo (the gate, the fountain, the statue), not at the city centre.

### 2b. Work out the photo's viewing direction
Find the compass direction the camera was pointing in the photo (0 = north, 90 = east, 180 = south, 270 = west). Use what is visible: which façade of the landmark is shown, which streets or buildings are behind it, and where shadows fall. Compare with the satellite view. Pass it as `--photo-bearing`. The orbit then ends looking the same way as the photo, so the view lines up with it. If you can't tell, leave it out.

### 2c. Label
`--label` is the place name and `--sublabel` is the location, e.g. `--label "Bab el Bhar" --sublabel "Tunis, Tunisia"`. Never put coordinates in the label.

Before rendering, tell the user in one line which place, coordinates and viewing direction you're using, e.g. *"Bab el Bhar (Porte de France), Tunis: 36.79915, 10.17562, photo looking west"*.

### 3. Render
```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/earthzoom.py" \
  --image PHOTO --lat LAT --lon LON --photo-bearing DEG \
  --label "Place name" --sublabel "City, Country" \
  --out OUTPUT.mp4
```
- Write the output next to the photo or in the current working directory, with a name like `earthzoom_<place>.mp4`.
- For a quick check first, add `--preview` (half size, 24 fps, about 1–2 minutes).
- A full-size render takes about 4–6 minutes and downloads about 2,500 tiles the first time. Run it with a long timeout or in the background.
- The script prints the output path when it finishes.

### 4. Check and deliver
Pull frames at about 5 s (dive), 8 s (end of the dive, top-down), 11 s (mid-orbit) and 13 s (postcard rising) and look at them:
```bash
ffmpeg -loglevel error -ss 8 -i OUTPUT.mp4 -frames:v 1 /tmp/ez_check.jpg
```
The subject should stay in the centre during the orbit, and the postcard should rise from it. If not, fix the coordinates and render again (tiles are cached, so it is faster). Then give the user the file.

## Options

| Option | Default | Notes |
|---|---|---|
| `--size WxH` | from photo | 1080x1920 portrait, 1920x1080 landscape, 1080x1080 square |
| `--end-zoom` | auto | Deepest real imagery at the place. Set a number (e.g. 16) to stop higher, for a big natural site, a whole island or a stadium. |
| `--photo-bearing` | none | Direction the photo looks (0 N, 90 E, 180 S, 270 W). The orbit ends facing it. |
| `--orbit-seconds` | 5.5 | 3D tilt and turn-around. `0` turns it off (plain crossfade instead). |
| `--orbit-deg` | 200 | Preferred amount of turn. With a bearing, the turn that ends on it closest to this is chosen. |
| `--pitch` | 46 | Final tilt from straight down, in degrees |
| `--closer` | auto | The orbit ends at this fraction of the starting distance. `auto` goes as close as the imagery stays sharp (0.40 where imagery reaches zoom 19, 0.55 at 18, 0.70 below). Lower is closer but blurrier. |
| `--globe-seconds` | 3.0 | Time on the 3D globe |
| `--zoom-seconds` | 5.0 | Time for the satellite dive |
| `--fade` / `--hold` | 1.8 / 2.5 | Postcard transition / time holding on the photo |
| `--spin` | 70 | Degrees the globe turns before arriving. Negative spins the other way. |
| `--tilt` | 8 | Latitude offset of the opening view |
| `--fit` | cover | `contain` keeps the whole photo on a blurred background |
| `--label` / `--sublabel` | none | Place name / location (city, country) shown over the photo |
| `--fps` | 30 | Frame rate |
| `--preview` | off | Half resolution, 24 fps |
| `--tile-url` | Esri | Any `{z}/{x}/{y}` XYZ satellite tile source you're allowed to use |
| `--max-tile-zoom` | 20 | Upper limit on tile levels. Depth is auto-detected for Esri imagery. With another `--tile-url`, set this to that server's real maximum. |
| `--credit` | Esri credit | Imagery attribution shown during the dive. Keep it for Esri imagery. |

## Troubleshooting
- **Grey "Map data not yet available"** (only possible with a custom tile URL): lower `--max-tile-zoom`.
- **The orbit looks blurry**: raise `--closer` (e.g. 0.6).
- **Many tile download failures**: the machine can't reach `server.arcgisonline.com`. Check the network or proxy.
- **Too slow**: use `--preview`, or `--size 720x1280`.
- **No photo, just the dive**: leave out `--image`. The video then ends on the satellite view.
- The photo is never sent anywhere. Only map tiles are downloaded.
