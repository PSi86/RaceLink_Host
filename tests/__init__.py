"""The tests stay away from the devices around this computer.

A host looks for its gateways on every serial port. Opening the port of an
ESP32 restarts it, and an Ethernet node in the LAN answers any host.
"""

try:
    import serial

    from racelink.transport.ethernet_transport import EthernetTransport
except ImportError:
    pass  # the release checks the built page without the packages of the host
else:
    def _no_serial_port(self):
        raise serial.SerialException(f"{self.port} is not opened in a test")

    def _open_on_this_computer(self, _open=EthernetTransport.open):
        self.bind_host = self.broadcast_host = "127.0.0.1"
        _open(self)

    serial.Serial.open = _no_serial_port
    EthernetTransport.open = _open_on_this_computer
