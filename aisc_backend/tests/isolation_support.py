"""Helpers for the isolation tests.

Not a test module. Two kinds of help:

- `settings_probe`: imports config.settings in a child process with the
  environment of a deployed engine (Postgres), so the tests can read what the
  settings would be there without a database and without changing this
  process's settings.
- `Cluster`: a throwaway Postgres named by ENGINE_TEST_SUPERUSER_URL (the
  superuser DSN of the throwaway's `platform` database, with init/platform-db.sql,
  init/project-databases.sql, init/report-roles.sql and init/inspector-role.sql
  applied). It makes platform projects and their databases through the
  platform's own `projectdb.provision`, so they get the real template. It refuses
  port 5432 (the running stack) and a DSN without a host.

Nothing here prints a DSN or a password.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
from pathlib import Path
from urllib.parse import urlparse
import unittest

from django.conf import settings

BACKEND = Path(__file__).resolve().parents[2]
#: The monorepo holding platform/ and scripts/ (the platform's provisioning and the live shape).
#: The engine's own repository has neither: point AISC_ISOLATION_REPO at a monorepo checkout.
REPO = Path(os.environ.get("AISC_ISOLATION_REPO") or BACKEND.parents[1])
PLATFORM = REPO / "platform"
LIVE_SHAPE = REPO / "scripts" / "tests" / "fixtures" / "isolation" / "live_shape.sql"

#: Tables the engine's migrations make that the live shape predates, with the migration that made each.
TABLES_NEWER_THAN_LIVE_SHAPE: dict[str, str] = {
    "engine_deployment": "0021_engine_deployment_marker",
    "aisc_backend_ledgeroutbox": "0023_ledger_outbox",
}
#: Columns on tables the live shape has, made by a later migration, as (table, column). Their foreign key and
#: index, which name the column, are as new.
COLUMNS_NEWER_THAN_LIVE_SHAPE: dict[tuple[str, str], str] = {
    ("aisc_backend_observation", "evaluation_plugin_id"): "0026_observation_evaluation_plugin",
    ("aisc_backend_evaluationinput", "helper_ref"): "0025_evaluation_input_helper_ref",
    ("aisc_backend_aicomponent", "retired_at"): "0027_component_retired_at",
    ("aisc_backend_projectconfig", "deleted_at"): "0030_settings_are_kept",
    ("aisc_backend_aicomponent", "data_sha256"): "0031_component_file_hash",
    ("aisc_backend_evaluation", "launch_key"): "0033_evaluation_launch_key",
    ("aisc_backend_plugin", "manifest"): "0034_plugin_manifest_and_pins",
    ("aisc_backend_plugin", "wheel_sha256"): "0034_plugin_manifest_and_pins",
    ("aisc_backend_plugin", "dependency_lock"): "0034_plugin_manifest_and_pins",
    ("aisc_backend_plugin", "code_identity"): "0034_plugin_manifest_and_pins",
    ("aisc_backend_evaluationplugin", "wheel_sha256"): "0035_run_code_identity",
    ("aisc_backend_evaluationplugin", "code_digest"): "0035_run_code_identity",
    ("aisc_backend_evaluationplugin", "code_commit"): "0035_run_code_identity",
    ("aisc_backend_evaluationplugin", "code_dirty"): "0035_run_code_identity",
    ("aisc_backend_evaluation", "purged_at"): "0036_run_purge",
    ("aisc_backend_artifact", "holds_conversation"): "0039_artifact_holds_conversation",
    ("aisc_backend_evaluation", "card_revision"): "0041_evaluation_card_revision",
}
#: Constraints on tables the live shape has, made by a later migration, by name.
CONSTRAINTS_NEWER_THAN_LIVE_SHAPE: dict[str, str] = {
    "evaluation_input_component_or_helper_ref": "0025_evaluation_input_helper_ref",
    "one_metric_per_name": "0032_measures_recorded_once",
}
#: Columns the live shape has whose nullability a later migration changed, as (table, column): a run input
#: names a component or a helper, so its component may be empty.
COLUMNS_CHANGED_SINCE_LIVE_SHAPE: dict[tuple[str, str], str] = {
    ("aisc_backend_evaluationinput", "component_id"): "0025_evaluation_input_helper_ref",
}
#: Unique keys of the live shape that a later migration narrowed to the rows not deleted: the key's constraint
#: is gone, and its index is the same but for its WHERE clause.
UNIQUE_KEYS_NARROWED_SINCE_LIVE_SHAPE: dict[str, str] = {
    "unique_project_config_key": "0030_settings_are_kept",
}
#: Indexes on tables the live shape has, made by a later migration.
INDEXES_NEWER_THAN_LIVE_SHAPE: dict[str, str] = {
    "aisc_one_system_target_per_system": "0022_one_system_target_per_system",
    "one_metric_per_name": "0032_measures_recorded_once",
    # Django's second index of a unique text column, for LIKE lookups; its definition names the column with
    # its operator class, so the column's exemption does not cover it
    "aisc_backend_evaluation_launch_key_aa408c96_like": "0033_evaluation_launch_key",
}


def newer_than_live_shape(kind: str, row: tuple) -> bool:
    """True when this catalog row (a row of `catalog()`'s `kind`) comes from a migration the live shape predates."""
    if kind in ("tables", "columns", "constraints", "indexes") and row[0] in TABLES_NEWER_THAN_LIVE_SHAPE:
        return True
    # a sequence row starts with the sequence's name: Django names a table's id sequence <table>_id_seq
    if kind == "sequences" and any(row[0] == f"{table}_id_seq" for table in TABLES_NEWER_THAN_LIVE_SHAPE):
        return True
    if kind == "columns" and (row[0], row[1]) in COLUMNS_NEWER_THAN_LIVE_SHAPE:
        return True
    # a constraint or index row ends with its definition, which names its columns in parentheses
    if kind in ("constraints", "indexes") and any(
            row[0] == table and f"({column})" in row[-1] for table, column in COLUMNS_NEWER_THAN_LIVE_SHAPE):
        return True
    if kind == "constraints" and row[1] in CONSTRAINTS_NEWER_THAN_LIVE_SHAPE:
        return True
    return kind == "indexes" and row[1] in INDEXES_NEWER_THAN_LIVE_SHAPE


def as_compared(kind: str, row: tuple) -> tuple:
    """The catalog row as the live-shape comparison sees it: a column whose nullability a later migration
    changed has its not-null field (the fourth) set to None; every other row is left as it is."""
    if kind == "columns" and (row[0], row[1]) in COLUMNS_CHANGED_SINCE_LIVE_SHAPE:
        return (*row[:3], None, *row[4:])
    if kind == "indexes" and row[1] in UNIQUE_KEYS_NARROWED_SINCE_LIVE_SHAPE:     # compared without its WHERE
        return (*row[:-1], row[-1].split(" WHERE ", 1)[0])
    return row

#: The example pid of every language's tests.
EXAMPLE_PID = "3f2b8c1e-0d4a-4e7b-9a55-1c2d3e4f5a6b"
EXAMPLE_DB = "project_3f2b8c1e0d4a4e7b9a551c2d3e4f5a6b"

SUPERUSER_URL_VAR = "ENGINE_TEST_SUPERUSER_URL"

#: Isolation is the Configurator's : a standalone run skips it.
configurator_only = unittest.skipUnless(settings.AISC_DEPLOYMENT == "configurator",
                                        "configurator mode only (AISC_DEPLOYMENT=configurator)")

DEPLOYED_ENV = {
    "AISC_DEPLOYMENT": "configurator",
    "DB_ENGINE": "django.db.backends.postgresql",
    "DB_NAME": "platform",
    "DB_USER": "engine_rw",
    "DB_PASSWORD": "not-a-real-password",
    "DB_HOST": "127.0.0.1",
    "DB_PORT": "1",  # nothing listens there: the probe must not need a database
    "DB_SCHEMA": "engine",
    # the run tickets' key, the backend's alone (deployment.check_environment refuses to start without it)
    "DJANGO_SECRET_KEY": "not-the-django-secret",
    "RUN_TICKET_KEY": "not-a-real-ticket-key",
    # the Configurator refuses to start without the door's bearer check (deployment.check_environment)
    "AUTH_ENABLED": "true",
    # and without the key of the credentials it stores, of its own (not DJANGO_SECRET_KEY)
    "ENGINE_SECRETS_KEY": "bm90LWEtcmVhbC1lbmdpbmUta2V5LTAxMjM0NTY3ODk=",
}


def database_name(pid) -> str:
    return "project_" + str(pid).lower().replace("-", "")


def settings_probe(code: str, extra_env: dict | None = None) -> dict:
    """Run `code` after django.setup() under the deployed environment.

    `code` must assign a JSON-serialisable value to `out`. Returns
    {"ok": True, "out": ...} or {"ok": False, "error": "<type>: <message>"}.
    """
    script = (
        "import json, django\n"
        "django.setup()\n"
        "try:\n"
        + "".join(f"    {line}\n" for line in code.strip().splitlines())
        + "    print('PROBE' + json.dumps({'ok': True, 'out': out}, default=str))\n"
        "except BaseException as exc:\n"
        "    print('PROBE' + json.dumps({'ok': False, 'error': type(exc).__name__ + ': ' + str(exc)[:300]}))\n"
    )
    env = dict(os.environ)
    env.update(DEPLOYED_ENV)
    env.update(extra_env or {})
    env["DJANGO_SETTINGS_MODULE"] = "config.settings"
    done = subprocess.run([sys.executable, "-c", script], cwd=BACKEND, env=env,
                          capture_output=True, text=True, timeout=120)
    for line in done.stdout.splitlines():
        if line.startswith("PROBE"):
            return json.loads(line[len("PROBE"):])
    return {"ok": False, "error": "probe crashed: " + done.stderr.strip().splitlines()[-1][:300]
            if done.stderr.strip() else "probe printed nothing"}


def superuser_url() -> str | None:
    url = os.environ.get(SUPERUSER_URL_VAR)
    if not url:
        return None
    parsed = urlparse(url)
    if not parsed.hostname or (parsed.port or 5432) == 5432:
        raise RuntimeError(f"{SUPERUSER_URL_VAR} must name a throwaway Postgres on a port other than 5432")
    return url


def dsn_for(url: str, dbname: str | None = None, user: str | None = None, password: str | None = None) -> str:
    from psycopg.conninfo import make_conninfo

    kwargs = {}
    if dbname:
        kwargs["dbname"] = dbname
    if user:
        kwargs["user"] = user
        kwargs["password"] = password if password is not None else user
    return make_conninfo(url.replace("postgresql+psycopg://", "postgresql://"), **kwargs)


def _platform_on_path():
    if str(PLATFORM) not in sys.path:
        sys.path.insert(0, str(PLATFORM))


class Cluster:
    """Platform projects and their databases on the throwaway, cleaned up after."""

    def __init__(self, url: str):
        self.url = url
        self.pids: list[str] = []
        self.extra_databases: list[str] = []

    def connect(self, dbname: str | None = None, autocommit: bool = True):
        import psycopg

        return psycopg.connect(dsn_for(self.url, dbname), autocommit=autocommit)

    def platform_schema(self):
        """core.* as the platform makes it at start (platform_service.migrate, as
        platform_migrator, whose sessions act as platform_owner). Idempotent."""
        import psycopg

        _platform_on_path()
        from platform_service.migrate import migrate

        with psycopg.connect(dsn_for(self.url, user="platform_migrator")) as conn:
            migrate(conn)

    def platform_project(self, name: str, members: dict[str, str]) -> str:
        """A core.project row and its members; returns its pid."""
        self.platform_schema()
        pid = str(uuid.uuid4())
        with self.connect() as conn:
            conn.execute("INSERT INTO core.project (pid, name, slug) VALUES (%s, %s, %s)",
                         (pid, name, f"iso-eng-{pid[:8]}"))
            for subject, role in members.items():
                conn.execute("INSERT INTO core.project_member (project_id, subject, role) VALUES (%s, %s, %s)",
                             (pid, subject, role))
        self.pids.append(pid)
        return pid

    def provision(self, pid: str) -> str:
        """The project's database with every template file there is (projectdb.provision, as platform_migrator,
        as the platform makes it)."""
        _platform_on_path()
        from platform_service import projectdb

        return projectdb.provision(dsn_for(self.url, user="platform_migrator"), pid)

    def bare_database(self) -> str:
        """A project_<hex> database with no template: engine_rw may not connect to it."""
        name = database_name(uuid.uuid4())
        with self.connect() as conn:
            conn.execute(f'CREATE DATABASE "{name}"')
            conn.execute(f'REVOKE ALL ON DATABASE "{name}" FROM PUBLIC')
        self.extra_databases.append(name)
        return name

    def scratch_database(self, prefix: str) -> str:
        name = f"{prefix}_{uuid.uuid4().hex[:12]}"
        with self.connect() as conn:
            conn.execute(f'CREATE DATABASE "{name}"')
        self.extra_databases.append(name)
        return name

    def drop_database(self, name: str):
        with self.connect() as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')

    def rows(self, dbname: str, query: str, params=()):
        with self.connect(dbname) as conn:
            return conn.execute(query, params).fetchall()

    def cleanup(self):
        for pid in self.pids:
            self.drop_database(database_name(pid))
        for name in self.extra_databases:
            self.drop_database(name)
        if self.pids:
            with self.connect() as conn:
                conn.execute("DELETE FROM core.project_member WHERE project_id = ANY(%s::uuid[])", (self.pids,))
                conn.execute("DELETE FROM core.project WHERE pid = ANY(%s::uuid[])", (self.pids,))


#: The catalog of one schema, as sets that can be compared between databases.
CATALOG_QUERIES = {
    "tables": """
        SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = %(s)s AND c.relkind IN ('r', 'p')""",
    "columns": """
        SELECT c.relname, a.attname, format_type(a.atttypid, a.atttypmod), a.attnotnull,
               coalesce(pg_get_expr(d.adbin, d.adrelid), '')
        FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
        WHERE n.nspname = %(s)s AND c.relkind IN ('r', 'p') AND a.attnum > 0 AND NOT a.attisdropped""",
    "constraints": """
        SELECT c.relname, k.conname, k.contype, pg_get_constraintdef(k.oid)
        FROM pg_constraint k JOIN pg_class c ON c.oid = k.conrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = %(s)s""",
    "indexes": """
        SELECT tablename, indexname, indexdef FROM pg_indexes WHERE schemaname = %(s)s""",
    "sequences": """
        SELECT sequencename, data_type::text FROM pg_sequences WHERE schemaname = %(s)s""",
}


def catalog(conn, schema: str) -> dict[str, set]:
    return {kind: {tuple(r) for r in conn.execute(q, {"s": schema}).fetchall()}
            for kind, q in CATALOG_QUERIES.items()}


# ── calling the API as deployed (ASGI, auth on), without Django's test databases ──

ISSUER = "http://keycloak:8080/realms/aisc"
INTERNAL_KEY = "the-internal-key"


class _FakeKey:
    def __init__(self, key):
        self.key = key


class ApiCaller:
    """Signs tokens with a throwaway RSA key and calls the API through Django's
    ASGI test client, with authentication on. Membership is NOT stubbed: the
    door reads core.project_member of the throwaway `platform`.

    Use as `self.api = ApiCaller(); self.addCleanup(self.api.stop)` in setUp.
    """

    _private_key = None

    def __init__(self):
        import unittest.mock as mock

        from cryptography.hazmat.primitives.asymmetric import rsa
        from django.test import AsyncClient

        from aisc_backend.auth import keycloak

        if ApiCaller._private_key is None:
            ApiCaller._private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        fake_client = mock.Mock(get_signing_key_from_jwt=mock.Mock(
            return_value=_FakeKey(ApiCaller._private_key.public_key())))
        self._patchers = [
            mock.patch.object(keycloak, "AUTH_ENABLED", True),
            mock.patch.object(keycloak, "KEYCLOAK_ISSUER", ISSUER),
            mock.patch.object(keycloak, "_get_jwks_client", return_value=fake_client),
            mock.patch.dict("os.environ", {"INTERNAL_API_KEY": INTERNAL_KEY}),
        ]
        for patcher in self._patchers:
            patcher.start()
        self.client = AsyncClient(raise_request_exception=False)

    def stop(self):
        for patcher in reversed(self._patchers):
            patcher.stop()

    def bearer(self, subject="alice", roles=("primary-user",)) -> str:
        import datetime

        import jwt

        now = datetime.datetime.now(datetime.timezone.utc)
        token = jwt.encode({"sub": subject, "preferred_username": subject, "iss": ISSUER, "azp": "aisc-gateway",
                            "iat": now,
                            "exp": now + datetime.timedelta(minutes=5),
                            "realm_access": {"roles": list(roles)}},
                           ApiCaller._private_key, algorithm="RS256")
        return f"Bearer {token}"

    def call(self, method: str, path: str, headers: dict, body=None):
        import asyncio

        kwargs = {"headers": headers}
        if isinstance(body, tuple) and body[0] == "multipart":
            from django.core.files.uploadedfile import SimpleUploadedFile

            fields = dict(body[1], file=SimpleUploadedFile("probe.txt", b"probe", "text/plain"))
            if method.upper() == "POST":
                # Django's test client re-encodes POST bodies that are dicts of fields itself;
                # passing already-encoded multipart bytes makes it try `.items()` on bytes.
                kwargs.update(data=fields)
            else:
                from django.test.client import BOUNDARY, MULTIPART_CONTENT, encode_multipart

                kwargs.update(data=encode_multipart(BOUNDARY, fields), content_type=MULTIPART_CONTENT)
        elif body is not None:
            kwargs.update(data=body, content_type="application/json")

        async def go():
            return await getattr(self.client, method.lower())(path, **kwargs)

        return asyncio.run(go())

    def as_member(self, method, path, project, subject="alice", body=None, roles=("primary-user",)):
        return self.call(method, path, {"Authorization": self.bearer(subject, roles),
                                        "X-AISC-Project": str(project)}, body)

    def as_worker(self, method, path, project, evaluation, body=None):
        from aisc_backend import projectdb

        # the backend's own minting (with its expiry), so this cannot drift from it
        ticket = projectdb.run_ticket(project, evaluation)
        return self.call(method, path, {"X-Internal-Secret": INTERNAL_KEY, "X-AISC-Project": str(project),
                                        "X-AISC-Run": ticket, "X-AISC-Evaluation": str(evaluation)}, body)
