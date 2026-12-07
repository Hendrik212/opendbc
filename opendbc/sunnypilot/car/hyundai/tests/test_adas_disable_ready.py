"""Ioniq 6 ADAS DRV switch-off when openpilot (re)starts while the car is already Ready.

Routes 2c9-2cb: the ECU took the extended session, ignored 0x28 and kept sending 0x1A0, disable_ecu still returned True,
so the soft-reset fallback never ran and the panda raised relayMalfunction. Now a still-transmitting ECU counts as a
failure, and the reset only runs in P.
"""
from types import SimpleNamespace

import pytest

from opendbc.car import disable_ecu as de
from opendbc.car.hyundai import interface as hi
from opendbc.car.hyundai.values import CAR, HyundaiFlags

ECAN = 1
IONIQ6_FLAGS = HyundaiFlags.CANFD | HyundaiFlags.CANFD_LKA_STEER_MSG | HyundaiFlags.CANFD_LKA_STEER_MSG_ALT


def frame(addr, dat, src=ECAN):
  return SimpleNamespace(address=addr, dat=bytes(dat), src=src)


def gear_frame(gear):
  d = bytearray(32)
  d[24] = gear
  return frame(0x35, d)


def make_cp():
  CP = SimpleNamespace(openpilotLongitudinalControl=True, flags=IONIQ6_FLAGS, carFingerprint=CAR.HYUNDAI_IONIQ_6,
                       safetyConfigs=[None])  # one panda: ECAN = bus 1
  CP_SP = SimpleNamespace(flags=0)
  return CP, CP_SP


@pytest.fixture
def env(monkeypatch):
  calls = {"disable": [], "reset": 0}
  state = {"silent_after_reset": True, "silent_at_first": False, "gear": 0, "gear_seen": True}

  def fake_disable(can_recv, can_send, **kw):
    calls["disable"].append(kw)
    silent = state["silent_at_first"] if calls["reset"] == 0 else state["silent_after_reset"]
    assert kw.get("require_silence") is True  # the Ioniq 6 path must ask for a real silence check
    return silent

  class FakeQuery:
    def __init__(self, can_send, can_recv, bus, addrs, req, resp):
      assert req == [b"\x11\x03"]
      calls["reset"] += 1

    def get_data(self, timeout):
      return {}

  monkeypatch.setattr(hi, "disable_ecu", fake_disable)
  monkeypatch.setattr(hi, "IsoTpParallelQuery", FakeQuery)
  monkeypatch.setattr(hi.time, "sleep", lambda s: None)

  def can_recv():
    return [[gear_frame(state["gear"])]] if state["gear_seen"] else [[frame(0x1A0, b"\0" * 8)]]

  return calls, state, can_recv


def init(can_recv):
  CP, CP_SP = make_cp()
  CP.flags = CP.flags & ~HyundaiFlags.CANFD_ENABLE_BLINKERS
  hi.CarInterface.init(CP, CP_SP, can_recv, lambda msgs: None)


def test_silent_at_once_no_reset(env):
  calls, state, can_recv = env
  state["silent_at_first"] = True
  init(can_recv)
  assert calls["reset"] == 0 and len(calls["disable"]) == 1


def test_still_sending_in_park_resets_and_retries(env):
  calls, state, can_recv = env
  state["gear"] = 0  # P
  init(can_recv)
  assert calls["reset"] == 1 and len(calls["disable"]) == 2


@pytest.mark.parametrize("gear", [5, 6, 7])  # D, N, R
def test_still_sending_not_in_park_no_reset(env, gear):
  calls, state, can_recv = env
  state["gear"] = gear
  init(can_recv)
  assert calls["reset"] == 0 and len(calls["disable"]) == 1


def test_gear_unknown_no_reset(env, monkeypatch):
  calls, state, can_recv = env
  state["gear_seen"] = False
  real = hi._ioniq6_in_park
  monkeypatch.setattr(hi, "_ioniq6_in_park", lambda can_recv, bus, timeout=1.0: real(can_recv, bus, 0.05))
  init(can_recv)
  assert calls["reset"] == 0


def test_disable_ecu_require_silence_reports_failure(monkeypatch):
  class Q:
    def __init__(self, *a):
      pass

    def get_data(self, timeout):
      return {(0x730, None): b""}

  monkeypatch.setattr(de, "IsoTpParallelQuery", Q)
  monkeypatch.setattr(de, "_verify_ecu_silence", lambda *a: False)
  kw = dict(bus=ECAN, addr=0x730, verify_silence_addrs=[0x1A0], verify_silence_timeout=0.01)
  assert de.disable_ecu(list, lambda m: None, require_silence=True, **kw) is False
  assert de.disable_ecu(list, lambda m: None, **kw) is True  # other brands: unchanged
