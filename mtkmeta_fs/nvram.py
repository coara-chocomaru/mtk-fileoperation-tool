import hashlib
import os
import struct

from .client import MetaError

FT_NVRAM_BACKUP = 94
FT_NVRAM_RESTORE = 96
STAGE_BEGIN = 0x01
STAGE_WRITE = 0x02
STAGE_EOF = 0x04
STAGE_MASK = STAGE_BEGIN | STAGE_WRITE | STAGE_EOF
NVRAM_PEER_CHUNK = 2000
NVRAM_FILE_IDS = (0, 1)
NVRAM_FILE_NAMES = {0: "nvram_backup_0.bin", 1: "nvram_backup_1.bin"}
MAX_FILE_SIZE = 0xFFFFFFFF


class NvramError(MetaError):
    pass


def _need(cnf, minimum, label):
    if len(cnf.raw) < minimum:
        raise NvramError("%s response too short: %d < %d" % (label, len(cnf.raw), minimum))


def _backup_paths(directory):
    root = os.path.abspath(os.fspath(directory))
    return root, {
        file_id: os.path.join(root, NVRAM_FILE_NAMES[file_id])
        for file_id in NVRAM_FILE_IDS
    }


def nvram_backup(client, directory, progress=None, overwrite=False):
    root, outputs = _backup_paths(directory)
    os.makedirs(root, exist_ok=True)
    temporary = {file_id: path + ".part" for file_id, path in outputs.items()}
    for file_id in NVRAM_FILE_IDS:
        if os.path.exists(outputs[file_id]) and not overwrite:
            raise NvramError("backup destination already exists: %s" % outputs[file_id])
        if os.path.exists(temporary[file_id]) and not overwrite:
            raise NvramError("partial backup already exists: %s" % temporary[file_id])

    request = bytes(1024) + struct.pack("<ii", 0, 0)
    token = client.send(FT_NVRAM_BACKUP, request)
    handles = {}
    sizes = {file_id: 0 for file_id in NVRAM_FILE_IDS}
    digests = {file_id: hashlib.sha256() for file_id in NVRAM_FILE_IDS}
    started = set()
    finished = set()
    declared_sizes = {file_id: None for file_id in NVRAM_FILE_IDS}
    timeout = max(float(client.timeout), 60.0)
    total_received = 0

    try:
        while finished != set(NVRAM_FILE_IDS):
            cnf = client.recv(FT_NVRAM_BACKUP, token, timeout=timeout)
            _need(cnf, 13, "nvram backup")
            file_size = cnf.u32(4)
            file_id = cnf.u8(8)
            stage = cnf.u8(9)
            status = cnf.u8(12)

            if file_id not in NVRAM_FILE_IDS:
                raise NvramError("unexpected NVRAM backup file ID: %r" % file_id)
            if status != 0:
                raise NvramError("backup failed: file_ID=%d stage=0x%02X status=%d" % (file_id, stage, status))
            if stage & ~STAGE_MASK:
                raise NvramError("invalid NVRAM backup stage: 0x%02X" % stage)
            if file_id in finished:
                raise NvramError("received data after EOF for NVRAM file ID %d" % file_id)
            if file_id not in started:
                if not stage & STAGE_BEGIN:
                    raise NvramError("NVRAM file ID %d did not begin with BEGIN" % file_id)
                started.add(file_id)
                handles[file_id] = open(temporary[file_id], "wb")
            elif stage & STAGE_BEGIN:
                raise NvramError("duplicate BEGIN for NVRAM file ID %d" % file_id)

            if file_size:
                previous = declared_sizes[file_id]
                if previous is not None and previous != file_size:
                    raise NvramError("inconsistent NVRAM file size for ID %d" % file_id)
                declared_sizes[file_id] = file_size

            data = bytes(cnf.peer)
            if data:
                handles[file_id].write(data)
                digests[file_id].update(data)
                sizes[file_id] += len(data)
                total_received += len(data)
                if sizes[file_id] > MAX_FILE_SIZE:
                    raise NvramError("NVRAM backup file exceeds the 32-bit size limit")
                if progress:
                    progress(total_received, None)

            if stage & STAGE_EOF:
                expected = declared_sizes[file_id]
                if expected is not None and sizes[file_id] != expected:
                    raise NvramError("NVRAM file ID %d size mismatch: received %d / declared %d" % (file_id, sizes[file_id], expected))
                handles[file_id].flush()
                os.fsync(handles[file_id].fileno())
                handles[file_id].close()
                finished.add(file_id)
            elif not (stage & (STAGE_BEGIN | STAGE_WRITE)):
                raise NvramError("NVRAM file ID %d has no valid transfer stage" % file_id)
    finally:
        for handle in handles.values():
            if not handle.closed:
                handle.close()

    for file_id in NVRAM_FILE_IDS:
        if file_id not in finished or not os.path.isfile(temporary[file_id]):
            raise NvramError("NVRAM backup is incomplete: file_ID=%d" % file_id)
    for file_id in NVRAM_FILE_IDS:
        os.replace(temporary[file_id], outputs[file_id])

    files = []
    for file_id in NVRAM_FILE_IDS:
        files.append({
            "file_id": file_id,
            "name": "AllMap" if file_id == 0 else "AllFile",
            "path": outputs[file_id],
            "bytes": sizes[file_id],
            "sha256": digests[file_id].hexdigest(),
        })
    return {"directory": root, "files": files, "bytes": total_received}


def _restore_sources(directory):
    root, paths = _backup_paths(directory)
    sources = []
    total = 0
    for file_id in NVRAM_FILE_IDS:
        path = paths[file_id]
        if not os.path.isfile(path):
            raise NvramError("required backup file is missing: %s" % path)
        size = os.path.getsize(path)
        if size > MAX_FILE_SIZE:
            raise NvramError("NVRAM restore file exceeds the 32-bit size limit: %s" % path)
        sources.append((file_id, path, size))
        total += size
    return root, sources, total


def nvram_restore(client, directory, progress=None):
    root, sources, total = _restore_sources(directory)
    sent_total = 0
    results = []
    for file_id, path, size in sources:
        sent = 0
        first = True
        digest = hashlib.sha256()
        with open(path, "rb") as handle:
            while first or sent < size:
                remaining = size - sent
                chunk = handle.read(min(NVRAM_PEER_CHUNK, remaining)) if remaining else b""
                if remaining and not chunk:
                    raise NvramError("local backup file was truncated while reading: %s" % path)
                sent += len(chunk)
                last = sent >= size
                if last and handle.read(1):
                    raise NvramError("local backup file changed while restoring: %s" % path)
                if first and last:
                    stage = STAGE_BEGIN | STAGE_EOF
                elif first:
                    stage = STAGE_BEGIN
                elif last:
                    stage = STAGE_EOF
                else:
                    stage = STAGE_WRITE
                body = struct.pack("<IBBxx", size if last else 0, file_id, stage)
                try:
                    cnf = client.call(FT_NVRAM_RESTORE, body, peer=chunk, timeout=max(float(client.timeout), 60.0))
                except Exception as exc:
                    raise NvramError("NVRAM restore communication failed at file_ID=%d offset=%d; device data may be partially restored: %s" % (file_id, sent - len(chunk), exc)) from exc
                _need(cnf, 5, "nvram restore")
                if cnf.u8(4) != 0:
                    raise NvramError("NVRAM restore rejected: file_ID=%d offset=%d status=%d; device data may be partially restored" % (file_id, sent - len(chunk), cnf.u8(4)))
                digest.update(chunk)
                sent_total += len(chunk)
                if progress:
                    progress(sent_total, total)
                first = False
                if last:
                    break
                if not chunk:
                    raise NvramError("NVRAM restore made no progress for file_ID=%d" % file_id)
        if sent != size:
            raise NvramError("NVRAM restore size mismatch for file_ID=%d: sent %d / expected %d" % (file_id, sent, size))
        results.append({
            "file_id": file_id,
            "name": "AllMap" if file_id == 0 else "AllFile",
            "path": path,
            "bytes": size,
            "sha256": digest.hexdigest(),
        })
    return {"directory": root, "files": results, "bytes": sent_total}
