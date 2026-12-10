import struct


FT_REBOOT = 118


def request_reboot(client):
    client.send(FT_REBOOT, struct.pack("<II", 0, 0))
    return {"module_id": FT_REBOOT, "delay": 0, "sent": True, "confirmation": False}
