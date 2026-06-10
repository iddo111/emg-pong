/*
 * ad8232_2ch.ino  --  TWO AD8232 bio-amps -> Arduino Uno -> 2-channel serial EMG
 *
 * For head-to-head 2-player EMG-Pong: each player wears their own AD8232 + set
 * of electrodes. This sketch reads BOTH analog channels and prints them as one
 * comma-separated line per sample, "v0,v1", at 115200 baud, ~285 Hz.
 *
 * Player 1 = channel 0 = v0 = A0  (drives the LEFT  paddle in the GUI)
 * Player 2 = channel 1 = v1 = A1  (drives the RIGHT paddle in the GUI)
 *
 * emg_gui.py auto-detects the format: a line WITH a comma is parsed as the
 * 2-channel "v0,v1" stream; a line with a single value is treated as the old
 * 1-channel sketch (ad8232_emg.ino). So this sketch and the 1-channel one are
 * interchangeable on the same GUI.
 *
 * ------------------------------------------------------------------ WIRING ---
 *   Player-1 AD8232 board   ->   Arduino Uno
 *   ---------------------        ------------
 *   OUTPUT                  ->   A0          (P1 analog bio-signal, 0..1023)
 *   3.3V                    ->   3.3V        (shared 3.3V rail)
 *   GND                     ->   GND         (shared ground)
 *   SDN                     ->   (leave open, or tie to 3.3V to keep enabled)
 *
 *   Player-2 AD8232 board   ->   Arduino Uno
 *   ---------------------        ------------
 *   OUTPUT                  ->   A1          (P2 analog bio-signal, 0..1023)
 *   3.3V                    ->   3.3V        (shared 3.3V rail)
 *   GND                     ->   GND         (shared ground)
 *   SDN                     ->   (leave open, or tie to 3.3V to keep enabled)
 *
 *   * Each player needs their OWN AD8232 board + their OWN 3 electrodes.
 *   * Both AD8232 boards share the Arduino's single 3.3V pin and GND.
 *   * DO NOT use 5V -- the AD8232 is a 3.3V part.
 *   * Leads-off (LO+/LO-) is not wired here to keep both channels on the analog
 *     pins; the Python envelope auto-calibrates each channel's resting baseline.
 *     (If you want leads-off too, the 1-channel ad8232_emg.ino shows the wiring.)
 *
 * --------------------------------------------------------- ELECTRODE PLACEMENT
 *   For each player, on a muscle (e.g. forearm flexor):
 *     RA (+, red)    -> on the muscle belly
 *     LA (-, yellow) -> ~2-3 cm along the same muscle, in line with the fibers
 *     RL (ref, green)-> a bony, electrically-quiet spot (wrist bone / elbow)
 *   Use fresh gel electrodes, press firmly, keep cables still.
 * -----------------------------------------------------------------------------
 */

const int PIN_EMG_0 = A0;   // Player 1 AD8232 OUTPUT
const int PIN_EMG_1 = A1;   // Player 2 AD8232 OUTPUT

const long SERIAL_BAUD = 115200;

// Target sample period. ~285 Hz (3.5 ms) -- two analogRead()s per loop sit well
// inside the 250-300 Hz window the task asks for and is plenty for surface EMG
// (most power < 150 Hz). Lower SAMPLE_INTERVAL_US -> faster sampling.
const unsigned long SAMPLE_INTERVAL_US = 3500UL;   // 3.5 ms -> ~285 samples/sec

unsigned long lastSampleUs = 0;

void setup() {
  Serial.begin(SERIAL_BAUD);
  // A0/A1 are analog inputs by default; no pinMode needed.
}

void loop() {
  unsigned long now = micros();
  // Fixed-rate, non-blocking sampling (micros() wraps cleanly with unsigned math).
  if ((unsigned long)(now - lastSampleUs) < SAMPLE_INTERVAL_US) {
    return;
  }
  lastSampleUs = now;

  int v0 = analogRead(PIN_EMG_0);   // Player 1, 0..1023
  int v1 = analogRead(PIN_EMG_1);   // Player 2, 0..1023

  // One line per sample: "v0,v1"
  Serial.print(v0);
  Serial.print(',');
  Serial.println(v1);
}
