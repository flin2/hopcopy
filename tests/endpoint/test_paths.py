# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

import os

import pytest

from hopcopy.endpoint.paths import operand_facts
from hopcopy.endpoint.server import OpError


def test_operand_facts_counts_selected_subtree_and_ancestors(tmp_path):
    source = tmp_path / "source"
    (source / "nested" / "chosen").mkdir(parents=True)
    (source / "nested" / "chosen" / "one.txt").write_bytes(b"123")
    (source / "nested" / "other.txt").write_bytes(b"ignored")

    facts = operand_facts("source", str(source), ["nested/chosen"])

    assert facts["path"] == str(source)
    assert facts["type"] == "directory"
    assert facts["bytes"] == 3
    assert facts["files"] == 1
    assert facts["entries"] == 4


def test_source_final_symlink_is_refused(tmp_path):
    target = tmp_path / "target.txt"
    target.write_text("payload", encoding="utf-8")
    link = tmp_path / "link"
    os.symlink(target, link)

    with pytest.raises(OpError) as caught:
        operand_facts("source", str(link), None)

    assert caught.value.code == "unsupported_source"
    assert str(target) in caught.value.message


def test_selected_missing_path_is_refused(tmp_path):
    source = tmp_path / "source"
    source.mkdir()

    with pytest.raises(OpError) as caught:
        operand_facts("source", str(source), ["missing.txt"])

    assert caught.value.code == "selection_missing"


def test_destination_requires_existing_directory_parent(tmp_path):
    with pytest.raises(OpError) as caught:
        operand_facts("destination", str(tmp_path / "missing" / "payload"), None)

    assert caught.value.code == "destination_parent_missing"
