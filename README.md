# earthzoom

A Claude Code skill that turns a photo of a place into a "zoom from space" video.

Give Claude a photo and it makes an MP4 in four parts:

1. **Globe**: a spinning 3D Earth turns toward the place.
2. **Satellite dive**: a seamless dive through real satellite imagery, as deep as the imagery goes at that spot.
3. **3D orbit**: the camera tilts into a perspective view and turns around the place.
4. **Postcard**: the photo appears lying flat on the map, swings upright, and fills the screen, with the place name and location.

Claude finds the location itself. It reads the photo's GPS data if there is any, otherwise it recognises the landmark and checks the spot against the satellite imagery before rendering.

## Requirements

- [Claude Code](https://code.claude.com) (terminal, desktop app, IDE, or Claude Code on the web)
- Python 3.9+ with `numpy` and `Pillow` (`pip install -r requirements.txt`)
- `ffmpeg` on your PATH (`brew install ffmpeg`, `sudo apt install ffmpeg`, or `winget install ffmpeg`)
- Internet access to `server.arcgisonline.com` (satellite imagery)

If something is missing, Claude will usually notice and offer to install it.

## Install

**Option 1: ask Claude.** In Claude Code, say:

> Install the earthzoom skill from https://github.com/WAJDIBZ/earthzoom

**Option 2: as a plugin.** In Claude Code:

```
/plugin marketplace add WAJDIBZ/earthzoom
/plugin install earthzoom@earthzoom-marketplace
```

**Option 3: copy the folder.** Copy `skills/earthzoom` into `~/.claude/skills/` (for all your projects) or into `.claude/skills/` inside one project:

```bash
git clone https://github.com/WAJDIBZ/earthzoom /tmp/earthzoom && cp -r /tmp/earthzoom/skills/earthzoom ~/.claude/skills/
```

## Use

Give Claude a photo and run the skill:

```
/earthzoom ~/Pictures/my_photo.jpg
```

If you installed it as a plugin, the command is `/earthzoom:earthzoom`. You can also just ask: *"make an earth zoom video of this photo"*.

If the photo isn't of a well-known place and has no GPS data, Claude will ask where it was taken. You can also give the place up front: `/earthzoom photo.jpg Café de Flore, Paris`.

A full-size video takes about 5 minutes to render, and about 2,500 imagery tiles are downloaded the first time for each place (cached in `~/.cache/earthzoom`). Ask for a preview for a half-size version in about a minute.

You can change the video size, timing, zoom depth, orbit, tilt and labels. See the options table in [`skills/earthzoom/SKILL.md`](skills/earthzoom/SKILL.md).

## Imagery and credit

Satellite imagery comes from [Esri World Imagery](https://www.arcgis.com/home/item.html?id=10df2279f9684e4a9f6a7f08febac2a9). The video shows the credit *"Imagery: Esri, Maxar, Earthstar Geographics"* during the dive. Esri's terms of use apply to the imagery. Read them before using videos commercially (ads, monetised channels, client work). You can point the renderer at another tile source with `--tile-url`.

## Privacy

Your photo never leaves your computer. The only network requests are for map tiles around the place, which tells the tile server roughly which area you are looking at.

## Limitations

- **Claude chat (claude.ai) is not supported.** It is untested there, and its code sandbox likely can't download the imagery or run ffmpeg. Use Claude Code.
- **Flat 3D.** The orbit shows the satellite image at an angle. Buildings have no height.
- **Imagery depth varies by place.** Cities usually reach zoom 19 (about 25 cm per pixel). Remote areas reach less, so the video stops further out there.
- **Latitudes beyond ±85°** (the poles) can't be shown.

## License

[MIT](LICENSE)
