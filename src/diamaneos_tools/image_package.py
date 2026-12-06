"""Package a built FP6 test image set: one coherent set from target-files.

The build's target-files archive is the image authority for the OS: its IMAGES/
were made together by the build (the AVB descriptors match them), and super.img
is built from the same archive. Nothing is repacked. The firmware is
Fairphone's, copied byte for byte from the factory package the vendor step
authenticated and checked against the hashes the firmware inventory pins. The
wipe and reset images are generated deterministically, and build.json records
what the set was made from.
"""
from __future__ import annotations

import datetime
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import struct
import zipfile

from . import firmware, flash_all, product_inputs
from . import build_workspace as bw
from .build_workspace import Action, BuildStepError, CheckFailed

SUMS = 'SHA256SUMS'
# The parts of config/fp6-build.json packaging depends on.
PACKAGE_CONFIG = ('product', 'device', 'images', 'wipe', 'slot', 'firmware')
RECORD = 'build.json'
TARGET_FILES_COPY = 'target-files.zip'
OTATOOLS_COPY = 'otatools.zip'
# The resolved manifest (repo manifest -r) of the source the set was built from.
MANIFEST_COPY = 'resolved-manifest.xml'
# The AVB public key that signs vbmeta.img, which a lock installs as avb_custom_key.
KEY_FILE = 'avb_pkmd.bin'


def image_names(config: dict) -> list[str]:
    images = config['images']
    return images['bootloader'] + images['logical'] + images['extra']


def reserved_names(config: dict) -> set[str]:
    """Files of an image set that are not stock firmware."""
    names = {f'{n}.img' for n in image_names(config) + ['super']}
    names |= {i['image'] for i in config['wipe']['images'].values()}
    names |= {i['image'] for i in config['firmware']['reset'].values()}
    return names | {RECORD, SUMS, TARGET_FILES_COPY, OTATOOLS_COPY, MANIFEST_COPY, KEY_FILE}


def vbmeta_key(path: Path) -> bytes:
    """The public key vbmeta.img embeds (avb_vbmeta_image.h), in the format of avb_pkmd.bin."""
    with path.open('rb') as image:
        header = image.read(256)
        if len(header) < 256 or header[:4] != b'AVB0':
            raise CheckFailed(f'{path.name} has no vbmeta header')
        authentication, = struct.unpack('>Q', header[12:20])
        offset, size = struct.unpack('>QQ', header[64:80])
        image.seek(256 + authentication + offset)
        key = image.read(size)
    if not size or len(key) != size:
        raise CheckFailed(f'{path.name} embeds no public key')
    return key


def check_firmware_names(names, config: dict) -> None:
    """Stock firmware keeps its stock file names. None may take the place of an
    image DiamaneOS builds or generates (the stock pvmfw.img, for one)."""
    clashes = sorted(set(names) & reserved_names(config))
    if clashes:
        raise BuildStepError('stock firmware would replace ' + ', '.join(clashes) + ' in the image set')


def build_id(outputs: dict) -> str:
    day = datetime.datetime.fromtimestamp(outputs['build_datetime'], datetime.timezone.utc).strftime('%Y%m%d')
    return f'{day}-{outputs["variant"]}-{outputs["build_identity"][:10]}'


def write_sums(directory: Path) -> str:
    lines = [f'{bw.sha_file(p)}  {p.name}' for p in sorted(directory.iterdir())
             if p.is_file() and p.name != SUMS]
    (directory / SUMS).write_text('\n'.join(lines) + '\n')
    return bw.sha_file(directory / SUMS)


def read_sums(directory: Path) -> dict:
    result = {}
    for line in (directory / SUMS).read_text().splitlines():
        digest, _, name = line.partition('  ')
        if not name or '/' in name or name in result:
            raise BuildStepError('malformed SHA256SUMS in ' + str(directory))
        result[name] = digest
    return result


def check_sums(directory: Path) -> bool:
    try:
        sums = read_sums(directory)
    except (OSError, BuildStepError):
        return False
    files = {p.name for p in directory.iterdir() if p.is_file() and p.name != SUMS}
    return files == set(sums) and all(bw.sha_file(directory / n) == d for n, d in sums.items())


def same_build(directory: Path, android_outputs: dict, firmware_plan: dict | None = None,
               config_sha256: str | None = None) -> bool:
    """An existing image set may be reused only if it is intact and was made
    from exactly this build's target-files and identity, with this firmware
    and this packaging configuration (device, images, wipe, slot, firmware policy)."""
    if not check_sums(directory):
        return False
    try:
        record = json.loads((directory / RECORD).read_bytes())
    except (OSError, ValueError):
        return False
    if config_sha256 is not None and record.get('packaging_config_sha256') != config_sha256:
        return False
    if firmware_plan is not None:
        carried = record.get('firmware') or {}
        if (carried.get('release') != firmware_plan['release'] or carried.get('steps') != firmware_plan['steps']
                or carried.get('images') != {n: i['sha256'] for n, i in firmware_plan['images'].items()}):
            return False
    tool = android_outputs.get('otatools')
    return (record.get('target_files', {}).get('sha256') == android_outputs['target_files_sha256']
            and (record.get('otatools') or {}).get('sha256') == (tool or {}).get('sha256')
            and record.get('build_identity') == android_outputs['build_identity'])


def zeros(path: Path, size: int) -> None:
    with path.open('wb') as stream:
        stream.truncate(size)


def misc_image(image: dict) -> bytes:
    """Zeros of the declared size with the declared request (its text and a NUL) at its offset."""
    request = image['request']
    text = request['text'].encode('ascii') + b'\0'
    data = bytearray(image['bytes'])
    data[request['offset']:request['offset'] + len(text)] = text
    return bytes(data)


def frp_image(path: Path, size: int) -> None:
    """Stock frp_for_factory.img: zeros, last byte 1 (OEM unlocking allowed)."""
    data = bytearray(size)
    data[-1] = 1
    path.write_bytes(bytes(data))


def public_vendor_outputs(outputs: dict) -> dict:
    """The vendor step outputs for build.json, without workspace paths: the
    factory package is recorded by file name (its SHA-256 is recorded too), so
    the same sources give the same record on every host and workspace."""
    record = dict(outputs)
    if record.get('factory_zip'):
        record['factory_zip'] = Path(record['factory_zip']).name
    return record


def stock_partition_size(factory_zip: Path, label: str) -> int | None:
    """A partition's size in the factory package's partition table
    (images/rawprogram*.xml), or None when the package does not list it."""
    import xml.etree.ElementTree as ET
    sizes = set()
    with zipfile.ZipFile(factory_zip) as archive:
        for name in archive.namelist():
            if PurePosixPath(name).parent.name == 'images' and PurePosixPath(name).name.startswith('rawprogram') \
                    and name.endswith('.xml'):
                for entry in ET.fromstring(archive.read(name)):
                    if entry.get('label') == label and entry.get('num_partition_sectors'):
                        sizes.add(int(entry.get('num_partition_sectors')) * int(entry.get('SECTOR_SIZE_IN_BYTES', '4096')))
    if len(sizes) > 1:
        raise BuildStepError(f'the stock partition table gives {label} more than one size')
    return sizes.pop() if sizes else None


def fstab_entries(text: str) -> dict:
    entries = {}
    for line in text.splitlines():
        fields = line.split()
        if len(fields) >= 5 and not fields[0].startswith('#'):
            entries[fields[1]] = {'type': fields[2], 'flags': fields[4].split(',')}
    return entries


def check_wipe_against_fstab(fstab: str, wipe: dict) -> None:
    """The wipe images must suit the device's own mount table."""
    entries = fstab_entries(fstab)
    data, metadata = entries.get('/data'), entries.get('/metadata')
    if data is None or 'formattable' not in data['flags']:
        raise BuildStepError('the device fstab does not let first boot format /data. The zeroed userdata image needs it')
    if metadata is None or metadata['type'] != wipe['images']['metadata']['kind']:
        raise BuildStepError('the metadata image type does not match the device fstab')


def factory_package(ws) -> Path:
    """The factory package the vendor step authenticated."""
    vendor = ws.passed('vendor')
    name = vendor['outputs'].get('factory_zip') if vendor else None
    path = Path(name) if name else None
    if path is None or not path.is_file():
        raise BuildStepError('packaging needs the factory package the vendor step used: the firmware comes from it'
                             + (f' ({path.name} is gone)' if path else '') + '. Run "diamaneos build vendor" again')
    return path


def plan(ctx):
    from .build_steps import StepPlan, find_target_files, otatools_bin  # noqa: F401  (StepPlan type)
    ws, config = ctx.workspace, ctx.config
    android = ws.passed('android')
    vendor = ws.passed('vendor')
    inventory = ctx.firmware_inventory or firmware.load_inventory()
    code = bw.digest([bw.sha_file(Path(__file__)), bw.sha_file(Path(flash_all.__file__))])
    inputs = None if android is None else {
        'android': android['outputs'], 'build_config': bw.digest({k: config.get(k) for k in PACKAGE_CONFIG}),
        'code': code, 'firmware': {'inventory': bw.digest(inventory), 'code': bw.sha_file(Path(firmware.__file__)),
                                   'factory_sha256': vendor['outputs'].get('factory_sha256') if vendor else None}}
    names = image_names(config)
    wipe = config['wipe']
    state = {}

    def paths():
        out = android['outputs']
        identifier = build_id(out)
        final = ws.images / identifier
        return out, identifier, final, ws.images / (identifier + '.partial')

    def prepare():
        out, identifier, final, partial = paths()
        target_files = ws.root / out['target_files']
        if bw.sha_file(target_files) != out['target_files_sha256']:
            raise BuildStepError('the target-files archive changed after the build. Run "diamaneos build android" again')
        tool = out.get('otatools')
        if not tool:
            raise BuildStepError('the Android build record lacks its otatools archive')
        if bw.sha_file(ws.root / tool['file']) != tool['sha256']:
            raise BuildStepError('otatools changed after the recorded Android build')
        try:
            firmware_plan = firmware.plan(inventory, config['firmware'])
        except firmware.FirmwareError as error:
            raise BuildStepError(f'the firmware inventory is inconsistent: {error}') from error
        stock_build = ctx.environment['device_inputs']['selected_stock_build']
        if firmware_plan['release'] != stock_build:
            raise BuildStepError(f'the firmware inventory selects {firmware_plan["release"]}, but the vendor files '
                                 f'come from {stock_build}: firmware and vendor files must come from one release')
        problems = firmware.anti_rollback_problems(inventory, firmware_plan['release'])
        if problems:
            raise BuildStepError('the firmware would lower a Qualcomm anti-rollback version: ' + '; '.join(problems))
        check_firmware_names(firmware_plan['images'], config)
        state.update(target_files=target_files, identifier=identifier, final=final, partial=partial,
                     firmware_plan=firmware_plan,
                     reuse=final.is_dir() and same_build(final, out, firmware_plan, inputs['build_config']))
        if final.exists() and not state['reuse']:
            raise BuildStepError(f'{final} exists but is not this build (its record, packaging configuration or '
                                 'SHA256SUMS differ). Move it aside')
        if partial.exists():
            shutil.rmtree(partial)
        if not state['reuse']:
            partial.mkdir(parents=True)

    def export():
        if state['reuse']:
            return
        with zipfile.ZipFile(state['target_files']) as archive:
            members = set(archive.namelist())
            for name in names:
                member = f'IMAGES/{name}.img'
                if member not in members:
                    raise BuildStepError('target-files lacks ' + member)
                with archive.open(member) as source, (state['partial'] / f'{name}.img').open('wb') as target:
                    shutil.copyfileobj(source, target, 16 * 1024 * 1024)
            fstab = archive.read(wipe['fstab']).decode('utf-8', 'replace')
        check_wipe_against_fstab(fstab, wipe)

    def firmware_images():
        if state['reuse']:
            return
        factory = factory_package(ws)
        try:
            firmware.stage(factory, inventory, state['firmware_plan'], state['partial'])
        except firmware.FirmwareError as error:
            raise BuildStepError(f'stock firmware: {error}') from error
        reset = {}
        for name, image in config['firmware']['reset'].items():
            size = stock_partition_size(factory, image['partition_label'])
            if size != image['bytes']:
                raise BuildStepError(f'the {name} image is {image["bytes"]} bytes but the stock partition table '
                                     f'says {size}')
            path = state['partial'] / image['image']
            zeros(path, image['bytes'])
            reset[name] = {'file': image['image'], 'sha256': bw.sha_file(path)}
        state['firmware_record'] = firmware.record(state['firmware_plan'], inventory, reset)

    def super_image():
        if state['reuse']:
            return
        tools = otatools_bin(ctx)
        runner = bw.Runner(ctx.allow_network, ctx.echo, ws.work / 'tmp')
        # build_super_image finds lpmake through PATH.
        runner.run(Action('Run build_super_image', detail='super.img from the same target-files',
                          argv=[tools / 'build_super_image', state['target_files'],
                                state['partial'] / 'super.img'],
                          env={'PATH': os.pathsep.join([str(tools), os.environ.get('PATH', '')])}),
                   ctx.cache['log'])

    def wipe_images():
        if state['reuse']:
            return
        images = wipe['images']
        for name, image in images.items():
            if image['kind'] == 'zeros':
                zeros(state['partial'] / image['image'], image['bytes'])
            elif image['kind'] == 'misc':
                (state['partial'] / image['image']).write_bytes(misc_image(image))
        factory = factory_package(ws)
        checked = {}
        for name, image in images.items():
            if image.get('partition_label'):
                size = stock_partition_size(factory, image['partition_label'])
                if size != image['bytes']:
                    raise BuildStepError(f'the {name} image is {image["bytes"]} bytes but the stock partition '
                                         f'table says {size}')
                checked[name] = True
        state['partition_table_checked'] = checked
        frp = state['partial'] / images['frp']['image']
        frp_image(frp, images['frp']['bytes'])
        if bw.sha_file(frp) != images['frp']['sha256']:
            raise BuildStepError('the FRP image differs from the stock factory image')
        metadata = images['metadata']
        runner = bw.Runner(ctx.allow_network, ctx.echo, ws.work / 'tmp')
        runner.run(Action('Run make_f2fs', detail='the empty metadata filesystem, fixed UUID, time and seed',
                          argv=[otatools_bin(ctx) / 'make_f2fs', '-g', 'android', '-r',
                                '-T', str(android['outputs']['build_datetime']), '-U', metadata['uuid'],
                                '-l', metadata['label'], '-S', str(metadata['bytes']),
                                state['partial'] / metadata['image']]), ctx.cache['log'])

    def record():
        if state['reuse']:
            return
        out = android['outputs']
        sync, vendor = ws.passed('sync'), ws.passed('vendor')
        if sync is None:
            raise BuildStepError('the sync step has no passed record. Run "diamaneos build sync" again')
        shutil.copy2(state['target_files'], state['partial'] / TARGET_FILES_COPY)
        tool = out['otatools']
        shutil.copy2(ws.root / tool['file'], state['partial'] / OTATOOLS_COPY)
        if bw.sha_file(state['partial'] / OTATOOLS_COPY) != tool['sha256']:
            raise BuildStepError('otatools changed during packaging')
        shutil.copyfile(ctx.resolved_manifest, state['partial'] / MANIFEST_COPY)
        if bw.sha_file(state['partial'] / MANIFEST_COPY) != sync['outputs'].get('resolved_manifest_sha256'):
            raise BuildStepError('the recorded resolved manifest changed. Run "diamaneos build all" again')
        # The tools that built the Android images are in their build identity.
        # Packaging may run from a later checkout and is recorded beside them.
        tools = out.get('tools') or {'commit': None, 'clean': None}
        packaging_tools = product_inputs.tools_identity()
        official = out.get('official') is True
        # Official builds always have the Updater. Records from before --updater say only "official".
        updater = official or out.get('updater') is True
        # Projects the Android build took with local changes (never official).
        modified = out.get('modified') or []
        deviations = sync['outputs'].get('deviations') or []
        if official and (modified or deviations or sync['outputs'].get('modified')):
            raise BuildStepError('the Android step built official images, but the source record now has local '
                                 'changes or deviations. Run "diamaneos build all --official" again')
        skew = out.get('tools_skew') or ctx.cache.get('tools_skew')
        # Vendor files a build that is not official kept from an earlier source.
        vendor_source = ((vendor or {}).get('inputs') or {}).get('sync')
        same_source = vendor_source == sync['outputs'].get('project_map_sha256')
        # "manual": a plain m built the images and "build package" recorded them.
        android_build = out.get('android_build', 'tools')
        value = {
            'schema_version': 1, 'build_id': state['identifier'], 'product': config['product'],
            'device': config['device'], 'release': False, 'signing': 'public-test-keys', 'never_lock': True,
            'notice': 'Test build signed with public test keys. Keep the bootloader unlocked.'
                      + (' Official build: its Updater checks for updates but installs none while the build is '
                         'signed with public test keys.' if official else
                         ' Its Updater checks for updates but installs none while the build is signed with public '
                         'test keys.' if updater else '')
                      + (' ' + out['ota_test']['notice'] if out.get('ota_test') else ''),
            'official': official, 'updater': updater,
            # An OTA test build N+1 names its base build N. Release signing refuses it.
            **({'ota_test': out['ota_test']} if out.get('ota_test') else {}),
            'variant': out['variant'], 'lunch': out['lunch'], 'build_number': out['build_number'],
            'build_datetime': out['build_datetime'], 'build_identity': out['build_identity'],
            'source_identity': out.get('source_identity'),
            'tools': tools, 'packaging_tools': packaging_tools, 'modified': modified, 'android_build': android_build,
            **({'tools_skew': skew} if skew else {}),
            'reproducible': bool(tools.get('clean') and packaging_tools.get('clean') and not modified
                                 and not deviations and not skew and same_source
                                 and android_build == 'tools' and tools.get('commit') == packaging_tools.get('commit')),
            'environment': {'id': ctx.environment['environment_id'], 'sha256': ctx.environment_sha256,
                            'project_inputs': ctx.project_inputs},
            'source': sync['outputs'],
            'manifest': {'url': sync['outputs'].get('manifest_url'), 'branch': sync['outputs'].get('manifest_branch'),
                         'commit': sync['outputs'].get('manifest_commit'), 'file': MANIFEST_COPY,
                         'resolved_sha256': sync['outputs'].get('resolved_manifest_sha256')},
            'kernel_prebuilts': {'path': product_inputs.KERNEL_PREBUILTS,
                                 'commit': sync['outputs'].get('kernel_prebuilts_commit')},
            'generated_inputs': {'descriptor_sha256': out['descriptor_sha256'],
                                 'vendor': public_vendor_outputs(vendor['outputs']) if vendor else None,
                                 'vendor_made_from_this_source': same_source},
            'stock_build': ctx.environment['device_inputs']['selected_stock_build'],
            'target_files': {'file': TARGET_FILES_COPY, 'sha256': out['target_files_sha256']},
            'otatools': {'file': OTATOOLS_COPY, 'sha256': tool['sha256']},
            'network_isolation': out['network_isolation'], 'host': ctx.host,
            'images': {name: bw.sha_file(state['partial'] / f'{name}.img') for name in names + ['super']},
            'wipe': {'validated': wipe['validated'],
                     'partition_table_checked': state.get('partition_table_checked', {}),
                     'images': {k: {'file': v['image'], 'sha256': bw.sha_file(state['partial'] / v['image'])}
                                for k, v in wipe['images'].items()}},
            'flash': {'slot': config['slot'], 'bootloader': config['images']['bootloader'],
                      'logical': config['images']['logical']},
            'packaging_config_sha256': inputs['build_config'],
            'firmware': dict(state['firmware_record'], validated=config['firmware']['validated']),
        }
        if 'vbmeta' in config['images']['bootloader']:
            # The public test key, for a lock after the scripts' warning.
            key = vbmeta_key(state['partial'] / 'vbmeta.img')
            bw.write_atomic(state['partial'] / KEY_FILE, key, 0o640)
            value['avb_custom_key'] = {'file': KEY_FILE, 'sha256': bw.sha_file(state['partial'] / KEY_FILE)}
        bw.write_atomic(state['partial'] / RECORD, bw.encoded(value), 0o640)
        # From the record as it reads back, so the scripts and flash-steps agree on the order.
        for name, text in flash_all.scripts(json.loads(bw.encoded(value))).items():
            bw.write_atomic(state['partial'] / name, text.encode(), 0o640)
        write_sums(state['partial'])

    def publish():
        if not state['reuse']:
            # Read-only, and flash-all.sh stays executable so "./flash-all.sh" runs from the set.
            for p in state['partial'].iterdir():
                p.chmod(0o550 if p.name == flash_all.SH else 0o440)
            state['partial'].rename(state['final'])
        latest = ws.images / 'latest'
        temporary = ws.images / '.latest'
        temporary.unlink(missing_ok=True)
        temporary.symlink_to(state['identifier'])
        os.replace(temporary, latest)

    def unpack_tools():
        if not state['reuse']:
            otatools_bin(ctx)

    actions = [Action('Check target-files', func=prepare, detail='the target-files archive recorded by the build'),
               Action('Unpack the host tools', func=unpack_tools,
                      detail="the build's otatools.zip, checked against its recorded hash"),
               Action('Export the images', func=export, detail='the partition images from target-files'),
               Action('Copy the firmware', func=firmware_images,
                      detail='the stock firmware from the factory package, checked against the inventory, and the '
                             'modem file system reset images'),
               Action('Build super.img', func=super_image),
               Action('Make the wipe images', func=wipe_images, detail='userdata, metadata, FRP, misc'),
               Action('Write build.json and SHA256SUMS', func=record),
               Action('Publish the image directory', func=publish)]

    def outputs():
        return {'build_id': state['identifier'], 'directory': str(state['final'].relative_to(ws.root)),
                'sums_sha256': bw.sha_file(state['final'] / SUMS)}

    def valid(previous):
        # Every listed file, not only the list: hashed once per command.
        directory = ws.root / previous['outputs']['directory']
        if not directory.is_dir() or bw.sha_file(directory / SUMS) != previous['outputs']['sums_sha256']:
            return False
        checked = ctx.cache.setdefault('package_sums_checked', {})
        key = (str(directory), previous['outputs']['sums_sha256'])
        if key not in checked:
            checked[key] = check_sums(directory)
        return checked[key]

    return StepPlan('package', inputs, actions, outputs, valid, waiting_for=None if android else 'android')
