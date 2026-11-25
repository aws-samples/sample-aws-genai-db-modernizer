# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""The credential scan's baseline pass stays main's rules (#2595).

``src/shared/secret_scan_baseline.py`` is main's key-value scan as of #2595, the first
pass of the scan's union (ADR-034 Decision 4). The differential test compares the
public scan against it, so an edit to it would move the reference and still pass:
this test pins its content.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

_BASELINE = Path(__file__).resolve().parents[3] / "src" / "shared" / "secret_scan_baseline.py"
_PINNED = "e30a18ec1391790bc229878159612e92af89d02ccd3c0addfa5d7c3b744366df"


def test_the_baseline_is_pinned_to_mains_rules() -> None:
    digest = hashlib.sha256(_BASELINE.read_bytes()).hexdigest()
    assert digest == _PINNED, (
        "src/shared/secret_scan_baseline.py is main's credential-scan rules as of #2595, the "
        "first pass of the scan's union (ADR-034 Decision 4). It changes only with a "
        "maintainer decision; fix the newer rules in src/shared/secret_scan.py instead. "
        f"Its sha256 is now {digest}."
    )
