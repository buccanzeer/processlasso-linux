"""Exercise copy provenance, rollback, and profile propagation (PLL-MFG-010)."""
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from feature_flags import FeatureCapabilities
from mfg_auto import AutoMfgUnavailable, prepare_automatic
from mfg_deployment import COPY_RECEIPT, DeploymentPlan, MfgRecoveryRequired, OwnedDeployment, plan_deployment
from mfg_game import main, prepare_launch, update_game_settings
from test_mfg_game import pe_fixture


class CopyDeploymentTests(unittest.TestCase):
    """Keep copy mutation and recovery assertions within temporary directories."""
    def setUp(self):
        """Create imported proxy candidates and runtime bytes (PLL-MFG-010)."""
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.game = self.root/'game'
        self.game.mkdir()
        self.exe = self.game/'Game.exe'
        pe_fixture(self.exe)
        self.dll = self.root/'MFGUnlocker.dll'
        self.dll.write_bytes(b'runtime bytes' * 100)
        self.plan = plan_deployment(self.exe, self.dll, deployment_method='copy')
        self.receipt = self.game/COPY_RECEIPT
        self.locks = self.root/'locks'

    def test_copy_bytes_receipt_and_cleanup(self):
        """An exclusive regular copy has durable provenance until cleanup (PLL-MFG-010)."""
        with OwnedDeployment(self.plan, self.locks) as lease:
            self.assertFalse(self.plan.destination.is_symlink())
            self.assertEqual(self.plan.destination.read_bytes(), self.dll.read_bytes())
            record = json.loads(self.receipt.read_text())
            self.assertEqual(record['destination'], 'version.dll')
            self.assertEqual(record['identity'], list(lease.owned))
            self.assertTrue(record['sha256'])
        self.assertTrue(lease.safe_to_fallback)
        self.assertFalse(self.plan.destination.exists())
        self.assertFalse(self.receipt.exists())

    def test_default_and_invalid_methods(self):
        """Legacy plans default to links; unsupported profile methods fail (PLL-MFG-010)."""
        self.assertEqual(plan_deployment(self.exe, self.dll).deployment_method, 'symlink')
        self.assertEqual(DeploymentPlan(self.exe, self.dll, 'version.dll').deployment_method, 'symlink')
        for method in ('hardlink', '', None, 1):
            with self.subTest(method=method), self.assertRaises(ValueError):
                plan_deployment(self.exe, self.dll, deployment_method=method)
            with self.assertRaises(ValueError):
                update_game_settings('id', {'deployment_method': method}, self.root/'config')

    def test_third_party_collision_selects_another_name(self):
        """Matching foreign bytes lack ownership and remain untouched (PLL-MFG-010)."""
        self.plan.destination.write_bytes(self.dll.read_bytes())
        alternate = plan_deployment(self.exe, self.dll, deployment_method='copy')
        self.assertEqual(alternate.dll_name, 'winmm.dll')
        with OwnedDeployment(alternate, self.locks):
            pass
        self.assertEqual(self.plan.destination.read_bytes(), self.dll.read_bytes())

    def test_modified_replaced_and_preserved_copies_require_recovery(self):
        """Edits, replacement, and unproven descendants retain copy receipts (PLL-MFG-010)."""
        for action in ('modify', 'replace', 'preserve'):
            with self.subTest(action=action):
                with OwnedDeployment(self.plan, self.locks) as lease:
                    if action == 'modify':
                        self.plan.destination.write_bytes(b'changed')
                    elif action == 'replace':
                        replacement = self.game/'replacement'
                        replacement.write_bytes(self.dll.read_bytes())
                        replacement.replace(self.plan.destination)
                    else:
                        lease.preserve_for_recovery()
                self.assertFalse(lease.safe_to_fallback)
                self.assertTrue(self.plan.destination.exists())
                self.assertTrue(self.receipt.exists())
                self.dll.write_bytes(b'updated runtime')
                for method in ('symlink', 'copy'):
                    with self.assertRaises(MfgRecoveryRequired):
                        plan_deployment(self.exe, self.dll, deployment_method=method)
                self.plan.destination.unlink()
                self.receipt.unlink()

    def test_receipts_before_and_after_mutation_are_terminal(self):
        """Absent, malformed, and complete retained attempts block selection (PLL-MFG-010)."""
        for record in ('', '{broken', '{"destination":"version.dll"}'):
            with self.subTest(record=record):
                self.receipt.write_text(record)
                with self.assertRaises(MfgRecoveryRequired):
                    plan_deployment(self.exe, self.dll)
                self.receipt.unlink()

    def test_receipt_rechecked_under_lock(self):
        """A receipt arriving after planning blocks either method (PLL-MFG-010)."""
        self.receipt.write_text('uncertain')
        for method in ('copy', 'symlink'):
            plan = DeploymentPlan(self.exe, self.dll, 'winmm.dll', method)
            with self.assertRaises(MfgRecoveryRequired):
                with OwnedDeployment(plan, self.locks):
                    self.fail('receipt must prevent creation')
        self.assertFalse((self.game/'winmm.dll').exists())

    def test_receipt_replacement_is_preserved(self):
        """Cleanup preserves a replacement receipt and its copy (PLL-MFG-010)."""
        with OwnedDeployment(self.plan, self.locks) as lease:
            replacement = self.game/'receipt-new'
            replacement.write_text('replacement receipt')
            replacement.replace(self.receipt)
        self.assertFalse(lease.safe_to_fallback)
        self.assertEqual(self.receipt.read_text(), 'replacement receipt')
        self.assertTrue(self.plan.destination.exists())

    def test_partial_write_cleanup_only_when_bytes_proven(self):
        """Known partial bytes roll back; unreported writes remain for recovery (PLL-MFG-010)."""
        original = os.write
        for uncertain in (False, True):
            calls = 0
            def write(fd, data):
                """Inject a failure only into the DLL descriptor (PLL-MFG-010)."""
                nonlocal calls
                if Path(os.readlink(f'/proc/self/fd/{fd}')) == self.plan.destination:
                    calls += 1
                    if calls == 1:
                        return original(fd, data[:5])
                    if uncertain:
                        original(fd, data[:3])
                    raise OSError('injected copy failure')
                return original(fd, data)
            lease = OwnedDeployment(self.plan, self.locks)
            with self.subTest(uncertain=uncertain), patch('mfg_deployment.os.write', side_effect=write), self.assertRaises(OSError):
                lease.__enter__()
            self.assertEqual(lease.safe_to_fallback, not uncertain)
            self.assertEqual(self.receipt.exists(), uncertain)
            self.assertEqual(self.plan.destination.exists(), uncertain)
            if uncertain:
                self.plan.destination.unlink()
                self.receipt.unlink()

    def test_failure_before_inode_capture_retains_uncertain_copy(self):
        """An unrecorded created inode cannot be removed safely (PLL-MFG-010)."""
        original = os.fstat
        def fstat(fd):
            """Fail ownership capture for the destination only (PLL-MFG-010)."""
            if Path(os.readlink(f'/proc/self/fd/{fd}')) == self.plan.destination:
                raise OSError('capture failed')
            return original(fd)
        lease = OwnedDeployment(self.plan, self.locks)
        with patch('mfg_deployment.os.fstat', side_effect=fstat), self.assertRaises(OSError):
            lease.__enter__()
        self.assertFalse(lease.safe_to_fallback)
        self.assertTrue(self.receipt.exists())
        self.assertTrue(self.plan.destination.exists())

    def test_source_failure_rolls_back_empty_owned_copy(self):
        """A missing runtime after planning removes the proven empty copy (PLL-MFG-010)."""
        self.dll.unlink()
        lease = OwnedDeployment(self.plan, self.locks)
        with self.assertRaises(FileNotFoundError):
            lease.__enter__()
        self.assertTrue(lease.safe_to_fallback)
        self.assertFalse(self.receipt.exists())
        self.assertFalse(self.plan.destination.exists())

    def test_cli_required_and_automatic_method_propagation(self):
        """CLI settings reach inspection and both preparation paths (PLL-MFG-010)."""
        catalog, config = self.root/'catalog.json', self.root/'config.json'
        catalog.write_text(json.dumps({'game_mode': {'games': [{'id': 'id', 'name': 'Game'}]}}))
        args = ['--catalog', str(catalog), '--config', str(config)]
        with patch('feature_flags.get_capabilities', return_value=FeatureCapabilities(True, True, True)):
            for method in ('copy', 'symlink'):
                with self.subTest(method=method), patch('sys.stdout', new_callable=io.StringIO) as output:
                    self.assertEqual(main(args+['configure', 'id', '--exe', str(self.exe), '--deployment-method', method]), 0)
                    required = prepare_launch('id', [], {}, enabled=True, config_path=config, catalog_path=catalog, dll_path=self.dll)
                    self.assertEqual(required.deployment.deployment_method, method)
                    output.seek(0)
                    output.truncate()
                    self.assertEqual(main(args+['inspect', 'id', '--dll', str(self.dll)]), 0)
                    self.assertEqual(json.loads(output.getvalue())['deployment_method'], method)
                with patch('mfg_auto.steam_manifests', return_value={}), patch('mfg_auto._installation_evidence'), patch('mfg_auto.runtime_ready', return_value=True):
                    automatic, _ = prepare_automatic({}, {'executable': str(self.exe), 'deployment_method': method}, [], {}, dll_path=self.dll)
                    self.assertEqual(automatic.deployment_method, method)
            with patch('mfg_auto.steam_manifests') as discover:
                with self.assertRaises(AutoMfgUnavailable):
                    prepare_automatic({}, {'deployment_method': 'bad'}, [], {})
                discover.assert_not_called()
