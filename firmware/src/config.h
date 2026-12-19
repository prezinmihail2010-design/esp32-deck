#pragma once

/* ============================================================================
 *  esp32-Deck - HARDWARE CONFIGURATION
 * ----------------------------------------------------------------------------
 *  All pin assignments, calibration values, motor limits and tunables live
 *  here.  The display pins are repeated in platformio.ini because TFT_eSPI
 *  needs them as compiler definitions (USER_SETUP_LOADED=1).  If you change a
 *  TFT pin, change it in BOTH files.
 *
 *  Target board : ESP32 DevKit (ESP32-WROOM-32, 30-pin)
 *  Framework    : Arduino / PlatformIO
 * ==========================================================================*/

/* --------------------------------------------------------------------------
 *  Identification and USB serial link
 * ------------------------------------------------------------------------*/
#define FW_VERSION                    "1.2.0"
#define SERIAL_BAUD                   115200
#define SERIAL_RX_BUFFER              1024

/* PC is considered online while PING/commands arrive within this window. */
#define LINK_TIMEOUT_MS               5000UL

/* --------------------------------------------------------------------------
 *  I2C bus: MCP23017 (0x20) + SCD41 (0x62)
 * ------------------------------------------------------------------------*/
#define PIN_I2C_SDA                   21
#define PIN_I2C_SCL                   22
#define I2C_CLOCK_HZ                  100000UL

#define I2C_ADDR_MCP23017             0x20
#define I2C_ADDR_SCD41                0x62

/* MCP23017 port expander pin map (bit numbers in GPIOA/GPIOB). */
#define MCP_BTN1_BIT                  0     /* GPA0 */
#define MCP_BTN2_BIT                  1     /* GPA1 */
#define MCP_BTN3_BIT                  2     /* GPA2 */
#define MCP_BTN4_BIT                  3     /* GPA3 */
#define MCP_BTN5_BIT                  4     /* GPA4 */
#define MCP_BTN6_BIT                  5     /* GPA5 */
#define MCP_BTN7_BIT                  6     /* GPA6 */
#define MCP_BTN8_BIT                  7     /* GPA7 */
#define MCP_BTN9_BIT                  8     /* GPB0 */
#define MCP_MODE_LEFT_BIT             10    /* GPB2, LOW in left position   */
#define MCP_MODE_RIGHT_BIT            11    /* GPB3, LOW in right position  */
#define MCP_MIC_TOUCH_BIT             12    /* GPB4, HIGH while touched     */

/* Buttons/mode/touch are all configured as INPUT_PULLUP on the MCP23017. */
#define MCP_BUTTON_COUNT              9
#define MCP_USED_MASK                 0x1DFFUL  /* bits 0..12, without GPB1 (9) */

#define MCP_REINIT_INTERVAL_MS        3000UL

/* --------------------------------------------------------------------------
 *  2.4" TFT SPI module on ST7789V. The matrix is 240x320 in its native
 *  orientation; platformio.ini passes -DST7789_DRIVER=1, TFT_WIDTH=240 and
 *  TFT_HEIGHT=320. SCREEN_ROTATION below turns it into landscape 320x240.
 * ------------------------------------------------------------------------*/
#define PIN_TFT_CS                    5
#define PIN_TFT_RST                   4
#define PIN_TFT_DC                    2
#define PIN_TFT_MOSI                  23
#define PIN_TFT_SCLK                  18
#define PIN_TFT_MISO                  (-1)

/* Backlight LED cathode is driven by GPIO 15 (moved from the fixed 3.3 V
 * rail), so the firmware can physically extinguish the backlight in sleep. */
#define TFT_BL                        15
#define TFT_BL_ACTIVE_HIGH            1

/* Screensaver: the decoded video (or the built-in procedural animation) uses
 * the same landscape 320x240 canvas as the main UI.  JPEG frames are encoded
 * as 320 px wide by 240 px high, with rotation already applied on the PC. */
#define SAVER_W                        320
#define SAVER_H                        240
#define SAVER_DEFAULT_FPS              10UL  /* new clips default, same as GUI */
#define SAVER_MIN_FPS                  1UL
#define SAVER_MAX_FPS                  30UL
#define SAVER_FILE                     "/idle.mjpeg"
#define SAVER_TMP_FILE                 "/idle.tmp"
#define SAVER_FORMAT_FILE              "/idle.v2" /* metadata: fps=<N> */
#define SAVER_MAX_FRAME_BYTES          65536UL
#define SAVER_DEFAULT_ENABLED          true
#define SAVER_DEFAULT_TIMEOUT_SEC      30
#define SAVER_DEFAULT_LOOP_SEC         10
#define SAVER_MIN_TIMEOUT_SEC          3
#define SAVER_MAX_TIMEOUT_SEC          3600
#define SAVER_MIN_LOOP_SEC             2
#define SAVER_MAX_LOOP_SEC             300
/* During MJPEG playback poll the physical inputs from inside the JPEG block
 * callback as well, so a button press is never missed while SPI is busy. */
#define SAVER_INPUT_POLL_MS            5UL

/* Serial upload protocol limits.  Raw chunks are 1024 bytes; every chunk is
 * flow-controlled by IDLE_DATA -> IDLE_GO -> <raw bytes> -> IDLE_ACK. */
#define UPLOAD_CHUNK_MAX               1024
#define UPLOAD_RAW_MODE_TIMEOUT_MS     4000UL
#define UPLOAD_MAX_BYTES               3400000UL
#define UPLOAD_WRITE_BUFFER            4096

/* Orientation. ST7789V's native frame is portrait 240x320. Rotation 1 swaps
 * it to 320x240 for the UI and screensaver; use 3 if the module is mounted
 * upside down. */
#define SCREEN_ROTATION               1
#define TFT_INVERT_COLORS             0
#define TFT_UI_REFRESH_MS             50UL
#define TFT_SPI_HZ                    27000000UL   /* must match platformio.ini */

#if defined(TFT_WIDTH) && defined(TFT_HEIGHT)
#if (TFT_WIDTH != 240) || (TFT_HEIGHT != 320)
#error "esp32-Deck expects an ST7789V 240x320 panel; check TFT_WIDTH/TFT_HEIGHT in platformio.ini"
#endif
#endif

#if (SCREEN_ROTATION != 1) && (SCREEN_ROTATION != 3)
#error "SCREEN_ROTATION must select a landscape orientation (1 or 3)"
#endif

/* --------------------------------------------------------------------------
 *  TTP223 touch #2 - power / sleep (connected directly to ESP32)
 * ------------------------------------------------------------------------*/
#define PIN_TOUCH_POWER               33
#define TOUCH_POWER_ACTIVE_HIGH       1

/* --------------------------------------------------------------------------
 *  Motorized ALPS fader + TB6612FNG
 * ------------------------------------------------------------------------*/
#define PIN_MOTOR_PWM                 27      /* PWMA */
#define PIN_MOTOR_AIN2                26
#define PIN_MOTOR_AIN1                25

#define MOTOR_PWM_FREQ_HZ             20000
#define MOTOR_PWM_RESOLUTION_BITS     8
#define MOTOR_PWM_CHANNEL             0

/* Hardware current limit: MT3608 is fed from VIN through the ESP32 Schottky
 * diode (~0.8 A).  Never raise this above 70 % (178/255). */
#define MOTOR_MAX_PWM_PCT             70
#define MOTOR_MAX_PWM_DUTY            ((255 * MOTOR_MAX_PWM_PCT) / 100)

/* Minimum drive that still overcomes the fader's static friction. */
#define MOTOR_MIN_PWM_PCT             12

/* P/PD regulator.  KP is duty percent per percent of position error.
 * KD is duty percent per percent/second of measured velocity. */
#define MOTOR_KP                      8.0f
#define MOTOR_KD                      0.03f

/* Soft-ramp, in PWM counts per 4 ms control tick. */
#define MOTOR_RAMP_UP_STEP            3
#define MOTOR_RAMP_DOWN_STEP          8

#define MOTOR_DEADBAND_PCT            1.5f
#define MOTOR_SETTLE_TICKS            3
#define MOTOR_SETTLE_MAX_VELOCITY     20.0f  /* percent per second */
#define MOTOR_CONTROL_PERIOD_MS       4
#define MOTOR_TIMEOUT_MS              800UL
#define MOTOR_BRAKE_HOLD_MS           300UL
#define MOTOR_MANUAL_OVERRIDE_PCT     2.0f
/* Require the >2% displacement to persist for ~60 ms; brief vibration
 * spikes shorter than that must not wake the screensaver or enter manual. */
#define MOTOR_MANUAL_CONFIRM_TICKS    15
/* After manual mode is latched, emit another FADER/activity event only after
 * the fader has moved more than this percentage from the last reported value.
 * Sub-2% ADC jitter then cannot produce a stream of events/idle wakeups. */
#define MOTOR_FADER_REPORT_PCT        2.0f
#define MOTOR_MANUAL_LOCKOUT_MS       500UL   /* settle time after a PC move */
#define MOTOR_FADER_SEND_MS           40UL    /* 25 Hz while moved by hand */

/* Loop-back guard: a VOL:<n> that arrives right after the user moved the
 * fader by hand is the echo of our own FADER:<n> (the PC has already applied
 * it to Windows).  Ignoring it for 250 ms prevents the motor from fighting
 * the hand and keeps the two directions from oscillating. */
#define MOTOR_MANUAL_FEEDBACK_LOCKOUT_MS  250UL

/* Set these to true if the mechanism moves in the opposite direction.
 * No rewiring is required. */
#define INVERT_MOTOR_DIR              true
#define INVERT_FADER_POT              false

/* --------------------------------------------------------------------------
 *  Fader potentiometer (GPIO 34 / ADC1_CH6)
 * ------------------------------------------------------------------------*/
#define PIN_FADER_POT                 34
#define ADC_MIN                       250
#define ADC_MAX                       3900
#define ADC_SAMPLES                   5
#define ADC_EMA_ALPHA                 0.30f
#define ADC_JUMP_RAW                  140     /* fast re-sync after a big step */

/* --------------------------------------------------------------------------
 *  Rotary encoder
 * ------------------------------------------------------------------------*/
#define PIN_ENC_CLK                   16
#define PIN_ENC_DT                    17
#define PIN_ENC_SW                    32
#define ENCODER_STEPS_PER_DETENT      4
#define INVERT_ENCODER                false

/* --------------------------------------------------------------------------
 *  Debounce
 * ------------------------------------------------------------------------*/
#define BUTTON_DEBOUNCE_MS            25
#define MODE_DEBOUNCE_MS              25
#define ENC_SW_DEBOUNCE_MS            25
#define TOUCH_DEBOUNCE_MS             25
#define IO_POLL_PERIOD_MS             5

/* --------------------------------------------------------------------------
 *  SCD41 climate sensor
 * ------------------------------------------------------------------------*/
#define SCD_READ_INTERVAL_MS          5000UL
#define SCD_RETRY_INTERVAL_MS         15000UL

/* --------------------------------------------------------------------------
 *  Protocol / UI limits
 * ------------------------------------------------------------------------*/
#define APP_NAME_MAX                  31
#define SERIAL_LINE_MAX               96

/* The protocol uses only printable ASCII. */
#define PROTOCOL_KEY_MAX              16
#define PROTOCOL_VALUE_MAX            48

/* --------------------------------------------------------------------------
 *  Safety compile-time checks
 * ------------------------------------------------------------------------*/
#if (MOTOR_MAX_PWM_PCT > 70)
#error "MOTOR_MAX_PWM_PCT must never exceed 70 percent (MT3608 is fed via VIN)"
#endif

#if ((255 * MOTOR_MAX_PWM_PCT / 100) > 178)
#error "Motor duty limit exceeds 178/255 (~70 percent)"
#endif
