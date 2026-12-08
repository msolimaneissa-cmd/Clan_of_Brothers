"""Small helpers for keeping process-local state bounded.

These helpers intentionally evict oldest entries when capacity is reached. They
are suitable for disposable cooldown/index caches, not durable business state.
In-flight sets are different: their entries are never evicted because doing so
could permit duplicate operations; callers fail closed when their limit is full.
"""


class CacheCapacityError(RuntimeError):
    """A bounded in-flight set or lock cache has no safe eviction candidate."""


def bounded_store(mapping, key, value, *, max_entries):
    """Insert/update a dict entry at the newest position and enforce its limit."""
    _validate_limit(max_entries)
    mapping.pop(key, None)
    while len(mapping) >= max_entries:
        mapping.pop(next(iter(mapping)))
    mapping[key] = value
    return value


def bounded_get_or_create(mapping, key, factory, *, max_entries):
    """Return an existing value or create one while keeping a plain dict bounded."""
    _validate_limit(max_entries)
    if key in mapping:
        value = mapping.pop(key)
        mapping[key] = value
        trim_oldest(mapping, max_entries)
        return value
    while len(mapping) >= max_entries:
        mapping.pop(next(iter(mapping)))
    value = factory()
    mapping[key] = value
    return value


def bounded_nested_value(mapping, outer_key, inner_key, factory, *,
                         max_outer=16, max_entries=512):
    """Get/create a nested value under outer-key and total inner-entry bounds.

    Both levels use insertion order as a small LRU. If capacity is reached,
    the oldest inner entry is discarded; empty outer groups are removed.
    """
    _validate_limit(max_outer)
    _validate_limit(max_entries)
    outer = mapping.get(outer_key)
    if outer is None:
        while len(mapping) >= max_outer:
            mapping.pop(next(iter(mapping)))
        outer = {}
        mapping[outer_key] = outer
    else:
        mapping.pop(outer_key)
        mapping[outer_key] = outer

    if inner_key in outer:
        value = outer.pop(inner_key)
        outer[inner_key] = value
        while len(mapping) > max_outer:
            mapping.pop(next(iter(mapping)))
        trim_nested_oldest(mapping, max_entries)
        return mapping[outer_key][inner_key]

    while _nested_entry_count(mapping) >= max_entries:
        oldest_outer_key = next(iter(mapping))
        oldest_outer = mapping[oldest_outer_key]
        if oldest_outer:
            oldest_outer.pop(next(iter(oldest_outer)))
        if not oldest_outer:
            mapping.pop(oldest_outer_key)
        if outer_key not in mapping:
            # The requested group was itself the only group and its last entry
            # was evicted. Re-create it at the newest end of the ordered map.
            mapping[outer_key] = {}
            outer = mapping[outer_key]

    value = factory()
    mapping[outer_key][inner_key] = value
    return value


def bounded_nested_store(mapping, outer_key, inner_key, value, *,
                         max_outer=16, max_entries=512):
    """Insert/update a nested value while enforcing group and entry limits."""
    bounded_nested_value(
        mapping, outer_key, inner_key, lambda: value,
        max_outer=max_outer, max_entries=max_entries)
    mapping[outer_key][inner_key] = value
    return value


def bounded_append(mapping, key, value, *, max_entries, max_values):
    """Append to a per-key list with both an outer-key and per-list limit."""
    _validate_limit(max_values)
    values = bounded_get_or_create(mapping, key, list, max_entries=max_entries)
    values.append(value)
    if len(values) > max_values:
        del values[:-max_values]
    return values


def bounded_add(values, value, *, max_entries):
    """Add to an in-flight set only when its bounded capacity allows it."""
    _validate_limit(max_entries)
    if value in values:
        return False
    if len(values) >= max_entries:
        return False
    values.add(value)
    return True


def trim_oldest(mapping, max_entries):
    """Trim a dict to a hard limit and return the number of removed entries."""
    _validate_limit(max_entries)
    removed = 0
    while len(mapping) > max_entries:
        mapping.pop(next(iter(mapping)))
        removed += 1
    return removed


def trim_nested_oldest(mapping, max_entries):
    """Trim total nested entries and empty groups; return removed inner entries."""
    _validate_limit(max_entries)
    removed = 0
    while _nested_entry_count(mapping) > max_entries:
        outer_key = next(iter(mapping))
        outer = mapping[outer_key]
        if outer:
            outer.pop(next(iter(outer)))
            removed += 1
        if not outer:
            mapping.pop(outer_key)
    return removed


def get_or_create_lock(mapping, key, *, max_entries=128):
    """Reuse per-key locks, pruning only unlocked entries at capacity."""
    import asyncio

    _validate_limit(max_entries)
    lock = mapping.get(key)
    if lock is not None:
        mapping.pop(key)
        mapping[key] = lock
        return lock
    while len(mapping) >= max_entries:
        for old_key, old_lock in tuple(mapping.items()):
            if not old_lock.locked():
                mapping.pop(old_key, None)
                break
        else:
            raise CacheCapacityError("Lock capacity reached; refusing an unguarded operation")
    lock = asyncio.Lock()
    mapping[key] = lock
    return lock


def _nested_entry_count(mapping):
    return sum(len(items) for items in mapping.values())


def _validate_limit(value):
    if type(value) is not int or value < 1:
        raise ValueError("Cache limit must be a positive integer")
