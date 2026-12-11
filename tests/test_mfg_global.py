"""Global automatic MFG precedence, eligibility, and single-launch boundaries."""
from contextlib import contextmanager
import itertools
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from mfg_auto import AutoMfgUnavailable, prepare_automatic
from mfg_deployment import DeploymentPlan, MfgRecoveryRequired, select_dll_name
from mfg_discovery import ExecutableCandidate
from feature_flags import FeatureCapabilities
from mfg_game import LaunchPlan, prepare_launch, resolve_activation, run_mfg_launch, update_game_settings
from mfg_supervision import SupervisionError
from test_mfg_game import pe_fixture, shared_launch


class GlobalMfgTests(unittest.TestCase):
    """Use isolated PE fixtures and mocked runtime setup, without real downloads."""
    def setUp(self):
        """Create scoped launch fixtures and supported feature policy without host hardware."""
        capabilities = patch('feature_flags.get_capabilities', return_value=FeatureCapabilities(True, True, True))
        capabilities.start()
        self.addCleanup(capabilities.stop)
        focus_policy = patch('processlasso_linux_game.feature_enabled', return_value=True)
        focus_policy.start()
        self.addCleanup(focus_policy.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.game = self.root/'SelectedGame'
        self.exe = self.game/'Binaries/Win64/Game.exe'
        self.exe.parent.mkdir(parents=True)
        pe_fixture(self.exe,normal='dxgi.dll')
        self.plugins = self.game/'Engine/Plugins/Streamline'
        self.plugins.mkdir(parents=True)
        pe_fixture(self.plugins/'sl.dlss_g.dll')
        self.dll = self.root/'MFGUnlocker.dll'
        pe_fixture(self.dll)
        self.profile = {'id':'uuid','name':'Game','source_aliases':['steam:1'],'executable_aliases':['game.exe']}
        self.manifests = {'1':('Game',self.game)}
        self.catalog,self.config = self.root/'catalog.json',self.root/'mfg.json'
        self.catalog.write_text(json.dumps({'game_mode':{'mfg_auto':True,'games':[self.profile]}}))
        self.kwargs = {'config_path':self.config,'catalog_path':self.catalog}

    @contextmanager
    def eligible(self,ready=False):
        """Mock only scoped manifests and runtime IO while preserving real eligibility."""
        with patch('mfg_auto.steam_manifests',return_value=self.manifests),patch('mfg_auto.DEFAULT_DLL',self.dll),patch('mfg_auto.runtime_ready',return_value=ready),patch('mfg_auto.ensure_runtime',return_value=self.dll) as download:
            yield download

    def test_activation_matrix(self):
        """CLI overrides profile booleans; missing/null values inherit global state."""
        for cli,selected,global_enabled in itertools.product((None,False,True),(None,False,True),(False,True)):
            expected = 'off' if cli is False else 'required' if cli is True else 'off' if selected is False else 'required' if selected is True else 'automatic' if global_enabled else 'off'
            with self.subTest(cli=cli,selected=selected,global_enabled=global_enabled):
                self.assertEqual(resolve_activation(cli,{'enabled':selected},global_enabled),expected)
        self.assertEqual(resolve_activation(None,{},True),'automatic')

    def test_global_activation_requires_explicit_opt_in(self):
        """Missing or false global activation bypasses runtime preparation (PLL-MAIN-001)."""
        for settings in ({}, {'mfg_auto': False}):
            self.catalog.write_text(json.dumps({'game_mode': dict(settings, games=[self.profile])}))
            with self.subTest(settings=settings), self.eligible() as download:
                self.assertIsNone(prepare_launch('uuid', [str(self.exe)], {}, **self.kwargs))
                download.assert_not_called()

    def test_global_without_mapping_and_inherit_reset(self):
        """Global activation works without mfg.json and inheritance preserves saved metadata."""
        original = self.catalog.read_bytes()
        with self.eligible() as download:
            plan = prepare_launch('uuid',[str(self.exe)],{'PROCESS_LASSO_GAME_SESSION':'token'},**self.kwargs)
            self.assertTrue(plan.automatic)
            self.assertEqual(plan.environment['PROCESS_LASSO_GAME_SESSION'],'token')
            download.assert_called_once()
        self.assertFalse(self.config.exists())
        self.assertEqual(self.catalog.read_bytes(),original)
        update_game_settings('uuid',{'enabled':False,'executable':str(self.exe)},self.config)
        self.assertIsNone(prepare_launch('uuid',[],{},**self.kwargs))
        update_game_settings('uuid',{'enabled':None},self.config)
        with self.eligible(ready=True) as download:
            self.assertTrue(prepare_launch('uuid',[],{},**self.kwargs).automatic)
            download.assert_not_called()
        self.config.write_text('{"games":{"uuid":null}}')
        with self.eligible() as download:
            self.assertTrue(prepare_launch('uuid',[str(self.exe)],{},**self.kwargs).automatic)

    def test_automatic_cuda_default_and_inherited_policy(self):
        """Check automatic plans copy inherited launch variables (PLL-MAIN-001).

        CUDA defaults on for MFG; explicit values, the input
        mapping, and the process environment retain their original values.
        The returned plan snapshots the mapping and exposes it read-only.
        """
        update_game_settings('uuid',{'dll_name':'dxgi.dll'},self.config)
        for value in (None,'0','','1','custom'):
            environment = {'PROCESS_LASSO_GAME_SESSION':'token','WINEDLLOVERRIDES':'foo=b','UNCHANGED':'yes'}
            if value is not None:
                environment['PROTON_NVIDIA_NVCUDA'] = value
            original = dict(environment)
            with self.subTest(value=value),self.eligible(ready=True),patch.dict(os.environ,{'PROTON_NVIDIA_NVCUDA':'parent-policy'}):
                process_environment = dict(os.environ)
                plan = prepare_launch('uuid',[str(self.exe)],environment,**self.kwargs)
                self.assertTrue(plan.automatic)
                expected = dict(original,WINEDLLOVERRIDES='foo=b;dxgi=n,b')
                expected['PROTON_NVIDIA_NVCUDA'] = '1' if value is None else value
                self.assertEqual(dict(plan.environment),expected)
                self.assertEqual(environment,original)
                self.assertEqual(dict(os.environ),process_environment)
                environment['UNCHANGED'] = 'later'
                self.assertEqual(plan.environment['UNCHANGED'],'yes')
                with self.assertRaises(TypeError):
                    plan.environment['PROTON_NVIDIA_NVCUDA'] = '0'

    def test_cuda_preparation_failures_leave_inherited_environment_unchanged(self):
        """Check bypass and failed preparation leave inherited inputs unchanged.

        Disabled, ineligible, runtime-error, and unsupported-component paths
        receive the original mapping and do not return a prepared CUDA policy
        (PLL-MFG-004).
        """
        environment = {'PROCESS_LASSO_GAME_SESSION':'token','WINEDLLOVERRIDES':'foo=b'}
        original = dict(environment)
        self.assertIsNone(prepare_launch('uuid',[],environment,enabled=False,**self.kwargs))
        with self.eligible(),patch('mfg_auto.ensure_runtime',side_effect=OSError('offline')):
            with self.assertRaisesRegex(AutoMfgUnavailable,'offline'):
                prepare_launch('uuid',[str(self.exe)],environment,**self.kwargs)
        (self.plugins/'sl.dlss_g.dll').unlink()
        with self.eligible() as download:
            with self.assertRaisesRegex(AutoMfgUnavailable,'frame-generation'):
                prepare_launch('uuid',[str(self.exe)],environment,**self.kwargs)
            download.assert_not_called()
        self.assertEqual(environment,original)

    def test_normal_launch_after_mfg_bypass_keeps_cuda_absent(self):
        """Check ordinary exec retains its inherited environment (PLL-MAIN-001).

        Disabled mode, automatic eligibility skips, and a safe deployment
        fallback all reach the normal wrapper command with the parent process
        environment, with CUDA bridge policy preserved (PLL-MAIN-001).
        """
        import processlasso_linux_game as wrapper
        response = shared_launch({'wrappers':['mangohud']}, token='token')
        with self.eligible(ready=True):
            plan = prepare_launch('uuid',[str(self.exe)],{},**self.kwargs)
        self.assertEqual(plan.environment['PROTON_NVIDIA_NVCUDA'],'1')
        for mode in ('disabled','ineligible','fallback'):
            def prepare(*args,**kwargs):
                """Return the prepared plan only for a simulated safe acquisition fallback."""
                if mode == 'ineligible':
                    raise AutoMfgUnavailable('ineligible')
                return plan if mode == 'fallback' else None
            def execute(command,arguments):
                """Inspect the inherited environment exactly when ordinary exec is requested."""
                self.assertEqual((command,arguments),('mangohud',['mangohud','game.exe']))
                self.assertEqual(dict(os.environ),{'PROCESS_LASSO_GAME_SESSION':'token'})
            with self.subTest(mode=mode),patch.dict(os.environ,{},clear=True),patch.object(wrapper,'_request_shared',return_value=response),patch('mfg_game.prepare_launch',side_effect=prepare),patch('mfg_game.run_mfg_launch',side_effect=AutoMfgUnavailable('safe acquisition failure')) as run,patch.object(wrapper.os,'execvp',side_effect=execute) as normal:
                wrapper.main(['--no-mfg','--','game.exe'] if mode == 'disabled' else ['--','game.exe'])
                normal.assert_called_once()
                self.assertEqual(run.call_count,1 if mode == 'fallback' else 0)

    def test_forced_and_perprofile_required_modes(self):
        """Explicit enabling retains required mode, while CLI disabling bypasses everything."""
        self.assertIsNone(prepare_launch('unknown',[],{},enabled=False,**self.kwargs))
        with self.assertRaisesRegex(ValueError,'configure'):
            prepare_launch('uuid',[],{},enabled=True,**self.kwargs)
        update_game_settings('uuid',{'enabled':True,'executable':str(self.exe)},self.config)
        # Required/manual mode keeps its existing semantics without FG or download checks.
        (self.plugins/'sl.dlss_g.dll').unlink()
        with patch('mfg_auto.ensure_runtime',side_effect=AssertionError('required download')):
            plan = prepare_launch('uuid',[],{},dll_path=self.dll,**self.kwargs)
            self.assertFalse(plan.automatic)
        with self.assertRaisesRegex(ValueError,'no existing'):
            prepare_launch('unknown',[],{},enabled=True,**self.kwargs)

    def test_positive_fg_native_and_collision_gates_before_download(self):
        """SR alone, invalid FG, native executable, collisions and Wine conflicts skip setup."""
        saved = {'executable':str(self.exe),'dll_name':'dxgi.dll'}
        component = self.plugins/'sl.dlss_g.dll'
        with self.eligible() as download:
            component.rename(self.plugins/'nvngx_dlss.dll')
            with self.assertRaisesRegex(AutoMfgUnavailable,'frame-generation'):
                prepare_automatic(self.profile,saved,[],{})
            component.write_bytes(b'not PE')
            with self.assertRaises(AutoMfgUnavailable):
                prepare_automatic(self.profile,saved,[],{})
            pe_fixture(component)
            original = self.exe.read_bytes()
            self.exe.write_bytes(b'\x7fELF')
            with self.assertRaises(AutoMfgUnavailable):
                prepare_automatic(self.profile,saved,[],{})
            self.exe.write_bytes(original)
            (self.exe.parent/'DXGI.DLL').symlink_to('/missing')
            with self.assertRaises(AutoMfgUnavailable):
                prepare_automatic(self.profile,saved,[],{})
            (self.exe.parent/'DXGI.DLL').unlink()
            with self.assertRaisesRegex(AutoMfgUnavailable,'WINEDLLOVERRIDES'):
                prepare_automatic(self.profile,saved,[],{'WINEDLLOVERRIDES':'dxgi=b'})
            download.assert_not_called()

    def test_scoped_anticheat_and_no_sibling_fg_evidence(self):
        """Nested anti-cheat excludes the selected tree; sibling FG/anti-cheat stays outside."""
        saved = {'executable':str(self.exe)}
        sibling = self.root/'UnrelatedGame'
        sibling.mkdir()
        pe_fixture(sibling/'sl.dlss_g.dll')
        (sibling/'EasyAntiCheat').mkdir()
        with self.eligible() as download:
            prepare_automatic(self.profile,saved,[],{})
            self.assertEqual(download.call_count,1)
            (self.plugins/'EasyAntiCheat_EOS').mkdir()
            with self.assertRaisesRegex(AutoMfgUnavailable,'anti-cheat'):
                prepare_automatic(self.profile,saved,[],{})
            (self.plugins/'EasyAntiCheat_EOS').rmdir()
            (self.plugins/'sl.dlss_g.dll').unlink()
            (self.plugins/'escaped').symlink_to(sibling,target_is_directory=True)
            with self.assertRaisesRegex(AutoMfgUnavailable,'frame-generation'):
                prepare_automatic(self.profile,saved,[],{})
            self.assertEqual(download.call_count,1)

    def test_evidence_bound_unreadable_subtree_and_unknown_root(self):
        """Incomplete evidence and unscoped higher-level plugins skip without download."""
        saved = {'executable':str(self.exe)}
        with self.eligible() as download:
            with patch('mfg_auto.MAX_SCAN_ENTRIES',1):
                with self.assertRaisesRegex(AutoMfgUnavailable,'scan limit'):
                    prepare_automatic(self.profile,saved,[],{})
            with patch('mfg_auto.steam_manifests',return_value={}):
                with self.assertRaisesRegex(AutoMfgUnavailable,'frame-generation'):
                    prepare_automatic(self.profile,saved,[],{})
            def unreadable_walk(*args,**kwargs):
                """Inject a walk permission failure through its explicit error callback."""
                kwargs['onerror'](PermissionError('unreadable plugin subtree'))
                return iter(())
            with patch('mfg_auto.os.walk',side_effect=unreadable_walk):
                with self.assertRaisesRegex(AutoMfgUnavailable,'unreadable'):
                    prepare_automatic(self.profile,saved,[],{})
            download.assert_not_called()

    def test_unscoped_explicit_path_uses_direct_parent_entries_only(self):
        """Unscoped saved paths accept adjacent FG while excluding nested unrelated components."""
        saved = {'executable':str(self.exe)}
        nested = self.exe.parent/'UnrelatedNestedGame'
        nested.mkdir()
        pe_fixture(nested/'sl.dlss_g.dll')
        (nested/'EasyAntiCheat').mkdir()
        with self.eligible() as download,patch('mfg_auto.steam_manifests',return_value={}):
            with self.assertRaisesRegex(AutoMfgUnavailable,'frame-generation'):
                prepare_automatic({},saved,[],{})
            download.assert_not_called()
            pe_fixture(self.exe.parent/'sl.dlss_g.dll')
            prepare_automatic({},saved,[],{})
            download.assert_called_once()
            (self.exe.parent/'EasyAntiCheat').mkdir()
            with self.assertRaisesRegex(AutoMfgUnavailable,'anti-cheat'):
                prepare_automatic({},saved,[],{})
            self.assertEqual(download.call_count,1)

    def test_ambiguity_and_ephemeral_first_launch(self):
        """Automatic ambiguity skips; first known Steam launches use read-only ephemeral identity."""
        with self.eligible() as download:
            candidate = ExecutableCandidate(self.exe,'fixture',True)
            with patch('mfg_auto.discover_executables',return_value=[candidate,candidate]):
                with self.assertRaisesRegex(AutoMfgUnavailable,'exactly one'):
                    prepare_launch('uuid',[],{},**self.kwargs)
            download.assert_not_called()
            self.catalog.write_text('{"game_mode":{"mfg_auto":true,"games":[]}}')
            original = self.catalog.read_bytes()
            self.assertTrue(prepare_launch(None,[str(self.exe)],{'SteamAppId':'1'},**self.kwargs).automatic)
            self.assertEqual(self.catalog.read_bytes(),original)
            with self.assertRaises(AutoMfgUnavailable):
                prepare_launch(None,[],{'SteamAppId':'1','SteamGameId':'2'},**self.kwargs)

    def test_runtime_failure_and_cache(self):
        """Eligible cached runtime avoids download; network/setup errors request best-effort skip."""
        with self.eligible(ready=True) as download:
            self.assertTrue(prepare_launch('uuid',[str(self.exe)],{},**self.kwargs).automatic)
            download.assert_not_called()
        with self.eligible(),patch('mfg_auto.ensure_runtime',side_effect=OSError('offline')):
            with self.assertRaisesRegex(AutoMfgUnavailable,'offline'):
                prepare_launch('uuid',[str(self.exe)],{},**self.kwargs)

    def test_pre_spawn_race_and_post_spawn_fault_boundaries(self):
        """Only transaction acquisition failures become skips; supervision errors stay terminal."""
        plan = LaunchPlan(DeploymentPlan(self.exe,self.dll,'dxgi.dll'),{},True)
        with patch('mfg_game.OwnedDeployment') as transaction,patch('mfg_game.supervise') as supervise:
            transaction.return_value.safe_to_fallback = True
            transaction.return_value.__enter__.side_effect = ValueError('race collision')
            with self.assertRaises(AutoMfgUnavailable):
                run_mfg_launch(plan,['game'])
            supervise.assert_not_called()
        with patch('mfg_game.OwnedDeployment') as transaction,patch('mfg_game.supervise',side_effect=SupervisionError('unproven')):
            lease = transaction.return_value.__enter__.return_value
            with self.assertRaises(SupervisionError):
                run_mfg_launch(plan,['game'])
            lease.preserve_for_recovery.assert_called_once()
        with patch('mfg_game.OwnedDeployment'),patch('mfg_game.supervise',side_effect=OSError('spawn failed')):
            with self.assertRaises(OSError):
                run_mfg_launch(plan,['game'])

    def test_post_creation_stat_fault_retains_link_and_never_launches(self):
        """Unknown post-creation ownership prevents automatic fallback (GLOBAL04)."""
        import processlasso_linux_game as wrapper
        plan = LaunchPlan(DeploymentPlan(self.exe,self.dll,'dxgi.dll'),{},True)
        actual_stat = os.stat
        faulted = False
        def fail_capture(path,*args,**kwargs):
            """Fail once between exclusive symlink creation and ownership capture."""
            nonlocal faulted
            if path == 'dxgi.dll' and kwargs.get('dir_fd') is not None and not faulted:
                faulted = True
                raise OSError('injected inode capture failure')
            return actual_stat(path,*args,**kwargs)
        response = shared_launch({}, token='token')
        output = io.StringIO()
        with patch.dict(os.environ,{'XDG_STATE_HOME':str(self.root/'state')}),patch.object(wrapper,'_request_shared',return_value=response),patch('mfg_game.prepare_launch',return_value=plan),patch('mfg_deployment.os.stat',side_effect=fail_capture),patch('mfg_game.supervise') as supervise,patch.object(wrapper.os,'execvp') as execute,patch('sys.stderr',output):
            self.assertEqual(wrapper.main(['--','game.exe']),1)
            execute.assert_not_called()
            supervise.assert_not_called()
        self.assertTrue(faulted)
        self.assertTrue(plan.deployment.destination.is_symlink())
        self.assertIn('manual recovery',output.getvalue())

    def test_creation_failure_with_proven_absence_can_fallback(self):
        """A failed creation attempt permits fallback only after absent-path proof (GLOBAL04)."""
        plan = LaunchPlan(DeploymentPlan(self.exe,self.dll,'dxgi.dll'),{},True)
        with patch.dict(os.environ,{'XDG_STATE_HOME':str(self.root/'state')}),patch('mfg_deployment.os.symlink',side_effect=OSError('creation refused')),patch('mfg_game.supervise') as supervise:
            with self.assertRaises(AutoMfgUnavailable):
                run_mfg_launch(plan,['game'])
            supervise.assert_not_called()
        self.assertFalse(plan.deployment.destination.exists())

    def test_optional_bad_catalog_skips_but_forced_and_known_required_fail(self):
        """Bad catalog cannot block default-off launch; known required settings stay strict (GLOBAL05)."""
        import mfg_game
        self.catalog.write_text('{malformed')
        actual_read = mfg_game.read_json
        def unreadable_catalog(path,default=None):
            """Inject a catalog read failure while retaining real MFG settings reads."""
            if Path(path) == self.catalog:
                raise PermissionError('catalog denied')
            return actual_read(path,default)
        for mappings in (None,{'games':{}}):
            if mappings is None:
                self.config.unlink(missing_ok=True)
            else:
                self.config.write_text(json.dumps(mappings))
            for blocked in (False,True):
                with self.subTest(mappings=mappings,unreadable=blocked):
                    context = patch('mfg_game.read_json',side_effect=unreadable_catalog) if blocked else patch('mfg_game.read_json',wraps=actual_read)
                    with context:
                        with self.assertRaises(AutoMfgUnavailable):
                            prepare_launch('uuid',[],{},**self.kwargs)
                        with self.assertRaises((OSError,ValueError)) as raised:
                            prepare_launch('uuid',[],{},enabled=True,**self.kwargs)
                        self.assertNotIsInstance(raised.exception,AutoMfgUnavailable)
        self.config.write_text(json.dumps({'games':{'uuid':{'enabled':True}}}))
        for blocked in (False,True):
            context = patch('mfg_game.read_json',side_effect=unreadable_catalog) if blocked else patch('mfg_game.read_json',wraps=actual_read)
            with context:
                with self.assertRaises((OSError,ValueError)) as raised:
                    prepare_launch('uuid',[],{},**self.kwargs)
                self.assertNotIsInstance(raised.exception,AutoMfgUnavailable)
        self.catalog.unlink()
        with self.assertRaises(FileNotFoundError):
            prepare_launch('uuid',[],{},**self.kwargs)
        self.config.unlink()
        with self.assertRaises(AutoMfgUnavailable):
            prepare_launch('uuid',[],{},**self.kwargs)

    def test_focus_starts_after_preparation_immediately_before_launch(self):
        """Focus follows setup and precedes supervised or ordinary launch (GLOBAL06)."""
        import processlasso_linux_game as wrapper
        response = shared_launch({'focus_game':True}, token='token')
        for prepared in ('plan',None,'skip','required-error'):
            events = []
            def prepare(*args,**kwargs):
                """Record completed setup or its explicit failure before any focus helper."""
                events.append('prepare')
                if prepared == 'skip':
                    raise AutoMfgUnavailable('optional setup failed')
                if prepared == 'required-error':
                    raise ValueError('required setup failed')
                return prepared
            with self.subTest(prepared=prepared),patch.object(wrapper,'_request_shared',return_value=response),patch('mfg_game.prepare_launch',side_effect=prepare),patch.object(wrapper,'start_focus_helper',side_effect=lambda *a:events.append('focus')),patch('mfg_game.run_mfg_launch',side_effect=lambda *a:events.append('run') or 17),patch.object(wrapper.os,'execvp',side_effect=lambda *a:events.append('exec')):
                result = wrapper.main(['--','game.exe'])
                if prepared == 'required-error':
                    self.assertEqual(events,['prepare'])
                    self.assertEqual(result,1)
                else:
                    self.assertEqual(events,['prepare','focus','run' if prepared == 'plan' else 'exec'])

    def test_stale_proxy_aliases_reject_before_selection_or_download(self):
        """Any recognizable MFG proxy blocks alternate-name loading, including dangling/case forms (GLOBAL07)."""
        pe_fixture(self.exe,normal='version.dll',delay='winmm.dll')
        saved = {'executable':str(self.exe)}
        targets = [str(self.dll),os.path.relpath(self.dll,self.exe.parent),'/missing/mFgUnLoCkEr.DlL','../../missing/rTxMfG.dLl']
        for target in targets:
            with self.subTest(target=target):
                proxy = self.exe.parent/'VeRsIoN.DLL'
                proxy.symlink_to(target)
                try:
                    with self.eligible() as download:
                        with self.assertRaisesRegex(MfgRecoveryRequired,'manual recovery'):
                            prepare_automatic(self.profile,saved,[],{})
                        download.assert_not_called()
                    self.assertEqual(os.readlink(proxy),target)
                finally:
                    proxy.unlink()
        # A regular third-party DLL only occupies its own name; another import remains valid.
        (self.exe.parent/'VERSION.DLL').write_bytes(b'third-party DLL')
        with self.eligible() as download:
            plan,environment = prepare_automatic(self.profile,saved,[],{})
            self.assertEqual(plan.dll_name,'winmm.dll')
            download.assert_called_once()

    def test_stale_proxy_race_under_lock_never_launches(self):
        """A retained alias appearing after planning blocks both supervised and normal launch (GLOBAL07)."""
        import processlasso_linux_game as wrapper
        pe_fixture(self.exe,normal='version.dll',delay='winmm.dll')
        executable,name = select_dll_name(self.exe)
        plan = LaunchPlan(DeploymentPlan(executable,self.dll,name),{},True)
        proxy = self.exe.parent/'WINMM.DLL'
        proxy.symlink_to('../../../missing/MFGUnlocker.dll')
        response = shared_launch({}, token='token')
        output = io.StringIO()
        with patch.dict(os.environ,{'XDG_STATE_HOME':str(self.root/'state')}),patch.object(wrapper,'_request_shared',return_value=response),patch('mfg_game.prepare_launch',return_value=plan),patch('mfg_game.supervise') as supervise,patch.object(wrapper.os,'execvp') as execute,patch('sys.stderr',output):
            self.assertEqual(wrapper.main(['--','game.exe']),1)
            supervise.assert_not_called()
            execute.assert_not_called()
        self.assertTrue(proxy.is_symlink())
        self.assertFalse(plan.deployment.destination.exists())
        self.assertIn('manual recovery',output.getvalue())

    def test_global_stale_proxy_preparation_never_launches(self):
        """Automatic preparation propagates recovery errors without downloading or normal exec (GLOBAL07)."""
        import processlasso_linux_game as wrapper
        proxy = self.exe.parent/'VERSION.DLL'
        proxy.symlink_to('/missing/RTXMFG.dll')
        update_game_settings('uuid',{'enabled':None,'executable':str(self.exe)},self.config)
        original_prepare = prepare_launch
        def prepare(*args,**kwargs):
            """Use the isolated catalog/settings while preserving real global eligibility checks."""
            return original_prepare(*args,**kwargs,**self.kwargs)
        response = shared_launch({}, token='token', catalog=json.loads(self.catalog.read_text()))
        with self.eligible() as download,patch.object(wrapper,'_request_shared',return_value=response),patch('mfg_game.prepare_launch',side_effect=prepare),patch('mfg_game.supervise') as supervise,patch.object(wrapper.os,'execvp') as execute:
            self.assertEqual(wrapper.main(['--profile','uuid','--','game.exe']),1)
            download.assert_not_called()
            supervise.assert_not_called()
            execute.assert_not_called()
        self.assertEqual(os.readlink(proxy),'/missing/RTXMFG.dll')

    def test_wrapper_skip_launches_once_required_failure_never_launches(self):
        """Wrapper fallthrough occurs only for explicit automatic pre-spawn skip signals."""
        import processlasso_linux_game as wrapper
        response = shared_launch({'wrappers':['mangohud']}, token='token')
        with patch.object(wrapper,'_request_shared',return_value=response),patch('mfg_game.prepare_launch',side_effect=AutoMfgUnavailable('offline')),patch.object(wrapper.os,'execvp') as execute,patch.dict(os.environ,{},clear=True):
            wrapper.main(['--','game.exe'])
            execute.assert_called_once_with('mangohud',['mangohud','game.exe'])
            self.assertEqual(os.environ['PROCESS_LASSO_GAME_SESSION'],'token')
        for failure in (ValueError('required failure'),SupervisionError('post-spawn fault'),OSError('spawn failed')):
            with self.subTest(failure=failure),patch.object(wrapper,'_request_shared',return_value=response),patch('mfg_game.prepare_launch',return_value='plan'),patch('mfg_game.run_mfg_launch',side_effect=failure),patch.object(wrapper.os,'execvp') as execute:
                self.assertEqual(wrapper.main(['--','game.exe']),1)
                execute.assert_not_called()
        with patch.object(wrapper,'_request_shared',return_value=response),patch('mfg_game.prepare_launch',return_value='plan'),patch('mfg_game.run_mfg_launch',side_effect=AutoMfgUnavailable('pre-spawn race')) as run,patch.object(wrapper.os,'execvp') as execute:
            wrapper.main(['--','game.exe'])
            run.assert_called_once()
            execute.assert_called_once()


if __name__ == '__main__':
    unittest.main()
