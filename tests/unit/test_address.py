from __future__ import annotations

import pytest

from src.domain.address import (
    DIRECTOR,
    HR,
    KIND_DIVISION,
    KIND_LEADER,
    KIND_MANAGER,
    KIND_PLANNER,
    KIND_WORKER,
    LOG,
    RUNTIME,
    USER,
    division_address,
    is_kind,
    kind_of,
    leader_address,
    manager_address,
    planner_address,
    team_of,
    team_unit,
    unit_of,
    unit_path,
    worker_address,
)
from src.domain.envelope import PASSIVE_ADDRESSES
from src.domain.seed import default_registry


def test_the_addresses_the_ledger_records_keep_their_form():
    """The ledger and Discord hold these strings: a run started before a change must still resume."""
    assert (DIRECTOR, HR, USER, LOG, RUNTIME) == ("director", "hr", "user", "log", "runtime")
    assert division_address("engineering") == "div:engineering"
    assert manager_address("develop") == "mgr:develop"
    assert planner_address("develop") == "pln:develop"
    assert leader_address("develop", "backend") == "ldr:develop/backend"
    assert worker_address("develop", "backend", "alice") == "wkr:develop/backend/alice"
    assert PASSIVE_ADDRESSES == {"user", "log"}


def test_an_address_is_read_back_into_its_kind_and_the_ids_of_its_unit():
    assert kind_of("wkr:develop/backend/alice") == KIND_WORKER == "wkr"
    assert unit_of("wkr:develop/backend/alice") == "develop/backend/alice"
    assert unit_path("wkr:develop/backend/alice") == ["develop", "backend", "alice"]
    assert (kind_of("ldr:develop/backend"), unit_path("ldr:develop/backend")) == (KIND_LEADER, ["develop", "backend"])
    assert (kind_of("mgr:develop"), unit_of("mgr:develop")) == (KIND_MANAGER, "develop")
    assert (kind_of("pln:develop"), unit_path("pln:develop")) == (KIND_PLANNER, ["develop"])
    assert (kind_of("div:engineering"), unit_of("div:engineering")) == (KIND_DIVISION, "engineering")
    assert unit_of("mgr:a:b") == "a:b"  # only the first separator ends the kind


def test_a_one_word_address_is_its_own_kind_and_has_no_unit():
    for address in (DIRECTOR, HR, USER, LOG, RUNTIME):
        assert kind_of(address) == address
        assert not any(is_kind(address, kind) for kind in (KIND_DIVISION, KIND_MANAGER, KIND_LEADER, address))
        with pytest.raises(IndexError):
            unit_of(address)
        with pytest.raises(IndexError):
            unit_path(address)


def test_a_team_unit_is_the_unit_of_its_leader_and_is_read_back():
    assert team_unit("develop", "backend") == "develop/backend" == unit_of(leader_address("develop", "backend"))
    assert team_of("develop/backend") == ("develop", "backend")
    assert team_of(team_unit("", "")) == ("", "")
    for not_a_team in ("develop", "develop/backend/alice"):
        with pytest.raises(ValueError):
            team_of(not_a_team)


def test_is_kind_tells_the_agent_kinds_apart():
    assert is_kind("mgr:develop", KIND_MANAGER) and not is_kind("mgr:develop", KIND_DIVISION)
    assert is_kind("wkr:develop/core/alice", KIND_WORKER) and not is_kind("wkr:develop/core/alice", KIND_LEADER)
    assert not is_kind("mgrx:develop", KIND_MANAGER)


def test_every_agent_of_the_registry_is_addressed_by_these_functions():
    org = default_registry()
    addresses = {address for address, _spec in org.all_agents()}
    expected = {division_address(d.id) for d in org.divisions if d.agent is not None}
    for dept in org.departments:
        expected |= {manager_address(dept.id), planner_address(dept.id)}
        for team in dept.teams:
            expected.add(leader_address(dept.id, team.id))
            expected |= {worker_address(dept.id, team.id, w.id) for w in team.workers}
    assert addresses == expected and addresses
