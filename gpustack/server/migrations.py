"""Startup database migrations.

Runs Alembic to head and keeps track of the head revision's script
content, so a database stamped at the current bundle revision is
replayed when later commits fold more steps into that same revision
id — the case where plain `upgrade head` has nothing to do while the
database is missing the schema the folded steps add.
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


def revision_fingerprint(script_path: str) -> str:
    """Hash a migration script's content.

    Args:
        script_path (str): Path to the migration script.
    Returns:
        str: Hex digest of the script's bytes.
    """
    return hashlib.sha256(Path(script_path).read_bytes()).hexdigest()


def should_replay(
    current_revision: Optional[str],
    head_revision: str,
    stored_fingerprint: Optional[str],
    current_fingerprint: str,
) -> bool:
    """Whether the stamped head revision must run again.

    A replay is only for a database sitting at the head revision
    whose script changed since it ran — the folded-into-the-bundle
    case. A database not at head is upgraded normally, and one with
    no recorded fingerprint for head (upgrading from an older
    server) is recorded silently rather than replayed, because the
    head revision may be a released migration that is not safe to
    run twice.

    Args:
        current_revision (Optional[str]): The database's stamped
            revision, or None on a fresh database.
        head_revision (str): The revision the source tree heads at.
        stored_fingerprint (Optional[str]): The recorded fingerprint
            of the head revision's script, or None if unrecorded.
        current_fingerprint (str): The fingerprint of the head
            revision's script in this source tree.
    Returns:
        bool: True when the head revision must be replayed.
    """
    return (
        current_revision == head_revision
        and stored_fingerprint is not None
        and stored_fingerprint != current_fingerprint
    )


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


def run_migrations(script_location: str, db_url: str) -> None:
    """Bring the database to head, replaying a changed head revision.

    A database stamped at the head revision whose script gained steps
    is stamped back to the revision before it and migrated forward
    again, so the folded steps run; every bundle step checks for its
    own objects first, so the replay is safe. The head revision's
    fingerprint is recorded after each run.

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

    engine = sa.create_engine(_sync_database_url(db_url))
    try:
        with engine.begin() as conn:
            current = _read_current_revision(conn)
            stored = _read_fingerprint(conn, head) if current == head else None

        if should_replay(current, head, stored, fingerprint):
            logger.warning(
                'Migration %s is stamped on the database, but its script '
                'changed since it ran. Stamping back to %s and '
                'migrating forward to run the steps it gained.',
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
        engine.dispose()
