"""Startup database migrations.

Runs Alembic to head and keeps track of the head revision's script
content, so a database stamped at the current bundle revision is
replayed when later commits fold more steps into that same revision
id — the case where plain `upgrade head` has nothing to do while the
database is missing the schema the folded steps add.

The work is serialized across server replicas with a database-wide
advisory lock, so two instances starting at once cannot both stamp,
migrate, or replay the same revision.
"""

import hashlib
import logging
import re
from pathlib import Path
from typing import Optional

import sqlalchemy as sa
from alembic import command
from alembic.config import Config as AlembicConfig
from alembic.script import ScriptDirectory

logger = logging.getLogger(__name__)

# Keyed by Alembic revision, holding the sha256 of the revision's
# script when it last ran on this database.
FINGERPRINT_TABLE = 'gpustack_migration_fingerprints'

# Release bundle revisions — ``…_vX_Y_Z_database_changes.py`` — hold the
# pre-release changes folded into the current release, and every step
# in one guards its own objects, so a bundle can be run again safely.
# Any other revision is a released migration that may not be.
_BUNDLE_SCRIPT = re.compile(r'_v\d+_\d+_\d+_database_changes\.py$')

# Advisory-lock identity. The key is an arbitrary constant shared by
# every replica; the name is the MySQL-family equivalent.
_MIGRATION_LOCK_KEY = 0x47505553
_MYSQL_MIGRATION_LOCK = 'gpustack_migrations'
_MYSQL_LOCK_TIMEOUT_SECONDS = 300


def revision_fingerprint(script_path: str) -> str:
    """Hash a migration script's content.

    Args:
        script_path (str): Path to the migration script.
    Returns:
        str: Hex digest of the script's bytes.
    """
    return hashlib.sha256(Path(script_path).read_bytes()).hexdigest()


def is_bundle_script(script_path: str) -> bool:
    """Whether a migration script is a release bundle revision.

    Bundle revisions guard every step with an existence check, so
    running one again is safe; released revisions carry no such
    contract.

    Args:
        script_path (str): Path to the migration script.
    Returns:
        bool: True for a ``…_vX_Y_Z_database_changes.py`` bundle.
    """
    return bool(_BUNDLE_SCRIPT.search(Path(script_path).name))


def should_replay(
    current_revision: Optional[str],
    head_revision: str,
    stored_fingerprint: Optional[str],
    current_fingerprint: str,
    replay_safe_without_fingerprint: bool = False,
) -> bool:
    """Whether the stamped head revision must run again.

    A replay is only for a database sitting at the head revision
    whose script changed since it ran — the folded-into-the-bundle
    case. A database not at head is upgraded normally. With no
    recorded fingerprint for head (upgrading from an older server),
    the head runs again only when it is a replay-safe bundle
    revision, so the steps folded in since that server's release are
    picked up; a released migration with no record is recorded
    silently, because it may not be safe to run twice.

    Args:
        current_revision (Optional[str]): The database's stamped
            revision, or None on a fresh database.
        head_revision (str): The revision the source tree heads at.
        stored_fingerprint (Optional[str]): The recorded fingerprint
            of the head revision's script, or None if unrecorded.
        current_fingerprint (str): The fingerprint of the head
            revision's script in this source tree.
        replay_safe_without_fingerprint (bool): Whether the head
            revision may run again when no fingerprint is recorded
            for it.
    Returns:
        bool: True when the head revision must be replayed.
    """
    if current_revision != head_revision:
        return False
    if stored_fingerprint is None:
        return replay_safe_without_fingerprint
    return stored_fingerprint != current_fingerprint


def _read_current_revision(conn) -> Optional[str]:
    inspector = sa.inspect(conn)
    if 'alembic_version' not in inspector.get_table_names():
        return None
    return conn.execute(sa.text('SELECT version_num FROM alembic_version')).scalar()


def _read_fingerprint(conn, revision: str) -> Optional[str]:
    inspector = sa.inspect(conn)
    if FINGERPRINT_TABLE not in inspector.get_table_names():
        return None
    row = conn.execute(
        sa.text(
            f'SELECT fingerprint FROM {FINGERPRINT_TABLE} ' 'WHERE revision = :revision'
        ),
        {'revision': revision},
    ).first()
    return row[0] if row is not None else None


def _write_fingerprint(conn, revision: str, fingerprint: str) -> None:
    conn.execute(
        sa.text(
            f'CREATE TABLE IF NOT EXISTS {FINGERPRINT_TABLE} ('
            'revision VARCHAR(64) PRIMARY KEY, '
            'fingerprint VARCHAR(64) NOT NULL)'
        )
    )
    result = conn.execute(
        sa.text(
            f'UPDATE {FINGERPRINT_TABLE} SET fingerprint = :fingerprint '
            'WHERE revision = :revision'
        ),
        {'fingerprint': fingerprint, 'revision': revision},
    )
    if result.rowcount == 0:
        conn.execute(
            sa.text(
                f'INSERT INTO {FINGERPRINT_TABLE} '
                '(revision, fingerprint) VALUES (:revision, :fingerprint)'
            ),
            {'revision': revision, 'fingerprint': fingerprint},
        )


def _sync_database_url(db_url: str) -> str:
    # Same spelling Alembic's own migrations run under.
    if db_url.startswith('mysql://'):
        return re.sub(r'^mysql://', 'mysql+pymysql://', db_url)
    return db_url


def _acquire_migration_lock(conn) -> Optional[str]:
    """Take the database-wide migration lock on ``conn``.

    PostgreSQL and openGauss (both report the ``postgresql`` dialect)
    use a session advisory lock; MySQL and OceanBase (both report
    ``mysql``) use ``GET_LOCK``. The lock lives on ``conn``'s session,
    so the caller keeps that connection open until the migration
    finishes. A database that does not offer the lock, or refuses it,
    logs a warning and migrates unlocked rather than failing startup.
    """
    dialect = conn.dialect.name
    try:
        if dialect in ('postgresql', 'postgres'):
            conn.execute(
                sa.text('SELECT pg_advisory_lock(:key)'),
                {'key': _MIGRATION_LOCK_KEY},
            )
            return 'pg_advisory'
        if dialect == 'mysql':
            granted = conn.execute(
                sa.text('SELECT GET_LOCK(:name, :timeout)'),
                {
                    'name': _MYSQL_MIGRATION_LOCK,
                    'timeout': _MYSQL_LOCK_TIMEOUT_SECONDS,
                },
            ).scalar()
            if granted != 1:
                logger.warning(
                    'Migration lock %s was not granted within %d seconds; '
                    'migrating without it.',
                    _MYSQL_MIGRATION_LOCK,
                    _MYSQL_LOCK_TIMEOUT_SECONDS,
                )
                return None
            return 'mysql_get_lock'
    except Exception as e:
        logger.warning(
            'Could not acquire the migration lock on %s (%s); ' 'migrating without it.',
            dialect,
            e,
        )
        try:
            conn.rollback()
        except Exception:
            logger.debug('Rollback after failed lock attempt also failed.')
    return None


def _release_migration_lock(conn, kind: Optional[str]) -> None:
    """Release a lock taken by ``_acquire_migration_lock``."""
    if kind is None:
        return
    try:
        if kind == 'pg_advisory':
            conn.execute(
                sa.text('SELECT pg_advisory_unlock(:key)'),
                {'key': _MIGRATION_LOCK_KEY},
            )
        elif kind == 'mysql_get_lock':
            conn.execute(
                sa.text('SELECT RELEASE_LOCK(:name)'),
                {'name': _MYSQL_MIGRATION_LOCK},
            )
    except Exception as e:
        # Closing the connection releases a session lock regardless.
        logger.warning('Could not release the migration lock: %s', e)


def run_migrations(script_location: str, db_url: str) -> None:
    """Bring the database to head, replaying a changed head revision.

    A database stamped at the head revision whose script gained steps
    is stamped back to the revision before it and migrated forward
    again, so the folded steps run; every bundle step checks for its
    own objects first, so the replay is safe. A bundle head with no
    recorded fingerprint is replayed once too, to pick up steps folded
    in since the previous server release. The head revision's
    fingerprint is recorded after each run. A database-wide lock
    serializes the whole sequence across replicas.

    Args:
        script_location (str): The Alembic script directory.
        db_url (str): The database URL.
    """
    alembic_cfg = AlembicConfig()
    alembic_cfg.set_main_option('script_location', script_location)
    alembic_cfg.set_main_option('sqlalchemy.url', db_url.replace('%', '%%'))

    scripts = ScriptDirectory.from_config(alembic_cfg)
    heads = scripts.get_heads()
    if len(heads) != 1:
        raise RuntimeError(
            f'Expected exactly 1 Alembic head, found {heads}: '
            'rebase parallel migration branches onto the current head.'
        )
    head = heads[0]
    head_script = scripts.get_revision(head)
    fingerprint = revision_fingerprint(head_script.path)
    replay_safe = is_bundle_script(head_script.path)

    engine = sa.create_engine(_sync_database_url(db_url))
    lock_conn = engine.connect()
    lock_kind = _acquire_migration_lock(lock_conn)
    try:
        with engine.begin() as conn:
            current = _read_current_revision(conn)
            stored = _read_fingerprint(conn, head) if current == head else None

        if should_replay(
            current,
            head,
            stored,
            fingerprint,
            replay_safe_without_fingerprint=replay_safe,
        ):
            logger.warning(
                'Migration %s is stamped on the database, but its script '
                'changed since it ran, or it has no recorded fingerprint and '
                'is a replay-safe bundle. Stamping back to %s and '
                'migrating forward to run the steps it carries.',
                head,
                head_script.down_revision,
            )
            parent = head_script.down_revision
            if parent is None:
                parent = 'base'
            command.stamp(alembic_cfg, parent)
            command.upgrade(alembic_cfg, 'head')
        else:
            command.upgrade(alembic_cfg, 'head')

        with engine.begin() as conn:
            _write_fingerprint(conn, head, fingerprint)
    finally:
        _release_migration_lock(lock_conn, lock_kind)
        lock_conn.close()
        engine.dispose()
