"""Write one file into a FAT16/FAT32 image in place (for a COPY of an SD card).

usage: fatput.py [--replace] IMAGE DEST_PATH SRC_FILE

DEST_PATH's folder must already exist (found case-insensitively); the file
must not exist yet, unless --replace is given: then the old file's directory
entries are marked deleted and its clusters freed first. Allocates free clusters, writes the data, adds an LFN +
8.3 directory entry, updates every FAT copy and (FAT32) the FSInfo sector,
then reads the file back with fatls.py's reader and compares SHA-256.
Refuses paths under the Brawl Online install folders.
"""
import datetime
import hashlib
import importlib.util
import os
import struct
import sys

sys.dont_write_bytecode = True
HERE = os.path.dirname(os.path.abspath(__file__))
_spec = importlib.util.spec_from_file_location("fatls", os.path.join(HERE, "fatls.py"))
fatls = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fatls)

ATTR_ARCHIVE, ATTR_LFN = 0x20, 0x0F


def lfn_checksum(short):
    s = 0
    for c in short:
        s = (((s & 1) << 7) + (s >> 1) + c) & 0xFF
    return s


class Writer(fatls.Fat):
    def __init__(self, path):
        super().__init__(path)
        self.f.close()
        self.f = open(path, "r+b")
        self.fat = bytearray(self.fat)
        bs = self._read(0, 512)
        total = struct.unpack_from("<H", bs, 19)[0] or struct.unpack_from("<I", bs, 32)[0]
        nclus = (total * self.bps - self.datastart) // self.csize
        per = 4 if self.fat32 else 2
        self.limit = min(nclus + 2, len(self.fat) // per)  # first invalid cluster number
        self.fsinfo = struct.unpack_from("<H", bs, 48)[0] if self.fat32 else 0
        self.eoc = 0x0FFFFFFF if self.fat32 else 0xFFFF

    def _write(self, off, data):
        self.f.seek(self.base + off)
        self.f.write(data)

    def _set(self, c, v):
        if self.fat32:
            old = struct.unpack_from("<I", self.fat, c * 4)[0]
            struct.pack_into("<I", self.fat, c * 4, (old & 0xF0000000) | (v & 0x0FFFFFFF))
        else:
            struct.pack_into("<H", self.fat, c * 2, v & 0xFFFF)

    def coff(self, c):
        return self.datastart + (c - 2) * self.csize

    def free_clusters(self, n):
        got = []
        for c in range(2, self.limit):
            if self._next(c) == 0:
                got.append(c)
                if len(got) == n:
                    return got
        raise IOError("image full")

    def dir_slots(self, clus):
        """(disk offset, entry bytes) of every slot in directory `clus`."""
        if clus == 0 and not self.fat32:
            raw = self._read(self.rootstart, self.rootsecs * self.bps)
            return [(self.rootstart + i, raw[i:i + 32]) for i in range(0, len(raw), 32)]
        out = []
        for cl in self._chain(clus if clus else self.rootclus):
            raw = self._read(self.coff(cl), self.csize)
            out += [(self.coff(cl) + i, raw[i:i + 32]) for i in range(0, self.csize, 32)]
        return out

    def short_name(self, slots, name):
        base, _, ext = name.upper().rpartition(".")
        if not base:
            base, ext = ext, ""
        keep = lambda s: "".join(ch for ch in s if ch.isascii() and (ch.isalnum() or ch in "$%'-_@~`!(){}^#&"))
        base, ext = keep(base), keep(ext)[:3]
        taken = {bytes(e[0:11]) for _, e in slots if e[0] not in (0, 0xE5) and e[11] != ATTR_LFN}
        for i in range(1, 100):
            tail = f"~{i}"
            s = (base[:8 - len(tail)] + tail).ljust(8).encode() + ext.ljust(3).encode()
            if s not in taken:
                return s
        raise IOError("no free short name")

    def remove(self, path):
        """Delete one file: mark its long-name and 8.3 entries 0xE5, free its chain."""
        folder, _, name = path.replace("\\", "/").rpartition("/")
        clus, isdir, _ = self.find(folder)
        if not isdir:
            raise NotADirectoryError(folder)
        pending, parts = [], []
        for off, e in self.dir_slots(clus):
            if e[0] == 0:
                break
            if e[0] == 0xE5:
                pending, parts = [], []
                continue
            if e[11] == ATTR_LFN:
                pending.append(off)
                parts.append((e[0] & 0x3F, bytes(e[1:11]) + bytes(e[14:26]) + bytes(e[28:32])))
                continue
            longname = b"".join(p for _, p in sorted(parts)).decode("utf-16-le").split(chr(0))[0]
            b8, x3 = bytes(e[0:8]).decode("latin-1").rstrip(), bytes(e[8:11]).decode("latin-1").rstrip()
            short = b8 + ("." + x3 if x3 else "")
            if name.lower() in (longname.lower(), short.lower()):
                if e[11] & 0x10:
                    raise IsADirectoryError(path)
                first = struct.unpack_from("<H", e, 26)[0] | ((struct.unpack_from("<H", e, 20)[0] << 16) if self.fat32 else 0)
                chain = list(self._chain(first)) if first >= 2 else []
                for o in pending + [off]:
                    self._write(o, bytes([0xE5]))
                for c in chain:
                    self._set(c, 0)
                return len(chain)
            pending, parts = [], []
        raise FileNotFoundError(path)

    def put(self, path, data):
        folder, _, name = path.replace("\\", "/").rpartition("/")
        clus, isdir, _ = self.find(folder)
        if not isdir:
            raise NotADirectoryError(folder)
        if any(n.lower() == name.lower() for n, *_ in self.listdir(clus)):
            raise FileExistsError(path)
        slots = self.dir_slots(clus)
        short = self.short_name(slots, name)
        units = name.encode("utf-16-le")
        chars = [units[i:i + 2] for i in range(0, len(units), 2)]
        if len(chars) % 13:
            chars.append(b"\x00\x00")
        while len(chars) % 13:
            chars.append(b"\xff\xff")
        parts = [chars[i:i + 13] for i in range(0, len(chars), 13)]
        need = len(parts) + 1
        # a run of `need` consecutive free/deleted slots, before the end marker counts too
        run, end_seen = [], False
        for off, e in slots:
            if e[0] == 0:
                end_seen = True
            if e[0] in (0, 0xE5):
                run = run + [off] if run and off == run[-1] + 32 else [off]
                if len(run) == need:
                    break
            else:
                if end_seen:
                    raise IOError("entry after end marker")
                run = []
        if len(run) < need:
            raise IOError("directory has no room (growing not implemented)")
        # if we consume the end-of-directory marker, the slot after must stay 0 (it is, or is in a later cluster)
        n = (len(data) + self.csize - 1) // self.csize
        clusters = self.free_clusters(n) if n else []
        for i, c in enumerate(clusters):
            chunk = data[i * self.csize:(i + 1) * self.csize]
            self._write(self.coff(c), chunk + bytes(self.csize - len(chunk)))
            self._set(c, clusters[i + 1] if i + 1 < n else self.eoc)
        first = clusters[0] if clusters else 0
        csum = lfn_checksum(short)
        for k, part in enumerate(reversed(parts)):
            e = bytearray(32)
            e[0] = (len(parts) - k) | (0x40 if k == 0 else 0)
            e[1:11] = b"".join(part[0:5])
            e[11] = ATTR_LFN
            e[13] = csum
            e[14:26] = b"".join(part[5:11])
            e[28:32] = b"".join(part[11:13])
            self._write(run[k], bytes(e))
        now = datetime.datetime.now()
        d = ((now.year - 1980) << 9) | (now.month << 5) | now.day
        t = (now.hour << 11) | (now.minute << 5) | (now.second // 2)
        e = bytearray(32)
        e[0:11] = short
        e[11] = ATTR_ARCHIVE
        struct.pack_into("<HHH", e, 14, t, d, d)  # create time, create date, access date
        struct.pack_into("<H", e, 20, first >> 16 if self.fat32 else 0)
        struct.pack_into("<HH", e, 22, t, d)
        struct.pack_into("<H", e, 26, first & 0xFFFF)
        struct.pack_into("<I", e, 28, len(data))
        self._write(run[-1], bytes(e))
        # all FAT copies
        for k in range(self.nfats):
            self._write(self.fatstart + k * self.fatsz * self.bps, bytes(self.fat))
        if self.fat32 and 0 < self.fsinfo < 0xFFFF:
            sec = bytearray(self._read(self.fsinfo * self.bps, 512))
            if sec[0:4] == b"RRaA" and sec[484:488] == b"rrAa":
                free = sum(1 for c in range(2, self.limit) if self._next(c) == 0)
                nxt = clusters[-1] + 1 if clusters else struct.unpack_from("<I", sec, 492)[0]
                struct.pack_into("<II", sec, 488, free, nxt)
                self._write(self.fsinfo * self.bps, bytes(sec))
        self.f.flush()
        os.fsync(self.f.fileno())
        return short, clusters

    def close(self):
        self.f.close()


def main():
    args = [a for a in sys.argv[1:] if a != "--replace"]
    replace = "--replace" in sys.argv[1:]
    img, dest, src = args[0], args[1], args[2]
    low = os.path.normcase(os.path.abspath(img))
    for bad in (os.path.expandvars(r"%APPDATA%\Brawl Online"), os.path.expandvars(r"%LOCALAPPDATA%\Programs\Brawl Online")):
        if low.startswith(os.path.normcase(os.path.abspath(bad))):
            raise SystemExit(f"refusing to write under {bad}")
    data = open(src, "rb").read()
    w = Writer(img)
    print(f"FAT{'32' if w.fat32 else '16'}, cluster {w.csize} bytes, {w.nfats} FATs, clusters < {w.limit}")
    if replace:
        try:
            print(f"removed old {dest}: {w.remove(dest)} clusters freed")
        except FileNotFoundError:
            print(f"no old {dest} to remove")
    short, cl = w.put(dest, data)
    w.close()
    print(f"wrote {dest} ({len(data)} bytes) short name {short.decode()!r}, clusters {cl[0]}..{cl[-1]} ({len(cl)})")
    r = fatls.Fat(img)
    back = r.get(dest)
    r.f.close()
    a, b = hashlib.sha256(data).hexdigest(), hashlib.sha256(back).hexdigest()
    print(f"source  sha256 {a}\nreadback sha256 {b}\n{'MATCH' if a == b else 'MISMATCH'}")
    # every FAT copy identical
    r = fatls.Fat(img)
    copies = [r._read(r.fatstart + k * r.fatsz * r.bps, r.fatsz * r.bps) for k in range(r.nfats)]
    r.f.close()
    print("FAT copies identical:", all(c == copies[0] for c in copies))
    if a != b:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
