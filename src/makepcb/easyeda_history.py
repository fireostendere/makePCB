"""The saved history of an EasyEDA Pro 4 project database (.eprj2).

Editor 4 keeps a project as a chain of saves: each entry of `project_history_<branch>` names the one before
it, and its records lie in `history_data`, gzipped and closed with AES-128-GCM under the key the entry itself
holds. The first save is `<entry>`, further saves of the same minute are `<entry>-1`, `<entry>-2`... The
`documents` table is what the project was before its first such save: once a branch has an entry the editor
neither reads nor updates it.
"""

from __future__ import annotations

import base64
import gzip
import sqlite3
import struct
import zlib

TAG = 16


def _tables() -> tuple[list[int], list[list[int]]]:
    sbox, p, q = [0] * 256, 1, 1
    while True:  # p runs over the field's powers of 3, q over their inverses
        p ^= (p << 1) & 0xFF ^ (0x1B if p & 0x80 else 0)
        for shift in (1, 2, 4):
            q ^= (q << shift) & 0xFF
        q ^= 0x09 if q & 0x80 else 0
        sbox[p] = (q ^ (q << 1 | q >> 7) ^ (q << 2 | q >> 6) ^ (q << 3 | q >> 5) ^ (q << 4 | q >> 4)) & 0xFF ^ 0x63
        if p == 1:
            break
    sbox[0] = 0x63
    first = []
    for s in sbox:
        two = (s << 1) & 0xFF ^ (0x1B if s & 0x80 else 0)
        first.append(two << 24 | s << 16 | s << 8 | two ^ s)
    return sbox, [first] + [[t >> n | (t << 32 - n) & 0xFFFFFFFF for t in first] for n in (8, 16, 24)]


SBOX, ROUND = _tables()


class Gcm:
    """AES-128-GCM (FIPS 197, SP 800-38D) for a nonce of any length, no associated data."""

    def __init__(self, key: bytes) -> None:
        if len(key) != 16:
            raise ValueError("the key of a history entry is not 16 bytes")
        words, rcon = list(struct.unpack(">4I", key)), 1
        for i in range(4, 44):
            t = words[-1]
            if i % 4 == 0:
                t = (t << 8 | t >> 24) & 0xFFFFFFFF
                t = SBOX[t >> 24] << 24 | SBOX[t >> 16 & 255] << 16 | SBOX[t >> 8 & 255] << 8 | SBOX[t & 255]
                t ^= rcon << 24
                rcon = (rcon << 1) ^ (0x11B if rcon & 0x80 else 0)
            words.append(words[i - 4] ^ t)
        self.keys = words
        h = int.from_bytes(self._block(0, 0, 0, 0), "big")
        powers = []
        for _ in range(128):  # h, h*x, h*x^2... in the field's reflected bit order
            powers.append(h)
            h = h >> 1 ^ (0xE1 << 120 if h & 1 else 0)
        self.product = []  # [byte place][byte value] -> its product with h
        for place in range(16):
            row = [0] * 256
            for bit in range(8):
                row[0x80 >> bit] = powers[8 * place + bit]
            for value in range(256):
                low = value & -value
                if value != low:
                    row[value] = row[value ^ low] ^ row[low]
            self.product.append(row)

    def _block(self, a: int, b: int, c: int, d: int) -> bytes:
        k, (t0, t1, t2, t3), s = self.keys, ROUND, SBOX
        a, b, c, d = a ^ k[0], b ^ k[1], c ^ k[2], d ^ k[3]
        for i in range(4, 40, 4):
            a, b, c, d = (t0[a >> 24] ^ t1[b >> 16 & 255] ^ t2[c >> 8 & 255] ^ t3[d & 255] ^ k[i],
                          t0[b >> 24] ^ t1[c >> 16 & 255] ^ t2[d >> 8 & 255] ^ t3[a & 255] ^ k[i + 1],
                          t0[c >> 24] ^ t1[d >> 16 & 255] ^ t2[a >> 8 & 255] ^ t3[b & 255] ^ k[i + 2],
                          t0[d >> 24] ^ t1[a >> 16 & 255] ^ t2[b >> 8 & 255] ^ t3[c & 255] ^ k[i + 3])
        return struct.pack(
            ">4I",
            (s[a >> 24] << 24 | s[b >> 16 & 255] << 16 | s[c >> 8 & 255] << 8 | s[d & 255]) ^ k[40],
            (s[b >> 24] << 24 | s[c >> 16 & 255] << 16 | s[d >> 8 & 255] << 8 | s[a & 255]) ^ k[41],
            (s[c >> 24] << 24 | s[d >> 16 & 255] << 16 | s[a >> 8 & 255] << 8 | s[b & 255]) ^ k[42],
            (s[d >> 24] << 24 | s[a >> 16 & 255] << 16 | s[b >> 8 & 255] << 8 | s[c & 255]) ^ k[43])

    def _hash(self, data: bytes) -> int:
        y, product = 0, self.product
        for i in range(0, len(data), 16):
            mixed = (y ^ int.from_bytes(data[i:i + 16].ljust(16, b"\0"), "big")).to_bytes(16, "big")
            y = 0
            for row, value in zip(product, mixed):
                y ^= row[value]
        return y

    def _start(self, nonce: bytes) -> bytes:
        if len(nonce) == 12:
            return nonce + b"\0\0\0\1"
        padded = nonce + bytes(-len(nonce) % 16)
        return self._hash(padded + struct.pack(">QQ", 0, 8 * len(nonce))).to_bytes(16, "big")

    def _stream(self, start: bytes, data: bytes) -> bytes:
        a, b, c, d = struct.unpack(">4I", start)
        pad = b"".join(self._block(a, b, c, (d + i) & 0xFFFFFFFF) for i in range(1, (len(data) + 15) // 16 + 1))
        return (int.from_bytes(data, "big") ^ int.from_bytes(pad[:len(data)], "big")).to_bytes(len(data), "big")

    def _tag(self, start: bytes, closed: bytes) -> bytes:
        padded = closed + bytes(-len(closed) % 16)
        mark = self._hash(padded + struct.pack(">QQ", 0, 8 * len(closed)))
        return (mark ^ int.from_bytes(self._block(*struct.unpack(">4I", start)), "big")).to_bytes(16, "big")

    def encrypt(self, nonce: bytes, data: bytes) -> bytes:
        start = self._start(nonce)
        closed = self._stream(start, data)
        return closed + self._tag(start, closed)

    def decrypt(self, nonce: bytes, data: bytes) -> bytes:
        closed, tag = data[:-TAG], data[-TAG:]
        start = self._start(nonce)
        if len(data) < TAG or self._tag(start, closed) != tag:
            raise ValueError("a history entry does not open with its own key: the project file is damaged")
        return self._stream(start, closed)


def _branch(db: sqlite3.Connection) -> tuple[str, str] | None:
    """(id, newest entry) of the branch the project is open on; None while the project has no saved history."""
    if not db.execute("select 1 from sqlite_master where name = 'branches'").fetchone():
        return None
    rows = db.execute("select uuid, history_uuid, node from branches").fetchall()
    current = (db.execute("select branch_uuid from projects").fetchone() or (None,))[0]
    # the project names its branch; one that does not has a single branch that is no mere node of the tree
    mine = [r for r in rows if r[0] == current or not current and not r[2]]
    if len(mine) > 1:
        raise ValueError(f"the project has {len(mine)} branches and does not say which one is current")
    if mine and mine[0][1]:
        return mine[0][0], mine[0][1]
    if db.execute("select 1 from history_data limit 1").fetchone():  # `documents` would be out of date
        raise ValueError("the project has a saved history, but not on its current branch: open and save it in EasyEDA Pro")
    return None


def _table(branch: str) -> str:
    name = "project_history_" + branch.replace("-", "_")
    if not name.replace("_", "").isalnum():
        raise ValueError(f"the project's branch has an unexpected id {branch!r}")
    return name


def read(db: sqlite3.Connection) -> str | None:
    """Every record saved on the current branch, oldest first, as one stream; None when nothing was."""
    branch = _branch(db)
    if branch is None:
        return None
    entries = {r[0]: r[1:] for r in db.execute(f"select uuid, key, parent, snapshot, num from {_table(branch[0])}")}
    texts: list[str] = []
    at: str | None = branch[1]
    seen: set[str] = set()

    def piece(gcm: Gcm, uuid: str, nonce: str) -> str:
        row = db.execute("select dataStr from history_data where uuid = ?", (uuid,)).fetchone()
        if row is None:
            raise ValueError(f"the project's history lacks the save {uuid}: open and save the project in EasyEDA Pro")
        try:
            return gzip.decompress(gcm.decrypt(bytes.fromhex(nonce), base64.b64decode(row[0]))).decode("utf-8")
        except (OSError, EOFError, zlib.error, UnicodeError) as error:
            raise ValueError(f"the save {uuid} of the project's history is damaged: {error}") from error

    while at:
        if at in seen or at not in entries:
            raise ValueError(f"the project's history is broken at {at}: open and save the project in EasyEDA Pro")
        seen.add(at)
        key, parent, snapshot, count = entries[at]
        gcm = Gcm(bytes.fromhex(key))
        texts[:0] = [piece(gcm, at if n == 0 else f"{at}-{n}", at) for n in range((count or 0) + 1)]
        if snapshot and parent and parent not in entries:  # older saves were folded into this whole copy
            texts.insert(0, piece(gcm, snapshot, snapshot))
            break
        at = parent
    return "\n".join(texts)


def append(db: sqlite3.Connection, text: str, entry: str, key: bytes) -> None:
    """Save `text` as the newest entry of the current branch, the way the editor does."""
    branch = _branch(db)
    if branch is None:
        raise ValueError("the project has no saved history to add to")
    data = base64.b64encode(Gcm(key).encrypt(bytes.fromhex(entry), gzip.compress(text.encode("utf-8")))).decode("ascii")
    db.execute("insert into history_data (uuid, history_uuid, dataStr) values (?, ?, ?)", (entry, entry, data))
    db.execute(f"insert into {_table(branch[0])} (uuid, parent, snapshot, key) values (?, ?, null, ?)",
               (entry, branch[1], key.hex()))
    db.execute("update branches set history_uuid = ? where uuid = ?", (entry, branch[0]))
