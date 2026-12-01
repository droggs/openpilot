"""local: checks for the parked steering test's start conditions, cut-outs and profiles (no device needed)."""
from openpilot.tools.joystick import steer_test as st


def ok_cs(**kw):
  cs = dict(v=0., gear="park", parking_brake=True, angle=2., pressed=False, driver_torque=0, lat_active=True, fault=False)
  cs.update(kw)
  return cs


def run_until(runner, cs_fn, t_end, dt=0.01, ka=0.1):
  out, t = [], 0.
  while t < t_end:
    out.append(runner.step(t, cs_fn(t), ka))
    t += dt
  return out


def test_profiles_fit_limits():
  for name, (_, segs) in st.PROFILES.items():
    assert sum(s for s, _ in segs) <= st.MAX_RUN
    assert all(abs(tq) <= st.STEER_MAX for _, tq in segs), name


def test_start_refusals():
  bad = [dict(v=0.5), dict(gear="drive"), dict(parking_brake=False), dict(lat_active=False), dict(fault=True),
         dict(angle=30.), dict(pressed=True), dict(driver_torque=150)]
  for b in bad:
    r = st.Runner()
    assert r.request("steps_pos", 0., ok_cs(**b)) is not None, b
    assert r.active is None
  assert st.Runner().request("nope", 0., ok_cs()) is not None


def test_runs_and_finishes():
  r = st.Runner()
  assert r.request("steps_pos", 0., ok_cs(), "x") is None
  axes = run_until(r, lambda t: ok_cs(), 30.)
  assert max(axes) == 1.0 and min(axes) == 0.
  assert abs(axes[100] - 64 / 384) < 1e-9          # first step at 1 s
  assert r.active is None and r.last["reason"] == "finished" and r.last["rid"] == "x"
  assert axes[-1] == 0.


def test_cutouts_zero_torque_immediately():
  cases = {
    "car moved": dict(v=0.5), "left park": dict(gear="drive"), "parking brake released": dict(parking_brake=False),
    "steering disengaged": dict(lat_active=False), "steering fault": dict(fault=True),
    "driver touched the wheel": dict(driver_torque=120), "wheel passed 45 deg": dict(angle=48.),
  }
  for reason, bad in cases.items():
    r = st.Runner()
    r.request("hold", 0., ok_cs())
    axes = run_until(r, lambda t, bad=bad: ok_cs(**bad) if t >= 1.0 else ok_cs(), 2.0)
    assert axes[99] == 1.0, reason                  # full torque before the problem
    assert all(a == 0. for a in axes[100:]), reason  # zero from the first bad frame on
    assert r.last["reason"] == reason


def test_heartbeat_and_time_limit():
  r = st.Runner()
  r.request("hold", 0., ok_cs())
  assert r.step(0.5, ok_cs(), 0.2) == 1.0
  assert r.step(0.6, ok_cs(), 1.5) == 0. and r.last["reason"] == "lost the SSH heartbeat"
  r = st.Runner()
  r.request("hold", 0., ok_cs())
  r.active["segs"] = [(100, 384)]
  assert r.step(st.MAX_RUN + 0.1, ok_cs(), 0.1) == 0. and r.last["reason"] == "time limit"


def test_no_torque_when_idle_or_stopped():
  r = st.Runner()
  assert r.step(0., ok_cs(), 1e9) == 0.
  r.request("hold", 0., ok_cs())
  r.stop("stopped by you")
  assert r.step(0.1, ok_cs(), 0.1) == 0. and r.last["reason"] == "stopped by you"
