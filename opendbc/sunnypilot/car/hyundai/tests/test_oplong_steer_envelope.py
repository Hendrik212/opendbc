from types import SimpleNamespace

import pytest

from opendbc.car.hyundai.values import ADAS_DRV_LFA_STEER_DELTA, ADAS_DRV_LFA_STEER_MAX, CarControllerParams, HyundaiFlags
from opendbc.sunnypilot.car.hyundai import lateral_limits
from opendbc.sunnypilot.car.hyundai.lateral_limits import STARPILOT_STEER_MAX, apply_headroom_driver_limits
from opendbc.sunnypilot.car.hyundai.values import HyundaiFlagsSP

IONIQ_6_FLAGS = HyundaiFlags.CANFD | HyundaiFlags.CANFD_LKA_STEER_MSG | HyundaiFlags.CANFD_LKA_STEER_MSG_ALT
CP_SP = SimpleNamespace(flags=HyundaiFlagsSP.LAT_TUNE_STARPILOT)


def cp(op_long: bool, flags=IONIQ_6_FLAGS):
  return SimpleNamespace(flags=flags, openpilotLongitudinalControl=op_long, carFingerprint="HYUNDAI_IONIQ_6")


@pytest.fixture(autouse=True)
def raised_live_limits():
  # the device runs raised live limits; the op-long envelope must hold regardless
  lateral_limits.set_live_limits(600, 25, 75, 25)
  yield
  lateral_limits.set_live_limits(lateral_limits.DEFAULT_HEADROOM_CAN, lateral_limits.DEFAULT_DELTA_DOWN_LOW,
                                 lateral_limits.STARPILOT_STEER_DRIVER_ALLOWANCE, lateral_limits.DEFAULT_DELTA_UP_LOW)


@pytest.mark.parametrize("v_ego", [2., 8., 15., 30.])
def test_op_long_keeps_adas_drv_envelope(v_ego):
  P = CarControllerParams(cp(True), v_ego, CP_SP=CP_SP)
  assert P.STEER_MAX <= ADAS_DRV_LFA_STEER_MAX
  assert P.STEER_DELTA_UP <= ADAS_DRV_LFA_STEER_DELTA
  assert P.STEER_DELTA_DOWN <= ADAS_DRV_LFA_STEER_DELTA
  assert P.STEER_SCALE == STARPILOT_STEER_MAX  # gains unchanged


def test_stock_long_unchanged():
  P = CarControllerParams(cp(False), 8., CP_SP=CP_SP)
  assert P.STEER_MAX == 600 and P.STEER_DELTA_UP == 25 and P.STEER_DELTA_DOWN == 25


def test_upstream_limits_already_inside():
  P = CarControllerParams(cp(True), 8., CP_SP=None)
  assert (P.STEER_MAX, P.STEER_DELTA_UP, P.STEER_DELTA_DOWN) == (270, 2, 3)


def test_limiter_never_exceeds_envelope():
  P = CarControllerParams(cp(True), 8., CP_SP=CP_SP)
  last = 0
  for target in [1000] * 60 + [-1000] * 100 + [0] * 50:
    new = apply_headroom_driver_limits(target, last, 0., P)
    assert abs(new) <= ADAS_DRV_LFA_STEER_MAX
    assert abs(new - last) <= ADAS_DRV_LFA_STEER_DELTA
    last = new
