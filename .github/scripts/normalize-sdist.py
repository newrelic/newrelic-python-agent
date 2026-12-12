#!/usr/bin/env python
# Copyright 2010 New Relic, Inc.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Repack sdist tarballs in place so identical sources produce identical bytes.

setuptools ignores SOURCE_DATE_EPOCH when building an sdist, so the tarball picks up build-time
gzip header and member mtimes, plus the build user's uid/gid and umask. This rewrites each archive
with sorted members, a fixed mtime of SOURCE_DATE_EPOCH, root ownership, and normalized modes.

Usage: SOURCE_DATE_EPOCH=<epoch> python normalize-sdist.py dist/*.tar.gz
"""

import gzip
import io
import os
import stat
import sys
import tarfile
from pathlib import Path


def normalize_member(member, epoch):
    member.mtime = epoch
    member.uid = member.gid = 0
    member.uname = member.gname = ""
    member.pax_headers = {}
    if member.isdir() or member.mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH):
        member.mode = 0o755
    else:
        member.mode = 0o644
    return member


def normalize_sdist(path, epoch):
    with tarfile.open(path, "r:gz") as src:
        members = sorted(src.getmembers(), key=lambda m: m.name)
        contents = {m.name: src.extractfile(m).read() for m in members if m.isfile()}

    tmp_path = path.with_name(f"{path.name}.tmp")
    with (
        tmp_path.open("wb") as raw,
        gzip.GzipFile(
            filename=path.name.removesuffix(".gz"), mode="wb", compresslevel=9, fileobj=raw, mtime=epoch
        ) as gz,
        tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as dst,
    ):
        for member in members:
            data = contents.get(member.name)
            dst.addfile(normalize_member(member, epoch), io.BytesIO(data) if data is not None else None)
    tmp_path.replace(path)


def main(paths):
    epoch = os.environ.get("SOURCE_DATE_EPOCH")
    if not epoch:
        sys.exit("SOURCE_DATE_EPOCH must be set.")
    if not paths:
        sys.exit("Usage: SOURCE_DATE_EPOCH=<epoch> python normalize-sdist.py dist/*.tar.gz")

    for path in paths:
        normalize_sdist(Path(path), int(epoch))
        print(f"Normalized {path}")


if __name__ == "__main__":
    main(sys.argv[1:])
