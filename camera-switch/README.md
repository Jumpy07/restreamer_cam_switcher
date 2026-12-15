# Camera switch

Changes the source of a Restreamer channel at set times: every week on chosen days, or once on a date. You can also switch by hand. It runs next to Restreamer and uses its API, so Restreamer itself isn't modified.

## Start

**With a new Restreamer:** copy `env.example` to `.env`, fill it in, then run this in the `camera-switch` folder:

```sh
docker compose up -d --build
```

Restreamer is on port 8080 and the camera switch on port 8282. Both use the same sign-in.

### Use an existing Restreamer

```sh
docker build -t camera-switch .
docker run -d --name camera-switch --restart unless-stopped -p 8282:8282 \
  -e RESTREAMER_URL=http://192.168.1.10:8080 \
  -e RESTREAMER_USERNAME=admin -e RESTREAMER_PASSWORD=... \
  -e TZ=Europe/London -v camera-switch:/data camera-switch
```

Without Docker, set the same variables and run `python switcher.py` (Python 3.11 or later, no packages needed).

## Plan a switch

1. Set up the channel in Restreamer as usual, with its first camera.
2. In the camera switch, select **Save current source as camera**, so you can switch back to it.
3. Add the other cameras, save, and select **Test** for each one.
4. Add switch times and save.

A camera stays on air until the next switch time. A manual switch also holds until then. New switch times apply from the moment you save them.

A camera can be an address (`rtsp://`, `rtmp://`, `srt://`, `http://`) or another Restreamer channel. A channel as source adds a few seconds of delay, but the camera is opened only once.

## What viewers see

This is a timed cut, not a seamless mix. Restreamer restarts FFmpeg with the new source, so there is a gap while it connects. Its length depends on the camera, mostly on how often it sends a keyframe. Plan the switch a few seconds early if the timing matters.

- **Encode the video** (H.264, fixed resolution) in the channel if your cameras differ. With passthrough, a change of codec or resolution can stall players and streaming platforms. The page warns about such channels.
- **Publish from HLS**, the default source for publications. RTMP and SRT publications lose their connection on each switch and have to reconnect.
- **The first switch can take longer.** Restreamer deletes the channel's HLS files when a process is replaced. The camera switch turns this off during the first switch. Saving the channel in Restreamer turns it on again.

## When a camera fails

- The next camera is checked 60 seconds ahead. Problems appear under **History**.
- If a camera is unavailable at its time, or lacks audio that the channel needs, the current camera stays on air. The switch is tried again every 30 seconds until the next switch time.
- If a camera connects but delivers nothing within 40 seconds, the previous source is restored.
- If the camera switch was off at a switch time, it catches up when it starts.

A camera that fails *after* its switch isn't replaced. Restreamer keeps reconnecting to it.

## Good to know

- Restreamer's own edit page keeps showing the source you entered there. Saving that page puts that source back on air until the next switch.
- Only the first input of a channel is replaced. A separate audio source stays.
- After a switch, deleting a channel in Restreamer can leave its last HLS files in memory until Restreamer restarts.
- Camera passwords are stored unencrypted in the data folder. The page hides them.
- The page uses plain HTTP. Keep port 8282 in your own network or put an HTTPS proxy in front.

## Settings

| Variable | Default | Purpose |
| --- | --- | --- |
| `RESTREAMER_URL` | `http://127.0.0.1:8080` | Address of Restreamer |
| `RESTREAMER_USERNAME`, `RESTREAMER_PASSWORD` | – | Restreamer sign-in |
| `SWITCH_USERNAME`, `SWITCH_PASSWORD` | same as Restreamer | Sign-in for this page |
| `SWITCH_PORT` | `8282` | Port of this page |
| `SWITCH_BIND` | all interfaces, or only this computer if no sign-in is set | Address to listen on |
| `SWITCH_DATA` | `data` next to `switcher.py` | Folder for cameras and schedule |
| `TZ` | system time zone | Time zone of the schedule (not on Windows) |

## Tests

```sh
python -m unittest discover -s tests
```

The tests run against `tests/fake_core.py`, which imitates the Restreamer API. To try the page with it, run `python tests/fake_core.py`, then start `switcher.py` with the sign-in `admin` / `pass`.
