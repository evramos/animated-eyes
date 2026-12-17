"""
pipeline/stages.py

Free pipeline-stage functions and their private helpers.

Each function advances one aspect of the frame: eye positions, active eye
set, blinks, lid tracking, lid meshes. All stable context is
bundled into _StageCtx so callers pass one object instead of many args.
"""

import math
import random
from dataclasses import dataclass

import RPi.GPIO as GPIO

from bluetooth.constants import (
    AXIS_SPEED, AXIS_SPRING, BUTTON_A, BUTTON_B, BUTTON_X, BUTTON_Y,
    DPAD_DOWN, DPAD_LEFT, DPAD_RIGHT, DPAD_UP, LEFT_SHOULDER, LEFT_TRIGGER,
    LID_ROT_LIMIT, LID_ROT_SPEED, RIGHT_SHOULDER, RIGHT_TRIGGER,
)
from constants import *
from diagnostics.debug_overlay import DebugOverlay
from eye import EyeLidMesh, SequencePlayer, Eye, Eyes
from models import LEFT, RIGHT, DisplayContext, Expression, HardwareContext, LidPose, SceneContext, SvgPoints
from pipeline.state import AHRSState, FrameState, LidChannels
from sensor import SensorReader
from sensor.base import SensorSnapshot


# ── Stable context bundle ─────────────────────────────────────────────────────

@dataclass(slots=True)
class _StageCtx:
    """All stable pipeline references bundled into one object.

    Built once in FramePipeline.__init__ and passed to every stage function.
    Only FrameState (mutable, per-frame) and now/pupil_scale (scalars) are
    passed separately.
    """
    eyes:           Eyes
    hw:             HardwareContext
    scene:          SceneContext
    svg:            SvgPoints
    seq:            SequencePlayer
    sensor:         SensorReader | None
    lid_channels:   LidChannels | None
    debug_overlay:  DebugOverlay | None
    display_ctx:    DisplayContext
    expressions:    dict[str, Expression]


# ── Quaternion math (pure Python, no external deps) ──────────────────────────

def _quat_mul(a: tuple, b: tuple) -> tuple:
    """Hamilton product of two unit quaternions (w, x, y, z)."""
    aw, ax, ay, az = a
    bw, bx, by, bz = b
    return (
        aw*bw - ax*bx - ay*by - az*bz,
        aw*bx + ax*bw + ay*bz - az*by,
        aw*by - ax*bz + ay*bw + az*bx,
        aw*bz + ax*by - ay*bx + az*bw,
    )


def _quat_inv(q: tuple) -> tuple:
    """Inverse of a unit quaternion — its conjugate."""
    w, x, y, z = q
    return (w, -x, -y, -z)


def _quat_apply(q: tuple, v: tuple) -> tuple:
    """Rotate vector v by unit quaternion q using Rodrigues' formula."""
    w, qx, qy, qz = q
    vx, vy, vz    = v
    tx = 2.0 * (qy * vz - qz * vy)
    ty = 2.0 * (qz * vx - qx * vz)
    tz = 2.0 * (qx * vy - qy * vx)
    return (
        vx + w * tx + qy * tz - qz * ty,
        vy + w * ty + qz * tx - qx * tz,
        vz + w * tz + qx * ty - qy * tx,
    )


# ── Private helpers ───────────────────────────────────────────────────────────

def _blend_lid(t, n):
    """Blend tracking position with blink weight."""
    return t + n * (1.0 - t)


_FLAT_LIDS = LidPose()   # zero rotation — lids ease back to this when no expression is active
_LID_ADJUST_BUTTONS = (DPAD_UP, DPAD_DOWN, DPAD_LEFT, DPAD_RIGHT,
                       LEFT_TRIGGER, RIGHT_TRIGGER, LEFT_SHOULDER, RIGHT_SHOULDER)


def _adc_to_angle(ch):
    return -30.0 + ch.value * 60.0


def _adjust_lid_tracking(eye: Eye, held: set[str], step: float):
    if DPAD_UP in held:
        eye.upper_tracking_pos = max(0.0, eye.upper_tracking_pos - step)
    elif DPAD_DOWN in held:
        eye.upper_tracking_pos = min(1.0, eye.upper_tracking_pos + step)
    if DPAD_LEFT in held:
        eye.lower_tracking_pos = max(0.0, eye.lower_tracking_pos - step)
    elif DPAD_RIGHT in held:
        eye.lower_tracking_pos = min(1.0, eye.lower_tracking_pos + step)


def _adjust_lid_rotation(eye: Eye, held: set[str], step: float):
    if LEFT_TRIGGER in held:
        eye.upper_rot = max(-LID_ROT_LIMIT, eye.upper_rot - step)
    elif RIGHT_TRIGGER in held:
        eye.upper_rot = min(LID_ROT_LIMIT, eye.upper_rot + step)
    if LEFT_SHOULDER in held:
        eye.lower_rot = max(-LID_ROT_LIMIT, eye.lower_rot - step)
    elif RIGHT_SHOULDER in held:
        eye.lower_rot = min(LID_ROT_LIMIT, eye.lower_rot + step)


def _lid_pose_json(eye: Eye) -> str:
    return (f'"upper": [{round(eye.upper_tracking_pos, 2)}, {round(eye.upper_rot)}], '
            f'"lower": [{round(eye.lower_tracking_pos, 2)}, {round(eye.lower_rot)}]')


def _print_lid_pose(ctx: _StageCtx):
    """Print the current lid pose as a line ready to paste into resources/expressions/."""
    left, right = _lid_pose_json(ctx.eyes.left), _lid_pose_json(ctx.eyes.right)
    if left == right:
        print(f'"NEW_EXPRESSION": {{ {left} }},', flush=True)
    else:
        print(f'"NEW_EXPRESSION": {{ "left":  {{ {left} }},\n'
              f'                    "right": {{ {right} }} }},', flush=True)


def _edit_lids(ctx: _StageCtx, state: FrameState) -> bool:
    """Apply MANUAL lid adjustments. Returns True while the edited pose should hold.

    Y adjusts the right eye and A the left; holding both adjusts both. X and B block
    adjusting, so the reset combo can't be undone by a button still held from adjusting.
    """
    con_inp = state.controller_input
    if (con_inp.any_held(BUTTON_Y, BUTTON_A) and not con_inp.any_held(BUTTON_X, BUTTON_B)
            and con_inp.any_held(*_LID_ADJUST_BUTTONS)):
        state.lid_edit = state.lid_edit_dirty = True
        weight_step = 0.5 / TARGET_FPS
        rot_step    = LID_ROT_SPEED / TARGET_FPS
        for button, eye in ((BUTTON_Y, ctx.eyes.right), (BUTTON_A, ctx.eyes.left)):
            if button in con_inp.held:
                _adjust_lid_tracking(eye, con_inp.held, weight_step)
                _adjust_lid_rotation(eye, con_inp.held, rot_step)
    elif state.lid_edit_dirty:
        _print_lid_pose(ctx)
        state.lid_edit_dirty = False
    return state.lid_edit


def _apply_axis(value: float, neg_held, pos_held, lid_mod, dt) -> float:
    if not lid_mod and neg_held:
        return max(-30.0, value - AXIS_SPEED * dt)
    elif not lid_mod and pos_held:
        return min(30.0, value + AXIS_SPEED * dt)
    elif value > 0:
        return max(0.0, value - AXIS_SPRING * dt)
    elif value < 0:
        return min(0.0, value + AXIS_SPRING * dt)
    return value


def _update_ahrs_position_binary(now: float, eyes: Eyes, snap: SensorSnapshot, ahrs: AHRSState, dt: float):
    """Drive eye position from BNO055 head orientation using a binary threshold.

    Eyes follow head rotation at full strength while velocity exceeds STILL_THRESHOLD_BINARY,
    then snap off entirely when still. Neutral recalibrates after RECAL_DELAY seconds
    of continuous stillness. Simpler than the blended variant but prone to jitter when
    the gyro oscillates around the threshold.
    """
    q_current = snap.quaternion
    velocity = snap.angular_velocity

    q_delta = _quat_mul(_quat_inv(ahrs.neutral_quat), q_current)

    if velocity < STILL_THRESHOLD_BINARY:
        if ahrs.still_since == 0.0:
            ahrs.still_since = now
        elif (now - ahrs.still_since) >= RECAL_DELAY_BINARY:
            ahrs.neutral_quat = q_current
    else:
        ahrs.still_since = 0.0

    # Always compute the rotation-based target so the blend has something to fade from.
    gx, gy, gz = _quat_apply(q_delta, (1.0, 0.0, 0.0))
    yaw_delta   = -math.degrees(math.atan2(gy, gx))
    pitch_delta = -math.degrees(math.atan2(gz, math.sqrt(gx * gx + gy * gy)))

    target_x = max(-30.0, min(30.0, yaw_delta   * SENSITIVITY_X))
    target_y = max(-30.0, min(30.0, pitch_delta * SENSITIVITY_Y))

    t = min(1.0, RETURN_SPEED * dt)
    eyes.left.current.x += (target_x - eyes.left.current.x) * t
    eyes.left.current.y += (target_y - eyes.left.current.y) * t


def _update_ahrs_position_blended(now: float, eyes: Eyes, snap: SensorSnapshot, ahrs: AHRSState, dt: float):
    """Drive eye position from BNO055 head orientation using a smooth velocity blend.

    Behaviour:
        Moving  — eyes follow head rotation scaled by follow_blend (velocity / STILL_THRESHOLD_BLENDED).
        Slowing — eyes fade proportionally toward center as velocity drops.
        Still   — eyes snap to center (0, 0) once blend falls below 15% deadband.

    Eliminates the threshold-crossing jitter of the binary approach by scaling eye
    deflection continuously with angular velocity instead of switching on/off.

    After RECAL_DELAY seconds of continuous stillness the neutral reference snaps
    to the current orientation so a new sustained head posture is absorbed silently.

    The 180° guard fires when q_delta approaches the atan2 discontinuity
    (>~162° of relative rotation), snapping neutral forward to prevent a sign flip.
    """
    q_current = snap.quaternion
    velocity  = snap.angular_velocity

    # Relative rotation: how far has the head moved from neutral?
    q_delta = _quat_mul(_quat_inv(ahrs.neutral_quat), q_current)

    # 180° guard — abs(w) < 0.15 means >~162° from neutral; atan2 sign-flip is
    # imminent. Snap neutral forward before the discontinuity is reached.
    if abs(q_delta[0]) < 0.15:
        ahrs.neutral_quat = q_current
        ahrs.still_since  = 0.0
        q_delta = (1.0, 0.0, 0.0, 0.0)

    # Smooth blend: 1.0 = fully follow head, 0.0 = fully at center.
    # Rises linearly with velocity up to STILL_THRESHOLD_BLENDED, then saturates.
    # No binary threshold crossing → no jitter from gyro noise.
    follow_blend = min(1.0, velocity / STILL_THRESHOLD_BLENDED)

    # Always compute the rotation-based target so the blend has something to fade from.
    gx, gy, gz = _quat_apply(q_delta, (1.0, 0.0, 0.0))
    yaw_delta   = -math.degrees(math.atan2(gy, gx))
    pitch_delta = math.degrees(math.atan2(gz, math.sqrt(gx * gx + gy * gy)))
    rotation_x  = 30.0 * math.tanh(yaw_delta   * SENSITIVITY_X / 30.0)
    rotation_y  = 30.0 * math.tanh(pitch_delta * SENSITIVITY_Y / 30.0)

    # Scale toward (0, 0) as the head slows — center pull is free, no spring needed.
    # Deadband: below 15% blend the quaternion noise dominates; snap to center instead.
    if follow_blend < 0.15:
        target_x = 0.0
        target_y = 0.0
    else:
        target_x = rotation_x * follow_blend
        target_y = rotation_y * follow_blend

    # Neutral recalibration: absorb sustained head posture after RECAL_DELAY of stillness.
    if velocity < STILL_THRESHOLD_BLENDED:
        if ahrs.still_since == 0.0:
            ahrs.still_since = now
        elif (now - ahrs.still_since) >= RECAL_DELAY_BLENDED:
            ahrs.neutral_quat = q_current
            ahrs.still_since  = 0.0
    else:
        ahrs.still_since = 0.0

    t = min(1.0, RETURN_SPEED * dt)
    eyes.left.current.x += (target_x - eyes.left.current.x) * t
    eyes.left.current.y += (target_y - eyes.left.current.y) * t


def _update_ahrs_position_worldframe(now: float, eyes: Eyes, snap: SensorSnapshot, ahrs: AHRSState, dt: float):
    """Drive eye position from BNO055 head orientation using a fixed world-frame reference.

    Unlike the blended variant there is no velocity blend and no automatic recalibration.
    The neutral reference is captured once on the first valid frame and held indefinitely,
    so eyes always track the absolute orientation delta from that initial pose.

    To reset the forward reference without restarting, set ahrs.neutral_quat externally
    (e.g. on a button press) back to (1.0, 0.0, 0.0, 0.0) — this function will re-capture
    on the next frame.

    The 180° guard fires at >~162° of relative rotation to prevent the atan2 sign flip.
    """
    q_current = snap.quaternion

    # Capture forward reference on first frame (identity sentinel = not yet initialised).
    if ahrs.neutral_quat == (1.0, 0.0, 0.0, 0.0):
        ahrs.neutral_quat = q_current
        return

    q_delta = _quat_mul(_quat_inv(ahrs.neutral_quat), q_current)

    # 180° guard — same discontinuity risk as blended.
    if abs(q_delta[0]) < 0.15:
        ahrs.neutral_quat = q_current
        q_delta = (1.0, 0.0, 0.0, 0.0)

    gx, gy, gz = _quat_apply(q_delta, (1.0, 0.0, 0.0))
    yaw_delta   = -math.degrees(math.atan2(gy, gx))
    pitch_delta = -math.degrees(math.atan2(gz, math.sqrt(gx * gx + gy * gy)))

    target_x = 30.0 * math.tanh(yaw_delta   * SENSITIVITY_X / 30.0)
    target_y = 30.0 * math.tanh(pitch_delta * SENSITIVITY_Y / 30.0)

    t = min(1.0, RETURN_SPEED * dt)
    eyes.left.current.x += (target_x - eyes.left.current.x) * t
    eyes.left.current.y += (target_y - eyes.left.current.y) * t


def _update_lid(now: float, eye: Eye, lids: EyeLidMesh, svg: SvgPoints, scene: SceneContext, flip: bool):
    """Blend blink weight with tracking position and regenerate lid meshes for one eye.

    Args:
        now        (float):        Current timestamp in seconds.
        eye        (Eye):          Eye instance (provides tracking_pos and blink_weight).
        lids       (EyeLidMesh):   Lid meshes for this eye (scene.lids[LEFT] or scene.lids[RIGHT]).
        svg        (SvgPoints):    Lid point lists.
        scene      (SceneContext): Provides regen thresholds.
        flip       (bool):         True for right eye (mirrors UV orientation).
    """
    n = eye.blink_weight(now)
    blend_upper_lid = _blend_lid(eye.upper_tracking_pos, n)
    blend_lower_lid = _blend_lid(eye.lower_tracking_pos, n)

    eye.lids.upper.update(lids.upper, svg.upper_lid, blend_upper_lid, scene.upper_lid_regen_threshold, flip)
    eye.lids.lower.update(lids.lower, svg.lower_lid, blend_lower_lid, scene.lower_lid_regen_threshold, flip)


# ── Pipeline stages ───────────────────────────────────────────────────────────

def update_eye_positions(ctx: _StageCtx, now: float, state: FrameState):
    """Advance left (and optionally right) eye position for this frame.

    The active CONTROL_MODE determines the source:
        MANUAL   — ADC joystick channels from the bonnet
        SCRIPTED — SequencePlayer keyframe playback
        RANDOM   — autonomous saccade state machine
        TRACKING — external sensor tracking input
    """
    match state.control_mode:
        case ControlMode.MANUAL:
            if JOYSTICK_X_IN >= 0 and JOYSTICK_Y_IN >= 0:
                ctx.eyes.left.current.x = _adc_to_angle(ctx.hw.bonnet.channel[JOYSTICK_X_IN])
                ctx.eyes.left.current.y = _adc_to_angle(ctx.hw.bonnet.channel[JOYSTICK_Y_IN])
            else:
                dt = min(now - state.manual_last_time, 0.05) if state.manual_last_time else 0.0
                state.manual_last_time = now

                _input = state.controller_input
                _lid_mod = _input.any_held(BUTTON_A, BUTTON_Y)
                _frozen  = _input.any_held(BUTTON_X, BUTTON_B)

                if not _frozen:
                    state.manual_x = _apply_axis(state.manual_x, DPAD_LEFT in _input.held, DPAD_RIGHT in _input.held, _lid_mod, dt)
                    state.manual_y = _apply_axis(state.manual_y, DPAD_DOWN in _input.held, DPAD_UP in _input.held, _lid_mod, dt)

                ctx.eyes.left.current.x = state.manual_x
                ctx.eyes.left.current.y = state.manual_y

        case ControlMode.SCRIPTED:
            if ctx.seq:
                if KEYFRAME_STEP:
                    pressed = GPIO.input(BLINK_PIN) == GPIO.LOW
                    if pressed and not state.step_key_held:
                        ctx.seq.step()
                    state.step_key_held = pressed
                ctx.seq.update(ctx.eyes.left, now)

        case ControlMode.RANDOM:
            ctx.eyes.left.update_position(now)

        case ControlMode.TRACKING:
            if TRACKING_MODE == TrackingMode.GYRO and ctx.sensor is not None:
                dt = min(now - state.ahrs.prev_time, 0.05) if state.ahrs.prev_time else 1.0 / TARGET_FPS
                state.ahrs.prev_time = now

                snap = ctx.sensor.snapshot()
                if snap.bump_detected:
                    print("[AHRS] Bump detected")
                _update_ahrs_position_binary(now, ctx.eyes, snap, state.ahrs, dt)
                # _update_ahrs_position_blended(now, ctx.eyes, snap, state.ahrs, dt)
                # _update_ahrs_position_worldframe(now, ctx.eyes, snap, state.ahrs, dt)

    if state.crazy_eyes:
        ctx.eyes.right.update_position(now)


def update_eye_set(ctx: _StageCtx, now: float, pupil_scale: float, state: FrameState):
    """Advance the active eye set (texture driver, iris regen) and apply preset changes.

    First access of .renderer builds the set lazily. Only the active set is updated —
    inactive sets do no per-frame work.
    """
    defn = ctx.scene.eye_sets[state.eye_set]
    if EYE_SET_PRESETS:
        defn.apply_preset(state.preset_index)
    defn.renderer.update(now, pupil_scale)

    state.prev_eye_set = state.eye_set


def _start_blink_both(ctx: _StageCtx, now: float) -> float:
    """Start a blink on both eyes (if not already blinking). Returns the blink duration."""
    duration = random.uniform(0.035, 0.06)
    if ctx.eyes.left.blink_state  == NO_BLINK: ctx.eyes.left.start_blink(now, duration)
    if ctx.eyes.right.blink_state == NO_BLINK: ctx.eyes.right.start_blink(now, duration)
    return duration


def update_blinks(ctx: _StageCtx, now: float, state: FrameState):
    """Advance blink state machines and fire the auto-blink timer.

    Handles three blink sources:
        - Auto-blink timer (AUTO_BLINK constant), or per-keyframe override
        - BLINK_PIN GPIO (blinks both eyes while held)
        - Per-eye wink pins (WINK_L_PIN / WINK_R_PIN)
    """
    if state.auto_blink and (now - state.time_of_last_blink) >= state.time_to_next_blink:
        state.time_of_last_blink = now
        duration = _start_blink_both(ctx, now)
        state.time_to_next_blink = duration * 3 + random.uniform(0.0, 4.0)

    # Shoulders adjust lid rotation instead of winking while Y/A is held
    con_inp = state.controller_input
    wink_ok = not con_inp.any_held(BUTTON_Y, BUTTON_A)
    ctx.eyes.left.update_blink(WINK_L_PIN,  now, wink_held=wink_ok and LEFT_SHOULDER in con_inp.held)
    ctx.eyes.right.update_blink(WINK_R_PIN, now, wink_held=wink_ok and RIGHT_SHOULDER in con_inp.held)

    if BLINK_PIN >= 0 and not KEYFRAME_STEP and GPIO.input(BLINK_PIN) == GPIO.LOW:
        _start_blink_both(ctx, now)


def update_lid_tracking(ctx: _StageCtx, state: FrameState):
    """Resolve lid tracking positions for both eyes.

    Priority (highest → lowest):
        1. state.expression      — expression preview (B + triggers), offset by gaze; influence = 1 until Feature 4
        2. eyelid_tracking=True  — dynamic tracking from eye position
        3. lid_weight authored   — interpolated scripted weights
        4. lid_channels preview  — macOS dev keyboard channels
        5. Fixed defaults        — 0.4 upper / 0.6 lower

    eyelid_tracking overrides lid_weight when both are set on a keyframe.
    A MANUAL lid edit overrides everything, including an active expression, until reset.
    """
    # MANUAL lid edit — the eyes hold the pose themselves, so skip everything that would overwrite it.
    if state.control_mode == ControlMode.MANUAL and _edit_lids(ctx, state):
        return

    expr = ctx.expressions.get(state.expression) if state.expression else None

    # Lid rotation always eases — toward the expression's tilt, or back to flat when none is active
    for side, eye in ((LEFT, ctx.eyes.left), (RIGHT, ctx.eyes.right)):
        pose = expr.pose(side) if expr else _FLAT_LIDS
        eye.ease_lid_rotation(pose.upper_rot, pose.lower_rot)

    # If EYELID_TRACKING is False (and no expression), positions stay in place in MANUAL.
    if state.control_mode == ControlMode.MANUAL and not EYELID_TRACKING and expr is None:
        return

    lid_weight  = ctx.seq.current_lid_weight if ctx.seq else None
    do_tracking = ctx.seq.eyelid_tracking    if ctx.seq else EYELID_TRACKING

    # Expression weights — each eye gets its own pose, so asymmetric presets ignore MIRROR_LIDS.
    # The pose is the resting position at center gaze; lids follow the eye from there.
    if expr is not None:
        # The right eye's position is only updated with crazy eyes; otherwise it shares the left eye's gaze
        right_gaze = ctx.eyes.right if state.crazy_eyes else ctx.eyes.left
        for side, eye, gaze in ((LEFT, ctx.eyes.left, ctx.eyes.left), (RIGHT, ctx.eyes.right, right_gaze)):
            pose   = expr.pose(side)
            offset = gaze.current.y / 60.0 * EXPRESSION_TRACKING if do_tracking else 0.0
            eye.ease_lid_weights(max(0.0, min(pose.upper_wt - offset, 1.0)),
                                 max(0.0, min(pose.lower_wt + offset, 1.0)))
        return

    right_independent = state.crazy_eyes or not MIRROR_LIDS

    if do_tracking:
        if ctx.lid_channels:
            left_upper_bias  = ctx.lid_channels.left_upper.value
            left_lower_bias  = ctx.lid_channels.left_lower.value
            right_upper_bias = ctx.lid_channels.right_upper.value if not MIRROR_LIDS else left_upper_bias
            right_lower_bias = ctx.lid_channels.right_lower.value if not MIRROR_LIDS else left_lower_bias
        else:
            left_upper_bias = right_upper_bias = 0.4
            left_lower_bias = right_lower_bias = 0.6

        ctx.eyes.left.update_tracking(left_upper_bias, left_lower_bias)
        if right_independent:
            ctx.eyes.right.update_tracking(right_upper_bias, right_lower_bias)

    elif lid_weight is not None:
        # Scripted weights — assign directly, no smoothing
        lu, ll = lid_weight["left"]
        ru, rl = lid_weight["right"]
        ctx.eyes.left.upper_tracking_pos = lu
        ctx.eyes.left.lower_tracking_pos = ll
        if right_independent:
            ctx.eyes.right.upper_tracking_pos = ru
            ctx.eyes.right.lower_tracking_pos = rl
    else:
        if ctx.lid_channels:
            ctx.eyes.left.upper_tracking_pos  = ctx.lid_channels.left_upper.value
            ctx.eyes.left.lower_tracking_pos  = ctx.lid_channels.left_lower.value
            ctx.eyes.right.upper_tracking_pos = ctx.lid_channels.left_upper.value if MIRROR_LIDS else ctx.lid_channels.right_upper.value
            ctx.eyes.right.lower_tracking_pos = ctx.lid_channels.left_lower.value if MIRROR_LIDS else ctx.lid_channels.right_lower.value

    if not right_independent:
        ctx.eyes.right.upper_tracking_pos = ctx.eyes.left.upper_tracking_pos
        ctx.eyes.right.lower_tracking_pos = ctx.eyes.left.lower_tracking_pos


def update_lids(ctx: _StageCtx, now: float):
    """Blend blink weight into lid weights and regenerate lid meshes for both eyes."""
    _update_lid(now, ctx.eyes.left,  ctx.scene.lids[LEFT],  ctx.svg, ctx.scene, False)
    _update_lid(now, ctx.eyes.right, ctx.scene.lids[RIGHT], ctx.svg, ctx.scene, True)


def draw_scene(ctx: _StageCtx, now: float, state: FrameState):
    """Rotate the active eye set and lids to current eye positions and draw the frame.

    Applies X/Y rotation from eye position, optional Z rotation when ROTATE_EYES
    is set, then draws. Lids always get Z rotation: the screen mount angle plus the
    eye's expression tilt (mirrored on the right eye, flattened as the lid blinks
    closed). DEBUG_MOVEMENT replaces the whole left eye (lids included) with the
    debug overlay.
    """
    r    = ctx.scene.eye_sets[state.eye_set].renderer
    lids = ctx.scene.lids
    z    = ROTATE_DEGREES if ROTATE_EYES else None
    base = z or 0
    right_eye_pos = ctx.eyes.right if state.crazy_eyes else ctx.eyes.left

    for side, eye, convergence in ((LEFT,  ctx.eyes.left,  CONVERGENCE),
                                   (RIGHT, right_eye_pos, -CONVERGENCE)):
        r.rotate(side, eye.current.y, eye.current.x + convergence, z)

    # Right lids are built mirrored (flip=True), so the same semantic tilt needs the opposite Z sign
    for side, eye, sign in ((LEFT, ctx.eyes.left, 1.0), (RIGHT, ctx.eyes.right, -1.0)):
        flat = 1.0 - eye.blink_weight(now)
        lids[side].rotateToZ(base + sign * eye.upper_rot * flat,
                             base + sign * eye.lower_rot * flat)

    for side in (LEFT, RIGHT):
        if side == LEFT and DEBUG_MOVEMENT:
            ctx.debug_overlay.draw(ctx.eyes.left, ctx.display_ctx)
            continue
        r.draw(side)
        if state.draw_lids:
            lids[side].draw()
