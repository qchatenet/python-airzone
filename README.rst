Python control of Innobus installation through Modbus serial Gateway & local API
================================================================================

|PyPI version|

A simple Python API for controlling and interfacing with an Airzone installation devices.
The systems currently supported:
   
- Innobus through modbus protocol.
- Aidoo through modbus protocol.
- EasyZone through modbus protocol (e.g. with an Elfin EW11/EW41 RS485 to TCP gateway).
- Local API use on ethernet airzone controller like AIRZONE AZX6WEBSCLOUDC


.. |PyPI version| image:: https://badge.fury.io/py/python-airzone.svg
   :target: https://badge.fury.io/py/python-airzone




EasyZone
--------

The EasyZone control unit is read with Modbus function 4 (input registers) and
written with function 6. System registers start at 0, zone ``n`` registers start
at ``n * 256``. Zones are discovered from the bitmask in system register 9.

Dump every register of an installation (useful to check the mapping against the
Airzone documentation)::

    airzone_cli.py 192.168.1.50 502 --system easyzone --state dump

Add ``--rtuframer`` when the gateway is configured as a transparent serial
bridge (raw RTU frames over TCP) instead of a Modbus TCP gateway.
