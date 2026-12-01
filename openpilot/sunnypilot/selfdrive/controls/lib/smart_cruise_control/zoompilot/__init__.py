"""
Copyright (c) 2026-, Zeph Leggett.

This file is part of zoompilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.

zoompilot's curve speed planners (vision and map), tuned from measurements of the brands
listed here. Every other brand runs sunnypilot's own controllers, wrapped only for the Curve
Speed profile (curve_speed_profile.py). See docs/zoompilot/scc-curve-planning.md.
"""

# brands whose stock ACC response and planning limits have been measured from their logs
TUNED_BRANDS = ('mazda',)


def make_smart_cruise_control(CP):
  from openpilot.sunnypilot.selfdrive.controls.lib.smart_cruise_control.smart_cruise_control import SmartCruiseControl
  scc = SmartCruiseControl()
  if CP.brand in TUNED_BRANDS:
    from openpilot.sunnypilot.selfdrive.controls.lib.smart_cruise_control.zoompilot.map_controller import SmartCruiseControlMap
    from openpilot.sunnypilot.selfdrive.controls.lib.smart_cruise_control.zoompilot.vision_controller import SmartCruiseControlVision
    scc.vision = SmartCruiseControlVision(CP)
    scc.map = SmartCruiseControlMap(CP)
  else:
    from openpilot.sunnypilot.selfdrive.controls.lib.smart_cruise_control.zoompilot import curve_speed_profile
    scc.vision = curve_speed_profile.SmartCruiseControlVision()
    if CP.carFingerprint == "HYUNDAI_IONIQ_EV_LTD":
      # local: only slow for bends beyond this car's steering limit (ioniq_curve_limit.py)
      from openpilot.sunnypilot.selfdrive.controls.lib.smart_cruise_control.zoompilot.ioniq_curve_limit import IoniqLimitVision
      scc.vision = IoniqLimitVision()
    scc.map = curve_speed_profile.SmartCruiseControlMap()
  return scc
