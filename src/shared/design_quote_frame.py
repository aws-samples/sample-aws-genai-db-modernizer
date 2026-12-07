# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""The frame a deliverable quotes a design's words in (#2609, #2655).

``design_text.design_quote_sentence`` writes ``The <name> schema design <verb>
“<quote>”.``; this module reads it back. It imports nothing of the project, so the
grounding that routing reaches can find a quote without reaching the risk rules.
"""

from __future__ import annotations

import re

# The verbs a design quote is framed with: ``says`` for a reason (a risk's
# description), ``suggests`` for a fix (its mitigation, #2655).
DESIGN_QUOTE_VERBS = ("says", "suggests")

_DESIGN_QUOTE_RE = re.compile(
    r"(?P<lead>(?<![^\s:])The [^“”]{1,60}? schema design (?:"
    + "|".join(DESIGN_QUOTE_VERBS)
    + r") )“(?P<quote>[^“”]*)”\.(?=\s|$)"
)


def split_design_quote(text: str) -> tuple[str, str, str, str] | None:
    """``(before, lead, quote, after)`` for a text holding a ``design_quote_sentence``
    (an unsupported pattern's risk puts its label before it), or ``None``. The quote
    holds no quote mark of its own, so the frame is found by its structure: a renderer
    that splits sentences keeps the quote whole."""
    m = _DESIGN_QUOTE_RE.search(text)
    if m is None:
        return None
    return text[: m.start()], m.group("lead"), m.group("quote"), text[m.end() :].strip()
