"""EasyZone tests against an in-memory Modbus register map."""
import datetime
import os
import re

import pytest  # type: ignore

from airzone.easyzone import (
    EasyZoneError,
    EasyZoneMachine,
    FanSpeed,
    SystemMode,
    ZoneMode,
    _set_bits,
    _temperature,
)

ZONES = (1, 3, 4, 5, 6, 8)


def _name_registers(name):
    raw = name.encode("ascii").ljust(12, b"\x00")
    return [int.from_bytes(raw[i:i + 2], "big") for i in range(0, 12, 2)]


class FakeGateway:
    """Mimics airzone.protocol.Gateway (returns None on read errors)."""

    def __init__(self):
        self.registers = {}
        self.writes = []
        self.fail_reads = False
        # system: heating (258), clock Wed 14:35, zones 1,3,4,5,6,8
        self.registers[0] = 0x0102
        self.registers[4] = 3 | (14 << 3) | (35 << 8)
        self.registers[9] = sum(1 << (z - 1) for z in ZONES)
        for zone in ZONES:
            base = zone * 256
            self.registers[base + 0] = (1 << 2) | (2 << 4) | (5 << 8)
            self.registers[base + 1] = 150
            self.registers[base + 2] = 300
            self.registers[base + 3] = 205
            self.registers[base + 8] = 0xFFFF if zone == 3 else 193
            self.registers[base + 9] = 1 << 7
            self.registers[base + 10] = 199
            for i, value in enumerate(_name_registers(f"Zone {zone}")):
                self.registers[base + 14 + i] = value
            self.registers[base + 31] = 45

    def read_input_registers(self, machineid, address, count):
        if self.fail_reads:
            return None
        return [self.registers.get(address + i, 0) for i in range(count)]

    read_holding_registers = read_input_registers

    def write_single_register(self, machineid, address, value):
        self.writes.append((address, value))
        self.registers[address] = value


@pytest.fixture
def gateway():
    return FakeGateway()


@pytest.fixture
def machine(gateway):
    return EasyZoneMachine(gateway, 1)


def test_helpers():
    assert _set_bits(0xFFFF, 4, 5, 0) == 0xFFCF
    assert _set_bits(0, 8, 11, 5) == 0x0500
    assert _temperature(215) == 21.5
    assert _temperature(0xFFFF) is None
    assert _temperature(0xFFF6) == -1.0


def test_discovery(machine):
    assert [z._zone_id for z in machine.zones] == list(ZONES)
    assert machine.get_zone(2) is None


def test_machine_state(machine):
    assert machine.operation_mode is SystemMode.HEATING_ALT
    assert machine.is_heating_mode
    assert not machine.is_cooling_mode
    assert machine.clock == {"day": 3, "hour": 14, "minute": 35,
                             "auto_dst": False}


def test_set_operation_mode_preserves_other_bits(machine, gateway):
    gateway.registers[0] |= 2 << 9          # fan speed bits
    machine.operation_mode = "COOLING"
    assert gateway.registers[0] == (2 << 9) | 1
    assert machine.operation_mode is SystemMode.COOLING
    with pytest.raises(ValueError):
        machine.operation_mode = SystemMode.UNKNOWN


def test_zone_values(machine):
    zone = machine.get_zone(1)
    assert zone.name == "Zone 1"
    assert zone.is_on
    assert zone.zone_mode is ZoneMode.HEATING
    assert zone.fan_speed is FanSpeed.SPEED_2
    assert zone.min_temp == 15.0
    assert zone.max_temp == 30.0
    assert zone.signal_temperature_value == 20.5
    assert zone.current_temperature == 19.3
    assert zone.local_temperature == 19.9
    assert zone.humidity == 45
    assert zone.is_air_demand and not zone.is_radiant_demand


def test_zone_without_probe_uses_thermostat(machine):
    assert machine.get_zone(3).current_temperature == 19.9


def test_zone_on_off(machine, gateway):
    zone = machine.get_zone(4)
    zone.turn_off()
    assert not zone.is_on
    assert gateway.registers[4 * 256] == (2 << 4) | (5 << 8)
    zone.turn_on()
    assert zone.is_on
    # turning on an already-on zone does not write
    writes = len(gateway.writes)
    zone.turn_on()
    assert len(gateway.writes) == writes


def test_zone_set_point(machine, gateway):
    zone = machine.get_zone(5)
    zone.set_signal_temperature_value(21.3)        # rounded to 0.5
    assert gateway.registers[5 * 256 + 3] == 215
    assert zone.signal_temperature_value == 21.5
    with pytest.raises(ValueError):
        zone.set_signal_temperature_value(35)


def test_zone_fan_speed(machine, gateway):
    zone = machine.get_zone(6)
    zone.set_speed_selection("SPEED_3")
    assert zone.fan_speed is FanSpeed.SPEED_3
    assert gateway.registers[6 * 256] & 0x0F04 == 0x0504   # mode/on untouched


def test_set_clock(machine, gateway):
    gateway.registers[4] |= 0x8000
    machine.set_clock(datetime.datetime(2026, 12, 16, 9, 7))   # Wednesday
    assert gateway.registers[4] == 0x8000 | 3 | (9 << 3) | (7 << 8)


def test_read_error(machine, gateway):
    gateway.fail_reads = True
    with pytest.raises(EasyZoneError):
        machine.update()
    with pytest.raises(EasyZoneError):
        machine.get_zone(1).retrieve_zone_state()


def test_update_with_zones(machine, gateway):
    gateway.registers[8 * 256 + 3] = 225
    machine.update(zones=True)
    assert machine.get_zone(8).signal_temperature_value == 22.5


# ------------------------------------------------- real installation dump

DUMP = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                    "data", "easyzone_dump.txt")


class DumpGateway(FakeGateway):
    """Register map loaded from `airzone_cli.py --state dump` output."""

    def __init__(self, path=DUMP):
        self.registers, self.writes, self.fail_reads = {}, [], False
        base = 0
        with open(path) as dump:
            for line in dump:
                match = re.match(r"\s*(\d+):\s+(\d+)", line)
                if match:
                    self.registers[base + int(match[1])] = int(match[2])
                elif line.startswith("Zone"):
                    base = int(re.search(r"base (\d+)", line)[1])


def test_real_installation_dump():
    machine = EasyZoneMachine(DumpGateway(), 1)
    assert machine.operation_mode is SystemMode.HEATING_ALT
    assert machine.fan_speed is FanSpeed.AUTOMATIC
    assert machine.clock == {"day": 3, "hour": 13, "minute": 41,
                             "auto_dst": False}
    expected = {
        # id: (name, set point, temperature, humidity, air demand)
        1: ("Salon", 19.0, 19.3, 49, True),
        3: ("CH 3", 19.0, 19.5, 51, False),
        4: ("CH parents", 19.0, 18.9, 52, True),
        5: ("CH Lucien", 18.5, 19.4, 52, False),
        6: ("CH Jeanne", 18.0, 17.8, 55, False),
        8: ("Cuisine", 19.0, 20.5, 50, False),
    }
    assert {z._zone_id for z in machine.zones} == set(expected)
    for zone in machine.zones:
        name, set_point, temp, hum, demand = expected[zone._zone_id]
        assert zone.name == name
        assert zone.is_on
        assert zone.zone_mode is ZoneMode.HEATING
        assert zone.fan_speed is FanSpeed.AUTOMATIC
        assert (zone.min_temp, zone.max_temp) == (18.0, 30.0)
        assert zone.signal_temperature_value == set_point
        assert zone.current_temperature == temp
        assert zone.local_temperature == temp
        assert zone.humidity == hum
        assert zone.is_air_demand is demand
        assert not zone.is_radiant_demand


def test_machine_fan_speed_keeps_mode(machine, gateway):
    assert machine.fan_speed is FanSpeed.AUTOMATIC
    machine.set_fan_speed("SPEED_2")
    assert gateway.registers[0] == 0x0102 | (2 << 9)
    assert machine.fan_speed is FanSpeed.SPEED_2
    assert machine.operation_mode is SystemMode.HEATING_ALT
    machine.fan_speed = FanSpeed.AUTOMATIC
    assert gateway.registers[0] == 0x0102
