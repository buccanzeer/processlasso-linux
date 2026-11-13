"""Isolated MFG setup, discovery, and concurrent per-profile persistence checks."""
import concurrent.futures
import hashlib
import io
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
import zipfile

import mfg_runtime as runtime
from mfg_discovery import ExecutableCandidate, discover_executables
from feature_flags import FeatureCapabilities
from mfg_game import get_game_settings, prepare_launch, update_game_settings
from test_mfg_game import pe_fixture


def archive_for(data,duplicate=False):
    """Return a fixture archive with one DLL or a duplicate basename."""
    stream = io.BytesIO()
    with zipfile.ZipFile(stream,'w') as package:
        package.writestr('MFGUnlocker.dll',data)
        if duplicate:
            package.writestr('another/MFGUnlocker.dll',data)
    return stream.getvalue()


class SetupTests(unittest.TestCase):
    """Exercise pinned setup using injected bytes and isolated XDG roots."""
    def setUp(self):
        """Build an x64 fixture, pin its digest, and inject supported feature policy."""
        capabilities = patch('feature_flags.get_capabilities', return_value=FeatureCapabilities(True, True, True))
        capabilities.start()
        self.addCleanup(capabilities.stop)
        focus_policy = patch('processlasso_linux_game.feature_enabled_from_disk', return_value=True)
        focus_policy.start()
        self.addCleanup(focus_policy.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        fixture = self.root/'fixture.exe'
        pe_fixture(fixture,normal='dxgi.dll')
        self.dll = fixture.read_bytes()
        self.archive = archive_for(self.dll)
        for name,value in [('DLL_SHA256',hashlib.sha256(self.dll).hexdigest()),('ARCHIVE_SHA256',hashlib.sha256(self.archive).hexdigest())]:
            mocked = patch.object(runtime,name,value)
            mocked.start()
            self.addCleanup(mocked.stop)
        self.calls = 0
        self.call_lock = threading.Lock()

    def opener(self,*args,**kwargs):
        """Return a fresh mocked response and count network requests safely."""
        with self.call_lock:
            self.calls += 1
        return io.BytesIO(self.archive)

    def test_cached_digest_and_concurrent_install(self):
        """Concurrent setup downloads once, and verified cache retains its inode."""
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            paths = list(pool.map(lambda _: runtime.ensure_runtime(data_home=self.root,opener=self.opener),range(2)))
        self.assertEqual(paths[0],paths[1])
        self.assertEqual(self.calls,1)
        inode = paths[0].stat().st_ino
        self.assertTrue(runtime.runtime_ready(paths[0]))
        runtime.ensure_runtime(data_home=self.root,opener=lambda *a,**k:self.fail('cached runtime downloaded'))
        self.assertEqual(paths[0].stat().st_ino,inode)
        paths[0].write_bytes(b'corrupted')
        self.assertFalse(runtime.runtime_ready(paths[0]))
        runtime.ensure_runtime(data_home=self.root,opener=self.opener)
        self.assertEqual(self.calls,2)

    def test_corrupt_network_oversize_and_duplicates(self):
        """Network, digest, bounded-download and duplicate errors leave no installed DLL."""
        destination = self.root/'processlasso-linux/mfg'/runtime.VERSION/'MFGUnlocker.dll'
        for opener,error in ((lambda *a,**k:io.BytesIO(b'corrupt'),ValueError),(lambda *a,**k:(_ for _ in ()).throw(OSError('offline')),OSError)):
            with self.assertRaises(error):
                runtime.ensure_runtime(data_home=self.root,opener=opener)
            self.assertFalse(destination.exists())
        with patch.object(runtime,'MAX_ARCHIVE_BYTES',3):
            with self.assertRaisesRegex(ValueError,'size limit'):
                runtime.ensure_runtime(data_home=self.root,opener=self.opener)
        duplicate = archive_for(self.dll,True)
        with patch.object(runtime,'ARCHIVE_SHA256',hashlib.sha256(duplicate).hexdigest()):
            with self.assertRaisesRegex(ValueError,'layout'):
                runtime.ensure_runtime(data_home=self.root,opener=lambda *a,**k:io.BytesIO(duplicate))
        self.assertFalse(destination.exists())

    def test_dll_digest_size_and_header_rejected(self):
        """Even checksum-pinned archives must contain the expected bounded x64 DLL."""
        invalid = bytearray(self.dll)
        invalid[0:2] = b'XX'
        archive = archive_for(invalid)
        with patch.object(runtime,'ARCHIVE_SHA256',hashlib.sha256(archive).hexdigest()),patch.object(runtime,'DLL_SHA256',hashlib.sha256(invalid).hexdigest()):
            with self.assertRaisesRegex(ValueError,'header'):
                runtime.ensure_runtime(data_home=self.root,opener=lambda *a,**k:io.BytesIO(archive))
        with patch.object(runtime,'MAX_DLL_BYTES',3):
            with self.assertRaisesRegex(ValueError,'size'):
                runtime.ensure_runtime(data_home=self.root,opener=self.opener)
        other = archive_for(b'not pinned')
        with patch.object(runtime,'ARCHIVE_SHA256',hashlib.sha256(other).hexdigest()):
            with self.assertRaisesRegex(ValueError,'SHA-256'):
                runtime.ensure_runtime(data_home=self.root,opener=lambda *a,**k:io.BytesIO(other))

    def test_profile_scoped_discovery_and_dedup(self):
        """Only selected Steam roots and supplied session exe paths are inspected."""
        game,other = self.root/'game',self.root/'other'
        game.mkdir(); other.mkdir()
        exe,unrelated = game/'Game.exe',other/'Other.exe'
        pe_fixture(exe,normal='dxgi.dll'); pe_fixture(unrelated,normal='dxgi.dll')
        profile = {'source_aliases':['steam:1'],'executable_aliases':['game.exe']}
        candidates = discover_executables(profile,[[str(exe),str(exe)]],manifests={'1':('Game',game),'2':('Other',other)})
        self.assertEqual([value.path for value in candidates],[exe.resolve()])
        self.assertTrue(candidates[0].automatic)
        self.assertEqual(discover_executables({},manifests={'1':('Game',game)}),[])

    def test_discovery_symlink_native_generic_and_uncertain(self):
        """Escapes and generic/native executables are rejected; unknown renderers stay manual."""
        game,outside = self.root/'game',self.root/'outside'
        game.mkdir(); outside.mkdir()
        pe_fixture(outside/'Escaped.exe',normal='dxgi.dll')
        (game/'linked').symlink_to(outside,target_is_directory=True)
        (game/'escape.exe').symlink_to(outside/'Escaped.exe')
        (game/'Native.exe').write_bytes(b'\x7fELF')
        pe_fixture(game/'Launcher.exe',normal='dxgi.dll')
        pe_fixture(game/'CrashReportClient.exe',normal='dxgi.dll')
        pe_fixture(game/'CrashBandicoot.exe',normal='dxgi.dll')
        pe_fixture(game/'Unknown.exe',normal='dxgi.dll')
        pe_fixture(game/'NoGraphics.exe')
        candidates = discover_executables({'source_aliases':['steam:1'],'executable_aliases':['NoGraphics.exe']},manifests={'1':('Game',game)})
        self.assertEqual({value.path.name for value in candidates},{'Unknown.exe','NoGraphics.exe','CrashBandicoot.exe'})
        self.assertFalse(any(value.automatic for value in candidates))

    def test_manifest_scope_validation_preserves_name_metadata(self):
        """Unsafe/missing install roots cannot scan other games; identity names survive (UI-MFG04)."""
        from game_identity import steam_manifests
        library = self.root/'Steam'
        steamapps = library/'steamapps'
        common = steamapps/'common'
        unrelated = common/'UnrelatedGame'
        unrelated.mkdir(parents=True)
        pe_fixture(unrelated/'Game.exe',normal='dxgi.dll')
        outside = self.root/'outside'
        outside.mkdir()
        pe_fixture(outside/'Game.exe',normal='dxgi.dll')
        (common/'EscapingLink').symlink_to(outside,target_is_directory=True)
        manifest = steamapps/'appmanifest_1.acf'
        profile = {'source_aliases':['steam:1'],'executable_aliases':['game.exe']}
        unsafe = [None,'','.', '..','../common/UnrelatedGame','UnrelatedGame/../UnrelatedGame',str(unrelated),'EscapingLink','C:\\UnrelatedGame','UnrelatedGame/./child']
        with patch('game_identity._steam_roots',return_value=[library]):
            for installdir in unsafe:
                with self.subTest(installdir=installdir):
                    text = '"appid" "1"\n"name" "Selected Game"\n'
                    if installdir is not None:
                        text += f'"installdir" "{installdir}"\n'
                    manifest.write_text(text)
                    self.assertEqual(steam_manifests()['1'][0],'Selected Game')
                    self.assertNotIn('1',steam_manifests(require_install_directory=True))
                    self.assertEqual(discover_executables(profile),[])
            manifest.write_text('"appid" "1"\n"name" "Selected Game"\n"installdir" "UnrelatedGame"\n')
            candidates = discover_executables(profile)
            self.assertEqual([value.path for value in candidates],[(unrelated/'Game.exe').resolve()])
            self.assertTrue(candidates[0].automatic)

    def test_discovery_ambiguity_session_evidence_and_bound(self):
        """Multiple exact renderers remain visible; session paths need render evidence."""
        game = self.root/'game'
        game.mkdir()
        for name in ('Game.exe','GameDX12.exe'):
            pe_fixture(game/name,normal='dxgi.dll')
        profile = {'source_aliases':['steam:1'],'executable_aliases':['game.exe','gamedx12.exe']}
        manifests = {'1':('Game',game)}
        self.assertEqual(len([value for value in discover_executables(profile,manifests=manifests) if value.automatic]),2)
        session = self.root/'Selected.exe'
        pe_fixture(session)
        self.assertFalse(discover_executables({},[[str(session)]],manifests={})[0].automatic)
        (self.root/'nvngx_dlss.dll').write_bytes(b'fixture')
        self.assertTrue(discover_executables({},[[str(session)]],manifests={})[0].automatic)
        with patch('mfg_discovery.MAX_SCAN_ENTRIES',1):
            with self.assertRaisesRegex(ValueError,'limit exceeded'):
                discover_executables(profile,manifests=manifests)

    def test_manifest_title_selects_inner_renderer_and_preserves_ambiguity(self):
        """Complete Steam-title equality promotes renderers while bootstrap stays manual (UI-MFG05)."""
        root = self.root/'Hogwarts Legacy'
        inner = root/'Phoenix/Binaries/Win64'
        inner.mkdir(parents=True)
        outer,renderer = root/'HogwartsLegacy.exe',inner/'HogwartsLegacy.exe'
        pe_fixture(outer)
        pe_fixture(renderer,normal='dxgi.dll')
        profile = {'name':'Editable Unrelated Name','source_aliases':['steam:1'],'executable_aliases':['steam-launch-wrapper']}
        manifests = {'1':('Hogwarts Legacy',root)}
        candidates = discover_executables(profile,manifests=manifests)
        self.assertEqual([value.path for value in candidates if value.automatic],[renderer.resolve()])
        self.assertIn('Steam manifest title',next(value.reason for value in candidates if value.automatic))
        alternate = root/'Alternate'
        alternate.mkdir()
        pe_fixture(alternate/'HogwartsLegacy.exe',normal='dxgi.dll')
        self.assertEqual(len([value for value in discover_executables(profile,manifests=manifests) if value.automatic]),2)

    def test_manifest_title_requires_exact_nongeneric_contained_match(self):
        """Title promotion rejects generic, partial, suffix, edited-name and escaped matches (UI-MFG05)."""
        root = self.root/'game'
        root.mkdir()
        for name in ('HogwartsLegacy.exe','HogwartsLegacyWin64Shipping.exe','Game.exe','GameClient.exe'):
            pe_fixture(root/name,normal='dxgi.dll')
        outside = self.root/'outside'
        outside.mkdir()
        pe_fixture(outside/'HogwartsLegacy.exe',normal='dxgi.dll')
        (root/'escaped').symlink_to(outside,target_is_directory=True)
        (root/'linked.exe').symlink_to(outside/'HogwartsLegacy.exe')
        profile = {'name':'Hogwarts Legacy','source_aliases':['steam:1']}
        for title in ('Different Name','Hogwarts','Game','Game Client'):
            with self.subTest(title=title):
                self.assertFalse(any(value.automatic for value in discover_executables(profile,manifests={'1':(title,root)})))
        candidates = discover_executables(profile,manifests={'1':('Hogwarts Legacy',root)})
        self.assertEqual([value.path for value in candidates if value.automatic],[(root/'HogwartsLegacy.exe').resolve()])
        self.assertNotIn(outside/'HogwartsLegacy.exe',[value.path for value in candidates])
        # Session paths outside the selected root still require their own existing session rule.
        with patch('mfg_discovery._RENDER_IMPORTS',set()):
            self.assertFalse(any(value.automatic for value in discover_executables(profile,[[str(outside/'HogwartsLegacy.exe')]],manifests={'1':('Hogwarts Legacy',root)})))

    def test_atomic_profile_updates_preserve_concurrent_keys(self):
        """Selected UUID updates merge under flock and retain unrelated settings."""
        config = self.root/'mfg.json'
        config.write_text(json.dumps({'version':1,'custom':'keep','games':{'a':{'enabled':True,'dll_name':'dxgi.dll','custom':4},'other':{'enabled':False}}}))
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(lambda item:update_game_settings(*item,config_path=config),[('a',{'dll_name':'auto'}),('b',{'enabled':True})]))
        saved = json.loads(config.read_text())
        self.assertEqual(saved['custom'],'keep')
        self.assertEqual(saved['games']['other'],{'enabled':False})
        self.assertEqual(saved['games']['a'],{'enabled':True,'custom':4})
        self.assertEqual(saved['games']['b'],{'enabled':True})
        settings = get_game_settings('a',config)
        settings['custom'] = 999
        self.assertEqual(get_game_settings('a',config)['custom'],4)

    def test_launch_fallback_safety(self):
        """Only enabled mappings with one automatic candidate can recover missing paths."""
        game = self.root/'game'
        game.mkdir()
        exe = game/'Game.exe'
        pe_fixture(exe,normal='dxgi.dll')
        dll = self.root/'MFGUnlocker.dll'
        dll.write_bytes(self.dll)
        catalog,config = self.root/'catalog.json',self.root/'mfg.json'
        catalog.write_text(json.dumps({'game_mode':{'games':[{'id':'a','name':'Game'}]}}))
        config.write_text(json.dumps({'games':{'a':{'enabled':True,'executable':str(game/'missing.exe')}}}))
        candidate = ExecutableCandidate(exe,'fixture',True)
        kwargs = {'config_path':config,'catalog_path':catalog,'dll_path':dll}
        with patch('mfg_game.discover_executables',return_value=[candidate]):
            self.assertEqual(prepare_launch('a',[],{},**kwargs).deployment.executable,exe)
        for candidates in ([],[ExecutableCandidate(exe,'uncertain',False)],[candidate,candidate]):
            with patch('mfg_game.discover_executables',return_value=candidates):
                with self.assertRaisesRegex(ValueError,'missing or ambiguous'):
                    prepare_launch('a',[],{},**kwargs)
        update_game_settings('a',{'executable':str(exe)},config)
        with patch('mfg_game.discover_executables',side_effect=AssertionError('explicit path precedence')):
            self.assertEqual(prepare_launch('a',[],{},**kwargs).deployment.executable,exe)
        update_game_settings('a',{'enabled':False,'executable':str(game/'missing.exe')},config)
        with patch('mfg_game.discover_executables',side_effect=AssertionError('disabled fallback')):
            with self.assertRaisesRegex(ValueError,'enable and configure'):
                prepare_launch('a',[],{},enabled=True,**kwargs)
        config.write_text('{"games":{}}')
        with self.assertRaisesRegex(ValueError,'configure'):
            prepare_launch('a',[],{},enabled=True,**kwargs)


if __name__ == '__main__':
    unittest.main()
