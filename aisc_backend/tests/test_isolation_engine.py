"""The engine without a database of its own.

After isolation the engine keeps no data in `platform`: every ORM read, write
and migration goes to the database of the platform project the request was
admitted for (`project_<hex>`, schema `engine`), and `platform` is read only for
membership and the project's name. These tests need no database: they read the
settings a deployed engine would have (in a child process, see
isolation_support.settings_probe), the migration graph, the source, and drive
the door with the membership lookup stubbed. The Postgres half is
test_isolation_engine_db.py.

Interface pinned here:

- `aisc_backend.projectdb.ProjectDatabaseRouter`: the only entry of
  settings.DATABASE_ROUTERS when DB_ENGINE is Postgres;
- `aisc_backend.projectdb.admitted`: the ContextVar holding the alias admitted
  for the current request (None outside one);
- `aisc_backend.projectdb.alias_for(platform_pid) -> str`: validates the pid,
  registers the alias on first use and returns its name, which is the database
  name `project_<hex>`;
- `run ticket` = hex HMAC-SHA256 over `platform_pid + "." + evaluation_pid` with
  RUN_TICKET_KEY (never DJANGO_SECRET_KEY, which the worker holds), sent as `X-AISC-Run`;
- every internal call also sends `X-AISC-Evaluation: <evaluation pid>`
  (three internal routes have no evaluation in their path); the door checks the
  ticket against it and, when the path names an evaluation, requires both equal;
- the Celery message of the start route is
  `aisc_eval.celery_tasks.run_evaluation` with the upstream args `[evaluation_pid]`
  and the run in its `aisc_run` header:
  `{"project": platform_pid, "evaluation": evaluation_pid, "ticket": ticket}`.
  These tests read the message, not the router's source (routers/evaluation.py
  is upstream's).
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import importlib
import re
import unittest.mock as mock
import uuid

from django.conf import settings
from django.db import DatabaseError, connection
from django.db.migrations.loader import MigrationLoader
from django.test import AsyncClient, SimpleTestCase, TestCase

from aisc_backend.tests.isolation_support import configurator_only, BACKEND, EXAMPLE_DB, EXAMPLE_PID, settings_probe
from aisc_backend.tests.stored_manifest import as_declared

MIGRATIONS = BACKEND / "aisc_backend" / "migrations"
# Renumbered on feat/deployment-modes: the FK migration is 0020
# here, and the leaf is 0021_engine_deployment_marker.
FK_MIGRATION = ("aisc_backend", "0020_the_database_is_the_project")
NEW_LEAF = ("aisc_backend", "0021_engine_deployment_marker")
#: One system target per system, on top of 0021.
LEAF = ("aisc_backend", "0022_one_system_target_per_system")
OUTBOX = ("aisc_backend", "0023_ledger_outbox")
#: No stored LangBiTe configuration keeps the judge's key, on top of the outbox.
JUDGE_KEYS = ("aisc_backend", "0024_drop_stored_langbite_judge_keys")
#: A run's input names a component or a helper model of the platform.
HELPER_REF = ("aisc_backend", "0025_evaluation_input_helper_ref")
#: Each observation names its run.
OBSERVATION_RUN = ("aisc_backend", "0026_observation_evaluation_plugin")
#: a component that runs used is retired instead of deleted
RETIRED = ("aisc_backend", "0027_component_retired_at")
#: the tables belong to engine_owner and a run's card version is fixed
OWNER_ROLE = ("aisc_backend", "0028_owner_role")
#: measures, observations, the outbox and saved configurations are append-only
APPEND_ONLY = ("aisc_backend", "0029_append_only_results")
#: a deleted setting is marked deleted, not removed
SETTINGS_KEPT = ("aisc_backend", "0030_settings_are_kept")
FILE_HASH = ("aisc_backend", "0031_component_file_hash")
MEASURES_ONCE = ("aisc_backend", "0032_measures_recorded_once")
LAUNCH_KEY = ("aisc_backend", "0033_evaluation_launch_key")
PLUGIN_MANIFEST = ("aisc_backend", "0034_plugin_manifest_and_pins")
RUN_CODE = ("aisc_backend", "0035_run_code_identity")
#: an owner's purge of a run, the files a project names, the runs a retention period ends, conversation artifacts
#: and the trace references of measures stored before
RUN_PURGE = ("aisc_backend", "0036_run_purge")
STORED_OBJECTS = ("aisc_backend", "0037_stored_objects")
RUNS_ENDED = ("aisc_backend", "0038_runs_finished_before")
CONVERSATION_ARTIFACTS = ("aisc_backend", "0039_artifact_holds_conversation")
DIMENSIONS_REFERENCED = ("aisc_backend", "0040_measurement_dimensions_referenced")
CARD_REVISION = ("aisc_backend", "0041_evaluation_card_revision")

#: These stay byte for byte as they are (their core blocks are already
#: guarded by to_regclass). Hash taken on feat/deployment-modes at 7c47c57 (an
#: earlier branch's 0015 is 0016 here). The folded no-op 0022 is gone.
UNCHANGED_MIGRATIONS = {
    "0016_evaluation_system_id_project_platform_project_id.py":
        "0b624fbde65aa2efc2fcdd828b8b5cdc2130be5d6ee1f245587c41b2857a81d4",
}


def ticket(platform_pid, evaluation_pid, key=None, expires=None) -> str:
    """what the backend mints and the door checks: `<expiry>.<HMAC over pid.evaluation.expiry>`
    (with its expiry)."""
    import time

    key = settings.RUN_TICKET_KEY if key is None else key
    expires = int(time.time()) + 3600 if expires is None else expires
    mac = hmac.new(key.encode(), f"{platform_pid}.{evaluation_pid}.{expires}".encode(), hashlib.sha256).hexdigest()
    return f"{expires}.{mac}"


def _projectdb(test):
    try:
        return importlib.import_module("aisc_backend.projectdb")
    except ImportError as exc:
        test.fail(f"aisc_backend/projectdb.py (router, ContextVar, aliases) is missing: {exc}")


# ── The migration that makes the evaluation point at project.system ──


@configurator_only
class TheNewMigration(SimpleTestCase):
    def _file(self):
        found = sorted(MIGRATIONS.glob("0020_*.py"))
        if not found:
            self.fail("aisc_backend/migrations/0020_the_database_is_the_project.py is missing")
        return found[0]

    def test_0020_has_its_expected_name(self):
        self.assertEqual(self._file().name, "0020_the_database_is_the_project.py")

    def test_0020_adds_the_fk_to_project_system_only_when_it_exists(self):
        text = self._file().read_text()
        self.assertIn("RunPython", text, "0020 is a RunPython migration")
        self.assertIn("aisc_backend_evaluation_system_id_fkey", text)
        self.assertRegex(text, r"to_regclass\(\s*'project\.system'\s*\)")
        self.assertRegex(text, r"REFERENCES\s+project\.system\s*\(\s*pid\s*\)\s+ON DELETE SET NULL")
        self.assertIn("postgresql", text, "Postgres only, a no-op on sqlite")
        self.assertNotRegex(text, r"core\.", "0020 names nothing in core")

    def test_0016_is_unchanged(self):
        for name, digest in UNCHANGED_MIGRATIONS.items():
            with self.subTest(migration=name):
                self.assertEqual(hashlib.sha256((MIGRATIONS / name).read_bytes()).hexdigest(), digest)

    def test_the_leaf_is_0041_and_the_chain_goes_back_to_0021(self):
        """The same leaf as test_one_system_per_project.py (test_0041_is_the_leaf)."""
        loader = MigrationLoader(None, ignore_no_migrations=True)
        self.assertEqual(loader.graph.leaf_nodes("aisc_backend"), [CARD_REVISION])
        self.assertEqual({p.key for p in loader.graph.node_map[CARD_REVISION].parents}, {DIMENSIONS_REFERENCED})
        self.assertEqual({p.key for p in loader.graph.node_map[DIMENSIONS_REFERENCED].parents}, {CONVERSATION_ARTIFACTS})
        self.assertEqual({p.key for p in loader.graph.node_map[CONVERSATION_ARTIFACTS].parents}, {RUNS_ENDED})
        self.assertEqual({p.key for p in loader.graph.node_map[RUNS_ENDED].parents}, {STORED_OBJECTS})
        self.assertEqual({p.key for p in loader.graph.node_map[STORED_OBJECTS].parents}, {RUN_PURGE})
        self.assertEqual({p.key for p in loader.graph.node_map[RUN_PURGE].parents}, {RUN_CODE})
        self.assertEqual({p.key for p in loader.graph.node_map[RUN_CODE].parents}, {PLUGIN_MANIFEST})
        self.assertEqual({p.key for p in loader.graph.node_map[PLUGIN_MANIFEST].parents}, {LAUNCH_KEY})
        self.assertEqual({p.key for p in loader.graph.node_map[LAUNCH_KEY].parents}, {MEASURES_ONCE})
        self.assertEqual({p.key for p in loader.graph.node_map[MEASURES_ONCE].parents}, {FILE_HASH})
        self.assertEqual({p.key for p in loader.graph.node_map[FILE_HASH].parents}, {SETTINGS_KEPT})
        self.assertEqual({p.key for p in loader.graph.node_map[SETTINGS_KEPT].parents}, {APPEND_ONLY})
        self.assertEqual({p.key for p in loader.graph.node_map[APPEND_ONLY].parents}, {OWNER_ROLE})
        self.assertEqual({p.key for p in loader.graph.node_map[OWNER_ROLE].parents}, {RETIRED})
        self.assertEqual({p.key for p in loader.graph.node_map[RETIRED].parents}, {OBSERVATION_RUN})
        self.assertEqual({p.key for p in loader.graph.node_map[OBSERVATION_RUN].parents}, {HELPER_REF})
        self.assertEqual({p.key for p in loader.graph.node_map[HELPER_REF].parents}, {JUDGE_KEYS})
        self.assertEqual({p.key for p in loader.graph.node_map[JUDGE_KEYS].parents}, {OUTBOX})
        self.assertEqual({p.key for p in loader.graph.node_map[OUTBOX].parents}, {LEAF})
        self.assertEqual({p.key for p in loader.graph.node_map[LEAF].parents}, {NEW_LEAF})
        parents = loader.graph.node_map[NEW_LEAF].parents
        self.assertEqual({p.key for p in parents}, {FK_MIGRATION})
        parents = loader.graph.node_map[FK_MIGRATION].parents
        self.assertEqual({p.key for p in parents}, {("aisc_backend", "0019_no_login_of_its_own")})


@configurator_only
class TheNewMigrationOnSqlite(TestCase):
    def test_0020_is_applied_as_a_no_op_on_sqlite(self):
        if connection.vendor != "sqlite":
            self.skipTest("about sqlite")
        loader = MigrationLoader(connection)
        self.assertIn(FK_MIGRATION, loader.applied_migrations,
                      "0020 must exist and apply on sqlite (a no-op there)")


# ── settings, router, aliases ──


@configurator_only
class SettingsOfADeployedEngine(SimpleTestCase):
    """What config.settings says when DB_ENGINE is Postgres (read in a child process)."""

    def probe(self, code):
        result = settings_probe(code)
        if not result["ok"]:
            self.fail(f"the probe failed: {result['error']}")
        return result["out"]

    def test_default_is_the_dummy_backend(self):
        engine = self.probe("from django.conf import settings\nout = settings.DATABASES['default']['ENGINE']")
        self.assertEqual(engine, "django.db.backends.dummy")

    def test_the_platform_alias_is_core_only(self):
        alias = self.probe("from django.conf import settings\nout = settings.DATABASES.get('platform')")
        self.assertIsNotNone(alias, "an alias 'platform' for membership and names")
        self.assertEqual(alias["ENGINE"], "django.db.backends.postgresql")
        self.assertEqual(alias["NAME"], "platform")
        self.assertIn("search_path=core", alias.get("OPTIONS", {}).get("options", ""))
        self.assertNotIn("engine", alias.get("OPTIONS", {}).get("options", ""))

    def test_the_router_is_the_project_router(self):
        routers = self.probe("from django.conf import settings\nout = list(settings.DATABASE_ROUTERS)")
        self.assertEqual(routers, ["aisc_backend.projectdb.ProjectDatabaseRouter"])

    def test_a_query_outside_an_admitted_request_fails(self):
        result = settings_probe(
            "from aisc_backend.models import Project\nout = Project.objects.count()")
        self.assertFalse(result["ok"], "an ORM query with no admitted project must fail")
        self.assertNotIn("OperationalError", result["error"],
                         "it must fail before connecting anywhere, not by failing to connect")

    def test_an_alias_per_project_database(self):
        out = self.probe(
            "from aisc_backend import projectdb\n"
            "from django.db import connections\n"
            f"alias = projectdb.alias_for('{EXAMPLE_PID.upper()}')\n"
            "s = connections.settings[alias]\n"
            "out = {'alias': alias, 'NAME': s['NAME'], 'OPTIONS': s.get('OPTIONS', {}),"
            " 'CONN_MAX_AGE': s.get('CONN_MAX_AGE'), 'USER': s.get('USER'), 'ENGINE': s['ENGINE']}")
        self.assertEqual(out["NAME"], EXAMPLE_DB, "the one naming rule")
        self.assertEqual(out["alias"], EXAMPLE_DB)
        self.assertEqual(out["ENGINE"], "django.db.backends.postgresql")
        self.assertEqual(out["USER"], "engine_rw")
        self.assertIn("-c search_path=engine", out["OPTIONS"].get("options", ""))
        self.assertNotIn("core", out["OPTIONS"].get("options", ""))
        self.assertEqual(out["CONN_MAX_AGE"], 0, "no persistent connection per project")

    def test_only_a_pid_names_an_alias(self):
        for bad in ("", "abc", "../platform", EXAMPLE_PID + "x", "platform", "default"):
            with self.subTest(bad=bad):
                result = settings_probe(
                    f"from aisc_backend import projectdb\nout = projectdb.alias_for({bad!r})")
                self.assertFalse(result["ok"], f"{bad!r} must be refused")
                self.assertNotIn("ModuleNotFoundError", result["error"],
                                 "aisc_backend/projectdb.py is missing")


@configurator_only
class TheRouter(SimpleTestCase):
    def router(self):
        projectdb = _projectdb(self)
        if not hasattr(projectdb, "ProjectDatabaseRouter") or not hasattr(projectdb, "admitted"):
            self.fail("projectdb.ProjectDatabaseRouter and projectdb.admitted are the interface")
        return projectdb, projectdb.ProjectDatabaseRouter()

    def test_reads_and_writes_go_to_the_admitted_alias(self):
        from aisc_backend.models import Project
        from aisc_backend.models.evaluation import Evaluation

        projectdb, router = self.router()
        token = projectdb.admitted.set(EXAMPLE_DB)
        try:
            for model in (Project, Evaluation):
                self.assertEqual(router.db_for_read(model), EXAMPLE_DB)
                self.assertEqual(router.db_for_write(model), EXAMPLE_DB)
        finally:
            projectdb.admitted.reset(token)

    def test_nothing_admitted_routes_nowhere(self):
        from aisc_backend.models import Project

        projectdb, router = self.router()
        self.assertIsNone(projectdb.admitted.get(None))
        for pick in (router.db_for_read, router.db_for_write):
            try:
                chosen = pick(Project)
            except Exception:
                continue  # refusing is right
            self.assertNotIn(chosen, (None, "default", "platform"),
                             "with nothing admitted a model is never routed to default or platform")

    def test_never_migrates_platform_or_default(self):
        _, router = self.router()
        self.assertIs(router.allow_migrate("platform", "aisc_backend"), False)
        self.assertIs(router.allow_migrate("default", "aisc_backend"), False)
        self.assertIs(router.allow_migrate(EXAMPLE_DB, "aisc_backend"), True)

    def test_no_relation_across_databases(self):
        from aisc_backend.models import Project

        _, router = self.router()
        a, b = Project(name="a"), Project(name="b")
        a._state.db, b._state.db = EXAMPLE_DB, "project_" + "0" * 32
        self.assertIs(router.allow_relation(a, b), False)
        b._state.db = EXAMPLE_DB
        self.assertIsNot(router.allow_relation(a, b), False)

    def test_the_admitted_alias_crosses_sync_to_async(self):
        from asgiref.sync import sync_to_async
        from aisc_backend.models import Project

        projectdb, router = self.router()

        async def request():
            token = projectdb.admitted.set(EXAMPLE_DB)
            try:
                return await sync_to_async(router.db_for_read)(Project)
            finally:
                projectdb.admitted.reset(token)

        self.assertEqual(asyncio.run(request()), EXAMPLE_DB)


@configurator_only
class OnlyTwoFilesReadPlatform(SimpleTestCase):
    """Raw SQL on core.* only in auth/membership.py and platform_projects.py,
    both on the `platform` alias; the stamp reads project.system."""

    ALLOWED = {"aisc_backend/auth/membership.py", "aisc_backend/platform_projects.py"}

    def sources(self):
        root = BACKEND / "aisc_backend"
        for path in root.rglob("*.py"):
            rel = path.relative_to(BACKEND).as_posix()
            if "/tests/" in rel or "/migrations/" in rel:
                continue
            yield rel, path.read_text()

    #: SQL that reads or writes core, not a comment that names it (models/project.py
    #: and models/evaluation.py mention core.* in comments).
    SQL_ON_CORE = re.compile(r"\b(FROM|JOIN|INTO|UPDATE|to_regclass\(\s*')\s*core\.", re.IGNORECASE)

    def test_core_is_named_only_by_membership_and_the_name_lookup(self):
        naming = sorted(rel for rel, text in self.sources() if self.SQL_ON_CORE.search(text))
        self.assertLessEqual(set(naming), self.ALLOWED, naming)

    def test_those_two_use_the_platform_alias(self):
        for rel in sorted(self.ALLOWED):
            with self.subTest(file=rel):
                text = (BACKEND / rel).read_text()
                self.assertRegex(text, r"connections\[\s*['\"]platform['\"]\s*\]")
                self.assertNotRegex(text, r"from django\.db import[^\n]*\bconnection\b(?!s)")

    def test_latest_reads_the_saved_versions_of_project_system(self):
        from aisc_backend.repositories import system_version_repository

        self.assertEqual(system_version_repository.LATEST,
                         "SELECT pid FROM project.saved_system ORDER BY number DESC LIMIT 1")


@configurator_only
class TheOneShotMigrates(SimpleTestCase):
    def test_migrate_projects_is_a_command(self):
        from django.core.management import get_commands

        self.assertEqual(get_commands().get("migrate_projects"), "aisc_backend",
                         "manage.py migrate_projects")

    def test_it_takes_an_advisory_lock_per_database(self):
        path = BACKEND / "aisc_backend" / "management" / "commands" / "migrate_projects.py"
        if not path.exists():
            self.fail("aisc_backend/management/commands/migrate_projects.py is missing")
        self.assertRegex(path.read_text(), r"pg_advisory(_xact)?_lock")

    def test_the_configurator_migrates_through_the_one_shot(self):
        """The image is shared with standalone, whose start runs `manage.py migrate`
        (master's Dockerfile, kept), so this no longer pins the Dockerfile. In the Configurator
        the engine's migrations run through the compose one-shot aisc-backend-migrate, which
        runs `migrate_projects` over every project database; `default` is the dummy backend
        there, so a plain `migrate` has no database to write. That the Configurator's
        compose runs the one-shot and not a plain migrate is checked at the compose level."""
        result = settings_probe(
            "from django.conf import settings\n"
            "from django.core.management import get_commands\n"
            "out = [settings.PROJECT_DATABASES, settings.DATABASES['default']['ENGINE'],"
            " get_commands().get('migrate_projects')]")
        if not result["ok"]:
            self.fail(f"the probe failed: {result['error']}")
        self.assertEqual(result["out"], [True, "django.db.backends.dummy", "aisc_backend"],
                         "a deployed Configurator has project databases and migrate_projects")


# ── the door ──


ISSUER = "http://keycloak:8080/realms/aisc"
A_PID = "11111111-1111-4111-8111-111111111111"


class _FakeKey:
    def __init__(self, key):
        self.key = key


class PlatformStub:
    """The platform database as the membership lookup reads it: one project, the caller's role in it.

    `role` None is a stranger, `exists` False a pid the platform has no project for, and `down` a
    database that cannot be read.
    """

    def __init__(self, role=None, exists=True, down=False):
        self.role, self.exists, self.down = role, exists, down

    def cursor(self):
        return _PlatformCursor(self)


class _PlatformCursor:
    def __init__(self, platform):
        self.platform = platform

    def execute(self, sql, params=None):
        if self.platform.down:
            raise DatabaseError("simulated: platform is down")

    def fetchone(self):
        return (A_PID, "alpha", self.platform.role) if self.platform.exists else None


@configurator_only
class DoorCase(SimpleTestCase):
    """The API through Django's middleware, auth on, membership stubbed.

    SimpleTestCase: no database may be touched, so a request that reaches a
    query before the door has refused shows up as a failure, not a pass.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from cryptography.hazmat.primitives.asymmetric import rsa

        cls.private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    def setUp(self):
        from aisc_backend.auth import keycloak

        fake_client = mock.Mock(
            get_signing_key_from_jwt=mock.Mock(return_value=_FakeKey(self.private_key.public_key())))
        for patcher in (
            mock.patch.object(keycloak, "AUTH_ENABLED", True),
            mock.patch.object(keycloak, "KEYCLOAK_ISSUER", ISSUER),
            mock.patch.object(keycloak, "_get_jwks_client", return_value=fake_client),
            mock.patch.dict("os.environ", {"INTERNAL_API_KEY": "the-internal-key"}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        # ASGI, as deployed: LoggingNinjaAPI reads request.scope, which the
        # WSGI test client does not have (it would answer 500 for everything).
        self.client = AsyncClient(raise_request_exception=False)

    def bearer(self, roles=("primary-user",), subject="alice", client="aisc-gateway"):
        import datetime

        import jwt

        now = datetime.datetime.now(datetime.timezone.utc)
        token = jwt.encode({"sub": subject, "preferred_username": subject, "iss": ISSUER, "azp": client, "iat": now,
                            "exp": now + datetime.timedelta(minutes=5),
                            "realm_access": {"roles": list(roles)}},
                           self.private_key, algorithm="RS256")
        return f"Bearer {token}"

    def call(self, method, path, headers, body=None):
        kwargs = {"headers": headers}
        if body is not None:
            kwargs.update(data=body, content_type="application/json")
        async def go():
            return await getattr(self.client, method.lower())(path, **kwargs)

        return asyncio.run(go())

    def as_role(self, role, exists=True):
        return mock.patch("aisc_backend.auth.membership._platform",
                          return_value=PlatformStub(role, exists=exists))


@configurator_only
class TheDoorOrder(DoorCase):
    """The door's checks as one table, in their order: each row names what the caller
    sends and what the door answers. A later check never runs before an earlier
    one (e.g. a non-pid header is 404 even without a token, a stranger writing is
    404 not 403). "opens" means every check passed and the door then, and only
    then, opened the header's project database (projectdb.alias_for).

    The row "a pid with no core.project row is 404" needs the platform database
    and is in test_isolation_engine_db.py (TheDoorOnPostgres)."""

    PATH = f"/api/v1/projects/{uuid.uuid4()}"
    READ_POST = f"/api/v1/evaluations/{uuid.uuid4()}/measurements/metric-names"
    DELETE_PATH = f"/api/v1/components/{uuid.uuid4()}"
    UNREADABLE = "unreadable"
    NO_PROJECT = "no such project"

    #: (row, method, path, project header or None, token role or None, membership, expected)
    TABLE = [
        ("no header, no token", "GET", "PATH", None, None, "owner", 400),
        ("no header, a token", "GET", "PATH", None, "primary-user", "owner", 400),
        ("not a pid, no token", "GET", "PATH", "abc", None, "owner", 404),
        ("not a pid: a path", "GET", "PATH", "../platform", "primary-user", "owner", 404),
        ("not a pid: a database name", "GET", "PATH", "project_" + "0" * 32, "primary-user", "owner", 404),
        ("not a pid: a pid and more", "GET", "PATH", A_PID + "x", "primary-user", "owner", 404),
        ("a pid, no token", "GET", "PATH", A_PID, None, "owner", 401),
        ("membership unreadable", "GET", "PATH", A_PID, "primary-user", UNREADABLE, 503),
        ("a stranger reading", "GET", "PATH", A_PID, "primary-user", None, 404),
        ("a stranger writing", "PATCH", "PATH", A_PID, "primary-user", None, 404),
        ("a viewer writing", "PATCH", "PATH", A_PID, "primary-user", "viewer", 403),
        ("a viewer deleting", "DELETE", "DELETE_PATH", A_PID, "primary-user", "viewer", 403),
        ("a viewer reading", "GET", "PATH", A_PID, "primary-user", "viewer", "opens"),
        ("a viewer's read POST (READ_POSTS)", "POST", "READ_POST", A_PID, "primary-user", "viewer", "opens"),
        ("an editor writing", "PATCH", "PATH", A_PID, "primary-user", "editor", "opens"),
        ("an admin, not a member", "GET", "PATH", A_PID, "admin", None, "opens"),
        ("an admin, a project the platform does not have", "GET", "PATH", A_PID, "admin", NO_PROJECT, 404),
        ("a member, a project the platform does not have", "GET", "PATH", A_PID, "primary-user", NO_PROJECT, 404),
        ("the header in upper case", "GET", "PATH", A_PID.upper(), "primary-user", "owner", "opens"),
    ]

    def test_the_door_order(self):
        try:
            projectdb = importlib.import_module("aisc_backend.projectdb")
        except ImportError:
            projectdb = None
        for row, method, path, header, token, member, expected in self.TABLE:
            with self.subTest(row=row):
                headers = {}
                if header is not None:
                    headers["X-AISC-Project"] = header
                if token is not None:
                    headers["Authorization"] = self.bearer(roles=(token,))
                if member == self.UNREADABLE:
                    stub = mock.patch("aisc_backend.auth.membership._platform",
                                      return_value=PlatformStub(down=True))
                elif member == self.NO_PROJECT:
                    stub = self.as_role(None, exists=False)
                else:
                    stub = self.as_role(member)
                opened = []

                def spy(pid):
                    opened.append(str(pid).lower())
                    raise DatabaseError("stop here: the door opened the database")

                body = {"name": "renamed"} if method in ("PATCH", "POST") else None
                with stub:
                    if projectdb is not None and hasattr(projectdb, "alias_for"):
                        with mock.patch.object(projectdb, "alias_for", side_effect=spy):
                            response = self.call(method, getattr(self, path), headers, body)
                    else:
                        response = self.call(method, getattr(self, path), headers, body)
                if expected == "opens":
                    self.assertIsNotNone(projectdb, "aisc_backend/projectdb.py is missing")
                    self.assertEqual(opened, [A_PID], f"{row}: the door must open {A_PID}'s database")
                else:
                    self.assertEqual(response.status_code, expected, f"{row}")
                    self.assertEqual(opened, [], f"{row}: a refused call opens no database")


@configurator_only
class TheDoorsExemptions(DoorCase):
    """the unauthenticated and project-less routes need no header."""

    def test_docs_and_openapi_need_nothing(self):
        for path in ("/api/docs", "/api/openapi.json"):
            with self.subTest(path=path):
                self.assertEqual(self.call("GET", path, {}).status_code, 200)

    def test_project_less_routes_need_no_header(self):
        for path in ("/api/v1/app/app-name", "/api/v1/me", "/api/v1/me/admin", "/api/v1/audit",
                     "/api/v1/plugins"):
            with self.subTest(path=path):
                response = self.call("GET", path, {"Authorization": self.bearer(roles=("admin",))})
                self.assertNotEqual(response.status_code, 400, f"{path} is exempt")

    def test_installing_a_plugin_needs_the_header(self):
        response = self.call("POST", "/api/v1/plugins", {"Authorization": self.bearer(roles=("admin",))},
                             body={"package_name": "demo", "version": "0.1", "project_uuid": str(uuid.uuid4())})
        self.assertEqual(response.status_code, 400)


@configurator_only
class TheWorkersTicket(DoorCase):
    """an internal call needs the shared secret (401) and a run ticket
    bound to that project and that evaluation (403)."""

    def internal(self, evaluation, project=A_PID, run=None, secret="the-internal-key", named=None, path=None):
        headers = {"X-Internal-Secret": secret, "X-AISC-Project": project,
                   "X-AISC-Evaluation": str(evaluation if named is None else named)}
        if run is not None:
            headers["X-AISC-Run"] = run
        return self.call("GET", path or f"/api/v1/internal/evaluations/{evaluation}", headers)

    def test_wrong_secret_is_401(self):
        evaluation = uuid.uuid4()
        self.assertEqual(self.internal(evaluation, run=ticket(A_PID, evaluation), secret="wrong").status_code, 401)

    def test_no_ticket_is_403(self):
        self.assertEqual(self.internal(uuid.uuid4()).status_code, 403)

    def test_a_ticket_of_another_evaluation_is_403(self):
        self.assertEqual(self.internal(uuid.uuid4(), run=ticket(A_PID, uuid.uuid4())).status_code, 403)

    def test_a_ticket_of_another_project_is_403(self):
        evaluation = uuid.uuid4()
        other = str(uuid.uuid4())
        self.assertEqual(self.internal(evaluation, run=ticket(other, evaluation)).status_code, 403)

    def test_a_forged_ticket_is_403(self):
        evaluation = uuid.uuid4()
        self.assertEqual(self.internal(evaluation, run=ticket(A_PID, evaluation, key="not-the-key")).status_code, 403)

    def test_the_path_and_the_named_evaluation_must_agree(self):
        evaluation, other = uuid.uuid4(), uuid.uuid4()
        response = self.internal(evaluation, run=ticket(A_PID, other), named=other)
        self.assertEqual(response.status_code, 403, "a ticket for another evaluation named in the header")

    def test_a_route_without_an_evaluation_needs_the_named_one(self):
        evaluation = uuid.uuid4()
        for path in (f"/api/v1/internal/projects/settings/{uuid.uuid4()}",
                     "/api/v1/internal/files/dataset/some-file.csv",
                     "/api/v1/internal/files/model/some-model.onnx"):
            with self.subTest(path=path):
                headers = {"X-Internal-Secret": "the-internal-key", "X-AISC-Project": A_PID,
                           "X-AISC-Run": ticket(A_PID, evaluation)}
                self.assertEqual(self.call("GET", path, headers).status_code, 403,
                                 "no X-AISC-Evaluation, nothing to bind the ticket to")
                headers["X-AISC-Evaluation"] = str(uuid.uuid4())
                self.assertEqual(self.call("GET", path, headers).status_code, 403,
                                 "the ticket is not for the evaluation named")

    def test_no_project_header_is_400(self):
        evaluation = uuid.uuid4()
        response = self.call("GET", f"/api/v1/internal/evaluations/{evaluation}",
                             {"X-Internal-Secret": "the-internal-key", "X-AISC-Run": ticket(A_PID, evaluation),
                              "X-AISC-Evaluation": str(evaluation)})
        self.assertEqual(response.status_code, 400)


@configurator_only
class TheStartRouteMintsTheTicket(TestCase):
    """The run ticket through the start route, on the test runner's database (as test_evaluation_system_stamp)."""

    async def test_an_editor_starting_a_run_dispatches_the_ticket(self):
        from ninja.testing import TestAsyncClient

        from aisc_backend.auth import keycloak
        from aisc_backend.models import Plugin, PluginConfig, Project, ProjectStatus
        from aisc_backend.routers.evaluation import router as evaluation_router

        project = await Project.objects.acreate(name="MCAS", status=ProjectStatus.Created,
                                                platform_project_id=A_PID)
        plugin = await Plugin.objects.acreate(name="Demo", display_name="Demo", description="",
                                              package_name="demo", version="0.1", project=project,
                                              enabled=True)
        config = await PluginConfig.objects.acreate(plugin=plugin, config={})
        plugin.current_config = config
        await plugin.asave()
        no_errors = {"missing": [], "invalid": [], "ambiguous": []}
        from aisc_backend.services import celery_service

        send = mock.Mock(return_value=mock.Mock(task_id=str(uuid.uuid4())))
        with mock.patch.object(keycloak, "AUTH_ENABLED", False), \
             as_declared(mock.Mock(project_config_definitions=[], target_kinds=())), \
             mock.patch("aisc_backend.routers.evaluation.validate_plugin_settings",
                        new=mock.AsyncMock(return_value=no_errors)), \
             mock.patch.object(celery_service.celery, "send_task", new=send):
            response = await TestAsyncClient(evaluation_router).post(
                "/task", json={"project_pid": str(project.pid),
                               "plugins_to_run": [{"name": "Demo", "inputs": []}]},
                headers={"Authorization": "Bearer development"})
        self.assertEqual(response.status_code, 200, response.content)
        evaluation_pid = response.json()["pid"]
        send.assert_called_once()
        name = send.call_args.args[0] if send.call_args.args else send.call_args.kwargs.get("name")
        args = send.call_args.kwargs.get("args") or send.call_args.args[1]
        self.assertEqual(name, "aisc_eval.celery_tasks.run_evaluation")
        self.assertEqual([str(a) for a in args], [str(evaluation_pid)],
                         "the task is the upstream run_evaluation(evaluation_pid)")
        run = (send.call_args.kwargs.get("headers") or {}).get("aisc_run") or {}
        self.assertEqual((run.get("project"), run.get("evaluation")), (A_PID, str(evaluation_pid)),
                         "the run (project, evaluation, ticket) travels in the aisc_run header")
        from aisc_backend import projectdb
        self.assertTrue(projectdb.ticket_is_valid(A_PID, evaluation_pid, run.get("ticket")),
                        "the ticket is the one the door accepts for this project and evaluation")
        self.assertNotRegex(repr(send.call_args), r"postgres|password|dbname",
                            "a task never carries a DSN")
