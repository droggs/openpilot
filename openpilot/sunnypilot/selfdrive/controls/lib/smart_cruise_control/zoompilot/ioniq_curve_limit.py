"""
local: Ioniq EV LTD slow-for-curves that only steps in for bends beyond the car's steering limit.

The MDPS caps openpilot's lane-keeping torque (measured: ~10.5 output units at 384, fault above ~400), which holds the
car to about 2.4-2.6 m/s^2 of cornering. sunnypilot's vision controller slows for any bend predicted over 1.3 m/s^2
and aims at 2.0, which on this car meant ~20 slowdowns in 33 minutes for bends it could take easily.

This version keeps the upstream controller and its maths, and moves its thresholds to the steering ceiling:
  * steps in only when the model predicts more than CEILING (x the Curve Speed profile scale) at the planned speed
  * aims for that ceiling instead of 2.0 m/s^2
  * lets go completely once the bend is back under the ceiling (no slow "leaving" phase), unless the next bend is over it
  * stands aside while the driver is steering, and for DRIVER_STEER_HOLD after: with the driver's force on the wheel the
    steering limit doesn't apply
Curve Speed profile scales the ceiling as usual: Gentle 0.85, Normal 1.0, Sporty 1.1.
"""
import numpy as np

from openpilot.common.realtime import DT_MDL
from openpilot.sunnypilot.selfdrive.controls.lib.smart_cruise_control import MIN_V
from openpilot.sunnypilot.selfdrive.controls.lib.smart_cruise_control.vision_controller import (
  VisionState, ACTIVE_STATES, ENABLED_STATES, _A_LAT_REG_MAX, _TURNING_ACC_BP, _TURNING_ACC_V)
from openpilot.sunnypilot.selfdrive.controls.lib.smart_cruise_control.zoompilot import curve_speed_profile

CEILING = 2.3            # m/s^2 at the Normal profile: just under the measured 2.4-2.6 steering limit
ABORT_MARGIN = 0.2       # stop preparing if the predicted bend drops this far under the ceiling
TURNING_MARGIN = 0.3     # count as turning once actual cornering is within this of the ceiling
LEAVING_MARGIN = 0.5     # let go once actual cornering is this far under
ENTER_DECEL = (-0.3, -1.0)  # m/s^2 while preparing, from just over the ceiling to 1 m/s^2 over
DRIVER_STEER_HOLD = 1.0  # s after the driver lets go of the wheel before it can slow again


class IoniqLimitVision(curve_speed_profile.SmartCruiseControlVision):
  driver_steer_t = -1e9
  now = 0.

  def update(self, sm, long_enabled, long_override, v_ego, a_ego, v_cruise_setpoint) -> None:
    # the planner runs at the model rate; DT_MDL per call
    self.now += DT_MDL
    if sm['carState'].steeringPressed:
      self.driver_steer_t = self.now
    driver_steering = self.now - self.driver_steer_t <= DRIVER_STEER_HOLD
    super().update(sm, long_enabled, long_override or driver_steering, v_ego, a_ego, v_cruise_setpoint)

  @property
  def ceiling(self) -> float:
    return CEILING * self.lat_scale

  def _update_calculations(self, sm) -> None:
    super()._update_calculations(sm)
    # upstream aims at 2.0 x profile scale; move the aim to the ceiling (v scales with sqrt of lat accel)
    if self.long_enabled:
      self.v_target *= (CEILING / _A_LAT_REG_MAX) ** 0.5

  def _update_state_machine(self) -> tuple[bool, bool]:
    c = self.ceiling
    if self.state != VisionState.disabled:
      if not self.long_enabled or not self.enabled:
        self.state = VisionState.disabled
      elif self.long_override:
        self.state = VisionState.overriding
      elif self.state == VisionState.enabled:
        if self.v_ego > MIN_V and self.max_pred_lat_acc >= c:
          self.state = VisionState.entering
      elif self.state == VisionState.overriding:
        if not self.long_override:
          self.state = VisionState.enabled
      elif self.state == VisionState.entering:
        if self.current_lat_acc >= c - TURNING_MARGIN:
          self.state = VisionState.turning
        elif self.max_pred_lat_acc < c - ABORT_MARGIN:
          self.state = VisionState.enabled
      elif self.state in (VisionState.turning, VisionState.leaving):
        # back under the ceiling: let go at once, or keep preparing if the next bend is over it
        if self.current_lat_acc <= c - LEAVING_MARGIN:
          self.state = VisionState.entering if self.max_pred_lat_acc >= c else VisionState.enabled
    elif self.long_enabled and self.enabled:
      self.state = VisionState.overriding if self.long_override else VisionState.enabled
    return self.state in ENABLED_STATES, self.state in ACTIVE_STATES

  def _update_solution(self) -> float:
    c = self.ceiling
    if self.state == VisionState.entering:
      return float(np.interp(self.max_pred_lat_acc, [c, c + 1.0], ENTER_DECEL))
    if self.state == VisionState.turning:
      # same shape as upstream (speed up below, hold at, slow above) but centred on the ceiling
      bp = [b - 2.3 + c for b in _TURNING_ACC_BP]
      return float(np.interp(self.current_lat_acc, bp, _TURNING_ACC_V))
    return self.a_ego
