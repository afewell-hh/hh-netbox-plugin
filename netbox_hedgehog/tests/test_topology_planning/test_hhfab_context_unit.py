"""Pure helper tests: no Django setup or native validation claims.

The Fabric values below are explicit test inputs, never application defaults.
Run directly with Python, or through the supported DIET test runner.
"""

import importlib.util
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch


FABRIC_YAML = """apiVersion: wiring.githedgehog.com/v1beta1
kind: Fabric
metadata:
  name: default
  namespace: default
spec:
  leafASNStart: 65101
  leafASNEnd: 65199
  domains:
    default:
      spineASN: 65100
      gatewayASN: 65200
"""

_helper_path = Path(__file__).resolve().parents[2] / 'services' / 'hhfab.py'
_spec = importlib.util.spec_from_file_location('hhfab_explicit_context_unit', _helper_path)
helper = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(helper)


class HHFabExplicitContextUnitTestCase(unittest.TestCase):
    def setUp(self):
        self.directories = []

    def _validate(self, wiring, context=None, *, native_code=0, init_code=0, timeout=False):
        commands = []

        def run(command, **kwargs):
            commands.append(command)
            directory = Path(kwargs['cwd'])
            if directory not in self.directories:
                self.directories.append(directory)
            if command == ['hhfab', 'init', '--dev']:
                return subprocess.CompletedProcess(command, init_code, '', 'init diagnostic')
            self.assertEqual(command, ['hhfab', 'validate'])
            self.assertEqual((directory / 'include/wiring.yaml').read_bytes(), wiring.encode('utf-8'))
            context_file = directory / 'include/validation-fabric.yaml'
            if context is None:
                self.assertFalse(context_file.exists())
            else:
                self.assertEqual(context_file.read_bytes(), context.encode('utf-8'))
            if timeout:
                raise subprocess.TimeoutExpired(command, kwargs['timeout'])
            return subprocess.CompletedProcess(command, native_code, 'native stdout', 'native diagnostic')

        with patch.object(helper, 'is_hhfab_available', return_value=True), \
                patch.object(helper.subprocess, 'run', side_effect=run):
            result = helper.validate_yaml(wiring, fabric_yaml=context)
        for directory in self.directories:
            self.assertFalse(directory.exists(), 'owned temporary directory must be removed')
        return result, commands

    def test_explicit_context_and_wiring_bytes_survive_unchanged(self):
        wiring = '# literal {{ caller_data }}\r\nkind: Switch\r\n'
        context = '# literal {{ never_render }}\r\n' + FABRIC_YAML.replace('\n', '\r\n')
        result, commands = self._validate(wiring, context)
        self.assertTrue(result[0])
        self.assertEqual(commands, [['hhfab', 'init', '--dev'], ['hhfab', 'validate']])

    def test_no_context_does_not_inject_fabric(self):
        result, _ = self._validate('kind: Switch\n', native_code=1)
        self.assertEqual(result, (False, 'native stdout', 'native diagnostic'))

    def test_native_failure_with_context_stays_failure(self):
        result, _ = self._validate('kind: Switch\n', FABRIC_YAML, native_code=1)
        self.assertEqual(result, (False, 'native stdout', 'native diagnostic'))

    def test_explicit_nondefault_names_are_not_renamed(self):
        context = FABRIC_YAML.replace('name: default', 'name: target-fabric', 1)
        result, _ = self._validate('kind: Switch\n', context)
        self.assertTrue(result[0])

    def test_invalid_context_errors_do_not_echo_values_or_start_native(self):
        sentinel = 'must-not-echo-context-value-141'
        invalid = [
            'secret: [' + sentinel,
            'kind: Fabricator\npassword: ' + sentinel,
            FABRIC_YAML + '\n---\nkind: Switch\nsecret: ' + sentinel,
            '---\nnull\n---\n',
            '- ' + sentinel,
            'apiVersion: unsupported/v9\nkind: Fabric\nsecret: ' + sentinel,
        ]
        for content in invalid:
            with self.subTest(content_type=invalid.index(content)), \
                    patch.object(helper, 'is_hhfab_available') as available:
                success, stdout, stderr = helper.validate_yaml('kind: Switch', fabric_yaml=content)
                self.assertFalse(success)
                self.assertNotIn(sentinel, stdout + stderr)
                available.assert_not_called()

    def test_null_separator_documents_are_allowed_and_preserved(self):
        context = '---\nnull\n---\n' + FABRIC_YAML + '\n---\n'
        result, _ = self._validate('kind: Switch\n', context)
        self.assertTrue(result[0])

    def test_init_failure_cleans_up_without_validation(self):
        result, commands = self._validate('kind: Switch\n', FABRIC_YAML, init_code=1)
        self.assertFalse(result[0])
        self.assertEqual(commands, [['hhfab', 'init', '--dev']])

    def test_native_timeout_cleans_up_and_stays_failure(self):
        result, _ = self._validate('kind: Switch\n', FABRIC_YAML, timeout=True)
        self.assertFalse(result[0])
        self.assertIn('timed out', result[2])


if __name__ == '__main__':
    unittest.main(verbosity=2)
