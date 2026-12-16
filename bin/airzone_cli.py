#!/usr/bin/env python
import argparse

from importlib_metadata import PackageNotFoundError, version  # type: ignore

import airzone

__version__ = "unknown"
try:
    __version__ = version("python-airzone")
except PackageNotFoundError:
    # package is not installed
    pass


def dump_easyzone(m):
    """Print every system and zone register (decimal, hex, binary)."""
    def table(title, registers):
        print(title)
        for i, value in enumerate(registers):
            print(f"  {i:3d}: {value:6d}  0x{value:04X}  {value:016b}")

    table(f"System registers (device {m._machineId})", m.machine_state)
    for zone in m.zones:
        table(f"Zone {zone._zone_id} '{zone.name}' "
              f"(base {zone.base_zone})", zone.zone_state)


def action(args):
    extra_args = {"use_rtu_framer": args.rtuframer}
    m = airzone.airzone_factory(args.address, args.port, args.machine, args.system, **extra_args)
    if args.state == 'str':
        print(str(m))
    elif args.state == 'dump' and args.system == 'easyzone':
        dump_easyzone(m)
    else:
        print(str(m.machine_state))


parser = argparse.ArgumentParser(prog='airzone')
parser.add_argument('-v', '--version', action='version', version='%(prog)s ' + __version__)
parser.add_argument("address", type=str, help="serial device or ip address for localapi")
parser.add_argument("port", type=int, help="serial tcp port or http port for localapi")
parser.add_argument("--machine", type=int, default=1, help="Machine number where connect")
parser.add_argument("--system", choices=['innobus', 'aido', 'localapi', 'easyzone'],
                    default='innobus', help="Type of Airzone System")
parser.add_argument("--state", choices=['str', 'raw', 'dump'], default='str',
                    help="Formatted state, raw machine state, or every register (easyzone)")
parser.add_argument("--rtuframer", action="store_true",
                    help="use RTU framing over TCP (transparent serial gateways)")
parser.set_defaults(func=action)

args = parser.parse_args()
args.func(args)
