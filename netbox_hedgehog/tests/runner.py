"""DIET test harness runner (DIET-643 Phase 2).

Why this exists
---------------
Django ``TestCase`` wraps each class in a transaction that is rolled back at
``tearDownClass``. When a DIET class that generates the 128-GPU case rolls back,
it leaves dead tuples behind, and autovacuum then runs against the now-empty
tables. Autovacuum writes ``pg_class`` statistics *outside* the test transaction,
so those writes survive the rollback:

    dcim_modulebay  reltuples=0  relpages=67

The next class generates thousands of rows that are visible only to its own
connection, while the planner still reads ``reltuples=0`` over non-zero
``relpages``. Row estimates collapse to 1, and NetBox's own ``ModuleBay.save()``
query -- issued ~3,416 times per generation and returning zero rows every time --
flips from a hash join to a nested loop. Measured: 13.9 s per execution with
4.4M buffer hits, degrading 5.1 s -> 86.9 s. At that repetition count the suite
appears to hang.

The predecessor's *rows* do not survive; only autovacuum's statistics do. This
runner therefore disables autovacuum for the three implicated relations in the
**disposable test database only**, which prevents the empty-table statistics from
being written in the first place.

Deliberately NOT done here: no change to product generation, MPTT maintenance,
custom-field caching, transaction semantics, generated inventory, or any
production database. See #643 for the full measurement record.

Usage::

    python manage.py test netbox_hedgehog.tests.test_topology_planning \
        --testrunner=netbox_hedgehog.tests.runner.DietTestRunner
"""

import logging

from django.db import connections
from django.test.runner import DiscoverRunner

logger = logging.getLogger('netbox_hedgehog.tests.runner')

#: Only these relations are touched. Widening this set is not a supported fix --
#: if the guard proves insufficient, stop and re-measure rather than adding tables.
GUARDED_TABLES = ('dcim_modulebay', 'dcim_module', 'dcim_device')


def _is_test_database(conn) -> bool:
    """True only for a Django-created test database.

    Django prefixes test databases with TEST['NAME'] or 'test_'. We refuse to
    alter anything else: this guard must never reach a lane or production DB.
    """
    name = conn.settings_dict.get('NAME') or ''
    configured_test_name = (conn.settings_dict.get('TEST') or {}).get('NAME')
    if configured_test_name and name == configured_test_name:
        return True
    return name.startswith('test_')


def apply_autovacuum_guard(alias: str = 'default') -> list:
    """Disable autovacuum for the guarded relations on a test database.

    Returns the list of tables actually altered. Refuses, loudly, if the target
    is not a test database.
    """
    conn = connections[alias]
    if not _is_test_database(conn):
        raise RuntimeError(
            f"refusing to apply the DIET-643 autovacuum guard to non-test database "
            f"{conn.settings_dict.get('NAME')!r}; this guard is for disposable test "
            f"databases only"
        )

    altered = []
    with conn.cursor() as cursor:
        for table in GUARDED_TABLES:
            cursor.execute(
                "SELECT 1 FROM information_schema.tables "
                "WHERE table_schema = current_schema() AND table_name = %s",
                [table],
            )
            if cursor.fetchone() is None:
                logger.warning('DIET-643 guard: table %s absent; skipping', table)
                continue
            # Identifiers are from the module-level constant, never user input.
            cursor.execute(f'ALTER TABLE "{table}" SET (autovacuum_enabled = false)')
            altered.append(table)

    logger.info('DIET-643 guard applied on %s: %s', conn.settings_dict.get('NAME'), altered)
    return altered


class UnpreparedTarget(RuntimeError):
    """Requested aliases and Django's disposable database routes disagree."""

    def __init__(self, aliases):
        self.aliases = sorted(aliases)
        super().__init__(f'Unprepared test database aliases: {", ".join(self.aliases)}')


def _check_database_settings(requested):
    # PostgreSQL merges OPTIONS into the connection parameters. Reject
    # alternate destinations before even asking Django to create databases.
    # Check against the original configured databases before Django rewrites
    # NAME. Even an explicitly configured TEST.NAME can collide with one.
    ordinary_names = set()
    for settings in getattr(connections, 'settings', {}).values():
        options = settings.get('OPTIONS') or {}
        ordinary_names.update((settings['NAME'], options.get('dbname'), options.get('database')))
    invalid = set()
    for alias in requested:
        if alias not in connections:
            invalid.add(alias)
            continue
        settings = connections[alias].settings_dict
        test = settings.get('TEST') or {}
        if not test.get('MIRROR'):
            target = test.get('NAME') or f"test_{settings['NAME']}"
            if target in ordinary_names:
                invalid.add(alias)
        options = settings.get('OPTIONS') or {}
        if options.keys() & {'dbname', 'database', 'host', 'hostaddr', 'port', 'service', 'dsn'}:
            invalid.add(alias)
    if invalid:
        raise UnpreparedTarget(invalid)


def _connected_to_configured_database(conn):
    # Django updates mirror settings without closing an existing connection.
    # Check the driver's live database name without opening a cursor.
    driver = getattr(conn, 'connection', None)
    return driver is None or driver.info.dbname == conn.settings_dict['NAME']


def _route(settings):
    # Include the server, since different servers can have identical DB names.
    return tuple(settings.get(key) for key in ('ENGINE', 'HOST', 'PORT', 'NAME'))


def _prepared_routes(requested, config, owners):
    """Collect verified owners for failure cleanup, then validate all aliases."""
    routes = {}
    invalid = set()
    owned_routes = set()
    for record in config:
        conn, old_name, destroy = record
        alias = conn.alias
        settings = conn.settings_dict
        test = settings.get('TEST') or {}
        expected = test.get('NAME') or f'test_{old_name}'
        if (alias not in requested or alias in routes or connections[alias] is not conn
                or test.get('MIRROR') or not old_name or expected == old_name
                or settings.get('NAME') != expected or not _is_test_database(conn)
                or not _connected_to_configured_database(conn)):
            invalid.add(alias)
            continue

        # Django returns the owner first, followed by shared connections
        # with destroy=False. A follower alone cannot establish ownership.
        route = _route(conn.settings_dict)
        if destroy is True and route not in owned_routes:
            owned_routes.add(route)
            owners.append(record)
        elif destroy is not False or route not in owned_routes:
            invalid.add(alias)
            continue
        routes[alias] = route

    # Explicit mirrors are omitted from the teardown records. Require a
    # prepared source and verify where Django actually routed the mirror.
    for alias in requested - routes.keys():
        if alias in connections:
            conn = connections[alias]
            source = (conn.settings_dict.get('TEST') or {}).get('MIRROR')
            if (source in routes and _route(conn.settings_dict) == routes[source]
                    and _connected_to_configured_database(conn)):
                continue
        invalid.add(alias)

    if invalid:
        raise UnpreparedTarget(invalid)
    return routes


class DietTestRunner(DiscoverRunner):
    """Install the DIET-643 guard only on selected, prepared test targets."""

    def setup_databases(self, **kwargs):
        aliases = kwargs.get('aliases')
        # Django defaults to all aliases only when omitted or None. An
        # explicitly empty selection legitimately prepares no database.
        requested = set(connections if aliases is None else aliases)
        _check_database_settings(requested)
        config = super().setup_databases(**kwargs)
        owners = []
        try:
            routes = _prepared_routes(requested, config, owners)
            for alias in routes:
                altered = apply_autovacuum_guard(alias)
                if altered and self.verbosity >= 1:
                    print(f'DIET-643: autovacuum disabled on {alias} for {", ".join(altered)}')
        except BaseException:
            # DiscoverRunner enters its teardown block only after this
            # method returns. Preserve the primary error even if cleanup fails.
            if owners:
                try:
                    self.teardown_databases(owners)
                except Exception:
                    logger.exception('DIET-715: failed to clean up prepared test databases')
            raise
        return config
