import copy
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from tools import imports, recipe_acceptance, recipe_candidates, recipe_gate, recipe_state, sources, update


class PendingImports(unittest.TestCase):
    def setUp(self):
        work = Path.home()/'.local/state/arch-packages/import-tests'
        work.mkdir(parents=True, exist_ok=True)
        self.session = tempfile.TemporaryDirectory(prefix='fixture-', dir=work)
        self.addCleanup(self.session.cleanup)
        self.root = Path(self.session.name)
        self.origin = self.root/'origin'
        self.origin.mkdir()
        # An imported recipe would leave observable damage if evaluated.
        (self.origin/'PKGBUILD').write_text('pkgname=example\npkgver=1\npkgrel=1\ntouch "'+str(self.root/'EXECUTED')+'"\npackage() { false; }\n')
        (self.origin/'.SRCINFO').write_text('pkgbase = example\n\tpkgver = 1\n\tpkgrel = 1\n\tarch = x86_64\npkgname = example\n')
        manifest = recipe_gate.tree_manifest(self.origin)
        sources.git('init', self.origin)
        sources.git('add', '.', cwd=self.origin)
        sources.git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test', 'commit', '-m', 'original', cwd=self.origin)
        self.commit = sources.git('rev-parse', 'HEAD', cwd=self.origin)
        sources.git('tag', 'v1', cwd=self.origin)
        self.policy = {'pkgbase': 'example', 'native_verification': 'pending-github-native-probe', 'outputs': [{'name': 'example', 'arch': 'x86_64'}], 'automatic': {'version': {'assignment': 'pkgver'}, 'pkgrel': {'assignment': 'pkgrel'}}, 'sources': [{'id': 'patch', 'kind': 'local', 'mutable': False, 'source_template': 'fix.patch', 'checksum_algorithm': 'sha256', 'checksum_index': 0}]}
        self.item = {'pkgbase': 'example', 'policy': self.policy, 'origin': {'url': 'https://git.n3t.work/vith/arch-pkg-example.git', 'commit': self.commit, 'tree': sources.git('rev-parse', 'HEAD^{tree}', cwd=self.origin), 'manifest': manifest, 'pkgbase': 'example'}}
        self.lock = {'schema': 1, 'version': '1-2', 'sources': [{**dict.fromkeys(sources.FIELDS), 'id': 'patch', 'kind': 'local', 'source': 'fix.patch', 'checksums': {'sha256': hashlib.sha256(b'native patch').hexdigest()}}]}
        self.provenance = {'schema': 1, 'pkgbase': 'example', 'aur': None, 'watchers': [{'id': 'software-tag', 'kind': 'tag', 'source_id': 'patch', 'url': self.item['origin']['url'], 'tag_pattern': '^v([0-9]+)$', 'accepted_tag': 'v1', 'accepted_tag_object': self.commit, 'accepted_peeled_commit': self.commit}]}
        self.old, self.new = self.root/'old', self.root/'new'
        self.old.mkdir(); self.new.mkdir()
        environment = patch.dict('os.environ', {'GITHUB_REPOSITORY': 'owner/repo', 'GITHUB_RUN_ID': '11', 'GITHUB_RUN_ATTEMPT': '1'})
        environment.start(); self.addCleanup(environment.stop)
        (self.old/'.gitmodules').write_text('')
        (self.new/'.gitmodules').write_text('[submodule "recipes/example"]\npath = recipes/example\nurl = https://github.com/owner/repo.git\nbranch = pkg/example\n')
        update.dump(self.old/'packages.json', {'schema': 1, 'packages': []})
        update.dump(self.new/'packages.json', {'schema': 1, 'packages': [], 'imports': [self.item]})
        shutil.copytree(self.origin, self.new/'recipes'/'example', ignore=shutil.ignore_patterns('.git'))
        update.dump(self.new/'inputs'/'example.json', self.lock)
        update.dump(self.new/'upstream'/'example.json', self.provenance)
        actual_git = sources.git
        def fixture_git(*args, **kwargs):
            arguments = list(args)
            for index, arg in enumerate(arguments):
                if arg == self.item['origin']['url']:
                    arguments[index] = self.origin.as_uri()
            return actual_git(*arguments, **kwargs)
        patched = patch.object(sources, 'git', side_effect=fixture_git)
        patched.start(); self.addCleanup(patched.stop)

    def admit(self):
        return imports.validate_admission(self.old, self.new, {}, {'example': self.commit}, self.root/'proof')

    def test_authentic_admission_is_nonexecutable_and_activation_is_exact_once(self):
        self.assertEqual(self.admit(), ['example'])
        self.assertFalse((self.root/'EXECUTED').exists())
        self.assertEqual(update.policy_at(self.new), {})
        value = imports.registry(self.new)[0]
        activated = imports.activate(value, self.item)
        self.assertEqual(activated['packages'], [self.policy])
        self.assertEqual(activated['imports'], [])
        self.assertEqual(value['packages'], [])
        with self.assertRaises(ValueError):
            imports.activate(activated, self.item)
        self.assertFalse((self.root/'proof'/'example'/'origin.git'/'FETCH_HEAD').exists())

    def test_exact_static_import_admission_selects_zero_package_workers(self):
        repo = Path(update.__file__).parents[1]
        for root in (self.old, self.new):
            harness_files = {'tools/build.sh', 'tools/native.py', 'tools/sources.py',
                             'tools/recipe_gate.py', 'tools/github_api.py',
                             'tools/dependency_repo.py', 'keys/arch-packages.asc', 'keys/chaotic-aur.asc'}
            for filename in set(recipe_state.CONTROLS) | harness_files:
                target = root/filename
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(repo/filename, target)
            (root/'build-image.txt').write_text('ghcr.io/archlinux/archlinux@sha256:'+'f'*64)
        def checkout(sha, destination, pins, selected=None):
            origin = self.old if sha == 'a'*40 else self.new
            shutil.copytree(origin, destination)
            pins.update({} if sha == 'a'*40 else {'example': self.commit})
            return destination
        git = sources.git
        def controller_git(*args, **kwargs):
            if args == ('rev-parse', 'HEAD') and kwargs.get('cwd') == self.old:
                return 'a'*40
            return git(*args, **kwargs)
        pr = {'base': {'ref': 'main'}, 'head': {'repo': {'full_name': 'owner/repo'}}}
        with patch.object(update, 'ROOT', self.old), patch.object(sources, 'git', side_effect=controller_git), patch.object(update, 'api', return_value=pr), patch.object(update, 'pr_identity', return_value=(pr, 'a'*40, 'b'*40)), patch.object(update, 'checkout_data', side_effect=checkout), patch.object(update, 'status'), patch.object(recipe_acceptance, 'validate_bookkeeping', return_value=None):
            record = update.prepare(1, self.root/'candidate')
            self.assertEqual(record['packages'], [])
            (self.new/'tools'/'untrusted.py').write_text('raise RuntimeError()')
            with self.assertRaises(ValueError):
                update.prepare(1, self.root/'unrelated-executable')
        self.assertFalse((self.root/'EXECUTED').exists())

    def test_never_built_pending_import_can_be_withdrawn_completely(self):
        self.assertEqual(self.admit(), ['example'])
        withdrawn = self.root/'withdrawn'
        def fresh():
            shutil.rmtree(withdrawn, ignore_errors=True)
            shutil.copytree(self.old, withdrawn)
            update.dump(withdrawn/'packages.json', {'schema': 1, 'packages': [], 'imports': []})
        def withdraw():
            return imports.validate_admission(self.new, withdrawn, {'example': self.commit}, {}, self.root/'withdrawal')
        fresh()
        self.assertEqual(withdraw(), [])
        self.assertFalse((self.root/'EXECUTED').exists())
        leftovers = (('inputs/example.json', lambda path: update.dump(path, self.lock)),
                     ('upstream/example.json', lambda path: update.dump(path, self.provenance)),
                     ('recipes/example', lambda path: shutil.copytree(self.origin, path, ignore=shutil.ignore_patterns('.git'))),
                     ('.gitmodules', lambda path: shutil.copyfile(self.new/'.gitmodules', path)))
        for relative, restore in leftovers:
            with self.subTest(retained=relative):
                fresh()
                path = withdrawn/relative
                path.parent.mkdir(parents=True, exist_ok=True)
                if path.is_file():
                    path.unlink()
                restore(path)
                with self.assertRaises(ValueError):
                    withdraw()
        fresh()
        (withdrawn/'tools').mkdir()
        (withdrawn/'tools'/'untrusted.py').write_text('raise RuntimeError()')
        with self.assertRaisesRegex(ValueError, 'non-metadata'):
            withdraw()

    def test_mismatched_module_identity_is_not_metadata_admission(self):
        (self.new/'.gitmodules').write_text('[submodule "recipes/example"]\npath = recipes/example\nurl = https://github.com/other/repo.git\nbranch = pkg/example\n')
        with self.assertRaises(ValueError):
            self.admit()

    def test_native_b2_pending_checksum_preserves_upstream_algorithm(self):
        self.policy['sources'][0]['checksum_algorithm'] = 'b2'
        self.lock['sources'][0]['checksums'] = {'b2': hashlib.blake2b(b'native patch').hexdigest()}
        update.dump(self.new/'packages.json', {'schema': 1, 'packages': [], 'imports': [self.item]})
        update.dump(self.new/'inputs'/'example.json', self.lock)
        self.assertEqual(self.admit(), ['example'])
        self.assertFalse((self.root/'EXECUTED').exists())

    def test_source_identity_preserves_case_without_allowing_workspace_escape(self):
        identity = 'example-Cargo.lock'
        self.policy['sources'][0]['id'] = identity
        self.lock['sources'][0]['id'] = identity
        self.provenance['watchers'][0]['source_id'] = identity
        update.dump(self.new/'packages.json', {'schema': 1, 'packages': [], 'imports': [self.item]})
        update.dump(self.new/'inputs'/'example.json', self.lock)
        update.dump(self.new/'upstream'/'example.json', self.provenance)
        self.assertEqual(self.admit(), ['example'])
        self.assertEqual(imports.policies(self.new)['example']['sources'][0]['id'], identity)
        self.assertFalse((self.root/'EXECUTED').exists())
        shutil.rmtree(self.root/'proof')
        self.policy['sources'][0]['id'] = '../escaped'
        self.lock['sources'][0]['id'] = '../escaped'
        self.provenance['watchers'][0]['source_id'] = '../escaped'
        update.dump(self.new/'packages.json', {'schema': 1, 'packages': [], 'imports': [self.item]})
        update.dump(self.new/'inputs'/'example.json', self.lock)
        update.dump(self.new/'upstream'/'example.json', self.provenance)
        with self.assertRaises(ValueError):
            self.admit()
        self.assertFalse((self.root/'escaped').exists())

    def test_release_admission_authenticates_related_archive_bytes_without_asset_claims(self):
        runtime, license_data = b'original runtime release', b'original tag-bound license'
        runtime_url = 'https://github.com/example/project/releases/download/v1/runtime.tar.gz'
        license_url = 'https://example.test/project/v1/LICENSE'
        primary = {**dict.fromkeys(sources.FIELDS), 'id': 'runtime', 'kind': 'release',
                   'source': 'runtime.tar.gz::'+runtime_url, 'url': runtime_url,
                   'release_id': 10, 'asset_id': 20,
                   'checksums': {'sha256': hashlib.sha256(runtime).hexdigest()}}
        related = {**dict.fromkeys(sources.FIELDS), 'id': 'LICENSE', 'kind': 'archive',
                   'source': 'LICENSE::'+license_url, 'url': license_url,
                   'checksums': {'sha256': hashlib.sha256(license_data).hexdigest()}}
        self.lock['sources'] = [primary, related]
        self.policy['sources'] = [
            {'id': 'runtime', 'kind': 'release', 'mutable': True,
             'source_template': 'runtime.tar.gz::https://github.com/example/project/releases/download/v{version}/runtime.tar.gz',
             'url_template': 'https://github.com/example/project/releases/download/v{version}/runtime.tar.gz',
             'checksum_algorithm': 'sha256', 'checksum_index': 0},
            {'id': 'LICENSE', 'kind': 'archive', 'mutable': True,
             'source_template': 'LICENSE::https://example.test/project/v{version}/LICENSE',
             'url_template': 'https://example.test/project/v{version}/LICENSE',
             'checksum_algorithm': 'sha256', 'checksum_index': 1}]
        watcher = self.provenance['watchers'][0]
        watcher.update(kind='release', repository='example/project', source_id='runtime',
                       related_source_ids=['LICENSE'], release_id=10, asset_id=20,
                       asset_templates={'runtime': 'runtime.tar.gz'})
        release = {'id': 10, 'draft': False, 'prerelease': False,
                   'assets': [{'id': 20, 'name': 'runtime.tar.gz', 'browser_download_url': runtime_url}]}
        def fetch(url, *args, **kwargs):
            if url == 'https://api.github.com/repos/example/project/releases/tags/v1':
                return json.dumps(release).encode()
            if url == runtime_url:
                return runtime
            if url == license_url:
                return license_data
            self.fail('unexpected source request: '+url)
        def save():
            update.dump(self.new/'packages.json', {'schema': 1, 'packages': [], 'imports': [self.item]})
            update.dump(self.new/'inputs'/'example.json', self.lock)
            update.dump(self.new/'upstream'/'example.json', self.provenance)
        save()
        with patch.object(sources, 'fetch', side_effect=fetch):
            self.assertEqual(self.admit(), ['example'])
            self.assertFalse((self.root/'EXECUTED').exists())
            shutil.rmtree(self.root/'proof')
            related['checksums']['sha256'] = '0'*64
            save()
            with self.assertRaises(ValueError):
                self.admit()
            shutil.rmtree(self.root/'proof')
            related['checksums']['sha256'] = hashlib.sha256(license_data).hexdigest()
            primary['asset_id'] = 999
            save()
            with self.assertRaises(ValueError):
                self.admit()

    def test_false_origin_tree_and_manifest_fail_without_execution(self):
        for field, bad in [('tree', '0'*40), ('manifest', [{'path': 'PKGBUILD', 'mode': '100644', 'kind': 'file', 'sha256': '0'*64}])]:
            with self.subTest(field=field):
                item = copy.deepcopy(self.item); item['origin'][field] = bad
                with self.assertRaises(ValueError):
                    imports.authenticate(item, self.root/field)
        self.assertFalse((self.root/'EXECUTED').exists())

    def test_wrong_public_origin_and_duplicate_active_identity_are_rejected(self):
        for url in ['https://git.n3t.work/other/arch-pkg-example.git', 'https://git.n3t.work/vith/arch-pkg-example.git?x=1', 'https://git.n3t.work/vith/arch-pkg-other.git',
                    'https://github.com/other/repo.git', 'https://github.com/owner/repo', 'https://github.com/owner/repo.git?x=1']:
            item = copy.deepcopy(self.item); item['origin']['url'] = url
            update.dump(self.new/'packages.json', {'schema': 1, 'packages': [], 'imports': [item]})
            with self.assertRaises(ValueError):
                imports.registry(self.new)
        update.dump(self.new/'packages.json', {'schema': 1, 'packages': [self.policy], 'imports': [self.item]})
        with self.assertRaises(ValueError):
            imports.registry(self.new)

    def stage_direct_aur(self, *, mirror=False):
        (self.origin/'fix.patch').write_bytes(b'native patch')
        checksum = hashlib.sha256(b'native patch').hexdigest()
        (self.origin/'.SRCINFO').write_text(
            'pkgbase = example\n\tpkgver = 1\n\tpkgrel = 1\n\tarch = x86_64\n'
            '\tsource = fix.patch\n\tsha256sums = '+checksum+'\npkgname = example\n')
        sources.git('add', '.', cwd=self.origin)
        sources.git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test',
                    'commit', '-m', 'canonical AUR recipe', cwd=self.origin)
        self.commit = sources.git('rev-parse', 'HEAD', cwd=self.origin)
        self.aur_ref = 'refs/heads/example' if mirror else 'refs/heads/master'
        sources.git('update-ref', self.aur_ref, self.commit, cwd=self.origin)
        self.item['origin'].update(
            url='https://github.com/archlinux/aur.git' if mirror else 'https://aur.archlinux.org/example.git',
            commit=self.commit, tree=sources.git('rev-parse', 'HEAD^{tree}', cwd=self.origin))
        self.policy['authority'] = 'aur'
        self.lock['version'] = '1-1'
        identity = {'url': self.item['origin']['url'], 'package': 'example',
                    'ref': self.aur_ref, 'commit': self.commit}
        self.provenance = {
            'schema': 1, 'pkgbase': 'example', 'aur': identity,
            'watchers': [{'id': 'aur-recipe', 'kind': 'aur',
                          **{k: v for k, v in identity.items() if k != 'commit'},
                          'baseline_commit': self.commit, 'mode': 'authoritative-import'}]}
        shutil.rmtree(self.new/'recipes'/'example')
        shutil.copytree(self.origin, self.new/'recipes'/'example',
                        ignore=shutil.ignore_patterns('.git'))
        self.item['origin']['manifest'] = recipe_gate.tree_manifest(self.new/'recipes'/'example')
        self.save_direct_aur()

    def save_direct_aur(self):
        update.dump(self.new/'packages.json', {'schema': 1, 'packages': [], 'imports': [self.item]})
        update.dump(self.new/'inputs'/'example.json', self.lock)
        update.dump(self.new/'upstream'/'example.json', self.provenance)

    def test_direct_canonical_aur_admission_is_pending_and_nonexecutable(self):
        self.stage_direct_aur()
        self.assertEqual(self.admit(), ['example'])
        self.assertEqual(update.policy_at(self.new), {})
        self.assertFalse((self.root/'EXECUTED').exists())
        self.assertFalse((self.root/'proof'/'example'/'origin.git'/'FETCH_HEAD').exists())

    def stage_branch_watcher(self, authority='maintained'):
        self.stage_direct_aur()
        upstream = self.root/'upstream'
        sources.git('init', upstream)
        (upstream/'file').write_text('code')
        sources.git('add', '.', cwd=upstream)
        sources.git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test',
                    'commit', '-m', 'code', cwd=upstream)
        sources.git('branch', '-M', 'mana-2.12', cwd=upstream)
        url = str(upstream)
        definition = {'id': 'code', 'kind': 'git', 'native_source_index': 1,
                      'source_template': 'git+'+url, 'url_template': url, 'default_ref': 'refs/heads/mana-2.12',
                      'checksum_algorithm': 'sha256', 'checksum_index': 1}
        self.policy['authority'] = authority
        self.policy['sources'].append(definition)
        with patch.object(sources, 'public_url', lambda value: value):
            frozen = sources.freeze_source({**dict.fromkeys(sources.FIELDS), 'id': 'code', 'kind': 'git',
                                            'source': 'git+'+url, 'url': url, 'ref': 'refs/heads/mana-2.12',
                                            'checksums': {'sha256': 'SKIP'}, 'work_dir': str(self.root/'code-freeze')})
        self.lock['sources'].append(frozen)
        self.watcher = {'id': 'code-branch', 'kind': 'git', 'source_id': 'code', 'url': url, 'ref': 'refs/heads/mana-2.12'}
        self.provenance['watchers'].append(self.watcher)
        self.save_direct_aur()

    def test_maintained_aur_import_may_also_follow_its_native_source_branch(self):
        self.stage_branch_watcher()
        def admit(label):
            return imports.validate_admission(self.old, self.new, {}, {'example': self.commit}, self.root/('proof-'+label))
        with patch.object(sources, 'public_url', lambda value: value):
            self.assertEqual(admit('accepted'), ['example'])
            for label, replacement in (('other-branch', {'ref': 'refs/heads/other'}), ('second-aur', {'kind': 'aur'})):
                with self.subTest(replacement=replacement):
                    self.provenance['watchers'][-1] = {**self.watcher, **replacement}
                    self.save_direct_aur()
                    with self.assertRaises(ValueError):
                        admit(label)

    def test_stock_aur_import_cannot_add_a_branch_watcher(self):
        self.stage_branch_watcher(authority='aur')
        with patch.object(sources, 'public_url', lambda value: value), \
                self.assertRaisesRegex(ValueError, 'AUR recipe authority'):
            self.admit()

    def test_official_aur_mirror_admission_authenticates_package_branch(self):
        self.stage_direct_aur(mirror=True)
        self.assertEqual(self.admit(), ['example'])
        self.assertFalse((self.root/'EXECUTED').exists())

    def test_direct_aur_origin_must_belong_to_its_package_branch(self):
        self.stage_direct_aur(mirror=True)
        sources.git('update-ref', 'refs/heads/another-package', self.commit, cwd=self.origin)
        unrelated = sources.git(
            '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test',
            'commit-tree', self.item['origin']['tree'], '-m', 'independent package history',
            cwd=self.origin)
        sources.git('update-ref', self.aur_ref, unrelated, cwd=self.origin)
        with self.assertRaises(ValueError):
            imports.authenticate(self.item, self.root/'wrong-branch')
        self.assertFalse((self.root/'EXECUTED').exists())

    def stage_repository_recipe(self):
        url = 'https://github.com/owner/repo.git'
        self.item['origin']['url'] = url
        self.provenance['watchers'][0]['url'] = url
        sources.git('update-ref', 'refs/heads/pkg/example', self.commit, cwd=self.origin)
        update.dump(self.new/'packages.json', {'schema': 1, 'packages': [], 'imports': [self.item]})
        update.dump(self.new/'upstream'/'example.json', self.provenance)

    def test_repository_recipe_admission_is_maintained_pending_and_nonexecutable(self):
        self.stage_repository_recipe()
        self.assertEqual(self.admit(), ['example'])
        self.assertEqual(update.policy_at(self.new), {})
        self.assertFalse((self.root/'EXECUTED').exists())

    def test_repository_recipe_origin_must_belong_to_its_recipe_branch(self):
        self.stage_repository_recipe()
        unrelated = sources.git(
            '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test',
            'commit-tree', self.item['origin']['tree'], '-m', 'independent recipe history',
            cwd=self.origin)
        sources.git('update-ref', 'refs/heads/pkg/example', unrelated, cwd=self.origin)
        sources.git('update-ref', 'refs/heads/pkg/other', self.commit, cwd=self.origin)
        with self.assertRaises(ValueError):
            imports.authenticate(self.item, self.root/'wrong-branch')
        self.assertFalse((self.root/'EXECUTED').exists())

    def test_direct_aur_initial_baseline_cannot_select_a_different_valid_commit(self):
        self.stage_direct_aur()
        sources.git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test',
                    'commit', '--allow-empty', '-m', 'later identical AUR tree', cwd=self.origin)
        later = sources.git('rev-parse', 'HEAD', cwd=self.origin)
        sources.git('update-ref', self.aur_ref, later, cwd=self.origin)
        self.provenance['aur']['commit'] = later
        self.provenance['watchers'][0]['baseline_commit'] = later
        self.save_direct_aur()
        with self.assertRaises(ValueError):
            self.admit()

    def test_direct_aur_pending_revision_cannot_retarget_another_canonical_package(self):
        self.stage_direct_aur(mirror=True)
        shutil.rmtree(self.old)
        shutil.copytree(self.new, self.old)
        metadata = (self.origin/'.SRCINFO').read_text().replace('pkgbase = example', 'pkgbase = other')
        (self.origin/'.SRCINFO').write_text(metadata)
        sources.git('add', '.', cwd=self.origin)
        sources.git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test',
                    'commit', '-m', 'another pkgbase producing the same output', cwd=self.origin)
        other = sources.git('rev-parse', 'HEAD', cwd=self.origin)
        sources.git('update-ref', 'refs/heads/other', other, cwd=self.origin)
        self.provenance['aur'].update(package='other', ref='refs/heads/other', commit=other)
        self.provenance['watchers'][0].update(
            package='other', ref='refs/heads/other', baseline_commit=other)
        self.save_direct_aur()
        with self.assertRaises(ValueError):
            imports.validate_admission(
                self.old, self.new, {'example': self.commit}, {'example': self.commit},
                self.root/'retargeted-proof')

    def test_direct_aur_pending_revision_keeps_origin_and_can_advance_baseline(self):
        self.stage_direct_aur()
        shutil.rmtree(self.old)
        shutil.copytree(self.new, self.old)
        metadata = (self.origin/'.SRCINFO').read_text().replace('arch = x86_64', 'arch = any')
        (self.origin/'.SRCINFO').write_text(metadata)
        sources.git('add', '.', cwd=self.origin)
        sources.git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test',
                    'commit', '-m', 'AUR architecture correction', cwd=self.origin)
        later = sources.git('rev-parse', 'HEAD', cwd=self.origin)
        sources.git('update-ref', self.aur_ref, later, cwd=self.origin)
        self.policy['outputs'][0]['arch'] = 'any'
        self.provenance['aur']['commit'] = later
        self.provenance['watchers'][0]['baseline_commit'] = later
        self.save_direct_aur()
        self.assertEqual(imports.validate_admission(
            self.old, self.new, {'example': self.commit}, {'example': self.commit},
            self.root/'proof'), ['example'])
        self.assertEqual(imports.registry(self.new)[2]['example']['origin'],
                         imports.registry(self.old)[2]['example']['origin'])
        self.assertEqual(update.policy_at(self.new), {})
        self.assertFalse((self.root/'EXECUTED').exists())

    def test_direct_aur_nested_gitlinks_cannot_disappear_during_archiving(self):
        self.stage_direct_aur()
        sources.git('update-index', '--add', '--cacheinfo', '160000', self.commit,
                    'nested-recipe', cwd=self.origin)
        sources.git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test',
                    'commit', '-m', 'canonical tree with nested gitlink', cwd=self.origin)
        self.item['origin']['commit'] = sources.git('rev-parse', 'HEAD', cwd=self.origin)
        self.item['origin']['tree'] = sources.git('rev-parse', 'HEAD^{tree}', cwd=self.origin)
        with self.assertRaises(ValueError):
            imports.authenticate(self.item, self.root/'nested-gitlink')
        self.assertFalse((self.root/'EXECUTED').exists())

    def test_admission_rejects_tooling_and_missing_registration(self):
        (self.new/'tools').mkdir(); (self.new/'tools'/'evil.py').write_text('raise RuntimeError()\n')
        with self.assertRaises(ValueError):
            self.admit()
        shutil.rmtree(self.new/'tools')
        with self.assertRaises(ValueError):
            imports.validate_admission(self.old, self.new, {}, {}, self.root/'proof')

    def stage_maintained_revision(self):
        self.policy['authority'] = 'maintained'
        self.policy['sources'] = [{
            'id': 'software', 'kind': 'git', 'mutable': True,
            'source_template': 'git+'+self.item['origin']['url']+'#branch=master',
            'url_template': self.item['origin']['url'],
            'checksum_algorithm': 'sha256', 'checksum_index': 0}]
        self.lock['sources'] = [{
            **dict.fromkeys(sources.FIELDS), 'id': 'software', 'kind': 'git',
            'source': self.policy['sources'][0]['source_template'],
            'url': self.item['origin']['url'], 'ref': 'refs/heads/master',
            'commit': self.commit, 'checksums': {'sha256': 'SKIP'},
            'git_context': {'object_format': 'sha1', 'version_tag': None}}]
        self.provenance['watchers'] = [{
            'id': 'software-branch', 'kind': 'git', 'source_id': 'software',
            'url': self.item['origin']['url'], 'ref': 'refs/heads/master'}]
        sources.git('branch', '-M', 'master', cwd=self.origin)
        for root in (self.old, self.new):
            update.dump(root/'packages.json', {'schema': 1, 'packages': [], 'imports': [self.item]})
            update.dump(root/'inputs'/'example.json', self.lock)
            update.dump(root/'upstream'/'example.json', self.provenance)
        shutil.copyfile(self.new/'.gitmodules', self.old/'.gitmodules')
        shutil.copytree(self.new/'recipes', self.old/'recipes')
        (self.origin/'next').write_text('new source revision')
        sources.git('add', 'next', cwd=self.origin)
        sources.git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test',
                    'commit', '-m', 'next', cwd=self.origin)
        self.lock['sources'][0]['commit'] = sources.git('rev-parse', 'HEAD', cwd=self.origin)
        self.lock['version'] = '2-1'
        update.dump(self.new/'inputs'/'example.json', self.lock)

    def revise(self):
        work = self.root/('revision-proof-'+str(len(list(self.root.glob('revision-proof-*')))))
        return imports.validate_admission(self.old, self.new, {'example': self.commit},
                                          {'example': self.commit}, work)

    def test_maintained_git_revision_preserves_registered_identity_without_execution(self):
        self.stage_maintained_revision()
        self.assertEqual(self.revise(), ['example'])
        self.assertEqual(update.policy_at(self.new), {})
        self.assertFalse((self.root/'EXECUTED').exists())

    def test_maintained_refresh_binds_mutability_by_source_id_not_policy_order(self):
        self.stage_maintained_revision()
        fixed_definition = {'id': 'patch', 'kind': 'local', 'mutable': False,
                            'source_template': 'fix.patch',
                            'checksum_algorithm': 'sha256', 'checksum_index': 1}
        fixed_source = {**dict.fromkeys(sources.FIELDS), 'id': 'patch', 'kind': 'local',
                        'source': 'fix.patch',
                        'checksums': {'sha256': hashlib.sha256(b'native patch').hexdigest()}}
        for root in (self.old, self.new):
            registry = update.load(root/'packages.json')
            registry['imports'][0]['policy']['sources'].insert(0, fixed_definition)
            lock = update.load(root/'inputs'/'example.json')
            lock['sources'].append(fixed_source)
            update.dump(root/'packages.json', registry)
            update.dump(root/'inputs'/'example.json', lock)
        self.assertEqual(self.revise(), ['example'])
        changed = update.load(self.new/'inputs'/'example.json')
        changed['sources'][1]['checksums']['sha256'] = '0'*64
        update.dump(self.new/'inputs'/'example.json', changed)
        with self.assertRaises(ValueError):
            self.revise()

    def test_maintained_refresh_preserves_native_index_mutability(self):
        self.stage_maintained_revision()
        for root in (self.old, self.new):
            registry = update.load(root/'packages.json')
            definition = registry['imports'][0]['policy']['sources'][0]
            del definition['mutable']
            definition['native_source_index'] = 0
            update.dump(root/'packages.json', registry)
        self.assertEqual(self.revise(), ['example'])

    def test_maintained_tag_revision_allows_only_bound_metadata_movement(self):
        self.stage_maintained_revision()
        sources.git('tag', 'v2', cwd=self.origin)
        self.policy['sources'][0]['source_template'] = 'git+'+self.item['origin']['url']+'#tag=v{version}'
        for root, tag in ((self.old, 'v1'), (self.new, 'v2')):
            lock = update.load(root/'inputs'/'example.json')
            source = lock['sources'][0]
            source.update(source='git+'+self.item['origin']['url']+'#tag='+tag,
                          ref='refs/tags/'+tag, tag_object=source['commit'],
                          peeled_commit=source['commit'])
            lock['version'] = tag[1:]+'-1'
            watcher = {'id': 'software-tag', 'kind': 'tag', 'source_id': 'software',
                       'url': self.item['origin']['url'], 'tag_pattern': '^v([0-9]+)$',
                       'accepted_tag': tag, 'accepted_tag_object': source['commit'],
                       'accepted_peeled_commit': source['commit']}
            update.dump(root/'packages.json', {'schema': 1, 'packages': [], 'imports': [self.item]})
            update.dump(root/'inputs'/'example.json', lock)
            update.dump(root/'upstream'/'example.json', {**self.provenance, 'watchers': [watcher]})
        changed = update.load(self.new/'packages.json')
        changed['imports'][0]['policy']['automatic']['version']['literal_assignment'] = 'pkgver=2'
        original = update.load(self.old/'packages.json')
        original['imports'][0]['policy']['automatic']['version']['literal_assignment'] = 'pkgver=1'
        update.dump(self.old/'packages.json', original)
        update.dump(self.new/'packages.json', changed)
        self.assertEqual(self.revise(), ['example'])
        changed['imports'][0]['policy']['automatic']['version']['assignment'] = 'other'
        update.dump(self.new/'packages.json', changed)
        with self.assertRaises(ValueError):
            self.revise()

    def test_intended_download_page_watcher_binds_enrolled_archive_version(self):
        url = 'https://vendor.example/files/tool-4.4.7.tar.gz'
        data = b'vendor archive'
        policy = {**self.policy, 'sources': [{'id': 'archive', 'kind': 'archive', 'mutable': True,
                                              'source_template': 'https://vendor.example/files/tool-{version}.tar.gz',
                                              'url_template': 'https://vendor.example/files/tool-{version}.tar.gz',
                                              'checksum_algorithm': 'sha256', 'checksum_index': 0}]}
        lock = {'schema': 1, 'version': '4.4.7-2', 'sources': [{**dict.fromkeys(sources.FIELDS), 'id': 'archive', 'kind': 'archive',
                                                               'source': url, 'url': url,
                                                               'checksums': {'sha256': hashlib.sha256(data).hexdigest()}}]}
        watcher = {'id': 'download-page', 'kind': 'page', 'url': 'https://vendor.example/download/v4', 'source_id': 'archive',
                   'version_pattern': r'tool-(4\.[0-9.]+)\.rpm', 'accepted_version': '4.4.7'}
        provenance = {'schema': 1, 'pkgbase': 'example', 'aur': None, 'watchers': [watcher]}
        served = {url: data}
        with patch.object(sources, 'fetch', side_effect=lambda value, *args, **kwargs: served[value]):
            imports.validate_intended('example', policy, lock, provenance, self.root/'page-work')
            for field, value in (('accepted_version', '4.4.8'), ('source_id', 'patch'), ('version_pattern', 'tool-4.rpm')):
                with self.subTest(field=field), self.assertRaises(ValueError):
                    imports.validate_intended('example', policy, lock, {**provenance, 'watchers': [{**watcher, field: value}]},
                                              self.root/('page-'+field))
            served[url] = b'replaced archive'
            with self.assertRaisesRegex(ValueError, 'checksum mismatch'):
                imports.validate_intended('example', policy, lock, provenance, self.root/'page-replaced')

    def test_maintained_revision_rejects_source_and_watcher_substitution(self):
        self.stage_maintained_revision()
        baseline = copy.deepcopy(self.provenance)
        item = copy.deepcopy(self.item)
        for change in ('source-url', 'watcher-url', 'watcher-ref', 'watcher-source',
                       'authority', 'duplicate-watcher'):
            with self.subTest(change=change):
                changed, provenance = copy.deepcopy(item), copy.deepcopy(baseline)
                if change == 'source-url':
                    changed['policy']['sources'][0]['url_template'] = 'https://example.test/other.git'
                elif change == 'authority':
                    changed['policy']['authority'] = 'aur'
                elif change == 'duplicate-watcher':
                    provenance['watchers'].append({**provenance['watchers'][0], 'id': 'duplicate'})
                else:
                    key = {'watcher-url': 'url', 'watcher-ref': 'ref', 'watcher-source': 'source_id'}[change]
                    provenance['watchers'][0][key] = 'https://example.test/other.git' if key == 'url' else 'other'
                update.dump(self.new/'packages.json', {'schema': 1, 'packages': [], 'imports': [changed]})
                update.dump(self.new/'upstream'/'example.json', provenance)
                with self.assertRaises(ValueError):
                    self.revise()
        self.assertFalse((self.root/'EXECUTED').exists())

    def stage_aur_revision(self):
        shutil.rmtree(self.old); shutil.copytree(self.new, self.old)
        aur = self.root/'aur'; aur.mkdir()
        (aur/'PKGBUILD').write_text('pkgname=example\npkgver=1\npkgrel=2\ntouch "'+str(self.root/'AUR_EXECUTED')+'"\n')
        (aur/'fix.patch').write_bytes(b'native patch')
        checksum = hashlib.sha512(b'native patch').hexdigest()
        (aur/'.SRCINFO').write_text('pkgbase = example\n\tpkgver = 1\n\tpkgrel = 2\n\tarch = any\n\tsource = fix.patch\n\tsha512sums = '+checksum+'\npkgname = example\n')
        sources.git('init', aur)
        sources.git('add', '.', cwd=aur)
        sources.git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test', 'commit', '-m', 'upstream', cwd=aur)
        commit = sources.git('rev-parse', 'HEAD', cwd=aur)
        sources.git('branch', 'example', 'HEAD', cwd=aur)
        changed = copy.deepcopy(self.item)
        changed['policy']['authority'] = 'aur'
        changed['policy']['outputs'][0]['arch'] = 'any'
        changed['policy']['sources'][0]['checksum_algorithm'] = 'sha512'
        lock = copy.deepcopy(self.lock)
        lock['sources'][0]['checksums'] = {'sha512': checksum}
        identity = {'url': 'https://github.com/archlinux/aur.git', 'package': 'example', 'ref': 'refs/heads/example', 'commit': commit}
        provenance = {'schema': 1, 'pkgbase': 'example', 'aur': identity,
                      'watchers': [{'id': 'aur-recipe', 'kind': 'aur',
                                    **{k: v for k, v in identity.items() if k != 'commit'},
                                    'baseline_commit': commit, 'mode': 'authoritative-import'}]}
        update.dump(self.old/'upstream'/'example.json', provenance)
        update.dump(self.new/'packages.json', {'schema': 1, 'packages': [], 'imports': [changed]})
        update.dump(self.new/'inputs'/'example.json', lock)
        update.dump(self.new/'upstream'/'example.json', provenance)
        git = sources.git
        def aur_git(*args, **kwargs):
            return git(*(aur.as_uri() if a == identity['url'] else a for a in args), **kwargs)
        mapped = patch.object(sources, 'git', side_effect=aur_git)
        mapped.start(); self.addCleanup(mapped.stop)

    def test_pending_aur_revision_preserves_origin_and_does_not_activate_or_execute(self):
        self.stage_aur_revision()
        result = imports.validate_admission(self.old, self.new, {'example': self.commit}, {'example': self.commit}, self.root/'proof')
        self.assertEqual(result, ['example'])
        self.assertEqual(imports.registry(self.new)[2]['example']['origin'], self.item['origin'])
        self.assertEqual(update.policy_at(self.new), {})
        self.assertFalse((self.root/'EXECUTED').exists())
        self.assertFalse((self.root/'AUR_EXECUTED').exists())

    def test_pending_aur_revision_cannot_replace_origin_pin_or_unrelated_code(self):
        for change in ('origin', 'pin', 'code', 'accepted'):
            with self.subTest(change=change):
                if not (self.root/'aur').exists():
                    self.stage_aur_revision()
                value = imports.registry(self.new)[0]
                pins = {'example': self.commit}
                if change == 'origin':
                    value['imports'][0]['origin']['commit'] = '0'*40
                elif change == 'pin':
                    pins['example'] = '0'*40
                elif change == 'code':
                    (self.new/'tools').mkdir()
                    (self.new/'tools'/'untrusted.py').write_text('raise RuntimeError()')
                else:
                    value['packages'] = [{'pkgbase': 'other'}]
                update.dump(self.new/'packages.json', value)
                with self.assertRaises(ValueError):
                    imports.validate_admission(self.old, self.new, {'example': self.commit}, pins, self.root/('proof-'+change))
                value['imports'][0]['origin'] = copy.deepcopy(self.item['origin'])
                value['packages'] = []
                update.dump(self.new/'packages.json', value)
                if (self.new/'tools').exists():
                    shutil.rmtree(self.new/'tools')

    def test_pending_aur_revision_requires_authentic_canonical_baseline(self):
        self.stage_aur_revision()
        original = update.load(self.new/'upstream'/'example.json')
        for change in ('missing', 'foreign', 'wrong-commit', 'wrong-baseline'):
            with self.subTest(change=change):
                provenance = copy.deepcopy(original)
                if change == 'missing':
                    provenance['aur'] = None
                    provenance['watchers'] = copy.deepcopy(self.provenance['watchers'])
                elif change == 'foreign':
                    provenance['aur']['url'] = 'https://example.test/aur.git'
                    provenance['watchers'][0]['url'] = provenance['aur']['url']
                elif change == 'wrong-commit':
                    provenance['aur']['commit'] = '0'*40
                    provenance['watchers'][0]['baseline_commit'] = '0'*40
                else:
                    provenance['watchers'][0]['baseline_commit'] = '0'*40
                update.dump(self.new/'upstream'/'example.json', provenance)
                with self.assertRaises((ValueError, subprocess.CalledProcessError)):
                    imports.validate_admission(self.old, self.new, {'example': self.commit}, {'example': self.commit}, self.root/('proof-'+change))

    def test_non_aur_pending_intent_and_pin_cannot_be_rewritten(self):
        shutil.rmtree(self.old); shutil.copytree(self.new, self.old)
        with self.assertRaises(ValueError):
            imports.validate_admission(self.old, self.new, {'example': self.commit}, {'example': '0'*40}, self.root/'proof')
        update.dump(self.new/'inputs'/'example.json', {**self.lock, 'version': '9-1'})
        with self.assertRaises(ValueError):
            imports.validate_admission(self.old, self.new, {'example': self.commit}, {'example': self.commit}, self.root/'proof')

    def test_bookkeeping_activation_changes_registry_and_preserves_original_producer(self):
        activated = imports.activate(imports.registry(self.new)[0], self.item)
        producer = {'native_runs': [{'run_id': '77'}], 'record': {'base': 'a'*40}}
        receipt = {'pkgbase': 'example', 'accepted': 'b'*40, 'lock': self.lock, 'provenance': self.provenance, 'build': producer, 'activated_registry': activated, 'import_predecessor': self.item}
        before = {'packages.json': ('100644', 'blob', 'c'*40), 'recipes/example': ('160000', 'commit', self.commit), 'unrelated': ('100644', 'blob', 'd'*40)}
        after = recipe_acceptance.expected_leaves(before, receipt)
        self.assertEqual(after['packages.json'], ('100644', 'blob', recipe_acceptance.blob_sha(activated)))
        self.assertEqual(after['recipes/example'], ('160000', 'commit', 'b'*40))
        self.assertEqual(after['unrelated'], before['unrelated'])
        self.assertEqual(receipt['build'], producer)

    def test_conversion_code_needs_review_and_native_hash_ignores_registration(self):
        native_root = self.root/'native'; native_root.mkdir()
        (native_root/'PKGBUILD').write_text('pkgname=example\npkgver=1\npkgrel=2\npackage() { install -Dm644 fix.patch "$pkgdir/usr/share/example/fix.patch"; }\n')
        (native_root/'.SRCINFO').write_text('pkgbase = example\n\tpkgver = 1\n\tpkgrel = 2\n\tarch = x86_64\npkgname = example\n')
        (native_root/'fix.patch').write_bytes(b'native patch')
        self.assertTrue(recipe_gate.needs_pkgbuild_review(self.origin, native_root, self.policy))
        pending_policy = imports.policies(self.new)['example']
        activated = imports.activate(imports.registry(self.new)[0], self.item)
        update.dump(self.new/'packages.json', activated)
        active_policy = update.policy_at(self.new)['example']
        self.assertEqual(recipe_gate.input_digest(native_root, self.lock, pending_policy, 'image', 'harness'), recipe_gate.input_digest(native_root, self.lock, active_policy, 'image', 'harness'))
