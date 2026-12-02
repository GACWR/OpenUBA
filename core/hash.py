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
from hashlib import sha256
import logging

CHUNK_SIZE = 1024 * 1024


def _hash_file_chunked(filename, chunk_size: int = CHUNK_SIZE) -> str:
    sha256_hash = sha256()
    with open(filename, "rb") as f:
        for block in iter(lambda: f.read(chunk_size), b""):
            sha256_hash.update(block)
    return sha256_hash.hexdigest()

'''
@name Hash
@description
'''
class Hash():
    def __init__(self):
        pass

    def hash(self, bytes):
        return sha256(bytes)

'''
@name HashData
@description hash a str
'''
class HashData(Hash):
    def __init__(self, bytes):
        self.result: str = self.hash(bytes).hexdigest()

'''
@name HashFile
@description hash a file's contents (streamed in chunks, safe for large files)
'''
class HashFile(Hash):
    def __init__(self, filename):
        self.result: str = _hash_file_chunked(filename)

'''
@name HashLargeFile
@description hash a large file without loading it into memory
'''
class HashLargeFile(Hash):
    def __init__(self, filename, chunk_size: int = CHUNK_SIZE):
        self.result: str = _hash_file_chunked(filename, chunk_size)
