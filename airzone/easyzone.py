"""Support for Airzone EasyZone systems over Modbus (TCP gateway).

Written from the Airzone Modbus documentation:
  * system registers   : address = register
  * zone registers     : address = zone_id * 256 + relative register
  * zone 127 is a write-only broadcast address and is never used here.

Verified on a real installation (zones 1, 3, 4, 5, 6, 8):
  system  0  = mode (bits 0-8), fan speed (bits 9-10)      e.g. 0x0102 = 258 = heating
  system  4  = day (0-2), hour (3-7), minutes (8-13)
  system  9  = bitmask of zones present (bit 0 = zone 1)
  zone    0  = state/mode (bit 2 on/off, bits 4-5 speed, bits 8-11 mode)
  zone    3  = set point /10
  zone    8  = remote probe temperature /10 (thermostat value if no probe)
  zone    9  = bit 5 radiant demand, bit 7 air demand
  zone   10  = thermostat temperature /10
  zone 14-19 = zone name (12 ASCII characters)
  zone   31  = humidity 0-100
"""
import datetime
import logging
import threading
from enum import Enum, IntEnum

_LOGGER = logging.getLogger(__name__)

SYSTEM_REGISTERS = 32
ZONE_REGISTERS = 32
DEFAULT_MIN_TEMP = 18.0
DEFAULT_MAX_TEMP = 30.0
UNAVAILABLE = 0xFFFF
MAX_ZONES = 16


class EasyZoneError(IOError):
    """Raised when the gateway does not answer or answers with an error."""


class SystemMode(Enum):
    """System register 0, bits 0-8."""
    UNKNOWN = -1
    STOP = 0
    COOLING = 1
    FLOOR_HEATING = 2
    FAN = 3
    AIR_HEATING = 4
    HEATING = 5
    DRY = 6
    EMERGENCY_HEATING = 7
    FLOOR_COOLING = 8
    COOLING_AIR = 9
    HEATING_ALT = 258   # documented as "5/258 -> Heating"; reported by this installation

    @classmethod
    def _missing_(cls, value):
        return cls.UNKNOWN


HEAT_MODES = frozenset({
    SystemMode.FLOOR_HEATING, SystemMode.AIR_HEATING, SystemMode.HEATING,
    SystemMode.EMERGENCY_HEATING, SystemMode.HEATING_ALT,
})
COOL_MODES = frozenset({
    SystemMode.COOLING, SystemMode.FLOOR_COOLING, SystemMode.COOLING_AIR,
})


class ZoneMode(Enum):
    """Zone register 0, bits 8-11."""
    UNKNOWN = -1
    STOP = 0
    COOLING = 1
    FAN = 3
    HEATING = 5
    DRY = 6

    @classmethod
    def _missing_(cls, value):
        return cls.UNKNOWN


class FanSpeed(IntEnum):
    """Zone register 0, bits 4-5 (names match the Innobus FancoilSpeed)."""
    AUTOMATIC = 0
    SPEED_1 = 1
    SPEED_2 = 2
    SPEED_3 = 3

    @classmethod
    def _missing_(cls, value):
        return cls.AUTOMATIC


class SleepMode(IntEnum):
    """Zone register 0, bits 6-7."""
    OFF = 0
    MIN_30 = 1
    MIN_60 = 2
    MIN_90 = 3


# ---------------------------------------------------------------- helpers

def _bit(value, bit):
    return (value >> bit) & 1


def _bits(value, low, high):
    return (value >> low) & ((1 << (high - low + 1)) - 1)


def _set_bits(value, low, high, new):
    mask = ((1 << (high - low + 1)) - 1) << low
    return ((value & ~mask) | ((new << low) & mask)) & 0xFFFF


def _temperature(raw):
    """Register (tenths of a degree, signed) -> float, None if unavailable."""
    if raw is None or raw == UNAVAILABLE:
        return None
    if raw & 0x8000:
        raw -= 0x10000
    return raw / 10


# ---------------------------------------------------------------- machine

class EasyZoneMachine:
    """The EasyZone control unit (system registers)."""

    # The documentation allows function 3 and 4 for reads. If your gateway
    # exposes read_holding_registers and input registers fail, change this.
    READ_FUNCTION = 'read_input_registers'

    def __init__(self, gateway, machine_id, read_function=None):
        self._gateway = gateway
        if read_function:
            self.READ_FUNCTION = read_function
        self._machineId = machine_id
        self._lock = threading.RLock()   # one Modbus client, several HA threads
        self._machine_state = None
        self._zones = {}
        self._retrieve_machine_state()
        self.discover_zones()

    # -- low level
    def read_registers(self, address, count):
        with self._lock:
            read = getattr(self._gateway, self.READ_FUNCTION)
            registers = read(self._machineId, address, count)
        if registers is None or len(registers) < count:
            raise EasyZoneError(
                f"No valid answer reading {count} registers at {address} "
                f"(device {self._machineId})")
        return list(registers[:count])

    def write_register(self, address, value):
        value = int(value) & 0xFFFF
        with self._lock:
            try:
                response = self._gateway.write_single_register(
                    self._machineId, address, value)
            except Exception as err:   # pymodbus raises ModbusException/OSError
                raise EasyZoneError(
                    f"Error writing {value} at {address}: {err}") from err
        if response is not None and getattr(response, 'isError', lambda: False)():
            raise EasyZoneError(
                f"Gateway refused writing {value} at {address}: {response}")
        return response

    def update_register_bits(self, address, low, high, value):
        """Read-modify-write on a fresh value so other bits are preserved."""
        with self._lock:
            current = self.read_registers(address, 1)[0]
            new = _set_bits(current, low, high, value)
            if new != current:
                self.write_register(address, new)
            return new

    # -- state
    def _retrieve_machine_state(self):
        self._machine_state = self.read_registers(0, SYSTEM_REGISTERS)

    def update(self, zones=False):
        """Refresh the system registers (and the zones if asked)."""
        self._retrieve_machine_state()
        if zones:
            self.update_zones()

    @property
    def machine_state(self):
        return self._machine_state

    # -- zones
    def discover_zones(self):
        """Register 9: bit n set -> zone n+1 present (zones 1-16)."""
        mask = self._machine_state[9]
        if mask == UNAVAILABLE:
            mask = 0
        self._zones = {
            i + 1: self._zones.get(i + 1) or EasyZoneZone(self, i + 1)
            for i in range(MAX_ZONES) if _bit(mask, i)
        }
        _LOGGER.debug("EasyZone zones found: %s", list(self._zones))

    def update_zones(self):
        for zone in self._zones.values():
            zone.retrieve_zone_state()

    @property
    def zones(self):
        return list(self._zones.values())

    def get_zone(self, zone_id):
        return self._zones.get(zone_id)

    # -- operation mode
    @property
    def operation_mode(self):
        if not self._machine_state:
            return SystemMode.STOP
        return SystemMode(self._machine_state[0] & 0x1FF)

    @operation_mode.setter
    def operation_mode(self, mode):
        if isinstance(mode, str):
            mode = SystemMode[mode]
        if mode is SystemMode.UNKNOWN:
            raise ValueError("Cannot write an unknown operation mode")
        self.update_register_bits(0, 0, 8, mode.value)
        self._retrieve_machine_state()

    @property
    def is_heating_mode(self):
        return self.operation_mode in HEAT_MODES

    @property
    def is_cooling_mode(self):
        return self.operation_mode in COOL_MODES

    @property
    def fan_speed(self):
        return FanSpeed(_bits((self._machine_state or [0])[0], 9, 10))

    @fan_speed.setter
    def fan_speed(self, speed):
        """System register 0, bits 9-10 (the operation mode bits are kept)."""
        if isinstance(speed, str):
            speed = FanSpeed[speed]
        self.update_register_bits(0, 9, 10, int(speed))
        self._retrieve_machine_state()

    def set_fan_speed(self, speed):
        self.fan_speed = speed

    # -- clock (read only unless set_clock is called explicitly)
    @property
    def clock(self):
        if not self._machine_state:
            return None
        raw = self._machine_state[4]
        return {
            'day': _bits(raw, 0, 2),        # 1 = Monday ... 7 = Sunday
            'hour': _bits(raw, 3, 7),
            'minute': _bits(raw, 8, 13),
            'auto_dst': bool(_bit(raw, 15)),
        }

    def set_clock(self, now=None):
        now = now or datetime.datetime.now()
        with self._lock:
            current = self.read_registers(4, 1)[0]
            value = ((now.isoweekday() & 0x7) | (now.hour << 3)
                     | (now.minute << 8))
            value |= current & 0x8000
            self.write_register(4, value)

    @property
    def unique_id(self):
        return f'EasyZone_M{self._machineId}_{str(self._gateway)}'

    def __str__(self):
        zones = "\n".join(str(z) for z in self.zones)
        return (f"EasyZone machine {self._machineId} mode "
                f"{self.operation_mode.name}\n{zones}")


# ------------------------------------------------------------------- zone

class EasyZoneZone:
    """One EasyZone zone (registers zone_id * 256 + n)."""

    def __init__(self, machine, zone_id):
        self._machine = machine
        self._zone_id = zone_id
        self.base_zone = zone_id * 256
        self._zone_state = None
        self.retrieve_zone_state()

    # -- low level
    def retrieve_zone_state(self):
        self._zone_state = self._machine.read_registers(
            self.base_zone, ZONE_REGISTERS)

    @property
    def zone_state(self):
        return self._zone_state

    def _reg(self, index):
        if self._zone_state is None or index >= len(self._zone_state):
            return None
        return self._zone_state[index]

    def write_register(self, address, value):
        return self._machine.write_register(self.base_zone + address, value)

    def _write_bits(self, address, low, high, value):
        self._machine.update_register_bits(
            self.base_zone + address, low, high, value)
        self.retrieve_zone_state()

    # -- register 0: state and mode
    @property
    def is_on(self):
        reg = self._reg(0)
        return bool(reg is not None and _bit(reg, 2))

    def turn_on(self):
        self._write_bits(0, 2, 2, 1)

    def turn_off(self):
        self._write_bits(0, 2, 2, 0)

    @property
    def zone_mode(self):
        return ZoneMode(_bits(self._reg(0) or 0, 8, 11))

    def set_zone_mode(self, mode):
        """Untested: on a single-unit system the mode is normally driven by
        the machine. Prefer EasyZoneMachine.operation_mode."""
        if isinstance(mode, str):
            mode = ZoneMode[mode]
        if mode is ZoneMode.UNKNOWN:
            raise ValueError("Cannot write an unknown zone mode")
        self._write_bits(0, 8, 11, mode.value)

    @property
    def fan_speed(self):
        return FanSpeed(_bits(self._reg(0) or 0, 4, 5))

    def get_speed_selection(self):
        return self.fan_speed

    def set_speed_selection(self, speed):
        if isinstance(speed, str):
            speed = FanSpeed[speed]
        self._write_bits(0, 4, 5, int(speed))

    @property
    def sleep_mode(self):
        return SleepMode(_bits(self._reg(0) or 0, 6, 7))

    @property
    def is_schedule_disabled(self):
        return bool(_bit(self._reg(0) or 0, 1))

    @property
    def is_local_ventilation(self):
        return bool(_bit(self._reg(0) or 0, 0))

    # -- temperatures
    @property
    def min_temp(self):
        t = _temperature(self._reg(1))
        return t if t is not None and 10 <= t <= 40 else DEFAULT_MIN_TEMP

    @property
    def max_temp(self):
        t = _temperature(self._reg(2))
        return t if t is not None and 10 <= t <= 40 else DEFAULT_MAX_TEMP

    @property
    def signal_temperature_value(self):
        """Set point (register 3)."""
        return _temperature(self._reg(3))

    @signal_temperature_value.setter
    def signal_temperature_value(self, value):
        value = round(float(value) * 2) / 2          # accuracy 0.5 degC
        if not (self.min_temp <= value <= self.max_temp):
            raise ValueError(
                f"Set point {value} outside {self.min_temp}-{self.max_temp}")
        self.write_register(3, int(round(value * 10)))
        self.retrieve_zone_state()

    def set_signal_temperature_value(self, value):
        self.signal_temperature_value = value

    @property
    def remote_probe_temperature(self):
        return _temperature(self._reg(8))

    @property
    def local_temperature(self):
        return _temperature(self._reg(10))

    @property
    def current_temperature(self):
        """Probe temperature, which already falls back to the thermostat."""
        t = self.remote_probe_temperature
        return t if t is not None else self.local_temperature

    # -- register 9: demand
    @property
    def is_radiant_demand(self):
        return bool(_bit(self._reg(9) or 0, 5))

    @property
    def is_air_demand(self):
        return bool(_bit(self._reg(9) or 0, 7))

    # Innobus-compatible names
    is_floor_active = is_radiant_demand
    is_requesting_air = is_air_demand

    # -- name and humidity
    @property
    def name(self):
        raw = b"".join(
            r.to_bytes(2, "big") for r in (self._zone_state or [])[14:20])
        return raw.split(b"\x00")[0].decode("ascii", errors="ignore").strip()

    @property
    def humidity(self):
        value = self._reg(31)
        return value if value is not None and 0 < value <= 100 else None

    @property
    def unique_id(self):
        return f'{self._machine.unique_id}_Z{self._zone_id}'

    def __str__(self):
        return (f"EasyZone zone {self._zone_id} ({self.name}) on={self.is_on} "
                f"mode={self.zone_mode.name} set={self.signal_temperature_value} "
                f"temp={self.current_temperature} hum={self.humidity}")
