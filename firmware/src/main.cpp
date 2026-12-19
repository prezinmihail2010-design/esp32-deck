/* ============================================================================
 *  MODULAR PC CONTROLLER - ESP32 FIRMWARE
 * ----------------------------------------------------------------------------
 *  Features
 *    - motorized ALPS fader with closed-loop PD control, 20 kHz PWM, soft ramp,
 *      70 % hardware-current-safe duty limit and an 800 ms travel timeout;
 *    - manual-override detection with a smooth 25 Hz FADER stream to the PC;
 *    - 9 macro buttons, 3-position mode switch, encoder and two TTP223 touch
 *      keys, all debounced;
 *    - SCD41 CO2 / temperature / humidity monitoring every 5 s;
 *    - minimalist black & white 320x240 landscape UI (ST7789V, rotation 1)
 *      drawn directly on the panel with cached, flicker-free partial
 *      redraws and setTextPadding() number fields (no sprites);
 *    - power/sleep touch key that blanks and sleeps the panel and disables the
 *      motor and all controls except the power key itself;
 *    - line-based USB serial protocol at 115200 baud.
 *
 *  FreeRTOS layout
 *    core 1, priority 6 : motorTask  - ADC + motor loop at 250 Hz (4 ms)
 *    core 0, priority 2 : ioTask     - serial, I2C, UI, SCD41, buttons
 *    core 1, priority 1 : Arduino loop() - idle
 *
 *  The motor task never touches I2C, SPI or Serial, so display and sensor
 *  operations cannot disturb the 4 ms control loop.
 * ==========================================================================*/

#include <Arduino.h>
#include <Wire.h>
#include <SPI.h>
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include <TFT_eSPI.h>
#include <Adafruit_MCP23X17.h>
#include <SensirionI2cScd4x.h>
#include <LittleFS.h>
#include <Preferences.h>
#include <TJpg_Decoder.h>

/* LOAD_GFXFF=1 in platformio.ini makes TFT_eSPI include all FreeFonts; the
 * FreeSans/FreeSansBold faces used below are therefore already declared. */

#include "config.h"

/* ============================================================================
 *  GLOBAL OBJECTS AND SHARED STATE
 * ==========================================================================*/
TFT_eSPI tft;
Adafruit_MCP23X17 mcp;
SensirionI2cScd4x scd4x;

static portMUX_TYPE gStateMux = portMUX_INITIALIZER_UNLOCKED;
static portMUX_TYPE gEncoderMux = portMUX_INITIALIZER_UNLOCKED;

/* ---- shared between motor and UI tasks (guarded by gStateMux) ---- */
static volatile float    gTargetPct = 0.0f;
static volatile bool     gTargetActive = false;
static volatile uint32_t gTargetSeq = 0;
static volatile bool     gSleeping = false;
static volatile float    gActualPct = 0.0f;
static volatile uint8_t  gFaderPendingPct = 0;
static volatile bool     gFaderPending = false;
static volatile bool     gManualUi = false;
/* millis() of the last fader change made by hand (written by motorTask). */
static volatile uint32_t gLastManualMs = 0;

/* Read-only motor diagnostics exposed by the DIAG command. */
static volatile uint16_t gDiagRawAdc = 0;
static volatile uint16_t gDiagFilteredAdc = 0;
static volatile uint8_t  gDiagMotorState = 0;
static volatile uint8_t  gDiagPwm = 0;
static volatile int8_t   gDiagDir = 0;
static volatile uint32_t gDiagMoveMs = 0;

/* ---- UI/IO-task private state (no other task writes these) ---- */
static int      gMode = 2;
static bool     gOnline = false;
static bool     gMicMuted = false;
static uint32_t gLastRxMs = 0;
static bool     gClimateValid = false;
static uint16_t gCo2 = 0;
static float    gTemperature = 0.0f;
static float    gHumidity = 0.0f;
static char     gAppName[APP_NAME_MAX + 1] = "SYSTEM MASTER";
static volatile bool gForceUiRedraw = false;

/* ---- idle screensaver state (owned by ioTask) ---- */
static Preferences gPrefs;
static bool     gSaverEnabled = SAVER_DEFAULT_ENABLED;
static uint32_t gSaverTimeoutSec = SAVER_DEFAULT_TIMEOUT_SEC;
static uint32_t gSaverLoopSec = SAVER_DEFAULT_LOOP_SEC;
static uint32_t gSaverVideoFps = SAVER_DEFAULT_FPS;
static uint32_t gLastActivityMs = 0;
static volatile bool gSaverActive = false;
static bool     gSaverUsingVideo = false;
static bool     gSaverDecodeActive = false;
static bool     gSaverAbortDecode = false;
static uint32_t gSaverLastInputPollMs = 0;
static uint32_t gSaverCycleStartMs = 0;
static uint32_t gSaverNextFrameMs = 0;
static File     gSaverFile;
static uint32_t gSaverFramesDrawn = 0;
static uint32_t gSaverFrameIndex = 0;
static uint32_t gSaverVideoFrameCount = 0;
static int32_t  gSaverLastVideoTarget = -1;
static uint32_t gObservedManualMs = 0;
static int      gProcRing[3] = {-1, -1, -1};
static int      gProcDot = -1;

/* Forward declarations for the screensaver and LittleFS upload receiver. */
static bool idleJpegOutput(int16_t x, int16_t y, uint16_t w, uint16_t h,
                           uint16_t *bitmap);
static void idleNoteActivity(uint32_t now);
static void idleStopScreensaver();
static void idleAbortForPowerSleep();
static void pollPowerTouch(uint32_t now);
static void pollMcpInputs(uint32_t now);
static void pollEncoder(uint32_t now);
static void loadSaverConfig();
static void saveSaverConfig();
static void uploadAbort(bool notify);
static void sendIdleInfo();

/* ---- I2C peripherals ---- */
static bool     gMcpOnline = false;
static uint16_t gLastMcpGpio = 0xFFFF;
static uint32_t gNextMcpInitMs = 0;
static bool     gScdStarted = false;
static uint32_t gNextScdInitMs = 0;

/* ============================================================================
 *  SMALL UTILITIES
 * ==========================================================================*/
static inline bool elapsed(uint32_t now, uint32_t since, uint32_t interval) {
  return (int32_t)(now - since) >= (int32_t)interval;
}

static inline float clampFloat(float v, float lo, float hi) {
  if (v < lo) return lo;
  if (v > hi) return hi;
  return v;
}

static inline int clampInt(int v, int lo, int hi) {
  if (v < lo) return lo;
  if (v > hi) return hi;
  return v;
}

/* ============================================================================
 *  UI PALETTE - strict black & white
 * ----------------------------------------------------------------------------
 *  Four colours only: black background, white primary text / bars / frames,
 *  neutral grey 0x8410 for secondary captions and rules, and a single muted
 *  red accent used exclusively for "MIC MUTED" and CO2 > 1200 ppm.
 * ==========================================================================*/
static const uint16_t C_BG     = 0x0000;   /* pure black                     */
static const uint16_t C_WHITE  = 0xFFFF;   /* primary text, frame, bar fill  */
static const uint16_t C_GRAY   = 0x8410;   /* neutral grey captions / rules  */
static const uint16_t C_ACCENT = 0xD8E4;   /* muted red, critical states     */

static const char *modeLabel(int mode) {
  switch (mode) {
    case 1:  return "MASTER";
    case 2:  return "APP SELECT";
    default: return "CUSTOM";
  }
}

/* ============================================================================
 *  MOTOR DRIVER (TB6612FNG)
 * ==========================================================================*/
#if defined(ESP_ARDUINO_VERSION_MAJOR) && (ESP_ARDUINO_VERSION_MAJOR >= 3)
static void pwmInit() {
  ledcAttach(PIN_MOTOR_PWM, MOTOR_PWM_FREQ_HZ, MOTOR_PWM_RESOLUTION_BITS);
}
static void pwmWrite(uint8_t duty) {
  ledcWrite(PIN_MOTOR_PWM, duty);
}
#else
static void pwmInit() {
  ledcSetup(MOTOR_PWM_CHANNEL, MOTOR_PWM_FREQ_HZ, MOTOR_PWM_RESOLUTION_BITS);
  ledcAttachPin(PIN_MOTOR_PWM, MOTOR_PWM_CHANNEL);
}
static void pwmWrite(uint8_t duty) {
  ledcWrite(MOTOR_PWM_CHANNEL, duty);
}
#endif

static void motorCoast() {
  pwmWrite(0);
  digitalWrite(PIN_MOTOR_AIN1, LOW);
  digitalWrite(PIN_MOTOR_AIN2, LOW);
}

static void motorBrake() {
  /* Dynamic braking: both low-side switches on, PWM off. */
  pwmWrite(0);
  digitalWrite(PIN_MOTOR_AIN1, HIGH);
  digitalWrite(PIN_MOTOR_AIN2, HIGH);
}

static void motorDrive(int8_t direction, uint8_t duty) {
  if (direction == 0 || duty == 0) {
    motorCoast();
    return;
  }
  bool forward = (direction > 0);
  if (INVERT_MOTOR_DIR) forward = !forward;
  digitalWrite(PIN_MOTOR_AIN1, forward ? HIGH : LOW);
  digitalWrite(PIN_MOTOR_AIN2, forward ? LOW : HIGH);
  pwmWrite(duty);
}

static void motorInit() {
  pinMode(PIN_MOTOR_AIN1, OUTPUT);
  pinMode(PIN_MOTOR_AIN2, OUTPUT);
  pinMode(PIN_MOTOR_PWM, OUTPUT);
  digitalWrite(PIN_MOTOR_AIN1, LOW);
  digitalWrite(PIN_MOTOR_AIN2, LOW);
  pwmInit();
  pwmWrite(0);
}

/* ============================================================================
 *  DEBOUNCE HELPERS
 * ==========================================================================*/
struct DebouncedInput {
  bool stable = false;
  bool rawLast = false;
  bool initialised = false;
  uint32_t changedAt = 0;

  void seed(bool active, uint32_t now) {
    stable = active;
    rawLast = active;
    changedAt = now;
    initialised = true;
  }

  /* Returns true exactly on a stable state transition. */
  bool update(bool active, uint32_t now, uint32_t debounceMs) {
    if (!initialised) {
      seed(active, now);
      return false;
    }
    if (active != rawLast) {
      rawLast = active;
      changedAt = now;
    }
    if (active != stable && (uint32_t)(now - changedAt) >= debounceMs) {
      stable = active;
      return true;
    }
    return false;
  }
};

struct DebouncedMode {
  int stable = 2;
  int rawLast = 2;
  bool initialised = false;
  uint32_t changedAt = 0;

  void seed(int value, uint32_t now) {
    stable = value;
    rawLast = value;
    changedAt = now;
    initialised = true;
  }

  bool update(int value, uint32_t now, uint32_t debounceMs) {
    if (!initialised) {
      seed(value, now);
      return false;
    }
    if (value != rawLast) {
      rawLast = value;
      changedAt = now;
    }
    if (value != stable && (uint32_t)(now - changedAt) >= debounceMs) {
      stable = value;
      return true;
    }
    return false;
  }
};

static DebouncedInput gButtons[MCP_BUTTON_COUNT];
static DebouncedInput gTouchMic;
static DebouncedInput gTouchPower;
static DebouncedInput gEncoderSwitch;
static DebouncedMode  gModeSwitch;

/* ============================================================================
 *  ROTARY ENCODER - QUADRATURE ISR
 * ==========================================================================*/
static volatile uint8_t  gEncoderState = 0;
static volatile int32_t  gEncoderDelta = 0;

/* State machine for a detented quadrature encoder, indexed by the previous
 * two-bit state (upper) and the new two-bit state (lower).  Returns -1, 0, 1. */
static const int8_t ENCODER_TABLE[16] = {
   0, -1,  1,  0,
   1,  0,  0, -1,
  -1,  0,  0,  1,
   0,  1, -1,  0
};

static void IRAM_ATTR encoderISR() {
  uint8_t s = (uint8_t)((digitalRead(PIN_ENC_CLK) << 1) | digitalRead(PIN_ENC_DT));
  gEncoderState = (uint8_t)(((gEncoderState << 2) | s) & 0x0F);
  int8_t d = ENCODER_TABLE[gEncoderState];
  if (d != 0) {
    portENTER_CRITICAL_ISR(&gEncoderMux);
    gEncoderDelta += d;
    portEXIT_CRITICAL_ISR(&gEncoderMux);
  }
}

static void encoderInit() {
  pinMode(PIN_ENC_CLK, INPUT_PULLUP);
  pinMode(PIN_ENC_DT, INPUT_PULLUP);
  pinMode(PIN_ENC_SW, INPUT_PULLUP);

  delay(2);
  gEncoderState = (uint8_t)((digitalRead(PIN_ENC_CLK) << 1) | digitalRead(PIN_ENC_DT));
  gEncoderDelta = 0;
  attachInterrupt(digitalPinToInterrupt(PIN_ENC_CLK), encoderISR, CHANGE);
  attachInterrupt(digitalPinToInterrupt(PIN_ENC_DT), encoderISR, CHANGE);

  gEncoderSwitch.seed(digitalRead(PIN_ENC_SW) == LOW, millis());
}

static int32_t encoderTakeDelta() {
  portENTER_CRITICAL(&gEncoderMux);
  int32_t d = gEncoderDelta;
  gEncoderDelta = 0;
  portEXIT_CRITICAL(&gEncoderMux);
  return d;
}

static void encoderReset() {
  portENTER_CRITICAL(&gEncoderMux);
  gEncoderDelta = 0;
  portEXIT_CRITICAL(&gEncoderMux);
}

/* ============================================================================
 *  FADER: ADC, CALIBRATION, FILTERING
 * ==========================================================================*/
static uint16_t readFaderRawMedian() {
  uint16_t values[ADC_SAMPLES];
  for (uint8_t i = 0; i < ADC_SAMPLES; ++i) {
    values[i] = (uint16_t)analogRead(PIN_FADER_POT);
  }
  /* Tiny insertion sort - ADC_SAMPLES is 5. */
  for (uint8_t i = 1; i < ADC_SAMPLES; ++i) {
    uint16_t v = values[i];
    int j = (int)i - 1;
    while (j >= 0 && values[j] > v) {
      values[j + 1] = values[j];
      --j;
    }
    values[j + 1] = v;
  }
  return values[ADC_SAMPLES / 2];
}

static float adcToPercent(uint16_t raw) {
  const int32_t span = (int32_t)ADC_MAX - (int32_t)ADC_MIN;
  if (span <= 100) return 0.0f;
  float pct = ((float)((int32_t)raw - (int32_t)ADC_MIN) * 100.0f) / (float)span;
  pct = clampFloat(pct, 0.0f, 100.0f);
  if (INVERT_FADER_POT) pct = 100.0f - pct;
  return pct;
}

/* ============================================================================
 *  SHARED-STATE ACCESSORS
 * ==========================================================================*/
static void setTargetFromPc(float pct) {
  pct = clampFloat(pct, 0.0f, 100.0f);
  portENTER_CRITICAL(&gStateMux);
  gTargetPct = pct;
  gTargetActive = true;
  ++gTargetSeq;
  portEXIT_CRITICAL(&gStateMux);
}

static void cancelTarget() {
  portENTER_CRITICAL(&gStateMux);
  gTargetActive = false;
  ++gTargetSeq;
  portEXIT_CRITICAL(&gStateMux);
}

static void clearTargetIfSequence(uint32_t seq) {
  portENTER_CRITICAL(&gStateMux);
  if (gTargetSeq == seq) gTargetActive = false;
  portEXIT_CRITICAL(&gStateMux);
}

static void queueFaderValue(float pct) {
  uint8_t value = (uint8_t)clampInt((int)lroundf(pct), 0, 100);
  portENTER_CRITICAL(&gStateMux);
  gFaderPendingPct = value;
  gFaderPending = true;
  portEXIT_CRITICAL(&gStateMux);
}

/* ============================================================================
 *  MOTOR CONTROL TASK (250 Hz)
 * ==========================================================================*/
enum MotorState : uint8_t {
  MOTOR_IDLE = 0,
  MOTOR_DRIVING,
  MOTOR_BRAKING
};

static void motorTask(void *arg) {
  (void)arg;

  TickType_t lastWake = xTaskGetTickCount();
  const TickType_t period = pdMS_TO_TICKS(MOTOR_CONTROL_PERIOD_MS);

  uint16_t adcFiltered = 0;
  bool adcInitialised = false;
  bool firstActual = true;
  float anchorPct = 0.0f;
  float previousActual = 0.0f;
  float velocity = 0.0f;
  uint32_t previousControlUs = micros();

  MotorState state = MOTOR_IDLE;
  uint32_t moveStartMs = 0;
  uint32_t brakeStartMs = 0;
  uint32_t seenTargetSeq = 0;
  uint8_t settleTicks = 0;
  int8_t driveDir = 0;
  uint8_t rampDuty = 0;
  float manualReportedPct = 0.0f;
  bool manual = false;
  uint32_t manualLockoutUntil = 0;

  for (;;) {
    vTaskDelayUntil(&lastWake, period);

    uint32_t nowMs = millis();
    uint32_t nowUs = micros();

    /* Snapshot shared state. */
    float target;
    float actualShared;
    bool targetActive;
    bool sleeping;
    uint32_t targetSeq;
    portENTER_CRITICAL(&gStateMux);
    target = gTargetPct;
    targetActive = gTargetActive;
    sleeping = gSleeping;
    targetSeq = gTargetSeq;
    actualShared = gActualPct;
    portEXIT_CRITICAL(&gStateMux);
    (void)actualShared;

    /* Read and filter the potentiometer. */
    uint16_t raw = readFaderRawMedian();
    if (!adcInitialised) {
      adcFiltered = raw;
      adcInitialised = true;
    } else if (abs((int)raw - (int)adcFiltered) > ADC_JUMP_RAW) {
      adcFiltered = raw;                 /* fast re-sync after a big move */
    } else {
      float f = (float)adcFiltered + ((float)raw - (float)adcFiltered) * ADC_EMA_ALPHA;
      adcFiltered = (uint16_t)clampInt((int)lroundf(f), 0, 4095);
    }

    float actual = adcToPercent(adcFiltered);
    gDiagRawAdc = raw;
    gDiagFilteredAdc = adcFiltered;

    /* Publish the current physical position for the display. */
    portENTER_CRITICAL(&gStateMux);
    gActualPct = actual;
    portEXIT_CRITICAL(&gStateMux);

    if (firstActual) {
      firstActual = false;
      anchorPct = actual;
      previousActual = actual;
      manualLockoutUntil = nowMs + 500;
      if (!targetActive) {
        portENTER_CRITICAL(&gStateMux);
        gTargetPct = actual;
        portEXIT_CRITICAL(&gStateMux);
        target = actual;
      }
    }

    float dt = (float)(nowUs - previousControlUs) * 1e-6f;
    if (dt < 0.0005f || dt > 0.2f) dt = 0.004f;
    previousControlUs = nowUs;

    float rawVelocity = (actual - previousActual) / dt;   /* percent / second */
    previousActual = actual;
    velocity += (rawVelocity - velocity) * 0.25f;
    if (velocity > 4000.0f) velocity = 4000.0f;
    if (velocity < -4000.0f) velocity = -4000.0f;

    /* ---------- sleep: motor powerless, ignore fader and commands ------- */
    if (sleeping) {
      motorCoast();
      state = MOTOR_IDLE;
      driveDir = 0;
      rampDuty = 0;
      settleTicks = 0;
      manual = false;
      manualReportedPct = actual;
      portENTER_CRITICAL(&gStateMux);
      gFaderPending = false;
      portEXIT_CRITICAL(&gStateMux);
      anchorPct = actual;
      seenTargetSeq = targetSeq;
      manualLockoutUntil = nowMs + MOTOR_MANUAL_LOCKOUT_MS;
      gDiagMotorState = (uint8_t)state;
      gDiagPwm = rampDuty;
      gDiagDir = driveDir;
      gDiagMoveMs = 0;
      continue;
    }

    /* A fresh PC target starts the 800 ms travel timer.  Subsequent
     * correction approaches keep the original timer so the safety limit is a
     * limit on the whole move, not on each little retry. */
    if (targetSeq != seenTargetSeq) {
      seenTargetSeq = targetSeq;
      moveStartMs = nowMs;
    }

    float error = target - actual;
    float absError = fabsf(error);

    switch (state) {
      case MOTOR_IDLE: {
        if (targetActive) {
          manual = false;
          portENTER_CRITICAL(&gStateMux);
          gManualUi = false;
          portEXIT_CRITICAL(&gStateMux);

          if (absError <= MOTOR_DEADBAND_PCT) {
            /* Already at the requested position. */
            clearTargetIfSequence(targetSeq);
            targetActive = false;
            anchorPct = actual;
            manualLockoutUntil = nowMs + MOTOR_MANUAL_LOCKOUT_MS;
          } else {
            state = MOTOR_DRIVING;
            settleTicks = 0;
            driveDir = 0;
            rampDuty = 0;
            motorCoast();
          }
          break;
        }

        /* Manual override: only while the motor is at rest and no PC target
         * is armed.  A short lockout after every commanded move lets the
         * carriage settle so its own inertia cannot masquerade as a hand
         * movement. */
        if (nowMs < manualLockoutUntil) {
          anchorPct = actual;
          settleTicks = 0;
        } else if (!manual && fabsf(actual - anchorPct) > MOTOR_MANUAL_OVERRIDE_PCT) {
          if (++settleTicks >= MOTOR_MANUAL_CONFIRM_TICKS) {
            manual = true;
            settleTicks = 0;
            anchorPct = actual;
            manualReportedPct = actual;
            portENTER_CRITICAL(&gStateMux);
            gTargetPct = actual;
            gTargetActive = false;
            gManualUi = true;
            ++gTargetSeq;
            seenTargetSeq = gTargetSeq;
            portEXIT_CRITICAL(&gStateMux);
            gLastManualMs = nowMs;
            queueFaderValue(actual);
          }
        } else if (!manual) {
          settleTicks = 0;
        }

        if (manual) {
          /* Ignore sub-2% ADC noise/vibration while the fader is latched in
           * manual mode.  Only a real move beyond the threshold produces a
           * FADER packet and refreshes gLastManualMs (and thus activity). */
          if (fabsf(actual - manualReportedPct) > MOTOR_FADER_REPORT_PCT) {
            manualReportedPct = actual;
            gLastManualMs = nowMs;
            queueFaderValue(actual);
          }
        }
        break;
      }

      case MOTOR_DRIVING: {
        if (!targetActive) {
          motorBrake();
          state = MOTOR_BRAKING;
          brakeStartMs = nowMs;
          driveDir = 0;
          rampDuty = 0;
          break;
        }

        if (elapsed(nowMs, moveStartMs, MOTOR_TIMEOUT_MS)) {
          /* Safety timeout: the carriage has not reached the target in time.
           * This protects the motor and the VIN Schottky diode if the fader
           * is held by hand or the belt is jammed. */
          clearTargetIfSequence(targetSeq);
          targetActive = false;
          motorBrake();
          state = MOTOR_BRAKING;
          brakeStartMs = nowMs;
          driveDir = 0;
          rampDuty = 0;
          queueFaderValue(actual);
          break;
        }

        if (absError <= MOTOR_DEADBAND_PCT) {
          /* Do not declare victory while the carriage is still flying
           * through the deadband.  Brake first, keep the target armed, and
           * let the next idle pass confirm the stop. */
          if (fabsf(velocity) > MOTOR_SETTLE_MAX_VELOCITY) {
            motorBrake();
            state = MOTOR_BRAKING;
            brakeStartMs = nowMs;
            driveDir = 0;
            rampDuty = 0;
            settleTicks = 0;
            break;
          }
          if (++settleTicks >= MOTOR_SETTLE_TICKS) {
            clearTargetIfSequence(targetSeq);
            targetActive = false;
            motorBrake();
            state = MOTOR_BRAKING;
            brakeStartMs = nowMs;
            driveDir = 0;
            rampDuty = 0;
            settleTicks = 0;
          }
          break;
        }
        settleTicks = 0;

        /* PD control.  Derivative is taken from the measured position, so a
         * setpoint step does not produce a huge D kick. */
        float sign = (error >= 0.0f) ? 1.0f : -1.0f;
        float towardSpeed = velocity * sign;   /* >0 while approaching */
        float dutyPct = MOTOR_KP * absError - MOTOR_KD * towardSpeed;
        dutyPct = clampFloat(dutyPct, (float)MOTOR_MIN_PWM_PCT, (float)MOTOR_MAX_PWM_PCT);

        uint8_t desiredDuty = (uint8_t)clampInt(
            (int)lroundf(dutyPct * 255.0f / 100.0f), 0, MOTOR_MAX_PWM_DUTY);

        int8_t desiredDir = (error >= 0.0f) ? 1 : -1;

        if (desiredDir != driveDir) {
          motorCoast();                      /* never reverse under load */
          driveDir = desiredDir;
          rampDuty = 0;
        }

        if (desiredDuty > rampDuty) {
          int step = desiredDuty - rampDuty;
          if (step > MOTOR_RAMP_UP_STEP) step = MOTOR_RAMP_UP_STEP;
          rampDuty = (uint8_t)(rampDuty + step);
        } else if (desiredDuty < rampDuty) {
          int step = rampDuty - desiredDuty;
          if (step > MOTOR_RAMP_DOWN_STEP) step = MOTOR_RAMP_DOWN_STEP;
          rampDuty = (uint8_t)(rampDuty - step);
        }

        rampDuty = (uint8_t)clampInt(rampDuty, 0, MOTOR_MAX_PWM_DUTY);
        motorDrive(driveDir, rampDuty);
        break;
      }

      case MOTOR_BRAKING: {
        /* Keep dynamic braking for a short, fixed time, then release to
         * coast.  This removes the audible/mechanical ringing at the target
         * without leaving current in the motor. */
        if (elapsed(nowMs, brakeStartMs, MOTOR_BRAKE_HOLD_MS)) {
          motorCoast();
          state = MOTOR_IDLE;
          anchorPct = actual;
          manualLockoutUntil = nowMs + MOTOR_MANUAL_LOCKOUT_MS;
          settleTicks = 0;
          driveDir = 0;
          rampDuty = 0;
        }
        break;
      }
    }

    gDiagMotorState = (uint8_t)state;
    gDiagPwm = rampDuty;
    gDiagDir = driveDir;
    gDiagMoveMs = (state == MOTOR_DRIVING)
                    ? (uint32_t)(nowMs - moveStartMs)
                    : 0;
  }
}

/* ============================================================================
 *  SERIAL PROTOCOL
 * ==========================================================================*/
static void sendLine(const char *fmt, ...) {
  char buffer[320];
  va_list args;
  va_start(args, fmt);
  vsnprintf(buffer, sizeof(buffer), fmt, args);
  va_end(args);
  Serial.write((const uint8_t *)buffer, strlen(buffer));
  Serial.write((uint8_t)'\n');
}

static bool parseNumber(const char *text, int &out) {
  if (text == NULL || *text == '\0') return false;
  char *end = NULL;
  long value = strtol(text, &end, 10);
  if (end == text) return false;
  while (*end == ' ' || *end == '\t') ++end;
  if (*end != '\0') return false;
  out = (int)value;
  return true;
}

/* ============================================================================
 *  LITTLEFS UPLOAD RECEIVER FOR THE SCREENSAVER CLIP
 * ----------------------------------------------------------------------------
 *  The clip is transferred as raw packets instead of a hex/Base64 line (the
 *  latter would double the bytes on a 115200 baud link).  Each packet is
 *  flow controlled and acknowledged:
 *
 *    PC : IDLE_BEGIN:<total_bytes>,<crc32>,<fps>\n
 *    ESP: IDLE_READY:<total_bytes>\n              (or IDLE_ERR:<reason>)
 *    PC : IDLE_DATA:<offset>,<len>\n
 *    ESP: IDLE_GO:<len>\n                          (only when offset matches)
 *    PC : <len raw bytes>
 *    ESP: IDLE_ACK:<next_offset>\n                 (after buffering/writing)
 *    PC : IDLE_END:<total_bytes>,<crc32>\n
 *    ESP: IDLE_OK:<total_bytes>\n                  (or IDLE_ERR:<reason>)
 *
 *  Duplicate headers are answered with the current ACK, so a lost ACK can be
 *  recovered by simply sending the header again.  IDLE_ABORT cancels an
 *  upload, IDLE_QUERY returns IDLE_INFO, IDLE_DELETE removes the clip.
 *  The old two-field IDLE_BEGIN without fps is still accepted as 10 FPS.
 * ==========================================================================*/
static bool     gUploadActive = false;
static File     gUploadFile;
static uint32_t gUploadTotal = 0;
static uint32_t gUploadExpectedCrc = 0;
static uint32_t gUploadOffset = 0;
static uint32_t gUploadCrc = 0;
static uint32_t gUploadRecvRemaining = 0;
static uint32_t gUploadRecvOffset = 0;
static uint32_t gUploadRecvLen = 0;
static uint32_t gUploadRecvCrc = 0;
static uint32_t gUploadLastRawMs = 0;
static uint8_t  gUploadIoBuf[256];
static uint8_t  gUploadWriteBuf[UPLOAD_WRITE_BUFFER];
static size_t   gUploadWriteLen = 0;
static bool     gUploadDoneValid = false;
static uint32_t gUploadDoneSize = 0;
static uint32_t gUploadDoneCrc = 0;
static uint32_t gUploadFps = SAVER_DEFAULT_FPS;

static uint32_t crc32Update(uint32_t crc, const uint8_t *data, size_t len) {
  crc = ~crc;
  for (size_t i = 0; i < len; ++i) {
    crc ^= data[i];
    for (uint8_t bit = 0; bit < 8; ++bit) {
      crc = (crc >> 1) ^ (0xEDB88320UL & (uint32_t)(-(int32_t)(crc & 1UL)));
    }
  }
  return ~crc;
}

static bool parseTwoUint(const char *text, uint32_t &first, uint32_t &second) {
  if (text == NULL || *text == '\0') return false;
  char *end = NULL;
  unsigned long a = strtoul(text, &end, 10);
  if (end == text || *end != ',') return false;
  const char *p = end + 1;
  unsigned long b = strtoul(p, &end, 10);
  if (end == p) return false;
  while (*end == ' ' || *end == '\t') ++end;
  if (*end != '\0') return false;
  first = (uint32_t)a;
  second = (uint32_t)b;
  return true;
}

static bool parseThreeUint(const char *text, uint32_t &first, uint32_t &second,
                           uint32_t &third) {
  if (text == NULL || *text == '\0') return false;
  char *end = NULL;
  unsigned long a = strtoul(text, &end, 10);
  if (end == text || *end != ',') return false;
  const char *p = end + 1;
  unsigned long b = strtoul(p, &end, 10);
  if (end == p || *end != ',') return false;
  p = end + 1;
  unsigned long c = strtoul(p, &end, 10);
  if (end == p) return false;
  while (*end == ' ' || *end == '\t') ++end;
  if (*end != '\0') return false;
  first = (uint32_t)a;
  second = (uint32_t)b;
  third = (uint32_t)c;
  return true;
}

static bool parseThreeInt(const char *text, int &first, int &second, int &third) {
  if (text == NULL || *text == '\0') return false;
  char *end = NULL;
  long a = strtol(text, &end, 10);
  if (end == text || *end != ',') return false;
  const char *p = end + 1;
  long b = strtol(p, &end, 10);
  if (end == p || *end != ',') return false;
  p = end + 1;
  long c = strtol(p, &end, 10);
  if (end == p) return false;
  while (*end == ' ' || *end == '\t') ++end;
  if (*end != '\0') return false;
  first = (int)a;
  second = (int)b;
  third = (int)c;
  return true;
}

static void sendIdleInfo() {
  bool hasVideo = false;
  uint32_t fileSize = 0;
  /* A clip without the current-format marker is an old 15 FPS recording. */
  if (LittleFS.exists(SAVER_FORMAT_FILE)) {
    File probe = LittleFS.open(SAVER_FILE, "r");
    if (probe) {
      fileSize = (uint32_t)probe.size();
      hasVideo = fileSize > 0;
      probe.close();
    }
  }
  sendLine("IDLE_INFO:%d,%lu,%lu,%d,%lu",
           gSaverEnabled ? 1 : 0,
           (unsigned long)gSaverTimeoutSec,
           (unsigned long)gSaverLoopSec,
           hasVideo ? 1 : 0,
           (unsigned long)fileSize);
}

static bool uploadFlushBuffer() {
  if (gUploadWriteLen == 0) return true;
  if (!gUploadActive || !gUploadFile) return false;
  size_t pending = gUploadWriteLen;
  size_t written = gUploadFile.write(gUploadWriteBuf, pending);
  gUploadWriteLen = 0;
  return written == pending;
}

static void uploadClearState() {
  if (gUploadFile) {
    gUploadFile.close();
    gUploadFile = File();
  }
  if (LittleFS.exists(SAVER_TMP_FILE)) LittleFS.remove(SAVER_TMP_FILE);
  gUploadActive = false;
  gUploadRecvRemaining = 0;
  gUploadWriteLen = 0;
}

static void uploadAbort(bool notify) {
  bool hadUpload = gUploadActive || gUploadRecvRemaining > 0;
  uploadClearState();
  if (notify && hadUpload) sendLine("IDLE_ERR:aborted");
}

static void uploadBegin(uint32_t size, uint32_t crc, uint32_t fps) {
  uploadClearState();
  gUploadDoneValid = false;
  if (size == 0 || size > UPLOAD_MAX_BYTES) {
    sendLine("IDLE_ERR:size");
    return;
  }
  if (fps < SAVER_MIN_FPS || fps > SAVER_MAX_FPS) {
    sendLine("IDLE_ERR:fps");
    return;
  }

  /* Any command from the PC counts as activity: leave the screensaver, then
   * free the old clip so the new one fits next to nothing but its temp file. */
  idleNoteActivity(millis());
  if (LittleFS.exists(SAVER_FILE)) LittleFS.remove(SAVER_FILE);
  if (LittleFS.exists(SAVER_FORMAT_FILE)) LittleFS.remove(SAVER_FORMAT_FILE);
  if (LittleFS.exists(SAVER_TMP_FILE)) LittleFS.remove(SAVER_TMP_FILE);

  size_t total = LittleFS.totalBytes();
  size_t used = LittleFS.usedBytes();
  uint32_t freeBytes = (total > used) ? (uint32_t)(total - used) : 0;
  if (size + 8192UL > freeBytes) {
    sendLine("IDLE_ERR:space");
    return;
  }

  gUploadFile = LittleFS.open(SAVER_TMP_FILE, "w");
  if (!gUploadFile) {
    sendLine("IDLE_ERR:open");
    return;
  }

  gUploadTotal = size;
  gUploadExpectedCrc = crc;
  gUploadFps = fps;
  gUploadOffset = 0;
  gUploadCrc = 0;
  gUploadWriteLen = 0;
  gUploadActive = true;
  sendLine("IDLE_READY:%lu", (unsigned long)size);
}

static void uploadDataHeader(uint32_t offset, uint32_t len) {
  if (!gUploadActive) {
    sendLine("IDLE_ERR:no_session");
    return;
  }
  if (len == 0 || len > UPLOAD_CHUNK_MAX) {
    sendLine("IDLE_ERR:len");
    return;
  }
  if (gUploadRecvRemaining > 0) {
    sendLine("IDLE_ERR:busy");
    return;
  }
  if (offset > gUploadOffset) {
    sendLine("IDLE_NACK:%lu", (unsigned long)gUploadOffset);
    return;
  }
  if (offset == gUploadOffset) {
    if (len > gUploadTotal - gUploadOffset) {
      sendLine("IDLE_ERR:size");
      return;
    }
    gUploadRecvOffset = offset;
    gUploadRecvLen = len;
    gUploadRecvRemaining = len;
    gUploadRecvCrc = gUploadCrc;
    gUploadLastRawMs = millis();
    sendLine("IDLE_GO:%lu", (unsigned long)len);
    return;
  }
  /* offset < gUploadOffset: a retry of data the receiver already has. */
  if ((uint64_t)offset + (uint64_t)len <= (uint64_t)gUploadOffset) {
    sendLine("IDLE_ACK:%lu", (unsigned long)gUploadOffset);
  } else {
    sendLine("IDLE_NACK:%lu", (unsigned long)gUploadOffset);
  }
}

static void uploadConsumeRaw() {
  while (gUploadRecvRemaining > 0 && Serial.available() > 0) {
    size_t take = (size_t)Serial.available();
    if (take > gUploadRecvRemaining) take = gUploadRecvRemaining;
    if (take > sizeof(gUploadIoBuf)) take = sizeof(gUploadIoBuf);
    int n = Serial.readBytes((char *)gUploadIoBuf, take);
    if (n <= 0) break;
    gUploadLastRawMs = millis();
    gUploadRecvCrc = crc32Update(gUploadRecvCrc, gUploadIoBuf, (size_t)n);

    size_t pos = 0;
    while (pos < (size_t)n) {
      size_t room = UPLOAD_WRITE_BUFFER - gUploadWriteLen;
      size_t copy = (size_t)n - pos;
      if (copy > room) copy = room;
      memcpy(gUploadWriteBuf + gUploadWriteLen, gUploadIoBuf + pos, copy);
      gUploadWriteLen += copy;
      pos += copy;
      if (gUploadWriteLen >= UPLOAD_WRITE_BUFFER) {
        if (!uploadFlushBuffer()) {
          gUploadRecvRemaining = 0;
          uploadClearState();
          sendLine("IDLE_ERR:write");
          return;
        }
      }
    }
    gUploadRecvRemaining -= (uint32_t)n;
  }

  if (gUploadRecvRemaining == 0 && gUploadActive) {
    gUploadCrc = gUploadRecvCrc;
    gUploadOffset = gUploadRecvOffset + gUploadRecvLen;
    sendLine("IDLE_ACK:%lu", (unsigned long)gUploadOffset);
  }
}

static void uploadFinish(uint32_t size, uint32_t crc) {
  /* A repeated IDLE_END is just a lost IDLE_OK acknowledgement. */
  if (gUploadDoneValid && size == gUploadDoneSize && crc == gUploadDoneCrc) {
    sendLine("IDLE_OK:%lu", (unsigned long)size);
    return;
  }
  if (!gUploadActive) {
    sendLine("IDLE_ERR:no_session");
    return;
  }
  if (gUploadRecvRemaining > 0) {
    sendLine("IDLE_ERR:busy");
    return;
  }
  if (size != gUploadTotal || size != gUploadOffset) {
    sendLine("IDLE_ERR:size");
    return;
  }
  if (!uploadFlushBuffer()) {
    uploadClearState();
    sendLine("IDLE_ERR:write");
    return;
  }
  gUploadFile.flush();
  gUploadFile.close();
  gUploadFile = File();

  if (gUploadCrc != crc || crc != gUploadExpectedCrc) {
    if (LittleFS.exists(SAVER_TMP_FILE)) LittleFS.remove(SAVER_TMP_FILE);
    gUploadActive = false;
    sendLine("IDLE_ERR:crc");
    return;
  }
  if (LittleFS.exists(SAVER_FILE)) LittleFS.remove(SAVER_FILE);
  if (!LittleFS.rename(SAVER_TMP_FILE, SAVER_FILE)) {
    if (LittleFS.exists(SAVER_TMP_FILE)) LittleFS.remove(SAVER_TMP_FILE);
    gUploadActive = false;
    sendLine("IDLE_ERR:rename");
    return;
  }
  File marker = LittleFS.open(SAVER_FORMAT_FILE, "w");
  bool markerOk = false;
  if (marker) {
    char meta[24];
    int metaLen = snprintf(meta, sizeof(meta), "fps=%lu\n",
                           (unsigned long)gUploadFps);
    markerOk = metaLen > 0 &&
               marker.write((const uint8_t *)meta, (size_t)metaLen) ==
                   (size_t)metaLen;
    marker.close();
  }
  if (!markerOk) {
    if (LittleFS.exists(SAVER_FILE)) LittleFS.remove(SAVER_FILE);
    gUploadActive = false;
    sendLine("IDLE_ERR:marker");
    return;
  }

  gUploadActive = false;
  gUploadDoneValid = true;
  gUploadDoneSize = size;
  gUploadDoneCrc = crc;
  idleNoteActivity(millis());
  sendLine("IDLE_OK:%lu", (unsigned long)size);
  sendIdleInfo();
}

static void uploadDelete() {
  uploadClearState();
  gUploadDoneValid = false;
  if (LittleFS.exists(SAVER_FILE)) LittleFS.remove(SAVER_FILE);
  if (LittleFS.exists(SAVER_FORMAT_FILE)) LittleFS.remove(SAVER_FORMAT_FILE);
  idleNoteActivity(millis());
  sendLine("IDLE_OK:0");
  sendIdleInfo();
}

static void copyPrintableAppName(const char *value) {
  while (*value == ' ' || *value == '\t') ++value;
  char tmp[APP_NAME_MAX + 1];
  size_t n = 0;
  while (*value != '\0' && n < APP_NAME_MAX) {
    unsigned char c = (unsigned char)*value++;
    if (c >= 32 && c <= 126) tmp[n++] = (char)c;
  }
  while (n > 0 && (tmp[n - 1] == ' ' || tmp[n - 1] == '\t')) --n;
  tmp[n] = '\0';
  if (n == 0) {
    strncpy(tmp, "SYSTEM MASTER", sizeof(tmp) - 1);
    tmp[sizeof(tmp) - 1] = '\0';
  }
  strncpy(gAppName, tmp, APP_NAME_MAX);
  gAppName[APP_NAME_MAX] = '\0';
}

static void handleSerialLine(char *line) {
  /* Accept both "KEY:value" and a bare "KEY".  The heartbeat is documented as
   * a plain "PING", but an older/lenient client may send "PING:1"; both must
   * be answered identically. */
  char *colon = strchr(line, ':');
  const char *value = "";
  if (colon != NULL) {
    *colon = '\0';
    value = colon + 1;
    while (*value == ' ' || *value == '\t') ++value;
  }

  char key[PROTOCOL_KEY_MAX + 1];
  size_t kn = 0;
  for (const char *p = line; *p != '\0' && kn < PROTOCOL_KEY_MAX; ++p) {
    char c = *p;
    if (c >= 'a' && c <= 'z') c = (char)(c - 'a' + 'A');
    key[kn++] = c;
  }
  key[kn] = '\0';

  gLastRxMs = millis();

  if (strcmp(key, "VOL") == 0) {
    int pct;
    if (parseNumber(value, pct)) {
      pct = clampInt(pct, 0, 100);
      uint32_t nowMs = millis();
      if (!gSleeping) idleNoteActivity(nowMs);
      /* Loop-back guard.  Right after a manual move the only VOL that can
       * arrive is the echo of the FADER:<n> we just sent (the PC applies it
       * to Windows and then sees the new level).  Acting on it would make the
       * motor chase the hand, so it is ignored for 250 ms.  A genuine Windows
       * volume change after that window still moves the fader. */
      uint32_t lastManual = gLastManualMs;
      bool echo = (lastManual != 0) &&
                  !elapsed(nowMs, lastManual,
                           MOTOR_MANUAL_FEEDBACK_LOCKOUT_MS);
      if (!gSleeping && !echo) setTargetFromPc((float)pct);
    }
    return;
  }

  if (strcmp(key, "APP") == 0) {
    copyPrintableAppName(value);
    return;
  }

  if (strcmp(key, "MIC") == 0) {
    int muted;
    if (parseNumber(value, muted)) {
      gMicMuted = (muted != 0);
    }
    return;
  }

  if (strcmp(key, "MODE") == 0) {
    /* MODE is owned by the physical switch.  The PC only replays its cached
     * value after a reconnect, so this is an idempotent sync: adopt it only
     * while the expander is absent (switch state unknown), otherwise answer
     * with the hardware truth and let the PC resynchronise. */
    int mode;
    if (parseNumber(value, mode) && mode >= 1 && mode <= 3) {
      if (!gMcpOnline && mode != gMode) {
        gMode = mode;
        gForceUiRedraw = true;
      }
      sendLine("MODE:%d", gMode);
    }
    return;
  }

  if (strcmp(key, "PING") == 0) {
    /* The heartbeat answer is exactly "PONG" on the wire. */
    sendLine("PONG");
    sendLine("MODE:%d", gMode);
    sendLine("POWER:%d", gSleeping ? 0 : 1);
    return;
  }

  if (strcmp(key, "HELLO") == 0) {
    sendLine("READY:1");
    sendLine("MODE:%d", gMode);
    sendLine("POWER:%d", gSleeping ? 0 : 1);
    sendIdleInfo();
    return;
  }

  if (strcmp(key, "IDLE_CFG") == 0) {
    int enabled = 0;
    int timeoutSec = 0;
    int loopSec = 0;
    if (!parseThreeInt(value, enabled, timeoutSec, loopSec) ||
        (enabled != 0 && enabled != 1) ||
        timeoutSec < SAVER_MIN_TIMEOUT_SEC || timeoutSec > SAVER_MAX_TIMEOUT_SEC ||
        loopSec < SAVER_MIN_LOOP_SEC || loopSec > SAVER_MAX_LOOP_SEC) {
      sendLine("IDLE_ERR:cfg");
      return;
    }
    bool changed = (gSaverEnabled != (enabled != 0)) ||
                   (gSaverTimeoutSec != (uint32_t)timeoutSec) ||
                   (gSaverLoopSec != (uint32_t)loopSec);
    gSaverEnabled = (enabled != 0);
    gSaverTimeoutSec = (uint32_t)timeoutSec;
    gSaverLoopSec = (uint32_t)loopSec;
    if (changed) saveSaverConfig();
    idleNoteActivity(millis());
    sendLine("IDLE_CFG:%d,%lu,%lu",
             gSaverEnabled ? 1 : 0,
             (unsigned long)gSaverTimeoutSec,
             (unsigned long)gSaverLoopSec);
    sendIdleInfo();
    return;
  }

  if (strcmp(key, "IDLE_BEGIN") == 0) {
    uint32_t size = 0;
    uint32_t crc = 0;
    uint32_t fps = SAVER_DEFAULT_FPS;
    if (!parseTwoUint(value, size, crc) &&
        !parseThreeUint(value, size, crc, fps)) {
      sendLine("IDLE_ERR:args");
      return;
    }
    uploadBegin(size, crc, fps);
    return;
  }

  if (strcmp(key, "IDLE_DATA") == 0) {
    uint32_t offset = 0;
    uint32_t len = 0;
    if (!parseTwoUint(value, offset, len)) {
      sendLine("IDLE_ERR:args");
      return;
    }
    uploadDataHeader(offset, len);
    return;
  }

  if (strcmp(key, "IDLE_END") == 0) {
    uint32_t size = 0;
    uint32_t crc = 0;
    if (!parseTwoUint(value, size, crc)) {
      sendLine("IDLE_ERR:args");
      return;
    }
    uploadFinish(size, crc);
    return;
  }

  if (strcmp(key, "IDLE_ABORT") == 0) {
    uploadAbort(true);
    return;
  }

  if (strcmp(key, "IDLE_DELETE") == 0) {
    uploadDelete();
    return;
  }

  if (strcmp(key, "IDLE_QUERY") == 0) {
    sendIdleInfo();
    return;
  }

  if (strcmp(key, "DIAG") == 0) {
    /* Read-only service telemetry for commissioning and troubleshooting. */
    float pos;
    float tgt;
    bool active;
    bool sleeping;
    portENTER_CRITICAL(&gStateMux);
    pos = gActualPct;
    tgt = gTargetPct;
    active = gTargetActive;
    sleeping = gSleeping;
    portEXIT_CRITICAL(&gStateMux);

    int pos10 = clampInt((int)lroundf(pos * 10.0f), 0, 1000);
    int tgt10 = clampInt((int)lroundf(tgt * 10.0f), 0, 1000);
    sendLine("DIAG:MCP=%u,GPIO=%04X,MODE=%u,POS=%d.%d,TGT=%d.%d,ACT=%u,MAN=%u,SLEEP=%u,SCD=%u,CO2=%u,FREE=%u,RAW=%u,FILT=%u,ST=%u,PWM=%u,DIR=%d,EL=%u,TFT=%d,%d,ROT=%u,SAVER=%u,VIDEO=%u,IDLE=%lu,FRAMES=%lu",
             gMcpOnline ? 1U : 0U,
             (unsigned)gLastMcpGpio,
             (unsigned)gMode,
             pos10 / 10, pos10 % 10,
             tgt10 / 10, tgt10 % 10,
             active ? 1U : 0U,
             gManualUi ? 1U : 0U,
             sleeping ? 1U : 0U,
             gScdStarted ? 1U : 0U,
             (unsigned)gCo2,
             (unsigned)ESP.getFreeHeap(),
             (unsigned)gDiagRawAdc,
             (unsigned)gDiagFilteredAdc,
             (unsigned)gDiagMotorState,
             (unsigned)gDiagPwm,
             (int)gDiagDir,
             (unsigned)gDiagMoveMs,
             /* Actual TFT_eSPI geometry after rotation: 320x240 confirms the
              * 240x320 ST7789V settings were compiled in and rotated. */
             tft.width(), tft.height(), (unsigned)tft.getRotation(),
             gSaverActive ? 1U : 0U,
             gSaverUsingVideo ? 1U : 0U,
             (unsigned long)((millis() - gLastActivityMs) / 1000UL),
             (unsigned long)gSaverFramesDrawn);
    return;
  }
  /* Unknown keys are deliberately ignored: the protocol is forward
   * compatible and a malformed line must not break the link. */
}

static char     gSerialLine[SERIAL_LINE_MAX + 1];
static size_t   gSerialLineLen = 0;
static bool     gSerialOverflow = false;

static void pollSerial() {
  if (gUploadRecvRemaining > 0) {
    if (elapsed(millis(), gUploadLastRawMs, UPLOAD_RAW_MODE_TIMEOUT_MS)) {
      uploadClearState();
      sendLine("IDLE_ERR:timeout");
    } else {
      uploadConsumeRaw();
      /* Raw payload bytes are not protocol lines: wait for the rest of the
       * packet before returning to the line parser. */
      if (gUploadRecvRemaining > 0) return;
    }
  }

  while (Serial.available() > 0) {
    int c = Serial.read();
    if (c < 0) break;
    if (c == '\n') {
      if (!gSerialOverflow) {
        gSerialLine[gSerialLineLen] = '\0';
        if (gSerialLineLen > 0) {
          size_t n = gSerialLineLen;
          while (n > 0 && (gSerialLine[n - 1] == '\r' || gSerialLine[n - 1] == ' ')) {
            gSerialLine[--n] = '\0';
          }
          if (n > 0) handleSerialLine(gSerialLine);
        }
      }
      gSerialLineLen = 0;
      gSerialOverflow = false;
      /* IDLE_DATA armed the raw receiver: never feed payload bytes to the
       * line parser, even if they arrived in the same UART burst. */
      if (gUploadRecvRemaining > 0) return;
      continue;
    }
    if (c == '\r') continue;
    if (gSerialOverflow) continue;
    if (gSerialLineLen < SERIAL_LINE_MAX) {
      gSerialLine[gSerialLineLen++] = (char)c;
    } else {
      gSerialOverflow = true;
      gSerialLineLen = 0;
    }
  }
}

/* ============================================================================
 *  MCP23017
 * ==========================================================================*/
static bool gMcpLibraryBegun = false;

static bool mcpConfigure() {
  /* Adafruit_MCP23X17::begin_I2C() allocates a new I2C device object on every
   * call.  Call it once only; if the expander was absent at boot, the same
   * Adafruit_I2CDevice can be used for later retries without leaking heap. */
  if (!gMcpLibraryBegun) {
    mcp.begin_I2C(I2C_ADDR_MCP23017, &Wire);
    /* Adafruit's begin() calls Wire.begin() without arguments, which would
     * fall back to the core defaults.  Restore the explicit config pins. */
    Wire.begin(PIN_I2C_SDA, PIN_I2C_SCL);
    gMcpLibraryBegun = true;
  }

  /* Every used pin gets the MCP23017 internal pull-up.  Buttons, the mode
   * switch and the TTP223 input are all debounced in software.  These writes
   * are harmless when the expander is temporarily absent; the retry loop will
   * configure it as soon as it appears on the bus. */
  mcp.pinMode(MCP_BTN1_BIT, INPUT_PULLUP);
  mcp.pinMode(MCP_BTN2_BIT, INPUT_PULLUP);
  mcp.pinMode(MCP_BTN3_BIT, INPUT_PULLUP);
  mcp.pinMode(MCP_BTN4_BIT, INPUT_PULLUP);
  mcp.pinMode(MCP_BTN5_BIT, INPUT_PULLUP);
  mcp.pinMode(MCP_BTN6_BIT, INPUT_PULLUP);
  mcp.pinMode(MCP_BTN7_BIT, INPUT_PULLUP);
  mcp.pinMode(MCP_BTN8_BIT, INPUT_PULLUP);
  mcp.pinMode(MCP_BTN9_BIT, INPUT_PULLUP);
  mcp.pinMode(MCP_MODE_LEFT_BIT, INPUT_PULLUP);
  mcp.pinMode(MCP_MODE_RIGHT_BIT, INPUT_PULLUP);
  mcp.pinMode(MCP_MIC_TOUCH_BIT, INPUT_PULLUP);
  return true;
}

static bool mcpRead(uint16_t &value) {
  /* Read GPIOA and GPIOB in one two-byte transaction.  Doing this directly on
   * Wire lets us distinguish a real bus error from the valid 0xFFFF state
   * (all buttons released, switch centred, no touch). */
  Wire.beginTransmission(I2C_ADDR_MCP23017);
  Wire.write((uint8_t)0x12);            /* GPIOA */
  if (Wire.endTransmission(false) != 0) {
    return false;
  }
  if (Wire.requestFrom((uint8_t)I2C_ADDR_MCP23017, (uint8_t)2) != 2) {
    return false;
  }
  uint8_t a = (uint8_t)Wire.read();
  uint8_t b = (uint8_t)Wire.read();
  value = (uint16_t)a | ((uint16_t)b << 8);

  /* Both mode pins low is electrically impossible with the common/GND
   * wiring, so it indicates a bus fault. */
  if ((value & ((1UL << MCP_MODE_LEFT_BIT) |
                (1UL << MCP_MODE_RIGHT_BIT))) == 0) {
    return false;
  }
  return true;
}

static int modeFromGpio(uint16_t gpio) {
  bool left = (gpio & (1UL << MCP_MODE_LEFT_BIT)) == 0;
  bool right = (gpio & (1UL << MCP_MODE_RIGHT_BIT)) == 0;
  if (left && !right) return 1;
  if (right && !left) return 3;
  return 2;   /* centre: both HIGH */
}

static void seedMcpInputs(uint16_t gpio, uint32_t now) {
  for (uint8_t i = 0; i < MCP_BUTTON_COUNT; ++i) {
    bool active = (gpio & (1UL << i)) == 0;   /* buttons 1..8 = bits 0..7 */
    gButtons[i].seed(active, now);
  }
  bool btn9 = (gpio & (1UL << MCP_BTN9_BIT)) == 0;
  gButtons[8].seed(btn9, now);
  gTouchMic.seed((gpio & (1UL << MCP_MIC_TOUCH_BIT)) != 0, now);
  int rawMode = modeFromGpio(gpio);
  gModeSwitch.seed(rawMode, now);
  if (gMode != rawMode) {
    gMode = rawMode;
  }
}

static bool mcpTryInit(uint32_t now) {
  if (mcpConfigure()) {
    uint16_t gpio;
    if (mcpRead(gpio)) {
      gMcpOnline = true;
      gLastMcpGpio = gpio;
      seedMcpInputs(gpio, now);
      gNextMcpInitMs = now + MCP_REINIT_INTERVAL_MS;
      /* The expander may have come back with a different mode-switch
       * position; resynchronise the PC and the mode cache. */
      gForceUiRedraw = true;
      sendLine("MODE:%d", gMode);
      return true;
    }
  }
  gMcpOnline = false;
  gNextMcpInitMs = now + MCP_REINIT_INTERVAL_MS;
  return false;
}

/* ============================================================================
 *  SCD41 CLIMATE SENSOR
 * ==========================================================================*/
static void scdTryStart(uint32_t now) {
  if (gScdStarted) return;
  if ((int32_t)(now - gNextScdInitMs) < 0) return;

  /* The first call after boot may need to leave periodic mode.  The driver's
   * stopPeriodicMeasurement() blocks for 500 ms (datasheet requirement), so
   * this is done once from setup(), never from the 250 Hz task. */
  int16_t err = scd4x.startPeriodicMeasurement();
  if (err == 0) {
    gScdStarted = true;
  } else {
    gNextScdInitMs = now + SCD_RETRY_INTERVAL_MS;
  }
}

static void scdInitialStart() {
  scd4x.begin(Wire, I2C_ADDR_SCD41);
  /* Try to stop an earlier periodic measurement; this also handles a warm
   * reset of the MCU while the sensor kept running. */
  scd4x.stopPeriodicMeasurement();
  int16_t err = scd4x.startPeriodicMeasurement();
  gScdStarted = (err == 0);
  gNextScdInitMs = millis() + SCD_RETRY_INTERVAL_MS;
}

static void formatOneDecimal(float value, char *out, size_t outSize) {
  bool negative = value < 0.0f;
  int tenths = (int)lroundf(fabsf(value) * 10.0f);
  int whole = tenths / 10;
  int frac = tenths % 10;
  snprintf(out, outSize, "%s%d.%d", negative ? "-" : "", whole, frac);
}

static void pollClimate() {
  if (!gScdStarted) {
    scdTryStart(millis());
    return;
  }

  bool ready = false;
  if (scd4x.getDataReadyStatus(ready) != 0 || !ready) {
    return;
  }

  uint16_t co2 = 0;
  float temperature = 0.0f;
  float humidity = 0.0f;
  if (scd4x.readMeasurement(co2, temperature, humidity) != 0) {
    return;
  }
  if (co2 == 0) return;  /* sensor signals an invalid sample this way */

  gCo2 = co2;
  gTemperature = temperature;
  gHumidity = humidity;
  gClimateValid = true;

  char tbuf[12];
  char hbuf[12];
  formatOneDecimal(temperature, tbuf, sizeof(tbuf));
  formatOneDecimal(humidity, hbuf, sizeof(hbuf));
  sendLine("CLIMATE:%u,%s,%s", (unsigned)co2, tbuf, hbuf);
}

/* ============================================================================
 *  DISPLAY - minimalist black & white, 320x240 landscape
 * ----------------------------------------------------------------------------
 *  The ST7789V matrix is natively portrait 240x320. platformio.ini passes
 *  TFT_WIDTH=240 / TFT_HEIGHT=320, and SCREEN_ROTATION=1 swaps the axes in
 *  tft.setRotation(), giving the landscape canvas used by the layout below:
 *  tft.width()=320, tft.height()=240. One fillScreen() clears the whole panel.
 *
 *  Nothing is rendered through a sprite.  The number fields use
 *  setTextPadding() with the measured width of the widest value they can ever
 *  show, so the background erase and the new glyphs leave in the same SPI
 *  pass: no blank frame, no flicker, and no leftover pixels from a previously
 *  longer string.  The progress bar and the microphone frame repaint only the
 *  pixels that actually changed.
 *
 *     0 +------------------------------------------------------------------+
 *       | MASTER                                                  USB      | 0..28
 *    30 +------------------------------------------------------------------+ grey rule
 *       | SYSTEM MASTER                                                    | 34..60
 *       |                                    +---------------------+       |
 *       | 74 %                               |      MIC ACTIVE     |       | 64..112
 *       |                                    +---------------------+       |
 *       | [============================================================]   | 116..130
 *       | TARGET: 74%                                                      | 134..150
 *   152 +------------------------------------------------------------------+ grey rule
 *       | CO2                                                 28.0 C       |
 *       | 642 ppm                                                 27%       | 158..226
 *   240 +------------------------------------------------------------------+
 * ==========================================================================*/
static const int UI_W              = 320;

/* Header: mode on the left, link state on the right, grey rule at y = 30. */
static const int MODE_X            = 10;
static const int MODE_Y            = 1;     /* font 4: 26 px tall            */
static const int HDR_RULE_Y        = 30;

/* Channel name and volume block. */
static const int APP_Y             = 34;
static const int APP_MAX_W         = 300;
static const int NUM_X             = 10;
static const int NUM_Y             = 64;    /* font 6: 48 px tall            */
/* Font 6 is the 48 px numbers-only face: it has no '%' glyph and is not
 * monospaced, so the read-out uses three fixed 30 px digit slots (27 px
 * digits + gap) and a font 4 '%' at a fixed position. */
static const int VOL_SLOT_W        = 30;
static const int VOL_PERCENT_X     = NUM_X + 3 * VOL_SLOT_W + 4;
static const int VOL_PERCENT_Y     = NUM_Y + 22;   /* font 4, bottom aligned  */

static const int BAR_X             = 10;
static const int BAR_Y             = 116;
static const int BAR_W             = 300;
static const int BAR_H             = 14;

static const int TGT_X             = 10;
static const int TGT_Y             = 134;   /* font 2: 16 px tall            */

/* Microphone frame, right of the read-out. */
static const int MIC_X             = 160;
static const int MIC_Y             = 62;
static const int MIC_W             = 150;
static const int MIC_H             = 44;

/* SCD41 climate block, y = 152..240. */
static const int CLIMATE_RULE_Y    = 152;
static const int CO2_LABEL_Y       = 158;   /* font 1: 8 px tall             */
static const int CO2_X             = 10;
static const int CO2_Y             = 168;   /* font 6: 48 px tall            */
static const int UNIT_X            = 146;   /* reserved zone for "ppm"       */
static const int UNIT_Y            = 198;   /* font 2: 16 px tall            */
static const int UNIT_W            = 40;
static const int TEMP_CELL_X       = 190;
static const int TEMP_CELL_Y       = 166;
static const int TEMP_CELL_W       = 120;
static const int TEMP_Y            = 168;   /* font 4: 26 px tall            */
static const int HUM_Y             = 200;

/* Text-padding widths measured after tft.init(); see drawStaticUi(). */
static int gPadMode      = 0;
static int gPadPercent   = 0;
static int gPadCo2       = 0;
static int gPadTarget    = 0;
static int gTargetLabelW = 0;

struct UiCache {
  int mode = -100;
  int online = -1;
  int mic = -1;
  int actual = -1;
  int target = -1;
  int barFill = -1;
  int climateValid = -1;
  int co2 = -1;
  int temp10 = -100000;
  int hum10 = -100000;
  char app[APP_NAME_MAX + 1] = "";
};

static UiCache gUiCache;

static void uiInvalidate() {
  gUiCache = UiCache();
}

/* Select a built-in bitmap font and a full foreground/background pair.  The
 * built-in fonts are used instead of the FreeFonts because they are crisp at
 * every size, need no antialias background and have exact metric heights:
 *   font 1 = 8 px, font 2 = 16 px, font 4 = 26 px, font 6 = 48 px. */
static void uiFont(uint8_t font, uint16_t fg) {
  tft.setTextFont(font);
  tft.setTextSize(1);
  tft.setTextColor(fg, C_BG);
  tft.setTextPadding(0);
  tft.setTextDatum(TL_DATUM);
}

/* Copy src into dst, hard-limited to 14 characters and then to maxWidth px of
 * the given font.  The channel name can never spill over the 320 px canvas. */
static void fitText(const char *src, char *dst, size_t dstSize,
                    uint8_t font, int maxWidth) {
  if (dstSize == 0) return;
  dst[0] = '\0';
  if (src == NULL) return;

  size_t limit = dstSize - 1;
  if (limit > 14) limit = 14;

  size_t n = 0;
  while (src[n] != '\0' && n < limit) {
    dst[n] = src[n];
    ++n;
  }
  dst[n] = '\0';

  while (n > 1 && tft.textWidth(dst, font) > maxWidth) {
    dst[--n] = '\0';
  }
  if (src[n] != '\0' && n >= 2) {
    dst[n - 1] = '~';   /* truncation marker, still inside maxWidth */
  }
}

/* Shorter values are padded to a fixed width with the background colour.  The
 * width is measured once for the widest string the field can ever display, so
 * a redraw never needs a separate fillRect() and therefore never flickers. */
static int padFor(const char *widest, uint8_t font) {
  tft.setTextFont(font);
  tft.setTextSize(1);
  return tft.textWidth(widest, font) + 2;
}

static void drawStaticUi() {
  tft.fillScreen(C_BG);

  /* Grey hairline under the header and above the climate block. */
  tft.drawFastHLine(0, HDR_RULE_Y, UI_W, C_GRAY);
  tft.drawFastHLine(0, CLIMATE_RULE_Y, UI_W, C_GRAY);

  /* Progress bar: 1 px white frame around a black track.  Later updates only
   * touch the fill, so the frame never flickers. */
  tft.drawRect(BAR_X, BAR_Y, BAR_W, BAR_H, C_WHITE);
  tft.fillRect(BAR_X + 1, BAR_Y + 1, BAR_W - 2, BAR_H - 2, C_BG);

  /* Static captions.  "ppm" is drawn next to the CO2 number in drawClimate(). */
  uiFont(1, C_GRAY);
  tft.drawString("CO2", CO2_X, CO2_LABEL_Y);
  uiFont(2, C_GRAY);
  tft.drawString("TARGET:", TGT_X, TGT_Y);
  gTargetLabelW = tft.textWidth("TARGET:", 2);

  /* Widest value each field can ever display. */
  gPadMode   = padFor("APP SELECT", 4);
  gPadPercent = padFor("%", 4);
  gPadCo2    = padFor("88888", 6);
  gPadTarget = padFor("100%", 2);

  uiInvalidate();
}

static void drawHeaderMode(bool force) {
  int mode = gMode;
  if (!force && mode == gUiCache.mode) return;
  gUiCache.mode = mode;

  uiFont(4, C_WHITE);
  tft.setTextPadding(gPadMode);
  tft.drawString(modeLabel(mode), MODE_X, MODE_Y);
  tft.setTextPadding(0);
}

static void drawPcStatus(bool force) {
  int online = gOnline ? 1 : 0;
  if (!force && online == gUiCache.online) return;
  gUiCache.online = online;

  /* Right-aligned on a reserved cell: clearing the cell is cheaper and safer
   * than relying on padding for a right datum, and it changes only when the
   * link state actually toggles. */
  tft.fillRect(UI_W - 64, 3, 64, 24, C_BG);
  uiFont(2, online ? C_WHITE : C_GRAY);
  tft.setTextDatum(TR_DATUM);
  tft.drawString(online ? "USB" : "--", UI_W - 10, 7);
  tft.setTextDatum(TL_DATUM);
}

static void drawAppName(bool force) {
  if (!force && strcmp(gAppName, gUiCache.app) == 0) return;
  strncpy(gUiCache.app, gAppName, APP_NAME_MAX);
  gUiCache.app[APP_NAME_MAX] = '\0';

  char fitted[APP_NAME_MAX + 1];
  fitText(gAppName, fitted, sizeof(fitted), 4, APP_MAX_W);

  /* Padded to the full field: a shorter new name erases the tail of a longer
   * old one in the same pass, which is what used to corrupt the font. */
  uiFont(4, C_WHITE);
  tft.setTextPadding(APP_MAX_W);
  tft.drawString(fitted, 10, APP_Y);
  tft.setTextPadding(0);
}

static void drawVolume(bool force) {
  float targetF;
  float actualF;
  portENTER_CRITICAL(&gStateMux);
  targetF = gTargetPct;
  actualF = gActualPct;
  portEXIT_CRITICAL(&gStateMux);

  int actual = clampInt((int)lroundf(actualF), 0, 100);
  int target = clampInt((int)lroundf(targetF), 0, 100);

  if (!force && actual == gUiCache.actual && target == gUiCache.target) return;

  int previousFill = force ? 0 : gUiCache.barFill;
  if (previousFill < 0) previousFill = 0;
  gUiCache.actual = actual;
  gUiCache.target = target;

  /* Huge percentage.  Font 6 only contains digits, ':' '-' '.' and 'a','p','m',
   * so "74%" would silently drop the '%' and a proportional number would leave
   * residues.  Three fixed slots (blanked individually when not used) plus a
   * font 4 '%' at a constant position solve both problems without a sprite. */
  char digit[2] = {0, 0};
  int hundreds = actual / 100;
  int tens = (actual / 10) % 10;
  int ones = actual % 10;
  const int values[3] = {hundreds, tens, ones};
  const bool used[3] = {actual >= 100, actual >= 10, true};

  uiFont(6, C_WHITE);
  for (int i = 0; i < 3; ++i) {
    int x = NUM_X + i * VOL_SLOT_W;
    if (used[i]) {
      digit[0] = (char)('0' + values[i]);
      tft.setTextPadding(VOL_SLOT_W);
      tft.drawString(digit, x, NUM_Y);
    } else {
      /* Leading slot: a plain fill is guaranteed to erase the previous digit
       * even if the font's space glyph were optimised away. */
      tft.fillRect(x, NUM_Y, VOL_SLOT_W, 48, C_BG);
    }
  }
  tft.setTextPadding(0);

  uiFont(4, C_WHITE);
  tft.setTextPadding(gPadPercent);
  tft.drawString("%", VOL_PERCENT_X, VOL_PERCENT_Y);
  tft.setTextPadding(0);

  /* Bar fill: repaint only the union of the old and the new segment. */
  int innerW = BAR_W - 2;
  int fillW = innerW * actual / 100;
  if (actual > 0 && fillW < 2) fillW = 2;
  if (fillW > innerW) fillW = innerW;
  if (fillW != previousFill) {
    int lo = (previousFill < fillW) ? previousFill : fillW;
    int hi = (previousFill < fillW) ? fillW : previousFill;
    if (hi > lo) {
      tft.fillRect(BAR_X + 1 + lo, BAR_Y + 1, hi - lo, BAR_H - 2,
                   (fillW > previousFill) ? C_WHITE : C_BG);
    }
  }
  gUiCache.barFill = fillW;

  /* Target value, right after the static "TARGET:" caption. */
  char targetText[8];
  snprintf(targetText, sizeof(targetText), "%d%%", target);
  uiFont(2, C_WHITE);
  tft.setTextPadding(gPadTarget);
  tft.drawString(targetText, TGT_X + gTargetLabelW + 8, TGT_Y);
  tft.setTextPadding(0);
}

static void drawMic(bool force) {
  int mic = gMicMuted ? 1 : 0;
  if (!force && mic == gUiCache.mic) return;
  gUiCache.mic = mic;

  uint16_t color = gMicMuted ? C_ACCENT : C_WHITE;
  const char *label = gMicMuted ? "MIC MUTED" : "MIC ACTIVE";

  /* Two-pixel frame.  Both labels have the same length, and the whole frame
   * is repainted only on a real state change. */
  tft.fillRect(MIC_X, MIC_Y, MIC_W, MIC_H, C_BG);
  tft.drawRect(MIC_X, MIC_Y, MIC_W, MIC_H, color);
  tft.drawRect(MIC_X + 1, MIC_Y + 1, MIC_W - 2, MIC_H - 2, color);

  uiFont(4, color);
  tft.setTextDatum(MC_DATUM);
  tft.drawString(label, MIC_X + MIC_W / 2, MIC_Y + MIC_H / 2);
  tft.setTextDatum(TL_DATUM);
}

static void drawClimate(bool force) {
  float temperature = gTemperature;
  float humidity = gHumidity;
  int co2 = (int)gCo2;
  int valid = gClimateValid ? 1 : 0;
  int temp10 = valid ? (int)lroundf(temperature * 10.0f) : -100000;
  int hum10 = valid ? (int)lroundf(humidity * 10.0f) : -100000;

  if (!force && valid == gUiCache.climateValid && co2 == gUiCache.co2 &&
      temp10 == gUiCache.temp10 && hum10 == gUiCache.hum10) {
    return;
  }
  gUiCache.climateValid = valid;
  gUiCache.co2 = co2;
  gUiCache.temp10 = temp10;
  gUiCache.hum10 = hum10;

  /* CO2 in ppm: large white read-out, muted red above 1200 ppm.  The fixed
   * padding width covers five digits, so a shorter sample cannot leave the
   * tail of the previous number behind. */
  char co2Text[8];
  if (valid) snprintf(co2Text, sizeof(co2Text), "%d", co2);
  else snprintf(co2Text, sizeof(co2Text), "--");

  uint16_t co2Color = valid ? (co2 > 1200 ? C_ACCENT : C_WHITE) : C_GRAY;
  uiFont(6, co2Color);
  tft.setTextPadding(gPadCo2);
  tft.drawString(co2Text, CO2_X, CO2_Y);
  tft.setTextPadding(0);

  /* "ppm" follows the number.  The digits' padded field ends at x=147; the
   * fixed zone to its right is cleared first so a unit that used to sit
   * further right cannot be left behind.  The width is measured while font 6
   * is still selected. */
  int co2W = tft.textWidth(co2Text, 6);
  tft.fillRect(UNIT_X, UNIT_Y - 4, UNIT_W, 24, C_BG);
  uiFont(2, C_GRAY);
  tft.drawString("ppm", CO2_X + co2W + 6, UNIT_Y);

  /* Temperature, right-aligned cell (rare, 5 s update, so a full cell clear
   * is cheaper than chasing glyph positions). */
  tft.fillRect(TEMP_CELL_X, TEMP_CELL_Y, TEMP_CELL_W, 30, C_BG);
  if (valid) {
    char tbuf[10];
    formatOneDecimal(temperature, tbuf, sizeof(tbuf));
    uiFont(4, C_WHITE);
    int tW = tft.textWidth(tbuf, 4);
    int cW = tft.textWidth("C", 4);
    int x = UI_W - 10 - (tW + 9 + cW);
    tft.drawString(tbuf, x, TEMP_Y);
    /* Degree sign: the bitmap fonts are ASCII-only, so draw a tiny ring. */
    tft.drawCircle(x + tW + 4, TEMP_Y + 4, 2, C_WHITE);
    tft.drawString("C", x + tW + 9, TEMP_Y);
  } else {
    uiFont(4, C_GRAY);
    tft.setTextDatum(TR_DATUM);
    tft.drawString("--", UI_W - 10, TEMP_Y);
    tft.setTextDatum(TL_DATUM);
  }

  /* Humidity, right-aligned cell. */
  tft.fillRect(TEMP_CELL_X, HUM_Y - 4, TEMP_CELL_W, 30, C_BG);
  char hbuf[8];
  if (valid) snprintf(hbuf, sizeof(hbuf), "%d%%", (int)lroundf(humidity));
  else snprintf(hbuf, sizeof(hbuf), "--");
  uiFont(4, valid ? C_WHITE : C_GRAY);
  tft.setTextDatum(TR_DATUM);
  tft.drawString(hbuf, UI_W - 10, HUM_Y);
  tft.setTextDatum(TL_DATUM);
}

static void updateUi(bool force) {
  if (gSleeping || gSaverActive) return;

  if (gForceUiRedraw) {
    gForceUiRedraw = false;
    force = true;
  }

  gOnline = (gLastRxMs != 0) &&
            !elapsed(millis(), gLastRxMs, LINK_TIMEOUT_MS);

  drawHeaderMode(force);
  drawPcStatus(force);
  drawAppName(force);
  drawVolume(force);
  drawMic(force);
  drawClimate(force);
}

static void displayBacklight(bool on) {
  digitalWrite(TFT_BL, (on == (TFT_BL_ACTIVE_HIGH != 0)) ? HIGH : LOW);
}

/* Physical reset of the panel.  TFT_eSPI also toggles RST during init(), but
 * doing it explicitly guarantees a known GRAM state after a warm reboot or a
 * hot-plugged 3.3 V rail. */
static void displayHardwareReset() {
  pinMode(PIN_TFT_RST, OUTPUT);
  digitalWrite(PIN_TFT_RST, LOW);
  delay(20);
  digitalWrite(PIN_TFT_RST, HIGH);
  delay(120);
}

static void displayInit() {
  /* GPIO 15 drives the backlight LED cathode; HIGH turns it on. */
  pinMode(TFT_BL, OUTPUT);
  digitalWrite(TFT_BL, HIGH);
  displayHardwareReset();

  tft.init();
  tft.setRotation(SCREEN_ROTATION);
  tft.setSwapBytes(false);
#if TFT_INVERT_COLORS
  tft.invertDisplay(true);
#endif
  tft.setTextWrap(false);
  tft.setTextDatum(TL_DATUM);

  /* Full GRAM clear over the whole 320x240 panel.  TFT_eSPI only clears the
   * area given by TFT_WIDTH/TFT_HEIGHT, so this is what removes the strip of
   * uninitialised GRAM that used to stay on the right edge. */
  tft.fillScreen(TFT_BLACK);

  drawStaticUi();

  /* TJpg_Decoder outputs RGB565 words whose bytes must be swapped once for
   * the panel.  TFT_eSPI stays with setSwapBytes(false), so pushImage() in
   * idleJpegOutput() sends the already-swapped pixels without a second swap
   * (which used to turn reds into turquoise/blue). */
  TJpgDec.setCallback(idleJpegOutput);
  TJpgDec.setSwapBytes(true);
  TJpgDec.setJpgScale(1);
}

static void displaySleep() {
  /* Order matters: extinguish the LEDs first, then blank GRAM and send the
   * display's own sleep command 0x10. */
  displayBacklight(false);
  tft.fillScreen(TFT_BLACK);
  tft.writecommand(0x10);   /* SLPIN - required by the specification */
}

static void displayWake() {
  /* Wake with the backlight still off, repaint everything, and only then turn
   * the LEDs on: the user never sees a white flash or stale GRAM. */
  tft.writecommand(0x11);   /* SLPOUT */
  delay(120);
  tft.writecommand(0x29);   /* DISPON */
  delay(20);
  tft.setRotation(SCREEN_ROTATION);
  tft.setSwapBytes(false);
  tft.fillScreen(TFT_BLACK);
  drawStaticUi();
  updateUi(true);
  displayBacklight(true);
}

/* ============================================================================
 *  IDLE SCREENSAVER - procedural black & white animation or /idle.mjpeg
 * ----------------------------------------------------------------------------
 *  Both the normal UI and the saver use the same landscape 320x240 canvas
 *  (tft.setRotation(SCREEN_ROTATION), i.e. rotation 1).  The video clip is
 *  320x240 JPEG at the clip's own FPS, drawn at (0, 0) to fill the panel.
 *  Activity only updates timestamps; stopping the saver repaints the main UI.
 * ==========================================================================*/
static uint8_t gSaverFrameBuf[SAVER_MAX_FRAME_BYTES];

/* NVS namespace left as "pult" from the old name: renaming it would reset the
 * saved screensaver settings on boards that already ran the previous firmware. */
static void loadSaverConfig() {
  gSaverEnabled = SAVER_DEFAULT_ENABLED;
  gSaverTimeoutSec = SAVER_DEFAULT_TIMEOUT_SEC;
  gSaverLoopSec = SAVER_DEFAULT_LOOP_SEC;
  if (gPrefs.begin("pult", true)) {
    gSaverEnabled = gPrefs.getBool("id_en", SAVER_DEFAULT_ENABLED);
    gSaverTimeoutSec = gPrefs.getUInt("id_to", SAVER_DEFAULT_TIMEOUT_SEC);
    gSaverLoopSec = gPrefs.getUInt("id_lp", SAVER_DEFAULT_LOOP_SEC);
    gPrefs.end();
  }
  if (gSaverTimeoutSec < SAVER_MIN_TIMEOUT_SEC ||
      gSaverTimeoutSec > SAVER_MAX_TIMEOUT_SEC) {
    gSaverTimeoutSec = SAVER_DEFAULT_TIMEOUT_SEC;
  }
  if (gSaverLoopSec < SAVER_MIN_LOOP_SEC || gSaverLoopSec > SAVER_MAX_LOOP_SEC) {
    gSaverLoopSec = SAVER_DEFAULT_LOOP_SEC;
  }
}

static void saveSaverConfig() {
  if (!gPrefs.begin("pult", false)) return;
  gPrefs.putBool("id_en", gSaverEnabled);
  gPrefs.putUInt("id_to", gSaverTimeoutSec);
  gPrefs.putUInt("id_lp", gSaverLoopSec);
  gPrefs.end();
}

/* TJpg_Decoder hands out RGB565 blocks with bytes already swapped because
 * TJpgDec.setSwapBytes(true) is set once in displayInit().  TFT_eSPI's
 * byte-swap is deliberately left off, so the callback just pushes the block:
 * swapping again here would corrupt red into turquoise/blue. */
static bool idleJpegOutput(int16_t x, int16_t y, uint16_t w, uint16_t h,
                           uint16_t *bitmap) {
  if (!gSaverActive) return false;
  /* Video decoding + SPI pushes run in the ioTask and a whole 320x240 frame
   * takes long enough that a quick key press could otherwise fall between
   * two polls.  Poll the same debounced inputs from inside the JPEG block
   * callback; a real activity event sets gSaverAbortDecode and this callback
   * returns false so the main UI is restored immediately. */
  if (gSaverDecodeActive) {
    uint32_t now = millis();
    if (elapsed(now, gSaverLastInputPollMs, SAVER_INPUT_POLL_MS)) {
      gSaverLastInputPollMs = now;
      pollPowerTouch(now);
      if (!gSaverActive) return false;
      pollMcpInputs(now);
      if (gSaverAbortDecode || !gSaverActive) return false;
      pollEncoder(now);
      if (gSaverAbortDecode || !gSaverActive) return false;
    }
  }
  if (w == 0 || h == 0 || x < 0 || y < 0) return false;
  if ((uint32_t)x + (uint32_t)w > (uint32_t)SAVER_W) return false;
  if ((uint32_t)y + (uint32_t)h > (uint32_t)SAVER_H) return false;
  tft.pushImage(x, y, w, h, bitmap);
  return true;
}

static int idleProcRadius(int index, float phase) {
  switch (index) {
    case 0:
      return 34 + (int)lroundf(18.0f * (0.5f + 0.5f * sinf(phase)));
    case 1:
      return 58 + (int)lroundf(22.0f * (0.5f + 0.5f * sinf(phase + 2.0943951f)));
    default:
      return 82 + (int)lroundf(24.0f * (0.5f + 0.5f * sinf(phase + 4.1887902f)));
  }
}

static void idleResetProcedural() {
  for (int i = 0; i < 3; ++i) gProcRing[i] = -1;
  gProcDot = -1;
  tft.fillScreen(TFT_BLACK);
}

static void idleDrawProcedural(uint32_t now) {
  uint32_t cycleMs = gSaverLoopSec * 1000UL;
  if (cycleMs == 0) cycleMs = 1000UL;
  uint32_t inCycle = (now - gSaverCycleStartMs) % cycleMs;
  float phase = 2.0f * PI * (float)inCycle / (float)cycleMs;
  const int cx = SAVER_W / 2;
  const int cy = SAVER_H / 2;

  int radii[3];
  for (int i = 0; i < 3; ++i) radii[i] = idleProcRadius(i, phase);
  int dot = 5 + (int)lroundf(4.0f * (0.5f + 0.5f * sinf(phase * 2.0f)));

  /* Erase only the three old 1 px rings and the old centre disc, then draw
   * the new ones.  All rings live in separate radius bands, so an erase can
   * never bite into another ring. */
  for (int i = 0; i < 3; ++i) {
    if (gProcRing[i] >= 0) tft.drawCircle(cx, cy, gProcRing[i], TFT_BLACK);
  }
  if (gProcDot >= 0) tft.fillCircle(cx, cy, gProcDot, TFT_BLACK);

  for (int i = 0; i < 3; ++i) {
    tft.drawCircle(cx, cy, radii[i], TFT_WHITE);
    gProcRing[i] = radii[i];
  }
  tft.fillCircle(cx, cy, dot, TFT_WHITE);
  gProcDot = dot;
}

/* Read the next JPEG from the concatenated MJPEG file into RAM.  TJpgDec reads
 * input in blocks and may read ahead, so decoding straight from the shared
 * file would lose following frames; the buffer decouples the two. */
static size_t idleReadNextJpegFrame(bool wrapAtEof = true) {
  if (!gSaverFile) return 0;
  for (uint8_t attempt = 0; attempt < 2; ++attempt) {
    uint32_t chunkStart = gSaverFile.position();
    size_t n = 0;
    size_t soi = SIZE_MAX;
    size_t eoi = SIZE_MAX;
    /* Read in small chunks: most 320x240 JPEGs are only a few kilobytes,
     * while always reading the full 64 KB capacity would waste most of the
     * SPI-flash bandwidth and starve the video cadence. */
    while (n < SAVER_MAX_FRAME_BYTES) {
      size_t want = SAVER_MAX_FRAME_BYTES - n;
      const size_t readStep = 4096;
      if (want > readStep) want = readStep;
      size_t got = gSaverFile.read(gSaverFrameBuf + n, want);
      if (got == 0) break;
      n += got;

      if (soi == SIZE_MAX) {
        for (size_t i = 0; i + 1 < n; ++i) {
          if (gSaverFrameBuf[i] == 0xFF && gSaverFrameBuf[i + 1] == 0xD8) {
            soi = i;
            break;
          }
        }
      }
      if (soi != SIZE_MAX) {
        for (size_t i = soi + 2; i + 1 < n; ++i) {
          if (gSaverFrameBuf[i] == 0xFF && gSaverFrameBuf[i + 1] == 0xD9) {
            eoi = i;
            break;
          }
        }
      }
      if (eoi != SIZE_MAX) break;
    }

    if (soi == SIZE_MAX) {
      if (wrapAtEof && attempt == 0) {
        gSaverFile.seek(0);
        continue;
      }
      return 0;
    }
    if (eoi == SIZE_MAX) return 0;   /* a frame larger than our RAM buffer */

    size_t frameLen = eoi + 2 - soi;
    if (soi > 0) memmove(gSaverFrameBuf, gSaverFrameBuf + soi, frameLen);
    gSaverFile.seek(chunkStart + (uint32_t)(soi + frameLen));
    return frameLen;
  }
  return 0;
}

static uint32_t idleReadSaverFps() {
  uint32_t fps = SAVER_DEFAULT_FPS;
  File meta = LittleFS.open(SAVER_FORMAT_FILE, "r");
  if (!meta) return fps;
  char buf[32];
  size_t n = meta.readBytes(buf, sizeof(buf) - 1);
  meta.close();
  buf[n] = '\0';
  const char *key = strstr(buf, "fps=");
  if (key != NULL) {
    unsigned long value = strtoul(key + 4, NULL, 10);
    if (value >= SAVER_MIN_FPS && value <= SAVER_MAX_FPS) {
      fps = (uint32_t)value;
    }
  }
  return fps;
}

static void idleStartScreensaver(uint32_t now) {
  if (gSaverActive) return;
  gSaverActive = true;
  gSaverCycleStartMs = now;
  gSaverNextFrameMs = now;
  gSaverFramesDrawn = 0;
  gSaverFrameIndex = 0;
  gSaverVideoFrameCount = 0;
  gSaverVideoFps = SAVER_DEFAULT_FPS;
  gSaverLastVideoTarget = -1;
  gSaverUsingVideo = false;
  gSaverAbortDecode = false;
  gProcDot = -1;
  for (int i = 0; i < 3; ++i) gProcRing[i] = -1;

  /* Keep TFT_eSPI's byte swap off: TJpgDec.setSwapBytes(true) already did the
   * one required RGB565 byte swap, so pushImage() must not swap it again. */
  tft.setSwapBytes(false);
  tft.setRotation(SCREEN_ROTATION);
  tft.fillScreen(TFT_BLACK);

  /* Check the first frame dimensions with a path-based probe.  The File
   * overload of getFsJpgSize() closes the shared handle it is given, so it
   * must not be called on gSaverFile itself. */
  uint16_t frameW = 0;
  uint16_t frameH = 0;
  JRESULT probeResult = TJpgDec.getFsJpgSize(&frameW, &frameH, SAVER_FILE, LittleFS);
  if (LittleFS.exists(SAVER_FORMAT_FILE) &&
      probeResult == JDR_OK && frameW == SAVER_W && frameH == SAVER_H) {
    gSaverVideoFps = idleReadSaverFps();
    gSaverFile = LittleFS.open(SAVER_FILE, "r");
    if (gSaverFile) gSaverUsingVideo = true;
  }

  if (gSaverUsingVideo) {
    /* Make sure the first complete JPEG frame is really present before
     * committing to video mode; otherwise fall back to the procedural loop. */
    if (idleReadNextJpegFrame() == 0) {
      gSaverFile.close();
      gSaverFile = File();
      gSaverUsingVideo = false;
    } else {
      /* Count frames once so an already uploaded clip always loops for its
       * own duration, even if the requested loop length was changed later. */
      gSaverVideoFrameCount = 1;
      while (idleReadNextJpegFrame(false) > 0) ++gSaverVideoFrameCount;
      gSaverFile.seek(0);
    }
  }
  if (!gSaverUsingVideo) {
    idleResetProcedural();
  }
}

static void idleStopScreensaver() {
  if (!gSaverActive) return;
  gSaverActive = false;
  if (gSaverFile) {
    gSaverFile.close();
    gSaverFile = File();
  }
  gSaverUsingVideo = false;
  gSaverAbortDecode = false;
  gSaverDecodeActive = false;
  gSaverFrameIndex = 0;
  gSaverLastVideoTarget = -1;
  gProcDot = -1;
  for (int i = 0; i < 3; ++i) gProcRing[i] = -1;

  tft.setSwapBytes(false);
  tft.setRotation(SCREEN_ROTATION);
  if (!gSleeping) {
    uiInvalidate();
    drawStaticUi();
    updateUi(true);
  }
}

static void idleNoteActivity(uint32_t now) {
  gLastActivityMs = now;
  if (!gSaverActive) return;
  if (gSaverDecodeActive) {
    /* We are inside TJpgDec.drawJpg(); let its callback abort the frame and
     * restore the UI as soon as drawJpg() returns to idleServiceScreensaver. */
    gSaverAbortDecode = true;
  } else {
    idleStopScreensaver();
  }
}

static void idleAbortForPowerSleep() {
  if (!gSaverActive) return;
  gSaverActive = false;
  gSaverAbortDecode = false;
  if (gSaverFile) {
    gSaverFile.close();
    gSaverFile = File();
  }
  gSaverUsingVideo = false;
  gSaverFrameIndex = 0;
  gSaverLastVideoTarget = -1;
  tft.setSwapBytes(false);
}

static void idleServiceScreensaver(uint32_t now) {
  if (!gSaverActive) return;
  uint32_t cycleMs = gSaverLoopSec * 1000UL;
  if (gSaverUsingVideo && gSaverVideoFrameCount > 0) {
    /* The uploaded clip carries its real length (frames / FPS). gSaverLoopSec
     * is the target for the next conversion and for the built-in animation. */
    cycleMs = gSaverVideoFrameCount * 1000UL / gSaverVideoFps;
  }
  if (cycleMs < 1000UL) cycleMs = 1000UL;
  if (elapsed(now, gSaverCycleStartMs, cycleMs)) {
    uint32_t cycles = (now - gSaverCycleStartMs) / cycleMs;
    gSaverCycleStartMs += cycles * cycleMs;
    gSaverNextFrameMs = now;
    if (gSaverUsingVideo) {
      gSaverFile.seek(0);
      gSaverFrameIndex = 0;
      gSaverLastVideoTarget = -1;
    }
  }
  if ((int32_t)(now - gSaverNextFrameMs) < 0) return;

  if (gSaverUsingVideo) {
    /* The clip is a timeline at gSaverVideoFps whose length comes from its
     * frame count. Decoding a full 320x240 JPEG and pushing it over the
     * 27 MHz panel bus can take longer than one frame slot, so displaying every
     * frame would stretch the clip past its loop.
     * Instead pick the frame belonging to the current point of the timeline
     * and drop only the surplus frames on the way to it: the whole clip stays
     * visible and the panel renders as fast as its SPI bandwidth allows. */
    uint32_t requestedTarget =
        ((now - gSaverCycleStartMs) * gSaverVideoFps) / 1000UL;
    if ((int32_t)requestedTarget <= gSaverLastVideoTarget) return;
    uint32_t target = requestedTarget;
    if (gSaverVideoFrameCount > 0) {
      target %= gSaverVideoFrameCount;
      if (gSaverFrameIndex >= gSaverVideoFrameCount) {
        gSaverFrameIndex = 0;
        gSaverFile.seek(0);
      }
    }

    while (gSaverFrameIndex < target) {
      if (idleReadNextJpegFrame() == 0) {
        if (gSaverFrameIndex == 0) {
          /* Not even one frame can be read. */
          gSaverVideoFrameCount = 0;
          gSaverFrameIndex = 0;
          gSaverLastVideoTarget = -1;
          break;
        }
        /* EOF before the requested timeline position: remember the real frame
         * count (a source shorter than loop_sec produces fewer frames), wrap
         * to the start and map the target into that shorter loop. */
        if (gSaverVideoFrameCount == 0) gSaverVideoFrameCount = gSaverFrameIndex;
        target %= gSaverVideoFrameCount;
        gSaverFrameIndex = 0;
        gSaverFile.seek(0);
        if (target == 0) break;
        continue;
      }
      ++gSaverFrameIndex;
    }

    size_t len = idleReadNextJpegFrame();
    JRESULT drawResult = JDR_INP;
    if (len > 0) {
      /* Arm polling in the JPEG block callback; it runs hundreds of times per
       * frame, giving inputs ~5 ms responsiveness even during video playback. */
      gSaverDecodeActive = true;
      gSaverAbortDecode = false;
      gSaverLastInputPollMs = millis() - SAVER_INPUT_POLL_MS;
      drawResult = TJpgDec.drawJpg(0, 0, gSaverFrameBuf, (uint32_t)len);
      gSaverDecodeActive = false;
    }

    /* A button/encoder/touch press or a >2% manual fader move interrupted the
     * frame.  It has already been sent to the PC by pollMcpInputs()/pollEncoder();
     * now leave the saver cleanly instead of treating the abort as a corrupt
     * JPEG and falling back to the procedural animation. */
    if (!gSaverActive) return;
    if (gSaverAbortDecode) {
      gSaverAbortDecode = false;
      idleStopScreensaver();
      return;
    }

    if (len == 0 || drawResult != JDR_OK) {
      /* Corrupt or unsupported clip: never leave a frozen/black screen while
       * the saver is still due - continue with the built-in animation. */
      if (gSaverFile) {
        gSaverFile.close();
        gSaverFile = File();
      }
      gSaverUsingVideo = false;
      gSaverFrameIndex = 0;
      gSaverVideoFrameCount = 0;
      gSaverLastVideoTarget = -1;
      idleResetProcedural();
      return;
    }
    ++gSaverFramesDrawn;
    ++gSaverFrameIndex;
    gSaverLastVideoTarget = (int32_t)requestedTarget;
    gSaverNextFrameMs = gSaverCycleStartMs +
                        ((requestedTarget + 1UL) * 1000UL) / gSaverVideoFps;
  } else {
    gSaverNextFrameMs = now + 40;
    idleDrawProcedural(now);
  }
}

/* ============================================================================
 *  POWER / SLEEP TOGGLE
 * ==========================================================================*/
static void togglePowerState() {
  if (!gSleeping) {
    portENTER_CRITICAL(&gStateMux);
    gSleeping = true;
    gTargetActive = false;
    ++gTargetSeq;
    gFaderPending = false;
    gManualUi = false;
    portEXIT_CRITICAL(&gStateMux);
    encoderReset();
    uploadAbort(true);
    idleAbortForPowerSleep();
    sendLine("POWER:0");
    displaySleep();
  } else {
    portENTER_CRITICAL(&gStateMux);
    gSleeping = false;
    gTargetActive = false;
    gFaderPending = false;
    ++gTargetSeq;
    portEXIT_CRITICAL(&gStateMux);
    encoderReset();

    /* Re-arm all edge detectors so a finger still resting on a key cannot
     * fire a phantom event immediately after wake. */
    uint32_t now = millis();
    gTouchMic.seed(gTouchMic.stable, now);
    gTouchPower.seed(gTouchPower.stable, now);
    for (uint8_t i = 0; i < MCP_BUTTON_COUNT; ++i) {
      gButtons[i].seed(gButtons[i].stable, now);
    }
    gEncoderSwitch.seed(gEncoderSwitch.stable, now);
    gLastActivityMs = now;
    uiInvalidate();
    displayWake();
    sendLine("POWER:1");
  }
}

/* ============================================================================
 *  INPUT POLLING (called from ioTask every 5 ms)
 * ==========================================================================*/
static void pollPowerTouch(uint32_t now) {
  bool active = digitalRead(PIN_TOUCH_POWER) == HIGH;
  if (gTouchPower.update(active, now, TOUCH_DEBOUNCE_MS) && active) {
    togglePowerState();
  }
}

static void pollMcpInputs(uint32_t now) {
  if (!gMcpOnline) {
    if ((int32_t)(now - gNextMcpInitMs) >= 0) {
      mcpTryInit(now);
    }
    return;
  }

  uint16_t gpio;
  if (!mcpRead(gpio)) {
    gMcpOnline = false;
    gNextMcpInitMs = now + MCP_REINIT_INTERVAL_MS;
    return;
  }
  gLastMcpGpio = gpio;

  if (gSleeping) {
    /* Keep edge detectors seeded while asleep, but emit no button/touch
     * events.  The mode switch is still tracked so the PC stays in sync. */
    seedMcpInputs(gpio, now);
    return;
  }

  for (uint8_t i = 0; i < MCP_BUTTON_COUNT; ++i) {
    bool active;
    if (i < 8) {
      active = (gpio & (1UL << i)) == 0;
    } else {
      active = (gpio & (1UL << MCP_BTN9_BIT)) == 0;
    }
    if (gButtons[i].update(active, now, BUTTON_DEBOUNCE_MS) && active) {
      idleNoteActivity(now);
      sendLine("BTN:%u", (unsigned)(i + 1));
    }
  }

  bool micTouch = (gpio & (1UL << MCP_MIC_TOUCH_BIT)) != 0;
  if (gTouchMic.update(micTouch, now, TOUCH_DEBOUNCE_MS) && micTouch) {
    idleNoteActivity(now);
    sendLine("MIC_TOGGLE:1");
  }

  int rawMode = modeFromGpio(gpio);
  if (gModeSwitch.update(rawMode, now, MODE_DEBOUNCE_MS)) {
    if (rawMode != gMode) {
      idleNoteActivity(now);
      gMode = rawMode;
      sendLine("MODE:%d", gMode);
    }
  }
}

static int32_t gEncoderAccum = 0;

static void pollEncoder(uint32_t now) {
  if (gSleeping) {
    (void)encoderTakeDelta();
    gEncoderAccum = 0;
    gEncoderSwitch.update(digitalRead(PIN_ENC_SW) == LOW, now, ENC_SW_DEBOUNCE_MS);
    return;
  }

  int32_t delta = encoderTakeDelta();
  if (INVERT_ENCODER) delta = -delta;
  gEncoderAccum += delta;

  while (gEncoderAccum >= ENCODER_STEPS_PER_DETENT) {
    gEncoderAccum -= ENCODER_STEPS_PER_DETENT;
    idleNoteActivity(now);
    sendLine("ENC:+1");
  }
  while (gEncoderAccum <= -ENCODER_STEPS_PER_DETENT) {
    gEncoderAccum += ENCODER_STEPS_PER_DETENT;
    idleNoteActivity(now);
    sendLine("ENC:-1");
  }

  bool pressed = digitalRead(PIN_ENC_SW) == LOW;
  if (gEncoderSwitch.update(pressed, now, ENC_SW_DEBOUNCE_MS) && pressed) {
    idleNoteActivity(now);
    sendLine("ENC_SW:1");
  }
}

/* ============================================================================
 *  IO / UI / COMMUNICATION TASK
 * ==========================================================================*/
static void ioTask(void *arg) {
  (void)arg;
  uint32_t lastPoll = 0;
  uint32_t lastUi = 0;
  uint32_t lastClimate = 0;
  uint32_t lastFaderTx = 0;

  for (;;) {
    uint32_t now = millis();

    pollSerial();

    /* Any manual fader movement recorded by motorTask is user activity. */
    uint32_t manualMs = gLastManualMs;
    if (manualMs != gObservedManualMs) {
      gObservedManualMs = manualMs;
      idleNoteActivity(now);
    }

    if (elapsed(now, lastPoll, IO_POLL_PERIOD_MS)) {
      lastPoll = now;
      pollPowerTouch(now);
      pollMcpInputs(now);
      pollEncoder(now);
    }

    if (elapsed(now, lastClimate, SCD_READ_INTERVAL_MS)) {
      lastClimate = now;
      pollClimate();
    }

    if (!gSleeping && !gUploadActive) {
      if (!gSaverActive && gSaverEnabled &&
          elapsed(now, gLastActivityMs, (uint32_t)gSaverTimeoutSec * 1000UL)) {
        idleStartScreensaver(now);
      }
      if (gSaverActive) idleServiceScreensaver(now);
    }

    if (elapsed(now, lastUi, TFT_UI_REFRESH_MS)) {
      lastUi = now;
      updateUi(false);
    }

    /* Smooth 25 Hz stream while the user moves the fader by hand. */
    if (elapsed(now, lastFaderTx, MOTOR_FADER_SEND_MS)) {
      bool pending;
      uint8_t value;
      portENTER_CRITICAL(&gStateMux);
      pending = gFaderPending;
      value = gFaderPendingPct;
      if (pending) gFaderPending = false;
      portEXIT_CRITICAL(&gStateMux);
      if (pending) {
        sendLine("FADER:%u", (unsigned)value);
        lastFaderTx = now;
      }
    }

    vTaskDelay(pdMS_TO_TICKS(2));
  }
}

/* ============================================================================
 *  SETUP / LOOP
 * ==========================================================================*/
void setup() {
  Serial.setRxBufferSize(SERIAL_RX_BUFFER);
  Serial.begin(SERIAL_BAUD);
  delay(80);

  /* Motor first: the coil driver must be in a safe state before anything
   * else can move the carriage. */
  motorInit();

  /* Encoder, power touch and ADC. */
  encoderInit();
  pinMode(PIN_TOUCH_POWER, INPUT_PULLDOWN);
  pinMode(PIN_FADER_POT, INPUT);
  analogReadResolution(12);
  analogSetPinAttenuation(PIN_FADER_POT, ADC_11db);

  uint32_t now = millis();
  gTouchPower.seed(digitalRead(PIN_TOUCH_POWER) == HIGH, now);
  gModeSwitch.seed(2, now);

  /* TFT: hardware reset, ST7789V init, landscape rotation 1 (320x240) and a
   * full GRAM clear before the static frame is drawn. */
  displayInit();

  /* Persistent screensaver settings and the uploaded clip live in NVS and
   * LittleFS.  A fresh/blank partition is formatted once, automatically. */
  if (LittleFS.begin(true)) {
    if (LittleFS.exists(SAVER_TMP_FILE)) LittleFS.remove(SAVER_TMP_FILE);
    const bool hasClip = LittleFS.exists(SAVER_FILE);
    const bool hasMarker = LittleFS.exists(SAVER_FORMAT_FILE);
    if (hasClip && !hasMarker) {
      /* Clips uploaded before the 15 -> 10 FPS switch have no marker. */
      LittleFS.remove(SAVER_FILE);
      Serial.println(F("Old screensaver clip removed; upload it again."));
    } else if (!hasClip && hasMarker) {
      LittleFS.remove(SAVER_FORMAT_FILE);
    }
  }
  loadSaverConfig();
  gLastActivityMs = millis();

  /* I2C bus and peripherals. */
  Wire.begin(PIN_I2C_SDA, PIN_I2C_SCL);
  Wire.setClock(I2C_CLOCK_HZ);
  Wire.setTimeOut(20);   /* do not let a missing sensor stall the UI task */

  if (!mcpTryInit(millis())) {
    gMcpOnline = false;
    gNextMcpInitMs = millis() + MCP_REINIT_INTERVAL_MS;
  }
  /* Adafruit's begin_I2C() calls Wire.begin() without arguments; restore the
   * explicitly configured bus speed after it. */
  Wire.setClock(I2C_CLOCK_HZ);
  Wire.setTimeOut(20);

  /* SCD41: leave periodic mode if it was already running, then start. */
  scdInitialStart();

  /* First dynamic frame, then run the two worker tasks. */
  uiInvalidate();
  updateUi(true);

  xTaskCreatePinnedToCore(motorTask, "motor", 4096, NULL, 6, NULL, 1);
  /* Extra stack covers polling inputs re-entrantly from the JPEG callback. */
  xTaskCreatePinnedToCore(ioTask, "io", 12288, NULL, 2, NULL, 0);

  sendLine("READY:1");
  sendLine("MODE:%d", gMode);
  sendLine("POWER:%d", gSleeping ? 0 : 1);
  sendIdleInfo();
}

void loop() {
  /* All work happens in motorTask() and ioTask(). */
  vTaskDelay(pdMS_TO_TICKS(1000));
}
