"""Migration 0057 of #527 (file sets): the tables, what the database refuses, and that an
older database with its rows upgrades to the same schema as a fresh one.

Nothing here runs a Controller. The rows are written with SQL, as a sweep would write
them; each statement is its own transaction."""

import hashlib
import uuid
from typing import LiteralString

import psycopg
from postgres_fixture import PostgresTestCase, connect

from nest import manifest
from nest.db import load_migrations, upgrade

MIGRATION = "0057_file_sets"
TABLES = (
    "project_file_settings",
    "file_sets",
    "file_set_pages",
)
STATES = ("uploading", "collecting", "ready", "pending", "failed", "deleting", "deleted")
# The moves the trigger allows. Every state but `deleted` goes to `deleting` as well.
MOVES = {
    ("pending", "collecting"),
    ("uploading", "ready"),
    ("collecting", "ready"),
    ("collecting", "failed"),
    ("failed", "collecting"),
    ("deleting", "deleted"),
}

CATALOG: dict[str, LiteralString] = {
    "columns": """
        SELECT table_name, column_name, data_type, is_nullable, column_default
        FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = ANY(%s)
        ORDER BY table_name, ordinal_position""",
    "constraints": """
        SELECT conrelid::regclass::text, conname, pg_get_constraintdef(oid)
        FROM pg_constraint
        WHERE connamespace = 'public'::regnamespace
          AND conrelid IN (SELECT oid FROM pg_class WHERE relname = ANY(%s))
        ORDER BY 1, 2""",
    "indexes": """
        SELECT tablename, indexname, indexdef FROM pg_indexes
        WHERE schemaname = 'public' AND tablename = ANY(%s)
        ORDER BY 1, 2""",
    "triggers": """
        SELECT tgrelid::regclass::text, tgname, pg_get_triggerdef(oid) FROM pg_trigger
        WHERE NOT tgisinternal
          AND tgrelid IN (SELECT oid FROM pg_class WHERE relname = ANY(%s))
        ORDER BY 1, 2""",
}


def digest(number: int) -> str:
    """A hash of a page: 64 lowercase hex letters."""
    return hashlib.sha256(str(number).encode()).hexdigest()


def whole(*numbers: int) -> str:
    """The hash of a manifest whose pages are those of `digest`, as `nest.manifest` gives it."""
    return manifest.manifest_hash(digest(number) for number in numbers)


def catalog(conn: psycopg.Connection) -> dict[str, list[tuple]]:
    """What the database says about the tables and functions of the migration."""
    names = list(TABLES)
    found = {name: conn.execute(query, (names,)).fetchall() for name, query in CATALOG.items()}
    found["functions"] = conn.execute(
        "SELECT proname, pg_get_function_identity_arguments(oid), md5(prosrc) "
        "FROM pg_proc WHERE pronamespace = 'public'::regnamespace "
        "AND proname LIKE 'nest%file_set%' ORDER BY 1, 2"
    ).fetchall()
    return found


class _Base(PostgresTestCase):
    """A connection to a database with every migration applied, in autocommit mode."""

    def setUp(self):
        super().setUp()
        self.url = self.database()
        self.fresh()

    def open(self) -> psycopg.Connection:
        conn = connect(self.url)
        self.addCleanup(conn.close)
        return conn

    def fresh(self) -> None:
        """Applies every migration, then opens the connection the tests write with."""
        with self.open() as conn:
            upgrade(conn)
        self.conn = self.open()

    def user(self, conn: psycopg.Connection | None = None, name: str = "u") -> uuid.UUID:
        row = (
            (conn or self.conn)
            .execute("INSERT INTO users (display_name) VALUES (%s) RETURNING id", (name,))
            .fetchone()
        )
        assert row is not None
        return row[0]

    def project(self, owner: uuid.UUID, name: str = "lab", *, conn=None) -> uuid.UUID:
        """Makes a Project with its Owner, as `ProjectStore.create_project` does: both
        rows in one transaction, as the database checks that a Project has one Owner
        when the transaction commits."""
        conn = conn or self.conn
        with conn.transaction():
            row = conn.execute(
                "INSERT INTO projects (name, created_by_user_id) VALUES (%s, %s) RETURNING id",
                (name, owner),
            ).fetchone()
            assert row is not None
            conn.execute(
                "INSERT INTO project_memberships (project_id, user_id, role) "
                "VALUES (%s, %s, 'owner')",
                (row[0], owner),
            )
        return row[0]

    def refused(self, statement: LiteralString, params: tuple = ()) -> str | None:
        """
        Runs one statement and returns the name of the constraint that refused
        it, or `None` when the database took it.
        """
        try:
            self.conn.execute(statement, params)
        except psycopg.Error as exc:
            name = exc.diag.constraint_name
            self.assertIsNotNone(
                name, f"refused without a constraint name: {exc.diag.message_primary}"
            )
            assert name is not None
            return name
        return None

    def assert_refused(self, constraint: str, statement: LiteralString, params: tuple = ()) -> None:
        """The database refuses the statement, and `constraint` names why."""
        self.assertEqual(
            self.refused(statement, params),
            constraint,
            f"the database did not refuse this statement with {constraint}: {statement} {params!r}",
        )


class UpgradeTests(_Base):
    def test_an_older_database_with_rows_upgrades_to_the_schema_of_a_fresh_one(self):
        """A database at 0056, with a User and a Project, upgrades as a fresh one."""
        old_url = self.database()
        chain = load_migrations()
        labels = [m.label for m in chain]
        self.assertIn(MIGRATION, labels)
        place = labels.index(MIGRATION)
        with connect(old_url) as old:
            # On an empty database the chain up to 0056 is applied as it is.
            self.assertNotIn(MIGRATION, [m.label for m in upgrade(old, chain[:place])])
            owner = self.user(old)
            project = self.project(owner, "kept", conn=old)
            # A database that has those migrations is upgraded by the whole chain:
            # `upgrade` applies the ones the database lacks, and refuses a list that
            # lacks a migration the database has.
            self.assertEqual([m.label for m in upgrade(old, chain)], labels[place:])
            old.execute(
                "UPDATE projects SET deleted_at = now(), deleted_by_user_id = %s WHERE id = %s",
                (owner, project),
            )
            old.execute(
                "INSERT INTO project_file_settings (project_id, retention_days) VALUES (%s, 7)",
                (project,),
            )
            old.execute(
                "INSERT INTO file_sets (id, project_id, kind, created_by_user_id) "
                "VALUES (%s, %s, 'inputs', %s)",
                (uuid.uuid4(), project, owner),
            )
            self.assertEqual(
                catalog(old),
                catalog(self.conn),
                "an upgraded database and a fresh one describe the tables alike",
            )
            kept = old.execute(
                "SELECT retention_days FROM project_file_settings WHERE project_id = %s",
                (project,),
            ).fetchall()
            self.assertEqual(kept, [(7,)])


class SchemaTests(_Base):
    def setUp(self):
        super().setUp()
        self.owner = self.user()
        self.project_id = self.project(self.owner)
        self.other = self.project(self.owner, "other")

    def make_set(self, *, kind: str = "inputs", label: str = "") -> uuid.UUID:
        """Makes a file set with SQL and returns its ID: `uploading` for inputs,
        `pending` for artifacts."""
        row = self.conn.execute(
            "INSERT INTO file_sets (id, project_id, kind, state, created_by_user_id, label) "
            "VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
            (
                uuid.uuid4(),
                self.project_id,
                kind,
                "uploading" if kind == "inputs" else "pending",
                self.owner,
                label,
            ),
        ).fetchone()
        assert row is not None
        return row[0]

    def page(self, ident: uuid.UUID, number: int = 0, *, size: int = 16) -> None:
        """Adds a page that lists one file of 10 bytes."""
        self.conn.execute(
            "INSERT INTO file_set_pages (file_set_id, number, sha256, files, bytes, size) "
            "VALUES (%s, %s, %s, 1, 10, %s)",
            (ident, number, digest(number), size),
        )

    def in_state(self, state: str) -> uuid.UUID:
        """An artifact set in `pending`, `collecting` or `failed`, else an input set,
        moved there by the moves the database allows."""
        kind = "artifacts" if state in ("pending", "collecting", "failed") else "inputs"
        ident = self.make_set(kind=kind)
        if state == "ready":
            self.page(ident)
            self.conn.execute(
                "UPDATE file_sets SET state = 'ready', sealed_at = now(), "
                "manifest_sha256 = %s WHERE id = %s",
                (whole(0), ident),
            )
        steps = {
            "collecting": ["collecting"],
            "failed": ["collecting", "failed"],
            "deleting": ["deleting"],
            "deleted": ["deleting", "deleted"],
        }
        for to in steps.get(state, []):
            self.conn.execute(
                "UPDATE file_sets SET state = %s, failure = %s WHERE id = %s",
                (to, "limit" if to == "failed" else None, ident),
            )
        return ident

    def state(self, ident: uuid.UUID) -> str:
        row = self.conn.execute("SELECT state FROM file_sets WHERE id = %s", (ident,)).fetchone()
        assert row is not None
        return row[0]

    def test_a_move_that_is_not_allowed_is_refused(self):
        """A move that the trigger does not allow is refused; the state stays.

        A move out of `deleted` is refused by `file_sets_final`, the first rule
        the trigger meets: a deleted file set never changes, only its names can
        still be removed. The other moves here are refused by `file_sets_move`.
        """
        allowed = MOVES | {(state, "deleting") for state in STATES if state != "deleted"}
        for source in STATES:
            for target in STATES:
                if source == target or (source, target) in allowed:
                    continue
                with self.subTest(move=f"{source} to {target}"):
                    ident = self.in_state(source)
                    refused = self.refused(
                        "UPDATE file_sets SET state = %s WHERE id = %s", (target, ident)
                    )
                    # The rule that refuses is not the point; that the database
                    # refuses is. Out of `deleted` it is the final rule.
                    names = (
                        ("file_sets_final", "file_sets_move")
                        if source == "deleted"
                        else ("file_sets_move",)
                    )
                    self.assertIn(refused, names, f"the move {source} to {target} was not refused")
                    self.assertEqual(self.state(ident), source)

    def test_each_allowed_move_passes(self):
        for source, target in sorted(MOVES):
            with self.subTest(move=f"{source} to {target}"):
                ident = self.in_state(source)
                if target == "ready":
                    # A set is sealed with a page and with the hash of its pages.
                    self.page(ident)
                seal = ", sealed_at = now(), manifest_sha256 = %s" if target == "ready" else ""
                # A set is `failed` only with its reason.
                reason = "limit" if target == "failed" else None
                self.assertIsNone(
                    self.refused(
                        f"UPDATE file_sets SET state = %s, failure = %s{seal} WHERE id = %s",
                        (target, reason, whole(0), ident) if seal else (target, reason, ident),
                    )
                )
                self.assertEqual(self.state(ident), target)
        with self.subTest(move="ready to deleting"):
            ident = self.in_state("ready")
            self.assertIsNone(
                self.refused("UPDATE file_sets SET state = 'deleting' WHERE id = %s", (ident,))
            )

    def test_every_state_but_deleted_goes_to_deleting(self):
        """With the reason of a failure cleared in the same statement, as the
        database holds a reason only while the state is `failed`."""
        ask = "UPDATE file_sets SET state = 'deleting', failure = NULL WHERE id = %s"
        for state in STATES[:-1]:
            with self.subTest(state=state):
                ident = self.in_state(state)
                self.assertIsNone(self.refused(ask, (ident,)))
                row = self.conn.execute(
                    "SELECT state, failure FROM file_sets WHERE id = %s", (ident,)
                ).fetchone()
                assert row is not None
                self.assertEqual(tuple(row), ("deleting", None))
        with self.subTest(state="deleted"):
            ident = self.in_state("failed")
            for to in ("deleting", "deleted"):
                self.assertIsNone(
                    self.refused(
                        "UPDATE file_sets SET state = %s, failure = NULL WHERE id = %s", (to, ident)
                    )
                )
            self.assert_refused("file_sets_final", ask, (ident,))
            self.assertEqual(self.state(ident), "deleted")

    def test_a_sealed_set_keeps_its_seal_its_totals_and_its_state(self):
        ident = self.in_state("ready")
        for constraint, change, params in (
            ("file_sets_sealed_once", "manifest_sha256 = %s", (digest(1),)),
            ("file_sets_sealed_once", "sealed_at = NULL", ()),
            ("file_sets_sealed_once", "sealed_at = now()", ()),
            ("file_sets_contents", "files = files + 1", ()),
            ("file_sets_contents", "bytes = bytes + 1", ()),
            ("file_sets_contents", "pages = pages + 1", ()),
            ("file_sets_totals", "files = files - 1", ()),
            ("file_sets_fixed", "project_id = %s", (self.other,)),
            ("file_sets_fixed", "created_by_user_id = %s", (self.user(name="x"),)),
            ("file_sets_names", "names_removed_at = now(), label = ''", ()),
        ):
            with self.subTest(change=change):
                self.assert_refused(
                    constraint,
                    f"UPDATE file_sets SET {change} WHERE id = %s",
                    (*params, ident),
                )
        row = self.conn.execute(
            "SELECT state, files, bytes, pages, manifest_sha256, names_removed_at "
            "FROM file_sets WHERE id = %s",
            (ident,),
        ).fetchone()
        assert row is not None
        self.assertEqual(
            tuple(row),
            ("ready", 1, 10, 1, whole(0), None),
            "the sealed set is as it was after the refused changes",
        )

    def test_an_accepted_page_never_changes_or_goes(self):
        ident = self.make_set()
        self.page(ident)
        self.assert_refused(
            "file_set_pages_append_only",
            "UPDATE file_set_pages SET sha256 = %s WHERE file_set_id = %s",
            (digest(7), ident),
        )
        self.assert_refused(
            "file_set_pages_append_only",
            "DELETE FROM file_set_pages WHERE file_set_id = %s",
            (ident,),
        )
        row = self.conn.execute(
            "SELECT files, bytes, pages, manifest_bytes FROM file_sets WHERE id = %s",
            (ident,),
        ).fetchone()
        assert row is not None
        self.assertEqual(tuple(row), (1, 10, 1, 16), "the totals stay as the page made them")

    def test_the_database_seals_only_with_the_hash_of_the_pages(self):
        """A seal by direct SQL needs a page and the hash of the pages in order. The
        hash is made by the expression of the trigger; a seal with the hash that
        `nest.manifest` gives is accepted, which holds the two to each other."""
        seal = (
            "UPDATE file_sets SET state = 'ready', sealed_at = now(), manifest_sha256 = %s "
            "WHERE id = %s"
        )
        empty = self.make_set()
        self.assert_refused("file_sets_seal", seal, (whole(0), empty))
        ident = self.make_set()
        self.page(ident)
        self.page(ident, 1)
        for name, value in (
            ("the hash of the first page alone", whole(0)),
            ("the same pages in another order", whole(1, 0)),
            ("another hash", digest(7)),
        ):
            with self.subTest(hash=name):
                self.assert_refused("file_sets_seal_hash", seal, (value, ident))
            self.assertEqual(self.state(ident), "uploading", "the set is not sealed")
        expected = manifest.manifest_hash([digest(0), digest(1)])
        self.assertIsNone(self.refused(seal, (expected, ident)))
        row = self.conn.execute(
            "SELECT manifest_sha256 FROM file_sets WHERE id = %s", (ident,)
        ).fetchone()
        assert row is not None
        self.assertEqual(row[0], expected)

    def test_a_row_is_made_only_as_a_new_set(self):
        """The rules of a change hold on UPDATE only; an INSERT is held by its own."""
        for kind, state in (("inputs", "uploading"), ("artifacts", "pending")):
            with self.subTest(kind=kind):
                self.assertIsNone(
                    self.refused(
                        "INSERT INTO file_sets (id, project_id, kind, state, created_by_user_id, label) "
                        "VALUES (%s, %s, %s, %s, %s, 'run 4')",
                        (uuid.uuid4(), self.project_id, kind, state, self.owner),
                    )
                )
        for name, column, value, extra in (
            ("a state that is not that of a new set", "state", "'ready'", ()),
            ("the state of a set of artifacts", "state", "'pending'", ()),
            ("files", "files", "1", ()),
            ("bytes", "bytes", "1", ()),
            ("pages", "pages", "1", ()),
            ("the size of the pages", "manifest_bytes", "1", ()),
            ("a time of seal", "sealed_at", "now()", ()),
            ("a hash of the manifest", "manifest_sha256", "%s", (digest(1),)),
            ("a reason of failure", "failure", "'limit'", ()),
            ("a time of expiry", "expires_at", "now()", ()),
            ("kept", "kept", "true", ()),
            ("names removed", "names_removed_at", "now()", ()),
        ):
            with self.subTest(change=name):
                self.assert_refused(
                    "file_sets_new",
                    f"INSERT INTO file_sets (id, project_id, created_by_user_id, kind, {column}) "
                    f"VALUES (%s, %s, %s, 'inputs', {value})",
                    (uuid.uuid4(), self.project_id, self.owner, *extra),
                )

    def test_a_page_is_the_next_one_of_a_set_that_takes_pages(self):
        ident = self.make_set()
        self.assert_refused(
            "file_set_pages_order",
            "INSERT INTO file_set_pages (file_set_id, number, sha256, files, bytes, size) "
            "VALUES (%s, 1, %s, 1, 10, 16)",
            (ident, digest(1)),
        )
        self.page(ident, size=100)
        row = self.conn.execute(
            "SELECT files, bytes, pages, manifest_bytes FROM file_sets WHERE id = %s",
            (ident,),
        ).fetchone()
        assert row is not None
        self.assertEqual(
            tuple(row), (1, 10, 1, 100), "the page grew the totals and the size counts"
        )
        for state in ("ready", "pending", "deleting"):
            with self.subTest(state=state):
                closed = self.in_state(state)
                self.assert_refused(
                    "file_set_pages_state",
                    "INSERT INTO file_set_pages (file_set_id, number, sha256, files, bytes, size) "
                    "VALUES (%s, 0, %s, 1, 10, 16)",
                    (closed, digest(0)),
                )
        self.page(self.in_state("collecting"))

    def test_the_totals_of_a_set_are_those_of_its_pages(self):
        """Totals written by hand are refused on a set that is open. On a sealed set
        the rule of the contents refuses first. The totals of both stay those of
        the pages."""
        open_set = self.in_state("uploading")
        for state in ("uploading", "collecting", "ready"):
            ident = self.in_state(state)
            rule = "file_sets_contents" if state == "ready" else "file_sets_pages_totals"
            for change in (
                "files = files + 1",
                "bytes = bytes + 1",
                "pages = pages + 1",
                "manifest_bytes = manifest_bytes + 1",
            ):
                with self.subTest(state=state, change=change):
                    self.assert_refused(
                        rule, f"UPDATE file_sets SET {change} WHERE id = %s", (ident,)
                    )
        # Totals written by hand could let a page come where none is due.
        self.assert_refused(
            "file_set_pages_order",
            "INSERT INTO file_set_pages (file_set_id, number, sha256, files, bytes, size) "
            "VALUES (%s, 1, %s, 1, 10, 16)",
            (open_set, digest(1)),
        )
        row = self.conn.execute(
            "SELECT files, bytes, pages, manifest_bytes FROM file_sets WHERE id = %s",
            (open_set,),
        ).fetchone()
        assert row is not None
        self.assertEqual(tuple(row), (0, 0, 0, 0), "the set holds no page and no total")

    def test_a_row_of_a_file_set_is_never_removed(self):
        """A set is marked `deleted`; its row stays, as a page does."""
        for state in ("uploading", "ready", "deleted"):
            with self.subTest(state=state):
                self.assert_refused(
                    "file_sets_rows_stay",
                    "DELETE FROM file_sets WHERE id = %s",
                    (self.in_state(state),),
                )

    def deleted_set(self) -> uuid.UUID:
        """An input set with a label, made deleted by the moves the database allows."""
        ident = self.make_set(label="run 4")
        for state in ("deleting", "deleted"):
            self.conn.execute("UPDATE file_sets SET state = %s WHERE id = %s", (state, ident))
        return ident

    def row_of(self, ident: uuid.UUID) -> tuple:
        row = self.conn.execute("SELECT * FROM file_sets WHERE id = %s", (ident,)).fetchone()
        assert row is not None
        return tuple(row)

    def test_the_table_holds_that_the_label_goes_with_the_names(self):
        """A check of the table, reached only when the rule of the trigger does
        not run first: the trigger is switched off for three statements."""
        ident = self.deleted_set()
        self.conn.execute("ALTER TABLE file_sets DISABLE TRIGGER file_sets_transition")
        try:
            self.assert_refused(
                "file_sets_names_gone",
                "UPDATE file_sets SET names_removed_at = now() WHERE id = %s",
                (ident,),
            )
            self.assertIsNone(
                self.refused(
                    "UPDATE file_sets SET names_removed_at = now(), label = '' WHERE id = %s",
                    (ident,),
                )
            )
            self.assert_refused(
                "file_sets_names_gone",
                "UPDATE file_sets SET label = 'run 4' WHERE id = %s",
                (ident,),
            )
        finally:
            self.conn.execute("ALTER TABLE file_sets ENABLE TRIGGER file_sets_transition")

    def test_a_deleted_file_set_is_final(self):
        """A statement that removes the names of a deleted set cannot change anything
        else in the same statement: every column, with the removal, is refused and the
        row is as it was."""
        ident = self.deleted_set()
        before = self.row_of(ident)
        self.assertEqual(self.state(ident), "deleted")
        remove = "names_removed_at = now(), label = ''"
        for change in (
            "state = 'deleting'",
            "kept = true",
            "last_activity_at = now() + interval '1 hour'",
            "expires_at = now()",
            "bytes = 1",
            "files = 1",
            "pages = 1",
            "manifest_bytes = 1",
        ):
            with self.subTest(change=change):
                self.assert_refused(
                    "file_sets_final",
                    f"UPDATE file_sets SET {change}, {remove} WHERE id = %s",
                    (ident,),
                )
        with self.subTest(change="sealed_at = now(), manifest_sha256"):
            # The set was deleted before it was sealed; it does not get a seal now.
            self.assert_refused(
                "file_sets_final",
                f"UPDATE file_sets SET sealed_at = now(), manifest_sha256 = %s, {remove} "
                "WHERE id = %s",
                (digest(1), ident),
            )
        # The label may only become empty, with the removal of the names or alone.
        with self.subTest(change="label"):
            self.assert_refused(
                "file_sets_final", "UPDATE file_sets SET label = 'later' WHERE id = %s", (ident,)
            )
            self.assert_refused(
                "file_sets_final",
                "UPDATE file_sets SET label = 'later', names_removed_at = now() WHERE id = %s",
                (ident,),
            )
        self.assertEqual(self.row_of(ident), before, "the deleted set is as it was")

    def test_a_deleted_file_set_loses_its_names_and_nothing_else_changes(self):
        """What a deleted set still takes: its names removed, its time of change
        moved, and both together."""
        accepted = (
            "label = '', names_removed_at = now()",
            "updated_at = now() + interval '1 hour'",
            "label = '', names_removed_at = now(), updated_at = now() + interval '1 hour'",
        )
        for change in accepted:
            with self.subTest(change=change):
                ident = self.deleted_set()
                self.assertIsNone(
                    self.refused(f"UPDATE file_sets SET {change} WHERE id = %s", (ident,))
                )
                row = self.conn.execute(
                    "SELECT label, names_removed_at FROM file_sets WHERE id = %s", (ident,)
                ).fetchone()
                assert row is not None
                # The label goes only with the removal of the names; a change of
                # the time alone leaves it.
                label = "" if "names_removed_at" in change else "run 4"
                self.assertEqual(row[0], label, f"the label after `{change}`")
                self.assertEqual(
                    row[1] is None,
                    "names_removed_at" not in change,
                    f"the time of the removal after `{change}`",
                )
                self.assertEqual(self.state(ident), "deleted")

    def test_the_names_are_removed_once_and_the_label_stays_empty(self):
        """A comparison with `<>` let a change back to an empty time and an empty
        label pass; `IS DISTINCT FROM` refuses both."""
        remove = "UPDATE file_sets SET names_removed_at = now(), label = '' WHERE id = %s"
        for state in ("uploading", "ready"):
            with self.subTest(state=state):
                self.assert_refused("file_sets_names", remove, (self.in_state(state),))
        for state in ("deleting", "deleted"):
            ident = self.in_state(state)
            with self.subTest(state=state):
                self.assertIsNone(self.refused(remove, (ident,)))
                for change in ("names_removed_at = NULL", "label = 'run 4'"):
                    refused = self.refused(f"UPDATE file_sets SET {change} WHERE id = %s", (ident,))
                    # On a deleted set the rule that it never changes comes first.
                    self.assertIn(refused, ("file_sets_names_once", "file_sets_final"))
                row = self.conn.execute(
                    "SELECT label, names_removed_at FROM file_sets WHERE id = %s", (ident,)
                ).fetchone()
                assert row is not None
                self.assertEqual((row[0], row[1] is None), ("", False))

    def test_the_settings_of_a_project_hold_its_days_from_1_to_90(self):
        insert = "INSERT INTO project_file_settings (project_id, retention_days) VALUES (%s, %s)"
        for days in (1, 90, None):
            with self.subTest(days=days):
                own = self.project(self.owner, f"days-{days}")
                self.assertIsNone(self.refused(insert, (own, days)))
        for days in (0, 91):
            with self.subTest(days=days):
                self.assert_refused(
                    "project_file_settings_retention_days_check", insert, (self.other, days)
                )
        self.assert_refused("project_file_settings_project_id_fkey", insert, (uuid.uuid4(), 30))

    def test_a_project_is_deleted_as_before_with_its_file_sets(self):
        """A Project is marked deleted, never removed; its file sets stay as they are."""
        for state in STATES:
            self.in_state(state)
        self.conn.execute(
            "INSERT INTO project_file_settings (project_id, retention_days) VALUES (%s, 7)",
            (self.project_id,),
        )
        self.assertIsNone(
            self.refused(
                "UPDATE projects SET deleted_at = now(), deleted_by_user_id = %s WHERE id = %s",
                (self.owner, self.project_id),
            )
        )
        rows = self.conn.execute(
            "SELECT state FROM file_sets WHERE project_id = %s ORDER BY state",
            (self.project_id,),
        ).fetchall()
        self.assertEqual(sorted(row[0] for row in rows), sorted(STATES))
        for project in (self.project_id, self.other):
            with self.subTest(project=project):
                self.assert_refused(
                    "projects_soft_delete_only", "DELETE FROM projects WHERE id = %s", (project,)
                )
