// ESP32-S3 + OV5640 USB camera firmware
//
// The board sits on a USB-C cable and waits for text commands from the host PC.
// When asked, it captures a photo and streams the bytes back over the same port.
// The host Python driver (esp_camera.py) handles all the framing on that side.
//
// ── Commands the PC can send ──────────────────────────────────────────────────
//   PING                   → "PONG"
//   INFO                   → "INFO chip=... psram=... sensor=0x5640 size=QSXGA quality=10"
//   CAP [SIZE] [QUALITY]   → "IMG <bytes> <width> <height> <crc32 hex>"
//                             then exactly <bytes> of JPEG data, then "\nEND\n"
//                             SIZE:    QVGA VGA SVGA XGA HD SXGA UXGA FHD QXGA QHD QSXGA
//                             QUALITY: 4..63 — lower = better quality, larger file
//   CAP ... FAST           → same as CAP, but uses the most recently buffered frame
//                             instead of waiting for a new one (roughly 2× faster for previews)
//   RAW                    → "RAW <bytes> <width> <height> <crc32 hex> GRAY"
//                             then exactly <bytes> of uncompressed 8-bit greyscale pixels,
//                             then "\nEND\n". Full resolution, no compression.
//   RESET                  → "OK camera restarted"  or  "ERR camera not found"
//
// Any line the board sends that starts with "# " is a log message, not data.

#include <Arduino.h>        // Core Arduino functions: pinMode, digitalWrite, delay, millis, String
#include "esp_camera.h"     // ESP-IDF camera driver — talks to the OV5640 image sensor
#include "camera_pins.h"    // GPIO pin number definitions for this specific hardware board

// Guard against accidentally compiling this for a chip that doesn't have a camera interface.
// The OV5640 uses a parallel DVP interface that only exists on the ESP32-S3.
#if !defined(CONFIG_IDF_TARGET_ESP32S3)
#error "This firmware is for an ESP32-S3 board. The ESP32-C3/C6/H2 have no camera interface."
#endif


// ── Board-level constants ─────────────────────────────────────────────────────

static const int LED_PIN         = 21;  // GPIO for the XIAO ESP32-S3 user LED — writing LOW turns it on
static const int DEFAULT_QUALITY = 10;  // Starting JPEG quality; can be overridden per-command


// ── Size name table ───────────────────────────────────────────────────────────
// Maps the human-readable size strings the host sends (e.g. "HD") to the enum
// values the ESP-IDF camera driver expects (e.g. FRAMESIZE_HD).

struct SizeName { const char *name; framesize_t size; };    // One entry per supported frame size

static const SizeName SIZES[] = {
    {"QVGA",  FRAMESIZE_QVGA},      // 320×240
    {"VGA",   FRAMESIZE_VGA},       // 640×480
    {"SVGA",  FRAMESIZE_SVGA},      // 800×600
    {"XGA",   FRAMESIZE_XGA},       // 1024×768
    {"HD",    FRAMESIZE_HD},        // 1280×720
    {"SXGA",  FRAMESIZE_SXGA},      // 1280×1024
    {"UXGA",  FRAMESIZE_UXGA},      // 1600×1200
    {"FHD",   FRAMESIZE_FHD},       // 1920×1080
    {"QXGA",  FRAMESIZE_QXGA},      // 2048×1536
    {"QHD",   FRAMESIZE_QHD},       // 2560×1440
    {"QSXGA", FRAMESIZE_QSXGA},     // 2560×1920  ← 5 MP, the OV5640's native maximum resolution
};


// ── Global camera state ───────────────────────────────────────────────────────
// These live at module scope so every function sees the current settings.

static framesize_t maxSize    = FRAMESIZE_QSXGA;    // Largest frame size this board can handle — confirmed at startup
static framesize_t curSize    = FRAMESIZE_QSXGA;    // Frame size currently set on the sensor
static int         curQuality = DEFAULT_QUALITY;    // JPEG quality currently set on the sensor
static bool        cameraOk   = false;              // True once the camera driver has initialised successfully


// ════════════════════════════════════════════════════════════════════════════════
// USB SERIAL LINK
// ════════════════════════════════════════════════════════════════════════════════
//
// Arduino's HWCDC (the hardware USB CDC serial on the ESP32-S3) has a quirk:
// when it thinks the host isn't actively polling, any write() call can silently
// overwrite bytes still waiting in the transmit queue. In practice this meant
// photos got truncated right after the port opened, or whenever the Python driver
// paused for more than ~250 ms.
//
// This class works around it by:
//   • Only writing when Serial confirms the host is connected and polling
//   • Never requesting to write more bytes than the transmit buffer can hold right now
//   • Using a short stall timeout for text commands and a long one for photo data

class UsbLink : public Print {
public:
    void begin() {
        Serial.setTxBufferSize(16384);  // 16 KB transmit buffer — large enough to pipeline several chunks without blocking
        Serial.begin(115200);           // The baud rate doesn't matter for USB CDC, but the API requires a value
        Serial.setTxTimeoutMs(50);      // If the host stops reading, don't block for more than 50 ms before giving up
    }

    // These two write() overrides satisfy the Arduino Print interface.
    // They're called by all the printf/println/print methods we use elsewhere.
    size_t write(uint8_t c) override {
        return write(&c, 1);            // Single-byte version — just calls the buffer version with length 1
    }
    size_t write(const uint8_t *buf, size_t len) override {
        return send(buf, len, 200);     // Text commands and log lines — give up after 200 ms if nobody is listening
    }

    // For photo data we must guarantee every byte arrived — wait up to 5 seconds per chunk
    bool writeAll(const uint8_t *buf, size_t len) {
        return send(buf, len, 5000) == len;     // Returns true only if all 'len' bytes were sent successfully
    }

    // Non-blocking single-byte read — returns -1 if the receive buffer is empty
    int read() { return Serial.available() ? Serial.read() : -1; }

private:
    // Core send loop — writes in chunks that fit without blocking, up to stallMs total idle time
    size_t send(const uint8_t *buf, size_t len, uint32_t stallMs) {
        size_t   done = 0;          // How many bytes we've successfully handed to the USB driver so far
        uint32_t last = millis();   // Timestamp of the last time we made any progress

        while (done < len) {
            if (millis() - last > stallMs) break;   // We've been stuck for stallMs without sending anything — give up

            if (!Serial) { delay(1); continue; }     // Host isn't polling right now — sleep 1 ms and check again

            // Only ask the driver to write as many bytes as fit in the transmit buffer immediately.
            // If we ask for more, write() may decide mid-way that the host has gone away, queue the
            // rest anyway, and return a short count. If we then retry those queued bytes, we'd
            // duplicate them. So we always ask for exactly what fits right now — no more.
            int room = Serial.availableForWrite();          // How many bytes the transmit buffer can accept right now
            if (room <= 0) { delay(1); continue; }          // Buffer full — sleep 1 ms and check again

            size_t chunk = min(len - done, min((size_t)room, (size_t)2048));    // Write at most 2 KB per call even if more would fit — keeps the loop responsive
            size_t n     = Serial.write(buf + done, chunk);                     // Actually send the bytes
            if (n > 0) { done += n; last = millis(); }      // We made progress — advance the pointer and reset the stall timer
            else delay(1);                                   // Nothing sent — sleep 1 ms and try again
        }
        return done;    // Return how many bytes were actually sent
    }
};

static UsbLink Link;    // The single global USB link instance used by all command handlers


// ════════════════════════════════════════════════════════════════════════════════
// CRC-32 CHECKSUM
// ════════════════════════════════════════════════════════════════════════════════
//
// Every image we send includes a CRC-32 so the host can verify that every byte
// arrived intact. We use the same standard algorithm as Python's zlib.crc32() —
// matching implementations on both ends is the whole point.

static uint32_t crcTable[256];     // Pre-computed lookup table — built once at startup by crcInit()

static void crcInit() {
    // Build the standard reflected CRC-32 lookup table using polynomial 0xEDB88320.
    // This is computed once at startup and reused for every checksum calculation.
    for (uint32_t i = 0; i < 256; i++) {
        uint32_t c = i;                                                 // Start with the byte value
        for (int k = 0; k < 8; k++) c = (c & 1) ? 0xEDB88320u ^ (c >> 1) : c >> 1;   // Process each bit
        crcTable[i] = c;    // Store the result in the table so we can look it up instead of recomputing
    }
}

static uint32_t crc32(const uint8_t *data, size_t len) {
    uint32_t c = 0xFFFFFFFFu;                                               // Start with all bits set (CRC-32 convention)
    for (size_t i = 0; i < len; i++) c = crcTable[(c ^ data[i]) & 0xFF] ^ (c >> 8);   // XOR each data byte into the running checksum using the table
    return c ^ 0xFFFFFFFFu;                                                 // Final XOR to invert all bits (CRC-32 convention)
}


// ════════════════════════════════════════════════════════════════════════════════
// HELPERS
// ════════════════════════════════════════════════════════════════════════════════

// Reverse lookup: given a framesize enum, return its human-readable name string
static const char *sizeName(framesize_t s) {
    for (auto &e : SIZES) if (e.size == s) return e.name;  // Walk the table and return the name when found
    return "?";     // Should never happen, but guard against an unknown enum value
}

// Forward lookup: given a size name string, fill 'out' with the enum value
// Returns true on success, false if the string isn't in the table
static bool parseSize(const String &s, framesize_t &out) {
    for (auto &e : SIZES) {
        if (s.equalsIgnoreCase(e.name)) { out = e.size; return true; }  // Case-insensitive match — "hd", "HD", "Hd" all work
    }
    return false;   // Name not recognised
}

// Control the user LED — LOW turns it on (active-low wiring on the XIAO board)
static void led(bool on) { digitalWrite(LED_PIN, on ? LOW : HIGH); }


// ════════════════════════════════════════════════════════════════════════════════
// CAMERA DRIVER INIT
// ════════════════════════════════════════════════════════════════════════════════

static bool initCamera(framesize_t size, pixformat_t format = PIXFORMAT_JPEG, int fbCount = 2) {
    // Build the camera configuration struct that esp_camera_init() needs.
    // All the GPIO numbers come from camera_pins.h so this file is hardware-agnostic.
    camera_config_t c = {};                     // Zero-init so unused fields are always known values

    c.ledc_channel = LEDC_CHANNEL_0;            // LEDC peripheral channel used to generate the sensor's master clock
    c.ledc_timer   = LEDC_TIMER_0;              // LEDC timer associated with that channel

    // 8-bit parallel DVP data bus — these pins carry one byte of pixel data per clock cycle
    c.pin_d0 = Y2_GPIO_NUM;  c.pin_d1 = Y3_GPIO_NUM;  c.pin_d2 = Y4_GPIO_NUM;
    c.pin_d3 = Y5_GPIO_NUM;  c.pin_d4 = Y6_GPIO_NUM;  c.pin_d5 = Y7_GPIO_NUM;
    c.pin_d6 = Y8_GPIO_NUM;  c.pin_d7 = Y9_GPIO_NUM;

    c.pin_xclk  = XCLK_GPIO_NUM;       // Master clock output from ESP32 to the sensor — drives the sensor's internal timing
    c.pin_pclk  = PCLK_GPIO_NUM;       // Pixel clock input from the sensor — one pulse per pixel byte
    c.pin_vsync = VSYNC_GPIO_NUM;      // Vertical sync input — pulses at the start of each new frame
    c.pin_href  = HREF_GPIO_NUM;       // Horizontal reference input — pulses at the start of each new line

    c.pin_sccb_sda = SIOD_GPIO_NUM;    // I2C data line (SCCB is OmniVision's I2C variant) — used to configure sensor registers
    c.pin_sccb_scl = SIOC_GPIO_NUM;    // I2C clock line

    c.pin_pwdn  = PWDN_GPIO_NUM;       // Power-down pin — drive high to put the sensor into low-power sleep
    c.pin_reset = RESET_GPIO_NUM;      // Hardware reset pin — pulse low to reset the sensor's registers

    c.xclk_freq_hz = 20000000;         // 20 MHz master clock — the standard value for the OV5640
    c.pixel_format = format;           // PIXFORMAT_JPEG for compressed frames, PIXFORMAT_GRAYSCALE for raw
    c.frame_size   = size;             // Starting frame resolution — can be changed later via set_framesize()
    c.jpeg_quality = curQuality;       // Starting JPEG compression quality
    c.fb_count     = fbCount;          // Number of frame buffers to allocate in PSRAM
    c.fb_location  = CAMERA_FB_IN_PSRAM;   // Frame buffers go in the external 8 MB PSRAM, not the tiny internal SRAM

    // With two buffers the driver discards old frames and always gives us the newest one.
    // With one buffer it blocks until the frame that's currently being captured finishes.
    c.grab_mode = fbCount > 1 ? CAMERA_GRAB_LATEST : CAMERA_GRAB_WHEN_EMPTY;

    esp_err_t err = esp_camera_init(&c);    // Hand the config to the ESP-IDF camera driver and start the sensor
    if (err != ESP_OK) {
        Link.printf("# camera init at %s failed: 0x%x\n", sizeName(size), err);    // Log the error code for debugging
        return false;   // Init failed — caller decides what to do next
    }
    return true;    // Camera is running
}


// ════════════════════════════════════════════════════════════════════════════════
// SENSOR SETTINGS
// ════════════════════════════════════════════════════════════════════════════════
//
// Called after every camera init and re-init to apply our preferred settings.
//
// The critical change is disabling automatic gain control (AGC) and locking
// the sensor gain at 1× (the minimum). With AGC on, the sensor amplifies weak
// signals in dim conditions — this adds noise and makes the image grainy, which
// is exactly what you don't want when trying to read the fine stripes in a
// Data Matrix barcode. Fixing gain at 1× means the sensor only uses exposure
// time (shutter speed) to control brightness, which is completely noise-free.
// Auto-exposure (AEC) is kept on so the image doesn't go dark in dim light.

static void applySettings() {
    sensor_t *s = esp_camera_sensor_get();  // Get the sensor control struct from the driver
    if (!s) return;                         // Guard: if the driver isn't running, do nothing

    s->set_gain_ctrl(s, 0);     // Disable automatic gain control — the sensor will no longer amplify signals
    s->set_agc_gain(s, 0);      // Set the manual gain register to 0, which the OV5640 maps to 1× (unity gain — no amplification)
    s->set_exposure_ctrl(s, 1); // Keep auto-exposure enabled — brightness is now controlled by shutter time, not amplification
}


// ════════════════════════════════════════════════════════════════════════════════
// SENSOR HEALTH CHECK
// ════════════════════════════════════════════════════════════════════════════════

// Verifies the OV5640 is still responding on its I2C control bus.
// Reads register 0x300A — the high byte of the OV5640 chip ID.
// It should always return 0x56 (the '5' in '5640', stored as a hex byte).
// If it returns anything else, the sensor has hung and needs to be restarted.
static bool sensorResponds() {
    sensor_t *s = esp_camera_sensor_get();              // Get the sensor struct
    if (!s) return false;                               // No sensor object at all — definitely not responding
    if (s->id.PID != OV5640_PID || !s->get_reg) return true;   // Not an OV5640, or no register read function — can't check, assume OK
    return s->get_reg(s, 0x300A, 0xFF) == 0x56;        // Read the chip ID register — 0x56 means the sensor is alive
}


// ════════════════════════════════════════════════════════════════════════════════
// CAMERA RESTART
// ════════════════════════════════════════════════════════════════════════════════
//
// If the sensor stops sending frames, deinitialising and reinitialising the
// camera driver fixes it without needing a full board power cycle.
// All settings (frame size, quality, gain lock) are reapplied so nothing changes
// from the host's perspective.

static bool restartCamera(const char *why) {
    Link.printf("# %s, restarting the camera\n", why);  // Log the reason for the restart

    esp_camera_deinit();    // Tear down the driver — releases frame buffer memory and stops the sensor clock
    delay(50);              // Brief pause to let the sensor fully power down before reinitialising

    cameraOk = initCamera(maxSize);     // Reinitialise at the maximum frame size
    if (!cameraOk) return false;        // Init failed — tell the caller so it can report an error

    sensor_t *s = esp_camera_sensor_get();              // Get the sensor struct for the newly initialised sensor
    if (curSize != maxSize) s->set_framesize(s, curSize);   // Restore the frame size that was in use before the restart
    applySettings();                                    // Relock gain to 1× — settings reset when the sensor reinitialises

    return true;    // Restart succeeded
}


// ════════════════════════════════════════════════════════════════════════════════
// FRAME BUFFER MANAGEMENT
// ════════════════════════════════════════════════════════════════════════════════

// Pull 'n' frames from the camera driver and throw them away immediately.
// Needed after a setting change or restart because the first few frames still
// use the old settings or are from a half-exposed exposure cycle.
static void discardFrames(int n) {
    for (int i = 0; i < n; i++) {
        camera_fb_t *fb = esp_camera_fb_get();  // Grab a frame buffer from the driver
        if (fb) esp_camera_fb_return(fb);       // Hand it straight back — we don't need the data
    }
}

// The JPEG quality level the host most recently asked for.
// We track this separately from curQuality because the driver may temporarily
// bump compression higher if a frame was too large for the buffer — this is
// the target we step back towards once frames are small enough again.
static int baseQuality = DEFAULT_QUALITY;

// Grab a good frame from the camera, handling buffer overflows and sensor freezes.
// 'discard' is how many frames to throw away first (0 = use the newest buffered
// frame immediately, 1+ = wait for that many fresh frames before keeping one).
static camera_fb_t *grabFresh(int discard) {
    int  failures  = 0;     // Count of consecutive failed esp_camera_fb_get() calls
    bool restarted = false; // We only attempt a full camera restart once per photo to avoid a restart loop

    while (true) {
        camera_fb_t *fb = esp_camera_fb_get();  // Ask the driver for the next available frame buffer

        if (!fb) {
            // No frame came back — either it was too large for the frame buffer (dropped silently),
            // or the sensor has stopped sending frames entirely.
            if (++failures > 6) return nullptr;     // Six consecutive failures — something is seriously wrong, give up

            if (!restarted && (!sensorResponds() || failures >= 3)) {
                // The sensor either doesn't respond on I2C, or has failed three times in a row — restart it
                restarted = true;                                                   // Only restart once — avoids an infinite restart loop
                if (!restartCamera("camera stopped sending frames")) return nullptr;    // If the restart itself failed, give up
                discard = 3;    // Discard extra frames after restart to let auto-exposure settle
                continue;       // Try again with the restarted sensor
            }

            // The sensor seems alive but the frame was too big for the buffer — increase compression
            if (curQuality >= 40) return nullptr;   // Already compressing as hard as we're willing to — give up
            curQuality = min(curQuality + 4, 40);   // Step quality up by 4 (more compression, smaller file)
            sensor_t *s = esp_camera_sensor_get();
            s->set_quality(s, curQuality);          // Apply the new quality setting to the sensor
            Link.printf("# frame too large, retrying with JPEG quality %d\n", curQuality); // Log so the host can see why quality changed
            discard = 1;    // Discard the next frame — it may still be encoded at the old quality setting
            continue;       // Try again with the new quality
        }

        // We got a frame — do we need to throw it away first?
        if (discard > 0) {
            discard--;                      // Count down the discard counter
            esp_camera_fb_return(fb);       // Return the buffer to the driver — we don't need this frame
            continue;                       // Loop back and get the next one
        }

        // Frame is good and discard counter is zero — check if we can ease compression back
        // "Safe" means the file is less than half the threshold where buffer overflows start
        size_t limit = (size_t)fb->width * fb->height / 5;     // Approximate max safe JPEG size for this resolution
        if (curQuality > baseQuality && fb->len < limit / 2) {  // We've been over-compressing and the file is now small enough
            curQuality = max(baseQuality, curQuality - 2);      // Step quality back down by 2 towards what the host asked for
            sensor_t *s = esp_camera_sensor_get();
            s->set_quality(s, curQuality);  // Apply the relaxed quality setting
        }

        return fb;  // This frame is good — give it to the caller
    }
}


// ════════════════════════════════════════════════════════════════════════════════
// CAMERA STARTUP
// ════════════════════════════════════════════════════════════════════════════════

static void setupCamera() {
    if (!psramFound()) {
        // Without PSRAM we can't fit a 5 MP frame in memory — the host can still use smaller sizes
        Link.println("# no PSRAM found: large photos will not fit");
    }

    cameraOk = initCamera(FRAMESIZE_QSXGA);     // Try the OV5640's full 5 MP resolution first
    maxSize  = FRAMESIZE_QSXGA;                 // Remember this as the maximum even if init fails (will be overwritten on success)

    if (!cameraOk) {
        cameraOk = initCamera(FRAMESIZE_UXGA);  // 5 MP failed — fall back to 1600×1200 which every camera driver can handle
        maxSize  = FRAMESIZE_UXGA;              // Update the maximum to match what actually worked
    }

    if (!cameraOk) {
        Link.println("# camera not found: check the ribbon cable");   // Both sizes failed — hardware problem
        return;     // Nothing more we can do — the host will get errors on every capture attempt
    }

    curSize = maxSize;                          // Set the current size to match what we just initialised
    sensor_t *s = esp_camera_sensor_get();      // Get the sensor struct so we can read its chip ID
    Link.printf("# camera ready: sensor PID 0x%04x, %s\n", s->id.PID, sizeName(curSize));  // Log which sensor was found and at what size

    discardFrames(5);   // The first few frames are always dark while auto-exposure and white balance settle — throw them away
    applySettings();    // Lock the gain at 1× immediately — cleaner images from the very first real frame
}


// ════════════════════════════════════════════════════════════════════════════════
// COMMAND HANDLERS
// ════════════════════════════════════════════════════════════════════════════════

static void cmdInfo() {
    // Collect hardware info and send it back as a single line the host can parse
    sensor_t *s = cameraOk ? esp_camera_sensor_get() : nullptr;    // Only get the sensor if the camera is working
    Link.printf(
        "INFO chip=%s rev=%d psram=%u sensor=0x%04x size=%s max=%s quality=%d\n",
        ESP.getChipModel(),         // Chip name string, e.g. "ESP32-S3"
        ESP.getChipRevision(),      // Silicon revision number
        (unsigned)ESP.getPsramSize(),   // External PSRAM size in bytes
        s ? s->id.PID : 0,          // Sensor chip ID (0x5640 for OV5640), or 0 if the camera isn't working
        sizeName(curSize),          // Current frame size name
        sizeName(maxSize),          // Maximum supported frame size name
        curQuality                  // Current JPEG quality setting
    );
}

static void cmdCapture(const String &args) {
    if (!cameraOk) { Link.println("ERR camera not found"); return; }    // Camera never initialised — refuse immediately

    // Parse optional tokens from the argument string.
    // The host can send any combination of SIZE, QUALITY, and FAST in any order.
    String      a       = args; a.trim();   // Working copy of the argument string with whitespace stripped
    framesize_t want    = curSize;          // Default to the size currently set on the sensor
    int         quality = -1;              // -1 means "no change" — keep the current quality
    bool        fast    = false;           // False means wait for a fresh frame; true means use the newest buffered one

    while (a.length()) {
        int    sp  = a.indexOf(' ');                            // Find the next space (or -1 if this is the last token)
        String tok = sp < 0 ? a : a.substring(0, sp);          // Extract the token up to the space
        a = sp < 0 ? "" : a.substring(sp + 1);                 // Advance past the token and the space
        a.trim();                                               // Strip any extra whitespace

        framesize_t fs;
        if      (parseSize(tok, fs))                 want    = fs;                          // Recognised size name
        else if (tok.equalsIgnoreCase("FAST"))        fast    = true;                        // FAST keyword
        else if (tok.toInt() > 0)                    quality = constrain(tok.toInt(), 4, 63);   // Quality number — clamp to valid range
        else { Link.printf("ERR unknown option %s\n", tok.c_str()); return; }   // Unrecognised token
    }

    if (want > maxSize) {
        // The host asked for a size bigger than this sensor supports — refuse with a clear error
        Link.printf("ERR %s is larger than this camera allows (%s)\n", sizeName(want), sizeName(maxSize));
        return;
    }

    // Apply any setting changes to the sensor before capturing
    sensor_t *s       = esp_camera_sensor_get();    // Get the sensor control struct
    bool      changed = false;                      // Track whether any settings actually changed

    if (want != curSize) {
        s->set_framesize(s, want);  // Change the sensor's output resolution
        curSize = want;             // Remember the new size
        changed = true;             // We'll need to discard stale frames at the old size
    }
    if (quality > 0 && quality != baseQuality) {
        baseQuality = quality;              // Remember the host's target quality
        if (quality != curQuality) {        // Only call the sensor API if the value actually changed
            s->set_quality(s, quality);     // Apply the new quality to the sensor
            curQuality = quality;           // Keep our tracking variable in sync
            changed    = true;              // We'll need to discard stale frames at the old quality
        }
    }

    led(true);  // Light the LED to show a capture is in progress

    // Choose how many frames to discard based on what changed:
    //   changed → 3: flush all frames still encoded at the old settings
    //   fast    → 0: take the newest frame already in the buffer (fastest option)
    //   normal  → 1: wait for a frame that started after this command arrived
    camera_fb_t *fb = grabFresh(changed ? 3 : (fast ? 0 : 1));

    led(false); // Turn the LED off now that we have the frame (or failed)

    if (!fb) {
        Link.println("ERR capture failed: no frame from the camera (check the ribbon cable)");
        return;     // Can't send anything useful — tell the host
    }

    // Send the header line with the transfer metadata
    uint32_t crc = crc32(fb->buf, fb->len);     // Compute the checksum now while the buffer is still valid
    Link.printf("IMG %u %u %u %08x\n",
                (unsigned)fb->len, (unsigned)fb->width, (unsigned)fb->height, (unsigned)crc);  // <bytes> <width> <height> <crc32 hex>

    bool ok = Link.writeAll(fb->buf, fb->len);  // Stream all the JPEG bytes — this blocks until the host has received them
    esp_camera_fb_return(fb);                   // Return the frame buffer to the driver as soon as we're done — don't hold it

    if (ok) Link.print("\nEND\n");  // Send the terminator so the host knows the transfer is complete; only if everything was sent
}

// Restore the camera to JPEG mode after a RAW capture.
// RAW requires reinitialising the sensor in greyscale mode, so we have to
// reinitialise it in JPEG mode afterwards and restore our settings.
static void restoreJpeg() {
    esp_camera_deinit();                    // Tear down the greyscale driver
    delay(50);                              // Brief pause before reinitialising
    cameraOk = initCamera(maxSize);         // Reinitialise in JPEG mode at the maximum size
    if (!cameraOk) return;                  // Init failed — camera is broken, don't try to configure it
    sensor_t *s = esp_camera_sensor_get();
    if (curSize != maxSize) s->set_framesize(s, curSize);   // Restore the frame size that was in use
    s->set_quality(s, curQuality);          // Restore the JPEG quality that was in use
    applySettings();                        // Relock gain — settings reset when the sensor reinitialises
    discardFrames(3);                       // Throw away the first few frames while exposure settles
}

static void cmdRaw() {
    // Send a full-resolution uncompressed greyscale photo.
    // We use greyscale (not colour) because a full-res colour frame is ~10 MB — too large for PSRAM.
    // Greyscale is ~5 MB, which fits. Data Matrix codes only need greyscale anyway.
    if (!cameraOk) { Link.println("ERR camera not found"); return; }

    led(true);  // Turn on the LED — this will take a few seconds

    esp_camera_deinit();    // Tear down the JPEG driver so we can reinitialise in greyscale mode
    delay(50);              // Brief pause before reinitialising

    if (!initCamera(maxSize, PIXFORMAT_GRAYSCALE, 1)) {     // Reinitialise with greyscale format and ONE frame buffer
        led(false);         // Init failed — turn off the LED
        restoreJpeg();      // Try to restore JPEG mode so the camera isn't left in an broken state
        Link.println("ERR raw photos are not supported by this camera");
        return;
    }

    // The sensor starts fresh from its defaults here with AGC re-enabled — wait for 7 frames
    // to let the auto-exposure algorithm settle, then keep the 8th frame.
    camera_fb_t *fb = nullptr;  // Will hold the frame we keep
    for (int i = 0; i < 8; i++) {
        fb = esp_camera_fb_get();                                           // Grab the next frame
        if (i < 7 && fb) { esp_camera_fb_return(fb); fb = nullptr; }       // Discard the first 7; keep the 8th
    }

    led(false); // Turn off the LED — the capture is done

    if (!fb) {
        restoreJpeg();  // No frame arrived — restore JPEG mode before reporting the error
        Link.println("ERR raw capture failed: no frame from the camera");
        return;
    }

    // Send the RAW header with GRAY marker so the host knows this isn't JPEG
    uint32_t crc = crc32(fb->buf, fb->len);     // Compute CRC before returning the buffer
    Link.printf("RAW %u %u %u %08x GRAY\n",
                (unsigned)fb->len, (unsigned)fb->width, (unsigned)fb->height, (unsigned)crc);  // <bytes> <width> <height> <crc32> GRAY

    bool ok = Link.writeAll(fb->buf, fb->len);  // Stream all the raw pixel bytes
    esp_camera_fb_return(fb);                   // Return the buffer immediately after streaming

    if (ok) Link.print("\nEND\n");  // Terminator — only sent if all bytes were delivered successfully

    restoreJpeg();  // Switch back to JPEG mode so the next CAP command works normally
}


// ════════════════════════════════════════════════════════════════════════════════
// COMMAND DISPATCHER
// ════════════════════════════════════════════════════════════════════════════════

static void handleLine(String line) {
    line.trim();                        // Strip leading/trailing whitespace and the newline character
    if (!line.length()) return;         // Ignore completely blank lines

    int    sp   = line.indexOf(' ');    // Find the first space that separates the command from its arguments
    String cmd  = sp < 0 ? line           : line.substring(0, sp);     // Everything before the first space is the command
    String args = sp < 0 ? String("")     : line.substring(sp + 1);    // Everything after is the arguments (may be empty)
    cmd.toUpperCase();                  // Commands are case-insensitive — normalise to uppercase for comparison

    if      (cmd == "PING")  Link.println("PONG");          // Health check — just reply PONG
    else if (cmd == "INFO")  cmdInfo();                      // Hardware info request
    else if (cmd == "CAP")   cmdCapture(args);               // JPEG capture with optional size/quality/fast arguments
    else if (cmd == "RAW")   cmdRaw();                       // Uncompressed greyscale capture
    else if (cmd == "RESET") {
        if (!cameraOk) setupCamera();                        // Camera never started — try initialising it now
        else           restartCamera("restart requested");   // Camera is running — do a full reinit
        Link.println(cameraOk ? "OK camera restarted" : "ERR camera not found");   // Report success or failure
    }
    else Link.printf("ERR unknown command %s\n", cmd.c_str());   // Unrecognised command — tell the host
}


// ════════════════════════════════════════════════════════════════════════════════
// ARDUINO ENTRY POINTS
// ════════════════════════════════════════════════════════════════════════════════

void setup() {
    pinMode(LED_PIN, OUTPUT);   // Configure the LED pin as an output so we can drive it
    led(false);                 // Start with the LED off — it will light up during captures
    Link.begin();               // Set up the USB serial link with our custom buffer management
    crcInit();                  // Build the CRC-32 lookup table — do this once at startup
    delay(200);                 // Wait 200 ms for the USB connection to fully enumerate before we start printing
    setupCamera();              // Initialise the OV5640 sensor and lock the gain settings
}

void loop() {
    // Read incoming bytes one at a time and assemble them into command lines.
    // When a newline arrives, dispatch the complete line to handleLine().
    static String line;     // Persists between loop() calls — holds the line being assembled
    int  ch  = -1;          // The most recently read character, or -1 if the buffer was empty
    bool any = false;       // True if at least one character arrived this iteration

    while ((ch = Link.read()) >= 0) {   // Keep reading until the receive buffer is empty
        any = true;                     // We got at least one byte
        if (ch == '\n') {
            handleLine(line);           // Complete line received — dispatch it to the command handler
            line = "";                  // Reset the buffer for the next command
        } else if (ch != '\r' && line.length() < 80) {
            line += (char)ch;           // Append the character; ignore CR (Windows line endings); cap at 80 chars
        }
    }

    if (!any) delay(2);     // Nothing arrived this iteration — sleep 2 ms so we don't spin the CPU at 100%
}
