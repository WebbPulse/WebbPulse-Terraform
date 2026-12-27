"""Verifying a provider release's detached OpenPGP signature against the registry's public key.

GoReleaser signs a provider's `SHA256SUMS` with `gpg --detach-sign`, which writes one
version 4 signature packet over the file's bytes. Terraform checks that signature
itself at install time against the key the download endpoint serves; the registry
checks it once at ingest too, so a release signed by any other key is refused
before it is published rather than failing every `terraform init` afterwards.

Only what that needs is implemented: ASCII armor, the old and new packet headers,
version 4 RSA public keys and subkeys, and version 4 RSA binary document
signatures over SHA-256, SHA-384 or SHA-512. Anything else is refused.
"""

from __future__ import annotations

import base64
import hashlib
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

if TYPE_CHECKING:
    from collections.abc import Iterator

TWO_OCTET_LENGTH_START: Final = 192
"""The first length octet that starts a two octet length (RFC 4880 4.2.2)."""

PARTIAL_LENGTH_START: Final = 224
"""The first new format length octet that marks a partial body length."""

FIVE_OCTET_LENGTH_MARKER: Final = 255
"""The length octet that announces a four octet length after it."""

INDETERMINATE_LENGTH_TYPE: Final = 3
"""The old format length type for a packet of indeterminate length."""

PACKET_VERSION: Final = 4
"""The only key and signature packet version the verifier reads."""

V4_HEADER_LENGTH: Final = 6
"""The fixed fields at the start of a version 4 key or signature packet body."""

PUBLIC_KEY_TAG: Final = 6
PUBLIC_SUBKEY_TAG: Final = 14
SIGNATURE_TAG: Final = 2
RSA_ALGORITHMS: Final = frozenset({1, 3})
BINARY_DOCUMENT: Final = 0x00
ISSUER_SUBPACKET: Final = 16
ISSUER_FINGERPRINT_SUBPACKET: Final = 33

HASHES: Final[dict[int, type[hashes.HashAlgorithm]]] = {
    8: hashes.SHA256,
    9: hashes.SHA384,
    10: hashes.SHA512,
}


class SignatureInvalidError(Exception):
    """The signature is malformed, made by another key, or does not match the data."""


@dataclass(frozen=True, slots=True)
class RsaKey:
    """One RSA public key or subkey from a key block."""

    key_id: str
    fingerprint: str
    public_key: rsa.RSAPublicKey


def dearmor(armored: str) -> bytes:
    """The binary packets inside an ASCII armored block.

    Raises:
        SignatureInvalidError: The text is not armor.
    """
    lines = [line.strip() for line in armored.strip().splitlines()]
    try:
        start = next(index for index, line in enumerate(lines) if line.startswith("-----BEGIN PGP"))
        end = next(index for index, line in enumerate(lines) if line.startswith("-----END PGP"))
    except StopIteration as error:
        msg = "the key is not ASCII armored"
        raise SignatureInvalidError(msg) from error
    body = lines[start + 1 : end]
    while body and body[0]:
        body = body[1:]
    encoded = "".join(line for line in body if line and not line.startswith("="))
    try:
        return base64.b64decode(encoded, validate=True)
    except ValueError as error:
        msg = "the armor is not base64"
        raise SignatureInvalidError(msg) from error


def _packets(data: bytes) -> Iterator[tuple[int, bytes, bytes]]:
    """Each packet as `(tag, header, body)`.

    Raises:
        SignatureInvalidError: A header is malformed or a body is truncated.
    """
    offset = 0
    while offset < len(data):
        first = data[offset]
        if not first & 0x80:
            msg = "a packet header is malformed"
            raise SignatureInvalidError(msg)
        if first & 0x40:
            tag = first & 0x3F
            octet = data[offset + 1]
            if octet < TWO_OCTET_LENGTH_START:
                length, size = octet, 2
            elif octet < PARTIAL_LENGTH_START:
                length, size = ((octet - TWO_OCTET_LENGTH_START) << 8) + data[offset + 2] + TWO_OCTET_LENGTH_START, 3
            elif octet == FIVE_OCTET_LENGTH_MARKER:
                length, size = int.from_bytes(data[offset + 2 : offset + 6], "big"), 6
            else:
                msg = "partial body lengths are not supported"
                raise SignatureInvalidError(msg)
        else:
            tag = (first >> 2) & 0x0F
            kind = first & 0x03
            if kind == INDETERMINATE_LENGTH_TYPE:
                msg = "indeterminate packet lengths are not supported"
                raise SignatureInvalidError(msg)
            width = 1 << kind
            length, size = int.from_bytes(data[offset + 1 : offset + 1 + width], "big"), 1 + width
        body = data[offset + size : offset + size + length]
        if len(body) != length:
            msg = "a packet is truncated"
            raise SignatureInvalidError(msg)
        yield tag, data[offset : offset + size], body
        offset += size + length


def _mpi(data: bytes, offset: int) -> tuple[int, int]:
    """One multiprecision integer at `offset`, and the offset past it."""
    bits = int.from_bytes(data[offset : offset + 2], "big")
    width = (bits + 7) // 8
    value = data[offset + 2 : offset + 2 + width]
    if len(value) != width:
        msg = "an integer is truncated"
        raise SignatureInvalidError(msg)
    return int.from_bytes(value, "big"), offset + 2 + width


def _rsa_key(body: bytes) -> RsaKey | None:
    """The key a version 4 public key or subkey packet carries, or `None` when it is not RSA."""
    if len(body) < V4_HEADER_LENGTH or body[0] != PACKET_VERSION or body[5] not in RSA_ALGORITHMS:
        return None
    modulus, offset = _mpi(body, 6)
    exponent, offset = _mpi(body, offset)
    material = body[:offset]
    fingerprint = hashlib.sha1(b"\x99" + len(material).to_bytes(2, "big") + material, usedforsecurity=False)
    digest = fingerprint.hexdigest().upper()
    return RsaKey(
        key_id=digest[-16:],
        fingerprint=digest,
        public_key=rsa.RSAPublicNumbers(exponent, modulus).public_key(),
    )


def public_keys(armored: str) -> list[RsaKey]:
    """Every RSA key and subkey in an armored public key block.

    Raises:
        SignatureInvalidError: The block holds no RSA key.
    """
    keys = [
        key
        for tag, _, body in _packets(dearmor(armored))
        if tag in (PUBLIC_KEY_TAG, PUBLIC_SUBKEY_TAG)
        for key in [_rsa_key(body)]
        if key is not None
    ]
    if not keys:
        msg = "the key block holds no RSA key"
        raise SignatureInvalidError(msg)
    return keys


def _subpackets(data: bytes) -> Iterator[tuple[int, bytes]]:
    """Each signature subpacket as `(type, value)`."""
    offset = 0
    while offset < len(data):
        octet = data[offset]
        if octet < TWO_OCTET_LENGTH_START:
            length, size = octet, 1
        elif octet < FIVE_OCTET_LENGTH_MARKER:
            length, size = ((octet - TWO_OCTET_LENGTH_START) << 8) + data[offset + 1] + TWO_OCTET_LENGTH_START, 2
        else:
            length, size = int.from_bytes(data[offset + 1 : offset + 5], "big"), 5
        if length < 1:
            msg = "a subpacket is empty"
            raise SignatureInvalidError(msg)
        value = data[offset + size : offset + size + length]
        yield value[0] & 0x7F, value[1:]
        offset += size + length


def _issuers(hashed: bytes, unhashed: bytes) -> set[str]:
    """The key ids and fingerprints a signature names as its issuer, upper case hex."""
    found: set[str] = set()
    for kind, value in [*_subpackets(hashed), *_subpackets(unhashed)]:
        if kind == ISSUER_SUBPACKET:
            found.add(value.hex().upper())
        elif kind == ISSUER_FINGERPRINT_SUBPACKET and value:
            found.add(value[1:].hex().upper())
    return found


def verify_detached(data: bytes, signature: bytes, armored_key: str) -> str:
    """Check a binary detached signature over `data`, returning the signing key id.

    Raises:
        SignatureInvalidError: The signature is malformed, names no key in the block, or
            does not verify.
    """
    packets = [(tag, body) for tag, _, body in _packets(signature) if tag == SIGNATURE_TAG]
    if len(packets) != 1:
        msg = "the signature file holds no single signature"
        raise SignatureInvalidError(msg)
    body = packets[0][1]
    if len(body) < V4_HEADER_LENGTH or body[0] != PACKET_VERSION:
        msg = "only version 4 signatures are supported"
        raise SignatureInvalidError(msg)
    signature_type, algorithm, hash_algorithm = body[1], body[2], body[3]
    if signature_type != BINARY_DOCUMENT or algorithm not in RSA_ALGORITHMS:
        msg = "only RSA signatures of a binary document are supported"
        raise SignatureInvalidError(msg)
    hash_type = HASHES.get(hash_algorithm)
    if hash_type is None:
        msg = "the signature's hash algorithm is not supported"
        raise SignatureInvalidError(msg)
    hashed_length = int.from_bytes(body[4:6], "big")
    hashed_end = 6 + hashed_length
    unhashed_length = int.from_bytes(body[hashed_end : hashed_end + 2], "big")
    unhashed_end = hashed_end + 2 + unhashed_length
    hashed, unhashed = body[6:hashed_end], body[hashed_end + 2 : unhashed_end]
    value, _ = _mpi(body, unhashed_end + 2)
    issuers = _issuers(hashed, unhashed)
    candidates = [key for key in public_keys(armored_key) if key.key_id in issuers or key.fingerprint in issuers]
    if not candidates:
        msg = "the signature was made by a key the registry does not hold"
        raise SignatureInvalidError(msg)
    trailer = body[:hashed_end]
    signed = data + trailer + b"\x04\xff" + len(trailer).to_bytes(4, "big")
    for key in candidates:
        width = (key.public_key.key_size + 7) // 8
        try:
            key.public_key.verify(value.to_bytes(width, "big"), signed, padding.PKCS1v15(), hash_type())
        except (InvalidSignature, OverflowError):
            continue
        return key.key_id
    msg = "the signature does not match the data"
    raise SignatureInvalidError(msg)


__all__ = ["RsaKey", "SignatureInvalidError", "dearmor", "public_keys", "verify_detached"]
