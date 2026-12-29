// Camera GPIO pin assignments for the XIAO ESP32-S3 Sense camera connector (24-pin ribbon).
// If your board wires the camera differently, only change the numbers here — the firmware uses these names everywhere.
#pragma once  // tell the compiler to include this file only once, even if multiple files reference it

// Power-down and hardware-reset pins — the OV5640 on the XIAO Sense board has neither wired up,
// so -1 tells the ESP camera driver to skip those control lines entirely.
#define PWDN_GPIO_NUM   -1   // power-down pin: not connected on this board
#define RESET_GPIO_NUM  -1   // hardware reset pin: not connected, driver uses software reset instead

// Clock and I2C configuration bus pins — XCLK drives the sensor's internal clock (fed from the ESP);
// SIOD/SIOC are the two-wire SCCB bus (a close relative of I2C) used to send settings to the camera.
#define XCLK_GPIO_NUM   10   // master clock output to the OV5640 sensor (~20 MHz)
#define SIOD_GPIO_NUM   40   // SCCB data line (like I2C SDA) — used to read/write sensor registers
#define SIOC_GPIO_NUM   39   // SCCB clock line (like I2C SCL)

// Parallel pixel data bus — the OV5640 pushes raw pixel bytes out on 8 data lines (Y2–Y9) in parallel.
// Y9 is the most-significant bit and Y2 the least-significant; together they form one byte per clock.
#define Y9_GPIO_NUM     48   // pixel data bit 7 (MSB)
#define Y8_GPIO_NUM     11   // pixel data bit 6
#define Y7_GPIO_NUM     12   // pixel data bit 5
#define Y6_GPIO_NUM     14   // pixel data bit 4
#define Y5_GPIO_NUM     16   // pixel data bit 3
#define Y4_GPIO_NUM     18   // pixel data bit 2
#define Y3_GPIO_NUM     17   // pixel data bit 1
#define Y2_GPIO_NUM     15   // pixel data bit 0 (LSB)

// Synchronisation signals — these three lines tell the ESP32 exactly when each pixel, line, and frame starts.
#define VSYNC_GPIO_NUM  38   // vertical sync: pulses once per frame to mark the start of a new image
#define HREF_GPIO_NUM   47   // horizontal reference: high while the sensor is outputting a valid pixel row
#define PCLK_GPIO_NUM   13   // pixel clock: each rising edge means one new pixel byte is ready on Y2–Y9
