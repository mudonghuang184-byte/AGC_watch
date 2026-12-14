# -*- coding: utf-8 -*-
"""离线备料检查：不运行联网脚本，只解析临时创建的本地 wheel，不安装。"""

import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[2]


def _fixture_wheel(vendor, name, depends=''):
    info = name + '-1.dist-info/'
    with ZipFile(vendor / (name + '-1-py3-none-any.whl'), 'w') as wheel:
        metadata = 'Metadata-Version: 2.1\nName: %s\nVersion: 1\n' % name
        if depends:
            metadata += 'Requires-Dist: %s\n' % depends
        wheel.writestr(info + 'METADATA', metadata)
        wheel.writestr(info + 'WHEEL', 'Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n')
        wheel.writestr(info + 'RECORD', '')


class OfflineDependencyTest(unittest.TestCase):
    def test_same_manifest_and_no_index_fallback(self):
        prepare = (ROOT / 'prepare_vendor.bat').read_text(encoding='utf-8')
        install = (ROOT / 'install_deps.bat').read_text(encoding='utf-8')
        self.assertIn('-r requirements.txt', prepare)
        self.assertIn('call install_deps.bat --check', prepare)
        self.assertIn('-r requirements.txt', install)
        self.assertNotIn('https://', install)
        self.assertIn('--no-index --find-links=vendor --only-binary=:all:', install)
        self.assertIn('--disable-pip-version-check', install)
        self.assertIn('--dry-run --ignore-installed', install)
        self.assertIn('-m pip %PIP_FLAGS% check', install)

    @unittest.skipUnless(os.name == 'nt', '交付脚本仅用于 Windows')
    def test_offline_check_requires_transitive_wheels(self):
        with TemporaryDirectory() as folder:
            project = Path(folder)
            shutil.copy2(ROOT / 'install_deps.bat', project)
            (project / 'requirements.txt').write_text('agcfixture==1\n', encoding='utf-8')
            vendor = project / 'vendor'
            vendor.mkdir()

            def check():
                path = str(Path(sys.executable).parent) + os.pathsep + os.environ['PATH']
                return subprocess.run(['cmd.exe', '/d', '/c', 'install_deps.bat', '--check'],
                                      cwd=project, env=dict(os.environ, PATH=path),
                                      stdin=subprocess.DEVNULL, capture_output=True, timeout=30)

            self.assertNotEqual(check().returncode, 0)
            _fixture_wheel(vendor, 'agcfixture', 'agcfixturedep')
            missing = check()
            self.assertNotEqual(missing.returncode, 0)
            self.assertIn(b'agcfixturedep', missing.stderr)
            _fixture_wheel(vendor, 'agcfixturedep')
            complete = check()
            self.assertEqual(complete.returncode, 0, complete.stderr)
            self.assertIn(b'Would install', complete.stdout)
            self.assertFalse((project / '.venv').exists())


if __name__ == '__main__':
    unittest.main()
