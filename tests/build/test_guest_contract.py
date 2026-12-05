"""The vendored guest contract and release-critical parser cases."""
import ast
import hashlib
import sys
import tempfile
from pathlib import Path
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'src'))
from diamaneos_tools import guest_vm_contract as contract
from tests.build.test_image_verify import newc, rsa_test_key, signed_avb_image

DECODER = newc('dev', 'dev/console', 'proc', 'init')
FSVM = newc('bin', 'dev', 'mnt', 'proc', 'sys', 'init', 'bin/fsck.exfat', 'bin/fsck_msdos', 'bin/mkfs.exfat',
            'bin/newfs_msdos')


def pin(data):
    return len(data), hashlib.sha256(data).hexdigest()


class ContractTest(unittest.TestCase):
    def test_vendored_source_is_the_reviewed_shared_module(self):
        self.assertEqual(hashlib.sha256(Path(contract.__file__).read_bytes()).hexdigest(),
                         'c7810a020228d4831621b46d4bcb9066bdf13f398726feda47c70ee57ca36431')

    def test_role_digests_follow_the_build_variant(self):
        # Each variant has independently observed image bytes. User and userdebug programs differ.
        self.assertIs(contract.ROLE_DIGESTS, contract.role_digests('user'))
        self.assertIs(contract.ROLE_DIGESTS_USERDEBUG, contract.role_digests('userdebug'))
        self.assertNotEqual(contract.ROLE_DIGESTS['decoder_vm'], contract.ROLE_DIGESTS_USERDEBUG['decoder_vm'])

    def test_archives_have_one_empty_trailer_and_unique_names(self):
        good = newc('bin', 'dev', 'init')
        for data in [newc('init', 'init'), newc('init', trailer=False), good + newc('extra')]:
            with self.subTest(data=data[:110]):
                with self.assertRaises(ValueError):
                    contract.cpio_members(data)
        trailer = good.index(b'TRAILER!!!') - 110
        for offset, replacement in [(trailer + 54, b'00000004'), (54, b'7fffffff')]:
            with self.assertRaises(ValueError):
                contract.cpio_members(good[:offset] + replacement + good[offset + 8:])

    def test_sha512_partition_digest_is_not_supported_by_pvmfw(self):
        data, salt = b'image', b'salt'
        self.assertFalse(contract.hash_descriptor_matches(
            (len(data), 'sha512', salt, hashlib.sha512(salt + data).digest()), data))
        self.assertFalse(contract.hash_descriptor_matches(
            (len(data) - 1, 'sha256', salt, hashlib.sha256(salt + data).digest()), data))

    def test_rsa_signature_has_a_canonical_integer_encoding(self):
        modulus = rsa_test_key()[0]
        for attempt in range(32):
            data = b'kernel' + bytes([attempt])
            meta = contract.avb_vbmeta(signed_avb_image(data, [('boot', data, b'salt')]))
            signature = int.from_bytes(meta['signature'], 'big') + modulus
            if signature < 1 << (8 * len(meta['signature'])):
                self.assertEqual(contract.avb_signature_problem(meta), '')
                meta['signature'] = signature.to_bytes(len(meta['signature']), 'big')
                self.assertIn('canonical RSA range', contract.avb_signature_problem(meta))
                break
        else:
            self.fail('fixture needs a noncanonical encoding that fits the signature field')


class BuildGateTest(unittest.TestCase):
    """The virt APEX build compares each initramfs with the hand-written pin of its variant."""

    def setUp(self):
        pins = {'decoder_vm': pin(DECODER), 'fsvm': pin(FSVM)}
        for name, value in [('ROLE_DIGESTS', dict(pins)), ('ROLE_DIGESTS_USERDEBUG', dict(pins))]:
            patch = mock.patch.object(contract, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def run_check(self, variant, decoder, fsvm):
        with tempfile.TemporaryDirectory() as folder:
            inputs = Path(folder, 'in')
            out = Path(folder, 'out')
            inputs.mkdir()
            out.mkdir()
            (inputs / 'decoder').write_bytes(decoder)
            (inputs / 'fsvm').write_bytes(fsvm)
            try:
                contract.main(['check', '--variant', variant, '--decoder-vm', str(inputs / 'decoder'),
                               '--fsvm', str(inputs / 'fsvm'), '--out-dir', str(out)])
                message = ''
            except SystemExit as stop:
                message = str(stop.code)
            return message, {path.name: path.read_bytes() for path in out.iterdir()}

    def test_pinned_images_pass_unchanged(self):
        for variant in ('user', 'userdebug'):
            message, written = self.run_check(variant, DECODER, FSVM)
            self.assertEqual(message, '')
            self.assertEqual(written, {'decoder_vm_initrd.img': DECODER, 'fsvm_initrd.img': FSVM})

    def test_changed_image_fails_with_the_pin_to_renew(self):
        changed = DECODER.replace(b'\x7fELFfixture', b'\x7fELFfixturf')
        contract.ROLE_DIGESTS_USERDEBUG['fsvm'] = (1, '00' * 32)
        message, written = self.run_check('userdebug', changed, FSVM)
        self.assertEqual(written, {})
        size, digest = pin(changed)
        self.assertIn(f'decoder_vm: built {size} bytes, SHA-256 {digest}', message)
        self.assertIn('fsvm: built', message)
        self.assertIn('  packages/modules/Virtualization/build/apex/guest_vm_contract.py\n', message)
        block = message[message.index('ROLE_DIGESTS_USERDEBUG = {'):]
        self.assertEqual(ast.literal_eval(block.split(' = ', 1)[1]), {'decoder_vm': pin(changed), 'fsvm': pin(FSVM)})

    def test_variants_check_their_own_pins(self):
        contract.ROLE_DIGESTS_USERDEBUG['decoder_vm'] = (1, '00' * 32)
        self.assertEqual(self.run_check('user', DECODER, FSVM)[0], '')
        self.assertIn('\nROLE_DIGESTS_USERDEBUG = {', self.run_check('userdebug', DECODER, FSVM)[0])
        contract.ROLE_DIGESTS['fsvm'] = (1, '00' * 32)
        self.assertIn('The eng protected guest', self.run_check('eng', DECODER, FSVM)[0])
        self.assertIn('\nROLE_DIGESTS = {', self.run_check('eng', DECODER, FSVM)[0])

    def test_structural_change_is_never_offered_as_a_renewal(self):
        message, written = self.run_check('user', newc('dev', 'dev/console', 'proc', 'init', 'extra'), FSVM)
        self.assertEqual(written, {})
        self.assertIn('not the decoder_vm initramfs', message)
        self.assertNotIn('ROLE_DIGESTS', message)
