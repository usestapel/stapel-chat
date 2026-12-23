"""A cache backend that stands for one shared between processes.

The suite's default cache is per-process, which the viewing lease refuses to
use; this one behaves the same and is recognised as shared.
"""
from django.core.cache.backends.locmem import LocMemCache

SHARED_CACHES = {
    "default": {"BACKEND": "stapel_chat.tests.shared_cache.SharedCache"}
}


class SharedCache(LocMemCache):
    pass


class DeadCache(LocMemCache):
    """The backend of a cache server that is down."""

    def get(self, *args, **kwargs):
        raise OSError("cache is down")

    set = delete = get


DEAD_CACHES = {"default": {"BACKEND": "stapel_chat.tests.shared_cache.DeadCache"}}
