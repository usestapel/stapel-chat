import os


def _optional_test_apps() -> tuple:
    from importlib.util import find_spec

    # stapel-cdn too, so the attachment seam (tests/test_cdn_seam.py) runs
    # against the real describe, signer and signed-media route.
    found = [
        app
        for app in ("stapel_moderation", "stapel_cdn", "stapel_profiles")
        if find_spec(app)
    ]
    if find_spec("stapel_workspaces"):
        # Its migrations depend on core's event store.
        found += ["stapel_core.django.eventstore", "stapel_workspaces"]
    return tuple(found)


def pytest_configure(config):
    from django.conf import settings
    if not settings.configured:
        # Single source of truth for this block lives in _codegen_settings.py so
        # the test harness and the contract-emission harness (make contract) can
        # never drift (contract-pipeline.md §3).
        from stapel_chat._codegen_settings import settings_kwargs

        # stapel-moderation is an OPTIONAL dependency of this module (see
        # moderation.py); the tests install it so the seam is proven against
        # the real queue rather than a stand-in for it.
        settings.configure(**settings_kwargs(extra_apps=_optional_test_apps()))
        import django
        django.setup()

        from stapel_core.comm.schemas import autoload_schemas
        autoload_schemas()

        # autoload_schemas only registers emits/ + functions/. Register the
        # consumes/ contracts too so a test emitting an event we subscribe to
        # is schema-validated against the documented shape, not delivered
        # unchecked. (Same as stapel-listings' harness.)
        import json
        from pathlib import Path

        from stapel_core.comm.registry import action_registry

        consumes = Path(__file__).resolve().parent / "schemas" / "consumes"
        for schema_file in sorted(consumes.glob("*.json")):
            action_registry.register_schema(
                schema_file.stem,
                json.loads(schema_file.read_text(encoding="utf-8")),
            )


import pytest  # noqa: E402

#: The skip reason of a PostgreSQL-only test (stapel-core's convention).
POSTGRES_ONLY_REASON = "needs a real Postgres"


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    """With STAPEL_TEST_DATABASE_URL set, a PostgreSQL-only test (marker
    ``postgres``, or the reason above) that skips is an error: the PostgreSQL
    job cannot go green by not running them."""
    outcome = yield
    report = outcome.get_result()
    if not report.skipped or not os.environ.get("STAPEL_TEST_DATABASE_URL"):
        return
    longrepr = report.longrepr
    reason = longrepr[2] if isinstance(longrepr, tuple) and len(longrepr) == 3 else str(longrepr)
    if item.get_closest_marker("postgres") or POSTGRES_ONLY_REASON in str(reason):
        report.outcome = "failed"
        report.longrepr = (
            "a PostgreSQL-only test was skipped although STAPEL_TEST_DATABASE_URL "
            f"is set: {reason}"
        )


def pytest_deselected(items):
    """The same gate for a test that never ran at all: deselected by ``-m`` or
    ``-k`` it produces no report, and the job stays green without it."""
    if not os.environ.get("STAPEL_TEST_DATABASE_URL"):
        return
    names = [item.nodeid for item in items if item.get_closest_marker("postgres")]
    if names:
        raise pytest.UsageError(
            "PostgreSQL-only tests were deselected although "
            f"STAPEL_TEST_DATABASE_URL is set (run with -m \"\"): {', '.join(names)}"
        )


@pytest.fixture(autouse=True)
def _fresh_attachment_snapshot_cache():
    """Describe snapshots are cached across reads; a test starts with none,
    so one test's fake CDN answer is never another test's cache hit."""
    from django.core.cache import cache

    cache.clear()
    yield
    cache.clear()


@pytest.fixture(autouse=True)
def _everybody_owns_their_refs():
    """Every test starts on a stand-in ``cdn.ownership`` for which each ref is
    the upload of whoever is asked about, whichever stapel-cdn is installed: a
    test that is not about ownership names refs freely. Tests of the rule
    install a table (``tests/test_attachment_ownership.py``) or the real
    Function (``tests/test_cdn_seam.py``, ``tests/test_attachment_paths.py``)."""
    from stapel_core.comm import function_registry

    name = "cdn.ownership"
    saved = function_registry._providers.pop(name, None)

    def _owned(payload):
        owner = payload.get("owner_id")
        return {"items": [
            {
                "ref": ref, "exists": True, "owner_id": owner,
                "owned": None if owner is None else True,
                "visibility": (
                    "private" if ref.split("/")[0] in ("file", "audio") else "public"
                ),
            }
            for ref in payload["refs"]
        ]}

    function_registry.register(name, _owned)
    yield
    function_registry._providers.pop(name, None)
    if saved is not None:
        function_registry._providers[name] = saved


@pytest.fixture(autouse=True)
def _no_block_provider():
    """Every test starts in a deployment without a block provider, whether or
    not stapel-profiles is installed. Tests of blocks install a stand-in
    (``tests/test_blocks.py``) or the real one
    (``tests/test_default_block_provider.py``)."""
    from stapel_core.comm import function_registry

    name = "profiles.relationships"
    saved = function_registry._providers.pop(name, None)
    yield
    function_registry._providers.pop(name, None)
    if saved is not None:
        function_registry._providers[name] = saved


@pytest.fixture(autouse=True)
def _workspaces_app():
    """Every test starts in a project without stapel-workspaces, although the
    harness installs it: its app config and its Functions are taken out, its
    tables stay. ``workspaces`` puts both back."""
    from django.apps import apps
    from stapel_core.comm import function_registry

    config = apps.app_configs.pop("workspaces", None)
    functions = {
        name: function_registry._providers.pop(name)
        for name in list(function_registry._providers)
        if name.startswith("workspaces.")
    }

    def install():
        if config is not None:
            apps.app_configs["workspaces"] = config
        function_registry._providers.update(functions)

    yield install
    for name in list(function_registry._providers):
        if name.startswith("workspaces."):
            del function_registry._providers[name]
    install()


@pytest.fixture
def workspaces(_workspaces_app):
    """A project with the real stapel-workspaces installed."""
    pytest.importorskip("stapel_workspaces")
    _workspaces_app()


@pytest.fixture
def cdn(settings):
    """A fake ``cdn.describe_many`` that signs a fresh link per call, with the
    snapshot cache off so every read reaches it
    (``tests/test_attachment_urls.py``)."""
    from stapel_core.comm import function_registry

    from stapel_chat.tests.test_attachment_urls import FakeCdn

    settings.STAPEL_CHAT = {"ATTACHMENT_URL_CACHE_S": 0}
    fake = FakeCdn().install()
    yield fake
    function_registry._providers.pop("cdn.describe_many", None)


@pytest.fixture
def api_client():
    from rest_framework.test import APIClient
    return APIClient()


def _make_user(username, email):
    from django.contrib.auth import get_user_model
    return get_user_model().objects.create_user(
        username=username, email=email, password="x"
    )


def _listed_direct(**kwargs):
    """A direct thread that is on both lists: one host line, which raises no
    badge, draws no preview and matches no search."""
    from stapel_chat import services

    conv = services.create_direct(**kwargs)
    services.post_system_message(conv.id, "host.opened")
    conv.refresh_from_db()
    return conv


@pytest.fixture
def user(db):
    return _make_user("alice", "alice@example.com")


@pytest.fixture
def other_user(db):
    return _make_user("bob", "bob@example.com")


@pytest.fixture
def operator_user(db):
    return _make_user("olga", "olga@example.com")


@pytest.fixture
def auth_client(api_client, user):
    api_client.force_authenticate(user=user)
    return api_client


@pytest.fixture
def captured_events():
    """Subscribe to chat emits (in-process) and collect the Event envelopes.
    Delivery is synchronous with OUTBOX disabled, so the list is populated by
    the time emit() returns."""
    from stapel_core.comm import action_registry, subscribe_action

    collected = []

    def _handler(event):
        collected.append(event)

    names = ["chat.message", "chat.support.assigned"]
    for name in names:
        subscribe_action(name, _handler)
    try:
        yield collected
    finally:
        for name in names:
            handlers = action_registry._subscribers.get(name, [])
            if _handler in handlers:
                handlers.remove(_handler)
