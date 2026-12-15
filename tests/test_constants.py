"""Regexes in constants.py match ASCII only (M2: no Unicode digits)."""

from __future__ import annotations

import re

import pytest

from opencatalog import constants


@pytest.mark.parametrize("cid", [
    "c-\u0661\u0661\u0661\u0661\u0661\u0661\u0661\u0661\u0661\u0661\u0661\u0661\u0661-x",
    "c-" + "\uff11" * 13 + "-x",  # fullwidth digits
    "c-123456789012\u0663-x",
])
def test_cmd_id_rejects_unicode_digits(cid):
    assert constants.CMD_ID_RE.fullmatch(cid) is None


def test_cmd_id_accepts_ascii():
    m = constants.CMD_ID_RE.fullmatch("c-1734200000000-ab12")
    assert m is not None and m.group(1) == "1734200000000"


def test_no_unicode_classes_in_constants():
    """No \\d, \\w or \\s anywhere: they match far more than ASCII in str patterns."""
    for name, value in vars(constants).items():
        if isinstance(value, re.Pattern):
            assert not re.search(r"\\[dws]", value.pattern, re.IGNORECASE), name
