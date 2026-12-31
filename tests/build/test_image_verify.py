import copy
import functools
import gzip
import hashlib
import io
import json
import math
import random
from pathlib import Path
import stat
import struct
import sys
import tempfile
import unittest
from unittest import mock
import zipfile

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'src'))
from diamaneos_tools import image_verify as subject


def dtb(nodes):
    """Build a flattened device tree from {path: {prop: bytes}} (parents first)."""
    strings, offsets = bytearray(), {}

    def string(name):
        if name not in offsets:
            offsets[name] = len(strings)
            strings.extend(name.encode() + b'\0')
        return offsets[name]

    structure = bytearray()

    def pad():
        while len(structure) % 4:
            structure.append(0)

    def emit(path, children):
        name = '' if path == '/' else path.rsplit('/', 1)[1]
        structure.extend(struct.pack('>I', 1) + name.encode() + b'\0'); pad()
        for prop, value in nodes[path].items():
            structure.extend(struct.pack('>III', 3, len(value), string(prop)) + value); pad()
        for child in children.get(path, []):
            emit(child, children)
        structure.extend(struct.pack('>I', 2))

    children = {}
    for path in nodes:
        if path != '/':
            parent = path.rsplit('/', 1)[0] or '/'
            children.setdefault(parent, []).append(path)
    emit('/', children)
    structure.extend(struct.pack('>I', 9))
    header_size = 40
    off_struct = header_size
    off_strings = off_struct + len(structure)
    total = off_strings + len(strings)
    header = struct.pack('>IIIIIIIIII', 0xD00DFEED, total, off_struct, off_strings, 0, 17, 16, 0, len(strings), len(structure))
    return header + bytes(structure) + bytes(strings)


def dex(*strings):
    """A dex file holding only a string pool."""
    data = b''.join(bytes([len(t)]) + t.encode() + b'\0' for t in strings)
    header = bytearray(b'dex\n035\0'.ljust(0x70, b'\0'))
    struct.pack_into('<II', header, 0x38, len(strings), 0x70)
    at, ids = 0x70 + 4 * len(strings), b''
    for t in strings:
        ids += struct.pack('<I', at)
        at += len(t) + 2
    return bytes(header) + ids + data


def arm64_image(payload):
    """A minimal supported Image header followed by synthetic test content."""
    return struct.pack('<II6QII', 0x14000010, 0xd503201f, 0, 64 + len(payload), 10,
                       0, 0, 0, 0x644d5241, 0) + payload


def kernel_fixture(config=b'CONFIG_BLK_NO_EXTERNAL_PART_SCAN=y\n', release='6.18.39-test', extra=b''):
    """An Image-format fixture with a banner and Linux embedded-config framing."""
    return arm64_image(f'Linux version {release} (test)\0'.encode() + extra
                       + b'IKCFG_ST' + gzip.compress(config, mtime=0) + b'IKCFG_ED')


def boot_parameter_files(**over):
    """Every input of the kernel command line in target files, as the FP6 build has them, without the card scan."""
    files = {'VENDOR_BOOT/vendor_cmdline': b'scsi_mod.scan=sync reserve_mem=512M:2M:gunyah_vm_pool loop.max_part=0 bootconfig',
             'BOOT/cmdline': b'',
             'VENDOR_BOOT/vendor_bootconfig': b'androidboot.hardware=qcom\nandroidboot.hypervisor.vm.supported=0\n',
             'VENDOR_BOOT/dtb': dtb({'/': {}, '/chosen': {'bootargs': b'loop.max_part=7 swiotlb=noforce\0'}}),
             'IMAGES/dtbo.img': dtb({'/': {}, '/fragment@0': {}}),
             'META/kernel_configs.txt': b'CONFIG_BLK_NO_EXTERNAL_PART_SCAN=y\nCONFIG_BOOT_CONFIG=y\nCONFIG_CMDLINE="console=ttynull bootconfig"\nCONFIG_CMDLINE_EXTEND=y\n'}
    files.update(over)
    files.setdefault('BOOT/kernel', kernel_fixture(files['META/kernel_configs.txt'] or b''))
    boot = bytearray(4096)
    boot[:8] = b'ANDROID!'
    kernel = files['BOOT/kernel'] or b''
    struct.pack_into('<I', boot, 8, len(kernel))
    struct.pack_into('<I', boot, 20, 1584)
    struct.pack_into('<I', boot, 40, 4)
    cmdline = files['BOOT/cmdline'] or b''
    boot[44:44 + len(cmdline)] = cmdline
    boot += kernel + bytes(-len(kernel) % 4096)
    vendor = bytearray(4096)
    vendor[:8] = b'VNDRBOOT'
    struct.pack_into('<II', vendor, 8, 4, 4096)
    cmdline = files['VENDOR_BOOT/vendor_cmdline'] or b''
    vendor[28:28 + len(cmdline)] = cmdline
    dt = files['VENDOR_BOOT/dtb'] or b''
    bc = files['VENDOR_BOOT/vendor_bootconfig'] or b''
    struct.pack_into('<II', vendor, 2096, 2128, len(dt))
    struct.pack_into('<4I', vendor, 2112, 0, 0, 108, len(bc))
    vendor += dt + bytes(-len(dt) % 4096) + bc
    files.setdefault('IMAGES/boot.img', bytes(boot))
    files.setdefault('IMAGES/vendor_boot.img', bytes(vendor))
    return files


def scan_rule():
    """The card scan rule of the image checks, without its guest kernel and initramfs parts."""
    rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
    return {k: v for k, v in rules['fs-in-vm-kernel-scan'].items() if k not in ('initrd', 'guest_kernel')}


def cells(*values):
    return struct.pack('>' + 'I' * len(values), *values)


@functools.lru_cache(maxsize=None)
def rsa_test_key(seed=7, bits=2048):
    """(n, d, AVB public key blob) of a made-up RSA key, for vbmeta signatures the checks verify."""
    rng = random.Random(seed)

    def prime():
        while True:
            c = rng.getrandbits(bits // 2) | (3 << (bits // 2 - 2)) | 1
            if c % 65537 != 1 and all(pow(a, c - 1, c) == 1 for a in (2, 3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37)):
                return c
    p, q = prime(), prime()
    n = p * q
    d = pow(65537, -1, (p - 1) * (q - 1))
    size = bits // 8
    n0inv = (-pow(n, -1, 1 << 32)) % (1 << 32)
    blob = struct.pack('>II', bits, n0inv) + n.to_bytes(size, 'big') + pow(2, 2 * bits, n).to_bytes(size, 'big')
    return n, d, blob


def signed_avb_image(content, descriptors, key=None, extra=b'', sign_with=None):
    """An image with an AVB footer whose vbmeta (SHA256_RSA2048) holds one hash descriptor per (name, bytes, salt)
    plus the raw descriptors in extra, signed with key (rsa_test_key) or, for a wrong signature, sign_with."""
    n, d, blob = key or rsa_test_key()
    body_all = b''
    for name, image, salt in descriptors:
        digest = hashlib.sha256(salt + image).digest()
        body = (struct.pack('>Q', len(image)) + b'sha256'.ljust(32, b'\0')
                + struct.pack('>IIII', len(name), len(salt), len(digest), 0) + bytes(60) + name.encode() + salt + digest)
        body += bytes(-len(body) % 8)
        body_all += struct.pack('>QQ', 2, len(body)) + body
    body_all += extra
    aux = blob + body_all
    aux += bytes(-len(aux) % 64)
    header = (b'AVB0' + struct.pack('>II', 1, 0) + struct.pack('>QQ', 320, len(aux)) + struct.pack('>I', 1)
              + struct.pack('>QQQQ', 0, 32, 32, 256) + struct.pack('>QQ', 0, len(blob)) + struct.pack('>QQ', len(blob), 0)
              + struct.pack('>QQ', len(blob), len(body_all)))
    header = header.ljust(256, b'\0')
    digest = hashlib.sha256(header + aux).digest()
    tail = bytes.fromhex('3031300d060960864801650304020105000420') + digest
    message = int.from_bytes(b'\0\1' + b'\xff' * (256 - len(tail) - 3) + b'\0' + tail, 'big')
    sn, sd, _ = sign_with or (n, d, blob)
    signature = pow(message, sd, sn).to_bytes(256, 'big')
    vbmeta = header + (digest + signature).ljust(320, b'\0') + aux
    footer = b'AVBf' + struct.pack('>II', 1, 0) + struct.pack('>QQQ', len(content), len(content), len(vbmeta)) + bytes(28)
    return content + vbmeta + footer


def newc(*names, trailer=True):
    """A newc cpio archive with the role's actual metadata and a synthetic ELF payload."""
    out = b''
    role = 'decoder_vm' if 'dev/console' in names else 'fsvm'
    for ino, name in enumerate(names + (('TRAILER!!!',) if trailer else ())):
        mode, links, major, minor = subject.guest_contract.FILES[role].get(name, (0o100755, 1, 0, 0))
        if name == 'TRAILER!!!':
            mode, links, major, minor = 0, 1, 0, 0
        data = b'\x7fELFfixture' if mode & 0o170000 == 0o100000 else b''
        raw = name.encode() + b'\0'
        fields = [ino, mode, 0, 0, links, 0, len(data), 0, 0, major, minor, len(raw), 0]
        entry = b'070701' + b''.join(b'%08x' % value for value in fields) + raw
        entry += bytes(-len(entry) % 4) + data
        out += entry + bytes(-len(entry) % 4)
    return out


class FakeTools:
    def __init__(self, outputs=None):
        self.outputs = outputs or {}
        self.calls = []

    def scratch(self):
        return tempfile.TemporaryDirectory()

    def run(self, name, args, cwd=None, check=True):
        self.calls.append((name, [str(a) for a in args]))
        for key, value in self.outputs.items():
            if key[0] == name and (len(key) == 1 or key[1] in [str(a) for a in args]):
                return value(args) if callable(value) else value
        raise subject.ToolMissing(name)


class Harness:
    def __init__(self, root: Path, members: dict, symlinks=None, tools=None, kernel=None, variant='user', record=None,
                 packaging=None):
        path = root / 'tf.zip'
        with zipfile.ZipFile(path, 'w') as archive:
            for name, data in members.items():
                if data is not None:
                    archive.writestr(name, data)
            for name, target in (symlinks or {}).items():
                info = zipfile.ZipInfo(name)
                info.external_attr = (stat.S_IFLNK | 0o777) << 16
                archive.writestr(info, target)
        self.tf = subject.TargetFiles(path)
        self.tools = tools or FakeTools()
        self.images = root
        self.variant = variant
        self.record = record or {}
        self.config = json.loads((ROOT / 'config/fp6-build.json').read_text())
        self.packaging = packaging
        self.sources = subject.Sources(self.tf, kernel, root)

    def file(self, name):
        return self.images / name


class RuleTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(); self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    # The policy inputs every image has, empty unless a test gives them: a policy rule fails on a missing input.
    POLICY_INPUTS = ('SYSTEM/etc/selinux/mapping/36.0.cil', 'SYSTEM_EXT/etc/selinux/mapping/36.0.cil',
                     'PRODUCT/etc/selinux/mapping/36.0.cil', 'ODM/etc/selinux/odm_sepolicy.cil')

    def harness(self, members, policy_inputs=True, **kw):
        if policy_inputs and any('/etc/selinux/' in name for name in members):
            members = {**{name: b'' for name in self.POLICY_INPUTS}, **members}
        h = Harness(self.root, members, **kw)
        self.addCleanup(h.tf.close)
        return h

    def test_files_not_stock(self):
        stock = hashlib.sha256(b'stock').hexdigest()
        v = self.harness({'VENDOR/lib64/libsource.so': b'source', 'VENDOR/lib64/libstock.so': b'stock'})
        self.assertTrue(subject.rule_files_not_stock({'files': {'VENDOR/lib64/libsource.so': stock}}, v)[0])
        ok, detail = subject.rule_files_not_stock({'files': {'VENDOR/lib64/libstock.so': stock}}, v)
        self.assertFalse(ok)
        self.assertIn('is the stock file', detail)
        ok, detail = subject.rule_files_not_stock({'files': {'VENDOR/lib64/libmissing.so': stock}}, v)
        self.assertFalse(ok)
        self.assertIn('missing', detail)

    def test_the_shipped_initramfs_has_no_self_test(self):
        import gzip as gz
        self.assertTrue(subject.initrd_holds(b'070701...fsvm.selftest=...', b'fsvm.selftest'))
        self.assertTrue(subject.initrd_holds(gz.compress(b'x fsvm.selftest y'), b'fsvm.selftest'))
        self.assertFalse(subject.initrd_holds(gz.compress(b'070701 init fsck_msdos'), b'fsvm.selftest'))
        self.assertFalse(subject.initrd_holds(b'070701 init', b'fsvm.selftest'))

    def test_filesystem_vm_and_the_kernel_scan_move_together(self):
        rule = scan_rule()
        check = subject.rule_fs_in_vm_coupling
        self.assertTrue(check(rule, self.harness(boot_parameter_files(**{'SYSTEM_EXT/bin/fsvmd': b'x'})))[0])
        self.assertFalse(check(rule, self.harness(boot_parameter_files(**{
            'VENDOR_BOOT/vendor_cmdline': b'loop.max_part=0 external_part_scan=1'})))[0])
        ok, detail = check(rule, self.harness(boot_parameter_files(**{
            'SYSTEM_EXT/bin/fsvmd': b'x', 'VENDOR_BOOT/vendor_cmdline': b'external_part_scan=1'})))
        self.assertFalse(ok)
        self.assertIn('external_part_scan appears in raw boot input', detail)
        ok, detail = check(rule, self.harness(boot_parameter_files(**{'SYSTEM/build.prop': b''})))
        self.assertFalse(ok)
        self.assertIn('requires the filesystem VM', detail)

    def test_the_filesystem_vm_kernel_follows_the_phone_kernel(self):
        import gzip as gz
        self.assertEqual('6.18.39-g6e6288100615',
                         subject.kernel_banner(arm64_image(b'\0Linux version 6.18.39-g6e6288100615 (b@c) #1 SMP PREEMPT\0')))
        self.assertEqual('6.18.39-x', subject.kernel_banner(gz.compress(arm64_image(b'Linux version 6.18.39-x (b@c)'))))
        self.assertEqual('6.18.39', subject.kernel_version('6.18.39-android17-0-g1'))
        with self.assertRaises(ValueError):
            subject.kernel_banner(arm64_image(b'no banner'))
        with self.assertRaises(ValueError):
            subject.kernel_banner(arm64_image(b'Linux version 6.18.38 (a) Linux version 6.18.39 (b)'))
        rule = dict(scan_rule(), guest_kernel={'apex': ['SYSTEM/apex/com.android.virt.apex'], 'file': 'etc/fs/fsvm_kernel',
                                               'host': 'BOOT/kernel'})
        files = boot_parameter_files(**{'SYSTEM_EXT/bin/fsvmd': b'x',
                                       'BOOT/kernel': kernel_fixture(release='6.18.39-g42022e1')})
        check = subject.rule_fs_in_vm_coupling

        def guest(banner):
            return mock.patch.object(subject, 'apex_file', return_value=('com.android.virt.apex', arm64_image(banner)))
        with guest(b'Linux version 6.18.39-g6e6288100615 (b@c)'):
            ok, detail = check(rule, self.harness(files))
        self.assertTrue(ok, detail)
        self.assertIn('6.18.39-g6e6288100615', detail)
        with guest(b'Linux version 6.18.36-g0123456 (b@c)'):
            ok, detail = check(rule, self.harness(files))
        self.assertFalse(ok)
        self.assertIn('rebuild the filesystem VM kernel', detail)
        with guest(b'no banner'):
            self.assertFalse(check(rule, self.harness(files))[0])
        with guest(b'Linux version 6.18.39-g6e6288100615 (b@c)'):
            self.assertFalse(check(rule, self.harness(dict(files, **{'BOOT/kernel': b''})))[0])
        # The shipped profile always requires the daemon.
        self.assertFalse(check(rule, self.harness(boot_parameter_files(**{
            'VENDOR_BOOT/vendor_cmdline': b'external_part_scan=1'})))[0])

    def test_no_boot_parameter_source_turns_the_card_scan_back_on(self):
        # Every input of the kernel's command line counts, in every form the kernel takes for a true or false bool,
        # and a missing input is a finding.
        rule = scan_rule()
        check = subject.rule_fs_in_vm_coupling
        base = boot_parameter_files()
        daemon = {'SYSTEM_EXT/bin/fsvmd': b'x'}
        ok, detail = check(rule, self.harness({**daemon, **base}))
        self.assertTrue(ok, detail)
        overrides = [
            ('VENDOR_BOOT/vendor_cmdline', b'loop.max_part=0 external_part_scan=y'),
            ('VENDOR_BOOT/vendor_cmdline', b'loop.max_part=0 external_part_scan'),
            ('VENDOR_BOOT/vendor_cmdline', b'loop.max_part=0 external-part-scan=1'),
            ('VENDOR_BOOT/vendor_cmdline', b'loop.max_part=0 "external_part_scan=1"'),
            ('VENDOR_BOOT/vendor_cmdline', b'external_part_scan="on" loop.max_part=0'),
            ('VENDOR_BOOT/vendor_cmdline', b'external_part_scan=0'),
            ('BOOT/cmdline', b'external_part_scan=true'),
            ('BOOT/cmdline', b'external_part_scan="1'),
            ('VENDOR_BOOT/vendor_bootconfig', b'androidboot.hardware=qcom; kernel.external_part_scan=1\n'),
            ('VENDOR_BOOT/vendor_bootconfig', b'kernel.external_part_scan := 1\n'),
            ('VENDOR_BOOT/vendor_bootconfig', b'kernel.external_part_scan += 1\n'),
            ('VENDOR_BOOT/vendor_bootconfig', b'kernel { external_part_scan=1; }\n'),
            ('VENDOR_BOOT/vendor_bootconfig', b'androidboot.hardware=qcom\nkernel.external_part_scan = 1\n'),
            ('VENDOR_BOOT/dtb', dtb({'/': {}, '/chosen': {'bootargs': b'console=ttyMSM0 external_part_scan=Y\0'}})),
            ('IMAGES/dtbo.img', dtb({'/': {}, '/fragment@0': {}, '/fragment@0/__overlay__': {
                'bootargs': b'external_part_scan=1\0'}})),
            ('META/kernel_configs.txt', b'CONFIG_BLK_NO_EXTERNAL_PART_SCAN=y\nCONFIG_CMDLINE="console=ttynull external_part_scan=1 bootconfig"\n'),
        ]
        for name, content in overrides:
            ok, detail = check(rule, self.harness({**daemon, **boot_parameter_files(**{name: content})}))
            self.assertFalse(ok, f'{name}: {content!r}')
            self.assertIn('external_part_scan', detail)
            self.assertIn(name, detail)
        for name in base:
            ok, detail = check(rule, self.harness({**daemon, **{k: v for k, v in base.items() if k != name}}))
            self.assertFalse(ok, name)
            self.assertIn(name, detail)
        # No compatibility profile can bypass the compile-time boundary.
        ok, detail = check(rule, self.harness(boot_parameter_files(**{'VENDOR_BOOT/vendor_cmdline': b'external_part_scan=1'})))
        self.assertFalse(ok, detail)
        self.assertFalse(check(rule, self.harness(base))[0])

    def test_final_boot_images_match_the_checked_staging_inputs(self):
        base = boot_parameter_files(**{'SYSTEM_EXT/bin/fsvmd': b'x'})
        for name, offset in [('IMAGES/boot.img', 44), ('IMAGES/vendor_boot.img', 28),
                             ('IMAGES/vendor_boot.img', 4096), ('IMAGES/vendor_boot.img', -1)]:
            content = bytearray(base[name])
            content[offset] ^= 1
            ok, detail = subject.rule_fs_in_vm_coupling(scan_rule(), self.harness({**base, name: bytes(content)}))
            self.assertFalse(ok, detail)
            self.assertIn('differs from ' + name, detail)

    def test_pool_clients_exactly_and_from_every_policy_input(self):
        # Each variant's pool clients are exactly its list: one missing client falls back to ordinary memory, and a
        # policy input missing from the target files is a finding, not a smaller policy.
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        user = rules['vm-pool-clients-user']
        clients = ' '.join(user['allowed']).encode()
        base = (b'(type gunyah_vm_pool_device)\n' + b''.join(b'(type %s)\n' % c.encode() for c in user['allowed'])
                + b'(typeattribute gunyah_vm_pool_client)\n(typeattributeset gunyah_vm_pool_client (' + clients + b'))\n'
                + b'(allow gunyah_vm_pool_client gunyah_vm_pool_device (chr_file (open read ioctl)))\n')
        cil = 'SYSTEM_EXT/etc/selinux/system_ext_sepolicy.cil'
        others = {name: b'' for name in user['files'] if '*' not in name and name != cil}
        globbed = {name.replace('*', '202604'): b'' for name in user['files'] if '*' in name}
        members = dict(others, **globbed, **{cil: base})
        ok, detail = subject.rule_sepolicy_sources(user, self.harness(members))
        self.assertTrue(ok, detail)
        fewer = base.replace(b' fsvmd_obb_virtualizationmanager', b'').replace(b'fsvmd_obb_virtualizationmanager ', b'')
        ok, detail = subject.rule_sepolicy_sources(user, self.harness(dict(members, **{cil: fewer})))
        self.assertFalse(ok)
        self.assertIn('fsvmd_obb_virtualizationmanager', detail)
        missing = dict(members)
        del missing['ODM/etc/selinux/odm_sepolicy.cil']
        ok, detail = subject.rule_sepolicy_sources(user, self.harness(missing, policy_inputs=False))
        self.assertFalse(ok)
        self.assertIn('ODM/etc/selinux/odm_sepolicy.cil', detail)
        no_mapping = {k: v for k, v in members.items() if not k.startswith('PRODUCT/etc/selinux/mapping/')}
        ok, detail = subject.rule_sepolicy_sources(user, self.harness(no_mapping, policy_inputs=False))
        self.assertFalse(ok)
        self.assertIn('PRODUCT/etc/selinux/mapping/*.cil', detail)

    def test_vsock_setopt_rules_take_the_managers_own_sockets(self):
        # The VM manager sets options on its own vsock sockets (stock virtualization policy, a rule on self): that is
        # no other source. Any other domain on its sockets is.
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        for rid, client, manager in (('fsvmd-vsock-setopt', 'fsvmd', 'fsvmd_virtualizationmanager'),
                                     ('fsvmd-obb-vsock-setopt', 'fsvmd_obb', 'fsvmd_obb_virtualizationmanager')):
            rule = rules[rid]
            base = (b'(type %s)\n(type %s)\n(type vold)\n' % (client.encode(), manager.encode())
                    + b'(typeattribute virtualizationmanager_domain)\n'
                    + b'(typeattributeset virtualizationmanager_domain (%s))\n' % manager.encode()
                    + b'(allow virtualizationmanager_domain self (vsock_socket (create read write setopt)))\n'
                    + b'(allow %s %s (vsock_socket (read write setopt)))\n' % (client.encode(), manager.encode()))
            cil = 'SYSTEM_EXT/etc/selinux/system_ext_sepolicy.cil'
            others = {name: b'' for name in rule['files'] if '*' not in name and name != cil}
            globbed = {name.replace('*', '202604'): b'' for name in rule['files'] if '*' in name}
            members = dict(others, **globbed, **{cil: base})
            ok, detail = subject.rule_sepolicy_sources(rule, self.harness(members))
            self.assertTrue(ok, detail)
            more = base + b'(allow vold %s (vsock_socket (setopt)))\n' % manager.encode()
            ok, detail = subject.rule_sepolicy_sources(rule, self.harness(dict(members, **{cil: more})))
            self.assertFalse(ok)
            self.assertIn('also vold', detail)

    def test_pool_reserve_is_the_packaging_value(self):
        # The final command line sets aside exactly what the kernel packaging recipe says, once.
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        rule = rules['protected-vm-memory-pool']
        packaging = json.loads((ROOT / 'config/fp6-kernel-packaging.json').read_text())
        check = subject.RULES[rule['type']]

        def run(**over):
            return check(rule, self.harness(boot_parameter_files(**over), packaging=packaging))
        ok, detail = run()
        self.assertTrue(ok, detail)
        self.assertIn('512M', detail)
        cmdline = 'VENDOR_BOOT/vendor_cmdline'
        for wrong in (b'reserve_mem=256M:2M:gunyah_vm_pool', b'reserve_mem=0G:2M:gunyah_vm_pool',
                      b'reserve_mem=512M:4M:gunyah_vm_pool', b'loop.max_part=0',
                      b'reserve_mem=512M:2M:gunyah_vm_pool reserve_mem=512M:2M:gunyah_vm_pool',
                      b'"reserve_mem="512M:2M:gunyah_vm_pool""',
                      b'unrelated\xa0reserve_mem=512M:2M:gunyah_vm_pool'):
            ok, detail = run(**{cmdline: wrong})
            self.assertFalse(ok, wrong)
            self.assertIn('reserve_mem', detail)
        # A second reserve from another input of the command line.
        ok, detail = run(**{'BOOT/cmdline': b'reserve_mem=64M:2M:gunyah_vm_pool'})
        self.assertFalse(ok)
        self.assertIn('BOOT/cmdline', detail)
        for source, content in [
            ('VENDOR_BOOT/vendor_cmdline', b'-- reserve_mem=512M:2M:gunyah_vm_pool'),
            ('BOOT/cmdline', b'reserve_mem=512M:2M:gunyah_vm_pool'),
            ('VENDOR_BOOT/dtb', dtb({'/': {}, '/unrelated': {'bootargs': b'reserve_mem=512M:2M:gunyah_vm_pool\0'}})),
        ]:
            args = {cmdline: b'bootconfig', source: content}
            ok, detail = run(**args)
            self.assertFalse(ok, detail)
        for override in [
            {'VENDOR_BOOT/vendor_bootconfig': b'kernel.--;\n'},
            {'BOOT/cmdline': b'-- init_argument'},
            {'META/kernel_configs.txt': b'CONFIG_CMDLINE="reserve_mem=512M:2M:other"\nCONFIG_CMDLINE_FORCE=y\n'},
        ]:
            ok, detail = run(**override)
            self.assertFalse(ok, detail)
        # The same size written in GiB is the same reserve.
        self.assertTrue(run(**{cmdline: b'reserve_mem=0x20000000:2M:gunyah_vm_pool'})[0])
        ok, detail = run(**{'BOOT/cmdline': None})
        self.assertFalse(ok)
        self.assertIn('BOOT/cmdline is missing', detail)

    def test_the_filesystem_vm_initramfs_in_an_erofs_virt_apex(self):
        # The virtualization APEX has an erofs payload: its initramfs is read through the build's fsck.erofs.
        def apex(payload):
            data = io.BytesIO()
            with zipfile.ZipFile(data, 'w') as archive:
                archive.writestr('apex_payload.img', payload)
            return data.getvalue()
        erofs = bytes(1024) + bytes.fromhex('e2e1f5e0') + bytes(3068)

        def extract(initrd):
            def run(args):
                out = Path(str(args[0]).split('=', 1)[1])
                (out / 'etc').mkdir(parents=True)
                (out / 'etc/fsvm_initrd.img').write_bytes(initrd)
                return ''
            return run
        rule = dict(scan_rule(), initrd={'apex': ['SYSTEM/apex/com.android.virt.apex'], 'file': 'etc/fsvm_initrd.img',
                                         'forbidden': 'fsvm.selftest'})
        members = boot_parameter_files(**{'SYSTEM_EXT/bin/fsvmd': b'x', 'SYSTEM/apex/com.android.virt.apex': apex(erofs)})
        check = subject.rule_fs_in_vm_coupling
        clean = self.harness(members, tools=FakeTools({('fsck.erofs',): extract(b'070701 init')}))
        self.assertTrue(check(rule, clean)[0])
        self.assertEqual(clean.tools.calls[0][0], 'fsck.erofs')
        ok, detail = check(rule, self.harness(members, tools=FakeTools({('fsck.erofs',): extract(b'x fsvm.selftest')})))
        self.assertFalse(ok)
        self.assertIn('the self test ships', detail)
        ok, detail = check(rule, self.harness(dict(members, **{'SYSTEM/apex/com.android.virt.apex': apex(bytes(4096))})))
        self.assertFalse(ok)
        self.assertIn('not an ext4 image or an erofs image', detail)

    def test_guest_images_signed_over_their_initramfs(self):
        # The decode service VM and the filesystem VM: each kernel's vbmeta, signed with pvmfw's key, binds the kernel
        # itself (boot) and its initramfs (initrd_normal, initrd_debug). pvmfw boots nothing else, so a mismatch here
        # is a VM that never starts. Each initramfs holds exactly its VM's files.
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        rule = rules['protected-vm-guest-images']
        self.assertIs(subject.RULES[rule['type']], subject.rule_apex_guest_images)
        kernel_bytes = b'guest kernel'
        rule = dict(rule, kernel_body={'bytes': len(kernel_bytes), 'sha256': hashlib.sha256(kernel_bytes).hexdigest()})
        erofs = bytes(1024) + bytes.fromhex('e2e1f5e0') + bytes(3068)
        data = io.BytesIO()
        with zipfile.ZipFile(data, 'w') as archive:
            archive.writestr('apex_payload.img', erofs)
        key = rsa_test_key()
        members = {'SYSTEM/apex/com.android.virt.apex': data.getvalue(),
                   'PREBUILT_IMAGES/pvmfw_embedded.avbpubkey': key[2]}

        def payload(files):
            def run(args):
                out = Path(str(args[0]).split('=', 1)[1])
                for name, content in files.items():
                    (out / name).parent.mkdir(parents=True, exist_ok=True)
                    (out / name).write_bytes(content)
                return ''
            return run

        decoder_initrd = newc('dev', 'dev/console', 'proc', 'init')
        fs_initrd = newc('bin', 'dev', 'mnt', 'proc', 'sys', 'init', 'bin/fsck.exfat', 'bin/fsck_msdos',
                         'bin/mkfs.exfat', 'bin/newfs_msdos')
        patch = mock.patch.object(subject.guest_contract, 'ROLE_DIGESTS', {
            role: (len(data), hashlib.sha256(data).hexdigest()) for role, data in
            [('decoder_vm', decoder_initrd), ('fsvm', fs_initrd)]})
        patch.start()
        self.addCleanup(patch.stop)

        def guest(initrd, kernel=kernel_bytes, debug=None, **kw):
            return signed_avb_image(kernel, [('boot', kernel, b'salt1'), ('initrd_normal', initrd, b'salt2'),
                                             ('initrd_debug', initrd if debug is None else debug, b'salt3')], **kw)

        def files(**over):
            out = {'etc/fs/decoder_vm_kernel': guest(decoder_initrd), 'etc/decoder_vm_initrd.img': decoder_initrd,
                   'etc/fs/fsvm_kernel': guest(fs_initrd), 'etc/fsvm_initrd.img': fs_initrd}
            out.update(over)
            return out

        def check(content, extra_members=None):
            return subject.rule_apex_guest_images(rule, self.harness(
                dict(members, **(extra_members or {})), tools=FakeTools({('fsck.erofs',): payload(content)})))
        ok, detail = check(files())
        self.assertTrue(ok, detail)
        self.assertIn('signed with the key of PREBUILT_IMAGES/pvmfw_embedded.avbpubkey', detail)
        replacement = fs_initrd.replace(b'ELFfixture', b'ELFrebuild', 1)
        ok, detail = check(files(**{'etc/fs/fsvm_kernel': guest(replacement), 'etc/fsvm_initrd.img': replacement}))
        self.assertFalse(ok)
        self.assertIn('independent build role digest', detail)
        # An initramfs changed after its kernel was signed.
        changed = fs_initrd + bytes(4)
        ok, detail = check(files(**{'etc/fsvm_initrd.img': changed}))
        self.assertFalse(ok)
        self.assertIn('the initrd_normal descriptor of etc/fs/fsvm_kernel does not match etc/fsvm_initrd.img', detail)
        # Only the debug descriptor differs.
        ok, detail = check(files(**{'etc/fs/fsvm_kernel': guest(fs_initrd, debug=changed)}))
        self.assertFalse(ok)
        self.assertIn('the initrd_debug descriptor of etc/fs/fsvm_kernel does not match etc/fsvm_initrd.img', detail)
        # A kernel changed after signing.
        kernel = guest(decoder_initrd)
        ok, detail = check(files(**{'etc/fs/decoder_vm_kernel': b'X' + kernel[1:]}))
        self.assertFalse(ok)
        self.assertIn('the boot descriptor of etc/fs/decoder_vm_kernel does not match', detail)
        # A second descriptor of the same name, and a descriptor of another name or kind.
        twice = signed_avb_image(kernel_bytes, [('boot', kernel_bytes, b'salt1'), ('initrd_normal', b'other', b's4'),
                                                ('initrd_normal', decoder_initrd, b's2'),
                                                ('initrd_debug', decoder_initrd, b's3')])
        ok, detail = check(files(**{'etc/fs/decoder_vm_kernel': twice}))
        self.assertFalse(ok)
        self.assertIn('etc/fs/decoder_vm_kernel has more than one initrd_normal descriptor', detail)
        named = signed_avb_image(kernel_bytes, [('boot', kernel_bytes, b'salt1'), ('initrd_normal', decoder_initrd, b's2'),
                                                ('initrd_debug', decoder_initrd, b's3'), ('vendor_boot', b'v', b's4')])
        ok, detail = check(files(**{'etc/fs/decoder_vm_kernel': named}))
        self.assertFalse(ok)
        self.assertIn('etc/fs/decoder_vm_kernel has other descriptors: vendor_boot', detail)
        prop = struct.pack('>QQQQ', 0, 24, 3, 1) + b'abc\0x\0' + bytes(2)
        ok, detail = check(files(**{'etc/fs/decoder_vm_kernel': guest(decoder_initrd, extra=prop)}))
        self.assertFalse(ok)
        self.assertIn('etc/fs/decoder_vm_kernel has other descriptors: tag 0', detail)
        # A signature that does not verify, a valid signature with another key, an unsigned vbmeta.
        other = rsa_test_key(seed=8)
        ok, detail = check(files(**{'etc/fs/decoder_vm_kernel': guest(decoder_initrd, sign_with=other)}))
        self.assertFalse(ok)
        self.assertIn('etc/fs/decoder_vm_kernel: its signature does not verify', detail)
        ok, detail = check(files(**{'etc/fs/fsvm_kernel': guest(fs_initrd, key=other)}))
        self.assertFalse(ok)
        self.assertIn('etc/fs/fsvm_kernel is not signed with the key of PREBUILT_IMAGES/pvmfw_embedded.avbpubkey', detail)
        unsigned = bytearray(guest(decoder_initrd))
        footer = struct.unpack('>QQQ', bytes(unsigned[-52:-28]))
        struct.pack_into('>I', unsigned, footer[1] + 28, 0)
        ok, detail = check(files(**{'etc/fs/decoder_vm_kernel': bytes(unsigned)}))
        self.assertFalse(ok)
        self.assertIn('etc/fs/decoder_vm_kernel is not signed', detail)
        ok, detail = check(files(**{'etc/fs/fsvm_kernel': b'plain kernel'}))
        self.assertFalse(ok)
        self.assertIn('etc/fs/fsvm_kernel: no AVB footer', detail)
        bare = signed_avb_image(b'k', [('boot', b'k', b's')])
        ok, detail = check(files(**{'etc/fs/fsvm_kernel': bare}))
        self.assertFalse(ok)
        self.assertIn('etc/fs/fsvm_kernel has no initrd_normal descriptor', detail)
        # Both valid pairs, each in the other VM's paths.
        ok, detail = check(files(**{'etc/fs/decoder_vm_kernel': guest(fs_initrd), 'etc/decoder_vm_initrd.img': fs_initrd,
                                    'etc/fs/fsvm_kernel': guest(decoder_initrd), 'etc/fsvm_initrd.img': decoder_initrd}))
        self.assertFalse(ok)
        self.assertIn("etc/decoder_vm_initrd.img does not hold its VM's files", detail)
        self.assertIn("etc/fsvm_initrd.img does not hold its VM's files", detail)
        # One more file, or a second archive the kernel would unpack too.
        more = newc('dev', 'dev/console', 'proc', 'init', 'bin/sh')
        ok, detail = check(files(**{'etc/fs/decoder_vm_kernel': guest(more), 'etc/decoder_vm_initrd.img': more}))
        self.assertFalse(ok)
        self.assertIn('extra bin/sh', detail)
        appended = decoder_initrd + newc('bin/sh')
        ok, detail = check(files(**{'etc/fs/decoder_vm_kernel': guest(appended), 'etc/decoder_vm_initrd.img': appended}))
        self.assertFalse(ok)
        self.assertIn('data after the cpio trailer', detail)
        hidden = decoder_initrd + b'\x1f\x8bcompressed'
        ok, detail = check(files(**{'etc/fs/decoder_vm_kernel': guest(hidden), 'etc/decoder_vm_initrd.img': hidden}))
        self.assertFalse(ok)
        self.assertIn('data after the cpio trailer', detail)
        # Test code in an initramfs.
        test = newc('dev', 'dev/console', 'proc', 'init', 'decoder_vm_init_test')
        ok, detail = check(files(**{'etc/fs/decoder_vm_kernel': guest(test), 'etc/decoder_vm_initrd.img': test}))
        self.assertFalse(ok)
        self.assertIn('etc/decoder_vm_initrd.img holds decoder_vm_init_test', detail)
        # A guest image missing from the APEX.
        missing = files()
        del missing['etc/decoder_vm_initrd.img']
        self.assertRaisesRegex(ValueError, 'no etc/decoder_vm_initrd.img in the erofs payload', check, missing)
        # A truncated vbmeta is a finding, not a crash.
        good = guest(decoder_initrd)
        cut = good[:-64][:len(kernel_bytes) + 100] + good[-64:]
        ok, detail = check(files(**{'etc/fs/decoder_vm_kernel': cut}))
        self.assertFalse(ok)
        self.assertIn('etc/fs/decoder_vm_kernel:', detail)

    def test_guest_kernels_are_the_pinned_guest_build(self):
        # Both packaged guest kernels are the guest kernel the Virtualization tree pins (guest/diamaneos/kernel), byte
        # for byte before the AVB footer: a release number check alone misses a same-release rebuild.
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        rule = rules['protected-vm-guest-images']
        self.assertEqual(rule.get('kernel_body'), {
            'bytes': 8378376, 'sha256': 'e48905de8a134108174975c02a25ae79d069b5a851a781c1ee0da233c998ce32'})
        erofs = bytes(1024) + bytes.fromhex('e2e1f5e0') + bytes(3068)
        data = io.BytesIO()
        with zipfile.ZipFile(data, 'w') as archive:
            archive.writestr('apex_payload.img', erofs)
        key = rsa_test_key()
        members = {'SYSTEM/apex/com.android.virt.apex': data.getvalue(),
                   'PREBUILT_IMAGES/pvmfw_embedded.avbpubkey': key[2]}
        decoder_initrd = newc('dev', 'dev/console', 'proc', 'init')
        fs_initrd = newc('bin', 'dev', 'mnt', 'proc', 'sys', 'init', 'bin/fsck.exfat', 'bin/fsck_msdos',
                         'bin/mkfs.exfat', 'bin/newfs_msdos')
        patch = mock.patch.object(subject.guest_contract, 'ROLE_DIGESTS', {
            role: (len(data), hashlib.sha256(data).hexdigest()) for role, data in
            [('decoder_vm', decoder_initrd), ('fsvm', fs_initrd)]})
        patch.start()
        self.addCleanup(patch.stop)
        pinned, rebuilt = b'pinned guest kernel', b'rebuilt guest kernel'
        rule = dict(rule, kernel_body={'bytes': len(pinned), 'sha256': hashlib.sha256(pinned).hexdigest()})

        def guest(kernel, initrd):
            return signed_avb_image(kernel, [('boot', kernel, b'salt1'), ('initrd_normal', initrd, b'salt2'),
                                             ('initrd_debug', initrd, b'salt3')])

        def check(decoder_kernel, fs_kernel):
            content = {'etc/fs/decoder_vm_kernel': guest(decoder_kernel, decoder_initrd),
                       'etc/decoder_vm_initrd.img': decoder_initrd,
                       'etc/fs/fsvm_kernel': guest(fs_kernel, fs_initrd), 'etc/fsvm_initrd.img': fs_initrd}

            def run(args):
                out = Path(str(args[0]).split('=', 1)[1])
                for name, value in content.items():
                    (out / name).parent.mkdir(parents=True, exist_ok=True)
                    (out / name).write_bytes(value)
                return ''
            return subject.rule_apex_guest_images(rule, self.harness(members, tools=FakeTools({('fsck.erofs',): run})))
        ok, detail = check(pinned, pinned)
        self.assertTrue(ok, detail)
        for decoder_kernel, fs_kernel, wrong in ((rebuilt, pinned, 'etc/fs/decoder_vm_kernel'),
                                                 (pinned, rebuilt, 'etc/fs/fsvm_kernel')):
            ok, detail = check(decoder_kernel, fs_kernel)
            self.assertFalse(ok)
            self.assertIn(f'{wrong} is not the pinned guest kernel', detail)

    def test_protected_vm_service_and_policy_rules(self):
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        present = {path: b'x' for path in rules['protected-vm-services']['paths']}
        self.assertTrue(subject.rule_files_present(rules['protected-vm-services'], self.harness(present))[0])
        ok, detail = subject.rule_files_present(rules['protected-vm-services'], self.harness(
            {k: v for k, v in present.items() if 'fsvmd' not in k}))
        self.assertFalse(ok)
        self.assertIn('SYSTEM_EXT/bin/fsvmd', detail)
        self.assertFalse(subject.rule_files_absent(rules['protected-vm-test-apps-absent'], self.harness(
            {'SYSTEM_EXT/app/DiamaneOSSanitizerTest/DiamaneOSSanitizerTest.apk': b'x'}))[0])
        seapp = (b'user=_app seinfo=platform isPrivApp=true name=de.diamaneos.sanitizer domain=decode_service_app '
                 b'type=app_data_file levelFrom=user\n')
        self.assertTrue(subject.rule_text(rules['decode-service-domain'], self.harness(
            {'SYSTEM_EXT/etc/selinux/system_ext_seapp_contexts': seapp}))[0])
        self.assertFalse(subject.rule_text(rules['decode-service-domain'], self.harness(
            {'SYSTEM_EXT/etc/selinux/system_ext_seapp_contexts': seapp.replace(b'decode_service_app', b'platform_app')}))[0])
        # The pool's users: exactly the decode service's and fsvmd's VM managers (cards and OBB images), shell's too
        # and the exact privileged test helper's manager on userdebug.
        base = (b'(type gunyah_vm_pool_device)\n(type decode_service_app_virtualizationmanager)\n'
                b'(type fsvmd_virtualizationmanager)\n(type fsvmd_obb_virtualizationmanager)\n'
                b'(type shell_virtualizationmanager)\n(type decode_test_app_virtualizationmanager)\n(type decode_test_app)\n(type fsvmd)\n'
                b'(typeattribute gunyah_vm_pool_client)\n'
                b'(typeattributeset gunyah_vm_pool_client (decode_service_app_virtualizationmanager '
                b'fsvmd_obb_virtualizationmanager fsvmd_virtualizationmanager))\n'
                b'(allow gunyah_vm_pool_client gunyah_vm_pool_device (chr_file (open read ioctl)))\n'
                b'(allow fsvmd fsvmd_virtualizationmanager (vsock_socket (read write setopt)))\n')
        cil = 'SYSTEM_EXT/etc/selinux/system_ext_sepolicy.cil'
        user, debug = rules['vm-pool-clients-user'], rules['vm-pool-clients-userdebug']
        others = {name.replace('*', '202604'): b'' for name in user['files'] if name != cil}

        def policy(text):
            return self.harness(dict(others, **{cil: text}))
        self.assertEqual((user['variants'], debug['variants']), (['user'], ['userdebug']))
        self.assertTrue(subject.rule_sepolicy_sources(user, policy(base))[0])
        with_shell = base.replace(b'fsvmd_virtualizationmanager))', b'fsvmd_virtualizationmanager shell_virtualizationmanager))')
        with_test = with_shell.replace(b'shell_virtualizationmanager))',
                                       b'shell_virtualizationmanager decode_test_app_virtualizationmanager))')
        self.assertTrue(subject.rule_sepolicy_sources(debug, policy(with_test))[0])
        self.assertFalse(subject.rule_sepolicy_sources(debug, policy(with_shell))[0])
        self.assertFalse(subject.rule_sepolicy_sources(user, policy(with_test))[0])
        app_access = with_test + b'(allow decode_test_app gunyah_vm_pool_device (chr_file (open)))\n'
        self.assertFalse(subject.rule_sepolicy_sources(debug, policy(app_access))[0])
        ok, detail = subject.rule_sepolicy_sources(user, policy(with_shell))
        self.assertFalse(ok)
        self.assertIn('shell_virtualizationmanager', detail)
        self.assertTrue(subject.rule_sepolicy_allows(rules['fsvmd-vsock-timeouts'], self.harness({cil: base}))[0])
        self.assertFalse(subject.rule_sepolicy_allows(rules['fsvmd-vsock-timeouts'], self.harness(
            {cil: base.replace(b' setopt)', b')')}))[0])

    def test_file_presence_absence_and_symlinks(self):
        v = self.harness({'VENDOR/bin/a': b'x', 'SYSTEM_EXT/priv-app/Old/Old.apk': b'x'},
                         symlinks={'VENDOR/etc/link.xml': 'target.xml'})
        self.assertTrue(subject.rule_files_present({'paths': ['VENDOR/bin/a']}, v)[0])
        self.assertFalse(subject.rule_files_present({'paths': ['VENDOR/bin/b']}, v)[0])
        self.assertFalse(subject.rule_files_absent({'paths': ['SYSTEM_EXT/priv-app/Old']}, v)[0])
        self.assertTrue(subject.rule_files_absent({'paths': ['VENDOR/bin/b']}, v)[0])
        self.assertFalse(subject.rule_files_absent({'paths': ['VENDOR/etc/link.xml']}, v)[0])
        self.assertTrue(subject.rule_symlink({'path': 'VENDOR/etc/link.xml', 'target': 'target.xml'}, v)[0])
        self.assertFalse(subject.rule_symlink({'path': 'VENDOR/etc/link.xml', 'target': 'other.xml'}, v)[0])

    def test_text_rules(self):
        v = self.harness({'VENDOR/etc/a.rc': b'on boot\n    write /x 1\n', 'VENDOR/etc/init/b.rc': b'service x\n',
                          'VENDOR/etc/vintf/manifest/one.xml': b'<hal>android.hardware.sensors</hal>',
                          'VENDOR/etc/vintf/manifest/two.xml': b'<hal>other</hal>'})
        ok = lambda rule: subject.rule_text(rule, v)[0]
        self.assertTrue(ok({'files': ['VENDOR/etc/a.rc'], 'lines': ['    write /x 1'], 'contains': ['on boot']}))
        self.assertFalse(ok({'files': ['VENDOR/etc/a.rc'], 'lines': ['write /x 1']}))
        self.assertTrue(ok({'files': ['VENDOR/etc/a.rc'], 'regex': [r'^ +write /x \d$']}))
        self.assertFalse(ok({'files': ['VENDOR/etc/a.rc'], 'absent_regex': [r'^on boot$']}))
        self.assertTrue(ok({'files': ['VENDOR/etc/init/**'], 'absent': ['zygote-start']}))
        self.assertTrue(ok({'files': ['VENDOR/etc/vintf/manifest/*.xml'], 'match': 'any', 'contains': ['android.hardware.sensors']}))
        self.assertFalse(ok({'files': ['VENDOR/etc/vintf/manifest/*.xml'], 'contains': ['android.hardware.sensors']}))
        self.assertFalse(ok({'files': ['VENDOR/etc/missing.rc'], 'contains': ['x']}))
        self.assertTrue(ok({'files': ['VENDOR/etc/missing.rc'], 'contains': ['x'], 'optional': True}))

    def test_property_rules(self):
        v = self.harness({'VENDOR/build.prop': b'a=1\nb=true\nb=true\nc=2\nc=3\n# d=1\n'})
        ok = lambda rule: subject.rule_properties(dict(file='VENDOR/build.prop', **rule), v)[0]
        self.assertTrue(ok({'equals': ['a=1']}))
        self.assertFalse(ok({'equals': ['b=true']}))
        self.assertTrue(ok({'equals': ['b=true'], 'mode': 'all'}))
        self.assertFalse(ok({'equals': ['c=2'], 'mode': 'all'}))
        self.assertTrue(ok({'absent': ['d']}))
        self.assertFalse(ok({'absent': ['a']}))

    def test_fingerprint_prefix(self):
        v = self.harness({'PRODUCT/etc/build.prop': b'ro.product.build.fingerprint=Fairphone/FP6/FP6:17/X/test.1:user/test-keys\n',
                          'VENDOR/build.prop': b'ro.vendor.build.fingerprint=generic/x\n'})
        rule = {'files': ['PRODUCT/etc/build.prop'], 'key': 'build.fingerprint', 'prefix': 'Fairphone/FP6/FP6:'}
        self.assertTrue(subject.rule_property_prefix(rule, v)[0])
        rule['files'].append('VENDOR/build.prop')
        self.assertFalse(subject.rule_property_prefix(rule, v)[0])

    def test_sepolicy_exclusive_and_attribute_expansion(self):
        cil = (b'(typeattributeset dev_type (pmsg_device other_device))\n'
               b'(typeattributeset base_typeattr_9 (and (dev_type ) (not (other_device ))))\n'
               b'(allow vendor_init base_typeattr_9 (chr_file (getattr setattr)))\n'
               b'(allow hal_audio_default vendor_hal_audio_internal_hwservice (hwservice_manager (add find)))\n')
        v = self.harness({'SYSTEM/etc/selinux/plat_sepolicy.cil': cil})
        allows = {'files': ['SYSTEM/etc/selinux/plat_sepolicy.cil'], 'source': 'vendor_init', 'target': 'pmsg_device',
                  'cls': 'chr_file', 'perm': 'setattr'}
        self.assertTrue(subject.rule_sepolicy_allows(allows, v)[0])
        self.assertFalse(subject.rule_sepolicy_allows(dict(allows, target='other_device'), v)[0])
        self.assertFalse(subject.rule_sepolicy_allows(dict(allows, perm='write'), v)[0])
        exclusive = {'file': 'SYSTEM/etc/selinux/plat_sepolicy.cil', 'target': 'vendor_hal_audio_internal_hwservice',
                     'cls': 'hwservice_manager', 'allowed': ['hal_audio_default']}
        self.assertTrue(subject.rule_sepolicy_exclusive(exclusive, v)[0])
        v = self.harness({'SYSTEM/etc/selinux/plat_sepolicy.cil': cil + b'(allow untrusted_app vendor_hal_audio_internal_hwservice (hwservice_manager (find)))\n'})
        self.assertFalse(subject.rule_sepolicy_exclusive(exclusive, v)[0])

    def test_policy_rules_read_every_input_and_every_attribute_statement(self):
        # Review 2d L4: an attribute set in two files keeps both, a missing input fails every policy rule, a rule on
        # self counts the domain itself, and an ioctl list may be exclusive.
        plat, vendor = 'SYSTEM/etc/selinux/plat_sepolicy.cil', 'VENDOR/etc/selinux/vendor_sepolicy.cil'
        members = {plat: b'(type src)\n(type x)\n(type y)\n(typeattributeset tgt (x))\n'
                         b'(allow src tgt (file (write)))\n',
                   vendor: b'(typeattributeset tgt (y))\n'}
        allows = {'files': [plat, vendor], 'source': 'src', 'target': 'x', 'cls': 'file', 'perm': 'write'}
        self.assertTrue(subject.rule_sepolicy_allows(allows, self.harness(members))[0])
        self.assertTrue(subject.rule_sepolicy_allows(dict(allows, target='y'), self.harness(members))[0])
        missing = 'ODM/etc/selinux/odm_sepolicy.cil'
        for rule in (dict(allows, files=[plat, vendor, missing]),
                     {'type': 'sepolicy_denied', 'files': [plat, missing], 'domain': 'src', 'classes': ['tcp_socket'],
                      'perms': ['create']},
                     {'type': 'sepolicy_sources', 'files': [plat, missing], 'target': 'x', 'cls': 'file',
                      'perm': 'write', 'allowed': ['src']},
                     {'type': 'sepolicy_xperms', 'files': [plat, missing], 'target': 'x', 'cls': 'file',
                      'sources': ['src'], 'allowed': ['0x1']},
                     {'type': 'sepolicy_dormant', 'files': [plat, missing], 'domains': ['src'],
                      'contexts': [plat]}):
            with self.subTest(rule=rule.get('type', 'sepolicy_allows')):
                check = subject.RULES[rule.get('type', 'sepolicy_allows')]
                ok, detail = check(rule, self.harness(members, policy_inputs=False))
                self.assertFalse(ok)
                self.assertIn('policy input missing: ' + missing, detail)
        sockets = {plat: b'(type vold)\n(type fsvmd_launcher)\n(type other)\n'
                         b'(typeattributeset domain (vold fsvmd_launcher other))\n'
                         b'(allow domain self (unix_stream_socket (connectto)))\n'
                         b'(allow vold fsvmd_launcher (unix_stream_socket (connectto)))\n'}
        callers = {'files': [plat], 'target': 'fsvmd_launcher', 'cls': 'unix_stream_socket', 'perm': 'connectto',
                   'allowed': ['fsvmd_launcher', 'vold'], 'exact': True}
        self.assertEqual((True, 'exactly fsvmd_launcher, vold'),
                         subject.rule_sepolicy_sources(callers, self.harness(sockets)))
        wider = {plat: sockets[plat] + b'(allow other fsvmd_launcher (unix_stream_socket (connectto)))\n'}
        self.assertEqual((False, 'also other'), subject.rule_sepolicy_sources(callers, self.harness(wider)))
        pool = {plat: b'(type mgr)\n(type other)\n(type gunyah_vm_pool_device)\n'
                      b'(allow mgr gunyah_vm_pool_device (chr_file (open read ioctl)))\n'
                      b'(allowx mgr gunyah_vm_pool_device (ioctl chr_file (0x4130)))\n'}
        xperms = {'files': [plat], 'target': 'gunyah_vm_pool_device', 'cls': 'chr_file', 'sources': ['mgr'],
                  'allowed': ['0x4130'], 'exclusive': True}
        self.assertTrue(subject.rule_sepolicy_xperms(xperms, self.harness(pool))[0])
        other = {plat: pool[plat] + b'(allow other gunyah_vm_pool_device (chr_file (ioctl)))\n'}
        self.assertEqual((False, 'also ioctl from other'), subject.rule_sepolicy_xperms(xperms, self.harness(other)))

    def test_review_2d_hooks_name_the_code_as_it_is(self):
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        vold = rules['vold-cards-in-vm-hooks']['functions']
        # Review 2d B1: vold partitions a card in the VM (partitionPublicInVm inlined into partitionPublic calls
        # partitionInVm), and refuses new adoptable storage: vold's partition entry, into which partitionMixed is
        # inlined, calls RefuseNewAdoption and starts no program.
        self.assertIn('android::vold::Disk::partitionInVm', vold['android::vold::Disk::partitionPublic']['calls'])
        entry = vold['android::vold::VoldNativeService::partition']
        self.assertEqual(['android::vold::RefuseNewAdoption'], entry['calls'])
        self.assertIn('android::vold::ForkExecvp', entry['never'])
        self.assertNotIn('beforePartitionInVm', json.dumps(rules['vold-cards-in-vm-hooks']))
        self.assertEqual(['android::vold::ObbVolume::cleanupInVm'], vold['android::vold::ObbVolume::doUnmount']['calls'])
        self.assertIn('android::vold::vfat::Check', rules['vold-cards-in-vm-hooks']['absent'])
        self.assertIn('android::vold::exfat::Check', rules['vold-cards-in-vm-hooks']['absent'])
        from tests.build.test_code_calls import make_elf
        renamed = {'android::vold::Disk::partitionPublic': [('bl', 'android::vold::Disk::beforePartitionInVm'),
                                                             ('bl', 'android::vold::Disk::isVmDisk'), 'nop'],
                   'android::vold::Disk::beforePartitionInVm': ['nop'], 'android::vold::Disk::isVmDisk': ['nop']}
        rule = {'type': 'elf_calls', 'file': 'SYSTEM/bin/vold',
                'functions': {'android::vold::Disk::partitionPublic':
                              vold['android::vold::Disk::partitionPublic']}}
        self.assertEqual((False, 'android::vold::Disk::partitionPublic does not call '
                                 'android::vold::Disk::partitionInVm'),
                         subject.rule_elf_calls(rule, self.harness({'SYSTEM/bin/vold': make_elf(renamed)})))
        server = rules['system-server-image-hooks']
        self.assertEqual('SYSTEM/framework/services.jar', server['file'])
        self.assertTrue(any('FabricatedFileValues;->enforceCaller' in c for m in server['methods'].values()
                            for c in m['calls']))
        self.assertEqual({'write', 'append'}, set(rules['sd-hold-writers']['perms']))
        self.assertTrue(rules['sd-hold-writers']['exact'] and rules['sd-hold-setters']['exact'])

    def test_webapp_aapt2_rule_reads_the_apex_binary(self):
        from tests.build.test_code_calls import make_elf
        rule = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}[
            'webapp-aapt2-parses-no-image']
        seen = []
        original = subject.apex_file

        def binary(functions):
            subject.apex_file = lambda v, names, inside: (seen.append((names, inside)), ('', make_elf(functions)))[1]
            try:
                return subject.rule_elf_calls(rule, self.harness({}))
            finally:
                subject.apex_file = original
        device = {'aapt::CompileCommand::Action': ['nop']}
        self.assertTrue(binary(device)[0])
        self.assertEqual((['SYSTEM/apex/com.android.webapp.apex', 'SYSTEM/apex/com.android.webapp.capex'], 'bin/aapt2'),
                         seen[0])
        stock = {'aapt::CompileCommand::Action': [('bl', 'android::ReadPng'), 'nop'], 'android::ReadPng': ['nop'],
                 'android::Png::process': ['nop']}
        ok, detail = binary(stock)
        self.assertFalse(ok)
        self.assertIn('has android::ReadPng', detail)

    def test_an_apex_file_is_read_from_the_compressed_apex_too(self):
        seen = []
        original = subject.apex_file
        subject.apex_file = lambda v, names, inside: (seen.append(names), ('', b'x'))[1]
        try:
            self.assertEqual(b'x', subject.installed_bytes(None, 'SYSTEM/apex/com.android.virt.apex!bin/crosvm'))
        finally:
            subject.apex_file = original
        self.assertEqual([['SYSTEM/apex/com.android.virt.apex', 'SYSTEM/apex/com.android.virt.capex']], seen)

    def test_sepolicy_sources_expands_attributes_across_files(self):
        plat = (b'(type apexd)\n(type vold)\n(type sysfs)\n(type sysfs_batteryinfo)\n'
                b'(typeattributeset sysfs_type (sysfs sysfs_batteryinfo))\n'
                b'(typeattributeset base_typeattr_1 (and (sysfs_type ) (not (sysfs_batteryinfo ))))\n'
                b'(allow apexd sysfs_type (file (read open)))\n'
                b'(allow vold base_typeattr_1 (file (read open)))\n')
        mapping = b'(typeattributeset sysfs_type_202604 (sysfs_type))\n'
        vendor = (b'(type vendor_serial)\n(type vendor_other)\n(type hal_x_default)\n(type hal_y_default)\n'
                  b'(typeattributeset sysfs_type (vendor_serial vendor_other))\n'
                  b'(typeattributeset base_typeattr_2 (and (sysfs_type ) (not (vendor_serial ))))\n'
                  b'(allow hal_x_default base_typeattr_2 (file (read open)))\n'
                  b'(allow hal_y_default vendor_other (file (read open)))\n')
        members = {'SYSTEM/etc/selinux/plat_sepolicy.cil': plat,
                   'SYSTEM/etc/selinux/mapping/202604.cil': mapping,
                   'SYSTEM/etc/selinux/mapping/202604.compat.cil': b'(allow hal_y_default sysfs_type (file (read)))\n',
                   'VENDOR/etc/selinux/vendor_sepolicy.cil': vendor}
        rule = {'files': ['SYSTEM/etc/selinux/plat_sepolicy.cil', 'SYSTEM/etc/selinux/mapping/*.cil',
                          'VENDOR/etc/selinux/vendor_sepolicy.cil'],
                'target': 'vendor_serial', 'cls': 'file', 'perm': 'read', 'allowed': ['apexd', 'vold']}
        self.assertTrue(subject.rule_sepolicy_sources(rule, self.harness(members))[0])
        self.assertFalse(subject.rule_sepolicy_sources(dict(rule, allowed=['apexd']), self.harness(members))[0])
        leaky = dict(members)
        leaky['VENDOR/etc/selinux/vendor_sepolicy.cil'] = vendor + b'(allow hal_y_default sysfs_type (file (read)))\n'
        ok, detail = subject.rule_sepolicy_sources(rule, self.harness(leaky))
        self.assertFalse(ok)
        self.assertIn('hal_y_default', detail)
        self.assertFalse(subject.rule_sepolicy_sources(dict(rule, target='absent_type'), self.harness(members))[0])

    def test_sepolicy_denied_finds_grants_through_attributes(self):
        plat = (b'(type app_a)\n(type app_b)\n(type port)\n'
                b'(typeattributeset netdomain (app_b))\n'
                b'(typeattributeset appdomain (app_a app_b))\n'
                b'(allow appdomain self (unix_stream_socket (create connect)))\n'
                b'(allow netdomain self (tcp_socket (create connect)))\n'
                b'(allow netdomain port (tcp_socket (name_connect)))\n')
        members = {'SYSTEM/etc/selinux/plat_sepolicy.cil': plat}
        rule = {'files': ['SYSTEM/etc/selinux/plat_sepolicy.cil'], 'domain': 'app_a',
                'classes': ['tcp_socket', 'udp_socket'], 'perms': ['create', 'name_connect']}
        self.assertTrue(subject.rule_sepolicy_denied(rule, self.harness(members))[0])
        ok, detail = subject.rule_sepolicy_denied(dict(rule, domain='app_b'), self.harness(members))
        self.assertFalse(ok)
        self.assertIn('tcp_socket self through netdomain', detail)
        self.assertIn('tcp_socket port through netdomain', detail)
        self.assertTrue(subject.rule_sepolicy_denied(dict(rule, domain='app_b', perms=['bind']),
                                                     self.harness(members))[0])
        # A target left out by name: only that one.
        blocks = {'SYSTEM/etc/selinux/plat_sepolicy.cil': b'(type obb)\n(type apex_dm_device)\n(type card)\n'
                  b'(typeattributeset vmm (obb))\n(allow vmm apex_dm_device (blk_file (open read)))\n'}
        cards = {'files': ['SYSTEM/etc/selinux/plat_sepolicy.cil'], 'domains': ['obb'], 'classes': ['blk_file'],
                 'perms': ['open', 'read'], 'except_targets': ['apex_dm_device']}
        self.assertEqual((True, 'none allowed'), subject.rule_sepolicy_denied(cards, self.harness(blocks)))
        more = {k: v + b'(allow vmm card (blk_file (read)))\n' for k, v in blocks.items()}
        ok, detail = subject.rule_sepolicy_denied(cards, self.harness(more))
        self.assertFalse(ok)
        self.assertIn('blk_file card through vmm', detail)
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        self.assertEqual(['apex_dm_device'], rules['fsvmd-obb-no-card']['except_targets'])
        self.assertFalse(subject.rule_sepolicy_denied(dict(rule, domain='absent'), self.harness(members))[0])

    def test_soc_serial_and_thermal_hal_rules(self):
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        ueventd = (b'/sys/devices/soc0         serial_number    0400   root   root\n'
                   b'/sys/devices/virtual/thermal/thermal_zone*   trip_point_1_temp   0664   root   system\n'
                   b'/sys/devices/virtual/thermal/thermal_zone*   trip_point_1_hyst   0664   root   system\n'
                   b'/sys/devices/platform/soc/1d84000.ufshc   string_descriptors/serial_number   0400   root   root\n'
                   b'/sys/devices/platform/soc/1d84000.ufshc/host0/target0:0:0/0:0:0:*   vpd_pg80   0400   root   root\n'
                   b'/sys/devices/platform/soc/1d84000.ufshc/host0/target0:0:0/0:0:0:*   vpd_pg83   0400   root   root\n')
        rc = (b'service vendor.thermal-hal /vendor/bin/hw/android.hardware.thermal-service.qti\n'
              b'    interface aidl android.hardware.thermal.IThermal/default\n'
              b'    class hal\n    user system\n    group system\n    override\n')
        cil = b'(genfscon sysfs "/devices/soc0/serial_number" (u object_r vendor_sysfs_soc_serial ((s0) (s0))))\n'
        v = self.harness({'VENDOR/etc/ueventd.rc': ueventd, 'VENDOR/etc/init/init.fp6.thermal.rc': rc,
                          'VENDOR/etc/selinux/vendor_sepolicy.cil': cil})
        for rule_id in ('soc-serial-root-only', 'thermal-hal-trip-nodes', 'thermal-hal-as-system', 'soc-serial-label',
                        'ufs-serial-root-only'):
            self.assertTrue(subject.rule_text(rules[rule_id], v)[0], rule_id)
        v = self.harness({'VENDOR/etc/ueventd.rc': ueventd.replace(b'0400', b'0444'),
                          'VENDOR/etc/init/init.fp6.thermal.rc': rc.replace(b'user system', b'user root'),
                          'VENDOR/etc/selinux/vendor_sepolicy.cil':
                              cil + b'(allow hal_graphics_composer_default vendor_sysfs_soc_serial (file (read)))\n'})
        for rule_id in ('soc-serial-root-only', 'thermal-hal-as-system', 'soc-serial-label', 'ufs-serial-root-only'):
            self.assertFalse(subject.rule_text(rules[rule_id], v)[0], rule_id)

    def test_boot_hal_rules(self):
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        rc = (b'# Runs as its own user with CAP_SYS_RAWIO only.\n'
              b'service vendor.boot-qti /vendor/bin/hw/android.hardware.boot-service.qti\n'
              b'    class early_hal\n    user vendor_bootctl\n    group vendor_bootctl\n    capabilities SYS_RAWIO\n')
        ueventd = (b'/dev/block/sdb            0660   root       vendor_bootctl\n'
                   b'/dev/block/sdc            0660   root       vendor_bootctl\n'
                   b'/dev/block/sde            0660   root       vendor_bootctl\n'
                   b'/dev/block/platform/soc/1d84000.ufshc/by-name/misc   0660   root   vendor_bootctl\n'
                   b'/dev/ufs-bsg*             0660   root       vendor_bootctl\n')
        good = {'VENDOR/etc/init/android.hardware.boot-service.qti.rc': rc, 'VENDOR/etc/ueventd.rc': ueventd,
                'VENDOR/etc/passwd': b'vendor_bootctl::2996:2996::/:\n', 'VENDOR/etc/group': b'vendor_bootctl::2996:\n'}
        for rule_id in ('boot-hal-own-user', 'boot-hal-users', 'boot-hal-nodes'):
            self.assertTrue(subject.rule_text(rules[rule_id], self.harness(good))[0], rule_id)
        for rule_id, name, data in (
                ('boot-hal-own-user', 'VENDOR/etc/init/android.hardware.boot-service.qti.rc',
                 rc.replace(b'user vendor_bootctl', b'user root')),
                ('boot-hal-own-user', 'VENDOR/etc/init/android.hardware.boot-service.qti.rc',
                 rc.replace(b'    capabilities SYS_RAWIO\n', b'')),
                ('boot-hal-nodes', 'VENDOR/etc/ueventd.rc', ueventd + b'/dev/block/sda            0660   root   vendor_bootctl\n'),
                ('boot-hal-nodes', 'VENDOR/etc/ueventd.rc', ueventd.replace(b'/dev/block/sde ', b'/dev/block/sdf ')),
                ('boot-hal-users', 'VENDOR/etc/group', b'vendor_other::2996:\n')):
            self.assertFalse(subject.rule_text(rules[rule_id], self.harness(dict(good, **{name: data})))[0], rule_id)

    def test_eud_bluetooth_contexts_and_gralloc_rules(self):
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        cil = b'(genfscon sysfs "/module/eud/parameters/enable" (u object_r vendor_sysfs_eud_enable ((s0) (s0))))\n'
        v = self.harness({'VENDOR/etc/selinux/vendor_sepolicy.cil': cil,
                          'VENDOR/etc/init/init.qcom.rc': b'on boot\n    write /sys/module/x/parameters/y 1\n',
                          'VENDOR/etc/selinux/vendor_hwservice_contexts':
                              b'vendor.qti.hardware.fm::IFmHci u:object_r:vendor_hal_fm_hwservice:s0\n',
                          'VENDOR/lib64/libgrallocutils.so': b'\x7fELF qdgralloc',
                          'VENDOR/lib64/libgralloccore.so': b'\x7fELF qdgralloc'})
        for rule_id in ('eud-enable-label', 'eud-stays-off', 'no-bluetooth-value-add-contexts', 'gralloc-no-libubwcp'):
            self.assertTrue(subject.rule_text(rules[rule_id], v)[0], rule_id)
        v = self.harness({'VENDOR/etc/selinux/vendor_sepolicy.cil':
                              cil + b'(allow vendor_hal_usb_qti vendor_sysfs_eud_enable (file (open write)))\n',
                          'VENDOR/etc/init/init.qcom.rc': b'on boot\n    write /sys/module/eud/parameters/enable 1\n',
                          'VENDOR/etc/selinux/vendor_hwservice_contexts':
                              b'com.dsi.ant::IAnt u:object_r:hal_bluetooth_hwservice:s0\n',
                          'VENDOR/lib64/libgrallocutils.so': b'\x7fELF libubwcp.so\x00',
                          'VENDOR/lib64/libgralloccore.so': b'\x7fELF'})
        for rule_id in ('eud-enable-label', 'eud-stays-off', 'no-bluetooth-value-add-contexts', 'gralloc-no-libubwcp'):
            self.assertFalse(subject.rule_text(rules[rule_id], v)[0], rule_id)
        self.assertFalse(subject.rule_text(rules['eud-stays-off'], self.harness(
            {'VENDOR_DLKM/lib/modules/modules.options': b'options eud enable=1\n'}))[0])
        cold = rules['restarts-stay-cold']
        self.assertTrue(subject.rule_text(cold, self.harness({'VENDOR/etc/init/hw/init.qcom.rc': b'on boot\n'}))[0])
        self.assertFalse(subject.rule_text(cold, self.harness(
            {'SYSTEM/etc/init/hw/init.rc': b'on init\n    write /sys/kernel/reboot/mode warm\n'}))[0])
        plat = (b'(type ueventd)\n(type vendor_init)\n(type vold)\n(type sysfs)\n'
                b'(typeattributeset sysfs_type (sysfs))\n'
                b'(allow ueventd sysfs_type (file (open write)))\n(allow vendor_init sysfs_type (file (write)))\n'
                b'(allow vold sysfs (file (open write)))\n')
        vendor = b'(type vendor_sysfs_eud_enable)\n(typeattributeset sysfs_type (vendor_sysfs_eud_enable))\n'
        writers = rules['eud-enable-writers']
        policy = {name: b'' for name in writers['files'] if '*' not in name}
        policy.update({'SYSTEM/etc/selinux/plat_sepolicy.cil': plat, 'VENDOR/etc/selinux/vendor_sepolicy.cil': vendor})
        self.assertTrue(subject.rule_sepolicy_sources(writers, self.harness(policy))[0])
        policy['VENDOR/etc/selinux/vendor_sepolicy.cil'] = vendor + b'(allow vold vendor_sysfs_eud_enable (file (write)))\n'
        self.assertFalse(subject.rule_sepolicy_sources(writers, self.harness(policy))[0])

    def test_adb_network_and_display_colour_rules(self):
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        clean = {'SYSTEM/build.prop': b'ro.adb.secure=1\n', 'VENDOR/build.prop': b'ro.vendor.x=1\n',
                 'VENDOR/etc/init/a.rc': b'service a /vendor/bin/a\n'}
        self.assertTrue(subject.rule_text(rules['no-adb-over-network'], self.harness(clean))[0])
        self.assertFalse(subject.rule_text(rules['no-adb-over-network'], self.harness(
            dict(clean, **{'VENDOR/etc/init/a.rc': b'on boot\n    setprop persist.adb.tcp.port 5555\n'})))[0])
        policy = {'VENDOR/etc/selinux/vendor_sepolicy.cil': b'(typeattribute vendor_hal_display_color)\n',
                  'VENDOR/etc/selinux/vendor_file_contexts': b'/vendor/bin/x u:object_r:x_exec:s0\n',
                  'VENDOR/etc/selinux/vendor_service_contexts': b'x u:object_r:x_service:s0\n'}
        self.assertTrue(subject.rule_text(rules['no-display-colour-policy'], self.harness(policy))[0])
        self.assertFalse(subject.rule_text(rules['no-display-colour-policy'], self.harness(
            dict(policy, **{'VENDOR/etc/selinux/vendor_sepolicy.cil': b'(type vendor_hal_display_color_default)\n'})))[0])

    def test_vm_pool_counters_have_their_own_labels(self):
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        rule = rules['vm-pool-counter-labels']
        plain = ('size_bytes', 'free_bytes', 'reserved_bytes', 'lost_bytes', 'ordinary_lost_bytes', 'vm_pieces',
                 'vm_pieces_uncertain', 'vm_l3_tables', 'vm_l3_uncertain')
        maximums = ('vm_pieces_max', 'vm_l3_max')
        line = '(genfscon sysfs "/devices/virtual/misc/gunyah_vm_pool/%s" (u object_r %s ((s0) (s0))))\n'
        lines = {n: line % (n, 'sysfs_gunyah_vm_pool') for n in plain}
        lines.update({n: line % (n, 'sysfs_gunyah_vm_pool_max') for n in maximums})
        check = lambda text: subject.rule_text(rule, self.harness(
            {'SYSTEM_EXT/etc/selinux/system_ext_sepolicy.cil': text.encode()}))[0]
        self.assertTrue(check(''.join(lines.values())))
        for name, text in lines.items():
            others = ''.join(t for n, t in lines.items() if n != name)
            # A counter without its own label is the generic sysfs one, which no neverallow of the pool covers.
            self.assertFalse(check(others), name)
        # The two maximums are the ones root writes: the label the write neverallow names.
        for name in maximums:
            self.assertFalse(check(''.join(lines.values()).replace(lines[name], line % (name, 'sysfs_gunyah_vm_pool'))))
        self.assertFalse(check(''.join(lines.values()).replace(
            lines['free_bytes'], line % ('free_bytes', 'sysfs_gunyah_vm_pool_max'))))

    def test_wifi_wake_rules(self):
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        ini = 'VENDOR/etc/wifi/qca6750/WCNSS_qcom_cfg.ini'
        overlay = 'VENDOR/etc/wifi/wpa_supplicant_overlay.conf'
        good = {ini: b'gDot11Mode=0\ngEnableWoW=2\nEND\n\n# Note\n',
                overlay: b'disable_scan_offload=1\np2p_disabled=1\n'}
        for rule_id in ('wifi-no-magic-packet-wake', 'wifi-no-wowlan-triggers'):
            self.assertTrue(subject.rule_text(rules[rule_id], self.harness(good))[0], rule_id)
        for members in ({ini: b'gDot11Mode=0\nEND\n'}, {ini: b'gEnableWoW=3\ngEnableWoW=2\nEND\n'},
                        {ini: b'END\ngEnableWoW=2\n'}):
            self.assertFalse(subject.rule_text(rules['wifi-no-magic-packet-wake'], self.harness(members))[0])
        self.assertFalse(subject.rule_text(rules['wifi-no-wowlan-triggers'], self.harness(
            {overlay: good[overlay] + b'wowlan_triggers=magic_pkt\n'}))[0])

    def test_usb_port_control_rules(self):
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        node = b'/sys/devices/platform/soc/a600000.ssusb/data_path_enable'
        old = b'/sys/devices/platform/soc/a600000.ssusb/dynamic_disable'
        sic = b'/sys/class/qcom-battery/suspend_input_current'
        rc = (b'on early-boot && property:ro.debuggable=0\n    write ' + node + b' 0\n'
              b'    wait ' + sic + b' 5\n    write ' + sic + b' 1\n\n'
              b'on boot && property:ro.debuggable=0\n    write ' + sic + b' 1\n\n'
              b'on early-boot && property:ro.debuggable=1\n    wait ' + sic + b' 5\n    write ' + sic + b' 0\n\n'
              b'on charger\n    write ' + sic + b' 0\n    wait ' + node + b' 5\n    write ' + node + b' 1\n\n'
              b'on shutdown\n    write ' + sic + b' 0\n\n'
              b'on property:sys.port_security_mode=ports_disabled\n    write ' + node + b' -2\n'
              b'    write ' + sic + b' 1\n\n'
              b'on property:sys.port_security_mode=charging-only_immediate\n    write ' + sic + b' 0\n'
              b'    write ' + node + b' 0\n\n'
              b'on property:sys.port_security_mode=charging-only\n    write ' + sic + b' 0\n'
              b'    write ' + node + b' -1\n\n'
              b'on property:sys.port_security_mode=ports_enabled\n    write ' + sic + b' 0\n'
              b'    write ' + node + b' 1\n')
        cil = (b'(genfscon sysfs "/devices/platform/soc/a600000.ssusb/data_path_enable" '
               b'(u object_r vendor_sysfs_usb_data_path ((s0) (s0))))\n'
               b'(genfscon sysfs "/devices/platform/soc/a600000.ssusb/dynamic_disable" '
               b'(u object_r vendor_sysfs_usb_data_disable ((s0) (s0))))\n')
        triggers = lambda text: subject.rule_text(rules['usb-port-control-triggers'], self.harness(
            {'VENDOR/etc/init/init.qcom.usb.rc': text}))[0]
        self.assertTrue(triggers(rc))
        # charging-only keeps the current connection only (-1), it does not cut data.
        self.assertFalse(triggers(rc.replace(b'    write ' + node + b' -1\n', b'    write ' + node + b' 0\n')))
        self.assertFalse(triggers(rc.replace(b'    write ' + node + b' -1\n', b'')))
        self.assertFalse(triggers(rc.replace(b'=ports_enabled', b'=ports_on')))
        # Off cuts data and ends a running alt mode first, then the charger input.
        self.assertFalse(triggers(rc.replace(b'    write ' + node + b' -2\n    write ' + sic + b' 1\n',
                                             b'    write ' + sic + b' 1\n    write ' + node + b' -2\n')))
        self.assertFalse(triggers(rc.replace(b'ports_disabled\n    write ' + node + b' -2', b'ports_disabled\n    write ' + node + b' 0')))
        # The older dynamic_disable switch is not written.
        self.assertFalse(triggers(rc + b'\non property:sys.port_security_mode=ports_disabled\n    write ' + old + b' 1\n'))
        # Only Off suspends the input. Every other state, boot, charger mode and shutdown resume it.
        self.assertFalse(triggers(rc.replace(b'charging-only\n    write ' + sic + b' 0',
                                             b'charging-only\n    write ' + sic + b' 1')))
        self.assertFalse(triggers(rc + b'\non property:sys.boot_completed=1\n    write ' + sic + b' 1\n'))
        self.assertFalse(triggers(rc.replace(b'on shutdown\n    write ' + sic + b' 0\n\n', b'')))
        self.assertFalse(triggers(rc.replace(b'on charger\n    write ' + sic + b' 0\n', b'on charger\n')))
        # Charger mode turns data on, as on Pixels.
        self.assertFalse(triggers(rc.replace(b'    wait ' + node + b' 5\n    write ' + node + b' 1\n\n', b'\n')))
        # User builds start with the input suspended. Nothing at boot undoes it or turns data on.
        self.assertFalse(triggers(rc.replace(b'on boot && property:ro.debuggable=0\n    write ' + sic + b' 1\n\n', b'')))
        self.assertFalse(triggers(rc + b'\non boot\n    write ' + sic + b' 0\n'))
        self.assertFalse(triggers(rc + b'\non boot\n    write ' + node + b' 1\n'))
        # User builds also cut data at boot, before the input. Debuggable builds never do.
        self.assertFalse(triggers(rc.replace(b'debuggable=0\n    write ' + node + b' 0\n', b'debuggable=0\n')))
        self.assertFalse(triggers(rc.replace(b'debuggable=1\n    wait', b'debuggable=1\n    write ' + node + b' 0\n    wait')))
        # Only Off writes -2, only charging-only_immediate and the user-build boot cut write 0, only
        # charging-only writes -1, only ports_enabled and charger mode write 1.
        self.assertFalse(triggers(rc + b'\non property:sys.boot_completed=1\n    write ' + node + b' -2\n'))
        self.assertFalse(triggers(rc + b'\non property:sys.boot_completed=1\n    write ' + node + b' 0\n'))
        self.assertFalse(triggers(rc + b'\non property:sys.boot_completed=1\n    write ' + node + b' -1\n'))
        self.assertFalse(triggers(rc + b'\non property:sys.boot_completed=1\n    write ' + node + b' 1\n'))
        # Debuggable builds keep charging at boot, and the user-build cut waits for the node.
        self.assertFalse(triggers(rc.replace(b'debuggable=1\n    wait ' + sic + b' 5\n    write ' + sic + b' 0',
                                             b'debuggable=1\n    wait ' + sic + b' 5\n    write ' + sic + b' 1')))
        self.assertFalse(triggers(rc.replace(b'debuggable=0\n    write ' + node + b' 0\n    wait ' + sic + b' 5\n',
                                             b'debuggable=0\n    write ' + node + b' 0\n')))
        isl = lambda text: subject.rule_text(rules['usb-port-control-input-suspend-label'], self.harness(
            {'VENDOR/etc/selinux/vendor_sepolicy.cil': text}))[0]
        sic_cil = (b'(genfscon sysfs "/class/qcom-battery/suspend_input_current" '
                   b'(u object_r vendor_sysfs_usb_input_suspend ((s0) (s0))))\n')
        self.assertTrue(isl(sic_cil))
        self.assertFalse(isl(sic_cil.replace(b'vendor_sysfs_usb_input_suspend', b'sysfs')))
        label = lambda text: subject.rule_text(rules['usb-port-control-label'], self.harness(
            {'VENDOR/etc/selinux/vendor_sepolicy.cil': text}))[0]
        self.assertTrue(label(cil))
        self.assertFalse(label(cil.replace(b'vendor_sysfs_usb_data_disable', b'vendor_sysfs_usb_device')))
        self.assertFalse(label(cil.replace(b'vendor_sysfs_usb_data_path', b'sysfs')))

        plat = (b'(type ueventd)\n(type vendor_init)\n(type sysfs)\n(type sysfs_usermodehelper)\n'
                b'(typeattributeset sysfs_type (sysfs sysfs_usermodehelper))\n'
                b'(typeattributeset base_typeattr_9 (and (sysfs_type ) (not (sysfs_usermodehelper ))))\n'
                b'(allow ueventd sysfs_type (file (open append write lock map)))\n'
                b'(allow vendor_init base_typeattr_9 (file (getattr open read write)))\n')
        vendor = (b'(type vendor_sysfs_usb_data_disable)\n(type vendor_hal_usb_qti)\n'
                  b'(typeattributeset sysfs_type (vendor_sysfs_usb_data_disable))\n'
                  b'(allow vendor_init vendor_sysfs_usb_data_disable (file (open write)))\n')
        rule = dict(rules['usb-port-control-writers'],
                    files=['SYSTEM/etc/selinux/plat_sepolicy.cil', 'VENDOR/etc/selinux/vendor_sepolicy.cil'])
        writers = lambda text: subject.rule_sepolicy_sources(rule, self.harness(
            {'SYSTEM/etc/selinux/plat_sepolicy.cil': plat, 'VENDOR/etc/selinux/vendor_sepolicy.cil': text}))
        self.assertTrue(writers(vendor)[0])
        ok, detail = writers(vendor + b'(allow vendor_hal_usb_qti vendor_sysfs_usb_data_disable (file (open write)))\n')
        self.assertFalse(ok)
        self.assertIn('vendor_hal_usb_qti', detail)
        dp_vendor = (b'(type vendor_sysfs_usb_data_path)\n(type vendor_hal_usb_qti)\n'
                     b'(typeattributeset sysfs_type (vendor_sysfs_usb_data_path))\n'
                     b'(allow vendor_init vendor_sysfs_usb_data_path (file (getattr open write)))\n')
        dp_rule = dict(rules['usb-port-control-data-path-writers'],
                       files=['SYSTEM/etc/selinux/plat_sepolicy.cil', 'VENDOR/etc/selinux/vendor_sepolicy.cil'])
        dp = lambda text: subject.rule_sepolicy_sources(dp_rule, self.harness(
            {'SYSTEM/etc/selinux/plat_sepolicy.cil': plat, 'VENDOR/etc/selinux/vendor_sepolicy.cil': text}))
        self.assertTrue(dp(dp_vendor)[0])
        ok, detail = dp(dp_vendor + b'(allow vendor_hal_usb_qti vendor_sysfs_usb_data_path (file (open write)))\n')
        self.assertFalse(ok)
        self.assertIn('vendor_hal_usb_qti', detail)
        isw_rule = dict(rules['usb-port-control-input-suspend-writers'],
                        files=['SYSTEM/etc/selinux/plat_sepolicy.cil', 'VENDOR/etc/selinux/vendor_sepolicy.cil'])
        isw = lambda text: subject.rule_sepolicy_sources(isw_rule, self.harness(
            {'SYSTEM/etc/selinux/plat_sepolicy.cil': plat, 'VENDOR/etc/selinux/vendor_sepolicy.cil': text}))
        sic_vendor = (b'(type vendor_sysfs_usb_input_suspend)\n(type hal_health_default)\n'
                      b'(typeattributeset sysfs_type (vendor_sysfs_usb_input_suspend))\n'
                      b'(allow vendor_init vendor_sysfs_usb_input_suspend (file (open write)))\n')
        self.assertTrue(isw(sic_vendor)[0])
        ok, detail = isw(sic_vendor + b'(allow hal_health_default vendor_sysfs_usb_input_suspend (file (open write)))\n')
        self.assertFalse(ok)
        self.assertIn('hal_health_default', detail)

        jar = io.BytesIO()
        with zipfile.ZipFile(jar, 'w') as inner:
            inner.writestr('classes3.dex', b'dex\x00debug.diamaneos.usb_port_security.test\x00'
                                          b'USB-C port Off at boot\x00'
                                          b'port status reports DATA_STATUS_DISABLED_FORCE for %s\x00')
        self.assertTrue(subject.rule_zip_contains(rules['usb-port-control-debug-guards'], self.harness(
            {'SYSTEM/framework/services.jar': jar.getvalue()}))[0])
        self.assertTrue(subject.rule_zip_contains(rules['usb-port-control-off-at-boot'], self.harness(
            {'SYSTEM/framework/services.jar': jar.getvalue()}))[0])
        self.assertTrue(subject.rule_zip_contains(rules['usb-port-control-data-reenable'], self.harness(
            {'SYSTEM/framework/services.jar': jar.getvalue()}))[0])
        clean = {'SYSTEM/build.prop': b'ro.adb.secure=1\n', 'VENDOR/build.prop': b'ro.vendor.x=1\n',
                 'VENDOR/etc/init/a.rc': b'service a /vendor/bin/a\n'}
        protection = lambda members: subject.rule_text(rules['usb-data-protection-unset'], self.harness(members))[0]
        self.assertTrue(protection(clean))
        self.assertFalse(protection(dict(clean, **{
            'VENDOR/build.prop': b'ro.usb.data_protection.disable_when_locked.supported=true\n'})))

    def test_usb_controller_loads_in_the_second_stage(self):
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        first, late, recovery = ('VENDOR_BOOT/RAMDISK/lib/modules/modules.load', 'VENDOR_DLKM/lib/modules/modules.load',
                                 'VENDOR_BOOT/RAMDISK/lib/modules/modules.load.recovery')
        good = {first: b'ufs_qcom.ko\nrepeater.ko\n', late: b'dwc3-msm.ko\nusb_f_gsi.ko\n', recovery: b'repeater.ko\ndwc3-msm.ko\n'}
        check = lambda rule, files: subject.rule_text(rules[rule], self.harness(files))[0]
        self.assertTrue(check('usb-port-control-second-stage', good))
        self.assertTrue(check('usb-port-control-second-stage-loaded', good))
        self.assertFalse(check('usb-port-control-second-stage', {**good, first: good[first] + b'dwc3-msm.ko\n'}))
        self.assertFalse(check('usb-port-control-second-stage-loaded', {**good, late: b'usb_f_gsi.ko\n'}))
        self.assertFalse(check('usb-port-control-second-stage-loaded', {**good, recovery: b'repeater.ko\n'}))

    def test_usb_data_gate_kernel_and_boot_default(self):
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        dwc3, ucsi = 'VENDOR_DLKM/lib/modules/dwc3-msm.ko', 'VENDOR_DLKM/lib/modules/ucsi_qti_glink.ko'
        ko = b'\x7fELF data_path_enable\x00disable_usb_data_by_default\x00altmode_set_ignore_alt_modes\x00'
        kernel = lambda data: subject.rule_binary_count(rules['usb-port-control-kernel'], self.harness({dwc3: data}))[0]
        self.assertTrue(kernel(ko))
        self.assertFalse(kernel(ko.replace(b'disable_usb_data_by_default', b'x')))
        self.assertFalse(kernel(ko.replace(b'altmode_set_ignore_alt_modes', b'x')))
        self.assertTrue(subject.rule_binary_count(rules['usb-port-control-kernel-ucsi'], self.harness(
            {ucsi: b'\x7fELF altmode_alt_modes_ignored\x00'}))[0])
        self.assertFalse(subject.rule_binary_count(rules['usb-port-control-kernel-ucsi'], self.harness(
            {ucsi: b'\x7fELF'}))[0])
        options = 'VENDOR_DLKM/lib/modules/modules.options'
        line = b'options dwc3_msm disable_usb_data_by_default=1\n'
        user = rules['usb-port-control-boot-default']
        self.assertEqual(['user'], user['variants'])
        self.assertTrue(subject.rule_text(user, self.harness({options: b'# note\n' + line}))[0])
        self.assertFalse(subject.rule_text(user, self.harness({options: b'options eud enable=0\n'}))[0])
        self.assertFalse(subject.rule_text(user, self.harness({'VENDOR/build.prop': b''}))[0])
        debug = rules['usb-port-control-boot-default-debuggable']
        self.assertNotIn('user', debug['variants'])
        self.assertTrue(subject.rule_text(debug, self.harness({'VENDOR/build.prop': b''}))[0])
        self.assertFalse(subject.rule_text(debug, self.harness({options: line}))[0])
        recovery = rules['usb-port-control-recovery-default']
        self.assertTrue(subject.rule_text(recovery, self.harness({'VENDOR/build.prop': b''}))[0])
        self.assertFalse(subject.rule_text(recovery, self.harness(
            {'VENDOR_BOOT/RAMDISK/lib/modules/modules.options': line}))[0])

    def test_sepolicy_dormant_finds_files_that_can_start_a_domain(self):
        cil = (b'(type hal_x_default)\n(type hal_x_default_exec)\n(type hal_y_default)\n(type hal_y_default_exec)\n'
               b'(type other_exec)\n(typeattributeset x_entry (hal_x_default_exec other_exec))\n'
               b'(typeattributeset hal_x_server (hal_x_default))\n'
               b'(allow hal_x_server x_entry (file (read execute entrypoint)))\n'
               b'(allow hal_y_default hal_y_default_exec (file (read execute entrypoint)))\n'
               b'(allow hal_x_default hal_y_default_exec (file (read execute)))\n')
        contexts = (b'# reference services\n'
                    b'/(vendor|system/vendor)/bin/hw/android\\.hardware\\.x@1\\.[0-2]-service(-lazy)?   '
                    b'u:object_r:hal_x_default_exec:s0\n'
                    b'/(odm|vendor/odm)/bin/other   --   u:object_r:other_exec:s0\n'
                    b'/vendor/bin/hw/y-service   u:object_r:hal_y_default_exec:s0\n')
        rule = {'files': ['VENDOR/etc/selinux/*.cil'], 'contexts': ['VENDOR/etc/selinux/vendor_file_contexts'],
                'domains': ['hal_x_default']}
        base = {'VENDOR/etc/selinux/vendor_sepolicy.cil': cil, 'VENDOR/etc/selinux/vendor_file_contexts': contexts,
                'VENDOR/bin/hw/y-service': b'', 'VENDOR/bin/hw/android.hardware.x@1.3-service': b'',
                'VENDOR/bin/hw/android.hardware.xx1.0-service': b'', 'SYSTEM/bin/other': b''}
        run = lambda members, **change: subject.rule_sepolicy_dormant(dict(rule, **change), self.harness(members))
        self.assertEqual((True, 'no file starts any of 1 domains'), run(base))
        for path, device in (('VENDOR/bin/hw/android.hardware.x@1.2-service', '/vendor/bin/hw/android.hardware.x@1.2-service'),
                             ('VENDOR/bin/hw/android.hardware.x@1.0-service-lazy',
                              '/vendor/bin/hw/android.hardware.x@1.0-service-lazy'),
                             ('ODM/bin/other', '/odm/bin/other')):
            with self.subTest(path=path):
                self.assertEqual((False, device + ' can start hal_x_default'), run({**base, path: b''}))
        # A second domain is checked through its own entry type.
        self.assertFalse(run(base, domains=['hal_x_default', 'hal_y_default'])[0])
        # Unknown domains, unreadable entries and missing inputs fail the check.
        self.assertFalse(run(base, domains=['hal_z_default'])[0])
        broken = {**base, 'VENDOR/etc/selinux/vendor_file_contexts': b'/vendor/bin/(x   u:object_r:hal_x_default_exec:s0\n'}
        self.assertFalse(run(broken)[0])
        self.assertFalse(run(base, files=['ODM/etc/selinux/*.cil'])[0])
        self.assertFalse(run(base, contexts=['ODM/etc/selinux/*_contexts'])[0])
        # The versioned compatibility files do not count.
        compat = {**base, 'VENDOR/etc/selinux/202604.compat.cil': b'(allow hal_x_default hal_y_default_exec (file (entrypoint)))\n'}
        self.assertTrue(run(compat)[0])

    def test_tee_node_rules(self):
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        reach = ('tee-node-open', 'tee-node-read', 'tee-node-write', 'tee-node-ioctl')
        # The Widevine service is the sixth user: it reaches its trusted app through liboemcrypto.so.
        live = ['hal_drm_widevine', 'hal_fingerprint_default', 'tee', 'vendor_hal_gatekeeper_qti',
                'vendor_hal_keymint_qti', 'vendor_rkpnames']
        reference = ['hal_drm_clearkey_aidl', 'hal_drm_default', 'hal_gatekeeper_default', 'hal_keymint_default']
        for rule_id in reach:
            self.assertEqual(live, rules[rule_id]['allowed'], rule_id)
            self.assertEqual(('vendor_smcinvoke_device', 'chr_file', rule_id.rsplit('-', 1)[1]),
                             (rules[rule_id]['target'], rules[rule_id]['cls'], rules[rule_id]['perm']))
        plat, vendor = 'SYSTEM/etc/selinux/plat_sepolicy.cil', 'VENDOR/etc/selinux/vendor_sepolicy.cil'
        system_ext = 'SYSTEM_EXT/etc/selinux/system_ext_sepolicy.cil'
        use = '(chr_file (ioctl read write getattr open))'
        # The platform still grants tee_device to its reference HAL domains. No node carries that label.
        plat_cil = ('(type tee_device)\n(type init)\n(type ueventd)\n(type hal_camera_default)\n'
                    '(typeattributeset dev_type (tee_device vendor_smcinvoke_device))\n'
                    '(allow init dev_type (chr_file (getattr setattr relabelto)))\n'
                    '(allow ueventd dev_type (chr_file (create setattr unlink)))\n'
                    f'(allow hal_drm_server tee_device {use})\n(allow hal_gatekeeper_server tee_device {use})\n'
                    f'(allow hal_keymint_default tee_device {use})\n')
        vendor_cil = (''.join(f'(type {d})\n' for d in live + reference)
                      + '(typeattributeset hal_drm_server (hal_drm_default hal_drm_clearkey_aidl hal_drm_widevine))\n'
                      + '(typeattributeset hal_gatekeeper_server (hal_gatekeeper_default vendor_hal_gatekeeper_qti))\n'
                      + ''.join(f'(allow {d} vendor_smcinvoke_device {use})\n' for d in live if d != 'hal_fingerprint_default')
                      + '(allow hal_fingerprint_default vendor_smcinvoke_device (chr_file (open read write ioctl)))\n')
        good = {plat: plat_cil.encode(), vendor: vendor_cil.encode(), system_ext: b'(type vendor_smcinvoke_device)\n',
                'PRODUCT/etc/selinux/product_sepolicy.cil': b'', 'VENDOR/etc/selinux/plat_pub_versioned.cil': b'',
                'ODM/etc/selinux/odm_sepolicy.cil': b''}
        check = lambda rule_id, members: subject.RULES[rules[rule_id]['type']](rules[rule_id], self.harness(members))[0]
        for rule_id in reach:
            self.assertTrue(check(rule_id, good), rule_id)
        grant = lambda rule: {vendor: (vendor_cil + rule + '\n').encode()}
        for failing, change in [
                (('tee-node-ioctl',), grant('(allow hal_camera_default vendor_smcinvoke_device (chr_file (ioctl)))')),
                (('tee-node-read', 'tee-node-write'),
                 grant('(allow hal_camera_default vendor_smcinvoke_device (chr_file (read write)))')),
                (('tee-node-open',), grant('(allow hal_camera_default dev_type (chr_file (open)))')),
                # Widevine's grant is its own: one on the DRM HAL attribute would reach ClearKey too.
                (reach, grant(f'(allow hal_drm_server vendor_smcinvoke_device {use})')),
                (reach, grant(f'(allow hal_drm_clearkey_aidl vendor_smcinvoke_device {use})')),
                (reach, grant(f'(allow hal_keymint_default vendor_smcinvoke_device {use})')),
                # More grants on the platform's label change nothing: it is on no node.
                ((), grant(f'(allow hal_camera_default tee_device {use})')),
                # Without the type the rules cannot be judged.
                (reach, {system_ext: b''})]:
            members = {**good, **change}
            for rule_id in reach:
                with self.subTest(rule=rule_id, change=sorted(change), failing=failing):
                    self.assertEqual(rule_id not in failing, check(rule_id, members))

    def test_sepolicy_xperms_adds_up_rules_on_types_and_attributes(self):
        self.assertEqual({0x9801, 0x9803}, subject.cil_xperm_numbers('(0x9801 0x9803)'))
        self.assertEqual({0x5450, 0x5451, 0x1268}, subject.cil_xperm_numbers('((range 0x5450 0x5451) 0x1268)'))
        self.assertRaises(ValueError, subject.cil_xperm_numbers, '(not (0x9801))')
        plat = (b'(type node)\n(type other_node)\n(type a)\n(type b)\n(type c)\n'
                b'(typeattributeset dev_type (node other_node))\n(typeattributeset domain (a b c))\n'
                b'(typeattributeset node_202604 (node))\n(typeattributeset a_202604 (a))\n'
                b'(allow domain dev_type (chr_file (ioctl read write open)))\n'
                b'(allowx domain dev_type (ioctl blk_file ((range 0x5450 0x5451))))\n'
                b'(allowx domain other_node (ioctl chr_file ((range 0x0 0xffff))))\n'
                b'(allowx domain node (nlmsg chr_file (0x12)))\n')
        vendor = (b'(allowx a_202604 node_202604 (ioctl chr_file (0x9801 0x9803)))\n'
                  b'(allowx b node_202604 (ioctl chr_file (0x9801)))\n'
                  b'(allowx b node (ioctl chr_file (0x9803)))\n')
        rule = {'files': ['SYSTEM/etc/selinux/*.cil', 'VENDOR/etc/selinux/*.cil'], 'target': 'node', 'cls': 'chr_file',
                'sources': ['a', 'b'], 'allowed': ['0x9801', '0x9803']}
        run = lambda extra=b'', **change: subject.rule_sepolicy_xperms(dict(rule, **change), self.harness(
            {'SYSTEM/etc/selinux/plat_sepolicy.cil': plat, 'VENDOR/etc/selinux/vendor_sepolicy.cil': vendor + extra,
             'VENDOR/etc/selinux/202604.compat.cil': b'(allowx domain dev_type (ioctl chr_file (0x1)))\n'}))
        self.assertEqual((True, 'only 0x9801, 0x9803'), run())
        # A domain without a list may send every number.
        self.assertEqual((False, 'c has no ioctl allow-list'), run(sources=['a', 'c']))
        # Wider lists fail, on the type or through an attribute on either side.
        self.assertEqual((False, 'a: also 0x98ff'), run(b'(allowx a node (ioctl chr_file (0x98ff)))\n'))
        self.assertEqual((False, 'a: also 0x9802; b: also 0x9802'),
                         run(b'(allowx domain node (ioctl chr_file ((range 0x9801 0x9803))))\n'))
        self.assertFalse(run(b'(allowx b dev_type (ioctl chr_file (0x5451)))\n')[0])
        # A shorter list would break the service. It fails as well.
        self.assertEqual((False, 'a: lacks 0x9802; b: lacks 0x9802'), run(allowed=['0x9801', '0x9802', '0x9803']))
        # Audit and dontaudit lists grant nothing and do not count.
        self.assertTrue(run(b'(auditallowx a node (ioctl chr_file (0x98ff)))\n'
                            b'(dontauditx a node (ioctl chr_file (0x98fe)))\n')[0])
        # Unknown types, unreadable lists and missing files fail.
        self.assertFalse(run(sources=['a', 'z'])[0])
        self.assertFalse(run(target='absent_node')[0])
        self.assertRaises(ValueError, run, b'(allowx a node (ioctl chr_file (not (0x1))))\n')
        self.assertFalse(run(files=['ODM/etc/selinux/*.cil'])[0])

    def test_tee_node_ioctl_limit_rule(self):
        rule = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}[
            'tee-node-ioctl-limit']
        live = ['hal_drm_widevine', 'hal_fingerprint_default', 'tee', 'vendor_hal_gatekeeper_qti',
                'vendor_hal_keymint_qti', 'vendor_rkpnames']
        self.assertEqual((live, ['0x9801', '0x9803'], 'vendor_smcinvoke_device', 'chr_file'),
                         (rule['sources'], rule['allowed'], rule['target'], rule['cls']))
        plat, vendor, mapping = ('SYSTEM/etc/selinux/plat_sepolicy.cil', 'VENDOR/etc/selinux/vendor_sepolicy.cil',
                                 'SYSTEM/etc/selinux/mapping/202604.cil')
        plat_cil = ('(type tee)\n(type tee_device)\n(type vendor_smcinvoke_device)\n(type hal_gatekeeper_default)\n'
                    '(typeattributeset dev_type (tee_device vendor_smcinvoke_device))\n'
                    '(typeattributeset hal_gatekeeper (hal_gatekeeper_default vendor_hal_gatekeeper_qti))\n'
                    '(allow hal_gatekeeper tee_device (chr_file (ioctl read write open)))\n'
                    '(allowx domain dev_type (ioctl blk_file ((range 0x5450 0x5451))))\n')
        mapping_cil = ('(typeattributeset tee_202604 (tee))\n'
                       '(typeattributeset vendor_smcinvoke_device_202604 (vendor_smcinvoke_device))\n')
        vendor_cil = ('(type hal_fingerprint_default)\n(type vendor_hal_gatekeeper_qti)\n(type vendor_hal_keymint_qti)\n'
                      '(type vendor_rkpnames)\n(type hal_drm_widevine)\n(type hal_drm_clearkey_aidl)\n'
                      '(typeattributeset hal_drm_server (hal_drm_clearkey_aidl hal_drm_widevine))\n'
                      '(typeattributeset domain (tee hal_gatekeeper_default hal_fingerprint_default hal_drm_clearkey_aidl '
                      'hal_drm_widevine vendor_hal_gatekeeper_qti vendor_hal_keymint_qti vendor_rkpnames))\n'
                      '(allowx tee_202604 vendor_smcinvoke_device_202604 (ioctl chr_file (0x9801 0x9803)))\n'
                      '(allowx tee_202604 vendor_rpmb_device (ioctl chr_file (0xb301)))\n'
                      '(allowx vendor_hal_keymint_qti vendor_smcinvoke_device_202604 (ioctl chr_file (0x9801 0x9803)))\n'
                      '(allowx vendor_hal_gatekeeper_qti vendor_smcinvoke_device_202604 (ioctl chr_file (0x9801 0x9803)))\n'
                      '(allowx hal_fingerprint_default vendor_smcinvoke_device_202604 (ioctl chr_file (0x9801 0x9803)))\n'
                      '(allowx vendor_rkpnames vendor_smcinvoke_device_202604 (ioctl chr_file (0x9801 0x9803)))\n'
                      '(allowx hal_drm_widevine vendor_smcinvoke_device_202604 (ioctl chr_file (0x9801 0x9803)))\n'
                      '(auditallowx tee_202604 vendor_smcinvoke_device_202604 (ioctl chr_file (0x9801 0x9803)))\n')
        empty = {'SYSTEM_EXT/etc/selinux/system_ext_sepolicy.cil': b'', 'PRODUCT/etc/selinux/product_sepolicy.cil': b'',
                 'VENDOR/etc/selinux/plat_pub_versioned.cil': b'', 'ODM/etc/selinux/odm_sepolicy.cil': b''}
        check = lambda text: subject.rule_sepolicy_xperms(rule, self.harness(
            {plat: plat_cil.encode(), mapping: mapping_cil.encode(), vendor: text.encode(), **empty}))
        self.assertEqual((True, 'only 0x9801, 0x9803'), check(vendor_cil))
        for change, detail in [
                (vendor_cil.replace('(allowx vendor_hal_gatekeeper_qti vendor_smcinvoke_device_202604 (ioctl chr_file (0x9801 0x9803)))\n', ''),
                 'vendor_hal_gatekeeper_qti has no ioctl allow-list'),
                (vendor_cil.replace('(allowx tee_202604 vendor_smcinvoke_device_202604 (ioctl chr_file (0x9801 0x9803)))',
                                    '(allowx tee_202604 vendor_smcinvoke_device_202604 (ioctl chr_file ((range 0x9801 0x9804))))'),
                 'tee: also 0x9802, 0x9804'),
                (vendor_cil + '(allowx hal_fingerprint_default vendor_smcinvoke_device_202604 (ioctl chr_file (0x98ff)))\n',
                 'hal_fingerprint_default: also 0x98ff'),
                # The Widevine service needs its own list: without one it could send every command.
                (vendor_cil.replace('(allowx hal_drm_widevine vendor_smcinvoke_device_202604 (ioctl chr_file (0x9801 0x9803)))\n', ''),
                 'hal_drm_widevine has no ioctl allow-list'),
                (vendor_cil + '(allowx hal_drm_widevine vendor_smcinvoke_device_202604 (ioctl chr_file (0x9802)))\n',
                 'hal_drm_widevine: also 0x9802'),
                (vendor_cil + '(allowx hal_drm_server vendor_smcinvoke_device_202604 (ioctl chr_file (0x98ff)))\n',
                 'hal_drm_widevine: also 0x98ff'),
                (vendor_cil + '(allowx hal_gatekeeper dev_type (ioctl chr_file (0x5451)))\n',
                 'vendor_hal_gatekeeper_qti: also 0x5451'),
                (vendor_cil.replace('(allowx vendor_hal_keymint_qti vendor_smcinvoke_device_202604 (ioctl chr_file (0x9801 0x9803)))',
                                    '(allowx vendor_hal_keymint_qti vendor_smcinvoke_device_202604 (ioctl chr_file (0x9801)))'),
                 'vendor_hal_keymint_qti: lacks 0x9803')]:
            with self.subTest(detail=detail):
                self.assertEqual((False, detail), check(change))
        # A policy without the Widevine domain cannot satisfy the rule.
        self.assertEqual((False, 'not a type in the policy: hal_drm_widevine'),
                         check(vendor_cil.replace('(type hal_drm_widevine)\n', '')))

    def test_crypto_engine_node_ioctl_limit_rule(self):
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        rule = rules['crypto-engine-node-ioctl-limit']
        self.assertEqual((['hal_drm_widevine'], ['0x870a', '0x870b'], 'vendor_qce_device', 'chr_file'),
                         (rule['sources'], rule['allowed'], rule['target'], rule['cls']))
        self.assertEqual(rules['tee-node-ioctl-limit']['files'], rule['files'])
        vendor = 'VENDOR/etc/selinux/vendor_sepolicy.cil'
        commands = '(allowx hal_drm_widevine vendor_qce_device (ioctl chr_file (0x870a 0x870b)))\n'
        policy = ('(type hal_drm_widevine)\n(type vendor_qce_device)\n(typeattributeset dev_type (vendor_qce_device))\n'
                  '(typeattributeset hal_drm_server (hal_drm_widevine))\n')
        empty = {name.replace('*', '202604'): b'' for name in rule['files']}
        check = lambda text: subject.rule_sepolicy_xperms(rule, self.harness({**empty, vendor: text.encode()}))
        self.assertEqual((True, 'only 0x870a, 0x870b'), check(policy + commands))
        for text, detail in [
                (policy, 'hal_drm_widevine has no ioctl allow-list'),
                # The cipher request of Qualcomm's driver.
                (policy + commands + '(allowx hal_drm_widevine vendor_qce_device (ioctl chr_file (0x8701)))\n',
                 'hal_drm_widevine: also 0x8701'),
                (policy + commands + '(allowx hal_drm_server dev_type (ioctl chr_file (0x870c)))\n',
                 'hal_drm_widevine: also 0x870c'),
                (policy + commands.replace(' 0x870b', ''), 'hal_drm_widevine: lacks 0x870b')]:
            with self.subTest(detail=detail):
                self.assertEqual((False, detail), check(text))

    def test_buffer_node_ioctl_limit_rules(self):
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        vendor, wv = 'VENDOR/etc/selinux/vendor_sepolicy.cil', 'hal_drm_widevine'
        for rule_id, target, allowed, others in [
                # Allocate from another domain, fetch from one, share with one.
                ('membuf-node-ioctl-limit', 'vendor_membuf_dev', ['0x4d02', '0x4d03'], ('0x4d00', '0x4d04', '0x4d06')),
                ('qseecom-heap-ioctl-limit', 'vendor_dmabuf_qseecom_heap_device', ['0x4800'], ('0x4801',))]:
            rule = rules[rule_id]
            self.assertEqual(([wv], allowed, target, 'chr_file'), (rule['sources'], rule['allowed'], rule['target'], rule['cls']))
            self.assertEqual(rules['tee-node-ioctl-limit']['files'], rule['files'])
            commands = f'(allowx {wv} {target} (ioctl chr_file ({" ".join(allowed)})))\n'
            policy = (f'(type {wv})\n(type {target})\n(typeattributeset dev_type ({target}))\n'
                      f'(typeattributeset hal_drm_server ({wv}))\n')
            empty = {name.replace('*', '202604'): b'' for name in rule['files']}
            check = lambda text: subject.rule_sepolicy_xperms(rule, self.harness({**empty, vendor: text.encode()}))
            self.assertEqual((True, 'only ' + ', '.join(allowed)), check(policy + commands))
            cases = [(policy, f'{wv} has no ioctl allow-list'),
                     (policy + commands.replace(allowed[-1], '0x4dff'), f'{wv}: ')]
            for other in others:
                cases += [(policy + commands + f'(allowx {source} {node} (ioctl chr_file ({other})))\n', f'{wv}: also {other}')
                          for source, node in ((wv, target), ('hal_drm_server', 'dev_type'))]
            for text, detail in cases:
                with self.subTest(rule=rule_id, text=text):
                    good, found = check(text)
                    self.assertFalse(good)
                    self.assertTrue(found.startswith(detail), found)

    def test_tee_node_label_and_owner_rules(self):
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        plat, vendor = 'SYSTEM/etc/selinux/plat_file_contexts', 'VENDOR/etc/selinux/vendor_file_contexts'
        ueventd = 'VENDOR/etc/ueventd.rc'
        labels = (b'#\n/dev/smcinvoke                                  u:object_r:vendor_smcinvoke_device:s0\n'
                  b'/dev/qce                                        u:object_r:vendor_qce_device:s0\n'
                  b'/vendor/bin/qseecomd            u:object_r:tee_exec:s0\n')
        nodes = (b'/dev/kgsl                 0666   system     system\n/dev/smcinvoke            0660   system     drmrpc\n'
                 b'/dev/qce                  0660   system     drmrpc\n')
        engine = b'/dev/qce                  0660   system     drmrpc\n'
        good = {plat: b'/dev/binder   u:object_r:binder_device:s0\n', vendor: labels, ueventd: nodes,
                'SYSTEM_EXT/etc/selinux/system_ext_file_contexts': b'', 'PRODUCT/etc/selinux/product_file_contexts': b'',
                'ODM/etc/selinux/odm_file_contexts': b''}
        check = lambda rule_id, members: subject.rule_text(rules[rule_id], self.harness(members))[0]
        for rule_id in ('tee-node-label', 'tee-node-owner'):
            self.assertTrue(check(rule_id, good), rule_id)
        for rule_id, change in [
                ('tee-node-label', {vendor: labels + b'/dev/qseecom       u:object_r:tee_device:s0\n'}),
                ('tee-node-label', {vendor: labels + b'/dev/tee[0-9]*   -c   u:object_r:tee_device:s0\n'}),
                ('tee-node-label', {plat: good[plat] + b'/dev/trusty-ipc-dev0   u:object_r:tee_device:s0\n'}),
                ('tee-node-label', {vendor: labels.replace(b'/dev/smcinvoke ', b'/dev/smcinvoke2')}),
                ('tee-node-label', {vendor: labels.replace(b'vendor_smcinvoke_device', b'tee_device')}),
                ('tee-node-label', {vendor: labels.replace(b'vendor_smcinvoke_device', b'device')}),
                ('tee-node-label', {vendor: labels + b'/dev/qseecom       u:object_r:vendor_smcinvoke_device:s0\n'}),
                ('tee-node-label', {'ODM/etc/selinux/odm_file_contexts': b'/dev/tee0   u:object_r:tee_device:s0\n'}),
                ('tee-node-owner', {ueventd: nodes + b'/dev/qseecom              0660   system     drmrpc\n'}),
                ('tee-node-owner', {ueventd: nodes.replace(b'/dev/smcinvoke            0660', b'/dev/smcinvoke            0666')}),
                ('tee-node-owner', {ueventd: nodes.replace(b'system     drmrpc\n', b'system     system\n', 1)}),
                ('tee-node-owner', {ueventd: engine}),
                ('tee-node-owner', {ueventd: nodes.replace(engine, b'')}),
                ('tee-node-owner', {ueventd: nodes.replace(engine, engine.replace(b'0660', b'0666'))}),
                ('tee-node-owner', {ueventd: nodes.replace(engine, engine.replace(b'drmrpc', b'system'))}),
                # A second line for the node would count, the last one wins.
                ('tee-node-owner', {ueventd: nodes + engine.replace(b'0660', b'0666')})]:
            with self.subTest(rule=rule_id, change=sorted(change)):
                self.assertFalse(check(rule_id, {**good, **change}))

    def test_camera_table_rules(self):
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        prop, readers = rules['camera-table-property'], rules['camera-table-readers']
        check = lambda rule, members: subject.RULES[rule['type']](rule, self.harness(members))[0]
        build_prop = 'SYSTEM_EXT/etc/build.prop'
        self.assertTrue(check(prop, {build_prop: b'ro.a=1\nro.vendor.qti.va_aosp.support=1\n'}))
        for text in (b'ro.a=1\n', b'ro.vendor.qti.va_aosp.support=0\n', b'#ro.vendor.qti.va_aosp.support=1\n'):
            self.assertFalse(check(prop, {build_prop: text}))
        self.assertEqual((['dumpstate', 'hal_camera_default', 'init'], 'vendor_exported_system_prop', 'file', 'read'),
                         (readers['allowed'], readers['target'], readers['cls'], readers['perm']))
        plat, system_ext = 'SYSTEM/etc/selinux/plat_sepolicy.cil', 'SYSTEM_EXT/etc/selinux/system_ext_sepolicy.cil'
        vendor = 'VENDOR/etc/selinux/vendor_sepolicy.cil'
        plat_cil = ('(type init)\n(type dumpstate)\n'
                    '(typeattributeset property_type (vendor_exported_system_prop))\n'
                    '(allow init property_type (file (read getattr map open)))\n'
                    '(allow dumpstate property_type (file (read getattr map open)))\n')
        ext_cil = ('(type vendor_exported_system_prop)\n'
                   '(allow hal_camera_server vendor_exported_system_prop (file (read getattr map open)))\n')
        vendor_cil = ('(type hal_camera_default)\n(type hal_bluetooth_default)\n(type vendor_hal_gnss_qti)\n'
                      '(typeattributeset hal_camera_server (hal_camera_default))\n')
        good = {plat: plat_cil.encode(), system_ext: ext_cil.encode(), vendor: vendor_cil.encode(),
                'PRODUCT/etc/selinux/product_sepolicy.cil': b'', 'VENDOR/etc/selinux/plat_pub_versioned.cil': b'',
                'ODM/etc/selinux/odm_sepolicy.cil': b''}
        self.assertTrue(check(readers, good))
        for extra in ('(allow hal_bluetooth_default vendor_exported_system_prop (file (read)))',
                      '(allow vendor_hal_gnss_qti property_type (file (read open)))',
                      '(typeattributeset hal_camera_server (hal_bluetooth_default))'):
            with self.subTest(extra=extra):
                self.assertFalse(check(readers, {**good, vendor: (vendor_cil + extra + '\n').encode()}))

    def test_camera_distortion_node_rules(self):
        from diamaneos_tools import vendor_product
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        present, guard = rules['camera-distortion-node'], rules['camera-distortion-graphicbuffer-abi']
        library, nodes = rules['camera-undistort-library-stock'], rules['fpcamera-camx-nodes']
        node, uiv34 = 'VENDOR/lib64/camera/components/com.fp.node.distortion.so', 'VENDOR/lib64/uiv34.so'
        # The check names exactly what the vendor product renames in the node.
        rewrite = vendor_product.NEEDED_REWRITES[node.replace('VENDOR', 'vendor', 1)]
        pairs = vendor_product.SYMBOL_RENAMES[rewrite['symbols']]
        self.assertEqual((node, [rewrite['replacement']], [rewrite['needed']],
                          [new for _, new in pairs], [old for old, _ in pairs]),
                         (guard['path'], guard['needed_present'], guard['needed_absent'],
                          guard['symbols_present'], guard['symbols_absent']))
        self.assertEqual((256, 2, [pairs[0][1]]),
                         (guard['alloc_bytes'], guard['min_sized_allocations'], guard['ctor_symbols']))
        ctor, lock, unlock = guard['symbols_present']
        dyn = ('Dynamic section at offset 0x1 contains entries:\n'
               '  0x0000000000000001 (NEEDED)  Shared library: [libundistort.so]\n'
               '  0x0000000000000001 (NEEDED)  Shared library: [libutils.so]\n'
               '  0x0000000000000001 (NEEDED)  Shared library: [uiv34.so]\n'
               'Symbol table (.dynsym):\n'
               + ''.join(f'   {index}: 0000000000000000 0 FUNC GLOBAL DEFAULT UND {name}\n'
                         for index, name in enumerate([ctor, lock, unlock, '_ZN7android14sp_report_raceEv'], 10))
               + '   20: 0000000000009000 8 FUNC GLOBAL DEFAULT 12 ChiNodeEntry\n')
        text = ('000000000000b000 <fn>:\n'
                '    bbec:\tmov\tw0, #0x100              // =256\n'
                '    bbf0:\tbl\t0x13a10 <_Znwm@plt>\n'
                f'    bc30:\tbl\t0x13aa0 <{ctor}@plt>\n'
                '    bcdc:\tmov\tw0, #0x100              // =256\n'
                '    bce0:\tbl\t0x13a10 <_Znwm@plt>\n'
                f'    bd0c:\tbl\t0x13aa0 <{ctor}@plt>\n'
                f'    de74:\tbl\t0x13b78 <{lock}@plt>\n'
                f'    e3c8:\tbl\t0x13bc0 <{unlock}@plt>\n'
                '    9654:\tmov\tw0, #0xb0               // =176\n'
                '    9658:\tbl\t0x13a10 <_Znwm@plt>\n')

        def guarded(dyn, text):
            v = self.harness({node: b'elf'}, tools=FakeTools({('llvm-readelf',): dyn, ('llvm-objdump',): text}))
            return subject.RULES[guard['type']](guard, v)
        self.assertEqual((True, ''), guarded(dyn, text))
        # The stock node: libui and the Android 17 GraphicBuffer symbols.
        ok, detail = guarded(dyn.replace('uiv34.so', 'libui.so').replace('GraphicBufV34', 'GraphicBuffer'),
                             text.replace('GraphicBufV34', 'GraphicBuffer'))
        self.assertFalse(ok)
        for problem in ('does not depend on uiv34.so', 'still depends on libui.so',
                        'still imports _ZN7android13GraphicBuffer6unlockEv', 'does not import ' + ctor,
                        'no construction call to ' + ctor):
            self.assertIn(problem, detail)
        # One import left unrenamed, libui still needed next to uiv34, or an
        # allocation of another size: each fails.
        stock_unlock = unlock.replace('GraphicBufV34', 'GraphicBuffer')
        self.assertIn('still imports ' + stock_unlock, guarded(dyn.replace(unlock, stock_unlock), text)[1])
        both = dyn.replace('[libutils.so]', '[libui.so]')
        self.assertEqual((False, 'still depends on libui.so'), guarded(both, text))
        self.assertFalse(guarded(dyn, text.replace('mov\tw0, #0x100', 'mov\tw0, #0xd30', 1))[0])
        # The size may be set a few instructions before the call, as long as
        # nothing writes w0 or x0 or calls out in between.
        far = text.replace('    bbf0:\tbl\t0x13a10 <_Znwm@plt>\n',
                           '    bbf0:\tadd\tx8, x21, x26\n    bbf4:\tstr\txzr, [sp, #0x70]\n'
                           '    bbf8:\tsub\tx21, x8, #0xe\n    bbfc:\tbl\t0x13a10 <_Znwm@plt>\n', 1)
        self.assertEqual((True, ''), guarded(dyn, far))
        for between in ('    bbf6:\tmov\tx0, x19\n', '    bbf6:\tbl\t0x13b00 <strlen@plt>\n'):
            with self.subTest(between=between):
                self.assertFalse(guarded(dyn, far.replace('    bbf8:', between + '    bbf8:', 1))[0])

        check = lambda rule, members: subject.RULES[rule['type']](rule, self.harness(members))[0]
        installed = {path: b'elf' for path in present['paths']}
        self.assertEqual({node, 'VENDOR/lib64/libundistort.so', uiv34}, set(installed))
        self.assertTrue(check(present, installed))
        # The Fairphone Camera's two-camera live bokeh node ships with the
        # library only it links. The nodes that need OpenCL stay out.
        unusable = rules['fpcamera-unusable-algorithms']
        self.assertEqual(['VENDOR/lib64/camera/components/com.fp.node.fprtb.so',
                          'VENDOR/lib64/libtcl_dualcam_bokeh_prv.so'], nodes['paths'])
        for stem in ('nightvideo', 'singlertbokeh'):
            self.assertIn(f'VENDOR/lib64/camera/components/com.fp.node.{stem}.so', unusable['paths'])
        both = {path: b'elf' for path in nodes['paths']}
        self.assertTrue(check(nodes, both) and check(unusable, both))
        for path in nodes['paths']:
            self.assertFalse(check(nodes, {p: b'elf' for p in nodes['paths'] if p != path}), path)
        for path in unusable['paths']:
            self.assertFalse(check(unusable, {**both, path: b'elf'}), path)

        # The library check is bound to the selected stock row: same bytes, owner, mode and label.
        recipe = json.loads((ROOT / 'config/fp6-minimal/vendor-files.json').read_text())
        row = next(r for r in recipe['files'] if r['path'] == library['path'])
        self.assertNotIn(library['path'], vendor_product.NEEDED_REWRITES)
        self.assertEqual((row['sha256'], row['metadata']['uid'], row['metadata']['gid'],
                          '%04o' % row['metadata']['mode'], row['metadata']['selinux'], 'vendor'),
                         (library['sha256'], library['uid'], library['gid'], library['mode'], library['label'],
                          library['image']))
        stock = b'\x7fELF stock libundistort'
        rule = dict(library, sha256=hashlib.sha256(stock).hexdigest())
        config = b'vendor/lib64/libundistort.so 0 0 644 capabilities=0x0\n'
        stat_output = ('Inode: 2673   Type: regular    Mode:  0644   Flags: 0x80000\n'
                       'User:     0   Group:     0   Project:     0   Size: 23\n'
                       'Extended attributes:\n  security.selinux (26) = "u:object_r:vendor_file:s0\\000"\n')

        def metadata(installed, in_image, info=stat_output, config=config):
            def debugfs(args):
                request = str(args[1])
                if request.startswith('stat '):
                    return info
                Path(request.split()[-1]).write_bytes(in_image)
                return ''
            (self.root / 'vendor.img').write_bytes(b'\0' * 2048)
            v = self.harness({'VENDOR/lib64/libundistort.so': installed, 'META/vendor_filesystem_config.txt': config},
                             tools=FakeTools({('debugfs_static',): debugfs}))
            return subject.RULES[rule['type']](rule, v)
        self.assertEqual((True, ''), metadata(stock, stock))
        renamed = stock.replace(b'stock', b'other')
        self.assertIn('bytes differ in target-files', metadata(renamed, stock)[1])
        self.assertIn('bytes differ in vendor.img', metadata(stock, renamed)[1])
        self.assertFalse(metadata(stock, stock, config=config.replace(b' 644 ', b' 755 '))[0])
        self.assertFalse(metadata(stock, stock, info=stat_output.replace('vendor_file', 'same_process_hal_file'))[0])

    def test_camera_power_client_rule(self):
        rules = json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']
        rule = next(r for r in rules if r['id'] == 'camera-power-client')
        cil = (b'(typeattributeset hal_power (hal_power_default))\n'
               b'(typeattributeset hal_power_server (hal_power_default))\n'
               b'(typeattributeset hal_power_client (hal_camera_default))\n'
               b'(allow hal_camera_default hal_power (memfd_file (read write getattr map)))\n'
               b'(allow hal_power hal_camera_default (memfd_file (read write getattr map)))\n')
        ok = lambda text: subject.rule_text(rule, self.harness({'VENDOR/etc/selinux/vendor_sepolicy.cil': text}))[0]
        self.assertTrue(ok(cil))
        self.assertFalse(ok(cil.replace(b'hal_power_client (hal_camera_default)', b'hal_power_client (hal_camera_default hal_audio_default)')))
        self.assertFalse(ok(cil.replace(b'hal_power_server (hal_power_default)', b'hal_power_server (hal_power_default hal_camera_default)')))
        self.assertFalse(ok(cil + b'(allow hal_camera_default hal_power_default (binder (call transfer)))\n'))
        self.assertFalse(ok(cil + b'(allow hal_camera_default hal_power_stats_service_202604 (service_manager (find)))\n'))
        self.assertFalse(ok(cil + b'(allow hal_power_default hal_camera_default (process (setsched)))\n'))
        self.assertFalse(ok(cil.replace(b'(typeattributeset hal_power_client (hal_camera_default))\n', b'')))

    def test_system_feature_rules(self):
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        folder = 'VENDOR/etc/permissions/'

        def entry(name, version=None, tag='feature'):
            number = f' version="{version}"' if version is not None else ''
            return f'<permissions><{tag} name="{name}"{number} /></permissions>'.encode()

        def check(rule_id, members):
            rule = rules[rule_id]
            return subject.RULES[rule['type']](rule, self.harness(members))
        level = 'android.software.vulkan.deqp.level'
        good = {folder + 'verified_boot.xml': entry('android.software.verified_boot'),
                folder + 'midi.xml': entry('android.software.midi'),
                folder + 'gles.xml': entry('android.software.opengles.deqp.level', 132580097),
                folder + 'vulkan.xml': entry(level, 132580097)}
        self.assertEqual((True, ''), check('software-features', good))
        for change, problem in [
                ({folder + 'verified_boot.xml': None}, 'android.software.verified_boot is not declared'),
                ({folder + 'midi.xml': None}, 'android.software.midi is not declared'),
                ({folder + 'gles.xml': None}, 'android.software.opengles.deqp.level is not declared'),
                # A comment or a feature with a longer name declares nothing.
                ({folder + 'midi.xml': b'<permissions><!-- android.software.midi --></permissions>'},
                 'android.software.midi is not declared'),
                ({folder + 'midi.xml': entry('android.software.midi.other')}, 'android.software.midi is not declared'),
                ({folder + 'vulkan.xml': entry(level)}, level + ' has version 0 in ' + folder + 'vulkan.xml (want 132580097)'),
                ({folder + 'vulkan.xml': entry(level, 132383489)}, level + ' has version 132383489 in ' + folder + 'vulkan.xml'),
                # A second entry in any file SystemConfig reads, also one for a single SKU.
                ({'PRODUCT/etc/sysconfig/vulkan.xml': entry(level, 132645633)},
                 level + ' has version 132645633 in PRODUCT/etc/sysconfig/vulkan.xml'),
                ({folder + 'sku_volcano/vulkan.xml': entry(level, 132645633)}, level + ' has version 132645633'),
                ({folder + 'midi.xml': None, folder + 'sku_other/midi.xml': entry('android.software.midi')},
                 'android.software.midi is not declared'),
                ({'SYSTEM/etc/sysconfig/midi.xml': entry('android.software.midi', tag='unavailable-feature')},
                 'android.software.midi is taken away in SYSTEM/etc/sysconfig/midi.xml'),
                ({'ODM/etc/sysconfig/midi.xml': entry('android.software.midi', tag='unavailable-feature-conditional')},
                 'android.software.midi is taken away in ODM/etc/sysconfig/midi.xml')]:
            with self.subTest(change=sorted(change)):
                ok, detail = check('software-features', {k: d for k, d in {**good, **change}.items() if d is not None})
                self.assertFalse(ok)
                self.assertIn(problem, detail)
        again = {'ODM/etc/permissions/vulkan.xml': entry(level, 132580097)}
        self.assertEqual((True, ''), check('software-features', {**good, **again}))
        # Other subfolders and files without the .xml ending are not read.
        for path in (folder + 'sku/midi.xml', folder + 'midi.xml.bak'):
            moved = {**good, path: entry('android.software.midi')}
            del moved[folder + 'midi.xml']
            self.assertEqual((False, 'android.software.midi is not declared'), check('software-features', moved))

        self.assertEqual((True, ''), check('unsupported-features', good))
        for name in ('android.hardware.wifi.rtt', 'android.software.sip', 'android.software.sip.voip',
                     'android.software.device_id_attestation', 'android.hardware.sensor.dynamic.head_tracker',
                     'android.hardware.nfc.uicc', 'android.hardware.audio.low_latency', 'android.hardware.audio.pro'):
            for path in ('VENDOR/etc/permissions/a.xml', 'PRODUCT/etc/sysconfig/a.xml', 'SYSTEM_EXT/etc/permissions/a.xml',
                         'VENDOR/etc/permissions/sku_volcano/a.xml'):
                self.assertEqual((False, f'{name} is declared in {path}'),
                                 check('unsupported-features', {**good, path: entry(name)}))

        for rule_id, name in (('sim-secure-element-feature', 'android.hardware.se.omapi.uicc'),):
            self.assertEqual((True, ''), check(rule_id, {**good, folder + 'a.xml': entry(name)}))
            self.assertEqual((False, name + ' is not declared'), check(rule_id, good))

        keystore = 'android.hardware.hardware_keystore'
        self.assertEqual((True, ''), check('keystore-version-feature', {folder + 'k.xml': entry(keystore, 300)}))
        self.assertFalse(check('keystore-version-feature', {folder + 'k.xml': entry(keystore, 500)})[0])
        manifest = rules['keystore-version-keymint']['files'][0]
        hal = ('<hal format="aidl">\n<name>android.hardware.security.keymint</name>\n<version>%s</version>\n'
               '<fqname>%s/default</fqname>\n</hal>\n')
        remote = hal % (3, 'IRemotelyProvisionedComponent')
        self.assertTrue(check('keystore-version-keymint', {manifest: (hal % (3, 'IKeyMintDevice') + remote).encode()})[0])
        self.assertFalse(check('keystore-version-keymint', {manifest: (hal % (4, 'IKeyMintDevice') + remote).encode()})[0])
        self.assertFalse(check('keystore-version-keymint', {})[0])

    def test_camera_apk_feature_rule(self):
        from diamaneos_tools import vendor_product
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        rule = rules['fpcamera-app-apk-feature']
        # The rule looks for the app, the name and the file of the vendor step.
        self.assertEqual(vendor_product.CAMERA_APK, rule['app'])
        self.assertEqual(vendor_product.CAMERA_APK_FEATURE, rule['prefix'])
        self.assertEqual('VENDOR/etc/permissions/' + vendor_product.CAMERA_APK_FEATURE_FILE, rule['file'])
        recipe = json.loads((ROOT / 'config/fp6-minimal/vendor-files.json').read_text())
        stock = json.loads((ROOT / 'config/build-environment-fp6.json').read_text())['device_inputs']['selected_stock_build']
        self.assertEqual(stock, recipe['stock_build'])
        name = 'de.diamaneos.fairphone_camera.apk_ae8ebfd8191c2946'
        earlier = 'de.diamaneos.fairphone_camera.apk_3b271af8fac2df22'
        generated = vendor_product.camera_apk_feature_file(vendor_product.camera_apk_features(recipe))
        generic = 'VENDOR/etc/permissions/de.diamaneos.fairphone_camera.xml'
        # The device's own feature is not an APK feature, and a comment declares nothing.
        good = {rule['file']: generated,
                generic: b'<!-- not de.diamaneos.fairphone_camera.apk_0000000000000000 -->\n'
                         b'<permissions><feature name="de.diamaneos.fairphone_camera" /></permissions>',
                'VENDOR/etc/permissions/android.hardware.nfc.xml':
                    b'<permissions><feature name="android.hardware.nfc" /></permissions>'}

        def check(members, build=stock):
            return subject.rule_catalog_app_feature(rule, self.harness(members, record={'stock_build': build}))
        passed = (True, name + ' for the app of ' + stock + ', also ' + earlier)
        self.assertEqual(passed, check(good))
        self.assertEqual(passed, subject.RULES[rule['type']](rule, self.harness(good, record={'stock_build': stock})))
        other = generated.replace(b'ae8ebfd8191c2946', b'0123456789abcdef')
        entry = b'<config><%s name="' + name.encode() + b'" /></config>'
        for change, problem in [
                # An image from before the vendor step wrote the feature.
                ({rule['file']: None}, 'declares no such feature'),
                # The feature of another APK than the one the stock release ships.
                ({rule['file']: other}, 'declares de.diamaneos.fairphone_camera.apk_0123456789abcdef in ' + rule['file']),
                # The earlier APK the tools list is missing, or one they do not list is declared.
                ({rule['file']: vendor_product.camera_apk_feature_file([name])}, 'want exactly ' + name + ', ' + earlier),
                ({rule['file']: generated.replace(b'3b271af8fac2df22', b'fedcba9876543210')},
                 'apk_fedcba9876543210 in ' + rule['file']),
                # Two APKs at once, in any folder SystemConfig reads.
                ({'ODM/etc/sysconfig/camera.xml': other.replace(b'permissions>', b'config>')},
                 'apk_0123456789abcdef in ODM/etc/sysconfig/camera.xml'),
                ({'PRODUCT/etc/permissions/camera.xml': generated}, name + ' in PRODUCT/etc/permissions/camera.xml'),
                # The right name, but not in the file the vendor step writes.
                ({rule['file']: None, 'SYSTEM_EXT/etc/permissions/camera.xml': generated}, 'want exactly ' + name),
                ({'VENDOR/etc/permissions/sku_volcano/camera.xml': generated},
                 name + ' in VENDOR/etc/permissions/sku_volcano/camera.xml'),
                ({'SYSTEM/etc/sysconfig/camera.xml': entry % b'unavailable-feature'}, 'unavailable ' + name)]:
            with self.subTest(change=sorted(change)):
                ok, detail = check({k: v for k, v in {**good, **change}.items() if v is not None})
                self.assertFalse(ok)
                self.assertIn(problem, detail)
        # Files outside the folders SystemConfig reads, and other subfolders, declare nothing.
        self.assertEqual(passed, check({**good, 'VENDOR/etc/permissions/old/camera.xml': other,
                                        'VENDOR/etc/camera/camera.xml': other}))
        # The pinned APK is the one of the build's stock release, or the check cannot tell.
        for build in (None, '', 'FP6.QREL.16.111.0'):
            with self.subTest(build=build):
                ok, detail = check(good, build)
                self.assertFalse(ok)
                self.assertIn('the tools pin the stock files of ' + stock, detail)

        def pin(changed):
            pinned = self.root / 'pinned-vendor-files.json'
            pinned.write_text(json.dumps(changed))
            return mock.patch.object(subject, 'VENDOR_FILES', pinned)
        # The tools' pin decides which APK is the right one: a new stock release with another APK.
        row, = recipe['catalog_apps']
        moved = dict(recipe, stock_build='FP6.QREL.16.120.0', catalog_apps=[dict(row, sha256='0123456789abcdef' + 'f' * 48)])
        with pin(moved):
            ok, detail = check(good, 'FP6.QREL.16.120.0')
            self.assertFalse(ok)
            self.assertIn('want exactly de.diamaneos.fairphone_camera.apk_0123456789abcdef, ' + earlier + ' in ' + rule['file'], detail)
            self.assertTrue(check({**good, rule['file']: other}, 'FP6.QREL.16.120.0')[0])
        # A new stock release that ships the same APK keeps the feature.
        with pin(dict(recipe, stock_build='FP6.QREL.16.120.0')):
            self.assertEqual((True, name + ' for the app of FP6.QREL.16.120.0, also ' + earlier), check(good, 'FP6.QREL.16.120.0'))
        with pin({key: value for key, value in recipe.items() if key != 'catalog_apps'}):
            self.assertEqual((False, 'the selected-file recipe does not pin ' + rule['app']), check(good))
        with pin(dict(recipe, catalog_apps=[row, row])), self.assertRaises(ValueError):
            check(good)

    def test_audio_effects_rules(self):
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        cfg, fx = 'VENDOR/etc/audio/sku_volcano/audio_effects.xml', 'VENDOR/lib64/soundfx/'
        config = b''.join(b'<library name="l" path="%s.so"/>\n' % stem for stem in (
            b'libbundlewrapper', b'libreverbwrapper', b'libvisualizer', b'libdownmix', b'libldnhncr', b'libdynproc',
            b'libqcomvoiceprocessing', b'libvolumelistener'))
        config += (b'<effect name="aec" library="voice_processing" uuid="0f8d0d2a-59e5-45fe-b6e4-248c8a799109"/>\n'
                   b'<effect name="ns" library="voice_processing" uuid="1d97bb0b-9e2f-4403-9ae3-58c2554306f8"/>\n'
                   b'<preprocess><stream type="voice_communication"><apply effect="aec"/></stream></preprocess>\n')
        voice = b'\x7fELF liblog.so\0AELI\0Qualcomm Fluence\0'
        listener = (b'\x7fELF liblog.so\0/vendor/lib64/hw/audio.primary.%s.so\0volcano\0'
                    b'audio_hw_send_gain_dep_calibration\0')
        good = {cfg: config, fx + 'libqcomvoiceprocessing.so': voice, fx + 'libvolumelistener.so': listener}
        check = lambda rule_id, members: subject.RULES[rules[rule_id]['type']](rules[rule_id], self.harness(members))[0]
        for rule_id in ('audio-effects-closed-absent', 'audio-effects-closed-unreferenced', 'audio-effects-config',
                        'audio-effects-source-built', 'audio-voice-processing-not-stock',
                        'audio-volume-listener-source'):
            self.assertTrue(check(rule_id, good), rule_id)
        # Each stock piece fails its rule.
        for rule_id, change in [
                ('audio-effects-closed-absent', {fx + 'libqcompostprocbundle.so': b'x'}),
                ('audio-effects-closed-absent', {fx + 'libqcomvisualizer.so': b'x'}),
                ('audio-effects-closed-unreferenced', {'ODM/etc/audio_effects.xml': b'path="libqcomvisualizer.so"'}),
                ('audio-effects-config', {cfg: config + b'<effectProxy name="eq"><libhw library="offload_bundle"/>'}),
                ('audio-effects-config', {cfg: config.replace(b'libqcomvoiceprocessing', b'libaudiopreprocessing')}),
                ('audio-effects-source-built', {fx + 'libvolumelistener.so': None}),
                ('audio-voice-processing-not-stock',
                 {fx + 'libqcomvoiceprocessing.so': voice + bytes.fromhex('0544f65efee165554f0b09f8f8eaf294')}),
                ('audio-volume-listener-source',
                 {fx + 'libvolumelistener.so': listener + bytes.fromhex('7eb370162f230575e91bed1399cdc6ea')}),
                ('audio-volume-listener-source', {fx + 'libvolumelistener.so': listener + b'libar-pal.so\0'}),
                ('audio-volume-listener-source', {fx + 'libvolumelistener.so': listener.replace(b'volcano', b'lahaina')})]:
            with self.subTest(rule=rule_id, change=sorted(change)):
                members = {k: v for k, v in {**good, **change}.items() if v is not None}
                self.assertFalse(check(rule_id, members))

    def test_bluetooth_seccomp_rules(self):
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        path, service = 'VENDOR/etc/seccomp_policy/bluetooth-hci.policy', 'VENDOR/bin/hw/android.hardware.bluetooth@1.1-service.fp6'
        policy = (b'futex: 1\nclone: arg0 & 0x10000\nsocket: arg0 == 1; return 97\nkill: arg1 == 9\n'
                  b'mmap: arg2 in ~PROT_EXEC || arg2 in ~PROT_WRITE\nmprotect: arg2 in ~PROT_EXEC || arg2 in ~PROT_WRITE\n')
        good = {path: policy, service: b'\x7fELF\0/vendor/etc/seccomp_policy/bluetooth-hci.policy\0trap\0'}
        check = lambda rule_id, members: subject.RULES[rules[rule_id]['type']](rules[rule_id], self.harness(members))[0]
        for rule_id in ('bluetooth-seccomp-policy', 'bluetooth-service-applies-seccomp', 'bluetooth-seccomp-enforced',
                        'bluetooth-seccomp-rules'):
            self.assertTrue(check(rule_id, good), rule_id)
        for rule_id, change in [
                ('bluetooth-seccomp-policy', {path: None}),
                ('bluetooth-service-applies-seccomp', {service: b'\x7fELF\0/vendor/etc/seccomp_policy/other.policy\0'}),
                ('bluetooth-seccomp-enforced', {service: good[service].replace(b'trap\0', b'log-only\0')}),
                ('bluetooth-seccomp-enforced', {service: good[service] + b'log-only\0'}),
                ('bluetooth-seccomp-rules', {path: policy + b'execve: 1\n'}),
                ('bluetooth-seccomp-rules', {path: policy + b'  clone3: 1\n'}),
                ('bluetooth-seccomp-rules', {path: policy.replace(b'socket: arg0 == 1; return 97', b'socket: 1')}),
                ('bluetooth-seccomp-rules', {path: policy.replace(b'kill: arg1 == 9', b'kill: 1')}),
                ('bluetooth-seccomp-rules', {path: policy.replace(b'clone: arg0 & 0x10000', b'clone: 1')})]:
            with self.subTest(rule=rule_id, change=sorted(change)):
                members = {k: v for k, v in {**good, **change}.items() if v is not None}
                self.assertFalse(check(rule_id, members))

    def test_bluetooth_factory_address_rules(self):
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        imeiprovd, bt_rc = 'VENDOR/etc/init/imeiprovd.rc', 'VENDOR/etc/init/init.fp6.bluetooth.rc'
        contexts, plat, vendor = ('VENDOR/etc/selinux/vendor_property_contexts', 'SYSTEM/etc/selinux/plat_sepolicy.cil',
                                  'VENDOR/etc/selinux/vendor_sepolicy.cil')
        vendor_cil = (b'(type vendor_diamaneos_bt_address_prop)\n(type vendor_bluetooth_address_prop)\n'
                      b'(typeattributeset property_type (vendor_diamaneos_bt_address_prop vendor_bluetooth_address_prop))\n'
                      b'(allow diamaneos_imeiprov vendor_diamaneos_bt_address_prop (property_service (set)))\n'
                      b'(allow diamaneos_imeiprov vendor_diamaneos_bt_address_prop (file (read getattr map open)))\n'
                      b'(allow vendor_init vendor_diamaneos_bt_address_prop (file (read getattr map open)))\n'
                      b'(allow vendor_init vendor_bluetooth_address_prop (property_service (set)))\n'
                      b'(allow vendor_init vendor_bluetooth_address_prop (file (read getattr map open)))\n'
                      b'(allow hal_bluetooth_default vendor_bluetooth_address_prop (file (read getattr map open)))\n')
        good = {
            imeiprovd: b'service vendor.imeiprovd-bt /vendor/bin/imeiprovd --bt-address\n    oneshot\n\n'
                       b'on post-fs\n    start vendor.imeiprovd-bt\n',
            bt_rc: b'on property:ro.vendor.diamaneos.bt.factory_address=*\n'
                   b'    setprop ro.vendor.bt.boot.macaddr ${ro.vendor.diamaneos.bt.factory_address}\n',
            contexts: b'ro.vendor.diamaneos.bt.factory_address u:object_r:vendor_diamaneos_bt_address_prop:s0 exact string\n'
                      b'ro.vendor.bt.boot.macaddr   u:object_r:vendor_bluetooth_address_prop:s0 exact string\n',
            plat: (b'(type init)\n(type dumpstate)\n(type vendor_init)\n(type rild)\n(type hal_bluetooth_default)\n'
                   b'(type diamaneos_imeiprov)\n(allow init property_type (property_service (set)))\n'
                   b'(allow init property_type (file (read open)))\n(allow dumpstate property_type (file (read open)))\n'),
            vendor: vendor_cil,
            'SYSTEM_EXT/etc/selinux/system_ext_sepolicy.cil': b'', 'PRODUCT/etc/selinux/product_sepolicy.cil': b'',
            'VENDOR/etc/selinux/plat_pub_versioned.cil': b'', 'ODM/etc/selinux/odm_sepolicy.cil': b''}
        check = lambda rule_id, members: subject.RULES[rules[rule_id]['type']](rules[rule_id], self.harness(members))[0]
        ids = ('bluetooth-factory-address-service', 'bluetooth-factory-address-copy', 'bluetooth-factory-address-contexts',
               'bluetooth-factory-address-setter', 'bluetooth-factory-address-readers', 'bluetooth-hal-address-setter',
               'bluetooth-hal-address-readers')
        for rule_id in ids:
            self.assertTrue(check(rule_id, good), rule_id)
        for rule_id, change in [
                ('bluetooth-factory-address-service', {imeiprovd: good[imeiprovd].replace(b'start', b'stop')}),
                ('bluetooth-factory-address-copy', {bt_rc: None}),
                ('bluetooth-factory-address-copy', {bt_rc: b'on property:ro.vendor.trace.btmac=*\n'
                                                           b'    setprop ro.vendor.bt.boot.macaddr ${ro.vendor.trace.btmac}\n'}),
                ('bluetooth-factory-address-contexts', {contexts: good[contexts].replace(
                    b'vendor_bluetooth_address_prop', b'vendor_default_prop')}),
                ('bluetooth-factory-address-setter', {vendor: vendor_cil + b'(allow hal_bluetooth_default '
                                                      b'vendor_diamaneos_bt_address_prop (property_service (set)))\n'}),
                ('bluetooth-factory-address-readers', {vendor: vendor_cil + b'(allow rild property_type (file (read)))\n'}),
                ('bluetooth-hal-address-setter', {vendor: vendor_cil + b'(allow hal_bluetooth_default '
                                                  b'vendor_bluetooth_address_prop (property_service (set)))\n'}),
                ('bluetooth-hal-address-readers', {vendor: vendor_cil + b'(allow rild vendor_bluetooth_address_prop '
                                                   b'(file (read open)))\n'}),
                ('bluetooth-hal-address-readers', {vendor: vendor_cil.replace(b'(type vendor_bluetooth_address_prop)\n', b'')})]:
            with self.subTest(rule=rule_id, change=sorted(change)):
                members = {k: v for k, v in {**good, **change}.items() if v is not None}
                self.assertFalse(check(rule_id, members))

    def test_firmware_release_rules(self):
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        rc, ueventd = 'VENDOR/etc/init/fwrelease.rc', 'VENDOR/etc/ueventd.rc'
        contexts, properties = 'VENDOR/etc/selinux/vendor_file_contexts', 'VENDOR/etc/selinux/vendor_property_contexts'
        plat, vendor = 'SYSTEM/etc/selinux/plat_sepolicy.cil', 'VENDOR/etc/selinux/vendor_sepolicy.cil'
        checked = ['abl', 'aop', 'aop_config', 'bluetooth', 'cpucp', 'cpucp_dtb', 'devcfg', 'dsp', 'featenabler', 'hyp',
                   'imagefv', 'keymaster', 'modem', 'multiimgoem', 'qupfw', 'shrm', 'tz', 'uefi', 'uefisecapp', 'xbl',
                   'xbl_config', 'xbl_ramdump']
        relabelled = [n for n in checked if n not in ('bluetooth', 'modem', 'uefi', 'uefisecapp', 'xbl')]
        ufs = '/dev/block/platform/soc/1d84000.ufshc/by-name/'
        nodes = ''.join(f'{ufs}{n}_{s}   0640   root   vendor_fwrelease\n' for n in checked for s in 'ab')
        labels = ''.join(f'{ufs}{n}_[ab]      u:object_r:vendor_firmware_image_block_device:s0\n' for n in relabelled)
        labels += ''.join(f'{ufs}{n}_[ab]      u:object_r:vendor_custom_ab_block_device:s0\n'
                          for n in ('vbmeta', 'dtbo', 'pvmfw', 'multiimgqti', 'qweslicstore'))
        labels += '/(vendor|system/vendor)/bin/fwrelease    u:object_r:vendor_fwrelease_exec:s0\n'
        blocks = ('vendor_firmware_image_block_device', 'vendor_modem_block_device', 'vendor_uefi_block_device',
                  'vendor_xbl_block_device')
        vendor_cil = (''.join(f'(type {t})\n' for t in blocks + ('vendor_diamaneos_firmware_release_prop',))
                      + '(typeattributeset property_type (vendor_diamaneos_firmware_release_prop))\n'
                      + '(typeattributeset dev_type (' + ' '.join(blocks) + '))\n'
                      + '(allow vendor_fwrelease vendor_diamaneos_firmware_release_prop (property_service (set)))\n'
                      + '(allow vendor_fwrelease vendor_diamaneos_firmware_release_prop (file (read getattr map open)))\n'
                      + '(allow system_app vendor_diamaneos_firmware_release_prop (file (read getattr map open)))\n'
                      + '(allow update_engine_common dev_type (blk_file (ioctl read write getattr open)))\n'
                      + ''.join(f'(allow vendor_fwrelease {t} (blk_file (open read)))\n' for t in blocks)
                      + '(allow hal_bootctl_default vendor_xbl_block_device (blk_file (read write open)))\n'
                      + '(allow tee vendor_xbl_block_device (blk_file (read)))\n').encode()
        good = {
            'VENDOR/bin/fwrelease': b'\x7fELF', 'VENDOR/etc/diamaneos/firmware-releases.txt': b'image ...\n',
            rc: b'on property:sys.boot_completed=1\n    start vendor.fwrelease\n\n'
                b'# The group lets it read the firmware partitions.\n'
                b'service vendor.fwrelease /vendor/bin/fwrelease ${ro.boot.slot_suffix}\n'
                b'    user vendor_fwrelease\n    group vendor_fwrelease\n    capabilities\n    ioprio idle 7\n'
                b'    priority 19\n    timeout_period 60\n    oneshot\n    disabled\n',
            ueventd: (f'# fwrelease (vendor_fwrelease) reads these.\n{ufs}traceability   0440   root   vendor_imeiprov\n'
                      + nodes).encode(),
            contexts: labels.encode(),
            properties: b'ro.vendor.diamaneos.firmware_release u:object_r:vendor_diamaneos_firmware_release_prop:s0 '
                        b'exact string\n',
            plat: (b'(type init)\n(type dumpstate)\n(type vendor_init)\n(type system_app)\n(type shell)\n(type rild)\n'
                   b'(type update_engine)\n(type tee)\n(type hal_bootctl_default)\n(type vendor_fwrelease)\n'
                   b'(typeattributeset update_engine_common (update_engine))\n'
                   b'(allow init property_type (property_service (set)))\n(allow init property_type (file (read open)))\n'
                   b'(allow dumpstate property_type (file (read open)))\n(allow init dev_type (blk_file (read open)))\n'
                   b'(allow shell dev_type (blk_file (getattr)))\n'),
            vendor: vendor_cil,
            'SYSTEM_EXT/etc/selinux/system_ext_sepolicy.cil': b'', 'PRODUCT/etc/selinux/product_sepolicy.cil': b'',
            'VENDOR/etc/selinux/plat_pub_versioned.cil': b'', 'ODM/etc/selinux/odm_sepolicy.cil': b''}
        check = lambda rule_id, members: subject.RULES[rules[rule_id]['type']](rules[rule_id], self.harness(members))[0]
        ids = ('firmware-release-present', 'firmware-release-service', 'firmware-release-nodes',
               'firmware-release-labels', 'firmware-release-property', 'firmware-release-setter',
               'firmware-release-readers', 'firmware-image-readers', 'firmware-image-writers',
               'firmware-modem-image-readers', 'firmware-uefi-image-readers', 'firmware-xbl-image-readers')
        for rule_id in ids:
            self.assertTrue(check(rule_id, good), rule_id)
        grant = lambda rule: {vendor: vendor_cil + rule.encode() + b'\n'}
        for rule_id, change in [
                ('firmware-release-present', {'VENDOR/etc/diamaneos/firmware-releases.txt': None}),
                ('firmware-release-service', {rc: good[rc].replace(b'    ioprio idle 7\n', b'')}),
                ('firmware-release-service', {rc: good[rc].replace(b'    timeout_period 60\n', b'')}),
                ('firmware-release-service', {rc: good[rc].replace(b'${ro.boot.slot_suffix}', b'_a')}),
                ('firmware-release-service', {rc: good[rc].replace(b'    capabilities\n', b'    capabilities SYS_RAWIO\n')}),
                ('firmware-release-service', {rc: good[rc] + b'    class main\n'}),
                ('firmware-release-service', {rc: good[rc] + b'    group vendor_fwrelease system\n'}),
                ('firmware-release-service', {rc: good[rc].replace(b'sys.boot_completed=1', b'vendor.fwrelease=1')}),
                ('firmware-release-nodes', {ueventd: good[ueventd].replace(f'{ufs}tz_b   0640'.encode(),
                                                                          f'{ufs}tz_b   0660'.encode())}),
                ('firmware-release-nodes', {ueventd: good[ueventd].replace(f'{ufs}xbl_a   0640   root   vendor_fwrelease\n'
                                                                          .encode(), b'')}),
                ('firmware-release-nodes', {ueventd: good[ueventd] + f'{ufs}vbmeta_a   0640   root   vendor_fwrelease\n'
                                            .encode()}),
                ('firmware-release-nodes', {ueventd: good[ueventd] + b'/dev/block/sdb   0640   root   vendor_fwrelease\n'}),
                ('firmware-release-labels', {contexts: good[contexts].replace(
                    f'{ufs}tz_[ab]      u:object_r:vendor_firmware_image_block_device'.encode(),
                    f'{ufs}tz_[ab]      u:object_r:vendor_custom_ab_block_device'.encode())}),
                ('firmware-release-labels', {contexts: good[contexts].replace(
                    f'{ufs}vbmeta_[ab]      u:object_r:vendor_custom_ab_block_device'.encode(),
                    f'{ufs}vbmeta_[ab]      u:object_r:vendor_firmware_image_block_device'.encode())}),
                ('firmware-release-property', {properties: good[properties].replace(b'exact string', b'exact enum mixed')}),
                ('firmware-release-setter', grant('(allow rild vendor_diamaneos_firmware_release_prop '
                                                  '(property_service (set)))')),
                ('firmware-release-readers', grant('(allow shell vendor_diamaneos_firmware_release_prop (file (read)))')),
                ('firmware-release-readers', grant('(allow rild property_type (file (read)))')),
                ('firmware-image-readers', grant('(allow rild vendor_firmware_image_block_device (blk_file (read)))')),
                ('firmware-image-readers', grant('(allow shell dev_type (blk_file (read)))')),
                ('firmware-image-writers', grant('(allow vendor_fwrelease vendor_firmware_image_block_device '
                                                 '(blk_file (write)))')),
                ('firmware-image-writers', {vendor: vendor_cil.replace(b'(type vendor_firmware_image_block_device)\n', b'')}),
                ('firmware-modem-image-readers', grant('(allow rild vendor_modem_block_device (blk_file (read)))')),
                ('firmware-uefi-image-readers', grant('(allow rild vendor_uefi_block_device (blk_file (read)))')),
                ('firmware-xbl-image-readers', grant('(allow rild vendor_xbl_block_device (blk_file (read)))'))]:
            with self.subTest(rule=rule_id, change=sorted(change)):
                members = {k: v for k, v in {**good, **change}.items() if v is not None}
                self.assertFalse(check(rule_id, members))

    def test_audio_source_rules(self):
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        lib, hal = 'VENDOR/lib64/', 'VENDOR/lib64/hw/audio.primary.volcano.so'
        manifest = 'VENDOR/etc/vintf/manifest.xml'
        rm = 'VENDOR/etc/audio/sku_volcano/resourcemanager_volcano_mtp_fps.xml'
        good = {hal: b'\x7fELF libar-pal.so\0vendor.qti.hardware.AGMIPC@1.0.so\0HMI\0',
                lib + 'libar-pal.so': b'\x7fELF libagmclient.so\0libvui_intf.so\0',
                lib + 'libagm.so': b'\x7fELF libar-gsl.so\0libats.so\0',
                manifest: b'<name>vendor.qti.hardware.AGMIPC</name><name>android.hardware.bluetooth</name>',
                rm: b'<speaker_protection_enabled>1</speaker_protection_enabled>'}
        check = lambda rule_id, members: subject.RULES[rules[rule_id]['type']](rules[rule_id], self.harness(members))[0]
        for rule_id in ('audio-source-dropped', 'audio-hal-not-stock', 'audio-pal-not-stock', 'audio-agm-not-stock',
                        'audio-pal-links', 'audio-agm-links', 'audio-hal-links', 'audio-declared',
                        'audio-speaker-protection-on'):
            self.assertTrue(check(rule_id, good), rule_id)
        # Each stock piece fails its rule.
        for rule_id, change in [
                ('audio-source-dropped', {lib + 'vendor.qti.hardware.pal@1.0-impl.so': b'x'}),
                ('audio-source-dropped', {lib + 'libarmemlog.so': b'x'}),
                ('audio-source-dropped', {'VENDOR/etc/vintf/manifest/manifest_non_qmaa.xml': b'x'}),
                ('audio-hal-not-stock', {hal: good[hal] + bytes.fromhex('5148e9e387efbad9a545760ff257b8a3')}),
                ('audio-pal-not-stock', {lib + 'libar-pal.so': bytes.fromhex('d374661ca1aec5ed9f33f5aefde042f3')}),
                ('audio-agm-not-stock', {lib + 'libagm.so': bytes.fromhex('b214b1a78516520aa6d493c7c44c27e9')}),
                ('audio-pal-links', {lib + 'libar-pal.so': good[lib + 'libar-pal.so'] + b'libarmemlog.so\0'}),
                ('audio-agm-links', {lib + 'libagm.so': good[lib + 'libagm.so'] + b'libaudio_log_utils.so\0'}),
                ('audio-hal-links', {hal: good[hal] + b'vendor.qti.hardware.pal@1.0-impl.so\0'}),
                ('audio-declared', {manifest: good[manifest] + b'<name>vendor.qti.hardware.pal</name>'}),
                ('audio-speaker-protection-on', {rm: good[rm].replace(b'>1<', b'>0<')})]:
            with self.subTest(rule=rule_id, change=sorted(change)):
                self.assertFalse(check(rule_id, {**good, **change}))
    def test_wlan_factory_mac_rules(self):
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        rc, ueventd, fc = 'VENDOR/etc/init/imeiprovd.rc', 'VENDOR/etc/ueventd.rc', 'VENDOR/etc/selinux/vendor_file_contexts'
        ini, plat, vendor = ('VENDOR/etc/wifi/qca6750/WCNSS_qcom_cfg.ini', 'SYSTEM/etc/selinux/plat_sepolicy.cil',
                             'VENDOR/etc/selinux/vendor_sepolicy.cil')
        vendor_cil = (b'(type vendor_diamaneos_wlan_mac_file)\n(typeattributeset file_type (vendor_diamaneos_wlan_mac_file))\n'
                      b'(allow diamaneos_imeiprov vendor_diamaneos_wlan_mac_file (file (write create open)))\n'
                      b'(allow ueventd vendor_diamaneos_wlan_mac_file (file (read getattr open)))\n')
        good = {
            rc: (b'service vendor.imeiprovd-wlan /vendor/bin/imeiprovd --wlan-mac\n    oneshot\n    disabled\n\n'
                 b'on post-fs\n    start vendor.imeiprovd-bt\n    # The firmware tree.\n'
                 b'    mkdir /mnt/vendor/wlan_mac 0710 root vendor_imeiprov\n'
                 b'    mkdir /mnt/vendor/wlan_mac/wlan 0710 root vendor_imeiprov\n'
                 b'    mkdir /mnt/vendor/wlan_mac/wlan/qca_cld 0710 root vendor_imeiprov\n'
                 b'    mkdir /mnt/vendor/wlan_mac/wlan/qca_cld/qca6750 0700 vendor_imeiprov vendor_imeiprov\n'
                 b'    exec_start vendor.imeiprovd-wlan\n'),
            ueventd: b'firmware_directories /vendor/firmware_mnt/image/\nfirmware_directories /mnt/vendor/wlan_mac/\n',
            fc: b'/mnt/vendor/wlan_mac(/.*)?   u:object_r:vendor_diamaneos_wlan_mac_file:s0\n',
            ini: b'gEnableWoW=2\nread_mac_addr_from_mac_file=1\n',
            plat: (b'(type init)\n(type vendor_init)\n(type ueventd)\n(type rild)\n(type diamaneos_imeiprov)\n'
                   b'(allow init file_type (file (read write create open)))\n'
                   b'(allow vendor_init file_type (file (read write create open)))\n'),
            vendor: vendor_cil,
            'SYSTEM_EXT/etc/selinux/system_ext_sepolicy.cil': b'', 'PRODUCT/etc/selinux/product_sepolicy.cil': b'',
            'VENDOR/etc/selinux/plat_pub_versioned.cil': b'', 'ODM/etc/selinux/odm_sepolicy.cil': b''}
        check = lambda rule_id, members: subject.RULES[rules[rule_id]['type']](rules[rule_id], self.harness(members))[0]
        ids = ('wlan-factory-mac-service', 'wlan-factory-mac-firmware-dir', 'wlan-factory-mac-label',
               'wlan-factory-mac-driver-config', 'wlan-factory-mac-readers', 'wlan-factory-mac-writers',
               'wlan-factory-mac-creators')
        for rule_id in ids:
            self.assertTrue(check(rule_id, good), rule_id)
        for rule_id, change in [
                ('wlan-factory-mac-service', {rc: good[rc].replace(b'exec_start vendor.imeiprovd-wlan',
                                                                   b'start vendor.imeiprovd-wlan')}),
                ('wlan-factory-mac-service', {rc: good[rc].replace(b'on post-fs\n', b'on boot\n')}),
                ('wlan-factory-mac-service', {rc: good[rc].replace(b'qca6750 0700', b'qca6750 0777')}),
                ('wlan-factory-mac-firmware-dir', {ueventd: b'firmware_directories /vendor/firmware_mnt/image/\n'}),
                ('wlan-factory-mac-label', {fc: b'/mnt/vendor(/.*)?   u:object_r:mnt_vendor_file:s0\n'}),
                ('wlan-factory-mac-driver-config', {ini: b'read_mac_addr_from_mac_file=0\n'}),
                ('wlan-factory-mac-readers', {vendor: vendor_cil + b'(allow rild file_type (file (read)))\n'}),
                ('wlan-factory-mac-readers', {vendor: vendor_cil + b'(allow diamaneos_imeiprov '
                                              b'vendor_diamaneos_wlan_mac_file (file (read)))\n'}),
                ('wlan-factory-mac-writers', {vendor: vendor_cil + b'(allow ueventd vendor_diamaneos_wlan_mac_file '
                                              b'(file (write)))\n'}),
                ('wlan-factory-mac-creators', {vendor: vendor_cil + b'(allow rild vendor_diamaneos_wlan_mac_file '
                                               b'(file (create)))\n'}),
                ('wlan-factory-mac-creators', {vendor: vendor_cil.replace(b'(type vendor_diamaneos_wlan_mac_file)\n', b'')})]:
            with self.subTest(rule=rule_id, change=sorted(change)):
                members = {k: v for k, v in {**good, **change}.items() if v is not None}
                self.assertFalse(check(rule_id, members))

    def test_wlan_mac_log_levels_on_user_builds(self):
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        product, vendor = 'PRODUCT/etc/build.prop', 'VENDOR/build.prop'
        good = {product: b'ro.product.name=FP6\nlog.tag.netd=W\n', vendor: b'log.tag.wpa_supplicant=I\n'}
        check = lambda rule_id, members: subject.RULES[rules[rule_id]['type']](rules[rule_id], self.harness(members))[0]
        for rule_id in ('netd-calls-not-logged-user', 'supplicant-debug-not-logged-user'):
            self.assertEqual(rules[rule_id]['variants'], ['user'])
            self.assertTrue(check(rule_id, good), rule_id)
        self.assertFalse(check('netd-calls-not-logged-user', {**good, product: b'log.tag.netd=I\n'}))
        self.assertFalse(check('netd-calls-not-logged-user', {**good, product: b'log.tag.netd=W\nlog.tag.netd=D\n'}))
        self.assertFalse(check('supplicant-debug-not-logged-user', {**good, vendor: b'ro.vendor.x=1\n'}))
        self.assertFalse(subject.rule_applies(rules['netd-calls-not-logged-user'], 'userdebug', False))

    def test_wlan_driver_own_mac_not_logged(self):
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        rule, ko = rules['wlan-driver-own-mac-not-logged'], 'VENDOR_DLKM/lib/modules/qca_cld3_qca6750.ko'
        check = lambda data: subject.RULES[rule['type']](rule, self.harness({ko: data}))[0]
        self.assertTrue(check(b'\x7fELF..%s: %d: txrx_peer NULL!! peer_id %u\x00..'))
        self.assertFalse(check(b'\x7fELF..%s: %d: txrx_peer NULL!! peer mac_addr(%02x:%02x:%02x:**:**:%02x)\x00'))
        self.assertFalse(check(b'\x7fELF..no such line\x00'))

    def test_component_override_must_be_the_only_one(self):
        override = (b'<config><component-override package="com.qualcomm.qti.lpa">'
                    b'<component class="a.Esim" enabled="false"/><component class="a.Lpa" enabled="false"/>'
                    b'</component-override></config>')
        members = {'PRODUCT/etc/sysconfig/lpa.xml': override,
                   'PRODUCT/etc/permissions/privapp.xml': b'<permissions package="com.qualcomm.qti.lpa"/>'}
        rule = {'file': 'PRODUCT/etc/sysconfig/lpa.xml', 'package': 'com.qualcomm.qti.lpa',
                'components': {'a.Esim': 'false', 'a.Lpa': 'false'}, 'scan': ['PRODUCT', 'VENDOR'],
                'allowed_files': ['PRODUCT/etc/sysconfig/lpa.xml', 'PRODUCT/etc/permissions/privapp.xml']}
        self.assertTrue(subject.rule_component_override(rule, self.harness(members))[0])
        members['VENDOR/etc/sysconfig/extra.xml'] = override.replace(b'false', b'true')
        self.assertFalse(subject.rule_component_override(rule, self.harness(members))[0])

    def test_zip_and_binary_rules(self):
        jar = io.BytesIO()
        with zipfile.ZipFile(jar, 'w') as inner:
            inner.writestr('classes2.dex', b'dex\x00network_state_poll_window_ms\x00')
        v = self.harness({'SYSTEM/framework/telephony-common.jar': jar.getvalue()},
                         kernel=self.root)
        (self.root / 'Image').write_bytes(b'\x017    %.*s\nprint_kernel_cmdline_names Unknown kernel command line parameters')
        self.assertTrue(subject.rule_zip_contains({'file': 'SYSTEM/framework/telephony-common.jar',
                                                   'text': 'network_state_poll_window_ms'}, v)[0])
        rules = json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']
        mac = next(r for r in rules if r['id'] == 'wifi-mac-print')
        self.assertTrue(subject.rule_binary_count(mac, v)[0])
        (self.root / 'Image').write_bytes(b'\x017    %s\nprint_kernel_cmdline_names Unknown kernel command line parameters')
        self.assertFalse(subject.rule_binary_count(mac, v)[0])
        # libvmmem with its functions, and the build without linux/mem-buf.h.
        lend = next(r for r in rules if r['id'] == 'buffer-lending-library')
        for data, good in ((b'/dev/mem_buf_vm/\0/dev/membuf\0MemorySizeHint() NOT SUPPORTED.\0', True),
                           (b'/dev/mem_buf_vm/\0LIBVMMEMLendDmabufIoctl() NOT SUPPORTED.\0', False),
                           (b'/dev/membuf\0LIBVMMEMIsExclusiveOwnerDmabuf() NOT SUPPORTED.\0', False),
                           (b'/dev/mem_buf_vm/\0', False)):
            self.assertEqual(subject.rule_binary_count(lend, self.harness({lend['file']: data}))[0], good, data)
        # Texts that must be absent from every entry of the archive.
        jar = io.BytesIO()
        with zipfile.ZipFile(jar, 'w') as inner:
            inner.writestr('classes.dex', b'dex\x00supl.diamaneos.de\x00')
            inner.writestr('classes2.dex', b'dex\x00.psds.grapheneos.org\x00')
        v = self.harness({'SYSTEM/framework/services.jar': jar.getvalue()})
        rule = {'file': 'SYSTEM/framework/services.jar', 'text': 'supl.diamaneos.de'}
        self.assertTrue(subject.rule_zip_contains(dict(rule, absent=['supl.grapheneos.org']), v)[0])
        for change, detail in (({'absent': ['.psds.grapheneos.org']}, 'contains .psds.grapheneos.org'),
                               ({'text': 'missing.example'}, 'does not contain missing.example')):
            with self.subTest(change=change):
                self.assertEqual((False, detail), subject.rule_zip_contains(dict(rule, **change), v))
        # dex_only: an unused upstream value in the APK's resources does not count.
        apk = io.BytesIO()
        with zipfile.ZipFile(apk, 'w') as inner:
            inner.writestr('resources.arsc', b'https://releases.grapheneos.org/')
            inner.writestr('classes.dex', b'dex\x00.diamaneos.de/\x00')
        v = self.harness({'SYSTEM/priv-app/U/U.apk': apk.getvalue()})
        rule = {'file': 'SYSTEM/priv-app/U/U.apk', 'text': '.diamaneos.de/', 'absent': ['grapheneos.org']}
        self.assertFalse(subject.rule_zip_contains(rule, v)[0])
        self.assertTrue(subject.rule_zip_contains(dict(rule, dex_only=True), v)[0])

    def test_hook_rules_name_each_lost_hook(self):
        from tests.build.test_code_calls import jar, make_dex, make_elf
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        for rule_id in ('decode-gate-framework-hooks', 'decode-gate-system-server-hook', 'task-snapshot-own-files'):
            rule = rules[rule_id]
            hooks = [(m, h) for m, want in rule['methods'].items()
                     for h in want.get('calls', []) + want.get('fields', [])]

            def check(drop=None, rule=rule):
                methods = {m: [('field' if h in rule['methods'][m].get('fields', []) else 'call', h)
                               for h in rule['methods'][m].get('calls', []) + rule['methods'][m].get('fields', [])
                               if (m, h) != drop] + [('units', [0x000e])]
                           for m in rule['methods'] if m != drop}
                return subject.RULES[rule['type']](rule, self.harness({rule['file']: jar(make_dex(methods))}))
            with self.subTest(rule=rule_id):
                self.assertEqual('dex_calls', rule['type'])
                self.assertTrue(check()[0])
                for method, hook in hooks:
                    self.assertEqual((False, f'{method} lacks {hook}'), check((method, hook)))
                method = next(iter(rule['methods']))
                self.assertEqual((False, f'{method} is not in {rule["file"]}'), check(method))
        framework = rules['decode-gate-framework-hooks']['methods']
        for entry in ('BitmapFactory;->decodeByteArray', 'BitmapRegionDecoder;->newInstance', 'Movie;->decodeStream',
                      'ImageDecoder;->decodeDrawableImpl', 'ContentResolver;->loadThumbnail',
                      'ImageView;->getDrawableFromUri', 'AssetManager;->open', 'Resources;->openRawResource',
                      'ResourcesImpl;->loadDrawableForCookie', 'Icon;->loadDrawableInner',
                      'ActivityThread;->handleBindApplication'):
            self.assertTrue(any(entry in method for method in framework), entry)

        rule = rules['vold-cards-in-vm-hooks']
        self.assertEqual('elf_calls', rule['type'])
        self.assertIn('android::vold::PublicVolume::doMount', rule['functions'])
        self.assertIn('android::vold::Disk::readPartitions', rule['functions'])

        def vold(drop=None, extra=None):
            functions = {f: [('bl', c) for c in want.get('calls', []) if (f, c) != drop] + ['nop']
                         for f, want in rule['functions'].items() if f != drop}
            for function, callees in rule['functions'].items():
                for callee in callees.get('calls', []) + callees.get('never', []):
                    functions.setdefault(callee, ['nop'])
            for function, callee in (extra or {}).items():
                functions.setdefault(callee, ['nop'])
                functions[function] = [('bl', callee)] + functions.get(function, ['nop'])
            if not extra:
                for name in rule['absent'] + [c for want in rule['functions'].values() for c in want.get('never', [])]:
                    functions.pop(name, None)
            return subject.RULES['elf_calls'](rule, self.harness({rule['file']: make_elf(functions)}))
        self.assertEqual((True, f'every hook in place in SYSTEM/bin/vold ({len(rule["functions"])} checked)'), vold())
        for function, want in rule['functions'].items():
            for callee in want.get('calls', []):
                self.assertEqual((False, f'{function} does not call {callee}'), vold((function, callee)))
            for callee in want.get('never', []):
                ok, detail = vold(extra={function: callee})
                self.assertFalse(ok)
                self.assertIn(f'{function} calls {callee}', detail)
        self.assertEqual((False, 'android::vold::PublicVolume::doMount is not in SYSTEM/bin/vold'),
                         vold('android::vold::PublicVolume::doMount'))
        for name in rule['absent']:
            ok, detail = vold(extra={'android::vold::VolumeManager::start': name})
            self.assertIn(f'SYSTEM/bin/vold has {name}', detail)

    def test_task_snapshot_rule_names_another_caller_of_the_clean_file_reader(self):
        from tests.build.test_code_calls import jar, make_dex
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        rule = rules['task-snapshot-own-files']
        read = 'Lcom/android/internal/diamaneos/cleancopies/CleanFileStream;->read'
        self.assertEqual({read}, set(rule['only_callers']))
        wallpaper = ('Lcom/android/server/wallpaper/WallpaperVmSanitizer;->openClean(Ljava/io/File;)'
                     'Lcom/android/internal/diamaneos/cleancopies/CleanFileStream;')
        self.assertIn(wallpaper, rule['only_callers'][read])

        def check(extra):
            methods = {m: [('field' if h in want.get('fields', []) else 'call', h)
                           for h in want.get('calls', []) + want.get('fields', [])] + [('units', [0x000e])]
                       for m, want in rule['methods'].items()}
            methods.update(extra)
            return subject.rule_dex_calls(rule, self.harness({rule['file']: jar(make_dex(methods))}))
        self.assertTrue(check({})[0])
        self.assertTrue(check({wallpaper: [('call', read)]})[0])
        sneaky = 'Lcom/android/server/wm/TaskPersister;->restoreImage(Ljava/lang/String;)Landroid/graphics/Bitmap;'
        self.assertEqual((False, f'{read} is also called by {sneaky}'), check({sneaky: [('call', read)]}))

    def test_file_contexts_label_names_every_line_that_relabels_a_path(self):
        plat = (b'# comment\n/data(/.*)?\t\tu:object_r:system_data_file:s0\n'
                b'/data/system_ce           u:object_r:system_userdir_file:s0\n'
                b'/data/system_ce/[0-9]+/backup(/.*)?\tu:object_r:backup_data_file:s0\n')
        rule = {'files': ['SYSTEM/etc/selinux/plat_file_contexts', 'VENDOR/etc/selinux/vendor_file_contexts'],
                'device_paths': ['/data/system_ce/0/snapshots', '/data/system_ce/10/snapshots/u/1_reduced.jpg'],
                'label': 'u:object_r:system_data_file:s0'}
        members = {'SYSTEM/etc/selinux/plat_file_contexts': plat}
        self.assertEqual((True, '2 paths labelled u:object_r:system_data_file:s0'),
                         subject.rule_file_contexts_label(rule, self.harness(members)))
        vendor = b'/data/system_ce/[0-9]+/snapshots(/.*)?  u:object_r:vendor_snapshot_file:s0\n'
        ok, detail = subject.rule_file_contexts_label(rule, self.harness(
            dict(members, **{'VENDOR/etc/selinux/vendor_file_contexts': vendor})))
        self.assertFalse(ok)
        self.assertIn('/data/system_ce/0/snapshots is u:object_r:vendor_snapshot_file:s0 by '
                      '/data/system_ce/[0-9]+/snapshots(/.*)? in VENDOR/etc/selinux/vendor_file_contexts', detail)
        self.assertIn('/data/system_ce/10/snapshots/u/1_reduced.jpg is u:object_r:vendor_snapshot_file:s0', detail)
        default = plat.replace(b'system_data_file', b'other_data_file')
        self.assertFalse(subject.rule_file_contexts_label(rule, self.harness(
            {'SYSTEM/etc/selinux/plat_file_contexts': default}))[0])
        self.assertEqual((False, 'no line labels /data/system_ce/0/snapshots; '
                                 'no line labels /data/system_ce/10/snapshots/u/1_reduced.jpg'),
                         subject.rule_file_contexts_label(rule, self.harness(
                             {'SYSTEM/etc/selinux/plat_file_contexts': b'/system(/.*)? u:object_r:system_file:s0\n'})))
        self.assertFalse(subject.rule_file_contexts_label(rule, self.harness({}))[0])
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        committed = rules['task-snapshot-label']
        self.assertEqual('file_contexts_label', committed['type'])
        self.assertTrue(subject.rule_file_contexts_label(committed, self.harness(members))[0])

    def test_system_data_file_writers_are_the_reviewed_domains(self):
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        rule = rules['system-data-file-writers']
        self.assertEqual('sepolicy_sources', rule['type'])
        plat = (b'(type init)\n(type installd)\n(type system_server)\n(type vold)\n(type vold_prepare_subdirs)\n'
                b'(type untrusted_app)\n(type system_data_file)\n(type app_data_file)\n(type zygote)\n'
                b'(typeattributeset data_file_type (system_data_file app_data_file))\n'
                b'(typeattributeset appdomain (untrusted_app))\n'
                b'(allow init data_file_type (dir (create write add_name)))\n'
                b'(allow installd system_data_file (dir (rename reparent remove_name)))\n'
                b'(allow system_server system_data_file (file (create write rename link)))\n'
                b'(allow vold system_data_file (lnk_file (create)))\n'
                b'(allow vold_prepare_subdirs system_data_file (dir (add_name)))\n'
                b'(allow zygote system_data_file (file (read open getattr)))\n'
                b'(allow appdomain app_data_file (file (create write)))\n')
        others = {name: b'' for name in rule['files'] if '*' not in name}
        judge = lambda extra: subject.rule_sepolicy_sources(
            rule, self.harness({**others, 'SYSTEM/etc/selinux/plat_sepolicy.cil': plat + extra}))
        ok, detail = judge(b'')
        self.assertTrue(ok, detail)
        for grant, domain in ((b'(allow appdomain data_file_type (file (append)))\n', 'untrusted_app'),
                              (b'(allow zygote system_data_file (dir (write)))\n', 'zygote'),
                              (b'(allow zygote system_data_file (lnk_file (create)))\n', 'zygote'),
                              (b'(allow zygote system_data_file (file (link)))\n', 'zygote')):
            with self.subTest(grant=grant):
                self.assertEqual((False, 'also ' + domain), judge(grant))
        self.assertTrue(judge(b'(allow zygote system_data_file (dir (search getattr)))\n')[0])

    def test_toolbox_cleanup_exception_is_only_for_the_reviewed_directory_permissions(self):
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        rule = rules['system-data-file-writers']
        plat = (b'(type toolbox)\n(type untrusted_app)\n(type system_data_file)\n'
                b'(typeattributeset appdomain (untrusted_app))\n'
                b'(typeattributeset data_file_type (system_data_file))\n'
                b'(allow toolbox system_data_file (dir (write add_name remove_name)))\n'
                b'(allow toolbox system_data_file (file (getattr unlink)))\n')
        others = {name: b'' for name in rule['files'] if '*' not in name}
        judge = lambda extra: subject.rule_sepolicy_sources(
            rule, self.harness({**others, 'SYSTEM/etc/selinux/plat_sepolicy.cil': plat + extra}))
        self.assertTrue(judge(b'')[0])
        for cls, perm in [('file', 'create'), ('file', 'write'), ('file', 'append'), ('file', 'link'),
                          ('file', 'rename'), ('lnk_file', 'create'), ('lnk_file', 'write'),
                          ('dir', 'create'), ('dir', 'rename'), ('dir', 'reparent')]:
            with self.subTest(cls=cls, perm=perm):
                self.assertEqual((False, 'also toolbox'), judge(
                    ('(allow toolbox system_data_file (' + cls + ' (' + perm + ')))\n').encode()))
        self.assertEqual((False, 'also toolbox'), judge(
            b'(allow toolbox data_file_type (dir (write reparent)))\n'))
        self.assertEqual((False, 'also untrusted_app'), judge(
            b'(allow appdomain data_file_type (file (create write)))\n'))
        self.assertEqual((False, 'also untrusted_app'), judge(
            b'(allow appdomain data_file_type (dir (add_name)))\n'))

    def test_hook_rules_fail_when_the_code_cannot_be_read(self):
        from tests.build.test_code_calls import jar, make_elf
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        cases = (('decode-gate-framework-hooks', {}, 'FileNotFoundError'),
                 ('decode-gate-framework-hooks', {'SYSTEM/framework/framework.jar': jar()}, 'no dex files'),
                 ('decode-gate-framework-hooks', {'SYSTEM/framework/framework.jar': b'x'}, 'BadZipFile'),
                 ('vold-cards-in-vm-hooks', {}, 'FileNotFoundError'),
                 ('vold-cards-in-vm-hooks', {'SYSTEM/bin/vold': make_elf({'a::b': ['nop']}, debugdata=False)},
                  'no .gnu_debugdata'))
        for rule_id, members, detail in cases:
            with self.subTest(rule=rule_id, detail=detail):
                v = self.harness(members)
                v.results = []
                rule = rules[rule_id]
                subject.Verification.add(v, rule_id, 'why', lambda: subject.RULES[rule['type']](rule, v))
                self.assertEqual('FAIL', v.results[0]['status'])
                self.assertIn(detail, v.results[0]['detail'])
        empty = {'type': 'dex_calls', 'file': 'SYSTEM/framework/framework.jar', 'methods': {'La;->b()V': {}}}
        self.assertEqual((False, 'the rule names a method without a hook, or none'),
                         subject.rule_dex_calls(empty, self.harness({})))
        empty = {'type': 'elf_calls', 'file': 'SYSTEM/bin/vold', 'functions': {}}
        self.assertEqual((False, 'the rule names a function without a hook, or none'),
                         subject.rule_elf_calls(empty, self.harness({})))

    def test_updater_server_hosts_are_exact(self):
        rule = next(r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']
                    if r['id'] == 'updater-server')
        # The strings the shared download policy builds its URLs from, and an unrelated namespace.
        production = ['https://', 'releases', 'apps', '-na', '.diamaneos.de/', 'Lde/diamaneos/downloads/DownloadPolicy;',
                      'http://schemas.android.com/apk/res/android']

        def check(*strings, drop=()):
            apk = io.BytesIO()
            with zipfile.ZipFile(apk, 'w') as inner:
                inner.writestr('resources.arsc', b'https://releases.grapheneos.org/')
                inner.writestr('classes.dex', dex(*[s for s in production if s not in drop]))
                inner.writestr('classes2.dex', dex(*strings))
            return subject.RULES[rule['type']](rule, self.harness({rule['file']: apk.getvalue()}))
        self.assertEqual((True, 'builds only releases-na.diamaneos.de, releases.diamaneos.de'), check())
        for strings, drop, detail in (
                (['.staging.diamaneos.de/'], (),
                 'builds other hosts releases-na.staging.diamaneos.de, releases.staging.diamaneos.de'),
                (['.test.diamaneos.de/'], (), 'builds other hosts releases-na.test.diamaneos.de'),
                (['https://releases.staging.diamaneos.de/'], (), 'builds other hosts releases.staging.diamaneos.de'),
                (['https://updates.example.org/'], (), "names the URL 'https://updates.example.org/'"),
                (['http://'], ('https://',), "names the URL 'http://'"),
                (['http://releases.diamaneos.de/'], (), "names diamaneos.de in 'http://releases.diamaneos.de/'"),
                (['releases-staging'], (), "has the other label 'releases-staging'"),
                (['releases.grapheneos.org'], (), 'contains grapheneos.org'),
                ([], ('-na',), "does not contain '-na'"),
                ([], ('.diamaneos.de/',), 'does not build releases-na.diamaneos.de, releases.diamaneos.de')):
            with self.subTest(strings=strings, drop=drop):
                ok, found = check(*strings, drop=drop)
                self.assertFalse(ok)
                self.assertIn(detail, found)
        with self.assertRaises(ValueError):
            subject.dex_strings(dex('https://')[:0x76])

    def test_service_rules_name_the_listed_hosts(self):
        # The image uses the DiamaneOS hosts that config/service-hosts.json lists, and not GrapheneOS's.
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        services = {s['id']: s for s in json.loads((ROOT / 'config/service-hosts.json').read_text())['services']}
        for rule_id, service_id in (('supl-proxy', 'supl'), ('psds-server', 'psds-cache'),
                                    ('rkp-proxy', 'rkp-proxy'), ('widevine-proxy', 'widevine-proxy'),
                                    ('network-location-relay', 'network-location')):
            with self.subTest(rule=rule_id):
                rule, service = rules[rule_id], services[service_id]
                self.assertEqual('zip_contains', rule['type'])
                self.assertIn(service['diamaneos_host'], rule['text'])
                inherited = service['upstream_host']
                self.assertTrue(any(text in inherited or inherited.endswith(text) for text in rule['absent']))
        time = rules['https-time-server']['arrays']['array/config_httpsTimeUrls']
        self.assertEqual([f'https://{services["time"]["diamaneos_host"]}/generate_204'], time)
        # The Updater's download code and its pins name the hosts that config/service-hosts.json lists.
        updates, server = services['os-updates'], rules['updater-server']
        self.assertIn(updates['diamaneos_host'], server['hosts'])
        self.assertTrue(any(updates['upstream_host'].endswith(text) for text in server['absent']))
        pins = rules['updater-pins']['network_security_config']
        self.assertEqual(sorted(server['hosts']), sorted(pins['domains']))
        self.assertEqual([updates['upstream_host']], pins['upstream_domains'])
        check, online, dns = (services[i] for i in ('connectivity-check', 'online-probe', 'dns-check'))
        servers = rules['connectivity-check-servers']
        self.assertEqual({f'"{scheme}://{check["diamaneos_host"]}/generate_204"' for scheme in ('http', 'https')},
                         set(servers['values'].values()))
        self.assertEqual([f'http://{online["diamaneos_host"]}/{path}' for path in ('gen_204', 'generate_204')],
                         servers['arrays']['array/default_captive_portal_fallback_urls_grapheneos'])
        hosts = rules['connectivity-check-hosts']
        self.assertTrue(hosts['text'].endswith('.' + dns['diamaneos_host']))
        self.assertEqual({check['upstream_host'], online['upstream_host'], dns['upstream_host']}, set(hosts['absent']))
        for rule_id in ('dns-check-resolver-dot', 'dns-check-resolver-doh'):
            with self.subTest(rule=rule_id):
                self.assertIn(dns['diamaneos_host'], rules[rule_id]['text'])
                self.assertEqual([dns['upstream_host']], rules[rule_id]['absent'])

    def test_device_tree_rules(self):
        rules = json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']
        ramoops = next(r for r in rules if r['id'] == 'ramoops')
        firmware = next(r for r in rules if r['id'] == 'touch-firmware-path')
        tree = {'/': {}, '/chosen': {'bootargs': b'console=null firmware_class.path=/vendor/firmware_mnt,/vendor/firmware\0'},
                '/reserved-memory': {},
                '/reserved-memory/ramoops_region': {'compatible': b'ramoops\0', 'reg': cells(9, 0xfe000000, 0, 0x400000),
                    'console-size': cells(0x200000), 'pmsg-size': cells(0x200000),
                    'record-size': cells(0), 'ftrace-size': cells(0), 'mem-type': cells(0), 'no-map': b''},
                '/soc': {}}
        (self.root / 'dtbs').mkdir()
        (self.root / 'dtbs/fp6.dtb').write_bytes(dtb(tree))
        v = self.harness({}, kernel=self.root)
        self.assertEqual((True, ''), subject.rule_devicetree(ramoops, v))
        self.assertEqual((True, ''), subject.rule_devicetree(firmware, v))
        tree['/soc/ramoops_region'] = {}
        tree['/reserved-memory/ramoops_region']['alloc-ranges'] = cells(0, 0, 0xffffffff, 0xffffffff)
        (self.root / 'dtbs/fp6.dtb').write_bytes(dtb(tree))
        ok, detail = subject.rule_devicetree(ramoops, v)
        self.assertFalse(ok)
        self.assertIn('alloc-ranges', detail)
        self.assertIn('/soc still has ramoops_region', detail)

    def test_gunyah_boundary_page_stays_reserved(self):
        rules = json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']
        guard = next(r for r in rules if r['id'] == 'gunyah-4g-boundary-guard')
        node = '/reserved-memory/gunyah-4g-boundary-guard@fffff000'
        tree = {'/': {}, '/reserved-memory': {}, node: {'reg': cells(0, 0xfffff000, 0, 0x1000), 'no-map': b''}}
        (self.root / 'dtbs').mkdir()
        (self.root / 'dtbs/fp6.dtb').write_bytes(dtb(tree))
        v = self.harness({}, kernel=self.root)
        self.assertEqual((True, ''), subject.rule_devicetree(guard, v))
        # A device tree without the node, with the page mapped, or on another page lends it to a VM.
        for broken in ({'/': {}, '/reserved-memory': {}},
                       {'/': {}, '/reserved-memory': {}, node: {'reg': cells(0, 0xfffff000, 0, 0x1000)}},
                       {'/': {}, '/reserved-memory': {}, node: {'reg': cells(0, 0xffffe000, 0, 0x1000), 'no-map': b''}},
                       {'/': {}, '/reserved-memory': {}, node: {'reg': cells(0, 0xfffff000, 0, 0x2000), 'no-map': b''}}):
            (self.root / 'dtbs/fp6.dtb').write_bytes(dtb(broken))
            self.assertFalse(subject.rule_devicetree(guard, self.harness({}, kernel=self.root))[0])

    def test_usb_controller_takes_no_eud_extcon(self):
        rules = json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']
        usb = [r for r in rules if r['id'].startswith('usb-events-from-ucsi')]
        self.assertEqual(['kernel:dtbs/fp6.dtb'], [r['file'] for r in usb])
        tree = {'/': {}, '/soc': {}, '/soc/ssusb@a600000': {'usb-role-switch': b''},
                '/soc/qcom,pmic_glink': {}, '/soc/qcom,pmic_glink/qcom,ucsi': {},
                '/soc/qcom,pmic_glink/qcom,ucsi/connector': {},
                '/soc/qcom,pmic_glink/qcom,ucsi/connector/port': {},
                '/soc/qcom,pmic_glink/qcom,ucsi/connector/port/endpoint': {'remote-endpoint': cells(0x54)},
                '/soc/qcom,msm-eud@88e0000': {'status': b'disabled\0'}}
        (self.root / 'dtbs').mkdir()
        v = self.harness({}, kernel=self.root)
        for rule in usb:
            name = rule['file'].removeprefix('kernel:')
            (self.root / name).write_bytes(dtb(tree))
            self.assertEqual((True, ''), subject.rule_devicetree(rule, v))
        stock = copy.deepcopy(tree)
        stock['/soc/ssusb@a600000']['extcon'] = cells(0x2f0)
        stock['/soc/qcom,msm-eud@88e0000']['status'] = b'ok\0'
        (self.root / 'dtbs/fp6.dtb').write_bytes(dtb(stock))
        ok, detail = subject.rule_devicetree(usb[0], v)
        self.assertFalse(ok)
        self.assertIn('/soc/ssusb@a600000 still has extcon', detail)
        self.assertIn('status', detail)
        del tree['/soc/ssusb@a600000']['usb-role-switch']
        (self.root / 'dtbs/fp6.dtb').write_bytes(dtb(tree))
        self.assertIn('lacks usb-role-switch', subject.rule_devicetree(usb[0], v)[1])

    def test_download_mode_module_ignores_edl_reboots(self):
        rules = json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']
        rule = next(r for r in rules if r['id'] == 'download-reboot-refused')
        (self.root / 'modules').mkdir()
        v = self.harness({}, kernel=self.root)
        module = self.root / 'modules/qcom-dload-mode.ko'
        module.write_bytes(b'\x7fELF\0qcom,dload-mode\0full\0mini\0')
        self.assertEqual((True, ''), subject.rule_binary_count(rule, v))
        module.write_bytes(b'\x7fELF\0qcom,dload-mode\0edl\0qcom_dload\0Regulator enable failed(rc:%d)\n\0')
        ok, detail = subject.rule_binary_count(rule, v)
        self.assertFalse(ok)
        self.assertIn('edl', detail)
        self.assertIn('Regulator enable failed', detail)

    def test_tool_based_rules_use_the_build_tools(self):
        dump = ('Package name=x\n    resource 0x7f010000 bool/config_nightDisplayAvailable\n      () true\n'
                '    resource 0x7f020000 integer/config_tether_usb_functions\n      () 1\n')
        tools = FakeTools({('aapt2', 'resources'): dump,
                           ('aapt2', 'xmltree'): 'A: android:targetPackage="com.android.networkstack.tethering"',
                           ('aapt2', 'permissions'): "uses-permission: name='android.permission.MODIFY_AUDIO_SETTINGS'\n",
                           ('apksigner',): lambda args: 'Signer #1 certificate SHA-256 digest: '
                               + ('a' if 'bridge.apk' in str(args[-1]) else 'b') * 64 + '\n',
                           ('llvm-readelf',): '   12: 0000000000001234   120 FUNC    GLOBAL DEFAULT   14 AServiceManager_addService\n'
                                              '   13: 0000000000000000     0 FUNC    GLOBAL DEFAULT  UND AIBinder_new\n'})
        v = self.harness({'VENDOR/overlay/o.apk': b'apk', 'SYSTEM_EXT/priv-app/B/bridge.apk': b'apk',
                          'SYSTEM/framework/framework-res.apk': b'apk', 'VENDOR/bin/hal': b'elf'}, tools=tools)
        self.assertTrue(subject.rule_overlay({'apk': 'VENDOR/overlay/o.apk', 'values': {
            'bool/config_nightDisplayAvailable': 'true', 'integer/config_tether_usb_functions': '1'},
            'target': 'com.android.networkstack.tethering'}, v)[0])
        self.assertFalse(subject.rule_overlay({'apk': 'VENDOR/overlay/o.apk',
                                               'values': {'bool/config_nightDisplayAvailable': 'false'}}, v)[0])
        self.assertTrue(subject.rule_apk({'path': 'SYSTEM_EXT/priv-app/B/bridge.apk',
                                          'permissions': ['android.permission.MODIFY_AUDIO_SETTINGS'],
                                          'not_signed_like': 'SYSTEM/framework/framework-res.apk'}, v)[0])
        self.assertTrue(subject.rule_elf_exports({'path': 'VENDOR/bin/hal', 'symbols': ['AServiceManager_addService']}, v)[0])
        self.assertFalse(subject.rule_elf_exports({'path': 'VENDOR/bin/hal', 'symbols': ['AIBinder_new']}, v)[0])

    def test_audio_cfi_rules(self):
        rules = [r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']
                 if r['id'].startswith('audio-') and r['id'].endswith('-cfi')]
        self.assertEqual(11, len(rules))
        cfi = '   7: 0000000000004000    64 FUNC    GLOBAL DEFAULT   12 __cfi_check\n'
        plain = '   7: 0000000000004000    64 FUNC    GLOBAL DEFAULT   12 HMI\n'
        for rule in rules:
            for dump, expected in [(cfi, True), (plain, False)]:
                v = self.harness({rule['path']: b'elf'}, tools=FakeTools({('llvm-readelf',): dump}))
                self.assertEqual(expected, subject.rule_elf_exports(rule, v)[0], rule['id'])

    def test_overlay_array_membership(self):
        dump = ('Package name=x\n'
                '    resource 0x7f030000 array/config_highRefreshRateBlacklist\n'
                '      () (no config)\n'
                '        (string8) "app.grapheneos.camera"\n'
                '        (string8) "com.example.other"\n'
                '    resource 0x7f040000 string/decoy\n'
                '      () "app.grapheneos.absent"\n')
        # Integer arrays and arrays that aapt2 prints on several lines.
        packed = ('Package name=x\n'
                  '    resource 0x7f010000 array/non_removable_euicc_slots\n'
                  '      () (array) size=1\n'
                  '        [1]\n'
                  '    resource 0x7f010001 array/config_autoBrightnessLevels\n'
                  '      () (array) size=6\n'
                  '        [2, 4, 10, 20, \n'
                  '         40, -1]\n'
                  '    resource 0x7f010002 array/config_telephonyEuiccDeviceCapabilities\n'
                  '      () (array) size=3\n'
                  '        ["gsm,9", "utran,10", \n'
                  '         "eutran,16"]\n')
        for text, name, items in (
                (dump, 'array/config_highRefreshRateBlacklist', ['app.grapheneos.camera', 'com.example.other']),
                (packed, 'array/non_removable_euicc_slots', ['1']),
                (packed, 'array/config_autoBrightnessLevels', ['2', '4', '10', '20', '40', '-1']),
                (packed, 'array/config_telephonyEuiccDeviceCapabilities', ['gsm,9', 'utran,10', 'eutran,16'])):
            with self.subTest(array=name):
                self.assertEqual(items, subject.aapt2_array(text, name))
        v = self.harness({'VENDOR/overlay/o.apk': b'apk'},
                         tools=FakeTools({('aapt2', 'resources'): dump}))
        rule = lambda items: subject.rule_overlay(
            {'apk': 'VENDOR/overlay/o.apk',
             'arrays': {'array/config_highRefreshRateBlacklist': items}}, v)[0]
        self.assertTrue(rule(['app.grapheneos.camera']))
        # A value that only appears under a different resource is not a match.
        self.assertFalse(rule(['app.grapheneos.absent']))

    def test_overlay_pins(self):
        dump = ('Package name=x\n'
                '    resource 0x7f010000 xml/network_security_config\n'
                '      () (file) res/xml/network_security_config.xml type=XML\n')
        tree = ("E: network-security-config (line=2)\n"
                "    E: domain-config (line=4)\n"
                "        E: domain (line=5)\n            T: 'a.example'\n"
                "        E: domain (line=6)\n            T: 'b.example'\n"
                "        E: pin-set (line=10)\n"
                "          A: expiration=\"2027-01-06\" (Raw: \"2027-01-06\")\n"
                "            E: pin (line=12)\n"
                "              A: digest=\"SHA-256\" (Raw: \"SHA-256\")\n"
                "                T: 'P1='\n")
        built = b'ro.build.date.utc=1792540800\n'  # 2026-10-21
        files = []
        tools = FakeTools({('aapt2', 'resources'): dump,
                           ('aapt2', 'xmltree'): lambda args: files.append(args[-2]) or tree})
        v = self.harness({'PRODUCT/overlay/o.apk': b'apk', 'SYSTEM/build.prop': built}, tools=tools)
        rule = lambda **want: subject.rule_overlay({'apk': 'PRODUCT/overlay/o.apk', 'network_security_config': dict(
            {'resource': 'xml/network_security_config', 'domains': ['a.example', 'b.example'], 'pins': ['P1='],
             'min_days_valid': 60}, **want)}, v)
        self.assertEqual((True, ''), rule())
        self.assertEqual('res/xml/network_security_config.xml', files[0])
        self.assertFalse(rule(pins=['P1=', 'P2='])[0])
        self.assertFalse(rule(pins=[])[0])
        self.assertIn('no single domain-config', rule(domains=['c.example'])[1])
        self.assertIn('77 days after the build', rule(min_days_valid=90)[1])
        # Exactly the wanted domains: a missing or extra one fails.
        self.assertEqual((False, 'the pinned domain-config lacks c.example'),
                         rule(domains=['a.example', 'b.example', 'c.example']))
        self.assertEqual((False, 'the pinned domain-config also names b.example'), rule(domains=['a.example']))

    def test_updater_pins_are_exact(self):
        rule = next(r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']
                    if r['id'] == 'updater-pins')
        want = rule['network_security_config']
        pin_set = ("        E: pin-set (line=10)\n"
                   "          A: expiration=\"2027-06-01\" (Raw: \"2027-06-01\")\n"
                   + ''.join(f"            E: pin (line=12)\n                T: '{p}'\n" for p in want['pins']))

        def problems(domains, other=None):
            tree = ("E: network-security-config (line=2)\n    E: domain-config (line=4)\n"
                    + ''.join(f"        E: domain (line=5)\n            T: '{d}'\n" for d in domains) + pin_set)
            if other:
                tree += ("    E: domain-config (line=20)\n"
                         + ''.join(f"        E: domain (line=21)\n            T: '{d}'\n" for d in other))
            return subject.pin_problems(subject.xmltree(tree), want, 1792540800)
        production = ['releases.diamaneos.de', 'releases-na.diamaneos.de']
        staging = ['releases.staging.diamaneos.de', 'releases-na.staging.diamaneos.de']
        self.assertEqual([], problems(production))
        # The GrapheneOS host of the Updater's own file may stay in another domain-config.
        self.assertEqual([], problems(production, other=['releases.grapheneos.org']))
        for domains, other, detail in (
                (production + staging, None, 'the pinned domain-config also names ' + ', '.join(sorted(staging))),
                (production + ['updates.example.org'], None, 'also names updates.example.org'),
                (production[:1], None, 'lacks releases-na.diamaneos.de'),
                (production, staging, 'another domain-config names ' + ', '.join(sorted(staging))),
                (production + ['releases.grapheneos.org'], None, 'also names releases.grapheneos.org')):
            with self.subTest(domains=domains, other=other):
                found = problems(domains, other)
                self.assertEqual(1, len(found), found)
                self.assertIn(detail, found[0])

    def test_systemui_overlay_resources_denied(self):
        rule = next(r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']
                    if r['id'] == 'systemui-overlays-indicators')
        overlays = json.loads((ROOT / 'config/overlays.json').read_text())
        self.assertEqual(sorted(overlays['product_rules']['denied_patterns']['com.android.systemui']),
                         sorted(rule['patterns']))
        target = lambda pkg: ('E: manifest\n  E: overlay (line=3)\n'
                              f'    A: http://schemas.android.com/apk/res/android:targetPackage(0x01010021)="{pkg}"\n')
        manifests = {'good.apk': target('com.android.systemui'), 'bad.apk': target('com.android.systemui'),
                     'other.apk': target('com.android.settings'), 'app.apk': 'E: manifest\n  E: application\n'}
        resources = {'good.apk': '    resource 0x7f010000 dimen/status_bar_height\n',
                     'bad.apk': '    resource 0x7f010000 color/tally_lamp_camera\n'
                                '    resource 0x7f010001 dimen/privacy_dot_size\n',
                     'other.apk': '    resource 0x7f010000 string/privacy_title\n', 'app.apk': ''}
        pick = lambda table: lambda args: next(v for k, v in table.items() if str(args[-1]).endswith(k))
        tools = FakeTools({('aapt2', 'xmltree'): pick(manifests), ('aapt2', 'resources'): pick(resources)})
        members = {'PRODUCT/overlay/good.apk': b'apk', 'VENDOR/overlay/x/other.apk': b'apk',
                   'SYSTEM/app/A/app.apk': b'apk'}
        ok, detail = subject.rule_overlay_resources_denied(rule, self.harness(members, tools=tools))
        self.assertTrue(ok, detail)
        self.assertIn('1 overlays for com.android.systemui', detail)
        members['SYSTEM_EXT/overlay/bad.apk'] = b'apk'
        ok, detail = subject.rule_overlay_resources_denied(rule, self.harness(members, tools=tools))
        self.assertFalse(ok)
        self.assertIn('color/tally_lamp_camera', detail)
        self.assertIn('dimen/privacy_dot_size', detail)
        self.assertNotIn('other.apk', detail)
        # The device overlay may set the lens, and nothing else of Tally's.
        lens = ''.join(f'    resource 0x7f01000{i} {r}\n' for i, r in enumerate(
            rule['device_values']['VENDOR/overlay/FP6SystemUIOverlay.apk']))
        manifests['FP6SystemUIOverlay.apk'] = target('com.android.systemui')
        resources['FP6SystemUIOverlay.apk'] = lens
        del members['SYSTEM_EXT/overlay/bad.apk']
        members['VENDOR/overlay/FP6SystemUIOverlay.apk'] = b'apk'
        ok, detail = subject.rule_overlay_resources_denied(rule, self.harness(members, tools=tools))
        self.assertTrue(ok, detail)
        resources['FP6SystemUIOverlay.apk'] = lens + '    resource 0x7f010009 dimen/tally_privacy_dot_size\n'
        ok, detail = subject.rule_overlay_resources_denied(rule, self.harness(members, tools=tools))
        self.assertEqual((ok, detail), (False, 'VENDOR/overlay/FP6SystemUIOverlay.apk: dimen/tally_privacy_dot_size'))
        members['PRODUCT/overlay/FP6SystemUIOverlay.apk'] = members.pop('VENDOR/overlay/FP6SystemUIOverlay.apk')
        resources['FP6SystemUIOverlay.apk'] = lens
        ok, detail = subject.rule_overlay_resources_denied(rule, self.harness(members, tools=tools))
        self.assertFalse(ok)
        self.assertIn('PRODUCT/overlay/FP6SystemUIOverlay.apk: dimen/tally_lens_center_x', detail)

    def display_config(self, rule, nits=lambda n: n, brightness=lambda b: b, manual=None, time_max=86400,
                       battery_saver='true', plain_top=1.0, doze=True, dimmer='true', overlay_dimmer='true',
                       overlay_min=None):
        """A display configuration and overlay dump that follow the rule's
        measured points, with one thing changed per argument."""
        levels = rule['levels']
        backlight = lambda level: math.ceil((level - 1) / (rule['panel_levels'] - 1) * 1e7) / 1e7
        table = [(backlight(level), value) for level, value in rule['reference']
                 if levels['floor'] <= level <= levels['top']]
        low, high = table[0][1], table[-1][1]
        points = ''.join(f'<brightnessPoint><nits>{nits(n)}</nits><backlight>{bl}</backlight>'
                         f'<brightness>{brightness((n - low) / (high - low))}</brightness></brightnessPoint>'
                         for bl, n in table)
        plain = ''.join(f'<point><value>{bl}</value><nits>{nits(n)}</nits></point>'
                        for bl, n in [(0.0, rule['reference'][0][1])] + table if bl <= plain_top)
        xml = f"""<displayConfiguration>
  <screenBrightnessMap interpolation="linear">{plain}</screenBrightnessMap>
  <highBrightnessMode enabled="true">
    <transitionPoint>{backlight(manual or levels['manual'])}</transitionPoint>
    <minimumLux>{rule['minimum_lux']}</minimumLux>
    <timing><timeWindowSecs>1800</timeWindowSecs><timeMaxSecs>{time_max}</timeMaxSecs>
      <timeMinSecs>60</timeMinSecs></timing>
    <allowInLowPowerMode>{battery_saver}</allowInLowPowerMode>
  </highBrightnessMode>
  <evenDimmer enabled="{dimmer}">
    <transitionPoint>0</transitionPoint>
    <brightnessMapping>{points}</brightnessMapping>
    <luxToMinimumNitsMap><point><value>0</value><nits>{low}</nits></point>
      <point><value>1</value><nits>{low}</nits></point></luxToMinimumNitsMap>
  </evenDimmer>
  {f"<defaultDozeBrightness>{backlight(levels['doze'])}</defaultDozeBrightness>" if doze else ''}
</displayConfiguration>"""
        dump = ('Package name=x\n    resource 0x7f020000 bool/config_evenDimmerEnabled\n'
                f'      () {overlay_dimmer}\n'
                '    resource 0x7f030000 dimen/config_screenBrightnessSettingMaximumFloat\n'
                f'      () {table[-1][0]:g}\n'
                '    resource 0x7f030001 dimen/config_screenBrightnessSettingMinimumFloat\n'
                f'      () {overlay_min or table[0][0]:g}\n')
        return xml, dump

    def test_display_brightness_table_rule(self):
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        rule = rules['display-brightness-map']
        levels = [level for level, _ in rule['reference']]
        self.assertEqual(levels, sorted(set(levels)))
        self.assertTrue(set(rule['levels'].values()) <= set(levels))

        def check(symlink=False, **changes):
            xml, dump = self.display_config(rule, **changes)
            members = {rule['overlay']: b'apk'}
            v = self.harness(members if symlink else dict(members, **{rule['path']: xml}),
                             symlinks={rule['path']: 'stock.xml'} if symlink else None,
                             tools=FakeTools({('aapt2', 'resources'): dump}))
            return subject.rule_display_config(rule, v)

        self.assertEqual((True, ''), check())
        for detail, changes in (
                ('is a symlink', {'symlink': True}),
                ('no enabled evenDimmer', {'dimmer': 'false'}),
                # 2047 and 2048 are neighbours: the same nits twice would stop the system at boot.
                ('nits does not rise strictly', {'nits': lambda n: 757.2 if n == 750.7 else n}),
                ('brightness is not linear in nits', {'brightness': lambda b: b * b}),
                ('nits off the measured panel curve', {'nits': lambda n: round(n * 1.05, 4)}),
                ('the manual range ends at level 3000', {'manual': 3000}),
                ('sunlight brightness has a time limit', {'time_max': 300}),
                ('battery saver blocks sunlight brightness', {'battery_saver': 'false'}),
                ('screenBrightnessMap does not cover', {'plain_top': 0.8}),
                ('doze brightness is not level 146', {'doze': False}),
                ('the overlay does not enable evenDimmer', {'overlay_dimmer': 'false'}),
                ('overlay minimum backlight is 0.0354331', {'overlay_min': 0.035433073})):
            ok, found = check(**changes)
            self.assertFalse(ok, detail)
            self.assertIn(detail, found)
        self.assertIn('VENDOR/etc/displayconfig/display_id_4630947039571902850.xml',
                      rules['display-stock-config-absent']['paths'])

    def test_apk_manifest_patterns(self):
        def tree(app, service):
            return ('N: android=http://schemas.android.com/apk/res/android (line=2)\n'
                    '  E: manifest (line=2)\n'
                    '      E: application (line=22)\n'
                    '        A: http://schemas.android.com/apk/res/android:label(0x01010001)=@0x7f0b0000\n'
                    f'        A: http://schemas.android.com/apk/res/android:enabled(0x0101000e)={app}\n'
                    '          E: service (line=30)\n'
                    f'            A: http://schemas.android.com/apk/res/android:enabled(0x0101000e)={service}\n')
        disabled = (r'^\s*E: application \(line=\d+\)\n(?:\s*A: .*\n)*?'
                    r'\s*A: http://schemas\.android\.com/apk/res/android:enabled\(0x0101000e\)=false$')
        rule = {'path': 'SYSTEM_EXT/priv-app/A/A.apk', 'permissions': ['android.permission.X'],
                'manifest_regex': [disabled]}
        for manifest, expected in ((tree('false', 'true'), True),
                                   # A disabled component does not count for the application.
                                   (tree('true', 'false'), False)):
            tools = FakeTools({('aapt2', 'permissions'): "uses-permission: name='android.permission.X'\n",
                               ('aapt2', 'xmltree'): manifest})
            v = self.harness({'SYSTEM_EXT/priv-app/A/A.apk': b'apk'}, tools=tools)
            ok, detail = subject.rule_apk(rule, v)
            self.assertEqual(expected, ok, detail)

    def test_auditor_is_ours_and_nothing_names_grapheneos_auditor(self):
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        # Before 9302, Auditor pairs only against the signed release list, which gets no new releases.
        for package, version, expected in (('de.diamaneos.auditor', 9302, (True, True, True)),
                                           ('de.diamaneos.auditor', 10000, (True, True, True)),
                                           ('de.diamaneos.auditor', 9301, (False, True, True)),
                                           ('app.attestation.auditor', 9302, (False, False, False))):
            # The rule lists no permissions, so only the manifest and the signer are read.
            tools = FakeTools({('aapt2', 'xmltree'): '  E: manifest (line=2)\n    A: http://schemas.android.com/apk/res/android:'
                               f'versionCode(0x0101021b)={version}\n    A: package="{package}" (Raw: "{package}")\n',
                               ('apksigner',): lambda args: 'certificate SHA-256 digest: '
                               + ('a' if str(args[-1]).endswith('Auditor.apk') else 'b') * 64})
            config = (f'<config>\n    <allow-in-data-usage-save package="{package}" />\n'
                      f'    <allow-in-power-save package="{package}" />\n</config>\n').encode()
            v = self.harness({'PRODUCT/app/Auditor/Auditor.apk': b'apk', 'SYSTEM/framework/framework-res.apk': b'apk',
                              f'PRODUCT/etc/sysconfig/{package}.xml': config}, tools=tools)
            for (rule_id, check), passes in zip((('auditor', subject.rule_apk), ('auditor-allowlists', subject.rule_text),
                                                 ('no-grapheneos-auditor', subject.rule_text)), expected):
                self.assertEqual(passes, check(rules[rule_id], v)[0], (rule_id, package, version))

    def test_unused_debug_modules_are_neither_shipped_nor_listed(self):
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        clean = {'VENDOR_DLKM/lib/modules/modules.load': b'icc-debug.ko\nminidump.ko\n',
                 'VENDOR_BOOT/RAMDISK/lib/modules/modules.load.recovery': b'qcom_wdt_core.ko\n'}
        for extra, expected in (({}, True), ({'VENDOR_BOOT/RAMDISK/lib/modules/memory_dump_v2.ko': b'ko'}, False),
                                ({'SYSTEM_DLKM/lib/modules/modules.dep': b'icc-test.ko:\n'}, False)):
            v = self.harness(dict(clean, **extra))
            ok = (subject.rule_files_absent(rules['no-unused-debug-modules'], v)[0]
                  and subject.rule_text(rules['no-unused-debug-modules-listed'], v)[0])
            self.assertEqual(expected, ok, extra)

    def test_codec2_graphicbuffer_abi_guard(self):
        rule = {'path': 'VENDOR/lib64/libcodec2_vndk.so', 'alloc_bytes': 256, 'min_sized_allocations': 2,
                'needed_present': ['uiv34.so'], 'needed_absent': ['libui.so'],
                'symbols_present': ['_ZN7android13GraphicBufV34C1Ev'],
                'symbols_absent': ['_ZN7android13GraphicBufferC1Ev'],
                'ctor_symbols': ['_ZN7android13GraphicBufV34C1Ev']}
        dyn = ('Dynamic section at offset 0x1 contains entries:\n'
               '  0x0000000000000001 (NEEDED)  Shared library: [uiv34.so]\n'
               '  0x0000000000000001 (NEEDED)  Shared library: [libutils.so]\n'
               'Symbol table (.dynsym):\n'
               '   10: 0000000000000000 0 FUNC GLOBAL DEFAULT UND _ZN7android13GraphicBufV34C1Ev\n'
               '   11: 0000000000001000 8 FUNC GLOBAL DEFAULT 15 _ZN7android2spINS_13GraphicBufferEEaSERKS2_\n')
        good = ('0000000000008000 <fn>:\n'
                '   8000:\tmov\tw0, #0x100\n'
                '   8004:\tbl\t0xc4070 <_Znwm@plt>\n'
                '   8008:\tbl\t0xc56d8 <_ZN7android13GraphicBufV34C1Ev@plt>\n'
                '   800c:\tmov\tw0, #0x100\n'
                '   8010:\tstr\txzr, [sp]\n'
                '   8014:\tbl\t0xc4070 <_Znwm@plt>\n'
                '   8018:\tbl\t0xc56d8 <_ZN7android13GraphicBufV34C1Ev@plt>\n')
        tools = FakeTools({('llvm-readelf',): dyn, ('llvm-objdump',): good})
        v = self.harness({'VENDOR/lib64/libcodec2_vndk.so': b'elf'}, tools=tools)
        self.assertTrue(subject.rule_codec2_abi_guard(rule, v)[0])
        # Not rewritten: still libui, still the Android 17 GraphicBuffer symbols.
        stock_dyn = dyn.replace('uiv34.so', 'libui.so').replace('GraphicBufV34', 'GraphicBuffer')
        stock = good.replace('GraphicBufV34', 'GraphicBuffer')
        v = self.harness({'VENDOR/lib64/libcodec2_vndk.so': b'elf'},
                         tools=FakeTools({('llvm-readelf',): stock_dyn, ('llvm-objdump',): stock}))
        ok, detail = subject.rule_codec2_abi_guard(rule, v)
        self.assertFalse(ok)
        self.assertIn('still depends on libui.so', detail)
        # A construction whose allocation is not 256 bytes is caught.
        wrong = good.replace('mov\tw0, #0x100', 'mov\tw0, #0xd30', 1)
        v = self.harness({'VENDOR/lib64/libcodec2_vndk.so': b'elf'},
                         tools=FakeTools({('llvm-readelf',): dyn, ('llvm-objdump',): wrong}))
        self.assertFalse(subject.rule_codec2_abi_guard(rule, v)[0])

    def test_missing_tool_is_a_failed_check_not_a_crash(self):
        v = subject.Verification.__new__(subject.Verification)
        v.results = []
        v.add('x', 'why', lambda: (_ for _ in ()).throw(subject.ToolMissing('aapt2')))
        self.assertEqual('FAIL', v.results[0]['status'])
        self.assertIn('tool missing: aapt2', v.results[0]['detail'])

    WIDEVINE_APEX = 'vendor/apex/com.google.android.widevine.nonupdatable.apex'

    @staticmethod
    def debugfs_stat(mode, uid, gid, label, size):
        """debugfs stat output for a regular file (or a symlink, by its mode)."""
        kind = 'regular' if stat.S_ISREG(mode) else 'symlink'
        return (f'debugfs 1.47.0 (5-Feb-2023)\nInode: 14   Type: {kind}    Mode:  {stat.S_IMODE(mode):04o}   '
                f'Flags: 0x80000\nGeneration: 0    Version: 0x00000000:00000000\n'
                f'User: {uid:5d}   Group: {gid:5d}   Project:     0   Size: {size}\nFile ACL: 0\n'
                f'Extended attributes:\n  security.selinux ({len(label) + 1}) = "{label}\\000"\nEXTENTS:\n(0):13\n')

    def test_widevine_apex_file_rule(self):
        from diamaneos_tools import vendor_product
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        committed = rules['widevine-apex']
        # The rule states the stock identity the renderer's table reviews.
        apex = vendor_product.STOCK_APEXES[self.WIDEVINE_APEX]
        metadata = apex['metadata']
        self.assertEqual((self.WIDEVINE_APEX, 'vendor', apex['sha256'], metadata['selinux'], metadata['uid'],
                          metadata['gid'], metadata['mode']),
                         (committed['path'], committed['image'], committed['sha256'], committed['label'],
                          committed['uid'], committed['gid'], int(committed['mode'], 8)))
        self.assertEqual('0644', committed['mode'])
        data = b'stock apex'
        rule = dict(committed, sha256=hashlib.sha256(data).hexdigest())
        member, config = 'VENDOR/' + self.WIDEVINE_APEX.removeprefix('vendor/'), 'META/vendor_filesystem_config.txt'
        line = self.WIDEVINE_APEX.encode() + b' 0 0 644 capabilities=0x0\n'
        good = {member: data, config: b'vendor/apex 0 2000 755 capabilities=0x0\n' + line}
        (self.root / 'vendor.img').write_bytes(b'not sparse')

        def check(members=good, rule=rule, content=data, mode=0o100644, uid=0, gid=0,
                  label='u:object_r:vendor_apex_file:s0'):
            def debugfs(args):
                command = str(args[1]).split()
                self.assertEqual('/apex/com.google.android.widevine.nonupdatable.apex', command[1])
                if command[0] == 'dump':
                    Path(command[2]).write_bytes(content)
                return self.debugfs_stat(mode, uid, gid, label, len(content))
            v = self.harness(members, tools=FakeTools({('debugfs_static',): debugfs}))
            return subject.rule_file_metadata(rule, v)
        self.assertEqual((True, ''), check())
        for detail, change in [
                ('bytes differ in target-files', {'members': dict(good, **{member: b'another apex'})}),
                ('bytes differ in target-files', {'rule': committed}),
                ('owner or mode differ in the filesystem config',
                 {'members': dict(good, **{config: line.replace(b' 0 0 644 ', b' 0 2000 644 ')})}),
                ('owner or mode differ in the filesystem config',
                 {'members': dict(good, **{config: line.replace(b' 644 ', b' 755 ')})}),
                ('bytes differ in vendor.img', {'content': b'another apex'}),
                ('owner or mode differ in vendor.img', {'mode': 0o100755}),
                ('owner or mode differ in vendor.img', {'gid': 2000}),
                ('owner or mode differ in vendor.img', {'uid': 1000}),
                ('label differs in vendor.img', {'label': 'u:object_r:vendor_file:s0'})]:
            with self.subTest(detail=detail, change=sorted(change)):
                ok, found = check(**change)
                self.assertFalse(ok)
                self.assertIn(detail, found)
        with self.assertRaises(FileNotFoundError):
            check(members={config: line})

    def test_no_diagnostic_sanitizer_reads_an_erofs_apex(self):
        # User builds ship the virtualization APEX, whose payload is erofs: its binaries are checked too.
        data = io.BytesIO()
        with zipfile.ZipFile(data, 'w') as archive:
            archive.writestr('apex_payload.img', bytes(1024) + bytes.fromhex('e2e1f5e0') + bytes(3068))

        def extract(files):
            def run(args):
                out = Path(str(args[0]).split('=', 1)[1])
                for name, content in files.items():
                    (out / name).parent.mkdir(parents=True, exist_ok=True)
                    (out / name).write_bytes(content)
                return ''
            return run
        members = {'SYSTEM/apex/com.android.virt.apex': data.getvalue()}
        rule = {'runtimes': []}
        clean = self.harness(members, tools=FakeTools({('fsck.erofs',): extract({'bin/crosvm': b'\x7fELF clean',
                                                                                  'etc/x.txt': b'text'})}))
        self.assertEqual((True, '1 native binaries'), subject.rule_no_diagnostic_sanitizer(rule, clean))
        dirty = self.harness(members, tools=FakeTools({('fsck.erofs',): extract({'bin/virtmgr': b'\x7fELF __ubsan_handle_add_overflow'})}))
        ok, found = subject.rule_no_diagnostic_sanitizer(rule, dirty)
        self.assertFalse(ok)
        self.assertIn('com.android.virt.apex!bin/virtmgr', found)

    def test_no_diagnostic_sanitizer_rule(self):
        committed = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}['no-diagnostic-sanitizer']
        self.assertEqual(['user'], committed['variants'])
        self.assertEqual(4, len(committed['runtimes']))
        self.assertTrue(all('clang_rt' in path and why.strip() for path, why in committed['runtimes'].items()))
        runtime = 'SYSTEM/lib64/libclang_rt.ubsan_standalone-aarch64-android.so'
        rule = {'runtimes': {runtime: 'the runtime'}}
        elf = lambda text: b'\x7fELF\0' + text + b'\0'

        def zipped(name, data):
            buffer = io.BytesIO()
            with zipfile.ZipFile(buffer, 'w') as archive:
                archive.writestr(name, data)
            return buffer.getvalue()

        def debugfs(args):
            command = str(args[1]).split(' ')
            if command[0] == 'ls':
                return '/14/100644/0/0/libx.so/1/\n'
            if command[0] == 'dump':
                Path(command[2]).write_bytes(handler)
            return ''

        clean = {runtime: elf(b'__ubsan_handle_add_overflow'), 'SYSTEM/bin/linker64': elf(b'cfi  control flow integrity messages'),
                 'VENDOR/lib64/libblob.so': elf(b'__ubsan_handle_add_overflow_minimal\0__ubsan_handle_cfi_check_fail_minimal_abort'),
                 'VENDOR/etc/notes.txt': b'__ubsan_handle_add_overflow', 'IMAGES/boot.img': elf(b'__ubsan_handle_add_overflow')}
        self.assertEqual((True, '3 native binaries'), subject.rule_no_diagnostic_sanitizer(rule, self.harness(clean)))
        self.assertFalse(subject.rule_no_diagnostic_sanitizer(rule, self.harness({'VENDOR/etc/notes.txt': b'x'}))[0])
        handler = elf(b'__ubsan_handle_cfi_check_fail')
        for detail, members in (('VENDOR/lib64/liba.so: __ubsan_handle_cfi_check_fail', {'VENDOR/lib64/liba.so': handler}),
                                ('VENDOR_DLKM/lib/modules/a.ko: __ubsan_handle_cfi_check_fail', {'VENDOR_DLKM/lib/modules/a.ko': handler}),
                                ('VENDOR/lib64/liba.so: control flow integrity check', {'VENDOR/lib64/liba.so': elf(b'control flow integrity check for type %0')}),
                                # Only the named path is excepted, not the name elsewhere.
                                ('VENDOR/' + runtime, {'VENDOR/' + runtime: handler}),
                                ('PRODUCT/app/A/A.apk!lib/arm64-v8a/liba.so', {'PRODUCT/app/A/A.apk': zipped('lib/arm64-v8a/liba.so', handler)})):
            with self.subTest(detail=detail):
                ok, found = subject.rule_no_diagnostic_sanitizer(rule, self.harness(members))
                self.assertFalse(ok)
                self.assertIn(detail, found)
        image = bytearray(4096)
        image[1080:1082] = bytes.fromhex('53ef')
        ok, found = subject.rule_no_diagnostic_sanitizer(rule, self.harness(
            {'SYSTEM/apex/a.apex': zipped('apex_payload.img', bytes(image))}, tools=FakeTools({('debugfs_static',): debugfs})))
        self.assertFalse(ok)
        self.assertIn('SYSTEM/apex/a.apex!libx.so: __ubsan_handle_cfi_check_fail', found)
        self.assertRaisesRegex(ValueError, 'has no apex_payload.img', subject.rule_no_diagnostic_sanitizer, rule,
                               self.harness({'SYSTEM/apex/a.capex': zipped('original_apex', b'')}))

    def test_widevine_apex_payload_rule(self):
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        committed = rules['widevine-apex-payload']
        self.assertEqual('VENDOR/' + self.WIDEVINE_APEX.removeprefix('vendor/'), committed['file'])
        self.assertEqual(['apex_manifest.pb', 'bin/hw/android.hardware.drm-service.widevine',
                          'etc/com.google.android.widevine.rc', 'etc/vintf/com.google.android.widevine.xml',
                          'lib64/libcrypto.so'], sorted(committed['payload']))
        self.assertEqual('u:object_r:hal_drm_widevine_exec:s0',
                         committed['payload']['bin/hw/android.hardware.drm-service.widevine']['label'])
        # A fixture payload with the stock layout. The rule then names its hashes.
        stock = {name: (0o100000 | int(want['mode'], 8), want['uid'], want['gid'], want['label'], name.encode())
                 for name, want in committed['payload'].items()}
        rule = copy.deepcopy(committed)
        for name, want in rule['payload'].items():
            want['sha256'] = hashlib.sha256(name.encode()).hexdigest()

        def apex(payload=True, magic=bytes.fromhex('53ef')):
            image = bytearray(4096)
            image[1080:1082] = magic
            buffer = io.BytesIO()
            with zipfile.ZipFile(buffer, 'w') as archive:
                archive.writestr('apex_manifest.pb', b'manifest')
                if payload:
                    archive.writestr('apex_payload.img', bytes(image))
            return buffer.getvalue()

        def check(tree=stock, rule=rule, container=None):
            def debugfs(args):
                command = str(args[1]).split(' ', 2)
                self.assertEqual('apex_payload.img', Path(args[2]).name)
                if command[0] == 'ls':
                    prefix = command[2].strip('/') + '/' if command[2] != '/' else ''
                    lines = ['debugfs 1.47.0 (5-Feb-2023)', '/2/040755/0/2000/.//', '/2/040755/0/2000/..//']
                    for child in sorted({path[len(prefix):].split('/')[0] for path in tree if path.startswith(prefix)}):
                        entry = tree.get(prefix + child)
                        lines.append(f'/12/040755/0/2000/{child}//' if entry is None else
                                     f'/14/{entry[0]:06o}/{entry[1]}/{entry[2]}/{child}/{len(entry[4])}/')
                    return '\n'.join(lines + ['/0/000000/0/0//0/', '', ''])
                entry = tree.get(command[1].lstrip('/'))
                if entry is None:
                    return command[1] + ': File not found by ext2_lookup \n'
                if command[0] == 'dump':
                    Path(command[2]).write_bytes(entry[4])
                return self.debugfs_stat(*entry[:4], len(entry[4]))
            v = self.harness({committed['file']: apex() if container is None else container},
                             tools=FakeTools({('debugfs_static',): debugfs}))
            return subject.rule_apex_payload(rule, v)

        def changed(name, **fields):
            entry = dict(zip(('mode', 'uid', 'gid', 'label', 'content'), stock[name]), **fields)
            return dict(stock, **{name: tuple(entry[k] for k in ('mode', 'uid', 'gid', 'label', 'content'))})
        service, rc = 'bin/hw/android.hardware.drm-service.widevine', 'etc/com.google.android.widevine.rc'
        fragment = 'etc/vintf/com.google.android.widevine.xml'
        self.assertEqual((True, '5 files'), check())
        for detail, change in [
                ('bytes differ in ' + service, {'tree': changed(service, content=b'another service')}),
                ('bytes differ in ' + rc, {'tree': changed(rc, content=b'service x /apex/x\n    group drmrpc\n')}),
                ('owner or mode differ in ' + rc, {'tree': changed(rc, uid=0)}),
                ('owner or mode differ in ' + service, {'tree': changed(service, mode=0o104755)}),
                ('label differs in ' + service, {'tree': changed(service, label='u:object_r:vendor_file:s0')}),
                (service + ' is not a regular file', {'tree': changed(service, mode=0o120777)}),
                ('missing ' + fragment, {'tree': {k: v for k, v in stock.items() if k != fragment}}),
                ('unlisted lib64/liboemcrypto.so',
                 {'tree': dict(stock, **{'lib64/liboemcrypto.so': stock['lib64/libcrypto.so']})}),
                ('unlisted etc/init/extra.rc', {'tree': dict(stock, **{'etc/init/extra.rc': stock[rc]})}),
                ('bytes differ in lib64/libcrypto.so', {'rule': committed}),
                ('has no apex_payload.img', {'container': apex(payload=False)}),
                ('is not an ext4 image', {'container': apex(magic=bytes.fromhex('e2e1'))})]:
            with self.subTest(detail=detail):
                ok, found = check(**change)
                self.assertFalse(ok)
                self.assertIn(detail, found)
        # A listing it cannot read is an error (a failed check), never a shorter list.
        for name in ('lib64/two words.so', 'lib64/a\nb'):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, 'ext4'):
                check(tree=dict(stock, **{name: stock['lib64/libcrypto.so']}))
        with self.assertRaises(zipfile.BadZipFile):
            check(container=b'not an apex')
        self.assertIs(subject.rule_apex_payload, subject.RULES['apex_payload'])

    def test_vm_filters_kill_on_user_builds(self):
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        rule = rules['vm-filters-kill-on-user-builds']
        virt = 'SYSTEM/apex/com.android.virt.apex'
        self.assertEqual([virt + '!bin/crosvm', virt + '!bin/virtmgr', virt + '!bin/early_virtmgr', 'SYSTEM_EXT/bin/fsvmd',
                          'SYSTEM_EXT/bin/fsvmd_obb', 'SYSTEM_EXT/bin/fsvmd_launcher', 'SYSTEM_EXT/bin/fsvmd_obb_launcher'],
                         rule['files'])
        # User builds only, official or not: debuggable builds log on purpose.
        self.assertTrue(subject.rule_applies(rule, 'user', True))
        self.assertTrue(subject.rule_applies(rule, 'user', False))
        self.assertFalse(subject.rule_applies(rule, 'userdebug', False))
        kill, log = b'DiamaneOS seccomp filter: user builds kill', b'DiamaneOS seccomp filter: user builds log'
        elf = lambda *texts: b'\x7fELF\0' + b'\0'.join(texts) + b'\0'

        def apex(magic_at, magic):
            image = bytearray(4096)
            image[magic_at:magic_at + len(magic)] = magic
            buffer = io.BytesIO()
            with zipfile.ZipFile(buffer, 'w') as archive:
                archive.writestr('apex_payload.img', bytes(image))
            return buffer.getvalue()
        erofs = apex(1024, bytes.fromhex('e2e1f5e0'))

        def fsck(crosvm=elf(kill), virtmgr=elf(kill), early_virtmgr=elf(kill)):
            def run(args):
                # fsck.erofs --extract=DIR IMAGE writes the payload's tree into DIR.
                self.assertEqual('apex_payload.img', Path(args[1]).name)
                out = Path(str(args[0]).removeprefix('--extract='))
                (out / 'bin').mkdir(parents=True)
                for name, data in (('crosvm', crosvm), ('virtmgr', virtmgr), ('early_virtmgr', early_virtmgr)):
                    if data is not None:
                        (out / 'bin' / name).write_bytes(data)
                return ''
            return FakeTools({('fsck.erofs',): run})

        def check(crosvm=elf(kill), virtmgr=elf(kill), early_virtmgr=elf(kill), fsvmd=elf(kill), fsvmd_obb=elf(kill),
                  fsvmd_launcher=elf(kill), fsvmd_obb_launcher=elf(kill), container=erofs):
            v = self.harness({virt: container, 'SYSTEM_EXT/bin/fsvmd': fsvmd, 'SYSTEM_EXT/bin/fsvmd_obb': fsvmd_obb,
                              'SYSTEM_EXT/bin/fsvmd_launcher': fsvmd_launcher,
                              'SYSTEM_EXT/bin/fsvmd_obb_launcher': fsvmd_obb_launcher},
                             tools=fsck(crosvm, virtmgr, early_virtmgr))
            return subject.rule_binary_count(rule, v)

        self.assertEqual((True, ''), check())
        for detail, change in [
                (virt + "!bin/crosvm: 'DiamaneOS seccomp filter: user builds kill' found 0 times",
                 {'crosvm': elf(log)}),
                (virt + "!bin/crosvm: 'DiamaneOS seccomp filter: user builds log' found 1 times (want 0)",
                 {'crosvm': elf(log)}),
                (virt + "!bin/virtmgr: 'DiamaneOS seccomp filter: user builds log' found 1 times (want 0)",
                 {'virtmgr': elf(kill, log)}),
                ("SYSTEM_EXT/bin/fsvmd: 'DiamaneOS seccomp filter: user builds kill' found 0 times",
                 {'fsvmd': elf(b'seccomp filter on')}),
                ("SYSTEM_EXT/bin/fsvmd_obb: 'DiamaneOS seccomp filter: user builds log' found 1 times",
                 {'fsvmd_obb': elf(log)}),
                # The early VM manager and the fsvmd services: a build of either without its filter has no action text.
                (virt + "!bin/early_virtmgr: 'DiamaneOS seccomp filter: user builds kill' found 0 times",
                 {'early_virtmgr': elf(b'early_virtmgr')}),
                ("SYSTEM_EXT/bin/fsvmd_launcher: 'DiamaneOS seccomp filter: user builds kill' found 0 times",
                 {'fsvmd_launcher': elf(b'fsvmd service ready')}),
                ("SYSTEM_EXT/bin/fsvmd_obb_launcher: 'DiamaneOS seccomp filter: user builds log' found 1 times",
                 {'fsvmd_obb_launcher': elf(log)})]:
            with self.subTest(detail=detail):
                ok, found = check(**change)
                self.assertFalse(ok)
                self.assertIn(detail, found)
        # A program missing from the payload, a payload of another kind or an APEX without one is an error (a failed
        # check), never a pass.
        with self.assertRaisesRegex(ValueError, 'no bin/virtmgr in the erofs payload'):
            check(virtmgr=None)
        with self.assertRaisesRegex(ValueError, 'not an ext4 image or an erofs image'):
            check(container=apex(1024, b'\0\0\0\0'))
        with self.assertRaisesRegex(ValueError, 'has no apex_payload.img'):
            buffer = io.BytesIO()
            with zipfile.ZipFile(buffer, 'w') as archive:
                archive.writestr('apex_manifest.pb', b'manifest')
            check(container=buffer.getvalue())
        with self.assertRaises(FileNotFoundError):
            subject.rule_binary_count(rule, self.harness({virt: erofs}, tools=fsck()))
        # An ext4 payload is read through debugfs.
        ext4 = apex(1080, bytes.fromhex('53ef'))

        def debugfs(args):
            command = str(args[1]).split(' ')
            self.assertEqual('/bin/crosvm', command[1])
            if command[0] == 'dump':
                Path(command[2]).write_bytes(elf(kill))
            return self.debugfs_stat(0o100755, 0, 2000, 'u:object_r:crosvm_exec:s0', 10)
        v = self.harness({virt: ext4}, tools=FakeTools({('debugfs_static',): debugfs}))
        self.assertEqual(elf(kill), subject.installed_bytes(v, virt + '!bin/crosvm'))

    WIDEVINE_LIBRARIES = {'widevine-stock-library': 'vendor/lib64/liboemcry_fp.so',
                          'widevine-libcpion': 'vendor/lib64/libcpion.so',
                          'widevine-libtrustedapploader': 'vendor/lib64/libtrustedapploader.so'}

    def test_widevine_library_file_rules(self):
        from diamaneos_tools import vendor_product
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        recipe = {r['path']: r for r in json.loads(
            (ROOT / 'config/fp6-minimal/vendor-files.json').read_text())['files']}
        (self.root / 'vendor.img').write_bytes(b'not sparse')
        config = 'META/vendor_filesystem_config.txt'
        for rule_id, path in self.WIDEVINE_LIBRARIES.items():
            committed, row = rules[rule_id], recipe[path]
            # Each rule states the identity the recipe selects: the stock bytes, or those with the changed name.
            installed = vendor_product.SONAME_REWRITES.get(path, row)['sha256']
            self.assertEqual(('file_metadata', path, 'vendor', installed, row['metadata']['selinux'],
                              row['metadata']['uid'], row['metadata']['gid'], row['metadata']['mode']),
                             (committed['type'], committed['path'], committed['image'], committed['sha256'],
                              committed['label'], committed['uid'], committed['gid'], int(committed['mode'], 8)))
            self.assertEqual(('0644', 0, 0, 'u:object_r:vendor_file:s0'),
                             (committed['mode'], committed['uid'], committed['gid'], committed['label']))
            data = b'stock ' + path.encode()
            rule = dict(committed, sha256=hashlib.sha256(data).hexdigest())
            member = 'VENDOR/' + path.removeprefix('vendor/')
            line = path.encode() + b' 0 0 644 capabilities=0x0\n'
            good = {member: data, config: b'vendor/lib64 0 2000 755 capabilities=0x0\n' + line}

            def check(members=good, rule=rule, content=data, mode=0o100644, uid=0, gid=0,
                      label='u:object_r:vendor_file:s0'):
                def debugfs(args):
                    command = str(args[1]).split()
                    self.assertEqual('/' + path.removeprefix('vendor/'), command[1])
                    if command[0] == 'dump':
                        Path(command[2]).write_bytes(content)
                    return self.debugfs_stat(mode, uid, gid, label, len(content))
                v = self.harness(members, tools=FakeTools({('debugfs_static',): debugfs}))
                return subject.rule_file_metadata(rule, v)
            with self.subTest(rule=rule_id):
                self.assertEqual((True, ''), check())
            for detail, change in [
                    ('bytes differ in target-files', {'members': dict(good, **{member: b'another build'})}),
                    ('bytes differ in target-files', {'rule': committed}),
                    ('owner or mode differ in the filesystem config',
                     {'members': dict(good, **{config: line.replace(b' 644 ', b' 755 ')})}),
                    ('bytes differ in vendor.img', {'content': b'another build'}),
                    ('owner or mode differ in vendor.img', {'mode': 0o100755}),
                    ('owner or mode differ in vendor.img', {'gid': 2000}),
                    ('label differs in vendor.img', {'label': 'u:object_r:same_process_hal_file:s0'})]:
                with self.subTest(rule=rule_id, detail=detail, change=sorted(change)):
                    ok, found = check(**change)
                    self.assertFalse(ok)
                    self.assertIn(detail, found)
            # A missing library is an error, so a failed check, never a pass.
            with self.subTest(rule=rule_id, missing=True), self.assertRaises(FileNotFoundError):
                check(members={config: line})

    def test_widevine_no_provisioning_tools_rule(self):
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        for gone in ('widevine-software-only', 'widevine-linker-config-no-oemcrypto', 'widevine-no-hardware-properties'):
            self.assertNotIn(gone, rules)
        absent = rules['widevine-no-provisioning-tools']
        self.assertEqual({'VENDOR/bin/StoreKeybox', 'VENDOR/bin/KmInstallKeybox', 'VENDOR/bin/hdcp1prov',
                          'VENDOR/bin/hdcp2p2prov', 'VENDOR/bin/wfdhdcphalservice'}, set(absent['paths']))
        image = {'VENDOR/' + path.removeprefix('vendor/'): b'stock'
                 for path in (self.WIDEVINE_APEX, *self.WIDEVINE_LIBRARIES.values())}
        self.assertTrue(subject.rule_files_absent(absent, self.harness(image))[0])
        for path in absent['paths']:
            with self.subTest(path=path):
                self.assertEqual((False, 'present: ' + path),
                                 subject.rule_files_absent(absent, self.harness({**image, path: b'stock'})))
                self.assertFalse(subject.rule_files_absent(
                    absent, self.harness(image, symlinks={path: '/odm/' + path.split('/', 1)[1]}))[0])

    def test_widevine_front_library_rule(self):
        rule = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}[
            'widevine-front-library']
        name = 'VENDOR/lib64/liboemcrypto.so'
        self.assertEqual(name, rule['file'])
        elf = lambda *names: b'\x7fELF\0' + b'\0'.join(names) + b'\0'
        own = (b'_oecc01', b'_oecc02', b'_oecc09', b'_oecc61', b'_oecc62')
        good = elf(b'liboemcry_fp.so', b'liblog.so', b'_oecc06', *own)
        check = lambda data: subject.rule_binary_count(rule, self.harness({name: data}))[0]
        self.assertTrue(check(good))
        for case, data in [
                ('the stock library under its stock name', elf(b'QCOM-OEMCrypto', b'_oecc03', b'liboemcry_fp.so', *own)),
                ('without the stock library behind it', elf(b'liblog.so', *own)),
                ('it answers for another function', elf(b'liboemcry_fp.so', b'_oecc03', *own)),
                *(('without ' + n.decode(), elf(b'liboemcry_fp.so', *(o for o in own if o != n))) for n in own)]:
            with self.subTest(case=case):
                self.assertFalse(check(data))
        with self.assertRaises(FileNotFoundError):
            subject.rule_binary_count(rule, self.harness({'VENDOR/build.prop': b''}))

    def test_widevine_linker_configuration_rule(self):
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        linker, config = rules['widevine-linker-config'], 'VENDOR/etc/linker.config.pb'
        self.assertEqual(('binary_count', config), (linker['type'], linker['file']))
        # A provided-library entry: field 3, length-delimited, then the 15-byte name.
        entry = b'\x1a\x0fliboemcrypto.so'
        self.assertEqual(entry, bytes.fromhex(linker['patterns'][0]['hex']))
        check = lambda data: subject.rule_binary_count(linker, self.harness({config: data}))[0]
        self.assertTrue(check(entry))
        for case, data in [('empty, as without the device fragment', b''),
                           ('another library only', b'\x1a\x0blibother.so'),
                           ('twice, as stock writes it', entry + entry),
                           ('a second library', entry + b'\x1a\x0blibother.so'),
                           ('a second library first', b'\x1a\x0blibother.so' + entry),
                           ('a longer name', b'\x1a\x13liboemcrypto.so.bak'),
                           ('required, not provided', b'\x22\x0fliboemcrypto.so'),
                           ('the name without its entry', b'liboemcrypto.so')]:
            with self.subTest(case=case):
                self.assertFalse(check(data))
        # The build always writes the file. Without it the check fails instead of passing.
        with self.assertRaises(FileNotFoundError):
            subject.rule_binary_count(linker, self.harness({'VENDOR/build.prop': b''}))

    def test_widevine_property_rules(self):
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        vendor = 'VENDOR/build.prop'
        others = ['SYSTEM/build.prop', 'SYSTEM_EXT/etc/build.prop', 'PRODUCT/etc/build.prop', 'ODM/etc/build.prop']
        prov40 = b'vendor.wv.oemcrypto.debug.enable_prov40=true\n'
        data_path = (b'vendor.wv.oemcrypto.debug.enable_ce_smmu=true\n'
                     b'vendor.wv.oemcrypto.debug.enable_hlos_data_path=false\n')
        base = b'ro.vendor.build.security_patch=2026-09-05\nro.drm.service.enabled=true\n'
        good = {name: base for name in others}
        good[vendor] = base + data_path + b'ro.hardware.egl=adreno\n' + prov40
        wanted, no_other, vendor_only = (rules['widevine-hardware-properties'], rules['widevine-no-other-properties'],
                                         rules['widevine-properties-vendor-only'])
        self.assertEqual(('properties', vendor, set((prov40 + data_path).decode().split())),
                         (wanted['type'], wanted['file'], set(wanted['equals'])))
        self.assertEqual({vendor, *others}, set(no_other['files']))
        self.assertEqual(others, vendor_only['files'])
        run = lambda rule, members: subject.RULES[rule['type']](rule, self.harness(members))
        for rule in (wanted, no_other, vendor_only):
            self.assertTrue(run(rule, good)[0], rule['id'])
        # The three values, each once.
        for case, text in [('prov40 missing', base + data_path),
                           ('engine switches missing', base + prov40),
                           ('one engine switch missing', base + prov40 + data_path.split(b'\n')[0] + b'\n'),
                           ('none set', base),
                           ('prov40 off', base + data_path + prov40.replace(b'=true', b'=false')),
                           ('engine off', base + prov40 + data_path.replace(b'=true', b'=false')),
                           ('the library drives the engine', base + prov40 + data_path.replace(b'path=false', b'path=true')),
                           ('prov40 twice', base + data_path + prov40 + prov40),
                           ('prov40 set again to another value',
                            base + data_path + prov40 + prov40.replace(b'true', b'false'))]:
            with self.subTest(case=case):
                ok, detail = run(wanted, dict(good, **{vendor: text}))
                self.assertFalse(ok)
                self.assertIn('vendor.wv.oemcrypto.debug.', detail)
        # No other switch of the library in any property file, and no legacy DRM server.
        for line in [b'vendor.wv.oemcrypto.debug.enable_smcinvoke=false\n',
                     b'vendor.wv.oemcrypto.debug.enable_ce_smmu=false\n',
                     b'vendor.wv.oemcrypto.debug.enable_hlos_data_path=true\n',
                     b'vendor.wv.oemcrypto.debug.enable_prov40x=true\n',
                     b'vendor.wv.oemcrypto.debug.enable_prov40=false\n',
                     b'vendor.wv.oemcrypto.enable_prov40=true\n',
                     b'  vendor.wv.oemcrypto.enable_prov40 = true\n',
                     b'drm.service.enabled=true\n']:
            for name in good:
                with self.subTest(line=line, name=name):
                    ok, detail = run(no_other, dict(good, **{name: good[name] + line}))
                    self.assertFalse(ok)
                    self.assertIn(name, detail)
        # The three values belong to the vendor file only.
        for name in others:
            for line in (prov40, data_path, prov40.replace(b'=true', b'=false'), data_path.replace(b'=true', b'=false')):
                with self.subTest(name=name, line=line):
                    ok, detail = run(vendor_only, dict(good, **{name: good[name] + line}))
                    self.assertFalse(ok)
                    self.assertIn(name, detail)
        # A missing property file is not an empty one.
        for rule in (no_other, vendor_only):
            self.assertFalse(run(rule, {vendor: good[vendor]})[0])

    WIDEVINE_BINARY = '/apex/com.google.android.widevine/bin/hw/android.hardware.drm-service.widevine'

    def widevine_rc(self):
        """The parts of media/init.fp6.drm.rc: ClearKey, the two Widevine services and the actions that start them."""
        clearkey = ('# ClearKey, built from the platform source.\n'
                    'service vendor.drm-clearkey-service /vendor/bin/hw/android.hardware.drm-service.clearkey\n'
                    '    class hal\n    user media\n    group mediadrm\n    ioprio rt 4\n'
                    '    task_profiles ProcessCapacityHigh\n'
                    '    interface aidl android.hardware.drm.IDrmFactory/clearkey\n    override\n')
        tail = '    ioprio rt 4\n    task_profiles ProcessCapacityHigh\n'
        software = ('service vendor.drm-widevine-hal ' + self.WIDEVINE_BINARY + '\n    class hal\n    disabled\n'
                    '    user media\n    group media mediadrm\n    setenv FORCE_LEVEL3_OEMCRYPTO yes\n' + tail)
        hardware = ('service vendor.drm-widevine-hal-l1 ' + self.WIDEVINE_BINARY + '\n    class hal\n    disabled\n'
                    '    seclabel u:r:hal_drm_widevine:s0\n    user media\n    group media mediadrm drmrpc system\n' + tail
                    + '    oneshot\n')
        starts = ['on boot && property:ro.vendor.diamaneos.hw_video_decode=%s\n    start vendor.drm-widevine-hal\n' % n
                  for n in '013']
        state = ' && property:ro.vendor.diamaneos.hw_protected_video=1\n'
        starts += ['on property:ro.vendor.diamaneos.secure_decoders=1' + state + '    start vendor.drm-widevine-hal-l1\n',
                   'on property:ro.vendor.diamaneos.secure_decoders=0' + state + '    start vendor.drm-widevine-hal\n',
                   'on property:sys.boot_completed=1' + state + '    setprop ro.vendor.diamaneos.secure_decoders 0\n',
                   'on property:init.svc.vendor.drm-widevine-hal-l1=stopped' + state + '    start vendor.drm-widevine-hal\n']
        return clearkey, software, hardware, starts

    def test_widevine_service_groups_rule(self):
        rule = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}[
            'widevine-service-groups']
        name = 'VENDOR/etc/init/init.fp6.drm.rc'
        self.assertEqual([name], rule['files'])
        clearkey, software, hardware, starts = self.widevine_rc()
        rest = '\n'.join(starts)
        good = '\n'.join([clearkey, software, hardware, rest])
        sw = lambda old, new: '\n'.join([clearkey, software.replace(old, new), hardware, rest])
        hw = lambda old, new: '\n'.join([clearkey, software, hardware.replace(old, new), rest])
        check = lambda text: subject.rule_text(rule, self.harness({name: text.encode()}))[0]
        self.assertTrue(check(good))
        self.assertTrue(check('\n'.join([hardware, software, clearkey, rest])))
        sw_group, hw_group = '    group media mediadrm\n', '    group media mediadrm drmrpc system\n'
        env, label = '    setenv FORCE_LEVEL3_OEMCRYPTO yes\n', '    seclabel u:r:hal_drm_widevine:s0\n'
        interface = '    interface aidl android.hardware.drm.IDrmFactory/widevine\n'
        # The order of the lines inside a definition is free.
        self.assertTrue(check(hw(label + '    user media\n' + hw_group, hw_group + '    user media\n' + label)))
        for case, text in [
                ('software with the group that owns the TEE node', sw(sw_group, '    group media mediadrm drmrpc\n')),
                ('software with the stock groups', sw(sw_group, hw_group)),
                ('software with a second group line', sw(sw_group, sw_group + '    group drmrpc\n')),
                ('software without a group line', sw(sw_group, '')),
                ('software not forced to it', sw(env, '')),
                ('software with the switch off', sw(env, env.replace('yes', 'no'))),
                ('software with another environment line', sw(env, env + '    setenv LD_PRELOAD /data/x.so\n')),
                ('software in the hardware-backed domain', sw(sw_group, sw_group + label)),
                ('software started by its class', sw('    disabled\n', '')),
                ('software started by a client', sw(sw_group, sw_group + interface)),
                ('software without a class', sw('    class hal\n', '')),
                ('software not started again after a crash', sw(sw_group, sw_group + '    oneshot\n')),
                ('no software service', '\n'.join([clearkey, hardware, rest])),
                ('another binary under its name', sw(self.WIDEVINE_BINARY, '/vendor/bin/hw/drm')),
                ('hardware without the TEE node group', hw(hw_group, '    group media mediadrm system\n')),
                ('hardware that cannot read the trusted app', hw(hw_group, '    group media mediadrm drmrpc\n')),
                ('hardware with one more group', hw(hw_group, '    group media mediadrm drmrpc system inet\n')),
                ('hardware with a second group line', hw(hw_group, hw_group + '    group inet\n')),
                ('hardware without its domain', hw(label, '')),
                ('hardware in another domain', hw(label, '    seclabel u:r:su:s0\n')),
                ('hardware with an environment line', hw(hw_group, hw_group + env)),
                ('hardware started by its class', hw('    disabled\n', '')),
                ('hardware started by a client', hw(hw_group, hw_group + interface)),
                ('hardware without a class', hw('    class hal\n', '')),
                ('hardware started again after each exit', hw('    oneshot\n', '')),
                ('no hardware service', '\n'.join([clearkey, software, rest])),
                ('a third definition',
                 good + '\nservice vendor.drm-widevine-hal-x ' + self.WIDEVINE_BINARY + '\n    class hal\n'),
                # ClearKey.
                ('ClearKey with the TEE node group', good.replace('    group mediadrm\n', '    group mediadrm drmrpc\n')),
                ('ClearKey with the stock Widevine groups', good.replace('    group mediadrm\n', hw_group)),
                ('ClearKey without a group line', good.replace('    group mediadrm\n', '')),
                ('ClearKey without the override', good.replace('    override\n', '')),
                ('no ClearKey service', '\n'.join([software, hardware, rest])),
                # The group line of one service does not count for the other.
                ('the groups only on another service',
                 hw(hw_group, '') + '\nservice other /vendor/bin/other\n' + hw_group)]:
            with self.subTest(case=case):
                self.assertNotEqual(good, text)
                self.assertFalse(check(text))
        self.assertFalse(subject.rule_text(rule, self.harness({'VENDOR/etc/init/other.rc': good.encode()}))[0])

    def test_widevine_service_starts_rule(self):
        rule = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}[
            'widevine-service-starts']
        name = 'VENDOR/etc/init/init.fp6.drm.rc'
        self.assertEqual([name], rule['files'])
        clearkey, software, hardware, starts = self.widevine_rc()
        head = [clearkey, software, hardware]
        good = '\n'.join(head + starts)
        check = lambda text: subject.rule_text(rule, self.harness({name: text.encode()}))[0]
        self.assertTrue(check(good))
        self.assertTrue(check('\n'.join(head + starts[::-1])))
        yes, no, late, gone = starts[3:]
        state = ' && property:ro.vendor.diamaneos.hw_protected_video=1'
        cases = [('without action %d' % i, '\n'.join(head + starts[:i] + starts[i + 1:])) for i in range(len(starts))]
        cases += [
            ('a yes starts the software one', good.replace(yes, yes.replace('-l1', ''))),
            ('a no starts the hardware one', good.replace(no, no.replace('hal\n', 'hal-l1\n'))),
            ('no answer means yes', good.replace(late, late.replace('decoders 0', 'decoders 1'))),
            ('the late answer in every state', good.replace(late, late.replace(state, ''))),
            ('a yes counts in every state', good.replace(yes, yes.replace(state, ''))),
            ('a no counts in every state', good.replace(no, no.replace(state, ''))),
            ('the software one takes over in every state', good.replace(gone, gone.replace(state, ''))),
            ('the hardware one starts again after an exit', good.replace(gone, gone.replace('hal\n', 'hal-l1\n'))),
            ('the software one starts next to a running one', good.replace(gone, gone.replace('stopped', 'running'))),
            ('the late answer at boot', good.replace(late, late.replace('property:sys.boot_completed=1', 'boot'))),
            ('the hardware one in state 1', good.replace(starts[1], starts[1].replace('hal\n', 'hal-l1\n'))),
            ('the hardware one at boot in state 2',
             good + '\non boot && property:ro.vendor.diamaneos.hw_video_decode=2\n    start vendor.drm-widevine-hal-l1\n'),
            ('the software one at boot in state 2',
             good + '\non boot && property:ro.vendor.diamaneos.hw_video_decode=2\n    start vendor.drm-widevine-hal\n'),
            ('the software one at boot in state 4',
             good + '\non boot && property:ro.vendor.diamaneos.hw_video_decode=4\n    start vendor.drm-widevine-hal\n'),
            ('the hardware one at boot in state 5',
             good + '\non boot && property:ro.vendor.diamaneos.hw_video_decode=5\n    start vendor.drm-widevine-hal-l1\n'),
            ('the hardware one on the property alone',
             good + '\non property:ro.vendor.diamaneos.hw_protected_video=1\n    start vendor.drm-widevine-hal-l1\n'),
            ('both in one action', good.replace(yes, yes + '    start vendor.drm-widevine-hal\n')),
            ('a second answer', good.replace(late, late + '    setprop ro.vendor.diamaneos.secure_decoders 1\n')),
            ('a stop', good.replace(no, no + '    stop vendor.drm-widevine-hal-l1\n')),
            ('an enable', good + '\non boot\n    enable vendor.drm-widevine-hal-l1\n'),
            ('one more action', good + '\non boot\n    write /dev/null 1\n')]
        # Each of the four actions needs the property and not one state, or the other two would be left out.
        for i, action in enumerate(starts[3:]):
            for other in ('hw_protected_video=0', 'hw_video_decode=2', 'hw_video_decode=4', 'hw_video_decode=5'):
                cases.append(('action %d on %s' % (i, other),
                              good.replace(action, action.replace('hw_protected_video=1', other))))
        for case, text in cases:
            with self.subTest(case=case):
                self.assertNotEqual(good, text)
                self.assertFalse(check(text))

    def test_widevine_software_domain_rules(self):
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        rule, sw, vendor = rules['widevine-software-domain'], 'hal_drm_widevine_sw', 'VENDOR/etc/selinux/vendor_sepolicy.cil'
        self.assertEqual([vendor], rule['files'])
        node = '(chr_file (ioctl read getattr lock map open watch watch_reads))'
        rw_node = '(chr_file (ioctl read write open))'
        entry = '(file (read getattr map execute open entrypoint))'
        data, tee_node = 'vendor_mediadrm_vendor_data_file', 'vendor_smcinvoke_device_202604'
        members = lambda *names: ''.join(f'(typeattributeset {attribute} ({" ".join(names)}))\n' for attribute in (
            'domain', 'halserverdomain', 'hal_drm', 'hal_drm_server'))
        # The compiled form: platform types carry the vendor API level, vendor types do not.
        start = f'(allow init_202604 {sw} (process (transition)))\n'
        entrypoint = f'(allow {sw} hal_drm_widevine_exec {entry})\n'
        transition = f'(typetransition init_202604 hal_drm_widevine_exec process {sw})\n'
        data_dir = f'(allow {sw} {data} (dir (read write open add_name remove_name search)))\n'
        data_file = f'(allow {sw} {data} (file (read write create unlink open)))\n'
        software = (f'(type {sw})\n(type hal_drm_widevine_exec)\n' + start + entrypoint + transition
                    + f'(dontaudit init_202604 {sw} (process (noatsecure)))\n'
                    + f'(allow init_202604 {sw} (process (siginh rlimitinh)))\n' + data_dir + data_file)
        attributes = members('hal_drm_clearkey_aidl', sw)
        good = attributes + software
        check = lambda text: subject.rule_text(rule, self.harness({vendor: text.encode()}))[0]
        self.assertTrue(check(good))
        self.assertTrue(check(good.replace('init_202604 ', 'init ')))
        for names in ((sw, 'hal_drm_clearkey_aidl'), ('hal_drm_clearkey_aidl', sw, 'hal_drm_default'), (sw,)):
            self.assertTrue(check(members(*names) + software), names)
        # The rules that name the domain: each grant of the hardware-backed path fails.
        named = {'the TEE node': f'(allow {sw} {tee_node} {rw_node})\n',
                 'the QSEECom heap': f'(allow {sw} vendor_dmabuf_qseecom_heap_device {node})\n',
                 'the crypto engine node': f'(allow {sw} vendor_qce_device {rw_node})\n',
                 "qseecomd's socket": f'(allow {sw} vendor_notify-topology_socket (sock_file (write)))\n',
                 'the memory-buffer driver': f'(allow {sw} vendor_membuf_dev {node})\n',
                 'the bitstream node': f'(allow {sw} vendor_vm_cp_bitstream_device {node})\n'}
        for case, text in [
                ('no such domain', good.replace(f'(type {sw})\n', '')),
                ('not a DRM HAL', members('hal_drm_clearkey_aidl', sw).replace(
                    f'(typeattributeset hal_drm_server (hal_drm_clearkey_aidl {sw}))',
                    '(typeattributeset hal_drm_server (hal_drm_clearkey_aidl))') + software),
                ('init may not start it', good.replace(start, '')),
                ('only another domain may start it', good.replace(start, start.replace('init_202604', 'vendor_init_202604'))),
                ('no entry point', good.replace(entrypoint, '')),
                ('the executable is not an entry point', good.replace(entrypoint, entrypoint.replace(' entrypoint', ''))),
                ('no data directory', good.replace(data_dir, '')),
                ('no data files', good.replace(data_file, '')),
                # init enters it through the executable's type, which leads nowhere else.
                ('no automatic transition', good.replace(transition, '')),
                ('an automatic transition from another file', good + f'(typetransition init_202604 vendor_file process {sw})\n'),
                ('an automatic transition from another domain',
                 good + f'(typetransition vendor_init_202604 hal_drm_widevine_exec process {sw})\n'),
                ('the executable leads to another domain',
                 good + '(typetransition su_202604 hal_drm_widevine_exec process su)\n'),
                ('the executable leads to the hardware-backed domain',
                 good + '(typetransition init_202604 hal_drm_widevine_exec process hal_drm_widevine)\n'),
                *((case, good + line) for case, line in named.items()),
                ("qseecomd's listener", good + f'(allow {sw} tee_202604 (unix_stream_socket (connectto)))\n'),
                ("the codec service's descriptors", good + f'(allow {sw} mediacodec (fd (use)))\n'),
                ('ioctl commands', good + f'(allowx {sw} {tee_node} (ioctl chr_file (0x9801 0x9803)))\n'),
                ('a socket in its data', good + f'(allow {sw} {data} (sock_file (write)))\n'),
                ('another class on its executable', good + f'(allow {sw} hal_drm_widevine_exec (chr_file (read open)))\n'),
                # Its attributes are those of a DRM HAL: a rule on another attribute would reach it unseen.
                ('one more attribute', good + f'(typeattributeset hal_gatekeeper_server (vendor_hal_gatekeeper_qti {sw}))\n'),
                ('an attribute of its own', good + f'(typeattributeset tee_client ({sw}))\n')]:
            with self.subTest(case=case):
                self.assertNotEqual(good, text)
                self.assertFalse(check(text))
        # The hardware-backed domain next to it changes nothing.
        self.assertTrue(check(good + '(type hal_drm_widevine)\n'))
        self.assertFalse(subject.rule_text(rule, self.harness({'ODM/etc/selinux/odm_sepolicy.cil': good.encode()}))[0])

    def test_widevine_domain_rules(self):
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        rule, wv, vendor = rules['widevine-domain'], 'hal_drm_widevine', 'VENDOR/etc/selinux/vendor_sepolicy.cil'
        self.assertEqual([vendor], rule['files'])
        node = '(chr_file (ioctl read getattr lock map open watch watch_reads))'
        rw_node = '(chr_file (ioctl read write open))'
        # What the service has on its buffer nodes, exactly.
        use, name_only = '(chr_file (ioctl read open))', '(chr_file (read open))'
        entry = '(file (read getattr map execute open entrypoint))'
        data, tee_node = 'vendor_mediadrm_vendor_data_file', 'vendor_smcinvoke_device_202604'
        members = lambda *names: ''.join(f'(typeattributeset {attribute} ({" ".join(names)}))\n' for attribute in (
            'domain', 'halserverdomain', 'hal_drm', 'hal_drm_server'))
        # The compiled form: platform types carry the vendor API level, vendor types do not.
        start = f'(allow init_202604 {wv} (process (transition)))\n'
        entrypoint = f'(allow {wv} hal_drm_widevine_exec {entry})\n'
        # The executable's own transition leads to the software domain. init enters this one by name.
        transition = '(typetransition init_202604 hal_drm_widevine_exec process hal_drm_widevine_sw)\n'
        bitstream_node = 'vendor_vm_cp_bitstream_device'
        data_dir = f'(allow {wv} {data} (dir (read write open add_name remove_name search)))\n'
        data_file = f'(allow {wv} {data} (file (read write create unlink open)))\n'
        # The grants for the TEE-backed library, one line each.
        library = {'the TEE node': f'(allow {wv} {tee_node} {rw_node})\n',
                   'the commands on the TEE node': f'(allowx {wv} {tee_node} (ioctl chr_file (0x9801 0x9803)))\n',
                   'the crypto engine node': f'(allow {wv} vendor_qce_device {rw_node})\n',
                   'the commands on the crypto engine node': f'(allowx {wv} vendor_qce_device (ioctl chr_file (0x870a 0x870b)))\n',
                   'the QSEECom heap': f'(allow {wv} vendor_dmabuf_qseecom_heap_device {use})\n',
                   'the command on the QSEECom heap': f'(allowx {wv} vendor_dmabuf_qseecom_heap_device (ioctl chr_file (0x4800)))\n',
                   "qseecomd's socket": f'(allow {wv} vendor_notify-topology_socket (sock_file (write)))\n',
                   "qseecomd's listener": f'(allow {wv} tee_202604 (unix_stream_socket (connectto)))\n',
                   'the memory-buffer driver': f'(allow {wv} vendor_membuf_dev {use})\n',
                   'the commands on the memory-buffer driver': f'(allowx {wv} vendor_membuf_dev (ioctl chr_file (0x4d02 0x4d03)))\n',
                   'the bitstream node': f'(allow {wv} {bitstream_node} {name_only})\n',
                   "the codec service's descriptors": f'(allow {wv} mediacodec (fd (use)))\n'}
        rest = (f'(dontaudit {wv} hal_system_suspend_service_202604 (service_manager (find)))\n'
                f'(dontaudit {wv} vendor_hal_vnddisplayconfig_service (service_manager (find)))\n'
                '(typeattribute base_typeattr_7)\n'
                f'(typeattributeset base_typeattr_7 (and (domain ) (not (tee_202604 vendor_hal_keymint_qti {wv} ))))\n'
                f'(neverallow base_typeattr_7 {tee_node} (chr_file (ioctl read write append map open)))\n')
        domain = (f'(type {wv})\n(type hal_drm_widevine_exec)\n' + start + entrypoint + transition
                  + f'(dontaudit init_202604 {wv} (process (noatsecure)))\n'
                  + f'(allow init_202604 {wv} (process (siginh rlimitinh)))\n' + data_dir + data_file
                  + ''.join(library.values()) + rest)
        attributes = members('hal_drm_clearkey_aidl', wv)
        good = attributes + domain
        check = lambda text: subject.rule_text(rule, self.harness({vendor: text.encode()}))[0]
        self.assertTrue(check(good))
        self.assertTrue(check(good.replace('init_202604 ', 'init ')))
        self.assertTrue(check(good.replace('_202604', '')))
        for names in ((wv, 'hal_drm_clearkey_aidl'), ('hal_drm_clearkey_aidl', wv, 'hal_drm_default'), (wv,)):
            self.assertTrue(check(members(*names) + domain), names)
        # The order of the permissions is the compiler's.
        self.assertTrue(check(good.replace(rw_node, '(chr_file (open read write ioctl))')))
        # What the library does not need: each such grant fails.
        named = {'the suspend service': f'(allow {wv} hal_system_suspend_service_202604 (service_manager (find)))\n',
                 'calls to the suspend service': f'(allow {wv} system_suspend_server (binder (call transfer)))\n',
                 'descriptors of the suspend service': f'(allow {wv} system_suspend_server (fd (use)))\n'}
        for case, text in [
                ('no such domain', good.replace(f'(type {wv})\n', '')),
                ('not a DRM HAL', members('hal_drm_clearkey_aidl', wv).replace(
                    f'(typeattributeset hal_drm_server (hal_drm_clearkey_aidl {wv}))',
                    '(typeattributeset hal_drm_server (hal_drm_clearkey_aidl))') + domain),
                ('init may not start it', good.replace(start, '')),
                ('only another domain may start it', good.replace(start, start.replace('init_202604', 'vendor_init_202604'))),
                ('no entry point', good.replace(entrypoint, '')),
                ('the executable is not an entry point', good.replace(entrypoint, entrypoint.replace(' entrypoint', ''))),
                ('no data directory', good.replace(data_dir, '')),
                ('no data files', good.replace(data_file, '')),
                # Nothing leads into it by itself.
                ('an automatic transition', good + f'(typetransition init_202604 hal_drm_widevine_exec process {wv})\n'),
                ('an automatic transition from another file', good + f'(typetransition init_202604 vendor_file process {wv})\n'),
                ('an automatic transition from another domain',
                 good + f'(typetransition vendor_init_202604 hal_drm_widevine_exec process {wv})\n'),
                # Each grant of the library is there, with its own permissions and no other.
                *(('without ' + case, good.replace(line, '')) for case, line in library.items()),
                *((case, good + line) for case, line in named.items()),
                ('the TEE node read only', good.replace(library['the TEE node'], f'(allow {wv} {tee_node} {node})\n')),
                ('one more permission on the TEE node', good.replace(
                    library['the TEE node'], f'(allow {wv} {tee_node} (chr_file (ioctl read write map open)))\n')),
                ('the crypto engine node read only', good.replace(
                    library['the crypto engine node'], f'(allow {wv} vendor_qce_device {node})\n')),
                ('one more permission on the crypto engine node', good.replace(
                    library['the crypto engine node'], f'(allow {wv} vendor_qce_device (chr_file (ioctl read write map open)))\n')),
                ('writes to the QSEECom heap', good.replace(
                    library['the QSEECom heap'], library['the QSEECom heap'].replace('ioctl read ', 'ioctl read write '))),
                ('a QSEECom heap it cannot open', good.replace(
                    library['the QSEECom heap'], library['the QSEECom heap'].replace(' open)', ')'))),
                ('writes to the memory-buffer driver', good.replace(library['the memory-buffer driver'], library[
                    'the memory-buffer driver'].replace('ioctl read ', 'ioctl read write '))),
                ('writes to the bitstream node', good.replace(library['the bitstream node'], library[
                    'the bitstream node'].replace('(read ', '(read write '))),
                ('commands on the bitstream node', good.replace(library['the bitstream node'], library[
                    'the bitstream node'].replace(name_only, use))),
                *((f'one more permission on {case}', good.replace(library[case], library[case].replace(' open)', ' map open)')))
                  for case in ('the QSEECom heap', 'the memory-buffer driver', 'the bitstream node')),
                ('a bitstream node it cannot open', good.replace(
                    library['the bitstream node'], library['the bitstream node'].replace(' open)', ')'))),
                ('another VM node', good + f'(allow {wv} vendor_vm_cp_pixel_device {node})\n'),
                ('calls to the codec service', good + f'(allow {wv} mediacodec (binder (call)))\n'),
                ("qseecomd's socket removed", good + f'(allow {wv} vendor_notify-topology_socket (sock_file (unlink)))\n'),
                ("qseecomd's descriptors", good + f'(allow {wv} tee_202604 (fd (use)))\n'),
                ('the other QSEECom heap', good + f'(allow {wv} vendor_dmabuf_qseecom_ta_heap_device {node})\n'),
                ('the display service', good + f'(allow {wv} vendor_hal_vnddisplayconfig_service (service_manager (find)))\n'),
                ('the wake lock files', good + f'(allow {wv} sysfs_wake_lock_202604 (file (read write open)))\n'),
                ('commands on another node', good + f'(allowx {wv} {bitstream_node} (ioctl chr_file (0x4d01)))\n'),
                ('a socket in its data', good + f'(allow {wv} {data} (sock_file (write)))\n'),
                ('another class on its executable', good + f'(allow {wv} hal_drm_widevine_exec (chr_file (read open)))\n'),
                # Its attributes are those of a DRM HAL: a rule on another attribute would reach it unseen.
                ('one more attribute', good + f'(typeattributeset hal_gatekeeper_server (vendor_hal_gatekeeper_qti {wv}))\n'),
                ('an attribute of its own', good + f'(typeattributeset tee_client ({wv}))\n')]:
            with self.subTest(case=case):
                self.assertNotEqual(good, text)
                self.assertFalse(check(text))
        self.assertFalse(subject.rule_text(rule, self.harness({'ODM/etc/selinux/odm_sepolicy.cil': good.encode()}))[0])

        # Rules on attributes do not name the domain: the lists of each node judge those.
        # The nodes' lists judge every way to use a node, and name what this service may do there.
        access = ['open', 'read', 'write', 'ioctl', 'map', 'append', 'lock']
        lists = {
            'qseecom-heap-users': ('vendor_dmabuf_qseecom_heap_device', [
                'hal_fingerprint_default', 'tee', 'vendor_hal_gatekeeper_qti', 'vendor_hal_keymint_qti'],
                {wv: ['open', 'read', 'ioctl']}),
            'crypto-engine-node-users': ('vendor_qce_device', [], {wv: ['open', 'read', 'write', 'ioctl']}),
            'membuf-node-users': ('vendor_membuf_dev', [], {
                wv: ['open', 'read', 'ioctl'], 'hal_graphics_composer_default': ['open', 'read']}),
            'media-secure-buffer-node-users': (bitstream_node, [], {wv: ['open', 'read']})}
        for rule_id, (target, allowed, exceptions) in lists.items():
            users = rules[rule_id]
            self.assertEqual((target, 'chr_file', access, allowed, {d: {'chr_file': p} for d, p in exceptions.items()}), (
                users['target'], users['cls'], users['perms'], users['allowed'], users['permission_exceptions']), rule_id)
        users = rules['qseecomd-socket-users']
        self.assertEqual(('vendor_notify-topology_socket', 'sock_file', 'write', [wv]),
                         (users['target'], users['cls'], users['perm'], users['allowed']))
        reach = ('tee-node-open', 'tee-node-read', 'tee-node-write', 'tee-node-ioctl')
        every = (*lists, 'qseecomd-socket-users', *reach)
        for rule_id in every:
            self.assertEqual('sepolicy_sources', rules[rule_id]['type'], rule_id)
            named_there = {*rules[rule_id]['allowed'], *rules[rule_id].get('permission_exceptions', {})}
            self.assertIn(wv, named_there, rule_id)
            self.assertNotIn('hal_drm_widevine_sw', named_there, rule_id)
        for rule_id in ('tee-node-ioctl-limit', 'crypto-engine-node-ioctl-limit', 'membuf-node-ioctl-limit',
                        'qseecom-heap-ioctl-limit'):
            self.assertNotIn('hal_drm_widevine_sw', rules[rule_id]['sources'])
        nodes = ['vendor_dmabuf_qseecom_heap_device', 'vendor_qce_device', 'vendor_membuf_dev', 'vendor_vm_cp_bitstream_device']
        peers = ['hal_fingerprint_default', 'vendor_hal_gatekeeper_qti', 'vendor_hal_keymint_qti', 'hal_graphics_allocator_default',
                 'hal_graphics_composer_default', 'mediacodec', 'hal_drm_clearkey_aidl']
        tee_users = ('tee_202604', 'vendor_hal_keymint_qti', 'vendor_hal_gatekeeper_qti', 'hal_fingerprint_default')
        policy = (good + ''.join(f'(type {name})\n' for name in nodes + peers + ['vendor_notify-topology_socket', data])
                  + f'(typeattributeset dev_type ({" ".join(nodes)} vendor_smcinvoke_device))\n'
                  + ''.join(f'(allow {domain} vendor_dmabuf_qseecom_heap_device {node})\n' for domain in tee_users)
                  + ''.join(f'(allow {domain} {tee_node} {rw_node})\n' for domain in tee_users)
                  + f'(allow hal_graphics_composer_default vendor_membuf_dev {name_only})\n')
        others = {'SYSTEM/etc/selinux/plat_sepolicy.cil': (
                      b'(type init)\n(type ueventd)\n(type tee)\n(type vendor_smcinvoke_device)\n'
                      b'(allow init dev_type (chr_file (getattr setattr relabelto)))\n'
                      b'(allow ueventd dev_type (chr_file (create setattr unlink)))\n'),
                  'SYSTEM/etc/selinux/mapping/202604.cil': (
                      b'(typeattributeset init_202604 (init))\n(typeattributeset tee_202604 (tee))\n'
                      b'(typeattributeset vendor_smcinvoke_device_202604 (vendor_smcinvoke_device))\n'),
                  'SYSTEM_EXT/etc/selinux/system_ext_sepolicy.cil': b'', 'PRODUCT/etc/selinux/product_sepolicy.cil': b'',
                  'VENDOR/etc/selinux/plat_pub_versioned.cil': b'', 'ODM/etc/selinux/odm_sepolicy.cil': b''}
        judge = lambda rule_id, text: subject.rule_sepolicy_sources(
            rules[rule_id], self.harness({**others, vendor: text.encode()}))[0]
        self.assertTrue(check(policy))
        for rule_id in every:
            self.assertTrue(judge(rule_id, policy), rule_id)
        heap, engine, membuf, socket, bitstream = (
            'qseecom-heap-users', 'crypto-engine-node-users', 'membuf-node-users', 'qseecomd-socket-users',
            'media-secure-buffer-node-users')
        clearkey = lambda case: library[case].replace(wv, 'hal_drm_clearkey_aidl')
        for failing, line in [
                # The grants are Widevine's alone: the other DRM HAL gets none of them.
                (reach, clearkey('the TEE node')), ((heap,), clearkey('the QSEECom heap')),
                ((engine,), clearkey('the crypto engine node')), ((socket,), clearkey("qseecomd's socket")),
                ((membuf,), clearkey('the memory-buffer driver')), ((bitstream,), clearkey('the bitstream node')),
                (reach, f'(allow hal_drm_server {tee_node} {rw_node})\n'),
                ((heap,), f'(allow hal_drm_server vendor_dmabuf_qseecom_heap_device {node})\n'),
                ((engine,), f'(allow hal_drm vendor_qce_device {rw_node})\n'),
                ((socket,), '(allow hal_drm_server vendor_notify-topology_socket (sock_file (write)))\n'),
                ((membuf,), f'(allow halserverdomain vendor_membuf_dev {node})\n'),
                ((bitstream,), f'(allow domain vendor_vm_cp_bitstream_device {node})\n'),
                # The codec service has neither: only a secure encoder would lend buffers.
                ((membuf,), f'(allow mediacodec vendor_membuf_dev {node})\n'),
                ((bitstream,), f'(allow mediacodec vendor_vm_cp_bitstream_device {node})\n'),
                ((heap, engine, membuf, bitstream, 'tee-node-open', 'tee-node-read'),
                 '(allow hal_drm_server dev_type (chr_file (read open)))\n'),
                # The composer opens the driver without a command, the allocator has nothing on it.
                ((membuf,), f'(allow hal_graphics_composer_default vendor_membuf_dev {use})\n'),
                ((membuf,), f'(allow hal_graphics_allocator_default vendor_membuf_dev {name_only})\n'),
                ((bitstream,), f'(allow hal_graphics_composer_default vendor_vm_cp_bitstream_device {node})\n'),
                # Its own data and the rules of other classes change nothing.
                ((), f'(allow hal_drm_server {data} (file (read open)))\n'),
                ((), '(allow domain dev_type (lnk_file (read open)))\n')]:
            for rule_id in every:
                with self.subTest(rule=rule_id, line=line):
                    self.assertEqual(rule_id not in failing, judge(rule_id, policy + line))
            with self.subTest(line=line):
                self.assertEqual(line not in named.values(), check(policy + line))
        # Every permission counts by itself. With this service as the only member of the attribute, no other
        # domain gives such a rule away.
        alone = policy.replace(attributes, members(wv))
        self.assertNotEqual(policy, alone)
        for rule_id, (target, _, exceptions) in lists.items():
            self.assertTrue(judge(rule_id, alone), rule_id)
            for permission in access:
                with self.subTest(rule=rule_id, permission=permission):
                    line = f'(allow hal_drm_server {target} (chr_file ({permission})))\n'
                    self.assertEqual(permission in exceptions[wv], judge(rule_id, alone + line))
        # Without the type a list cannot be judged.
        self.assertFalse(judge(engine, policy.replace('(type vendor_qce_device)\n', '')))

    MEDIA_RC = 'VENDOR/etc/init/init.fp6.media.rc'

    # The six states: the codec list and target specification of each, and whether it has protected video.
    MEDIA_STATES = {'0': ('_volcano_v1', False), '1': ('_volcano_v1_hwdec', False), '2': ('_volcano_v1_secdec', True),
                    '3': ('_volcano_v1_hwdec', False), '4': ('_volcano_v1_alldec', True), '5': ('_volcano_v1_alldec', True)}
    MEDIA_NODE = '    wait /dev/video32\n    chown root mediacodec /dev/video32\n    chmod 0660 /dev/video32\n'
    MEDIA_PROTECTED = '    setprop ro.vendor.diamaneos.hw_protected_video 1\n'
    MEDIA_REVISION = '    setprop ro.netflix.bsp_rev Q7635-39449-1\n'

    def media_state(self, value, variant=None, protected=None):
        """The early-boot action of a state, or a wrong one with another list or without its protected video."""
        variant = variant or self.MEDIA_STATES[value][0]
        protected = self.MEDIA_STATES[value][1] if protected is None else protected
        return ('on early-boot && property:ro.vendor.diamaneos.hw_video_decode=%s\n'
                '    setprop ro.media.xml_variant.codecs %s\n' % (value, variant)
                + ('' if value == '0' else '    setprop vendor.media.target_variant %s\n' % variant)
                + (self.MEDIA_PROTECTED + self.MEDIA_REVISION if protected else '')
                + ('' if value == '0' else self.MEDIA_NODE))

    @staticmethod
    def media_choice(value):
        """The zygote-start action of a stored choice."""
        return ('on zygote-start && property:persist.diamaneos.hw_video_decode=%s\n'
                '    setprop ro.vendor.diamaneos.hw_video_decode %s\n' % (value, value))

    def media_rc(self):
        """The parts of media/init.fp6.media.rc: service, stored choices, default and states."""
        service = ('# The codec service; its decoders open only /dev/video32.\n'
                   'service vendor-qti-media-c2-hal-1-0 /vendor/bin/hw/vendor.qti.media.c2@1.0-service\n'
                   '    class hal\n    user mediacodec\n    group mediacodec\n')
        return (service, {n: self.media_choice(n) for n in '12345'},
                'on zygote-start\n    setprop ro.vendor.diamaneos.hw_video_decode 0\n',
                {n: self.media_state(n) for n in '012345'})

    def test_media_hardware_decoding_states_rule(self):
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        rule = rules['media-hw-decode-states']
        self.assertEqual([self.MEDIA_RC], rule['files'])
        service, choices, default, states = self.media_rc()
        node, protected, revision = self.MEDIA_NODE, self.MEDIA_PROTECTED, self.MEDIA_REVISION
        variants = ('_volcano_v1', '_volcano_v1_hwdec', '_volcano_v1_secdec', '_volcano_v1_alldec')
        parts = [service, *choices.values(), default, *states.values()]
        good = '\n'.join(parts)
        check = lambda text: subject.rule_text(rule, self.harness({self.MEDIA_RC: text.encode()}))[0]
        self.assertTrue(check(good))
        # The order of the states is free, and so is that of the stored choices.
        self.assertTrue(check('\n'.join([service, *choices.values(), default, *list(states.values())[::-1]])))
        self.assertTrue(check('\n'.join([service, *list(choices.values())[::-1], default, *states.values()])))
        swap = lambda old, new: '\n'.join(new if part == old else part for part in parts)
        without = lambda old: '\n'.join(part for part in parts if part != old)
        # Every other stored choice comes before the default, so only this one is out of order.
        default_before = lambda old: '\n'.join([service, *(c for c in choices.values() if c != old), default, old,
                                               *states.values()])
        cases = [('no default', without(default)),
                 ('the default action does something else as well', swap(default, default + '    write /dev/null 1\n')),
                 # The first step sets only the state: the default action always runs.
                 ('the default action also opens the node', swap(default, default + node)),
                 ('the default action also sets protected video', swap(default, default + protected)),
                 ('never opens the node', swap(states['0'], states['0'] + node)),
                 ('never switches the target specification',
                  swap(states['0'], states['0'] + '    setprop vendor.media.target_variant _volcano_v1_hwdec\n')),
                 ('a stored 6', swap(choices['5'], choices['5'] + '\n' + self.media_choice('6'))),
                 ('a stored 6 sets state 5',
                  swap(choices['5'], choices['5'] + '\n' + self.media_choice('6').replace('decode 6', 'decode 5')))]
        for n, choice in choices.items():
            # A read-only property keeps its first value: the default must come last.
            cases += [(f'the default before a stored {n}', default_before(choice)),
                      (f'no stored {n}', without(choice)),
                      (f'default {n}', swap(default, default.replace(' 0\n', f' {n}\n'))),
                      (f'a stored {n} also selects a codec list',
                       swap(choice, choice + '    setprop ro.media.xml_variant.codecs _volcano_v1_hwdec\n')),
                      (f'a stored {n} also sets protected video', swap(choice, choice + protected))]
            for other in '0123456':
                if other != n:
                    cases += [(f'a stored {n} sets {other}', swap(choice, choice.replace(f'decode {n}\n', f'decode {other}\n'))),
                              (f'a stored {n} also sets {other}',
                               swap(choice, choice + f'    setprop ro.vendor.diamaneos.hw_video_decode {other}\n'))]
        for n, state in states.items():
            variant, has_protected = self.MEDIA_STATES[n]
            cases += [(f'no action for state {n}', without(state)),
                      (f'a second action for state {n}', good + '\n' + state)]
            for other in variants:
                if other != variant:
                    cases += [(f'state {n} selects {other}', swap(state, self.media_state(n, other))),
                              (f'state {n} lists {other}',
                               swap(state, state.replace(f'xml_variant.codecs {variant}\n', f'xml_variant.codecs {other}\n')))]
                    if n != '0':
                        cases.append((f'state {n} registers {other}', swap(
                            state, state.replace(f'target_variant {variant}\n', f'target_variant {other}\n'))))
            if n != '0':
                cases += [(f'state {n} keeps the node closed', swap(state, state.replace(node, ''))),
                          (f'state {n} opens the node to all', swap(state, state.replace('chmod 0660', 'chmod 0666')))]
            if has_protected:
                cases += [(f'state {n} without protected video', swap(state, state.replace(protected, ''))),
                          (f'state {n} with protected video off',
                           swap(state, state.replace(protected, protected.replace(' 1\n', ' 0\n')))),
                          # Netflix looks for the video stack's revision before it uses L1.
                          (f'state {n} without the revision', swap(state, state.replace(revision, ''))),
                          (f'state {n} with another revision',
                           swap(state, state.replace('Q7635-39449-1', 'Q8650-37577-1'))),
                          (f'state {n} without both', swap(state, self.media_state(n, protected=False))),
                          (f'state {n} sets both after the node',
                           swap(state, state.replace(protected + revision + node, node + protected + revision)))]
            else:
                cases += [(f'state {n} with protected video', swap(state, state + protected)),
                          (f'state {n} with the revision', swap(state, state + revision)),
                          (f'state {n} with both', swap(state, self.media_state(n, protected=True)))]
        # Nothing else acts on the choice, the state or protected video, also not in the last line of the file.
        action = '\non boot\n    '
        cases += [('a state 6', good + '\n' + self.media_state('6', '_volcano_v1_alldec', True)),
                  ('a state 6 that sets nothing',
                   good + '\non early-boot && property:ro.vendor.diamaneos.hw_video_decode=6\n    write /dev/null 1\n'),
                  ('a property-only trigger', good + '\non property:persist.diamaneos.hw_video_decode=1\n' + node),
                  ('a later trigger on the state',
                   good + '\non boot && property:ro.vendor.diamaneos.hw_video_decode=0\n' + node),
                  ('a trigger on protected video',
                   good + '\non property:ro.vendor.diamaneos.hw_protected_video=1\n    write /dev/null 1\n'),
                  ('another action opens the node', good + action + 'chmod 0666 /dev/video32\n')]
        for case, command in [('sets the state', 'setprop ro.vendor.diamaneos.hw_video_decode 1'),
                              ('selects a codec list', 'setprop ro.media.xml_variant.codecs _volcano_v1_hwdec'),
                              ('switches the target specification', 'setprop vendor.media.target_variant _volcano_v1_hwdec'),
                              ('sets protected video', protected.strip()), ('sets the revision', revision.strip()),
                              ('opens the node to all', 'chmod 0666 /dev/video32')]:
            cases += [('another action ' + case, good + action + command + '\n'),
                      ('the last line ' + case, good + action + command),
                      ('a first action ' + case, action + command + '\n\n' + good),
                      ('two spaces: another action ' + case, good + action + command.replace(' ', '  ', 1) + '\n')]
        for case, text in cases:
            with self.subTest(case=case):
                self.assertNotEqual(good, text)
                self.assertFalse(check(text))

    def test_media_protected_video_setters_rule(self):
        rule = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}[
            'media-hw-protected-video-setters']
        service, choices, default, states = self.media_rc()
        media = '\n'.join([service, *choices.values(), default, *states.values()])
        clearkey, software, hardware, starts = self.widevine_rc()
        drm, other = 'VENDOR/etc/init/init.fp6.drm.rc', 'on boot\n    write /dev/null 1\n'
        good = {self.MEDIA_RC: media, drm: '\n'.join([clearkey, software, hardware, *starts]),
                'SYSTEM/etc/init/hw/init.rc': other, 'VENDOR/etc/init/hw/init.qcom.rc': other}
        check = lambda files: subject.rule_text(rule, self.harness({n: t.encode() for n, t in files.items()}))[0]
        self.assertTrue(check(good))
        self.assertTrue(check({**good, drm: '# hw_protected_video: comments may name it.\n' + good[drm]}))
        protected = self.MEDIA_PROTECTED
        cases = [('nobody sets it', {**good, self.MEDIA_RC: media.replace(protected, '')}),
                 ('the Widevine file sets it', {**good, drm: good[drm] + '\non boot\n' + protected})]
        cases += [('set in ' + name, {**good, name: other + protected}) for name in
                  ('SYSTEM/etc/init/hw/init.rc', 'SYSTEM_EXT/etc/init/a.rc', 'PRODUCT/etc/init/a.rc',
                   'VENDOR/etc/init/hw/init.qcom.rc', 'VENDOR/etc/init/a.rc', 'ODM/etc/init/a.rc')]
        cases += [(case, {**good, 'VENDOR/etc/init/a.rc': 'on boot\n' + text}) for case, text in [
            ('set to 0', protected.replace(' 1\n', ' 0\n')), ('a tab', protected.replace(' ro.', '\tro.')),
            ('quoted', protected.replace('ro.vendor.diamaneos.hw_protected_video', '"ro.vendor.diamaneos.hw_protected_video"')),
            ('on a continued line', protected.replace('setprop ', 'setprop \\\n')),
            ('through a program', '    exec - root -- /vendor/bin/setprop ro.vendor.diamaneos.hw_protected_video 1\n')]]
        cases += [(f'state {n} sets it', {**good, self.MEDIA_RC: media.replace(states[n], self.media_state(n, protected=True))})
                  for n in '013']
        for case, files in cases:
            with self.subTest(case=case):
                self.assertNotEqual(good, files)
                self.assertFalse(check(files))

    def test_media_hardware_decoding_has_no_build_default(self):
        rule = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}[
            'media-hw-decode-no-build-default']
        good = {name: b'ro.build.id=1\nvendor.media.target_variant=_volcano_v1\n' for name in (
            'SYSTEM/build.prop', 'SYSTEM_EXT/etc/build.prop', 'PRODUCT/etc/build.prop', 'VENDOR/build.prop',
            'ODM/etc/build.prop')}
        check = lambda files: subject.rule_text(rule, self.harness(files))[0]
        self.assertTrue(check(good))
        for name in good:
            for line in ('persist.diamaneos.hw_video_decode=4', 'ro.vendor.diamaneos.hw_video_decode=5',
                         'ro.vendor.diamaneos.hw_protected_video=1', 'ro.vendor.diamaneos.hw_protected_video=',
                         'ro.vendor.diamaneos.secure_decoders=1', 'diamaneos.hw_video_decode.uid.10109=1',
                         'ro.media.xml_variant.codecs=_volcano_v1_alldec'):
                with self.subTest(name=name, line=line):
                    self.assertFalse(check({**good, name: good[name] + line.encode() + b'\n'}))

    def test_netflix_video_stack_revision_type_rule(self):
        rule = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}[
            'netflix-video-stack-revision-type']
        name, = rule['files']
        good = b'ro.netflix.bsp_rev                         u:object_r:netflix_bsp_rev_prop:s0 exact string\n'
        check = lambda text: subject.rule_text(rule, self.harness({name: b'# types\n' + text}))[0]
        self.assertTrue(check(good))
        for case, text in (
                ('no line', b''),
                ('the shared type', good.replace(b'netflix_bsp_rev_prop', b'vendor_exported_system_prop')),
                ('a prefix', good.replace(b'exact', b'prefix')),
                ('another property with the type', good + good.replace(b'ro.netflix.bsp_rev ', b'ro.netflix.bsp_rev2 '))):
            with self.subTest(case=case):
                self.assertFalse(check(text))

    def test_media_hardware_decoding_property_types_rule(self):
        rule = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}[
            'media-hw-decode-property-types']
        system_ext, vendor = rule['files']
        apps = (b'diamaneos.hw_video_decode.uid.             u:object_r:diamaneos_hw_video_decode_app_prop:s0 '
                b'prefix enum 0 1\n')
        choice = (b'persist.diamaneos.hw_video_decode          u:object_r:diamaneos_hw_video_decode_prop:s0 '
                  b'exact enum 0 1 2 3 4 5\n' + apps)
        answer = (b'ro.vendor.diamaneos.secure_decoders u:object_r:vendor_diamaneos_secure_decoders_prop:s0 '
                  b'exact enum 0 1\n')
        protected = (b'ro.vendor.diamaneos.hw_protected_video u:object_r:vendor_diamaneos_hw_video_decode_prop:s0 '
                     b'exact enum 1\n')
        state = (b'ro.vendor.diamaneos.hw_video_decode u:object_r:vendor_diamaneos_hw_video_decode_prop:s0 '
                 b'exact enum 0 1 2 3 4 5\n' + protected + answer)
        check = lambda a, b: subject.rule_text(rule, self.harness({system_ext: b'# choice\n' + a, vendor: b'# state\n' + b}))[0]
        self.assertTrue(check(choice, state))
        values = b'0 1 2 3 4 5'
        cases = [('a choice 6', choice.replace(values, values + b' 6'), state),
                 ('a state 6', choice, state.replace(values, values + b' 6'))]
        for n in b'0', b'1', b'2', b'3', b'4', b'5':
            fewer = b' '.join(value for value in values.split() if value != n)
            cases += [('no choice ' + n.decode(), choice.replace(values, fewer), state),
                      ('no state ' + n.decode(), choice, state.replace(values, fewer))]
        for case, a, b in cases + [
                           ('no protected video property', choice, state.replace(protected, b'')),
                           ('the protected video property may be 0', choice,
                            state.replace(protected, protected.replace(b'enum 1', b'enum 0 1'))),
                           ('the protected video property as any string', choice,
                            state.replace(protected, protected.replace(b'enum 1', b'string'))),
                           ('the protected video property under the type of the answer', choice, state.replace(
                               protected, protected.replace(b'hw_video_decode_prop', b'secure_decoders_prop'))),
                           ('the protected video property as a prefix', choice,
                            state.replace(protected, protected.replace(b'exact', b'prefix'))),
                           ('no answer', choice, state.replace(answer, b'')),
                           ('the answer under the state type', choice, state.replace(
                               b'vendor_diamaneos_secure_decoders_prop', b'vendor_diamaneos_hw_video_decode_prop')),
                           ('the answer as any string', choice, state.replace(answer, answer.replace(b'enum 0 1', b'string'))),
                           ('no per-app properties', choice.replace(apps, b''), state),
                           ('per-app properties as any string', choice.replace(b'prefix enum 0 1', b'prefix string'), state),
                           ('per-app properties under the choice type',
                            choice.replace(b'diamaneos_hw_video_decode_app_prop', b'diamaneos_hw_video_decode_prop'), state),
                           ('another property with the per-app type', choice,
                            state + b'vendor.foo u:object_r:diamaneos_hw_video_decode_app_prop:s0 exact enum 0 1\n'),
                           ('the choice as any string', choice.replace(b'exact enum ' + values, b'exact string'), state),
                           ('the state under another type', choice, state.replace(b'vendor_diamaneos_hw_video_decode_prop',
                                                                                    b'vendor_default_prop')),
                           ('no entry for the choice', b'', state), ('no entry for the state', choice, b'')]:
            with self.subTest(case=case):
                self.assertNotEqual((choice, state), (a, b))
                self.assertFalse(check(a, b))

    def test_media_hardware_decoding_app_policy_rules(self):
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        plat, system_ext, vendor = ('SYSTEM/etc/selinux/plat_sepolicy.cil',
                                    'SYSTEM_EXT/etc/selinux/system_ext_sepolicy.cil', 'VENDOR/etc/selinux/vendor_sepolicy.cil')
        get = b'(file (read getattr map open))'
        system_ext_cil = (b'(type diamaneos_hw_video_decode_app_prop)\n'
                          b'(typeattributeset property_type (diamaneos_hw_video_decode_app_prop))\n'
                          b'(allow system_server diamaneos_hw_video_decode_app_prop (property_service (set)))\n'
                          b'(allow system_server diamaneos_hw_video_decode_app_prop ' + get + b')\n'
                          b'(allow mediaserver diamaneos_hw_video_decode_app_prop ' + get + b')\n')
        good = {
            plat: (b'(type init)\n(type dumpstate)\n(type system_server)\n(type mediaserver)\n(type mediacodec)\n'
                   b'(type untrusted_app)\n(type system_app)\n(typeattributeset appdomain (untrusted_app system_app))\n'
                   b'(allow init property_type (property_service (set)))\n'
                   b'(allow init property_type (file (read open)))\n(allow dumpstate property_type (file (read open)))\n'),
            system_ext: system_ext_cil,
            vendor: b'(allow mediacodec diamaneos_hw_video_decode_app_prop ' + get + b')\n',
            'PRODUCT/etc/selinux/product_sepolicy.cil': b'', 'VENDOR/etc/selinux/plat_pub_versioned.cil': b'',
            'ODM/etc/selinux/odm_sepolicy.cil': b''}
        check = lambda rule_id, members: subject.RULES[rules[rule_id]['type']](rules[rule_id], self.harness(members))[0]
        for rule_id in ('media-hw-decode-app-writers', 'media-hw-decode-app-readers'):
            self.assertTrue(check(rule_id, good), rule_id)
        for rule_id, change in [
                ('media-hw-decode-app-writers', {system_ext: system_ext_cil + b'(allow system_app '
                                                 b'diamaneos_hw_video_decode_app_prop (property_service (set)))\n'}),
                ('media-hw-decode-app-writers', {vendor: good[vendor] + b'(allow mediacodec '
                                                 b'diamaneos_hw_video_decode_app_prop (property_service (set)))\n'}),
                ('media-hw-decode-app-readers', {system_ext: system_ext_cil + b'(allow appdomain '
                                                 b'diamaneos_hw_video_decode_app_prop ' + get + b')\n'}),
                ('media-hw-decode-app-readers', {system_ext: system_ext_cil + b'(allow untrusted_app property_type '
                                                 b'(file (read)))\n'}),
                ('media-hw-decode-app-readers', {system_ext: system_ext_cil.replace(
                    b'(type diamaneos_hw_video_decode_app_prop)\n', b'')})]:
            with self.subTest(rule=rule_id, change=sorted(change)):
                self.assertFalse(check(rule_id, {**good, **change}))

    @staticmethod
    def stock_shaped_codec_list():
        from diamaneos_tools import vendor_product
        def codec(name, extra=''):
            return ('        <MediaCodec name="%s" type="video/avc" >\n%s'
                    '            <Limit name="size" min="96x96" max="4096x4096" />\n'
                    '        </MediaCodec>\n' % (name, extra))
        secure = ('            <Alias name="OMX.qcom.video.decoder.%s.secure"/>\n'
                  '            <Feature name="secure-playback" required="true" />\n')
        decoders = ''.join(codec(n) + codec(n + '.low_latency', '            <Feature name="low-latency" />\n')
                           + codec(n + '.secure', secure % n.split('.')[2]) for n in vendor_product.MEDIA_HW_DECODERS)
        encoders = ''.join(codec(n) for n in vendor_product.MEDIA_ENCODERS)
        return ('<?xml version="1.0" encoding="utf-8" ?>\n<MediaCodecs>\n'
                '    <Decoders>\n        <!-- C2 decoders -->\n' + decoders + '    </Decoders>\n'
                '    <Encoders>\n' + encoders + '    </Encoders>\n</MediaCodecs>\n').encode()

    def test_media_hwdec_codec_list_rule(self):
        from diamaneos_tools import vendor_product
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        stock = self.stock_shaped_codec_list()
        good = vendor_product.media_decoder_codec_list(stock, vendor_product.MEDIA_HW_DECODERS)
        rule, name = rules['media-hwdec-codec-list'], 'VENDOR/etc/media_codecs_volcano_v1_hwdec.xml'
        self.assertEqual(('binary_count', name), (rule['type'], rule['file']))
        self.assertIn(name, rules['media-codec2-service']['paths'])
        check = lambda data: subject.rule_binary_count(rule, self.harness({name: data}))[0]
        self.assertTrue(check(good))
        for other in (stock, vendor_product.media_encoders_only_codec_list(stock)):
            self.assertFalse(check(other))
        for case, data in [
                ('a secure decoder', good.replace(
                    b'    </Decoders>', b'        <MediaCodec name="c2.qti.avc.decoder.secure" />\n    </Decoders>')),
                ('a decoder that requires secure playback', good.replace(
                    b'            <Limit name="size"',
                    b'            <Feature name="secure-playback" required="true" />\n            <Limit name="size"', 1)),
                ('a low-latency decoder', good.replace(b'"c2.qti.avc.decoder"', b'"c2.qti.avc.decoder.low_latency"')),
                ('a decoder missing', good.replace(b'"c2.qti.vp9.decoder"', b'"c2.qti.vp9.dec"')),
                ('a decoder more', good.replace(
                    b'    </Decoders>', b'        <MediaCodec name="c2.qti.av1.decoder" />\n    </Decoders>')),
                ('a second decoder section', good + b'    <Decoders>\n    </Decoders>\n'),
                ('no encoder', good.replace(b'"c2.qti.avc.encoder"', b'"c2.qti.avc.enc"'))]:
            with self.subTest(case=case):
                self.assertNotEqual(good, data)
                self.assertFalse(check(data))
        with self.assertRaises(FileNotFoundError):
            subject.rule_binary_count(rule, self.harness({'VENDOR/build.prop': b''}))

    def test_media_secdec_codec_list_rule(self):
        from diamaneos_tools import vendor_product
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        stock = self.stock_shaped_codec_list()
        good = vendor_product.media_decoder_codec_list(stock, vendor_product.MEDIA_SECURE_DECODERS)
        rule, name = rules['media-secdec-codec-list'], 'VENDOR/etc/media_codecs_volcano_v1_secdec.xml'
        self.assertEqual(('binary_count', name), (rule['type'], rule['file']))
        self.assertIn(name, rules['media-codec2-service']['paths'])
        check = lambda data: subject.rule_binary_count(rule, self.harness({name: data}))[0]
        self.assertTrue(check(good))
        for other in (stock, vendor_product.media_encoders_only_codec_list(stock),
                      vendor_product.media_decoder_codec_list(stock, vendor_product.MEDIA_HW_DECODERS)):
            self.assertFalse(check(other))
        feature = b'            <Feature name="secure-playback" required="true" />\n'
        for case, data in [
                ('a clear decoder', good.replace(
                    b'    </Decoders>', b'        <MediaCodec name="c2.qti.avc.decoder" />\n    </Decoders>')),
                ('a secure decoder open to ordinary video', good.replace(feature, b'', 1)),
                ('a secure decoder that only offers secure playback',
                 good.replace(feature, feature.replace(b' required="true"', b''), 1)),
                ('a low-latency decoder', good.replace(
                    b'    </Decoders>', b'        <MediaCodec name="c2.qti.avc.decoder.low_latency" />\n    </Decoders>')),
                ('a decoder missing', good.replace(b'"c2.qti.vp9.decoder.secure"', b'"c2.qti.vp9.dec.secure"')),
                ('a decoder more', good.replace(
                    b'    </Decoders>', b'        <MediaCodec name="c2.qti.av1.decoder.secure" />\n    </Decoders>')),
                ('no encoder', good.replace(b'"c2.qti.avc.encoder"', b'"c2.qti.avc.enc"'))]:
            with self.subTest(case=case):
                self.assertNotEqual(good, data)
                self.assertFalse(check(data))

    def test_media_alldec_codec_list_rules(self):
        from diamaneos_tools import vendor_product
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        stock = self.stock_shaped_codec_list()
        derive = vendor_product.media_decoder_codec_list
        good = derive(stock, vendor_product.MEDIA_ALL_DECODERS)
        rule, marks = rules['media-alldec-codec-list'], rules['media-alldec-secure-playback']
        name = 'VENDOR/etc/media_codecs_volcano_v1_alldec.xml'
        self.assertEqual(('binary_count', name), (rule['type'], rule['file']))
        self.assertEqual(('text', [name]), (marks['type'], marks['files']))
        self.assertIn(name, rules['media-codec2-service']['paths'])
        check = lambda data: subject.rule_binary_count(rule, self.harness({name: data}))[0]
        marked = lambda data: subject.rule_text(marks, self.harness({name: data}))[0]
        self.assertTrue(check(good))
        self.assertTrue(marked(good))
        for other in (stock, vendor_product.media_encoders_only_codec_list(stock),
                      derive(stock, vendor_product.MEDIA_HW_DECODERS), derive(stock, vendor_product.MEDIA_SECURE_DECODERS)):
            self.assertFalse(check(other))
        feature = b'            <Feature name="secure-playback" required="true" />\n'
        more = lambda codec: good.replace(b'    </Decoders>', b'        <MediaCodec name="' + codec + b'" />\n    </Decoders>')
        cases = [('a secure decoder open to ordinary video', good.replace(feature, b'', 1)),
                 ('a secure decoder that only offers secure playback',
                  good.replace(feature, feature.replace(b' required="true"', b''), 1)),
                 ('a clear decoder that requires secure playback', good.replace(
                     b'            <Limit name="size"', feature + b'            <Limit name="size"', 1)),
                 ('a clear decoder that offers secure playback', good.replace(
                     b'            <Limit name="size"',
                     b'            <Feature name="secure-playback" />\n            <Limit name="size"', 1)),
                 ('a clear decoder twice and another missing',
                  good.replace(b'"c2.qti.vp9.decoder"', b'"c2.qti.avc.decoder"')),
                 ('a secure decoder twice and another missing',
                  good.replace(b'"c2.qti.vp9.decoder.secure"', b'"c2.qti.avc.decoder.secure"')),
                 ('a low-latency decoder', more(b'c2.qti.avc.decoder.low_latency')),
                 ('a low-latency decoder in place of a clear one',
                  good.replace(b'"c2.qti.avc.decoder"', b'"c2.qti.avc.decoder.low_latency"')),
                 ('a clear decoder more', more(b'c2.qti.av1.decoder')),
                 ('a secure decoder more', more(b'c2.qti.av1.decoder.secure')),
                 ('a decoder of another kind', more(b'c2.qti.avc.decoder.tunneled')),
                 ('a decoder twice', more(b'c2.qti.avc.decoder')),
                 ('a second decoder section', good + b'    <Decoders>\n    </Decoders>\n'),
                 ('no encoder', good.replace(b'"c2.qti.avc.encoder"', b'"c2.qti.avc.enc"'))]
        cases += [('without ' + codec, good.replace(b'"%s"' % codec.encode(), b'"c2.qti.none"'))
                  for codec in vendor_product.MEDIA_ALL_DECODERS]
        for case, data in cases:
            with self.subTest(case=case):
                self.assertNotEqual(good, data)
                self.assertFalse(check(data))
        # Three marks, one of them on a clear decoder: the counts are right, the decoder is not.
        for codec in ('avc', 'hevc', 'vp9'):
            head, tail = good.split(b'"c2.qti.%s.decoder.secure"' % codec.encode())
            clear = b'<MediaCodec name="c2.qti.%s.decoder" type="video/avc" >\n' % codec.encode()
            moved = head.replace(clear, clear + feature) + b'"c2.qti.%s.decoder.secure"' % codec.encode() + tail.replace(feature, b'', 1)
            with self.subTest(case='the mark of the secure decoder on the clear one', codec=codec):
                self.assertNotEqual(good, moved)
                self.assertTrue(check(moved))
                self.assertFalse(marked(moved))
        with self.assertRaises(FileNotFoundError):
            subject.rule_binary_count(rule, self.harness({'VENDOR/build.prop': b''}))
        self.assertFalse(subject.rule_text(marks, self.harness({'VENDOR/build.prop': b''}))[0])

    def test_media_hwdec_target_spec_rule(self):
        from diamaneos_tools import vendor_product
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        stock = (b'// Qualcomm\n{\n    "Video": {\n'
                 b'        //\n        // Put below optional codecs under "OptionalCodecs" to enable it\n'
                 b'        // "c2.qti.dv.decoder",\n        // "c2.qti.dv.decoder.secure",\n'
                 b'        //\n        "OptionalCodecs": [\n        ]\n    }\n}\n')
        good = vendor_product.media_encoders_only_target_spec(stock, vendor_product.MEDIA_HW_DECODERS)
        rule, name = rules['media-hwdec-target-spec'], 'VENDOR/etc/media_volcano_v1_hwdec/video_system_specs.json'
        self.assertEqual(('binary_count', name), (rule['type'], rule['file']))
        self.assertIn(name, rules['media-codec2-service']['paths'])
        check = lambda data: subject.rule_binary_count(rule, self.harness({name: data}))[0]
        self.assertTrue(check(good))
        secure = vendor_product.media_encoders_only_target_spec(stock, vendor_product.MEDIA_SECURE_DECODERS)
        for other in (stock, vendor_product.media_encoders_only_target_spec(stock), secure):
            self.assertFalse(check(other))
        for case, data in [
                ('an optional codec', good.replace(b'"OptionalCodecs": [\n        ]',
                                                   b'"OptionalCodecs": [\n            "c2.qti.dv.decoder"\n        ]')),
                ('a secure decoder more', good.replace(b'"c2.qti.vp9.decoder"\n',
                                                       b'"c2.qti.vp9.decoder",\n                "c2.qti.vp9.decoder.secure"\n')),
                ('a decoder less', good.replace(b'                "c2.qti.avc.decoder",\n', b'')),
                ('a second codec list', good.replace(b'"codecs-available"', b'"codecs-available": {}, "codecs-available"')),
                ('no encoders', good.replace(b'"c2.qti.heic.encoder"', b'"c2.qti.heic.enc"'))]:
            with self.subTest(case=case):
                self.assertNotEqual(good, data)
                self.assertFalse(check(data))
        # The pair for protected video only: the three secure decoders and no clear one.
        rule, name = rules['media-secdec-target-spec'], 'VENDOR/etc/media_volcano_v1_secdec/video_system_specs.json'
        self.assertEqual(('binary_count', name), (rule['type'], rule['file']))
        self.assertIn(name, rules['media-codec2-service']['paths'])
        self.assertTrue(check(secure))
        for case, data in [
                ('the stock file', stock), ('encoders only', vendor_product.media_encoders_only_target_spec(stock)),
                ('the clear decoders', good),
                ('a clear decoder more', secure.replace(b'"c2.qti.vp9.decoder.secure"\n',
                                                        b'"c2.qti.vp9.decoder.secure",\n                "c2.qti.vp9.decoder"\n')),
                ('a decoder less', secure.replace(b'                "c2.qti.avc.decoder.secure",\n', b'')),
                ('an optional codec', secure.replace(b'"OptionalCodecs": [\n        ]',
                                                     b'"OptionalCodecs": [\n            "c2.qti.dv.decoder.secure"\n        ]'))]:
            with self.subTest(case=case):
                self.assertNotEqual(secure, data)
                self.assertFalse(check(data))

        # The pair for protected video next to other video: all six.
        clear, both = good, vendor_product.media_encoders_only_target_spec(stock, vendor_product.MEDIA_ALL_DECODERS)
        rule, name = rules['media-alldec-target-spec'], 'VENDOR/etc/media_volcano_v1_alldec/video_system_specs.json'
        self.assertEqual(('binary_count', name), (rule['type'], rule['file']))
        self.assertIn(name, rules['media-codec2-service']['paths'])
        self.assertTrue(check(both))
        cases = [('the stock file', stock), ('encoders only', vendor_product.media_encoders_only_target_spec(stock)),
                 ('the clear decoders', clear), ('the secure decoders', secure),
                 ('a decoder more', both.replace(b'"c2.qti.vp9.decoder.secure"\n',
                                                 b'"c2.qti.vp9.decoder.secure",\n                "c2.qti.av1.decoder"\n')),
                 ('a second codec list', both.replace(b'"codecs-available"', b'"codecs-available": {}, "codecs-available"')),
                 ('no encoders', both.replace(b'"c2.qti.heic.encoder"', b'"c2.qti.heic.enc"')),
                 ('an optional codec', both.replace(b'"OptionalCodecs": [\n        ]',
                                                    b'"OptionalCodecs": [\n            "c2.qti.dv.decoder"\n        ]'))]
        cases += [('without ' + codec, both.replace(b'"%s"' % codec.encode(), b'"c2.qti.none"'))
                  for codec in vendor_product.MEDIA_ALL_DECODERS]
        for case, data in cases:
            with self.subTest(case=case):
                self.assertNotEqual(both, data)
                self.assertFalse(check(data))
        for other in ('media-hwdec-target-spec', 'media-secdec-target-spec'):
            rule = rules[other]
            self.assertFalse(subject.rule_binary_count(rule, self.harness({rule['file']: both}))[0])

    def test_media_secure_buffer_node_rules(self):
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        node, name = rules['media-secure-buffer-node'], 'VENDOR/etc/ueventd.rc'
        self.assertEqual([name], node['files'])
        subsystem = 'subsystem mem_buf_vm\n    devname uevent_devpath\n    dirname /dev/mem_buf_vm\n'
        line = '/dev/mem_buf_vm/qcom,cp_bitstream 0440 root drmrpc\n'
        driver = '/dev/membuf               0660   system     system\n'
        good = ('firmware_directories /vendor/firmware_mnt/image/\n\n' + subsystem + '\n' + line + driver +
                '/dev/dma_heap/qcom,*      0444   system     system\n'
                '/dev/smcinvoke            0660   system     drmrpc\n')
        check = lambda text: subject.rule_text(node, self.harness({name: text.encode()}))[0]
        self.assertTrue(check(good))
        for case, text in [
                ('no place for the VM nodes', good.replace(subsystem, '')),
                ('the VM nodes directly in /dev', good.replace('    dirname /dev/mem_buf_vm\n', '')),
                ('no group for the bitstream node', good.replace(line, '')),
                ('the bitstream node for the codec service', good.replace(' 0440 root ', ' 0440 mediacodec ')),
                ('the bitstream node open to all', good.replace(' 0440 ', ' 0444 ')),
                ('the bitstream node writable', good.replace(' 0440 ', ' 0660 ')),
                ('a second line for it', good + '/dev/mem_buf_vm/qcom,cp_bitstream 0444 system system\n'),
                ('another VM node', good + '/dev/mem_buf_vm/qcom,cp_pixel 0440 root drmrpc\n'),
                ('every VM node, as stock', good + '/dev/mem_buf_vm/*         0444   system     system\n'),
                ('the node directly in /dev', good + '/dev/qcom,cp_bitstream 0444 system system\n'),
                ('no rule for the driver', good.replace(driver, '')),
                ('the driver open to all, as stock', good.replace(driver, driver.replace('0660', '0664'))),
                ('a second line for the driver', good + driver.replace('0660', '0666'))]:
            with self.subTest(case=case):
                self.assertFalse(check(text))
        users = rules['media-secure-buffer-node-users']
        self.assertEqual(('vendor_vm_cp_bitstream_device', 'chr_file', [], {'hal_drm_widevine': {'chr_file': ['open', 'read']}}),
                         (users['target'], users['cls'], users['allowed'], users['permission_exceptions']))
        vendor = 'VENDOR/etc/selinux/vendor_sepolicy.cil'
        use = '(chr_file (ioctl read getattr lock map open watch watch_reads))'
        cil = ('(type vendor_vm_cp_bitstream_device)\n(type vendor_vm_cp_pixel_device)\n(type mediacodec)\n'
               '(type hal_drm_widevine)\n(type hal_drm_clearkey_aidl)\n(type hal_graphics_composer_default)\n'
               '(typeattributeset hal_drm_server (hal_drm_clearkey_aidl hal_drm_widevine))\n'
               '(typeattributeset dev_type (vendor_vm_cp_bitstream_device vendor_vm_cp_pixel_device))\n'
               f'(allow hal_graphics_composer_default vendor_vm_cp_pixel_device {use})\n'
               '(allow hal_drm_widevine vendor_vm_cp_bitstream_device (chr_file (read open)))\n'
               '(allow init dev_type (chr_file (getattr setattr relabelto)))\n')
        empty = {'SYSTEM/etc/selinux/plat_sepolicy.cil': b'(type init)\n', 'SYSTEM_EXT/etc/selinux/system_ext_sepolicy.cil': b'',
                 'PRODUCT/etc/selinux/product_sepolicy.cil': b'', 'VENDOR/etc/selinux/plat_pub_versioned.cil': b'',
                 'ODM/etc/selinux/odm_sepolicy.cil': b''}
        allowed = lambda text: subject.rule_sepolicy_sources(users, self.harness({**empty, vendor: text.encode()}))[0]
        self.assertTrue(allowed(cil))
        for case, extra in [
                ('the codec service', f'(allow mediacodec vendor_vm_cp_bitstream_device {use})\n'),
                ('the composer', f'(allow hal_graphics_composer_default vendor_vm_cp_bitstream_device {use})\n'),
                ('more than open and read', f'(allow hal_drm_widevine vendor_vm_cp_bitstream_device {use})\n'),
                ('ClearKey', '(allow hal_drm_clearkey_aidl vendor_vm_cp_bitstream_device (chr_file (open)))\n'),
                ('every DRM HAL', f'(allow hal_drm_server vendor_vm_cp_bitstream_device {use})\n'),
                ('every device node', '(allow hal_graphics_composer_default dev_type (chr_file (read open)))\n')]:
            with self.subTest(case=case):
                self.assertFalse(allowed(cil + extra))
        self.assertFalse(allowed(cil.replace('(type vendor_vm_cp_bitstream_device)\n', '')))


ANDROID_NS = 'http://schemas.android.com/apk/res/android'


def manifest_dump(package, uses=(), defines=None, split=None):
    """aapt2 dump xmltree output of a manifest: uses-permission entries as names or (name,
    {attribute: value}), defined permissions as {name: protectionLevel}."""
    lines = [f'N: android={ANDROID_NS} (line=2)', '  E: manifest (line=2)',
             f'    A: package="{package}" (Raw: "{package}")']
    if split:
        lines.append(f'    A: split="{split}" (Raw: "{split}")')
    for name, level in (defines or {}).items():
        lines += ['      E: permission (line=5)', f'        A: {ANDROID_NS}:name(0x01010003)="{name}" (Raw: "{name}")',
                  f'        A: {ANDROID_NS}:protectionLevel(0x01010009)=0x{level:08x}']
    for entry in uses:
        name, attrs = (entry, {}) if isinstance(entry, str) else entry
        lines += ['      E: uses-permission (line=9)', f'        A: {ANDROID_NS}:name(0x01010003)="{name}" (Raw: "{name}")']
        lines += [f'        A: {ANDROID_NS}:{key}(0x01010271)={value}' for key, value in attrs.items()]
    return '\n'.join(lines) + '\n'


def privapp_xml(package, *permissions, deny=(), root='permissions'):
    entries = ''.join(f'<permission name="{p}"/>' for p in permissions)
    entries += ''.join(f'<deny-permission name="{p}"/>' for p in deny)
    return f'<?xml version="1.0" encoding="utf-8"?><{root}><privapp-permissions package="{package}">{entries}' \
           f'</privapp-permissions></{root}>'.encode()


class PrivappPermissionTests(unittest.TestCase):
    PRECISE = 'android.permission.READ_PRECISE_PHONE_STATE'
    OBSERVER = 'SYSTEM_EXT/priv-app/DiamaneOSWlanObserver/DiamaneOSWlanObserver.apk'
    RULE = {'platform': 'SYSTEM/framework/framework-res.apk'}

    def setUp(self):
        temp = tempfile.TemporaryDirectory(); self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.manifests = {'framework-res.apk': manifest_dump('android', [self.PRECISE], {
            'android.permission.ACCESS_NETWORK_STATE': 0x0, self.PRECISE: 0x12,
            'android.permission.READ_PRIVILEGED_PHONE_STATE': 0x04000012, 'android.permission.SIGNATURE_ONLY': 0x2,
            'android.permission.OLD_SIGNATURE_OR_SYSTEM': 0x3, 'android.permission.INTERNAL_PRIVILEGED': 0x14,
            'android.permission.DANGEROUS_PRIVILEGED': 0x11})}
        # Today's boot loop: the platform-signed observer asks for a signature|privileged permission.
        self.manifests['DiamaneOSWlanObserver.apk'] = manifest_dump(
            'de.diamaneos.wlanobserver', ['android.permission.ACCESS_NETWORK_STATE', self.PRECISE])

    def check(self, members, enforce=b'enforce'):
        files = {'SYSTEM/build.prop': b'ro.build.version.sdk=37\nro.build.version.codename=REL\n'
                                      b'ro.control_privapp_permissions=' + enforce + b'\n',
                 'SYSTEM/framework/framework-res.apk': b'apk', self.OBSERVER: b'apk'}
        files.update(members)
        tools = FakeTools({('aapt2', 'xmltree'): lambda args: self.manifests[Path(str(args[-1])).name]})
        v = Harness(self.root, {k: v for k, v in files.items() if v is not None}, tools=tools)
        self.addCleanup(v.tf.close)
        return subject.rule_privapp_permissions(self.RULE, v)

    def test_missing_entry_fails_with_package_permission_and_partition(self):
        ok, detail = self.check({'SYSTEM_EXT/etc/permissions/privapp-permissions-de.diamaneos.wlanobserver.xml':
                                 privapp_xml('de.diamaneos.wlanobserver', 'android.permission.MODIFY_PHONE_STATE')})
        self.assertFalse(ok)
        self.assertEqual(f'de.diamaneos.wlanobserver ({self.OBSERVER}) requests {self.PRECISE} without a system_ext '
                         'privapp-permissions entry', detail)

    def test_entries_on_the_app_partition_pass(self):
        allow = privapp_xml('de.diamaneos.wlanobserver', self.PRECISE)
        for path, data in (('SYSTEM_EXT/etc/permissions/a.xml', allow), ('SYSTEM_EXT/etc/sysconfig/a.xml', allow),
                           ('SYSTEM_EXT/etc/permissions/a.xml', privapp_xml('de.diamaneos.wlanobserver', deny=[self.PRECISE])),
                           ('SYSTEM_EXT/etc/permissions/a.xml', privapp_xml('de.diamaneos.wlanobserver', self.PRECISE,
                                                                            root='config'))):
            with self.subTest(path=path, data=data):
                ok, detail = self.check({path: data})
                self.assertTrue(ok, detail)
                self.assertEqual('privileged apps: 1, allowlisted requests: 1', detail)

    def test_entries_elsewhere_do_not_count(self):
        allow = privapp_xml('de.diamaneos.wlanobserver', self.PRECISE)
        for path, data in (('SYSTEM/etc/permissions/a.xml', allow), ('PRODUCT/etc/permissions/a.xml', allow),
                           ('VENDOR/etc/permissions/a.xml', allow), ('SYSTEM_EXT/etc/permissions/sku_a/a.xml', allow),
                           ('SYSTEM_EXT/etc/a.xml', allow), ('SYSTEM_EXT/etc/permissions/a.txt', allow),
                           ('SYSTEM_EXT/etc/permissions/a.xml', privapp_xml('de.diamaneos.wlanobserver', self.PRECISE, root='other')),
                           ('SYSTEM_EXT/etc/permissions/a.xml', privapp_xml('de.diamaneos.other', self.PRECISE))):
            with self.subTest(path=path, data=data):
                self.assertFalse(self.check({path: data})[0])

    def test_vendor_and_odm_share_one_allowlist(self):
        self.manifests['IWlanService.apk'] = manifest_dump('com.google.android.iwlan', [self.PRECISE])
        allow = privapp_xml('de.diamaneos.wlanobserver', self.PRECISE)
        for app in ('VENDOR/priv-app/IWlanService/IWlanService.apk', 'ODM/priv-app/IWlanService/IWlanService.apk'):
            for path, ok in (('ODM/etc/permissions/a.xml', True), ('VENDOR/etc/sysconfig/a.xml', True),
                             ('SYSTEM/etc/permissions/a.xml', False)):
                with self.subTest(app=app, path=path):
                    members = {app: b'apk', 'SYSTEM_EXT/etc/permissions/b.xml': allow,
                               path: privapp_xml('com.google.android.iwlan', self.PRECISE)}
                    self.assertEqual(ok, self.check(members)[0])

    def test_only_privileged_platform_permissions_need_entries(self):
        allow = {'SYSTEM_EXT/etc/permissions/a.xml': privapp_xml('de.diamaneos.wlanobserver', self.PRECISE)}
        for permission, ok in (('android.permission.SIGNATURE_ONLY', True), ('android.permission.DANGEROUS_PRIVILEGED', True),
                               ('de.diamaneos.permission.OWN', True), ('android.permission.OLD_SIGNATURE_OR_SYSTEM', False),
                               ('android.permission.INTERNAL_PRIVILEGED', False),
                               ('android.permission.READ_PRIVILEGED_PHONE_STATE', False),
                               (('android.permission.INTERNAL_PRIVILEGED', {'maxSdkVersion': 36}), True),
                               (('android.permission.INTERNAL_PRIVILEGED', {'maxSdkVersion': 37}), False),
                               (('android.permission.INTERNAL_PRIVILEGED', {'minSdkVersion': 38}), True)):
            with self.subTest(permission=permission):
                self.manifests['DiamaneOSWlanObserver.apk'] = manifest_dump('de.diamaneos.wlanobserver',
                                                                            [self.PRECISE, permission])
                self.assertEqual(ok, self.check(allow)[0])

    def test_platform_package_and_splits_are_exempt_and_other_folders_are_not_privileged(self):
        self.manifests['split.apk'] = manifest_dump('de.diamaneos.wlanobserver', [self.PRECISE], split='config.en')
        self.manifests['Plain.apk'] = manifest_dump('de.diamaneos.plain', [self.PRECISE])
        members = {self.OBSERVER: None, 'SYSTEM_EXT/priv-app/DiamaneOSWlanObserver/split.apk': b'apk',
                   'SYSTEM_EXT/app/Plain/Plain.apk': b'apk', 'SYSTEM_EXT/priv-app/Plain/sub/Plain.apk': b'apk'}
        self.assertEqual((True, 'privileged apps: 0, allowlisted requests: 0'), self.check(members))
        ok, detail = self.check({'PRODUCT/priv-app/Plain.apk': b'apk', self.OBSERVER: None})
        self.assertIn('de.diamaneos.plain (PRODUCT/priv-app/Plain.apk) requests', detail)

    def test_enforcement_follows_the_last_build_prop(self):
        self.assertTrue(self.check({}, enforce=b'log')[0])
        self.assertTrue(self.check({}, enforce=b'')[0])
        self.assertFalse(self.check({'PRODUCT/etc/build.prop': b'ro.control_privapp_permissions=enforce\n'},
                                    enforce=b'log')[0])
        self.assertTrue(self.check({'PRODUCT/etc/build.prop': b'ro.control_privapp_permissions=disable\n'})[0])

    def test_a_platform_without_privileged_permissions_fails(self):
        self.manifests['framework-res.apk'] = manifest_dump('android')
        self.assertEqual((False, 'SYSTEM/framework/framework-res.apk defines no privileged permission'), self.check({}))

    def test_the_committed_rule_checks_framework_res(self):
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        rule = rules['privapp-permissions-allowlisted']
        self.assertEqual(('privapp_permissions', self.RULE['platform']), (rule['type'], rule['platform']))
        self.assertNotIn('variants', rule)
        self.assertNotIn('official', rule)


class ParserTests(unittest.TestCase):
    def test_boot_header_os_field_and_kernel(self):
        header = bytearray(4096)
        header[:8] = b'ANDROID!'
        struct.pack_into('<IIII', header, 8, 5, 0, 0x220001a9, 4096)
        struct.pack_into('<I', header, 40, 4)
        image = bytes(header) + b'KERNEL' + bytes(10)
        parsed = subject.boot_header(image)
        self.assertEqual((4, 0x220001a9), (parsed['header_version'], parsed['os_version_field']))
        self.assertEqual(b'KERNE', subject.boot_kernel(image))

    def test_avb_footer_and_chain_parsing(self):
        payload = b'dtbo payload'
        footer = b'AVBf' + bytes(8) + struct.pack('>Q', len(payload)) + bytes(44)
        self.assertEqual(payload, subject.avb_payload(payload + bytes(20) + footer))
        info = ('    Chain Partition descriptor:\n      Partition Name:          boot\n'
                '      Rollback Index Location: 30\n      Public key (sha1):       x\n      Flags:                   0\n'
                '    Chain Partition descriptor:\n      Partition Name:          recovery\n'
                '      Rollback Index Location: 28\n      Flags:                   0\n')
        self.assertEqual({'boot': (30, 0), 'recovery': (28, 0)}, subject.avb_chains(info))

    def test_avb_hashtree_algorithms(self):
        def tree(name, algorithm):
            return ('    Hashtree descriptor:\n      Version of dm-verity:  1\n      Image Size:            4096 bytes\n'
                    f'      Hash Algorithm:        {algorithm}\n      Partition Name:        {name}\n'
                    '      Salt:                  00\n      Root Digest:           00\n      Flags:                 0\n')
        info = ('Descriptors:\n    Chain Partition descriptor:\n      Partition Name:          boot\n'
                '      Rollback Index Location: 3\n      Flags:                   0\n'
                "    Prop: com.android.build.vendor.os_version -> '17'\n"
                '    Hash descriptor:\n      Hash Algorithm:        sha256\n      Partition Name:        dtbo\n'
                + tree('vendor', 'sha1') + tree('odm', 'sha256'))
        self.assertEqual({'vendor': 'sha1', 'odm': 'sha256'}, subject.avb_hashtrees(info))

    def test_sparse_expansion(self):
        block = 4096
        body = b'A' * block
        chunks = [struct.pack('<HHII', 0xCAC1, 0, 1, 12 + block) + body,
                  struct.pack('<HHII', 0xCAC3, 0, 2, 12),
                  struct.pack('<HHII', 0xCAC2, 0, 1, 16) + b'BBBB']
        image = struct.pack('<IHHHHIIII', subject.SPARSE_MAGIC, 1, 0, 28, 12, block, 4, 3, 0) + b''.join(chunks)
        raw = subject.sparse_to_raw(image)
        self.assertEqual(4 * block, len(raw))
        self.assertEqual(body + bytes(2 * block) + b'B' * block, raw)
        self.assertEqual(raw[:block + 10], subject.sparse_to_raw(image, limit=block + 10))
        self.assertEqual(raw[:3 * block + 6], subject.sparse_to_raw(image, limit=3 * block + 6))

    def test_sparse_expansion_stops_at_the_limit_and_checks_chunk_sizes(self):
        import tracemalloc
        block = 4096
        header = lambda chunks: struct.pack('<IHHHHIIII', subject.SPARSE_MAGIC, 1, 0, 28, 12, block,
                                            16384, chunks, 0)
        # 40 bytes that declare 64 MiB (any size would do, and this one stays safe to run if the
        # bound breaks). A header check reads 4096 bytes of it.
        for chunk in (struct.pack('<HHII', 0xCAC3, 0, 16384, 12),
                      struct.pack('<HHII', 0xCAC2, 0, 16384, 16) + b'FILL'):
            image = header(1) + chunk
            tracemalloc.start()
            try:
                raw = subject.sparse_to_raw(image, limit=4096)
                peak = tracemalloc.get_traced_memory()[1]
            finally:
                tracemalloc.stop()
            self.assertEqual(4096, len(raw))
            self.assertLess(peak, 1024 * 1024)
        bad = {'zero block size': struct.pack('<IHHHHIIII', subject.SPARSE_MAGIC, 1, 0, 28, 12, 0, 1, 1, 0)
                                  + struct.pack('<HHII', 0xCAC3, 0, 1, 12),
               'truncated chunk': header(1) + struct.pack('<HHII', 0xCAC1, 0, 1, 12 + block) + b'A' * 10,
               'raw size': header(1) + struct.pack('<HHII', 0xCAC1, 0, 2, 12 + block) + b'A' * block,
               'fill size': header(1) + struct.pack('<HHII', 0xCAC2, 0, 1, 20) + b'FILLFILL',
               'unknown chunk': header(1) + struct.pack('<HHII', 0xCAC9, 0, 1, 12),
               'missing chunk': header(2) + struct.pack('<HHII', 0xCAC3, 0, 1, 12)}
        for name, image in bad.items():
            with self.subTest(name), self.assertRaises((ValueError, struct.error)):
                subject.sparse_to_raw(image, limit=2 * block)

    def test_device_tree_and_super_tables_stay_inside_the_image(self):
        import signal

        def timeout(*_):
            raise TimeoutError('parser still running')
        dtbo = b'\xd7\xb7\xab\x1e' + bytes(8) + struct.pack('>III', 0, 0xffffffff, 32) + bytes(24)
        metadata = bytearray(subject.LP_GEOMETRY_SIZE + 512)
        struct.pack_into('<I', metadata, 0, subject.LP_GEOMETRY_MAGIC)
        struct.pack_into('<I', metadata, subject.LP_GEOMETRY_SIZE, subject.LP_HEADER_MAGIC)
        struct.pack_into('<12I', metadata, subject.LP_GEOMETRY_SIZE + 80, 0, 0xffffffff, 0, *bytes(9))
        previous = signal.signal(signal.SIGALRM, timeout)
        self.addCleanup(signal.signal, signal.SIGALRM, previous)
        for parser, image in ((subject.device_trees, dtbo), (subject.super_metadata, bytes(metadata))):
            with self.subTest(parser.__name__):
                signal.alarm(5)
                try:
                    with self.assertRaises(ValueError):
                        parser(image)
                finally:
                    signal.alarm(0)

    def test_unbalanced_device_tree_and_vendor_boot_page_size_0_fail_the_check(self):
        # An end-node token with no open node, then the end token.
        body = struct.pack('>II', 2, 9)
        blob = struct.pack('>IIIIIIIIII', 0xD00DFEED, 40 + len(body), 40, 40 + len(body), 40, 17, 16, 0, 0,
                           len(body)) + body
        for parser in (subject.parse_dtb, subject.device_trees):
            with self.subTest(parser.__name__), self.assertRaises(ValueError):
                parser(blob)
        image = bytearray(4096)
        image[:8] = b'VNDRBOOT'
        struct.pack_into('<I', image, 24, 100)
        with self.assertRaises(ValueError):
            subject.vendor_boot_parts(bytes(image))

    def test_tool_scratch_and_tmpdir_stay_in_the_workspace(self):
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp) / 'ws/work/tmp'
            tools = subject.Tools(Path(temp) / 'bin', Path(temp) / 'src', work)
            with tools.scratch() as scratch:
                self.assertTrue(Path(scratch).is_relative_to(work))
            self.assertEqual(str(work), tools.environment()['TMPDIR'])

    def test_board_lists(self):
        text = 'BOARD_VENDOR_KERNEL_MODULES := a/x.ko b/y.ko\nBOARD_SYSTEM_KERNEL_MODULES := z.ko\n'
        self.assertEqual({'BOARD_VENDOR_KERNEL_MODULES': ['x.ko', 'y.ko'], 'BOARD_SYSTEM_KERNEL_MODULES': ['z.ko']},
                         subject.board_lists(text))


class GenericCheckTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(); self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def harness(self, members, **kw):
        h = Harness(self.root, members, **kw)
        self.addCleanup(h.tf.close)
        return h

    def test_permissive_domains_follow_the_variant(self):
        members = {'VENDOR/etc/selinux/vendor_sepolicy.cil': b'(typepermissive su)\n'}
        self.assertTrue(subject.check_permissive(self.harness(members, variant='userdebug'))[0])
        self.assertFalse(subject.check_permissive(self.harness(members, variant='user'))[0])
        self.assertFalse(subject.check_permissive(self.harness({'SYSTEM/build.prop': b''}, variant='user'))[0])

    def test_selinux_policy_requires_split_and_precompiled_files(self):
        full = {
            'SYSTEM/etc/selinux/plat_sepolicy.cil': b'(type a)\n',
            'SYSTEM_EXT/etc/selinux/system_ext_sepolicy.cil': b'(type b)\n',
            'PRODUCT/etc/selinux/product_sepolicy.cil': b'(type c)\n',
            'VENDOR/etc/selinux/vendor_sepolicy.cil': b'(type d)\n',
            'VENDOR/etc/selinux/vendor_file_contexts': b'/vendor u:object_r:vendor_file:s0\n',
            'ODM/etc/selinux/precompiled_sepolicy': b'SEPOLICY',
            'ODM/etc/selinux/precompiled_sepolicy.plat_sepolicy_and_mapping.sha256': b'aa',
            'ODM/etc/selinux/precompiled_sepolicy.system_ext_sepolicy_and_mapping.sha256': b'bb',
            'ODM/etc/selinux/precompiled_sepolicy.product_sepolicy_and_mapping.sha256': b'cc',
        }
        self.assertTrue(subject.check_selinux_policy(self.harness(full))[0])
        no_odm_sepolicy = {k: v for k, v in full.items() if not k.startswith('ODM/etc/selinux/')}
        no_odm_sepolicy['ODM/etc/build.prop'] = b'ro.odm.build.id=1\n'
        ok, detail = subject.check_selinux_policy(self.harness(no_odm_sepolicy))
        self.assertFalse(ok)
        self.assertIn('ODM/etc/selinux/precompiled_sepolicy', detail)
        empty_policy = dict(full, **{'ODM/etc/selinux/precompiled_sepolicy': b''})
        self.assertFalse(subject.check_selinux_policy(self.harness(empty_policy))[0])
        no_vendor = {k: v for k, v in full.items() if k != 'VENDOR/etc/selinux/vendor_sepolicy.cil'}
        ok, detail = subject.check_selinux_policy(self.harness(no_vendor))
        self.assertFalse(ok)
        self.assertIn('VENDOR/etc/selinux/vendor_sepolicy.cil', detail)

    def test_only_the_aosp_adb_keys_link_is_allowed(self):
        link = {'ROOT/adb_keys': '/product/etc/security/adb_keys'}
        self.assertTrue(subject.check_adb_keys(self.harness({'SYSTEM/build.prop': b''}, symlinks=link))[0])
        self.assertFalse(subject.check_adb_keys(self.harness({'PRODUCT/etc/security/adb_keys': b'key'}))[0])

    def kernel_argument_set(self, bootconfig=b'androidboot.hardware=qcom\n', **changed):
        """An image set whose kernel arguments are clean, but for the named parts."""
        for name in ('boot', 'init_boot', 'recovery'):
            header = bytearray(4096)
            header[:8] = b'ANDROID!'
            struct.pack_into('<I', header, 40, 4)
            header[44:44 + len(changed.get(name, b''))] = changed.get(name, b'')
            (self.root / f'{name}.img').write_bytes(bytes(header))
        tuning = b'loglevel=6 kasan=off swiotlb=noforce cgroup.memory=nokmem,nosocket\0'
        trees = [dtb({'/': {}, '/chosen': {'bootargs': tuning}}),
                 dtb({'/': {}, '/chosen': {'bootargs': changed.get('tree', tuning)}})]
        ramdisk = b'r' * 5000
        header = bytearray(4096)
        header[:8] = b'VNDRBOOT'
        struct.pack_into('<III', header, 8, 4, 4096, 0)
        struct.pack_into('<I', header, 24, len(ramdisk))
        cmdline = changed.get('vendor_boot', b'bootconfig')
        header[28:28 + len(cmdline)] = cmdline
        struct.pack_into('<II', header, 2096, 2128, sum(map(len, trees)))
        (self.root / 'vendor_boot.img').write_bytes(bytes(header) + ramdisk.ljust(8192, b'\0') + b''.join(trees))
        overlay = dtb({'/': {}, '/fragment@0': {}, '/fragment@0/__overlay__': changed.get('overlay', {})})
        table = struct.pack('>8I', 0xD7B7AB1E, 64 + len(overlay), 32, 32, 1, 32, 4096, 0)
        table += struct.pack('>8I', len(overlay), 64, 0, 0, 0, 0, 0, 0) + overlay
        footer = b'AVBf' + bytes(8) + struct.pack('>Q', len(table)) + bytes(44)
        (self.root / 'dtbo.img').write_bytes(table + bytes(12) + footer)
        return self.harness({'VENDOR_BOOT/vendor_bootconfig': bootconfig})

    def test_kernel_arguments_are_refused_wherever_they_are_set(self):
        self.assertEqual((True, ''), subject.check_kernel_arguments(self.kernel_argument_set()))
        cases = {'tree': (b'loglevel=6 kpti=0 ftrace_dump_on_oops\0', 'kpti=0 in device tree 1'),
                 'overlay': ({'bootargs': b'nokaslr\0'}, 'nokaslr in overlay 0'),
                 'vendor_boot': (b'bootconfig mitigations=off', 'mitigations=off in vendor_boot.img'),
                 'recovery': (b'enforcing=0', 'enforcing=0 in recovery.img')}
        for part, (value, expected) in cases.items():
            ok, detail = subject.check_kernel_arguments(self.kernel_argument_set(**{part: value}))
            self.assertFalse(ok, part)
            self.assertIn(expected, detail)
        ok, detail = subject.check_kernel_arguments(self.kernel_argument_set(bootconfig=b'kernel.loglevel = 7\n'))
        self.assertEqual((False, 'kernel.loglevel = 7 in vendor bootconfig'), (ok, detail))

    def test_forbidden_kernel_arguments_are_names(self):
        # Arguments are matched by name. An entry with a value or a space would never match.
        names = json.loads((ROOT / 'config/fp6-build.json').read_text())['kernel_arguments']['forbidden']
        self.assertEqual(len(names), len(set(names)))
        for name in names:
            self.assertRegex(name, r'^[a-z0-9_.]+$')

    def test_test_keys_marking(self):
        prop = b'ro.build.tags=test-keys\nro.build.fingerprint=Fairphone/FP6/FP6:17/X/test.1:user/test-keys\n'
        members = {name: prop for name in ('SYSTEM/build.prop', 'SYSTEM_EXT/etc/build.prop',
                                          'PRODUCT/etc/build.prop', 'VENDOR/build.prop')}
        self.assertTrue(subject.check_test_keys(self.harness(members))[0])
        members['VENDOR/build.prop'] = prop.replace(b'test-keys', b'release-keys')
        self.assertFalse(subject.check_test_keys(self.harness(members))[0])

    def test_build_identity_matches_the_record(self):
        record = {'build_datetime': 1700000000, 'build_id': '20261106-user-1', 'build_number': '2026110600'}
        good = b'ro.build.date.utc=1700000000\nro.build.fingerprint=Fairphone/FP6/FP6:17/X1/2026110600:user/test-keys\n'
        members = {'SYSTEM/build.prop': good, 'VENDOR/build.prop': good.replace(b'ro.build', b'ro.vendor.build')}
        self.assertEqual((True, ''), subject.check_build_identity(self.harness(members, record=record)))
        members['PRODUCT/etc/build.prop'] = b'ro.product.build.date.utc=1690000000\n'
        ok, detail = subject.check_build_identity(self.harness(members, record=record))
        self.assertFalse(ok)
        self.assertIn('PRODUCT/etc/build.prop: ro.product.build.date.utc is 1690000000', detail)
        members['PRODUCT/etc/build.prop'] = good.replace(b'2026110600', b'2026110500')
        self.assertIn('does not name 2026110600', subject.check_build_identity(self.harness(members, record=record))[1])

    def test_boot_header_check_names_the_upstream_finding(self):
        v = self.harness({}, tools=FakeTools({('avbtool',): lambda args: 'Prop: com.android.build.boot.os_version -> 17\n'
                                                                        'Prop: com.android.build.init_boot.os_version -> 17'}))
        for name in ('boot', 'init_boot', 'recovery'):
            header = bytearray(4096)
            header[:8] = b'ANDROID!'
            struct.pack_into('<I', header, 40, 4)
            (self.root / f'{name}.img').write_bytes(bytes(header))
        self.assertTrue(subject.check_boot_headers(v)[0])
        header = bytearray((self.root / 'boot.img').read_bytes())
        struct.pack_into('<I', header, 16, 0x220001a9)
        (self.root / 'boot.img').write_bytes(bytes(header))
        ok, detail = subject.check_boot_headers(v)
        self.assertFalse(ok)
        self.assertIn('release tools', detail)


    def test_avb_check_requires_sha256_hashtrees(self):
        def tree(name, algorithm):
            return (f'    Hashtree descriptor:\n      Hash Algorithm:        {algorithm}\n'
                    f'      Partition Name:        {name}\n')
        chains = ''.join(f'    Chain Partition descriptor:\n      Partition Name:          {name}\n'
                         f'      Rollback Index Location: {location}\n      Flags:                   0\n'
                         for name, location in (('recovery', 28), ('vbmeta_system', 29), ('boot', 30), ('init_boot', 31)))
        system = ['system', 'system_ext', 'product']

        def outputs(algorithm, vendor=('vendor', 'odm', 'vendor_dlkm', 'system_dlkm'), index=0, location=0, chain=0):
            def avbtool(args):
                if args[0] == 'verify_image':
                    return ''
                image = Path(args[-1]).stem
                if image != 'vbmeta':
                    descriptors = ('    Hash descriptor:\n      Partition Name:        pvmfw\n'
                                   + ''.join(tree(n, algorithm.get(n, 'sha256')) for n in system)
                                   if image == 'vbmeta_system' else '')
                    return f'Rollback Index:           {chain}\nDescriptors:\n' + descriptors
                header = f'Rollback Index:           {index}\nRollback Index Location:  {location}\nDescriptors:\n'
                return header + chains + ''.join(tree(n, algorithm.get(n, 'sha256')) for n in vendor)
            return FakeTools({('avbtool',): avbtool})

        def check(tools, record=None):
            v = self.harness({}, tools=tools, record=record)
            v.src = self.root
            return subject.check_avb(v)
        self.assertEqual((True, ''), check(outputs({})))
        ok, detail = check(outputs({'vendor': 'sha1'}))
        self.assertFalse(ok)
        self.assertIn('vendor (sha1)', detail)
        ok, detail = check(outputs({}, vendor=('vendor', 'odm', 'vendor_dlkm')))
        self.assertFalse(ok)
        self.assertIn('hashtrees for', detail)
        ok, detail = check(outputs({}, location=1))
        self.assertFalse(ok)
        self.assertIn('rollback index location 0', detail)

    def test_avb_check_requires_rollback_indexes_on_lockable_builds(self):
        chains = ''.join(f'    Chain Partition descriptor:\n      Partition Name:          {name}\n'
                         f'      Rollback Index Location: {location}\n      Flags:                   0\n'
                         for name, location in (('recovery', 28), ('vbmeta_system', 29), ('boot', 30), ('init_boot', 31)))
        trees = ''.join(f'    Hashtree descriptor:\n      Hash Algorithm:        sha256\n      Partition Name:        {n}\n'
                        for n in ('vendor', 'odm', 'vendor_dlkm', 'system_dlkm'))
        system = '    Hash descriptor:\n      Partition Name:        pvmfw\n' + ''.join(
            f'    Hashtree descriptor:\n      Hash Algorithm:        sha256\n      Partition Name:        {n}\n'
            for n in ('system', 'system_ext', 'product'))

        def check(record, **indexes):
            def avbtool(args):
                if args[0] == 'verify_image':
                    return ''
                image = Path(args[-1]).stem
                header = f'Rollback Index:           {indexes.get(image, 1791158400)}\n'
                if image == 'vbmeta':
                    return header + 'Rollback Index Location:  0\nDescriptors:\n' + chains + trees
                return header + 'Descriptors:\n' + (system if image == 'vbmeta_system' else '')
            v = self.harness({}, tools=FakeTools({('avbtool',): avbtool}), record=record)
            v.src = self.root
            return subject.check_avb(v)
        for record in ({'official': True}, {'signing': 'release-keys'}):
            self.assertEqual((True, ''), check(record))
            for name in ('vbmeta', 'recovery', 'boot', 'init_boot', 'vbmeta_system'):
                with self.subTest(record=record, image=name):
                    self.assertEqual((False, 'no rollback index above 0 on ' + name), check(record, **{name: 0}))
        # A development build that is never locked may keep stock's values.
        self.assertEqual((True, ''), check({'official': False}, vbmeta=0, recovery=1))
        # The public test key a test build carries is the one vbmeta.img embeds.
        from tests.build.test_image_package import vbmeta_image
        (self.root / 'vbmeta.img').write_bytes(vbmeta_image(b'test key'))
        test = {'official': False, 'avb_custom_key': {'file': 'avb_pkmd.bin'}}
        for key, result in ((b'test key', (True, '')),
                            (b'other key', (False, 'avb_pkmd.bin is not the key that signs vbmeta.img'))):
            (self.root / 'avb_pkmd.bin').write_bytes(key)
            self.assertEqual(result, check(test, vbmeta=0))

    def test_kernel_binding(self):
        kernel = self.root / 'kernel'
        (kernel / 'dtbs').mkdir(parents=True)
        (kernel / 'Image').write_bytes(b'IMAGE')
        (kernel / 'dtbs/fp6.dtb').write_bytes(b'FP6DTB')
        (kernel / 'dtbo.img').write_bytes(b'DTBO')
        header = bytearray(4096)
        header[:8] = b'ANDROID!'
        struct.pack_into('<I', header, 8, 5)
        struct.pack_into('<I', header, 40, 4)
        (self.root / 'boot.img').write_bytes(bytes(header) + b'IMAGE')
        vendor_boot = bytearray(4096)
        vendor_boot[:8] = b'VNDRBOOT'
        struct.pack_into('<II', vendor_boot, 8, 4, 4096)
        struct.pack_into('<II', vendor_boot, 2096, 2128, 6)
        (self.root / 'vendor_boot.img').write_bytes(bytes(vendor_boot) + b'FP6DTBtail')
        footer = b'AVBf' + bytes(8) + struct.pack('>Q', 4) + bytes(44)
        (self.root / 'dtbo.img').write_bytes(b'DTBO' + bytes(12) + footer)
        v = self.harness({})
        v.kernel_dir = kernel
        self.assertEqual((True, ''), subject.check_kernel(v))
        # A second device tree in the image, or in the prebuilts only, is refused.
        struct.pack_into('<I', vendor_boot, 2100, 10)
        (self.root / 'vendor_boot.img').write_bytes(bytes(vendor_boot) + b'FP6DTBtail')
        self.assertIn('exactly the prebuilts device trees', subject.check_kernel(v)[1])
        (kernel / 'dtbs/volcano.dtb').write_bytes(b'tail')
        self.assertEqual((True, ''), subject.check_kernel(v))

    def test_kernel_prebuilts_must_be_the_recorded_clean_commit(self):
        import subprocess
        src = self.root / 'src'
        prebuilts = src / 'device/fairphone/FP6-kernel'
        prebuilts.mkdir(parents=True)
        run = lambda *a: subprocess.run(['git', '-C', str(prebuilts), '-c', 'user.name=F', '-c',
                                         'user.email=f@example.invalid', '-c', 'commit.gpgsign=false', *a],
                                        check=True, capture_output=True, text=True).stdout.strip()
        run('init', '-q')
        (prebuilts / 'Image').write_bytes(b'IMAGE')
        run('add', 'Image')
        run('commit', '-qm', 'kernel')
        commit = run('rev-parse', 'HEAD')
        record = {'kernel_prebuilts': {'path': 'device/fairphone/FP6-kernel', 'commit': commit}}
        self.assertEqual((prebuilts, ''), subject.kernel_prebuilts(src, record))
        directory, problem = subject.kernel_prebuilts(src, {'kernel_prebuilts': {
            'path': 'device/fairphone/FP6-kernel', 'commit': '0' * 40}})
        self.assertIsNone(directory)
        self.assertIn('the build used 000000000000', problem)
        (prebuilts / 'Image').write_bytes(b'OTHER')
        self.assertEqual((None, 'device/fairphone/FP6-kernel has local changes'), subject.kernel_prebuilts(src, record))
        self.assertIsNone(subject.kernel_prebuilts(src, {'generated_inputs': {}})[0])
        v = self.harness({})
        v.kernel_dir, v.kernel_problem = None, 'device/fairphone/FP6-kernel has local changes'
        self.assertEqual((False, 'device/fairphone/FP6-kernel has local changes'), subject.check_kernel(v))

    def test_module_placement_follows_the_kernel_prebuilts(self):
        kernel = self.root / 'kernel'
        kernel.mkdir()
        (kernel / 'BoardConfigKernel.mk').write_text(
            'BOARD_VENDOR_KERNEL_MODULES := m/a.ko\nBOARD_SYSTEM_KERNEL_MODULES := m/s.ko\n'
            'BOARD_VENDOR_RAMDISK_KERNEL_MODULES := m/r.ko\nBOARD_VENDOR_RAMDISK_KERNEL_MODULES_LOAD := m/r.ko\n'
            'BOARD_VENDOR_RAMDISK_RECOVERY_KERNEL_MODULES_LOAD := m/r.ko\nBOARD_VENDOR_KERNEL_MODULES_LOAD := a.ko\n')
        signed = b'module' + subject.MODULE_SIGNATURE
        members = {'VENDOR_DLKM/lib/modules/a.ko': signed, 'SYSTEM_DLKM/lib/modules/s.ko': signed,
                   'VENDOR_BOOT/RAMDISK/lib/modules/r.ko': signed,
                   'VENDOR_BOOT/RAMDISK/lib/modules/modules.load': b'r.ko\n',
                   'VENDOR_BOOT/RAMDISK/lib/modules/modules.load.recovery': b'r.ko\n',
                   'VENDOR_BOOT/RAMDISK/lib/modules/modules.blocklist': b'blocklist x\n',
                   'VENDOR_DLKM/lib/modules/modules.blocklist': b'blocklist x\n',
                   'VENDOR_DLKM/lib/modules/modules.load': b'a.ko\n'}
        packaging = {'denied_modules': [{'modules': ['can.ko'], 'reason': 'no CAN'}],
                     'partitions': {'vendor_dlkm': ['a.ko']}, 'load_lists': {}}
        (kernel / 'modules').mkdir()
        for name in ('a.ko', 's.ko', 'r.ko', 'can.ko'):
            (kernel / 'modules' / name).write_bytes(signed)
        v = self.harness(members)
        v.kernel_dir, v.packaging = kernel, packaging
        self.assertEqual((True, ''), subject.check_modules(v))
        # Other bytes with an intact signature trailer, or no prebuilt to compare with, fail.
        (kernel / 'modules/r.ko').write_bytes(b'other' + subject.MODULE_SIGNATURE)
        ok, detail = subject.check_modules(v)
        self.assertEqual((False, '1 modules in VENDOR_BOOT/RAMDISK/lib/modules/ differ from the kernel prebuilts: r.ko'),
                         (ok, detail))
        (kernel / 'modules/r.ko').unlink()
        self.assertIn('differ from the kernel prebuilts: r.ko', subject.check_modules(v)[1])
        (kernel / 'modules/r.ko').write_bytes(signed)
        members['VENDOR_DLKM/lib/modules/can.ko'] = signed
        members['SYSTEM_DLKM/lib/modules/s.ko'] = b'unsigned'
        v = self.harness(members)
        v.kernel_dir, v.packaging = kernel, packaging
        ok, detail = subject.check_modules(v)
        self.assertFalse(ok)
        self.assertIn('denied module', detail)
        self.assertIn('unsigned module', detail)

    def test_legacy_qseecom_module_in_an_image_fails_the_module_check(self):
        packaging = json.loads((ROOT / 'config/fp6-kernel-packaging.json').read_text())
        signed = b'module' + subject.MODULE_SIGNATURE
        for name, denied in (('qseecom_dlkm.ko', True), ('qseecom-dlkm.ko', True), ('hdcp_qseecom_dlkm.ko', True),
                             ('qseecom_proxy.ko', False), ('smcinvoke_dlkm.ko', False)):
            with self.subTest(name=name):
                kernel = self.root / ('kernel-' + name)
                (kernel / 'modules').mkdir(parents=True)
                (kernel / 'BoardConfigKernel.mk').write_text(
                    f'BOARD_VENDOR_KERNEL_MODULES := m/{name}\nBOARD_VENDOR_KERNEL_MODULES_LOAD := {name}\n')
                (kernel / 'modules' / name).write_bytes(signed)
                v = self.harness({'VENDOR_DLKM/lib/modules/' + name: signed,
                                  'VENDOR_DLKM/lib/modules/modules.load': name.encode() + b'\n',
                                  'VENDOR_DLKM/lib/modules/modules.blocklist': b'',
                                  'VENDOR_BOOT/RAMDISK/lib/modules/modules.load': b'',
                                  'VENDOR_BOOT/RAMDISK/lib/modules/modules.load.recovery': b'',
                                  'VENDOR_BOOT/RAMDISK/lib/modules/modules.blocklist': b''})
                v.kernel_dir, v.packaging = kernel, packaging
                ok, detail = subject.check_modules(v)
                self.assertEqual(not denied, ok, detail)
                self.assertEqual(denied, 'denied module in VENDOR_DLKM/lib/modules/' in detail)
                self.assertEqual(denied, 'denied module in VENDOR_DLKM/lib/modules/modules.load' in detail)

    def test_hdcp_removal_rules(self):
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        ids = ('no-hdcp-module', 'no-hdcp-module-listed', 'display-driver-without-hdcp',
               'display-driver-without-hdcp-ramdisk', 'no-hdcp-level-node-rule')
        dlkm, ramdisk = 'VENDOR_DLKM/lib/modules/', 'VENDOR_BOOT/RAMDISK/lib/modules/'
        driver = (b'\x7fELF\0dp_display_hdcp_start\0sde_hdcp_state_name\0qcom_scm_mem_protect_sd_ctrl\0'
                  b'depends=msm_ext_display,sync_fence,msm_hw_fence\0')
        good = {dlkm + 'msm_drm.ko': driver, ramdisk + 'msm_drm.ko': driver,
                dlkm + 'modules.load': b'qseecom_proxy.ko\nsmcinvoke_dlkm.ko\nmsm_drm.ko\n',
                dlkm + 'modules.load.crypto': b'qrng_dlkm.ko\nsmmu_proxy_dlkm.ko\nsmcinvoke_dlkm.ko\n',
                dlkm + 'modules.dep': b'/vendor_dlkm/lib/modules/msm_drm.ko: /vendor_dlkm/lib/modules/msm_ext_display.ko\n',
                ramdisk + 'modules.dep': b'/lib/modules/msm_drm.ko: /lib/modules/msm_ext_display.ko\n',
                ramdisk + 'modules.load.recovery': b'smcinvoke_dlkm.ko\nmsm_drm.ko\n',
                'VENDOR/etc/ueventd.rc': b'/sys/devices/platform/soc/ae00000.qcom,mdss_mdp power/control 0664 system graphics\n'}
        check = lambda rule_id, members: subject.RULES[rules[rule_id]['type']](rules[rule_id], self.harness(members))[0]
        for rule_id in ids:
            self.assertTrue(check(rule_id, good), rule_id)
        imports = driver + b'hdcp2_app_comm\0hdcp1_start\0'
        for failing, change in [
                ('no-hdcp-module', {dlkm + 'hdcp_qseecom_dlkm.ko': b'module'}),
                ('no-hdcp-module', {ramdisk + 'hdcp_qseecom_dlkm.ko': b'module'}),
                ('no-hdcp-module-listed', {dlkm + 'modules.load': good[dlkm + 'modules.load'] + b'hdcp_qseecom_dlkm.ko\n'}),
                ('no-hdcp-module-listed', {dlkm + 'modules.load.crypto': b'hdcp_qseecom_dlkm.ko\n'}),
                ('no-hdcp-module-listed', {ramdisk + 'modules.dep': b'/lib/modules/msm_drm.ko: /lib/modules/hdcp_qseecom_dlkm.ko\n'}),
                ('display-driver-without-hdcp', {dlkm + 'msm_drm.ko': driver.replace(b'depends=', b'depends=hdcp_qseecom_dlkm,')}),
                ('display-driver-without-hdcp', {dlkm + 'msm_drm.ko': imports}),
                ('display-driver-without-hdcp-ramdisk', {ramdisk + 'msm_drm.ko': imports}),
                ('no-hdcp-level-node-rule', {'VENDOR/etc/ueventd.rc': good['VENDOR/etc/ueventd.rc']
                                             + b'/sys/devices/virtual/hdcp/msm_hdcp  min_level_change 0664    system  graphics\n'})]:
            members = {**good, **change}
            for rule_id in ids:
                with self.subTest(rule=rule_id, change=sorted(change)):
                    self.assertEqual(rule_id != failing, check(rule_id, members))

    def test_vendor_load_list_and_streams_follow_the_kernel_prebuilts(self):
        kernel = self.root / 'kernel'
        kernel.mkdir()
        (kernel / 'BoardConfigKernel.mk').write_text(
            'BOARD_VENDOR_KERNEL_MODULES := m/a.ko m/b-x.ko m/c.ko m/d.ko\n'
            'BOARD_VENDOR_KERNEL_MODULES_LOAD := a.ko b-x.ko c.ko d.ko\n')
        signed = b'module' + subject.MODULE_SIGNATURE
        base = {f'VENDOR_DLKM/lib/modules/{n}': signed for n in ('a.ko', 'b-x.ko', 'c.ko', 'd.ko')}
        (kernel / 'modules').mkdir()
        for name in ('a.ko', 'b-x.ko', 'c.ko', 'd.ko'):
            (kernel / 'modules' / name).write_bytes(signed)
        base.update({'VENDOR_BOOT/RAMDISK/lib/modules/modules.load': b'',
                     'VENDOR_BOOT/RAMDISK/lib/modules/modules.load.recovery': b'',
                     'VENDOR_BOOT/RAMDISK/lib/modules/modules.blocklist': b'',
                     'VENDOR_DLKM/lib/modules/modules.blocklist': b'',
                     'VENDOR_DLKM/lib/modules/modules.load': b'a.ko\nb-x.ko\nc.ko\nd.ko\n'})
        packaging = {'partitions': {'vendor_dlkm': []}, 'load_lists': {}}

        rc = ''.join(f'service vendor.modprobe_{s} /vendor/bin/modprobe -q -b '
                     f'--all=/vendor/lib/modules/modules.load.{s}\n    oneshot\n\n' for s in ('first', 'second'))
        base['VENDOR/etc/init/hw/init.qcom.rc'] = rc.encode()

        def check(**changes):
            members = dict(base)
            for name, data in changes.items():
                path = 'VENDOR_DLKM/lib/modules/modules.load' + ('' if name == 'full' else '.' + name)
                if data is None:
                    members.pop(path)
                else:
                    members[path] = data
            v = self.harness(members)
            v.kernel_dir, v.packaging = kernel, packaging
            return subject.check_modules(v)

        self.assertEqual((True, ''), check())
        self.assertEqual((True, ''), check(first=b'a.ko\nc.ko\n', second=b'b_x.ko\nd.ko\n'))
        self.assertIn('no vendor init service loads stream third',
                      check(first=b'a.ko\nc.ko\n', second=b'b_x.ko\n', third=b'd.ko\n')[1])
        self.assertIn('order differs from the kernel prebuilts', check(full=b'b-x.ko\na.ko\nc.ko\nd.ko\n')[1])
        self.assertIn('lists 3 modules, the kernel prebuilts 4', check(full=b'a.ko\nb-x.ko\nc.ko\n')[1])
        self.assertIn('modules.load is missing', check(full=None)[1])
        self.assertIn('1 modules.load modules are in no stream: d.ko',
                      check(first=b'a.ko\nc.ko\n', second=b'b-x.ko\n')[1])
        self.assertIn('stream first is not in modules.load order', check(first=b'c.ko\na.ko\n', second=b'b-x.ko\nd.ko\n')[1])
        self.assertIn('c is in streams first and second', check(first=b'a.ko\nc.ko\n', second=b'b-x.ko\nc.ko\nd.ko\n')[1])
        self.assertIn('stream second lists modules outside modules.load: e.ko',
                      check(first=b'a.ko\nb-x.ko\nc.ko\n', second=b'd.ko\ne.ko\n')[1])

    def pin_vendor_files(self, recipe, keep_transform=False):
        """The recipe as the tools pin it. These recipes are made up, so the transformation leaves them as they are."""
        pinned = self.root / 'pinned-vendor-files.json'
        pinned.write_text(json.dumps(recipe))
        patchers = [mock.patch.object(subject, 'VENDOR_FILES', pinned)]
        if not keep_transform:
            patchers.append(mock.patch('diamaneos_tools.datad_selection.transform', side_effect=lambda r, s: (r, s)))
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_vendor_binding_refuses_a_recipe_edited_with_its_blob(self):
        # A blob changed together with the workspace recipe still differs from the tools' pin.
        vendor = self.root / 'vendor'
        rel = 'vendor/firmware/touch.bin'
        (vendor / 'files' / rel).parent.mkdir(parents=True)
        (vendor / 'files' / rel).write_bytes(b'edited')
        (vendor / 'recipe.json').write_text(json.dumps({'files': [{'path': rel, 'sha256': hashlib.sha256(b'edited').hexdigest()}]}))
        (vendor / 'provenance.json').write_text(json.dumps({'derived_files': [], 'datad_selection': True}))
        self.pin_vendor_files({'files': [{'path': rel, 'sha256': hashlib.sha256(b'fw').hexdigest()}]})
        v = self.harness({'VENDOR/firmware/touch.bin': b'edited'})
        v.vendor_dir = vendor
        self.assertEqual((False, "the vendor generation's recipe differs from the pinned vendor-files.json: " + rel),
                         subject.check_vendor(v))
        # A file the pin selects but the recipe left out is named too.
        self.pin_vendor_files({'files': [{'path': rel, 'sha256': hashlib.sha256(b'edited').hexdigest()},
                                         {'path': 'vendor/lib64/libextra.so', 'sha256': '0' * 64}]})
        self.assertIn('vendor/lib64/libextra.so', subject.check_vendor(v)[1])

    def datad_vendor(self, transformed=True, marked=True):
        """A vendor generation of a made-up pair (the real shape, three files left), and the pair as the tools pin it."""
        from tests.vendor.test_datad_selection import stock_pair
        from diamaneos_tools import datad_selection
        recipe, selection = stock_pair()
        contents = {}
        for item in recipe['files']:
            contents[item['path']] = item['path'].encode()
            item['sha256'] = hashlib.sha256(contents[item['path']]).hexdigest()
        left, _ = datad_selection.transform(recipe, selection)
        (self.root / 'pinned-elf.json').write_text(json.dumps(selection))
        self.pin_vendor_files(recipe, keep_transform=True)
        patcher = mock.patch.object(subject, 'VENDOR_ELF', self.root / 'pinned-elf.json')
        patcher.start()
        self.addCleanup(patcher.stop)
        vendor = self.root / 'vendor'
        made = left if transformed else recipe
        for item in made['files']:
            target = vendor / 'files' / item['path']
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(contents[item['path']])
        (vendor / 'recipe.json').write_text(json.dumps(made))
        (vendor / 'provenance.json').write_text(json.dumps({'derived_files': [],
                                                            **({'datad_selection': True} if marked else {})}))
        members = {'VENDOR/' + item['path'].split('/', 1)[1]: contents[item['path']] for item in made['files']}
        v = self.harness(members)
        v.vendor_dir = vendor
        return v

    def test_vendor_binding_of_the_data_stack_selects_the_pin_without_the_stock_nicm_files(self):
        self.assertEqual((True, '3 files'), subject.check_vendor(self.datad_vendor()))

    def test_vendor_binding_refuses_a_data_stack_generation_that_kept_the_stock_files(self):
        problem = subject.check_vendor(self.datad_vendor(transformed=False))
        self.assertFalse(problem[0])
        self.assertIn("differs from the pinned vendor-files.json", problem[1])
        self.assertIn('vendor/bin/nicmd', problem[1])

    def test_vendor_binding_refuses_a_generation_that_does_not_say_data_stack(self):
        self.assertEqual((False, 'the vendor generation is not of the open data stack'),
                         subject.check_vendor(self.datad_vendor(marked=False)))

    def data_stack_rule(self):
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        self.assertNotIn('VENDOR/bin/nicmd', rules['hardware-bringup']['paths'])
        return rules['data-stack']

    def image(self, members, vendor=None):
        """An image with these files, built with the vendor generation of this test (none: the default)."""
        v = self.harness({path: b'elf' if content is None else content for path, content in members.items()})
        if vendor is not None:
            v.vendor_dir = vendor.vendor_dir
        return v

    def test_the_image_has_the_daemon_and_none_of_the_other_stock_nicm_files(self):
        rule = self.data_stack_rule()
        members = {p: None for p in rule['present']}
        self.assertEqual((True, ''), subject.rule_data_stack(rule, self.image(members)))
        for gone in rule['present']:
            self.assertEqual((False, 'missing ' + gone),
                             subject.rule_data_stack(rule, self.image({p: None for p in members if p != gone})))
        for stock in rule['absent']:
            ok, detail = subject.rule_data_stack(rule, self.image({**members, stock: None}))
            self.assertEqual((False, 'present ' + stock), (ok, detail))
        # the two libraries have to be the ones built from source
        for path, sha in rule['not_stock'].items():
            stock_bytes = self.image({**members})
            stock_bytes.tf.read = lambda p, real=stock_bytes.tf.read: b'the stock file' if p == path else real(p)
            with mock.patch.object(subject.hashlib, 'sha256', side_effect=lambda data: mock.Mock(
                    hexdigest=lambda: sha if data == b'the stock file' else '0' * 64)):
                self.assertEqual((False, path + ' is the stock file'), subject.rule_data_stack(rule, stock_bytes))

    def test_vendor_binding_compares_generated_bytes(self):
        from diamaneos_tools import carrier_data
        vendor = self.root / 'vendor'
        files = {'vendor/firmware/touch.bin': b'fw', 'vendor/lib64/libkeymaster_messages.so': b'km',
                 'vendor/lib64/libreplaced.so': b'stock', carrier_data.APK_PATH: b'apk'}
        for rel, data in files.items():
            (vendor / 'files' / rel).parent.mkdir(parents=True, exist_ok=True)
            (vendor / 'files' / rel).write_bytes(data)
        recipe = {'files': [{'path': rel, 'sha256': hashlib.sha256(data).hexdigest()} for rel, data in files.items()]}
        (vendor / 'recipe.json').write_text(json.dumps(recipe))
        self.pin_vendor_files(recipe)
        (vendor / 'provenance.json').write_text(json.dumps({'datad_selection': True,
                                                            'source_interface_replacements': ['vendor/lib64/libreplaced.so'],
                                                            'uninstalled_optional_libraries': [], 'derived_files': []}))
        members = {'VENDOR/firmware/touch.bin': b'fw', 'ODM/lib64/libkeymaster_messages.so': b'km',
                   'VENDOR/lib64/libreplaced.so': b'source build'}

        def check(members=members):
            v = self.harness(members)
            v.vendor_dir = vendor
            return subject.check_vendor(v)
        self.assertEqual((True, '2 files'), check())
        ok, detail = check(dict(members, **{'VENDOR/firmware/touch.bin': b'changed'}))
        self.assertFalse(ok)
        self.assertIn('differs VENDOR/firmware/touch.bin', detail)
        # A file the recipe selects must be in the generation with its bytes.
        (vendor / 'files/vendor/firmware/touch.bin').write_bytes(b'other')
        self.assertIn('vendor generation lacks the selected vendor/firmware/touch.bin', check()[1])
        (vendor / 'files/vendor/firmware/touch.bin').unlink()
        self.assertIn('vendor generation lacks the selected vendor/firmware/touch.bin', check()[1])
        import shutil
        shutil.rmtree(vendor / 'files')
        ok, detail = check()
        self.assertFalse(ok)
        self.assertIn('lacks the selected vendor/lib64/libkeymaster_messages.so', detail)
        (vendor / 'recipe.json').write_text(json.dumps({'files': []}))
        self.assertEqual((False, 'the vendor generation selects no files'), check())

    def test_vendor_binding_checks_files_derived_under_a_new_path(self):
        # A file the generator derives from a selected file under a new path
        # (hardware video decoding's codec list) is checked like the others.
        vendor = self.root / 'vendor'
        files = {'vendor/etc/codecs.xml': b'stock', 'vendor/etc/codecs_hwdec.xml': b'derived'}
        for rel, data in files.items():
            (vendor / 'files' / rel).parent.mkdir(parents=True, exist_ok=True)
            (vendor / 'files' / rel).write_bytes(data)
        sha = {rel: hashlib.sha256(data).hexdigest() for rel, data in files.items()}
        recipe = {'files': [{'path': 'vendor/etc/codecs.xml', 'sha256': sha['vendor/etc/codecs.xml']}]}
        (vendor / 'recipe.json').write_text(json.dumps(recipe))
        self.pin_vendor_files(recipe)
        (vendor / 'provenance.json').write_text(json.dumps({'datad_selection': True, 'derived_files': [
            {'path': 'vendor/etc/codecs_hwdec.xml', 'from': 'vendor/etc/codecs.xml',
             'sha256': sha['vendor/etc/codecs_hwdec.xml']},
            {'path': 'vendor/etc/unrelated.xml', 'sha256': sha['vendor/etc/codecs_hwdec.xml']}]}))

        def check(members):
            v = self.harness(members)
            v.vendor_dir = vendor
            return subject.check_vendor(v)
        self.assertEqual((True, '2 files'), check({'VENDOR/etc/codecs.xml': b'stock',
                                                   'VENDOR/etc/codecs_hwdec.xml': b'derived'}))
        ok, detail = check({'VENDOR/etc/codecs.xml': b'stock'})
        self.assertFalse(ok)
        self.assertIn('missing VENDOR/etc/codecs_hwdec.xml', detail)
        ok, detail = check({'VENDOR/etc/codecs.xml': b'stock', 'VENDOR/etc/codecs_hwdec.xml': b'other'})
        self.assertIn('differs VENDOR/etc/codecs_hwdec.xml', detail)

    def test_vendor_binding_covers_the_stock_apex(self):
        # A selected stock APEX arrives whole, under its stock file name.
        from diamaneos_tools import vendor_product
        rel, = vendor_product.STOCK_APEXES
        vendor = self.root / 'vendor'
        (vendor / 'files' / rel).parent.mkdir(parents=True)
        (vendor / 'files' / rel).write_bytes(b'stock apex')
        recipe = {'files': [{'path': rel, 'sha256': hashlib.sha256(b'stock apex').hexdigest()}]}
        (vendor / 'recipe.json').write_text(json.dumps(recipe))
        self.pin_vendor_files(recipe)
        (vendor / 'provenance.json').write_text(json.dumps({'derived_files': [], 'datad_selection': True}))
        member = 'VENDOR/apex/com.google.android.widevine.nonupdatable.apex'

        def check(members):
            v = self.harness(members)
            v.vendor_dir = vendor
            return subject.check_vendor(v)
        self.assertEqual((True, '1 files'), check({member: b'stock apex'}))
        ok, detail = check({member: b'resigned apex'})
        self.assertFalse(ok)
        self.assertIn('differs ' + member, detail)
        # Installed under the module's name instead of the stock file name.
        ok, detail = check({'VENDOR/apex/com.google.android.widevine.apex': b'stock apex'})
        self.assertFalse(ok)
        self.assertIn('missing ' + member, detail)

    def test_vendor_patch_level_matches_the_stock_value(self):
        vendor = self.root / 'vendor'
        vendor.mkdir()
        (vendor / 'provenance.json').write_text(json.dumps({'vendor_security_patch': '2026-09-05'}))
        (self.root / 'vendor.img').write_bytes(b'not sparse')
        prop = b'ro.vendor.build.date.utc=1\nro.vendor.build.security_patch=2026-09-05\n'
        image = {'prop': prop}

        def debugfs(args):
            command = str(args[1])
            if command.startswith('dump '):
                self.assertEqual('/build.prop', command.split()[1])
                Path(command.split()[2]).write_bytes(image['prop'])
            return 'Type: regular\n'

        def check(members):
            v = self.harness(members, tools=FakeTools({('debugfs_static',): debugfs}))
            v.vendor_dir = vendor
            return subject.check_vendor_patch_level(v)
        self.assertEqual((True, 'ro.vendor.build.security_patch=2026-09-05'), check({'VENDOR/build.prop': prop}))
        ok, detail = check({'VENDOR/build.prop': prop.replace(b'09-05', b'08-05')})
        self.assertFalse(ok)
        self.assertIn('VENDOR/build.prop sets', detail)
        ok, _ = check({'VENDOR/build.prop': prop + b'ro.vendor.build.security_patch=2026-09-05\n'})
        self.assertFalse(ok)
        image['prop'] = b'ro.vendor.build.date.utc=1\n'
        ok, detail = check({'VENDOR/build.prop': prop})
        self.assertFalse(ok)
        self.assertIn('vendor.img sets []', detail)
        image['prop'] = prop
        (vendor / 'provenance.json').write_text(json.dumps({}))
        self.assertFalse(check({'VENDOR/build.prop': prop})[0])
        v = self.harness({'VENDOR/build.prop': prop})
        v.vendor_dir = None
        self.assertFalse(subject.check_vendor_patch_level(v)[0])

    def test_firmware_release_table_matches_the_inventory(self):
        from diamaneos_tools import firmware_release
        inventory = json.loads((ROOT / 'config/fp6-firmware-inventory.json').read_text())
        config = json.loads((ROOT / 'config/fp6-build.json').read_text())
        table = firmware_release.table(inventory, config['firmware_release'])
        stale = table.replace(b' 16.111.0 ', b' 16.110.0 ')
        (self.root / 'vendor.img').write_bytes(b'not sparse')
        image = {'table': table}

        def debugfs(args):
            command = str(args[1])
            if command.startswith('dump '):
                self.assertEqual('/etc/diamaneos/firmware-releases.txt', command.split()[1])
                Path(command.split()[2]).write_bytes(image['table'])
            return 'Type: regular\n'

        def check(members):
            v = self.harness(members, tools=FakeTools({('debugfs_static',): debugfs}))
            return subject.check_firmware_release_table(v)
        member = 'VENDOR/etc/diamaneos/firmware-releases.txt'
        self.assertEqual((True, 'releases 16.100.0, 16.111.0, 16.115.0, 17.43.0, 17.48.0'), check({member: table}))
        ok, detail = check({member: stale})
        self.assertFalse(ok)
        self.assertIn(member + ' differs', detail)
        image['table'] = stale
        ok, detail = check({member: table})
        self.assertFalse(ok)
        self.assertEqual('vendor.img differs from the inventory', detail)
        image['table'] = table
        with self.assertRaises(FileNotFoundError):
            check({})

    def test_rkp_names_are_the_attested_ones_on_checked_firmware(self):
        inventory = json.loads((ROOT / 'config/fp6-firmware-inventory.json').read_text())
        pairs = {'brand': 'Fairphone', 'device': 'FP6', 'name': 'FP6', 'manufacturer': 'Fairphone', 'model': 'Fairphone 6'}
        prop = ''.join(f'ro.product.{k}_for_attestation={v}\n' for k, v in pairs.items()).encode()
        conf = (b'# names\nbrand Fairphone\ndevice FP6\nproduct FP6\nmanufacturer Fairphone\nmodel Fairphone 6\n'
                b'factory_storage /mnt/vendor/persist/data/TJq45N+u6MraYnDpdwX1NxrT78vPZnNjedz4cUqkEMs_\n'
                b'firmware 17.48.0\n')

        def check(conf, prop=prop, build='FP6.QREL.17.48.0', releases=None):
            v = self.harness({'VENDOR/etc/diamaneos/rkp-names.conf': conf, 'VENDOR/build.prop': prop})
            v.record, v.firmware_inventory = {'stock_build': build}, inventory
            if releases:
                names = v.config['rkp_names']
                v.config['rkp_names'] = {**names, 'sha256': {**names['sha256'], **releases}}
            return subject.check_rkp_names(v)
        self.assertEqual((True, 'firmware 17.48.0'), check(conf))
        for changed, detail in (
                (conf.replace(b'model Fairphone 6', b'model Fairphone 5'), 'model is'),
                (conf.replace(b'brand Fairphone\n', b''), 'brand is []'),
                (conf + b'device FP6\n', 'device is'),
                (conf.replace(b'EMs_\n', b'EMs_Alt\n'), 'factory_storage is'),
                (conf.replace(b'factory_storage', b'# factory_storage'), 'factory_storage is []'),
                (conf.replace(b'17.48.0', b'17.43.0'), 'firmware 17.48.0 is not listed'),
                (conf + b'firmware 17.43.0\n', 'firmware 17.43.0 was not checked with all of'),
                (conf + b'firmware 99.0.0\n', 'firmware 99.0.0 was not checked with all of')):
            ok, found = check(changed)
            self.assertFalse(ok, changed)
            self.assertIn(detail, found)
        self.assertFalse(check(conf, prop.replace(b'model_for_attestation=Fairphone 6', b'model_for_attestation=FP6'))[0])
        self.assertFalse(check(conf, prop.replace(b'ro.product.name', b'ro.product.other'))[0])
        self.assertIn('firmware 17.43.0 is not listed', check(conf, build='FP6.QREL.17.43.0')[1])
        # Each of the four images counts, and none can be left out.
        images = ['abl.elf', 'devcfg.mbn', 'keymint.mbn', 'tz.mbn']
        self.assertEqual(images, json.loads((ROOT / 'config/fp6-build.json').read_text())['rkp_names']['images'])
        firmware = inventory['releases']['FP6.QREL.17.43.0']['images']['firmware']
        good = {name: firmware[name]['sha256'] for name in images}
        both = conf + b'firmware 17.43.0\n'
        self.assertTrue(check(both, releases={'17.43.0': good})[0])
        for name in images:
            self.assertIn(f'{name} of firmware 17.43.0 is not the one',
                          check(both, releases={'17.43.0': {**good, name: '0' * 64}})[1])
            rest = {n: h for n, h in good.items() if n != name}
            self.assertIn('was not checked with all of', check(both, releases={'17.43.0': rest})[1])

    def test_rkp_names_start_only_on_request(self):
        path = 'VENDOR/etc/init/rkpnames.rc'
        arguments = '${ro.boot.verifiedbootstate:-none} ${ro.vendor.diamaneos.firmware_release:-none} ${sys.boot_completed:-0}\n'
        user = '    user vendor_rkpnames\n    group vendor_rkpnames drmrpc\n    capabilities\n'
        rc = ('# Names\n\non post-fs-data\n    mkdir /data/vendor/rkpnames 0700 vendor_rkpnames vendor_rkpnames\n\n'
              'on property:diamaneos.rkpnames.check=*\n    start vendor.rkpnames_check\n\n'
              'on property:diamaneos.rkpnames.store=*\n    start vendor.rkpnames_store\n\n'
              'service vendor.rkpnames_check /vendor/bin/rkpnames check ${diamaneos.rkpnames.check} ' + arguments + user +
              '    timeout_period 60\n    oneshot\n    disabled\n\n'
              'service vendor.rkpnames_store /vendor/bin/rkpnames store ${diamaneos.rkpnames.store} ' + arguments + user +
              '    oneshot\n    disabled\n')

        def check(text, **others):
            return subject.check_rkp_names_start(self.harness({path: text.encode(), **others}))
        self.assertEqual((True, 'check and store, on request'), check(rc))
        for old, new in (
                ('on property:diamaneos.rkpnames.store=*', 'on property:sys.boot_completed=1'),
                ('start vendor.rkpnames_check', 'start vendor.rkpnames_store'),
                ('rkpnames check $', 'rkpnames store $'),
                (' ${sys.boot_completed:-0}', ''),
                ('    oneshot\n    disabled\n\n', '    oneshot\n\n'),
                ('    disabled\n\n', '    disabled\n    shutdown critical\n\n'),
                ('    capabilities\n', ''),
                ('\n    group vendor_rkpnames drmrpc', '\n    group vendor_rkpnames drmrpc system')):
            self.assertIn(old, rc)
            self.assertFalse(check(rc.replace(old, new, 1))[0], new)
        self.assertFalse(check(rc[:-len('    oneshot\n    disabled\n')] + '    timeout_period 60\n    oneshot\n    disabled\n')[0])
        for name, text in (('SYSTEM/etc/init/other.rc', b'on boot\n    start vendor.rkpnames_store\n'),
                           ('VENDOR/bin/other.sh', b'setprop diamaneos.rkpnames.store 1\n'),
                           ('PRODUCT/etc/build.prop', b'diamaneos.rkpnames.store=1\n')):
            self.assertEqual((False, f'{name} names it'), check(rc, **{name: text}))
        with self.assertRaises(FileNotFoundError):
            subject.check_rkp_names_start(self.harness({}))

    def test_only_init_controls_the_guarded_services(self):
        path = 'SYSTEM_EXT/etc/selinux/system_ext_property_contexts'
        other = 'VENDOR/etc/selinux/vendor_property_contexts'
        recovery = 'RECOVERY/RAMDISK/system_ext_property_contexts'
        for service, label in (('vendor.rkpnames_', 'ctl_rkpnames_prop'),
                               ('vendor.drm-widevine-hal-l1', 'ctl_widevine_l1_prop')):
            def check(text, **others):
                return subject.check_control_label(self.harness({
                    path: text.encode(), 'SYSTEM/etc/selinux/plat_property_contexts': b'ctl. u:object_r:ctl_default_prop:s0\n',
                    other: b'vendor.x u:object_r:x:s0\n', **others}), service, label)
            forms = ('', 'start$', 'stop$', 'restart$', 'oneshot_on$', 'oneshot_off$', 'sigstop_on$', 'sigstop_off$')
            text = ''.join(f'ctl.{form}{service}   u:object_r:{label}:s0\n' for form in forms)
            self.assertEqual((True, f'{label} in 8 forms'), check('# ctl.\n' + text))
            for line in text.splitlines(True):
                self.assertFalse(check(text.replace(line, ''))[0], line)
                self.assertFalse(check(text.replace(line, line.replace(label, 'ctl_default_prop')))[0], line)
            longer = f'ctl.start${service}store u:object_r:ctl_default_prop:s0\n'
            self.assertFalse(check(text + longer)[0])
            # init trims a line before it reads it.
            self.assertFalse(check(text + '\t ' + longer)[0])
            self.assertEqual((False, f'{other}: {longer.strip()}'), check(text, **{other: longer.encode()}))
            self.assertFalse(check('', **{other: text.encode()})[0])
            # The recovery's copy may have the same lines, but doesn't replace the system's and names no other label.
            self.assertTrue(check(text, **{recovery: text.encode()})[0])
            self.assertFalse(check('', **{recovery: text.encode()})[0])
            self.assertEqual((False, f'{recovery}: {longer.strip()}'), check(text, **{recovery: (text + longer).encode()}))

    def test_tee_storage_release(self):
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        service, folders = rules['tee-storage-release-service'], rules['tee-storage-release-folders']
        rc = ('# A comment\nservice vendor.tee_storage_release /vendor/bin/tee_storage_release\n    user system\n'
              '    group system\n    capabilities SYS_ADMIN\n    shutdown critical\n    oneshot\n    disabled\n')

        def passes(text):
            return subject.rule_text(service, self.harness({service['files'][0]: text.encode()}))[0]
        self.assertTrue(passes(rc))
        for old, new in (('    shutdown critical\n', ''), ('    disabled\n', ''), ('SYS_ADMIN', 'SYS_ADMIN CHOWN'),
                         ('user system', 'user root'), ('# A comment\n', 'on boot\n    start x\n'),
                         ('# A comment\n', 'import /x.rc\n'), ('# A comment\n', 'service x /y\n    disabled\n'),
                         ('    disabled\n', '    disabled\n    seclabel u:r:tee:s0\n')):
            self.assertIn(old, rc)
            self.assertFalse(passes(rc.replace(old, new)), new)
        # A comment may name the program, but no other file the service.
        start = {c[0]: c[2] for c in subject.GENERIC}['tee-storage-release-start']
        named = b'start vendor.tee_storage_release\n'
        for other, text, expected in (('VENDOR/etc/init/hw/init.qcom.rc', b'# tee_storage_release does it\n', True),
                                      ('VENDOR/etc/init/hw/init.qcom.rc', named, False),
                                      ('VENDOR/bin/init.other.sh', named, False), ('VENDOR/build.prop', named, False),
                                      ('VENDOR/etc/notes.txt', named, True)):
            files = {service['files'][0]: rc.encode(), other: text}
            self.assertEqual(expected, start(self.harness(files))[0], other)
        # Its own file has to define it.
        self.assertFalse(start(self.harness({service['files'][0]: b'on boot\n'}))[0])
        # The root of persist and the folders of the mounts, each once, and no other path there.
        names = ['/mnt/vendor/persist'] + [subject.FACTORY_STORAGE + '/' + subject.factory_storage_folder(app)
                                           for app in ('qti.keymaster64', 'qti.widevine')]
        data = b''.join(name.encode() + b'\0' for name in names)
        for content, expected in ((data, True), (data.replace(b'_\0', b'_Alt\0', 1), False),
                                  (data + b'/mnt/vendor/persist/data\0', False), (data[:60], False)):
            harness = self.harness({folders['file']: content})
            self.assertEqual(expected, subject.rule_binary_count(folders, harness)[0], content)

    def test_qseecomd_ends_last(self):
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}

        def passes(rule, content):
            return subject.rule_text(rule, self.harness({rule['files'][0]: content.encode()}))[0]
        last = rules['qseecomd-last-at-shutdown']
        service = ('service vendor.qseecomd /vendor/bin/qseecomd\n    class core\n    user root\n'
                   '    group root drmrpc\n    shutdown critical\n')
        self.assertTrue(passes(last, service))
        for changed in (service.replace('    shutdown critical\n', ''),
                        service.replace('    shutdown critical\n', '\nservice other /vendor/bin/other\n    shutdown critical\n'),
                        service.replace('    shutdown', '    # shutdown')):
            self.assertFalse(passes(last, changed), changed)

    def test_factory_storage_is_mounted_read_only_with_the_tested_steps(self):
        self.assertEqual('TJq45N+u6MraYnDpdwX1NxrT78vPZnNjedz4cUqkEMs_', subject.factory_storage_folder('qti.keymaster64'))
        self.assertEqual('YZm5lRjzHwRvSJmYWk6JKdcseU9MOZKtKMwDuTxz5vo_', subject.factory_storage_folder('qti.widevine'))
        persist, staging = '/mnt/vendor/persist', '/mnt/vendor/ro_staging'
        lines = ['on fs', '    mount_all --early', f'    chown root system {persist}', f'    chmod 0771 {persist}',
                 f'    restorecon_recursive {persist}', f'    mkdir {persist}/data 0700 system system',
                 '    # A comment between the steps', f'    mkdir {staging} 0700 root root',
                 f'    mkdir {staging}/data 0700 root root', f'    mount none {staging} {staging} bind',
                 f'    mount none none {staging} private', f'    mount none {persist}/data {staging}/data bind',
                 f'    mount none none {staging}/data private',
                 f'    mount none none {staging}/data remount bind ro nosuid nodev noexec noatime',
                 *(f'    mount none {staging}/data/{name} {persist}/data/{name} bind' for name in
                   ('TJq45N+u6MraYnDpdwX1NxrT78vPZnNjedz4cUqkEMs_', 'YZm5lRjzHwRvSJmYWk6JKdcseU9MOZKtKMwDuTxz5vo_')),
                 f'    umount {staging}/data', f'    umount {staging}', '    start vendor.modprobe_crypto',
                 f'    mkdir {persist}/sensors 0775 system system']
        fstab = (f'# {persist}\n/dev/block/bootdevice/by-name/persist {persist} ext4 noatime wait\n'
                 '/dev/block/bootdevice/by-name/vm-persist /mnt/product/vm-persist ext4 noatime wait\n')
        first = 'VENDOR_BOOT/RAMDISK/first_stage_ramdisk/system/etc/fstab.qcom'
        modules = 'VENDOR_BOOT/RAMDISK/lib/modules/modules.load'
        needs = 'VENDOR_BOOT/RAMDISK/lib/modules/modules.dep'
        good = {'VENDOR/etc/fstab.qcom': fstab, first: fstab, modules: 'qcom-scm.ko\n',
                needs: 'qcom-scm.ko:\nsmcinvoke_dlkm.ko: qcom-scm.ko\n',
                'VENDOR_BOOT/RAMDISK/lib/modules/smcinvoke_dlkm.ko': 'for recovery', 'VENDOR/bin/tool.sh': '#!/bin/sh\n'}

        def check(changed, **files):
            members = {**good, 'VENDOR/etc/init/hw/init.qcom.rc': '\n'.join(changed) + '\n', **files}
            return subject.check_factory_storage(self.harness({k: t.encode() for k, t in members.items()}))
        self.assertEqual((True, 'qti.keymaster64, qti.widevine'), check(lines))
        # No line from the mount of persist to the last step may be missing, repeated or in another place.
        block = [i for i in range(1, 18) if '#' not in lines[i]]
        for i, after in zip(block, block[1:] + [18]):
            self.assertFalse(check(lines[:i] + lines[i + 1:])[0], lines[i])
            self.assertFalse(check(lines[:i] + [lines[i]] + lines[i:])[0], lines[i])
            swapped = list(lines)
            swapped[i], swapped[after] = lines[after], lines[i]
            self.assertFalse(check(swapped)[0], lines[i])
        # The first version bound the folder itself, which could leave it empty.
        folder = [line.replace(f'{persist}/data {staging}', f'{persist}/data/TJq {staging}') for line in lines]
        self.assertNotEqual(lines, folder)
        self.assertFalse(check(folder)[0])
        self.assertFalse(check(lines + [f'    mount none {staging} {persist}/data bind'])[0])
        self.assertFalse(check(['on fs'])[0])
        # The driver loads after the steps, and only there.
        driver = 'the TrustZone driver is'
        self.assertIn(driver, check(lines[:18] + lines[19:])[1])
        for start in ('start', 'exec_start'):
            self.assertIn(driver, check(['on init', f'    {start} vendor.modprobe_crypto', *lines])[1])
        self.assertIn(driver, check(lines, **{modules: 'qcom-scm.ko\nsmcinvoke_dlkm.ko\n'})[1])
        self.assertIn(driver, check(lines, **{needs: '/lib/modules/qcom-scm.ko: /lib/modules/smcinvoke_dlkm.ko\n'})[1])
        for name, text in (('ODM/etc/init/x.rc', 'exec - -- /vendor/bin/modprobe smcinvoke_dlkm\n'),
                           ('VENDOR/bin/x.sh', 'modprobe --all=/vendor/lib/modules/modules.load.crypto\n'),
                           ('VENDOR/bin/x', '#!/vendor/bin/sh\ninsmod /vendor/lib/modules/smcinvoke_dlkm.ko\n'),
                           ('VENDOR_DLKM/lib/modules/qseecom_dlkm.ko', '')):
            self.assertEqual(f'TrustZone can be reached another way: {name}', check(lines, **{name: text})[1])
        # No other path to the storage.
        self.assertIn('another path', check(lines, **{'VENDOR/etc/gpfspath_oem_config.xml': '<x/>'})[1])
        for name in ('VENDOR/etc/fstab.qcom', first):
            for text in ('', fstab + '/dev/block/bootdevice/by-name/persist /odm/persist ext4 ro wait\n',
                         fstab.replace(f'persist {persist} ', 'persist /persist ')):
                self.assertIn(f'{name} mounts persist at', check(lines, **{name: text})[1])

    def test_only_init_enters_the_guarded_domains(self):
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        for rule, domain in ((rules['rkp-names-entry'], 'vendor_rkpnames'), (rules['widevine-entry'], 'hal_drm_widevine')):
            plat, vendor = 'SYSTEM/etc/selinux/plat_sepolicy.cil', 'VENDOR/etc/selinux/vendor_sepolicy.cil'
            policy = f'(type {domain})\n(allow init {domain} (process (transition)))\n'
            good = {plat: f'(type init)\n(type vendor_init)\n(type hal_camera_default)\n(typeattributeset domain (init '
                          f'vendor_init hal_camera_default {domain}))\n'.encode(),
                    'SYSTEM_EXT/etc/selinux/system_ext_sepolicy.cil': b'', 'PRODUCT/etc/selinux/product_sepolicy.cil': b'',
                    'VENDOR/etc/selinux/plat_pub_versioned.cil': b'', 'ODM/etc/selinux/odm_sepolicy.cil': b'',
                    **{f'{p}/etc/selinux/mapping/202604.cil': b'' for p in ('SYSTEM', 'SYSTEM_EXT', 'PRODUCT')}}
            check = lambda text: subject.RULES[rule['type']](rule, self.harness({**good, vendor: text.encode()}))[0]
            self.assertTrue(check(policy))
            for extra in (f'hal_camera_default {domain}', 'vendor_init domain', f'domain {domain}'):
                self.assertFalse(check(policy + f'(allow {extra} (process (transition)))\n'), extra)
            self.assertFalse(check(''))

    def test_hardware_widevine_is_named_in_one_init_file(self):
        path = 'VENDOR/etc/init/init.fp6.drm.rc'
        rc = b'service vendor.drm-widevine-hal-l1 /x\n'
        checks = {c[0]: c[2] for c in subject.GENERIC}
        check = lambda **files: checks['widevine-hardware-start'](self.harness({path: rc, **files}))
        self.assertEqual((True, 'in one file'), check(**{'VENDOR/etc/init/other.rc': b'start vendor.drm-widevine-hal\n'}))
        for name, text in (('SYSTEM/etc/init/other.rc', b'on boot\n    start vendor.drm-widevine-hal-l1\n'),
                           ('VENDOR/bin/other.sh', b'setprop ctl.start vendor.drm-widevine-hal-l1\n'),
                           ('PRODUCT/etc/build.prop', b'ctl.start=vendor.drm-widevine-hal-l1\n')):
            self.assertEqual((False, f'{name} names it'), check(**{name: text}))
        self.assertFalse(check(**{path: b'service vendor.drm-widevine-hal /x\n'})[0])

    def test_super_holds_exactly_the_logical_images(self):
        logical = json.loads((ROOT / 'config/fp6-build.json').read_text())['images']['logical']
        for name in logical:
            (self.root / f'{name}.img').write_bytes(name.encode() * 10)
        (self.root / 'super.img').write_bytes(b'raw super' + bytes(91))

        def super_empty(names, size=100):
            # liblp's layout: geometry, header, partition entries, one block device.
            partitions = b''.join(n.encode().ljust(36, b'\0') + bytes(16) for n in names)
            device = struct.pack('<QIIQ', 0, 0, 0, size) + b'super'.ljust(40, b'\0')
            end = len(partitions)
            header = struct.pack('<IHHI', 0x414C5030, 10, 2, 256) + bytes(68) + struct.pack(
                '<12I', 0, len(names), 52, end, 0, 24, end, 0, 48, end, 1, 64)
            (self.root / 'super_empty.img').write_bytes(struct.pack('<I', 0x616C4467).ljust(4096, b'\0')
                                                        + header.ljust(256, b'\0') + partitions + device)
        super_empty([f'{n}_{s}' for n in logical for s in 'ab'])

        expected = [b'raw super' + bytes(91)]

        def lpunpack(args):
            self.assertEqual(expected[0], Path(args[0]).read_bytes())
            out = Path(args[-1])
            for name in logical:
                (out / f'{name}_a.img').write_bytes(name.encode() * 10)
                (out / f'{name}_b.img').write_bytes(b'')
            return ''
        tools = FakeTools({('lpunpack',): lpunpack})
        v = self.harness({'META/dynamic_partitions_info.txt': b'super_partition_size=100\n'}, tools=tools,
                         record={'images': {'super': 'listed'}, 'target_files': {'file': 'tf.zip'}})
        self.assertEqual((True, ''), subject.check_super(v))
        self.assertNotIn('simg2img', [c[0] for c in tools.calls])
        self.assertNotIn('build_super_image', [c[0] for c in tools.calls])
        super_empty([f'{n}_{s}' for n in logical if n != 'vendor' for s in 'ab'])
        self.assertIn('super_empty.img lists system_a', subject.check_super(v)[1])
        super_empty([f'{n}_{s}' for n in logical for s in 'ab'], size=99)
        self.assertIn("super_empty.img describes {'super': 99} (partition 100)", subject.check_super(v)[1])
        (self.root / 'vendor.img').write_bytes(b'changed')
        ok, detail = subject.check_super(v)
        self.assertFalse(ok)
        self.assertIn('vendor in super.img differs', detail)
        (self.root / 'vendor.img').write_bytes(b'vendor' * 10)
        super_empty([f'{n}_{s}' for n in logical for s in 'ab'])

        # Factory images carry no super.img: the check builds it from the target-files.
        (self.root / 'super.img').unlink()
        expected[0] = b'built super' + bytes(89)

        def build_super(args):
            self.assertEqual(self.root / 'tf.zip', Path(args[0]))
            Path(args[1]).write_bytes(expected[0])
            return ''
        tools.outputs[('build_super_image',)] = build_super
        v.record = {'images': {}, 'target_files': {'file': 'tf.zip'}}
        self.assertEqual((True, ''), subject.check_super(v))
        self.assertIn('build_super_image', [c[0] for c in tools.calls])
        self.assertFalse((self.root / 'super.img').exists())
        (self.root / 'vendor.img').write_bytes(b'changed')
        self.assertIn('vendor in super.img differs', subject.check_super(v)[1])

    def test_wipe_images(self):
        v = self.harness({})
        wipe = v.config['wipe']['images']
        (self.root / 'userdata.img').write_bytes(bytes(wipe['userdata']['bytes']))
        (self.root / 'frp.img').write_bytes(bytes(wipe['frp']['bytes'] - 1) + b'\1')
        misc = bytearray(wipe['misc']['bytes'])
        misc[2048:2048 + 32] = b'DiamaneOS bootloader after wipe\0'
        (self.root / 'misc.img').write_bytes(bytes(misc))
        raw = bytearray(8192)
        struct.pack_into('<I', raw, 1024, subject.F2FS_MAGIC)
        raw[1024 + 0x7c:1024 + 0x7c + 16] = 'metadata'.encode('utf-16le')
        (self.root / 'metadata.img').write_bytes(bytes(raw))
        self.assertEqual((True, ''), subject.check_wipe(v))
        # A misc image without the request, or with anything else set, is refused.
        for changed in (bytes(wipe['misc']['bytes']), b'\1' + bytes(misc[1:])):
            (self.root / 'misc.img').write_bytes(changed)
            ok, detail = subject.check_wipe(v)
            self.assertFalse(ok)
            self.assertIn('misc image is not the declared zeros and request', detail)


class FirmwareCheckTests(unittest.TestCase):
    def setUp(self):
        from diamaneos_tools import firmware
        from tests.build.test_firmware import RELEASE, synthetic_firmware
        self.firmware = firmware
        temp = tempfile.TemporaryDirectory(); self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / 'stock').mkdir()
        self.inventory, self.policy, archive, self.data = synthetic_firmware(self.root / 'stock')
        self.plan = firmware.plan(self.inventory, self.policy)
        firmware.stage(archive, self.inventory, self.plan, self.root)
        reset = {}
        for name, image in self.policy['reset'].items():
            (self.root / image['image']).write_bytes(bytes(image['bytes']))
            reset[name] = {'file': image['image'], 'sha256': hashlib.sha256(bytes(image['bytes'])).hexdigest()}
        self.record = {'stock_build': RELEASE, 'firmware': dict(firmware.record(self.plan, self.inventory, reset),
                                                                validated=False)}

    def harness(self, members):
        v = Harness(self.root, members)
        self.addCleanup(v.tf.close)
        v.record, v.firmware_inventory = self.record, self.inventory
        v.config['firmware'] = self.policy
        return v

    def test_the_set_carries_the_complete_exact_firmware(self):
        v = self.harness({})
        self.assertEqual((True, ''), subject.check_firmware(v))
        (self.root / 'NON-HLOS.bin').write_bytes(b'modem from elsewhere')
        ok, detail = subject.check_firmware(v)
        self.assertFalse(ok)
        self.assertIn('NON-HLOS.bin differs from the inventory', detail)
        v.record = {'stock_build': self.record['stock_build']}
        self.assertEqual((False, 'the image set carries no firmware'), subject.check_firmware(v))

    def test_an_update_carries_the_ab_firmware(self):
        os_only = b'boot\nsystem\nvendor\npvmfw\n'
        ok, detail = subject.check_firmware_ota(self.harness({'META/ab_partitions.txt': os_only}))
        self.assertFalse(ok)
        self.assertIn('lacks firmware: abl, modem, xbl', detail)
        radio = {'RADIO/abl.img': self.data['abl.elf'], 'RADIO/modem.img': self.data['NON-HLOS.bin'],
                 'IMAGES/xbl.img': self.data['xbl_s.melf']}
        listed = os_only + b'abl\nmodem\nxbl\n'
        self.assertEqual((True, ''), subject.check_firmware_ota(self.harness({'META/ab_partitions.txt': listed, **radio})))
        ok, detail = subject.check_firmware_ota(self.harness({'META/ab_partitions.txt': os_only + b'modem\n', **radio}))
        self.assertFalse(ok)
        self.assertIn('lacks firmware: abl, xbl', detail)
        # State and single-copy firmware partitions are never in an update.
        ok, detail = subject.check_firmware_ota(self.harness({'META/ab_partitions.txt': listed + b'studybk\nstorsec\n', **radio}))
        self.assertFalse(ok)
        self.assertIn('names firmware no update may write: storsec, studybk', detail)
        changed = dict(radio, **{'RADIO/modem.img': b'other modem'})
        ok, detail = subject.check_firmware_ota(self.harness({'META/ab_partitions.txt': listed, **changed}))
        self.assertFalse(ok)
        self.assertIn('RADIO/modem.img is not the stock NON-HLOS.bin', detail)
        del changed['RADIO/modem.img']
        ok, detail = subject.check_firmware_ota(self.harness({'META/ab_partitions.txt': listed, **changed}))
        self.assertIn('lacks the modem image', detail)


class ConfigTests(unittest.TestCase):
    def test_committed_checks_are_valid_and_explained(self):
        document = json.loads((ROOT / 'config/fp6-image-checks.json').read_text())
        rules = subject.validate_rules(document)
        self.assertGreater(len(rules), 80)
        config = json.loads((ROOT / 'config/fp6-build.json').read_text())
        for rule in rules:
            for variant in rule.get('variants', []):
                self.assertIn(variant, config['variants'])
            for key in ('paths', 'files'):
                for path in rule.get(key, []):
                    self.assertRegex(path, r'^(SYSTEM|SYSTEM_EXT|PRODUCT|VENDOR|ODM|VENDOR_DLKM|SYSTEM_DLKM|'
                                           r'VENDOR_BOOT|INIT_BOOT|RECOVERY|META)/', rule['id'])

    def test_rule_documents_are_rejected_when_incomplete(self):
        document = json.loads((ROOT / 'config/fp6-image-checks.json').read_text())
        for change in ({'type': 'shell'}, {'why': ' '}, {'id': 'Bad Id'}):
            broken = copy.deepcopy(document)
            broken['rules'][0].update(change)
            with self.subTest(change=change):
                self.assertRaises(ValueError, subject.validate_rules, broken)
        broken = copy.deepcopy(document)
        broken['rules'].append(copy.deepcopy(broken['rules'][0]))
        self.assertRaises(ValueError, subject.validate_rules, broken)

    def test_rules_can_check_official_builds_only_or_the_others_only(self):
        self.assertTrue(subject.rule_applies({}, 'user', True))
        self.assertTrue(subject.rule_applies({'official': True}, 'user', True))
        self.assertFalse(subject.rule_applies({'official': True}, 'user', False))
        self.assertTrue(subject.rule_applies({'official': False}, 'userdebug', False))
        self.assertFalse(subject.rule_applies({'official': False}, 'userdebug', True))
        self.assertFalse(subject.rule_applies({'official': True, 'variants': ['userdebug']}, 'user', True))
        document = json.loads((ROOT / 'config/fp6-image-checks.json').read_text())
        broken = copy.deepcopy(document)
        broken['rules'][0]['official'] = 'yes'
        self.assertRaises(ValueError, subject.validate_rules, broken)

    def test_updater_rules_follow_the_updater_choice(self):
        # Without an Updater choice, as in records from before --updater, only official builds have it.
        self.assertTrue(subject.rule_applies({'updater': True}, 'user', True))
        self.assertFalse(subject.rule_applies({'updater': True}, 'user', False))
        self.assertTrue(subject.rule_applies({'updater': False}, 'user', False))
        # A test build with the Updater.
        self.assertTrue(subject.rule_applies({'updater': True}, 'user', False, True))
        self.assertFalse(subject.rule_applies({'updater': False}, 'user', False, True))
        self.assertFalse(subject.rule_applies({'official': True}, 'user', False, True))
        # An official build has it whatever its record says.
        self.assertTrue(subject.rule_applies({'updater': True}, 'user', True, False))
        self.assertFalse(subject.rule_applies({'updater': False}, 'user', True, False))
        for record, has in (({}, False), ({'official': True}, True), ({'updater': True}, True),
                            ({'official': False, 'updater': False}, False)):
            self.assertIs(has, subject.record_updater(record), record)
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        for rule_id in ('updater', 'updater-server', 'updater-pins', 'updater-permissions'):
            self.assertEqual((True, None), (rules[rule_id].get('updater'), rules[rule_id].get('official')), rule_id)
        self.assertEqual((False, None), (rules['no-updater'].get('updater'), rules['no-updater'].get('official')))
        document = json.loads((ROOT / 'config/fp6-image-checks.json').read_text())
        broken = copy.deepcopy(document)
        broken['rules'][0]['updater'] = 'yes'
        self.assertRaises(ValueError, subject.validate_rules, broken)

    def test_official_builds_need_the_camera_filter_in_trap_mode(self):
        rules = {r['id']: r for r in json.loads((ROOT / 'config/fp6-image-checks.json').read_text())['rules']}
        camera, bluetooth = rules['camera-provider-seccomp-enforced'], rules['bluetooth-seccomp-enforced']
        self.assertEqual(bluetooth['patterns'], camera['patterns'])
        self.assertFalse(subject.rule_applies(camera, 'user', False))
        self.assertTrue(subject.rule_applies(camera, 'user', True))
        # Official userdebug test builds may still log while the profile is collected.
        self.assertFalse(subject.rule_applies(camera, 'userdebug', True))
        with tempfile.TemporaryDirectory() as temp:
            for mode, ok in ((b'log-only', False), (b'trap', True)):
                v = Harness(Path(temp), {camera['file']: b'\x7fELF filter installed (%s)\x00' + mode + b'\x00'})
                self.addCleanup(v.tf.close)
                self.assertEqual(ok, subject.rule_binary_count(camera, v)[0], mode)

    def test_record_official_must_be_true_or_false(self):
        root = Path(tempfile.mkdtemp()); self.addCleanup(lambda: __import__('shutil').rmtree(root))
        (root / 'target-files.zip').write_bytes(b'tf')
        digest = hashlib.sha256(b'tf').hexdigest()
        (root / 'SHA256SUMS').write_text(f'{digest}  target-files.zip\n')
        record = {'release': False, 'signing': 'public-test-keys', 'never_lock': True, 'images': {},
                  'target_files': {'file': 'target-files.zip', 'sha256': digest}}
        class V:
            images, outside = root, {}
        for official, ok in ((None, True), (True, True), (False, True), ('true', False)):
            with self.subTest(official=official):
                V.record = dict(record, **({} if official is None else {'official': official}))
                self.assertEqual(ok, subject.check_record(V)[0])
        for fields, ok in (({'updater': True}, True), ({'updater': False}, True), ({'updater': 'true'}, False),
                           ({'official': True, 'updater': True}, True), ({'official': True, 'updater': False}, False)):
            with self.subTest(fields=fields):
                V.record = dict(record, **fields)
                self.assertEqual(ok, subject.check_record(V)[0])
        # A carried public test key must be the file SHA256SUMS lists.
        for entry, ok in (({'file': 'avb_pkmd.bin', 'sha256': digest}, False), ({'file': 'target-files.zip'}, False)):
            V.record = dict(record, avb_custom_key=entry)
            self.assertEqual(ok, subject.check_record(V)[0])
        (root / 'SHA256SUMS').write_text(f'{digest}  target-files.zip\n{digest}  avb_pkmd.bin\n')
        V.record = dict(record, avb_custom_key={'file': 'avb_pkmd.bin', 'sha256': digest})
        self.assertEqual((True, ''), subject.check_record(V))

    def test_build_config_is_consistent(self):
        config = json.loads((ROOT / 'config/fp6-build.json').read_text())
        self.assertIn(config['default_variant'], config['variants'])
        self.assertEqual('user', config['default_variant'])
        self.assertEqual([], config['variants']['user']['permissive_domains'])
        self.assertEqual({'boot', 'init_boot', 'recovery', 'vendor_boot', 'dtbo', 'pvmfw', 'vbmeta', 'vbmeta_system'},
                         set(config['images']['bootloader']))
        self.assertEqual(config['images']['bootloader'][-1], 'vbmeta')
        self.assertIn('make_f2fs', config['make_targets'])
        self.assertFalse(config['wipe']['validated'])
        data = bytearray(config['wipe']['images']['frp']['bytes'])
        data[-1] = 1
        self.assertEqual(config['wipe']['images']['frp']['sha256'], hashlib.sha256(bytes(data)).hexdigest())
        inventory = json.loads((ROOT / 'config/fp6-firmware-inventory.json').read_text())
        wipe = inventory['releases']['FP6.QREL.17.48.0']['images']['wipe']
        self.assertEqual(wipe['frp_for_factory.img']['sha256'], config['wipe']['images']['frp']['sha256'])
        self.assertEqual(wipe['userdata.img']['bytes'], config['wipe']['images']['userdata']['bytes'])


class VintfAndJdkTests(unittest.TestCase):
    STOCK = (b'<!-- Copyright -->\n<manifest version="1.0" type="device">\n'
             b'  <hal format="aidl">\n    <name>android.hardware.nfc</name>\n    <version>1</version>\n'
             b'    <interface>\n      <name>INfc</name>\n      <instance>default</instance>\n    </interface>\n'
             b'  </hal>\n</manifest>\n')
    ASSEMBLED = (b'<!--\n    Input:\n        files/nfc.xml\n-->\n<manifest version="9.0" type="device">\n'
                 b'    <hal format="aidl">\n        <name>android.hardware.nfc</name>\n'
                 b'        <fqname>INfc/default</fqname>\n    </hal>\n</manifest>\n')

    def test_assembled_fragment_declares_the_same(self):
        stock = subject.vintf_declarations(self.STOCK)
        for name, fragment, same in (
                ('assembled', self.ASSEMBLED, True),
                ('other instance', self.ASSEMBLED.replace(b'INfc/default', b'INfc/other'), False),
                ('other version', self.STOCK.replace(b'<version>1</version>', b'<version>2</version>'), False)):
            with self.subTest(fragment=name):
                self.assertEqual(same, stock == subject.vintf_declarations(fragment))

    def test_a_verify_step_is_current_only_while_its_report_shows_a_pass(self):
        from tests.build.test_image_package import fixture_workspace, run_plan
        from diamaneos_tools import image_package
        with tempfile.TemporaryDirectory() as temp:
            ctx = fixture_workspace(Path(temp))
            package = run_plan(ctx, image_package.plan(ctx))
            ctx.workspace.write_state('package', {'status': 'PASS', 'inputs_sha256': 'p', 'outputs': package})
            checks = [{'id': check, 'status': 'PASS'} for check in subject.REQUIRED_CHECKS]
            report = {'schema_version': 1, 'build_id': package['build_id'], 'sums_sha256': package['sums_sha256'],
                      'status': 'PASS', 'checked': len(checks), 'failed': 0, 'checks': checks}
            path = ctx.workspace.images / (package['build_id'] + '.verify.json')
            previous = {'outputs': {'report': str(path.relative_to(ctx.workspace.root))}}
            plan = subject.plan(ctx)
            path.write_text(json.dumps(report))
            self.assertTrue(plan.valid(previous))
            path.write_text(json.dumps(dict(report, status='FAIL', checks=[], checked=0)))
            self.assertFalse(plan.valid(previous))
            path.write_text('not json')
            self.assertFalse(plan.valid(previous))

    def test_failed_checks_stop_and_move_the_set_aside(self):
        from dataclasses import replace
        from tests.build.test_image_package import fixture_workspace, run_plan
        from diamaneos_tools import image_package
        with tempfile.TemporaryDirectory() as temp:
            ctx = replace(fixture_workspace(Path(temp)), echo=lambda line: None)
            package = run_plan(ctx, image_package.plan(ctx))
            ctx.workspace.write_state('package', {'status': 'PASS', 'inputs_sha256': 'p', 'outputs': package})
            images = ctx.workspace.root / package['directory']
            self.assertEqual(images.resolve(), (ctx.workspace.images / 'latest').resolve())
            # An earlier failed set, read-only as packaging leaves it, goes.
            older = ctx.workspace.images / 'older.failed'
            older.mkdir()
            (older / 'super.img').write_text('old')
            (older / 'super.img').chmod(0o440)
            report = {'schema_version': 1, 'build_id': package['build_id'], 'sums_sha256': package['sums_sha256'],
                      'status': 'FAIL', 'checked': 2, 'failed': 1,
                      'checks': [{'id': 'sums', 'status': 'PASS'}, {'id': 'avb-chain', 'status': 'FAIL', 'detail': 'no'}]}
            with mock.patch.object(subject, 'verify', return_value=report) as verifier, \
                    mock.patch.object(subject, 'kernel_prebuilts', return_value=(None, None)):
                with self.assertRaisesRegex(subject.CheckFailed, '1 of 2 checks failed. The image set moved to'):
                    run_plan(ctx, subject.plan(ctx))
                # The checks run the tools of the otatools.zip packaging unpacked.
                self.assertEqual(ctx.cache['otatools'][1], verifier.call_args.args[3].host_bin)
            self.assertFalse(images.exists())
            self.assertFalse(older.exists())
            self.assertTrue((images.parent / (package['build_id'] + '.failed') / 'build.json').is_file())
            self.assertFalse((ctx.workspace.images / 'latest').is_symlink())
            self.assertTrue((ctx.workspace.images / (package['build_id'] + '.verify.json')).is_file())

    def test_newest_jdk_is_chosen_numerically(self):
        with tempfile.TemporaryDirectory() as temp:
            src = Path(temp)
            for name in ('jdk8', 'jdk21', 'jdk11'):
                (src / 'prebuilts/jdk' / name / 'linux-x86/bin').mkdir(parents=True)
            env = subject.Tools(src / 'out/host', src, src / 'work').environment()
            self.assertTrue(env['JAVA_HOME'].endswith('jdk21/linux-x86'))


if __name__ == '__main__':
    unittest.main()
