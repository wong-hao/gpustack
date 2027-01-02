"""Startup migration runner replays a head revision whose script changed."""

import hashlib
import types

import pytest
import sqlalchemy as sa

from gpustack.server import migrations as migrations_module
from gpustack.server.migrations import (
    FINGERPRINT_TABLE,
    is_bundle_script,
    revision_fingerprint,
    run_migrations,
    should_replay,
)

_HEAD = b"revision = 'head'\n"
_BUNDLE_FILE_NAME = '2026_11_26_1000-b6e37a509d24_v2_4_0_database_changes.py'


@pytest.mark.parametrize(
    "current, stored, replay_safe, expected",
    [
        ("head", "old", False, True),
        ("head", "old", True, True),
        ("head", "current", False, False),
        ("head", "current", True, False),
        ("head", None, False, False),
        ("head", None, True, True),
        ("older", "old", False, False),
        ("older", None, True, False),
        (None, None, True, False),
    ],
)
def test_should_replay_only_a_changed_stamped_head(
    current, stored, replay_safe, expected
):
    assert (
        should_replay(
            current,
            "head",
            stored,
            "current",
            replay_safe_without_fingerprint=replay_safe,
        )
        is expected
    )


@pytest.mark.parametrize(
    "file_name, expected",
    [
        (_BUNDLE_FILE_NAME, True),
        ('2026_01_05_1048-53667f33f000_v2_1_0_database_changes.py', True),
        (
            '2026_12_24_1000-d2f7b81c4e60'
            '_drop_leftover_model_usages_foreign_keys.py',
            False,
        ),
        (
            '2026_03_09_1359-8ad0f94c92e8' '_v2_1_1_migrate_legacy_backend_source.py',
            False,
        ),
        ('head.py', False),
    ],
)
def test_bundle_script_detection(file_name, expected):
    assert is_bundle_script(f"gpustack/migrations/versions/{file_name}") is expected


def test_revision_fingerprint_tracks_script_content(tmp_path):
    script = tmp_path / "rev.py"
    script.write_text("revision = 'a'\n", encoding="utf-8")
    first = revision_fingerprint(str(script))
    script.write_text("revision = 'a'\n# folded step\n", encoding="utf-8")
    assert revision_fingerprint(str(script)) != first


def test_fingerprint_state_round_trips_and_absent_reads_none(tmp_path):
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'db.sqlite'}")
    with engine.begin() as conn:
        assert migrations_module._read_current_revision(conn) is None
        assert migrations_module._read_fingerprint(conn, "head") is None

        conn.execute(sa.text("CREATE TABLE alembic_version (version_num VARCHAR)"))
        conn.execute(
            sa.text("INSERT INTO alembic_version (version_num) VALUES ('head')")
        )
        assert migrations_module._read_current_revision(conn) == "head"

        migrations_module._write_fingerprint(conn, "head", "fp1")
        assert migrations_module._read_fingerprint(conn, "head") == "fp1"

        migrations_module._write_fingerprint(conn, "head", "fp2")
        assert migrations_module._read_fingerprint(conn, "head") == "fp2"
    engine.dispose()


class _FakeScript:
    def __init__(self, path, down_revision):
        self.path = path
        self.down_revision = down_revision


class _FakeScriptDirectory:
    def __init__(self, script):
        self._script = script

    def get_heads(self):
        return ["head"]

    def get_revision(self, revision):
        assert revision == "head"
        return self._script


class _FakeCommand:
    def __init__(self):
        self.calls = []

    def stamp(self, cfg, revision):
        self.calls.append(("stamp", revision))

    def upgrade(self, cfg, revision):
        self.calls.append(("upgrade", revision))


def _run(
    tmp_path,
    monkeypatch,
    setup_state,
    head_content=b"revision = 'head'\n",
    script_name="head.py",
):
    script = tmp_path / script_name
    script.write_bytes(head_content)
    fake_dir = _FakeScriptDirectory(_FakeScript(str(script), "parent"))
    monkeypatch.setattr(
        migrations_module.ScriptDirectory,
        "from_config",
        classmethod(lambda cls, cfg: fake_dir),
    )
    fake_command = _FakeCommand()
    monkeypatch.setattr(migrations_module, "command", fake_command)

    db_url = f"sqlite:///{tmp_path / 'db.sqlite'}"
    engine = sa.create_engine(db_url)
    with engine.begin() as conn:
        setup_state(conn)
    engine.dispose()

    run_migrations(str(tmp_path / "scripts"), db_url)
    return fake_command.calls, engine


def _seed_stamp_and_fingerprint(version, fingerprint):
    def setup(conn):
        conn.execute(sa.text("CREATE TABLE alembic_version (version_num VARCHAR)"))
        conn.execute(
            sa.text("INSERT INTO alembic_version (version_num) VALUES (:v)"),
            {"v": version},
        )
        if fingerprint is not None:
            conn.execute(
                sa.text(
                    f"CREATE TABLE {FINGERPRINT_TABLE} "
                    "(revision VARCHAR PRIMARY KEY, fingerprint VARCHAR NOT NULL)"
                )
            )
            conn.execute(
                sa.text(
                    f"INSERT INTO {FINGERPRINT_TABLE} "
                    "(revision, fingerprint) VALUES ('head', :fp)"
                ),
                {"fp": fingerprint},
            )

    return setup


def test_run_migrations_replays_changed_stamped_head(tmp_path, monkeypatch):
    calls, engine = _run(
        tmp_path,
        monkeypatch,
        _seed_stamp_and_fingerprint("head", "old-fingerprint"),
    )
    assert calls == [("stamp", "parent"), ("upgrade", "head")]
    expected = hashlib.sha256(_HEAD).hexdigest()
    with engine.begin() as conn:
        assert migrations_module._read_fingerprint(conn, "head") == expected


def test_run_migrations_upgrades_unchanged_stamped_head_without_replay(
    tmp_path, monkeypatch
):
    current = hashlib.sha256(_HEAD).hexdigest()
    calls, _ = _run(
        tmp_path,
        monkeypatch,
        _seed_stamp_and_fingerprint("head", current),
    )
    assert calls == [("upgrade", "head")]


def test_run_migrations_records_unrecorded_stamped_head_without_replay(
    tmp_path, monkeypatch
):
    calls, engine = _run(
        tmp_path,
        monkeypatch,
        _seed_stamp_and_fingerprint("head", None),
    )
    assert calls == [("upgrade", "head")]
    with engine.begin() as conn:
        assert migrations_module._read_fingerprint(conn, "head") is not None


def test_run_migrations_replays_unrecorded_bundle_head(tmp_path, monkeypatch):
    calls, engine = _run(
        tmp_path,
        monkeypatch,
        _seed_stamp_and_fingerprint("head", None),
        script_name=_BUNDLE_FILE_NAME,
    )
    assert calls == [("stamp", "parent"), ("upgrade", "head")]
    expected = hashlib.sha256(_HEAD).hexdigest()
    with engine.begin() as conn:
        assert migrations_module._read_fingerprint(conn, "head") == expected


def test_run_migrations_upgrades_database_behind_head(tmp_path, monkeypatch):
    calls, _ = _run(
        tmp_path,
        monkeypatch,
        _seed_stamp_and_fingerprint("older", "old-fingerprint"),
    )
    assert calls == [("upgrade", "head")]


def test_run_migrations_rejects_multiple_heads(tmp_path, monkeypatch):
    monkeypatch.setattr(
        migrations_module.ScriptDirectory,
        "from_config",
        classmethod(
            lambda cls, cfg: types.SimpleNamespace(get_heads=lambda: ["a", "b"])
        ),
    )
    with pytest.raises(RuntimeError, match="exactly 1 Alembic head"):
        run_migrations(str(tmp_path), f"sqlite:///{tmp_path / 'db.sqlite'}")


class _FakeLockConn:
    def __init__(self, dialect_name, results=None, raises=False):
        self.dialect = types.SimpleNamespace(name=dialect_name)
        self.results = results or {}
        self.raises = raises
        self.statements = []
        self.rolled_back = False

    def execute(self, stmt, params=None):
        if self.raises:
            raise RuntimeError("advisory locks unsupported")
        self.statements.append(str(stmt))
        return types.SimpleNamespace(scalar=lambda: self.results.get(str(stmt)))

    def rollback(self):
        self.rolled_back = True


def test_migration_lock_is_a_noop_on_sqlite():
    conn = _FakeLockConn("sqlite")
    assert migrations_module._acquire_migration_lock(conn) is None
    assert conn.statements == []


def test_migration_lock_uses_pg_advisory_lock_and_releases_it():
    conn = _FakeLockConn("postgresql")
    kind = migrations_module._acquire_migration_lock(conn)
    assert kind == "pg_advisory"
    migrations_module._release_migration_lock(conn, kind)
    assert any("pg_advisory_lock" in s for s in conn.statements)
    assert any("pg_advisory_unlock" in s for s in conn.statements)


def test_migration_lock_uses_mysql_get_lock():
    conn = _FakeLockConn("mysql", {"SELECT GET_LOCK(:name, :timeout)": 1})
    kind = migrations_module._acquire_migration_lock(conn)
    assert kind == "mysql_get_lock"
    migrations_module._release_migration_lock(conn, kind)
    assert any("RELEASE_LOCK" in s for s in conn.statements)


def test_migration_lock_proceeds_unlocked_when_not_granted():
    conn = _FakeLockConn("mysql", {"SELECT GET_LOCK(:name, :timeout)": 0})
    assert migrations_module._acquire_migration_lock(conn) is None


def test_migration_lock_proceeds_unlocked_when_database_rejects_it():
    conn = _FakeLockConn("postgresql", raises=True)
    assert migrations_module._acquire_migration_lock(conn) is None
    assert conn.rolled_back
