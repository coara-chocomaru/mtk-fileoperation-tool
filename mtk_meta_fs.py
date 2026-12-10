#!/usr/bin/env python3
import argparse
import json
import os
import sys
import time

from mtkmeta_fs.client import MetaError
from mtkmeta_fs.fileops import (
    FileOperationError,
    _stream_pull,
    fs_du,
    fs_find,
    fs_hash,
    fs_id,
    fs_list,
    fs_pull,
    fs_pull_tree,
    fs_push,
    fs_push_tree,
    fs_stat,
    fs_touch,
    fs_walk,
)
from mtkmeta_fs.session import SessionError, open_meta_session
from mtkmeta_fs.transport import TransportError
from mtkmeta_fs.nvram import NvramError, nvram_backup, nvram_restore
from mtkmeta_fs.reboot import request_reboot

EXIT_OK = 0
EXIT_COMMAND = 1
EXIT_CONNECT = 2
EXIT_USAGE = 3


def int_arg(value):
    return int(value, 0)


def add_connection_options(parser):
    parser.add_argument("--preloader-port", metavar="PORT", help="Preloader COM/tty port; auto-detected when omitted")
    parser.add_argument("--meta-port", metavar="PORT", help="META COM/tty port; auto-detected when omitted")
    parser.add_argument("--preloader-wait", type=float, default=0.0, metavar="SEC", help="Preloader detection timeout; 0 waits indefinitely")
    parser.add_argument("--meta-wait", type=float, default=180.0, metavar="SEC", help="wait for 0E8D:2007")
    parser.add_argument("--alive-wait", type=float, default=90.0, metavar="SEC", help="wait for META TestAlive after USB enumeration")
    parser.add_argument("--ready-timeout", type=float, default=30.0, metavar="SEC")
    parser.add_argument("--response-timeout", type=float, default=10.0, metavar="SEC")
    parser.add_argument("--meta-timeout", type=float, default=5.0, metavar="SEC")
    parser.add_argument("--handoff-delay", type=float, default=0.2, metavar="SEC")
    parser.add_argument("--poll", type=float, default=0.75, metavar="SEC")
    parser.add_argument("--trace", action="store_true", help="show abbreviated META frame traces on stderr")
    parser.add_argument("--json", action="store_true", help="output structured results as JSON")


def build_parser():
    parser = argparse.ArgumentParser(
        prog="mtk_meta_fs.py",
        description="MTK Preloader -> META 0E8D:2007 FS and NVRAM backup/restore tool",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--pl", action="store_true", help="detect Preloader 0E8D:2000, request META, then detect 0E8D:2007")
    mode.add_argument("--meta", action="store_true", help="skip Preloader and connect directly to META 0E8D:2007")
    add_connection_options(parser)
    top = parser.add_subparsers(dest="group", required=True)
    fs = top.add_parser("fs", help="FileOperation filesystem commands only")
    actions = fs.add_subparsers(dest="action", required=True)

    p = actions.add_parser("ls", help="list a remote directory")
    p.add_argument("path")
    p.add_argument("-l", "--long", action="store_true")
    p.add_argument("-R", "--recursive", action="store_true")
    p.add_argument("--depth", type=int)
    p.add_argument("--pattern", default="*")

    p = actions.add_parser("stat", help="show remote file information")
    p.add_argument("path")

    p = actions.add_parser("find", help="find entries by name/type")
    p.add_argument("path")
    p.add_argument("--name", default="")
    p.add_argument("--type", choices=("file", "dir", "other"))
    p.add_argument("--depth", type=int)

    p = actions.add_parser("du", help="sum file sizes in a directory tree")
    p.add_argument("path")
    p.add_argument("--depth", type=int)

    p = actions.add_parser("cat", help="read a remote file to stdout")
    p.add_argument("path")
    p.add_argument("--limit", type=int_arg)

    p = actions.add_parser("hash", help="calculate a host-side digest")
    p.add_argument("path")
    p.add_argument("--algo", default="sha256")
    p.add_argument("--limit", type=int_arg)

    p = actions.add_parser("pull", help="copy a remote file or directory to the PC")
    p.add_argument("remote")
    p.add_argument("local", nargs="?")
    p.add_argument("-r", "--recursive", action="store_true")
    p.add_argument("--overwrite", action="store_true")

    p = actions.add_parser("push", help="copy a local file or directory to the device")
    p.add_argument("local")
    p.add_argument("remote")
    p.add_argument("-r", "--recursive", action="store_true")
    p.add_argument("--yes", action="store_true", help="required confirmation for remote writes")

    p = actions.add_parser("touch", help="create an empty remote file")
    p.add_argument("remote")
    p.add_argument("--yes", action="store_true", help="required confirmation for remote writes")


    actions.add_parser("id", help="read meta_tst process status and SELinux label")

    nvram = top.add_parser("nvram", help="NVRAM backup and restore only")
    nvram_actions = nvram.add_subparsers(dest="action", required=True)
    p = nvram_actions.add_parser("backup", help="backup AllMap and AllFile")
    p.add_argument("directory")
    p.add_argument("--overwrite", action="store_true")
    p = nvram_actions.add_parser("restore", help="restore AllMap and AllFile")
    p.add_argument("directory")
    p.add_argument("--yes", action="store_true", help="required confirmation for device NVRAM restore")
    top.add_parser("reboot", help="reboot the device from META (FT ID 118)")
    return parser


def emit(args, value):
    if args.json:
        print(json.dumps(value, ensure_ascii=False, indent=2, default=lambda item: item.hex() if isinstance(item, (bytes, bytearray)) else str(item)))
    elif isinstance(value, dict):
        for key, item in value.items():
            print("%-16s %s" % (key + ":", item))
    elif isinstance(value, list):
        for item in value:
            print(item)
        print("%d entries" % len(value))
    else:
        print(value)


def progress_printer(label, total=None):
    start = time.monotonic()
    last = [0.0]

    def update(current, maximum=None):
        now = time.monotonic()
        if now - last[0] < 0.15 and maximum is None:
            return
        last[0] = now
        elapsed = max(now - start, 0.001)
        speed = current / elapsed / 1024.0
        if maximum:
            percent = min(100.0, current * 100.0 / maximum)
            text = "%s %6.2f%% %s/%s %.1f KiB/s" % (label, percent, format_size(current), format_size(maximum), speed)
        else:
            text = "%s %s %.1f KiB/s" % (label, format_size(current), speed)
        if sys.stderr.isatty():
            sys.stderr.write("\r" + text + " " * 4)
            sys.stderr.flush()
        elif maximum is None and current and current % (16 * 1024 * 1024) < 0x4000:
            sys.stderr.write(text + "\n")

    return update


def progress_done():
    if sys.stderr.isatty():
        sys.stderr.write("\n")
        sys.stderr.flush()


def format_size(value):
    value = float(value)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024.0 or unit == "TiB":
            return "%.2f %s" % (value, unit)
        value /= 1024.0


def print_entries(entries, long_format):
    for entry in entries:
        name = entry.get("path", entry["name"])
        if long_format:
            print("%-5s %12d  %s" % (entry["type"], entry["size"], name))
        else:
            print(name + ("/" if entry["type"] == "dir" else ""))
    print("%d entries" % len(entries))


def dispatch_fs(args, client):
    action = args.action
    if action == "ls":
        entries = list(fs_walk(client, args.path, args.depth)) if args.recursive else fs_list(client, args.path, args.pattern)
        if args.json:
            emit(args, entries)
        else:
            print_entries(entries, args.long)
        return EXIT_OK
    if action == "stat":
        result = fs_stat(client, args.path)
        if result is None:
            raise FileOperationError("remote path does not exist: %s" % args.path)
        emit(args, result)
        return EXIT_OK
    if action == "find":
        result = fs_find(client, args.path, args.name, args.type, args.depth)
        if args.json:
            emit(args, result)
        else:
            print_entries(result, True)
        return EXIT_OK
    if action == "du":
        emit(args, fs_du(client, args.path, args.depth))
        return EXIT_OK
    if action == "cat":
        sys.stdout.flush()
        _stream_pull(client, args.path, sys.stdout.buffer.write, limit=args.limit)
        sys.stdout.buffer.flush()
        return EXIT_OK
    if action == "hash":
        emit(args, fs_hash(client, args.path, args.algo, args.limit))
        return EXIT_OK
    if action == "pull":
        local = args.local or os.path.basename(args.remote.rstrip("/")) or "pulled.bin"
        if args.recursive:
            results = fs_pull_tree(client, args.remote, local, progress_printer("PULL"), args.overwrite)
            progress_done()
            emit(args, results)
            return EXIT_OK
        result = fs_pull(client, args.remote, local, progress_printer("PULL"), args.overwrite)
        progress_done()
        emit(args, result)
        return EXIT_OK
    if action == "push":
        if not args.yes:
            raise FileOperationError("remote write requires --yes")
        if args.recursive:
            if not os.path.isdir(args.local):
                raise FileOperationError("local directory does not exist: %s" % args.local)
            results = fs_push_tree(client, args.local, args.remote, progress_printer("PUSH"))
            progress_done()
            emit(args, results)
            return EXIT_OK
        if not os.path.isfile(args.local):
            raise FileOperationError("local file does not exist: %s" % args.local)
        size = os.path.getsize(args.local)
        result = fs_push(client, args.local, args.remote, progress_printer("PUSH", size))
        progress_done()
        emit(args, result)
        return EXIT_OK
    if action == "touch":
        if not args.yes:
            raise FileOperationError("remote write requires --yes")
        result = fs_touch(client, args.remote)
        emit(args, result)
        return EXIT_OK if result["exists"] else EXIT_COMMAND
    if action == "id":
        emit(args, fs_id(client))
        return EXIT_OK
    return EXIT_USAGE



def dispatch_nvram(args, client):
    if args.action == "backup":
        update = progress_printer("NVRAM BACKUP")
        result = nvram_backup(client, args.directory, update, args.overwrite)
        progress_done()
        emit(args, result)
        return EXIT_OK
    if args.action == "restore":
        if not args.yes:
            raise NvramError("NVRAM restore changes device data; specify --yes")
        update = progress_printer("NVRAM RESTORE")
        result = nvram_restore(client, args.directory, update)
        progress_done()
        emit(args, result)
        return EXIT_OK
    return EXIT_USAGE

def main(argv=None):
    try:
        sys.stdout.reconfigure(errors="replace")
        sys.stderr.reconfigure(errors="replace")
    except Exception:
        pass
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.meta and args.preloader_port:
        parser.error("--preloader-port can only be used with --pl")
    for name in ("preloader_wait", "meta_wait", "alive_wait", "ready_timeout", "response_timeout", "meta_timeout", "handoff_delay", "poll"):
        value = getattr(args, name)
        if value < 0 or (name in ("ready_timeout", "response_timeout", "meta_timeout", "poll") and value == 0):
            parser.error("--%s has an invalid value" % name.replace("_", "-"))
    if getattr(args, "depth", None) is not None and args.depth < 0:
        parser.error("--depth must be non-negative")
    if args.group == "nvram":
        if args.action == "restore":
            if not args.yes:
                parser.error("nvram restore requires --yes")
            for index in (0, 1):
                path = os.path.join(args.directory, "nvram_backup_%d.bin" % index)
                if not os.path.isfile(path):
                    parser.error("required NVRAM backup file is missing: %s" % path)
                if os.path.getsize(path) > 0xFFFFFFFF:
                    parser.error("NVRAM backup file exceeds the 32-bit size limit: %s" % path)
        elif os.path.exists(args.directory) and not os.path.isdir(args.directory):
            parser.error("NVRAM backup destination is not a directory: %s" % args.directory)
    try:
        client, transport = open_meta_session(args)
        try:
            if args.group == "fs":
                return dispatch_fs(args, client)
            if args.group == "nvram":
                return dispatch_nvram(args, client)
            result = request_reboot(client)
            if args.json:
                emit(args, result)
            else:
                print("[REBOOT] FT ID 118 sent (delay=0); no confirmation frame is expected")
            return EXIT_OK
        finally:
            transport.close()
    except KeyboardInterrupt:
        sys.stderr.write("\n[STOP] cancelled\n")
        return 130
    except (SessionError, TransportError) as exc:
        sys.stderr.write("[CONNECTION ERROR] %s\n" % exc)
        return EXIT_CONNECT
    except (MetaError, FileOperationError, OSError, ValueError) as exc:
        sys.stderr.write("[COMMAND ERROR] %s\n" % exc)
        return EXIT_COMMAND


if __name__ == "__main__":
    raise SystemExit(main())
