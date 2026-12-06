"""MFG ownership, identity, PE parsing, and descendant-lifetime regressions."""
import json
import os
from pathlib import Path
import signal
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch, Mock

from mfg_deployment import OwnedDeployment, merge_wine_overrides, plan_deployment
from feature_flags import FeatureCapabilities
from mfg_game import LaunchPlan, prepare_launch, resolve_profile, run_mfg_launch
from daemon_launch import SharedLaunch, LaunchOverrides
from mfg_pe import imported_dlls

ROOT = Path(__file__).resolve().parents[1]


def shared_launch(policy=None, token='token', catalog=None):
    """Return a committed launch fixture with account overrides and supported flags."""
    policy = {} if policy is None else policy
    return SharedLaunch({} if catalog is None else catalog, token, LaunchOverrides.from_policy('defaults', policy),
                        policy.get('focus_game') is True, None, None)


def pe_fixture(path,normal='version.dll',delay='winmm.dll'):
    """Write a minimal x64 PE with normal and delay import descriptors."""
    data = bytearray(2048)
    data[:2] = b'MZ'
    struct.pack_into('<I',data,0x3c,0x80)
    data[0x80:0x84] = b'PE\0\0'
    struct.pack_into('<HH',data,0x84,0x8664,1)
    struct.pack_into('<H',data,0x94,240)
    optional = 0x98
    struct.pack_into('<H',data,optional,0x20b)
    struct.pack_into('<I',data,optional+60,0x200)
    struct.pack_into('<I',data,optional+108,16)
    struct.pack_into('<II',data,optional+112+8,0x1000,40)
    struct.pack_into('<II',data,optional+112+13*8,0x1040,64)
    struct.pack_into('<IIII',data,optional+240+8,0x600,0x1000,0x600,0x200)
    struct.pack_into('<I',data,0x200+12,0x1100)
    struct.pack_into('<II',data,0x240,1,0x1140)
    for offset,name in ((0x300,normal),(0x340,delay)):
        data[offset:offset+len(name)+1] = name.encode()+b'\0'
    path.write_bytes(data)


class MfgTests(unittest.TestCase):
    """Exercise safe selection and lifetime in isolated temporary directories."""
    def setUp(self):
        """Create PE/DLL fixtures and stub hardware support for deterministic policy tests."""
        capabilities = patch('feature_flags.get_capabilities', return_value=FeatureCapabilities(True, True, True))
        capabilities.start()
        self.addCleanup(capabilities.stop)
        focus_policy = patch('processlasso_linux_game.feature_enabled', return_value=True)
        focus_policy.start()
        self.addCleanup(focus_policy.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.game = self.root/'game'
        self.game.mkdir()
        self.exe = self.game/'game.exe'
        pe_fixture(self.exe)
        self.dll = self.root/'MFGUnlocker.dll'
        self.dll.write_bytes(b'fixture')
        self.plan = plan_deployment(self.exe,self.dll)

    def test_normal_delay_and_collision_selection(self):
        """Delay imports remain candidates and dangling/case aliases block normal imports."""
        self.assertEqual(imported_dlls(self.exe),{'version.dll','winmm.dll'})
        (self.game/'VERSION.DLL').symlink_to('/missing')
        self.assertEqual(plan_deployment(self.exe,self.dll).dll_name,'winmm.dll')
        (self.game/'WINMM.DLL').write_text('mod')
        with self.assertRaisesRegex(ValueError,'no free supported'):
            plan_deployment(self.exe,self.dll)

    def test_overrides_and_native_rejection(self):
        """Overrides allow supported dynamic imports while rejecting Bink and native ELF."""
        self.assertEqual(plan_deployment(self.exe,self.dll,'dxgi.dll').dll_name,'dxgi.dll')
        with self.assertRaisesRegex(ValueError,'unsupported'):
            plan_deployment(self.exe,self.dll,'binkw64.dll')
        self.exe.write_bytes(b'\x7fELF')
        with self.assertRaisesRegex(ValueError,'Windows'):
            plan_deployment(self.exe,self.dll,'dxgi.dll')

    def test_owned_cleanup_and_replacement(self):
        """Cleanup removes owned link, retaining replacement inode and persistent lock."""
        locks = self.root/'locks'
        with OwnedDeployment(self.plan,locks):
            self.assertTrue(self.plan.destination.is_symlink())
        self.assertFalse(self.plan.destination.exists())
        self.assertEqual(len(list(locks.iterdir())),1)
        with OwnedDeployment(self.plan,locks):
            self.plan.destination.unlink()
            self.plan.destination.write_text('replacement')
        self.assertEqual(self.plan.destination.read_text(),'replacement')

    def test_concurrent_lock_and_revalidation(self):
        """Second transactions fail while locked and post-plan collisions remain intact."""
        locks = self.root/'locks'
        with OwnedDeployment(self.plan,locks):
            with self.assertRaisesRegex(ValueError,'another MFG'):
                with OwnedDeployment(self.plan,locks):
                    pass
        self.plan.destination.symlink_to('/missing')
        with self.assertRaisesRegex(ValueError,'collision'):
            with OwnedDeployment(self.plan,locks):
                pass
        self.assertEqual(os.readlink(self.plan.destination),'/missing')

    def test_wine_merge(self):
        """Unrelated override bytes survive; grouped selected-name conflicts fail closed."""
        self.assertEqual(merge_wine_overrides('foo=b;bar=n','version.dll'),'foo=b;bar=n;version=n,b')
        self.assertEqual(merge_wine_overrides('version,foo=n,b','version.dll'),'version,foo=n,b')
        for value in ('version=b','version.dll=n','*=b','*version=b'):
            with self.assertRaises(ValueError):
                merge_wine_overrides(value,'version.dll')

    def test_readonly_identity_and_immutable_plan(self):
        """Unique aliases resolve without catalog writes; session marker survives preparation."""
        catalog = {'game_mode':{'games':[{'id':'uuid','name':'Game','source_aliases':['steam:123'],'executable_aliases':['game.exe']}]}}
        original = json.dumps(catalog)
        for explicit,argv,env in [('steam:123',[],{}),(None,[],{'SteamAppId':'123'}),(None,['game.exe'],{})]:
            self.assertEqual(resolve_profile(catalog,explicit,argv,env)['id'],'uuid')
        self.assertEqual(json.dumps(catalog),original)
        catalog_path, config = self.root/'catalog.json',self.root/'mfg.json'
        catalog_path.write_text(json.dumps(catalog))
        config.write_text(json.dumps({'games':{'uuid':{'enabled':True,'executable':str(self.exe)}}}))
        plan = prepare_launch('uuid',[],{'PROCESS_LASSO_GAME_SESSION':'token'},config_path=config,catalog_path=catalog_path,dll_path=self.dll)
        self.assertEqual(plan.environment['PROCESS_LASSO_GAME_SESSION'],'token')
        with self.assertRaises(TypeError):
            plan.environment['a'] = 'b'
        catalog['game_mode']['games'].append(dict(catalog['game_mode']['games'][0]))
        with self.assertRaises(ValueError):
            resolve_profile(catalog,'Game',[],{})

    def test_required_cuda_default_and_inherited_policy(self):
        """Check required plans copy inherited launch variables (PLL-MAIN-001).

        CUDA defaults on for MFG; explicit values, the input
        mapping, and the process environment retain their original values.
        The prepared plan snapshots the mapping and exposes it read-only.
        """
        catalog,config = self.root/'catalog.json',self.root/'mfg.json'
        catalog.write_text(json.dumps({'game_mode':{'games':[{'id':'uuid','name':'Game'}]}}))
        config.write_text(json.dumps({'games':{'uuid':{'enabled':True,'executable':str(self.exe)}}}))
        for value in (None,'0','','1','custom'):
            environment = {'PROCESS_LASSO_GAME_SESSION':'token','WINEDLLOVERRIDES':'foo=b','UNCHANGED':'yes'}
            if value is not None:
                environment['PROTON_NVIDIA_NVCUDA'] = value
            original = dict(environment)
            with self.subTest(value=value),patch.dict(os.environ,{'PROTON_NVIDIA_NVCUDA':'parent-policy'}):
                process_environment = dict(os.environ)
                plan = prepare_launch('uuid',[],environment,config_path=config,catalog_path=catalog,dll_path=self.dll)
                expected = dict(original,WINEDLLOVERRIDES='foo=b;version=n,b')
                expected['PROTON_NVIDIA_NVCUDA'] = '1' if value is None else value
                self.assertEqual(dict(plan.environment),expected)
                self.assertEqual(environment,original)
                self.assertEqual(dict(os.environ),process_environment)
                environment['UNCHANGED'] = 'later'
                self.assertEqual(plan.environment['UNCHANGED'],'yes')
                with self.assertRaises(TypeError):
                    plan.environment['PROTON_NVIDIA_NVCUDA'] = '0'

    def test_prepare_automatic_unknown_bypasses(self):
        """An optional automatic launch with no catalog identity bypasses MFG (MFG05)."""
        catalog,config = self.root/'catalog.json',self.root/'mfg.json'
        catalog.write_text(json.dumps({'game_mode':{'games':[]}}))
        config.write_text(json.dumps({'games':{'uuid':{'enabled':True,'executable':str(self.exe)}}}))
        self.assertIsNone(prepare_launch(None,['unknown.exe'],{},config_path=config,catalog_path=catalog,dll_path=self.dll))
        with self.assertRaises(ValueError):
            prepare_launch(None,['unknown.exe'],{},enabled=True,config_path=config,catalog_path=catalog,dll_path=self.dll)

    def test_prepare_automatic_ambiguity_fails_closed(self):
        """Ambiguous Steam or executable aliases remain launch errors (MFG05)."""
        catalog,config = self.root/'catalog.json',self.root/'mfg.json'
        profiles = [{'id':value,'name':value,'source_aliases':['steam:123'],'executable_aliases':['game.exe']} for value in ('a','b')]
        catalog.write_text(json.dumps({'game_mode':{'games':profiles}}))
        config.write_text(json.dumps({'games':{'a':{'enabled':True,'executable':str(self.exe)}}}))
        for argv,environment in ((['game.exe'],{}),([] ,{'SteamAppId':'123'})):
            with self.subTest(argv=argv,environment=environment):
                with self.assertRaisesRegex(ValueError,'ambiguous'):
                    prepare_launch(None,argv,environment,config_path=config,catalog_path=catalog,dll_path=self.dll)

    def test_launch_error_cleanup(self):
        """A failed exec still releases the owned symlink."""
        with patch.dict(os.environ,{'XDG_STATE_HOME':str(self.root/'state')}):
            with self.assertRaises(FileNotFoundError):
                run_mfg_launch(LaunchPlan(self.plan,dict(os.environ)),['/missing/mfg-command'])
        self.assertFalse(self.plan.destination.exists())

    def test_supervision_fault_retains_link(self):
        """A post-spawn internal fault leaves deployment for explicit manual recovery."""
        from mfg_supervision import SupervisionError
        spawned = []
        original = subprocess.Popen
        def spawn(*args,**kwargs):
            """Record the real child so the fault-injection test owns its cleanup."""
            child = original(*args,**kwargs)
            spawned.append(child)
            return child
        try:
            with patch.dict(os.environ,{'XDG_STATE_HOME':str(self.root/'state')}), patch('mfg_supervision.subprocess.Popen',side_effect=spawn), patch('mfg_supervision.time.sleep',side_effect=RuntimeError('injected wait failure')):
                with self.assertRaisesRegex(SupervisionError,'manual recovery'):
                    run_mfg_launch(LaunchPlan(self.plan,dict(os.environ)),[sys.executable,'-c','import time; time.sleep(20)'])
            self.assertTrue(self.plan.destination.is_symlink())
            self.assertIsNone(spawned[0].poll())
        finally:
            for child in spawned:
                if child.poll() is None:
                    child.terminate()
                child.wait(timeout=5)

    def test_wrapper_optin_integration(self):
        """Opt-in uses original argv identity and final session env; disabled keeps exec."""
        import processlasso_linux_game as wrapper
        response = shared_launch(token='session-token')
        with patch.object(wrapper,'_request_shared',return_value=response), patch('mfg_game.prepare_launch',return_value='plan') as prepare, patch('mfg_game.run_mfg_launch',return_value=17) as run, patch.dict(os.environ,{},clear=True):
            self.assertEqual(wrapper.main(['--mfg','--profile','Game','--','game.exe']),17)
            self.assertEqual(prepare.call_args.args[:2],('Game',['game.exe']))
            self.assertEqual(prepare.call_args.args[2]['PROCESS_LASSO_GAME_SESSION'],'session-token')
            run.assert_called_once_with('plan',['game.exe'])
        with patch.object(wrapper,'_request_shared',return_value=shared_launch()), patch('mfg_game.prepare_launch',return_value=None) as prepare, patch.object(wrapper.os,'execvp') as execute:
            wrapper.main(['--no-mfg','--','game.exe'])
            self.assertFalse(prepare.call_args.kwargs['enabled'])
            execute.assert_called_once_with('game.exe',['game.exe'])

    def test_preparation_requires_a_caller_catalog(self):
        """Runtime preparation cannot revive the retired config.json policy file."""
        config = self.root/'mfg.json'
        config.write_text(json.dumps({'games': {}}))
        with patch('mfg_game.CONFIG_DIR', self.root), self.assertRaisesRegex(ValueError, 'caller catalog'):
            prepare_launch('uuid', [], {}, enabled=True, config_path=config)

    def test_cli_defaults_to_shared_account_catalog(self):
        """MFG list reads account profiles and shared flags without a legacy catalog read."""
        import mfg_game
        from daemon_client import SettingsSnapshot
        from contextlib import redirect_stdout
        from io import StringIO
        client = Mock()
        client.get_settings.side_effect = [
            SettingsSnapshot(1, {'features': {'nvidia_mfg': False}}),
            SettingsSnapshot(2, {'game_mode': {'games': [{'id': 'account', 'name': 'Account game'}]}}),
        ]
        output = StringIO()
        with patch('mfg_game.DaemonClient', return_value=client), patch('mfg_game.read_json', return_value={'games': {}}) as read, redirect_stdout(output):
            self.assertEqual(mfg_game.main(['--config', str(self.root/'mfg.json'), 'list']), 0)
        self.assertEqual(client.get_settings.call_args_list[1].kwargs, {'scope': 'account'})
        read.assert_called_once_with(self.root/'mfg.json', {'version': 1, 'games': {}})
        self.assertEqual(json.loads(output.getvalue())['id'], 'account')

    def test_cli_offline_catalog_avoids_shared_runtime(self):
        """An explicit offline catalog supports profile listing without daemon access."""
        import mfg_game
        from contextlib import redirect_stdout
        from io import StringIO
        catalog = self.root/'offline.json'
        catalog.write_text(json.dumps({'game_mode': {'games': []}}))
        with patch('mfg_game.DaemonClient') as client, redirect_stdout(StringIO()):
            self.assertEqual(mfg_game.main(['--catalog', str(catalog), '--config', str(self.root/'mfg.json'), 'list']), 0)
        client.assert_not_called()

    def test_preexisting_helper_excluded(self):
        """Unrelated existing helper cannot extend supervision lifetime."""
        code = 'from mfg_supervision import supervise; import subprocess,sys,os; helper=subprocess.Popen([sys.executable,"-c","import time; time.sleep(10)"]); status=supervise([sys.executable,"-c","pass"],dict(os.environ)); helper.terminate(); helper.wait(); sys.exit(status)'
        self.assertEqual(subprocess.run([sys.executable,'-c',code],cwd=ROOT,timeout=3).returncode,0)

    def worker(self,script):
        """Launch isolated supervisor interpreter so subreaping cannot affect the test runner."""
        code = 'from mfg_supervision import supervise; import os,sys; sys.exit(supervise([sys.executable,"-c",sys.argv[1]],dict(os.environ)))'
        return subprocess.Popen([sys.executable,'-c',code,script],cwd=ROOT)

    def test_detached_descendant_and_direct_exit(self):
        """A setsid double-fork descendant prolongs supervision beyond direct exit."""
        marker = self.root/'done'
        script = f'import os,time; from pathlib import Path; p=os.fork();\nif p: os._exit(7)\nos.setsid(); p=os.fork();\nif p: os._exit(0)\ntime.sleep(.25); Path({str(marker)!r}).write_text("done")'
        started = time.monotonic()
        process = self.worker(script)
        self.assertEqual(process.wait(timeout=5),7)
        self.assertTrue(marker.exists())
        self.assertGreater(time.monotonic()-started,.2)

    def test_signal_forwarding(self):
        """SIGTERM reaches the direct child and its handler completes before return."""
        ready,done = self.root/'ready',self.root/'done'
        script = f'import signal,time; from pathlib import Path;\ndef stop(s,f):\n time.sleep(.1); Path({str(done)!r}).write_text("done"); raise SystemExit(23)\nsignal.signal(signal.SIGTERM,stop); Path({str(ready)!r}).touch(); time.sleep(20)'
        process = self.worker(script)
        try:
            deadline = time.monotonic()+3
            while not ready.exists() and time.monotonic()<deadline:
                time.sleep(.02)
            self.assertTrue(ready.exists())
            process.send_signal(signal.SIGTERM)
            self.assertEqual(process.wait(timeout=5),23)
            self.assertTrue(done.exists())
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()


if __name__ == '__main__':
    unittest.main()
