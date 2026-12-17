# CYD-C5 video player

Play videos (with sound) and photos on a **Cheap Yellow Display with an ESP32-C5**
(RockBase NM-CYD-C5), made with a Windows app that converts and sends them over WiFi.
Also builds for the classic ESP32-2432S028R CYD.

**Downloads:** see [Releases](https://github.com/poepsie2013/CYD-C5-video-player/releases):
the ready-to-flash firmware (`.bin`) and the Windows app (zip, no install needed).

| Part | Where | What it does |
|---|---|---|
| **PC app** | `CYD Anim Maker\CYD Anim Maker.exe` | Turns videos and photos into files for the CYD and sends them over WiFi |
| **CYD firmware** | `cyd/CYDAnimPlayer/` (or the ready `.bin`) | Plays videos and shows photos from the SD card |

## Screenshots

**On the CYD:** start menu, video list with thumbnails, a video playing, photo list

![CYD screens](docs/cyd_overview.png)

**PC app:** converting a video (left: the source, right: what the CYD will show) and the CYD tab with the files on the SD card

![PC app, Video tab](docs/app_video.png)

![PC app, CYD tab](docs/app_cyd.png)

<sub>The CYD screenshots are real firmware output, captured in an ESP32 emulator with demo files.</sub>

## SD card layout

The CYD makes these folders itself:

```
anim/
├── vid/     videos (.cyda, or .mjpeg / .mjpg)
└── photo/   photos (.jpg / .png) and photo slideshows (.cyda)
```

## 1. PC app

Open the **`CYD Anim Maker`** folder and double-click **`CYD Anim Maker.exe`**.
Keep the exe next to its `_internal` folder: it needs those files.

- **Video:** Load Video → set start / length / fps / quality / size in *Render Settings* → **Encode Video**.
- **Photos:** Load Photos → set *Photo time (s)* → **Encode Video** makes a slideshow.
  Or send the photos one by one in the **CYD** tab (they are shrunk and converted automatically).
- **Play** previews the result on the PC.

Good video settings: **320x240, fill, 15 fps, quality 70**.
Encoding uses all CPU cores: a 30 s 1080p clip takes about 2 seconds.

**Sound:** tick *Sound* (Render Settings > Quality) to include the video's sound. 16000 Hz is a good choice;
8000 Hz makes smaller files. Quiet sound is boosted automatically. Play in the app also plays the sound.

## 2. Send files over WiFi (CYD tab)

The PC and the CYD must be on the **same WiFi**. The CYD needs a WiFi with just a password
(home WiFi or a hotspot). **eduroam and other school/work WiFi do not work.**
On eduroam, use your PC's **Mobile Hotspot** (Windows Settings > Network > Mobile hotspot):
the PC stays on eduroam for internet and the CYD joins the hotspot.

**First time only:**

1. Turn on the CYD. When it has no WiFi it shows **WiFi setup** and makes its own WiFi
   **`CYD-Anim`** (password `cydanim123`).
2. Connect the PC (or your phone) to `CYD-Anim`. Ignore "no internet".
3. In the app: **CYD** tab > **Set up CYD WiFi...**. It fills in your PC's hotspot name;
   type its password (shown in the Mobile hotspot settings) > **Send to CYD**.
   (Or open http://192.168.4.1 in a browser, tap **Scan for WiFi**, pick it and save.)
4. Reconnect the PC to its normal WiFi. The CYD restarts, joins the hotspot and shows its address.
   If the hotspot was off, the CYD keeps trying every 45 seconds by itself.

**Then:** **CYD** tab > **Find** > **Send encoded file** or **Send files / photos...**
Tick *Send automatically after encoding* to skip that step.
The list shows what is on the CYD: select a file to **Play** or **Delete** it.
You can also open the CYD's address in a browser to upload, play, delete or change the WiFi.

## 3. CYD firmware

**Easiest:** download `cyd_anim_player_c5_merged.bin` from Releases and flash it at address **0x0** with an ESP32 web flasher (tick *Erase*).

**Or build it yourself:**

1. Arduino IDE → Boards Manager → **esp32 by Espressif 3.3.5 or newer**.
2. Library Manager → **GFX Library for Arduino**, **JPEGDEC** and **PNGdec**.
3. Open `cyd/CYDAnimPlayer/CYDAnimPlayer.ino`.
4. Board **ESP32C5 Dev Module**, USB CDC On Boot **Enabled**, Partition Scheme **Huge APP** → Upload.

PNGdec only reads PNGs up to ~320 px wide unless it is built with `-DPNG_MAX_BUFFERED_PIXELS=32770`
(the ready `.bin` is, so it reads PNGs up to 4096 px wide). With arduino-cli add
`--build-property "compiler.cpp.extra_flags=-DPNG_MAX_BUFFERED_PIXELS=32770"`.
Photos sent with the PC app are always fine: it shrinks them first.

**On the CYD:**

- First start: **touch setup**. Tap the 3 crosses (a fingernail or stylus works best). It is saved.
- Then a **menu** opens: **WiFi**, **Videos** (`anim/vid`), **Photos** (`anim/photo`). Tap one to open it.
- **Videos / Photos** show a **list of the files with a small preview**: tap a file to play it (then it carries on with the next ones),
  use the arrows on the right to scroll, **Play all** starts at the top, **Back** goes to the menu.
- While playing: **tap = next**, **hold 1 second = back to the list**, **tap the top-right corner = start menu**.
- **WiFi** screen: shows the address, or how to set up WiFi. Buttons: *Back*, *Setup WiFi* / *Reconnect*,
  *Touch setup* (redo the touch calibration).
- Without touch: the **BOOT** button works too. Short press = next / move the highlight, hold = open / back.
- A file sent from the PC app starts playing right away.

Settings in `cyd/CYDAnimPlayer/config.h` (`BOARD_C5 0` = classic ESP32-2432S028R):

- Picture upside down → `SCREEN_FLIP 0` (it is 1 = turned 180° now).
- Sound: `VOLUME 80` (0-100), `SOUND 0` turns it off, `AUDIO_PIN 26` is the speaker.
- Photo time → `PHOTO_SECONDS 8`.
- No SD card? → `USE_FLASH_FS 1` reads `anim/` from the board's flash (LittleFS partition) instead.
- MJPEG speed → `MJPEG_FPS 15`, or put it in the file name: `cat_24fps.mjpeg`.
  MJPEG has no sound; for sound use the PC app (it makes .cyda files).
- Red shows blue → `TFT_BGR 1` (0 now). Colors look like a negative (green shows purple) → `TFT_INVERT 1`.
- Picture glitches or noise → `TFT_SPI_HZ 40000000` (80 MHz now, for less tearing). SD won't mount → `SD_SPI_HZ 10000000`.
- Show real speed → `SHOW_FPS 1`.

## File format (.cyda)

32-byte header (`"CYDA"`, version, width, height, fps×100, frame count, largest frame),
then each frame as `uint32 length` + baseline JPEG. All little-endian.
Version 2 (with sound): bytes 20-22 hold the sample rate and format (8-bit mono), and each frame is
`uint32 jpeg length`, `uint32 sound length`, the JPEG, then that frame's sound.
A slideshow is the same format at a low frame rate (e.g. 0.2 fps = 5 s per photo).

## License

MIT, see [LICENSE](LICENSE).
