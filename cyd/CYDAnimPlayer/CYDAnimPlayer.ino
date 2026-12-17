/*
  CYD Anim Player
  Plays .cyda animations (made with the PC app "CYD Anim Maker") and shows .jpg photos
  from the SD card. Files can be sent over WiFi from the PC app or the CYD's web page.

  Libraries (Arduino IDE > Library Manager):
    - GFX Library for Arduino  (by Moon On Our Nation)
    - JPEGDEC                  (by Larry Bank)
  Board package: esp32 by Espressif, version 3.3.5 or newer
  Board:  ESP32-C5 CYD -> "ESP32C5 Dev Module"   (USB CDC On Boot: Enabled,
                                                  Partition Scheme: Huge APP)
          classic CYD  -> "ESP32 Dev Module"      (Partition Scheme: Huge APP)
  Pick the board in config.h.

  Controls: BOOT button or tap the screen = next file.
*/
#include <SPI.h>
#include <SD.h>
#include <WiFi.h>
#include <WebServer.h>
#include <ESPmDNS.h>
#include <WiFiUdp.h>
#include <Preferences.h>
#include <vector>
#include <algorithm>
#include <Arduino_GFX_Library.h>
#include <JPEGDEC.h>
#undef INTELSHORT  // both decoders define these helpers; the sketch doesn't use them
#undef INTELLONG
#undef MOTOSHORT
#undef MOTOLONG
#include <PNGdec.h>  // build with -DPNG_MAX_BUFFERED_PIXELS=32770 for PNGs up to 4096 px wide (see README)
#include "config.h"
#ifndef USE_FLASH_FS
#define USE_FLASH_FS 0
#endif
#if USE_FLASH_FS
// files live in the flash's LittleFS partition instead of on an SD card (boards without SD, emulator)
#include <LittleFS.h>
#define SD LittleFS
#define SD_BEGIN() LittleFS.begin(true)
#else
#define SD_BEGIN() SD.begin(SD_CS, sdSPI, SD_SPI_HZ)
#endif
#if SOUND
#include <driver/i2s_pdm.h>
#endif

// ------------------------------------------------------------- display + SD bus
#if BOARD_C5
// one shared bus for screen, SD card and touch
SPIClass& sdSPI = SPI;
Arduino_DataBus* bus = new Arduino_HWSPI(TFT_DC, TFT_CS, SPI_SCLK, SPI_MOSI, SPI_MISO, &SPI, true);
#else
SPIClass tftSPI(HSPI);
SPIClass sdSPI(VSPI);
Arduino_DataBus* bus = new Arduino_HWSPI(TFT_DC, TFT_CS, TFT_SCLK, TFT_MOSI, TFT_MISO, &tftSPI, false);
#endif

#if USE_ST7789
Arduino_TFT* gfx = new Arduino_ST7789(bus, TFT_RST, 0, TFT_INVERT, 240, 320);
#else
Arduino_TFT* gfx = new Arduino_ILI9341(bus, TFT_RST, 0, TFT_INVERT);
#endif

JPEGDEC jpeg;
// thumbnail for the file list (defined up here so Arduino's automatic prototypes can use it)
const int TH_W = 40, TH_H = 30;
struct Thumb {
  String path;
  uint16_t* px;
  bool ok;
};

// The PNG decoder is ~70 KB, so it is made only while a PNG is open (a fixed global
// doesn't fit in the classic CYD's RAM). pngGet() returns nullptr when memory is short.
PNG* pngDec = nullptr;
PNG* pngGet() {
  if (!pngDec) {
    if (psramFound()) {
      void* mem = ps_malloc(sizeof(PNG));
      if (mem) pngDec = new (mem) PNG();
    } else {
      pngDec = new (std::nothrow) PNG();
    }
  }
  return pngDec;
}
void pngFree() {  // keep it in PSRAM; give the RAM back on boards without
  if (pngDec && !psramFound()) {
    delete pngDec;
    pngDec = nullptr;
  }
}
#define png (*pngDec)

// ------------------------------------------------------------- .cyda format
struct __attribute__((packed)) CydaHeader {
  char magic[4];       // "CYDA"
  uint16_t version;
  uint16_t width;
  uint16_t height;
  uint16_t fps100;     // fps * 100
  uint32_t frames;
  uint32_t biggest;    // largest JPEG in bytes
  uint16_t audioRate;  // version 2: sample rate, 0 = no sound
  uint8_t audioFmt;    // 1 = 8-bit unsigned mono
  uint8_t reserved[9];
};


// ------------------------------------------------------------- sound
// PDM output on AUDIO_PIN, fed by DMA from a ring buffer. The amplifier's input filter turns it into sound.
#if SOUND
i2s_chan_handle_t txChan = nullptr;
uint32_t audioRate = 0;
bool audioOn = false;
const size_t RING = 16384;  // samples
int16_t* ring = nullptr;
size_t rHead = 0, rCount = 0;

bool audioBegin(uint32_t rate) {
  if (!ring) ring = (int16_t*)malloc(RING * sizeof(int16_t));
  if (!ring) return false;
  rHead = rCount = 0;
  if (txChan && audioOn) {
    i2s_channel_disable(txChan);
    audioOn = false;
  }
  if (txChan && rate != audioRate) {
    i2s_del_channel(txChan);
    txChan = nullptr;
  }
  if (txChan) return true;
  i2s_chan_config_t cc = I2S_CHANNEL_DEFAULT_CONFIG(I2S_NUM_0, I2S_ROLE_MASTER);
  cc.dma_desc_num = 8;
  cc.dma_frame_num = 480;
  cc.auto_clear = true;  // silence instead of noise if we ever fall behind
  if (i2s_new_channel(&cc, &txChan, nullptr) != ESP_OK) {
    txChan = nullptr;
    return false;
  }
  i2s_pdm_tx_config_t pc = {
      .clk_cfg = I2S_PDM_TX_CLK_DEFAULT_CONFIG(rate),
#if SOC_I2S_HW_VERSION_2
      .slot_cfg = I2S_PDM_TX_SLOT_DAC_DEFAULT_CONFIG(I2S_DATA_BIT_WIDTH_16BIT, I2S_SLOT_MODE_MONO),
#else
      .slot_cfg = I2S_PDM_TX_SLOT_DEFAULT_CONFIG(I2S_DATA_BIT_WIDTH_16BIT, I2S_SLOT_MODE_MONO),
#endif
      .gpio_cfg = {
          .clk = I2S_GPIO_UNUSED,
          .dout = (gpio_num_t)AUDIO_PIN,
#if SOC_I2S_PDM_MAX_TX_LINES > 1
          .dout2 = I2S_GPIO_UNUSED,
#endif
          .invert_flags = {.clk_inv = false},
      },
  };
  if (i2s_channel_init_pdm_tx_mode(txChan, &pc) != ESP_OK) {
    i2s_del_channel(txChan);
    txChan = nullptr;
    Serial.println("Sound: PDM init failed");
    return false;
  }
  audioRate = rate;
  return true;
}

void audioPush(const uint8_t* d, size_t n) {
  for (size_t i = 0; i < n && rCount < RING; i++, rCount++)
    ring[(rHead + rCount) % RING] = (int16_t)(((int)d[i] - 128) * 256 * VOLUME / 100);
}

// move what fits from the ring buffer into DMA (never waits)
void audioPump() {
  if (!audioOn) return;
  while (rCount) {
    size_t chunk = min(rCount, RING - rHead), w = 0;
    i2s_channel_write(txChan, ring + rHead, chunk * 2, &w, 0);
    w /= 2;
    if (!w) break;
    rHead = (rHead + w) % RING;
    rCount -= w;
  }
}

// preload what is buffered, then start the output
void audioStart() {
  if (!txChan || audioOn) return;
  while (rCount) {
    size_t chunk = min(rCount, RING - rHead), w = 0;
    if (i2s_channel_preload_data(txChan, ring + rHead, chunk * 2, &w) != ESP_OK) break;
    w /= 2;
    if (!w) break;
    rHead = (rHead + w) % RING;
    rCount -= w;
  }
  audioOn = i2s_channel_enable(txChan) == ESP_OK;
}

void audioStop() {
  if (txChan && audioOn) i2s_channel_disable(txChan);
  audioOn = false;
  rHead = rCount = 0;
}

void audioFinish() {  // let the last bit play out
  uint32_t t = millis();
  while (audioOn && rCount && millis() - t < 1500) {
    audioPump();
    delay(2);
  }
  if (audioOn) delay(260);  // what is still queued in DMA
  audioStop();
}
#else
void audioPump() {}
void audioStop() {}
#endif

enum { PLAY_DONE, PLAY_NEXT, PLAY_STOP, PLAY_MENU, PLAY_HOME };  // MENU = back to the list, HOME = start menu
enum Mode { M_MENU, M_VID, M_PHOTO, M_WIFI };
Mode mode = M_MENU;
bool inList = false;  // Videos/Photos: showing the file list (true) or playing (false)
int listTop = 0, listSel = 0;

std::vector<String> files;
size_t current = 0;
uint8_t* jpgBuf = nullptr;
size_t jpgBufSize = 0;
String nowPlaying;

// ------------------------------------------------------------- network state
WebServer server(80);
WiFiUDP udp;
Preferences prefs;
bool netOn = false, apMode = false;
String ipText;
String staSsid, staPass;          // saved WiFi (retried in the background while in setup mode)
bool staTrying = false;
bool forcedAP = false;            // setup WiFi switched on from the WiFi screen
uint32_t staLastTry = 0, staTryStart = 0;
bool interrupt = false;           // stop what's playing (new file, delete, play request)
String playRequest;               // file to jump to after the interrupt
std::vector<String> pending;      // SD changes done when no file is open

// ------------------------------------------------------------- helpers
// SD layout: /anim/vid (videos) and /anim/photo (photos)
const char* const DIRS[] = {"vid", "photo"};

String dirPath(const String& dir) { return String(ANIM_ROOT) + "/" + dir + "/"; }

String safeDir(const String& d) { return d == "photo" ? "photo" : "vid"; }

String relName(const String& path) {  // "/anim/vid/x.cyda" -> "vid/x.cyda"
  return path.substring(strlen(ANIM_ROOT) + 1);
}

bool isPhoto(const String& p) {
  String l = p;
  l.toLowerCase();
  return l.endsWith(".jpg") || l.endsWith(".jpeg") || l.endsWith(".png");
}

bool isMjpeg(const String& p) {
  String l = p;
  l.toLowerCase();
  return l.endsWith(".mjpeg") || l.endsWith(".mjpg");
}

bool isMedia(const String& p) {
  String l = p;
  l.toLowerCase();
  return l.endsWith(".cyda") || isPhoto(l) || isMjpeg(l);
}

// end of the first JPEG in buf (just after FF D9), or 0 if it isn't complete
size_t jpegEnd(const uint8_t* buf, size_t len) {
  for (size_t i = 2; i + 1 < len; i++)
    if (buf[i] == 0xFF && buf[i + 1] == 0xD9) return i + 2;
  return 0;
}

void setRotation(uint8_t r) {
#if SCREEN_FLIP
  r = (r + 2) & 3;
#endif
  gfx->setRotation(r);
#if USE_ST7789 && TFT_BGR
  // this panel uses BGR color order: rewrite MADCTL with the BGR bit set
  static const uint8_t madctl[4] = {0x00, 0x60, 0xC0, 0xA0};
  bus->beginWrite();
  bus->writeC8D8(0x36, madctl[r & 3] | 0x08);
  bus->endWrite();
#endif
}

void centerText(const char* s, int y, uint8_t size, uint16_t color) {
  int16_t x1, y1;
  uint16_t w, h;
  gfx->setTextSize(size);
  gfx->setTextColor(color);
  gfx->getTextBounds(s, 0, 0, &x1, &y1, &w, &h);
  gfx->setCursor(max(0, (gfx->width() - (int)w) / 2), y);
  gfx->print(s);
}

void message(const char* line1, const char* line2 = "", const char* line3 = "");
void message(const char* line1, const char* line2, const char* line3) {
  setRotation(1);
  gfx->fillScreen(RGB565_BLACK);
  int mid = gfx->height() / 2;
  centerText(line1, mid - 34, 2, RGB565_YELLOW);
  centerText(line2, mid, 1, RGB565_WHITE);
  centerText(line3, mid + 16, 1, RGB565_WHITE);
}

extern Preferences prefs;

// ------------------------------------------------------------- touch + buttons
// XPT2046 resistive touch. Raw readings become screen positions through a one-time calibration
// (saved in flash). Positions are in the menu's landscape frame (320x240).
#if BOARD_C5
void touchBegin() {
  SPI.beginTransaction(SPISettings(2000000, MSBFIRST, SPI_MODE0));
  digitalWrite(TOUCH_CS, LOW);
}
void touchEnd() {
  digitalWrite(TOUCH_CS, HIGH);
  SPI.endTransaction();
}
uint16_t touchCmd(uint8_t cmd) {
  SPI.transfer(cmd);
  return SPI.transfer16(0) >> 3;
}
#else
// classic CYD: touch has its own pins, driven in software
void touchBegin() { digitalWrite(TOUCH_CS, LOW); }
void touchEnd() { digitalWrite(TOUCH_CS, HIGH); }
uint16_t touchCmd(uint8_t cmd) {
  for (int b = 7; b >= 0; b--) {
    digitalWrite(TOUCH_MOSI, (cmd >> b) & 1);
    digitalWrite(TOUCH_CLK, HIGH);
    digitalWrite(TOUCH_CLK, LOW);
  }
  digitalWrite(TOUCH_MOSI, LOW);
  uint16_t v = 0;
  for (int b = 0; b < 16; b++) {
    digitalWrite(TOUCH_CLK, HIGH);
    v = (v << 1) | digitalRead(TOUCH_MISO);
    digitalWrite(TOUCH_CLK, LOW);
  }
  return v >> 3;
}
#endif

bool touchRaw(int& rx, int& ry) {
  touchBegin();
  int z1 = touchCmd(0xB1), z2 = touchCmd(0xC1);
  int z = z1 + 4095 - z2;
  bool down = z1 > 20 && z > 400 && z < 4095;
  if (down) {
    touchCmd(0xD1);  // first reading after switching channels is noisy
    long sx = 0, sy = 0;
    for (int k = 0; k < 4; k++) {
      sx += touchCmd(0xD1);
      sy += touchCmd(0x91);
    }
    rx = sx / 4;
    ry = sy / 4;
  }
  touchCmd(0x90);  // power down with pen IRQ enabled
  touchEnd();
  return down;
}

struct Cal {
  uint8_t ok, swap;
  float ax, bx, ay, by;
} cal = {0, 0, 0, 0, 0, 0};

bool touchXY(int& x, int& y) {
  int rx = 0, ry = 0;
  if (!touchRaw(rx, ry)) return false;
  if (!cal.ok) {
    x = y = -1;
    return true;
  }
  int a = cal.swap ? ry : rx, b = cal.swap ? rx : ry;
  x = constrain((int)(cal.ax * a + cal.bx), 0, 319);
  y = constrain((int)(cal.ay * b + cal.by), 0, 239);
  return true;
}

enum { EV_NONE, EV_TAP, EV_HOLD };
int evX = -1, evY = -1;  // where the last tap/hold was; -1 = BOOT button

// short press = EV_TAP (on release), press for 0.8 s = EV_HOLD (once)
int pollInput() {
  static uint32_t lastPoll = 0, downAt = 0;
  static bool down = false, held = false, byTouch = false;
  static int lx = -1, ly = -1, upCount = 0;
  if (millis() - lastPoll < 25) return EV_NONE;  // don't hog the bus
  lastPoll = millis();
  int x = -1, y = -1;
  bool t = touchXY(x, y);
  bool b = digitalRead(BTN_NEXT) == LOW;
  if (t || b) {
    upCount = 0;
    if (!down) {
      down = true;
      held = false;
      byTouch = t;
      downAt = millis();
    }
    if (t) {
      lx = x;
      ly = y;
    }
    if (!held && millis() - downAt > 800) {
      held = true;
      evX = byTouch ? lx : -1;
      evY = byTouch ? ly : -1;
      return EV_HOLD;
    }
    return EV_NONE;
  }
  if (down && ++upCount >= 2) {  // released (2 quiet reads, resistive touch can flicker)
    down = false;
    if (!held && millis() - downAt > 40) {
      evX = byTouch ? lx : -1;
      evY = byTouch ? ly : -1;
      return EV_TAP;
    }
  }
  return EV_NONE;
}

void drawCross(int x, int y, uint16_t c) {
  gfx->drawFastHLine(x - 12, y, 25, c);
  gfx->drawFastVLine(x, y - 12, 25, c);
  gfx->drawCircle(x, y, 5, c);
}

// one tap, averaged raw position while the finger is down
bool waitRawTap(int& rx, int& ry) {
  int x, y;
  while (!touchRaw(x, y)) delay(10);
  uint32_t t = millis();
  long sx = 0, sy = 0, n = 0;
  int up = 0;
  while (up < 3) {
    if (touchRaw(x, y)) {
      up = 0;
      if (millis() - t > 60) {
        sx += x;
        sy += y;
        n++;
      }
    } else {
      up++;
    }
    delay(10);
  }
  if (n < 3) return false;
  rx = sx / n;
  ry = sy / n;
  return true;
}

void message(const char* line1, const char* line2, const char* line3);

void calibrate() {
  setRotation(1);
  const int W = gfx->width(), H = gfx->height(), M = 30;
  const int px[3] = {M, W - M, M}, py[3] = {M, M, H - M};
  while (true) {
    int rx[3], ry[3];
    for (int i = 0; i < 3; i++) {
      gfx->fillScreen(RGB565_BLACK);
      centerText("Touch setup", H / 2 - 22, 2, RGB565_YELLOW);
      centerText("Tap the cross (3 times in total)", H / 2 + 4, 1, RGB565_WHITE);
      drawCross(px[i], py[i], RGB565_CYAN);
      while (!waitRawTap(rx[i], ry[i])) {
      }
      drawCross(px[i], py[i], RGB565_GREEN);
      delay(300);
    }
    bool swap = abs(ry[1] - ry[0]) > abs(rx[1] - rx[0]);  // which raw axis moved left->right?
    int a0 = swap ? ry[0] : rx[0], a1 = swap ? ry[1] : rx[1];
    int b0 = swap ? rx[0] : ry[0], b2 = swap ? rx[2] : ry[2];
    if (abs(a1 - a0) < 300 || abs(b2 - b0) < 300) {
      message("Try again", "Tap each cross firmly, right on the middle", "");
      delay(1800);
      continue;
    }
    cal.swap = swap;
    cal.ax = float(px[1] - px[0]) / (a1 - a0);
    cal.bx = px[0] - cal.ax * a0;
    cal.ay = float(py[2] - py[0]) / (b2 - b0);
    cal.by = py[0] - cal.ay * b0;
    cal.ok = 1;
    prefs.putBytes("cal", &cal, sizeof(cal));
    message("Touch is set up", "", "");
    delay(800);
    return;
  }
}

// calls fn(dirName, fileName, size) for every video/photo on the card
template <typename F>
void forEachFile(F fn) {
  for (const char* d : DIRS) {
    File dir = SD.open(String(ANIM_ROOT) + "/" + d);
    if (!dir) continue;
    for (File f = dir.openNextFile(); f; f = dir.openNextFile()) {
      String name = f.name();
      int slash = name.lastIndexOf('/');
      if (slash >= 0) name = name.substring(slash + 1);
      if (!f.isDirectory() && !name.startsWith(".") && !name.startsWith("_") && isMedia(name))
        fn(String(d), name, (uint32_t)f.size());
      f.close();
    }
    dir.close();
  }
}

void makeFolders() {
  SD.mkdir(ANIM_ROOT);
  for (const char* d : DIRS) SD.mkdir(String(ANIM_ROOT) + "/" + d);
}

const char* modeDir() { return mode == M_PHOTO ? "photo" : "vid"; }

void scanSD() {  // files of the folder that belongs to the current mode
  files.clear();
  String want = modeDir();
  forEachFile([&](const String& d, const String& name, uint32_t) {
    if (d == want) files.push_back(dirPath(d) + name);
  });
  std::sort(files.begin(), files.end());
}

int countFiles(const char* dir) {
  int n = 0;
  forEachFile([&](const String& d, const String&, uint32_t) {
    if (d == dir) n++;
  });
  return n;
}

bool ensureBuffer(size_t need) {
  if (need <= jpgBufSize) return true;
  free(jpgBuf);
  jpgBufSize = 0;
  jpgBuf = (uint8_t*)(psramFound() ? ps_malloc(need) : malloc(need));
  if (!jpgBuf) return false;
  jpgBufSize = need;
  return true;
}

int drawMCU(JPEGDRAW* d) {
  gfx->draw16bitBeRGBBitmap(d->x, d->y, d->pPixels, d->iWidth, d->iHeight);
  return 1;
}

// Video frames are decoded into this buffer first and then sent to the screen in one go,
// so you never see half an old and half a new frame being drawn.
uint16_t* fb = nullptr;
int fbW = 0, fbH = 0;

bool ensureFB(int w, int h) {
  if (fb && fbW == w && fbH == h) return true;
  free(fb);
  fb = nullptr;
  fbW = fbH = 0;
  size_t n = (size_t)w * h * 2;
  fb = (uint16_t*)(psramFound() ? ps_malloc(n) : malloc(n));
  if (!fb) return false;
  fbW = w;
  fbH = h;
  return true;
}

int drawMCUtoFB(JPEGDRAW* d) {
  int w = min((int)d->iWidth, fbW - d->x);
  for (int r = 0; r < d->iHeight && d->y + r < fbH; r++)
    if (w > 0) memcpy(fb + (d->y + r) * fbW + d->x, d->pPixels + r * d->iWidth, w * 2);
  return 1;
}

// ---- PNG: decoded line by line; big images are shrunk by skipping lines/pixels
uint16_t* pngLine = nullptr;
int pngLineCap = 0;
int pStep = 1, pOffX = 0, pOffY = 0;

bool ensurePngLine(int w) {
  if (w <= pngLineCap) return true;
  free(pngLine);
  pngLine = (uint16_t*)(psramFound() ? ps_malloc(w * 2) : malloc(w * 2));
  pngLineCap = pngLine ? w : 0;
  return pngLine != nullptr;
}

int pngToScreen(PNGDRAW* d) {
  if (d->y % pStep) return 1;
  int y = d->y / pStep + pOffY;
  if (y < 0 || y >= gfx->height() || !ensurePngLine(d->iWidth)) return 1;
  png.getLineAsRGB565(d, pngLine, PNG_RGB565_BIG_ENDIAN, 0x00000000);
  int ow = d->iWidth / pStep;
  if (pStep > 1)
    for (int i = 0; i < ow; i++) pngLine[i] = pngLine[i * pStep];
  gfx->draw16bitBeRGBBitmap(pOffX, y, pngLine, ow, 1);
  return 1;
}

// ---- thumbnails for the file list (40x30, kept in memory once made; struct Thumb is at the top)
std::vector<Thumb> thumbs;
uint16_t* tpx = nullptr;  // thumbnail being made
int tOffX = 0, tOffY = 0, tStep = 1;

void clearThumbs() {
  for (auto& t : thumbs) free(t.px);
  thumbs.clear();
}

int jpegToThumb(JPEGDRAW* d) {
  for (int r = 0; r < d->iHeight; r++) {
    int ty = d->y + r + tOffY;
    if (ty < 0 || ty >= TH_H) continue;
    for (int c = 0; c < d->iWidth; c++) {
      int tx = d->x + c + tOffX;
      if (tx >= 0 && tx < TH_W) tpx[ty * TH_W + tx] = d->pPixels[r * d->iWidth + c];
    }
  }
  return 1;
}

int pngToThumb(PNGDRAW* d) {
  if (d->y % tStep) return 1;
  int ty = d->y / tStep + tOffY;
  if (ty < 0 || ty >= TH_H || !ensurePngLine(d->iWidth)) return 1;
  png.getLineAsRGB565(d, pngLine, PNG_RGB565_BIG_ENDIAN, 0x00000000);
  for (int tx = 0; tx < TH_W; tx++) {
    int sx = (tx - tOffX) * tStep;
    if (sx >= 0 && sx < d->iWidth) tpx[ty * TH_W + tx] = pngLine[sx];
  }
  return 1;
}

bool thumbFromJpeg(uint8_t* buf, size_t len) {
  if (!jpeg.openRAM(buf, len, jpegToThumb)) return false;
  if (jpeg.getJPEGType() == JPEG_MODE_PROGRESSIVE) {
    jpeg.close();
    return false;
  }
  int w = jpeg.getWidth(), h = jpeg.getHeight(), s = 1;
  while ((w / s > TH_W || h / s > TH_H) && s < 8) s *= 2;
  tOffX = (TH_W - w / s) / 2;  // negative = crop the middle
  tOffY = (TH_H - h / s) / 2;
  jpeg.setPixelType(RGB565_BIG_ENDIAN);
  bool ok = jpeg.decode(0, 0, s == 2 ? JPEG_SCALE_HALF : s == 4 ? JPEG_SCALE_QUARTER : s == 8 ? JPEG_SCALE_EIGHTH : 0);
  jpeg.close();
  return ok;
}

bool thumbFromPng(uint8_t* buf, size_t len) {
  if (!pngGet()) return false;
  if (png.openRAM(buf, len, pngToThumb) != PNG_SUCCESS) {
    pngFree();
    return false;
  }
  int w = png.getWidth(), h = png.getHeight();
  tStep = max(1, max((w + TH_W - 1) / TH_W, (h + TH_H - 1) / TH_H));
  tOffX = (TH_W - w / tStep) / 2;
  tOffY = (TH_H - h / tStep) / 2;
  bool ok = png.decode(nullptr, 0) == PNG_SUCCESS;
  png.close();
  pngFree();
  return ok;
}

bool ensureBuffer(size_t need);

bool makeThumb(const String& path) {
  File f = SD.open(path);
  if (!f) return false;
  String l = path;
  l.toLowerCase();
  size_t len = 0;
  if (l.endsWith(".cyda")) {  // first frame of the animation
    CydaHeader h;
    uint32_t alen;
    if (f.read((uint8_t*)&h, sizeof(h)) != sizeof(h) || memcmp(h.magic, "CYDA", 4) != 0 ||
        f.read((uint8_t*)&len, 4) != 4 || (h.version >= 2 && f.read((uint8_t*)&alen, 4) != 4)) {
      f.close();
      return false;
    }
  } else if (isMjpeg(path)) {  // first frame: read a piece and find where it ends
    size_t maxChunk = min((size_t)f.size(), (size_t)(psramFound() ? 512 * 1024 : 96 * 1024));
    size_t chunk = min(maxChunk, (size_t)65536), got = 0;
    if (!chunk || !ensureBuffer(maxChunk)) {
      f.close();
      return false;
    }
    while (true) {  // 64 KB first (enough for small frames), more only if needed
      got += f.read(jpgBuf + got, chunk - got);
      len = jpegEnd(jpgBuf, got);
      if (len || chunk == maxChunk) break;
      chunk = maxChunk;
    }
    f.close();
    return len && thumbFromJpeg(jpgBuf, len);
  } else {
    len = f.size();
  }
  size_t limit = psramFound() ? 3 * 1024 * 1024 : 180 * 1024;
  if (!len || len > limit || !ensureBuffer(len) || f.read(jpgBuf, len) != len) {
    f.close();
    return false;
  }
  f.close();
  return l.endsWith(".png") ? thumbFromPng(jpgBuf, len) : thumbFromJpeg(jpgBuf, len);
}

const Thumb* getThumb(const String& path) {
  for (auto& t : thumbs)
    if (t.path == path) return &t;
  if (thumbs.size() >= 48) clearThumbs();
  Thumb t{path, (uint16_t*)(psramFound() ? ps_malloc(TH_W * TH_H * 2) : malloc(TH_W * TH_H * 2)), false};
  if (!t.px) return nullptr;
  memset(t.px, 0, TH_W * TH_H * 2);
  tpx = t.px;
  t.ok = makeThumb(path);
  thumbs.push_back(t);
  return &thumbs.back();
}

// ------------------------------------------------------------- web server
void service();

String cleanName(String n) {
  int s = max(n.lastIndexOf('/'), n.lastIndexOf('\\'));
  if (s >= 0) n = n.substring(s + 1);
  String out;
  for (size_t i = 0; i < n.length() && out.length() < 48; i++) {
    char c = n[i];
    if (isalnum((unsigned char)c) || c == '-' || c == '_' || c == '.') out += c;
    else if (c == ' ') out += '_';
  }
  if (out.startsWith(".") || !isMedia(out)) return "";
  return out;
}

String jsonEsc(const String& s) {
  String o;
  for (size_t i = 0; i < s.length(); i++) {
    char c = s[i];
    if (c == '"' || c == '\\') o += '\\';
    if ((unsigned char)c >= 32) o += c;
  }
  return o;
}

static const char PAGE[] PROGMEM = R"HTML(<!DOCTYPE html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>CYD Anim</title>
<style>body{font-family:Segoe UI,Arial,sans-serif;background:#161616;color:#ddd;margin:0;padding:16px;max-width:640px}
h1{font-size:20px}h2{font-size:15px;color:#aaa;margin-top:24px}.card{background:#262626;border:1px solid #3c3c3c;padding:12px;border-radius:6px}
table{width:100%;border-collapse:collapse}td{padding:5px;border-bottom:1px solid #333}
button,input{background:#383838;color:#ddd;border:1px solid #4a4a4a;padding:6px 10px;border-radius:4px}
.p{color:#35a7d6}progress{width:100%}small{color:#888}</style></head><body>
<h1>CYD Anim</h1>
<div class="card"><h2 style="margin-top:0">Files on the SD card</h2><table id="t"></table></div>
<h2>Upload (.cyda, .mjpeg, .jpg or .png)</h2><div class="card"><input type="file" id="f" multiple accept=".cyda,.jpg,.jpeg,.png,.mjpeg,.mjpg">
<select id="d"><option value="">auto folder</option><option value="vid">anim/vid</option><option value="photo">anim/photo</option></select>
<button onclick="up()">Upload</button><p><progress id="pr" value="0" max="1"></progress></p><div id="s"></div></div>
<h2>WiFi</h2><div class="card">
<p><small>Use home WiFi or your PC's / phone's hotspot (password only).
School or work WiFi like eduroam does not work.</small></p>
<button onclick="scan()">Scan for WiFi</button><div id="nets"></div>
<form method="POST" action="/wifi">
<p>WiFi name<br><input name="ssid" id="ssid" required></p><p>Password<br><input name="pass" type="password"></p>
<button>Save and restart</button></form><p><small id="w"></small></p>
<p><a href="/forget" style="color:#888">Forget WiFi</a></p></div>
<script>
function kb(n){return n>1048576?(n/1048576).toFixed(1)+' MB':(n/1024).toFixed(0)+' KB'}
function load(){fetch('/info').then(r=>r.json()).then(j=>{let h='';
j.files.forEach(f=>{let r=f.dir+'/'+f.name,p=j.playing==r;h+='<tr><td'+(p?' class="p"':'')+'>'+r+'</td><td>'+kb(f.size)+
'</td><td><button onclick="cmd(\'play\',\''+r+'\')">Play</button> <button onclick="if(confirm(\'Delete '+r+'?\'))cmd(\'delete\',\''+r+'\')">Delete</button></td></tr>'});
document.getElementById('t').innerHTML=h||'<tr><td>No files yet</td></tr>';
document.getElementById('w').textContent=j.ap?'Not connected to your WiFi (setup mode).':'Connected, IP '+j.ip;})}
function scan(){let n=document.getElementById('nets');n.textContent='Scanning...';
fetch('/scan').then(r=>r.json()).then(l=>{n.innerHTML='';l.forEach(w=>{let b=document.createElement('button');
b.style.margin='4px 4px 0 0';b.textContent=w.ssid+(w.ent?' (not supported)':'');b.disabled=w.ent;
b.onclick=()=>{document.getElementById('ssid').value=w.ssid};n.appendChild(b)});if(!l.length)n.textContent='None found'})}
function cmd(c,r){let [d,n]=r.split('/');fetch('/'+c+'?dir='+d+'&name='+encodeURIComponent(n)).then(()=>setTimeout(load,800))}
async function up(){let fs=document.getElementById('f').files,s=document.getElementById('s'),pr=document.getElementById('pr');
for(let i=0;i<fs.length;i++){s.textContent='Sending '+fs[i].name+' ('+(i+1)+'/'+fs.length+')';
await new Promise((ok,bad)=>{let x=new XMLHttpRequest(),d=new FormData();d.append('file',fs[i]);
x.upload.onprogress=e=>pr.value=e.loaded/e.total;x.onload=()=>x.status==200?ok():bad(x.responseText);x.onerror=bad;
x.open('POST','/upload?dir='+document.getElementById('d').value);x.send(d)}).catch(e=>s.textContent='Failed: '+e)}
s.textContent='Done';load()}
load();setInterval(load,5000);
</script></body></html>)HTML";

File upFile;
String upTmp, upFinal;
size_t upBytes = 0, upLen = 0;
bool upOk = false;
uint8_t* upBuf = nullptr;
const size_t UPBUF = 16384;
uint32_t upDraw = 0;

void upFlush() {
  if (upLen && upFile && upFile.write(upBuf, upLen) != upLen) upOk = false;
  upLen = 0;
}

void handleUpload() {
  HTTPUpload& u = server.upload();
  if (u.status == UPLOAD_FILE_START) {
    String name = cleanName(u.filename);
    upOk = name.length() > 0;
    if (!upOk) return;
    if (!upBuf) upBuf = (uint8_t*)malloc(UPBUF);
    String d = server.arg("dir");
    if (d != "vid" && d != "photo") d = isPhoto(name) ? "photo" : "vid";
    makeFolders();
    upFinal = dirPath(d) + name;
    upTmp = String(ANIM_ROOT) + "/_upload.tmp";
    SD.remove(upTmp);
    upFile = SD.open(upTmp, FILE_WRITE);
    upOk = upFile && upBuf;
    upBytes = upLen = 0;
    message("Receiving", name.c_str(), "over WiFi...");
    upDraw = millis();
  } else if (u.status == UPLOAD_FILE_WRITE) {
    if (!upOk) return;
    size_t off = 0;
    while (off < u.currentSize) {
      size_t n = min(UPBUF - upLen, u.currentSize - off);
      memcpy(upBuf + upLen, u.buf + off, n);
      upLen += n;
      off += n;
      if (upLen == UPBUF) upFlush();
    }
    upBytes += u.currentSize;
    if (millis() - upDraw > 300) {
      upDraw = millis();
      char t[32];
      snprintf(t, sizeof(t), "%u KB", (unsigned)(upBytes / 1024));
      gfx->fillRect(0, gfx->height() / 2 + 30, gfx->width(), 20, RGB565_BLACK);
      centerText(t, gfx->height() / 2 + 34, 2, RGB565_CYAN);
    }
  } else if (u.status == UPLOAD_FILE_END) {
    if (upFile) {
      upFlush();
      upFile.close();
    }
    if (upOk) {
      pending.push_back("R" + upTmp + "\t" + upFinal);  // renamed once nothing is open
      playRequest = upFinal;
    } else {
      SD.remove(upTmp);
    }
    interrupt = true;
  } else if (u.status == UPLOAD_FILE_ABORTED) {
    if (upFile) upFile.close();
    SD.remove(upTmp);
    upOk = false;
    interrupt = true;
  }
}

void handleInfo() {
  String j = "{\"name\":\"" HOSTNAME "\",\"version\":2,\"ip\":\"" + ipText + "\",\"ap\":" + (apMode ? "true" : "false") +
             ",\"playing\":\"" + jsonEsc(nowPlaying.length() ? relName(nowPlaying) : String("")) + "\",\"files\":[";
  bool first = true;
  forEachFile([&](const String& d, const String& name, uint32_t size) {
    j += String(first ? "" : ",") + "{\"dir\":\"" + d + "\",\"name\":\"" + jsonEsc(name) + "\",\"size\":" + String(size) + "}";
    first = false;
  });
  j += "]}";
  server.sendHeader("Access-Control-Allow-Origin", "*");
  server.send(200, "application/json", j);
}

void handlePlay() {
  String path = dirPath(safeDir(server.arg("dir"))) + cleanName(server.arg("name"));
  if (!SD.exists(path)) return server.send(404, "text/plain", "No such file");
  playRequest = path;
  interrupt = true;
  server.send(200, "text/plain", "OK");
}

void handleDelete() {
  String path = dirPath(safeDir(server.arg("dir"))) + cleanName(server.arg("name"));
  if (!SD.exists(path)) return server.send(404, "text/plain", "No such file");
  pending.push_back("D" + path);
  interrupt = true;
  server.send(200, "text/plain", "OK");
}

void handleScan() {
  int n = WiFi.scanNetworks();
  String j = "[";
  std::vector<String> seen;
  for (int i = 0; i < n; i++) {  // results come strongest first
    String ssid = WiFi.SSID(i);
    if (!ssid.length() || std::find(seen.begin(), seen.end(), ssid) != seen.end()) continue;
    seen.push_back(ssid);
    bool ent = WiFi.encryptionType(i) == WIFI_AUTH_WPA2_ENTERPRISE;
    j += String(seen.size() > 1 ? "," : "") + "{\"ssid\":\"" + jsonEsc(ssid) + "\",\"rssi\":" + String(WiFi.RSSI(i)) +
         ",\"ent\":" + (ent ? "true" : "false") + "}";
  }
  WiFi.scanDelete();
  j += "]";
  server.send(200, "application/json", j);
}

void handleWifi() {
  String ssid = server.arg("ssid");
  if (!ssid.length()) return server.send(400, "text/plain", "WiFi name missing");
  prefs.putString("ssid", ssid);
  prefs.putString("pass", server.arg("pass"));
  server.send(200, "text/html",
              "<body style='background:#161616;color:#ddd;font-family:Arial'><h2>Saved.</h2>"
              "<p>The CYD restarts and joins <b>" + ssid + "</b>. Its new address shows on the screen.</p></body>");
  delay(800);
  ESP.restart();
}

void handleForget() {
  prefs.remove("ssid");
  prefs.remove("pass");
  server.send(200, "text/plain", "WiFi forgotten. Restarting in setup mode.");
  delay(800);
  ESP.restart();
}

void startNetwork() {
  String ssid = prefs.getString("ssid", WIFI_SSID);
  String pass = prefs.getString("pass", WIFI_PASS);
  staSsid = ssid;
  staPass = pass;
  staLastTry = millis();
  WiFi.setHostname(HOSTNAME);
  bool ok = false;
  if (ssid.length()) {
    message("Connecting to WiFi", ssid.c_str());
    WiFi.mode(WIFI_STA);
    WiFi.begin(ssid.c_str(), pass.c_str());
    uint32_t t = millis();
    while (WiFi.status() != WL_CONNECTED && millis() - t < 15000) delay(200);
    ok = WiFi.status() == WL_CONNECTED;
  }
  if (ok) {
    WiFi.setAutoReconnect(true);
    ipText = WiFi.localIP().toString();
    apMode = false;
  } else {
    WiFi.disconnect(true);
    WiFi.mode(WIFI_AP);
    WiFi.softAP(AP_NAME, AP_PASS);
    ipText = WiFi.softAPIP().toString();
    apMode = true;
  }
  MDNS.begin(HOSTNAME);
  MDNS.addService("http", "tcp", 80);
  udp.begin(DISCOVERY_PORT);

  server.on("/", HTTP_GET, []() { server.send_P(200, "text/html", PAGE); });
  server.on("/info", HTTP_GET, handleInfo);
  server.on("/play", HTTP_GET, handlePlay);
  server.on("/delete", HTTP_GET, handleDelete);
  server.on("/wifi", HTTP_POST, handleWifi);
  server.on("/scan", HTTP_GET, handleScan);
  server.on("/forget", HTTP_GET, handleForget);
  server.on(
      "/upload", HTTP_POST,
      []() {
        server.sendHeader("Access-Control-Allow-Origin", "*");
        server.send(upOk ? 200 : 500, "text/plain", upOk ? "OK" : "Upload failed (name must end in .cyda/.mjpeg/.jpg/.png)");
      },
      handleUpload);
  server.onNotFound([]() { server.send(404, "text/plain", "Not found"); });
  server.begin();
  netOn = true;

  String url = "http://" + ipText;
  if (ok) {
    message("WiFi connected", url.c_str(), "Send files from the PC app (CYD tab)");
  } else {
    String join = String("Join WiFi \"") + AP_NAME + "\"  password " + AP_PASS;
    message(ssid.length() ? "Can't reach WiFi" : "WiFi setup", join.c_str(), "then open http://192.168.4.1");
  }
  Serial.printf("WiFi: %s  %s\n", ok ? "connected" : "setup AP", ipText.c_str());
  uint32_t t = millis();
  while (millis() - t < (ok ? 1500 : 3000)) {
    service();
    if (pollInput() != EV_NONE) break;
    delay(5);
  }
}

void startSetupAP() {
  forcedAP = true;
  staTrying = false;
  WiFi.mode(WIFI_AP);
  WiFi.softAP(AP_NAME, AP_PASS);
  ipText = WiFi.softAPIP().toString();
  apMode = true;
}

// In setup mode with a saved WiFi: try it again every 45 s (only while nobody uses the setup WiFi),
// so the CYD joins by itself once e.g. the PC's hotspot is switched on.
void wifiRetry() {
  if (!apMode || !staSsid.length() || forcedAP) return;
  if (!staTrying) {
    if (millis() - staLastTry < 45000 || WiFi.softAPgetStationNum() > 0) return;
    WiFi.mode(WIFI_AP_STA);
    WiFi.begin(staSsid.c_str(), staPass.c_str());
    staTrying = true;
    staTryStart = millis();
    return;
  }
  if (WiFi.status() == WL_CONNECTED) {
    staTrying = false;
    apMode = false;
    ipText = WiFi.localIP().toString();
    WiFi.softAPdisconnect(true);
    WiFi.mode(WIFI_STA);
    WiFi.setAutoReconnect(true);
    MDNS.end();
    MDNS.begin(HOSTNAME);
    MDNS.addService("http", "tcp", 80);
    String url = "http://" + ipText;
    Serial.printf("WiFi: connected later, %s\n", ipText.c_str());
    if (mode != M_MENU && mode != M_WIFI) {  // menu/WiFi screens redraw themselves
      message("WiFi connected", url.c_str(), "Send files from the PC app (CYD tab)");
      delay(2500);
      interrupt = true;  // restart what was playing (screen was overwritten)
    }
  } else if (millis() - staTryStart > 15000) {
    staTrying = false;
    staLastTry = millis();
    WiFi.disconnect(false);
    WiFi.mode(WIFI_AP);
  }
}

void service() {
  if (!netOn) return;
  wifiRetry();
  server.handleClient();
  int n = udp.parsePacket();
  if (n > 0) {
    char b[32];
    int l = udp.read(b, sizeof(b) - 1);
    b[max(0, l)] = 0;
    if (strncmp(b, "CYDA_DISCOVER", 13) == 0) {
      udp.beginPacket(udp.remoteIP(), udp.remotePort());
      udp.printf("CYDA %s %s", HOSTNAME, ipText.c_str());
      udp.endPacket();
    }
  }
}

// tap in the top-right corner while playing = back to the start menu
const int CORNER = 70;  // size of the corner area in pixels
bool inCorner() {
  return evX >= 320 - CORNER && evY >= 0 && evY < CORNER;
}

// keeps the web server alive; returns PLAY_STOP / PLAY_NEXT / PLAY_MENU / PLAY_HOME or -1 to keep going
int checkInput() {
  audioPump();
  service();
  if (interrupt) return PLAY_STOP;
  int e = pollInput();
  if (e == EV_TAP) return inCorner() ? PLAY_HOME : PLAY_NEXT;
  if (e == EV_HOLD) return PLAY_MENU;
  return -1;
}

void applyPending() {
  bool changed = !pending.empty();
  if (changed) clearThumbs();
  if (!pending.empty()) {
    for (auto& op : pending) {
      if (op[0] == 'D') {
        SD.remove(op.substring(1));
      } else {
        int t = op.indexOf('\t');
        String tmp = op.substring(1, t), fin = op.substring(t + 1);
        SD.remove(fin);
        SD.rename(tmp, fin);
      }
    }
    pending.clear();
  }
  if (playRequest.length()) {  // play a file that was just uploaded / picked in the app
    mode = playRequest.indexOf("/photo/") >= 0 ? M_PHOTO : M_VID;
    inList = false;
    scanSD();
    for (size_t i = 0; i < files.size(); i++)
      if (files[i] == playRequest) current = i;
    playRequest = "";
  } else if (changed && (mode == M_VID || mode == M_PHOTO)) {
    scanSD();
  }
  if (current >= files.size()) current = 0;
  interrupt = false;
}

// ------------------------------------------------------------- players
int playOnce(const String& path, bool firstLoop) {
  File f = SD.open(path);
  if (!f) return PLAY_NEXT;

  CydaHeader h;
  if (f.read((uint8_t*)&h, sizeof(h)) != sizeof(h) || memcmp(h.magic, "CYDA", 4) != 0 || h.fps100 == 0) {
    f.close();
    message("Bad file", path.c_str());
    delay(1500);
    return PLAY_NEXT;
  }
  if (!ensureBuffer(h.biggest + 64)) {
    f.close();
    message("Frame too big", "Lower quality or size in the PC app");
    delay(2000);
    return PLAY_NEXT;
  }

  // pick the orientation that fits the animation and center it
  setRotation(h.width >= h.height ? 1 : 0);
  int offX = max(0, ((int)gfx->width() - (int)h.width) / 2);
  int offY = max(0, ((int)gfx->height() - (int)h.height) / 2);
  if (firstLoop) gfx->fillScreen(RGB565_BLACK);
  bool useFB = ensureFB(h.width, h.height);

  const uint32_t frameUs = 100000000UL / h.fps100;
  const bool v2 = h.version >= 2;
#if SOUND
  bool sound = v2 && h.audioRate >= 4000 && h.audioRate <= 48000 && h.audioFmt == 1 && audioBegin(h.audioRate);
  static uint8_t* aBuf = nullptr;
  static size_t aBufSize = 0;
#else
  bool sound = false;
#endif
  uint32_t start = micros();
  uint32_t shown = 0, fpsT = millis(), fpsN = 0;
  float realFps = 0;
  int in;

  for (uint32_t i = 0; i < h.frames; i++) {
    uint32_t len, alen = 0;
    if (f.read((uint8_t*)&len, 4) != 4 || len > jpgBufSize) break;
    if (v2 && f.read((uint8_t*)&alen, 4) != 4) break;

    // running late by more than one frame? skip this picture without decoding (sound still plays)
    uint32_t due = i * frameUs;
    bool late = i > 0 && (int32_t)(micros() - start - due - frameUs) > 0 && i + 1 < h.frames;
    if (late) f.seek(f.position() + len);
    else if (f.read(jpgBuf, len) != len) break;

    if (alen) {
#if SOUND
      if (sound && alen <= 65536) {
        if (alen > aBufSize) {
          free(aBuf);
          aBuf = (uint8_t*)malloc(alen);
          aBufSize = aBuf ? alen : 0;
        }
        if (aBuf && f.read(aBuf, alen) == alen) audioPush(aBuf, alen);
      } else
#endif
        f.seek(f.position() + alen);
    }
#if SOUND
    if (sound && i == 0) {
      // 100 ms of silence first so the sound never runs dry while the first picture decodes;
      // the pictures wait the same 100 ms, so they stay in sync
      size_t pre = h.audioRate / 10;
      for (size_t k = 0; k < pre && rCount < RING; k++) {  // put the silence in front of frame 0's sound
        rHead = (rHead + RING - 1) % RING;
        ring[rHead] = 0;
        rCount++;
      }
      audioStart();
      start = micros() + 100000UL;
    }
#endif
    if (late) continue;

    // wait until it's time for this frame
    while ((int32_t)(micros() - start - due) < 0) {
      if ((in = checkInput()) >= 0) { f.close(); audioStop(); return in; }
      delay(1);
    }

    if (useFB) {
      if (jpeg.openRAM(jpgBuf, len, drawMCUtoFB)) {
        jpeg.setPixelType(RGB565_BIG_ENDIAN);
        jpeg.decode(0, 0, 0);
        jpeg.close();
        audioPump();
        gfx->draw16bitBeRGBBitmap(offX, offY, fb, fbW, fbH);  // whole frame at once
      }
    } else if (jpeg.openRAM(jpgBuf, len, drawMCU)) {
      jpeg.setPixelType(RGB565_BIG_ENDIAN);
      jpeg.decode(offX, offY, 0);
      jpeg.close();
    }
    shown++;
    fpsN++;

#if SHOW_FPS
    if (millis() - fpsT >= 1000) {
      realFps = fpsN * 1000.0f / (millis() - fpsT);
      fpsN = 0;
      fpsT = millis();
    }
    gfx->setTextSize(1);
    gfx->setTextColor(RGB565_GREEN, RGB565_BLACK);
    gfx->setCursor(2, 2);
    gfx->printf("%4.1f fps ", realFps);
#endif

    if ((in = checkInput()) >= 0) { f.close(); audioStop(); return in; }
  }
  // hold the last frame for its full time (matters for slideshows)
  while ((int32_t)(micros() - start - h.frames * frameUs) < 0) {
    if ((in = checkInput()) >= 0) { f.close(); audioStop(); return in; }
    delay(2);
  }
  f.close();
#if SOUND
  if (sound) audioFinish();
#endif
  Serial.printf("%s: showed %u of %u frames\n", path.c_str(), (unsigned)shown, (unsigned)h.frames);
  return PLAY_DONE;
}

// ---- MJPEG: JPEG frames back to back, no header. Speed from the name ("_24fps") or MJPEG_FPS.
float mjpegFps(const String& path) {
  String l = path;
  l.toLowerCase();
  int i = l.lastIndexOf("fps");
  if (i > 0) {
    int j = i;
    while (j > 0 && isdigit((unsigned char)l[j - 1])) j--;
    if (j < i) {
      int v = l.substring(j, i).toInt();
      if (v >= 1 && v <= 60) return v;
    }
  }
  return MJPEG_FPS;
}

int playMjpeg(const String& path, bool firstLoop) {
  File f = SD.open(path);
  if (!f) return PLAY_NEXT;
  const size_t cap = psramFound() ? 512 * 1024 : 96 * 1024;  // biggest frame we can handle
  if (!ensureBuffer(cap)) {
    f.close();
    return PLAY_NEXT;
  }
  const uint32_t frameUs = (uint32_t)(1000000.0f / mjpegFps(path));
  size_t have = 0;
  int scale = 1, opt = 0, offX = 0, offY = 0, in;
  bool useFB = false;
  uint32_t start = micros(), shown = 0;
  for (uint32_t i = 0;; i++) {
    have += f.read(jpgBuf + have, cap - have);
    size_t soi = 0;  // skip anything before the start of a frame
    while (soi + 1 < have && !(jpgBuf[soi] == 0xFF && jpgBuf[soi + 1] == 0xD8)) soi++;
    if (soi) {
      memmove(jpgBuf, jpgBuf + soi, have - soi);
      have -= soi;
      have += f.read(jpgBuf + have, cap - have);
    }
    size_t len = have >= 4 ? jpegEnd(jpgBuf, have) : 0;
    if (!len) {
      if (have == cap && i == 0) {
        f.close();
        message("Frames too big", path.c_str(), "Use a smaller MJPEG or make a .cyda");
        delay(2000);
        return PLAY_NEXT;
      }
      break;  // end of the file
    }
    if (i == 0) {  // first frame: size, scale, orientation
      if (!jpeg.openRAM(jpgBuf, len, drawMCU)) break;
      int w = jpeg.getWidth(), h = jpeg.getHeight();
      jpeg.close();
      setRotation(w >= h ? 1 : 0);
      int sw = gfx->width(), sh = gfx->height();
      while ((w / scale > sw || h / scale > sh) && scale < 8) scale *= 2;
      opt = scale == 2 ? JPEG_SCALE_HALF : scale == 4 ? JPEG_SCALE_QUARTER : scale == 8 ? JPEG_SCALE_EIGHTH : 0;
      int dw = min(w / scale, sw), dh = min(h / scale, sh);
      offX = (sw - dw) / 2;
      offY = (sh - dh) / 2;
      useFB = ensureFB(dw, dh);
      if (firstLoop) gfx->fillScreen(RGB565_BLACK);
      start = micros();
    }
    uint32_t due = i * frameUs;
    bool late = i > 0 && (int32_t)(micros() - start - due - frameUs) > 0;
    if (!late) {
      while ((int32_t)(micros() - start - due) < 0) {
        if ((in = checkInput()) >= 0) { f.close(); return in; }
        delay(1);
      }
      if (useFB && jpeg.openRAM(jpgBuf, len, drawMCUtoFB)) {
        jpeg.setPixelType(RGB565_BIG_ENDIAN);
        jpeg.decode(0, 0, opt);
        jpeg.close();
        gfx->draw16bitBeRGBBitmap(offX, offY, fb, fbW, fbH);
      } else if (jpeg.openRAM(jpgBuf, len, drawMCU)) {
        jpeg.setPixelType(RGB565_BIG_ENDIAN);
        jpeg.decode(offX, offY, opt);
        jpeg.close();
      }
      shown++;
    }
    memmove(jpgBuf, jpgBuf + len, have - len);
    have -= len;
    if ((in = checkInput()) >= 0) { f.close(); return in; }
  }
  f.close();
  Serial.printf("%s: showed %u frames\n", path.c_str(), (unsigned)shown);
  return shown ? PLAY_DONE : PLAY_NEXT;
}

int afterError(int r) {
  return r == PLAY_STOP || r == PLAY_HOME ? r : PLAY_NEXT;
}

int waitPhoto() {
  uint32_t t = millis();
  int in;
  while (millis() - t < PHOTO_SECONDS * 1000UL) {
    if ((in = checkInput()) >= 0) return in;
    delay(2);
  }
  return PLAY_DONE;
}

int showPhoto(const String& path) {
  File f = SD.open(path);
  if (!f) return PLAY_NEXT;
  size_t len = f.size();
  size_t limit = psramFound() ? 3 * 1024 * 1024 : 180 * 1024;
  if (len > limit || !ensureBuffer(len)) {
    f.close();
    message("Photo too big", path.c_str(), "Make a slideshow with the PC app");
    return afterError(waitPhoto());
  }
  bool okRead = f.read(jpgBuf, len) == len;
  f.close();
  String l = path;
  l.toLowerCase();
  if (okRead && l.endsWith(".png")) {
    int rc = pngGet() ? png.openRAM(jpgBuf, len, pngToScreen) : PNG_MEM_ERROR;
    if (rc != PNG_SUCCESS) {
      pngFree();
      message(rc == PNG_TOO_BIG ? "PNG too wide" : "Can't open PNG", path.c_str(),
              rc == PNG_TOO_BIG ? "Send it with the PC app (it shrinks it)" : "");
      return afterError(waitPhoto());
    }
    int iw = png.getWidth(), ih = png.getHeight();
    setRotation(iw >= ih ? 1 : 0);
    int sw = gfx->width(), sh = gfx->height();
    pStep = max(1, max((iw + sw - 1) / sw, (ih + sh - 1) / sh));
    pOffX = (sw - iw / pStep) / 2;
    pOffY = (sh - ih / pStep) / 2;
    gfx->fillScreen(RGB565_BLACK);
    png.decode(nullptr, 0);
    png.close();
    pngFree();
    return waitPhoto();
  }
  if (!okRead || !jpeg.openRAM(jpgBuf, len, drawMCU)) {
    message("Can't open photo", path.c_str());
    return afterError(waitPhoto());
  }
  if (jpeg.getJPEGType() == JPEG_MODE_PROGRESSIVE) {
    jpeg.close();
    message("Progressive JPEG", path.c_str(), "Convert it with the PC app (Photos)");
    return afterError(waitPhoto());
  }
  int iw = jpeg.getWidth(), ih = jpeg.getHeight();
  setRotation(iw >= ih ? 1 : 0);
  int sw = gfx->width(), sh = gfx->height();
  int scale = 1;
  while ((iw / scale > sw || ih / scale > sh) && scale < 8) scale *= 2;
  int opt = scale == 2 ? JPEG_SCALE_HALF : scale == 4 ? JPEG_SCALE_QUARTER : scale == 8 ? JPEG_SCALE_EIGHTH : 0;
  int x = max(0, (sw - iw / scale) / 2), y = max(0, (sh - ih / scale) / 2);
  gfx->fillScreen(RGB565_BLACK);
  jpeg.setPixelType(RGB565_BIG_ENDIAN);
  jpeg.decode(x, y, opt);
  jpeg.close();
  return waitPhoto();
}

// ------------------------------------------------------------- screens
uint16_t C565(uint8_t r, uint8_t g, uint8_t b) { return ((r & 0xF8) << 8) | ((g & 0xFC) << 3) | (b >> 3); }
const uint16_t COL_BG = 0x10A2, COL_CARD = 0x2124, COL_EDGE = 0x39E7, COL_DIM = 0x8C51;

void textAt(const char* s, int cx, int y, uint8_t size, uint16_t color) {  // centered on cx
  int16_t x1, y1;
  uint16_t w, h;
  gfx->setTextSize(size);
  gfx->setTextColor(color);
  gfx->getTextBounds(s, 0, 0, &x1, &y1, &w, &h);
  gfx->setCursor(cx - (int)w / 2, y);
  gfx->print(s);
}

void thickArc(int cx, int cy, int r, int t, uint16_t c) {  // upper quarter arc (45..135 degrees)
  for (int a = 45; a <= 135; a++) {
    float rad = a * PI / 180;
    for (int k = 0; k < t; k++) gfx->drawPixel(cx + (r + k) * cos(rad), cy - (r + k) * sin(rad), c);
  }
}

void drawHeader(const char* title) {
  gfx->fillScreen(COL_BG);
  gfx->setTextSize(2);
  gfx->setTextColor(RGB565_YELLOW);
  gfx->setCursor(12, 12);
  gfx->print(title);
  String st = apMode ? String("WiFi setup") : "http://" + ipText;
  gfx->setTextSize(1);
  gfx->setTextColor(apMode ? C565(255, 170, 60) : COL_DIM);
  int16_t x1, y1;
  uint16_t w, h;
  gfx->getTextBounds(st.c_str(), 0, 0, &x1, &y1, &w, &h);
  gfx->setCursor(gfx->width() - w - 10, 16);
  gfx->print(st);
  gfx->drawFastHLine(0, 38, gfx->width(), COL_EDGE);
}

// ---- menu
const int TILE_W = 96, TILE_H = 148, TILE_Y = 50, TILE_GAP = 8;
int tileX(int i) { return (320 - (3 * TILE_W + 2 * TILE_GAP)) / 2 + i * (TILE_W + TILE_GAP); }

void drawTile(int i, bool sel, const String& sub) {
  const uint16_t accent[3] = {C565(53, 167, 214), C565(224, 86, 107), C565(85, 200, 106)};
  const char* label[3] = {"WiFi", "Videos", "Photos"};
  int x = tileX(i), y = TILE_Y, cx = x + TILE_W / 2, cy = y + 58;
  gfx->fillRoundRect(x, y, TILE_W, TILE_H, 10, COL_CARD);
  gfx->drawRoundRect(x, y, TILE_W, TILE_H, 10, sel ? accent[i] : COL_EDGE);
  if (sel) gfx->drawRoundRect(x + 1, y + 1, TILE_W - 2, TILE_H - 2, 9, accent[i]);
  if (i == 0) {  // WiFi waves
    for (int r = 10; r <= 34; r += 12) thickArc(cx, cy + 16, r, 5, accent[0]);
    gfx->fillCircle(cx, cy + 14, 4, accent[0]);
  } else if (i == 1) {  // play button
    gfx->fillRoundRect(cx - 30, cy - 20, 60, 42, 8, accent[1]);
    gfx->fillTriangle(cx - 8, cy - 11, cx - 8, cy + 13, cx + 13, cy + 1, RGB565_WHITE);
  } else {  // picture
    gfx->fillRoundRect(cx - 30, cy - 22, 60, 46, 6, accent[2]);
    gfx->fillRect(cx - 26, cy - 18, 52, 38, C565(30, 60, 90));
    gfx->fillCircle(cx + 12, cy - 8, 5, RGB565_YELLOW);
    gfx->fillTriangle(cx - 26, cy + 20, cx - 6, cy - 4, cx + 14, cy + 20, accent[2]);
    gfx->fillTriangle(cx - 2, cy + 20, cx + 12, cy + 4, cx + 26, cy + 20, C565(60, 150, 80));
  }
  textAt(label[i], cx, y + 100, 2, RGB565_WHITE);
  textAt(sub.c_str(), cx, y + 124, 1, COL_DIM);
}

void runMenu() {
  static int sel = 1;
  nowPlaying = "";
  setRotation(1);
  String sig = ipText + apMode;
  int nV = countFiles("vid"), nP = countFiles("photo");
  String sub[3] = {apMode ? "setup mode" : "connected", String(nV) + (nV == 1 ? " video" : " videos"),
                   String(nP) + (nP == 1 ? " photo" : " photos")};
  drawHeader("CYD Anim");
  for (int i = 0; i < 3; i++) drawTile(i, i == sel, sub[i]);
  textAt("Playing: tap = next, hold = list, top-right = menu", 160, 218, 1, COL_DIM);
  while (true) {
    service();
    if (interrupt || ipText + apMode != sig) return;  // new file / WiFi changed: redraw or play
    int e = pollInput();
    int pick = -1;
    if (e == EV_TAP && evX >= 0) {
      for (int i = 0; i < 3; i++)
        if (evX >= tileX(i) && evX < tileX(i) + TILE_W && evY >= TILE_Y && evY < TILE_Y + TILE_H) pick = i;
    } else if (e == EV_TAP) {  // BOOT button: move the highlight
      drawTile(sel, false, sub[sel]);
      sel = (sel + 1) % 3;
      drawTile(sel, true, sub[sel]);
    } else if (e == EV_HOLD && evX < 0) {  // BOOT held: open the highlighted tile
      pick = sel;
    }
    if (pick >= 0) {
      sel = pick;
      mode = pick == 0 ? M_WIFI : pick == 1 ? M_VID : M_PHOTO;
      if (mode != M_WIFI) {
        scanSD();
        current = 0;
        inList = true;
        listTop = listSel = 0;
      }
      return;
    }
    delay(5);
  }
}

// ---- WiFi screen
const int BTN_Y = 192, BTN_H = 38;

void drawButton(int i, const char* label, bool sel) {
  int x = tileX(i);
  gfx->fillRoundRect(x, BTN_Y, TILE_W, BTN_H, 8, sel ? C565(43, 109, 143) : COL_CARD);
  gfx->drawRoundRect(x, BTN_Y, TILE_W, BTN_H, 8, sel ? C565(53, 167, 214) : COL_EDGE);
  textAt(label, x + TILE_W / 2, BTN_Y + 15, 1, RGB565_WHITE);
}

void runWifi() {
  static int sel = 0;
  nowPlaying = "";
  setRotation(1);
  String sig = ipText + apMode + forcedAP;
  bool canReconnect = apMode && staSsid.length();
  const char* labels[3] = {"Back", canReconnect ? "Reconnect" : "Setup WiFi", "Touch setup"};
  drawHeader("WiFi");
  gfx->setTextSize(1);
  int y = 52;
  auto line = [&](const String& t, uint16_t c) {
    gfx->setTextColor(c);
    gfx->setCursor(14, y);
    gfx->print(t);
    y += 16;
  };
  if (!apMode) {
    line("Connected to: " + WiFi.SSID(), RGB565_WHITE);
    line("Address:  http://" + ipText, RGB565_CYAN);
    line("Or:       http://" HOSTNAME ".local", COL_DIM);
    y += 8;
    line("Send files from the PC app (CYD tab > Find),", COL_DIM);
    line("or open the address in a browser.", COL_DIM);
  } else {
    line("Setup WiFi is on. To connect the CYD to a WiFi:", RGB565_WHITE);
    line(String("1. Join the WiFi \"") + AP_NAME + "\"  password " + AP_PASS, RGB565_CYAN);
    line("2. Open http://192.168.4.1 and pick your WiFi", RGB565_CYAN);
    line("   (home WiFi or your PC's hotspot, not eduroam)", COL_DIM);
    if (staSsid.length()) line("Saved WiFi: " + staSsid + (forcedAP ? "" : "  (trying again...)"), COL_DIM);
  }
  for (int i = 0; i < 3; i++) drawButton(i, labels[i], i == sel);
  while (true) {
    service();
    if (interrupt || ipText + apMode + forcedAP != sig) return;
    int e = pollInput();
    int pick = -1;
    if (e == EV_TAP && evX >= 0) {
      for (int i = 0; i < 3; i++)
        if (evX >= tileX(i) && evX < tileX(i) + TILE_W && evY >= BTN_Y - 6 && evY < BTN_Y + BTN_H + 6) pick = i;
    } else if (e == EV_TAP) {
      drawButton(sel, labels[sel], false);
      sel = (sel + 1) % 3;
      drawButton(sel, labels[sel], true);
    } else if (e == EV_HOLD) {
      pick = evX < 0 ? sel : 0;  // BOOT held = press highlighted button, touch held = back
    }
    if (pick == 0) {
      mode = M_MENU;
      return;
    }
    if (pick == 1) {
      if (canReconnect) {
        forcedAP = false;
        staLastTry = millis() - 60000;  // try right away
      } else {
        startSetupAP();
      }
      return;
    }
    if (pick == 2) {
      calibrate();
      return;
    }
    delay(5);
  }
}

// ---- file list
const int LIST_Y = 44, ROW_H = 36, ROWS = 4, ROW_W = 262, SCROLL_X = 272;

String displayName(const String& path) {  // "/anim/vid/my_cat.cyda" -> "my cat"
  String n = path.substring(path.lastIndexOf('/') + 1);
  int dot = n.lastIndexOf('.');
  if (dot > 0) n = n.substring(0, dot);
  n.replace('_', ' ');
  return n;
}

String sizeText(uint32_t b) {
  if (b >= 1048576) return String(b / 1048576.0f, 1) + " MB";
  return String((b + 1023) / 1024) + " KB";
}

void drawList(const std::vector<uint32_t>& sizes) {
  bool v = mode == M_VID;
  drawHeader(v ? "Videos" : "Photos");
  int n = files.size();
  if (!n) {
    textAt(v ? "No videos yet" : "No photos yet", 160, 80, 2, RGB565_WHITE);
    textAt(v ? "Put .cyda or .mjpeg files in anim/vid" : "Put .jpg / .png photos in anim/photo", 160, 112, 1, COL_DIM);
    textAt("or send them from the PC app (CYD tab)", 160, 128, 1, COL_DIM);
  }
  for (int r = 0; r < ROWS && listTop + r < n; r++) {
    int i = listTop + r, y = LIST_Y + r * ROW_H;
    bool sel = i == listSel;
    gfx->fillRoundRect(6, y, ROW_W, ROW_H - 4, 6, sel ? C565(43, 109, 143) : COL_CARD);
    String name = displayName(files[i]);
    if (name.length() > 12) name = name.substring(0, 11) + "~";
    gfx->drawRect(9, y + 0, TH_W + 2, TH_H + 2, COL_EDGE);  // thumbnail spot (filled in below)
    gfx->setTextSize(2);
    gfx->setTextColor(RGB565_WHITE);
    gfx->setCursor(58, y + 9);
    gfx->print(name);
    String sz = sizeText(sizes[i]);
    gfx->setTextSize(1);
    gfx->setTextColor(sel ? RGB565_WHITE : COL_DIM);
    gfx->setCursor(6 + ROW_W - 8 - sz.length() * 6, y + 13);
    gfx->print(sz);
  }
  // scroll buttons
  bool up = listTop > 0, down = listTop + ROWS < n;
  gfx->fillRoundRect(SCROLL_X, LIST_Y, 42, 68, 6, COL_CARD);
  gfx->fillRoundRect(SCROLL_X, LIST_Y + 72, 42, 68, 6, COL_CARD);
  gfx->fillTriangle(SCROLL_X + 9, LIST_Y + 44, SCROLL_X + 33, LIST_Y + 44, SCROLL_X + 21, LIST_Y + 22,
                    up ? RGB565_WHITE : COL_EDGE);
  gfx->fillTriangle(SCROLL_X + 9, LIST_Y + 96, SCROLL_X + 33, LIST_Y + 96, SCROLL_X + 21, LIST_Y + 118,
                    down ? RGB565_WHITE : COL_EDGE);
  drawButton(0, "Back", false);
  drawButton(2, "Play all", false);
  if (n) {
    String pos = String(listTop + 1) + "-" + String(min(listTop + ROWS, n)) + " of " + String(n);
    textAt(pos.c_str(), 160, BTN_Y + 15, 1, COL_DIM);
  }
  // thumbnails last, so the list shows up right away
  for (int r = 0; r < ROWS && listTop + r < n; r++) {
    int y = LIST_Y + r * ROW_H;
    const Thumb* t = getThumb(files[listTop + r]);
    if (t && t->ok) {
      gfx->draw16bitBeRGBBitmap(10, y + 1, t->px, TH_W, TH_H);
    } else {
      gfx->fillRect(10, y + 1, TH_W, TH_H, COL_BG);
      textAt("?", 10 + TH_W / 2, y + 12, 1, COL_DIM);
    }
  }
}

void runList() {
  nowPlaying = "";
  setRotation(1);
  int n = files.size();
  std::vector<uint32_t> sizes(n, 0);
  String want = modeDir();
  forEachFile([&](const String& d, const String& name, uint32_t size) {
    if (d != want) return;
    for (int i = 0; i < n; i++)
      if (files[i] == dirPath(d) + name) sizes[i] = size;
  });
  if (listSel >= n) listSel = max(0, n - 1);
  if (listSel < listTop || listSel >= listTop + ROWS) listTop = max(0, listSel - ROWS + 1);
  drawList(sizes);
  while (true) {
    service();
    if (interrupt) return;
    int e = pollInput();
    if (e == EV_NONE) {
      delay(5);
      continue;
    }
    int play = -1;
    bool redraw = false;
    if (e == EV_TAP && evX >= 0) {
      if (evY >= BTN_Y - 6) {  // bottom buttons
        if (evX < tileX(0) + TILE_W) {
          mode = M_MENU;
          return;
        }
        if (evX >= tileX(2) && n) play = 0;
      } else if (evX >= SCROLL_X - 4) {  // scroll arrows
        if (evY < LIST_Y + 70 && listTop > 0) listTop = max(0, listTop - ROWS);
        else if (evY >= LIST_Y + 70 && listTop + ROWS < n) listTop += ROWS;
        redraw = true;
      } else if (evY >= LIST_Y) {  // a file
        int i = listTop + (evY - LIST_Y) / ROW_H;
        if (i < n) play = i;
      }
    } else if (e == EV_TAP) {  // BOOT button: next file in the list
      if (n) {
        listSel = (listSel + 1) % n;
        if (listSel < listTop || listSel >= listTop + ROWS) listTop = listSel / ROWS * ROWS;
        redraw = true;
      }
    } else if (e == EV_HOLD) {
      if (evX < 0 && n) play = listSel;  // BOOT held: play the highlighted file
      else {                             // touch held: back to the menu
        mode = M_MENU;
        return;
      }
    }
    if (play >= 0) {
      current = listSel = play;
      inList = false;
      return;
    }
    if (redraw) drawList(sizes);
  }
}

// ---- videos / photos
void runPlayer() {
  if (files.empty()) {
    bool v = mode == M_VID;
    message(v ? "No videos yet" : "No photos yet", v ? "Put .cyda files in anim/vid" : "Put photos in anim/photo",
            "Send them from the PC app.  Tap = back");
    while (true) {
      service();
      if (interrupt) return;
      if (pollInput() != EV_NONE) {
        mode = M_MENU;
        return;
      }
      delay(5);
    }
  }
  if (current >= files.size()) current = 0;
  const String path = files[current];
  nowPlaying = path;
  int res = PLAY_DONE;
  if (isPhoto(path)) {
    res = showPhoto(path);
  } else if (isMjpeg(path)) {
    for (int r = 0; r < REPEAT_EACH && res == PLAY_DONE; r++) res = playMjpeg(path, r == 0);
  } else {
    for (int r = 0; r < REPEAT_EACH && res == PLAY_DONE; r++) res = playOnce(path, r == 0);
  }
  if (res == PLAY_HOME) {  // top-right corner tapped: start menu
    mode = M_MENU;
    inList = false;
    return;
  }
  if (res == PLAY_MENU) {  // held: back to the file list
    inList = true;
    listSel = current;
    return;
  }
  if (res != PLAY_STOP) current = (current + 1) % files.size();
}

// ------------------------------------------------------------- main
void setup() {
  Serial.begin(115200);
  pinMode(BTN_NEXT, INPUT_PULLUP);

  // every chip select HIGH before anything talks on the bus
  pinMode(TFT_CS, OUTPUT);
  digitalWrite(TFT_CS, HIGH);
  pinMode(SD_CS, OUTPUT);
  digitalWrite(SD_CS, HIGH);
#if BOARD_C5
  pinMode(TOUCH_CS, OUTPUT);
  digitalWrite(TOUCH_CS, HIGH);
  SPI.begin(SPI_SCLK, SPI_MISO, SPI_MOSI);
#else
  pinMode(TOUCH_IRQ, INPUT);
  pinMode(TOUCH_CLK, OUTPUT);
  pinMode(TOUCH_MOSI, OUTPUT);
  pinMode(TOUCH_MISO, INPUT);
  pinMode(TOUCH_CS, OUTPUT);
  digitalWrite(TOUCH_CS, HIGH);
  sdSPI.begin(SD_SCLK, SD_MISO, SD_MOSI, SD_CS);
#endif

  if (!gfx->begin(TFT_SPI_HZ)) Serial.println("Display init failed");
  pinMode(TFT_BL, OUTPUT);
  analogWrite(TFT_BL, BRIGHTNESS);
  message("CYD Anim Player", "Starting SD card...");

  while (!SD_BEGIN()) {
    message("No SD card", "Insert a FAT32 card");
    delay(2000);
  }
  makeFolders();
  SD.remove(String(ANIM_ROOT) + "/_upload.tmp");  // leftover from an interrupted upload

  prefs.begin("cydanim", false);
  if (prefs.getBytesLength("cal") == sizeof(cal)) prefs.getBytes("cal", &cal, sizeof(cal));
  if (!cal.ok || digitalRead(BTN_NEXT) == LOW) calibrate();  // first start, or BOOT held at start

  startNetwork();
  mode = M_MENU;
}

void loop() {
  applyPending();
  if (mode == M_MENU) runMenu();
  else if (mode == M_WIFI) runWifi();
  else if (inList) runList();
  else runPlayer();
}
