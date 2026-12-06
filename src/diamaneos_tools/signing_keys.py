"""The public key inventory of a key directory made as GrapheneOS's build guide makes one.

It reads only public files: each role's certificate, avb_pkmd.bin, id_ecdsa.pub (the P-521 factory key)
and, when present, id_ed25519.pub (the factory key before it, which signed earlier releases).
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import io
import json
from pathlib import Path
import re
import struct
import zipfile

from . import signing_archive as za
from .build_workspace import CheckFailed
from .signing_inputs import CERT_ROLES, SigningError, require
from .signing_release import pem_digests

IDENTITY = re.compile(r'[A-Za-z0-9][A-Za-z0-9._@-]{0,63}')
# The SSH wire fields of each factory key type after its name: the curve and point, or the key.
FACTORY_KEYS = {'ecdsa-sha2-nistp521': (b'nistp521', 133), 'ssh-ed25519': (None, 32)}


def ssh_public_key(path: Path, kind: str) -> str:
    """The "<type> <base64>" of an OpenSSH public key file holding a key of that type."""
    fields = public_file(path).decode('ascii', 'replace').split()
    require(len(fields) >= 2 and fields[0] == kind, f'{path.name} is not an {kind} public key')
    try:
        blob = base64.b64decode(fields[1], validate=True)
    except binascii.Error:
        raise SigningError(f'{path.name} is not an {kind} public key') from None
    parts, at = [], 0
    while at < len(blob):
        require(at + 4 <= len(blob), f'{path.name} is not an {kind} public key')
        size, = struct.unpack('>I', blob[at:at + 4])
        parts.append(blob[at + 4:at + 4 + size])
        at += 4 + size
    curve, size = FACTORY_KEYS[kind]
    require(at == len(blob) and parts[:1] == [kind.encode()] and len(parts) == (3 if curve else 2)
            and (curve is None or parts[1] == curve) and len(parts[-1]) == size
            and (curve is None or parts[-1][:1] == b'\x04'), f'{path.name} is not an {kind} public key')
    return f'{fields[0]} {fields[1]}'


def public_file(path: Path) -> bytes:
    require(path.is_file() and not path.is_symlink() and path.stat().st_size <= 1024 * 1024,
            f'{path.name} is missing or not a small regular file')
    data = path.read_bytes()
    require(b'PRIVATE KEY' not in data, f'{path.name} holds private key material')
    return data


def inventory_files(key_dir, identity, target_files, policy) -> dict:
    """The inventory's files by name, inventory.json included."""
    from .image_profiles import avb_key_pem
    key_dir = Path(key_dir)
    require(isinstance(identity, str) and IDENTITY.fullmatch(identity), 'Invalid factory signer identity')
    files = {}
    for role in sorted(CERT_ROLES):
        data = public_file(key_dir / (role + '.x509.pem'))
        require(len(pem_digests(data)) == 1, role + '.x509.pem is not one certificate')
        files[role + '.x509.pem'] = data
    try:
        files['avb.pub.pem'] = avb_key_pem(public_file(key_dir / 'avb_pkmd.bin'))
    except CheckFailed as error:
        raise SigningError(str(error)) from None
    # The P-521 key signs everything new. The second file adds the Ed25519 key before it, which
    # signed earlier releases, for their signing results.
    current = f'{identity} {ssh_public_key(key_dir / "id_ecdsa.pub", "ecdsa-sha2-nistp521")}\n'
    previous = key_dir / 'id_ed25519.pub'
    earlier = current + (f'{identity} {ssh_public_key(previous, "ssh-ed25519")}\n'
                         if previous.exists() or previous.is_symlink() else '')
    files['factory.allowed_signers'] = current.encode()
    files['factory.earlier.allowed_signers'] = earlier.encode()
    inventory = {'schema_version': 2, 'certificate_roles': {role: role + '.x509.pem' for role in sorted(CERT_ROLES)},
                 'avb_public_key': 'avb.pub.pem',
                 'factory': {'allowed_signers': 'factory.allowed_signers', 'identity': identity,
                             'earlier_allowed_signers': 'factory.earlier.allowed_signers'}}
    # A presigned APEX keeps its maker's payload key, which the policy pins.
    apexes = policy.get('presigned_apexes', [])
    if apexes:
        inventory['presigned_apex_payload_keys'] = {}
        with za.archive(target_files) as handle:
            for rule in apexes:
                with zipfile.ZipFile(io.BytesIO(handle.read(rule['artifact_path']))) as apex:
                    key = apex.read('apex_pubkey')
                require(hashlib.sha256(key).hexdigest() == rule['payload_key_sha256'],
                        'The payload key of ' + rule['metadata_name'] + ' differs from the signing policy')
                name = rule['metadata_name'].removesuffix('.apex') + '.avbpubkey'
                files[name] = key
                inventory['presigned_apex_payload_keys'][rule['metadata_name']] = name
    files['inventory.json'] = (json.dumps(inventory, indent=2, sort_keys=True) + '\n').encode()
    return files


def write_inventory(key_dir, identity, target_files, output, policy) -> None:
    """Write the inventory into output, a new directory."""
    files = inventory_files(key_dir, identity, target_files, policy)
    output = Path(output)
    output.mkdir(mode=0o700)
    for name, data in sorted(files.items()):
        with (output / name).open('xb') as stream:
            stream.write(data)
