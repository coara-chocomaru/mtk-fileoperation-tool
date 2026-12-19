import sys
import time

from .client import MetaClient, MetaTimeout
from .preloader import request_meta
from .transport import META_PID, PRELOADER_PID, VID, SerialTransport, TransportError, matching_ports, parent_location


class SessionError(Exception):
    pass


def _key(row):
    return (row.get("device"), row.get("location"), row.get("hwid"))


def _choose_preloader(rows):
    if not rows:
        return None
    if len(rows) > 1:
        names = ", ".join(row["device"] for row in rows)
        raise SessionError("multiple 0E8D:2000 serial ports found; specify --preloader-port: " + names)
    return rows[0]


def _choose_meta(rows, preloader_row, baseline):
    if not rows:
        return None
    parent = parent_location(preloader_row.get("location")) if preloader_row else None
    if parent:
        location_matches = [row for row in rows if parent_location(row.get("location")) == parent]
        if len(location_matches) == 1:
            return location_matches[0]
        if len(location_matches) > 1:
            location_matches.sort(key=lambda row: (str(row.get("location") or ""), row["device"]))
            return location_matches[0]
    new_rows = [row for row in rows if _key(row) not in baseline]
    if len(new_rows) == 1:
        return new_rows[0]
    if len(new_rows) > 1:
        names = ", ".join(row["device"] for row in new_rows)
        raise SessionError("multiple new 0E8D:2007 ports found; specify --meta-port: " + names)
    if len(rows) == 1 and not baseline:
        return rows[0]
    return None


def _choose_direct_meta(rows, explicit_port=None):
    if not rows:
        return None
    if explicit_port:
        selected = next((row for row in rows if row["device"].upper() == explicit_port.upper()), None)
        if selected is not None:
            return selected
    if len(rows) == 1:
        return rows[0]
    names = ", ".join(row["device"] for row in rows)
    raise SessionError("multiple 0E8D:2007 serial ports found; specify --meta-port: " + names)


def _wait_for_auto_target(args):
    started = time.monotonic()
    waiting_reported = False
    print("[AUTO] Searching for META USB 0E8D:2007 first")
    while True:
        meta_rows = matching_ports(META_PID)
        meta_row = _choose_direct_meta(meta_rows, args.meta_port)
        if meta_row is not None:
            print("[META USB] detected %s (0E8D:2007) %s" % (meta_row["device"], meta_row.get("description", "")))
            print("[AUTO] Existing META device selected; Preloader transition is skipped")
            return "meta", meta_row, set()

        if args.preloader_port:
            preloader_row = _wait_for_preloader(args.preloader_port, args.preloader_wait, args.poll)
            latest_meta = _choose_direct_meta(matching_ports(META_PID), args.meta_port)
            if latest_meta is not None:
                print("[META USB] detected %s (0E8D:2007) %s" % (latest_meta["device"], latest_meta.get("description", "")))
                print("[AUTO] Existing META device selected; Preloader transition is skipped")
                return "meta", latest_meta, set()
            print("[AUTO] Preloader selected; requesting META transition")
            return "preloader", preloader_row, {_key(row) for row in meta_rows}

        preloader_row = _choose_preloader(matching_ports(PRELOADER_PID))
        if preloader_row is not None:
            latest_meta = _choose_direct_meta(matching_ports(META_PID), args.meta_port)
            if latest_meta is not None:
                print("[META USB] detected %s (0E8D:2007) %s" % (latest_meta["device"], latest_meta.get("description", "")))
                print("[AUTO] Existing META device selected; Preloader transition is skipped")
                return "meta", latest_meta, set()
            print("[OPEN] %s (0E8D:2000) %s" % (preloader_row["device"], preloader_row.get("description", "")))
            print("[AUTO] Preloader detected; requesting META transition")
            return "preloader", preloader_row, {_key(row) for row in meta_rows}

        if args.preloader_wait and time.monotonic() - started >= args.preloader_wait:
            raise SessionError("neither META USB 0E8D:2007 nor Preloader USB 0E8D:2000 was detected before timeout")
        if not waiting_reported:
            print("[WAIT] META 0E8D:2007 or Preloader 0E8D:2000")
            waiting_reported = True
        time.sleep(args.poll)


def _wait_for_preloader(explicit_port, timeout, poll):
    if explicit_port:
        rows = matching_ports(PRELOADER_PID)
        row = next((item for item in rows if item["device"].upper() == explicit_port.upper()), None)
        if row is None:
            row = {"device": explicit_port, "vid": VID, "pid": PRELOADER_PID, "location": None, "description": "manual port", "hwid": ""}
        return row
    started = time.monotonic()
    print("[WAIT] MediaTek Preloader USB 0E8D:2000")
    while True:
        row = _choose_preloader(matching_ports(PRELOADER_PID))
        if row:
            print("[OPEN] %s (0E8D:2000) %s" % (row["device"], row.get("description", "")))
            return row
        if timeout and time.monotonic() - started >= timeout:
            raise SessionError("0E8D:2000 was not detected before timeout")
        time.sleep(poll)


def _manual_meta_row(port):
    return {
        "device": port,
        "vid": VID,
        "pid": META_PID,
        "location": None,
        "description": "manual port",
        "hwid": "",
    }


def _wait_for_meta(explicit_port, preloader_row, baseline, timeout, poll):
    if explicit_port:
        rows = matching_ports(META_PID)
        row = next((item for item in rows if item["device"].upper() == explicit_port.upper()), None)
        if row is not None:
            return row
        return _manual_meta_row(explicit_port)
    started = time.monotonic()
    print("[WAIT] META USB 0E8D:2007 (acm.gs0)")
    while True:
        row = _choose_meta(matching_ports(META_PID), preloader_row, baseline)
        if row:
            print("[META USB] detected %s (0E8D:2007) %s" % (row["device"], row.get("description", "")))
            return row
        if timeout and time.monotonic() - started >= timeout:
            raise SessionError("META USB 0E8D:2007 was not detected before timeout")
        time.sleep(poll)


def _wait_for_meta_direct(explicit_port, timeout, poll):
    if explicit_port:
        rows = matching_ports(META_PID)
        row = next((item for item in rows if item["device"].upper() == explicit_port.upper()), None)
        if row is not None:
            print("[META USB] selected %s (0E8D:2007) %s" % (row["device"], row.get("description", "")))
            return row
        print("[META USB] using explicitly selected serial port %s" % explicit_port)
        return _manual_meta_row(explicit_port)
    started = time.monotonic()
    print("[WAIT] META USB 0E8D:2007 (acm.gs0); Preloader transition is skipped")
    while True:
        rows = matching_ports(META_PID)
        if len(rows) == 1:
            row = rows[0]
            print("[META USB] detected %s (0E8D:2007) %s" % (row["device"], row.get("description", "")))
            return row
        if len(rows) > 1:
            names = ", ".join(row["device"] for row in rows)
            raise SessionError("multiple 0E8D:2007 serial ports found; specify --meta-port: " + names)
        if timeout and time.monotonic() - started >= timeout:
            raise SessionError("META USB 0E8D:2007 was not detected before timeout")
        time.sleep(poll)


def _wait_for_alive(row, timeout, poll, response_timeout, trace):
    deadline = time.monotonic() + timeout if timeout else None
    transport = None
    client = None
    attempts = 0
    last_error = None
    while deadline is None or time.monotonic() < deadline:
        if transport is None:
            try:
                transport = SerialTransport(row["device"], 921600, True, True)
                client = MetaClient(transport, timeout=response_timeout, trace=trace)
                client.reset()
                print("[OPEN] META serial %s@921600" % row["device"])
            except TransportError as exc:
                last_error = exc
                if transport is not None:
                    transport.close()
                transport = None
                client = None
                time.sleep(poll)
                continue
        attempts += 1
        try:
            cnf = client.call(8, b"\x00" * 4, timeout=response_timeout)
            if len(cnf.raw) < 8:
                transport.close()
                raise SessionError("TestAlive response is shorter than 8 bytes")
            print("[META] TestAlive successful (attempt %d)" % attempts)
            return client, transport
        except MetaTimeout as exc:
            last_error = exc
            print("[META] waiting for TestAlive response (%d)" % attempts)
            time.sleep(poll)
        except TransportError as exc:
            last_error = exc
            transport.close()
            transport = None
            client = None
            time.sleep(poll)
    if transport is not None:
        transport.close()
    raise SessionError("META TestAlive did not respond: %s" % (last_error or "timeout"))


def _make_trace(enabled):
    if not enabled:
        return None

    def trace(direction, data):
        preview = data[:48].hex(" ")
        suffix = " ..." if len(data) > 48 else ""
        sys.stderr.write("[%s] %d bytes: %s%s\n" % (direction, len(data), preview, suffix))

    return trace


def open_meta_session(args):
    trace = _make_trace(args.trace)
    mode, target_row, baseline = _wait_for_auto_target(args)

    if mode == "meta":
        return _wait_for_alive(target_row, args.alive_wait, args.poll, args.meta_timeout, trace)

    preloader_row = target_row
    print("[INFO] Preloader port: %s" % preloader_row["device"])
    preloader = None
    try:
        preloader = SerialTransport(preloader_row["device"], 115200, True, True, purge_on_open=False)
        print("[OPEN] Preloader serial %s@115200" % preloader_row["device"])
        result = request_meta(preloader, args.ready_timeout, args.response_timeout)
        if result.get("disconnect_error"):
            print("[WARN] DISCONNECT write was interrupted during USB handoff")
    finally:
        if preloader is not None:
            preloader.close()
    time.sleep(args.handoff_delay)
    meta_row = _wait_for_meta(args.meta_port, preloader_row, baseline, args.meta_wait, args.poll)
    return _wait_for_alive(meta_row, args.alive_wait, args.poll, args.meta_timeout, trace)
