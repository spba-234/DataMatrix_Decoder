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

// Write everything, waiting while the computer catches up.
static bool sendAll(const uint8_t *data, size_t len) {
    size_t sent = 0;
    uint32_t lastProgress = millis();
    while (sent < len) {
        size_t n = Serial.write(data + sent, min((size_t)4096, len - sent));
        if (n > 0) {
            sent += n;
            lastProgress = millis();
        } else if (millis() - lastProgress > 5000) {
            return false;          // nobody is reading
        } else {
            delay(1);
        }
    }
    Serial.flush();
    return true;
}

static void led(bool on) { digitalWrite(LED_PIN, on ? LOW : HIGH); }

// ------------------------------------------------------------------ camera
static bool initCamera(framesize_t size) {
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
    c.pixel_format = PIXFORMAT_JPEG;
    c.frame_size = size;
    c.jpeg_quality = curQuality;
    c.fb_count = 2;
    c.fb_location = CAMERA_FB_IN_PSRAM;
    c.grab_mode = CAMERA_GRAB_LATEST;     // always hand back the newest frame
    esp_err_t err = esp_camera_init(&c);
    if (err != ESP_OK) {
        Serial.printf("# camera init at %s failed: 0x%x\n", sizeName(size), err);
        return false;
    }
    return true;
}

// Take a photo that starts after this call. A very detailed or noisy (dark)
// scene can make the JPEG bigger than the driver's frame buffer: the driver
// then drops the frame and returns nothing. In that case compress more and try
// again, and keep that setting until photos get small enough to ease back.
static int baseQuality = DEFAULT_QUALITY;       // what the computer asked for

static camera_fb_t *grabFresh(int discard) {
    sensor_t *s = esp_camera_sensor_get();
    int failures = 0;
    while (true) {
        camera_fb_t *fb = esp_camera_fb_get();
        if (!fb) {
            if (++failures > 4 || curQuality >= 40) return nullptr;
            curQuality = min(curQuality + 4, 40);
            s->set_quality(s, curQuality);
            Serial.printf("# frame too large, retrying with JPEG quality %d\n", curQuality);
            discard = 1;            // the next frame may still be in the old setting
            continue;
        }
        if (discard > 0) { discard--; esp_camera_fb_return(fb); continue; }

        // Plenty of room left: step back towards the quality that was asked for.
        size_t limit = (size_t)fb->width * fb->height / 5;
        if (curQuality > baseQuality && fb->len < limit / 2) {
            curQuality = max(baseQuality, curQuality - 2);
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
        Serial.println("# no PSRAM found: large photos will not fit");
    }
    // Try the OV5640's full 5 MP first, then a size every supported sensor can do.
    cameraOk = initCamera(FRAMESIZE_QSXGA);
    maxSize = FRAMESIZE_QSXGA;
    if (!cameraOk) {
        cameraOk = initCamera(FRAMESIZE_UXGA);
        maxSize = FRAMESIZE_UXGA;
    }
    if (!cameraOk) {
        Serial.println("# camera not found: check the ribbon cable");
        return;
    }
    curSize = maxSize;
    sensor_t *s = esp_camera_sensor_get();
    Serial.printf("# camera ready: sensor PID 0x%04x, %s\n", s->id.PID, sizeName(curSize));
    discardFrames(5);       // let exposure and white balance settle
}

// ------------------------------------------------------------------ commands
static void cmdInfo() {
    sensor_t *s = cameraOk ? esp_camera_sensor_get() : nullptr;
    Serial.printf("INFO chip=%s rev=%d psram=%u sensor=0x%04x size=%s max=%s quality=%d\n",
                  ESP.getChipModel(), ESP.getChipRevision(), (unsigned)ESP.getPsramSize(),
                  s ? s->id.PID : 0, sizeName(curSize), sizeName(maxSize), curQuality);
}

static void cmdCapture(const String &args) {
    if (!cameraOk) { Serial.println("ERR camera not found"); return; }

    // optional "SIZE QUALITY"
    String a = args; a.trim();
    framesize_t want = curSize;
    int quality = -1;
    while (a.length()) {
        int sp = a.indexOf(' ');
        String tok = sp < 0 ? a : a.substring(0, sp);
        a = sp < 0 ? "" : a.substring(sp + 1);
        a.trim();
        framesize_t fs;
        if (parseSize(tok, fs)) want = fs;
        else if (tok.toInt() > 0) quality = constrain(tok.toInt(), 4, 63);
        else { Serial.printf("ERR unknown option %s\n", tok.c_str()); return; }
    }
    if (want > maxSize) {
        Serial.printf("ERR %s is larger than this camera allows (%s)\n",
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
    camera_fb_t *fb = grabFresh(changed ? 3 : 1);   // make sure the photo is taken now
    led(false);
    if (!fb) {
        Serial.println("ERR capture failed: no frame from the camera (check the ribbon cable)");
        return;
    }

    uint32_t crc = crc32(fb->buf, fb->len);
    Serial.printf("IMG %u %u %u %08x\n", (unsigned)fb->len, (unsigned)fb->width,
                  (unsigned)fb->height, (unsigned)crc);
    bool ok = sendAll(fb->buf, fb->len);
    esp_camera_fb_return(fb);
    if (ok) Serial.print("\nEND\n");
}

static void handleLine(String line) {
    line.trim();
    if (!line.length()) return;
    int sp = line.indexOf(' ');
    String cmd = sp < 0 ? line : line.substring(0, sp);
    String args = sp < 0 ? "" : line.substring(sp + 1);
    cmd.toUpperCase();
    if (cmd == "PING") Serial.println("PONG");
    else if (cmd == "INFO") cmdInfo();
    else if (cmd == "CAP") cmdCapture(args);
    else Serial.printf("ERR unknown command %s\n", cmd.c_str());
}

// ------------------------------------------------------------------ main
void setup() {
    pinMode(LED_PIN, OUTPUT);
    led(false);
    Serial.setTxBufferSize(16384);
    Serial.begin(115200);       // USB serial: the baud rate is ignored
    Serial.setTxTimeoutMs(50);
    crcInit();
    delay(200);
    setupCamera();
}

void loop() {
    static String line;
    while (Serial.available()) {
        char ch = (char)Serial.read();
        if (ch == '\n') { handleLine(line); line = ""; }
        else if (ch != '\r' && line.length() < 80) line += ch;
    }
    delay(2);
}
