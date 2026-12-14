"""Synthetic boundary tests for disposable process-local caches and locks."""
import asyncio

import pytest

import runtime_cache


def test_bounded_store_refreshes_order_and_never_exceeds_capacity():
    cache = {"oldest": 1, "middle": 2}
    runtime_cache.bounded_store(cache, "oldest", 3, max_entries=2)
    assert cache == {"middle": 2, "oldest": 3}
    runtime_cache.bounded_store(cache, "new", 4, max_entries=2)
    assert cache == {"oldest": 3, "new": 4}
    assert runtime_cache.trim_oldest(cache, 1) == 1
    assert cache == {"new": 4}


def test_bounded_append_limits_both_channel_count_and_values():
    cache = {}
    for value in range(5):
        items = runtime_cache.bounded_append(
            cache, "room-a", value, max_entries=2, max_values=3)
    assert cache["room-a"] == [2, 3, 4]
    assert items == [2, 3, 4]

    runtime_cache.bounded_append(cache, "room-b", 9, max_entries=2, max_values=3)
    runtime_cache.bounded_append(cache, "room-c", 10, max_entries=2, max_values=3)
    assert len(cache) == 2
    assert "room-a" not in cache
    assert cache["room-b"] == [9]
    assert cache["room-c"] == [10]


def test_bounded_nested_values_enforce_outer_and_total_inner_limits():
    cache = {}
    runtime_cache.bounded_nested_store(cache, "g1", 1, "a", max_outer=2, max_entries=3)
    runtime_cache.bounded_nested_store(cache, "g1", 2, "b", max_outer=2, max_entries=3)
    runtime_cache.bounded_nested_store(cache, "g2", 3, "c", max_outer=2, max_entries=3)
    runtime_cache.bounded_nested_store(cache, "g2", 4, "d", max_outer=2, max_entries=3)
    assert len(cache) <= 2
    assert sum(map(len, cache.values())) == 3
    assert cache["g2"] == {3: "c", 4: "d"}
    runtime_cache.bounded_nested_store(cache, "g3", 5, "e", max_outer=2, max_entries=3)
    assert set(cache) == {"g2", "g3"}
    assert sum(map(len, cache.values())) == 3
    assert cache["g3"][5] == "e"


def test_bounded_nested_value_factory_and_trim_remove_only_disposable_entries():
    cache = {}
    calls = []

    def factory():
        calls.append("called")
        return []

    first = runtime_cache.bounded_nested_value(
        cache, 1, 2, factory, max_outer=2, max_entries=2)
    first.append("state")
    same = runtime_cache.bounded_nested_value(
        cache, 1, 2, factory, max_outer=2, max_entries=2)
    runtime_cache.bounded_nested_store(cache, 1, 3, ["new"], max_outer=2, max_entries=2)
    assert same == ["state"]
    assert calls == ["called"]
    assert sum(map(len, cache.values())) == 2
    assert runtime_cache.trim_nested_oldest(cache, 1) == 1
    assert sum(map(len, cache.values())) == 1


def test_inflight_add_fails_closed_without_evicting_running_work():
    inflight = {"running"}
    assert runtime_cache.bounded_add(inflight, "duplicate", max_entries=2)
    assert not runtime_cache.bounded_add(inflight, "duplicate", max_entries=2)
    assert not runtime_cache.bounded_add(inflight, "third", max_entries=2)
    assert inflight == {"running", "duplicate"}


def test_lock_cache_evicts_only_unlocked_locks_and_fails_when_all_are_held():
    async def scenario():
        locks = {}
        first = runtime_cache.get_or_create_lock(locks, "first", max_entries=2)
        runtime_cache.get_or_create_lock(locks, "second", max_entries=2)
        async with first:
            third = runtime_cache.get_or_create_lock(locks, "third", max_entries=2)
            assert "second" not in locks
            assert locks["first"] is first
            assert locks["third"] is third

        held = {}
        one = runtime_cache.get_or_create_lock(held, 1, max_entries=2)
        two = runtime_cache.get_or_create_lock(held, 2, max_entries=2)
        async with one:
            async with two:
                with pytest.raises(runtime_cache.CacheCapacityError):
                    runtime_cache.get_or_create_lock(held, 3, max_entries=2)
        assert set(held) == {1, 2}

    asyncio.run(scenario())


def test_invalid_cache_limits_are_rejected():
    with pytest.raises(ValueError):
        runtime_cache.bounded_store({}, "x", 1, max_entries=0)
    with pytest.raises(ValueError):
        runtime_cache.bounded_append({}, "x", 1, max_entries=1, max_values=0)
    with pytest.raises(ValueError):
        runtime_cache.bounded_add(set(), "x", max_entries=True)
