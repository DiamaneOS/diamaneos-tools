"""Build a DiamaneOS test image in one workspace.

The steps are sync, vendor, android, package and verify. "all" runs them in
order and skips steps whose inputs did not change. Every step checks what it
consumes and records what it produced. The kernel comes from the kernel
prebuilts in the manifest, and "build kernel" builds it from source for
maintainers. --dry-run prints the plan.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass, field, replace
import hashlib
import json
import os
from pathlib import Path
import datetime as _dt
import re
import shutil
import stat
import subprocess
import sys
import urllib.parse
import urllib.request
import zipfile

from . import build, devices, ota_test, patches, policy_provenance, product_inputs, source_sync
from . import build_workspace as bw
from .build_workspace import Action, BuildStepError, CheckFailed, HostError, UsageError

ROOT = bw.ROOT
DIAMANEOS = ROOT / 'bin' / 'diamaneos'
HOST_BIN = Path('host/linux-x86/bin')
NAME = re.compile(r'[A-Za-z0-9_.+-]{1,128}')
BUILD_NUMBER = re.compile(r'[A-Za-z0-9._-]{1,64}')
# Official builds carry a release number as GrapheneOS does: the release date and a two-digit serial.
RELEASE_NUMBER = re.compile(r'(20[0-9]{2})(0[1-9]|1[0-2])(0[1-9]|[12][0-9]|3[01])[0-9]{2}')
# Build number of the host image tools (aapt2 and friends), fixed so their
# bytes do not depend on the build day.
HOST_TOOLS_BUILD_NUMBER = 'diamaneos-host-tools'
HOST_TOOLS_OUT = 'image-tools'
# lunch and m run in their own shell so build/envsetup.sh cannot change the
# environment of later checks (it sets T, for example). Values come in
# through environment variables, never through the script text.
HOST_TOOLS_SCRIPT = ('source build/envsetup.sh >/dev/null && lunch "$DIAMANEOS_LUNCH" '
                     '&& m $DIAMANEOS_JOBS $DIAMANEOS_TARGETS')
ANDROID_SCRIPT = ('source build/envsetup.sh >/dev/null && lunch "$DIAMANEOS_LUNCH" '
                  '&& { [ ! -d "$OUT_DIR/target/product/$DIAMANEOS_PRODUCT" ] || m $DIAMANEOS_JOBS installclean; } '
                  '&& m $DIAMANEOS_JOBS $DIAMANEOS_TARGETS')
KERNEL_RECIPES = ('kernel-sources-fp6.json', 'fp6-kernel-build.json', 'fp6-kernel-dt.json', 'fp6-kernel-packaging.json',
                  'fp6-kernel-qcacld.config', 'kernel-policy-fp6.json', 'kernel-vendor-policy-fp6.json',
                  'fp6-minimal/vendor-files.json')
# The kernel the Android build takes is the production profile. The development profile skips the production tier of
# the policy and the debug profile has the debug aids on, and neither is published.
KERNEL_PROFILE = 'production'
KERNEL_CODE = ('datad_selection.py', 'devices.py', 'kernel.py', 'kernel_build.py', 'kernel_config.py', 'kernel_dt.py', 'kernel_interfaces.py',
               'kernel_kbuild.py', 'kernel_package.py', 'kernel_util.py', 'process.py', 'product_inputs.py', 'safe_json.py',
               'vendor.py', 'vendor_extract.py', 'vendor_files.py')
VENDOR_CODE = ('vendor.py', 'vendor_extract.py', 'vendor_files.py', 'vendor_product.py',
               'carrier_data.py', 'datad_selection.py', 'firmware.py', 'firmware_release.py', 'safe_json.py')
# The parts of the device's build settings (config/fp6-build.json) each step
# depends on. Editing another part (flash texts, say) does not rebuild anything.
ANDROID_CONFIG = ('product', 'release_config', 'variants', 'out_dir', 'make_targets', 'build_identity',
                  'target_files')
# Earlier steps each step consumes. A single step refuses stale ones.
DEPENDS = {'sync': (), 'kernel': (), 'vendor': ('sync',), 'android': ('sync', 'vendor'),
           'package': ('sync', 'vendor', 'android'),
           'verify': ('sync', 'vendor', 'android', 'package')}
# What the Android build takes from the sync: the exact source tree, the
# manifest commit and the kernel prebuilts commit.
SOURCE_KEYS = ('project_map_sha256', 'resolved_manifest_sha256', 'manifest_commit', 'kernel_prebuilts_commit')
MAX_UNKNOWN_DOWNLOAD = 16 * 1024 * 1024
# An official build (DIAMANEOS_OFFICIAL_BUILD=true, read by vendor/diamaneos
# product.mk) includes the Updater, which checks DiamaneOS's update server. The
# workspace remembers --official in this state file, so the builder's workspace
# stays official. --no-official removes it.
OFFICIAL_FLAG = 'DIAMANEOS_OFFICIAL_BUILD'
OFFICIAL_MARKER = 'official'
# --updater adds the Updater to a test build of DiamaneOS's builder, so it is
# tested like the rest (DIAMANEOS_UPDATER=true, read by product.mk next to the
# official flag). An official build always includes it. The workspace remembers
# --updater as it does --official.
UPDATER_FLAG = 'DIAMANEOS_UPDATER'
UPDATER_MARKER = 'updater'
# The open data stack: the vendor tree is made without the stock nicmd files. Step records and identities name it.
DATAD_RECORD = {'datad': True}
# Long transfers from android.googlesource.com break off over HTTP/2 ("bytes of
# body are still expected"), and repo then retries the project with every
# branch, which for the large prebuilt repositories never finishes. HTTP/1.1
# and a few retries of the pinned fetch get through.
GIT_HTTP = {'GIT_CONFIG_COUNT': '1', 'GIT_CONFIG_KEY_0': 'http.version', 'GIT_CONFIG_VALUE_0': 'HTTP/1.1'}
# The manifest's copy of these tools. The vendor selection and the image checks
# must match the device tree the same manifest selects, so the running tools
# must contain the commit the sync checked out there.
TOOLS_PROJECT = 'tools/diamaneos'
# The steps that use the tools' recipes and checks against the synced source.
TOOLS_CHECKED = ('vendor', 'android', 'package', 'verify')
# Set for a command that starts again because its sync moved the running tools.
RESTARTED = 'DIAMANEOS_TOOLS_RESTARTED'
# A build by hand: what packaging and the image checks need from out/.
MANUAL_TARGETS = 'm droid target-files-package otatools-package'
# The partition trees m installs in the product's out directory, and where the target-files archive holds them.
STAGED_TREES = {'system': 'SYSTEM', 'system_ext': 'SYSTEM_EXT', 'product': 'PRODUCT', 'vendor': 'VENDOR',
                'odm': 'ODM', 'vendor_dlkm': 'VENDOR_DLKM', 'odm_dlkm': 'ODM_DLKM', 'system_dlkm': 'SYSTEM_DLKM'}


class ToolsUpdated(Exception):
    """The sync moved the tools checkout this command runs from."""

    def __init__(self, message: str, commit: str):
        super().__init__(message)
        self.commit = commit


def launcher() -> str:
    """bin/diamaneos as the user runs it: relative from a directory that holds it, as
    tools/diamaneos/bin/diamaneos from the source root, absolute from elsewhere."""
    path = ROOT / 'bin/diamaneos'
    try:
        return str(path.relative_to(Path.cwd().resolve()))
    except ValueError:
        return str(path)


def code_hashes(names):
    return {name: bw.sha_file(ROOT / 'src/diamaneos_tools' / name) for name in names}


def config_hashes(names):
    return {name: bw.sha_file(ROOT / 'config' / name) for name in names}


def config_subset(config: dict, keys) -> str:
    return bw.digest({key: config.get(key) for key in keys})


@dataclass
class Context:
    workspace: bw.Workspace
    environment_path: Path
    environment: dict
    environment_raw: bytes
    config: dict
    config_raw: bytes
    variant: str
    device: devices.Device | None = None
    jobs: int | None = None
    allow_network: bool = False
    factory_zip: Path | None = None
    shallow: bool = False
    echo: object = print
    dry_run: bool = False
    host: dict | None = None
    # False when the variant is the default because the command named none.
    variant_given: bool = True
    # An official build: the Android step sets DIAMANEOS_OFFICIAL_BUILD=true.
    official: bool = False
    # False when the choice comes from the workspace because the command named none.
    official_given: bool = True
    # A build that is not official includes the Updater too (--updater).
    updater: bool = False
    updater_given: bool = True
    # Set only to check a prerequisite with the build number it was built with.
    build_number: str | None = None
    # A recorded resolved manifest to reproduce (build sync --resolved-manifest).
    pinned: source_sync.PinnedManifest | None = None
    # A published release built from its signed tag (--release): the manifest at refs/tags/RELEASE.
    release: str | None = None
    # The stock firmware inventory (default: config/fp6-firmware-inventory.json).
    firmware_inventory: dict | None = None
    # The tools commit this command started with (its code is that commit's).
    tools_commit: str | None = None
    # SHA-256 of the tools' own input files the environment names, for build.json.
    project_inputs: dict = field(default_factory=dict)
    # The command started again after its sync moved the running tools.
    restarted: bool = False
    # The OTA test build N+1 of this base build N (ota_test.base_facts): N's tree, a later date, a higher number.
    ota_successor: dict | None = None
    # sync checks the checkout as it is (after a plain "repo sync") instead of
    # running repo itself: "build vendor" and "build package" on their own.
    check_only: bool = False
    # android records the build a plain "m" left in out/ instead of building
    # ("build package" after a manual build).
    manual: bool = False
    cache: dict = field(default_factory=dict)

    @property
    def environment_sha256(self) -> str:
        return hashlib.sha256(self.environment_raw).hexdigest()

    @property
    def out(self) -> Path:
        return self.workspace.src / self.config['out_dir']

    @property
    def host_tools_out(self) -> Path:
        """The image tools' own out directory. GrapheneOS's envsetup.sh gives a build by hand the build
        number and date it finds in out/soong and out/, so the tools keep theirs apart. It stays in the
        source, so the paths built into the tools are the same in every workspace."""
        return self.out / HOST_TOOLS_OUT

    @property
    def host_bin(self) -> Path:
        return self.host_tools_out / HOST_BIN

    @property
    def resolved_manifest(self) -> Path:
        """The resolved manifest (repo manifest -r) the last sync recorded."""
        return self.workspace.state_dir / 'resolved-manifest.xml'

    @property
    def pinned_manifest(self) -> Path:
        """Where a pinned sync keeps the resolved manifest it gives repo sync -m."""
        return self.workspace.state_dir / 'pinned-manifest.xml'

    @property
    def follows_branch(self) -> bool:
        """The manifest is a branch without a pinned manifest commit."""
        manifest = self.environment['manifest']
        return 'revision' not in manifest and not manifest['branch'].startswith('refs/tags/')

    def jobs_for(self, cap=None) -> int:
        memory = (self.host or {}).get('memory_bytes')
        return bw.default_jobs(self.jobs, memory, cap)


@dataclass
class StepPlan:
    name: str
    inputs: dict | None
    actions: list
    outputs: object
    valid: object
    waiting_for: str | None = None
    # Optional: whether a passed record's inputs are as good as these (called
    # with the recorded inputs when their digest differs).
    accepts: object = None


def inputs_current(plan: 'StepPlan', passed: dict) -> bool:
    if passed.get('inputs_sha256') == bw.digest(plan.inputs):
        return True
    return bool(plan.accepts and isinstance(passed.get('inputs'), dict) and plan.accepts(passed['inputs']))


# ----------------------------------------------------------------- helpers

def run_git(argv, cwd=None, timeout=3600, check=True):
    result = subprocess.run(['git', '-c', 'core.hooksPath=/dev/null', *map(str, argv)], cwd=cwd,
                            capture_output=True, text=True, timeout=timeout,
                            env=dict(os.environ, GIT_TERMINAL_PROMPT='0'))
    if check and result.returncode:
        raise BuildStepError('git ' + ' '.join(map(str, argv[:3])) + ' failed: ' + result.stderr.strip()[-500:])
    return result


class SameHostRedirects(urllib.request.HTTPRedirectHandler):
    """Follow a redirect only to the same host over HTTPS."""

    def __init__(self, host):
        self.host = host

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urlparse(newurl)
        if target.scheme != 'https' or target.hostname != self.host:
            raise BuildStepError(f'refusing a redirect to {newurl}: downloads stay on {self.host} over HTTPS')
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def default_opener(url: str):
    return urllib.request.build_opener(SameHostRedirects(urllib.parse.urlparse(url).hostname)).open


def download(url: str, destination: Path, size: int | None, sha256: str, echo=print, opener=None):
    """HTTPS download that resumes and publishes only the pinned bytes.

    ``size`` may be None for small files pinned only by their hash. Such a
    download may not exceed MAX_UNKNOWN_DOWNLOAD. Reads stop at the expected
    size, and redirects must stay on the same host over HTTPS.
    """
    if urllib.parse.urlparse(url).scheme != 'https':
        raise UsageError('downloads must use HTTPS: ' + url)
    opener = opener or default_opener(url)
    if (destination.is_file() and (size is None or destination.stat().st_size == size)
            and bw.sha_file(destination) == sha256):
        return destination
    destination.parent.mkdir(parents=True, exist_ok=True)
    partial = destination.with_name(destination.name + '.partial')
    offset = partial.stat().st_size if partial.is_file() and size is not None else 0
    if size is not None and offset > size:
        partial.unlink()
        offset = 0
    if size is None or offset < size:
        request = urllib.request.Request(url, headers={'Range': f'bytes={offset}-'} if offset else {})
        with opener(request, timeout=120) as response:
            if offset and getattr(response, 'status', 200) != 206:
                offset = 0
            limit = (size - offset) if size is not None else MAX_UNKNOWN_DOWNLOAD
            with partial.open('ab' if offset else 'wb') as stream:
                reported = received = 0
                while True:
                    chunk = response.read(min(4 * 1024 * 1024, limit - received + 1))
                    if not chunk:
                        break
                    received += len(chunk)
                    if received > limit:
                        stream.close()
                        partial.unlink()
                        raise BuildStepError('the download is larger than expected: ' + url)
                    stream.write(chunk)
                    reported += len(chunk)
                    if reported >= 512 * 1024 * 1024:
                        echo(f'    {stream.tell() // (1024 * 1024)} MiB of {(size or 0) // (1024 * 1024)} MiB')
                        reported = 0
    if (size is not None and partial.stat().st_size != size) or bw.sha_file(partial) != sha256:
        partial.unlink()
        raise BuildStepError('the download does not match its pinned size and SHA-256: ' + url)
    partial.replace(destination)
    return destination


def newest_commit_time(ctx: 'Context', sync: dict) -> int:
    """BUILD_DATETIME: the newest committer time among the synced projects and
    the manifest commit, so the same sources give the same build date on
    every host."""
    key = ('datetime', sync['outputs'].get('resolved_manifest_sha256'))
    if key not in ctx.cache:
        src = ctx.workspace.src
        rows, _ = build.parse_project_map(synced_manifest(ctx, sync))
        times = [int(run_git(['-C', src / '.repo/manifests', 'log', '-1', '--format=%ct',
                              sync['outputs']['manifest_commit']]).stdout.strip())]
        for path, _name, _remote, commit in rows:
            times.append(int(run_git(['-C', src / path, 'log', '-1', '--format=%ct', commit]).stdout.strip()))
        ctx.cache[key] = max(times)
    return ctx.cache[key]


def project_revision(resolved: bytes, path: str) -> str | None:
    """The resolved commit of the project at ``path``, or None."""
    rows, _ = build.parse_project_map(resolved)
    return next((row[3] for row in rows if row[0] == path), None)


def retire_overlay(src: Path, strict: bool = True) -> list:
    """Move the manifest overlay the tools used to install out of the way.

    The full DiamaneOS manifest replaces it. Left in place, repo would apply
    it on top. Other local manifests are the user's: they stop the sync of an
    official build (``strict``) and are left to repo otherwise.
    """
    directory = src / '.repo/local_manifests'
    if not directory.exists() and not directory.is_symlink():
        return []
    if directory.is_symlink() or not directory.is_dir():
        raise UsageError(f'{directory} is not a directory')
    entries = sorted(p.name for p in directory.iterdir())
    if not entries:
        return []
    own = directory / 'diamaneos.xml'
    if entries != ['diamaneos.xml'] or own.is_symlink():
        if strict:
            raise UsageError(f'{directory} holds local manifests the build does not use ({", ".join(entries)}). '
                             'Move them away and run the sync again')
        if 'diamaneos.xml' not in entries or own.is_symlink() or not own.is_file():
            return []
    previous = src / '.repo/diamaneos-previous-local-manifests'
    previous.mkdir(exist_ok=True)
    os.replace(own, previous / 'diamaneos.xml')
    if entries == ['diamaneos.xml']:
        directory.rmdir()
    return ['the old manifest overlay']


def real_date(value: str) -> bool:
    try:
        _dt.datetime.strptime(value, '%Y%m%d')
        return True
    except ValueError:
        return False


def build_number(identity: str, config: dict, official: bool = False, release: str | None = None) -> str:
    """Official builds: DIAMANEOS_BUILD_NUMBER as a release number, YYYYMMDDNN, and the release itself for a
    build of a release tag. Other builds: that override or the configured prefix and the start of the source
    identity."""
    override = os.environ.get('DIAMANEOS_BUILD_NUMBER')
    if official and release:
        if override and override != release:
            raise UsageError(f'an official build of release {release} has the build number {release}, not '
                             f'{override}. Unset DIAMANEOS_BUILD_NUMBER')
        return release
    if official:
        if not override or not RELEASE_NUMBER.fullmatch(override) or not real_date(override[:8]):
            raise UsageError('an official build needs DIAMANEOS_BUILD_NUMBER as a release number: the release date '
                             'and a two-digit serial, such as 2026102700')
        return override
    if override:
        if not BUILD_NUMBER.fullmatch(override):
            raise UsageError('DIAMANEOS_BUILD_NUMBER may use letters, digits, ".", "_" and "-"')
        return override
    return config['build_identity']['number_prefix'] + '.' + identity[:12]


# ------------------------------------------------------------------- steps

def pinned_sync(ws: bw.Workspace) -> dict | None:
    """What the passed sync recorded about the resolved manifest it reproduced, if any."""
    return ((ws.passed('sync') or {}).get('outputs') or {}).get('pinned_manifest')


def plan_sync(ctx: Context) -> StepPlan:
    ws, env, pinned = ctx.workspace, ctx.environment, ctx.pinned
    manifest, repo = env['manifest'], env['upstream']['repo_tool']
    # A shallow checkout holds the same tree and passes the same checks, so
    # the choice is remembered in the workspace, not digested. A pinned
    # manifest is recorded in the outputs, so later steps see the same inputs.
    inputs = {'environment_sha256': ctx.environment_sha256}
    if ctx.release:
        inputs['manifest_branch'] = manifest['branch']
    jobs = ctx.jobs_for(cap=16)
    settings = source_sync.prefetch_settings(ctx.config) if ctx.shallow else None
    memo = {}
    # The patches commit the last recorded sync applied, read now: the step's own record replaces it once it runs.
    # A hint for the earlier series a project may still hold (patches.Earlier).
    recorded = (((ws.state('sync') or {}).get('outputs') or {}).get('patches') or {}).get('patches_commit')

    def create():
        ws.src.mkdir(parents=True, exist_ok=True)
        if ctx.shallow:
            ws.state_dir.mkdir(parents=True, exist_ok=True)
            (ws.state_dir / 'shallow').write_text('Fetch only the resolved commits in this workspace.\n')
        if pinned:
            bw.write_atomic(ctx.pinned_manifest, pinned.data)
        else:
            ctx.pinned_manifest.unlink(missing_ok=True)

    def clear():
        # Before repo sync: a generated tree at the path of a manifest
        # project (the kernel prebuilts) would stop the checkout.
        moved = product_inputs.retire_stale(ws.src, ctx.environment_sha256) + retire_overlay(ws.src, ctx.official)
        if moved:
            ctx.echo('    moved aside: ' + ', '.join(moved))

    def fetch_repo_tool():
        if build.fetch_repo_tool_pin(env, ws.src):
            ctx.echo(f'    fetched the signed repo tool tag {repo["release_tag"]} from {repo["url"]}')

    def check_manifest():
        if not (ws.src / '.repo' / 'repo').is_dir():
            raise BuildStepError(f'{ws.src} is not a repo checkout. Run "repo init" and "repo sync" there, or '
                                 '"diamaneos build sync"')
        try:
            build.check_repo_tool(env, ws.src, ctx.official)
        except build.BuildError as error:
            if not ctx.check_only:
                raise
            raise BuildStepError(f'{error}: an official build needs the pinned repo tool. Run "repo init '
                                 f'--repo-rev={repo["release_tag"]}" and "repo sync" again') from None
        # A build that is not official reports another origin with its other deviations.
        build.verify_manifest_repository(env, ws.src, notes=None if ctx.official else [])

    def repo_manifest() -> bytes:
        """The checked-out manifest as repo reads it ("repo manifest", no network)."""
        if 'manifest' not in memo:
            memo['manifest'] = build.repo_manifest(ws.src, resolved=False)
        return memo['manifest']

    def checkout_recorded():
        source_sync.checkout_manifest_commit(ws.src, manifest['url'], manifest['branch'], pinned.manifest_commit,
                                             ctx.echo)

    def check_recorded():
        ctx.echo(f'    reproducing a pinned resolved manifest: the manifest checkout must be at the recorded '
                 f'commit {pinned.manifest_commit}, in the history of {manifest["branch"]}. The check that it is '
                 f'at the head of {manifest["branch"]} does not apply')
        build.verify_manifest_repository(env, ws.src, pinned.manifest_commit)
        source_sync.check_against_manifest(pinned.data, repo_manifest(), pinned.manifest_commit)

    def clear_empty():
        cleared = source_sync.clear_half_initialised(ws.src, source_sync.manifest_projects(repo_manifest()))
        if cleared:
            ctx.echo(f'    removed the empty git directories of {len(cleared)} projects: ' + ', '.join(cleared[:10])
                     + (' and more' if len(cleared) > 10 else ''))

    def clear_renamed():
        removed = source_sync.clear_renamed(ws.src, source_sync.manifest_projects(repo_manifest()))
        for path, old, new in removed:
            ctx.echo(f'    {path}: now {new} (was {old}). The clean old checkout was removed')

    def prefetch():
        targets = source_sync.prefetch_targets(pinned.data if pinned else repo_manifest(), settings['projects'],
                                               ctx.echo)
        source_sync.prefetch(ws.src, targets, settings, ctx.echo)

    def retire():
        moved = product_inputs.retire_stale(ws.src, ctx.environment_sha256)
        if moved:
            ctx.echo('    moved stale generated inputs aside: ' + ', '.join(moved))

    def lift_patches():
        # repo sync stops at a staged file that changed upstream, so the series comes off first.
        try:
            memo['mtimes'] = patches.reset(ws.src, ctx.echo, strict=False, recorded=recorded)
        except patches.PatchError as error:
            raise BuildStepError(str(error)) from None

    def apply_patches():
        rows = build.parse_project_map(build.repo_manifest(ws.src))[0]
        try:
            record = patches.apply(ws.src, rows, ctx.echo, allow_modified=not ctx.official,
                                   mtimes=memo.get('mtimes'), recorded=recorded)
        except patches.PatchError as error:
            raise BuildStepError(str(error)) from None
        if record is None:
            ctx.echo(f'    the manifest has no patch series at {patches.PROJECT}')

    def check_patches():
        # Recording a build by hand: m has built out/ already, so a series put on now would be recorded but missing
        # from the images. The verify action checks the series in full.
        rows = build.parse_project_map(build.repo_manifest(ws.src))[0]
        try:
            states = patches.status(ws.src, rows)
        except patches.PatchError as error:
            raise BuildStepError(str(error)) from None
        missing = [path for path, held, _count in states if held != 'applied']
        if missing:
            raise BuildStepError(f'the patch series is not applied to {", ".join(missing)}. Run "diamaneos patches '
                                 'apply", then m and "diamaneos build package" again. out/ was built without the '
                                 'series')
        if not states:
            ctx.echo(f'    the manifest has no patch series at {patches.PROJECT}')

    def verify():
        result = build.verify_branch_checkout(env, ws.src, ctx.environment_sha256,
                                              resolved_path=ctx.resolved_manifest,
                                              manifest_commit=pinned.manifest_commit if pinned else None,
                                              allow_modified=not ctx.official)
        warn_modified(ctx, result['modified'])
        for note in result.get('deviations') or ():
            ctx.echo(f'    warning: {note}. build.json records it, and --official refuses it')
        if pinned and result['resolved_manifest_sha256'] != pinned.sha256:
            raise BuildStepError('the synced source is not the pinned resolved manifest: "repo manifest -r" '
                                 f'gives SHA-256 {result["resolved_manifest_sha256"]}, the pinned manifest has '
                                 f'{pinned.sha256}')
        ctx.cache['sync'] = result

    actions = [
        Action('Prepare the workspace', func=create,
               detail='create the source directory' + (', shallow checkout' if ctx.shallow else '')
               + (', keep the pinned resolved manifest' if pinned else '')),
        Action('Clear old inputs', func=clear,
               detail='move generated inputs and the old manifest overlay out of the way'),
        Action('Fetch the pinned repo tool', func=fetch_repo_tool, network=True,
               detail=f'only when an existing checkout\'s repo tool lacks {repo["release_tag"]}: fetch the tag from '
                      f'{repo["url"]} and keep it when it is the pinned tag object and commit with a good signature '
                      'from the repo keyring'),
        Action('Initialise the checkout', detail=f'the DiamaneOS manifest at the release tag {ctx.release}'
               if ctx.release else f'the DiamaneOS manifest on {manifest["branch"]}',
               argv=['repo', 'init', '-u', manifest['url'], '-b', manifest['branch'],
                     '--repo-url=' + repo['url'], '--repo-rev=' + repo['peeled_commit']]
                    + (['--depth=1'] if ctx.shallow else []),
               cwd=ws.src, network=True, env=GIT_HTTP, short_tmp=True),
        Action('Check the repo tool and manifest', func=check_manifest,
               detail='the pinned repo tool and its tag, the manifest checkout at '
                      + ('the release tag' if ctx.release else 'the head of the branch')),
    ]
    check_action = actions[-1]
    if pinned:
        actions += [
            Action('Check out the recorded manifest', func=checkout_recorded, network=True,
                   detail=f'the recorded manifest commit {pinned.manifest_commit}. A shallow manifest checkout '
                          f'first fetches the history of {manifest["branch"]}'),
            Action('Check the recorded manifest', func=check_recorded,
                   detail=f'the manifest checkout is at the recorded commit, in the history of '
                          f'{manifest["branch"]}, and the pinned manifest has that commit\'s projects and remotes. '
                          'The branch-head check does not apply to a pinned manifest'),
        ]
    if settings:
        actions += [
            Action('Clear interrupted fetches', func=clear_empty,
                   detail='remove project git directories an interrupted sync left without data, so repo fetches '
                          'them shallow again'),
            Action('Fetch large prebuilts', func=prefetch, network=True,
                   detail=f'the large prebuilt projects first, one revision each at depth 1, {settings["jobs"]} at a '
                          f'time. A transfer below {settings["low_speed_limit_bytes"]} bytes/s for '
                          f'{settings["low_speed_time_seconds"]} s stops, up to {settings["attempts"]} attempts each: '
                          + ', '.join(settings['projects'])),
        ]
    actions += [
        Action('Take the patch series off', func=lift_patches,
               detail=f'unstage the patches of {patches.PROJECT}, so repo can move every project and a moved '
                      'project is clean'),
        Action('Clear moved projects', func=clear_renamed,
               detail='remove clean checkouts of projects the manifest now takes from another repository at the '
                      'same path, so repo checks out the new one'),
        Action('Download the source', detail='at the pinned resolved manifest' if pinned else '',
               argv=['repo', 'sync', '--no-manifest-update', '--optimized-fetch', f'-j{jobs}', '--retry-fetches=4']
               + (['-c', '--no-tags'] if ctx.shallow else []) + (['-m', ctx.pinned_manifest] if pinned else []),
               cwd=ws.src, network=True, env=GIT_HTTP, short_tmp=True),
        Action('Check the patch series', func=check_patches,
               detail=f'the patches of {patches.PROJECT} are on every project they name, as m built out/ with them')
        if ctx.manual else
        Action('Apply the patch series', func=apply_patches,
               detail=f'the patches of {patches.PROJECT}, each only onto the file contents it is pinned to, as '
                      'staged changes on the manifest commits'),
        Action('Clear stale inputs', func=retire, detail='move stale generated inputs aside'),
        Action('Verify the source tree', func=verify,
               detail='every project at its resolved commit, the patch series and nothing else on top, nothing '
                      'undeclared, then record the resolved manifest'),
    ]
    if ctx.check_only:
        # After a plain "repo sync": the patch series, the checks and the record of a sync, without repo.
        actions = [check_action] + actions[-3:]

    def outputs():
        result = ctx.cache['sync']
        resolved = ctx.resolved_manifest.read_bytes()
        if build.sha256_bytes(resolved) != result['resolved_manifest_sha256']:
            raise BuildStepError('the recorded resolved manifest changed during the sync')
        values = {'project_map_sha256': result['resolved_project_map_sha256'],
                  'project_count': result['resolved_project_count'],
                  'manifest_url': result['manifest_url'], 'manifest_branch': result['manifest_branch'],
                  'manifest_commit': result['manifest_commit'],
                  **({'manifest_tag_object': result['manifest_tag_object']} if 'manifest_tag_object' in result
                     else {}),
                  'resolved_manifest_sha256': result['resolved_manifest_sha256'],
                  'kernel_prebuilts_commit': project_revision(resolved, product_inputs.KERNEL_PREBUILTS),
                  'shallow': ctx.shallow,
                  'pinned_manifest': pinned.record() if pinned else None,
                  'modified': result['modified'], 'modified_sha256': result['modified_sha256']}
        if result.get('patches'):
            values.update(patches=result['patches'], patches_sha256=result['patches_sha256'])
        if result.get('deviations'):
            values.update(deviations=result['deviations'], deviations_sha256=result['deviations_sha256'])
        different = sorted(k for k, v in (pinned.expected_source if pinned else {}).items() if values.get(k) != v)
        if different:
            raise BuildStepError('the synced source differs from the one build.json records: ' + ', '.join(different))
        return values

    def valid(state):
        path = ctx.resolved_manifest
        if not ((ws.src / '.repo').is_dir() and path.is_file()
                and bw.sha_file(path) == state['outputs'].get('resolved_manifest_sha256')):
            return False
        # Tools from before the patch series record a sync of a manifest that has one without applying it.
        # That record is stale, so the sync runs again and applies the series.
        if state['outputs'].get('patches_sha256'):
            return True
        try:
            rows = build.parse_project_map(path.read_bytes())[0]
        except build.BuildError:
            return True  # The steps that use the resolved manifest report it.
        return all(row[0] != patches.PROJECT for row in rows)

    return StepPlan('sync', inputs, actions, outputs, valid)


def warn_modified(ctx: Context, modified) -> None:
    """Name the projects with local changes a build accepts (not an official one)."""
    if modified:
        shown = ', '.join(modified[:20]) + (f' and {len(modified) - 20} more' if len(modified) > 20 else '')
        ctx.echo(f'    warning: local changes in {shown}. build.json records them, and --official refuses them')


def check_policy_provenance(ctx: Context) -> None:
    """Builds stop when the device policy differs from its provenance record, so a
    test build finds what an official one would refuse. A manual build warns, and
    only an official build stops when the record cannot be read."""
    try:
        stale = policy_provenance.mismatches(ctx.workspace.src)
    except (OSError, ValueError) as error:
        problem, stops = f'cannot check {policy_provenance.LEDGER}: {error}', ctx.official
    else:
        if not stale:
            return
        shown = ', '.join(stale[:10]) + (f' and {len(stale) - 10} more' if len(stale) > 10 else '')
        problem = f'policy files differ from their record in {policy_provenance.LEDGER}: {shown}'
        stops = ctx.official or not ctx.manual
    if stops:
        raise BuildStepError(problem + '. Update the record with the reviewed change')
    ctx.echo(f'    warning: {problem}. --official refuses this')


def synced_manifest(ctx: Context, sync: dict) -> bytes:
    """The resolved manifest recorded by the passed sync step."""
    resolved = ctx.resolved_manifest.read_bytes()
    if build.sha256_bytes(resolved) != sync['outputs'].get('resolved_manifest_sha256'):
        raise BuildStepError('the recorded resolved manifest changed. Run "diamaneos build sync" again')
    return resolved


def _opener(ctx):
    return ctx.cache.get('opener')


def plan_kernel(ctx: Context) -> StepPlan:
    ws = ctx.workspace
    inputs = {'recipes': config_hashes(KERNEL_RECIPES), 'code': code_hashes(KERNEL_CODE), 'profile': KERNEL_PROFILE,
              'kernel_arguments': config_subset(ctx.config, ('kernel_arguments',))}
    prepare = [sys.executable, DIAMANEOS, 'kernel', 'prepare', '--workspace', ws.kernel]
    actions = [
        Action('Prepare the kernel sources', detail='at their pinned revisions', argv=prepare, network=True),
        Action('Build the kernel', detail='the %s profile: build and package the kernel, modules and device trees' % KERNEL_PROFILE,
               argv=[sys.executable, DIAMANEOS, 'kernel', 'build', '--workspace', ws.kernel, '--config-profile', KERNEL_PROFILE,
                     '--jobs', str(ctx.jobs_for(cap=64))], compile=True),
    ]

    def current():
        link = ws.kernel / 'current'
        run = os.readlink(link)
        result = json.loads((ws.kernel / run).parent.joinpath('result.json').read_bytes())
        return run, result

    def outputs():
        run, result = current()
        if result.get('status') != 'PASS':
            raise BuildStepError('the kernel build did not pass')
        return {'run': run, 'result_sha256': bw.sha_file((ws.kernel / run).parent / 'result.json'),
                'network_isolation': 'off' if ctx.allow_network else 'on',
                'inventory_sha256': result['inventory_sha256'], 'module_count': result.get('module_count'),
                'denied_module_count': result.get('denied_module_count'),
                'dtb_count': result.get('dtb_count'), 'dtbo_count': result.get('dtbo_count')}

    def valid(state):
        try:
            run, result = current()
        except (OSError, ValueError):
            return False
        return run == state['outputs']['run'] and result.get('status') == 'PASS'

    return StepPlan('kernel', inputs, actions, outputs, valid)


def selected_factory_archive(recipe: dict, stock: dict, config: dict) -> dict:
    matches = [a for a in stock['archives'] if a.get('sha256') == recipe['archive_sha256']]
    if len(matches) != 1 or not matches[0].get('download_url'):
        raise UsageError('the stock inventory has no download for the pinned factory package')
    archive = matches[0]
    url = urllib.parse.urlparse(archive['download_url'])
    if url.scheme != 'https' or url.hostname != config['factory_host']:
        raise UsageError('the factory package must come from ' + config['factory_host'])
    if archive['size_bytes'] != recipe['archive_bytes']:
        raise UsageError('the stock inventory and image recipe disagree on the package size')
    return archive


def plan_vendor(ctx: Context) -> StepPlan:
    ws, config = ctx.workspace, ctx.config
    sync = ws.passed('sync')
    device = ctx.device
    recipe, _ = device.load('stock_image_recipe')
    stock, _ = device.load('stock_inputs')
    archive = selected_factory_archive(recipe, stock, config)
    zip_path = ctx.factory_zip or ws.cache / archive['filename']
    targets = config['host_tools']
    if not all(NAME.fullmatch(t) for t in targets):
        raise UsageError('invalid host tool target')
    inputs = None if sync is None else {
        'sync': sync['outputs']['project_map_sha256'], 'recipes': config_hashes(device.vendor_recipes),
        'code': code_hashes(VENDOR_CODE), 'notice_kind': config['notice_kind'], 'host_tools': targets,
        'host_tools_build_number': HOST_TOOLS_BUILD_NUMBER, 'host_tools_out': HOST_TOOLS_OUT,
        'host_tools_variant': ctx.variant,
        'firmware_release': config_subset(config, ('firmware_release',)),
        'firmware': config_subset(config, ('firmware',)), **DATAD_RECORD}
    # A fixed build number and the sources' own date: without them the build
    # stamps the current date into the tools (aapt2's version string), their
    # hashes reach the vendor inventory, and the same sources would give a
    # different build identity on another day.
    # The image tools take the image's variant. Their hashes are part of the vendor generation.
    tool_lunch = re.sub(r'-(?:user|userdebug|eng)$', f'-{ctx.variant}',
                        ctx.environment['build']['generic_qualification_target'])
    tool_env = {'OUT_DIR': f'{config["out_dir"]}/{HOST_TOOLS_OUT}', 'DIAMANEOS_LUNCH': tool_lunch,
                'DIAMANEOS_TARGETS': ' '.join(targets), 'DIAMANEOS_JOBS': f'-j{ctx.jobs_for()}',
                'BUILD_NUMBER': HOST_TOOLS_BUILD_NUMBER}
    if sync is not None:
        try:
            tool_env['BUILD_DATETIME'] = str(newest_commit_time(ctx, sync))
        except (BuildStepError, build.BuildError, ValueError, KeyError, OSError,
                subprocess.SubprocessError) as error:
            if not ctx.dry_run:
                raise BuildStepError('cannot read the commit times of the synced sources for the image tools '
                                     f'({error}). Run "diamaneos build sync" again') from error
    host_tools = Action(
        'Build the image tools', detail='aapt2, simg2img, lpunpack and debugfs_static from the synced source',
        argv=['bash', '-c', HOST_TOOLS_SCRIPT], cwd=ws.src, compile=True,
        unset=('OFFICIAL_BUILD', OFFICIAL_FLAG, UPDATER_FLAG),
        env=tool_env)

    def clear_installed():
        # The image tools build a generic target. There Soong refuses an installed tree of the open data stack,
        # as its stock libraries name modules that only the device enables. The last action installs it again.
        moved = product_inputs.retire_installed(ws.src, device)
        if moved:
            ctx.echo('    moved aside: ' + ', '.join(moved))

    def clear_old_tools():
        # Earlier tools built the image tools in out/, and GrapheneOS's envsetup.sh gives a build by hand
        # the build number and date it finds there.
        number = ctx.out / 'soong' / 'build_number.txt'
        if number.is_file() and number.read_text().strip() == HOST_TOOLS_BUILD_NUMBER:
            number.unlink()
            (ctx.out / 'build_date.txt').unlink(missing_ok=True)
            ctx.echo(f'    removed the image tools\' build number and date from {ctx.out}')

    def fetch():
        if ctx.factory_zip:
            if ctx.factory_zip.stat().st_size != recipe['archive_bytes'] or bw.sha_file(ctx.factory_zip) != recipe['archive_sha256']:
                raise BuildStepError('the factory package does not match its pinned size and SHA-256')
            return
        download(archive['download_url'], zip_path, recipe['archive_bytes'], recipe['archive_sha256'],
                 ctx.echo, opener=_opener(ctx))

    def stage():
        from . import vendor
        ctx.cache['stage'] = vendor.stage(recipe, zip_path, ws.stock_images)

    def extract():
        from . import datad_selection, vendor_extract
        selection = datad_selection.pair(device)[0]
        pins, _ = device.load('image_tools')
        ctx.cache['extract'] = vendor_extract.extract(
            (ws.stock_images / 'current' / 'super.img').resolve(), ctx.host_bin.resolve(), ws.stock_files,
            recipe, selection, pins, 'recorded')

    def product():
        from . import datad_selection, firmware_release, safe_json, vendor_product
        inventory = safe_json.load_json(device.path('firmware_inventory'))
        vendor_files, vendor_elf = datad_selection.pair(device)
        ctx.cache['product'] = vendor_product.generate(
            vendor_files, vendor_elf,
            (ws.stock_files / 'current').resolve(), ws.vendor, notice_kind=config['notice_kind'],
            aapt2=ctx.host_bin / 'aapt2', stock=recipe,
            firmware_releases=firmware_release.table(inventory, config['firmware_release']),
            firmware_inventory=inventory, firmware_policy=config['firmware'], factory_zip=zip_path,
            release_date=archive.get('release_date'))

    def install():
        # So a plain "m" after "build vendor" finds the vendor files. The
        # android step installs (or re-verifies) the same tree again.
        product_inputs.install(ws.src, ws.vendor, ctx.environment_path, replace=True, device=device)

    actions = [Action('Clear the installed vendor tree', func=clear_installed,
                      detail='a generic target cannot read it, and the last action installs it again'),
               host_tools,
               Action('Clear the old image tools\' build number', func=clear_old_tools,
                      detail=f'{HOST_TOOLS_BUILD_NUMBER} in out/soong/build_number.txt, and out/build_date.txt'),
               Action('Download the factory package', func=fetch, network=True,
                      detail=f'the device maker\'s {archive["filename"]}, checked against its pinned size and SHA-256'),
               Action('Stage the factory images', func=stage, detail='each image checked against the recipe'),
               Action('Extract the stock files', func=extract, detail='the stock files the recipe selects'),
               Action('Generate the vendor tree', func=product, detail='the vendor product from the stock files'),
               Action('Install the vendor tree', func=install,
                      detail=f'at {device.vendor_tree} in the source tree')]

    def outputs():
        product = ctx.cache['product']
        return {'factory_sha256': recipe['archive_sha256'], 'factory_zip': str(zip_path),
                'stage': ctx.cache['stage']['recipe_sha256'],
                'extraction': ctx.cache['extract']['generation'],
                'image_tools': ctx.cache['extract']['image_tools'],
                'generation': product['generation_sha256'], 'inventory_sha256': product['inventory_sha256'],
                'vendor_security_patch': product['vendor_security_patch'],
                'aapt2_sha256': bw.sha_file(ctx.host_bin / 'aapt2'),
                'network_isolation': 'off' if ctx.allow_network else 'on', **DATAD_RECORD}

    def valid(state):
        # Packaging takes the firmware from the factory package, so that
        # belongs to a usable vendor step like the generation itself.
        link, generation = ws.vendor / 'current', state['outputs']['generation']
        return (link.is_symlink() and os.readlink(link) == 'generations/' + generation
                and (ws.vendor / 'generations' / generation).is_dir()
                and Path(state['outputs'].get('factory_zip') or ws.vendor / 'missing').is_file())

    def accepts(recorded):
        # The vendor files come from the factory package by pinned hash. Of the
        # source they need only the image tools. An official build binds them
        # to the exact source all the same. Other builds keep them across a
        # sync, and build.json says when they come from another source.
        without = lambda value: {k: v for k, v in value.items() if k != 'sync'}
        return not ctx.official and without(recorded) == without(inputs)

    return StepPlan('vendor', inputs, actions, outputs, valid, waiting_for=None if sync else 'sync',
                    accepts=accepts)


def source_record(sync: dict) -> dict:
    record = {key: sync['outputs'].get(key) for key in SOURCE_KEYS}
    # Local changes are a source input only when there are any, so a clean
    # tree has the same source identity whether or not they are allowed.
    if sync['outputs'].get('modified_sha256'):
        record['modified_sha256'] = sync['outputs']['modified_sha256']
    if sync['outputs'].get('deviations_sha256'):
        record['deviations_sha256'] = sync['outputs']['deviations_sha256']
    # The same for the patch series: a manifest without one keeps its identity.
    if sync['outputs'].get('patches_sha256'):
        record['patches_sha256'] = sync['outputs']['patches_sha256']
    return record


def android_identity(ctx: Context, sync: dict) -> str:
    selected = product_inputs.selected_inputs(ctx.workspace.vendor)
    return bw.digest({
        'environment_sha256': ctx.environment_sha256, **source_record(sync),
        'vendor_records_sha256': product_inputs.records_sha256(selected['vendor']['records']),
        'variant': ctx.variant, 'build_config': config_subset(ctx.config, ANDROID_CONFIG),
        **official_input(ctx), **DATAD_RECORD})


def official_input(ctx: Context) -> dict:
    """The official and Updater choices as a step input: only when set, so the
    digests of other builds stay as they were. An official build always has the
    Updater, so it records only that it is official."""
    if ctx.official:
        return {'official': True}
    return {'updater': True} if ctx.updater else {}


def includes_updater(ctx: Context) -> bool:
    """The Android build adds the Updater: official builds and --updater."""
    return ctx.official or ctx.updater


def successor_input(ctx: Context) -> dict:
    """The base build of an OTA test build as a step input, only when set."""
    return {'ota_successor': ctx.ota_successor} if ctx.ota_successor else {}


def find_target_files(ctx: Context) -> Path:
    product_out = ctx.out / 'target' / 'product' / ctx.config['product']
    matches = sorted(p for p in product_out.glob(ctx.config['target_files']) if p.is_file())
    if len(matches) != 1:
        raise BuildStepError('expected exactly one target-files archive in ' + str(product_out))
    return matches[0]


def check_target_files_selinux(target_files: Path) -> None:
    """Fail at build time if target-files lacks required split or precompiled SELinux policy files."""
    from . import image_verify
    archive = image_verify.TargetFiles(target_files)
    try:
        missing = image_verify.missing_selinux_policy(archive)
    finally:
        archive.close()
    if missing:
        raise BuildStepError(
            f'the target-files archive lacks required SELinux policy files ({", ".join(missing)}). '
            f'Remove {target_files.parent} and run "{MANUAL_TARGETS}" again')


def member_sha256(archive: zipfile.ZipFile, info: zipfile.ZipInfo) -> str:
    with archive.open(info) as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def stale_archive_files(product_out: Path, target_files: Path, limit: int = 10) -> list:
    """Files m installed in out/ after it made the target-files archive, which the archive lacks or holds
    with other bytes. m does not remake the archive for every file it installs. A file with the archive's
    own time may be later, as file times are coarse, so its bytes are compared too."""
    made = target_files.stat().st_mtime
    stale = []
    with zipfile.ZipFile(target_files) as archive:
        members = {info.filename: info for info in archive.infolist()}
        for tree, prefix in STAGED_TREES.items():
            root = product_out / tree
            if root.is_symlink() or not root.is_dir():
                continue
            for base, _, names in os.walk(root):
                for name in sorted(names):
                    path = Path(base) / name
                    status = path.lstat()
                    if not stat.S_ISREG(status.st_mode) or status.st_mtime < made:
                        continue
                    member = f'{prefix}/{path.relative_to(root).as_posix()}'
                    info = members.get(member)
                    if (info is None or info.file_size != status.st_size
                            or bw.sha_file(path) != member_sha256(archive, info)):
                        stale.append(member)
                        if len(stale) == limit:
                            return stale
    return stale


def otatools_record(ctx: Context) -> dict:
    """Record the build's tool archive. Packaging and the checks run their host tools from it."""
    patterns = ('soong/.intermediates/build/make/tools/otatools_package/otatools-package/*/gen/otatools.zip',
                'host/linux-x86/obj/PACKAGING/otatools_intermediates/otatools.zip')
    matches = [path for pattern in patterns for path in ctx.out.glob(pattern) if path.is_file() and not path.is_symlink()]
    if not matches and ctx.manual:
        raise BuildStepError(f'out/ lacks the host tools (otatools.zip). After lunch, build them with "{MANUAL_TARGETS}"')
    if len(matches) != 1:
        raise BuildStepError('expected exactly one otatools archive from the build')
    try:
        return {'file': ctx.workspace.relative(matches[0]), 'sha256': bw.sha_file(matches[0])}
    except (OSError, ValueError) as error:
        raise BuildStepError('unable to record the build tool archive') from error


def otatools_bin(ctx: Context) -> Path:
    """bin/ of the Android step's otatools.zip, unpacked once per command."""
    from . import image_verify
    android = ctx.workspace.passed('android')
    tool = ((android or {}).get('outputs') or {}).get('otatools')
    if not tool:
        raise BuildStepError('the Android step recorded no otatools archive. Run "diamaneos build android" again')
    cached = ctx.cache.get('otatools')
    if cached and cached[0] == tool['sha256']:
        return cached[1]
    remove_otatools(ctx)
    bin_dir = image_verify.unpack_otatools(ctx.workspace.root / tool['file'], tool['sha256'],
                                           ctx.workspace.work / 'tmp')
    ctx.cache['otatools'] = (tool['sha256'], bin_dir)
    return bin_dir


def remove_otatools(ctx: Context) -> None:
    cached = ctx.cache.pop('otatools', None)
    if cached:
        shutil.rmtree(cached[1].parent.parent, ignore_errors=True)


BUILD_DATE_PROPERTY = re.compile(r'^ro\.(?:[a-z_]+\.)?build\.date\.utc=(\d+)$', re.M)


def drop_stale_build_properties(out: Path, datetime: int) -> list[str]:
    """Removes the generated build.prop files in ``out`` that carry another
    build date. Soong takes the date file as an order-only input, so a rebuild
    with the same build number and a new source date keeps the old date in
    every partition. A removed file is generated again by the build."""
    dropped = []
    for path in sorted((out / 'soong' / '.intermediates' / 'build' / 'soong').glob('*/*/build.prop')):
        if path.is_symlink() or not path.is_file():
            continue
        dates = set(BUILD_DATE_PROPERTY.findall(path.read_text(errors='replace')))
        if dates and dates != {str(datetime)}:
            path.unlink()
            dropped.append(path.parent.parent.name)
    return dropped


def android_outputs_match(workspace, outputs):
    """Both recorded archives must still exist with their recorded bytes."""
    try:
        target = workspace.root / outputs['target_files']
        tool = outputs.get('otatools')
        if not isinstance(tool, dict) or set(tool) != {'file', 'sha256'}:
            return False
        if not target.is_file() or target.is_symlink() or bw.sha_file(target) != outputs['target_files_sha256']:
            return False
        path = workspace.root / tool['file']
        return path.is_file() and not path.is_symlink() and bw.sha_file(path) == tool['sha256']
    except (OSError, KeyError, TypeError, ValueError):
        return False


def plan_android(ctx: Context) -> StepPlan:
    if ctx.manual:
        return plan_manual_android(ctx)
    ws, config = ctx.workspace, ctx.config
    sync, vendor = ws.passed('sync'), ws.passed('vendor')
    waiting = next((n for n, s in (('sync', sync), ('vendor', vendor)) if s is None), None)
    targets = config['make_targets']
    if not all(NAME.fullmatch(t) for t in targets):
        raise UsageError('invalid make target')
    lunch = f'{config["product"]}-{config["release_config"]}-{ctx.variant}'
    inputs = identity = number = datetime = None
    if waiting is None:
        identity = android_identity(ctx, sync)
        base = ctx.ota_successor
        if base:
            # An OTA test build: the base build's tree, never a release, so never a release number.
            ota_test.check_same_tree(base, sync['outputs'])
            number = ota_test.successor_number(base['build_number'])
        else:
            number = ctx.build_number or build_number(identity, config, ctx.official, ctx.release)
        inputs = {'environment_sha256': ctx.environment_sha256, 'sync': source_record(sync),
                  'vendor': vendor['outputs'], 'variant': ctx.variant,
                  'build_config': config_subset(config, ANDROID_CONFIG), 'build_number': number,
                  'network_isolation': not ctx.allow_network, **official_input(ctx), **successor_input(ctx),
                  **DATAD_RECORD}
        try:
            datetime = newest_commit_time(ctx, sync)
        except (BuildStepError, build.BuildError, ValueError, KeyError, OSError,
                subprocess.SubprocessError) as error:
            if not ctx.dry_run:
                raise BuildStepError('cannot read the commit times of the synced sources for BUILD_DATETIME '
                                     f'({error}). Run "diamaneos build sync" again') from error
            datetime = None
        if base:
            # The same tree gives the same newest commit time: the successor's date is strictly later.
            datetime = ota_test.successor_datetime(base['build_datetime'], datetime)

    def install():
        ctx.cache['inputs'] = product_inputs.install(ws.src, ws.vendor, ctx.environment_path, replace=True,
                                                     device=ctx.device)

    def preflight(key):
        def check():
            if ctx.environment['device_inputs']['generated_input_manifest_status'] != 'verified':
                raise BuildStepError('the build environment does not require bound generated inputs')
            if not sync['outputs'].get('kernel_prebuilts_commit'):
                raise BuildStepError('the manifest has no kernel prebuilts at ' + product_inputs.KERNEL_PREBUILTS)
            # A sync that reproduced a pinned resolved manifest left the
            # manifest checkout at the recorded commit, not the branch head.
            commit = sync['outputs'].get('manifest_commit') if sync['outputs'].get('pinned_manifest') else None
            if commit and key == 'preflight':
                ctx.echo(f'    the sync reproduced a pinned resolved manifest: checking the manifest checkout is at '
                         f'its recorded commit {commit}, in the branch history, not at the branch head')
            result = build.verify_branch_checkout(ctx.environment, ws.src, ctx.environment_sha256,
                                                  manifest_commit=commit, allow_modified=not ctx.official)
            if result['resolved_manifest_sha256'] != sync['outputs']['resolved_manifest_sha256']:
                raise BuildStepError('the source tree is not the one "diamaneos build sync" recorded. '
                                     'run "diamaneos build sync" again')
            if result['modified_sha256'] != sync['outputs'].get('modified_sha256'):
                raise BuildStepError('the local changes are not the ones "diamaneos build sync" recorded. '
                                     'run "diamaneos build sync" again')
            if result.get('deviations_sha256') != sync['outputs'].get('deviations_sha256'):
                raise BuildStepError('the deviations of the source tree are not the ones "diamaneos build sync" '
                                     'recorded. Run "diamaneos build sync" again')
            if result.get('patches_sha256') != sync['outputs'].get('patches_sha256'):
                raise BuildStepError('the applied patch series is not the one "diamaneos build sync" recorded. '
                                     'Run "diamaneos build sync" again')
            if key == 'preflight':
                warn_modified(ctx, result['modified'])
                check_policy_provenance(ctx)
            ctx.cache[key] = result
        return check

    # GrapheneOS's OFFICIAL_BUILD never reaches the build. DIAMANEOS_OFFICIAL_BUILD
    # and DIAMANEOS_UPDATER do only as --official and --updater set them, never
    # from the caller's environment.
    updater = includes_updater(ctx)
    compile_action = Action(
        f'Build Android ({lunch}{", official" if ctx.official else ", with the Updater" if updater else ""})',
        argv=['bash', '-c', ANDROID_SCRIPT],
        cwd=ws.src, compile=True,
        unset=('OFFICIAL_BUILD',) + (() if ctx.official else (OFFICIAL_FLAG,)) + (() if updater else (UPDATER_FLAG,)),
        env={'OUT_DIR': config['out_dir'], 'DIAMANEOS_LUNCH': lunch, 'DIAMANEOS_PRODUCT': config['product'],
             'DIAMANEOS_TARGETS': ' '.join(targets), 'DIAMANEOS_JOBS': f'-j{ctx.jobs_for()}',
             'BUILD_NUMBER': number or '<from the build identity>',
             'BUILD_DATETIME': datetime if datetime is not None else '<newest source commit time>',
             'BUILD_USERNAME': config['build_identity']['username'],
             'BUILD_HOSTNAME': config['build_identity']['hostname'],
             **({OFFICIAL_FLAG: 'true'} if ctx.official else {}), **({UPDATER_FLAG: 'true'} if updater else {})})
    def fresh_date():
        dropped = drop_stale_build_properties(ctx.out, datetime) if datetime is not None else []
        if dropped:
            ctx.echo('    generated again with this build date: ' + ', '.join(dropped))

    actions = [Action('Install the vendor tree', func=install),
               Action('Verify the source tree', func=preflight('preflight'),
                      detail='the source tree, the generated inputs and the device policy provenance record'),
               Action('Drop build properties of another build date', func=fresh_date,
                      detail='a rebuild with the same build number keeps the old date otherwise'),
               compile_action,
               Action('Check the source is unchanged', func=preflight('postflight'),
                      detail='after the build')]

    def outputs():
        before, after = ctx.cache['preflight'], ctx.cache['postflight']
        if any(before.get(key) != after.get(key)
               for key in ('resolved_project_map_sha256', 'modified_sha256', 'deviations_sha256',
                           'patches_sha256')):
            raise BuildStepError('the source tree changed during the build')
        target_files = find_target_files(ctx)
        check_target_files_selinux(target_files)
        target_sha256 = bw.sha_file(target_files)
        otatools = otatools_record(ctx)
        isolation = 'off' if ctx.allow_network else 'on'
        # The image set's identity: what the build was made from and how. The
        # tools that built it are kept, so packaging records them, not its own.
        tools = product_inputs.tools_identity()
        build_identity = bw.digest({'source_identity': identity, 'build_number': number,
                                    'network_isolation': isolation, 'tools': tools,
                                    'target_files_sha256': target_sha256, 'otatools': otatools})
        return {'target_files': ws.relative(target_files), 'target_files_sha256': target_sha256,
                'source_identity': identity, 'build_identity': build_identity, 'build_number': number,
                'tools': tools, 'otatools': otatools,
                'build_datetime': datetime,
                'variant': ctx.variant, 'lunch': lunch, 'official': ctx.official, 'updater': updater,
                'modified': after['modified'],
                'descriptor_sha256': after['generated_input_descriptor_sha256'],
                'network_isolation': isolation, **DATAD_RECORD,
                **({'ota_test': ota_test.successor_mark(ctx.ota_successor)} if ctx.ota_successor else {}),
                **({'tools_skew': ctx.cache['tools_skew']} if ctx.cache.get('tools_skew') else {})}

    def valid(state):
        return android_outputs_match(ws, state['outputs'])

    return StepPlan('android', inputs, actions, outputs, valid, waiting_for=waiting)


def build_properties(data: bytes) -> dict:
    values = {}
    for line in data.decode('utf-8', 'replace').splitlines():
        if '=' in line and not line.lstrip().startswith('#'):
            key, value = line.split('=', 1)
            values[key.strip()] = value.strip()
    return values


def plan_manual_android(ctx: Context) -> StepPlan:
    """Record what "m" left in out/ as the Android step, without building.

    The target-files archive must exist, with the otatools.zip packaging and
    the checks take their host tools from, carry the vendor tree "build
    vendor" made, and come with the source "build sync" or "build vendor"
    checked. The variant comes from out/. build.json marks the set as built
    by hand.
    """
    ws, config = ctx.workspace, ctx.config
    sync, vendor = ws.passed('sync'), ws.passed('vendor')
    waiting = next((n for n, s in (('sync', sync), ('vendor', vendor)) if s is None), None)
    if waiting:
        titles = ('Check the manual build', 'Verify the source tree', 'Check the vendor files', 'Compare times')
        return StepPlan('android', None, [Action(title) for title in titles], None, lambda state: False,
                        waiting_for=waiting)
    try:
        target_files = find_target_files(ctx)
        with zipfile.ZipFile(target_files) as archive:
            properties = build_properties(archive.read('SYSTEM/build.prop'))
    except (BuildStepError, KeyError, OSError, zipfile.BadZipFile) as error:
        raise UsageError(f'out/ holds no complete {config["product"]} build ({error}). After lunch, build it with '
                         f'"{MANUAL_TARGETS}"') from None
    variant = properties.get('ro.build.type')
    if variant not in config['variants']:
        raise UsageError(f'out/ holds a build of variant {variant!r}, which {config["product"]} does not have')
    if ctx.variant_given and ctx.variant != variant:
        raise UsageError(f'out/ holds a {variant} build, not {ctx.variant}: run lunch '
                         f'{config["product"]}-{config["release_config"]}-{ctx.variant} and m, or leave out --variant')
    if ctx.official:
        raise UsageError('official images come only from "diamaneos build all". A build by hand is never official')
    lunch = f'{config["product"]}-{config["release_config"]}-{variant}'
    inputs = {'environment_sha256': ctx.environment_sha256, 'sync': source_record(sync), 'vendor': vendor['outputs'],
              'variant': variant, 'build_config': config_subset(config, ANDROID_CONFIG), 'android_build': 'manual',
              **official_input(ctx), **DATAD_RECORD}
    state = {}

    def check_out():
        state['otatools'] = otatools_record(ctx)
        stale = stale_archive_files(ctx.out / 'target' / 'product' / config['product'], target_files)
        if stale:
            raise BuildStepError(f'the target-files archive is stale: m installed files in out/ after it, which it '
                                 f'lacks or holds with other bytes ({", ".join(stale)}). Remove {target_files.parent} '
                                 f'and run "{MANUAL_TARGETS}" again')
        check_target_files_selinux(target_files)

    def check_source():
        commit = sync['outputs'].get('manifest_commit') if sync['outputs'].get('pinned_manifest') else None
        result = ctx.cache.get('sync') or build.verify_branch_checkout(
            ctx.environment, ws.src, ctx.environment_sha256, manifest_commit=commit, allow_modified=not ctx.official)
        if (result['resolved_manifest_sha256'], result['modified_sha256'], result.get('deviations_sha256'),
                result.get('patches_sha256')) != (
                sync['outputs']['resolved_manifest_sha256'], sync['outputs'].get('modified_sha256'),
                sync['outputs'].get('deviations_sha256'), sync['outputs'].get('patches_sha256')):
            raise BuildStepError(f'the source changed since "diamaneos build vendor {ctx.device.codename}" checked '
                                 'it. Run it again, then m')
        state['source'] = result

    def check_vendor_files():
        from types import SimpleNamespace
        from . import image_verify
        generation = vendor['outputs'].get('generation')
        try:
            descriptor = json.loads((ws.src / product_inputs.DESCRIPTOR).read_bytes())
            installed = descriptor['inputs']['vendor']['generation']
        except (OSError, ValueError, KeyError, TypeError):
            installed = None
        if installed != generation:
            raise BuildStepError(f'the source has not the vendor tree "diamaneos build vendor {ctx.device.codename}" '
                                 'made. Run it again, then m')
        archive = image_verify.TargetFiles(target_files)
        try:
            passed, detail = image_verify.check_vendor(SimpleNamespace(
                vendor_dir=ws.vendor / 'generations' / generation, tf=archive))
        finally:
            archive.close()
        if not passed:
            raise BuildStepError(f'out/ was not built with the vendor tree of "diamaneos build vendor" ({detail}). '
                                 'Run m again')

    def check_age():
        # Times cannot prove what m built, so a newer input is a note, not a stop.
        built = target_files.stat().st_mtime
        # Local changes, and the patch series, which also shows as changed files in the projects it patches.
        patched = ((state['source'].get('patches') or {}).get('projects') or {})
        newer = [path for path in sorted(set(state['source']['modified']) | set(patched))
                 if any(p.stat().st_mtime > built for p in build.changed_files(ws.src / path))]
        if (ws.state_dir / 'vendor.json').stat().st_mtime > built:
            newer.insert(0, 'the vendor files')
        if newer:
            ctx.echo(f'    note: out/ is older than {", ".join(newer[:10])}. If m has not run since, run it and '
                     'package again')

    actions = [Action('Check the manual build', func=check_out,
                      detail=f'{lunch} in out/, a target-files archive that holds every file m installed since'),
               Action('Verify the source tree', func=check_source,
                      detail='the one "build sync" or "build vendor" recorded'),
               Action('Check the vendor files', func=check_vendor_files,
                      detail='the images carry the vendor tree "build vendor" made'),
               Action('Compare times', func=check_age, detail='out/ against the vendor files and local changes')]

    def outputs():
        result = state['source']
        try:
            datetime = int(properties['ro.build.date.utc'])
        except (KeyError, ValueError):
            raise BuildStepError('the target-files build.prop has no ro.build.date.utc') from None
        # The build number m chose (eng.<user>.<date> unless BUILD_NUMBER was set), in the record's characters.
        number = re.sub(r'[^A-Za-z0-9._-]', '_', properties.get('ro.build.version.incremental') or 'unknown')[:64]
        current = {'outputs': dict(sync['outputs'], modified_sha256=result['modified_sha256'])}
        identity = android_identity(replace(ctx, variant=variant), current)
        target_sha256 = bw.sha_file(target_files)
        otatools = state['otatools']
        tools = {'commit': None, 'clean': None}
        build_identity = bw.digest({'source_identity': identity, 'build_number': number, 'network_isolation': 'off',
                                    'tools': tools, 'target_files_sha256': target_sha256, 'otatools': otatools, 'android_build': 'manual'})
        return {'target_files': ws.relative(target_files), 'target_files_sha256': target_sha256,
                'source_identity': identity, 'build_identity': build_identity, 'build_number': number,
                'tools': tools, 'otatools': otatools, 'build_datetime': datetime, 'variant': variant, 'lunch': lunch, 'official': False,
                'updater': ctx.updater, 'modified': result['modified'], 'descriptor_sha256': result['generated_input_descriptor_sha256'],
                'network_isolation': 'off', 'android_build': 'manual'}

    def valid(previous):
        return android_outputs_match(ws, previous['outputs'])

    return StepPlan('android', inputs, actions, outputs, valid)


def wants_manual_build(ctx: Context) -> bool:
    """"build package" on its own records a manual build when the Android step
    has no current record of its own: none, a manual one, or out/ changed."""
    passed = ctx.workspace.passed('android')
    if passed is None or (passed.get('inputs') or {}).get('android_build') == 'manual':
        return True
    try:
        return step_status(recorded_context(ctx, 'android'), 'android') != 'current'
    except (BuildStepError, build.BuildError, ValueError, OSError, KeyError):
        return True


def plan_package(ctx: Context) -> StepPlan:
    from . import image_package
    return image_package.plan(ctx)


def plan_verify(ctx: Context) -> StepPlan:
    from . import image_verify
    return image_verify.plan(ctx)


PLANS = {'sync': plan_sync, 'kernel': plan_kernel, 'vendor': plan_vendor, 'android': plan_android,
         'package': plan_package, 'verify': plan_verify}


# ------------------------------------------------------------------ runner

def step_status(ctx: Context, name: str, plan: StepPlan | None = None) -> str:
    """'current', 'stale', 'missing' or 'waiting' for one step."""
    plan = plan or PLANS[name](ctx)
    passed = ctx.workspace.passed(name)
    if plan.inputs is None:
        return 'waiting'
    if passed is None:
        return 'missing'
    return 'current' if inputs_current(plan, passed) and plan.valid(passed) else 'stale'


def recorded_context(ctx: Context, name: str) -> Context:
    """The options a passed step was built with: network isolation always, the
    variant and build number unless this command sets them. So "build verify"
    after "build all --variant userdebug" checks the userdebug build."""
    inputs = (ctx.workspace.passed(name) or {}).get('inputs') or {}
    changes = {}
    if isinstance(inputs.get('network_isolation'), bool):
        changes['allow_network'] = not inputs['network_isolation']
    if not ctx.variant_given and inputs.get('variant') in ctx.config['variants']:
        changes['variant'] = inputs['variant']
    if not os.environ.get('DIAMANEOS_BUILD_NUMBER') and isinstance(inputs.get('build_number'), str):
        changes['build_number'] = inputs['build_number']
    if not ctx.official_given and inputs.get('official') is True:
        changes['official'] = True
    if not ctx.updater_given and inputs.get('updater') is True:
        changes['updater'] = True
    if ctx.ota_successor is None and isinstance(inputs.get('ota_successor'), dict):
        changes['ota_successor'] = inputs['ota_successor']
    if name == 'android' and inputs.get('android_build') == 'manual':
        changes['manual'] = True
    return replace(ctx, **changes) if changes else ctx


def check_prerequisites(ctx: Context, name: str, steps) -> None:
    """A step run on its own needs every earlier step it consumes to be current."""
    for dependency in DEPENDS[name]:
        if dependency in steps:
            continue
        recorded = recorded_context(ctx, dependency)
        status = step_status(recorded, dependency)
        if status == 'current':
            continue
        built = ((ctx.workspace.passed(dependency) or {}).get('inputs') or {}).get('variant')
        if status in ('missing', 'waiting'):
            reason = 'has not run'
        elif built and built != recorded.variant:
            reason = f'was built as {built}, not {recorded.variant}'
        else:
            reason = 'is out of date (its inputs changed)'
        option = '' if recorded.variant == ctx.config['default_variant'] else ' --variant ' + recorded.variant
        release = f' --release {ctx.release}' if ctx.release else ''
        option += release
        if ctx.manual:
            raise UsageError(f'{dependency} {reason}. Run "diamaneos build vendor {ctx.device.codename}{release}", '
                             f'then m, then "diamaneos build package{release}" again')
        named = f' {ctx.device.codename}' if dependency == 'vendor' else ''
        raise UsageError(f'{dependency} {reason}. Run "diamaneos build {dependency}{named}{option}" '
                         f'or "diamaneos build all{option}"')


def synced_tools(ctx: Context) -> str | None:
    """The commit of the manifest's tools project in the passed sync, or None."""
    sync = ctx.workspace.passed('sync')
    if sync is None:
        return None
    try:
        return project_revision(synced_manifest(ctx, sync), TOOLS_PROJECT)
    except (BuildStepError, build.BuildError, OSError):
        return None


def tools_skew(ctx: Context, synced_now: bool, root: Path = ROOT) -> tuple[str, str] | None:
    """How the running tools relate to the commit the sync checked out at
    tools/diamaneos: None when they are that commit (or the source has no
    tools project), otherwise a kind and a message. 'moved': the sync of this
    command moved the checkout these tools run from. 'newer': they contain the
    commit. 'unknown': their commit is unknown. 'stale': they do not contain it,
    so their recipes and checks may not match the device tree."""
    synced, running = synced_tools(ctx), ctx.tools_commit
    if synced is None or running == synced:
        return None
    checkout = ctx.workspace.src / TOOLS_PROJECT
    if running is None:
        return 'unknown', f'cannot tell the commit of these tools ({root}). The source\'s {TOOLS_PROJECT} is at {synced}'
    if synced_now and checkout.resolve() == root.resolve():
        return 'moved', f'the sync moved these tools from {running[:12]} to {synced[:12]}'
    if run_git(['-C', root, 'merge-base', '--is-ancestor', synced, running], check=False).returncode == 0:
        return 'newer', (f'these tools ({running[:12]}) are newer than the source\'s {TOOLS_PROJECT} '
                         f'({synced[:12]}). build.json records the tools commit')
    return 'stale', (f'these tools ({root}, commit {running[:12]}) do not contain the source\'s {TOOLS_PROJECT} '
                     f'commit {synced[:12]}, so their vendor selection and image checks may not match the device '
                     f'tree. Run {checkout / "bin/diamaneos"} instead, or update this checkout')


def built_official(ctx: Context) -> bool:
    """The passed Android step built official images, whatever this command was given."""
    return ((ctx.workspace.passed('android') or {}).get('outputs') or {}).get('official') is True


def check_tools(ctx: Context, synced_now: bool, dry_run: bool = False, step: str | None = None) -> None:
    """Stop an official build before a step that uses the tools' recipes when
    the tools are not the source's, and warn otherwise. Start again with the
    new tools when the sync moved them. Packaging and checking an official
    build are official too."""
    skew = tools_skew(ctx, synced_now)
    if skew is None:
        return
    kind, message = skew
    if kind == 'moved':
        if ctx.restarted:
            raise UsageError(message + '. Run the same command again')
        raise ToolsUpdated(message, synced_tools(ctx))
    official = ctx.official or (step in ('package', 'verify') and built_official(ctx))
    if kind == 'stale' and official and not dry_run:
        raise UsageError(message)
    if kind in ('stale', 'unknown'):
        # For build.json: these tools may not match the source's.
        ctx.cache['tools_skew'] = kind
    ctx.echo(('warning: ' if kind == 'stale' else 'note: ') + message)


def run_steps(ctx: Context, steps, force=(), dry_run=False) -> None:
    try:
        run_each(ctx, steps, force, dry_run)
    finally:
        # The unpacked otatools.zip lasts for one command.
        remove_otatools(ctx)


def run_each(ctx: Context, steps, force, dry_run) -> None:
    ws = ctx.workspace
    runner = bw.Runner(ctx.allow_network, ctx.echo, ws.work / 'tmp')
    earlier_runs = None
    synced_now = tools_checked = False
    for name in steps:
        if not dry_run:
            check_prerequisites(ctx, name, steps)
        if name in TOOLS_CHECKED and not tools_checked:
            tools_checked = True
            check_tools(ctx, synced_now, dry_run, name)
        plan = PLANS[name](ctx)
        passed = ws.passed(name)
        if plan.inputs is None:
            status, fresh = f'waiting for {plan.waiting_for}', True
        else:
            fresh = name in force or passed is None or not inputs_current(plan, passed) or not plan.valid(passed)
            status = 'to run' if fresh else 'up to date'
            if dry_run and not fresh and earlier_runs:
                status = f'up to date unless {earlier_runs} changes its outputs'
        if dry_run:
            ctx.echo(f'{name}: {status}')
            if fresh or earlier_runs:
                for action in plan.actions:
                    ctx.echo('  - ' + action.text(runner.isolated(action)))
            if fresh and earlier_runs is None:
                earlier_runs = name
            continue
        if plan.inputs is None:
            raise UsageError(f'run "diamaneos build {plan.waiting_for}" first')
        if not fresh:
            ctx.echo(f'{name}: up to date')
            keep_official_choice(ctx, name)
            if name == 'vendor' and ctx.check_only:
                # A plain "m" follows, so the source must hold the vendor tree
                # even when a sync moved it aside.
                plan.actions[-1].func()
            continue
        log = ws.new_log(name)
        doing = 'checking the checkout' if name == 'sync' and ctx.check_only else \
            'recording the manual build' if name == 'android' and ctx.manual else 'running'
        ctx.echo(f'{name}: {doing} (log: {log})')
        record = {'inputs': plan.inputs, 'inputs_sha256': bw.digest(plan.inputs), 'log': str(log)}
        ws.write_state(name, dict(record, status='RUNNING'))
        ctx.cache['log'] = log
        try:
            for action in plan.actions:
                runner.run(action, log)
            outputs = plan.outputs()
        except KeyboardInterrupt:
            ws.write_state(name, dict(record, status='FAIL', error='interrupted'))
            raise
        except Exception as error:  # noqa: BLE001 - every failure is recorded and reported plainly
            message = str(error) if isinstance(error, (BuildStepError, build.BuildError)) else \
                f'{type(error).__name__}: {error}'
            ws.write_state(name, dict(record, status='FAIL', error=message))
            if isinstance(error, BuildStepError):
                raise
            raise BuildStepError(f'{name} failed: {message}\nFull log: {log}') from error
        ws.write_state(name, dict(record, status='PASS', outputs=outputs))
        keep_official_choice(ctx, name)
        ctx.echo(f'{name}: done')
        # A sync that only checked the checkout moved nothing.
        synced_now = synced_now or (name == 'sync' and not ctx.check_only)


def keep_official_choice(ctx: Context, name: str) -> None:
    """The workspace takes --official, --updater or their --no- forms only once
    the Android step has built its images that way, so a refused or failed
    command leaves the earlier choice."""
    if name == 'android' and ctx.official_given and not ctx.manual:
        remember_official(ctx.workspace, ctx.official)
    if name == 'android' and ctx.updater_given and not ctx.manual:
        remember_updater(ctx.workspace, ctx.updater)


def refuse_after_failed_android(ctx: Context) -> None:
    """After an Android step that failed or was stopped, out/ still holds the
    build from before it. "build package" must not record that as a build by
    hand, unless m has built again since."""
    state = ctx.workspace.state('android')
    if not state or state.get('status') == 'PASS' or (state.get('inputs') or {}).get('android_build') == 'manual':
        return
    try:
        built = find_target_files(ctx).stat().st_mtime
    except (BuildStepError, OSError):
        return  # recording the manual build says what out/ lacks
    if built <= (ctx.workspace.state_dir / 'android.json').stat().st_mtime:
        reason = state.get('error') or 'it was stopped'
        raise UsageError(f'the last "diamaneos build android" did not finish ({reason.splitlines()[0]}), so out/ '
                         'holds the build from before it. Run "diamaneos build android" again, or build with m '
                         'and then run "diamaneos build package"')


def remember_official(ws: bw.Workspace, official: bool) -> None:
    """Keep --official for later commands in this workspace, or forget it."""
    marker = ws.state_dir / OFFICIAL_MARKER
    if official:
        ws.state_dir.mkdir(parents=True, exist_ok=True)
        marker.write_text('Build official images in this workspace (DIAMANEOS_OFFICIAL_BUILD=true). '
                          '"diamaneos build all --no-official" turns it off.\n')
    else:
        marker.unlink(missing_ok=True)


def remember_updater(ws: bw.Workspace, updater: bool) -> None:
    """Keep --updater for later commands in this workspace, or forget it."""
    marker = ws.state_dir / UPDATER_MARKER
    if updater:
        ws.state_dir.mkdir(parents=True, exist_ok=True)
        marker.write_text('Add the Updater to the test images of this workspace (DIAMANEOS_UPDATER=true). '
                          '"diamaneos build all --no-updater" turns it off.\n')
    else:
        marker.unlink(missing_ok=True)


def output_present(ctx: Context, name: str) -> bool:
    """Whether a step's output already takes its disk space (resume)."""
    ws = ctx.workspace
    return {'sync': (ws.src / '.repo').is_dir(), 'kernel': (ws.kernel / 'current').is_symlink(),
            'vendor': (ws.vendor / 'current').is_symlink(),
            'android': (ctx.out / 'target' / 'product' / ctx.config['product']).is_dir(),
            'package': False, 'verify': False}[name]


def steps_to_run(ctx: Context, steps, force) -> list:
    """The steps that will run: forced ones, and from the first step that is
    not current on (a rerun can change later steps' inputs)."""
    for index, name in enumerate(steps):
        if name in force:
            return list(steps[index:])
        try:
            status = step_status(ctx, name)
        except (BuildStepError, ValueError, OSError, KeyError):
            status = 'stale'
        if status != 'current':
            return list(steps[index:])
    return []


def check_release(ctx: Context, step: str) -> None:
    """A checkout of a release tag moves to the branch or another tag only after "repo init -b" from the
    user, never in a command that names another."""
    followed = build.followed_release(ctx.workspace.src)
    # The kernel step does not use the checkout. A reproduction names its manifest commit itself.
    if followed and followed != ctx.release and not ctx.pinned and step != 'kernel':
        raise UsageError(f'the checkout follows the release tag {followed}. Use --release {followed}, or run '
                         f'"repo init -b {ctx.environment["manifest"]["branch"]}" and "repo sync" first')


def make_context(args, echo=print) -> Context:
    name = getattr(args, 'device', None)
    device = devices.get(name) if name else devices.sole()
    environment_path = Path(args.environment) if args.environment else device.path('build_environment')
    environment_raw = environment_path.read_bytes()
    environment = json.loads(environment_raw)
    build.validate_config(environment)
    if 'manifest' not in environment:
        raise UsageError('the build environment names no source manifest')
    release = getattr(args, 'release', None)
    if release:
        # The environment file stays the device's own: its SHA-256 names it, and sync records the tag.
        environment = build.with_release(environment, release)
    # What the environment declares about its inputs must be what the tools
    # use: the project input files and the stock release the vendor step takes.
    try:
        project_inputs = build.declared_identity(environment, environment_raw, ROOT)['project_inputs']
    except build.BuildError as error:
        raise UsageError(f'{environment_path.name}: {error}') from None
    recipe, _ = device.load('stock_image_recipe')
    selected = environment['device_inputs']
    if (selected['selected_stock_build'], selected['selected_stock_factory_sha256']) != \
            (recipe['stock_build'], recipe['archive_sha256']):
        raise UsageError(f'{environment_path.name} selects stock {selected["selected_stock_build"]}, but the vendor '
                         f'step uses {recipe["stock_build"]} (config/{device.files["stock_image_recipe"]})')
    config, config_raw = device.load('build')
    if config['product'] != device.lunch:
        raise UsageError(f'config/{device.files["build"]} builds {config["product"]}, but the device entry '
                         f'names {device.lunch}')
    declared = environment['workspace']
    source, output = Path(declared['source_subdirectory']), Path(declared['output_subdirectory'])
    if not output.is_relative_to(source) or output.relative_to(source).parts[:1] != (config['out_dir'],):
        raise UsageError(f'config/{device.files["build"]} out_dir does not match the environment\'s output directory')
    variant = args.variant or config['default_variant']
    if variant not in config['variants']:
        raise UsageError('unknown variant: ' + variant)
    if args.jobs is not None and not 1 <= args.jobs <= 1024:
        raise UsageError('--jobs must be between 1 and 1024')
    workspace = bw.locate(args.workspace)
    workspace.check_root()
    # A workspace synced shallow stays shallow. A plain "build all" must not
    # turn it into a full download.
    shallow = args.shallow or (workspace.state_dir / 'shallow').is_file()
    # Likewise a workspace that built with --official keeps building official images.
    given = getattr(args, 'official', None)
    official = given if given is not None else (workspace.state_dir / OFFICIAL_MARKER).is_file()
    # And one that built with --updater keeps the Updater in its test images.
    updater_given = getattr(args, 'updater', None)
    updater = updater_given if updater_given is not None else (workspace.state_dir / UPDATER_MARKER).is_file()
    successor = None
    if getattr(args, 'ota_successor_of', None):
        if os.environ.get('DIAMANEOS_BUILD_NUMBER'):
            raise UsageError('--ota-successor-of sets the build number itself. Unset DIAMANEOS_BUILD_NUMBER')
        successor = ota_test.base_facts(ota_test.load_record(Path(args.ota_successor_of)))
        # The successor is built like its base unless the command says otherwise, and then it must agree.
        variant = variant if args.variant else successor['variant']
        official = given if given is not None else successor['official']
        updater = updater_given if updater_given is not None else successor['updater']
        if variant not in config['variants']:
            raise UsageError('unknown variant of the base build: ' + variant)
        ota_test.check_context(successor, variant, official, official or updater)
    if official and updater_given is False:
        raise UsageError('an official build always includes the Updater. --no-updater goes with --no-official')
    pinned = None
    tools_commit = product_inputs.tools_identity().get('commit')
    if getattr(args, 'resolved_manifest', None):
        record = getattr(args, 'build_json', None)
        pinned = source_sync.load_pinned(
            Path(args.resolved_manifest), Path(record) if record else None, getattr(args, 'manifest_commit', None),
            environment, hashlib.sha256(environment_raw).hexdigest(), tools_commit if record else None)
    return Context(workspace=workspace, tools_commit=tools_commit, project_inputs=project_inputs,
                   environment_path=environment_path, environment=environment, environment_raw=environment_raw,
                   config=config, config_raw=config_raw, variant=variant, variant_given=bool(args.variant),
                   device=device, official=official, official_given=given is not None,
                   updater=updater, updater_given=updater_given is not None,
                   jobs=args.jobs, allow_network=args.allow_network,
                   factory_zip=Path(args.factory_zip).absolute() if args.factory_zip else None,
                   shallow=shallow, pinned=pinned, release=release, echo=echo,
                   dry_run=getattr(args, 'dry_run', False), ota_successor=successor)


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(
        prog='diamaneos build', description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog='Run "diamaneos build all --variant userdebug" for a test build with adb and root debugging. '
               '"diamaneos build kernel" builds the kernel from source (for maintainers, not part of build all).')
    result.add_argument('step', choices=('all',) + bw.STEPS + bw.MAINTAINER_STEPS)
    result.add_argument('device', nargs='?', metavar='CODENAME',
                        help='the device codename (' + ', '.join(devices.codenames()) + '). vendor needs it, the '
                             'other steps only when more than one device is supported')
    result.add_argument('--workspace', help='build directory (default: $DIAMANEOS_WORKSPACE, else <checkout>-build '
                                            'beside the checkout these tools run from, or the directory that holds '
                                            'it as src, else ~/diamaneos-build)')
    result.add_argument('--dry-run', action='store_true', help='print the plan and change nothing')
    result.add_argument('--variant', help='user (default) or userdebug')
    result.add_argument('--official', action=argparse.BooleanOptionalAction, default=None,
                        help='build official images (DIAMANEOS_OFFICIAL_BUILD=true): they include the Updater, '
                             'which checks DiamaneOS\'s update server. For DiamaneOS\'s own builder. Leave it off '
                             'for other builds. The workspace remembers the choice. --no-official turns it off')
    result.add_argument('--updater', action=argparse.BooleanOptionalAction, default=None,
                        help='add the Updater to a build that is not official (DIAMANEOS_UPDATER=true), so '
                             'DiamaneOS\'s own test builds test it. It checks DiamaneOS\'s update server but installs '
                             'nothing on a build signed with public test keys. Leave it off for other builds. The '
                             'workspace remembers the choice. --no-updater turns it off. --official includes it')
    result.add_argument('--jobs', type=int, help='parallel jobs (default: CPU count, limited by RAM)')
    result.add_argument('--allow-network', action='store_true',
                        help='compile with network access instead of without it. Only for hosts where '
                             'unprivileged user namespaces are unavailable. build.json records it')
    result.add_argument('--shallow', action='store_true',
                        help='sync: fetch only the resolved commits, not their history. Saves roughly '
                             'half of the source download and disk, but the checkout has no history '
                             'and moving to a new release fetches more')
    result.add_argument('--resolved-manifest', metavar='FILE',
                        help='sync: reproduce a recorded build: check out every project at the commit this '
                             'resolved manifest (an image set\'s resolved-manifest.xml) records, with the manifest '
                             'checkout at the recorded manifest commit instead of the branch head')
    result.add_argument('--build-json', metavar='FILE',
                        help='with --resolved-manifest: the image set\'s build.json. The resolved manifest must '
                             'match the SHA-256 it records, and it gives the manifest commit')
    result.add_argument('--manifest-commit', metavar='COMMIT',
                        help='with --resolved-manifest and no --build-json: the manifest commit the build recorded')
    result.add_argument('--release', metavar='RELEASE',
                        help='build a published release from its signed tag: the manifest at refs/tags/RELEASE '
                             'instead of the head of its branch. Give it to every step. With --official it '
                             'builds the release\'s official images, numbered RELEASE')
    result.add_argument('--from', dest='from_step', choices=bw.STEPS, help='all: rerun from this step')
    result.add_argument('--environment', metavar='FILE',
                        help='use this build environment file instead of config/build-environment-fp6.json, '
                             'for example the one an image set was built with')
    result.add_argument('--factory-zip', help='vendor: use this copy of the device maker\'s factory package instead of downloading it')
    result.add_argument('--ota-successor-of', metavar='IMAGES',
                        help='build the OTA test build N+1 of the image set IMAGES (N) for the update test: the same '
                             'tree (sync it with N\'s --resolved-manifest and --build-json), N\'s variant, a build date '
                             f'{ota_test.SUCCESSOR_SECONDS} s later and N\'s build number with {ota_test.SUFFIX}. '
                             'Its records mark it as a test build, which release signing refuses')
    return result


STEP_OPTIONS = {'shallow': ('sync', 'all'), 'factory_zip': ('vendor', 'all'), 'official': ('android', 'all'),
                'updater': ('android', 'all'),
                'from_step': ('all',), 'resolved_manifest': ('sync', 'all'), 'build_json': ('sync', 'all'),
                'manifest_commit': ('sync', 'all'), 'release': bw.STEPS + ('all',),
                'ota_successor_of': ('android', 'all')}


def main(argv=None, echo=print) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    args = parser().parse_args(argv)
    # Set only for the command that starts again after its sync moved the tools.
    restarted = os.environ.pop(RESTARTED, None)
    try:
        if args.step == 'vendor' and not args.device:
            raise UsageError('name the device: diamaneos build vendor CODENAME. ' + devices.supported())
        for option, steps in STEP_OPTIONS.items():
            value = getattr(args, option)
            # --no-official and --no-updater are given too, as False.
            given = value is not None if option in ('official', 'updater') else bool(value)
            if given and args.step not in steps:
                raise UsageError(f'--{option.replace("_", "-")} is an option of: ' + ', '.join(steps))
        if (args.build_json or args.manifest_commit) and not args.resolved_manifest:
            raise UsageError('--build-json and --manifest-commit go with --resolved-manifest')
        if args.resolved_manifest and args.from_step not in (None, 'sync'):
            raise UsageError('--resolved-manifest runs the sync step. It does not go with --from ' + args.from_step)
        if args.release and args.resolved_manifest:
            raise UsageError('--release builds the source its tag pins. It does not go with --resolved-manifest')
        ctx = make_context(args, echo)
        check_release(ctx, args.step)
        ctx.restarted = restarted is not None
        for note in ctx.pinned.notes if ctx.pinned else ():
            echo('note: ' + note)
        steps = bw.STEPS if args.step == 'all' else (args.step,)
        force = ()
        if args.from_step:
            steps = bw.STEPS[bw.STEPS.index(args.from_step):]
            force = (args.from_step,)
        elif args.step == 'vendor' and not pinned_sync(ctx.workspace):
            # After a plain "repo sync": check the checkout as it is and record
            # it, as "build sync" does after its own repo sync. The vendor
            # files are made again only when they are out of date.
            ctx.check_only = True
            steps, force = ('sync', 'vendor'), ('sync',)
        elif args.step == 'package' and wants_manual_build(ctx):
            # After a plain "m": record out/ as the Android step, then package
            # and check the images.
            refuse_after_failed_android(ctx)
            ctx.manual, ctx.check_only = True, not pinned_sync(ctx.workspace)
            steps = force = (('sync',) if ctx.check_only else ()) + ('android', 'package', 'verify')
        elif args.step != 'all':
            force = (args.step,)
        elif ctx.pinned:
            force = ('sync',)
        elif ctx.follows_branch and pinned_sync(ctx.workspace):
            # A reproduction keeps its source until "build sync" moves on.
            commit = pinned_sync(ctx.workspace).get('manifest_commit')
            echo(f'note: the last sync reproduced a pinned resolved manifest (manifest commit {commit}), '
                 'and "build all" builds that source. Run "diamaneos build sync" to move to the head of '
                 f'{ctx.environment["manifest"]["branch"]}.')
        elif ctx.follows_branch:
            # Like repo sync before a build: move to the branch head. Later
            # steps rerun only if the synced tree changed.
            force = ('sync',)
        if restarted is not None and restarted == ctx.tools_commit:
            # The sync that moved these tools has just passed, so keep it.
            force = tuple(step for step in force if step != 'sync')
        if ctx.official and not ctx.official_given:
            echo('note: this workspace builds official images (DIAMANEOS_OFFICIAL_BUILD=true), which include the '
                 'Updater. --no-official turns that off')
        if ctx.updater and not ctx.updater_given and not ctx.official:
            echo('note: this workspace adds the Updater to its test images (DIAMANEOS_UPDATER=true). --no-updater '
                 'turns that off')
        if ctx.ota_successor:
            echo('note: an OTA test build for the update test, never a release:\n'
                 + ota_test.plan_text(ctx.ota_successor))
        if not args.workspace and not os.environ.get('DIAMANEOS_WORKSPACE') and not args.dry_run:
            echo(f'workspace: {ctx.workspace.root}')
        if args.dry_run:
            echo(f'Workspace: {ctx.workspace.root} (variant {ctx.variant}'
                 f'{", official" if ctx.official else ", with the Updater" if ctx.updater else ""})')
            run_steps(ctx, steps, force, dry_run=True)
            return 0
        pending = steps_to_run(ctx, steps, force)
        compiles = ('kernel', 'vendor') + (() if ctx.manual else ('android',))
        need_isolation = not ctx.allow_network and any(s in compiles for s in pending)
        with ctx.workspace.lock():
            if ctx.official_given:
                # A missing earlier step is the clearer message for a command
                # that names --official or --no-official.
                check_prerequisites(ctx, steps[0], steps)
            present = {s for s in pending if output_present(ctx, s)}
            ctx.host = bw.check_host(ctx.workspace, pending, ctx.environment, ctx.config, need_isolation,
                                     present=present)
            for warning in ctx.host['warnings']:
                echo('note: ' + warning)
            from . import process
            with process.interrupt_on_termination():
                run_steps(ctx, steps, force)
        if 'package' in steps or 'verify' in steps:
            latest = ctx.workspace.images / 'latest'
            if latest.is_symlink():
                echo(f'Images: {latest.resolve()}\nNext: {launcher()} flash-steps --workspace {ctx.workspace.root}')
        if args.step == 'vendor':
            echo(f'Next, in {ctx.workspace.src}: source build/envsetup.sh, lunch {ctx.device.lunch}-'
                 f'{ctx.config["release_config"]}-{ctx.variant}, {MANUAL_TARGETS}')
        return 0
    except ToolsUpdated as update:
        # Like repo after it updates itself: run the command again with the
        # new tools, so no step mixes their code with the old.
        echo(f'note: {update}. Starting again with the new tools')
        os.environ[RESTARTED] = update.commit
        sys.stdout.flush()
        sys.stderr.flush()
        try:
            os.execv(sys.executable, [sys.executable, str(DIAMANEOS), 'build', *argv])
        except OSError as error:
            print(f'ERROR: cannot start again ({error}). Run the same command again', file=sys.stderr)
            return 2
        return 0
    except KeyboardInterrupt:
        echo('interrupted. Run the same command again to continue')
        return 130
    except BuildStepError as error:
        print('ERROR: ' + str(error), file=sys.stderr)
        return error.exit_code
    except (build.BuildError, ValueError, OSError, KeyError) as error:
        print('ERROR: ' + str(error), file=sys.stderr)
        return 2
    except Exception as error:  # noqa: BLE001 - report, never a traceback
        print(f'ERROR: unexpected {type(error).__name__}: {error}', file=sys.stderr)
        return 4
