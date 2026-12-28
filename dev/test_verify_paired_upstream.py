"""上游 PR 检查的离线回归。正向打包由工作流用固定发布包执行。"""
from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest import mock

from dev import verify_paired_upstream as verify


def _archive(entries: dict[str, bytes | None]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w:gz') as archive:
        for name, data in entries.items():
            member = tarfile.TarInfo(name)
            if data is None:
                member.type = tarfile.SYMTYPE
                member.linkname = '../outside'
                archive.addfile(member)
            else:
                member.size = len(data)
                archive.addfile(member, io.BytesIO(data))
    return buf.getvalue()


class VerifyPairedUpstreamTests(unittest.TestCase):
    def test_release_asset_must_match_both_the_pin_and_the_replayed_source(self) -> None:
        with tempfile.TemporaryDirectory() as path, mock.patch.object(verify, 'DEV', Path(path)):
            root = Path(path)
            source = root / 'replay'
            source.mkdir()
            (source / 'go.mod').write_bytes(b'module sample\n')
            uid = verify.tree_id(source)
            payload = _archive({verify.TOP + '/go.mod': b'module sample\n',
                                verify.TOP + '/.upstream-id': uid.encode()})
            pin = dict(sha256=hashlib.sha256(payload).hexdigest(), upstream_id=uid)
            (root / 'upstream-source.json').write_text(json.dumps(pin), encoding='utf-8')
            asset = root / 'artifact.tar.gz'
            asset.write_bytes(b'wrong file')
            with self.assertRaisesRegex(ValueError, '附件摘要'):
                verify._release_source(asset, source, root)
            asset.write_bytes(payload)
            (source / 'go.mod').write_bytes(b'module changed\n')
            with self.assertRaisesRegex(ValueError, '补丁重放'):
                verify._release_source(asset, source, root)
            (source / 'go.mod').write_bytes(b'module sample\n')
            self.assertEqual(verify.tree_id(verify._release_source(asset, source, root)), uid)

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.dest = self.root / 'unpacked'

    def test_checks_hash_before_parsing_tar(self) -> None:
        path = self.root / 'damaged.tar.gz'
        path.write_bytes(b'not an archive')
        with self.assertRaisesRegex(ValueError, 'SHA256'):
            verify._baseline(path, self.dest)
        self.assertFalse(self.dest.exists())

    def test_baseline_uses_published_id_independent_of_host_file_order(self) -> None:
        # v2.13.2 在 Windows 生成，Linux 原生路径会将 ISSUE_TEMPLATE 排在 actions 前。
        expected = hashlib.sha256(
            b'.github/actions/check.py\0action\0.github/ISSUE_TEMPLATE/bug.yml\0bug\0'
            b'cmd/a.go\0main\0LICENSE\0notice\0').hexdigest()
        path = self.root / 'release.tar.gz'
        data = _archive({
            verify.BASE + '/.upstream-id': expected.encode(),
            verify.BASE + '/.github/ISSUE_TEMPLATE/bug.yml': b'bug',
            verify.BASE + '/.github/actions/check.py': b'action',
            verify.BASE + '/LICENSE': b'notice',
            verify.BASE + '/cmd/a.go': b'main',
        })
        path.write_bytes(data)
        with (mock.patch.object(verify, 'SHA256', hashlib.sha256(data).hexdigest()),
              mock.patch.object(verify, 'UPSTREAM_ID', expected)):
            verify._baseline(path, self.dest)
            with (mock.patch.object(verify, 'UPSTREAM_ID', 'other-id'),
                  self.assertRaisesRegex(ValueError, '上游标识')):
                verify._baseline(path, self.root / 'again')

    def test_extracts_only_upstream_and_checks_contents(self) -> None:
        expected = hashlib.sha256(b'go.mod\0module fake\n\0').hexdigest()
        entries = {'manager/server/app.py': b'ignored',
                   'manager/upstream/.upstream-id': expected.encode(),
                   'manager/upstream/go.mod': b'module fake\n'}
        tree = verify._extract(_archive(entries), self.dest, 'manager/upstream', expected)
        self.assertFalse((tree.parent / 'server').exists())
        entries['manager/upstream/go.mod'] = b'module tampered\n'
        with self.assertRaisesRegex(ValueError, '源码内容'):
            verify._extract(_archive(entries), self.root / 'again', 'manager/upstream', expected)

    def test_rejects_paths_and_links(self) -> None:
        for i, (name, content) in enumerate([('../outside', b''), ('..\\outside', b''),
                                             ('C:/outside', b''), ('link', None)]):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, '不安全'):
                verify._extract(_archive({'src/' + name: content}), self.root / str(i), 'src', '')

    def test_existing_patches_cannot_be_silently_deleted_or_rewritten(self) -> None:
        patch = self.root / 'old.patch'
        (self.root / verify.MANIFEST_NAME).write_text(
            json.dumps({patch.name: hashlib.sha256(b'original').hexdigest()}), encoding='utf-8')
        with mock.patch.object(verify, 'PATCHES', self.root):
            for state in ('deleted', 'rewritten'):
                if state == 'rewritten':
                    patch.write_bytes(b'changed')
                with self.subTest(state=state), self.assertRaisesRegex(ValueError, 'old.patch'):
                    verify._replay(self.root, self.root)

    def test_new_patch_must_apply_even_if_its_added_lines_already_exist(self) -> None:
        # apply_patches 兼容旧资产的内容回退不能掩盖新补丁上下文不匹配。
        (self.root / 'old.patch').write_bytes(b'original')
        (self.root / 'new.patch').write_bytes(b'out of date')
        manifest = {'old.patch': hashlib.sha256(b'original').hexdigest()}
        (self.root / verify.MANIFEST_NAME).write_text(json.dumps(manifest), encoding='utf-8')
        with (mock.patch.object(verify, 'PATCHES', self.root),
              mock.patch.object(verify.subprocess, 'run'),
              mock.patch.object(verify, 'apply_patches', return_value=[
                  'already applied: new.patch', 'already applied: old.patch']),
              self.assertRaisesRegex(ValueError, 'new.patch')):
            verify._replay(self.root, self.root)
