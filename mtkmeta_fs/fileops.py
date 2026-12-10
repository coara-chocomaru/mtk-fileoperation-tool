import hashlib
import os
import posixpath
import struct
import time

from .client import MetaTimeout

FT_FILEOP = 163
FILE_LIST = 0
FILE_INFO = 1
FILE_SEND = 2
FILE_RECEIVE = 3
BLK_BEGIN = 1
BLK_WRITE = 2
BLK_EOF = 4
PUSH_CHUNK = 0x4000
PATH_FIELD = 0x100
FILE_TYPE_NAMES = {0: "other", 1: "file", 2: "dir"}


class FileOperationError(Exception):
    pass


def _ascii_field(value, size, label):
    raw = value.encode("utf-8")
    if b"\x00" in raw or len(raw) >= size:
        raise FileOperationError("%s must be shorter than %d UTF-8 bytes and contain no NUL" % (label, size))
    return raw.ljust(size, b"\x00")


def _need(cnf, minimum, label):
    if len(cnf.raw) < minimum:
        raise FileOperationError("%s response too short: %d < %d" % (label, len(cnf.raw), minimum))


def _fileop_body(operation, payload=b""):
    return struct.pack("<I", operation) + payload


def fs_list(client, path, pattern="*"):
    payload = _ascii_field(path, PATH_FIELD, "path") + _ascii_field(pattern, PATH_FIELD, "filter")
    cnf = client.call(FT_FILEOP, _fileop_body(FILE_LIST, payload), timeout=max(client.timeout, 10.0))
    _need(cnf, 0x111, "fs ls")
    if cnf.u8(0x110) != 0:
        raise FileOperationError("cannot list directory: %s" % path)
    count = cnf.u32(8)
    if count is None or count > 65535:
        raise FileOperationError("invalid directory entry count")
    entries = []
    for index in range(count):
        info = client.call(FT_FILEOP, _fileop_body(FILE_INFO, struct.pack("<I", index)))
        _need(info, 0x111, "fs info")
        if info.u8(0x110) != 0:
            raise FileOperationError("failed to retrieve directory entry %d" % index)
        name = info.cstr(16, PATH_FIELD)
        _validate_entry_name(name)
        entries.append({
            "type": FILE_TYPE_NAMES.get(info.u32(8), "other"),
            "size": info.u32(12),
            "name": name,
        })
    return entries


def _validate_entry_name(name):
    if not name or name in (".", "..") or "/" in name or "\\" in name or "\x00" in name:
        raise FileOperationError("invalid remote directory entry name: %r" % name)


def _split_remote(path):
    clean = posixpath.normpath(path) if path else "/"
    if clean == "/":
        return "/", ""
    return posixpath.dirname(clean) or "/", posixpath.basename(clean)


def _stream_pull(client, remote, sink, skip=0, limit=None, progress=None, drain_seconds=20.0):
    if skip < 0 or (limit is not None and limit < 0):
        raise ValueError("skip and limit must be non-negative")
    payload = _ascii_field(remote, PATH_FIELD, "remote path")
    token = client.send(FT_FILEOP, _fileop_body(FILE_RECEIVE, payload))
    seen = 0
    written = 0
    finished = False
    reached_limit = False
    drain_deadline = None
    while True:
        wait = max(client.timeout, 15.0)
        if reached_limit:
            remaining = drain_deadline - time.monotonic()
            if remaining <= 0:
                break
            wait = min(wait, remaining)
        try:
            cnf = client.recv(FT_FILEOP, token, timeout=wait)
        except MetaTimeout:
            if reached_limit:
                break
            raise
        _need(cnf, 0x111, "fs pull")
        if cnf.u8(0x110) != 0:
            raise FileOperationError("remote read failed: %s" % remote)
        data = cnf.peer
        if data and not reached_limit:
            start = min(len(data), max(0, skip - seen))
            seen += len(data)
            data = data[start:]
            if limit is not None and written + len(data) >= limit:
                data = data[:max(0, limit - written)]
                reached_limit = True
                drain_deadline = time.monotonic() + drain_seconds
            if data:
                sink(data)
                written += len(data)
                if progress:
                    progress(written)
        if cnf.u8(0x0C) & BLK_EOF:
            finished = True
            break
    if reached_limit and not finished:
        client.drain(0.5)
    return {"bytes": written, "complete": finished, "truncated": reached_limit}


def fs_read(client, remote, skip=0, limit=None):
    chunks = []
    info = _stream_pull(client, remote, chunks.append, skip=skip, limit=limit)
    return b"".join(chunks), info


def fs_pull(client, remote, local, progress=None, overwrite=False):
    if os.path.exists(local) and not overwrite:
        raise FileOperationError("local destination already exists; use --overwrite: %s" % local)
    temporary = local + ".part"
    if os.path.exists(temporary) and not overwrite:
        raise FileOperationError("partial file already exists; inspect or remove it, or use --overwrite: %s" % temporary)
    parent = os.path.dirname(os.path.abspath(local))
    os.makedirs(parent, exist_ok=True)
    started = time.monotonic()
    with open(temporary, "wb") as handle:
        info = _stream_pull(client, remote, handle.write, progress=progress)
        handle.flush()
        os.fsync(handle.fileno())
    if not info["complete"]:
        raise FileOperationError("remote transfer did not reach EOF; partial data kept at %s" % temporary)
    os.replace(temporary, local)
    elapsed = max(time.monotonic() - started, 1e-6)
    return {"remote": remote, "local": local, "bytes": info["bytes"], "seconds": round(elapsed, 2), "kib_per_sec": round(info["bytes"] / 1024 / elapsed, 1)}


def fs_stat(client, path):
    parent, base = _split_remote(path)
    if not base:
        return {"name": "/", "type": "dir", "size": 0, "path": "/"}
    for entry in fs_list(client, parent, base):
        if entry["name"] == base:
            result = dict(entry)
            result["path"] = posixpath.join(parent, base)
            return result
    return None


def _remote_path_exists(client, path):
    try:
        return fs_stat(client, path) is not None
    except FileOperationError:
        return False


def fs_walk(client, root, max_depth=None, depth=0):
    for entry in fs_list(client, root):
        full = posixpath.join(root, entry["name"])
        item = dict(entry, path=full, depth=depth)
        yield item
        if entry["type"] == "dir" and (max_depth is None or depth + 1 < max_depth):
            try:
                yield from fs_walk(client, full, max_depth, depth + 1)
            except FileOperationError:
                continue


def fs_find(client, root, needle="", kind=None, max_depth=None):
    return [item for item in fs_walk(client, root, max_depth) if (not needle or needle in item["name"]) and (kind is None or item["type"] == kind)]


def fs_du(client, root, max_depth=None):
    files = 0
    directories = 0
    total = 0
    for item in fs_walk(client, root, max_depth):
        if item["type"] == "dir":
            directories += 1
        else:
            files += 1
            total += item["size"] or 0
    return {"path": root, "files": files, "dirs": directories, "bytes": total}


def fs_pull_tree(client, remote, local, progress=None, overwrite=False):
    os.makedirs(local, exist_ok=True)
    results = []
    for entry in fs_list(client, remote):
        remote_path = posixpath.join(remote, entry["name"])
        local_path = os.path.join(local, entry["name"])
        if entry["type"] == "dir":
            results.extend(fs_pull_tree(client, remote_path, local_path, progress, overwrite))
        elif entry["type"] == "file":
            results.append(fs_pull(client, remote_path, local_path, progress, overwrite))
    return results


def _send_block(client, remote, total, flags, chunk):
    payload = (
        _ascii_field(remote, PATH_FIELD, "remote path")
        + struct.pack("<I", total)
        + struct.pack("<B", flags)
        + b"\x00" * 3
    )
    cnf = client.call(FT_FILEOP, _fileop_body(FILE_SEND, payload), peer=chunk, timeout=max(client.timeout, 15.0))
    _need(cnf, 0x111, "fs push")
    return cnf.u8(0x110)


def fs_push(client, local, remote, progress=None):
    size = os.path.getsize(local)
    if size > 0xFFFFFFFF:
        raise FileOperationError("FileOperation size field is 32-bit; files larger than 4 GiB are unsupported")
    started = time.monotonic()
    sent = 0
    created_only = False
    with open(local, "rb") as handle:
        first = True
        while True:
            chunk = handle.read(PUSH_CHUNK)
            sent += len(chunk)
            last = sent >= size
            if first and last:
                flags = BLK_BEGIN | BLK_EOF
            elif first:
                flags = BLK_BEGIN
            elif last:
                flags = BLK_EOF
            else:
                flags = BLK_WRITE
            status = _send_block(client, remote, size, flags, chunk)
            if status != 0:
                if size == 0 and _remote_path_exists(client, remote):
                    created_only = True
                    break
                raise FileOperationError("remote write failed: %s (offset %d)" % (remote, sent - len(chunk)))
            first = False
            if progress:
                progress(sent, size)
            if last:
                break
    elapsed = max(time.monotonic() - started, 1e-6)
    return {"local": local, "remote": remote, "bytes": size, "seconds": round(elapsed, 2), "kib_per_sec": round(size / 1024 / elapsed, 1), "created_only": created_only}


def fs_push_tree(client, local, remote, progress=None):
    results = []
    for name in sorted(os.listdir(local)):
        local_path = os.path.join(local, name)
        remote_path = posixpath.join(remote, name)
        if os.path.isdir(local_path) and not os.path.islink(local_path):
            results.extend(fs_push_tree(client, local_path, remote_path, progress))
        elif os.path.isfile(local_path) and not os.path.islink(local_path):
            results.append(fs_push(client, local_path, remote_path, progress))
    return results


def _send_empty_file(client, remote):
    status = _send_block(client, remote, 0, BLK_BEGIN | BLK_EOF, b"")
    return {"remote": remote, "bytes": 0, "final": True, "status": status, "ok": status == 0}


def fs_touch(client, remote):
    result = _send_empty_file(client, remote)
    result["exists"] = _remote_path_exists(client, remote)
    return result


def fs_hash(client, remote, algorithm="sha256", limit=None):
    digest = hashlib.new(algorithm)
    info = _stream_pull(client, remote, digest.update, limit=limit)
    return {"remote": remote, "algorithm": algorithm, "digest": digest.hexdigest(), "bytes": info["bytes"], "complete": info["complete"], "truncated": info["truncated"]}


def _parse_status(text):
    fields = {}
    for line in text.splitlines():
        if ":" in line:
            key, _, value = line.partition(":")
            fields[key.strip()] = value.strip()
    return fields


def fs_id(client):
    raw, _ = fs_read(client, "/proc/self/status", limit=8192)
    status = _parse_status(raw.decode("utf-8", "replace"))
    result = {key: status[key] for key in ("Name", "Pid", "PPid", "Uid", "Gid", "Groups", "CapInh", "CapPrm", "CapEff", "CapBnd", "Seccomp") if key in status}
    try:
        label, _ = fs_read(client, "/proc/self/attr/current", limit=512)
        result["SELinux"] = label.decode("utf-8", "replace").strip("\x00\r\n ")
    except (FileOperationError, MetaTimeout):
        result["SELinux"] = None
    return result
