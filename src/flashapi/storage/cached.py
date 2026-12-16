"""Read cache in front of a storage.

Only the two methods of the GET routes are cached; get and list_all stay fresh so that writes
and permission checks never decide on old data. The cache holds records as stored: the access
rules are applied to them on every request.
"""

from __future__ import annotations

import uuid

from flashapi.features.cache import CacheLayer, get_cache

_VERSION_TTL = 86400


class CachedStorage:
    def __init__(self, storage, ttl: int = 0) -> None:
        self._storage = storage
        self._ttl = ttl  # 0: no caching
        self._local = CacheLayer()

    def __getattr__(self, name):
        return getattr(self._storage, name)

    def cached_get(self, table, item_id, *, lookup_field="id"):
        return self._read(
            table, f"get:{lookup_field}:{item_id}",
            lambda: self._storage.get(table, item_id, lookup_field=lookup_field),
        )

    def cached_list_all(self, table, *, only_deleted=False):
        return self._read(
            table, f"list:{only_deleted}",
            lambda: self._storage.list_all(table, only_deleted=only_deleted),
        )

    def create(self, table, data):
        return self._write(table, self._storage.create(table, data))

    def update(self, table, item_id, data, *, lookup_field="id"):
        return self._write(table, self._storage.update(table, item_id, data, lookup_field=lookup_field))

    def delete(self, table, item_id, *, soft=True, lookup_field="id"):
        return self._write(table, self._storage.delete(table, item_id, soft=soft, lookup_field=lookup_field))

    def restore(self, table, item_id, *, lookup_field="id"):
        return self._write(table, self._storage.restore(table, item_id, lookup_field=lookup_field))

    def _backend(self):
        # register_cache() may be called after the application is built
        return get_cache() or self._local

    def _version(self, cache, table) -> str:
        key = f"flashapi:{table}:version"
        version = cache.get(key)
        if version is None:
            version = uuid.uuid4().hex
            cache.set(key, version, _VERSION_TTL)
        return version

    def _read(self, table, suffix, load):
        if not self._ttl:
            return load()
        cache = self._backend()
        key = f"flashapi:{table}:{self._version(cache, table)}:{suffix}"
        hit = cache.get(key)
        if hit is None:
            value = load()
            if value is None:
                return None
            hit = {"value": value}
            cache.set(key, hit, self._ttl)
        value = hit["value"]
        # copies: routes may add fields, which must not end up in the cache
        return [dict(item) for item in value] if isinstance(value, list) else dict(value)

    def _write(self, table, result):
        if self._ttl:
            # a new version makes every cached read of the table unreachable
            self._backend().set(f"flashapi:{table}:version", uuid.uuid4().hex, _VERSION_TTL)
        return result
