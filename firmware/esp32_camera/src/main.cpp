// OV5640 rack camera: takes a photo when the computer asks and sends the JPEG
// back over the USB-C serial port.
//
// Protocol (one text command per line, computer -> board):
//   PING                   -> "PONG"
//   INFO                   -> "INFO chip=... psram=... sensor=0x5640 size=QSXGA quality=10"
//   CAP [SIZE] [QUALITY]   -> "IMG <bytes> <width> <height> <crc32 hex>\n"
//                             followed by exactly <bytes> of JPEG data, then "\nEND\n"
//                             or "ERR <reason>" if the photo could not be taken.
//      SIZE: QVGA VGA SVGA XGA HD SXGA UXGA FHD QXGA QHD QSXGA (default: largest)
//      QUALITY: JPEG quality 4..63, lower = better and larger (default 10)
//      FAST: live preview. Sends the newest frame already in the buffer instead
//            of waiting for a fresh one (about twice the frame rate).
//   RAW                    -> "RAW <bytes> <width> <height> <crc32 hex> GRAY\n"
//                             followed by <bytes> of uncompressed 8-bit greyscale
//                             pixels (row by row, width*height), then "\nEND\n".
//                             Full resolution, no JPEG compression: for photos.
//                             The preview goes back to JPEG afterwards.
//   RESET                  -> "OK camera restarted" (re-initialise a stuck camera;
//                             CAP also does this by itself when frames stop)
// Any other line the board prints starts with "# " and is only a log message.

#include <Arduino.h>
#include "esp_camera.h"
#include "camera_pins.h"

#if !defined(CONFIG_IDF_TARGET_ESP32S3)
#error "This firmware is for an ESP32-S3 board. The ESP32-C3/C6/H2 have no camera interface."
#endif

static const int LED_PIN = 21;            // XIAO ESP32-S3 user LED, lit when LOW
static const int DEFAULT_QUALITY = 10;

struct SizeName { const char *name; framesize_t size; };
static const SizeName SIZES[] = {
    {"QVGA", FRAMESIZE_QVGA},   {"VGA", FRAMESIZE_VGA},   {"SVGA", FRAMESIZE_SVGA},
    {"XGA", FRAMESIZE_XGA},     {"HD", FRAMESIZE_HD},     {"SXGA", FRAMESIZE_SXGA},
    {"UXGA", FRAMESIZE_UXGA},   {"FHD", FRAMESIZE_FHD},   {"QXGA", FRAMESIZE_QXGA},
    {"QHD", FRAMESIZE_QHD},     {"QSXGA", FRAMESIZE_QSXGA},
};

static framesize_t maxSize = FRAMESIZE_QSXGA;   // buffers are sized for this
static framesize_t curSize = FRAMESIZE_QSXGA;
static int curQuality = DEFAULT_QUALITY;
static bool cameraOk = false;

// ------------------------------------------------------------------ USB link
// Arduino's USB serial (HWCDC) decides whether the computer is "connected"
// from how recently it polled. While it thinks nobody is there, a write()
// overwrites bytes still queued, which cut photos short right after the port
// opened, or when the computer paused reading for a moment (>250 ms). So this
// link only writes while the port counts as connected, only as much as fits
// without waiting, and otherwise waits itself.
class UsbLink : public Print {
public:
    void begin() {
        Serial.setTxBufferSize(16384);
        Serial.begin(115200);         // USB serial: the baud rate is ignored
        Serial.setTxTimeoutMs(50);
    }
    // Text: give up after a short wait if nobody is listening (no app open).
    size_t write(uint8_t c) override { return write(&c, 1); }
    size_t write(const uint8_t *buf, size_t len) override {
        return send(buf, len, 200);
    }
    // Photo data: wait as long as the computer keeps reading.
    bool writeAll(const uint8_t *buf, size_t len) {
        return send(buf, len, 5000) == len;
    }
    int read() { return Serial.available() ? Serial.read() : -1; }

private:
    size_t send(const uint8_t *buf, size_t len, uint32_t stallMs) {
        size_t done = 0;
        uint32_t last = millis();
        while (done < len) {
            if (millis() - last > stallMs) break;
            if (!Serial) { delay(1); continue; }     // not polling right now: wait
            // Never ask for more than fits right now. A write() that has to wait
            // can decide mid-way the computer has gone, queue the rest anyway
            // and report a short write: resending that part duplicated data.
            int room = Serial.availableForWrite();
            if (room <= 0) { delay(1); continue; }
            size_t n = Serial.write(buf + done, min(len - done, min((size_t)room, (size_t)2048)));
            if (n > 0) { done += n; last = millis(); }
            else delay(1);
        }
        return done;
    }
};
static UsbLink Link;

// ------------------------------------------------------------------ helpers
static uint32_t crcTable[256];

static void crcInit() {
    for (uint32_t i = 0; i < 256; i++) {
        uint32_t c = i;
        for (int k = 0; k < 8; k++) c = (c & 1) ? 0xEDB88320u ^ (c >> 1) : c >> 1;
        crcTable[i] = c;
    }
}

// Standard CRC-32, the same as Python's zlib.crc32
static uint32_t crc32(const uint8_t *data, size_t len) {
    uint32_t c = 0xFFFFFFFFu;
    for (size_t i = 0; i < len; i++) c = crcTable[(c ^ data[i]) & 0xFF] ^ (c >> 8);
    return c ^ 0xFFFFFFFFu;
}

static const char *sizeName(framesize_t s) {
    for (auto &e : SIZES) if (e.size == s) return e.name;
    return "?";
}

static bool parseSize(const String &s, framesize_t &out) {
    for (auto &e : SIZES) {
        if (s.equalsIgnoreCase(e.name)) { out = e.size; return true; }
    }
    return false;
}

static void led(bool on) { digitalWrite(LED_PIN, on ? LOW : HIGH); }

// ------------------------------------------------------------------ camera
static bool initCamera(framesize_t size, pixformat_t format = PIXFORMAT_JPEG,
                       int fbCount = 2) {
    camera_config_t c = {};
    c.ledc_channel = LEDC_CHANNEL_0;
    c.ledc_timer = LEDC_TIMER_0;
    c.pin_d0 = Y2_GPIO_NUM;  c.pin_d1 = Y3_GPIO_NUM;  c.pin_d2 = Y4_GPIO_NUM;
    c.pin_d3 = Y5_GPIO_NUM;  c.pin_d4 = Y6_GPIO_NUM;  c.pin_d5 = Y7_GPIO_NUM;
    c.pin_d6 = Y8_GPIO_NUM;  c.pin_d7 = Y9_GPIO_NUM;
    c.pin_xclk = XCLK_GPIO_NUM;  c.pin_pclk = PCLK_GPIO_NUM;
    c.pin_vsync = VSYNC_GPIO_NUM;  c.pin_href = HREF_GPIO_NUM;
    c.pin_sccb_sda = SIOD_GPIO_NUM;  c.pin_sccb_scl = SIOC_GPIO_NUM;
    c.pin_pwdn = PWDN_GPIO_NUM;  c.pin_reset = RESET_GPIO_NUM;
    c.xclk_freq_hz = 20000000;
    c.pixel_format = format;
    c.frame_size = size;
    c.jpeg_quality = curQuality;
    c.fb_count = fbCount;
    c.fb_location = CAMERA_FB_IN_PSRAM;
    // always hand back the newest frame (needs 2 buffers; with 1, wait for it)
    c.grab_mode = fbCount > 1 ? CAMERA_GRAB_LATEST : CAMERA_GRAB_WHEN_EMPTY;
    esp_err_t err = esp_camera_init(&c);
    if (err != ESP_OK) {
        Link.printf("# camera init at %s failed: 0x%x\n", sizeName(size), err);
        return false;
    }
    return true;
}

// Take a photo that starts after this call. A very detailed or noisy (dark)
// scene can make the JPEG bigger than the driver's frame buffer: the driver
// then drops the frame and returns nothing. In that case compress more and try
// again, and keep that setting until photos get small enough to ease back.
static int baseQuality = DEFAULT_QUALITY;       // what the computer asked for

// Does the sensor still answer on its control (SCCB/I2C) bus?
static bool sensorResponds() {
    sensor_t *s = esp_camera_sensor_get();
    if (!s) return false;
    if (s->id.PID != OV5640_PID || !s->get_reg) return true;   // can't check others
    return s->get_reg(s, 0x300A, 0xFF) == 0x56;                 // chip ID high byte
}

// Re-initialise the camera driver and sensor, keeping the current settings.
// Fixes a sensor that has stopped sending frames (the same as a board reset).
static bool restartCamera(const char *why) {
    Link.printf("# %s, restarting the camera\n", why);
    esp_camera_deinit();
    delay(50);
    cameraOk = initCamera(maxSize);
    if (!cameraOk) return false;
    sensor_t *s = esp_camera_sensor_get();
    if (curSize != maxSize) s->set_framesize(s, curSize);
    return true;
}

static camera_fb_t *grabFresh(int discard) {
    int failures = 0;
    bool restarted = false;
    while (true) {
        camera_fb_t *fb = esp_camera_fb_get();
        if (!fb) {
            if (++failures > 6) return nullptr;
            // No frame: either it was too big for the buffer (dropped), or the
            // sensor has stopped. A sensor that doesn't answer, or one that keeps
            // failing after more compression, gets restarted (once per photo).
            if (!restarted && (!sensorResponds() || failures >= 3)) {
                restarted = true;
                if (!restartCamera("camera stopped sending frames")) return nullptr;
                discard = 3;
                continue;
            }
            if (curQuality >= 40) return nullptr;
            curQuality = min(curQuality + 4, 40);
            sensor_t *s = esp_camera_sensor_get();
            s->set_quality(s, curQuality);
            Link.printf("# frame too large, retrying with JPEG quality %d\n", curQuality);
            discard = 1;            // the next frame may still be in the old setting
            continue;
        }
        if (discard > 0) { discard--; esp_camera_fb_return(fb); continue; }

        // Plenty of room left: step back towards the quality that was asked for.
        size_t limit = (size_t)fb->width * fb->height / 5;
        if (curQuality > baseQuality && fb->len < limit / 2) {
            curQuality = max(baseQuality, curQuality - 2);
            sensor_t *s = esp_camera_sensor_get();
            s->set_quality(s, curQuality);
        }
        return fb;
    }
}

static void discardFrames(int n) {
    for (int i = 0; i < n; i++) {
        camera_fb_t *fb = esp_camera_fb_get();
        if (fb) esp_camera_fb_return(fb);
    }
}

static void setupCamera() {
    if (!psramFound()) {
        Link.println("# no PSRAM found: large photos will not fit");
    }
    // Try the OV5640's full 5 MP first, then a size every supported sensor can do.
    cameraOk = initCamera(FRAMESIZE_QSXGA);
    maxSize = FRAMESIZE_QSXGA;
    if (!cameraOk) {
        cameraOk = initCamera(FRAMESIZE_UXGA);
        maxSize = FRAMESIZE_UXGA;
    }
    if (!cameraOk) {
        Link.println("# camera not found: check the ribbon cable");
        return;
    }
    curSize = maxSize;
    sensor_t *s = esp_camera_sensor_get();
    Link.printf("# camera ready: sensor PID 0x%04x, %s\n", s->id.PID, sizeName(curSize));
    discardFrames(5);       // let exposure and white balance settle
}

// ------------------------------------------------------------------ commands
static void cmdInfo() {
    sensor_t *s = cameraOk ? esp_camera_sensor_get() : nullptr;
    Link.printf("INFO chip=%s rev=%d psram=%u sensor=0x%04x size=%s max=%s quality=%d\n",
                  ESP.getChipModel(), ESP.getChipRevision(), (unsigned)ESP.getPsramSize(),
                  s ? s->id.PID : 0, sizeName(curSize), sizeName(maxSize), curQuality);
}

static void cmdCapture(const String &args) {
    if (!cameraOk) { Link.println("ERR camera not found"); return; }

    // optional "SIZE QUALITY"
    String a = args; a.trim();
    framesize_t want = curSize;
    int quality = -1;
    bool fast = false;
    while (a.length()) {
        int sp = a.indexOf(' ');
        String tok = sp < 0 ? a : a.substring(0, sp);
        a = sp < 0 ? "" : a.substring(sp + 1);
        a.trim();
        framesize_t fs;
        if (parseSize(tok, fs)) want = fs;
        else if (tok.equalsIgnoreCase("FAST")) fast = true;
        else if (tok.toInt() > 0) quality = constrain(tok.toInt(), 4, 63);
        else { Link.printf("ERR unknown option %s\n", tok.c_str()); return; }
    }
    if (want > maxSize) {
        Link.printf("ERR %s is larger than this camera allows (%s)\n",
                      sizeName(want), sizeName(maxSize));
        return;
    }
    sensor_t *s = esp_camera_sensor_get();
    bool changed = false;
    if (want != curSize) { s->set_framesize(s, want); curSize = want; changed = true; }
    if (quality > 0 && quality != baseQuality) {
        baseQuality = quality;
        if (quality != curQuality) {
            s->set_quality(s, quality); curQuality = quality; changed = true;
        }
    }

    led(true);
    // A photo waits for a frame started after the command (discard 1); the
    // preview takes whatever frame is newest. After a setting change, frames
    // still in the old setting are always dropped.
    camera_fb_t *fb = grabFresh(changed ? 3 : (fast ? 0 : 1));
    led(false);
    if (!fb) {
        Link.println("ERR capture failed: no frame from the camera (check the ribbon cable)");
        return;
    }

    uint32_t crc = crc32(fb->buf, fb->len);
    Link.printf("IMG %u %u %u %08x\n", (unsigned)fb->len, (unsigned)fb->width,
                  (unsigned)fb->height, (unsigned)crc);
    bool ok = Link.writeAll(fb->buf, fb->len);
    esp_camera_fb_return(fb);
    if (ok) Link.print("\nEND\n");
}

// Back to the normal JPEG setup after a raw photo, at the size/quality in use.
static void restoreJpeg() {
    esp_camera_deinit();
    delay(50);
    cameraOk = initCamera(maxSize);
    if (!cameraOk) return;
    sensor_t *s = esp_camera_sensor_get();
    if (curSize != maxSize) s->set_framesize(s, curSize);
    s->set_quality(s, curQuality);
    discardFrames(3);
}

// Full-resolution photo with no compression at all. A 5 MP colour frame
// (2 bytes a pixel, ~10 MB) does not fit in the 8 MB PSRAM; greyscale
// (1 byte a pixel, ~5 MB) does, and Data Matrix codes need nothing more.
static void cmdRaw() {
    if (!cameraOk) { Link.println("ERR camera not found"); return; }
    led(true);
    esp_camera_deinit();
    delay(50);
    if (!initCamera(maxSize, PIXFORMAT_GRAYSCALE, 1)) {
        led(false);
        restoreJpeg();
        Link.println("ERR raw photos are not supported by this camera");
        return;
    }
    // The sensor starts from its defaults: let exposure and white balance settle.
    camera_fb_t *fb = nullptr;
    for (int i = 0; i < 8; i++) {
        fb = esp_camera_fb_get();
        if (i < 7 && fb) { esp_camera_fb_return(fb); fb = nullptr; }
    }
    led(false);
    if (!fb) {
        restoreJpeg();
        Link.println("ERR raw capture failed: no frame from the camera");
        return;
    }
    uint32_t crc = crc32(fb->buf, fb->len);
    Link.printf("RAW %u %u %u %08x GRAY\n", (unsigned)fb->len, (unsigned)fb->width,
                (unsigned)fb->height, (unsigned)crc);
    bool ok = Link.writeAll(fb->buf, fb->len);
    esp_camera_fb_return(fb);
    if (ok) Link.print("\nEND\n");
    restoreJpeg();
}

static void handleLine(String line) {
    line.trim();
    if (!line.length()) return;
    int sp = line.indexOf(' ');
    String cmd = sp < 0 ? line : line.substring(0, sp);
    String args = sp < 0 ? "" : line.substring(sp + 1);
    cmd.toUpperCase();
    if (cmd == "PING") Link.println("PONG");
    else if (cmd == "INFO") cmdInfo();
    else if (cmd == "CAP") cmdCapture(args);
    else if (cmd == "RAW") cmdRaw();
    else if (cmd == "RESET") {
        if (!cameraOk) setupCamera();
        else restartCamera("restart requested");
        Link.println(cameraOk ? "OK camera restarted" : "ERR camera not found");
    }
    else Link.printf("ERR unknown command %s\n", cmd.c_str());
}

// ------------------------------------------------------------------ main
void setup() {
    pinMode(LED_PIN, OUTPUT);
    led(false);
    Link.begin();
    crcInit();
    delay(200);
    setupCamera();
}

void loop() {
    static String line;
    int ch;
    bool any = false;
    while ((ch = Link.read()) >= 0) {
        any = true;
        if (ch == '\n') { handleLine(line); line = ""; }
        else if (ch != '\r' && line.length() < 80) line += (char)ch;
    }
    if (!any) delay(2);
}
