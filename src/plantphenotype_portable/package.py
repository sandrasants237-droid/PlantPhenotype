"""ZIP structure and manifest checks only; not a measurement verifier."""
from hashlib import sha256
from io import BytesIO
import os
from pathlib import Path
import stat
import struct
import tempfile
import zipfile
import zlib

from .contracts import (FORMAT, VERSION, MAX_ARCHIVE_BYTES, MAX_MEMBER_BYTES,
                        MAX_MEMBERS, PortableError, fail, integer, keys, loads, safe_path)


def _directory_offset(raw, max_members):
    if not raw.startswith(b"PK\x03\x04"):
        fail("PORTABLE_ZIP", "Archive must start with a normal local header")
    end = -1
    for at in range(len(raw) - 22, max(-1, len(raw) - 65558), -1):
        if raw[at:at+4] == b"PK\x05\x06" and at + 22 + struct.unpack_from("<H", raw, at+20)[0] == len(raw):
            end = at
            break
    if end < 0:
        fail("PORTABLE_ZIP", "Missing exact ZIP end record")
    disk, central_disk, disk_count, count, central_size, central_offset = struct.unpack_from("<4H2I", raw, end+4)
    if disk or central_disk or disk_count != count or count > max_members or central_offset + central_size != end:
        fail("PORTABLE_ZIP", "Split, ZIP64, prefixed or malformed ZIP is not supported")
    return central_offset, count


def _check_local_members(raw, infos, central_offset):
    """Require one contiguous, exact central/local view, including descriptors."""
    ordered = sorted(infos, key=lambda info: info.header_offset)
    cursor = 0
    for index, info in enumerate(ordered):
        if info.header_offset != cursor or raw[cursor:cursor+4] != b"PK\x03\x04":
            fail("PORTABLE_ZIP", "Unlisted, overlapping or discontinuous local ZIP entry")
        signature, version, flags, method, mtime, mdate, crc, compressed, size, name_length, extra_length = struct.unpack_from("<I5H3I2H", raw, cursor)
        if flags & ~0x80e or flags != info.flag_bits or method != info.compress_type:
            fail("PORTABLE_ZIP", "Local/central ZIP flags or method differ")
        name = raw[cursor+30:cursor+30+name_length]
        if name != info.filename.encode("ascii"):
            fail("PORTABLE_ZIP", "Local/central ZIP names differ")
        data_end = cursor + 30 + name_length + extra_length + info.compress_size
        next_offset = ordered[index+1].header_offset if index+1 < len(ordered) else central_offset
        if data_end > next_offset:
            fail("PORTABLE_ZIP", "ZIP member overlaps next record")
        if flags & 8:
            length = next_offset - data_end
            if length == 16 and raw[data_end:data_end+4] == b"PK\x07\x08":
                descriptor = struct.unpack_from("<3I", raw, data_end+4)
            elif length == 12:
                descriptor = struct.unpack_from("<3I", raw, data_end)
            else:
                fail("PORTABLE_ZIP", "Invalid or unlisted ZIP data descriptor")
            if descriptor != (info.CRC, info.compress_size, info.file_size):
                fail("PORTABLE_ZIP", "ZIP descriptor disagrees with central directory")
        elif data_end != next_offset or (crc, compressed, size) != (info.CRC, info.compress_size, info.file_size):
            fail("PORTABLE_ZIP", "Local/central CRC, sizes or membership differ")
        cursor = next_offset
    if cursor != central_offset:
        fail("PORTABLE_ZIP", "Local/central ZIP membership differs")


def _zip_members(raw):
    if type(raw) is not bytes or not 0 < len(raw) <= MAX_ARCHIVE_BYTES:
        fail("PORTABLE_RESOURCE", "Archive is empty or exceeds 128 MiB")
    try:
        central_offset, count = _directory_offset(raw, MAX_MEMBERS)
        with zipfile.ZipFile(BytesIO(raw)) as archive:
            infos = archive.infolist()
            if not 6 <= len(infos) <= MAX_MEMBERS or len(infos) != count:
                fail("PORTABLE_RESOURCE", "Archive member count outside bounds")
            _check_local_members(raw, infos, central_offset)
            seen, total, files = set(), 0, {}
            for info in infos:
                name = safe_path(info.filename)
                mode = info.external_attr >> 16
                if (info.is_dir() or info.flag_bits & 1 or (mode and stat.S_IFMT(mode) not in (0, stat.S_IFREG))
                        or info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)):
                    fail("PORTABLE_ZIP_TYPE", "Directories, symlinks, encryption and exotic compression forbidden")
                if name.casefold() in seen:
                    fail("PORTABLE_DUPLICATE_PATH", "Duplicate or case-colliding ZIP member")
                seen.add(name.casefold())
                total += info.file_size
                if not 0 < info.file_size <= MAX_MEMBER_BYTES or total > MAX_ARCHIVE_BYTES:
                    fail("PORTABLE_RESOURCE", "Expanded ZIP size limit exceeded")
                with archive.open(info) as stream:
                    value = stream.read(MAX_MEMBER_BYTES + 1)
                if len(value) != info.file_size or len(value) > MAX_MEMBER_BYTES:
                    fail("PORTABLE_RESOURCE", "ZIP declared and expanded size differ")
                files[name] = value
            raw_manifest = files.pop("manifest.json", None)
            if raw_manifest is None or len(raw_manifest) > 1024 * 1024:
                fail("PORTABLE_MANIFEST", "Missing or oversized manifest")
            manifest = loads(raw_manifest)
            keys(manifest, "format schema_version privacy files", "manifest")
            if manifest["format"] != FORMAT or manifest["schema_version"] != VERSION:
                fail("PORTABLE_VERSION", "Unknown format or schema version")
            if manifest["privacy"] != "private":
                fail("PORTABLE_PRIVACY", "This schema is private and cannot be labelled a sharing package")
            if type(manifest["files"]) is not list or len(manifest["files"]) != len(files):
                fail("PORTABLE_MANIFEST", "Manifest count differs from members")
            manifest_names = set()
            for item in manifest["files"]:
                keys(item, "path bytes sha256", "manifest.files[]")
                name = safe_path(item["path"])
                integer(item["bytes"], "manifest bytes", 1, MAX_MEMBER_BYTES)
                if name in manifest_names or name not in files:
                    fail("PORTABLE_MANIFEST", "Manifest member duplicate or absent")
                manifest_names.add(name)
                if item["bytes"] != len(files[name]) or item["sha256"] != sha256(files[name]).hexdigest():
                    fail("PORTABLE_HASH", "Manifest size or SHA-256 mismatch")
            if manifest_names != set(files):
                fail("PORTABLE_MANIFEST", "Unlisted members")
            return files
    except PortableError:
        raise
    except (zipfile.BadZipFile, zlib.error, struct.error, OSError, RuntimeError, EOFError, ValueError, NotImplementedError) as exc:
        raise PortableError("PORTABLE_ZIP", "Corrupt or unsupported ZIP") from exc


def publish_bytes(path, raw):
    """Exclusive publication; existing files and symlinks are never replaced."""
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists() or destination.is_symlink():
        fail("PORTABLE_EXISTS", "Output already exists")
    descriptor, name = tempfile.mkstemp(prefix=".portable-", dir=destination.parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(name, destination)
    except FileExistsError as exc:
        raise PortableError("PORTABLE_EXISTS", "Output appeared during publication") from exc
    finally:
        Path(name).unlink(missing_ok=True)
    return str(destination)
