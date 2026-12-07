import time

from opendbc.car import get_safety_config, structs, uds
from opendbc.car.hyundai.hyundaicanfd import CanBus
from opendbc.car.hyundai.values import HyundaiFlags, CAR, HyundaiSafetyFlags
from opendbc.car.interfaces import CarInterfaceBase
from opendbc.car.carlog import carlog
from opendbc.car.disable_ecu import disable_ecu
from opendbc.car.isotp_parallel_query import IsoTpParallelQuery
from opendbc.car.hyundai.carcontroller import CarController
from opendbc.car.hyundai.carstate import CarState
from opendbc.car.hyundai.radar_interface import RadarInterface, detect_radar_tracks, set_detected_radar_tracks

from opendbc.sunnypilot.car.hyundai.escc import ESCC_MSG
from opendbc.sunnypilot.car.hyundai.longitudinal.helpers import get_longitudinal_tune
from opendbc.sunnypilot.car.hyundai.values import HyundaiFlagsSP, HyundaiSafetyFlagsSP

ButtonType = structs.CarState.ButtonEvent.Type
Ecu = structs.CarParams.Ecu

# Cancel button can sometimes be ACC pause/resume button, main button can also enable on some cars
ENABLE_BUTTONS = (ButtonType.accelCruise, ButtonType.decelCruise, ButtonType.cancel, ButtonType.mainCruise)


def ioniq6_adas_early_off_car(CP) -> bool:
  """Ioniq 6 on the LKA steering path: openpilot long switches the ADAS DRV (0x730, ECAN) off."""
  return CP.carFingerprint == CAR.HYUNDAI_IONIQ_6 and bool(CP.flags & HyundaiFlags.CANFD_LKA_STEER_MSG.value)


def _already_silent(can_recv, bus: int, addrs, window: float = 0.2, timeout: float = 1.0) -> bool:
  """True when the bus carries traffic but none of addrs for `window` seconds. A dead bus (nothing at all) is not
  silence: it says nothing about the ECU."""
  start = time.monotonic()
  last_hit = start
  traffic = False
  while (now := time.monotonic()) - start < timeout:
    for pkt in can_recv():
      for msg in pkt:
        if msg.src == bus:
          traffic = True
          if msg.address in addrs:
            last_hit = now
    if traffic and now - last_hit >= window:
      return True
    time.sleep(0.01)
  return False


def _ioniq6_power_state(can_recv, bus: int, timeout: float = 0.2) -> int | None:
  """0x035 byte 16 on ECAN: 2 pre-ready, 3 start button, 4 Ready (1, 6 seen around ignition). None when not seen."""
  end = time.monotonic() + timeout
  while time.monotonic() < end:
    for pkt in can_recv():
      for msg in pkt:
        if msg.src == bus and msg.address == 0x35 and len(msg.dat) > 16:
          return msg.dat[16]
    time.sleep(0.01)
  return None


def _ioniq6_in_park(can_recv, bus: int, timeout: float = 1.0) -> bool:
  """Gear P from ACCELERATOR (0x35) byte 24 (DBC GEAR, 0 = P) on ECAN. False when not seen within timeout."""
  end = time.monotonic() + timeout
  while time.monotonic() < end:
    for pkt in can_recv():
      for msg in pkt:
        if msg.src == bus and msg.address == 0x35 and len(msg.dat) > 24:
          return (msg.dat[24] & 0x7) == 0
    time.sleep(0.01)
  return False


class CarInterface(CarInterfaceBase):
  CarState = CarState
  CarController = CarController
  RadarInterface = RadarInterface

  DRIVABLE_GEARS = (structs.CarState.GearShifter.sport, structs.CarState.GearShifter.manumatic)

  @staticmethod
  def _get_params(ret: structs.CarParams, candidate, fingerprint, car_fw, alpha_long, is_release, docs) -> structs.CarParams:
    ret.brand = "hyundai"

    if ret.flags & HyundaiFlags.CANFD:
      # Shared configuration for CAN-FD cars

      # "LKA steering" if LKAS or LKAS_ALT messages are seen coming from the camera.
      # Generally means our LKAS message is forwarded to another ECU (commonly ADAS ECU)
      # that finally retransmits our steering command in LFA or LFA_ALT to the MDPS.
      # "LFA steering" if camera directly sends LFA to the MDPS
      cam_can = CanBus(None, fingerprint).CAM
      lka_steering = 0x50 in fingerprint[cam_can] or 0x110 in fingerprint[cam_can]
      CAN = CanBus(None, fingerprint, lka_steering)

      ret.alphaLongitudinalAvailable = not (ret.flags & HyundaiFlags.CANFD_NO_RADAR_DISABLE)
      if lka_steering and Ecu.adas not in [fw.ecu for fw in car_fw]:
        # this needs to be figured out for cars without an ADAS ECU
        ret.alphaLongitudinalAvailable = False

      if 0x1ba in fingerprint[CAN.ECAN]:
        ret.flags |= HyundaiFlags.HAS_BSM.value

      # Check if the car is hybrid. Only HEV/PHEV cars have 0xFA on E-CAN.
      if 0xFA in fingerprint[CAN.ECAN]:
        ret.flags |= HyundaiFlags.HYBRID.value

      if lka_steering:
        # detect LKA steering
        ret.flags |= HyundaiFlags.CANFD_LKA_STEER_MSG.value
        if 0x110 in fingerprint[CAN.CAM]:
          ret.flags |= HyundaiFlags.CANFD_LKA_STEER_MSG_ALT.value
      else:
        # no LKA steering
        if 0x1cf not in fingerprint[CAN.ECAN]:
          ret.flags |= HyundaiFlags.CANFD_ALT_BUTTONS.value
        if not ret.flags & HyundaiFlags.CANFD_RADAR_SCC:
          ret.flags |= HyundaiFlags.CANFD_CAMERA_SCC.value

      # Some LKA steering cars have alternative messages for gear checks
      # ICE cars do not have 0x130; GEARS message on 0x40 or 0x70 instead
      if 0x130 not in fingerprint[CAN.ECAN]:
        if 0x40 not in fingerprint[CAN.ECAN]:
          ret.flags |= HyundaiFlags.CANFD_ALT_GEARS_2.value
        else:
          ret.flags |= HyundaiFlags.CANFD_ALT_GEARS.value

      cfgs = [get_safety_config(structs.CarParams.SafetyModel.hyundaiCanfd), ]
      if CAN.ECAN >= 4:
        cfgs.insert(0, get_safety_config(structs.CarParams.SafetyModel.noOutput))
      ret.safetyConfigs = cfgs

      if ret.flags & HyundaiFlags.CANFD_LKA_STEER_MSG:
        ret.safetyConfigs[-1].safetyParam |= HyundaiSafetyFlags.CANFD_LKA_STEER_MSG.value
        if ret.flags & HyundaiFlags.CANFD_LKA_STEER_MSG_ALT:
          ret.safetyConfigs[-1].safetyParam |= HyundaiSafetyFlags.CANFD_LKA_STEER_MSG_ALT.value
      if ret.flags & HyundaiFlags.CANFD_ALT_BUTTONS:
        ret.safetyConfigs[-1].safetyParam |= HyundaiSafetyFlags.CANFD_ALT_BUTTONS.value
      if ret.flags & HyundaiFlags.CANFD_CAMERA_SCC:
        ret.safetyConfigs[-1].safetyParam |= HyundaiSafetyFlags.CAMERA_SCC.value

      if candidate == CAR.HYUNDAI_IONIQ_6:
        # Keep lateral active through stops: zeroing torque at standstill drops the
        # stop-turn hold and forces a rate-limit re-ramp from zero on every pull-away.
        # Torque steering has no standstill gate in the panda safety or the carcontroller;
        # the MDPS tolerating held torque at 0 speed is a property of the car, not of the
        # lateral tune, so this is NOT gated on the tune -- and it could not be, since
        # controlsd reads it from CP, which is fixed at process start.
        ret.steerAtStandstill = True

    else:
      # Shared configuration for non CAN-FD cars
      ret.alphaLongitudinalAvailable = not (ret.flags & (HyundaiFlags.LEGACY | HyundaiFlags.UNSUPPORTED_LONGITUDINAL))
      if 0x58b in fingerprint[0]:
        ret.flags |= HyundaiFlags.HAS_BSM.value

      # Send LFA message on cars with HDA
      if 0x485 in fingerprint[2]:
        ret.flags |= HyundaiFlags.SEND_LFA.value

      # These cars use the FCA11 message for the AEB and FCW signals, all others use SCC12
      if 0x38d in fingerprint[0] or 0x38d in fingerprint[2]:
        ret.flags |= HyundaiFlags.USE_FCA.value

      if ret.flags & HyundaiFlags.LEGACY:
        # these cars require a special panda safety mode due to missing counters and checksums in the messages
        ret.safetyConfigs = [get_safety_config(structs.CarParams.SafetyModel.hyundaiLegacy)]
      else:
        ret.safetyConfigs = [get_safety_config(structs.CarParams.SafetyModel.hyundai, 0)]

      if ret.flags & HyundaiFlags.CAMERA_SCC:
        ret.safetyConfigs[0].safetyParam |= HyundaiSafetyFlags.CAMERA_SCC.value

      # These cars have the LFA button on the steering wheel
      if 0x391 in fingerprint[0]:
        ret.flags |= HyundaiFlags.HAS_LDA_BUTTON.value

    # Common lateral control setup

    ret.centerToFront = ret.wheelbase * 0.4
    ret.steerActuatorDelay = 0.1
    ret.steerLimitTimer = 0.4
    CarInterfaceBase.configure_torque_tune(candidate, ret.lateralTuning)

    if ret.flags & HyundaiFlags.ALT_LIMITS:
      ret.safetyConfigs[-1].safetyParam |= HyundaiSafetyFlags.ALT_LIMITS.value

    if ret.flags & HyundaiFlags.ALT_LIMITS_2:
      ret.safetyConfigs[-1].safetyParam |= HyundaiSafetyFlags.ALT_LIMITS_2.value

      # see https://github.com/commaai/opendbc/pull/1137/
      ret.dashcamOnly = True

    # Common longitudinal control setup

    radar_tracks = detect_radar_tracks(fingerprint)
    set_detected_radar_tracks(ret.carFingerprint, radar_tracks)
    ret.radarUnavailable = len(radar_tracks) == 0
    ret.openpilotLongitudinalControl = alpha_long and ret.alphaLongitudinalAvailable
    ret.pcmCruise = not ret.openpilotLongitudinalControl
    ret.longitudinalActuatorDelay = 0.5

    if ret.openpilotLongitudinalControl:
      ret.safetyConfigs[-1].safetyParam |= HyundaiSafetyFlags.LONG.value
    if ret.flags & HyundaiFlags.HYBRID:
      ret.safetyConfigs[-1].safetyParam |= HyundaiSafetyFlags.HYBRID_GAS.value
    elif ret.flags & HyundaiFlags.EV:
      ret.safetyConfigs[-1].safetyParam |= HyundaiSafetyFlags.EV_GAS.value
    elif ret.flags & HyundaiFlags.FCEV:
      ret.safetyConfigs[-1].safetyParam |= HyundaiSafetyFlags.FCEV_GAS.value

    # Car specific configuration overrides

    if candidate == CAR.KIA_OPTIMA_G4_FL:
      ret.steerActuatorDelay = 0.2

    # Dashcam cars are missing a test route, or otherwise need validation
    # TODO: Optima Hybrid 2017 uses a different SCC12 checksum
    if candidate in (CAR.KIA_OPTIMA_H,):
      ret.dashcamOnly = True

    return ret

  @staticmethod
  def _get_params_sp(stock_cp: structs.CarParams, ret: structs.CarParamsSP, candidate, fingerprint: dict[int, dict[int, int]],
                     car_fw: list[structs.CarParams.CarFw], alpha_long: bool, is_release_sp: bool, docs: bool) -> structs.CarParamsSP:
    # identical logic used in _get_params
    # "LKA steering" if LKAS or LKAS_ALT messages are seen coming from the camera.
    # Generally means our LKAS message is forwarded to another ECU (commonly ADAS ECU)
    # that finally retransmits our steering command in LFA or LFA_ALT to the MDPS.
    # "LFA steering" if camera directly sends LFA to the MDPS
    cam_can = CanBus(None, fingerprint).CAM
    lka_steering = 0x50 in fingerprint[cam_can] or 0x110 in fingerprint[cam_can]
    CAN = CanBus(None, fingerprint, lka_steering)

    if not stock_cp.flags & HyundaiFlags.CANFD:
      # TODO-SP: add route with ESCC message for process replay
      if ESCC_MSG in fingerprint[0]:
        ret.flags |= HyundaiFlagsSP.ENHANCED_SCC.value

    if ret.flags & HyundaiFlagsSP.ENHANCED_SCC:
      ret.safetyParam |= HyundaiSafetyFlagsSP.ESCC
      stock_cp.radarUnavailable = False

    if stock_cp.flags & HyundaiFlags.HAS_LDA_BUTTON:
      ret.safetyParam |= HyundaiSafetyFlagsSP.HAS_LDA_BUTTON

    if stock_cp.flags & (HyundaiFlags.CANFD_CAMERA_SCC | HyundaiFlags.CAMERA_SCC):
      stock_cp.radarUnavailable = False

    if stock_cp.flags & HyundaiFlags.ALT_LIMITS_2:
      stock_cp.dashcamOnly = False

    if stock_cp.flags & HyundaiFlags.CANFD:
      if 0x1fa in fingerprint[CAN.ECAN]:
        ret.flags |= HyundaiFlagsSP.SPEED_LIMIT_AVAILABLE.value

      if any(0x161 in fingerprint[b] and 0x162 in fingerprint[b] for b in (CAN.ECAN, CAN.CAM)):
        ret.flags |= HyundaiFlagsSP.CCNC.value
    else:
      # Detect smartMDPS, which bypasses EPS low-speed lockout, allowing sunnypilot to send steering commands down to 0
      if 0x2AA in fingerprint[0]:
        stock_cp.minSteerSpeed = 0.0
        stock_cp.flags &= ~HyundaiFlags.MIN_STEER_32_MPH.value

      if 0x544 in fingerprint[0]:
        ret.flags |= HyundaiFlagsSP.SPEED_LIMIT_AVAILABLE.value

      if 0x53E in fingerprint[2]:
        ret.flags |= HyundaiFlagsSP.HAS_LKAS12.value

    if ret.flags & HyundaiFlagsSP.CCNC and not lka_steering:
      ret.safetyParam |= HyundaiSafetyFlagsSP.CCNC

    if ret.flags & HyundaiFlagsSP.CCNC and lka_steering:
      # this needs to be figured out for ccNC cars with an ADAS Driving ECU
      stock_cp.alphaLongitudinalAvailable = False
      stock_cp.openpilotLongitudinalControl = False
      stock_cp.pcmCruise = True
      stock_cp.safetyConfigs[-1].safetyParam &= ~HyundaiSafetyFlags.LONG.value

      if 0x1cf not in fingerprint[CAN.ECAN]:
        stock_cp.flags |= HyundaiFlags.CANFD_ALT_BUTTONS.value
        stock_cp.safetyConfigs[-1].safetyParam |= HyundaiSafetyFlags.CANFD_ALT_BUTTONS.value

    if ret.flags & HyundaiFlagsSP.NON_SCC:
      stock_cp.alphaLongitudinalAvailable = False
      stock_cp.openpilotLongitudinalControl = False
      stock_cp.pcmCruise = True
      ret.safetyParam |= HyundaiSafetyFlagsSP.NON_SCC

    # untested non-SCC platforms, need user validations
    if stock_cp.carFingerprint in (CAR.HYUNDAI_BAYON_1ST_GEN_NON_SCC, CAR.KIA_FORTE_2021_NON_SCC,
                                   CAR.KIA_SELTOS_2023_NON_SCC, CAR.GENESIS_G70_2021_NON_SCC):
      stock_cp.dashcamOnly = True

    ret.intelligentCruiseButtonManagementAvailable = not (stock_cp.flags & HyundaiFlags.CANFD_ALT_BUTTONS)

    return ret

  @staticmethod
  def _get_longitudinal_tuning_sp(stock_cp: structs.CarParams, ret: structs.CarParamsSP) -> structs.CarParamsSP:
    if ret.flags & (HyundaiFlagsSP.LONG_TUNING_DYNAMIC | HyundaiFlagsSP.LONG_TUNING_PREDICTIVE):
      get_longitudinal_tune(stock_cp)

    return ret

  @staticmethod
  def init(CP, CP_SP, can_recv, can_send, communication_control=None):
    switching_off = communication_control is None  # deinit passes enable rx/tx
    CarInterface.adas_drv_off = False
    # 0x80 silences response
    if communication_control is None:
      communication_control = bytes([uds.SERVICE_TYPE.COMMUNICATION_CONTROL, 0x80 | uds.CONTROL_TYPE.DISABLE_RX_DISABLE_TX, uds.MESSAGE_TYPE.NORMAL])
      # TEST (radar-feed-test): /data/adas_cc_test = "<controlType><communicationType>" hex, e.g. "81F1" (enable rx,
      # disable tx, only the network the request came in on). Partial ADAS DRV switch-off experiment, parked only.
      try:
        with open("/data/adas_cc_test") as f:
          communication_control = bytes([uds.SERVICE_TYPE.COMMUNICATION_CONTROL]) + bytes.fromhex(f.read().strip())
        carlog.warning(f"TEST adas comm control override: {communication_control.hex()}")
      except (OSError, ValueError):
        pass

    if CP.openpilotLongitudinalControl and not ((CP.flags & (HyundaiFlags.CANFD_CAMERA_SCC | HyundaiFlags.CAMERA_SCC)) or
                                                (CP_SP.flags & HyundaiFlagsSP.ENHANCED_SCC)):
      addr, bus = 0x7d0, CanBus(CP).ECAN if CP.flags & HyundaiFlags.CANFD else 0
      if CP.flags & HyundaiFlags.CANFD_LKA_STEER_MSG.value:
        addr, bus = 0x730, CanBus(CP).ECAN

      # Verify ECU silence on relay-checked addresses to prevent relay malfunction
      if CP.flags & HyundaiFlags.CANFD:
        if CP.flags & HyundaiFlags.CANFD_LKA_STEER_MSG.value:
          verify_addrs = [0x1A0]
        else:
          verify_addrs = [0x1A0, 0x160]
      else:
        verify_addrs = [0x1A0]

      is_ioniq6_lka = ioniq6_adas_early_off_car(CP)
      # pandad switches the ADAS DRV off at ignition, while the car is still pre-ready (/data/adas_early_off, written
      # by card): by the time we get here the car may be Ready and would refuse 0x28 with NRC 0x22. A second
      # session request is not needed then, so leave the ECU alone; pandad's tester present has kept it silent.
      if is_ioniq6_lka and switching_off and _already_silent(can_recv, bus, verify_addrs):
        carlog.warning("ADAS DRV already silent (switched off by pandad at ignition)")
        disabled = True
      else:
        disabled = disable_ecu(can_recv, can_send, bus=bus, addr=addr, com_cont_req=communication_control,
                               verify_silence_addrs=verify_addrs, verify_silence_timeout=5.0, require_silence=is_ioniq6_lka)

      # Ioniq 6: ADAS ECU at 0x730 ignores UDS commands when the car is started directly into
      # full ready state. A soft reset (0x11 0x03) forces the ECU to reboot, creating a brief
      # window where it accepts the extended diagnostic session and communication control commands.
      # It also takes the session but ignores 0x28 when openpilot (re)starts while the car is already Ready, e.g. a
      # comma reboot mid-session (routes 2c9-2cb): 0x1A0 kept coming, relay malfunction. disable_ecu now reports that
      # as a failure. The reset restarts the ADAS DRV, which would drop an active stock ACC, so only in P.
      if not disabled and is_ioniq6_lka and not _ioniq6_in_park(can_recv, bus):
        carlog.error("ADAS DRV still transmitting and the car is not in P: no soft reset")
      elif not disabled and is_ioniq6_lka:
        ECU_SOFT_RESET = b'\x11\x03'
        ECU_SOFT_RESET_RESPONSE = b'\x51\x03'
        try:
          query = IsoTpParallelQuery(can_send, can_recv, bus, [(addr, None)], [ECU_SOFT_RESET], [ECU_SOFT_RESET_RESPONSE])
          query.get_data(0.5)
        except Exception:
          pass
        time.sleep(2)
        if not disable_ecu(can_recv, can_send, bus=bus, addr=addr, com_cont_req=communication_control,
                           verify_silence_addrs=verify_addrs, verify_silence_timeout=5.0, require_silence=True):
          carlog.error("ADAS DRV still transmitting after soft reset")
        else:
          disabled = True
      # card tells the driver the car may now go Ready: only while it is not Ready yet
      if disabled and is_ioniq6_lka and switching_off:
        CarInterface.adas_drv_off = _ioniq6_power_state(can_recv, bus) not in (3, 4)

    # for blinkers
    if CP.flags & HyundaiFlags.CANFD_ENABLE_BLINKERS:
      disable_ecu(can_recv, can_send, bus=CanBus(CP).ECAN, addr=0x7B1, com_cont_req=communication_control)

  adas_drv_off = False  # set by init(): the Ioniq 6 ADAS DRV was switched off and is silent

  @staticmethod
  def deinit(CP, can_recv, can_send):
    communication_control = bytes([uds.SERVICE_TYPE.COMMUNICATION_CONTROL, 0x80 | uds.CONTROL_TYPE.ENABLE_RX_ENABLE_TX, uds.MESSAGE_TYPE.NORMAL])
    CarInterface.init(CP, can_recv, can_send, communication_control)
