"""The store of file sets of #527 (`nest.db.file_sets`, part 3a), on PostgreSQL.

The tests need a PostgreSQL server and run in CI. The limits are small numbers made up
for the tests; no store, bucket or cluster is reached."""

import hashlib
import threading
import time
import unittest
import uuid
from datetime import timedelta
from unittest import mock

from postgres_fixture import PostgresTestCase, connect
from psycopg.rows import dict_row

from nest import manifest
from nest.config import load_database_config
from nest.db import (
    FILE_SET_BYTES,
    FILE_SET_FILES,
    FILE_SET_PAGE_BYTES,
    FILE_SET_PAGE_FILES,
    FILE_SET_PAGES,
    FILE_SET_STATES,
    Database,
    FileLimits,
    FileSetHashError,
    FileSetLimitError,
    FileSetNotFoundError,
    FileSetStateError,
    FileSetStore,
    IdentityStore,
    ProjectStore,
    file_sets,
    upgrade,
)
from nest.db.file_sets import _manifest_hash


def digest(number: int) -> str:
    """A hash of a page: 64 lowercase hex letters."""
    return hashlib.sha256(str(number).encode()).hexdigest()


def whole(*numbers: int) -> str:
    """The hash of a manifest whose pages are those of `digest`, as the SDK gives it."""
    return manifest.manifest_hash(digest(number) for number in numbers)


class LimitTests(unittest.TestCase):
    """The values of the limits; no database is needed."""

    def test_the_values_are_checked(self):
        FileLimits(500 * 10**9, 30)
        FileLimits(1, 1, 1)
        FileLimits(1, 90)
        for project_bytes, days, sets in ((0, 30, 100), (1, 0, 100), (1, 91, 100), (1, 30, 0)):
            with (
                self.subTest(project_bytes=project_bytes, days=days, sets=sets),
                self.assertRaises(ValueError),
            ):
                FileLimits(project_bytes, days, sets)

    def test_the_states_and_the_limits_of_the_format(self):
        self.assertEqual(
            FILE_SET_STATES,
            ("uploading", "collecting", "ready", "pending", "failed", "deleting", "deleted"),
        )

    def test_the_limits_of_a_set_are_those_of_the_manifest(self):
        """The store keeps copies of five numbers of `nest.manifest` (importing it here
        is a cycle); a copy that differs from its number fails here."""
        self.assertEqual(
            (
                FILE_SET_FILES,
                FILE_SET_PAGES,
                FILE_SET_BYTES,
                FILE_SET_PAGE_FILES,
                FILE_SET_PAGE_BYTES,
            ),
            (
                manifest.SET_FILES,
                manifest.SET_PAGES,
                manifest.SET_MANIFEST_BYTES,
                manifest.PAGE_FILES,
                manifest.PAGE_BYTES,
            ),
        )

    def test_the_hash_of_a_manifest_is_that_of_the_manifest_module(self):
        """The store keeps a copy of the lines of `nest.manifest.manifest_hash` (importing
        it there is a cycle); a copy that gives another hash fails here."""
        pages = [digest(number) for number in range(3)]
        self.assertEqual(_manifest_hash(pages), manifest.manifest_hash(pages))
        self.assertEqual(_manifest_hash(pages[:1]), whole(0))


class _Base(PostgresTestCase):
    def setUp(self):
        super().setUp()
        self.url = self.database()
        with connect(self.url) as conn:
            upgrade(conn)
        self.db = Database(
            load_database_config(
                {"NEST_DATABASE_URL": self.url, "NEST_DATABASE_POOL_MAX_SIZE": "8"}
            )
        )
        self.db.open()
        self.addCleanup(self.db.close)
        self.conn = connect(self.url)
        self.addCleanup(self.conn.close)
        self.store = FileSetStore(self.db)
        self.owner = IdentityStore(self.db).create_user(display_name="owner").id
        self.projects = ProjectStore(self.db)
        self.lab = self.projects.create_project("lab", created_by_user_id=self.owner).id
        self.limits = FileLimits(1_000_000, 30)

    def project(self) -> uuid.UUID:
        """A Project of its own, for a collection that must have room for its pages:
        what the other sets of the lab hold counts for the limit as well."""
        return self.projects.create_project("room", created_by_user_id=self.owner).id

    def set(self, kind: str = "inputs", label: str = "", project: uuid.UUID | None = None):
        return self.store.create(
            project or self.lab, self.owner, kind, limits=self.limits, label=label
        )

    def page(
        self,
        ident,
        number: int = 0,
        *,
        files: int = 1,
        size: int = 16,
        bytes: int = 10,
        limits: FileLimits | None = None,
        conn=None,
    ):
        """Accepts page `number`, which lists `files` files of 10 bytes each by default."""
        return self.store.accept_page(
            ident,
            number,
            digest(number),
            files=files,
            bytes=bytes,
            size=size,
            limits=limits or self.limits,
            conn=conn,
        )

    def row_of_settings(self, project) -> dict | None:
        cursor = self.conn.cursor(row_factory=dict_row)
        return cursor.execute(
            "SELECT retention_days FROM project_file_settings WHERE project_id = %s", (project,)
        ).fetchone()

    def row(self, ident) -> dict:
        cursor = self.conn.cursor(row_factory=dict_row)
        row = cursor.execute("SELECT * FROM file_sets WHERE id = %s", (ident,)).fetchone()
        assert row is not None
        return row


class StoreTests(_Base):
    def test_a_set_is_made_by_the_user_the_controller_gave(self):
        made = self.set(label="run 4")
        self.assertEqual(
            (made.project_id, made.created_by_user_id, made.kind, made.state, made.label),
            (self.lab, self.owner, "inputs", "uploading", "run 4"),
        )
        self.assertEqual(self.set("artifacts").state, "pending")
        with self.assertRaises(FileSetNotFoundError):
            self.store.create(uuid.uuid4(), self.owner, "inputs", limits=self.limits)
        # A label holds no control character, the set of a path in a manifest.
        for kind, label in (
            ("runs", ""),
            ("inputs", "x" * 201),
            ("inputs", "a\x00b"),
            ("inputs", "a\nb"),
            ("inputs", "a\x1bb"),
        ):
            with (
                self.subTest(kind=kind, label_length=len(label)),
                self.assertRaises(ValueError),
            ):
                self.store.create(self.lab, self.owner, kind, limits=self.limits, label=label)

    def test_a_project_has_at_most_100_sets_uploading_at_a_time(self):
        limits = FileLimits(1_000_000, 30)
        made = [self.set() for _ in range(100)]
        with self.assertRaises(FileSetLimitError) as caught:
            self.store.create(self.lab, self.owner, "inputs", limits=limits)
        self.assertEqual(caught.exception.reason, "sets")
        self.assertEqual(
            self.set("artifacts").state, "pending", "a set that is pending does not count as open"
        )
        other = self.projects.create_project("other", created_by_user_id=self.owner).id
        self.assertEqual(
            self.store.create(other, self.owner, "inputs", limits=limits).state, "uploading"
        )
        self.store.request_deletion(made[0].id)
        self.assertEqual(
            self.store.create(self.lab, self.owner, "inputs", limits=limits).state,
            "uploading",
            "room is given back when a set is deleting",
        )

    def test_a_page_grows_the_totals_and_comes_as_the_next_one(self):
        made = self.set()
        self.assertEqual(self.page(made.id, files=3, size=100).files, 3)
        grown = self.page(made.id, 1, size=20)
        self.assertEqual(
            (grown.files, grown.bytes, grown.pages, grown.manifest_bytes), (4, 20, 2, 120)
        )
        self.assertGreaterEqual(grown.last_activity_at, made.last_activity_at)
        self.assertEqual(
            [(page.number, page.sha256, page.size) for page in self.store.pages(made.id)],
            [(0, digest(0), 100), (1, digest(1), 20)],
        )
        with self.assertRaises(FileSetStateError) as caught:
            self.page(made.id, 5)
        self.assertIn("page 2 is due", str(caught.exception).lower())
        with self.assertRaises(ValueError):
            self.store.accept_page(
                made.id, 2, digest(2).upper(), files=1, bytes=10, size=16, limits=self.limits
            )
        self.assertEqual(self.page(made.id, 2).pages, 3)

    def test_the_limit_counts_the_files_and_the_pages_of_the_manifest(self):
        limits = FileLimits(1_000, 30)
        made = self.set()
        self.page(made.id, 0, bytes=500, size=100, limits=limits)
        self.page(made.id, 1, bytes=300, size=50, limits=limits)
        self.assertEqual(self.store.held_bytes(self.lab), 950)
        exact = self.page(made.id, 2, bytes=10, size=40, limits=limits)
        self.assertEqual((exact.bytes, exact.manifest_bytes), (810, 190), "at the limit")
        with self.assertRaises(FileSetLimitError) as caught:
            self.page(made.id, 3, bytes=10, size=41, limits=limits)
        self.assertEqual(caught.exception.reason, "limit")
        self.assertEqual(self.store.get(made.id).pages, 3, "no page was added over the limit")
        self.assertEqual(self.store.held_bytes(self.lab), 1_000)

    def test_a_page_is_checked_before_it_is_accepted_and_nothing_is_written(self):
        """The service checks a page here before its bytes go to the bucket."""
        made = self.set()
        before = self.row(made.id)
        for number, files, bytes, size, error in (
            (0, 1, 10, 16, None),
            (1, 1, 10, 16, FileSetStateError),
            (0, 0, 0, 0, ValueError),
            (0, 1_001, 0, 16, FileSetStateError),
            (0, 1, 1_000_000, 16, FileSetLimitError),
        ):
            with self.subTest(number=number, files=files, bytes=bytes):
                if error is None:
                    self.store.check_page(
                        made.id, number, files=files, bytes=bytes, size=size, limits=self.limits
                    )
                else:
                    with self.assertRaises(error):
                        self.store.check_page(
                            made.id, number, files=files, bytes=bytes, size=size, limits=self.limits
                        )
        self.assertEqual(self.row(made.id), before)
        self.assertEqual(self.store.pages(made.id), [])
        sealed = self.set()
        self.page(sealed.id)
        kept = self.store.seal(sealed.id, whole(0), retention_days=30)
        with self.assertRaises(FileSetStateError):
            self.store.check_page(kept.id, 1, files=1, bytes=10, size=16, limits=self.limits)
        self.assertEqual(self.store.get(kept.id), kept)
        with self.assertRaises(FileSetNotFoundError):
            self.store.check_page(uuid.uuid4(), 0, files=1, bytes=10, size=16, limits=self.limits)

    def test_a_collection_that_does_not_fit_fails_with_the_reason_limit(self):
        limits = FileLimits(1_000, 30)
        collecting = self.store.start_collection(self.set("artifacts").id)
        self.assertEqual(collecting.state, "collecting")
        self.page(collecting.id, 0, bytes=900, size=50, limits=limits)
        # An artifact set raises nothing: it is returned as it is then.
        refused = self.page(collecting.id, 1, bytes=80, size=1, limits=limits)
        self.assertEqual((refused.state, refused.failure), ("failed", "limit"))
        failed = self.row(collecting.id)
        self.assertEqual(
            (failed["state"], failed["failure"], failed["pages"]), ("failed", "limit", 1)
        )
        again = self.store.start_collection(collecting.id)
        self.assertEqual((again.state, again.failure), ("collecting", None))
        self.assertEqual(self.page(again.id, 1, bytes=80, size=1).pages, 2)

    def test_a_collection_that_fails_in_the_transaction_of_the_caller(self):
        """Nothing is raised for an artifact set, so no error makes the caller roll
        back: the caller commits the failure, or rolls back and the set stays open."""
        limits = FileLimits(1_000, 30)

        # Each collection has a Project of its own: a set that failed for the limit
        # keeps the bytes of its pages until it is deleted, so a second collection
        # in the lab would fail at its first page.
        def collecting() -> uuid.UUID:
            ident = self.set("artifacts", project=self.project()).id
            started = self.store.start_collection(ident)
            self.page(started.id, 0, bytes=900, size=50, limits=limits)
            return started.id

        with connect(self.url) as own:
            own.autocommit = False
            ident = collecting()
            failed = self.page(ident, 1, bytes=80, size=1, limits=limits, conn=own)
            self.assertEqual((failed.state, failed.failure), ("failed", "limit"))
            self.assertEqual(self.store.get(ident).state, "collecting", "not committed yet")
            own.commit()
            self.assertEqual(self.store.get(ident).state, "failed")
        with connect(self.url) as own:
            own.autocommit = False
            ident = collecting()
            failed = self.page(ident, 1, bytes=80, size=1, limits=limits, conn=own)
            self.assertEqual(failed.state, "failed")
            own.rollback()
            open_set = self.store.get(ident)
            self.assertEqual((open_set.state, open_set.failure), ("collecting", None))
            self.assertEqual(self.page(ident, 1, bytes=80, size=1).pages, 2)

    def test_a_set_that_failed_for_the_limit_can_be_deleted(self):
        """The database holds a reason only while the state is `failed`, so the
        deletion of such a set writes the state and clears the reason together."""
        limits = FileLimits(1_000, 30)

        # Each set has a Project of its own: a set that failed for the limit keeps
        # the bytes of its pages until it is deleted, so the sets before it here
        # would make the next one fail at its first page.
        def failed() -> uuid.UUID:
            made = self.set("artifacts", project=self.project())
            collecting = self.store.start_collection(made.id)
            self.page(collecting.id, 0, bytes=900, size=50, limits=limits)
            refused = self.page(collecting.id, 1, bytes=80, size=1, limits=limits)
            self.assertEqual((refused.state, refused.failure), ("failed", "limit"))
            return collecting.id

        asked = self.store.request_deletion(failed())
        self.assertEqual((asked.state, asked.failure), ("deleting", None))
        named = self.store.remove_names(failed(), delete=True)
        self.assertEqual(
            (named.state, named.failure, named.label, named.names_removed_at is None),
            ("deleting", None, "", False),
        )
        self.assertEqual(self.store.mark_deleted(asked.id).state, "deleted")

    def test_a_page_that_waits_for_the_settings_row_is_refused_at_the_limit(self):
        """The test is certain: the first transaction stays open and holds the row of
        the settings of the Project, and the second is seen waiting for a lock before
        the first commits.

        The second transaction is the backend that waits for a lock in this
        database, other than the connection of the first transaction and the one
        the test asks with. No other statement runs in this database.
        """
        limits = FileLimits(1_001, 30)
        first, second = self.set(), self.set()
        outcomes: dict[uuid.UUID, str] = {}

        def send(ident: uuid.UUID) -> None:
            try:
                self.page(ident, bytes=500, size=1, limits=limits)
                outcomes[ident] = "accepted"
            except FileSetLimitError as error:
                outcomes[ident] = f"refused: {error.reason}"
            except Exception as error:  # noqa: BLE001 - the fault of the thread is the result
                # Without this, pytest only warns and the test sees an empty outcome.
                outcomes[ident] = f"error: {type(error).__name__}: {error}"

        with connect(self.url) as held:
            held.autocommit = False
            asking = (
                "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                "AND wait_event_type = 'Lock' AND pid <> pg_backend_pid() AND pid <> %s"
            )
            # The first transaction accepts a page and stays open.
            self.assertEqual(
                self.page(first.id, bytes=500, size=1, limits=limits, conn=held).pages, 1
            )
            sender = threading.Thread(target=send, args=(second.id,))
            sender.start()
            try:
                deadline = time.monotonic() + 30
                seen = False
                while time.monotonic() < deadline and not seen:
                    seen = bool(self.conn.execute(asking, (held.info.backend_pid,)).fetchone()[0])
                    if not seen and not sender.is_alive():
                        self.fail(f"B ended without being seen waiting for a lock: {outcomes}")
                    time.sleep(0.05)
                self.assertTrue(seen, "B was not seen waiting for a lock in 30 seconds")
                held.commit()
            finally:
                # A lock left open would keep B waiting after a failed assertion.
                held.rollback()
                sender.join(timeout=120)
            self.assertFalse(sender.is_alive(), "B did not end after the first transaction ended")
        self.assertCountEqual(outcomes.values(), ["refused: limit"], f"what B got: {outcomes}")
        self.assertEqual(self.store.held_bytes(self.lab), 501)

    def test_the_settings_row_is_made_in_the_transaction_that_locks_it(self):
        project = self.projects.create_project("new", created_by_user_id=self.owner).id
        self.assertIsNone(self.row_of_settings(project))
        self.store.create(project, self.owner, "inputs", limits=self.limits)
        self.assertEqual(self.row_of_settings(project), {"retention_days": None})
        newest = self.projects.create_project("newest", created_by_user_id=self.owner).id
        # A set made with SQL: the store has not locked the Project of it yet.
        made = self.conn.execute(
            "INSERT INTO file_sets (id, project_id, kind, created_by_user_id) "
            "VALUES (%s, %s, 'inputs', %s) RETURNING id",
            (uuid.uuid4(), newest, self.owner),
        ).fetchone()[0]
        with connect(self.url) as own:
            own.autocommit = False
            with own.transaction(), self.assertRaises(FileSetStateError):
                self.page(made, 9, conn=own)
            self.assertIsNone(
                self.row_of_settings(newest), "the row went with the savepoint that was undone"
            )
            with own.transaction():
                self.page(made, 0, conn=own)
            self.assertIsNotNone(self.row_of_settings(newest))


class MoveTests(_Base):
    def sealed(self, label: str = ""):
        made = self.set(label=label)
        self.page(made.id)
        return self.store.seal(made.id, whole(0), retention_days=30)

    def test_what_the_store_refuses_in_a_state(self):
        uploading = self.set()
        ready = self.sealed("kept a while")
        deleting = self.store.request_deletion(self.set().id)
        deleted = self.store.mark_deleted(deleting.id)
        for name, call in (
            ("start a collection of inputs", lambda: self.store.start_collection(uploading.id)),
            (
                "seal a set that is ready",
                lambda: self.store.seal(ready.id, whole(0), retention_days=30),
            ),
            (
                "keep a set that uploads",
                lambda: self.store.set_kept(uploading.id, True, retention_days=30),
            ),
            ("mark ready deleted", lambda: self.store.mark_deleted(ready.id)),
            ("delete a deleted set", lambda: self.store.request_deletion(deleted.id)),
            ("take a page of a ready set", lambda: self.page(ready.id, 1)),
            ("remove the names of a ready set", lambda: self.store.remove_names(ready.id)),
            ("take a page of a deleting set", lambda: self.page(deleting.id)),
            (
                "seal a deleting set",
                lambda: self.store.seal(deleting.id, whole(0), retention_days=30),
            ),
        ):
            with self.subTest(act=name), self.assertRaises(FileSetStateError):
                call()

    def test_a_sealed_set_expires_unless_it_is_kept(self):
        ready = self.sealed()
        self.assertEqual((ready.state, ready.manifest_sha256), ("ready", whole(0)))
        assert ready.sealed_at is not None
        self.assertEqual(ready.expires_at, ready.sealed_at + timedelta(days=30))
        kept = self.store.set_kept(ready.id, True, retention_days=30)
        self.assertEqual((kept.kept, kept.expires_at), (True, None))
        made = self.set()
        self.page(made.id)
        kept = self.store.seal(made.id, whole(0), retention_days=7, kept=True)
        self.assertEqual((kept.state, kept.expires_at), ("ready", None))
        unkept = self.store.set_kept(kept.id, False, retention_days=10)
        assert kept.sealed_at is not None
        self.assertEqual(
            (unkept.kept, unkept.expires_at), (False, kept.sealed_at + timedelta(days=10))
        )
        for days in (0, 91):
            with self.subTest(days=days), self.assertRaises(ValueError):
                self.store.seal(self.set().id, whole(0), retention_days=days)

    def test_a_seal_takes_only_the_hash_of_every_page_accepted(self):
        """Under its lock the store makes the hash of the pages it accepted, and the
        hash the sender expects must be the same. A set stays open otherwise."""
        self.assertEqual(self.sealed().manifest_sha256, whole(0))
        made = self.set()
        self.page(made.id, 0)
        # Another page is accepted after this hash was worked out.
        before_last_page = whole(0)
        self.page(made.id, 1)
        for name, expected in (
            ("a hash worked out before the last page", before_last_page),
            ("a hash of other pages", whole(7)),
            ("a hash of the same pages in another order", whole(1, 0)),
        ):
            with self.subTest(expected=name), self.assertRaises(FileSetHashError):
                self.store.seal(made.id, expected, retention_days=30)
        open_set = self.store.get(made.id)
        self.assertEqual(
            (open_set.state, open_set.manifest_sha256, open_set.sealed_at),
            ("uploading", None, None),
            "the set is not sealed and stays open",
        )
        sealed = self.store.seal(made.id, whole(0, 1), retention_days=30)
        self.assertEqual((sealed.state, sealed.manifest_sha256), ("ready", whole(0, 1)))
        self.assertEqual(
            sealed.manifest_sha256,
            manifest.manifest_hash(page.sha256 for page in self.store.pages(made.id)),
        )

    def test_a_set_with_no_page_is_not_sealed(self):
        made = self.set()
        with self.assertRaises(FileSetStateError) as caught:
            self.store.seal(made.id, whole(0), retention_days=30)
        self.assertIn("no page", str(caught.exception).lower())
        empty = self.store.get(made.id)
        self.assertEqual((empty.state, empty.manifest_sha256), ("uploading", None))
        self.page(made.id)
        self.assertEqual(self.store.seal(made.id, whole(0), retention_days=30).state, "ready")

    def test_the_bytes_are_given_back_when_the_set_is_deleted(self):
        made = self.set()
        self.page(made.id, size=100)
        self.assertEqual(self.store.held_bytes(self.lab), 110)
        deleting = self.store.request_deletion(made.id)
        self.assertEqual(deleting.state, "deleting")
        self.assertEqual(self.store.held_bytes(self.lab), 110, "the files can still be there")
        deleted = self.store.mark_deleted(made.id)
        self.assertEqual((deleted.state, self.store.held_bytes(self.lab)), ("deleted", 0))

    def test_the_names_go_with_a_deletion_and_the_totals_stay(self):
        ready = self.sealed("run 4")
        with self.assertRaises(FileSetStateError):
            self.store.remove_names(ready.id)
        self.assertEqual(self.store.get(ready.id).label, "run 4")
        both = self.store.request_deletion(ready.id, remove_names=True)
        self.assertEqual((both.state, both.label), ("deleting", ""))
        self.assertIsNotNone(both.names_removed_at)
        self.assertEqual(
            (both.files, both.bytes, both.pages, both.manifest_sha256), (1, 10, 1, whole(0))
        )
        later = self.store.remove_names(self.set(label="later").id, delete=True)
        self.assertEqual(
            (later.state, later.label, later.names_removed_at is None), ("deleting", "", False)
        )

    def test_a_deletion_asked_again_on_a_deleting_set_answers_the_set_and_changes_nothing(
        self,
    ):
        """The Commander ruled on a deletion asked again: "The set is answered, and nothing
        is written, since nothing changed." The row of the set does not change either."""
        deleting = self.store.request_deletion(self.sealed("run 4").id)
        again = self.store.request_deletion(deleting.id)
        self.assertEqual(again, deleting)
        self.assertEqual(self.store.get(deleting.id), deleting)

    def test_a_deletion_asked_again_takes_the_names_alone_where_they_are_still_there(self):
        """With `remove_names`, on a set that is `deleting` or `deleted` whose names are
        still there, the names go and nothing else changes. A set that is `deleted` is
        not deleted again, and its names are not asked for a second time."""
        deleting = self.store.request_deletion(self.sealed("run 4").id)
        named = self.store.request_deletion(deleting.id, remove_names=True)
        self.assertEqual(
            (named.state, named.label, named.files, named.pages, named.manifest_sha256),
            ("deleting", "", 1, 1, whole(0)),
        )
        again = self.store.request_deletion(deleting.id, remove_names=True)
        self.assertEqual(again, named)
        self.assertEqual(self.store.get(deleting.id), named)
        deleted = self.store.mark_deleted(deleting.id)
        with self.assertRaises(FileSetStateError):
            self.store.request_deletion(deleted.id, remove_names=True)
        fresh = self.store.request_deletion(self.sealed("later").id)
        deleted = self.store.mark_deleted(fresh.id)
        with self.assertRaises(FileSetStateError):
            self.store.request_deletion(deleted.id)
        named = self.store.request_deletion(deleted.id, remove_names=True)
        self.assertEqual(
            (named.state, named.label, named.names_removed_at is None), ("deleted", "", False)
        )
        with self.assertRaises(FileSetStateError):
            self.store.request_deletion(deleted.id, remove_names=True)
        self.assertEqual(self.store.get(deleted.id), named)

    def test_the_days_of_a_project_are_set_from_1_to_90(self):
        self.assertIsNone(self.store.retention_days(self.lab))
        self.store.set_retention_days(self.lab, 7)
        self.assertEqual(self.store.retention_days(self.lab), 7)
        self.store.set_retention_days(self.lab, None)
        self.assertIsNone(self.store.retention_days(self.lab))
        for days in (0, 91):
            with self.subTest(days=days), self.assertRaises(ValueError):
                self.store.set_retention_days(self.lab, days)
        gone = self.projects.create_project("gone", created_by_user_id=self.owner).id
        self.projects.delete_project(gone, actor_user_id=self.owner)
        for name, project in (("unknown", uuid.uuid4()), ("deleted", gone)):
            with self.subTest(project=name), self.assertRaises(FileSetNotFoundError):
                self.store.set_retention_days(project, 30)


class ProjectTests(_Base):
    def test_a_project_is_deleted_as_today_with_its_file_sets(self):
        """The file sets stay as they are and count as expired; a later sweep deletes them."""
        ready = self.set()
        self.page(ready.id)
        self.store.seal(ready.id, whole(0), retention_days=30)
        self.store.set_retention_days(self.lab, 7)
        self.store.request_deletion(self.set().id)
        projects = ProjectStore(self.db)
        projects.delete_project(self.lab, actor_user_id=self.owner)
        self.assertEqual(self.store.get(ready.id).state, "ready")
        self.assertEqual(self.store.retention_days(self.lab), 7)
        with self.assertRaises(FileSetNotFoundError):
            self.set()


class ListTests(_Base):
    """The list of the sets of a Project and the mark of activity, of PR 4a."""

    def ready(self, label: str = ""):
        made = self.set(label=label)
        self.page(made.id)
        return self.store.seal(made.id, whole(0), retention_days=30)

    def test_the_sets_of_a_project_come_newest_first_in_pages(self):
        other = self.projects.create_project("other", created_by_user_id=self.owner).id
        first = [self.ready(label=f"kept {number}") for number in range(3)]
        uploading = self.set(label="current")
        self.set(project=other)
        with mock.patch.object(file_sets, "LIST_ROWS", 2):
            page = self.store.list(self.lab)
            self.assertEqual(
                [(row.id, row.label) for row in page],
                [(uploading.id, "current"), (first[2].id, "kept 2")],
            )
            second = self.store.list(self.lab, after=page[-1].id)
            self.assertEqual([row.id for row in second], [first[1].id, first[0].id])
            self.assertEqual(self.store.list(self.lab, after=second[-1].id), [])
            # A cursor given as text answers the next page under the limit too.
            self.assertEqual(
                [row.id for row in self.store.list(self.lab, after=str(uploading.id))],
                [first[2].id, first[1].id],
            )
        self.assertEqual(len(self.store.list(self.lab)), 4)

    def test_the_pages_hold_each_set_once_in_order_and_the_last_is_empty(self):
        """Several pages hold each set once, the newest first, and the page after
        the last is empty. The size of a page is made small for this test, so
        that few sets are made; it is checked apart."""
        self.assertEqual(file_sets.LIST_ROWS, 100)
        made = [self.ready() for _ in range(3)]
        made += [self.set() for _ in range(3)]
        with mock.patch.object(file_sets, "LIST_ROWS", 4):
            page = self.store.list(self.lab)
            self.assertEqual(len(page), 4)
            self.assertEqual(page[0].id, made[-1].id)
            rest = self.store.list(self.lab, after=page[-1].id)
            self.assertEqual(len(rest), 2)
            self.assertEqual(rest[-1].id, made[0].id)
            self.assertEqual(self.store.list(self.lab, after=rest[-1].id), [])

    def test_a_set_that_is_deleted_is_not_listed(self):
        gone = self.ready("gone")
        kept = self.set(label="kept")
        self.store.request_deletion(gone.id)
        self.assertEqual([row.id for row in self.store.list(self.lab)], [kept.id, gone.id])
        self.store.mark_deleted(gone.id)
        self.assertEqual([row.id for row in self.store.list(self.lab)], [kept.id])

    def test_a_page_is_asked_after_a_set_of_this_project_only(self):
        """A file set of another Project and no file set at all get the same answer:
        the list does not tell whether an ID is a file set elsewhere."""
        other = self.projects.create_project("other", created_by_user_id=self.owner).id
        foreign = self.set(project=other)
        self.set()
        said = []
        for after in (foreign.id, uuid.uuid4()):
            with self.subTest(after=after):
                with self.assertRaises(FileSetNotFoundError) as caught:
                    self.store.list(self.lab, after=after)
                said.append(str(caught.exception))
                self.assertEqual(len(self.store.list(self.lab)), 1)
        self.assertEqual(said, ["No file set with that ID"] * 2)
        self.assertEqual([row.id for row in self.store.list(other, after=foreign.id)], [])

    def test_sets_made_at_the_same_time_come_by_id_and_page_once(self):
        """Seven sets with one `created_at`, as a transaction that makes many
        writes them: the pages hold each once, and the ID tells them apart.

        The sets are made through one connection: its first statement begins
        one transaction, so `now()` is the same for the seven rows, and the
        transaction is committed when they are made. The trigger that keeps
        the time of creation of a set is on, as for any other change."""
        with connect(self.url) as conn:
            # The connection of the fixture answers at once (autocommit); out of
            # it, the first statement begins the transaction of the caller.
            conn.autocommit = False
            made = [
                self.store.create(self.lab, self.owner, "inputs", limits=self.limits, conn=conn)
                for _ in range(7)
            ]
            conn.commit()
        times = {self.row(ident.id)["created_at"] for ident in made}
        self.assertEqual(len(times), 1, "the seven sets were not made in one transaction")
        with mock.patch.object(file_sets, "LIST_ROWS", 3):
            first = self.store.list(self.lab)
            second = self.store.list(self.lab, after=first[-1].id)
            third = self.store.list(self.lab, after=second[-1].id)
        ids = [row.id for row in (*first, *second, *third)]
        self.assertEqual(len(set(ids)), 7)
        self.assertEqual(ids, sorted(ids, reverse=True))
        self.assertEqual(self.store.list(self.lab, after=third[-1].id), [])

    def test_upload_links_mark_activity_on_a_set_that_is_uploading(self):
        made = self.set()
        before = self.row(made.id)
        time.sleep(0.002)
        touched = self.store.touched(made.id)
        after = self.row(made.id)
        self.assertGreater(touched.last_activity_at, before["last_activity_at"])
        self.assertGreaterEqual(touched.updated_at, touched.last_activity_at)
        for column in ("state", "files", "bytes", "pages", "manifest_bytes", "label"):
            self.assertEqual(after[column], before[column], column)
        self.assertEqual(self.store.get(made.id), touched)
        # The time never goes back: one that lies in the future stays, and
        # the migration that refuses a time that goes back is not tripped.
        self.conn.execute(
            "UPDATE file_sets SET last_activity_at = now() + interval '1 hour' WHERE id = %s",
            (made.id,),
        )
        ahead = self.row(made.id)["last_activity_at"]
        later = self.store.touched(made.id)
        self.assertEqual(later.last_activity_at, ahead)
        self.assertEqual(self.row(made.id)["last_activity_at"], ahead)

    def test_no_activity_is_marked_on_a_set_that_is_not_uploading(self):
        ready = self.ready()
        before = self.row(ready.id)
        with self.assertRaises(FileSetStateError):
            self.store.touched(ready.id)
        self.assertEqual(self.row(ready.id), before)
        with self.assertRaises(FileSetNotFoundError):
            self.store.touched(uuid.uuid4())
