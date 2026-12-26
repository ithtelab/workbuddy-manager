"""发布标签只作数据传入，受限于发布目录与镜像标签共同支持的格式。"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml


_WORKFLOWS = Path(__file__).resolve().parents[2] / '.github' / 'workflows'


class WorkflowTest(unittest.TestCase):
    def test_checkouts_do_not_persist_credentials(self) -> None:
        for path in _WORKFLOWS.glob('*.yml'):
            workflow = yaml.safe_load(path.read_text(encoding='utf-8'))
            for job in workflow['jobs'].values():
                for step in job.get('steps', []):
                    if step.get('uses', '').startswith('actions/checkout@'):
                        self.assertIs(step.get('with', {}).get('persist-credentials'), False, path)

    @unittest.skipUnless(shutil.which('bash'), '需要 Bash 执行标签解析步骤')
    def test_release_and_image_workflows_validate_before_writing_outputs(self) -> None:
        for name, job in [('release', 'release'), ('publish-images', 'promote')]:
            workflow = yaml.safe_load((_WORKFLOWS / f'{name}.yml').read_text(encoding='utf-8'))
            steps = workflow['jobs'][job]['steps']
            step = next(s for s in steps if s.get('id') == 'vars')
            self.assertIn('TAG', step['env'])
            self.assertNotIn('${{', step['run'], '外部输入只能通过环境变量传入脚本')
            for tag in ('v2.12.13', 'v2.13.0-rc.1', '', 'main', 'v1/2/3', 'v2.0.0\nextra=1',
                        'v1.0.0-' + 'x' * 115):
                with self.subTest(workflow=name, tag=tag), tempfile.TemporaryDirectory() as tmp:
                    result = subprocess.run(
                        ['bash', '-eu', '-c', step['run']], cwd=tmp, timeout=10,
                        env={**os.environ, 'TAG': tag, 'GITHUB_OUTPUT': 'result.txt',
                             'GITHUB_REPOSITORY_OWNER': 'TestOwner'},
                        capture_output=True, encoding='utf-8',
                    )
                    output = Path(tmp) / 'result.txt'
                    if tag in ('v2.12.13', 'v2.13.0-rc.1'):
                        self.assertEqual(result.returncode, 0, result.stderr)
                        lines = output.read_text(encoding='utf-8').splitlines()
                        self.assertIn(f'tag={tag}', lines)
                        self.assertIn(f'version={tag[1:]}', lines)
                    else:
                        self.assertNotEqual(result.returncode, 0)
                        self.assertFalse(output.exists())
