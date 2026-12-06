"""TEST (radar-feed-test branch): replay the ADAS DRV's A-CAN inputs to the front radar.

With openpilot long on LKA-steering CAN FD cars the ADAS DRV is silenced; its A-CAN (bus 0)
messages 0x100 (100 Hz, ego motion) and 0x500 (5 Hz, alive counter) disappear and the front
radar keeps sending 0x3A5-0x3C4 with empty tracks (Ioniq 6 route 2be vs stock 2bc).
Layout decoded from route 2bc against carState and the IMU (2026-12-07):

0x100, 24 bytes                                   0x500, 16 bytes
  0-1  checksum (hkg_can_fd_checksum)               0-1  checksum
  2    counter, +1 per frame                        2-3  u16 counter, +1 per frame
  3    status, 2                                    4-15 zero
  4-5  s16 yaw rate, 0.01 deg/s
  6-7  s16 steering angle, 0.1 deg
  8-11 s32 speed, 0.01 m/s, negative in reverse
  12-13 s14 curve radius, m (v / yaw rate, +-8191 when straight; stock is filtered)
  14-15 s16 second yaw-rate field, ~0.0235 per 0.01 deg/s (meaning unclear)
  16   state: 0x55 drive, 0x74 reverse, 0x70 park
  17-18 mostly 0xFF; other values at low speed (unknown)
  19, 21-23 zero
  20   flags 0x60 | 0x02 (~ above 7 m/s) | 0x08 (~ straight); parked 0x68

Off by default; card turns it on through the RadarFeedTest param (set_radar_feed).
"""
import math

from opendbc.car import structs
from opendbc.car.can_definitions import CanData
from opendbc.car.hyundai.hyundaicanfd import hkg_can_fd_checksum

GearShifter = structs.CarState.GearShifter

ADRV_0x100 = 0x100
ADRV_0x500 = 0x500
RADIUS_MAX = 8191

_live = {"enabled": False}


def set_radar_feed(enabled) -> None:
  _live["enabled"] = bool(enabled)


def radar_feed_enabled() -> bool:
  return _live["enabled"]


def _put(buf: bytearray, off: int, value: int, nbytes: int) -> None:
  buf[off:off + nbytes] = (int(value) & ((1 << (8 * nbytes)) - 1)).to_bytes(nbytes, "little")


def _finish(addr: int, buf: bytearray) -> bytes:
  _put(buf, 0, hkg_can_fd_checksum(addr, None, buf), 2)
  return bytes(buf)


def encode_0x100(counter: int, yaw_rate_dps: float, steer_deg: float, speed_ms: float, gear_state: int) -> bytes:
  buf = bytearray(24)
  yaw_raw = int(round(max(min(yaw_rate_dps / 0.01, 32767), -32768)))
  yaw_rad = math.radians(yaw_rate_dps)
  radius = speed_ms / yaw_rad if abs(yaw_rad) > 1e-4 else RADIUS_MAX
  radius = int(round(max(min(radius, RADIUS_MAX), -RADIUS_MAX - 1)))

  buf[2] = counter & 0xFF
  buf[3] = 2
  _put(buf, 4, yaw_raw, 2)
  _put(buf, 6, round(max(min(steer_deg / 0.1, 32767), -32768)), 2)
  _put(buf, 8, round(speed_ms / 0.01), 4)
  _put(buf, 12, radius & 0x3FFF, 2)
  _put(buf, 14, round(yaw_raw * 0.0235), 2)
  buf[16] = gear_state
  buf[17] = 0xFF
  buf[18] = 0xFF
  if gear_state == 0x70:
    buf[20] = 0x68
  else:
    buf[20] = 0x60 | (0x02 if abs(speed_ms) > 7.0 else 0) | (0x08 if abs(steer_deg) < 5.0 else 0)
  return _finish(ADRV_0x100, buf)


def encode_0x500(counter: int) -> bytes:
  buf = bytearray(16)
  _put(buf, 2, counter, 2)
  return _finish(ADRV_0x500, buf)


def gear_state(gear) -> int:
  if gear == GearShifter.park:
    return 0x70
  if gear == GearShifter.reverse:
    return 0x74
  return 0x55


class RadarFeed:
  """Builds the replica frames at the car controller's 100 Hz."""

  def __init__(self, CP, bus: int):
    self.bus = bus
    self.steer_ratio = CP.steerRatio
    self.wheelbase = CP.wheelbase
    self.cnt_100 = 0
    self.cnt_500 = 0

  def kinematic_yaw_dps(self, speed_ms: float, steer_deg: float) -> float:
    # no yaw-rate signal in the car's DBC; bicycle model is enough for a parked test
    return math.degrees(speed_ms * math.tan(math.radians(steer_deg) / self.steer_ratio) / self.wheelbase)

  def update(self, CS, frame: int) -> list[CanData]:
    gear = CS.out.gearShifter
    speed = -CS.out.vEgoRaw if gear == GearShifter.reverse else CS.out.vEgoRaw
    steer = CS.out.steeringAngleDeg
    msgs = [CanData(ADRV_0x100, encode_0x100(self.cnt_100, self.kinematic_yaw_dps(speed, steer), steer, speed,
                                             gear_state(gear)), self.bus)]
    self.cnt_100 = (self.cnt_100 + 1) & 0xFF
    if frame % 20 == 0:
      msgs.append(CanData(ADRV_0x500, encode_0x500(self.cnt_500), self.bus))
      self.cnt_500 = (self.cnt_500 + 1) & 0xFFFF
    return msgs
