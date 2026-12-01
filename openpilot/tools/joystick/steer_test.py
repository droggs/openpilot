#!/usr/bin/env python3
"""local: parked steering test for the Ioniq EV LTD (MDPS characterisation within the normal panda limits).

Two halves in one file:
  * main()  - started by manager in place of the gamepad reader while JoystickDebugMode is set. It publishes
              testJoystick at 100 Hz: zero torque unless a test profile is running. joystickd turns the steer axis into
              actuators.torque, and the normal car controller and panda limits still apply (max 384, +3/-7 per frame).
  * CLI     - run over SSH on the device:  python -m openpilot.tools.joystick.steer_test run steps_pos
              It asks the feeder to run a profile, keeps a heartbeat file fresh, prints progress, and stops on Ctrl-C.

A profile only starts when the car is stopped in drive with the driver's foot on the brake (MADS pauses lateral in park
and with the parking brake on, so those can't be used), lateral engaged (MADS), no steering fault, the wheel near centre
and hands off. The brake pedal is a dead-man switch: torque drops to zero at once if it is released, or if any of that
changes, the wheel passes
MAX_ANGLE, the driver touches the wheel, the heartbeat goes stale, or the profile runs too long.
"""
import json
import os
import sys
import time

TEST_DIR = "/data/steer_test"
REQUEST = os.path.join(TEST_DIR, "request.json")
KEEPALIVE = os.path.join(TEST_DIR, "keepalive")
STATUS = os.path.join(TEST_DIR, "status.json")
RUNLOG = os.path.join(TEST_DIR, "runs.jsonl")

STEER_MAX = 384          # torque units; the car controller scales axis 1.0 to this
MAX_ANGLE = 45.          # deg, stop if the wheel turns further than this from where it started
START_MAX_ANGLE = 20.    # deg, wheel must be near centre to start
DRIVER_TORQUE_LIMIT = 100  # raw MDPS column torque units (steeringPressed is 150)
KEEPALIVE_TIMEOUT = 1.0  # s
MAX_RUN = 40.            # s, hard cap on any profile


def _steps(sign):
  segs = []
  for level in (64, 128, 192, 256, 320, 384):
    segs += [(2.5, sign * level), (1.5, 0)]
  return segs


def _ramp():
  segs = []
  for sign in (1, -1):
    segs += [(0.1, sign * STEER_MAX * i / 40) for i in range(41)]          # 0 -> 384 over 4 s
    segs += [(0.1, sign * STEER_MAX * (40 - i) / 40) for i in range(41)]   # 384 -> 0 over 4 s
    segs += [(1.0, 0)]
  return segs


PROFILES = {
  # name: (description, [(seconds, torque units), ...])
  "small": ("deadband check: +-16, 32, 48 for 2 s each", [(2, 16), (1, 0), (2, -16), (1, 0), (2, 32), (1, 0), (2, -32), (1, 0),
                                                           (2, 48), (1, 0), (2, -48), (1, 0)]),
  "steps_pos": ("steps to the left: 64..384, 2.5 s each", _steps(1)),
  "steps_neg": ("steps to the right: 64..384, 2.5 s each", _steps(-1)),
  "ramp": ("slow triangle 0 -> 384 -> 0, then the other way", _ramp()),
  "hold": ("full 384 held 6 s each way (fade or heat check)", [(6, STEER_MAX), (2, 0), (6, -STEER_MAX), (2, 0)]),
}
for _n, (_d, _segs) in PROFILES.items():
  assert sum(s for s, _ in _segs) <= MAX_RUN, _n


def target_at(segs, t):
  """Torque units requested t seconds into a profile, or None once it is over."""
  for secs, torque in segs:
    if t < secs:
      return max(-STEER_MAX, min(STEER_MAX, torque))
    t -= secs
  return None


def start_problem(cs):
  """Why a profile can't start, or None. cs: dict from carState/carControl (see feeder)."""
  if cs["v"] > 0.1: return "car is moving"
  if cs["gear"] != "drive": return "not in D (park pauses steering-only mode)"
  if not cs["brake"]: return "foot not on the brake"
  if not cs["lat_active"]: return "steering not engaged (engage lateral-only with the LFA button)"
  if cs["fault"]: return "steering fault active"
  if abs(cs["angle"]) > START_MAX_ANGLE: return f"wheel is at {cs['angle']:.0f} deg, centre it first"
  if cs["pressed"] or abs(cs["driver_torque"]) > DRIVER_TORQUE_LIMIT: return "hands on the wheel"
  return None


def abort_reason(cs, start_angle, keepalive_age, elapsed):
  if cs["v"] > 0.3: return "car moved"
  if cs["gear"] != "drive": return "left D"
  if not cs["brake"]: return "brake released"
  if not cs["lat_active"]: return "steering disengaged"
  if cs["fault"]: return "steering fault"
  if abs(cs["angle"] - start_angle) > MAX_ANGLE: return f"wheel passed {MAX_ANGLE:.0f} deg"
  if cs["pressed"] or abs(cs["driver_torque"]) > DRIVER_TORQUE_LIMIT: return "driver touched the wheel"
  if keepalive_age > KEEPALIVE_TIMEOUT: return "lost the SSH heartbeat"
  if elapsed > MAX_RUN: return "time limit"
  return None


class Runner:
  """Pure profile state machine: feed it car state, get the steer axis (-1..1) back."""
  def __init__(self):
    self.active = None   # dict(name, segs, t0, start_angle)
    self.last = dict(state="idle", reason="", name="", target=0)

  def request(self, name, now, cs, rid=None):
    if self.active: return "a test is already running"
    if name not in PROFILES: return f"unknown profile {name}"
    why = start_problem(cs)
    if why: return why
    self.active = dict(name=name, segs=PROFILES[name][1], t0=now, start_angle=cs["angle"], rid=rid)
    return None

  def stop(self, reason):
    if self.active:
      self.last = dict(state="stopped", reason=reason, name=self.active["name"], target=0, rid=self.active["rid"])
    self.active = None

  def step(self, now, cs, keepalive_age):
    if not self.active:
      return 0.
    elapsed = now - self.active["t0"]
    why = abort_reason(cs, self.active["start_angle"], keepalive_age, elapsed)
    target = target_at(self.active["segs"], elapsed)
    if why or target is None:
      self.stop(why or "finished")
      return 0.
    self.last = dict(state="running", reason="", name=self.active["name"], target=target, elapsed=round(elapsed, 1),
                     rid=self.active["rid"])
    return target / STEER_MAX


# ---------- device feeder (manager process) ----------

def _car_state(sm):
  c = sm['carState']
  return dict(v=c.vEgo, gear=str(c.gearShifter), brake=c.brakePressed, angle=c.steeringAngleDeg,
              pressed=c.steeringPressed, driver_torque=c.steeringTorque, lat_active=sm['carControl'].latActive,
              fault=c.steerFaultTemporary or c.steerFaultPermanent)


def _write_json(path, obj):
  tmp = path + ".tmp"
  with open(tmp, "w") as f:
    json.dump(obj, f)
  os.replace(tmp, path)


def main():
  from openpilot.cereal import messaging
  from openpilot.common.realtime import Ratekeeper

  os.makedirs(TEST_DIR, exist_ok=True)
  for p in (REQUEST, KEEPALIVE):
    if os.path.exists(p): os.remove(p)
  sm = messaging.SubMaster(['carState', 'carControl'])
  pm = messaging.PubMaster(['testJoystick'])
  runner = Runner()
  rk = Ratekeeper(100, print_delay_threshold=None)
  last_cs = None
  while True:
    sm.update(0)
    now = time.monotonic()
    axis = 0.
    if sm.seen['carState'] and sm.seen['carControl']:
      cs = _car_state(sm); last_cs = cs
      if os.path.exists(REQUEST):
        try:
          with open(REQUEST) as f: req = json.load(f)
        except Exception: req = {}
        os.remove(REQUEST)
        if req.get("cmd") == "stop":
          runner.stop("stopped by you")
        elif req.get("cmd") == "run":
          err = runner.request(req.get("profile", ""), now, cs, req.get("rid"))
          if err:
            runner.last = dict(state="refused", reason=err, name=req.get("profile", ""), target=0, rid=req.get("rid"))
          else:
            with open(RUNLOG, "a") as f:
              f.write(json.dumps(dict(event="start", profile=req["profile"], mono_ns=time.monotonic_ns(), wall=time.time())) + "\n")
      was = runner.active is not None
      ka = time.time() - os.path.getmtime(KEEPALIVE) if os.path.exists(KEEPALIVE) else 1e9
      axis = runner.step(now, cs, ka)
      if was and runner.active is None:
        with open(RUNLOG, "a") as f:
          f.write(json.dumps(dict(event="end", profile=runner.last["name"], reason=runner.last["reason"],
                                  mono_ns=time.monotonic_ns(), wall=time.time())) + "\n")
    msg = messaging.new_message('testJoystick')
    msg.valid = True
    msg.testJoystick.axes = [0., float(axis)]
    pm.send('testJoystick', msg)
    if rk.frame % 20 == 0:
      st = dict(runner.last, t=time.time())
      if last_cs: st.update(angle=round(last_cs["angle"], 1), lat_active=last_cs["lat_active"], why_not=start_problem(last_cs))
      _write_json(STATUS, st)
    rk.keep_time()


# ---------- CLI (run over SSH) ----------

def _status():
  try:
    with open(STATUS) as f: return json.load(f)
  except Exception: return {}


def cli(argv):
  if len(argv) < 2 or argv[1] not in ("run", "status", "list", "stop"):
    print("usage: steer_test.py list | status | stop | run <profile>"); return 1
  if argv[1] == "list":
    for n, (d, segs) in PROFILES.items(): print(f"  {n:10s} {sum(s for s, _ in segs):4.0f} s  {d}")
    return 0
  st = _status()
  if not st or time.time() - st.get("t", 0) > 2:
    print("The test feeder isn't running. Is JoystickDebugMode set and the car on?"); return 1
  if argv[1] == "status":
    print(json.dumps(st, indent=1)); return 0
  if argv[1] == "stop":
    _write_json(REQUEST, dict(cmd="stop")); print("stop sent"); return 0
  name = argv[2] if len(argv) > 2 else ""
  if name not in PROFILES:
    print(f"unknown profile '{name}'. Try: steer_test.py list"); return 1
  open(KEEPALIVE, "w").close()
  rid = f"{time.time():.3f}"
  _write_json(REQUEST, dict(cmd="run", profile=name, rid=rid))
  print(f"running '{name}' - Ctrl-C stops it. Keep your hands just clear of the wheel.")
  try:
    while True:
      os.utime(KEEPALIVE)
      time.sleep(0.2)
      st = _status()
      if st.get("rid") != rid:
        continue
      if st.get("state") == "running":
        print(f"\r  t={st.get('elapsed', 0):5.1f}s  torque={st.get('target', 0):+6.0f}  wheel={st.get('angle', 0):+6.1f} deg   ", end="", flush=True)
      elif st.get("state") in ("stopped", "refused"):
        print(f"\n{st['state']}: {st.get('reason')}"); break
  except KeyboardInterrupt:
    _write_json(REQUEST, dict(cmd="stop")); print("\nstopped")
  finally:
    if os.path.exists(KEEPALIVE): os.remove(KEEPALIVE)
  return 0


if __name__ == "__main__":
  sys.exit(cli(sys.argv))
