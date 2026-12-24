"""Observation helpers for the DIET-715 runner-lifecycle contract.

These do not patch the runner. They observe what it does, so a row can
state a fact about behaviour rather than about source text.

Why an observer rather than assertions on `runner.py`: the defect is
orchestration -- which aliases the guard is asked about, in what order,
relative to Django's actual preparation. That is only visible by
watching the calls, and a source-shaped assertion would pass against a
rewrite that preserved the shape and lost the property.
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass, field


UNKNOWN = "unknown"


@dataclass
class AliasFacts:
    """What is true of one alias at the moment the guard is consulted.

    `prepared` means Django's setup returned a teardown record naming
    this connection. It is NOT the same as "the name looks like a test
    database": Dev B's third blocker is explicit that a setup tuple or a
    `test_`-looking name alone is not proof of preparation, so both are
    recorded separately and never collapsed.
    """

    alias: str
    name: str | None = None
    requested: bool = False
    prepared: bool = False
    destroy: bool | None = None
    mirror_of: str | None = None
    looks_like_test_name: bool = False


@dataclass
class LifecycleRecord:
    """Everything a row needs to judge one runner invocation."""

    #: aliases Django was asked to set up, exactly as passed.
    #: `None` records "omitted", which Django treats as its default
    #: behaviour and which must never be conflated with `{}`.
    requested_aliases: object = None
    requested_was_omitted: bool = False
    #: teardown records returned by the superclass setup.
    setup_returned: list = field(default_factory=list)
    #: aliases the guard was actually invoked for, in call order.
    guard_calls: list = field(default_factory=list)
    #: tables ALTERed, per alias, in call order.
    altered: list = field(default_factory=list)
    #: SQL statements issued against each alias by the guard.
    sql: list = field(default_factory=list)
    #: the exception that ended the run, if any.
    failure: BaseException | None = None
    #: teardown invocations observed after a post-setup refusal, and
    #: any exception teardown itself raised. Populated by
    #: `observe_setup`; an earlier draft declared a field nothing
    #: wrote, which is why R21 could claim to test cleanup while
    #: testing only the exception identity.
    teardown_calls: list = field(default_factory=list)
    teardown_failure: BaseException | None = None

    # Deliberately ABSENT: body-execution and teardown observations.
    # Earlier drafts declared `bodies` and `teardown_calls` that nothing
    # ever populated, so a row could read an always-empty list as
    # evidence that no body ran and no teardown was skipped. They are
    # removed rather than left empty; the wrapper-subprocess rows that
    # would populate them honestly are not yet implemented and are
    # reported as an open gap, not as a passing row.

    def guarded_aliases(self) -> set:
        return {call["alias"] for call in self.guard_calls}

    def prepared_aliases(self) -> set:
        return {entry["alias"] for entry in self.setup_returned}

    def guarded_but_not_prepared(self) -> set:
        """The defect, stated as a set.

        Non-empty means the guard was consulted about a connection
        Django did not prepare -- which is how a lane database reaches
        a guard built only for disposable ones.
        """
        return self.guarded_aliases() - self.prepared_aliases()


# NOTE: the reconciliation failure type is deliberately NOT defined
# here. An earlier draft owned it in this test package, so a correct
# fix raising its own runner-side type would have left the rows red --
# the suite would have rejected the change it exists to require. The
# rows now ask `netbox_hedgehog.tests.runner` for it; its absence is
# the RED cause and defining it is part of GREEN.


class NotObserved(AssertionError):
    """A row asked for evidence this record does not carry.

    Raised rather than returning a default, so a row can never pass by
    reading an absent observation as a benign value.
    """


def require(record: LifecycleRecord, field_name: str):
    value = getattr(record, field_name, None)
    if value is None:
        raise NotObserved(
            f"{field_name} was never observed in this record; a row must "
            f"not treat an unobserved value as evidence")
    return value


@contextlib.contextmanager
def nothing_observed():
    """A record that deliberately observed nothing.

    Used by controls that must fail when a row would accept an empty
    record as proof of good behaviour.
    """
    yield LifecycleRecord()


# ----------------------------------------------------------------------
# Driving the REAL runner.
#
# These helpers invoke `DietTestRunner.setup_databases` itself and record
# what it does. Nothing in `runner.py` is patched: the superclass setup
# and the guard are replaced only at the seams the runner calls OUT to,
# so the runner's own orchestration -- which is the thing under test --
# executes unmodified.
# ----------------------------------------------------------------------

class FakeConnection:
    """A connection with a name and routing, and no database behind it."""

    def __init__(self, alias, name, test_name=None, mirror=None):
        self.alias = alias
        self.settings_dict = {"NAME": name, "TEST": {}}
        if test_name is not None:
            self.settings_dict["TEST"]["NAME"] = test_name
        if mirror is not None:
            self.settings_dict["TEST"]["MIRROR"] = mirror
        self.cursor_calls = []

    def cursor(self):
        raise AssertionError(
            f"the guard opened a cursor on {self.alias} ({self.settings_dict['NAME']!r}); "
            f"a row must observe refusal BEFORE any cursor is opened")


class FakeConnections:
    """Stands in for django.db.connections for observation rows.

    Iterating yields alias names, indexing yields the connection, which
    is the surface `DietTestRunner.setup_databases` uses.
    """

    def __init__(self, mapping):
        self._mapping = dict(mapping)

    def __iter__(self):
        return iter(self._mapping)

    def __getitem__(self, alias):
        return self._mapping[alias]

    def keys(self):
        return self._mapping.keys()


def observe_setup(runner_module, connections, *, aliases, omit_aliases=False,
                  prepared=(), setup_raises=None, guard_raises=None,
                  guard_sql_raises=None, real_guard=False,
                  teardown_raises=None):
    """Run the real `DietTestRunner.setup_databases` and record it.

    `prepared` is what Django's superclass setup reports having created,
    as (alias, old_name, destroy) -- a teardown record, not an oracle.
    """
    from unittest import mock

    record = LifecycleRecord()
    record.requested_aliases = None if omit_aliases else aliases
    record.requested_was_omitted = omit_aliases

    runner = runner_module.DietTestRunner(verbosity=0, interactive=False)

    def fake_super_setup(**kwargs):
        record.requested_aliases = kwargs.get("aliases")
        record.requested_was_omitted = "aliases" not in kwargs
        if setup_raises is not None:
            raise setup_raises
        config = []
        for alias, old_name, destroy in prepared:
            record.setup_returned.append(
                {"alias": alias, "old_name": old_name, "destroy": destroy})
            config.append((connections[alias], old_name, destroy))
        return config

    def recording_real_guard(alias="default"):
        """The REAL `apply_autovacuum_guard`, merely recorded.

        A row that asserts the refusal must exercise the shipped guard.
        An earlier version reimplemented the refusal inside the fake and
        then asserted against it, which proved only that the fake was
        written correctly.
        """
        record.guard_calls.append(
            {"alias": alias,
             "name": connections[alias].settings_dict.get("NAME") or ""})
        return real_apply(alias)

    def fake_guard(alias="default"):
        conn = connections[alias]
        name = conn.settings_dict.get("NAME") or ""
        test_name = (conn.settings_dict.get("TEST") or {}).get("NAME")
        record.guard_calls.append({"alias": alias, "name": name})
        if guard_raises is not None:
            raise guard_raises
        # The real refusal, reproduced exactly: a non-test database is
        # rejected BEFORE any cursor is opened.
        is_test = (test_name and name == test_name) or name.startswith("test_")
        if not is_test:
            raise RuntimeError(
                f"refusing to apply the DIET-643 autovacuum guard to non-test "
                f"database {name!r}; this guard is for disposable test "
                f"databases only")
        if guard_sql_raises is not None:
            raise guard_sql_raises
        altered = list(runner_module.GUARDED_TABLES)
        record.altered.append({"alias": alias, "tables": altered})
        record.sql.append({"alias": alias, "statements": [
            f'ALTER TABLE "{t}" SET (autovacuum_enabled = false)'
            for t in altered]})
        return altered

    def recording_teardown(old_config, verbosity=1, **kwargs):
        """Records a teardown the RUNNER performs.

        The harness must never call this itself. An earlier version
        invoked `teardown_databases` from the except branch, so R22/R23
        proved the harness cleans up -- not the runner. Observing is
        the only honest option: if the runner never calls it, the rows
        stay red until it does.
        """
        record.teardown_calls.append(
            [c.alias for c, _old, _destroy in (old_config or [])])
        if teardown_raises is not None:
            record.teardown_failure = teardown_raises
            raise teardown_raises

    real_apply = runner_module.apply_autovacuum_guard
    guard = recording_real_guard if real_guard else fake_guard
    call = {} if omit_aliases else {"aliases": aliases}
    with mock.patch.object(runner_module, "connections", connections), \
            mock.patch.object(runner_module, "apply_autovacuum_guard",
                              guard), \
            mock.patch.object(
                runner_module.DiscoverRunner, "setup_databases",
                staticmethod(fake_super_setup)), \
            mock.patch.object(
                runner_module.DiscoverRunner, "teardown_databases",
                staticmethod(recording_teardown)):
        try:
            runner.setup_databases(**call)
        except BaseException as exc:          # recorded, never swallowed
            record.failure = exc
    return record


# ----------------------------------------------------------------------
# Real subprocess execution of the supported runner.
#
# These rows spawn `manage.py test <label> --testrunner=DietTestRunner`
# -- the exact runner selection `run_diet_tests.sh` makes -- against a
# DISPOSABLE module written to a temporary package.
#
# The module is disposable and named nothing this suite contains, for
# the reason #711 discovered the hard way: a selection that re-discovers
# the running suite respawns it, several levels deep, against one
# --keepdb database.
#
# Scope limit, stated rather than implied: this exercises the runner and
# real test bodies in a real subprocess. It is NOT the full
# `run_diet_tests.sh` path, which additionally performs compose exec and
# reaper-evidence preparation. Rows below say which of the two they
# speak for.
# ----------------------------------------------------------------------

import atexit
import hashlib
import json
import os
import re
import socket
import time
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

RUNNER_LABEL = "netbox_hedgehog.tests.runner.DietTestRunner"

#: Written by each disposable body, so "the body ran" is a fact on disk
#: rather than a count parsed from runner output.
RECEIPT_VARIABLE = "HH715_BODY_RECEIPTS"

_BODY = '''
import json, os
from django.test import SimpleTestCase, TestCase
from django.db import connections

def _receipt(name, extra=None):
    path = os.environ.get("{receipt}")
    if not path:
        return
    # Configured name AND the name the SERVER reports. A settings
    # value only says what was asked for; current_database() says
    # what the connection is actually attached to.
    server = {{}}
    for alias in connections:
        try:
            with connections[alias].cursor() as cursor:
                cursor.execute("SELECT current_database()")
                server[alias] = cursor.fetchone()[0]
        except Exception as exc:
            server[alias] = f"unavailable: {{type(exc).__name__}}"
    record = {{"body": name, "server_db_names": server, "db_names": {{
        alias: connections[alias].settings_dict.get("NAME")
        for alias in connections}}}}
    if extra:
        record.update(extra)
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(record) + "\\n")

{cases}
'''

CASE_SIMPLE = '''
class DatabaseFree(SimpleTestCase):
    def test_body_runs_without_a_database(self):
        _receipt("database_free")
'''

CASE_DB = '''
class DatabaseBacked(TestCase):
    def test_body_runs_with_a_database(self):
        _receipt("database_backed")
'''

CASE_SIMPLE_WITH_DB = '''
class SimpleButDeclaresDatabase(SimpleTestCase):
    databases = {"default"}

    def test_body_declares_database_access(self):
        _receipt("simple_declaring_db")
'''

CASE_ALL_DATABASES = '''
class DeclaresAllDatabases(SimpleTestCase):
    databases = "__all__"

    def test_body_declares_all_databases(self):
        _receipt("all_databases")
'''


CASE_MULTI_ALIAS = '''
class UsesBothAliases(TestCase):
    databases = {"default", "secondary"}

    def test_body_uses_both_aliases(self):
        from django.db import connections
        seen = {}
        for alias in sorted(self.databases):
            with connections[alias].cursor() as cursor:
                cursor.execute("SELECT current_database()")
                seen[alias] = cursor.fetchone()[0]
        _receipt("multi_alias:" + ",".join(
            f"{a}={seen[a]}" for a in sorted(seen)))
'''

CASE_SECONDARY_ONLY = '''
class UsesOnlyTheSecondary(TestCase):
    databases = {"secondary"}

    def test_body_uses_only_the_secondary(self):
        from django.db import connections
        with connections["secondary"].cursor() as cursor:
            cursor.execute("SELECT current_database()")
            _receipt("secondary_only:" + cursor.fetchone()[0])
'''


# Accepted identity sources, strongest first. The container is the
# unit of isolation, so its own id is a legitimate identity -- and it
# is the ONLY one CI has. Measured inside a CI-shaped container:
# COMPOSE_PROJECT_NAME, HH715_LANE and GITHUB_RUN_ID are all unset,
# because `docker compose exec` passes neither the runner environment
# nor the Compose project through. Requiring an env var alone would
# have failed the required CI job closed.
def _resolve_lane():
    """Returns (lane, source, retained).

    A derived container id is unique per run, so retaining its database
    would orphan one per CI run. Only an EXPLICIT lane is retained.
    """
    explicit = (os.environ.get("COMPOSE_PROJECT_NAME")
                or os.environ.get("HH715_LANE"))
    if explicit:
        source = ("COMPOSE_PROJECT_NAME"
                  if os.environ.get("COMPOSE_PROJECT_NAME") else "HH715_LANE")
        return explicit, source, True
    container = socket.gethostname()
    if container:
        return container, "container-id", False
    return None, "none", False


_DROP_REGISTERED = set()


DISPOSAL_FAILURES = []


def _drop_child_database(name):
    """Remove a child database created under a DERIVED identity.

    Returns True on success. Failures are RECORDED, not swallowed: the
    previous version passed silently, so a disposal that never worked
    reported exactly like one that did.
    """
    try:
        with _admin_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    "WHERE datname = %s AND pid <> pg_backend_pid()", [name])
                cur.execute(f'DROP DATABASE IF EXISTS "{name}"')
        return True
    except Exception as exc:  # pragma: no cover - recorded, not raised
        DISPOSAL_FAILURES.append((name, repr(exc)))
        return False


def create_probe_database(name):
    """Create a probe database under its claim, then RELEASE the claim.

    Needed where the probe is later disposed through the ordinary
    owned path: _database_ownership opens a fresh session per call, so
    a caller still holding the claim would make its own disposal
    decline as a non-owner.
    """
    with _database_ownership(name) as owned:
        if not owned:
            raise RuntimeError(
                f"{name!r} is owned by another holder; refusing to use "
                f"it as a probe")
        if child_database_exists(name):
            raise RuntimeError(
                f"{name!r} already exists; refusing to delete a "
                f"pre-existing database to make room for a probe")
        with _admin_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(f'CREATE DATABASE "{name}"')
    return name


@contextlib.contextmanager
def owned_probe_database(name):
    """Create a probe database under its claim, and remove it again.

    Two rules a test probe must not break:
      * take the claim BEFORE touching the name, so nothing is created
        or dropped while another holder owns it;
      * never DROP IF EXISTS a pre-existing target -- that silently
        deletes someone else's database that happens to share the
        name. A pre-existing target is a REFUSAL, not something to
        clear out of the way.
    """
    with _database_ownership(name) as owned:
        if not owned:
            raise RuntimeError(
                f"{name!r} is owned by another holder; refusing to use "
                f"it as a probe")
        if child_database_exists(name):
            raise RuntimeError(
                f"{name!r} already exists; refusing to delete a "
                f"pre-existing database to make room for a probe")
        with _admin_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(f'CREATE DATABASE "{name}"')
        try:
            yield name
        finally:
            _drop_child_database(name)


def ensure_disposed(name):
    """Dispose unless the database is CONFIRMED absent.

    `if child_database_exists(name):` skipped disposal when existence
    was UNKNOWN (None, an unobservable server) -- exactly when an
    orphan is most likely and least visible. Unknown must mean try,
    not skip.
    """
    if child_database_exists(name) is False:
        return []
    return dispose_child_databases([name])


def ensure_disposed_keeping_obligation(name):
    """Dispose, and KEEP the obligation unless removal is proven.

    Three ways cleanup can fail to remove a database while the caller
    walks away believing it did: disposal declines (recorded), disposal
    raises (previously propagated out of a finally, skipping the rest
    of it), or the server cannot confirm absence. In every one of those
    the name must stay registered so module teardown retries and
    reports it. Returns True only on a CONFIRMED removal.
    """
    try:
        results = ensure_disposed(name)
    except BaseException as exc:
        DISPOSAL_FAILURES.append((name, f"disposal raised: {exc!r}"))
        _DROP_REGISTERED.add(name)
        return False
    if [n for n, ok in results if not ok]:
        # dispose_child_databases already recorded the reason.
        _DROP_REGISTERED.add(name)
        return False
    present = child_database_exists(name)
    if present is None:
        # Previously re-registered but recorded NOTHING, so an
        # unconfirmable removal left no trace for teardown to report.
        DISPOSAL_FAILURES.append(
            (name, "removal unconfirmable: the server could not be asked"))
        _DROP_REGISTERED.add(name)
        return False
    if present:
        DISPOSAL_FAILURES.append(
            (name, "database still present after disposal reported success"))
        _DROP_REGISTERED.add(name)
        return False
    # CONFIRMED removal clears the obligation. Returning True while
    # leaving the name registered left a stale entry: teardown would
    # keep trying to drop a database that no longer exists, and the
    # registry no longer described what is actually outstanding.
    _DROP_REGISTERED.discard(name)
    return True


def restore_registry(saved):
    """Put `saved` back WITHOUT discarding anything still pending.

    Replacing the registry with `saved` alone drops obligations
    registered during the row, so a failure between registration and
    disposal orphans the database silently.
    """
    still_pending = set(_DROP_REGISTERED)
    _DROP_REGISTERED.clear()
    _DROP_REGISTERED.update(set(saved) | still_pending)
    return set(_DROP_REGISTERED)


def retire_expected_failure(name, expected):
    """Remove ONLY the one failure a row deliberately caused.

    Returns whatever else was recorded for that name. A blanket filter
    erased genuine failures along with the expected one, so a real
    cleanup failure disappeared and the row passed with an orphan.
    """
    if expected in DISPOSAL_FAILURES:
        DISPOSAL_FAILURES.remove(expected)
    return [f for f in DISPOSAL_FAILURES if f[0] == name]


def dispose_child_databases(names):
    """Drop exactly the named databases, each under its own claim.

    Takes an EXPLICIT list and does not touch the shared registry, so a
    caller disposing its own probe cannot drain pending real entries
    and leave them to leak.
    """
    results = []
    for name in sorted(set(names)):
        with _database_ownership(name) as owned:
            if not owned:
                # Someone else holds it; acting would hit their run.
                DISPOSAL_FAILURES.append((name, "not owned by this process"))
                results.append((name, False))
                continue
            results.append((name, _drop_child_database(name)))
    return results


def dispose_registered_children():
    """Drop every registered child database, deterministically.

    atexit was not enough. Measured on a shared server: a CI-shape run
    registered disposal, reported `retained: False`, and still left its
    database behind -- whatever failed at interpreter shutdown was
    hidden by a bare `except Exception: pass`. This is called from
    tearDownModule, so disposal happens at a defined point while the
    interpreter is still fully alive, with atexit kept only as a
    backstop.
    """
    names = sorted(_DROP_REGISTERED)
    results = dispose_child_databases(names)
    for name, ok in results:
        if ok:
            _DROP_REGISTERED.discard(name)
    return results


def child_database_exists(name):
    """Ask the server, rather than trusting a declaration.

    Returns True/False, or None when the server could not be asked.
    None is NOT absence: a caller writing assertFalse(...) would read
    an unreachable server as a successfully removed database.
    `child_database_absent` exists so that mistake cannot be made.
    """
    try:
        with _admin_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT 1 FROM pg_database WHERE datname = %s", [name])
                return cur.fetchone() is not None
    except Exception:
        return None


def child_database_absent(name):
    """True only on a CONFIRMED absence. Raises if unobservable."""
    present = child_database_exists(name)
    if present is None:
        raise OuterDatabaseUnobservable(
            f"cannot confirm whether {name!r} still exists; an "
            f"unobservable server is not evidence of removal")
    return not present


def _arrange_child_disposal(name, retained):
    """Declaring non-retention is not the same as acting on it.

    The child is invoked with --keepdb so rows reuse one database
    instead of rebuilding it per row. Under a DERIVED identity the name
    changes every run, so --keepdb alone leaves one orphan database per
    CI run -- the result said `retained: False` while the database
    survived. Dropping per row would undo the reuse, so disposal is
    registered ONCE and runs at process exit.
    """
    if retained or name in _DROP_REGISTERED:
        return False
    _DROP_REGISTERED.add(name)
    _arm_atexit_backstop()
    return True


_ATEXIT_ARMED = False


def _atexit_backstop():
    """Backstop only. Goes through the OWNED path, and disposes
    whatever is still registered -- nothing, once deterministic
    disposal has succeeded and cleared the registry.

    The previous form registered _drop_child_database(name) per name:
    it bypassed ownership entirely, and stayed armed after successful
    disposal, so at exit it could drop a database a DIFFERENT process
    had since created under the same name.
    """
    pending = sorted(_DROP_REGISTERED)
    if pending:
        dispose_child_databases(pending)


def _arm_atexit_backstop():
    global _ATEXIT_ARMED
    if not _ATEXIT_ARMED:
        atexit.register(_atexit_backstop)
        _ATEXIT_ARMED = True
    return True


@contextlib.contextmanager
def _admin_connection():
    """A driver connection that does NOT go through Django.

    These rows are database-free by design, so they run as
    SimpleTestCase and Django refuses connections from them
    (DatabaseOperationForbidden). That refusal is correct and must
    stay: it is the protection under test. But the pre-spawn checks
    are out-of-band ADMIN queries about the server -- which database
    this process sits on, and who holds the lane -- not ORM work and
    not part of the selection's own data access. Going straight to the
    driver keeps Django's guard intact while still letting the harness
    ask the server a question before it creates anything.
    """
    from django.conf import settings
    try:
        import psycopg
    except ImportError:  # pragma: no cover - older driver
        import psycopg2 as psycopg
    cfg = settings.DATABASES["default"]
    conn = psycopg.connect(
        dbname=cfg["NAME"], user=cfg["USER"], password=cfg["PASSWORD"],
        host=cfg["HOST"] or "localhost", port=cfg["PORT"] or 5432)
    try:
        conn.autocommit = True
        yield conn
    finally:
        conn.close()


class OuterDatabaseUnobservable(RuntimeError):
    """The outer target could not be confirmed with the server."""


def _outer_server_database(*, required=False):
    """The database this process is actually attached to, as the server
    reports it. settings_dict['NAME'] states only what was requested.

    `required=True` RAISES instead of returning None. Returning None to
    a caller that then writes `if outer and ...` silently SKIPS the
    collision check and spawns anyway -- an unobservable outer target
    is the case where the check matters most, not one to wave through.
    """
    try:
        with _admin_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT current_database()")
                name = cur.fetchone()[0]
    except Exception as exc:
        if required:
            raise OuterDatabaseUnobservable(
                f"cannot confirm the outer database with the server "
                f"({exc!r}); refusing to spawn a child whose collision "
                f"with it cannot be ruled out") from exc
        return None
    if required and not name:
        raise OuterDatabaseUnobservable(
            "the server reported no current database; refusing to spawn")
    return name


def _assert_child_target_is_safe(child_test_db, lane):
    """PRE-SPAWN. Refuse before creating anything.

    Two separate hazards:
      1. collision with the OUTER target -- the child would drop the
         database its own parent is running on;
      2. two concurrent runs in ONE lane -- same name, so the second
         would drop the first's database mid-run.
    """
    outer = _outer_server_database(required=True)
    if child_test_db == outer:
        raise RuntimeError(
            f"child target {child_test_db!r} is the database this "
            f"process is attached to; spawning would destroy its own "
            f"parent")
    for reserved in ("netbox", "test_netbox"):
        if child_test_db == reserved:
            raise RuntimeError(
                f"child target {child_test_db!r} collides with the "
                f"reserved database {reserved!r}")
    return outer


@contextlib.contextmanager
def _database_ownership(name):
    """Hold an exclusive claim on ONE database name.

    One claim covers BOTH running a child against the database and
    dropping it, so cleanup cannot run during a live child run. A
    DEDICATED session per holder: advisory locks are re-entrant within
    a session, so sharing one connection would let a second holder
    succeed and prove nothing.
    """
    key = int(hashlib.sha256(
        f"hh715-db:{name}".encode("utf-8")).hexdigest()[:15], 16)
    with _admin_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(%s)", [key])
            owned = cur.fetchone()[0]
        try:
            yield owned
        finally:
            if owned:
                with conn.cursor() as cur:
                    cur.execute("SELECT pg_advisory_unlock(%s)", [key])


def reaper_evidence_path():
    """Resolve the evidence file exactly as the CONSUMER does.

    Mirrors netbox_hedgehog/reaper_lane.py::_container_evidence (~line
    65): HNP_REAPER_CONTAINER_EVIDENCE when set (CI, which exports it
    in interchange-security-tests.yml), otherwise
    $HNP_TEST_LOCAL_CHECKOUT_ROOT/reaper-container-evidence.json (the
    supported local wrapper). Returns None when neither input is
    present.
    """
    # PRESENCE, not truthiness. The consumer branches on
    # `if 'HNP_REAPER_CONTAINER_EVIDENCE' in os.environ:`, so an empty
    # value selects the explicit path (and then fails) rather than
    # falling back. Testing truthiness made an empty explicit input
    # silently fall back to the LOCAL checkout file, reporting ready
    # where the consumer would refuse.
    if "HNP_REAPER_CONTAINER_EVIDENCE" in os.environ:
        return Path(os.environ["HNP_REAPER_CONTAINER_EVIDENCE"])
    root = os.environ.get("HNP_TEST_LOCAL_CHECKOUT_ROOT")
    if root:
        return Path(root) / "reaper-container-evidence.json"
    return None


def reaper_evidence_state():
    """How close the evidence is to what the CONSUMER will accept.

    Returns "absent", "unusable", or "necessary-conditions-met".

    File presence is NOT readiness. reaper_lane._container_evidence
    additionally requires a read-only path, size <= 65536, parseable
    JSON, a matching code digest, a matching reaper uid, specific
    mount/capability counts, a 32-hex run_id, and observation within
    the last 3600 seconds. A stale or malformed file is PRESENT and
    still refused.

    This checks only the uid-independent necessary conditions. The
    code-digest and uid checks cannot be reproduced from a test row --
    they need the reaper's own uid -- so a "necessary-conditions-met"
    result means NOT-YET-REFUSED, never guaranteed acceptance. Callers
    must treat it that way rather than predicting success.
    """
    path = reaper_evidence_path()
    if path is None:
        return "absent"
    try:
        if not path.is_file():
            return "absent"
        raw = path.read_bytes()
        if len(raw) > 65536:
            return "unusable"
        data = json.loads(raw)
        observed = data["observed_at"]
        if not 0 <= time.time() - observed <= 3600:
            return "unusable"
        if not re.fullmatch("[a-f0-9]{32}", data["run_id"]):
            return "unusable"
    except (OSError, ValueError, KeyError, TypeError):
        return "unusable"
    return "necessary-conditions-met"


def _child_db_name(lane):
    """The single authority for a lane's child database name.

    Execution and disposal MUST derive the same name, or they take
    different locks and stop interlocking.
    """
    readable = "".join(c if c.isalnum() else "_" for c in lane)[:24]
    fingerprint = hashlib.sha256(lane.encode("utf-8")).hexdigest()[:10]
    return f"test_hh715_{readable}_{fingerprint}"


@contextlib.contextmanager
def _same_lane_exclusivity(lane):
    """One holder per lane, enforced by the server rather than by
    convention. A second concurrent run in the same lane is REFUSED,
    not queued: queueing would hide the collision it exists to catch.
    """
    # Keyed on the CHILD DATABASE NAME, the same key disposal uses.
    # Separate keys for "running" and "dropping" do not interlock:
    # a disposal could take its own lock and drop the database while
    # a child run held the lane lock and was actively using it.
    with _database_ownership(_child_db_name(lane)) as owned:
        if not owned:
            raise RuntimeError(
                f"lane {lane!r} is already running these rows; a "
                f"second concurrent run would share the child "
                f"database")
        yield _child_db_name(lane)


def _require_guard_output(stdout, aliases):
    for alias in aliases:
        expected = (f"DIET-643: autovacuum disabled on {alias} for "
                    "dcim_modulebay, dcim_module, dcim_device")
        if expected not in stdout.splitlines():
            raise AssertionError(f"Missing complete guard output for {alias}: {stdout[-800:]}")


def _prepare_secondary(workspace, name, environment, timeout):
    """Migrate the claimed target as default before testing two-alias reuse.

    NetBox extras/0100 issues queries on default even when migrating another
    alias. Give that migration its own process with only the secondary test
    target. This does not exercise cold migration through a secondary alias.
    """
    root = Path(workspace)
    (root / "hh715_bootstrap_settings.py").write_text(
        "from netbox.settings import *\n"
        "DATABASES = {'default': DATABASES['default']}\n"
        f"DATABASES['default'].setdefault('TEST', {{}})['NAME'] = {name!r}\n",
        encoding="utf-8")
    (root / "hh715_disposable" / "bootstrap.py").write_text(
        _BODY.format(receipt=RECEIPT_VARIABLE, cases=CASE_DB), encoding="utf-8")
    receipt = root / "bootstrap.jsonl"
    env = dict(environment, DJANGO_SETTINGS_MODULE="hh715_bootstrap_settings")
    env[RECEIPT_VARIABLE] = str(receipt)
    process = subprocess.run(
        [sys.executable, "manage.py", "test", "hh715_disposable.bootstrap",
         f"--testrunner={RUNNER_LABEL}", "--noinput", "--keepdb", "-v", "1"],
        cwd="/opt/netbox/netbox", env=env, timeout=timeout,
        capture_output=True, text=True)
    log = process.stdout + process.stderr
    (root / "bootstrap.log").write_text(log, encoding="utf-8")
    if process.returncode:
        raise AssertionError(f"Secondary preparation failed (rc={process.returncode}): {log[-1600:]}")
    _require_guard_output(process.stdout, ("default",))
    rows = [json.loads(line) for line in receipt.read_text(encoding="utf-8").splitlines()]
    if (len(rows) != 1 or rows[0]["body"] != "database_backed"
            or rows[0]["server_db_names"] != {"default": name}):
        raise AssertionError(f"Secondary preparation did not reach {name!r}: {rows!r}")


def run_supported_runner(cases, *, label=None, extra_args=(), timeout=600,
                         extra_alias=False, clear_evidence=False):
    """Spawn the real runner on a disposable module and report facts."""
    workspace = tempfile.mkdtemp(prefix="hh715-")
    package = Path(workspace) / "hh715_disposable"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "tests.py").write_text(
        _BODY.format(receipt=RECEIPT_VARIABLE,
                     cases=textwrap.dedent("".join(cases))),
        encoding="utf-8")
    receipts = Path(workspace) / "receipts.jsonl"

    # CHILD DATABASE ISOLATION.
    #
    # --keepdb alone does not isolate: it makes the child REUSE the same
    # disposable database the outer run is using, so a row could not
    # tell "the child got its own target" from "the child borrowed
    # ours", and a destructive child would act on the outer database.
    # A generated settings module gives the child its own TEST NAME.
    # The child's database name is STABLE, not per-invocation. A name
    # derived from the temporary workspace changed every run, so
    # --keepdb could never reuse it and every row rebuilt the whole
    # migration set: measured at roughly two minutes per subprocess
    # row, which is not viable in the interchange job. A fixed name is
    # still isolated from the outer run's `test_netbox` -- isolation
    # comes from the name differing, not from it being unique.
    # One owned child database PER LANE, reused across rows.
    #
    # A single global name would collide between concurrent lanes on a
    # shared server. The lane is taken from the Compose project when
    # present, so two lanes never share a child target, and the name is
    # recorded in the result for the retention check below.
    lane, lane_source, lane_retained = _resolve_lane()
    if not lane:
        # FAIL CLOSED. Defaulting to a shared name such as "local"
        # meant every unidentified environment wrote to ONE database on
        # a shared server, which is a collision dressed as a default.
        raise RuntimeError(
            "no lane identity: set COMPOSE_PROJECT_NAME or HH715_LANE. "
            "These rows create an owned child database and must not "
            "share one with an unidentified environment.")
    # Truncation alone could collide: two lanes agreeing in their first
    # 24 characters would map to the same database. The digest is taken
    # over the FULL lane, so distinct lanes cannot collide even when
    # their readable prefixes match.
    settings_name = f"hh715_settings_{os.getpid()}"
    # Single authority, so the claim taken to RUN is the same claim
    # disposal takes to DROP.
    child_test_db = _child_db_name(lane)
    # Named here, BEFORE the preflight below reads it. It used to be
    # assigned further down with the settings body, so the preflight
    # referenced it unbound.
    secondary_test_db = (child_test_db + "_b") if extra_alias else None
    # PRE-SPAWN, before a settings file or a database exists. The
    # secondary was previously created by Django with NO preflight and
    # NO claim: it was never checked against the outer target and
    # nothing stopped a concurrent holder using the same name.
    outer_db = _assert_child_target_is_safe(child_test_db, lane)
    if secondary_test_db:
        _assert_child_target_is_safe(secondary_test_db, lane)
    # A REAL second alias, OPT-IN. Declaring it for every child made
    # databases="__all__" reach it, so w04 failed on the second
    # alias's blocker rather than on anything it asserts. Only the
    # bounded multi-alias row asks for it.
    settings_body = (
        "from netbox.settings import *  # noqa: F401,F403\n"
        "DATABASES['default'].setdefault('TEST', {})\n"
        f"DATABASES['default']['TEST']['NAME'] = {child_test_db!r}\n")
    if extra_alias:
        settings_body += (
            "import copy\n"
            "DATABASES['secondary'] = copy.deepcopy(DATABASES['default'])\n"
            "DATABASES['secondary'].setdefault('TEST', {})\n"
            f"DATABASES['secondary']['TEST']['NAME'] = "
            f"{secondary_test_db!r}\n")
    (Path(workspace) / (settings_name + ".py")).write_text(
        settings_body, encoding="utf-8")

    environment = dict(os.environ)
    environment["PYTHONPATH"] = workspace + os.pathsep + environment.get(
        "PYTHONPATH", "")
    environment["DJANGO_SETTINGS_MODULE"] = settings_name
    if clear_evidence:
        # CONSTRUCT the negative rather than wait for an environment
        # that happens to lack evidence. A row that only exercises the
        # refusal when evidence is absent stops testing anything under
        # the wrapper, where it is present.
        #
        # Preserve checkout-root prerequisites while making only the
        # evidence unavailable. Point the explicit variable at an absent
        # path so the consumer takes its explicit branch and refuses;
        # every other input stays as the wrapper supplied it.
        environment["HNP_REAPER_CONTAINER_EVIDENCE"] = (
            "/nonexistent/hh715-evidence-deliberately-absent.json")
    environment[RECEIPT_VARIABLE] = str(receipts)

    # --noinput: an existing disposable database otherwise makes Django
    #   prompt, and the subprocess EOFs on stdin.
    # --keepdb: so the subprocess REUSES that database instead of
    #   dropping and recreating one the outer run may be using. Without
    #   it a row here could destroy the database the suite runs on.
    # --noinput so an existing target does not prompt. --keepdb so the
    # child REUSES ITS OWN stable database across rows instead of
    # rebuilding migrations each time; it cannot touch the outer run's
    # database, which has a different name. W00 verifies that from the
    # child's own connection rather than from this comment.
    # --keepdb regardless of retention: rows must reuse one database
    # rather than rebuild per row. Retention is handled at process exit
    # by _arrange_child_disposal, not by forcing a rebuild here.
    base = ["--noinput", "--keepdb"]
    merged = [a for a in base if a not in extra_args] + list(extra_args)
    argv = [sys.executable, "manage.py", "test",
            label or "hh715_disposable.tests",
            f"--testrunner={RUNNER_LABEL}", "-v", "1", *merged]
    with contextlib.ExitStack() as claims:
        claims.enter_context(_same_lane_exclusivity(lane))
        if secondary_test_db:
            # An EXECUTION claim on the secondary for the whole run,
            # on the same terms as the default target.
            owned_secondary = claims.enter_context(
                _database_ownership(secondary_test_db))
            if not owned_secondary:
                raise RuntimeError(
                    f"secondary target {secondary_test_db!r} is owned "
                    f"by another holder; refusing to run against it")
        # Registered ONLY after the claim is held. Registering before
        # acquiring meant a REFUSED contender had already put the
        # holder's database on its own disposal list, and would drop it
        # at teardown or exit -- cleanup by a process that lost the
        # race, against a database it never owned.
        disposal_registered = _arrange_child_disposal(
            child_test_db, lane_retained)
        if secondary_test_db:
            _arrange_child_disposal(secondary_test_db, lane_retained)
            _prepare_secondary(workspace, secondary_test_db, environment, timeout)
        completed = subprocess.run(
            argv, capture_output=True, text=True, timeout=timeout,
            env=environment, cwd="/opt/netbox/netbox")
        if secondary_test_db:
            (Path(workspace) / "multi-alias.log").write_text(
                completed.stdout + completed.stderr, encoding="utf-8")
            if completed.returncode == 0:
                _require_guard_output(completed.stdout, ("default", "secondary"))

    bodies = []
    if receipts.exists():
        for line in receipts.read_text(encoding="utf-8").splitlines():
            if line.strip():
                bodies.append(json.loads(line))
    return {
        "argv": argv,
        "child_test_database": child_test_db,
        "child_lane": lane,
        # RETAINED ON PURPOSE: reuse is what keeps the subprocess rows
        # affordable. Declared here so a row can assert the retention
        # is deliberate and lane-scoped rather than accidental.
        "child_database_retained": lane_retained,
        "child_lane_source": lane_source,
        "secondary_test_database": secondary_test_db,
        "child_disposal_registered": (
            disposal_registered or child_test_db in _DROP_REGISTERED),
        "outer_server_database": _outer_server_database(),
        "returncode": completed.returncode,
        "stdout": completed.stdout,
        "stderr": completed.stderr,
        "bodies": bodies,
        "body_names": [b["body"] for b in bodies],
        "server_db_names": [b.get("server_db_names", {}) for b in bodies],
        "db_names": [b.get("db_names", {}) for b in bodies],
        # With --keepdb Django reports reuse rather than creation; both
        # mean "a disposable target was prepared for this run".
        "created_test_database": any(
            marker in (completed.stderr + completed.stdout)
            for marker in ("Creating test database",
                           "Using existing test database")),
        "guard_applied": "DIET-643: autovacuum disabled" in (
            completed.stdout + completed.stderr),
    }
