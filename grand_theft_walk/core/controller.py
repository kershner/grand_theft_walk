"""Shared walking behavior, controller lifecycle, missions and command execution."""

import logging
import math
import random
import sqlite3
import time
import uuid
from dataclasses import dataclass, field

from grand_theft_walk.core.controls import (
    HighJump,
    Hotkeys,
    Keys,
    MOUSE_UNITS_PER_STEP,
    NativeInput,
    Respawn,
    ViewControl,
    can_control,
)
from grand_theft_walk.core.exploration import ExploreNavigator
from grand_theft_walk.core.files import NavigationHistory, read_state, write_state
from grand_theft_walk.core.missions import MissionSystem
from grand_theft_walk.core.radio import Radio
from grand_theft_walk.core.crowds import Crowds
from grand_theft_walk.core.environment import Environment
from grand_theft_walk.core.navigation import SmoothTurn, WaterMap, angle_delta, forward_displacement
from grand_theft_walk.core.runtime import DEFAULTS, DIRECTIONS, MAX_INPUT_AMOUNT, control_request, read_controls, request_expired
from grand_theft_walk.core.terrain import RECOVERY_FORWARD_DISTANCE, RECOVERY_STEPS, NativeTerrain, TerrainNavigator, WalkingPilot


logger = logging.getLogger(__name__)
SECONDS_PER_STEP = 1.0
WALK_SPEED_MULTIPLIER = 0.75
JUMP_LANDING_GRACE = 3.0
RECOVERY_JUMP_LANDING_GRACE = 1.0
JUMP_GROUND_SETTLE = .6
JUMP_STALL_SECONDS = 4.
JUMP_STALL_DISTANCE = .35
NO_PROGRESS_SECONDS = 60
PROGRESS_DISTANCE = 4.
SWEEP_HEADINGS = 8
REVERSE_STALL_SECONDS = 1.
REVERSE_PROGRESS_DISTANCE = .1


@dataclass
class ReverseProgress:
    origin: tuple = None
    started: float = 0.
    observed_at: float = None

    def blocked(self, position, heading, now, *, commanded):
        if (not commanded or self.observed_at is None or not 0 <= now - self.observed_at <= 1
                or forward_displacement(self.origin, position, heading) >= REVERSE_PROGRESS_DISTANCE):
            self.origin, self.started = position, now
        self.observed_at = now
        return now - self.started >= REVERSE_STALL_SECONDS


@dataclass
class JumpAction:
    phase: str
    started: float = None
    origin: tuple = None
    request_id: str = None
    grounded_since: float = None
    recovery: bool = False
    normal_jump: bool = False
    airborne_origin: tuple = None
    reverse_progress: ReverseProgress = field(default_factory=ReverseProgress)


@dataclass
class RecoverySweep:
    started: float
    origin: tuple
    side: int
    phase: str = 'back'
    headings: int = 0
    checkpoint: float = 0.
    reverse_progress: ReverseProgress = field(default_factory=ReverseProgress)
    origin_heading: float = None
    turn_side: int = 0


class Walking:
    """Execute manual input and one pilot's decisions, including jump phases."""

    def __init__(self, graph=None, navigation_error=None, focused=None, bindings=None,
                 turn_multiplier=1, exploration_path=None, seconds_per_step=SECONDS_PER_STEP,
                 turn_alignment=(.65, 1.), *, manual_turn_multiplier=None,
                 jump_backup_distance=1.3, sweep_probe_seconds=.65, sweep_probe_progress=.35,
                 sweep_acceleration=320, sweep_attempt=RECOVERY_STEPS, sweep_headings=SWEEP_HEADINGS,
                 first_person_sweep_offsets=()):
        bindings = bindings if bindings is not None else {"forward": "w", "back": "s", "walk": "f2"}
        self.keys = Keys(bindings, focused=focused)
        self.walk_modifier = {"walk"} if "walk" in bindings else set()
        self.navigator = ExploreNavigator(graph, memory_path=exploration_path)
        self.navigation_error = navigation_error
        self.smooth_turn = SmoothTurn(speed=80 * turn_multiplier, acceleration=120 * turn_multiplier)
        self.sweep_turn = SmoothTurn(speed=128 * turn_multiplier,
                                     acceleration=sweep_acceleration * turn_multiplier)
        self.jump_backup_distance = jump_backup_distance
        self.sweep_probe_seconds = sweep_probe_seconds
        self.sweep_probe_progress = sweep_probe_progress
        self.sweep_attempt = sweep_attempt
        self.sweep_headings = sweep_headings
        self.first_person_sweep_offsets = first_person_sweep_offsets
        self.turn_multiplier = turn_multiplier
        self.manual_turn_multiplier = turn_multiplier if manual_turn_multiplier is None else manual_turn_multiplier
        self.seconds_per_step = seconds_per_step
        self.turn_alignment = turn_alignment
        self.terrain = self.pilot = self.navigation_history = None
        self.manual_turn = 0
        self.turn_before_walking = False
        self.manual_direction = None
        self.manual_until = 0.
        self.manual_origin = None
        self.aligning = self.commanded = False
        self.jump_supported = False
        self.jump_action = None
        self.turn_backoff = None
        self.recovery_jump_request = None
        self.jump_seen_id = self.jump_history_feedback = None
        self.recoveries = 0
        self.paused_at = None
        self.wedge_observation = None
        self.wedge_retry_at = 0.

    def steer(self, direction, state, amount=1, *, turn_before_walking=False):
        if type(amount) is not int or not 1 <= amount <= MAX_INPUT_AMOUNT or not can_control(state):
            return False
        if direction in ("left", "right"):
            self.manual_turn += (-1 if direction == "left" else 1) * amount * MOUSE_UNITS_PER_STEP * self.manual_turn_multiplier
            self.turn_before_walking = turn_before_walking
        elif direction in ("forward", "back"):
            self.manual_direction = direction
            self.manual_until = time.monotonic() + amount * self.seconds_per_step
        else:
            return False
        self.wedge_observation = None
        self.manual_origin = dict(state['position'])
        if self.turn_backoff is not None:
            self.finish_sweep()
        self.jump_action = self.recovery_jump_request = None
        if self.pilot:
            self.pilot.reset_loop_confirmation()
        return True

    def stop(self):
        self.turn_backoff = None
        self.wedge_observation = None
        self.keys.release()
        if self.pilot and self.pilot.course is not None:
            self.pilot.reset()
        if self.terrain:
            self.terrain.reset()
        self.navigator.break_connection()
        self.jump_action = self.recovery_jump_request = None
        self.manual_turn = 0
        self.manual_direction = self.manual_origin = None
        self.manual_until = 0.
        self.aligning = self.commanded = False
        self.paused_at = None
        self.smooth_turn.reset()
        self.sweep_turn.reset()

    def backing_up(self, now):
        return ((self.manual_direction == 'back' and now < self.manual_until)
                or (self.turn_backoff is not None and self.turn_backoff.phase == 'back')
                or (self.jump_action is not None and self.jump_action.phase == 'back'))

    def pause(self, now, *, reset_loop=True):
        """Pause clocks without resetting the journey or recovery cycle."""
        if self.turn_backoff is not None:
            self.pilot.course = self.pilot.observed_facing
            self.finish_sweep()
        else:
            self.keys.release()
        self.wedge_observation = None
        self.commanded = False
        self.smooth_turn.reset()
        if self.paused_at is None:
            self.paused_at = now
            self.navigator.break_connection()
            if self.pilot:
                if reset_loop:
                    self.pilot.clear_route_history('walking paused')
                else:
                    self.pilot.clear_route_history('temporary recovery', reset_loop=False)
        if self.pilot:
            self.pilot.pause(now, reset_loop=reset_loop)
            self.pilot.restore_probe = self.pilot.water_probe = None

    def resume(self, now):
        if self.paused_at is not None:
            if self.jump_action and self.jump_action.started is not None:
                self.jump_action.started += max(0., now - self.paused_at)
                self.jump_action.grounded_since = None
            self.paused_at = None

    def jump_feedback(self, request_id, result):
        feedback = (request_id, result)
        if request_id and feedback != self.jump_history_feedback:
            self.jump_history_feedback = feedback
            if self.pilot and self.pilot.history and self.pilot.history_session:
                self.pilot.history.event('jump_result', dict(request=request_id, result=result,
                    recovery=bool(self.jump_action and request_id == self.jump_action.request_id)))
        if request_id is not None and request_id != self.jump_seen_id and result == 'accepted':
            self.jump_seen_id = request_id
            if self.jump_action is None:
                self.jump_action = JumpAction('takeoff', request_id=request_id)
        if self.jump_action and request_id == self.jump_action.request_id and result in ('failed', 'rejected', 'cancelled'):
            self.jump_action.phase = 'failed'

    def finish_jump(self, state, now, *, keep_walking=False):
        """Break ground connections and count a recovery jump that cleared the obstacle."""
        position = tuple(state['position'][a] for a in ('x', 'y', 'z'))
        action = self.jump_action
        if action and action.phase in ('settling', 'grace'):
            if not action.recovery:
                self.pilot.reset_recovery_cycle()
            elif (self.pilot.episode and state.get('standing')
                  and forward_displacement(action.origin, position, self.pilot.course) >= RECOVERY_FORWARD_DISTANCE):
                self.pilot.complete_recovery(position)
        self.jump_action = self.recovery_jump_request = None
        self.navigator.break_connection()
        keep_walking = keep_walking and self.pilot.episode is not None
        self.pilot.pause(now, reset_loop=False, preserve_motion=keep_walking)
        self.pilot.clear_route_history('jump completed', reset_loop=False)
        self.pilot.last_position = position
        self.pilot.restore_probe = self.pilot.water_probe = None
        self.commanded = keep_walking
        self.smooth_turn.reset()

    def jump_motion(self, state, now):
        """Back up, approach, take off, land, and settle with bounded waits."""
        position = tuple(state['position'][a] for a in ('x', 'y', 'z'))
        airborne = state.get('in_air', False)
        if self.jump_action is None:
            if not airborne:
                return None
            self.jump_action = JumpAction('airborne', now, position)
        action = self.jump_action
        if action.phase == 'stalled' and not airborne:
            self.finish_jump(state, now)
            return None
        if action.started is None:
            action.started, action.origin = now, position
        age = now - action.started
        facing = state.get('camera_heading')
        facing = state['heading'] if facing is None else facing
        request = None
        grounded = state.get('standing', True) and not airborne and state['ped_state'] in (0, 1)
        stable_footing = (grounded and not state.get('in_water') and not state.get('climbing')
                          and abs(state.get('vertical_speed', 0.)) <= .03)
        landing_walk = (action.recovery and self.pilot.episode is not None and stable_footing
                        and self.pilot.course is not None and not self.pilot.water_turn
                        and abs(angle_delta(self.pilot.course, facing)) <= .25)
        keep_walking = landing_walk and action.phase == 'grace' and 'forward' in self.keys.held
        self.pilot.pause(now, reset_loop=False, preserve_motion=keep_walking)
        self.commanded = False
        landing_complete = False
        if action.phase == 'failed':
            self.finish_jump(state, now)
            return None
        airborne_by_speed = ('landing' not in state and action.phase in ('takeoff', 'airborne', 'settling')
                             and abs(state.get('vertical_speed', 0)) > .03)
        if airborne or airborne_by_speed:
            if (action.phase not in ('airborne', 'stalled') or action.airborne_origin is None
                    or state.get('climbing') or state.get('in_water')
                    or (action.phase == 'stalled' and self.aligning)
                    or math.dist(position, action.airborne_origin) >= JUMP_STALL_DISTANCE):
                action.started, action.airborne_origin = now, position
            elif age >= JUMP_STALL_SECONDS:
                action.phase, action.started, action.airborne_origin = 'stalled', now, position
                self.recovery_jump_request = None
                self.keys.release()
                self.smooth_turn.reset()
                self.aligning = self.pilot.progress_only
                if self.pilot.course is None:
                    self.pilot.course = self.pilot.forward_heading = facing
                return self.pilot.recover(position, facing, now, 'blocked', can_jump=False)
            if action.phase == 'stalled':
                # Let the pilot steer while the airborne flag catches up.
                return None
            action.phase = 'airborne'
        elif action.phase == 'back':
            blocked = action.reverse_progress.blocked(position, facing + math.pi, now,
                commanded=stable_footing and 'back' in self.keys.held)
            if (math.dist(position[:2], action.origin[:2]) >= self.jump_backup_distance
                    or age >= 4. or blocked):
                action.phase, action.started = 'approach', now
        elif action.phase == 'approach' and (action.normal_jump or age >= .25):
            if grounded:
                request = control_request()
                request['recovery'] = True
                if action.normal_jump:
                    request['normal'] = True
                action.request_id = request['id']
                action.phase, action.started = 'takeoff', now
            elif age >= 3.:
                self.finish_jump(state, now)
                return None
        elif action.phase == 'takeoff' and age >= 2.1:
            self.finish_jump(state, now)
            return None
        elif action.phase == 'airborne':
            action.phase, action.started = 'settling', now
        elif action.phase == 'settling':
            if not grounded:
                action.grounded_since = None
            elif action.grounded_since is None:
                action.grounded_since = now
            if action.grounded_since is not None and now - action.grounded_since >= JUMP_GROUND_SETTLE:
                action.phase, action.started = 'grace', now
            elif age >= 8:
                self.finish_jump(state, now)
                return None
        elif action.phase == 'grace':
            landing_grace = RECOVERY_JUMP_LANDING_GRACE if action.recovery else JUMP_LANDING_GRACE
            landing_complete = age >= landing_grace
            if landing_complete and not action.recovery:
                self.finish_jump(state, now)
                return None
        # Hazard checks also apply during jump setup and landing movement.
        reversing = action.phase == 'back'
        bearing = facing + math.pi if reversing else facing
        hazard = (self.pilot.water_ahead(position, bearing, now,
                  dry_footing=not state.get('in_water')) if not airborne else False)
        if hazard is True:
            self.finish_jump(state, now)
            self.pilot.avoid_water(position, bearing, now)
            self.keys.release()
            return 'turning away from water'
        if landing_complete:
            self.finish_jump(state, now, keep_walking=keep_walking)
            return None
        if request is not None:
            self.recovery_jump_request = request
        movement = self.walk_modifier | {'back' if reversing else 'forward'}
        if (action.recovery and not action.normal_jump and action.phase in ('back', 'approach', 'takeoff')
                and 'recovery_approach' in self.keys.bindings):
            movement.add('recovery_approach')
        self.keys.set(movement)
        if landing_walk and action.phase == 'grace' and 'forward' in self.keys.held:
            heading = self.pilot.course if self.pilot.progress_only else facing
            self.pilot.walking_speed.motion(position, now, heading, commanded=True,
                                           wall_following=self.pilot.wall_following)
        if action.normal_jump and action.phase == 'takeoff':
            return 'obstacle recovery: trying a normal jump'
        return {'back': 'obstacle recovery: backing up for jump',
                'approach': 'obstacle recovery: approaching jump',
                'takeoff': 'obstacle recovery: jumping', 'airborne': 'obstacle recovery: jumping',
                'settling': 'obstacle recovery: recovering from landing',
                'grace': 'obstacle recovery: recovering from landing'}[action.phase]

    def detect_wedge(self, state, now):
        position = tuple(state['position'][axis] for axis in ('x', 'y', 'z'))
        safe = (not state.get('standing', True) and not state.get('in_air')
                and not state.get('in_water') and not state.get('climbing')
                and state.get('ped_state', 0) in (0, 1)
                and abs(state.get('vertical_speed', 0)) < .03)
        previous = self.wedge_observation
        if not safe:
            self.wedge_observation = None
            return False
        if (previous is None or not 0 <= now - previous[1] <= 1
                or math.dist(position, previous[2]) > .75):
            previous = (now, now, position)
        self.wedge_observation = (previous[0], now, previous[2])
        if now - previous[0] < 4 or now < self.wedge_retry_at:
            return False
        facing = state.get('camera_heading')
        facing = state['heading'] if facing is None else facing
        self.finish_jump(state, now)
        if self.pilot.progress_only:
            self.pilot.recover(position, facing, now, 'blocked', can_jump=False)
            self.aligning = True
        else:
            self.pilot.remember_wedge(position, facing, now)
        self.recoveries = self.pilot.stalls
        self.wedge_observation = None
        # A half-turn takes several seconds with acceleration-limited steering.
        # Let the escape finish before choosing another direction.
        self.wedge_retry_at = now + 12
        return True

    def finish_sweep(self):
        self.turn_backoff = None
        self.aligning = self.commanded = False
        self.smooth_turn.reset()
        self.sweep_turn.reset()
        self.keys.release()

    def back_up_and_turn(self, state, now):
        action = self.turn_backoff
        if action is None:
            return None
        if state.get('in_air') or not state.get('standing', True) or state.get('in_water'):
            self.finish_sweep()
            return None
        position = tuple(state['position'][a] for a in ('x', 'y', 'z'))
        facing = state.get('camera_heading')
        facing = state['heading'] if facing is None else facing
        self.pilot.observed_facing = facing
        offsets = self.first_person_sweep_offsets if state.get('camera_mode') == 4 else ()
        if offsets and action.origin_heading is None:
            action.origin_heading = facing
        turn_side = (action.turn_side or action.side) if offsets else action.side
        if self.terrain.sensor is not None:
            self.terrain.sensor.pump(now)
        self.pilot.pause(now, reset_loop=False)
        self.commanded = False

        if action.phase == 'back':
            blocked = action.reverse_progress.blocked(position, facing + math.pi, now,
                                                       commanded='back' in self.keys.held)
            if (not blocked and now - action.started < 3 and math.dist(position[:2], action.origin[:2]) < 2
                    and self.pilot.water_ahead(position, facing + math.pi, now, dry_footing=True) is not True):
                movement = self.walk_modifier | {'back'}
                if offsets and 'recovery_approach' in self.keys.bindings:
                    movement.add('recovery_approach')
                self.keys.set(movement)
                return 'obstacle recovery: backing up'
            self.pilot.course = facing

        if action.phase == 'turn':
            error = angle_delta(self.pilot.course, facing)
            remaining = error * turn_side
            turn_margin = .035 if self.pilot.progress_only else .1
            if remaining > turn_margin:
                if now - action.started >= 6:
                    self.pilot.course = facing
                    self.finish_sweep()
                    return None
                turn = self.sweep_turn.step(-error * (96 if offsets else 256) * self.turn_multiplier, now)
                if turn:
                    self.keys.turn(turn)
                if (not offsets and self.pilot.progress_only and remaining < .20
                        and self.pilot.water_ahead(position, facing, now, dry_footing=True) is not True):
                    self.keys.set(self.walk_modifier | {'forward'})
                    return 'obstacle recovery: walking into the new heading'
                self.keys.release()
                return 'obstacle recovery: turning to check the next heading'
            self.sweep_turn.reset()
            if self.pilot.progress_only and not offsets:
                # Analog camera input can carry past the target. Probe the
                # heading we reached before deciding whether to turn again.
                self.pilot.course = facing
            action.phase, action.started, action.origin = 'forward', now, position
            action.checkpoint = 0.

        wet = False
        if action.phase == 'forward':
            wet = self.pilot.water_ahead(position, facing, now, dry_footing=True) is True
            clear = not wet and (self.pilot.progress_only or (
                abs(angle_delta(self.pilot.course, facing)) <= .25
                and not self.pilot.hazard_ahead(position, facing)))
            if clear:
                progress = forward_displacement(action.origin, position, self.pilot.course)
                if progress >= RECOVERY_FORWARD_DISTANCE:
                    self.pilot.course = self.pilot.forward_heading = facing
                    self.pilot.phase = 'walking'
                    self.pilot.complete_recovery(position)
                    self.finish_sweep()
                    return None
                if progress - action.checkpoint >= self.sweep_probe_progress:
                    action.checkpoint, action.started = progress, now
                if now - action.started < self.sweep_probe_seconds:
                    self.keys.set(self.walk_modifier | {'forward'})
                    if self.pilot.progress_only:
                        # Counter camera recentering toward the obstacle while
                        # probing. Never steer back against the sweep direction.
                        error = angle_delta(self.pilot.course, facing)
                        if (abs(error) if offsets else error * turn_side) > .035:
                            turn = self.sweep_turn.step(-error * (96 if offsets else 420) * self.turn_multiplier, now)
                            if turn:
                                self.keys.turn(turn)
                        else:
                            self.sweep_turn.reset()
                    return 'obstacle recovery: testing forward progress'

        if action.headings >= (len(offsets) if offsets else self.sweep_headings):
            self.pilot.course = facing
            if wet:
                self.pilot.avoid_water(position, facing, now)
            self.finish_sweep()
            return None
        self.sweep_turn.reset()
        action.phase, action.started = 'turn', now
        if offsets:
            self.pilot.course = action.origin_heading + action.side * offsets[action.headings]
            action.turn_side = 1 if angle_delta(self.pilot.course, facing) >= 0 else -1
        else:
            sweep_heading = facing if self.pilot.progress_only else self.pilot.course
            self.pilot.course = sweep_heading + action.side * math.tau / self.sweep_headings
        action.headings += 1
        self.keys.release()
        return 'obstacle recovery: turning to check the next heading'

    def tick(self, state, enabled):
        now = time.monotonic()
        if state.get('ready') and (state.get('health', 0) <= 0 or state.get('player_state', 0) != 0 or state.get('in_vehicle')):
            self.stop()
        if not can_control(state):
            self.pause(now)
            return 'waiting for active on-foot gameplay'
        if self.manual_direction and now >= self.manual_until:
            self.manual_direction = None
            self.keys.release()
        if self.manual_turn or self.manual_direction:
            self.wedge_observation = None
            self.resume(now)
            if self.pilot:
                self.pilot.pause(now)
            self.commanded = False
            turn, self.manual_turn = self.smooth_turn.nudge(self.manual_turn, now)
            if turn:
                self.keys.turn(turn)
            direction = self.manual_direction or ('forward' if enabled and not self.turn_before_walking else None)
            if not self.manual_turn:
                self.turn_before_walking = False
            if direction:
                self.keys.set(self.walk_modifier | {direction})
            else:
                self.keys.release()
            return f'stepping {direction}' if direction else 'turning'
        if (state.get('ped_state', 0) not in (0, 1) and not state.get('in_air')
                and not state.get('in_water') and self.jump_action is None):
            self.pause(now, reset_loop=False)
            return 'waiting for active on-foot gameplay'
        if self.terrain is None:
            self.keys.release()
            return 'waiting for terrain sensor; walking paused' if enabled else 'stopped'
        if self.pilot is None or self.pilot.terrain is not self.terrain:
            self.pilot = WalkingPilot(self.terrain, history=self.navigation_history,
                                      sweep_attempt=self.sweep_attempt)
        position = tuple(state['position'][a] for a in ('x', 'y', 'z'))
        facing = state.get('camera_heading')
        facing = state['heading'] if facing is None else facing
        if self.pilot.observe_state(state):
            if self.turn_backoff is not None:
                self.finish_sweep()
            self.wedge_observation = None
            self.jump_action = self.recovery_jump_request = None
            self.navigator.break_connection()
            self.commanded = False
            if self.pilot.progress_only:
                self.aligning = False
            self.smooth_turn.reset()
        if self.manual_origin is not None:
            self.pilot.relocate(position, facing, 'manual movement completed')
            self.navigator.break_connection()
            self.manual_origin = None
            if self.pilot.progress_only:
                self.aligning = False
            self.smooth_turn.reset()
        if not enabled:
            self.pause(now)
            return 'stopped'
        self.resume(now)
        progress_only = self.pilot.progress_only
        wedged = self.detect_wedge(state, now)
        in_water = state.get('in_water')
        if (in_water and getattr(self.terrain, 'can_swim', False) and not state.get('in_air')
                and self.jump_action is not None):
            self.finish_jump(state, now)
        backoff = self.back_up_and_turn(state, now)
        if backoff is not None:
            return backoff
        jumping = self.jump_motion(state, now)
        if jumping is not None:
            return jumping
        if progress_only:
            if not self.aligning:
                self.pilot.course = facing
                if self.pilot.episode is None:
                    self.pilot.forward_heading = facing
        elif self.pilot.phase == 'walking' and not self.pilot.water_turn:
            self.pilot.course = self.pilot.forward_heading = facing
        previous_stalls, previous_turns = self.pilot.stalls, self.pilot.turns
        course, moving, status = self.pilot.tick(state, now,
            can_jump=self.jump_supported,
            commanded=self.commanded)
        if self.pilot.request_jump:
            normal_jump = self.pilot.attempts == 1
            self.jump_action = JumpAction('approach' if normal_jump else 'back', now, position,
                                          recovery=True, normal_jump=normal_jump)
            return self.jump_motion(state, now)
        stalled = self.pilot.stalls > previous_stalls
        if progress_only and self.pilot.turns > previous_turns:
            self.aligning = True
            self.smooth_turn.reset()
        if (stalled and self.pilot.attempts == self.pilot.sweep_attempt and not self.pilot.water_turn
                and not in_water and not state.get('in_air') and state.get('standing', True)):
            self.recoveries = self.pilot.stalls
            self.navigator.break_connection()
            self.smooth_turn.reset()
            self.turn_backoff = RecoverySweep(now, position, random.choice((-1, 1)))
            backoff = self.back_up_and_turn(state, now)
            if backoff is not None:
                return backoff
        if not state.get('in_air'):
            self.navigator.observe(position, now)
        self.recoveries = self.pilot.stalls
        error = angle_delta(course, facing)
        resume_angle, stop_angle = self.turn_alignment
        if progress_only:
            self.aligning = self.aligning and abs(error) > resume_angle
            if not self.aligning:
                self.smooth_turn.reset()
        else:
            self.aligning = abs(error) > (resume_angle if self.aligning else stop_angle)
        if not progress_only or self.aligning:
            turn = self.smooth_turn.step((-error * 160 if abs(error) > .025 else 0.) * self.turn_multiplier, now)
            if turn:
                self.keys.turn(turn)
        moving = moving and not self.aligning
        self.commanded = moving and abs(error) <= .25
        self.keys.set(self.walk_modifier | ({'forward'} if moving else set()))
        if wedged:
            status = 'terrain recovery: escaping stationary unsupported state'
        return 'aligning with walking course' if self.aligning else status


class Controller:
    def __init__(self, mem, args, backend, graph_loader, autosave_factory=None):
        self.backend = backend
        self.capabilities = backend.CAPABILITIES
        self.mem = mem
        self.game = backend.Game(mem)
        self.state_dir = args.state_dir
        self.control_path = self.state_dir / "control"
        self.session = uuid.uuid4().hex
        self.crowds = Crowds(mem, backend, self.session)
        self.environment = Environment(mem, backend, self.session)
        self.startup_ready = False
        self.protection = backend.RuntimeChanges(mem) if self.capabilities.protection else None
        self.respawn = Respawn(self.game, self.protection, self.session) if self.capabilities.respawn else None
        self.last_loop_respawn = float('-inf')
        self.no_progress = None
        self.respawn_vote = None
        self.world = backend.RuntimeChanges(mem) if self.capabilities.unlock_map else None
        self.display = backend.RuntimeChanges(mem) if self.capabilities.hide_hud else None
        self.peaceful = backend.RuntimeChanges(mem) if self.capabilities.peaceful else None
        jump_binder = getattr(backend, "bind_jump_key", None) if self.capabilities.jump else None
        self.bindings = backend.RuntimeChanges(mem) if self.capabilities.walk_binding or jump_binder else None
        self.navigation_error = None
        try:
            graph = graph_loader(mem)
        except (OSError, ValueError) as error:
            graph, self.navigation_error = None, str(error)
        self.movement = Walking(graph, self.navigation_error, focused=mem.foreground,
                                bindings=getattr(backend, "WALK_KEYS", None),
                                turn_multiplier=getattr(backend, "TURN_MULTIPLIER", 1),
                                manual_turn_multiplier=getattr(backend, "MANUAL_TURN_MULTIPLIER", None),
                                exploration_path=self.state_dir / "exploration",
                                seconds_per_step=getattr(backend, "SECONDS_PER_STEP", SECONDS_PER_STEP),
                                turn_alignment=getattr(backend, "TURN_ALIGNMENT", (.65, 1.)),
                                **getattr(backend, "RECOVERY_TUNING", {}))
        terrain_factory = getattr(backend, "make_terrain", None)
        if terrain_factory is None:
            sensor = NativeTerrain(mem)
            swimming = mem.profile.id == 'san_andreas'
            self.movement.terrain = TerrainNavigator(sensor, can_swim=swimming,
                                                     water=None if swimming else WaterMap(sensor),
                                                     cautious_water=mem.profile.id == 'gta_iii')
        else:
            self.movement.terrain = terrain_factory(mem)
        try:
            self.movement.navigation_history = NavigationHistory(self.state_dir / 'navigation')
        except (OSError, sqlite3.Error) as error:
            logger.warning('Navigation history unavailable: %s', error)
        destinations = []
        if graph:
            try:
                destinations = backend.load_destinations(mem.exe.parent, graph, backend.read_game_text)
            except (OSError, ValueError) as error:
                logger.warning("Mission locations unavailable: %s", error)
        self.missions = MissionSystem(self.state_dir, graph, destinations,
                                      defaults=getattr(backend, "MISSION_DEFAULTS", None))
        self.pace = backend.WalkingPace(
            mem, getattr(backend, "WALK_SPEED_MULTIPLIER", WALK_SPEED_MULTIPLIER)
        ) if self.capabilities.walking_pace else None
        self.autosave = autosave_factory(mem, self.state_dir) if self.capabilities.autosave else None
        self.camera = backend.FirstPersonCamera(mem) if self.capabilities.first_person else None
        self.jump = HighJump(self.game, self.bindings, binder=jump_binder) if self.capabilities.jump else None
        self.movement.jump_supported = self.jump is not None
        self.view = ViewControl(focused=mem.foreground,
                                look_multiplier=getattr(backend, "LOOK_MULTIPLIER", 1),
                                look_step_multiplier=getattr(backend, "LOOK_STEP_MULTIPLIER", 1)) if self.capabilities.view else None
        self.input = getattr(backend, "make_input", NativeInput)(mem) if getattr(args, "background", False) else None
        self.radio = Radio(mem, self.session) if self.capabilities.radio else None
        if self.radio is not None:
            self.radio.resume(self.state_dir / 'state')
        if self.input:
            self.movement.keys = self.input.keys(self.movement.keys.bindings)
            if self.jump:
                self.jump.keys = self.input.keys(self.jump.keys.bindings)
            if self.view:
                self.view.keys = self.input.keys()
        self.hotkeys = Hotkeys(("f6", "f7", "f8", "f9", "f11", "f12"))
        self.settings = dict(DEFAULTS, walking=args.walk)
        previous = {}
        read_controls(self.control_path, previous)
        retained = DEFAULTS.keys() - {"quit"} if getattr(args, "resume_settings", False) else ("first_person",)
        for key in retained:
            if key in previous:
                self.settings[key] = previous[key]
        self.limit_settings()
        write_state(self.control_path, self.settings)
        self.saved_at = self.world_at = self.peace_at = self.camera_at = 0.0
        self.bindings_at = float("-inf")
        self.barriers = self.interiors = self.neutral_npcs = 0
        self.camera_error = self.camera_request = None
        self.last_message = self.last_steering = None
        self.report = {}
        self.report_write_blocked = False
        logger.info(
            "Controller ready. Background operation: %s.\n"
            "%sF6 walk/pause | F7 left | F8 right | F9 stop | F12 exit\n"
            "Available features: %s",
            "enabled" if self.input else "disabled",
            "F11 first-person | " if self.capabilities.first_person else "",
            ", ".join(name.replace("_", " ") for name, enabled in self.capabilities.report().items() if enabled) or "basic walking",
        )
        logger.info(
            "Navigation: camera steering (%s pedestrian nodes)",
            len(graph.nodes) if graph else 0,
        )

    def limit_settings(self):
        for name in ("protection", "peaceful", "unlock_map", "autosave", "first_person"):
            if not getattr(self.capabilities, name):
                self.settings[name] = False
        for name in ("jump", "view", "respawn"):
            if not getattr(self.capabilities, name):
                self.settings.pop(name, None)

    def stop(self):
        self.settings["walking"] = False
        self.movement.stop()
        if self.jump:
            self.jump.cancel()
            self.jump.last_request = self.settings.get("jump", {}).get("id")
        if self.view:
            self.view.cancel()
            self.view.last_request = self.settings.get("view", {}).get("id")
        self.last_steering = self.settings.get("steering", {}).get("id")

    def handle_steering(self, state):
        request = self.settings.get("steering")
        if not isinstance(request, dict) or request.get("id") == self.last_steering:
            return
        direction = request.get("direction")
        if request_expired(request):
            self.last_steering = request.get("id")
        elif direction == "stop":
            self.stop()
        elif direction == "walk":
            self.settings["walking"] = True
            self.movement.stop()
            self.last_steering = request.get("id")
        elif direction in DIRECTIONS and self.movement.steer(
            direction, state, request.get("amount", 1)
        ):
            self.last_steering = request.get("id")

    def handle_hotkeys(self, state):
        for key in self.hotkeys.pressed():
            if not state.get("foreground"):
                continue  # Function keys in another application belong to it.
            if key == "f9":
                self.stop()
            elif key == "f12":
                self.settings["quit"] = True
            elif state.get("ready") and state["foreground"] and not state["paused"]:
                if key == "f11" and self.capabilities.first_person:
                    self.settings["first_person"] = not self.settings["first_person"]
                elif key == "f6":
                    self.settings["walking"] = not self.settings["walking"]
                    self.movement.stop()
                elif key in ("f7", "f8"):
                    self.movement.steer(
                        "left" if key == "f7" else "right",
                        state,
                        25,
                    )
            write_state(self.control_path, self.settings)

    def update_game(self, state, now, saving):
        if saving:
            return
        if self.display is not None:
            self.backend.hide_hud(self.game, self.display)
        if self.capabilities.walk_binding and now - self.bindings_at > 0.75:
            self.backend.bind_walk_key(self.game, self.bindings)
            self.bindings_at = now
        rotation = getattr(self.camera, "rotation_allowed", None)
        requested_camera = (
            self.settings["first_person"],
            (rotation is None or rotation(state, now)) and not self.movement.backing_up(now),
        )
        if (
            self.camera is not None
            and (state["foreground"] or state.get("background_control"))
            and not state["paused"]
            and (self.camera_request != requested_camera or now - self.camera_at > 0.75)
        ):
            self.camera.apply(requested_camera[0], rotate_player=requested_camera[1])
            self.camera_at, self.camera_request = now, requested_camera
            if (
                self.settings["first_person"]
                and self.camera.error
                and self.camera.error != self.camera_error
            ):
                logger.warning("Camera: %s", self.camera.error)
            self.camera_error = self.camera.error
        if self.settings["peaceful"]:
            if now - self.peace_at > 0.75:
                self.neutral_npcs = self.backend.apply_peaceful_mode(self.game, self.peaceful)
                self.peace_at = now
        elif self.peaceful is not None and self.peaceful.entries:
            self.peaceful.restore()
            self.neutral_npcs = 0
        if (
            self.settings["protection"]
            and state["health"] > 0
            and state["player_state"] == 0
            and (not state.get("in_water", False) or getattr(self.backend, "PROTECT_IN_WATER", False))
        ):
            self.backend.apply_protection(self.game, self.protection, state)
        elif self.protection is not None and self.protection.entries:
            self.protection.restore()
        if self.settings["unlock_map"]:
            if now - self.world_at > 0.75:
                self.barriers = self.backend.unlock_regions(self.game, self.world)
                self.interiors = self.backend.unlock_interiors(self.game, self.world)
                self.world_at = now
        elif self.world is not None and self.world.entries:
            self.world.restore()
            self.barriers = self.interiors = 0

    def write_report(self, status):
        movement = self.movement
        self.report = self.game.snapshot()
        if self.report.get("ready"):
            self.report["location"] = self.game.location(self.report)
            if movement.navigator and self.report["interior"] == 0:
                position = self.report["position"]
                nearby = movement.navigator.graph.nearest(
                    (position["x"], position["y"], position["z"]), radius=8
                )
                if nearby:
                    self.report["location"]["road"] = (
                        "near a pedestrian crossing"
                        if any(crossing for _, crossing in nearby.links)
                        else "near a pedestrian path"
                    )
        self.report.update(
            controller="running",
            game=self.mem.profile.id,
            protocol=1,
            session=self.session,
            startup_ready=self.startup_ready,
            walking=status,
            settings=self.settings,
            barrier_entities=self.barriers,
            interior_portals=self.interiors,
            neutral_npcs=self.neutral_npcs,
            obstacle_recoveries=movement.recoveries,
            updated=time.time(),
            capabilities=self.capabilities.report(),
            autosave=self.autosave.report() if self.autosave else {"supported": False},
            respawn_vote=self.respawn_vote,
            camera=self.camera.report() if self.camera else {"supported": False},
            background=self.input.report() if self.input else {"enabled": False},
        )
        self.report['radio'] = self.radio.report() if self.radio else {"supported": False}
        self.report['capabilities']['radio'] = bool(self.radio and self.radio.enabled)
        self.report['crowd_options'] = self.crowds.options
        self.report['capabilities']['explode'] = bool(self.environment.explode)
        self.report.update({f"{category}_options": options
                            for category, options in self.environment.options.items()})
        navigation = (
            movement.navigator.report()
            if movement.navigator
            else {"error": self.navigation_error}
        )
        navigation.update(
            aligning=movement.aligning,
            loop_escapes=movement.pilot.route_changes if movement.pilot else 0,
            phase=movement.jump_action.phase if movement.jump_action else movement.pilot.phase if movement.pilot else 'stopped',
            terrain=movement.terrain.report() if movement.terrain else {'enabled': False},
            steering=movement.pilot.report() if movement.pilot else None,
        )
        if movement.pilot:
            navigation['terrain'].update(status=movement.pilot.status,
                                         route=navigation['steering']['corridor'])
        self.report["navigation"] = navigation
        self.report["missions"] = self.missions.report()
        self.publish_report()

    def publish_report(self):
        try:
            write_state(self.state_dir / "state", self.report)
        except (PermissionError, sqlite3.Error) as error:
            if not getattr(self, "report_write_blocked", False):
                logger.warning("Status file is locked; continuing gameplay and retrying the next report: %s", error)
            self.report_write_blocked = True
        else:
            if getattr(self, "report_write_blocked", False):
                logger.info("Status file unlocked; report publication resumed")
            self.report_write_blocked = False

    def tick(self, now):
        result = self._tick(now)
        if self.input:
            self.input.publish()
        return result

    def automatic_respawn(self, state, now):
        pilot = self.movement.pilot
        autonomous = (self.respawn and self.settings['walking']
                      and can_control(state)
                      and not state.get('interior') and not self.movement.manual_turn
                      and not self.movement.manual_direction)
        # Measure displacement independently of standing, alignment and recovery
        # actions. Backing up or jumping in the same small space is not escape.
        stalled = False
        position = state.get('position')
        in_water = state.get('in_water')
        if in_water and getattr(getattr(self, 'backend', None), 'SWIMMING_IDLE_RESPAWN', False) is True:
            self.no_progress = self.respawn_vote = None
            return None
        swimming = in_water and getattr(getattr(self.movement, 'terrain', None), 'can_swim', False)
        on_foot = not in_water and state.get('ped_state', 0) in (0, 1)
        recovering_jump = self.movement.jump_action is not None
        if (autonomous and position
                and (swimming or on_foot or (not in_water and recovering_jump))):
            point = tuple(position[a] for a in ('x', 'y', 'z'))
            previous = getattr(self, 'no_progress', None)
            identity = state.get('identity')
            if previous is None or previous[3] != identity or not 0 <= now - previous[1] <= 2:
                previous = (now, now, point, identity)
                self.progress_departure = None
            outside = math.dist(point[:2], previous[2][:2]) >= PROGRESS_DISTANCE
            elevation_changed = (not swimming and not state.get('in_air')
                                 and abs(point[2] - previous[2][2]) >= 3)
            if (elevation_changed
                    or (outside and not (recovering_jump or getattr(self.movement, 'turn_backoff', None)))):
                previous = (now, now, point, identity)
                self.progress_departure = None
            elif outside:
                # A brief recovery excursion can end back at the same obstacle.
                departure = getattr(self, 'progress_departure', None)
                if departure is None:
                    self.progress_departure = now
                elif now - departure >= 3:
                    previous = (departure, now, point, identity)
                    self.progress_departure = None
            else:
                self.progress_departure = None
            self.no_progress = (previous[0], now, previous[2], identity)
            stalled = not outside and now - previous[0] >= NO_PROGRESS_SECONDS
        else:
            self.no_progress = None
        loop = pilot and pilot.loop_respawn and not in_water
        if not autonomous or not (stalled or loop):
            self.respawn_vote = None
            return None
        # Keep the same proposal through briefly unsafe states such as recovery jumps.
        safe = (not state.get('in_air')
                and (swimming or (on_foot and abs(state.get('vertical_speed', 0)) < .03)))
        if (safe and (stalled or (state.get('standing') and not recovering_jump))
                and now - self.last_loop_respawn >= NO_PROGRESS_SECONDS):
            if self.respawn_vote is None:
                self.respawn_vote = {
                    'id': uuid.uuid4().hex,
                    'reason': 'Stuck!' if stalled else 'Going in circles!',
                }
            return self.respawn_vote
        return None

    def _tick(self, now):
        read_controls(self.control_path, self.settings)
        self.limit_settings()
        if self.settings["quit"]:
            return False
        state = self.game.snapshot()
        self.startup_ready = self.startup_ready or bool(can_control(state))
        self.handle_steering(state)
        self.handle_hotkeys(state)
        if self.settings["quit"]:
            return False
        respawn_request = self.settings.get("respawn")
        approved_proposal = (respawn_request or {}).get('proposal')
        eligible_vote = self.automatic_respawn(state, now) if self.respawn and not self.respawn.active else None
        if approved_proposal and approved_proposal != (eligible_vote or {}).get('id'):
            respawn_request = None
        respawn_pending = self.respawn and (self.respawn.active or self.respawn.requested(respawn_request))
        saving = self.autosave.tick(state, now, self.settings["autosave"] and not respawn_pending) if self.autosave else False
        if self.radio:
            self.radio.tick(self.settings.get('radio'), state, suspended=bool(respawn_pending))
        cheat_playable = can_control(state) and not (saving or respawn_pending)
        self.crowds.tick(self.settings.get("crowds"), cheat_playable)
        self.environment.tick(self.settings, cheat_playable, state.get("position"))
        respawning = self.respawn and self.respawn.tick(respawn_request, state, now, saving=saving)
        if respawning:
            if respawn_request and approved_proposal and self.respawn.last_request == respawn_request['id']:
                self.last_loop_respawn = now
                self.missions.event(eligible_vote['reason'] + ' Respawning at a random hospital...')
            self.respawn_vote = self.no_progress = None
            self.movement.stop()
            if self.jump:
                self.jump.cancel()
                self.jump.last_request = self.settings.get("jump", {}).get("id")
            if self.view:
                self.view.cancel()
                self.view.last_request = self.settings.get("view", {}).get("id")
            if self.pace:
                self.pace.tick(state, False)
            if now - self.saved_at > 0.75:
                self.write_report("respawning")
                self.saved_at = now
            return True
        if self.jump:
            recovery_jump = self.movement.recovery_jump_request
            request = recovery_jump if isinstance(recovery_jump, dict) else self.settings.get("jump")
            if isinstance(request, dict) and request is not recovery_jump and request_expired(request):
                request = None
            self.jump.tick(request, state, now, saving=saving,
                           auto_climb=self.settings['walking'] and (self.capabilities.ledge_drop
                               or callable(getattr(type(self.game), 'ledge_pull_up_candidate', None))))
            if self.jump.ledge_landed is True:
                self.movement.steer(random.choice(('left', 'right')), state, 20, turn_before_walking=True)
            self.movement.jump_feedback(self.jump.last_request, self.jump.result)
            if isinstance(recovery_jump, dict) and self.jump.last_request == recovery_jump["id"]:
                self.movement.recovery_jump_request = None
        if self.view:
            self.view.tick(self.settings.get("view"), state, now, saving=saving,
                           walking=self.settings['walking'])
        self.missions.tick(state, now, can_control(state), saving)
        if state.get("ready"):
            self.update_game(state, now, saving)
            status = self.movement.tick(
                state, self.settings["walking"]
            )
        else:
            self.movement.stop()
            status = state["reason"]
        if self.pace:
            self.pace.tick(
                state,
                not saving
                and can_control(state)
                and state["standing"]
                and not state["in_air"]
                and bool(self.movement.keys.held & {"forward", "back"}),
            )
        if status != getattr(self, 'pending_message', None):
            self.pending_message, self.message_since = status, now
        if status != self.last_message and (self.last_message is None or now - self.message_since >= .3):
            logger.info(status)
            self.last_message = status
        if now - self.saved_at > 0.75:
            self.write_report(status)
            self.saved_at = now
        return True

    def close(self):
        if self.movement.pilot:
            try:
                self.movement.pilot.save_history(force=True)
            except (OSError, ValueError, sqlite3.Error) as error:
                logger.warning('Could not flush navigation history: %s', error)
        if self.movement.navigator:
            self.movement.navigator.save_memory(time.monotonic(), force=True)
        if self.view:
            self.view.cancel()
        try:
            try:
                if self.jump:
                    self.jump.cancel()
            finally:
                self.movement.stop()
        finally:
            failures = []
            try:
                if self.radio:
                    self.radio.close()
            except OSError as error:
                failures.append(str(error))
            if self.input:
                try:
                    self.input.close()
                except OSError as error:
                    failures.append(str(error))
            if self.autosave:
                self.autosave.close()
            if self.mem.alive():
                try:
                    failures.extend(self.crowds.close())
                    failures.extend(self.environment.close())
                except OSError as error:
                    failures.append(str(error))
                try:
                    if self.pace:
                        self.pace.tick(self.game.snapshot(), False)
                except OSError as error:
                    failures.append(str(error))
                try:
                    if self.camera:
                        self.camera.close()
                except OSError as error:
                    failures.append(str(error))
                for changes in (
                    self.bindings,
                    self.protection,
                    self.world,
                    self.peaceful,
                    self.display,
                ):
                    if changes is not None:
                        failures.extend(changes.restore())
            self.report.update(
                controller="stopped",
                updated=time.time(),
                restore_errors=failures,
                autosave=self.autosave.report() if self.autosave else {"supported": False},
            )
            self.publish_report()
            logger.info(
                "Controller stopped; held keys released and temporary settings restored."
            )
