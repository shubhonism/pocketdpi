from decimal import Decimal

from hypothesis import given, settings
from hypothesis import strategies as st

from pocketdpi.state import parse_amount
from pocketdpi.world import build_world, make_uin, valid_uin


def test_same_seed_same_country():
    assert build_world(7, 120) == build_world(7, 120)
    assert build_world(7, 120) != build_world(8, 120)


def test_test_people_never_change():
    first, second = build_world(1).test_people(), build_world(99, 500).test_people()
    assert first == second
    assert len(first) == 11


@settings(max_examples=25, deadline=None)
@given(seed=st.integers(0, 10_000), people=st.integers(11, 400))
def test_country_is_consistent(seed, people):
    world = build_world(seed, people)
    assert len(world.people) == people
    assert all(valid_uin(uin) for uin in world.people)
    assert all(person.phone.startswith("+999") for person in world.people.values())
    members = [uin for household in world.households.values() for uin in household.member_uins]
    assert sorted(members) == sorted(world.people)
    for uin, fa in world.mapper.items():
        assert world.accounts[fa].owner_uin == uin


@given(serial=st.integers(0, 99_999_999), position=st.integers(0, 9), change=st.integers(1, 9))
def test_check_digit_catches_any_single_typo(serial, position, change):
    uin = make_uin(serial)
    digit = str((int(uin[position]) + change) % 10)
    assert valid_uin(uin)
    assert not valid_uin(uin[:position] + digit + uin[position + 1 :])


def test_amounts():
    assert parse_amount("50.00") == Decimal("50")
    for bad in ("0", "-1.00", "1.001", "NaN", "Infinity", "1e400000", "", "ten", 5, None):
        assert parse_amount(bad) is None, bad
