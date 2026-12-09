"""Trusted-main update controller. Candidate code runs only in isolated containers."""
import argparse
import base64
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import tarfile

from tools import sources, recipes, recipe_gate
from tools.github_api import api, download
from tools.update_sweep import BatchFailure, PackageErrors, SweepFailures, report_failures
from tools.recipe_gate import classify_recipe_update, input_digest, parse_srcinfo, tree_manifest, harness_digest

ROOT=Path(__file__).resolve().parents[1]
SHA=re.compile(r'^[0-9a-f]{40}$')
NAME=re.compile(r'^[a-z0-9][a-z0-9+_.-]*$')
MAX_FILE=4*1024*1024
MAX_TREE=64*1024*1024


def dump(path,value):
    Path(path).parent.mkdir(parents=True,exist_ok=True)
    Path(path).write_bytes(sources.canonical(value))


def load(path):
    data=Path(path).read_bytes()
    if len(data)>MAX_TREE:
        raise ValueError('JSON exceeds bound')
    return json.loads(data)


def repository():
    value=os.environ['GITHUB_REPOSITORY']
    if not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+',value):
        raise ValueError('invalid repository')
    return value


def route(suffix):
    return '/repos/'+repository()+suffix


def main_sha():
    return api(route('/git/ref/heads/main'))['object']['sha']


def pr_identity(number, base=None, head=None):
    if not str(number).isdecimal() or int(number)<1:
        raise ValueError('invalid PR number')
    pr=api(route('/pulls/'+str(number)))
    if pr['state']!='open' or pr['base']['ref']!='main' or pr['base']['repo']['full_name']!=repository():
        raise ValueError('PR is not an open main candidate')
    actual_base=main_sha()
    if pr['base']['sha']!=actual_base or base and base!=actual_base or head and head!=pr['head']['sha']:
        raise ValueError('candidate base/head changed; redispatch required')
    if not SHA.fullmatch(actual_base) or not SHA.fullmatch(pr['head']['sha']):
        raise ValueError('invalid candidate identity')
    return pr,actual_base,pr['head']['sha']


def recipe_payload_path(name):
    path=safe_path(name)
    if path.parts[0] in {'.github','inputs','upstream','acceptance'}:
        raise ValueError('controller files cannot enter native recipe payload')
    return path


def safe_path(name):
    path=PurePosixPath(name)
    if not name or name.startswith('/') or '\\' in name or any(p in {'..','.'} for p in name.split('/')):
        raise ValueError('unsafe artifact path')
    return path


def extract_tree(archive,destination,allowed=None,source_assets=False):
    destination=Path(destination)
    destination.mkdir(parents=True,exist_ok=False)
    total=0; seen=set();links=[]
    with tarfile.open(archive,'r:*') as stream:
        members=stream.getmembers()
        if len(members)>10000:
            raise ValueError('too many artifact entries')
        # GitHub tarball has exactly one wrapper directory.
        roots={PurePosixPath(m.name).parts[0] for m in members if m.name}
        if len(roots)!=1:
            raise ValueError('unexpected artifact roots')
        root=next(iter(roots))
        for member in members:
            safe_path(member.name.rstrip('/'))
            parts=PurePosixPath(member.name).parts
            if parts[0]!=root:
                raise ValueError('inconsistent archive wrapper')
            relative=PurePosixPath(*parts[1:])
            if not relative.parts:
                continue
            name=str(relative)
            if name in seen:
                raise ValueError('duplicate artifact path')
            seen.add(name)
            if allowed and relative.parts[0] not in allowed:
                raise ValueError('unexpected top-level artifact input')
            target=destination/name
            if member.isdir():
                target.mkdir(parents=True,exist_ok=True)
                continue
            if member.issym():
                import posixpath
                link=member.linkname
                if not link or link.startswith('/') or '\\' in link:
                    raise ValueError('absolute or invalid artifact symlink')
                resolved=posixpath.normpath(str(relative.parent/link))
                if resolved=='..' or resolved.startswith('../') or resolved.startswith('/'):
                    raise ValueError('escaping artifact symlink')
                links.append((target,link))
                continue
            limit=MAX_FILE
            if not member.isfile() or member.mode not in {0o644,0o755,0o664,0o775} or member.size>limit:
                raise ValueError('artifact contains unsafe mode/type/size')
            total+=member.size
            if total>MAX_TREE:
                raise ValueError('artifact exceeds tree bound')
            target.parent.mkdir(parents=True,exist_ok=True)
            with stream.extractfile(member) as handle:
                with target.open('wb') as output:
                    shutil.copyfileobj(handle,output,length=1024*1024)
            target.chmod(0o755 if member.mode&0o111 else 0o644)
    for target,link in links:
        if target.exists() or any(p.is_symlink() for p in target.parents if p!=destination.parent):
            raise ValueError('artifact symlink is a parent of extracted input')
        target.parent.mkdir(parents=True,exist_ok=True)
        target.symlink_to(link)
    for target,_ in links:
        if not target.resolve(strict=False).is_relative_to(destination.resolve()):
            raise ValueError('artifact symlink chain escapes trusted root')

    return destination


def checkout_data(sha,destination,pins=None,selected=None):
    if not SHA.fullmatch(sha):
        raise ValueError('invalid immutable tree SHA')
    archive=Path(str(destination)+'.tar.gz')
    download('https://api.github.com/repos/'+repository()+'/tarball/'+sha,archive,maximum=MAX_TREE)
    root=extract_tree(archive,destination)
    selected=recipes.export_selection(root,repository(),selected)
    exact=recipes.materialize(root,sha,repository(),extract_tree,selected=selected)
    if pins is not None:
        pins.update(exact)
    return root


def status(head,context,state,description):
    if not SHA.fullmatch(head) or context not in {'verify','recipe-policy','candidate-build'}:
        raise ValueError('invalid status identity')
    return api(route('/statuses/'+head),'POST',{'state':state,'context':context,'description':description[:140]})


def source_status_description(number, base):
    if not SHA.fullmatch(base) or not str(number).isdecimal() or int(number) < 1:
        raise ValueError('invalid source status identity')
    return 'Source tests for ' + base + ' PR #' + str(int(number))


def source_status(number, base, head, state):
    """Never let an old-base coordinator overwrite newer source evidence."""
    pr_identity(number, base, head)
    return status(head, 'verify', state, source_status_description(number, base))


def run_candidate_tests(root, image):
    """Execute candidate tests only inside a disposable, credential-free container."""
    environment = {k: v for k, v in os.environ.items() if k in {'PATH', 'HOME', 'DOCKER_HOST', 'TMPDIR'}}
    command = 'mkdir -p /verify/.work/tmp && pacman -Syu --noconfirm --needed -- python git gnupg && cd /verify && python -m unittest discover -s tests -p "test_*.py"'
    container = subprocess.check_output([
        'docker', 'create', '--cap-drop=ALL', '--cap-add=CHOWN',
        '--cap-add=DAC_OVERRIDE', '--cap-add=FOWNER', '--cap-add=SETUID',
        '--cap-add=SETGID', '--security-opt=no-new-privileges',
        '--env', 'TMPDIR=/verify/.work/tmp',
        image, '/bin/bash', '-c', command,
    ], text=True, env=environment).strip()
    try:
        subprocess.run(['docker', 'cp', str(root) + '/.', container + ':/verify'], check=True, env=environment)
        subprocess.run(['docker', 'start', '-a', container], check=True, env=environment)
    finally:
        subprocess.run(['docker', 'rm', '-f', container], check=True, env=environment)


def remove_verification_tree(root):
    """Restore directory permissions only after trusted source verification ends."""
    root = Path(root)
    for directory, _, _ in os.walk(root, followlinks=False):
        Path(directory).chmod(0o755)
    shutil.rmtree(root)


def policy_at(root):
    from tools.imports import registry
    return registry(root)[1]


def affected_packages(base,head,policies):
    # Complete manifests include modes and all policy/harness paths.
    old=tree_manifest(base); new=tree_manifest(head)
    if old==new:
        return [],False
    a={row['path']:row for row in old};b={row['path']:row for row in new}
    changed={n for n in a.keys()|b.keys() if a.get(n)!=b.get(n)}
    affected=set();shared=False
    for path in changed:
        parts=PurePosixPath(path).parts
        if parts[0]=='recipes' and len(parts)>1 and parts[1] in policies:
            affected.add(parts[1])
        elif parts[0] in {'inputs','upstream'} and len(parts)==2 and Path(parts[1]).stem in policies:
            affected.add(Path(parts[1]).stem)
        else:
            shared=True
    if 'packages.json' in changed:
        previous=policy_at(base)
        proposed=policy_at(head)
        affected.update(name for name in policies if previous.get(name)!=proposed.get(name))
    return sorted(affected),shared


def source_is_mutable(enrolled):
    if 'mutable' in enrolled:
        if type(enrolled['mutable']) is not bool:
            raise ValueError('source mutability must be boolean')
        return enrolled['mutable']
    index = enrolled.get('native_source_index')
    if type(index) is int and index >= 0:
        return True
    raise ValueError('source policy requires explicit mutability or a native source index')


def validate_source_policy(lock,policy):
    sources.validate_lock(lock)
    expected={s['id']:s for s in policy['sources']}
    indices=[s['native_source_index'] for s in policy['sources'] if 'native_source_index' in s]
    if any(type(index) is not int or index < 0 for index in indices) or len(set(indices))!=len(indices):
        raise ValueError('invalid or ambiguous native source indices')
    if {s['id'] for s in lock['sources']}!=set(expected):
        raise ValueError('source enrollment set changed')
    pkgver=parse_version(lock['version'])
    for source in lock['sources']:
        enrolled=expected[source['id']]
        if source['kind']!=enrolled['kind']:
            raise ValueError('source kind changed')
        if source['kind']=='git':
            ref=sources.native_ref(source['source'], enrolled)
            if source['ref']!=ref:
                raise ValueError('frozen ref differs from native source')
        template=enrolled['source_template']
        if sources.format_source(template,enrolled,pkgver,source['commit'])!=source['source']:
            raise ValueError('source native template mismatch')
        url=enrolled.get('url_template')
        if url and sources.format_source(url,enrolled,pkgver,source['commit'])!=source['url']:
            raise ValueError('source URL template mismatch')
    return lock


def parse_version(full):
    return full.split(':',1)[-1].rsplit('-',1)[0]


def validate_retirement(old, new, oldpins, newpins):
    """Allow only exact enrolled-package removals while retaining public history."""
    from tools import imports
    previous, accepted, pending = imports.registry(old)
    proposed, remaining, newpending = imports.registry(new)
    removed = set(accepted) - set(remaining)
    if not removed:
        return None
    if set(remaining) - set(accepted) or pending != newpending:
        raise ValueError('retirement cannot add enrollment or change pending imports')
    expected_registry = json.loads(json.dumps(previous))
    expected_registry['packages'] = [row for row in previous['packages'] if row['pkgbase'] not in removed]
    if proposed != expected_registry:
        raise ValueError('retirement changed retained package policy or registration')
    if newpins != {name: sha for name, sha in oldpins.items() if name not in removed}:
        raise ValueError('retirement changed retained recipe pins')
    recipes._modules(Path(old), repository())
    recipes._modules(Path(new), repository())
    before = {entry['path']: entry for entry in tree_manifest(old)}
    after = {entry['path']: entry for entry in tree_manifest(new)}
    removed_records = {directory + '/' + name + '.json' for name in removed for directory in ('inputs', 'upstream')}
    if not removed_records <= before.keys() or removed_records & after.keys():
        raise ValueError('retirement requires exact removed source records')
    def removed_recipe(path):
        return any(path.startswith('recipes/' + name + '/') for name in removed)
    if any(removed_recipe(path) for path in after):
        raise ValueError('retirement retained removed recipe content')
    before_retained = {path: entry for path, entry in before.items()
                       if path not in removed_records and path not in {'packages.json', '.gitmodules'} and not removed_recipe(path)}
    after_retained = {path: entry for path, entry in after.items() if path not in {'packages.json', '.gitmodules'}}
    if before_retained != after_retained:
        raise ValueError('retirement changed retained content or published history')
    return sorted(removed)


def prepare(number,output,retry=False):
    metadata=api(route('/pulls/'+str(number)))
    expected=os.environ.get('EXPECTED_HEAD')
    if expected is not None and (not SHA.fullmatch(expected) or metadata['head']['sha']!=expected):
        raise ValueError('explicitly dispatched head changed; redispatch required')
    if metadata['base']['ref']=='main' and metadata.get('head',{}).get('ref','').startswith('updates/'):
        raise ValueError('legacy main recipe proposal disabled; use migrate-existing')
    if metadata['base']['ref'].startswith('pkg/'):
        from tools import recipe_state
        from tools.recipe_candidates import prepare as recipe_prepare
        merged = metadata['state'] == 'closed' and metadata.get('merged') is True
        pr, control, head = recipe_state.recipe_identity(number, merged=merged)
        try:
            return recipe_prepare(number,output,retry=retry)
        except Exception as failure:
            try:
                for context in ('verify', 'candidate-build', 'recipe-policy'):
                    current, _, _ = recipe_state.recipe_identity(number, base=control, head=head, merged=merged)
                    if (current['base']['ref'] != pr['base']['ref']
                            or current['base']['sha'] != pr['base']['sha']
                            or current['head']['ref'] != pr['head']['ref']):
                        raise ValueError('recipe preparation base/head changed; redispatch required')
                    status(head, context, 'failure', 'Recipe preparation failed; no package result accepted')
            except Exception as status_failure:
                failure.add_note('Recipe preparation failure status was not published: ' + str(status_failure))
            raise
    pr,base,head=pr_identity(number)
    if ((pr.get('head') or {}).get('repo') or {}).get('full_name') != repository():
        raise ValueError('main source candidate requires same-repository head')
    if sources.git('rev-parse','HEAD',cwd=ROOT)!=base:
        raise ValueError('candidate trusted control checkout changed')
    output=Path(output);output.mkdir(parents=True,exist_ok=True)
    source_status(number, base, head, 'pending')
    try:
        return _prepare_source(pr, number, base, head, output)
    except Exception as failure:
        try:
            source_status(number, base, head, 'failure')
        except Exception as status_failure:
            failure.add_note('Source preparation failure status was not published: ' + str(status_failure))
        raise


def _prepare_source(pr, number, base, head, output):
    oldpins={};newpins={}
    old=checkout_data(base,output/'base-tree',oldpins);new=checkout_data(head,output/'head-tree',newpins)
    policies=policy_at(old)
    proposed=policy_at(new)
    from tools import imports
    if set(imports.policies(new))!=set(newpins):
        raise ValueError('candidate registration and recipe pins differ')
    retired=set(policies)-set(proposed)
    names,shared=affected_packages(old,new,proposed)
    names=sorted((set(names)|{name for name in proposed if oldpins.get(name)!=newpins.get(name)})-retired)
    from tools.recipe_acceptance import validate_bookkeeping
    acceptance=validate_bookkeeping(pr,base,head,old,new)
    admission=None if acceptance is not None else imports.validate_admission(old,new,oldpins,newpins,output/'import-admission')
    from tools import recipe_intents
    intent_admission = None if acceptance is not None or admission is not None else recipe_intents.validate_admission(old, new, oldpins, newpins, output/'intent-admission')
    retirement = None if acceptance is not None or admission is not None or intent_admission is not None else validate_retirement(old, new, oldpins, newpins)
    if acceptance is not None or admission is not None or intent_admission is not None or retirement is not None:
        names=[]
    shared |= oldpins.keys()!=newpins.keys()
    image=(old/'build-image.txt').read_text().strip()
    if not re.fullmatch(r'ghcr.io/archlinux/archlinux@sha256:[0-9a-f]{64}',image):
        raise ValueError('build image is not pinned official Arch')
    harness=harness_digest(old)
    if names:
        raise ValueError('main package edits require exact recipe PR acceptance or enrollment')
    changed = {entry['path'] for entry in tree_manifest(old)} | {entry['path'] for entry in tree_manifest(new)}
    before = {entry['path']: entry for entry in tree_manifest(old)}
    after = {entry['path']: entry for entry in tree_manifest(new)}
    changed = {path for path in changed if before.get(path) != after.get(path)}
    documentation = all((path.startswith('docs/') and path.endswith('.md') or path in {'README.md', 'AGENTS.md', 'CHANGELOG.md'}) and after.get(path, before.get(path))['kind'] == 'file' and after.get(path, before.get(path))['mode'] == 0o644 for path in changed)
    auto_merge = acceptance is not None or admission is not None or intent_admission is not None or documentation and retirement is None
    record = {'schema': 1, 'repository': repository(), 'base': base, 'head': head,
              'recipe_pins': newpins, 'previous_recipe_pins': oldpins,
              'run_id': os.environ['GITHUB_RUN_ID'], 'run_attempt': os.environ['GITHUB_RUN_ATTEMPT'],
              'image': image, 'harness_sha': harness, 'packages': [],
              'pr_number': int(number), 'merge_policy': 'automatic' if auto_merge else 'human',
              'kind': 'bookkeeping' if acceptance is not None else 'code'}
    dump(output/'candidate.json', record)
    status(head, 'candidate-build', 'success', 'Main source route requires zero package workers')
    status(head, 'recipe-policy', 'success', 'Static main scope classified: ' + record['merge_policy'])
    if os.environ.get('GITHUB_OUTPUT'):
        with open(os.environ['GITHUB_OUTPUT'], 'a') as handle:
            handle.write(f'base={base}\nhead={head}\nkind={record["kind"]}\ncandidate={output / "candidate.json"}\n')
    for path in (old, new, output/'bundle'):
        if path.exists():
            remove_verification_tree(path)
    return record


def verify_provenance(old,new,lock,policy,watcher_id=None):
    return _verify_provenance(old,new,lock,policy,_live_tag_provenance,_live_aur_provenance,watcher_id)


def _live_tag_provenance(previous,current,source):
    tag=current['accepted_tag']
    rows=sources.git('ls-remote',previous['url'],'refs/tags/'+tag,'refs/tags/'+tag+'^{}').splitlines()
    identities={r.split()[1]:r.split()[0] for r in rows}
    obj=identities.get('refs/tags/'+tag)
    peeled=identities.get('refs/tags/'+tag+'^{}',obj)
    if obj!=current['accepted_tag_object'] or current.get('accepted_peeled_commit')!=peeled:
        raise ValueError('source tag provenance is not authentic')
    if previous['kind']=='release':
        release=json.loads(sources.fetch('https://api.github.com/repos/'+previous['repository']+'/releases/tags/'+tag))
        if release['draft'] or release['prerelease'] or release['id']!=current['release_id']:
            raise ValueError('release provenance mismatch')
        match=re.fullmatch(previous['tag_pattern'],tag)
        version=sources._version_prefix(previous)+(match[1] if len(match.groups())==1 else '.'.join(match.groups()))
        name=sources.release_asset_name(previous,version,source['id'])
        matches=[a for a in release['assets'] if a['name']==name]
        if (len(matches)!=1 or matches[0]['id']!=source['asset_id'] or source['release_id']!=release['id']
                or source['url']!=matches[0]['browser_download_url']
                or source['id']==previous['source_id'] and current['asset_id']!=source['asset_id']):
            raise ValueError('release asset identity mismatch')


def _live_aur_provenance(watcher,current):
    row=sources.git('ls-remote',watcher['url'],watcher.get('ref','refs/heads/master')).splitlines()
    if len(row)!=1 or row[0].split()[0]!=current['commit']:
        raise ValueError('AUR provenance no longer authentic')


def page_provenance(watcher,lock,policy):
    """Bind a download-page watcher's accepted version to its enrolled archive."""
    sources.page_pattern(watcher)
    version=watcher.get('accepted_version')
    sources.page_version_key(version)
    source=next((s for s in lock['sources'] if s['id']==watcher.get('source_id')),None)
    expected=next((s for s in policy['sources'] if s['id']==watcher.get('source_id')),None)
    if source is None or expected is None or source['kind']!='archive':
        raise ValueError('page watcher source is not an enrolled archive')
    native=parse_version(lock['version'])
    if (sources.format_source('{upstream_version}',expected,native)!=version
            or source['source']!=sources.format_source(expected['source_template'],expected,native,source['commit'])):
        raise ValueError('source lock and page version disagree')


def _verify_provenance(old,new,lock,policy,verify_tag,verify_aur,watcher_id=None):
    if set(old)!=set(new) or any(old[k]!=new[k] for k in old if k not in {'aur','watchers'}):
        raise ValueError('unrelated provenance changed')
    if len(old['watchers'])!=len(new['watchers']):
        raise ValueError('watcher enrollment changed')
    changed=[]
    for previous,current in zip(old['watchers'],new['watchers']):
        if previous==current:
            continue
        if previous['kind']=='page':
            changed.append(previous['id'])
            if any(previous.get(k)!=current.get(k) for k in previous.keys()|current.keys() if k!='accepted_version'):
                raise ValueError('source watcher policy changed')
            page_provenance(current,lock,policy)
            continue
        if previous['kind'] in {'release','tag'}:
            tag=current.get('accepted_tag')
            match=re.fullmatch(previous['tag_pattern'],tag or '')
            source=next(s for s in lock['sources'] if s['id']==previous['source_id'])
            expected=next(s for s in policy['sources'] if s['id']==previous['source_id'])
            if source['kind']=='git' and source['ref']!='refs/tags/'+tag:
                raise ValueError('watcher tag differs from frozen Git tag')
            if not match:
                raise ValueError('source lacks authentic enrolled tag')
            version=sources._version_prefix(previous)+(match[1] if len(match.groups())==1 else '.'.join(match.groups()))
            native_version=parse_version(lock['version'])
            if (sources.format_source('{upstream_version}',expected,native_version)!=version
                    or source['source']!=sources.format_source(expected['source_template'],expected,native_version,source['commit'])):
                raise ValueError('source lock and watcher tag disagree')
        changed.append(previous['id'])
        allowed={'accepted_tag','accepted_tag_object','accepted_peeled_commit','release_id','asset_id'}
        if any(previous.get(k)!=current.get(k) for k in previous.keys()|current.keys() if k not in allowed):
            raise ValueError('source watcher policy changed')
        tag=current.get('accepted_tag')
        if not tag or not re.fullmatch(previous['tag_pattern'],tag):
            raise ValueError('unenrolled tag identity')
        source=next(s for s in lock['sources'] if s['id']==previous['source_id'])
        verify_tag(previous,current,source)
        if previous['kind']=='release':
            identities={source['asset_id']}
            names={sources.release_asset_name(previous,version,source['id'])}
            for source_id in previous.get('related_source_ids',[]):
                related=next(s for s in lock['sources'] if s['id']==source_id)
                if related['kind']=='release':
                    name=sources.release_asset_name(previous,version,source_id)
                    if related['asset_id'] in identities or name in names:
                        raise ValueError('release sources share an enrolled asset')
                    identities.add(related['asset_id']);names.add(name)
                    enrolled=next(s for s in policy['sources'] if s['id']==source_id)
                    if related['source']!=sources.format_source(enrolled['source_template'],enrolled,native_version,related['commit']):
                        raise ValueError('related source lock and watcher tag disagree')
                    verify_tag(previous,current,related)
    if old['aur']!=new['aur']:
        if not old['aur'] or not new['aur'] or any(old['aur'].get(k)!=new['aur'].get(k) for k in old['aur'].keys()|new['aur'].keys() if k!='commit'):
            raise ValueError('AUR enrollment changed')
        watchers=[w for w in old['watchers'] if w['kind']=='aur']
        if len(watchers)!=1:
            raise ValueError('ambiguous AUR watcher')
        verify_aur(watchers[0],new['aur'])
        changed.append(watchers[0]['id'])
    if watcher_id and any(identity!=watcher_id for identity in changed):
        raise ValueError('watcher changed unrelated provenance')
    return changed


def independent_transition(old,new,name,policy,work):
    def aur(watcher,accepted,current):
        return sources.discover_aur(watcher,accepted)
    return _transition(old,new,name,policy,work,verify_provenance,aur,_live_source_transition)


def frozen_transition(old,new,name,policy,work):
    """Recompute immutable evidence after authenticating original prepared context."""
    oldlock=load(old/'inputs'/f'{name}.json')
    newlock=load(new/'inputs'/f'{name}.json')
    validate_source_policy(oldlock,policy)
    validate_source_policy(newlock,policy)
    for source in oldlock['sources']:
        if source['kind']=='git':
            mirror=sources.materialize_sources({'schema':1,'version':oldlock['version'],'sources':[source]},work/'previous'/source['id'])[source['url']]
            _frozen_source_transition(source,source,mirror,policy,oldlock)
            # Equal immutable Git inputs cannot acquire a different derived
            # version merely because the common transition returns no change.
            current=next((item for item in newlock['sources'] if item['id']==source['id']),None)
            rule=policy['automatic']['version']
            if (current==source and rule['derivation'] in {'frozen-authentic-tag-ancestry','frozen-git-revision-count'}
                    and source['ref'].startswith('refs/heads/')
                    and parse_version(newlock['version'])!=parse_version(oldlock['version'])):
                raise ValueError('frozen Git version mismatch')
        elif source['kind']=='local':
            path=old/'recipes'/name/source['source']
            if not path.resolve().is_relative_to((old/'recipes'/name).resolve()) or not path.is_file():
                raise ValueError('unsafe frozen local source')
            for algorithm,digest in source['checksums'].items():
                if digest!='SKIP' and sources.new_hash(algorithm,path.read_bytes()).hexdigest()!=digest:
                    raise ValueError('local source checksum mismatch')
        else:
            sources.freeze_source(source)
    def provenance(oldpro,newpro,lock,enrolled):
        def tag(previous,current,source):
            sources.frozen_tag(previous,current,work/('tag-'+previous['id']+'-'+source['id']))
            if previous['kind']=='release':
                version=parse_version(lock['version'])
                name=sources.release_asset_name(previous,version,source['id'])
                if source['release_id']!=current['release_id'] or source['id']==previous['source_id'] and source['asset_id']!=current['asset_id']:
                    raise ValueError('frozen release asset identity mismatch')
                if source['url'].rsplit('/',1)[-1]!=name:
                    raise ValueError('frozen release asset filename mismatch')
        _verify_provenance(oldpro,newpro,lock,enrolled,tag,lambda watcher,current: None)
    return _transition(old,new,name,policy,work,provenance,sources.frozen_aur,_frozen_source_transition)


def _live_source_transition(previous,source,mirror,policy,lock):
    remote_tags=sources.git('ls-remote','--tags',source['url']).splitlines()
    tags={r.split()[1]:r.split()[0] for r in remote_tags}
    authentic=all(tag is None or tags.get(tag['name'])==tag['object'] for tag in (previous['git_context']['version_tag'],source['git_context']['version_tag']))
    remote=sources.git('ls-remote',source['url'],source['ref']).splitlines()
    if len(remote)!=1 or remote[0].split()[0]!=(source['tag_object'] or source['commit']):
        raise ValueError('source transition no longer authentic')
    if policy['automatic']['version']['derivation']=='frozen-git-revision-count':
        _verify_git_version(source,mirror,policy,lock)
    return authentic


def _verify_git_version(source,mirror,policy,lock):
    rules=policy['automatic']['version']
    if rules['derivation'] in {'frozen-authentic-tag-ancestry','frozen-git-revision-count'} and source['ref'].startswith('refs/heads/'):
        if sources._frozen_git_version(source,mirror,rules)!=parse_version(lock['version']):
            raise ValueError('frozen Git version mismatch')


def _frozen_source_transition(previous,source,mirror,policy,lock):
    if sources.git_checksums(source,mirror)!=source['checksums']:
        raise ValueError('frozen Git checksum mismatch')
    _verify_git_version(source,mirror,policy,lock)
    return True


def _transition(old,new,name,policy,work,verify_context,aur_transition,verify_source):
    oldlock=load(old/'inputs'/f'{name}.json');newlock=load(new/'inputs'/f'{name}.json')
    oldpro=load(old/'upstream'/f'{name}.json');newpro=load(new/'upstream'/f'{name}.json')
    validate_source_policy(oldlock,policy);validate_source_policy(newlock,policy)
    verify_context(oldpro,newpro,newlock,policy)
    if [s['id'] for s in oldlock['sources']]!=[s['id'] for s in newlock['sources']]:
        raise ValueError('source record order changed')
    for previous,current in zip(oldlock['sources'],newlock['sources']):
        enrolled=next(s for s in policy['sources'] if s['id']==current['id'])
        if previous!=current and not source_is_mutable(enrolled) and current['kind']!='local':
            return None
    changed=[(a,b) for a,b in zip(oldlock['sources'],newlock['sources']) if a!=b]
    if len(oldlock['sources'])!=len(newlock['sources']) or not changed and oldpro==newpro:
        return None
    aur_fast_forward=True
    if oldpro['aur']!=newpro['aur']:
        watcher=next(w for w in oldpro['watchers'] if w['kind']=='aur')
        configured={**watcher,'work_dir':str(work/'aur-verify')}
        transition=aur_transition(configured,oldpro['aur'],newpro['aur'])
        if transition is None or transition['commit']!=newpro['aur']['commit']:
            return None
        aur_fast_forward=transition.get('fast_forward') is True
        expected=work/'integrated'
        recipes.copy_recipe(old/'recipes'/name,expected)
        integration=apply_aur_transition(expected,transition,policy,work/'verify-three-way')
        if integration['conflicts']:
            return None
        newmetadata=parse_srcinfo((new/'recipes'/name/'.SRCINFO').read_text())
        render_recipe(expected,policy,newmetadata['pkgver'],{s['id']:s['checksums'] for s in newlock['sources']},pkgrel=newmetadata['pkgrel'])
        (expected/'.SRCINFO').write_text((new/'recipes'/name/'.SRCINFO').read_text())
        if tree_manifest(expected)!=tree_manifest(new/'recipes'/name):
            return None
    # Verify every source independently, including unchanged auxiliary bytes.
    authentic=True;fast_forward=aur_fast_forward
    work.mkdir(parents=True,exist_ok=True)
    for source in newlock['sources']:
        if source['kind']=='local':
            file=new/'recipes'/name/source['source']
            if not file.resolve().is_relative_to((new/'recipes'/name).resolve()) or not file.is_file():
                raise ValueError('unsafe frozen local source')
            for alg,digest in source['checksums'].items():
                if digest!='SKIP' and sources.new_hash(alg,file.read_bytes()).hexdigest()!=digest:
                    raise ValueError('local source checksum mismatch')
        elif source['kind']=='git':
            mirror=sources.materialize_sources({'schema':1,'version':newlock['version'],'sources':[source]},work/source['id'])[source['url']]
            previous=next(s for s in oldlock['sources'] if s['id']==source['id'])
            if previous['commit']:
                fast_forward &= sources.git('merge-base','--is-ancestor',previous['commit'],source['commit'],cwd=mirror,check=False).returncode==0
            authentic &= verify_source(previous,source,mirror,policy,newlock)
        else:
            sources.freeze_source(source)
    # Exact provenance ownership is required; candidate fields are not evidence.
    if oldpro.get('bootstrap')!=newpro.get('bootstrap') or oldpro.get('pkgbase')!=newpro.get('pkgbase'):
        return None
    validate_source_policy(newlock,policy)
    # This is a provisional classification only. validate_build requires the
    # trusted native harness to independently reproduce the complete SRCINFO.
    return {'srcinfo':(new/'recipes'/name/'.SRCINFO').read_text(),'checksums':{s['id']:s['checksums'] for s in newlock['sources']},'source_templates_verified':True,'lock_verified':True,'auxiliary_inputs_verified':True,'authentic':authentic,'fast_forward':fast_forward}


def validate_build(record, directory, report=True):
    record = load(record) if not isinstance(record, dict) else record
    if record.get('kind') != 'recipe':
        raise ValueError('main source route has no package build')
    from tools.recipe_candidates import validate_build as recipe_validate
    return recipe_validate(record, directory, report)


def finalize(number, base, head, record_path, directory):
    record = load(record_path)
    if record.get('kind') == 'recipe':
        from tools.recipe_candidates import finalize as recipe_finalize
        return recipe_finalize(number, base, head, record_path, directory)
    if (record['pr_number'], record['base'], record['head']) != (int(number), base, head):
        raise ValueError('finalize candidate binding mismatch')
    pr_identity(number, base, head)
    from tools.source_review import validate_source
    validate_source(number, base, head, directory)
    pr_identity(number, base, head)
    posted = source_status(number, base, head, 'success')
    if not isinstance(posted, dict) or (posted.get('context'), posted.get('state')) != ('verify', 'success'):
        raise ValueError('verify status was not recorded')
    from tools.recipe_candidates import required_statuses
    # GitHub's status list can briefly omit a status that was just created,
    # so use this step's own verify result and read only the other checks.
    required_statuses(head, posted={'verify'})
    if record['merge_policy'] == 'human':
        return {'merged': False, 'reason': 'Successful source PR awaits human Merge'}
    if record['merge_policy'] != 'automatic':
        raise ValueError('unknown trusted merge policy')
    pr_identity(number, base, head)
    result = api(route('/pulls/' + str(number) + '/merge'), 'PUT', {'sha': head, 'merge_method': 'merge'})
    if not result.get('merged') or not SHA.fullmatch(result.get('sha', '')):
        raise ValueError('expected-head merge failed')
    api(route('/actions/workflows/publish.yml/dispatches'), 'POST', {'ref': 'main', 'inputs': {'accepted_sha': result['sha']}})
    return result


def render_recipe(recipe,policy,pkgver,checksums,pkgrel='1'):
    text=(recipe/'PKGBUILD').read_text()
    rules=policy['automatic']
    baseline=parse_srcinfo((recipe/'.SRCINFO').read_text())
    for key,value in [('version',pkgver),('pkgrel',pkgrel)]:
        rule=rules[key]
        enrolled=rule['literal_assignment'].split('=',1)[1]
        quote=enrolled[0] if enrolled[:1] in {"'",'"'} else ''
        pattern=re.compile(r'^'+re.escape(rule['assignment']+'='+quote)+r'([A-Za-z0-9.+_]+)'+re.escape(quote)+r'$',re.M)
        matches=list(pattern.finditer(text))
        if len(matches)!=1 or not re.fullmatch(r'[A-Za-z0-9.+_]+',value):
            raise ValueError('ambiguous enrolled literal assignment')
        match=matches[0]
        text=text[:match.start(1)]+value+text[match.end(1):]
    array=rules.get('checksum_array')
    if array and checksums and rules['checksums']:
        literal=array['literal']
        current_values=[v for _,key,v in baseline['fields'] if key==array['assignment']]
        if len(current_values)!=len(array['values']):
            raise ValueError('enrolled checksum layout changed')
        for initial,current in zip(array['values'],current_values):
            if initial!=current:
                if literal.count(initial)!=1:
                    raise ValueError('ambiguous checksum enrollment')
                literal=literal.replace(initial,current)
        values=list(current_values)
        for rule in rules['checksums']:
            if rule['source_id'] in checksums:
                values[rule['index']]=checksums[rule['source_id']][rule['algorithm']]
        replacement=literal
        for old,new in zip(current_values,values):
            if old!=new:
                if replacement.count(old)!=1:
                    raise ValueError('ambiguous enrolled checksum span')
                replacement=replacement.replace(old,new)
        if text.count(literal)==1:
            text=text.replace(literal,replacement)
        elif text.count(replacement)!=1:
            raise ValueError('enrolled checksum literal missing')
    (recipe/'PKGBUILD').write_text(text)


def static_metadata(recipe,lock,policy,work,preserve_pkgrel=False,*,declared_metadata=False):
    return _static_metadata(recipe,lock,policy,work,preserve_pkgrel,sources.ancestry_version,declared_metadata=declared_metadata)


def frozen_metadata(recipe,lock,policy,work,preserve_pkgrel=False):
    return _static_metadata(recipe,lock,policy,work,preserve_pkgrel,sources.frozen_ancestry_version)


def _static_metadata(recipe,lock,policy,work,preserve_pkgrel,ancestry_version,*,declared_metadata=False):
    """Freeze source facts and metadata claims without evaluating proposed code.

    Submitted human recipes are never rewritten. Discovery alone renders the
    enrolled scalar/source/checksum spans; the approved worker validates native
    metadata against these claims.
    """
    sources.validate_lock(lock)
    text=(recipe/'.SRCINFO').read_text()
    metadata=parse_srcinfo(text)
    frozen=json.loads(json.dumps(lock['sources']))
    mirrors={}
    for source in frozen:
        if source['kind']=='local':
            path=recipe/source['source']
            if not path.resolve().is_relative_to(recipe.resolve()) or not path.is_file():
                raise ValueError('unsafe static local source')
            for algorithm,digest in source['checksums'].items():
                if digest!='SKIP' and sources.new_hash(algorithm,path.read_bytes()).hexdigest()!=digest:
                    raise ValueError('static local checksum mismatch')
        elif source['kind']=='git':
            mirror=work/source['id']/'freeze.git'
            if not mirror.exists():
                mirror=sources.materialize_sources({'schema':1,'version':lock['version'],'sources':[source]},work/('static-'+source['id']))[source['url']]
            sources.verify_git_source(source,mirror)
            mirrors[source['id']]=mirror
            if not preserve_pkgrel:
                source['checksums']=sources.git_checksums(source,mirror)
        else:
            sources.freeze_source(source)
    version=metadata['pkgver']
    pkgrel=metadata['pkgrel']
    if preserve_pkgrel and policy.get('automatic',{}).get('version',{}).get('derivation')=='frozen-git-revision-count':
        candidates=[s for s in frozen if s['kind']=='git' and s['ref'].startswith('refs/heads/')]
        if len(candidates)!=1:
            raise ValueError('ambiguous enrolled revision count source')
        source=candidates[0]
        if declared_metadata:
            declared = (recipe/'PKGBUILD').read_text()
            for key in ('pkgver', 'pkgrel'):
                if recipe_gate._literal(declared, key)[2] != metadata[key]:
                    raise ValueError('declared recipe metadata differs from PKGBUILD')
            if re.search(r'(?<![A-Za-z0-9_])epoch=', declared):
                epoch = recipe_gate._literal(declared, 'epoch')[2]
                if not epoch.isdecimal() or int(epoch) != metadata['epoch']:
                    raise ValueError('declared recipe epoch differs from PKGBUILD')
            elif metadata['epoch']:
                raise ValueError('declared recipe epoch lacks PKGBUILD assignment')
            if lock['version'] != metadata['version']:
                raise ValueError('declared source lock version differs from metadata')
        else:
            derived=sources._frozen_git_version(source,mirrors[source['id']],policy['automatic']['version'])
            if version!=derived or parse_version(lock['version'])!=derived:
                raise ValueError('frozen Git version mismatch')
    if not preserve_pkgrel:
        rules=policy['automatic']
        derivation=rules['version']['derivation']
        if derivation in {'frozen-authentic-tag-ancestry','frozen-git-revision-count'}:
            candidates=[s for s in frozen if s['kind']=='git' and s['ref'].startswith('refs/heads/')]
            if len(candidates)!=1:
                raise ValueError('ambiguous enrolled ancestry source')
            source=candidates[0]
            if derivation=='frozen-authentic-tag-ancestry':
                version=ancestry_version(source,mirrors[source['id']],rules['version']['template'])
            else:
                version=sources._frozen_git_version(source,mirrors[source['id']],rules['version'])
        elif derivation=='literal-upstream-version':
            assignment=rules['version']['assignment']
            matches=re.findall(r'^'+re.escape(assignment)+r"=(?:'([A-Za-z0-9.+_]+)'|\"([A-Za-z0-9.+_]+)\"|([A-Za-z0-9.+_]+))$", (recipe/'PKGBUILD').read_text(),re.M)
            if len(matches)!=1:
                raise ValueError('ambiguous static literal version')
            version=next(value for value in matches[0] if value)
            if not re.fullmatch(rules['version']['template'],version):
                raise ValueError('unsupported enrolled literal version')
        else:
            raise ValueError('unsupported static version derivation')
        pkgrel=rules['pkgrel']['value']
        indexes={}
        native=[v for _,key,v in metadata['fields'] if key in {'source','source_x86_64'}]
        replacements={}
        for source in frozen:
            enrolled=next(s for s in policy['sources'] if s['id']==source['id'])
            old=sources.format_source(enrolled['source_template'],enrolled,metadata['pkgver'],source['commit'])
            if native.count(old)!=1:
                raise ValueError('static source layout differs from enrollment')
            replacements[old]=source['source']
        native_version=((str(metadata['epoch'])+':') if metadata['epoch'] else '')+version+'-'+pkgrel
        own_dependencies={name+'='+metadata['version']:name+'='+native_version for name in metadata['names']}
        lines=[]
        for line in text.splitlines():
            match=re.fullmatch(r'(\s*)([A-Za-z0-9_]+)(\s*=\s*)(.*)',line)
            if not match:
                lines.append(line);continue
            indent,key,separator,value=match.groups()
            index_key=key.removesuffix('_x86_64')
            index=indexes.get(index_key,0);indexes[index_key]=index+1
            if key=='pkgver':
                value=version
            elif key=='pkgrel':
                value=pkgrel
            elif key in {'source','source_x86_64'}:
                value=replacements.get(value,value)
            elif key in {'depends','depends_x86_64'}:
                value=own_dependencies.get(value,value)
            else:
                for source in frozen:
                    enrolled=next(s for s in policy['sources'] if s['id']==source['id'])
                    if key in {enrolled['checksum_algorithm']+'sums',enrolled['checksum_algorithm']+'sums_x86_64'} and index==enrolled['checksum_index']:
                        value=source['checksums'][enrolled['checksum_algorithm']]
            lines.append(indent+key+separator+value)
        text='\n'.join(lines)+'\n'
        metadata=parse_srcinfo(text)
    return {'schema':1,'version':metadata['version'],'pkgver':version,'pkgrel':pkgrel,'srcinfo':text,'checksums':{s['id']:s['checksums'] for s in frozen},'sources':frozen}


def write_aur_tree(files,recipe):
    links=[]
    for file in files:
        target=recipe/str(safe_path(file['path']))
        target.parent.mkdir(parents=True,exist_ok=True)
        if file['mode']=='120000':
            link=file['content']
            if not link or link.startswith('/') or '\\' in link:
                raise ValueError('unsafe AUR symlink')
            links.append((target,link))
        elif file['mode'] in {'100644','100755'}:
            target.write_text(file['content']);target.chmod(int(file['mode'],8)&0o777)
        else:
            raise ValueError('unsafe AUR file mode')
    for target,link in links:
        if target.exists() or any(p.is_symlink() for p in target.parents):
            raise ValueError('AUR symlink cannot be an input parent')
        target.symlink_to(link)
    if any(not target.resolve(strict=False).is_relative_to(recipe.resolve()) for target,_ in links):
        raise ValueError('AUR symlink escapes recipe')


VERSION_LINES={'PKGBUILD':re.compile(r'^(pkgver|pkgrel)=.*$',re.M),'.SRCINFO':re.compile(r'^\t(pkgver|pkgrel) = .*$',re.M)}


LITERAL_VERSION=re.compile(r'''^(pkgver|pkgrel)=(["']?)([A-Za-z0-9.+_~:-]+)\2[ \t]*$''',re.M)


def local_release_only(ours,base):
    """True when ours only adds a fractional local release to the AUR version.

    pkgrel 2.1 over the AUR's 2 marks a local rebuild of that AUR release, so a
    newer AUR release supersedes it rather than conflicting with it."""
    def values(text):
        found={}
        for match in LITERAL_VERSION.finditer(text):
            if match[1] in found:
                return None
            found[match[1]]=match[3]
        return found if set(found)=={'pkgver','pkgrel'} else None
    a,b=values(ours),values(base)
    return (a is not None and b is not None and a['pkgver']==b['pkgver']
            and re.fullmatch(re.escape(b['pkgrel'])+r'\.[0-9]+',a['pkgrel']) is not None)


def adopt_aur_version_lines(path,ours,base,theirs,adopt):
    """Return ours with version literals reset where both sides changed them.

    Callers adopt the AUR version when the local literals carry no version
    decision of their own: a recipe with pkgver() only records its last rendered
    value, and a fractional local pkgrel only marks a rebuild of that AUR
    release. When the AUR also changes them, the AUR value wins instead of
    making every AUR update conflict."""
    pattern=VERSION_LINES.get(path)
    if not adopt or pattern is None:
        return ours
    def lines(text):
        found={}
        for match in pattern.finditer(text):
            if match[1] in found:
                return None
            found[match[1]]=match
        return found
    a,b,c=lines(ours),lines(base),lines(theirs)
    if a is None or b is None or c is None:
        return ours
    for key,match in sorted(a.items(),key=lambda item:-item[1].start()):
        line=b.get(key)
        if line is not None and match[0]!=line[0] and key in c and c[key][0]!=line[0]:
            ours=ours[:match.start()]+line[0]+ours[match.end():]
    return ours


def integrate_aur(local,transition,work):
    """Three-way file/mode merge without Git attributes, hooks or drivers."""
    ours={}
    for path in local.rglob('*'):
        if path.is_symlink():
            value={'mode':'120000','content':os.readlink(path)}
        elif path.is_file():
            try:
                content=path.read_bytes().decode('utf-8')
            except UnicodeDecodeError:
                return {'conflicts':[path.relative_to(local).as_posix()],'files':None}
            value={'mode':'100755' if path.stat().st_mode&0o111 else '100644','content':content}
        elif path.is_dir():
            continue
        else:
            raise ValueError('unsupported maintained recipe input')
        ours[path.relative_to(local).as_posix()]=value
    base={f['path']:{k:f[k] for k in ('mode','content')} for f in transition['previous_files']}
    theirs={f['path']:{k:f[k] for k in ('mode','content')} for f in transition['files']}
    adopt='PKGBUILD' in ours and (re.search(r'^\s*pkgver\s*\(\s*\)',ours['PKGBUILD']['content'],re.M) is not None
                                  or 'PKGBUILD' in base and local_release_only(ours['PKGBUILD']['content'],base['PKGBUILD']['content']))
    for name in VERSION_LINES:
        if name in ours and name in base and name in theirs:
            ours[name]={**ours[name],'content':adopt_aur_version_lines(name,ours[name]['content'],base[name]['content'],theirs[name]['content'],adopt)}
    work.mkdir(parents=True,exist_ok=False)
    merged={};conflicts=[]
    def choose(a,b,c):
        if a==c or c==b:
            return a,True
        if a==b:
            return c,True
        return None,False
    for index,name in enumerate(sorted(ours.keys()|base.keys()|theirs.keys())):
        a,b,c=ours.get(name),base.get(name),theirs.get(name)
        value,clean=choose(a,b,c)
        if clean:
            if value is not None:merged[name]=value
            continue
        if a is None or b is None or c is None:
            conflicts.append(name);continue
        mode,clean=choose(a['mode'],b['mode'],c['mode'])
        if not clean or mode=='120000' or any(row['mode']=='120000' for row in (a,b,c)):
            conflicts.append(name);continue
        content,clean=choose(a['content'],b['content'],c['content'])
        if not clean:
            paths=[]
            for role,row in [('ours',a),('base',b),('theirs',c)]:
                path=work/(str(index)+'-'+role)
                path.write_bytes(row['content'].encode())
                paths.append(path)
            env={k:v for k,v in os.environ.items() if k in {'PATH','LANG'}}
            env.update(GIT_CONFIG_NOSYSTEM='1',GIT_CONFIG_GLOBAL='/dev/null')
            result=subprocess.run(['git','-c','core.hooksPath=/dev/null','merge-file','--stdout','--',*map(str,paths)],env=env,capture_output=True)
            if result.returncode!=0:
                # merge-file exits with the conflict count (capped at 127); errors exit above that.
                if 0<result.returncode<=127 or b'Cannot merge binary' in result.stderr:
                    conflicts.append(name);continue
                raise ValueError('deterministic recipe three-way merge failed')
            if len(result.stdout)>MAX_FILE:
                raise ValueError('merged recipe file exceeds bound')
            content=result.stdout.decode('utf-8')
        merged[name]={'mode':mode,'content':content}
    if conflicts:
        return {'conflicts':conflicts,'files':None}
    return {'conflicts':[],'files':[{'path':name,**value} for name,value in sorted(merged.items())]}


def apply_aur_transition(recipe,transition,policy,work):
    if policy['authority']=='aur':
        integration={'conflicts':[],'files':transition['files']}
    else:
        integration=integrate_aur(recipe,transition,work)
    if integration['files'] is not None:
        shutil.rmtree(recipe);recipe.mkdir()
        write_aur_tree(integration['files'],recipe)
    return integration


def align_aur_lock(recipe,lock,policy,work):
    metadata=parse_srcinfo((recipe/'.SRCINFO').read_text())
    version=metadata['pkgver']
    for source in lock['sources']:
        enrolled=next(s for s in policy['sources'] if s['id']==source['id'])
        algorithm=enrolled['checksum_algorithm']
        values=[v for _,key,v in metadata['fields'] if key in {algorithm+'sums',algorithm+'sums_x86_64'}]
        native=[v for _,key,v in metadata['fields'] if key in {'source','source_x86_64'}]
        expanded,commit=sources.enrolled_native_source(enrolled,native,version,source['commit'])
        old={**source,'checksums':dict(source['checksums'])}
        source['source']=expanded
        source['url']=sources.format_source(enrolled['url_template'],enrolled,version,commit) if enrolled.get('url_template') else None
        source['checksums'][algorithm]=values[enrolled['checksum_index']]
        if source['kind']=='git' and (source['source']!=old['source'] or source['checksums']!=old['checksums']):
            source['ref']=sources.native_ref(expanded,enrolled)
            source['commit']=source['ref'] if sources.HEX.fullmatch(source['ref']) else None
            source['tag_object']=None;source['peeled_commit']=None
            source.update(sources.freeze_source({**source,'work_dir':str(work/source['id'])}))
        elif source['kind'] in {'archive','release'}:
            sources.freeze_source(source)
    return metadata


def prune_discovery_work(work):
    for child in list(work.iterdir()):
        if child.name in {'watched.git','aur.git','three-way'}:
            shutil.rmtree(child)
        elif child.is_dir() and child.name!='recipe':
            for nested in list(child.iterdir()):
                if nested.name.endswith('.git'):
                    remove_verification_tree(nested)


def trusted_checkout_sha():
    """Verify trusted tools without repeatedly exporting every recipe root."""
    if sources.git('status','--porcelain','--untracked-files=all',cwd=ROOT):
        raise ValueError('control checkout has uncommitted changes')
    base=sources.git('rev-parse','HEAD',cwd=ROOT)
    if not SHA.fullmatch(base):
        raise ValueError('invalid control commit')
    return base


def control_checkout(selected=None):
    """Materialize selected data from a clean immutable control, never moving tips."""
    base=trusted_checkout_sha()
    selected=recipes.export_selection(ROOT,repository(),selected)
    pins=recipes.materialize(ROOT,base,repository(),extract_tree,selected=selected)
    return base,pins


def push_ref(cwd,sha,branch,previous):
    """Exact lease, including absence, without hooks or persistent credentials."""
    if not SHA.fullmatch(sha) or previous and not SHA.fullmatch(previous):
        raise ValueError('invalid ref update identity')
    remote='https://github.com/'+repository()+'.git'
    token=os.environ['GITHUB_TOKEN']
    credential=base64.b64encode(('x-access-token:'+token).encode()).decode()
    env={k:v for k,v in os.environ.items() if k in {'PATH','HOME','LANG','TMPDIR'}}
    env.update(GIT_CONFIG_NOSYSTEM='1',GIT_CONFIG_GLOBAL='/dev/null',GIT_TERMINAL_PROMPT='0',GIT_CONFIG_COUNT='1',GIT_CONFIG_KEY_0='http.https://github.com/.extraheader',GIT_CONFIG_VALUE_0='AUTHORIZATION: basic '+credential)
    subprocess.run(['git','-c','core.hooksPath=/dev/null','push','--force-with-lease=refs/heads/'+branch+':'+(previous or ''),remote,sha+':refs/heads/'+branch],cwd=cwd,env=env,check=True,capture_output=True)


def ref_head(branch):
    rows=sources.git('ls-remote','https://github.com/'+repository()+'.git','refs/heads/'+branch).splitlines()
    if len(rows)>1:
        raise ValueError('ambiguous recipe history ref')
    return rows[0].split()[0] if rows else None


def matches_commit(sha, tree, parents, message):
    if not sha:
        return False
    candidate = api(route('/git/commits/' + sha))
    return (candidate['tree']['sha'] == tree
            and [parent['sha'] for parent in candidate['parents']] == parents
            and candidate['message'] == message)


def pin_at(control,name):
    commit=api(route('/git/commits/'+control))
    tree=api(route('/git/trees/'+commit['tree']['sha']+'?recursive=1'))
    if tree.get('truncated'):
        raise ValueError('truncated control tree')
    rows=[r for r in tree['tree'] if r['path']=='recipes/'+name]
    if len(rows)!=1 or rows[0]['mode']!='160000' or rows[0]['type']!='commit' or not SHA.fullmatch(rows[0]['sha']):
        raise ValueError('expected exact enrolled recipe gitlink')
    return rows[0]['sha']


def retain_aur_history(name,watcher,transition,previous,work):
    """Import authentic objects, never reconstruct AUR commits through the API."""
    mirror=work/'authentic-aur.git'
    sources.git('init','--bare',mirror)
    sources.git('fetch','--no-tags',watcher['url'],watcher.get('ref','refs/heads/master'),cwd=mirror)
    new=transition['commit'];old=previous['commit']
    if sources.git('rev-parse','FETCH_HEAD',cwd=mirror)!=new:
        raise ValueError('AUR moved before authentic history import')
    if sources.git('merge-base','--is-ancestor',old,new,cwd=mirror,check=False).returncode:
        raise ValueError('AUR history was rewritten')
    branch='aur/'+name;tip=ref_head(branch)
    if tip:
        sources.git('fetch','https://github.com/'+repository()+'.git',tip,cwd=mirror)
        if sources.git('merge-base','--is-ancestor',tip,new,cwd=mirror,check=False).returncode:
            raise ValueError('AUR history ref has divergent/manual work')
    if tip!=new:
        push_ref(mirror,new,branch,tip)
    return new



def initialize_recipe_branches():
    """Explicit enrollment only: never move an existing accepted recipe ref."""
    from tools import recipe_state
    base,pins=control_checkout()
    if main_sha()!=base or api(route('/branches/main')).get('protected') is not True:
        raise ValueError('enrollment requires current protected accepted main')
    tips={name:ref_head('pkg/'+name) for name in pins}
    if any(tips[name] is not None and tips[name]!=pin for name,pin in pins.items()):
        raise ValueError('existing recipe branch differs; refusing enrollment overwrite')
    result={}
    for name,pin in pins.items():
        if tips[name] is None:
            if main_sha()!=base:
                raise ValueError('main advanced before recipe branch enrollment')
            api(route('/git/refs'),'POST',{'ref':'refs/heads/pkg/'+name,'sha':pin})
        recipe_state.protected_branch(name)
        result[name]=pin
    return result


def bootstrap(output):
    """Read-only static enrollment freeze; publication is a separate review."""
    output=Path(output);output.mkdir(parents=True,exist_ok=False)
    base,pins=control_checkout()
    policies=policy_at(ROOT)
    for name,policy in policies.items():
        work=output/name;work.mkdir()
        recipe=work/'recipe';recipes.copy_recipe(ROOT/'recipes'/name,recipe)
        metadata=parse_srcinfo((recipe/'.SRCINFO').read_text())
        version=metadata['pkgver']
        records=[]
        native_sources=[v for _,key,v in metadata['fields'] if key in {'source','source_x86_64'}]
        for enrolled in policy['sources']:
            native,commit=sources.enrolled_native_source(enrolled,native_sources,version)
            url=enrolled.get('url_template')
            url=sources.format_source(url,enrolled,version,commit) if url else None
            algorithm=enrolled['checksum_algorithm']
            field=algorithm+'sums'
            values=[v for _,key,v in metadata['fields'] if key==field or key==field+'_x86_64']
            digest=values[enrolled['checksum_index']]
            record={k:None for k in sources.FIELDS}
            record.update(id=enrolled['id'],kind=enrolled['kind'],source=native,url=url,checksums={algorithm:digest})
            if enrolled['kind']=='local':
                actual=sources.new_hash(algorithm,(recipe/native).read_bytes()).hexdigest()
                if actual!=digest:
                    raise ValueError('enrolled local checksum mismatch')
            else:
                if enrolled['kind']=='release':
                    provenance=load(ROOT/'upstream'/f'{name}.json')
                    watcher=next(w for w in provenance['watchers'] if w['kind']=='release' and enrolled['id'] in {w.get('source_id'),*w.get('related_source_ids',[])})
                    release=json.loads(sources.fetch('https://api.github.com/repos/'+watcher['repository']+'/releases/tags/'+watcher['accepted_tag']))
                    asset_name=sources.release_asset_name(watcher,version,enrolled['id'])
                    assets=[a for a in release['assets'] if a['name']==asset_name]
                    if release['draft'] or release['prerelease'] or len(assets)!=1 or assets[0]['browser_download_url']!=url:
                        raise ValueError('bootstrap release asset identity mismatch')
                    record['release_id']=release['id'];record['asset_id']=assets[0]['id']
                if enrolled['kind']=='git':
                    record['ref']=sources.native_ref(native,enrolled)
                    if sources.HEX.fullmatch(record['ref']):
                        record['commit']=record['ref']
                record=sources.freeze_source({**record,'work_dir':str(work/enrolled['id'])})
            records.append(record)
        lock={'schema':1,'version':metadata['version'],'sources':records}
        result=static_metadata(recipe,lock,policy,work)
        if result['pkgrel']!=metadata['pkgrel']:
            result['srcinfo']=re.sub(r'^(\s*pkgrel\s*=\s*).+$',lambda match:match[1]+metadata['pkgrel'],result['srcinfo'],flags=re.M)
            result['pkgrel']=metadata['pkgrel']
            result['version']=parse_srcinfo(result['srcinfo'])['version']
        lock['version']=result['version'];lock['sources']=result['sources']
        render_recipe(recipe,policy,result['pkgver'],result['checksums'],pkgrel=result['pkgrel'])
        (recipe/'.SRCINFO').write_text(result['srcinfo'])
        dump(work/'lock.json',lock);dump(work/'metadata.json',{**result,'recipe_commit':pins[name]})
        prune_discovery_work(work)
    dump(output/'bootstrap.json',{'schema':1,'repository':repository(),'base':base,'recipe_pins':pins,'packages':list(policies)})


def discover(output):
    output=Path(output);output.mkdir(parents=True,exist_ok=False)
    policies=policy_at(ROOT)
    base,pins=control_checkout(selected=policies)
    receipts=[]
    failures = SweepFailures()
    for name,policy in policies.items():
        previous_receipts = len(receipts)
        with failures.package('discover', name):
            provenance=load(ROOT/'upstream'/f'{name}.json');accepted=load(ROOT/'inputs'/f'{name}.json')
            for watcher in provenance['watchers']:
                work=output/name/watcher['id'];work.mkdir(parents=True)
                configured={**watcher,'work_dir':str(work)}
                oldsource=next((s for s in accepted['sources'] if s['id']==watcher.get('source_id')),None)
                identity={'tag':watcher.get('accepted_tag'),'release_id':watcher.get('release_id'),'asset_id':watcher.get('asset_id'),'tag_object':watcher.get('accepted_tag_object')}
                if watcher['kind']=='aur':
                    identity=provenance.get('aur') or {};transition=sources.discover_aur(configured,identity)
                elif watcher['kind']=='git':
                    transition=sources.discover_git(configured,oldsource)
                elif watcher['kind']=='page':
                    transition=sources.discover_page(configured,{'version':watcher['accepted_version']})
                else:
                    transition=sources.discover_release_tag(configured,identity)
                if transition is None:
                    related={watcher.get('source_id'),*watcher.get('related_source_ids',[])}
                    for source in accepted['sources']:
                        if source['id'] in related and source['kind'] in {'archive','release'}:
                            if watcher['kind']=='release' and source['kind']=='release':
                                _live_tag_provenance(watcher,watcher,source)
                            sources.freeze_source(source)
                    receipts.append({'schema':1,'pkgbase':name,'watcher_id':watcher['id'],'base':base,'recipe_commit':pins[name],'unchanged':True})
                    shutil.rmtree(work)
                    continue
                recipe=work/'recipe';recipes.copy_recipe(ROOT/'recipes'/name,recipe)
                lock=json.loads(json.dumps(accepted));newpro=json.loads(json.dumps(provenance))
                if watcher['kind']=='aur':
                    integration=apply_aur_transition(recipe,transition,policy,work/'three-way')
                    dump(work/'aur-integration.json',{'conflicts':integration['conflicts']})
                    if not integration['conflicts']:
                        align_aur_lock(recipe,lock,policy,work)
                    newpro['aur']['commit']=transition['commit']
                else:
                    version=transition.get('version',parse_version(accepted['version']))
                    ids={watcher['source_id'],*watcher.get('related_source_ids',[])}
                    for source in lock['sources']:
                        if source['id'] not in ids:
                            continue
                        enrolled=next(s for s in policy['sources'] if s['id']==source['id'])
                        source['source']=sources.format_source(enrolled['source_template'],enrolled,version,transition.get('commit',source['commit']))
                        source['url']=sources.format_source(enrolled['url_template'],enrolled,version,transition.get('commit',source['commit']))
                        if source['kind']=='git':
                            source['ref']=transition['ref'] if 'ref' in transition else 'refs/tags/'+transition['tag']
                            source['commit']=transition.get('commit');source['tag_object']=None;source['peeled_commit']=None
                            source.update(sources.freeze_source({**source,'work_dir':str(work/source['id'])}))
                        else:
                            data=sources.fetch(source['url'])
                            for algorithm in source['checksums']:
                                if source['checksums'][algorithm]!='SKIP':
                                    source['checksums'][algorithm]=sources.new_hash(algorithm,data).hexdigest()
                            if source['kind']=='release':
                                asset_name=sources.release_asset_name(watcher,version,source['id'])
                                assets=[a for a in transition['assets'] if a['name']==asset_name]
                                if len(assets)!=1 or assets[0]['browser_download_url']!=source['url']:
                                    raise ValueError('release asset enrollment mismatch')
                                source['release_id']=transition['release_id'];source['asset_id']=assets[0]['id']
                    render_recipe(recipe,policy,version,{s['id']:s['checksums'] for s in lock['sources']})
                    updated=next(w for w in newpro['watchers'] if w['id']==watcher['id'])
                    if transition['kind']=='page':
                        updated['accepted_version']=transition['version']
                    if 'tag' in transition:
                        updated['accepted_tag']=transition['tag']
                        tag=sources.git('ls-remote',watcher['url'],'refs/tags/'+transition['tag']).splitlines()
                        if len(tag)!=1:
                            raise ValueError('release tag missing')
                        updated['accepted_tag_object']=tag[0].split()[0]
                        peeled=sources.git('ls-remote',watcher['url'],'refs/tags/'+transition['tag']+'^{}').splitlines()
                        updated['accepted_peeled_commit']=peeled[0].split()[0] if peeled else updated['accepted_tag_object']
                        if transition.get('release_id'):
                            updated['release_id']=transition['release_id']
                            updated['asset_id']=next(s['asset_id'] for s in lock['sources'] if s['id']==watcher['source_id'])
                submitted=watcher['kind']=='aur'
                metadata=static_metadata(recipe,lock,policy,work,preserve_pkgrel=submitted)
                lock['version']=metadata['version'];lock['sources']=metadata['sources']
                if not submitted:
                    render_recipe(recipe,policy,metadata['pkgver'],{s['id']:s['checksums'] for s in lock['sources']},pkgrel=metadata['pkgrel'])
                    (recipe/'.SRCINFO').write_text(metadata['srcinfo'])
                receipt={'schema':1,'pkgbase':name,'watcher_id':watcher['id'],'base':base,'recipe_commit':pins[name],'unchanged':False,'transition':transition,'lock':lock,'provenance':newpro,'metadata':metadata,'tree':tree_manifest(recipe),'aur_conflicts':integration['conflicts'] if watcher['kind']=='aur' else []}
                dump(work/'receipt.json',receipt);receipts.append(receipt)
                prune_discovery_work(work)
        if name in failures.failed_packages:
            del receipts[previous_receipts:]
            try:
                remove_verification_tree(output/name)
            except FileNotFoundError:
                pass
    dump(output/'receipts.json',{'schema':1,'base':base,'receipts':receipts})
    failures.finish()




def open_pr_snapshot():
    """Fetch open heads and exact-head status contexts in paginated GraphQL."""
    owner, name = repository().split('/')
    cursor = None
    pulls = []
    while True:
        query = """query($owner:String!,$name:String!,$cursor:String) {
          repository(owner:$owner,name:$name) {
            pullRequests(states:OPEN,first:100,after:$cursor) {
              pageInfo { hasNextPage endCursor }
              nodes { number isDraft baseRefName baseRefOid headRefName headRefOid
                headRepository { nameWithOwner }
                commits(last:1) { nodes { commit { oid status { contexts { context state description } }
                  statusCheckRollup { state } } } }
              }
            }
          }
        }"""
        response = api('/graphql', 'POST', {'query': query, 'variables': {'owner': owner, 'name': name, 'cursor': cursor}})
        if response.get('errors'):
            raise ValueError('open PR metadata query failed')
        connection = response['data']['repository']['pullRequests']
        for row in connection['nodes']:
            commit = row['commits']['nodes'][0]['commit'] if row['commits']['nodes'] else None
            if commit is None or commit['oid'] != row['headRefOid']:
                raise ValueError('PR status snapshot head differs')
            states = {item['context']: item['state'].lower() for item in (commit.get('status') or {}).get('contexts', [])}
            descriptions = {item['context']: item.get('description') for item in (commit.get('status') or {}).get('contexts', [])}
            pulls.append({'number': row['number'], 'state': 'open', 'draft': row['isDraft'],
                          'base': {'ref': row['baseRefName'], 'sha': row['baseRefOid']},
                          'head': {'ref': row['headRefName'], 'sha': row['headRefOid'],
                                   'repo': {'full_name': (row['headRepository'] or {}).get('nameWithOwner')}},
                          'statuses': states, 'status_descriptions': descriptions})
        if not connection['pageInfo']['hasNextPage']:
            return pulls
        next_cursor = connection['pageInfo']['endCursor']
        if not next_cursor or next_cursor == cursor:
            raise ValueError('PR metadata pagination did not advance')
        cursor = next_cursor


def dispatch(number, pr=None, pending=None, retry=False):
    from tools import recipe_state
    pr = api(route('/pulls/'+str(number))) if pr is None else pr
    head = pr['head']['sha']
    if not SHA.fullmatch(head):
        raise ValueError('invalid dispatched head')
    if pr['state'] != 'open' or pr.get('draft'):
        return False
    if pr['base']['ref'].startswith('pkg/'):
        pending = recipe_state.pending_build(pr['base']['ref'][4:]) if pending is None else pending
        retryable = pending is not None and retry and (pending['state'] == 'failure' or pending['state'] == 'queued' and pending.get('worker') is None)
        if pending is not None and not retryable and (pending['head'] == head or pending['state'] in {'queued', 'running'}):
            return False
        if pending is None and pr.get('statuses') and all(pr['statuses'].get(key) for key in ('verify', 'recipe-policy', 'candidate-build')):
            return False
    else:
        base = main_sha()
        if pr['base']['sha'] != base:
            # Strict source validation requires an up-to-date main PR.
            return False
        marker = source_status_description(number, base)
        states = pr.get('statuses')
        descriptions = pr.get('status_descriptions')
        if states is None or descriptions is None:
            from tools.recipe_acceptance import paginate
            rows = list(paginate(lambda page: api(route('/commits/' + head + '/statuses?per_page=100&page=' + str(page)))))
            latest = {}
            for row in rows:
                latest.setdefault(row['context'], row)
            states = {key: row['state'] for key, row in latest.items()}
            descriptions = {key: row.get('description') for key, row in latest.items()}
        if states.get('verify') in {'pending', 'success', 'failure', 'error'} and descriptions.get('verify') == marker and not (retry and states['verify'] in {'failure', 'error'}):
            return False
        source_status(number, base, head, 'pending')
    inputs = {'pr_number': str(number), 'expected_head': head}
    if retry:
        inputs['retry'] = 'true'
    try:
        api(route('/actions/workflows/candidate.yml/dispatches'), 'POST', {'ref': 'main', 'inputs': inputs})
    except Exception:
        if pr['base']['ref'] == 'main':
            try:
                source_status(number, base, head, 'failure')
            except ValueError:
                # A moved base/head belongs to another coordinator now.
                pass
        raise
    return True


def recipe_update_branch(name):
    return 'recipe-updates/'+name+'/candidate'


def owned_proposal(existing,name,watcher_id):
    from tools import recipe_state
    oldhead=existing['head']['sha']
    receipt=recipe_state.load('proposal',oldhead)
    oldcommit=api(route('/git/commits/'+oldhead))
    if receipt.get('proposal_origin')!='watcher' or receipt.get('repository')!=repository() or receipt['head_branch']!=recipe_update_branch(name) or receipt['pkgbase']!=name or receipt.get('watcher_ids')!=[receipt['watcher_id']] or receipt['recipe_head']!=oldhead or oldcommit['tree']['sha']!=receipt['recipe_tree'] or not oldcommit['parents'] or oldcommit['parents'][0]['sha']!=receipt['recipe_base']:
        raise ValueError('user-edited proposal; refusing overwrite')
    recipe_state.require_attestation('proposal',oldhead,receipt,oldhead)
    return oldcommit,receipt['base']


def check_proposal_ref(tip,head,existing_head,accepted):
    if not tip or tip==head or tip==existing_head:
        return
    if existing_head is None and recipes.is_ancestor(repository(),tip,accepted):
        return
    raise ValueError('user-edited recipe proposal ref; refusing overwrite')


def write_proposals(directory):
    directory=Path(directory);batch=load(directory/'receipts.json');base=main_sha()
    if batch.get('schema')!=1 or batch['base']!=base:
        raise ValueError('discovery base changed; rerun sweep')
    selected={receipt['pkgbase'] for receipt in batch['receipts'] if not receipt['unchanged']}
    checkout,pins=control_checkout(selected=selected)
    policies=policy_at(ROOT)
    if checkout!=base:
        raise ValueError('writer control checkout is not current main')
    from tools import recipe_state
    pulls = open_pr_snapshot()
    pending_records = recipe_state.load_many([('pending', name) for name in policies])
    requests = recipe_state.load_many([('build-request', value['request_id']) for value in pending_records.values() if value])
    handled = set()
    for receipt in batch['receipts']:
        name=receipt['pkgbase'];watcher_id=receipt['watcher_id']
        if name not in policies or not NAME.fullmatch(watcher_id) or receipt['base']!=base or receipt.get('recipe_commit')!=pins[name]:
            raise ValueError('unknown watcher receipt')
    failures = SweepFailures()
    for receipt in batch['receipts']:
        name=receipt['pkgbase'];watcher_id=receipt['watcher_id']
        if name in failures.failed_packages:
            continue
        with failures.package('write', name, watcher_id=watcher_id):
            from tools import recipe_state
            recipe_state.protected_branch(name)
            if ref_head('pkg/'+name)!=pins[name]:
                raise ValueError('accepted recipe branch awaits bookkeeping or has divergent work')
            provenance=load(ROOT/'upstream'/f'{name}.json')
            watcher=next(w for w in provenance['watchers'] if w['id']==watcher_id)
            branch=recipe_update_branch(name)
            package_prs = [pr for pr in pulls if pr['base']['ref'] == 'pkg/' + name]
            if any(not pr['head']['ref'].startswith('recipe-updates/') for pr in package_prs):
                continue
            prs = package_prs
            if len(prs) > 1:
                raise ValueError('multiple automation-owned package PRs require reconciliation')
            existing = prs[0] if prs else None
            active = pending_records.get(('pending', name))
            if active is not None and active['state'] in {'queued', 'running'}:
                continue
            request = requests.get(('build-request', active['request_id'])) if active else None
            if existing is None and request is not None and not receipt['unchanged'] and request['packages'][0]['lock'] == receipt['lock'] and request.get('provenance') == receipt['provenance']:
                # Closing a PR declines these inputs, not a request to recreate it.
                continue
            if receipt['unchanged']:
                if existing is not None:
                    dispatch(existing['number'], pr=existing, pending=active)
                continue
            if name in handled:
                continue
            handled.add(name)
            if existing is not None:
                try:
                    previous_commit, previous_base = owned_proposal(existing, name, watcher_id)
                except ValueError:
                    # Human changes remain untouched and use the normal recipe route.
                    continue
                old_receipt = recipe_state.load('proposal', existing['head']['sha'])
                if old_receipt['lock'] == receipt['lock'] and old_receipt['provenance'] == receipt['provenance']:
                    dispatch(existing['number'], pr=existing, pending=active)
                    continue
            else:
                previous_commit, previous_base = None, None
            retained_tip = existing['head']['sha'] if existing else ref_head(branch)
            # Accepted human edits need no bot receipt; unaccepted heads still do.
            if existing is None and retained_tip and not recipes.is_ancestor(repository(), retained_tip, pins[name]):
                owned_proposal({'head': {'sha': retained_tip}}, name, watcher_id)
            policy=policies[name];lock=receipt['lock'];validate_source_policy(lock,policy)
            work=directory/name/watcher_id;recipe=work/'recipe'
            if tree_manifest(recipe)!=receipt['tree'] or (recipe/'.SRCINFO').read_text()!=receipt['metadata']['srcinfo'] or parse_srcinfo(receipt['metadata']['srcinfo'])['version']!=lock['version']:
                raise ValueError('static metadata/tree receipt mismatch')
            # Re-render enrolled spans or reconstruct the authentic AUR merge.
            rendered=work/'trusted-render';recipes.copy_recipe(ROOT/'recipes'/name,rendered)
            if watcher['kind']=='aur':
                configured={**watcher,'work_dir':str(work/'writer-aur')}
                actual=sources.discover_aur(configured,provenance.get('aur') or {})
                if actual!=receipt['transition']:
                    raise ValueError('AUR receipt identity changed')
                integration=apply_aur_transition(rendered,actual,policy,work/'writer-three-way')
                if integration['conflicts']!=receipt.get('aur_conflicts'):
                    raise ValueError('AUR integration conflicts differ from typed receipt')
            else:
                render_recipe(rendered,policy,receipt['metadata']['pkgver'],{s['id']:s['checksums'] for s in lock['sources']},pkgrel=receipt['metadata']['pkgrel'])
                (rendered/'.SRCINFO').write_text(receipt['metadata']['srcinfo'])
            if tree_manifest(rendered)!=receipt['tree']:
                raise ValueError('proposal differs from trusted typed rendering')
            verify_provenance(provenance,receipt['provenance'],lock,policy,watcher_id)
            oldlock=load(ROOT/'inputs'/f'{name}.json')
            allowed_ids={watcher.get('source_id'),*watcher.get('related_source_ids',[])}
            for source in lock['sources']:
                previous=next(s for s in oldlock['sources'] if s['id']==source['id'])
                if source!=previous and not source_is_mutable(next(s for s in policy['sources'] if s['id']==source['id'])) and watcher['kind']!='aur':
                    raise ValueError('watcher changed fixed auxiliary source')
                if source!=previous and source['id'] not in allowed_ids and watcher['kind']!='aur':
                    raise ValueError('watcher changed unrelated source')
                if source['kind']=='git' and source!=previous:
                    sources.materialize_sources({'schema':1,'version':lock['version'],'sources':[source]},work/('verify-'+source['id']))
                elif source['kind'] not in {'local','git'}:
                    sources.freeze_source(source)
                elif source['kind']=='local':
                    path=rendered/source['source']
                    if not path.resolve().is_relative_to(rendered.resolve()):
                        raise ValueError('local source escapes recipe')
                    for algorithm,value in source['checksums'].items():
                        if value!='SKIP' and sources.new_hash(algorithm,path.read_bytes()).hexdigest()!=value:
                            raise ValueError('typed local source checksum mismatch')
            aur_parent=None
            if watcher['kind']=='aur':
                aur_parent=retain_aur_history(name,watcher,actual,provenance['aur'],work)
            blobs=[]
            for file in rendered.rglob('*'):
                if file.is_symlink():
                    if not file.resolve(strict=False).is_relative_to(rendered.resolve()):
                        raise ValueError('rendered symlink escapes recipe')
                    data=os.readlink(file).encode();mode='120000'
                elif file.is_file():
                    data=file.read_bytes();mode='100755' if file.stat().st_mode&0o111 else '100644'
                elif file.is_dir():
                    continue
                else:
                    raise ValueError('unsupported rendered file')
                path=recipe_payload_path(file.relative_to(rendered).as_posix())
                blob=api(route('/git/blobs'),'POST',{'content':base64.b64encode(data).decode(),'encoding':'base64'})
                blobs.append({'path':path.as_posix(),'mode':mode,'type':'blob','sha':blob['sha']})
            recipe_tree=api(route('/git/trees'),'POST',{'tree':blobs})
            parents=[pins[name]]
            if aur_parent and aur_parent not in parents:
                parents.append(aur_parent)
            recipe_sha=None
            proposal_message = f'Update {name} via {watcher_id}\n\nArch-Source-Target: ' + recipe_state.digest({'lock': lock, 'provenance': receipt['provenance']})
            recipe_branch=branch
            recipe_tip=ref_head(recipe_branch)
            if recipe_tip!=retained_tip:
                raise ValueError('recipe proposal ref moved after ownership validation')
            previous_recipe=existing['head']['sha'] if existing else None
            reusable = previous_recipe if existing else recipe_tip
            if matches_commit(reusable, recipe_tree['sha'], parents, proposal_message):
                recipe_sha = reusable
            if recipe_sha is None:
                recipe_commit=api(route('/git/commits'),'POST',{'message':proposal_message,'tree':recipe_tree['sha'],'parents':parents,'author':{'name':'github-actions[bot]','email':'41898282+github-actions[bot]@users.noreply.github.com'}})
                recipe_sha=recipe_commit['sha']
            check_proposal_ref(recipe_tip,recipe_sha,previous_recipe,pins[name])
            if main_sha()!=base:
                raise BatchFailure('control base changed before proposal write')
            if ref_head('pkg/'+name)!=pins[name]:
                raise ValueError('recipe base changed before proposal write')
            current_pending = recipe_state.pending_build(name, snapshot=recipe_state.StateSnapshot())
            if current_pending != active:
                # A concurrent reservation or result changed the source-update decision.
                continue
            durable={**receipt,'repository':repository(),'proposal_origin':'watcher','watcher_ids':[watcher_id],'head_branch':recipe_branch,'recipe_head':recipe_sha,'recipe_base':pins[name],'recipe_tree':recipe_tree['sha']}
            retained=recipe_state.load_optional('proposal',recipe_sha)
            if retained is not None:
                if retained.get('proposal_origin')!='watcher' or retained['head_branch']!=recipe_branch:
                    raise ValueError('recipe object has human/adoption origin; refusing bot ownership')
                for key in ('repository','pkgbase','watcher_id','watcher_ids','recipe_base','recipe_head','recipe_tree','lock','provenance'):
                    if retained[key]!=durable[key]:
                        raise ValueError('immutable proposal source receipt differs')
                for key in ('tree','aur_conflicts'):
                    if key in retained and retained[key]!=durable[key]:
                        raise ValueError('immutable proposal payload receipt differs')
            else:
                recipe_state.save('proposal',recipe_sha,durable)
            sources.git('fetch','https://github.com/'+repository()+'.git',recipe_sha,cwd=ROOT)
            if recipe_tip!=recipe_sha:
                push_ref(ROOT,recipe_sha,recipe_branch,recipe_tip)
            recipe_state.attest('proposal',recipe_sha,retained or durable,recipe_sha)
            body=f'Native recipe proposal for {name}. Trusted control `{base}`; accepted recipe `{pins[name]}`; frozen recipe `{recipe_sha}`. Candidate checks independently verify exact sources and native metadata.'
            if existing:
                number=existing['number']
                if recipe_sha != existing['head']['sha']:
                    api(route('/pulls/'+str(number)),'PATCH',{'body':body})
            else:
                result=api(route('/pulls'),'POST',{'head':recipe_branch,'base':'pkg/'+name,'title':f'Update {name} ({watcher_id})','body':body})
                number=result['number']
            if existing is None or recipe_sha != existing['head']['sha']:
                dispatch(number)
    failures.finish()


def _recipe_failure_status(record):
    from tools import recipe_state
    if trusted_checkout_sha() == main_sha():
        pending = recipe_state.pending_build(record['pkgbase'], snapshot=recipe_state.StateSnapshot())
        if (pending is None or pending['request_id'] != record['request_id']
                or pending['head'] != record['head']):
            raise ValueError('failed build is no longer the exact current attempt')
        recipe_state.assert_recipe_identity(record)
        if recipe_state.pending_build(record['pkgbase'], snapshot=recipe_state.StateSnapshot()) != pending:
            raise ValueError('failed build attempt changed before status reporting')
    else:
        recipe_state.assert_failed_build_identity(record)
    status(record['head'], 'candidate-build', 'failure', 'Whole worker or durable result validation failed')


def cli():
    parser=argparse.ArgumentParser();sub=parser.add_subparsers(dest='command',required=True)
    p=sub.add_parser('extract');p.add_argument('--archive',required=True);p.add_argument('--directory',required=True);p.add_argument('--source-receipts',action='store_true')
    p=sub.add_parser('pack');p.add_argument('--archive',required=True);p.add_argument('--directory',required=True)
    for command in ('discover','write','bootstrap'):
        p=sub.add_parser(command);p.add_argument('--directory',required=True)
        if command != 'bootstrap':
            p.add_argument('--defer-package-failures', action='store_true')
    p=sub.add_parser('reconcile');p.add_argument('--pr',type=int)
    p.add_argument('--defer-package-failures', action='store_true')
    sub.add_parser('initialize-recipe-branches')
    p=sub.add_parser('migrate-existing');p.add_argument('--pr',type=int,default=3)
    p=sub.add_parser('prepare');p.add_argument('--pr',required=True);p.add_argument('--directory',required=True);p.add_argument('--retry',action='store_true')
    for command in ('validate-build','fail-build'):
        p=sub.add_parser(command);p.add_argument('--record',required=True)
        if command == 'validate-build':p.add_argument('--directory',required=True)
    p=sub.add_parser('finalize');p.add_argument('--pr',required=True);p.add_argument('--base',required=True);p.add_argument('--head',required=True);p.add_argument('--record',required=True);p.add_argument('--directory',required=True)
    args=parser.parse_args()
    try:
        if args.command=='pack':
            with tarfile.open(args.archive,'w') as archive:
                archive.add(args.directory,arcname='source-data')
        elif args.command=='extract':
            allowed=set(policy_at(ROOT))|{'receipts.json','bootstrap.json'} if args.source_receipts else {'recipes','bundle.json'}
            extract_tree(args.archive,args.directory,allowed,args.source_receipts)
        elif args.command=='bootstrap':bootstrap(args.directory)
        elif args.command=='discover':discover(args.directory)
        elif args.command=='write':write_proposals(args.directory)
        elif args.command=='prepare':prepare(args.pr,args.directory,retry=args.retry)
        elif args.command=='validate-build':validate_build(args.record,args.directory)
        elif args.command=='fail-build':
            record=load(args.record)
            if record.get('kind')=='recipe':
                _recipe_failure_status(record)
            else:
                pr_identity(record['pr_number'],record['base'],record['head'])
                source_status(record['pr_number'], record['base'], record['head'], 'failure')
        elif args.command=='reconcile':
            from tools.recipe_acceptance import reconcile
            print(json.dumps(reconcile(args.pr),sort_keys=True))
        elif args.command=='initialize-recipe-branches':
            print(json.dumps(initialize_recipe_branches(),sort_keys=True))
        elif args.command=='migrate-existing':
            from tools.recipe_acceptance import migrate_existing
            print(json.dumps(migrate_existing(args.pr),sort_keys=True))
        else:finalize(args.pr,args.base,args.head,args.record,args.directory)
        if args.command in {'reconcile', 'discover', 'write'}:
            report_failures([])
    except PackageErrors as error:
        report_failures(error.errors)
        if not getattr(args, 'defer_package_failures', False):
            raise SystemExit(2)


if __name__=='__main__':
    from tools.recipe_state import read_snapshot
    with read_snapshot():
        cli()
