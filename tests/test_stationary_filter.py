"""Movement gate for camera AI boxes.

Static scenery the camera misclassifies (a sprinkler read as an animal,
a neighbour's house read as a vehicle) must never become a Protect
event, while anything that genuinely moves must. The gate is now
sustained-evidence based: evidence must stay at/above
threshold across reports spanning the confirm window (~200 ms at the
100 ms post rate), the track-match radius scales with dt (fast-close
subjects no longer reset their track every post), and same-axis
signed box growth counts as evidence for approaching subjects.
"""

import argparse
import logging

import pytest

from unifi.cams import rtsp
from unifi.cams.rtsp import RTSPCam

REPORT_SEC = 0.1  # fan-out fast-post cadence


@pytest.fixture
def cam(monkeypatch):
    c = RTSPCam.__new__(RTSPCam)
    c.args = argparse.Namespace(
        ai_min_movement=10,
        ai_movement_box_ratio=0.25,
        ai_movement_confirm_ms=200,
    )
    c.logger = logging.getLogger("test")
    c._ai_tracks = []
    c._ai_track_seq = 0
    clock = {"t": 1000.0}
    monkeypatch.setattr(rtsp.time, "time", lambda: clock["t"])
    c._clock = clock
    return c


def feed(cam, coords, kind="animal", dt=REPORT_SEC):
    """Run one box per report through the gate; return the pass flags."""
    passed = []
    for coord in coords:
        cam._clock["t"] += dt
        out = cam._filter_stationary([{"type": kind, "coord": list(coord)}])
        passed.append(bool(out))
    return passed


def walk_coords(n, speed_u_s, w, h, dt=REPORT_SEC, cx0=300, cy=500):
    return [(cx0 + speed_u_s * dt * i - w / 2, cy - h / 2, w, h) for i in range(n)]


# Shapes taken from the production log for the backyard sprinkler.
STEADY = (805, 923, 34, 74)
WIDE = (804, 923, 75, 74)
TALL = (795, 895, 47, 102)


def test_sprinkler_with_one_outlier_never_passes(cam):
    assert not any(feed(cam, [STEADY] * 10 + [WIDE] + [STEADY] * 10))


def test_sprinkler_with_scattered_outliers_never_passes(cam):
    pattern = ([STEADY] * 5 + [WIDE] + [STEADY] * 5 + [TALL]) * 20
    assert not any(feed(cam, pattern))


def test_sprinkler_two_post_outlier_never_passes(cam):
    # A 2-post outlier spans only 100 ms < the 200 ms confirm window.
    assert not any(feed(cam, [STEADY] * 10 + [WIDE] * 2 + [STEADY] * 10))


def test_walking_person_passes_quickly(cam):
    # ~1 m/s across the yard is ~37.5 units/s on this camera.
    passed = feed(cam, walk_coords(10, 37.5, 40, 120), kind="person")
    assert any(passed[:8]), passed
    assert all(passed[passed.index(True) :])


def test_fast_close_person_passes(cam):
    # 200 u/s at 100 ms posts: 20 u/post, well inside the dt-scaled radius.
    passed = feed(cam, walk_coords(12, 200, 250, 600), kind="person")
    assert any(passed[:10]), passed


def test_fast_burst_person_passes(cam):
    # 800 u/s: 80 u/post — inside the dt-scaled radius (120 u at 100 ms),
    # outside the old fixed 60 u radius.
    passed = feed(cam, walk_coords(10, 800, 80, 200), kind="person")
    assert any(passed[:8]), passed


def test_single_big_jump_then_walk_still_passes(cam):
    coords = walk_coords(4, 0, 40, 120)  # standing still
    x, y, w, h = coords[-1]
    jump = [(x + 150 + 3.75 * i, y, w, h) for i in range(12)]
    passed = feed(cam, coords + jump, kind="person")
    assert any(passed[len(coords) :]), passed


def test_approaching_person_passes_via_growth(cam):
    coords = []
    for i in range(30):
        t = i * REPORT_SEC
        w, h = 40 + 32 * t, 120 + 96 * t
        coords.append((500 + 8 * t - w / 2, 500 - h / 2, w, h))
    passed = feed(cam, coords, kind="person")
    assert any(passed[:20]), passed


def test_static_size_jitter_never_passes_seeded_shapes(cam):
    for w, h in [(300, 100), (40, 120)]:
        cam._ai_tracks = []
        cam._ai_track_seq = 0
        coords = []
        for i in range(30):
            s = 1.2 if i % 2 == 0 else 0.8
            coords.append((500 - w * s / 2, 500 - h * s / 2, w * s, h * s))
        assert not any(feed(cam, coords, kind="vehicle")), (w, h)


def test_person_who_stops_keeps_passing(cam):
    walk = walk_coords(10, 120, 80, 200)
    stand = [walk[-1]] * 20
    passed = feed(cam, walk + stand, kind="person")
    assert any(passed[:10]), passed
    assert all(passed[-20:])


def test_confirm_zero_passes_on_first_qualifying_post(cam):
    cam.args.ai_movement_confirm_ms = 0
    passed = feed(cam, walk_coords(6, 37.5, 40, 120), kind="person")
    assert passed.index(True) == 3, passed


def test_confirmation_logged_once(cam, caplog):
    with caplog.at_level(logging.DEBUG, logger="test"):
        passed = feed(cam, walk_coords(10, 37.5, 40, 120), kind="person")
    assert any(passed)
    lines = [r for r in caplog.records if "confirmed" in r.getMessage()]
    assert len(lines) == 1
    assert "person" in lines[0].getMessage()


def test_disabled_gate_passes_everything(cam):
    cam.args.ai_min_movement = 0
    assert all(feed(cam, [STEADY] * 5))
