"""Synthetic cgroup files; never access host data in tests."""
import tempfile
import unittest
from pathlib import Path

import runtime_health


class RuntimeMemoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='cb-memory-fixture-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def put(self, name, value):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value, encoding='ascii')

    def test_v2_reports_finite_usage_and_limit(self):
        self.put('memory.current', '104857600\n')
        self.put('memory.max', '268435456\n')
        self.assertEqual(runtime_health.cgroup_memory(str(self.root)), (104857600, 268435456))

    def test_v2_unlimited_or_invalid_limit_is_unknown(self):
        self.put('memory.current', '42')
        for value in ('max', '0', '-4', 'NaN', '9'*80):
            with self.subTest(value=value):
                self.put('memory.max', value)
                self.assertEqual(runtime_health.cgroup_memory(str(self.root)), (42, None))

    def test_v1_unlimited_sentinel_is_unknown(self):
        self.put('memory/memory.usage_in_bytes', '123')
        self.put('memory/memory.limit_in_bytes', '9223372036854771712')
        self.assertEqual(runtime_health.cgroup_memory(str(self.root)), (123, None))
        self.put('memory/memory.limit_in_bytes', '268435456')
        self.assertEqual(runtime_health.cgroup_memory(str(self.root)), (123, 268435456))

    def test_missing_and_bad_usage_not_treated_as_zero(self):
        self.assertEqual(runtime_health.cgroup_memory(str(self.root)), (None, None))
        self.put('memory.current', 'garbage')
        self.put('memory.max', '123')
        self.assertEqual(runtime_health.cgroup_memory(str(self.root)), (None, 123))
