'''
Copyright (c) 2019–present Georgia Cyber Warfare Range
Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at
    http://www.apache.org/licenses/LICENSE-2.0
Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
'''
import os
import tempfile
import unittest
from hashlib import sha256
from core.hash import Hash, HashData, HashFile, HashLargeFile

'''
@name HashTestCase
@description this is the test case for all User classes
'''
class HashTestCase(unittest.TestCase):
    def setUp(self):
        pass

    def test_hash(self):
        starting_string: str = "test"
        expected_result = "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08"
        data_hasher = HashData(starting_string.encode())
        self.assertEqual(data_hasher.result, expected_result)

    def _tmp(self, data: bytes) -> str:
        fd, path = tempfile.mkstemp()
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        self.addCleanup(os.remove, path)
        return path

    def test_hash_file_matches_known_digest(self):
        path = self._tmp(b"test")
        self.assertEqual(
            HashFile(path).result,
            "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08",
        )

    def test_hash_large_file_spans_multiple_chunks(self):
        data = os.urandom(5000)
        path = self._tmp(data)
        self.assertEqual(HashLargeFile(path, chunk_size=1024).result, sha256(data).hexdigest())

    def test_hash_large_file_equals_hash_file(self):
        path = self._tmp(b"openuba" * 1000)
        self.assertEqual(HashLargeFile(path).result, HashFile(path).result)

    def test_hash_empty_file(self):
        path = self._tmp(b"")
        self.assertEqual(HashLargeFile(path).result, sha256(b"").hexdigest())

    def test_hash_missing_file_raises(self):
        with self.assertRaises(FileNotFoundError):
            HashLargeFile("/nonexistent/openuba/file")
