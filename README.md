<h1 align="center">Restreamer with camera switcher</h1>
<p align="center">Self-hosted live streaming, with cameras that change on a schedule.</p>
<p align="center"><img src="readme-promo.gif" alt="Restreamer promo video" /></p>

Restreamer streams your cameras live to your own website and to platforms such as YouTube, Twitch, Facebook and Vimeo. This fork of [datarhei/restreamer](https://github.com/datarhei/restreamer) adds a [camera switcher](#camera-switcher) that changes a channel's camera at set times or by hand.

**Contents:** [Camera switcher](#camera-switcher) · [Install](#install-the-camera-switcher) · [Restreamer features](#restreamer-features) · [Restreamer on its own](#restreamer-on-its-own) · [Documentation](#documentation) · [Development](#development) · [License](#license)

## Camera switcher

The camera switcher changes the source of a Restreamer channel at set times: every week on chosen days, or once on a date. You can also switch by hand from its web page. It runs next to Restreamer and uses its API, so Restreamer itself is not modified.

- Weekly and one-off switch times, plus **Switch now** for manual changes
- Cameras can be `rtsp://`, `rtmp://`, `srt://` or `http://` addresses, or another Restreamer channel
- Checks the next camera ahead of time and keeps the current one on air if it is unavailable

Each switch is a timed cut, not a seamless mix: there is a short gap while the new camera connects.

### Install the camera switcher

You need [Docker](https://docs.docker.com/get-docker/) and a copy of this repository:

```sh
git clone https://github.com/Jumpy07/restreamer_cam_switcher.git
cd restreamer_cam_switcher/camera-switch
```

#### Option 1: together with a new Restreamer

1. Create the settings file:

   ```sh
   cp env.example .env
   ```

2. Open `.env` and set `RESTREAMER_USERNAME`, `RESTREAMER_PASSWORD` and `TZ` (your time zone, for example `Europe/London`).
3. Start both:

   ```sh
   docker compose up -d --build
   ```

#### Option 2: with a Restreamer you already run

Replace the address, sign-in and time zone with your own:

```sh
docker build -t camera-switch .
docker run -d --name camera-switch --restart unless-stopped -p 8282:8282 \
  -e RESTREAMER_URL=http://192.168.1.10:8080 \
  -e RESTREAMER_USERNAME=admin -e RESTREAMER_PASSWORD=your-password \
  -e TZ=Europe/London -v camera-switch:/data camera-switch
```

#### First use

1. Set up a channel in Restreamer with its first camera.
2. Open the camera switcher at `http://<your-server>:8282` and sign in with your Restreamer username and password.
3. Select **Save current source as camera**, add your other cameras, save, and select **Test** for each one.
4. Add switch times and save.

The page uses plain HTTP, so keep port 8282 inside your own network or put an HTTPS proxy in front of it.

See the [camera switcher guide](camera-switch/README.md) for running it without Docker, all settings, and what happens when a camera fails.

## Restreamer features

- Simple interface with a setup wizard
- Multiple audio and video inputs, outputs, protocols and codecs, with an optional separate audio channel
- Restreaming to platforms such as YouTube Live and software such as Wowza, over RTMP, SRT and other protocols
- Built-in HLS, RTMP and SRT streaming server, with automatic Let's Encrypt HTTPS certificates
- Built-in Video.js player for your website, or a ready-made publication page
- Creative Commons content licenses
- Hardware support for Raspberry Pi (MMAL/OMX), Nvidia CUDA and Intel VAAPI, plus hardware and virtual devices
- Native FFmpeg video processing
- Viewer and bandwidth monitoring and limits, resource monitoring (optional Prometheus metrics), and server and process logs
- JSON REST API with Swagger documentation
- GDPR compliant: no third-party providers and no stored audience data

## Restreamer on its own

This installs the official Restreamer image without the camera switcher. You can [add the switcher](#install-the-camera-switcher) later (option 2).

```sh
docker run -d --restart=always --name restreamer \
  -v /opt/restreamer/config:/core/config -v /opt/restreamer/data:/core/data \
  -p 8080:8080 -p 8181:8181 \
  -p 1935:1935 -p 1936:1936 \
  -p 6000:6000/udp \
  datarhei/restreamer:latest
```

For hardware encoding, use another image and add its options before the image name:

| Hardware | Image | Extra options |
| --- | --- | --- |
| Raspberry Pi (ARMv7/ARM64) | `datarhei/restreamer:rpi-latest` | `--privileged` |
| Nvidia CUDA (AMD64) | `datarhei/restreamer:cuda-latest` | `--runtime=nvidia --privileged` |
| Intel VAAPI (AMD64) | `datarhei/restreamer:vaapi-latest` | `-v /dev/dri:/dev/dri --privileged` |

- `--privileged` is also needed for local devices such as USB cameras.
- If no network source can be reached, try `--security-opt seccomp=unconfined`.
- For access from the internet, you may need to forward the ports from your router to Restreamer.

## Documentation

- [Camera switcher guide](camera-switch/README.md)
- Restreamer: [quick start](https://docs.datarhei.com/restreamer/getting-started/quick-start), [installation](https://docs.datarhei.com/restreamer/installing/minimum-requirements), [manual](https://docs.datarhei.com/restreamer/knowledge-base/manual) and [guides](https://docs.datarhei.com/restreamer/knowledge-base/user-guides)
- [Official Restreamer demo](https://demo.datarhei.com/ui), without the camera switcher (username `admin`, password `demo`)

## Development

<details>
<summary>Build a custom Restreamer image</summary>

Build the parts you want to change: [FFmpeg](https://github.com/datarhei/ffmpeg), the [backend](https://github.com/datarhei/core) (Go) and the [interface](https://github.com/datarhei/restreamer-ui) (React).

```sh
git clone https://github.com/datarhei/ffmpeg
(cd ffmpeg && docker build -f Dockerfile.alpine -t myffmpeg .)

git clone https://github.com/datarhei/core
(cd core && docker build -t mycore .)

git clone https://github.com/datarhei/restreamer-ui
(cd restreamer-ui && docker build -t myrsui .)
```

Then bundle them:

```sh
git clone https://github.com/datarhei/restreamer
cd restreamer
docker build --build-arg FFMPEG_IMAGE=myffmpeg --build-arg CORE_IMAGE=mycore --build-arg RESTREAMER_UI_IMAGE=myrsui -t myrestreamer .
docker run -it --rm -p 8080:8080 myrestreamer
```

</details>

Translations of the Restreamer interface are managed on [POEditor](https://poeditor.com/join/project/ogATl3F48K).

## License

See the [LICENSE](LICENSE) file. Restreamer is made by [datarhei](https://github.com/datarhei/restreamer).
