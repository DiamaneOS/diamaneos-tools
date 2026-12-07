"""build sync end to end with a stand-in repo tool and local repositories.

Covers the move from a workspace made with the old overlay flow: its local
manifest and its generated kernel tree must be moved aside before repo checks
out the kernel prebuilts project at the same path.
"""
import argparse
import contextlib
import hashlib
import io
import json
import os
import shutil
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'src'))
from diamaneos_tools import build, build_steps as steps, build_workspace as bw

FAKE_REPO = textwrap.dedent('''\
    #!/usr/bin/env python3
    """Enough of repo for build sync: init, sync [-m FILE] and manifest [-r] on local repositories."""
    import json, os, subprocess, sys
    import xml.etree.ElementTree as ET
    urls = json.loads(os.environ['FAKE_REPO_URLS'])

    def git(*args, cwd=None):
        return subprocess.run(['git', *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()

    def manifest():
        if os.path.isdir('.repo/local_manifests') and os.listdir('.repo/local_manifests'):
            sys.exit('error: local manifest names a project the manifest does not have')
        root = ET.parse('.repo/manifests/default.xml').getroot()
        for include in root.findall('include'):
            root.remove(include)
            for element in ET.parse('.repo/manifests/' + include.get('name')).getroot():
                if element.tag == 'remove-project':
                    for project in [p for p in root.findall('project') if p.get('name') == element.get('name')]:
                        root.remove(project)
                else:
                    root.append(element)
        return root

    command, args = sys.argv[1], sys.argv[2:]
    if command == 'init':
        url, branch = args[args.index('-u') + 1], args[args.index('-b') + 1]
        option = lambda name: next(a.split('=', 1)[1] for a in args if a.startswith(name + '='))
        # Like repo, it resolves --repo-rev from what an existing .repo/repo has.
        cloned = os.path.isdir('.repo/repo/.git')
        for path, origin in (('.repo/manifests', url), ('.repo/repo', option('--repo-url'))):
            if not os.path.isdir(path + '/.git'):
                os.makedirs(path, exist_ok=True)
                git('init', '-q', cwd=path)
                git('remote', 'add', 'origin', origin, cwd=path)
            git('remote', 'set-url', 'origin', origin, cwd=path)
        # Like repo: a tag is fetched as itself, and branch.default.merge names what init was given.
        tag = branch.startswith('refs/tags/')
        local = branch if tag else 'refs/remotes/origin/' + branch
        git('fetch', '-q', urls[url], '+%s:%s' % (branch if tag else 'refs/heads/' + branch, local),
            cwd='.repo/manifests')
        git('checkout', '-q', '--detach', local, cwd='.repo/manifests')
        git('config', 'branch.default.merge', branch if tag else 'refs/heads/' + branch, cwd='.repo/manifests')
        if not cloned:
            git('fetch', '-q', '--tags', urls[option('--repo-url')], cwd='.repo/repo')
        git('checkout', '-q', '--detach', option('--repo-rev'), cwd='.repo/repo')
    elif command == 'sync':
        root = ET.parse(args[args.index('-m') + 1]).getroot() if '-m' in args else manifest()
        fetch = {r.get('name'): r for r in root.findall('remote')}
        default = root.find('default')
        for project in root.findall('project'):
            remote = fetch[project.get('remote', default.get('remote'))]
            revision = project.get('revision', remote.get('revision'))
            path = project.get('path', project.get('name'))
            if not os.path.exists(path + '/.git'):
                if os.path.isdir(path) and os.listdir(path):
                    sys.exit('error: cannot initialize work tree in non-empty directory ' + path)
                os.makedirs(path, exist_ok=True)
                git('init', '-q', cwd=path)
            git('fetch', '-q', urls[remote.get('fetch') + project.get('name')],
                '+refs/heads/*:refs/remotes/%s/*' % remote.get('name'), '+refs/tags/*:refs/tags/*', cwd=path)
            commit = len(revision) == 40 and all(c in '0123456789abcdef' for c in revision)
            exact = commit or revision.startswith('refs/tags/')
            target = revision if exact else 'refs/remotes/%s/%s' % (remote.get('name'), revision)
            git('checkout', '-q', '--detach', target, cwd=path)
    elif command == 'manifest':
        root = manifest()
        if '-r' in args:
            for project in root.findall('project'):
                project.set('revision', git('rev-parse', 'HEAD', cwd=project.get('path', project.get('name'))))
        sys.stdout.write(ET.tostring(root, encoding='unicode'))
    ''')


def git(path, *args):
    return subprocess.run(['git', '-C', str(path), '-c', 'user.name=Fixture', '-c', 'user.email=f@example.invalid',
                           '-c', 'commit.gpgsign=false', '-c', 'tag.gpgsign=false', *args],
                          check=True, capture_output=True, text=True).stdout.strip()


def remote(path, files, branch='android17'):
    path.mkdir(parents=True)
    git(path, 'init', '-q', '-b', branch)
    for name, text in files.items():
        (path / name).parent.mkdir(parents=True, exist_ok=True)
        (path / name).write_text(text)
    git(path, 'add', '-A')
    git(path, 'commit', '-qm', 'fixture')
    return git(path, 'rev-parse', 'HEAD')


class SyncFlowTests(unittest.TestCase):
    def setUp(self):
        self.lines = []
        temp = tempfile.TemporaryDirectory(); self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        remotes = self.root / 'remotes'
        base = 'https://example.invalid/'
        self.example = remotes / 'device_example'
        remote(self.example, {'example.mk': 'PRODUCT := example\n'})
        self.kernel_commit = remote(remotes / 'kernels', {'Image': 'kernel\n', 'BoardConfigKernel.mk': '\n'})
        self.build_commit = remote(remotes / 'build', {'envsetup.sh': '\n'})
        # GrapheneOS's manifest, which includes the DiamaneOS projects.
        upstream = (f'<manifest>\n  <remote name="grapheneos" fetch="{base}"/>\n  <default remote="grapheneos"/>\n'
                    f'  <project name="build" path="build/make" revision="{self.build_commit}"/>\n'
                    f'  <project name="branding" revision="{"1" * 40}"/>\n</manifest>\n')
        diamaneos = (f'<manifest><remote name="diamaneos" fetch="{base}" revision="android17"/>'
                     '<remove-project name="branding"/>'
                     '<project name="device_example" path="device/example" remote="diamaneos"/>'
                     '<project name="device_fairphone_FP6-kernels" path="device/fairphone/FP6-kernel" '
                     'remote="diamaneos" clone-depth="1"/></manifest>')
        self.manifest_repository = remotes / 'manifest'
        self.manifest_commit = remote(self.manifest_repository, {
            'default.xml': upstream.replace('</manifest>', '  <include name="diamaneos.xml" />\n</manifest>'),
            'diamaneos.xml': diamaneos})
        self.tool = tool = remotes / 'git-repo'
        remote(tool, {'repo': 'repo tool\n'}, branch='main')
        git(tool, 'tag', '-a', 'v-test', '-m', 'test release')
        urls = {base + 'platform_manifest.git': str(remotes / 'manifest'), base + 'git-repo': str(tool),
                base + 'device_example': str(self.example), base + 'device_fairphone_FP6-kernels': str(remotes / 'kernels'),
                base + 'build': str(remotes / 'build')}
        environment = json.loads((ROOT / 'config/build-environment-fp6.json').read_text())
        environment['manifest']['url'] = base + 'platform_manifest.git'
        environment['manifest']['branch'] = 'android17'
        environment['upstream']['default_manifest_sha256'] = hashlib.sha256(upstream.encode()).hexdigest()
        environment['upstream']['repo_tool'].update(url=base + 'git-repo', release_tag='v-test',
                                                    tag_object=git(tool, 'rev-parse', 'v-test^{tag}'),
                                                    peeled_commit=git(tool, 'rev-parse', 'v-test^{}'))
        self.environment = self.root / 'environment.json'
        self.environment.write_text(json.dumps(environment))
        bin_dir = self.root / 'bin'
        bin_dir.mkdir()
        (bin_dir / 'repo').write_text(FAKE_REPO)
        (bin_dir / 'repo').chmod(0o755)
        self.urls = urls
        self.bad_signature = False
        for patcher in (mock.patch.dict(os.environ, {'FAKE_REPO_URLS': json.dumps(urls),
                                                     'PATH': str(bin_dir) + os.pathsep + os.environ['PATH']}),
                        mock.patch.object(build, '_run', side_effect=self.run_without_signatures)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.ctx = self.context()
        self.src = self.ctx.workspace.src

    def context(self, **kw):
        values = dict(workspace=str(self.root / 'ws'), environment=str(self.environment), variant=None, jobs=1,
                      allow_network=True, factory_zip=None, shallow=False)
        values.update(kw)
        return steps.make_context(argparse.Namespace(**values), self.lines.append)

    original_run = staticmethod(build._run)

    def run_without_signatures(self, command, cwd=None, env=None, timeout=120):
        # The stand-in repo tool's tag is unsigned, and its URL stands for a local repository.
        # Everything else runs for real.
        command = [self.urls.get(arg, arg) if 'fetch' in command else arg for arg in command]
        if 'verify-tag' in command:
            if self.bad_signature:
                raise build.BuildError('command failed closed: git')
            return subprocess.CompletedProcess(command, 0, b'', b'Good signature\n')
        return self.original_run(command, cwd=cwd, env=env, timeout=timeout)

    def sync(self, ctx=None):
        self.ctx = ctx or self.context()
        plan = steps.plan_sync(self.ctx)
        runner = bw.Runner(True, lambda *a: None)
        self.ctx.workspace.logs.mkdir(parents=True, exist_ok=True)
        log = self.ctx.workspace.new_log('sync')
        for action in plan.actions:
            runner.run(action, log)
        return plan.outputs()

    def old_overlay_workspace(self):
        """What the old flow left: its overlay and a generated kernel tree."""
        local = self.src / '.repo/local_manifests'
        local.mkdir(parents=True)
        (local / 'diamaneos.xml').write_text('<manifest><remove-project name="old"/></manifest>')
        kernel = self.src / 'device/fairphone/FP6-kernel'
        kernel.mkdir(parents=True)
        (kernel / 'Image').write_text('generated kernel\n')
        (self.src / '.repo/diamaneos-generated-inputs.json').write_text(json.dumps({'schema_version': 2}))

    def test_sync_moves_the_old_layout_aside_and_records_the_resolved_manifest(self):
        self.old_overlay_workspace()
        outputs = self.sync()
        self.assertEqual(self.kernel_commit, outputs['kernel_prebuilts_commit'])
        self.assertEqual(self.manifest_commit, outputs['manifest_commit'])
        self.assertEqual(3, outputs['project_count'])
        self.assertFalse((self.src / 'branding').exists())
        self.assertEqual(bw.sha_file(self.ctx.resolved_manifest), outputs['resolved_manifest_sha256'])
        self.assertTrue((self.src / 'device/fairphone/FP6-kernel/.git').exists())
        self.assertEqual('generated kernel\n',
                         (self.src / '.repo/diamaneos-previous-inputs/kernel/Image').read_text())
        self.assertTrue((self.src / '.repo/diamaneos-previous-local-manifests/diamaneos.xml').is_file())
        self.assertFalse((self.src / '.repo/local_manifests').exists())

    def test_an_official_sync_takes_the_pinned_grapheneos_manifest_with_the_included_projects(self):
        outputs = self.sync(self.context(official=True))
        rows, _ = build.parse_project_map(self.ctx.resolved_manifest.read_bytes())
        self.assertEqual([('build/make', self.build_commit), ('device/example', git(self.example, 'rev-parse', 'HEAD')),
                          ('device/fairphone/FP6-kernel', self.kernel_commit)], [(row[0], row[3]) for row in rows])
        self.assertNotIn('deviations', outputs)
        # GrapheneOS's part changed: a warning, and an official build stops.
        default = self.manifest_repository / 'default.xml'
        default.write_text(default.read_text().replace('<manifest>', '<manifest>\n  <!-- edited -->'))
        git(self.manifest_repository, 'commit', '-qam', 'edit')
        self.assertEqual(["default.xml is not GrapheneOS 2026120600's signed default.xml with one include line"],
                         self.sync()['deviations'])
        with self.assertRaisesRegex(build.BuildError, 'is not GrapheneOS 2026120600'):
            self.sync(self.context(official=True))

    def test_a_new_branch_commit_changes_the_sync_outputs(self):
        first = self.sync()
        (self.example / 'example.mk').write_text('PRODUCT := changed\n')
        git(self.example, 'commit', '-qam', 'change')
        second = self.sync()
        self.assertNotEqual(first['project_map_sha256'], second['project_map_sha256'])
        self.assertEqual(first['manifest_commit'], second['manifest_commit'])
        self.assertEqual(git(self.example, 'rev-parse', 'HEAD'), git(self.src / 'device/example', 'rev-parse', 'HEAD'))

    def test_a_sync_with_local_changes_warns_and_records_them_unless_official(self):
        clean = self.sync()
        self.assertEqual(([], None), (clean['modified'], clean['modified_sha256']))
        (self.src / 'device/example/example.mk').write_text('local edit\n')
        self.lines.clear()
        changed = self.sync()
        self.assertEqual(['device/example'], changed['modified'])
        self.assertTrue(changed['modified_sha256'])
        self.assertEqual(clean['project_map_sha256'], changed['project_map_sha256'])
        self.assertTrue(any('warning: local changes in device/example' in line for line in self.lines))
        with self.assertRaisesRegex(build.BuildError, 'dirty or untracked content: device/example'):
            self.sync(self.context(official=True))

    def add_patch_series(self):
        """A patch project in the manifest, with one patch for device/example."""
        from diamaneos_tools import patches
        base = 'https://example.invalid/'
        scratch = self.root / 'scratch'
        git(self.root, 'clone', '-q', str(self.example), str(scratch))
        (scratch / 'example.mk').write_text('PRODUCT := example\nHARDENED := true\n')
        diff = subprocess.run(['git', '-C', str(scratch), 'diff', '--full-index'], check=True,
                              capture_output=True).stdout
        shutil.rmtree(scratch)
        queue = self.root / 'remotes/patches'
        remote(queue, {'README': 'patches\n'})
        (queue / 'patches').mkdir()
        (queue / 'patches/0001.patch').write_bytes(diff)
        series = {'schema': 1, 'patches': [{
            'id': '0001', 'project': 'device/example', 'file': 'patches/0001.patch',
            'sha256': hashlib.sha256(diff).hexdigest(), 'title': 'Harden the example', 'kind': 'fix',
            'files': patches.pins(self.example, 'HEAD', queue / 'patches/0001.patch')}]}
        (queue / 'series.json').write_text(json.dumps(series, indent=1))
        git(queue, 'add', '-A')
        git(queue, 'commit', '-qm', 'series')
        included = self.manifest_repository / 'diamaneos.xml'
        included.write_text(included.read_text().replace(
            '</manifest>', f'<project name="platform_patches" path="{patches.PROJECT}" remote="diamaneos"/></manifest>'))
        git(self.manifest_repository, 'commit', '-qam', 'patch series')
        self.urls[base + 'platform_patches'] = str(queue)
        os.environ['FAKE_REPO_URLS'] = json.dumps(self.urls)

    def test_a_patch_series_in_the_manifest_is_applied_and_recorded(self):
        plain = self.sync()
        self.assertNotIn('patches', plain)
        self.assertNotIn('patches_sha256', steps.source_record({'outputs': plain}))
        self.add_patch_series()
        outputs = self.sync(self.context(official=True))
        example = self.src / 'device/example'
        self.assertIn('HARDENED', (example / 'example.mk').read_text())
        # The checkout stays at the manifest commit, and so does the resolved manifest.
        commit = git(self.example, 'rev-parse', 'HEAD')
        self.assertEqual(commit, git(example, 'rev-parse', 'HEAD'))
        rows, _ = build.parse_project_map(self.ctx.resolved_manifest.read_bytes())
        self.assertIn(('device/example', commit), [(row[0], row[3]) for row in rows])
        self.assertEqual({'base': commit, 'tree': git(example, 'write-tree'), 'patches': ['0001']},
                         outputs['patches']['projects']['device/example'])
        self.assertEqual(outputs['patches']['sha256'], outputs['patches_sha256'])
        self.assertEqual(outputs['patches_sha256'], steps.source_record({'outputs': outputs})['patches_sha256'])
        # The series is no local change, also for an official build.
        self.assertEqual(([], None), (outputs['modified'], outputs['modified_sha256']))
        self.assertNotIn('deviations', outputs)
        # A sync that changes nothing under the patch: the same record, and the file keeps its time.
        stamp = (example / 'example.mk').stat().st_mtime_ns
        again = self.sync(self.context(official=True))
        self.assertEqual(outputs['patches'], again['patches'])
        self.assertEqual(stamp, (example / 'example.mk').stat().st_mtime_ns)
        # The patched file changes upstream: the sync stops and names the patch.
        (self.example / 'example.mk').write_text('PRODUCT := changed\n')
        git(self.example, 'commit', '-qam', 'change')
        with self.assertRaisesRegex(bw.BuildStepError, '0001: 1 file.s. are not what the patch was pinned to'):
            self.sync()
        self.assertEqual('PRODUCT := changed\n', (example / 'example.mk').read_text())
        with self.assertRaisesRegex(build.BuildError, 'the patch series is not applied to device/example'):
            build.verify_branch_checkout(self.ctx.environment, self.src, self.ctx.environment_sha256,
                                         allow_modified=True)

    def test_a_sync_record_without_the_series_is_stale_once_the_manifest_has_one(self):
        plain = self.sync()
        self.assertTrue(steps.plan_sync(self.ctx).valid({'outputs': plain}))
        self.add_patch_series()
        outputs = self.sync()
        plan = steps.plan_sync(self.ctx)
        self.assertTrue(plan.valid({'outputs': outputs}))
        # What tools from before the series wrote for the same manifest: no patch record.
        old = {key: value for key, value in outputs.items() if key not in ('patches', 'patches_sha256')}
        self.assertFalse(plan.valid({'outputs': old}))

    def test_packaging_after_m_checks_the_series_and_never_applies_it(self):
        self.add_patch_series()
        applied = self.sync()  # Stands in for "build vendor" before m, which puts the series on.
        example = self.src / 'device/example'
        manual = self.context()
        manual.check_only = manual.manual = True
        self.assertEqual(['Check the repo tool and manifest', 'Check the patch series', 'Clear stale inputs',
                          'Verify the source tree'],
                         [action.description for action in steps.plan_sync(manual).actions])
        self.assertEqual(applied['patches_sha256'], self.sync(manual)['patches_sha256'])
        # The series came off before m: out/ lacks it, so packaging stops and leaves the tree as it is.
        git(example, 'reset', '-q', '--hard')
        stamp = (example / 'example.mk').stat().st_mtime_ns
        with self.assertRaisesRegex(bw.BuildStepError, 'the patch series is not applied to device/example. Run '
                                    '"diamaneos patches apply", then m and "diamaneos build package" again. out/ '
                                    'was built without the series'):
            self.sync(manual)
        self.assertNotIn('HARDENED', (example / 'example.mk').read_text())
        self.assertEqual(stamp, (example / 'example.mk').stat().st_mtime_ns)
        self.assertEqual('', git(example, 'diff', '--cached', '--name-only'))

    def test_build_vendor_checks_a_plain_repo_checkout_and_records_it_like_a_sync(self):
        synced = self.sync()  # Stands in for a plain "repo init" and "repo sync".
        shutil.rmtree(self.ctx.workspace.state_dir)
        ctx = self.context()
        ctx.check_only = True
        plan = steps.plan_sync(ctx)
        self.assertEqual(['Check the repo tool and manifest', 'Apply the patch series', 'Clear stale inputs',
                          'Verify the source tree'],
                         [action.description for action in plan.actions])
        self.assertFalse(any(action.argv or action.network for action in plan.actions))
        checked = self.sync(ctx)
        for key in steps.SOURCE_KEYS + ('project_count', 'manifest_url', 'manifest_branch', 'modified'):
            self.assertEqual(synced[key], checked[key], key)
        self.assertEqual(bw.sha_file(ctx.resolved_manifest), checked['resolved_manifest_sha256'])
        (self.src / 'device/example/example.mk').write_text('local edit\n')
        self.assertEqual(['device/example'], self.sync(ctx)['modified'])
        official = self.context(official=True)
        official.check_only = True
        with self.assertRaisesRegex(build.BuildError, 'dirty or untracked content: device/example'):
            self.sync(official)
        # Another repo tool is a warning. An official build is told how to get the pinned one.
        git(self.src / '.repo/repo', 'commit', '-q', '--allow-empty', '-m', 'another repo tool')
        (self.src / 'device/example/example.mk').write_text('PRODUCT := example\n')
        deviations = self.sync(ctx)['deviations']
        self.assertEqual(1, len(deviations))
        self.assertRegex(deviations[0], 'repo tool is not the pinned v-test')
        self.assertTrue(any('warning: the checkout\'s repo tool' in line and '--official refuses it' in line
                            for line in self.lines))
        with self.assertRaisesRegex(bw.BuildStepError, 'Run "repo init --repo-rev=v-test" and "repo sync" again'):
            self.sync(official)

    def new_repo_tool_release(self, **pin):
        """The next repo release, pinned in the environment (or with the pin values given)."""
        (self.tool / 'repo').write_text('repo tool, next release\n')
        git(self.tool, 'commit', '-qam', 'next release')
        git(self.tool, 'tag', '-a', 'v-next', '-m', 'next release')
        values = {'release_tag': 'v-next', 'tag_object': git(self.tool, 'rev-parse', 'v-next^{tag}'),
                  'peeled_commit': git(self.tool, 'rev-parse', 'v-next^{}')} | pin
        environment = json.loads(self.environment.read_text())
        environment['upstream']['repo_tool'].update(values)
        self.environment.write_text(json.dumps(environment))
        return values

    def repo_tool_tags(self):
        return git(self.src / '.repo/repo', 'tag', '--list').split()

    def test_an_existing_checkout_fetches_a_new_repo_tool_pin_before_repo_init(self):
        self.sync()
        pin = self.new_repo_tool_release()
        self.lines.clear()
        outputs = self.sync(self.context(official=True))
        self.assertEqual(self.manifest_commit, outputs['manifest_commit'])
        self.assertEqual(pin['peeled_commit'], git(self.src / '.repo/repo', 'rev-parse', 'HEAD'))
        self.assertEqual(pin['tag_object'], git(self.src / '.repo/repo', 'rev-parse', 'refs/tags/v-next'))
        self.assertIn('    fetched the signed repo tool tag v-next from https://example.invalid/git-repo', self.lines)
        # The next sync has the tag and fetches nothing.
        self.lines.clear()
        self.sync()
        self.assertFalse(any('fetched the signed repo tool tag' in line for line in self.lines))

    def test_a_repo_tool_tag_that_fails_a_check_stops_before_repo_init(self):
        self.sync()
        head = git(self.src / '.repo/repo', 'rev-parse', 'HEAD')
        self.new_repo_tool_release(tag_object='0' * 40)
        with self.assertRaisesRegex(build.BuildError, 'tag v-next at https://example.invalid/git-repo is not the '
                                                      'pinned tag object'):
            self.sync()
        commit = git(self.tool, 'rev-parse', 'v-next^{}')
        tag_object = git(self.tool, 'rev-parse', 'v-next^{tag}')
        cases = [({'tag_object': tag_object, 'peeled_commit': head}, 'does not point to the pinned commit'),
                 ({'tag_object': tag_object, 'peeled_commit': commit}, 'no good signature from the repo keyring')]
        self.bad_signature = True
        for pin, message in cases:
            environment = json.loads(self.environment.read_text())
            environment['upstream']['repo_tool'].update(pin)
            self.environment.write_text(json.dumps(environment))
            with self.assertRaisesRegex(build.BuildError, message):
                self.sync()
        # Nothing was stored and repo init did not run.
        self.assertEqual(['v-test'], self.repo_tool_tags())
        self.assertEqual(head, git(self.src / '.repo/repo', 'rev-parse', 'HEAD'))
        # A local tag of that name elsewhere is never moved.
        self.bad_signature = False
        git(self.src / '.repo/repo', 'tag', 'v-next', head)
        with self.assertRaisesRegex(build.BuildError, 'has a tag v-next that is not the pinned tag object'):
            self.sync()
        self.assertEqual(head, git(self.src / '.repo/repo', 'rev-parse', 'v-next'))

    def test_a_directory_without_a_checkout_is_named_as_such(self):
        ctx = self.context()
        ctx.check_only = True
        with self.assertRaisesRegex(bw.BuildStepError, 'is not a repo checkout'):
            self.sync(ctx)

    def release(self, name='2026102300', annotated=True):
        """A release tag as the project makes them: a commit on top of the branch that pins the projects,
        which only the tag points at. Then the branches move on."""
        example = git(self.example, 'rev-parse', 'HEAD')
        included = self.manifest_repository / 'diamaneos.xml'
        included.write_text(included.read_text().replace(
            'path="device/example" remote="diamaneos"', f'path="device/example" remote="diamaneos" revision="{example}"'))
        git(self.manifest_repository, 'commit', '-qam', 'release ' + name)
        git(self.manifest_repository, 'tag', *(['-a', '-m', 'release ' + name] if annotated else []), name)
        commit = git(self.manifest_repository, 'rev-parse', 'HEAD')
        git(self.manifest_repository, 'reset', '-q', '--hard', 'HEAD~1')
        for repository, name_ in ((self.example, 'example.mk'), (self.manifest_repository, 'README')):
            (repository / name_).write_text(f'after {name}\n')
            git(repository, 'add', name_)
            git(repository, 'commit', '-qm', 'after ' + name)
        return commit, example

    def passed(self, ctx, outputs):
        plan = steps.plan_sync(ctx)
        ctx.workspace.write_state('sync', {'status': 'PASS', 'inputs': plan.inputs,
                                           'inputs_sha256': bw.digest(plan.inputs), 'outputs': outputs})

    def main(self, *argv):
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            code = steps.main([*argv, '--workspace', str(self.root / 'ws'), '--environment', str(self.environment)],
                              self.lines.append)
        return code, errors.getvalue()

    def test_a_release_syncs_to_its_signed_tag_and_stays_there(self):
        commit, example = self.release()
        ctx = self.context(release='2026102300')
        self.assertFalse(ctx.follows_branch)
        init = next(a for a in steps.plan_sync(ctx).actions if a.argv and a.argv[:2] == ['repo', 'init'])
        self.assertEqual('refs/tags/2026102300', init.argv[init.argv.index('-b') + 1])
        outputs = self.sync(ctx)
        self.assertEqual(('refs/tags/2026102300', commit), (outputs['manifest_branch'], outputs['manifest_commit']))
        self.assertEqual(git(self.manifest_repository, 'rev-parse', 'refs/tags/2026102300'),
                         outputs['manifest_tag_object'])
        self.assertEqual(example, git(self.src / 'device/example', 'rev-parse', 'HEAD'))
        # build all keeps the tag although the branch moved on.
        self.passed(ctx, outputs)
        self.lines.clear()
        self.assertEqual((0, ''), self.main('all', '--release', '2026102300', '--dry-run'))
        self.assertIn('sync: up to date', self.lines)
        # A command without --release stops instead of moving the checkout to the branch.
        for argv in (('all', '--dry-run'), ('sync',), ('vendor', 'FP6', '--dry-run')):
            with self.subTest(argv=argv):
                code, errors = self.main(*argv)
                self.assertEqual(2, code)
                self.assertIn('the checkout follows the release tag 2026102300. Use --release 2026102300', errors)
        self.assertEqual(commit, git(self.src / '.repo/manifests', 'rev-parse', 'HEAD'))
        environment = json.loads(self.environment.read_text())
        with self.assertRaisesRegex(build.BuildError, 'follows the release tag 2026102300, not android17. '
                                                      'Use --release 2026102300'):
            build.verify_branch_checkout(environment, self.src)
        # The kernel step does not use the checkout.
        self.assertEqual(0, self.main('kernel', '--dry-run')[0])
        # build vendor and build package check the checkout as it is.
        checked = self.context(release='2026102300')
        checked.check_only = True
        self.assertEqual(outputs['project_map_sha256'], self.sync(checked)['project_map_sha256'])
        # Back to the branch only after the user's own "repo init -b android17", which sets this.
        git(self.src / '.repo/manifests', 'config', 'branch.default.merge', 'refs/heads/android17')
        self.assertEqual(0, self.main('sync', '--dry-run')[0])
        self.assertEqual(git(self.manifest_repository, 'rev-parse', 'android17'), self.sync()['manifest_commit'])

    def test_a_sync_at_another_source_runs_again_for_a_release(self):
        self.release('2026102300')
        branch = self.context()
        self.passed(branch, self.sync(branch))
        self.lines.clear()
        self.assertEqual((0, ''), self.main('all', '--release', '2026102300', '--dry-run'))
        self.assertIn('sync: to run', self.lines)
        first = self.context(release='2026102300')
        self.passed(first, self.sync(first))
        second_commit, _ = self.release('2026102400')
        # Another release needs the user's own repo init of its tag first.
        code, errors = self.main('all', '--release', '2026102400', '--dry-run')
        self.assertEqual(2, code)
        self.assertIn('follows the release tag 2026102300. Use --release 2026102300, or run "repo init -b '
                      'refs/tags/2026102400"', errors)
        git(self.src / '.repo/manifests', 'config', 'branch.default.merge', 'refs/tags/2026102400')
        self.lines.clear()
        self.assertEqual((0, ''), self.main('all', '--release', '2026102400', '--dry-run'))
        self.assertIn('sync: to run', self.lines)
        self.assertEqual(second_commit, self.sync(self.context(release='2026102400'))['manifest_commit'])

    def release_at_tags(self, name='2026102300'):
        """A release tag as the project's release script makes it: every project of the diamaneos remote
        carries the tag on the commit the release used, and a commit above the branch's, which only the
        manifest's tag points at, sets the remote's revision to the tag. Then the branches move on."""
        for repository in (self.example, self.root / 'remotes/kernels'):
            git(repository, 'tag', '-a', '-m', 'release ' + name, name)
        tagged = git(self.example, 'rev-parse', 'HEAD')
        included = self.manifest_repository / 'diamaneos.xml'
        included.write_text(included.read_text().replace('revision="android17"', f'revision="refs/tags/{name}"'))
        git(self.manifest_repository, 'commit', '-qam', 'release ' + name)
        git(self.manifest_repository, 'tag', '-a', '-m', 'release ' + name, name)
        commit = git(self.manifest_repository, 'rev-parse', 'HEAD')
        git(self.manifest_repository, 'reset', '-q', '--hard', 'HEAD~1')
        self.move_on()
        return commit, tagged

    def test_a_release_whose_projects_read_their_tags_gives_the_tagged_source(self):
        commit, example = self.release_at_tags()
        self.assertNotEqual(example, git(self.example, 'rev-parse', 'android17'))
        outputs = self.sync(self.context(release='2026102300', official=True))
        self.assertEqual(('refs/tags/2026102300', commit), (outputs['manifest_branch'], outputs['manifest_commit']))
        self.assertEqual(example, git(self.src / 'device/example', 'rev-parse', 'HEAD'))
        self.assertEqual(self.kernel_commit, outputs['kernel_prebuilts_commit'])
        self.assertNotIn('deviations', outputs)
        # The tag's commit is on no branch, so only --release takes it, not a reproduction of the branch.
        environment = json.loads(self.environment.read_text())
        with self.assertRaisesRegex(build.BuildError, f'{commit} is not in the history of android17'):
            build.verify_manifest_repository(environment, self.src, commit)

    def test_an_official_build_of_a_release_has_the_release_number(self):
        self.release()
        self.assertEqual((0, ''), self.main('all', '--release', '2026102300', '--official', '--dry-run'))
        (self.root / 'ws/state').mkdir(parents=True, exist_ok=True)
        (self.root / 'ws/state' / steps.OFFICIAL_MARKER).write_text('official\n')
        self.assertEqual((0, ''), self.main('all', '--release', '2026102300', '--dry-run'))
        config = json.loads((ROOT / 'config/fp6-build.json').read_text())
        for given in ({}, {'DIAMANEOS_BUILD_NUMBER': '2026102300'}):
            with mock.patch.dict(os.environ, given, clear=True):
                self.assertEqual('2026102300', steps.build_number('0' * 64, config, True, '2026102300'))
        with mock.patch.dict(os.environ, {'DIAMANEOS_BUILD_NUMBER': '2026102301'}):
            with self.assertRaisesRegex(bw.UsageError, 'release 2026102300 has the build number 2026102300'):
                steps.build_number('0' * 64, config, True, '2026102300')
        # A build of the release that is not official keeps a number of its own.
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual('test.' + '0' * 12, steps.build_number('0' * 64, config, False, '2026102300'))

    def test_a_release_tag_must_be_annotated(self):
        self.release(annotated=False)
        with self.assertRaisesRegex(build.BuildError, 'refs/tags/2026102300 in the manifest checkout is not an '
                                                      'annotated tag'):
            self.sync(self.context(release='2026102300'))

    def move_on(self):
        """The branches move after a build: a project and the manifest get new commits."""
        (self.example / 'example.mk').write_text('PRODUCT := changed\n')
        git(self.example, 'commit', '-qam', 'change')
        (self.manifest_repository / 'README').write_text('newer manifest\n')
        git(self.manifest_repository, 'add', 'README')
        git(self.manifest_repository, 'commit', '-qm', 'newer manifest')
        return git(self.manifest_repository, 'rev-parse', 'HEAD')

    def recorded_build(self):
        """An image set's resolved manifest and build.json, as build package writes them."""
        outputs = self.sync()
        resolved = self.root / 'image/resolved-manifest.xml'
        resolved.parent.mkdir()
        resolved.write_bytes(self.ctx.resolved_manifest.read_bytes())
        record = {'build_id': '20261005-userdebug-0123456789',
                  'environment': {'sha256': self.ctx.environment_sha256}, 'tools': {'commit': None},
                  'manifest': {'url': outputs['manifest_url'], 'branch': outputs['manifest_branch'],
                               'commit': outputs['manifest_commit'], 'file': 'resolved-manifest.xml',
                               'resolved_sha256': outputs['resolved_manifest_sha256']},
                  'source': outputs}
        (self.root / 'image/build.json').write_text(json.dumps(record))
        return outputs, resolved

    def test_a_pinned_sync_reproduces_a_recorded_build_after_the_branches_moved(self):
        recorded, resolved = self.recorded_build()
        old_example = git(self.src / 'device/example', 'rev-parse', 'HEAD')
        newer = self.move_on()
        self.lines.clear()
        record = self.root / 'image/build.json'
        outputs = self.sync(self.context(resolved_manifest=str(resolved), build_json=str(record)))
        for key in steps.SOURCE_KEYS + ('project_count', 'manifest_url', 'manifest_branch'):
            self.assertEqual(recorded[key], outputs[key], key)
        self.assertEqual({'resolved_manifest_sha256': recorded['resolved_manifest_sha256'],
                          'manifest_commit': self.manifest_commit, 'build_id': '20261005-userdebug-0123456789',
                          'build_json_sha256': bw.sha_file(record)},
                         outputs['pinned_manifest'])
        self.assertEqual(old_example, git(self.src / 'device/example', 'rev-parse', 'HEAD'))
        manifests = self.src / '.repo/manifests'
        self.assertEqual(self.manifest_commit, git(manifests, 'rev-parse', 'HEAD'))
        self.assertEqual(newer, git(manifests, 'rev-parse', 'refs/remotes/origin/android17'))
        self.assertTrue(any('The check that it is at the head of android17 does not apply' in line
                            for line in self.lines))
        self.assertEqual(resolved.read_bytes(), self.ctx.pinned_manifest.read_bytes())
        # The android preflight checks the recorded commit too. The branch-head check would fail here.
        environment = json.loads(self.environment.read_text())
        with self.assertRaisesRegex(build.BuildError, 'not at android17'):
            build.verify_branch_checkout(environment, self.src)
        build.verify_branch_checkout(environment, self.src, manifest_commit=self.manifest_commit)
        # A plain sync moves on to the branch heads again.
        latest = self.sync()
        self.assertEqual(newer, latest['manifest_commit'])
        self.assertIsNone(latest['pinned_manifest'])
        self.assertNotEqual(recorded['project_map_sha256'], latest['project_map_sha256'])
        self.assertFalse(self.ctx.pinned_manifest.exists())

    def test_a_pinned_manifest_of_another_manifest_commit_stops_before_repo_sync(self):
        _recorded, resolved = self.recorded_build()
        self.move_on()
        extra = resolved.read_text().replace('</manifest>', f'<project name="device_example" path="device/extra" '
                                                            f'revision="{"a" * 40}" /></manifest>')
        resolved.write_text(extra)
        with self.assertRaisesRegex(bw.BuildStepError, 'does not belong to manifest commit .*device/extra'):
            self.sync(self.context(resolved_manifest=str(resolved), manifest_commit=self.manifest_commit))
        self.assertFalse((self.src / 'device/extra').exists())

    def test_a_tree_that_is_not_the_pinned_manifest_byte_for_byte_fails(self):
        _recorded, resolved = self.recorded_build()
        resolved.write_text(resolved.read_text().replace('><', '>\n<'))
        with self.assertRaisesRegex(bw.BuildStepError, 'is not the pinned resolved manifest'):
            self.sync(self.context(resolved_manifest=str(resolved), manifest_commit=self.manifest_commit))

    def test_another_local_manifest_stops_an_official_sync_before_repo_runs(self):
        local = self.src / '.repo/local_manifests'
        local.mkdir(parents=True)
        (local / 'mine.xml').write_text('<manifest/>')
        with self.assertRaisesRegex(bw.UsageError, 'mine.xml'):
            self.sync(self.context(official=True))
        self.assertFalse((self.src / '.repo/manifests').exists())
        # Otherwise local manifests are repo's: the sync leaves them alone.
        self.assertEqual([], steps.retire_overlay(self.src, strict=False))
        self.assertTrue((local / 'mine.xml').is_file())
        # The overlay the tools used to install goes all the same.
        (local / 'diamaneos.xml').write_text('<manifest/>')
        self.assertEqual(['the old manifest overlay'], steps.retire_overlay(self.src, strict=False))
        self.assertEqual(['mine.xml'], sorted(p.name for p in local.iterdir()))


if __name__ == '__main__':
    unittest.main()
