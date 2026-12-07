from __future__ import annotations

import pytest

from adw.domain.work import (
    child_item,
    department_of,
    depth,
    is_below,
    is_root_item,
    item_path,
    leaf_id,
    parent_item,
    root_item,
)


def test_a_work_item_id_is_composed_from_its_parent_and_read_back():
    """The ledger and the branch names hold these ids: a run started before a change must still resume."""
    task = child_item(child_item(child_item("W1", "develop"), "backend"), "K1")
    assert task == "W1/develop/backend/K1"
    assert item_path(task) == ["W1", "develop", "backend", "K1"]
    assert (parent_item(task), leaf_id(task)) == ("W1/develop/backend", "K1")
    assert (root_item(task), department_of(task)) == ("W1", "develop")
    assert [depth(item) for item in ("W1", "W1/develop", "W1/develop/backend", task)] == [1, 2, 3, 4]


def test_a_root_item_has_no_parent_and_no_department():
    assert is_root_item("W1") and not is_root_item("W1/develop")
    assert (parent_item("W1"), root_item("W1"), leaf_id("W1")) == ("W1", "W1", "W1")
    with pytest.raises(IndexError):
        department_of("W1")


def test_an_item_is_below_its_ancestors_only():
    assert is_below("W1/develop", "W1") and is_below("W1/develop/backend/K1", "W1/develop")
    assert not is_below("W1", "W1")
    assert not is_below("W10/develop", "W1")  # an id that only starts with the ancestor's is another item
    assert not is_below("W1", "W1/develop")
