"""
pipeline/state.py

Mutable state dataclasses for the DragonEyes frame pipeline.

These are pure data containers with no hardware or pi3d dependencies so they
can be imported anywhere without pulling in the full rendering stack.
"""

import time
from dataclasses import dataclass, field
from typing import Protocol

from constants import AUTO_BLINK, CRAZY_EYES, CONTROL_MODE, ControlMode, EyeSet, EYE_SET, PUPIL_SCALE


@dataclass
class InputState:
    """Buttons held as seen by the active mode, written by the gamepad thread.

    Keyed by bluetooth.constants button names. Mode-gated buttons only register
    if pressed while their mode is active, so this can differ from what is physically held.
    """
    held: set[str] = field(default_factory=set)

    def any_held(self, *buttons: str) -> bool:
        return any(b in self.held for b in buttons)


@dataclass
class AHRSState:
    """Mutable state for the AHRS (BNO055) head-tracking path."""
    neutral_quat:   tuple = (1.0, 0.0, 0.0, 0.0)  # reference orientation as (w, x, y, z) unit quaternion
    still_since:    float = 0.0   # monotonic time when stillness began (0 = not still)
    prev_time:      float = 0.0   # last frame time for dt computation


@dataclass
class FrameState:
    """Mutable per-frame counters and timers, replacing loose globals in eyes.py."""
    frames:             int         = 0
    beginning_time:     float       = field(default_factory=time.monotonic)
    time_of_last_blink: float       = 0.0
    time_to_next_blink: float       = 1.0
    control_mode:       ControlMode = CONTROL_MODE
    controller_input:   InputState  = field(default_factory=InputState)
    step_key_held:      bool        = False    # edge detection for KEYFRAME_STEP space press
    lid_edit:           bool        = False    # MANUAL: lids hold their adjusted pose until reset
    lid_edit_dirty:     bool        = False    # pose changed since the last printout
    manual_x:           float       = 0.0   # current eye angle in MANUAL mode
    manual_y:           float       = 0.0
    manual_last_time:   float       = 0.0
    current_pupil:      float       = PUPIL_SCALE
    manual_pupil:       float       = PUPIL_SCALE
    auto_blink:         bool        = AUTO_BLINK
    crazy_eyes:         bool        = CRAZY_EYES
    draw_lids:          bool        = True     # main.py seeds this from eye_sets[EYE_SET].draw_lids
    eye_set:            EyeSet      = EYE_SET
    prev_eye_set:       EyeSet      = EYE_SET
    preset_index:       int         = 0        # cycles through the active EyeSet's presets
    hypno_transition:   float       = 0.0      # 0.0 = DRAGON, 1.0 = fully in HYPNO
    expression:         str | None  = None     # active expression name; None = normal lid behaviour
    ahrs:               AHRSState   = field(default_factory=AHRSState)


# ── Lid preview channels ───────────────────────────────────────────────────────

class _HasValue(Protocol):
    @property
    def value(self) -> float: ...


@dataclass
class LidChannels:
    """Holds the four keyboard-driven ADC channels used during lid preview (macOS dev only).
    Pass None on hardware where mock.bonnet is unavailable.
    """
    left_upper:  _HasValue
    left_lower:  _HasValue
    right_upper: _HasValue
    right_lower: _HasValue
