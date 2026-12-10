import os
import re
import time


VID = 0x0E8D
PRELOADER_PID = 0x2000
META_PID = 0x2007


class TransportError(Exception):
    pass


def normalize_port(port):
    if os.name == "nt":
        upper = port.upper()
        if upper.startswith("\\\\.\\"):
            return port
        if upper.startswith("COM"):
            return "\\\\.\\" + upper
    return port


def list_serial_ports():
    try:
        from serial.tools import list_ports
    except ImportError as exc:
        raise TransportError("pyserial is required: python -m pip install -r requirements.txt") from exc
    result = []
    for item in list_ports.comports():
        location = getattr(item, "location", None)
        hwid = getattr(item, "hwid", "") or ""
        if not location:
            match = re.search(r"LOCATION=([^ ]+)", hwid, re.IGNORECASE)
            if match:
                location = match.group(1)
        result.append({
            "device": getattr(item, "device", None),
            "vid": getattr(item, "vid", None),
            "pid": getattr(item, "pid", None),
            "location": location,
            "description": getattr(item, "description", "") or "",
            "hwid": hwid,
            "interface": getattr(item, "interface", None),
        })
    return [row for row in result if row["device"]]


def parent_location(value):
    if not value:
        return None
    text = str(value).strip()
    text = re.sub(r":\d+(?:\.\d+)?$", "", text)
    return text or None


def matching_ports(pid):
    return [row for row in list_serial_ports() if row["vid"] == VID and row["pid"] == pid]


class SerialTransport:
    def __init__(self, port, baudrate, dtr, rts, write_timeout=5.0, purge_on_open=True):
        try:
            import serial
        except ImportError as exc:
            raise TransportError("pyserial is required: python -m pip install -r requirements.txt") from exc
        self._serial_module = serial
        self.port_name = port
        self.baudrate = int(baudrate)
        self._serial = serial.Serial()
        self._serial.port = normalize_port(port)
        self._serial.baudrate = self.baudrate
        self._serial.bytesize = serial.EIGHTBITS
        self._serial.parity = serial.PARITY_NONE
        self._serial.stopbits = serial.STOPBITS_ONE
        self._serial.timeout = 0
        self._serial.write_timeout = write_timeout
        self._serial.xonxoff = False
        self._serial.rtscts = False
        self._serial.dsrdtr = False
        self._serial.dtr = bool(dtr)
        self._serial.rts = bool(rts)
        if os.name == "posix":
            try:
                self._serial.exclusive = True
            except Exception:
                pass
        try:
            self._serial.open()
            if purge_on_open:
                self.purge()
        except Exception as exc:
            try:
                self._serial.close()
            except Exception:
                pass
            raise TransportError("serial port open failed (%s): %s" % (port, exc)) from exc

    def read(self, size, timeout):
        try:
            self._serial.timeout = max(0.0, float(timeout))
            first = self._serial.read(1)
            if not first:
                return b""
            waiting = self._serial.in_waiting
            if waiting and size > 1:
                return first + self._serial.read(min(size - 1, waiting))
            return first
        except Exception as exc:
            raise TransportError("serial read failed: %s" % exc) from exc

    def write(self, data):
        try:
            view = memoryview(data)
            offset = 0
            while offset < len(view):
                written = self._serial.write(view[offset:offset + 4096])
                if not written:
                    raise TransportError("serial write returned zero bytes")
                offset += written
            self._serial.flush()
        except TransportError:
            raise
        except Exception as exc:
            raise TransportError("serial write failed: %s" % exc) from exc

    def purge(self):
        try:
            self._serial.reset_input_buffer()
            self._serial.reset_output_buffer()
        except Exception:
            pass
        deadline = time.monotonic() + 0.05
        while time.monotonic() < deadline:
            try:
                waiting = self._serial.in_waiting
                if not waiting:
                    break
                self._serial.read(waiting)
            except Exception:
                break

    def close(self):
        try:
            if self._serial.is_open:
                self._serial.close()
        except Exception:
            pass

    def describe(self):
        return "%s@%d" % (self.port_name, self.baudrate)
