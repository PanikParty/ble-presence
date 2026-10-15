"""
Offline packaging tests for the reusable ESPHome BLE bridge.

Run from repo root:
    python -m unittest discover -s esphome_bridge -p 'test_*.py'

No network, hardware, or systemd calls are made.
Tests read local repository files only.
"""
import pathlib
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
TEMPLATE_UNIT = ROOT / 'systemd' / 'ble-esphome@.service'
ENV_EXAMPLE = ROOT / 'systemd' / 'ble-esphome.env.example'
README = ROOT / 'esphome_bridge' / 'README.md'
GITIGNORE = ROOT / '.gitignore'


def _unit_text():
    return TEMPLATE_UNIT.read_text()


def _env_text():
    return ENV_EXAMPLE.read_text()


class TestTemplateUnitStructure(unittest.TestCase):
    """Template unit has required per-instance env file and explicit flags."""

    def test_environment_file_uses_instance_specifier(self):
        # Each instance must load its own env file via %i specifier.
        self.assertIn('EnvironmentFile=/etc/ble-presence/%i.env', _unit_text())

    def test_exec_contains_required_flags(self):
        text = _unit_text()
        for flag in ('--host', '--sensor-id', '--collector',
                     '--min-interval', '--live'):
            self.assertIn(flag, text,
                          msg=f'ExecStart missing flag: {flag}')

    def test_exec_uses_env_vars(self):
        text = _unit_text()
        for var in ('${ESPHOME_HOST}', '${BLE_SENSOR_ID}',
                    '${BLE_COLLECTOR_URL}', '${BLE_MIN_INTERVAL}'):
            self.assertIn(var, text,
                          msg=f'ExecStart missing variable: {var}')

    def test_hardening_matches_installed_unit(self):
        text = _unit_text()
        for directive in ('NoNewPrivileges=yes',
                          'ProtectSystem=strict',
                          'ProtectHome=read-only',
                          'PrivateTmp=yes'):
            self.assertIn(directive, text,
                          msg=f'Hardening directive missing: {directive}')


class TestEnvExample(unittest.TestCase):
    """env.example has required keys and no real device credentials."""

    def test_required_keys_present(self):
        text = _env_text()
        for key in ('ESPHOME_HOST', 'BLE_SENSOR_ID',
                    'BLE_COLLECTOR_URL', 'BLE_MIN_INTERVAL'):
            self.assertIn(key, text,
                          msg=f'env.example missing key: {key}')

    def test_does_not_contain_real_device_id(self):
        # The real installed sensor ID must not appear in the example file.
        self.assertNotIn('20f218', _env_text(),
            msg='env.example must not contain real device ID ep1-20f218 / 20f218')


class TestReadme(unittest.TestCase):
    """README documents test instructions and the single-consumer warning."""

    def test_readme_exists(self):
        self.assertTrue(README.exists(),
                        msg='esphome_bridge/README.md not found')

    def test_readme_contains_test_command(self):
        text = README.read_text()
        self.assertIn('python -m unittest discover', text)
        self.assertIn("test_*.py", text)

    def test_readme_single_consumer_warning(self):
        text = README.read_text()
        # Must warn about exactly-one BLE consumer per device.
        self.assertIn('one BLE consumer', text,
            msg='README must warn about single BLE consumer per device')


class TestGitignore(unittest.TestCase):
    """.gitignore contains the new protection patterns."""

    def test_new_patterns_present(self):
        text = GITIGNORE.read_text()
        required = ['.env', '.env.*', '!.env.example',
                    '*.env', '*.bin', '*.elf',
                    '*.jsonl', 'captures/', 'backups/']
        for pat in required:
            self.assertIn(pat, text,
                          msg=f'.gitignore missing pattern: {pat}')


if __name__ == '__main__':
    unittest.main()
