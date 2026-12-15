"""Host regression for the nini BL RGB state machine (NINI_BL_RGB_STATES branch).

Run: python3 -m unittest discover -s tools -p 'test_led_nini_rgb.py'.
Requires Python and a host C compiler only. CC selects the compiler;
BOARDS_SOURCE optionally selects a different boards.c for before/after checks.
The tested function bodies are extracted unchanged from production C; the nini
branch is compiled as-is (unlike test_led_pwm.py, which strips it).

Proves the per-channel mapping the board wiring relies on:
	led_tick()  ->  LED_PRIMARY   = blue,  LED_SECONDARY = green,  LED_THIRDARY = red
with LED_STATE_ON == 1 (common-cathode: written duty = 255 - raw).
"""

import os
from pathlib import Path
import re
import shlex
import subprocess
import tempfile
import unittest


BOARDS = Path(__file__).resolve().parents[1] / "src/boards/boards.c"


def function(source, name, occurrence=0):
    """Extract a definition (first match by default), ignoring braces inside
    comments and literals."""
    masked = re.sub(
        r'/\*.*?\*/|//[^\n]*|"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'',
        lambda match: " " * len(match[0]), source, flags=re.S,
    )
    pattern = r"\b(?:static\s+)?(?:const\s+)?(?:unsigned\s+|volatile\s+)*[A-Za-z_]\w*[\w\s\*]*?" \
              + re.escape(name) + r"\s*\([^;{}]*\)\s*\{"
    matches = list(re.finditer(pattern, masked))
    if not matches:
        raise ValueError(f"Missing production function: {name}")
    match = matches[occurrence]
    depth = 1
    for end in range(match.end(), len(masked)):
        depth += (masked[end] == "{") - (masked[end] == "}")
        if depth == 0:
            return source[match.start():end + 1]
    raise ValueError(f"Unclosed production function: {name}")


def statics(source):
    """The nini state defines + static state variables, verbatim."""
    block = re.search(
        r"#define BL_LED_RED_IDLE.*?static uint32_t writing_finished_at;[^\n]*",
        source, flags=re.S,
    )
    if block is None:
        raise ValueError("Missing nini BL_LED_* defines/statics")
    systick = re.search(r"static\s+(?:volatile\s+)?uint32_t\s+_systick_count\s*=\s*0;", source)
    if systick is None:
        raise ValueError("Missing _systick_count")
    return block.group(0) + "\n" + systick.group(0)


def production(source):
    return "\n".join([
        statics(source),
        function(source, "bl_breath"),
        function(source, "led_usb_comms_activity"),
        function(source, "board_uf2_write_finished"),
        function(source, "board_uf2_write_finished_at"),
        function(source, "led_pwm_duty_cycle"),
        function(source, "led_state"),
        function(source, "led_tick"),
    ])


HAL = r"""
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>

#define LEDS_NUMBER 3
#define LED_PRIMARY 0
#define LED_SECONDARY 1
#define LED_THIRDARY 2
#define LED_SECONDARY_PIN 30
#define LED_THIRDARY_PIN 29
#define LED_STATE_ON 1
#define NINI_BL_RGB_STATES 1
#define PWM0_CH_NUM 4
#define NRF_PWM0 ((void *)1)
#define NRF_PWM_EVENT_SEQEND0 1
#define NRF_PWM_TASK_SEQSTART0 2

static uint16_t led_duty_cycles[PWM0_CH_NUM];

static void nrf_pwm_event_clear(void *pwm, unsigned event) { (void)pwm; (void)event; }
static void nrf_pwm_task_trigger(void *pwm, unsigned task) { (void)pwm; (void)task; }

enum {
  STATE_BOOTLOADER_STARTED = 0,
  STATE_USB_MOUNTED,
  STATE_USB_UNMOUNTED,
  STATE_FACTORY_RESET_STARTED,
  STATE_FACTORY_RESET_FINISHED,
  STATE_WRITING_STARTED,
  STATE_WRITING_FINISHED,
  STATE_BLE_CONNECTED,
  STATE_BLE_DISCONNECTED
};
"""

CHECKS = r"""
/* Common-cathode board: led_tick writes 255 - raw_duty per channel. */
static uint16_t inv(uint16_t v) { return (uint16_t)(255 - v); }

static void check_channels(uint16_t blue, uint16_t green, uint16_t red) {
  assert(led_duty_cycles[LED_PRIMARY] == blue);
  assert(led_duty_cycles[LED_SECONDARY] == green);
  assert(led_duty_cycles[LED_THIRDARY] == red);
}

int main(void) {
  /* RED_IDLE: red breathes (3 s, peak 25%), green/blue dark. */
  led_state(STATE_BOOTLOADER_STARTED);
  assert(bl_led_mode == BL_LED_RED_IDLE);
  for (uint32_t t = 0; t <= 3000; t++) {
    _systick_count = t;
    led_tick();
    check_channels(inv(0), inv(0), inv(bl_breath(3000, 64)));
  }

  /* Mounted without any MSC data stays red. */
  led_state(STATE_USB_MOUNTED);
  assert(bl_led_mode == BL_LED_RED_IDLE);

  /* First MSC read/write activity -> GREEN_COMMS: green breathes (3 s, peak 50%). */
  led_usb_comms_activity();
  assert(bl_led_mode == BL_LED_GREEN_COMMS);
  for (uint32_t t = 0; t <= 3000; t++) {
    _systick_count = t;
    led_tick();
    check_channels(inv(0), inv(bl_breath(3000, 128)), inv(0));
  }
  /* Peak comparison at the triangle apex (t = half period). */
  _systick_count = 1500;
  assert(bl_breath(3000, 128) == 128 && bl_breath(3000, 64) == 64);
  assert(bl_breath(3000, 128) > bl_breath(3000, 64));

  /* WRITING: blue hard-blinks at 10 Hz (100% duty), red/green dark. */
  led_state(STATE_WRITING_STARTED);
  assert(bl_led_mode == BL_LED_BLUE_WRITING);
  for (uint32_t t = 0; t <= 400; t++) {
    _systick_count = t;
    led_tick();
    uint16_t raw_blue = ((t / 50) % 2) ? 0xff : 0;
    check_channels(inv(raw_blue), inv(0), inv(0));
    if (t == 0) assert(led_duty_cycles[LED_PRIMARY] == 255);
    if (t == 50) assert(led_duty_cycles[LED_PRIMARY] == 0);
  }

  /* DONE: full-color flash 1.2 s from writing_finished_at (150 ms on/off x4),
   * all three channels driven together - green included. */
  _systick_count = 12345;
  led_state(STATE_WRITING_FINISHED);
  assert(bl_led_mode == BL_LED_GREEN_DONE);
  assert(board_uf2_write_finished());
  assert(board_uf2_write_finished_at() == 12345);
  for (uint32_t dt = 0; dt <= 1600; dt++) {
    _systick_count = 12345 + dt;
    led_tick();
    uint16_t raw = (dt < 1200 && (dt / 150) % 2 == 0) ? 128 : 0;
    check_channels(inv(raw), inv(raw), inv(raw));
    if (dt == 0) assert(led_duty_cycles[LED_SECONDARY] == 127); /* 50% on, green lit */
    if (dt == 150) assert(led_duty_cycles[LED_SECONDARY] == 255); /* off phase */
    if (dt >= 1200) assert(led_duty_cycles[LED_SECONDARY] == 255); /* window over */
  }

  /* Unmount clears the comms latch: next plug starts red, then comms turns green again. */
  led_state(STATE_USB_UNMOUNTED);
  assert(bl_led_mode == BL_LED_RED_IDLE && !usb_comms_seen);
  led_usb_comms_activity();
  assert(bl_led_mode == BL_LED_GREEN_COMMS && usb_comms_seen);

  return 0;
}
"""


class LedNiniRgbTests(unittest.TestCase):
    def test_nini_led_states_drive_expected_channels(self):
        source = Path(os.environ.get("BOARDS_SOURCE", str(BOARDS))).read_text()
        harness = HAL + "\n" + production(source) + "\n" + CHECKS
        compiler = shlex.split(os.environ.get("CC", "cc"))
        with tempfile.TemporaryDirectory(prefix="led-nini-rgb-") as directory:
            root = Path(directory)
            c_file = root / "led_nini_rgb.c"
            binary = root / "led_nini_rgb"
            c_file.write_text(harness)
            result = subprocess.run(
                compiler + ["-std=c99", "-Wall", "-Wextra", "-Werror", str(c_file), "-o", str(binary)],
                capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            result = subprocess.run([str(binary)], capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
