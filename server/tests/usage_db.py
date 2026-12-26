"""Isolate usage tests from any SQLite connection opened by a previous suite."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from server import config, db


class UsageDatabaseTestCase(unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        # db.connect() reuses its existing connection even after DB_PATH changes.
        # Restore both globals after closing only the connection opened by this test.
        for obj, name, value in ((config, 'DB_PATH', Path(tmp.name) / 'usage.db'),
                                 (db, '_conn', None)):
            override = patch.object(obj, name, value)
            override.start()
            self.addCleanup(override.stop)
        self.addCleanup(self._close_usage_db)

    @staticmethod
    def _close_usage_db() -> None:
        if db._conn is not None:
            db._conn.close()
