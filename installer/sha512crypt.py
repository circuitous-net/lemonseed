"""SHA-512 crypt ($6$) for the installer: seed a console credential's hash.

Vendored verbatim from ``control-plane/hardware_password.py`` (which pins its
known answers against ``openssl passwd -6`` in ``test_hardware_password.py``):
the appliance and installer Pythons no longer ship the stdlib ``crypt``
module, and shelling out to ``openssl passwd`` would put the plaintext into a
process argument. The CP's adoption path computes the identical hash, so a
hash written here is byte-compatible with what ``root-password-hash``
consumes.
"""
from __future__ import annotations

import hashlib
import os
from typing import Any

# crypt's base64 variant: LSB-first bit packing over this alphabet (crypt(5)).
_B64_CHARS = "./0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
_SHA512_CRYPT_ROUNDS = 5000


def _encode_digest(result: bytes) -> str:
    """crypt(5)'s byte permutation over the 64-byte digest, base64'd in
    24-bit groups LSB-first (the ``b64_from_24bit`` calls of the reference
    implementation), 86 characters total."""
    groups = (
        (0, 21, 42), (22, 43, 1), (44, 2, 23), (3, 24, 45),
        (25, 46, 4), (47, 5, 26), (6, 27, 48), (28, 49, 7),
        (50, 8, 29), (9, 30, 51), (31, 52, 10), (53, 11, 32),
        (12, 33, 54), (34, 55, 13), (56, 14, 35), (15, 36, 57),
        (37, 58, 16), (59, 17, 38), (18, 39, 60), (40, 61, 19),
        (62, 20, 41),
    )
    out: list[str] = []
    for b2, b1, b0 in groups:
        w = (result[b2] << 16) | (result[b1] << 8) | result[b0]
        for _ in range(4):
            out.append(_B64_CHARS[w & 0x3F])
            w >>= 6
    # The final 2 characters encode the last byte alone.
    w = result[63]
    for _ in range(2):
        out.append(_B64_CHARS[w & 0x3F])
        w >>= 6
    return "".join(out)


def sha512_crypt(password: str, salt: str, rounds: int = _SHA512_CRYPT_ROUNDS) -> str:
    """The ``$6$`` (SHA-512 crypt) hash of *password* under *salt*.

    A faithful port of Drepper's sha512-crypt (libxcrypt
    ``crypt-sha512.c``, public domain).
    """
    pw = password.encode("utf-8")
    slt = salt.encode("utf-8")
    rounds = max(1000, min(rounds, 999999999))

    # Alternate sum: SHA512(phrase + salt + phrase).
    alt = hashlib.sha512(pw + slt + pw).digest()

    ctx = hashlib.sha512(pw + slt)
    remaining = len(pw)
    while remaining >= 64:
        ctx.update(alt)
        remaining -= 64
    ctx.update(alt[:remaining])

    # Binary representation of len(phrase): every 1 adds the alternate sum,
    # every 0 the phrase.
    remaining = len(pw)
    while remaining > 0:
        if remaining & 1:
            ctx.update(alt)
        else:
            ctx.update(pw)
        remaining >>= 1
    result = ctx.digest()

    p_ctx = hashlib.sha512()
    for _ in range(len(pw)):
        p_ctx.update(pw)
    p_bytes = p_ctx.digest()

    s_ctx = hashlib.sha512()
    for _ in range(16 + result[0]):
        s_ctx.update(slt)
    s_bytes = s_ctx.digest()

    def recycled(block: bytes, length: int, sink: Any) -> None:
        while length >= 64:
            sink(block)
            length -= 64
        if length:
            sink(block[:length])

    for i in range(rounds):
        ctx = hashlib.sha512()
        if i & 1:
            recycled(p_bytes, len(pw), ctx.update)
        else:
            ctx.update(result)
        if i % 3 != 0:
            recycled(s_bytes, len(slt), ctx.update)
        if i % 7 != 0:
            recycled(p_bytes, len(pw), ctx.update)
        if i & 1:
            ctx.update(result)
        else:
            recycled(p_bytes, len(pw), ctx.update)
        result = ctx.digest()

    prefix = f"$6${salt}$"
    if rounds != _SHA512_CRYPT_ROUNDS:
        prefix = f"$6$rounds={rounds}${salt}$"
    return prefix + _encode_digest(result)


def new_salt(length: int = 16) -> str:
    """A random crypt salt from the alphabet crypt(5) allows (never ':' or '$')."""
    chars = []
    for b in os.urandom(length):
        chars.append(_B64_CHARS[b % len(_B64_CHARS)])
    return "".join(chars)


def hash_password(password: str) -> str:
    """A self-describing ``$6$`` line for /etc/shadow or hashedPasswordFile."""
    return sha512_crypt(password, new_salt())
