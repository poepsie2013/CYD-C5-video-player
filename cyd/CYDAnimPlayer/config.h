#pragma once
// ===================== CYD Anim Player settings =====================

// Which board?  1 = ESP32-C5 CYD (RockBase NM-CYD-C5)
//               0 = classic CYD (ESP32-2432S028R)
#define BOARD_C5 1

#if BOARD_C5
// ---------- ESP32-C5 CYD: screen, SD card and touch share ONE SPI bus ----------
#define USE_ST7789   1
#define TFT_INVERT   0           // 1 if colors look like a photo negative (green shows purple)
#define TFT_BGR      0           // 1 if red and blue are swapped (red shows blue)
#define SPI_SCLK     6
#define SPI_MOSI     7
#define SPI_MISO     2
#define TFT_CS       23
#define TFT_DC       24
#define TFT_RST      -1          // tied to the board's EN/reset
#define TFT_BL       25          // backlight
#define SD_CS        10
#define TOUCH_CS     1           // XPT2046 on the shared bus (read by polling)
#define BTN_NEXT     28          // BOOT button
#define TFT_SPI_HZ   80000000    // faster = less tearing; lower to 40000000 if the picture glitches
#define SD_SPI_HZ    20000000    // lower to 10000000 if the SD card fails to mount

#else
// ---------- classic CYD: screen on HSPI, SD card on VSPI ----------
#define USE_ST7789   0           // 1 for the "2 USB" version
#define TFT_INVERT   0
#define TFT_BGR      0           // only used with ST7789
#define TFT_SCLK     14
#define TFT_MOSI     13
#define TFT_MISO     12
#define TFT_CS       15
#define TFT_DC       2
#define TFT_RST      -1
#define TFT_BL       21
#define SD_SCLK      18
#define SD_MISO      19
#define SD_MOSI      23
#define SD_CS        5
#define TOUCH_IRQ    36          // XPT2046 IRQ (LOW when touched)
#define TOUCH_CLK    25          // touch has its own pins on the classic CYD
#define TOUCH_MOSI   32
#define TOUCH_MISO   39
#define TOUCH_CS     33
#define BTN_NEXT     0           // BOOT button
#define TFT_SPI_HZ   40000000
#define SD_SPI_HZ    25000000
#endif

// ---------- storage ----------
#define USE_FLASH_FS 0           // 1 = read anim/ from the flash (LittleFS) instead of an SD card

// ---------- screen ----------
#define SCREEN_FLIP  1           // 1 = turn the picture 180 degrees (upside down)

// ---------- playback ----------
#define ANIM_ROOT    "/anim"     // SD card: /anim/vid = videos, /anim/photo = photos (made automatically)
#define REPEAT_EACH  3           // play each animation this many times, then the next
#define PHOTO_SECONDS 8          // how long a .jpg photo stays on screen
#define MJPEG_FPS    15          // speed for .mjpeg videos (a name like cat_24fps.mjpeg overrides it)
#define BRIGHTNESS   255         // 0-255
#define SHOW_FPS     0           // 1 = show real fps in the corner

// ---------- sound ----------
#define SOUND        1           // 0 = never play sound
#define AUDIO_PIN    26          // speaker amplifier input
#define VOLUME       80          // 0-100

// ---------- WiFi upload ----------
// Normally you set your WiFi on the CYD's own web page (see README).
// On first start (or if your WiFi can't be reached) the CYD makes its own
// WiFi network AP_NAME; join it and open http://192.168.4.1
#define WIFI_SSID    ""          // optional default WiFi name
#define WIFI_PASS    ""          // optional default WiFi password
#define AP_NAME      "CYD-Anim"
#define AP_PASS      "cydanim123" // at least 8 characters
#define HOSTNAME     "cyd-anim"  // -> http://cyd-anim.local
#define DISCOVERY_PORT 4210      // the PC app finds the CYD on this UDP port
