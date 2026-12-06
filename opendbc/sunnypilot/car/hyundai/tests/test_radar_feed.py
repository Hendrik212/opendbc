import os

import numpy as np
import pytest

from opendbc.car import structs
from opendbc.car.hyundai.hyundaicanfd import hkg_can_fd_checksum
from opendbc.sunnypilot.car.hyundai import radar_feed
from opendbc.sunnypilot.car.hyundai.radar_feed import RadarFeed, encode_0x100, encode_0x500

# 400 0x100 and 40 0x500 frames the ADAS DRV sent on A-CAN in stock route 2bc (Ioniq 6)
DATA = np.load(os.path.join(os.path.dirname(__file__), "data", "adrv_acan_2bc.npz"))
EXACT_100 = [2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 16, 19, 21, 22, 23]  # copied 1:1 from the decoded fields


def s(v, bits):
  return v - (1 << bits) if v >= 1 << (bits - 1) else v


def decode_0x100(b):
  b = [int(x) for x in b]
  return dict(counter=b[2], yaw_dps=s(b[4] | b[5] << 8, 16) * 0.01, steer=s(b[6] | b[7] << 8, 16) * 0.1,
              speed=s(int.from_bytes(bytes(b[8:12]), "little"), 32) * 0.01, state=b[16])


def test_stock_checksums():
  for b in DATA["f100"]:
    assert int.from_bytes(bytes(b[:2]), "little") == hkg_can_fd_checksum(0x100, None, bytearray(bytes(b)))
  for b in DATA["f500"]:
    assert int.from_bytes(bytes(b[:2]), "little") == hkg_can_fd_checksum(0x500, None, bytearray(bytes(b)))


def test_0x100_roundtrip_matches_stock():
  for b in DATA["f100"]:
    if b[16] not in (0x55, 0x70, 0x74) or b[3] != 2:
      continue  # rare transitional / start-up (status 1, yaw invalid) frames the replica does not produce
    d = decode_0x100(b)
    out = encode_0x100(d["counter"], d["yaw_dps"], d["steer"], d["speed"], d["state"])
    assert len(out) == 24
    assert [out[i] for i in EXACT_100] == [int(b[i]) for i in EXACT_100]
    assert int.from_bytes(out[:2], "little") == hkg_can_fd_checksum(0x100, None, bytearray(out))


def test_0x500_matches_stock():
  for b in DATA["f500"]:
    assert encode_0x500(int(b[2]) | int(b[3]) << 8) == bytes(b)


def test_feed_rates_and_bus():
  CP = structs.CarParams(steerRatio=14.26, wheelbase=2.95)
  feed = RadarFeed(CP, bus=0)

  class CS:
    out = structs.CarState(vEgoRaw=10., steeringAngleDeg=-20., gearShifter=structs.CarState.GearShifter.drive)
  sent = [m for frame in range(100) for m in feed.update(CS, frame)]
  assert sum(m.address == 0x100 for m in sent) == 100
  assert sum(m.address == 0x500 for m in sent) == 5
  assert all(m.src == 0 for m in sent)
  first = sent[0].dat
  assert s(first[4] | first[5] << 8, 16) < 0  # right turn -> negative yaw, same sign as the angle


@pytest.fixture(autouse=True)
def reset_flag():
  yield
  radar_feed.set_radar_feed(False)


def test_flag_default_off():
  assert not radar_feed.radar_feed_enabled()
  radar_feed.set_radar_feed(True)
  assert radar_feed.radar_feed_enabled()
