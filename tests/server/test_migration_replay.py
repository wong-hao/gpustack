"""Startup migration runner replays a head revision whose script changed."""

import hashlib
import types

import pytest
import sqlalchemy as sa

from gpustack.server import migrations as migrations_module
from gpustack.server.migrations import (
    FINGERPRINT_TABLE,
    revision_fingerprint,
    run_migrations,
    should_replay,
)

_HEAD = b"revision = 'head'\n"


@pytest.mark.parametrize(
    "current, stored, expected",
    [
        ("head", "old", True),
        ("head", "current", False),
        ("head", None, False),
        ("older", "old", False),
        (None, None, False),
    ],
)
def test_should_replay_only_a_changed_stamped_head(current, stored, expected):
    assert should_replay(current, "head", stored, "current") is expected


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


def _run(tmp_path, monkeypatch, setup_state, head_content=b"revision = 'head'\n"):
    script = tmp_path / "head.py"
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
