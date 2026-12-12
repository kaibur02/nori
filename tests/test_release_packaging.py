"""S6.9: a packaged release that does not depend on the working tree. Fixture level: stub tools, no real install."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent
PACKAGER = ROOT / 'bin/package-release'
INSTALLER = ROOT / 'bin/install'


def script(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')
    path.chmod(0o755)
    return path


def package(dest, ui, *extra):
    return subprocess.run([str(PACKAGER), '--dest', str(dest), '--ui-binary', str(ui), '--no-venv', *extra],
                          capture_output=True, text=True, timeout=60, env={**os.environ, 'PYTHONPATH': ''})


class PackageReleaseTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='nori-pkg-test.'))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.ui = script(self.tmp / 'fake-ui', '#!/bin/sh\nexit 0\n')
        self.dest = self.tmp / 'releases'

    def release_dirs(self):
        return sorted(p for p in self.dest.iterdir() if p.is_dir() and not p.is_symlink())

    def test_release_holds_code_ui_and_manifest_and_nothing_else(self):
        result = package(self.dest, self.ui)
        self.assertEqual(result.returncode, 0, result.stderr)
        (release,) = self.release_dirs()
        self.assertFalse(release.name.startswith('.'))
        manifest = json.loads((release / 'MANIFEST.json').read_text())
        self.assertEqual(manifest['version'], release.name)
        self.assertEqual((release / 'VERSION').read_text().strip(), release.name)
        shipped = {str(p.relative_to(release)) for p in release.rglob('*') if p.is_file()}
        self.assertEqual(shipped - {'MANIFEST.json'}, set(manifest['files']))
        self.assertEqual(shipped - {'MANIFEST.json', 'VERSION', 'bin/build-ui'},
                         {f'nori/{p.name}' for p in (ROOT / 'nori').glob('*.py')})
        for rel, digest in manifest['files'].items():
            self.assertEqual(hashlib.sha256((release / rel).read_bytes()).hexdigest(), digest, rel)
            if rel.startswith('nori/'):
                self.assertEqual((ROOT / rel).read_bytes(), (release / rel).read_bytes(), rel)
        self.assertTrue(os.access(release / 'bin/build-ui', os.X_OK))
        banned = {'.git', 'tests', '__pycache__', '.venv', 'build', 'artifacts', 'References', 'desktop'}
        for path in release.rglob('*'):
            self.assertFalse(banned & set(path.relative_to(release).parts), path)
            self.assertNotEqual(path.suffix, '.pyc')

    def test_current_changes_only_on_request_and_a_rerun_does_not_fail(self):
        self.assertEqual(package(self.dest, self.ui).returncode, 0)
        self.assertFalse((self.dest / 'current').exists())
        again = package(self.dest, self.ui)  # R-5: no longer an error; see RerunTest for reuse and rebuild
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertFalse((self.dest / 'current').exists())
        forced = package(self.dest, self.ui, '--force', '--set-current')
        self.assertEqual(forced.returncode, 0, forced.stderr)
        (release,) = self.release_dirs()
        self.assertEqual(os.readlink(self.dest / 'current'), release.name)
        self.assertEqual([p.name for p in self.dest.iterdir() if p.name.startswith('.build')], [])

    def test_destination_inside_the_working_tree_is_refused(self):
        result = package(ROOT / 'build-should-not-exist', self.ui)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('outside the working tree', result.stderr)
        self.assertFalse((ROOT / 'build-should-not-exist').exists())

    def test_release_runs_its_own_code_not_the_working_tree(self):
        package(self.dest, self.ui)
        (release,) = self.release_dirs()
        probe = subprocess.run(['python3', '-B', '-c', 'import nori.cli as c; print(c.__file__); print(c.ROOT)'],
                               cwd=release, capture_output=True, text=True,
                               env={**os.environ, 'PYTHONPATH': '', 'XDG_STATE_HOME': str(self.tmp / 's')})
        self.assertEqual(probe.stdout.split(), [str(release.resolve() / 'nori/cli.py'), str(release.resolve())], probe.stderr)


class RerunTest(unittest.TestCase):
    """R-5: re-running bin/package-release for the same commit. Uses a throwaway git repo so the tree state is controlled."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='nori-rerun-test.'))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.src = self.tmp / 'src'
        (self.src / 'bin').mkdir(parents=True)
        shutil.copy(PACKAGER, self.src / 'bin/package-release')
        shutil.copytree(ROOT / 'nori', self.src / 'nori', ignore=shutil.ignore_patterns('__pycache__'))
        git = ['git', '-C', str(self.src), '-c', 'user.name=t', '-c', 'user.email=t@t']
        subprocess.run([*git, 'init', '-q'], check=True)
        subprocess.run([*git, 'add', '.'], check=True)
        subprocess.run([*git, 'commit', '-q', '-m', 'fixture'], check=True)
        self.ui = script(self.tmp / 'fake-ui', '#!/bin/sh\nexit 0\n')
        self.dest = self.tmp / 'releases'

    def run_packager(self, *extra):
        return subprocess.run([str(self.src / 'bin/package-release'), '--dest', str(self.dest), '--ui-binary', str(self.ui),
                               *extra], capture_output=True, text=True, timeout=120, env={**os.environ, 'PYTHONPATH': ''})

    def releases(self):
        return sorted(p for p in self.dest.iterdir() if p.is_dir() and not p.is_symlink())

    def assert_no_scratch(self):
        self.assertEqual([p.name for p in self.dest.iterdir() if p.name.startswith('.') or p.name == 'current.new'], [])

    def test_rerun_reuses_a_complete_release_and_still_sets_current(self):
        first = self.run_packager('--no-venv')
        self.assertEqual(first.returncode, 0, first.stderr)
        (release,) = self.releases()
        self.assertFalse((self.dest / 'current').exists())
        before = (release.stat().st_ino, (release / 'MANIFEST.json').stat().st_mtime_ns)
        for _ in range(2):
            again = self.run_packager('--no-venv', '--set-current')
            self.assertEqual(again.returncode, 0, again.stderr)
            self.assertIn('Reused complete release', again.stdout)
            self.assertEqual(os.readlink(self.dest / 'current'), release.name)
            self.assertEqual((release.stat().st_ino, (release / 'MANIFEST.json').stat().st_mtime_ns), before)
        self.assertNotIn('dirty', release.name)
        self.assert_no_scratch()

    def test_rerun_flips_current_back_to_an_existing_release(self):
        self.assertEqual(self.run_packager('--no-venv', '--set-current').returncode, 0)
        (release,) = self.releases()
        (self.dest / 'current').unlink()
        (self.dest / 'current').symlink_to('elsewhere')
        self.assertEqual(self.run_packager('--no-venv', '--set-current').returncode, 0)
        self.assertEqual(os.readlink(self.dest / 'current'), release.name)

    def test_tampered_or_incomplete_release_is_rebuilt_not_reused(self):
        self.assertEqual(self.run_packager('--no-venv').returncode, 0)
        (release,) = self.releases()
        good = (release / 'nori/cli.py').read_bytes()
        for damage in ('tamper', 'no-ui', 'no-manifest'):
            if damage == 'tamper':
                (release / 'nori/cli.py').write_bytes(good + b'\n# tampered\n')
            elif damage == 'no-ui':
                (release / 'bin/build-ui').unlink()
            else:
                (release / 'MANIFEST.json').unlink()
            result = self.run_packager('--no-venv', '--set-current')
            self.assertEqual(result.returncode, 0, (damage, result.stderr))
            self.assertIn('Rebuilding existing release, it is not usable', result.stdout, damage)
            self.assertEqual((release / 'nori/cli.py').read_bytes(), good, damage)
            self.assertTrue(os.access(release / 'bin/build-ui', os.X_OK), damage)
            self.assertTrue((release / 'MANIFEST.json').is_file(), damage)
            self.assertEqual(os.readlink(self.dest / 'current'), release.name)
            self.assert_no_scratch()

    def test_dirty_tree_is_labelled_and_never_reused(self):
        (self.src / 'nori/cli.py').write_text((self.src / 'nori/cli.py').read_text() + '\n# local edit\n')
        self.assertEqual(self.run_packager('--no-venv').returncode, 0)
        (release,) = self.releases()
        self.assertIn('-dirty-', release.name)
        self.assertTrue(json.loads((release / 'MANIFEST.json').read_text())['dirty'])
        again = self.run_packager('--no-venv', '--set-current')
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertIn('Rebuilding existing dirty release', again.stdout)
        self.assertEqual(os.readlink(self.dest / 'current'), release.name)
        self.assertEqual(self.releases(), [release])
        self.assert_no_scratch()

    def test_force_still_rebuilds_a_good_release(self):
        self.assertEqual(self.run_packager('--no-venv').returncode, 0)
        forced = self.run_packager('--no-venv', '--force')
        self.assertEqual(forced.returncode, 0, forced.stderr)
        self.assertIn('Rebuilding existing release (--force)', forced.stdout)
        self.assert_no_scratch()

    @unittest.skipUnless(shutil.which('uv') and shutil.which('python3'), 'needs uv and python3')
    def test_release_with_a_dead_interpreter_is_rebuilt(self):
        """D-4: a venv python that points at a removed interpreter is not a complete release."""
        (self.src / '.venv/bin').mkdir(parents=True)
        (self.src / '.venv/bin/python').symlink_to(os.path.realpath(shutil.which('python3')))
        empty = self.tmp / 'requirements.txt'
        empty.write_text('')
        self.assertEqual(self.run_packager('--requirements', str(empty)).returncode, 0)
        (release,) = self.releases()
        reuse = self.run_packager('--requirements', str(empty), '--set-current')
        self.assertIn('Reused complete release', reuse.stdout, reuse.stderr)
        py = release / 'venv/bin/python'
        py.unlink()
        py.symlink_to(self.tmp / 'removed-interpreter/bin/python3.12')
        fixed = self.run_packager('--requirements', str(empty), '--set-current')
        self.assertEqual(fixed.returncode, 0, fixed.stderr)
        self.assertIn('venv interpreter does not run', fixed.stdout)
        self.assertEqual(subprocess.run([str(py), '-c', 'import sys'], capture_output=True).returncode, 0)
        self.assert_no_scratch()


class InstallTargetTest(unittest.TestCase):
    """Runs bin/install from a copied tree with stubs ahead of PATH, so nothing real is touched."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='nori-install-test.'))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.src = self.tmp / 'src'
        (self.src / 'bin').mkdir(parents=True)
        shutil.copy(INSTALLER, self.src / 'bin/install')
        shutil.copytree(ROOT / 'desktop', self.src / 'desktop')
        (self.src / 'nori').mkdir()
        (self.src / 'nori/cli.py').write_text('')
        script(self.src / '.venv/bin/python', '#!/bin/sh\nexit 0\n')
        self.home = self.tmp / 'home'
        (self.home / '.config/hypr').mkdir(parents=True)
        (self.home / '.config/hypr/bindings.lua').write_text('-- user bindings\n')
        self.stubs = self.tmp / 'stubs'
        self.calls = self.tmp / 'calls.log'
        for name in ('systemctl', 'hyprctl'):
            script(self.stubs / name, f'#!/bin/sh\necho "{name} $*" >> "{self.calls}"\n'
                   '[ "$1" = binds ] && echo "[]"\n[ "$1" = configerrors ] && echo "[]"\nexit 0\n')
        script(self.stubs / 'qmake6', '#!/bin/sh\nexit 0\n')
        shutil.copy(ROOT / 'bin/uninstall', self.src / 'bin/uninstall')
        script(self.stubs / 'make', '#!/bin/sh\nprintf "#!/bin/sh\\n" > nori-companion\nchmod 755 nori-companion\n')
        self.release = self.tmp / 'releases/abc1234'
        script(self.release / 'venv/bin/python', '#!/bin/sh\nexit 0\n')
        script(self.release / 'bin/build-ui', '#!/bin/sh\nexit 0\n')
        (self.release / 'nori').mkdir()
        (self.release / 'nori/cli.py').write_text('')
        (self.release / 'VERSION').write_text('abc1234\n')

    def install(self, *args):
        env = {'HOME': str(self.home), 'PATH': f'{self.stubs}:/usr/bin:/bin', 'LC_ALL': 'C'}
        return subprocess.run([str(self.src / 'bin/install'), *args], env=env, capture_output=True, text=True, timeout=60)

    def unit(self):
        return (self.home / '.config/systemd/user/nori.service').read_text()

    def wrapper(self):
        return (self.home / '.local/bin/nori').read_text()

    def test_default_install_still_targets_the_working_tree(self):
        result = self.install()
        self.assertEqual(result.returncode, 0, result.stderr)
        src = self.src.resolve()
        self.assertIn(f'WorkingDirectory={src}\n', self.unit())
        self.assertEqual(self.wrapper(), '#!/usr/bin/env bash\n# Managed by PcCompanion/bin/install.\nset -euo pipefail\n'
                         f"cd -- '{src}'\nexec '{src}/.venv/bin/python' -m nori.cli \"$@\"\n")
        self.assertTrue((self.src / 'bin/build-ui').exists())

    def test_release_install_targets_the_release_and_leaves_the_working_tree_alone(self):
        link = self.tmp / 'releases/current'
        link.symlink_to('abc1234')
        result = self.install('--release', str(link))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f'WorkingDirectory={link}\n', self.unit())
        self.assertEqual(self.wrapper(), '#!/usr/bin/env bash\n# Managed by PcCompanion/bin/install.\nset -euo pipefail\n'
                         f"cd -- '{link}'\nexec '{link}/venv/bin/python' -m nori.cli \"$@\"\n")
        self.assertFalse((self.src / 'bin/build-ui').exists())
        calls = self.calls.read_text().splitlines()
        self.assertIn('systemctl --user daemon-reload', calls)
        self.assertFalse([c for c in calls if 'start' in c or 'stop' in c or 'restart' in c])

    def test_switching_back_to_the_default_restores_the_working_tree_wrapper(self):
        self.assertEqual(self.install('--release', str(self.release)).returncode, 0)
        self.assertIn(str(self.release), self.wrapper())
        self.assertEqual(self.install().returncode, 0)
        self.assertIn(f"cd -- '{self.src.resolve()}'", self.wrapper())
        self.assertIn(f'WorkingDirectory={self.src.resolve()}\n', self.unit())

    def test_incomplete_release_is_refused_before_anything_is_installed(self):
        (self.release / 'bin/build-ui').unlink()
        result = self.install('--release', str(self.release))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('no compiled UI', result.stderr)
        self.assertFalse((self.home / '.local/bin/nori').exists())
        self.assertFalse(self.calls.exists())

    def test_release_with_a_dead_interpreter_is_refused_with_a_recovery_message(self):
        """D-4 preflight: nothing is installed and the message says what happened and how to recover."""
        py = self.release / 'venv/bin/python'
        py.unlink()
        py.symlink_to(self.tmp / 'uv-removed/bin/python3.12')
        result = self.install('--release', str(self.release))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('interpreter does not run', result.stderr)
        self.assertIn('uv python install 3.12', result.stderr)
        self.assertIn('package-release --force --set-current', result.stderr)
        self.assertFalse((self.home / '.local/bin/nori').exists())
        self.assertFalse(self.calls.exists())

    def test_release_interpreter_that_exits_nonzero_is_refused(self):
        script(self.release / 'venv/bin/python', '#!/bin/sh\nexit 3\n')
        result = self.install('--release', str(self.release))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('interpreter does not run', result.stderr)
        self.assertFalse(self.calls.exists())

    def uninstall(self):
        env = {'HOME': str(self.home), 'PATH': f'{self.stubs}:/usr/bin:/bin', 'LC_ALL': 'C'}
        return subprocess.run([str(self.src / 'bin/uninstall')], env=env, capture_output=True, text=True, timeout=60)

    def test_installer_adds_the_model_check_timer_enabled_but_not_started(self):
        """S6.10 at a private prefix: HOME is a scratch directory, systemctl and hyprctl are stubs."""
        result = self.install()
        self.assertEqual(result.returncode, 0, result.stderr)
        units = self.home / '.config/systemd/user'
        timer = (units / 'nori-model-check.timer').read_text()
        service = (units / 'nori-model-check.service').read_text()
        self.assertIn('OnCalendar=*-*-* 00/6:00:00', timer)
        self.assertIn('Persistent=true', timer)
        self.assertIn('ExecStart=%h/.local/bin/nori check-models --notify', service)
        self.assertNotIn('@', timer + service)
        for name in ('nori-model-check.timer', 'nori-model-check.service'):
            self.assertEqual((units / name).stat().st_mode & 0o777, 0o600)
        calls = self.calls.read_text().splitlines()
        self.assertIn('systemctl --user enable nori-model-check.timer', calls)
        self.assertFalse([c for c in calls if 'start' in c or 'stop' in c or 'restart' in c])
        self.assertIn('Start it with: systemctl --user start nori-model-check.timer', result.stdout)
        self.assertEqual(self.install().returncode, 0)  # reinstalling is idempotent
        self.assertEqual((units / 'nori-model-check.timer').read_text(), timer)

    def test_uninstaller_disables_and_removes_only_the_managed_model_check_units(self):
        self.assertEqual(self.install().returncode, 0)
        units = self.home / '.config/systemd/user'
        (units / 'nori-model-check.service').write_text('# someone else\n[Service]\n')  # not ours: keep it
        result = self.uninstall()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('systemctl --user disable --now nori-model-check.timer', self.calls.read_text())
        self.assertFalse((units / 'nori-model-check.timer').exists())
        self.assertFalse((units / 'nori.service').exists())
        self.assertTrue((units / 'nori-model-check.service').exists())

    def test_installer_describes_the_new_tracker_entries_in_full_and_reviews_them(self):
        log = self.tmp / 'tracker.log'
        script(self.stubs / 'servicetracker', f"""#!/bin/sh
echo "$@" >> "{log}"
case "$1" in
  show) [ "$3" = --json ] && echo '{{"id": "'"$2"'", "locations": [], "tags": []}}' ;;
esac
exit 0
""")
        result = self.install()
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = log.read_text().splitlines()
        for entry in ('nori-model-check.service', 'nori-model-check.timer'):
            describe = [line for line in lines if line.startswith(f'describe systemd:user:{entry}')]
            self.assertEqual(len(describe), 1, lines)
            for option in ('--title', '--purpose', '--impact', '--notes', '--stack desktop', '--exposure none',
                           '--tag custom-chain', '--path config=', '--path state='):
                self.assertIn(option, describe[0])
            self.assertIn(f'review systemd:user:{entry}', lines)
        # Nothing here controls a service through the tracker.
        self.assertFalse([line for line in lines if line.split()[0] in ('start', 'stop', 'enable', 'disable')])

    def test_unknown_option_is_refused(self):
        result = self.install('--bogus')
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.calls.exists())


class CheckStatusInterpreterTest(unittest.TestCase):
    """bin/check-status reports an installed release whose interpreter is gone (D-4)."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='nori-cs-test.'))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def check(self, current):
        return subprocess.run([str(ROOT / 'bin/check-status')], capture_output=True, text=True, timeout=60,
                              env={**os.environ, 'NORI_RELEASE_CURRENT': str(current)})

    def test_dead_interpreter_is_a_problem_and_a_working_one_is_not(self):
        release = self.tmp / 'abc1234'
        script(release / 'venv/bin/python', '#!/bin/sh\nexit 0\n')
        self.assertNotIn('Installed release interpreter', self.check(release).stdout)
        (release / 'venv/bin/python').unlink()
        (release / 'venv/bin/python').symlink_to(self.tmp / 'gone/python3.12')
        result = self.check(release)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Installed release interpreter does not run', result.stdout)
        self.assertIn('uv python install 3.12', result.stdout)

    def test_no_installed_release_is_skipped(self):
        self.assertNotIn('Installed release interpreter', self.check(self.tmp / 'none').stdout)


if __name__ == '__main__':
    unittest.main()
