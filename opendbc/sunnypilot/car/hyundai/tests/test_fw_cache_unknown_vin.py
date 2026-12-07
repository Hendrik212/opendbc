"""The Ioniq 6 never answers the VIN query, so the cached CarParams must be used with an unknown VIN too: the VIN +
FW queries cost ~3.4 s of every pre-ready start (routes 2c6-2cf)."""
import pytest

from opendbc.car import car_helpers as ch, structs
from opendbc.car.vin import VIN_UNKNOWN


@pytest.fixture
def no_queries(monkeypatch):
  def boom(*a, **kw):
    raise AssertionError("VIN/FW query ran although a cached CarParams was given")
  monkeypatch.setattr(ch, "get_vin", boom)
  monkeypatch.setattr(ch, "get_present_ecus", boom)
  monkeypatch.setattr(ch, "get_fw_versions_ordered", boom)
  monkeypatch.setattr(ch, "can_fingerprint", lambda can_recv: (None, {}))
  monkeypatch.setattr(ch, "match_fw_to_car", lambda car_fw, vin: (True, {"HYUNDAI_IONIQ_6"}))


def cached(vin):
  fw = structs.CarParams.CarFw(ecu=structs.CarParams.Ecu.eps, fwVersion=b"x", address=0x7d4)
  return structs.CarParams(brand="hyundai", carVin=vin, carFw=[fw])


@pytest.mark.parametrize("vin", [VIN_UNKNOWN, "KMHM341ABPA000001"])
def test_cache_used(no_queries, vin):
  fp, _, got_vin, car_fw, source, _ = ch.fingerprint(list, lambda m: None, lambda on, timeout=0: None, cached(vin), None)
  assert fp == "HYUNDAI_IONIQ_6" and len(car_fw) == 1 and source == structs.CarParams.FingerprintSource.fw
  assert got_vin == vin


def test_no_cache_queries(monkeypatch):
  ran = []
  monkeypatch.setattr(ch, "get_vin", lambda *a: ran.append("vin") or (-1, -1, VIN_UNKNOWN))
  monkeypatch.setattr(ch, "get_present_ecus", lambda *a, **kw: set())
  monkeypatch.setattr(ch, "get_fw_versions_ordered", lambda *a, **kw: [])
  monkeypatch.setattr(ch, "can_fingerprint", lambda can_recv: (None, {}))
  ch.fingerprint(list, lambda m: None, lambda on, timeout=0: None, None, None)
  assert ran == ["vin"]
