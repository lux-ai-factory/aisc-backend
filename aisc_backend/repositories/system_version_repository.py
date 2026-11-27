"""The latest saved AI card version of a project (project.system), for the test stamp.

Each project's card versions are the rows of
`project.system` in the project's own database, so the latest is the highest
number among the saved ones (`project.saved_system`, which leaves out a version
withdrawn because its card was never saved), read on the database the evaluation
is written to. The read takes the card lock shared first, so it never reads
while qualification is storing a card.
"""
import logging
import uuid

from aisc_identity import card_lock
from django.db import DEFAULT_DB_ALIAS, DatabaseError, connections, transaction

from aisc_backend import projectdb

logger = logging.getLogger(__name__)
LATEST = "SELECT pid FROM project.saved_system ORDER BY number DESC LIMIT 1"
#: the latest version with the revision its card is at: the card state a run is stamped with
LATEST_STATE = "SELECT pid, card_revision FROM project.saved_system ORDER BY number DESC LIMIT 1"


def latest_system_pid_sync(platform_project_id: uuid.UUID | None, using: str | None = None) -> uuid.UUID | None:
    """The pid of the project's highest-numbered card version, or None (latest_card_state_sync)."""
    state = latest_card_state_sync(platform_project_id, using=using, query=LATEST)
    return state[0] if state else None


def latest_card_state_sync(platform_project_id: uuid.UUID | None, using: str | None = None,
                           query: str = LATEST_STATE) -> tuple[uuid.UUID, int | None] | None:
    """The project's card state: the pid of its highest-numbered card version and the revision its card is at
    (None with LATEST, which reads only the pid); None when there is none.

    `using` is the database alias to read (the one the evaluation is saved to);
    by default the admitted project's. None when the engine project is not
    linked to the platform, on sqlite, when project.saved_system is absent, when the
    project has no version yet, or when the query fails (it runs in a
    savepoint, so a failure spoils nothing).
    """
    if platform_project_id is None:
        return None
    alias = using or projectdb.admitted.get() or DEFAULT_DB_ALIAS
    connection = connections[alias]
    if connection.vendor != "postgresql":
        return None
    try:
        with transaction.atomic(using=alias):
            with connection.cursor() as cursor:
                cursor.execute("SELECT to_regclass('project.saved_system') IS NOT NULL")
                if not cursor.fetchone()[0]:
                    return None
                card_lock.shared(connection.connection)
                cursor.execute(query)
                row = cursor.fetchone()
    except DatabaseError:
        logger.warning("could not read the latest system version of %s",
                       platform_project_id, exc_info=True)
        return None
    if not row:
        return None
    return uuid.UUID(str(row[0])), (int(row[1]) if len(row) > 1 and row[1] is not None else None)
