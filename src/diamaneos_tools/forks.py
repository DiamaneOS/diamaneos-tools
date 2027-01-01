"""Track the upstreams DiamaneOS builds from and prepare fork updates.

check: read only the remote refs of every fork and pinned source and report
which followed references moved and which newer branches or tags appeared.
The upstream projects kernel_qcom-6.18 ported with the 6.1 tree are pinned
sources: their record holds the upstream commit and the newest release tag it
contains. An entry's `reviewed` tag (or, on a followed branch, head commit)
records upstream changes that were backported or have nothing to take: tags up
to it no longer count and a head at it is not reported as moved.
status: fetch (optionally) each fork's upstream reference and report how many
upstream commits the fork lacks and how many DiamaneOS patches it carries.
update: rebase the fork's patches onto a newer upstream reference into a new
local candidate branch. With --rerere, recorded conflict resolutions are loaded
first, used for repeated conflicts, and saved back with any new ones. The fork branch is never moved and nothing is pushed.
Adopt a candidate only after it builds and passes review.
coverage: read a repo manifest and report every project on the DiamaneOS remote
that is neither a watched fork, a source pinned to it by manifest path, nor an
own project, and every GrapheneOS project such a repository replaces whose own
changes no entry follows. With --org, also report watched forks and own projects
missing from the GitHub organisation, and organisation forks the registry does
not watch.
"""
import argparse
import datetime
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
CONFIG = ROOT / 'config/forks.json'
UPSTREAM_REF = 'refs/diamaneos/upstream'
KINDS = {'branch', 'tag', 'commit'}
RELEASE_REF = '@release'
UPSTREAM_REMOTES = 'grapheneos'  # and every remote whose name starts with it, such as grapheneos-gitlab
NAME = re.compile(r'^[A-Za-z0-9._-]+$')
REF = re.compile(r'^[A-Za-z0-9._/-]+$')


class ForkError(Exception):
    pass


def git(repo, *arguments, check=True, offline=False):
    # offline: never fetch a missing object from a partial clone's promisor remote.
    env = dict(os.environ, GIT_NO_LAZY_FETCH='1') if offline else None
    result = subprocess.run(['git', '-C', str(repo), *arguments], capture_output=True, text=True, env=env)
    if check and result.returncode != 0:
        raise ForkError(f'git {arguments[0]} failed in {repo}: {result.stderr.strip()}')
    return result


def newer_pattern(value, where):
    """A newer-branch or newer-tag pattern: a full-match regex with one group that orders matches."""
    try:
        pattern = re.compile(value)
    except (re.error, TypeError):
        raise ForkError(f'invalid newer pattern: {where}') from None
    if pattern.groups != 1 or not value.startswith('^') or not value.endswith('$'):
        raise ForkError(f'newer pattern needs one ordering group and anchors: {where}')
    return pattern


def load_registry(path=CONFIG):
    return load_all(path)[:2]


def load_all(path=CONFIG):
    """Forks, sources and own projects of the registry."""
    data = json.loads(Path(path).read_text())
    if data.get('schema_version') not in (1, 2) or not isinstance(data.get('forks'), list):
        raise ForkError('invalid fork configuration')
    resolve_release(data, Path(path))
    forks = load_forks(data['forks'])
    sources = load_sources(data.get('sources', []))
    if {f['id'] for f in forks} & {s['id'] for s in sources}:
        raise ForkError('fork and source ids overlap')
    return forks, sources, load_own_projects(data.get('own_projects', []), forks)


def load_own_projects(own, forks):
    """DiamaneOS repositories with no upstream: a name and a one-line reason each."""
    if not isinstance(own, list):
        raise ForkError('invalid own projects')
    seen = set()
    slugs = {fork['slug'] for fork in forks}
    for project in own:
        if (not isinstance(project, dict) or not NAME.match(project.get('name', '')) or project['name'] in seen
                or not isinstance(project.get('reason'), str) or not project['reason'].strip()):
            raise ForkError(f"invalid own project: {project.get('name') if isinstance(project, dict) else project}")
        if project['name'] in slugs:
            raise ForkError(f"own project is also a fork: {project['name']}")
        seen.add(project['name'])
    return own


def resolve_release(data, path):
    """Replace the upstream reference "@release" with the GrapheneOS release tag.

    The registry's "release" entry names the file and JSON pointer that hold the tag, relative to
    the repository of the registry file, so a new release is one edit there.
    """
    using = [fork for fork in data['forks'] if isinstance(fork, dict)
             and isinstance(fork.get('upstream'), dict) and fork['upstream'].get('ref') == RELEASE_REF]
    if not using:
        return
    release = data.get('release')
    if (not isinstance(release, dict) or not REF.match(str(release.get('file', '')))
            or not isinstance(release.get('pointer'), str) or not release['pointer'].startswith('/')):
        raise ForkError('forks follow "@release" but the registry has no valid release entry')
    try:
        value = json.loads((path.resolve().parent.parent / release['file']).read_text())
        for key in release['pointer'].strip('/').split('/'):
            value = value[key]
    except (OSError, ValueError, KeyError, TypeError):
        raise ForkError(f"cannot read the release tag from {release['file']}") from None
    release_kind = release.get('kind', 'tag')
    if release_kind not in ('tag', 'branch'):
        raise ForkError(f"invalid release kind in {path}")
    if not isinstance(value, str) or not REF.match(value):
        raise ForkError(f"invalid release tag in {release['file']}")
    for fork in using:
        if fork['upstream'].get('kind') != 'tag':
            raise ForkError(f"only a tag reference can follow the release: {fork.get('id')}")
        fork['upstream']['ref'] = value
        fork['upstream']['kind'] = release_kind


def load(path=CONFIG):
    return load_registry(path)[0]


def load_sources(sources):
    seen = set()
    for source in sources:
        follow, pin = source.get('follow', {}), source.get('pin', {})
        if (not NAME.match(source.get('id', '')) or source['id'] in seen
                or not isinstance(source.get('url'), str) or not source['url'].startswith('https://')
                or follow.get('kind') not in ('branch', 'tags', 'manual')
                or not NAME.match(pin.get('repository', '')) or not REF.match(pin.get('file', ''))
                or sum(k in pin for k in ('pointer', 'list', 'xml_project_path')) != 1):
            raise ForkError(f"invalid source entry: {source.get('id')}")
        if follow['kind'] == 'branch':
            if not REF.match(follow.get('ref', '')):
                raise ForkError(f"invalid source branch: {source['id']}")
            for key in ('newer_branches', 'newer_tags'):
                if key in follow:
                    newer_pattern(follow[key], source['id'])
        elif follow['kind'] == 'tags':
            newer_pattern(follow.get('pattern'), source['id'])
        if 'list' in pin and not (isinstance(pin.get('match'), dict) and NAME.match(pin.get('field', ''))):
            raise ForkError(f"invalid source pin: {source['id']}")
        if 'newer_tags' in follow or 'release_field' in pin:
            # Release tags are measured from the release recorded in the pinned row.
            if not (follow['kind'] == 'branch' and 'newer_tags' in follow and 'list' in pin
                    and NAME.match(pin.get('release_field', ''))):
                raise ForkError(f"newer_tags need a followed branch and a release_field in a list pin: {source['id']}")
        check_reviewed(source, follow.get('pattern') if follow['kind'] == 'tags' else follow.get('newer_tags'),
                       follow['kind'] == 'branch')
        seen.add(source['id'])
    return sources


def check_reviewed(entry, pattern, branch):
    """`reviewed` is a tag matching the entry's tag pattern or, on a followed branch, a head commit."""
    if 'reviewed' not in entry:
        return
    value = entry['reviewed'] if isinstance(entry['reviewed'], str) else ''
    if not (pattern and re.fullmatch(pattern, value) or branch and re.fullmatch(r'[0-9a-f]{40}', value)):
        raise ForkError(f"reviewed must be a tag matching the entry's tag pattern or a followed head: {entry['id']}")


def load_forks(forks):
    seen = set()
    for fork in forks:
        upstream = fork.get('upstream', {})
        if (not NAME.match(fork.get('id', '')) or not NAME.match(fork.get('slug', ''))
                or not NAME.match(fork.get('branch', '')) or fork['id'] in seen
                or upstream.get('kind') not in KINDS or not REF.match(upstream.get('ref', ''))
                or not isinstance(upstream.get('url'), str) or not upstream['url']):
            raise ForkError(f"invalid fork entry: {fork.get('id')}")
        if upstream['kind'] == 'commit' and not re.fullmatch(r'[0-9a-f]{40}', upstream['ref']):
            raise ForkError(f"commit reference must be a full hash: {fork['id']}")
        if fork.get('scope', 'android') not in ('android', 'server'):
            raise ForkError(f"invalid fork scope: {fork['id']}")
        if 'upstream_revision' in fork and (upstream['kind'] != 'branch' or
                not isinstance(fork['upstream_revision'], str) or
                not re.fullmatch(r'[0-9a-f]{40}', fork['upstream_revision'])):
            raise ForkError(f"invalid adopted upstream revision: {fork['id']}")
        for kind, pattern in fork.get('newer', {}).items():
            if kind not in ('branches', 'tags'):
                raise ForkError(f"invalid newer reference kind: {fork['id']}")
            newer_pattern(pattern, fork['id'])
        check_reviewed(fork, fork.get('newer', {}).get('tags'), upstream['kind'] == 'branch')
        seen.add(fork['id'])
    return forks


def fetch(repo, fork, ref=None, kind=None):
    """Fetch the upstream reference into a private ref and return its commit."""
    ref = ref or fork['upstream']['ref']
    kind = kind or (fork['upstream']['kind'] if ref == fork['upstream']['ref'] else 'commit' if re.fullmatch(r'[0-9a-f]{40}', ref) else 'tag')
    if not REF.match(ref):
        raise ForkError('invalid upstream reference')
    source = {'branch': 'refs/heads/', 'tag': 'refs/tags/', 'commit': ''}[kind] + ref
    if git(repo, 'config', '--get', 'remote.origin.promisor', check=False).stdout.strip() == 'true':
        # A blobless clone: fetch through a second promisor remote, with the blobs of the upstream's new commits.
        # A lazy fetch asks one remote for the whole batch, so a batch with blobs only the upstream has would
        # fail on the fork's remote. Shared history stays blobless.
        remote = 'diamaneos-upstream'
        if git(repo, 'remote', 'get-url', remote, check=False).returncode != 0:
            git(repo, 'remote', 'add', remote, fork['upstream']['url'])
        else:
            git(repo, 'remote', 'set-url', remote, fork['upstream']['url'])
        git(repo, 'config', f'remote.{remote}.promisor', 'true')
        git(repo, 'config', '--unset-all', f'remote.{remote}.partialclonefilter', check=False)
        git(repo, 'fetch', '--quiet', '--no-tags', remote, source)
    else:
        git(repo, 'fetch', '--quiet', '--no-tags', fork['upstream']['url'], source)
    commit = git(repo, 'rev-parse', 'FETCH_HEAD^{commit}').stdout.strip()
    if kind == 'commit' and commit != ref:
        raise ForkError('fetched commit does not match the requested hash')
    git(repo, 'update-ref', UPSTREAM_REF, commit)
    return commit


def status(root, fork, do_fetch=False):
    repo = Path(root) / fork['slug']
    if not (repo / '.git').exists():
        return {'id': fork['id'], 'state': 'missing', 'path': str(repo)}
    upstream = fetch(repo, fork) if do_fetch else git(repo, 'rev-parse', '--verify', '-q', UPSTREAM_REF, check=False).stdout.strip()
    head = git(repo, 'rev-parse', fork['branch']).stdout.strip()
    result = {'id': fork['id'], 'branch': fork['branch'], 'head': head,
              'upstream_ref': fork['upstream']['ref'], 'dirty': bool(git(repo, 'status', '--porcelain').stdout.strip())}
    if not upstream:
        result['state'] = 'upstream-not-fetched'
        return result
    base = git(repo, 'merge-base', fork['branch'], upstream, check=False).stdout.strip()
    if not base:
        result.update(state='unrelated-history', upstream=upstream)
        return result
    patches = int(git(repo, 'rev-list', '--count', '--no-merges', f'{upstream}..{fork["branch"]}').stdout)
    behind = int(git(repo, 'rev-list', '--count', f'{fork["branch"]}..{upstream}').stdout)
    result.update(upstream=upstream, base=base, patches=patches, behind=behind,
                  state='current' if behind == 0 else 'update-available')
    return result


def pinned_base(repo, fork, branch):
    """The commit of the tag or commit the fork is based on now (its pin), if the fork branch has it.

    The fork's patches are the commits after the pin. Upstreams that rewrite their history between releases
    (GrapheneOS rebases its kernel patches onto each LTS update) would otherwise make their old commits
    look like the fork's: the merge-base with the new release lies before them.
    """
    kind = fork['upstream']['kind']
    if kind in ('tag', 'commit'):
        pinned = fetch(repo, fork)
        return pinned if is_ancestor(repo, pinned, branch) else None
    pattern = (fork.get('newer') or {}).get('tags')
    if kind != 'branch' or not pattern:
        return None
    # A fork that follows a branch: the newest upstream release tag the fork branch contains.
    partial = git(repo, 'config', '--get', 'remote.origin.promisor', check=False).stdout.strip() == 'true'
    git(repo, 'fetch', '--quiet', '--no-tags', '--force', *(['--filter=blob:none'] if partial else []),
        fork['upstream']['url'], '+refs/tags/*:refs/diamaneos/upstream-tags/*')
    names = git(repo, 'for-each-ref', '--format=%(refname:strip=3)', 'refs/diamaneos/upstream-tags/').stdout.split()
    for name in sorted((n for n in names if re.fullmatch(pattern, n)), key=order_key, reverse=True):
        commit = git(repo, 'rev-parse', f'refs/diamaneos/upstream-tags/{name}^{{commit}}').stdout.strip()
        if is_ancestor(repo, commit, branch):
            return commit
    return None


def rerere_cache(repo):
    return Path(git(repo, 'rev-parse', '--path-format=absolute', '--git-common-dir').stdout.strip()) / 'rr-cache'


def load_resolutions(repo, records):
    """Turn on rerere and copy recorded resolutions (one directory per conflict) into the clone."""
    git(repo, 'config', 'rerere.enabled', 'true')
    git(repo, 'config', 'rerere.autoupdate', 'true')
    if records.is_dir():
        shutil.copytree(records, rerere_cache(repo), dirs_exist_ok=True)


def save_resolutions(repo, records):
    cache = rerere_cache(repo)
    if cache.is_dir() and any(cache.iterdir()):
        shutil.copytree(cache, records, dirs_exist_ok=True)


def update(root, fork, ref=None, today=None, rerere=None):
    """Apply the fork's patches (the commits after the pin) on top of the new upstream reference.

    Like GrapheneOS: the new release is the base and the fork's commits are replayed on it, merges dropped and
    `fixup!` commits folded into the commit they name (autosquash). The fork branch is never moved.
    rerere: a directory of recorded resolutions (one subdirectory per fork slug). A stop whose every
    conflict a recorded resolution settles continues. The files are reported as rerere_resolved.
    """
    repo = Path(root) / fork['slug']
    if not (repo / '.git').exists():
        raise ForkError(f'fork clone missing: {repo}')
    branch = fork['branch']
    pinned = pinned_base(repo, fork, branch) if fork['upstream']['kind'] == 'branch' or (
        ref and ref != fork['upstream']['ref']) else None
    upstream = fetch(repo, fork, ref)
    base = pinned or git(repo, 'merge-base', branch, upstream, check=False).stdout.strip()
    if not base:
        raise ForkError('fork and upstream share no history')
    patches = git(repo, 'rev-list', '--reverse', '--no-merges', f'{base}..{branch}').stdout.split()
    stamp = (today or datetime.date.today()).strftime('%Y%m%d')
    candidate = f'update/{stamp}-{upstream[:12]}'
    if git(repo, 'rev-parse', '--verify', '-q', f'refs/heads/{candidate}', check=False).stdout.strip():
        raise ForkError(f'candidate branch already exists: {candidate}')
    records = Path(rerere) / fork['slug'] if rerere else None
    if records:
        load_resolutions(repo, records)
    if not patches:
        git(repo, 'branch', candidate, upstream)
        return {'id': fork['id'], 'candidate': candidate, 'upstream': upstream, 'rebased_patches': 0, 'state': 'prepared'}
    with tempfile.TemporaryDirectory(prefix='fork-update-') as scratch:
        work = Path(scratch) / 'work'
        git(repo, 'worktree', 'add', '--quiet', '-b', candidate, str(work), branch)
        try:
            # A non-interactive interactive rebase: only for --autosquash.
            rebase = git(work, '-c', 'sequence.editor=true', 'rebase', '--quiet', '--interactive', '--autosquash',
                         '--onto', upstream, base, check=False)
            resolved = []
            for _ in range(len(patches)):
                # rerere.autoupdate stages a recorded resolution. Continue only when nothing is left unmerged.
                if rebase.returncode == 0 or not records or git(work, 'diff', '--name-only', '--diff-filter=U').stdout.split():
                    break
                found = re.findall(r"(?:Resolved|Staged) '(.+?)' using previous resolution", rebase.stdout + rebase.stderr)
                if not found:
                    break
                resolved += found
                rebase = git(work, '-c', 'core.editor=true', 'rebase', '--continue', check=False)
            if records:
                save_resolutions(repo, records)
            if rebase.returncode != 0:
                conflicts = git(work, 'diff', '--name-only', '--diff-filter=U').stdout.split()
                git(work, 'rebase', '--abort', check=False)
                git(repo, 'worktree', 'remove', '--force', str(work))
                git(repo, 'branch', '-D', candidate)
                return {'id': fork['id'], 'state': 'conflict', 'upstream': upstream, 'conflicts': conflicts,
                        'patches': len(patches)}
        finally:
            if work.exists():
                git(repo, 'worktree', 'remove', '--force', str(work), check=False)
    commits = int(git(repo, 'rev-list', '--count', '--no-merges', f'{upstream}..{candidate}').stdout)
    result = {'id': fork['id'], 'candidate': candidate, 'upstream': upstream, 'base': base,
              'rebased_patches': len(patches), 'commits': commits, 'state': 'prepared'}
    if resolved:
        result['rerere_resolved'] = sorted(set(resolved))
    return result


def remote_refs(url):
    """Remote refs by name, with annotated tags peeled to their commits."""
    result = subprocess.run(['git', 'ls-remote', '--heads', '--tags', url], capture_output=True, text=True,
                            timeout=300, env=dict(os.environ, GIT_TERMINAL_PROMPT='0'))
    if result.returncode != 0:
        raise ForkError(f'cannot list {url}: {result.stderr.strip()[-300:]}')
    refs = {}
    for line in result.stdout.splitlines():
        sha, name = line.split('\t')
        if name.endswith('^{}'):
            refs[name[:-3]] = sha
        else:
            refs.setdefault(name, sha)
    return refs


def order_key(value):
    return tuple(int(p) if p.isdigit() else p for p in re.split(r'([0-9]+)', value))


def newer_refs(refs, prefix, pattern, current):
    """Names under prefix matching pattern whose ordering group sorts after current's."""
    matched = {}
    for name in refs:
        if name.startswith(prefix):
            found = pattern.fullmatch(name[len(prefix):])
            if found:
                matched[name[len(prefix):]] = order_key(found.group(1))
    here = pattern.fullmatch(current)
    if not here:
        return sorted(matched, key=matched.get)
    return sorted((n for n, k in matched.items() if k > order_key(here.group(1))), key=matched.get)


def without_retags(refs, names, commit):
    """Drop tags of commit itself: CodeLinaro retags unchanged projects at every release."""
    return [n for n in names if commit is None or refs.get('refs/tags/' + n) != commit]


def json_pointer(data, pointer):
    for part in pointer.lstrip('/').split('/'):
        data = data[int(part)] if isinstance(data, list) else data[part]
    return data


def pinned_value(root, source, field=None):
    """The pinned value. field reads another column of a list pin's row, such as its release."""
    pin = source['pin']
    base = ROOT if pin['repository'] == 'tools' else Path(root) / pin['repository']
    path = base / pin['file']
    if not path.is_file():
        return None
    if 'xml_project_path' in pin:
        import xml.etree.ElementTree as ET
        found = [p.get('revision') for p in ET.parse(path).getroot().iter('project')
                 if p.get('path') == pin['xml_project_path']]
        if len(found) != 1 or not found[0]:
            raise ForkError(f"pin of {source['id']} does not resolve to one manifest revision")
        return found[0]
    data = json.loads(path.read_text())
    if 'pointer' in pin:
        return json_pointer(data, pin['pointer'])
    values = {row[field or pin['field']] for row in json_pointer(data, pin['list'])
              if all(row.get(k) == v for k, v in pin['match'].items())}
    if len(values) != 1:
        raise ForkError(f"pin of {source['id']} does not resolve to one value: {sorted(values, key=str)}")
    return values.pop()


def is_ancestor(repo, commit, branch):
    if not (repo / '.git').exists():
        return None
    if git(repo, 'cat-file', '-e', commit + '^{commit}', check=False, offline=True).returncode != 0:
        return False
    return git(repo, 'merge-base', '--is-ancestor', commit, branch, check=False, offline=True).returncode == 0


def later(pattern, *refs):
    """The latest of refs that match pattern, by its ordering group, or ''."""
    matching = [r for r in refs if r and pattern.fullmatch(r)]
    return max(matching, key=lambda r: order_key(pattern.fullmatch(r).group(1)), default='')


def reviewed_head(entry, refs, head):
    """True when the followed branch head is the commit, or the commit of the tag, recorded as reviewed."""
    reviewed = entry.get('reviewed')
    return head is not None and bool(reviewed) and head in (reviewed, refs.get('refs/tags/' + reviewed))


def check_fork(root, fork, refs):
    upstream = fork['upstream']
    result = {'id': fork['id'], 'type': 'fork', 'follows': upstream['ref']}
    if 'reviewed' in fork:
        result['reviewed'] = fork['reviewed']
    if fork.get('scope') == 'server':
        result['scope'] = 'server'
    if upstream['kind'] == 'branch':
        head = refs.get('refs/heads/' + upstream['ref'])
        if head is None:
            result['state'] = 'followed-branch-missing'
        else:
            if 'upstream_revision' in fork:
                # Server branch adoption is recorded explicitly, so CI needs no
                # checkout and a later upstream force-push is still reported.
                result['pin'] = fork['upstream_revision']
                contained = head == fork['upstream_revision']
            else:
                contained = is_ancestor(Path(root) / fork['slug'], head, fork['branch'])
            result['upstream_head'] = head
            result['state'] = {None: 'clone-missing', True: 'current', False: 'update-available'}[contained]
            if not contained and reviewed_head(fork, refs, head):
                result['state'] = 'reviewed'
    elif upstream['kind'] == 'tag':
        result['state'] = 'current' if 'refs/tags/' + upstream['ref'] in refs else 'followed-tag-missing'
    else:
        result['state'] = 'pinned-commit'
        if fork.get('follow_note'):
            result['note'] = fork['follow_note']
    newer = fork.get('newer', {})
    found = []
    if 'branches' in newer:
        found += newer_refs(refs, 'refs/heads/', re.compile(newer['branches']), upstream['ref'])
    if 'tags' in newer:
        pattern = re.compile(newer['tags'])
        current = upstream['ref'] if upstream['kind'] == 'tag' else ''
        if upstream['kind'] == 'branch':
            # A branch-following fork is measured from the latest release tag it already contains.
            repo = Path(root) / fork['slug']
            contained = [t for t in newer_refs(refs, 'refs/tags/', pattern, '')
                         if is_ancestor(repo, refs['refs/tags/' + t], fork['branch'])]
            current = contained[-1] if contained else ''
            result['latest_release_contained'] = current or None
        # With no release contained or reviewed, the fork predates the whole series: every release is newer.
        found += without_retags(refs, newer_refs(refs, 'refs/tags/', pattern, later(pattern, current, fork.get('reviewed'))),
                                refs.get('refs/tags/' + current) if current else None)
    if found:
        result['newer'] = found
        if result['state'] in ('current', 'pinned-commit', 'reviewed'):
            result['state'] = 'newer-release'
    return result


def check_source(root, source, refs):
    follow = source['follow']
    result = {'id': source['id'], 'type': 'source', 'pin': pinned_value(root, source)}
    if 'reviewed' in source:
        result['reviewed'] = source['reviewed']
    if result['pin'] is None:
        result['state'] = 'pin-unavailable'
    if follow['kind'] == 'manual':
        result.update(state='manual-check', note=follow['note'], url=source['url'])
        return result
    if follow['kind'] == 'tags':
        pattern = re.compile(follow['pattern'])
        newer = newer_refs(refs, 'refs/tags/', pattern, later(pattern, result['pin'], source.get('reviewed')))
        result.setdefault('state', 'current' if not newer else 'newer-release')
        if newer:
            result['newer'] = newer
        return result
    head = refs.get('refs/heads/' + follow['ref'])
    result['follows'] = follow['ref']
    result['upstream_head'] = head
    if 'state' not in result:
        result['state'] = ('followed-branch-missing' if head is None else 'current' if head == result['pin']
                           else 'reviewed' if reviewed_head(source, refs, head) else 'update-available')
    newer = []
    if 'newer_branches' in follow:
        newer += newer_refs(refs, 'refs/heads/', re.compile(follow['newer_branches']), follow['ref'])
    if 'newer_tags' in follow and result['pin'] is not None:
        # No history is fetched, so the release the pinned commit contains is read from the pin's row.
        # With none recorded, the pin predates the whole series and every release is newer.
        result['release'] = pinned_value(root, source, source['pin']['release_field'])
        pattern = re.compile(follow['newer_tags'])
        newer += without_retags(refs, newer_refs(refs, 'refs/tags/', pattern,
                                                 later(pattern, result['release'], source.get('reviewed'))), result['pin'])
    if newer:
        result['newer'] = newer
        if result['state'] in ('current', 'reviewed'):
            result['state'] = 'newer-release'
    return result


def check(root, forks, sources, lister=remote_refs):
    """Compare every followed reference with its pin from remote refs alone."""
    cache = {}
    def refs(url):
        if url not in cache:
            cache[url] = lister(url)
        return cache[url]
    results = []
    for kind, entries, checker in (('fork', forks, check_fork), ('source', sources, check_source)):
        for entry in entries:
            url = entry['upstream']['url'] if kind == 'fork' else entry['url']
            try:
                needs_refs = kind == 'fork' or entry['follow']['kind'] != 'manual'
                results.append(checker(root, entry, refs(url) if needs_refs else {}))
            except (ForkError, subprocess.TimeoutExpired, KeyError, ValueError) as error:
                result = {'id': entry['id'], 'type': kind, 'state': 'error', 'error': str(error)}
                if entry.get('scope') == 'server':
                    result['scope'] = 'server'
                results.append(result)
    return results


def read_manifest(path):
    """Projects of a repo manifest after its includes, removals and extensions, with their remotes."""
    return load_manifest(path)[0]


def load_manifest(path):
    """A repo manifest's resulting projects, every project it declares (removed ones too), and its remotes' URLs."""
    import xml.etree.ElementTree as ET
    top = Path(path)
    projects, declared, remotes, state = [], [], {}, {'default': None}

    def read(file, depth):
        if depth > 10:
            raise ForkError(f'manifest includes nest too deep: {file}')
        try:
            root = ET.parse(file).getroot()
        except (OSError, ET.ParseError) as error:
            raise ForkError(f'cannot read manifest {file}: {error}') from None
        for node in root:
            if node.tag == 'include':
                # repo resolves includes against the manifest directory.
                read(top.parent / node.get('name', ''), depth + 1)
            elif node.tag == 'default' and node.get('remote'):
                state['default'] = node.get('remote')
            elif node.tag == 'remote':
                remotes[node.get('name')] = node.get('fetch') or ''
            elif node.tag == 'project':
                project = {'name': node.get('name'), 'path': node.get('path') or node.get('name'),
                           'remote': node.get('remote')}
                projects.append(project)
                declared.append(dict(project))
            elif node.tag == 'remove-project':
                projects[:] = [p for p in projects if not (
                    node.get('name') and p['name'] == node.get('name') and node.get('path') in (None, p['path'])
                    or not node.get('name') and node.get('path') == p['path'])]
            elif node.tag == 'extend-project':
                for project in projects:
                    if project['name'] == node.get('name') and node.get('path') in (None, project['path']):
                        project['remote'] = node.get('remote') or project['remote']
                        project['path'] = node.get('dest-path') or project['path']

    read(top, 0)
    for project in projects + declared:
        project['remote'] = project['remote'] or state['default']
    return projects, declared, remotes


def repository_url(url):
    return url.rstrip('/').removesuffix('.git')


def replaced_upstreams(projects, upstream):
    """GrapheneOS's projects at the paths where `projects` has one from any other remote.

    Matched by path: GrapheneOS's fork of an AOSP project has a new name, which the manifest's
    remove-project line does not know yet.
    """
    _, declared, remotes = load_manifest(upstream)

    def is_upstream(project):
        return (project['remote'] or '').startswith(UPSTREAM_REMOTES)
    theirs = [p for p in declared if is_upstream(p)]
    if not theirs:
        raise ForkError(f'no project of {upstream} is on a remote named {UPSTREAM_REMOTES}')
    ours = {p['path']: p['name'] for p in projects if not is_upstream(p)}
    return [{'name': p['name'], 'path': p['path'], 'replaced_by': ours[p['path']],
             'url': repository_url(f"{remotes.get(p['remote'], '').rstrip('/')}/{p['name']}")}
            for p in theirs if p['path'] in ours]


def followed_urls(forks, sources):
    """Entry id by upstream URL, for the entries whose check reports new commits or releases.

    A fork pinned to a commit without `newer` patterns and a source checked by hand report none.
    """
    entries = [(f['upstream']['url'], f['id']) for f in forks if f['upstream']['kind'] == 'branch' or f.get('newer')]
    entries += [(s['url'], s['id']) for s in sources if s['follow']['kind'] != 'manual']
    return {repository_url(url): entry for url, entry in reversed(entries)}


def org_repositories(org):
    """Name, fork flag and archived flag of every repository of a GitHub organisation, through gh."""
    if not NAME.match(org):
        raise ForkError('invalid organisation name')
    try:
        result = subprocess.run(['gh', 'api', '--paginate', f'orgs/{org}/repos?per_page=100&type=all',
                                 '--jq', '.[] | [.name, .fork, .archived] | @tsv'],
                                capture_output=True, text=True, timeout=300)
    except FileNotFoundError:
        raise ForkError('the organisation check needs gh') from None
    if result.returncode != 0:
        raise ForkError(f'cannot list the repositories of {org}: {result.stderr.strip()[-300:]}')
    repositories = []
    for line in result.stdout.splitlines():
        name, fork, archived = line.split('\t')
        repositories.append({'name': name, 'fork': fork == 'true', 'archived': archived == 'true'})
    if not repositories:
        raise ForkError(f'no repositories listed for {org}')
    return repositories


def coverage(manifest, forks, sources, own, remote='diamaneos', org_repos=None, upstream=None):
    """Which registry entry covers each manifest project on the remote, and what nothing covers.

    A project is covered by the fork whose slug is its name, by a source pinned to its manifest path,
    or by an own project of that name. Where a project from any remote replaces one of GrapheneOS's
    manifest (upstream, by default the default.xml next to the manifest), an entry must follow
    GrapheneOS's repository too, as a fork's upstream or as a source of its own. org_repos, when given, are the organisation's
    repositories: every fork and own project must be one of them, and every live GitHub fork there
    must be watched.
    """
    slugs = {fork['slug']: fork for fork in forks}
    pinned = {source['pin']['xml_project_path']: source['id'] for source in sources
              if 'xml_project_path' in source['pin']}
    owned = {project['name'] for project in own}
    result = {'manifest': str(manifest), 'remote': remote, 'covered': [], 'uncovered': [], 'path_differs': []}
    projects = read_manifest(manifest)
    for project in projects:
        if project['remote'] != remote:
            continue
        name, path = project['name'], project['path']
        if name in slugs:
            fork = slugs[name]
            result['covered'].append({'name': name, 'path': path, 'by': 'fork', 'id': fork['id']})
            if fork.get('path') and fork['path'] != path:
                result['path_differs'].append({'name': name, 'manifest': path, 'registry': fork['path']})
        elif path in pinned:
            result['covered'].append({'name': name, 'path': path, 'by': 'source', 'id': pinned[path]})
        elif name in owned:
            result['covered'].append({'name': name, 'path': path, 'by': 'own'})
        else:
            result['uncovered'].append({'name': name, 'path': path})
    if not result['covered'] and not result['uncovered']:
        raise ForkError(f'no project of the manifest is on the remote {remote}')
    followed = followed_urls(forks, sources)
    result.update(followed_upstreams=[], unfollowed_upstreams=[])
    for project in replaced_upstreams(projects, upstream or Path(manifest).parent / 'default.xml'):
        if project['url'] in followed:
            result['followed_upstreams'].append({**project, 'id': followed[project['url']]})
        else:
            result['unfollowed_upstreams'].append(project)
    if org_repos is not None:
        names = {repository['name'] for repository in org_repos}
        result['not_on_org'] = sorted(n for n in [*slugs, *owned] if n not in names)
        result['unwatched_org_forks'] = sorted(r['name'] for r in org_repos if r['fork'] and not r['archived']
                                               and r['name'] not in slugs and r['name'] not in owned)
    return result


COVERAGE_PROBLEMS = ('uncovered', 'path_differs', 'unfollowed_upstreams', 'not_on_org', 'unwatched_org_forks')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--config', type=Path, default=CONFIG)
    parser.add_argument('--root', type=Path, default=ROOT.parent, help='directory holding the fork clones')
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('check', help='compare every fork and pinned source with its upstream refs')
    report = commands.add_parser('status')
    report.add_argument('--fetch', action='store_true', help='fetch each upstream reference first')
    report.add_argument('ids', nargs='*')
    prepare = commands.add_parser('update')
    prepare.add_argument('id')
    prepare.add_argument('--ref', help='upstream branch, tag or full commit hash to move to')
    prepare.add_argument('--rerere', type=Path, metavar='DIR',
                         help='recorded conflict resolutions, DIR/<fork slug>: loaded first, saved back after')
    covering = commands.add_parser('coverage', help='find manifest projects and organisation forks the registry misses')
    covering.add_argument('--manifest', type=Path, required=True, help='repo manifest, such as diamaneos.xml')
    covering.add_argument('--upstream-manifest', type=Path, metavar='FILE',
                          help="GrapheneOS's manifest (default: default.xml next to the manifest)")
    covering.add_argument('--remote', default='diamaneos', help='manifest remote of the DiamaneOS repositories')
    covering.add_argument('--org', help='also compare with this GitHub organisation (needs gh and the network)')
    args = parser.parse_args(argv)
    try:
        registry, sources, own = load_all(args.config)
        forks = {fork['id']: fork for fork in registry}
        if args.command == 'check':
            results = check(args.root, registry, sources)
            print(json.dumps(results, indent=2))
            errors = [r for r in results if r['state'] == 'error']
            for r in errors:
                print(f"{r['id']}: {r['error']}", file=sys.stderr)
            if errors:
                return 2
            return 1 if any(r['state'] in ('update-available', 'newer-release', 'followed-branch-missing',
                                            'followed-tag-missing') for r in results) else 0
        if args.command == 'coverage':
            org = org_repositories(args.org) if args.org else None
            result = coverage(args.manifest, registry, sources, own, args.remote, org, args.upstream_manifest)
            print(json.dumps(result, indent=2))
            problems = [(key, item) for key in COVERAGE_PROBLEMS for item in result.get(key, [])]
            for key, item in problems:
                print(f"{key}: {item['name'] if isinstance(item, dict) else item}", file=sys.stderr)
            return 1 if problems else 0
        if args.command == 'status':
            unknown = set(args.ids) - set(forks)
            if unknown:
                raise ForkError('unknown fork: ' + ', '.join(sorted(unknown)))
            print(json.dumps([status(args.root, forks[i], args.fetch) for i in (args.ids or forks)], indent=2))
            return 0
        if args.id not in forks:
            raise ForkError('unknown fork: ' + args.id)
        result = update(args.root, forks[args.id], args.ref, rerere=args.rerere)
        print(json.dumps(result, indent=2))
        return 0 if result['state'] == 'prepared' else 1
    except (ForkError, OSError, ValueError) as error:
        print(f'ERROR: {error}')
        return 2
