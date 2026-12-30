"""The rights on file sets of #527 (`nest.authz.file_sets`), on PostgreSQL.

The tests need a PostgreSQL server and run in CI. They use made-up Users, Projects and
file sets, and the stand-in of the bucket on the loopback address; no real store, bucket
or cluster is reached."""

import dataclasses
import gc
import hashlib
import json
import threading
import time
import urllib.request
import uuid
import weakref
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from unittest import mock

import psycopg
from file_store_standin import FileStore
from postgres_fixture import PostgresTestCase, connect
from psycopg import pq

from nest import manifest
from nest.authz import (
    AccessDeniedError,
    FileSetService,
    FileSetView,
    MissingFile,
    Principal,
)
from nest.config import load_database_config
from nest.db import (
    Database,
    FileLimits,
    FileSetError,
    FileSetHashError,
    FileSetLimitError,
    FileSetNotFoundError,
    FileSetStateError,
    FileSetStore,
    IdentityStore,
    Page,
    ProjectStore,
    upgrade,
)
from nest.file_objects import (
    FileSetBusyError,
    FileSetFilesError,
    FileSetObjects,
    FileSetStoreUnavailableError,
    FileSetTooLargeError,
    Link,
    SealGate,
)
from nest.files import FileBucketClient

CALLERS = ("creator", "owner", "admin", "member", "viewer", "late_viewer", "former", "stranger")
"""Who acts: the member who made the file set, the Owner, an Admin, a member who is
not the maker, a viewer, one who made a set as a member and is a viewer now, a member
who left, and a User who never was a member."""
MEMBERS = CALLERS[:6]
ALLOWED = {
    # act: who may do it; the late viewer acts on the set they made themselves
    "create": {"creator", "owner", "admin", "member"},
    "see": set(MEMBERS),
    "read": {"creator", "owner", "admin", "late_viewer"},
    "page.put": {"creator", "late_viewer"},
    "seal": {"creator", "late_viewer"},
    "keep": {"creator", "owner", "admin"},
    "delete": {"creator", "owner", "admin", "late_viewer"},
    "names.remove": {"creator", "owner", "admin", "late_viewer"},
    "links": {"creator", "late_viewer"},
    "missing": {"creator", "late_viewer"},
    "listed": {"creator", "owner", "admin", "late_viewer"},
    "download": {"creator", "owner", "admin", "late_viewer"},
}
EVENTS = {
    "listed": "file_set.listed",
    "download": "file_set.links.issued",
    "create": "file_set.created",
    "seal": "file_set.sealed",
    "keep": "file_set.keep_changed",
    "delete": "file_set.delete_requested",
}
# The state of the set an act needs (`_Base.prepared`), named by one act of it.
STATE_OF = {
    "see": "see",
    "read": "see",
    "delete": "see",
    "page.put": "see",
    "links": "links",
    "missing": "links",
    "seal": "seal",
    "keep": "keep",
    "listed": "listed",
    "download": "listed",
    "names.remove": "names.remove",
}
# The acts that read a set and leave no mark on it: no page, no time of
# activity and no row of the audit.
READS = ("see", "read", "missing")
# The groups of acts of the table of the rights: one state of the set by group.
GROUPS = {
    "open": ("create", "see", "read"),
    "pages": ("page.put", "links", "missing"),
    "ended": ("seal", "keep", "delete"),
    "ready": ("names.remove", "listed", "download"),
}
LABEL = "run 4"


def digest(number: int) -> str:
    """A hash of a page: 64 lowercase hex letters."""
    return hashlib.sha256(str(number).encode()).hexdigest()


FILE = "a.txt"


def body_of(path: str = FILE) -> bytes:
    """The bytes of a file in a test: the path itself."""
    return f"contents of {path}".encode()


def entry_of(path: str = FILE) -> manifest.Entry:
    body = body_of(path)
    return manifest.Entry(path, len(body), hashlib.sha256(body).hexdigest())


def page_of(number: int, *paths: str) -> bytes:
    return manifest.page([entry_of(path) for path in paths], number)


PAGE = page_of(0, FILE)
"""One page of one file, in the exact form the Controller accepts."""


SEALED = manifest.manifest_hash([manifest.page_hash(PAGE)])
"""The hash of the manifest of one page, as the SDK gives it."""


def whole(*numbers: int) -> str:
    """The hash of a manifest whose pages are those of `digest`, as the SDK gives it."""
    return manifest.manifest_hash(digest(number) for number in numbers)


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
        identities = IdentityStore(self.db)
        self.users = {name: identities.create_user(display_name=name).id for name in CALLERS}
        self.projects = ProjectStore(self.db)
        self.owner = self.users["owner"]
        self.lab = self.projects.create_project("lab", created_by_user_id=self.owner).id
        self.projects.add_member(self.lab, self.users["admin"], "admin")
        for name in ("creator", "member", "viewer", "late_viewer", "former"):
            self.projects.add_member(self.lab, self.users[name], "member")
        self.projects.set_role(self.lab, self.users["viewer"], "viewer")
        # Made a file set as a member, then became a viewer.
        self.projects.set_role(self.lab, self.users["late_viewer"], "viewer")
        self.projects.remove_member(self.lab, self.users["former"])
        self.store = FileSetStore(self.db)
        self.bucket = FileStore(
            bucket="nest-files-test", access_key_id="testing", secret_access_key="secret"
        )
        self.bucket.start()
        self.addCleanup(self.bucket.stop)
        self.objects = FileSetObjects(
            FileBucketClient(
                bucket="nest-files-test",
                region="us-east-1",
                access_key_id="testing",
                secret_access_key="secret",
                endpoint_url=self.bucket.endpoint_url,
                path_style=True,
                link_seconds=900,
            )
        )
        self.service = FileSetService(self.db, objects=self.objects)
        self.limits = FileLimits(1_000_000, 30)
        self.sessions: dict[tuple[str, str], uuid.UUID] = {}

    def audit_rows(self) -> int:
        return self.conn.execute("SELECT count(*) FROM security_audit_events").fetchone()[0]

    def caller(self, name: str, kind: str = "browser") -> Principal:
        """The caller `name` in a session of `kind`; a CLI session has both scopes."""
        self.sessions[name, kind] = uuid.uuid4()
        scopes = frozenset({"jobs:run", "projects:read"}) if kind == "cli" else frozenset()
        return Principal(self.users[name], kind, scopes, self.sessions[name, kind])

    def maker(self, name: str) -> uuid.UUID:
        """The User who made the file set the caller acts on: the late viewer their own."""
        return self.users[name] if name == "late_viewer" else self.users["creator"]

    def prepared(self, act: str, maker: uuid.UUID) -> uuid.UUID:
        """A file set with a label, made by `maker`, in the state the act needs."""
        ident = self.store.create(self.lab, maker, "inputs", limits=self.limits, label=LABEL).id
        if act in ("seal", "keep"):
            # A page the store accepted, with its bytes and its file in the bucket:
            # a seal through the service checks both.
            self.objects.put_page(str(ident), 0, PAGE)
            self.store.accept_page(
                ident,
                0,
                manifest.page_hash(PAGE),
                files=1,
                bytes=len(body_of()),
                size=len(PAGE),
                limits=self.limits,
            )
            self.bucket.put(f"sets/{ident}/files/000000", body_of())
        if act == "keep":
            self.store.seal(ident, SEALED, retention_days=30)
        if act == "names.remove":
            self.store.request_deletion(ident)
        if act in ("links", "missing", "listed", "download"):
            # A page the store accepted, with its bytes in the bucket.
            self.objects.put_page(str(ident), 0, PAGE)
            self.store.accept_page(
                ident,
                0,
                manifest.page_hash(PAGE),
                files=1,
                bytes=len(body_of()),
                size=len(PAGE),
                limits=self.limits,
            )
        if act in ("listed", "download"):
            self.store.seal(ident, SEALED, retention_days=30)
        return ident

    def empty_open_sets(self) -> int:
        """Asks for the deletion of the sets of the Project that are in `uploading`,
        and answers how many there were."""
        opened = self.conn.execute(
            "SELECT id FROM file_sets WHERE project_id = %s AND state = 'uploading'",
            (self.lab,),
        ).fetchall()
        for [ident] in opened:
            self.store.request_deletion(ident)
        return len(opened)

    def set_for(
        self, act: str, name: str, maker: uuid.UUID, shared: dict[tuple[str, uuid.UUID], uuid.UUID]
    ) -> uuid.UUID:
        """The file set of one cell of a table, the act `act` by the caller `name`
        on a set that `maker` made.

        A cell whose act changes its set makes a set of its own: an allowed act
        but a read. A read, and any act of a caller who is refused, leaves the
        set as it was; those cells share one set for each state and maker.
        `shared` holds them, and is to be new for each table. The act `create`
        makes its own set and needs none.
        """
        if act == "create":
            return uuid.uuid4()
        if name in ALLOWED[act] and act not in READS:
            return self.prepared(act, maker)
        state = STATE_OF[act]
        if (state, maker) not in shared:
            shared[state, maker] = self.prepared(state, maker)
        return shared[state, maker]

    def act(
        self, act: str, who: Principal, ident: uuid.UUID
    ) -> FileSetView | list[Page] | list[Link] | list[MissingFile]:
        """Does `act` as `who` on the file set `ident` and answers what the service did."""
        service, limits = self.service, self.limits
        if act == "create":
            return service.create(who, self.lab, "inputs", limits=limits)
        elif act == "see":
            return service.get(who, ident)
        elif act == "read":
            return service.pages(who, ident)
        elif act == "page.put":
            return service.put_page(who, ident, PAGE, limits=limits)
        elif act == "links":
            return service.upload_links(who, ident, 0)
        elif act == "missing":
            return service.missing(who, ident, 0)
        elif act == "listed":
            return service.manifest_page(who, ident, 0)
        elif act == "download":
            return service.download_links(who, ident, 0)
        elif act == "seal":
            return service.seal(who, ident, SEALED, limits=limits)
        elif act == "keep":
            return service.set_kept(who, ident, True, limits=limits)
        elif act == "delete":
            return service.request_deletion(who, ident)
        else:
            return service.remove_names(who, ident)

    def outcome(self, act: str, who: Principal, ident: uuid.UUID) -> str:
        """What the caller got: `allowed`, `not_found`, or `denied` with its reason."""
        try:
            self.act(act, who, ident)
            return "allowed"
        except FileSetNotFoundError:
            return "not_found"
        except AccessDeniedError as error:
            return f"denied: {error.reason}"

    def signing(self, delay: float = 0) -> tuple[list[datetime], Any]:
        """A stand-in for the signing of the upload links. It answers a list that gets
        the time at which each signing ended, and the patch that puts the stand-in
        in the place of the method of the objects. Each signing waits `delay`
        seconds first."""
        signed: list[datetime] = []
        real = self.objects.upload_links

        def slowly(set_id: str, placed: Sequence[tuple[int, manifest.Entry]]) -> list[Link]:
            time.sleep(delay)
            links = real(set_id, placed)
            signed.append(datetime.now(UTC))
            return links

        return signed, mock.patch.object(self.objects, "upload_links", side_effect=slowly)

    def events(self, event: str) -> list[tuple]:
        return self.conn.execute(
            "SELECT event, outcome, interface, actor_user_id, session_id, project_id, "
            "resource_type, resource_id, reason, details FROM security_audit_events "
            "WHERE event = %s ORDER BY id",
            (event,),
        ).fetchall()


class RightsTests(_Base):
    """Every act against every caller, through a browser and a CLI session. The
    table is cut into four tests by group of acts, so that the shards of a run
    share it; each test keeps every cell of its group (`GROUPS`)."""

    def table(self, acts: tuple[str, ...]) -> None:
        """Each act of `acts` against each caller, in both kinds of session."""
        shared: dict[tuple[str, uuid.UUID], uuid.UUID] = {}
        cells = 0
        for kind in ("browser", "cli"):
            for act in acts:
                for name in CALLERS:
                    with self.subTest(act=act, caller=name, session=kind):
                        who = self.caller(name, kind)
                        ident = self.set_for(act, name, self.maker(name), shared)
                        expected = "allowed" if name in ALLOWED[act] else self.refused(name)
                        cells += 1
                        self.assertEqual(self.outcome(act, who, ident), expected)
        # Every cell of the group was run: acts, callers and two kinds of session.
        self.assertEqual(cells, len(acts) * len(CALLERS) * 2)
        # The store allows `limits.open_sets` sets in `uploading` at a time in a
        # Project (100 by default). A group makes fewer than that, and asks for
        # the deletion of those it left at its end.
        self.assertLess(
            self.empty_open_sets(), 100, "sets in `uploading` in one Project at the end of a group"
        )

    def test_acts_on_an_open_set_for_every_caller_in_both_kinds_of_session(self):
        """The acts on a set in `uploading` that has no page."""
        self.table(GROUPS["open"])

    def test_acts_on_a_page_for_every_caller_in_both_kinds_of_session(self):
        """The acts that send a page, give links for it and ask which files miss."""
        self.table(GROUPS["pages"])

    def test_acts_that_end_a_set_for_every_caller_in_both_kinds_of_session(self):
        """The seal, the mark of keeping and the deletion asked."""
        self.table(GROUPS["ended"])

    def test_acts_on_a_ready_set_for_every_caller_in_both_kinds_of_session(self):
        """The names removed, the file list and the download links."""
        self.table(GROUPS["ready"])

    @staticmethod
    def refused(name: str) -> str:
        """What a caller without the right gets: nothing of the file set who is no
        member, and the reason who is one."""
        return "not_found" if name in ("former", "stranger") else "denied: role"

    def test_one_who_made_a_set_and_is_now_a_viewer_has_the_right_of_it_alone(self):
        """Their right follows the set they made, and no other."""
        other = self.prepared("page.put", self.users["creator"])
        for act in ("page.put", "seal", "read", "delete"):
            with self.subTest(act=act):
                self.assertEqual(
                    self.outcome(act, self.caller("late_viewer"), other), "denied: role"
                )
        own = self.prepared("keep", self.users["late_viewer"])
        self.assertEqual(self.outcome("keep", self.caller("late_viewer"), own), "denied: role")
        # Their own data, as long as they are a member: the names of their own set
        # go with a deletion they ask for, and alone after it.
        with_names = self.prepared("names.remove", self.users["late_viewer"])
        self.assertEqual(
            self.service.request_deletion(
                self.caller("late_viewer"), with_names, remove_names=True
            ).state,
            "deleting",
        )
        self.assertEqual(self.events("file_set.names_removed")[0][1], "succeeded")

    def test_one_who_made_a_set_and_left_the_project_gets_nothing_of_it(self):
        """A former member may not remove the names of the set they made."""
        made_before_leaving = self.store.create(
            self.lab, self.users["former"], "inputs", limits=self.limits, label=LABEL
        ).id
        self.store.request_deletion(made_before_leaving)
        self.assertEqual(
            self.outcome("names.remove", self.caller("former"), made_before_leaving),
            "not_found",
        )
        self.assertIsNone(self.store.get(made_before_leaving).names_removed_at)

    def test_sealing_a_set_kept_needs_the_right_to_mark_it_kept(self):
        """A seal that keeps the set is refused to one who may not mark it kept, and
        the refusal is recorded although the transaction of the seal has ended."""
        own = self.prepared("seal", self.users["late_viewer"])
        before = self.store.get(own)
        late = self.caller("late_viewer")
        with self.assertRaises(AccessDeniedError) as caught:
            self.service.seal(late, own, SEALED, limits=self.limits, kept=True)
        self.assertEqual(caught.exception.reason, "role")
        self.assertEqual(self.events("file_set.sealed"), [])
        [row, *more] = [
            row for row in self.events("file_set.keep") if row[3] == self.users["late_viewer"]
        ]
        self.assertEqual(more, [])
        self.assertEqual((row[1], row[8]), ("denied", "role"))
        after = self.store.get(own)
        self.assertEqual(
            (after.state, after.kept, after.sealed_at, after.names_removed_at, after.label),
            (before.state, False, None, None, LABEL),
        )
        # Only the maker seals: a member who is not a viewer seals their own set,
        # and keeps it. An Owner is refused for a set of another maker in the table.
        own_of_member = self.prepared("seal", self.users["creator"])
        maker = self.caller("creator")
        self.assertEqual(
            self.service.seal(maker, own_of_member, SEALED, limits=self.limits, kept=True).state,
            "ready",
        )
        self.assertTrue(self.store.get(own_of_member).kept)
        [sealed, *more] = self.events("file_set.sealed")
        self.assertEqual(more, [])
        self.assertEqual(
            (sealed[3], sealed[7], sealed[9]["kept"]),
            (self.users["creator"], str(own_of_member), True),
        )

    def test_a_cli_session_needs_the_scope_of_the_act(self):
        """`jobs:run` for the acts and the file list, `projects:read` to see a file set."""
        ident = self.prepared("seal", self.users["creator"])
        reads = Principal(self.users["creator"], "cli", frozenset({"projects:read"}))
        jobs = Principal(self.users["creator"], "cli", frozenset({"jobs:run"}))
        self.assertEqual(self.outcome("see", reads, ident), "allowed")
        self.assertEqual(self.outcome("seal", reads, ident), "denied: scope")
        self.assertEqual(self.outcome("seal", jobs, ident), "allowed")
        self.assertEqual(self.outcome("see", jobs, ident), "denied: scope")
        self.assertEqual(self.outcome("create", jobs, self.lab), "allowed")

    def test_a_set_of_artifacts_takes_no_page_and_no_seal_from_a_caller(self):
        """A file set of artifacts is made by the store, as the Controller makes it
        for a run, with a User as its maker. That User, a member with no run, sends
        it no page and seals it not, whether the set is `pending` or `collecting`.
        With a service that checks only who made the set, the page would be
        accepted for a set that is `collecting`, and the set sealed.
        """
        who = self.caller("member")
        made = self.store.create(
            self.lab, self.users["member"], "artifacts", limits=self.limits, label=LABEL
        )
        self.assertEqual((made.kind, made.state), ("artifacts", "pending"))
        for state in ("pending", "collecting"):
            if state == "collecting":
                self.store.start_collection(made.id)
            before = self.store.get(made.id)
            self.assertEqual(before.state, state)
            with self.subTest(state=state):
                with self.assertRaises(FileSetStateError) as page:
                    self.service.put_page(who, made.id, PAGE, limits=self.limits)
                with self.assertRaises(FileSetStateError) as seal:
                    self.service.seal(who, made.id, SEALED, limits=self.limits)
                for refused in (page.exception, seal.exception):
                    self.assertIn("artifacts", str(refused))
                self.assertEqual(self.store.get(made.id), before)
        self.assertEqual(self.events("file_set.sealed"), [])
        # One who is not a member gets the answer of a file set that does not exist.
        self.assertEqual(self.outcome("page.put", self.caller("stranger"), made.id), "not_found")
        # The maker sees the set they made and may ask for its deletion.
        self.assertEqual(self.service.get(who, made.id).label, LABEL)
        self.assertEqual(self.service.request_deletion(who, made.id).state, "deleting")

    def test_a_set_of_artifacts_is_not_made_through_a_caller(self):
        """Only a file set of inputs is made through the service. The right is
        checked first: one who is not a member gets `not_found` and a viewer gets
        `role` before the kind is looked at."""
        sets = "SELECT id FROM file_sets WHERE project_id = %s"
        rows = self.conn.execute(sets, (self.lab,)).fetchall()
        for name in ("owner", "admin", "member", "creator"):
            with self.subTest(caller=name):
                who = self.caller(name)
                with self.assertRaisesRegex(ValueError, "artifacts is made by the Controller"):
                    self.service.create(who, self.lab, "artifacts", limits=self.limits)
                self.assertEqual(self.conn.execute(sets, (self.lab,)).fetchall(), rows)
                self.assertEqual(
                    [row for row in self.events("file_set.created") if row[3] == who.user_id], []
                )
        # The rows of the refusal are counted from here: three refusals are asked below.
        first = len(self.events("file_set.create"))
        viewer = self.caller("viewer")
        self.assertEqual(self.outcome("create", viewer, self.lab), "denied: role")
        for name, got in (("former", "not_found"), ("stranger", "not_found")):
            self.assertEqual(self.outcome("create", self.caller(name), self.lab), got)
        self.assertEqual(
            [row[8] for row in self.events("file_set.create")[first:]],
            ["role", "not_a_member", "not_a_member"],
        )
        # A file set of inputs is made as before.
        made = self.service.create(self.caller("member"), self.lab, "inputs", limits=self.limits)
        self.assertEqual(made.kind, "inputs")


class ViewTests(_Base):
    PUBLIC = (
        "id",
        "project_id",
        "kind",
        "state",
        "files",
        "bytes",
        "pages",
        "manifest_bytes",
        "manifest_sha256",
        "kept",
        "expires_at",
        "created_at",
    )

    def test_only_a_reader_sees_the_label_and_manifest_hash(self):
        """Names and the manifest hash need FILE_SET_READ; kept and expiry do not."""
        ident = self.prepared("keep", self.users["creator"])
        row = self.store.get(ident)
        self.assertEqual(row.manifest_sha256, SEALED)
        for name in MEMBERS:
            with self.subTest(caller=name):
                seen = self.service.get(self.caller(name), ident)
                reader = name in {"creator", "owner", "admin"}
                self.assertEqual(seen.label, LABEL if reader else None)
                for field in self.PUBLIC:
                    expected = getattr(row, field)
                    if field == "manifest_sha256" and not reader:
                        expected = None
                    self.assertEqual(getattr(seen, field), expected, field)
        own = self.prepared("keep", self.users["late_viewer"])
        seen = self.service.get(self.caller("late_viewer"), own)
        self.assertEqual((seen.label, seen.manifest_sha256), (LABEL, SEALED))

    def test_a_view_holds_no_hash_and_no_maker(self):
        """No file/page hash or maker is exposed; an unsealed manifest hash is null."""
        made = self.service.create(self.caller("owner"), self.lab, "inputs", limits=self.limits)
        self.assertIsNone(made.manifest_sha256)
        self.assertEqual(
            sorted(field.name for field in dataclasses.fields(made)),
            sorted([*self.PUBLIC, "label"]),
        )


class EventTests(_Base):
    TOTALS = ("kind", "files", "bytes", "pages", "manifest_bytes")

    def test_each_act_is_recorded_once_with_its_actor_and_session(self):
        """One row for each act, in the transaction of it, without the label."""
        who = self.caller("creator")
        for act, event in EVENTS.items():
            with self.subTest(act=act):
                made = self.prepared(act, self.users["creator"])
                view = self.act(act, who, made)
                ident = view.id if isinstance(view, FileSetView) else made
                [row, *more] = self.events(event)
                self.assertEqual(more, [])
                self.assertEqual(
                    row[:9],
                    (
                        event,
                        "succeeded",
                        "controller",
                        self.users["creator"],
                        who.session_id,
                        self.lab,
                        "file_set",
                        str(ident),
                        None,
                    ),
                )
                details = row[9]
                self.assertNotIn(LABEL, json.dumps(details))
                if act in ("seal", "delete"):
                    self.assertEqual(
                        {key: details[key] for key in self.TOTALS},
                        {key: getattr(view, key) for key in self.TOTALS},
                    )
                # The totals are read above for the two acts that hold them; the
                # other rows hold `files` or `bytes` as a count of their own.
                self.assertEqual(
                    details
                    if act == "create"
                    else {
                        key: value
                        for key, value in details.items()
                        if act not in ("seal", "delete") or key not in self.TOTALS
                    },
                    {
                        "create": {"kind": "inputs"},
                        "seal": {"kept": False, "retention_days": 30},
                        "keep": {"kept": True},
                        "listed": {"page": 0, "files": 1},
                        "download": {
                            "direction": "download",
                            "page": 0,
                            "links": 1,
                            "bytes": len(body_of()),
                        },
                        "delete": {"from_state": "uploading", "remove_names": False},
                    }[act],
                )
        # `create` made a second set: the store made the first, and writes no event.
        self.assertEqual(len(self.events("file_set.created")), 1)

    def test_the_names_go_with_the_deletion_in_two_rows_of_one_act(self):
        """To ask for a deletion with the names writes both events, in one transaction."""
        ident = self.prepared("see", self.users["creator"])
        asked = self.caller("owner")
        view = self.service.request_deletion(asked, ident, remove_names=True)
        [first, *more] = self.events("file_set.delete_requested")
        self.assertEqual(more, [])
        [gone, *more] = self.events("file_set.names_removed")
        self.assertEqual(more, [])
        for row in (first, gone):
            self.assertEqual(
                row[:9],
                (
                    row[0],
                    "succeeded",
                    "controller",
                    self.users["owner"],
                    asked.session_id,
                    self.lab,
                    "file_set",
                    str(view.id),
                    None,
                ),
            )
            self.assertNotIn(LABEL, json.dumps(row[9]))
        self.assertEqual(
            (first[9]["remove_names"], first[9]["from_state"], gone[9]["state"]),
            (True, "uploading", "deleting"),
        )

    def test_upload_links_are_recorded_by_counts_and_no_row_for_a_list_or_for_missing(self):
        """One row of `file_set.links.issued` for each call that gives upload
        links. It names the direction, the page and counts: no link, no path and
        no key. Listing the sets of a Project and asking which files are missing
        write no row."""
        who = self.caller("creator")
        made = self.prepared("links", self.users["creator"])
        other = self.service.create(who, self.lab, "inputs", limits=self.limits)
        for _ in range(2):
            self.assertEqual(len(self.service.upload_links(who, made, 0)), 1)
        [first, second, *more] = self.events("file_set.links.issued")
        self.assertEqual(more, [])
        for row in (first, second):
            self.assertEqual(
                row[:9],
                (
                    "file_set.links.issued",
                    "succeeded",
                    "controller",
                    self.users["creator"],
                    who.session_id,
                    self.lab,
                    "file_set",
                    str(made),
                    None,
                ),
            )
            self.assertEqual(
                row[9], {"direction": "upload", "page": 0, "links": 1, "bytes": len(body_of())}
            )
            self.assertNotIn(FILE, json.dumps(row[9]))
        listed = self.service.list(who, self.lab)
        self.assertEqual({view.id for view in listed}, {made, other.id})
        self.assertEqual(len(self.service.missing(who, made, 0)), 1)
        self.assertEqual(len(self.events("file_set.links.issued")), 2)
        self.assertEqual(self.events("file_set.listed"), [])

    def test_a_refused_act_changes_nothing_and_writes_one_row_of_refusal(self):
        """Who is refused changes nothing: the row says the act, `denied` and the reason."""
        ident = self.prepared("seal", self.users["creator"])

        def state() -> tuple:
            found = self.store.get(ident)
            return found.state, found.label, found.names_removed_at

        before = state()
        for name, got, reason in (
            ("viewer", "denied: role", "role"),
            ("former", "not_found", "not_a_member"),
        ):
            with self.subTest(caller=name):
                actor = self.caller(name)
                self.assertEqual(self.outcome("seal", actor, ident), got)
                [row, *more] = [
                    row for row in self.events("file_set.seal") if row[3] == self.users[name]
                ]
                self.assertEqual(more, [])
                self.assertEqual(
                    (row[0], row[1], row[3], row[4], row[5], row[6], row[7], row[8]),
                    (
                        "file_set.seal",
                        "denied",
                        self.users[name],
                        actor.session_id,
                        self.lab,
                        None,
                        None,
                        reason,
                    ),
                )
        self.assertEqual(state(), before)
        self.assertEqual(self.events("file_set.sealed"), [])

    def test_the_pages_are_read_in_the_transaction_that_read_the_role(self):
        """The role and the pages are read through one connection, inside its
        transaction: nothing is read after the transaction that checked the
        right has ended."""
        seen: list[psycopg.Connection] = []
        status: list[pq.TransactionStatus] = []
        # The service has a store of its own, not the one the test made: the
        # method is wrapped on the store the service calls.
        read = self.service.store.pages

        def pages(ident, *, conn=None):
            assert conn is not None, "the pages are read with the connection of the role"
            seen.append(conn)
            # The status is taken at the read: after the call of the service has
            # returned, its transaction has ended and the status says IDLE.
            status.append(conn.info.transaction_status)
            return read(ident, conn=conn)

        ident = self.prepared("seal", self.users["creator"])
        with mock.patch.object(self.service.store, "pages", pages):
            self.assertEqual(len(self.service.pages(self.caller("creator"), ident)), 1)
        [conn] = seen
        self.assertIsNotNone(conn)
        self.assertEqual(status, [pq.TransactionStatus.INTRANS])
        with mock.patch.object(self.service.store, "pages", pages):
            self.assertEqual(self.outcome("read", self.caller("viewer"), ident), "denied: role")
        self.assertEqual((seen, status), ([conn], [pq.TransactionStatus.INTRANS]))


class TextTests(_Base):
    def test_no_error_names_the_label_or_the_maker(self):
        """Who has not the right to read the names gets no error that tells them."""
        maker = self.users["creator"]
        errors: list[str] = []

        def answer(act: str, who: Principal, ident: uuid.UUID) -> None:
            try:
                self.act(act, who, ident)
            except (FileSetError, AccessDeniedError) as error:
                errors.append(str(error))

        # Every cell keeps its caller, its act and the state of its set. A cell
        # that changes the set makes one of its own; the others share one set
        # for each state, so that the texts are the same and fewer are made.
        shared: dict[tuple[str, uuid.UUID], uuid.UUID] = {}
        for name in CALLERS:
            who = self.caller(name)
            for act in ALLOWED:
                answer(act, who, self.set_for(act, name, maker, shared))
        # The maker asks with the right to, in a state or with a hash that refuses.
        who = self.caller("creator")
        open_set = self.prepared("seal", maker)
        answer("page.put", who, self.prepared("keep", maker))
        answer("seal", who, self.prepared("see", maker))
        answer("keep", who, open_set)
        answer("names.remove", who, open_set)
        try:
            self.service.seal(who, open_set, whole(1), limits=self.limits)
        except FileSetError as error:
            errors.append(str(error))
        asked = self.prepared("delete", maker)
        answer("delete", who, asked)
        self.assertGreaterEqual(len(errors), 30)
        for text in errors:
            with self.subTest(text=text):
                self.assertNotIn(LABEL, text)
                self.assertNotIn(str(maker), text)


class _Waiting(_Base):
    """Helpers of a test that holds a lock from a connection that is not committed,
    while another thread asks through the service."""

    ASKING = (
        "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
        "AND wait_event_type = 'Lock' AND pid <> pg_backend_pid() AND pid <> %s"
    )

    def outcome_in(self, changer: threading.Thread, outcomes: list[str]) -> str:
        """What the thread got; its fault is the result when it had one."""
        self.assertFalse(changer.is_alive(), "the change did not end")
        self.assertEqual(len(outcomes), 1, outcomes)
        return outcomes[0]

    def see_waiting(self, held, changer: threading.Thread, outcomes: list[str]) -> None:
        """Waits until the thread is seen waiting for a lock.

        The waiting backend is the one the thread runs. No other statement waits
        for a lock in this database other than the connection of `held` and the
        one the test asks with.
        """
        deadline = time.monotonic() + 30
        seen = False
        while time.monotonic() < deadline and not seen:
            seen = bool(self.conn.execute(self.ASKING, (held.info.backend_pid,)).fetchone()[0])
            if not seen and not changer.is_alive():
                self.fail(f"the change ended without being seen waiting: {outcomes}")
            time.sleep(0.05)
        self.assertTrue(seen, "the change was not seen waiting for a lock in 30 seconds")

    def wait_for_lock(self, held, changer: threading.Thread, outcomes: list[str]) -> None:
        """Waits until the thread is seen waiting for a lock, and commits `held`."""
        try:
            self.see_waiting(held, changer, outcomes)
            held.commit()
        finally:
            # A lock left open would keep the change waiting after a failed check.
            held.rollback()
            changer.join(timeout=120)


class RaceTests(_Waiting):
    def test_the_role_read_after_the_lock_is_the_one_that_decides(self):
        """The test is certain: a removal or a demotion holds the lock of the Project
        and is not committed; the change of that member is then seen waiting for a
        lock, and is refused after the other change commits.
        """
        kept = self.prepared("keep", self.users["creator"])
        for name, act, ident, change, got in (
            ("member", "create", self.lab, "remove_member", "not_found"),
            ("creator", "keep", kept, "set_role", "denied: role"),
        ):
            with self.subTest(caller=name), connect(self.url) as held:
                held.autocommit = False
                if change == "remove_member":
                    self.projects.remove_member(self.lab, self.users[name], conn=held)
                else:
                    self.projects.set_role(self.lab, self.users[name], "viewer", conn=held)
                actor = self.caller(name)
                outcomes: list[str] = []

                def change_file_set(act=act, actor=actor, ident=ident, outcomes=outcomes) -> None:
                    try:
                        self.act(act, actor, ident)
                        outcomes.append("allowed")
                    except FileSetNotFoundError:
                        outcomes.append("not_found")
                    except AccessDeniedError as error:
                        outcomes.append(f"denied: {error.reason}")
                    except Exception as error:  # noqa: BLE001 - the fault of the thread is the result
                        outcomes.append(f"error: {type(error).__name__}: {error}")

                sets = "SELECT id, state, kept, label, bytes FROM file_sets WHERE project_id = %s ORDER BY id"
                before = self.conn.execute(sets, (self.lab,)).fetchall()
                changer = threading.Thread(target=change_file_set)
                changer.start()
                self.wait_for_lock(held, changer, outcomes)
                self.assertEqual(self.outcome_in(changer, outcomes), got)
                self.assertEqual(self.conn.execute(sets, (self.lab,)).fetchall(), before)

    def test_an_act_is_recorded_from_the_file_set_as_it_is_after_the_lock(self):
        """The test is certain: a first deletion is asked, with the names, and is not
        committed. It holds the row of the file set. The deletion asked by another
        caller through the service reads the file set, takes the lock of the Project,
        and is then seen waiting for a lock on the row of the file set. After the
        first commits, the second call finds the names gone and the set `deleting`
        as before: it changes nothing, and no row of an event is written.

        With the code that reads the row only before the lock of the Project, the
        names would be taken as still there and a row of `file_set.names_removed`
        would be written.
        """
        ident = self.prepared("names.remove", self.users["creator"])
        outcomes: list[str] = []

        def ask_again(outcomes: list[str] = outcomes) -> None:
            try:
                self.service.request_deletion(self.caller("admin"), ident, remove_names=True)
                outcomes.append("allowed")
            except Exception as error:  # noqa: BLE001 - the fault of the thread is the result
                outcomes.append(f"error: {type(error).__name__}: {error}")

        with connect(self.url) as held:
            held.autocommit = False
            first = self.store.request_deletion(ident, remove_names=True, conn=held)
            self.assertEqual((first.state, first.names_removed_at is None), ("deleting", False))
            changer = threading.Thread(target=ask_again)
            changer.start()
            self.wait_for_lock(held, changer, outcomes)
        self.assertEqual(self.outcome_in(changer, outcomes), "allowed")
        # The first call removed the names before the second took its locks: the
        # second call changed nothing and is recorded by no row.
        self.assertEqual(self.events("file_set.delete_requested"), [])
        self.assertEqual(self.events("file_set.names_removed"), [])
        after = self.store.get(ident)
        self.assertEqual(
            (after.state, after.label, after.names_removed_at is None),
            (
                "deleting",
                "",
                False,
            ),
        )


class ActivityTests(_Waiting):
    """The time of the last activity, read while a transaction holds a lock that
    another act waits for."""

    def test_the_time_of_activity_is_not_before_a_signing_that_waited_for_a_lock(self):
        """The lock of the Project is held by a transaction that is not committed.
        The call that asks for upload links waits for it, and its signing ends
        after the wait. The time of the activity is not before the end of any
        signing."""
        who = self.caller("creator")
        made = self.prepared("links", self.users["creator"])
        signed, signing = self.signing()
        outcomes: list[str] = []

        def ask() -> None:
            try:
                outcomes.append(f"links: {len(self.service.upload_links(who, made, 0))}")
            except Exception as error:  # noqa: BLE001 - the fault of the thread is the result
                outcomes.append(f"error: {type(error).__name__}: {error}")

        with signing, connect(self.url) as held:
            held.autocommit = False
            held.execute(
                "SELECT 1 FROM projects WHERE id = %s AND deleted_at IS NULL FOR NO KEY UPDATE",
                (self.lab,),
            )
            changer = threading.Thread(target=ask)
            changer.start()
            try:
                self.see_waiting(held, changer, outcomes)
                time.sleep(0.05)
            finally:
                # A lock left open would keep the call waiting after a failed check.
                held.commit()
                changer.join(timeout=120)
        self.assertEqual(self.outcome_in(changer, outcomes), "links: 1")
        self.assertEqual(len(signed), 1)
        self.assertGreaterEqual(self.store.get(made).last_activity_at, signed[0])

    def test_a_page_accepted_after_a_wait_writes_no_time_before_the_last_one(self):
        """A transaction that accepts a page begins, then waits for the lock of
        the Project's file settings, which a transaction that is not committed
        holds. Meanwhile upload links are given, which mark the activity. The
        page is then accepted: its time is not before that one, so the trigger
        that refuses a time that goes back does not stop it."""
        who = self.caller("creator")
        made = self.prepared("links", self.users["creator"])
        self.store.set_retention_days(self.lab, 7)
        outcomes: list[str] = []

        def accept() -> None:
            try:
                self.store.accept_page(
                    made, 1, digest(1), files=1, bytes=10, size=16, limits=self.limits, conn=late
                )
                outcomes.append("accepted")
            except Exception as error:  # noqa: BLE001 - the fault of the thread is the result
                outcomes.append(f"error: {type(error).__name__}: {error}")

        with connect(self.url) as held, connect(self.url) as late:
            held.autocommit = False
            held.execute(
                "SELECT project_id FROM project_file_settings WHERE project_id = %s FOR UPDATE",
                (self.lab,),
            )
            # The transaction that accepts begins now: its now() is fixed here.
            late.autocommit = False
            late.execute("SELECT 1")
            changer = threading.Thread(target=accept)
            changer.start()
            try:
                self.see_waiting(held, changer, outcomes)
                time.sleep(0.05)
                links = self.service.upload_links(who, made, 0)
                marked = self.store.get(made).last_activity_at
            finally:
                # A lock left open would keep the page waiting after a failed check.
                held.commit()
                changer.join(timeout=120)
            self.assertEqual(self.outcome_in(changer, outcomes), "accepted")
            late.commit()
        after = self.store.get(made)
        self.assertEqual((len(links), after.pages, after.files), (1, 2, 2))
        self.assertGreaterEqual(after.last_activity_at, marked)


class ExpiryTests(_Waiting):
    """A support grant that ends while its member waits for a lock."""

    # A grant is fixed once made (migration 0040), so it is made with the row.
    GRANT = (
        "INSERT INTO project_memberships "
        "(project_id, user_id, role, support_expires_at, support_reason) "
        "VALUES (%s, %s, 'admin', now() + interval '3 seconds', 'a grant that ends')"
    )
    ENDED = (
        "SELECT clock_timestamp() > support_expires_at + interval '0.2 seconds' "
        "FROM project_memberships WHERE project_id = %s AND user_id = %s"
    )

    def support_admin(self) -> None:
        """A support Admin of the Project whose grant ends three seconds from now."""
        self.users["support"] = IdentityStore(self.db).create_user(display_name="support").id
        self.conn.execute(self.GRANT, (self.lab, self.users["support"]))

    def wait_for_the_end(self) -> None:
        """Waits until the grant has ended, by the clock of the database."""
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            over = self.conn.execute(self.ENDED, (self.lab, self.users["support"])).fetchone()
            if over[0]:
                return
            time.sleep(0.05)
        self.fail("the support grant did not end in 30 seconds")

    def refused_after_the_wait(
        self,
        hold: Callable[[Any, uuid.UUID], None],
        *,
        act: str = "delete",
        maker: uuid.UUID | None = None,
    ) -> None:
        """`hold` keeps a lock from a connection that is not committed. A support
        Admin whose grant ends meanwhile asks through the service for the act
        `act` on a file set made by `maker` (another member by default): they are
        answered as one who is not a member, and nothing changes. The waiting
        backend is the thread's, as in `RaceTests`.
        """
        ident = self.prepared(act, maker or self.users["creator"])
        before = self.store.get(ident)
        outcomes: list[str] = []
        actor = self.caller("support")
        sets = "SELECT id, state, kept, label, bytes FROM file_sets ORDER BY id"
        rows = self.conn.execute(sets).fetchall()

        def ask(actor=actor, ident=ident, outcomes=outcomes) -> None:
            try:
                self.act(act, actor, ident)
                outcomes.append("allowed")
            except FileSetNotFoundError:
                outcomes.append("not_found")
            except Exception as error:  # noqa: BLE001 - the fault of the thread is the result
                outcomes.append(f"error: {type(error).__name__}: {error}")

        with connect(self.url) as held:
            held.autocommit = False
            hold(held, ident)
            changer = threading.Thread(target=ask)
            changer.start()
            try:
                self.see_waiting(held, changer, outcomes)
                self.wait_for_the_end()
                held.commit()
            finally:
                # A lock left open would keep the act waiting after a failed check.
                held.rollback()
                changer.join(timeout=120)
        self.assertEqual(self.outcome_in(changer, outcomes), "not_found")
        self.assertEqual(self.store.get(ident), before)
        if act == "page.put":
            self.assertEqual(self.store.pages(ident), [])
        self.assertEqual(self.conn.execute(sets).fetchall(), rows)
        [refused, *more] = self.events(f"file_set.{act}")
        self.assertEqual(
            (more, refused[1], refused[3], refused[8]),
            ([], "denied", self.users["support"], "not_a_member"),
        )

    def test_a_grant_that_ends_while_the_caller_waits_for_the_project(self):
        """The act waits for the lock of the Project, which `held` keeps. With a
        role read with the clock at the start of the transaction, the grant would
        still be live then, and the act would be allowed."""
        self.support_admin()
        self.refused_after_the_wait(
            lambda held, ident: held.execute(
                "SELECT 1 FROM projects WHERE id = %s AND deleted_at IS NULL FOR NO KEY UPDATE",
                (self.lab,),
            ).fetchall()
        )

    def test_a_grant_that_ends_while_the_caller_waits_for_the_row_of_the_file_set(self):
        """The act takes the lock of the Project and then waits for the row of the
        file set, which `held` keeps. The role must be read after that row: read
        before it, with any clock, the grant would still be live."""
        self.support_admin()
        self.refused_after_the_wait(
            lambda held, ident: held.execute(
                "SELECT 1 FROM file_sets WHERE id = %s FOR UPDATE", (ident,)
            ).fetchall()
        )

    def test_a_grant_that_ends_while_a_page_waits_for_the_project(self):
        """A page takes the lock of the Project, which `held` keeps, and the role
        is read after that lock: that is enough for a page, as the ruling says.
        The grant of the maker ends while the page waits; the page is then
        answered as for one who is not a member and is not accepted."""
        self.support_admin()
        self.refused_after_the_wait(
            lambda held, ident: held.execute(
                "SELECT 1 FROM projects WHERE id = %s AND deleted_at IS NULL FOR NO KEY UPDATE",
                (self.lab,),
            ).fetchall(),
            act="page.put",
            maker=self.users["support"],
        )

    def test_a_grant_that_ends_while_a_set_is_made(self):
        """Making a file set takes the lock of the Project only. `held` keeps it
        while the grant of the support Admin ends; no set is made and the
        refusal is recorded as for one who is not a member."""
        self.support_admin()
        outcomes: list[str] = []
        actor = self.caller("support")
        sets = "SELECT id, state, kept, label, bytes FROM file_sets ORDER BY id"
        rows = self.conn.execute(sets).fetchall()

        def make(actor=actor, outcomes=outcomes) -> None:
            try:
                self.service.create(actor, self.lab, "inputs", limits=self.limits)
                outcomes.append("allowed")
            except FileSetNotFoundError:
                outcomes.append("not_found")
            except Exception as error:  # noqa: BLE001 - the fault of the thread is the result
                outcomes.append(f"error: {type(error).__name__}: {error}")

        with connect(self.url) as held:
            held.autocommit = False
            held.execute(
                "SELECT 1 FROM projects WHERE id = %s AND deleted_at IS NULL FOR NO KEY UPDATE",
                (self.lab,),
            ).fetchall()
            changer = threading.Thread(target=make)
            changer.start()
            try:
                self.see_waiting(held, changer, outcomes)
                self.wait_for_the_end()
                held.commit()
            finally:
                # A lock left open would keep the act waiting after a failed check.
                held.rollback()
                changer.join(timeout=120)
        self.assertEqual(self.outcome_in(changer, outcomes), "not_found")
        self.assertEqual(self.conn.execute(sets).fetchall(), rows)
        [refused, *more] = self.events("file_set.create")
        self.assertEqual(
            (more, refused[1], refused[3], refused[8]),
            ([], "denied", self.users["support"], "not_a_member"),
        )


class DaysTests(_Waiting):
    """The days of a Project, set through `FileSetService.set_days`."""

    EVENT = "project.file_settings.updated"
    ACTION = "project.file_settings.update"
    ROW = "SELECT retention_days, updated_at FROM project_file_settings WHERE project_id = %s"

    def settings_row(self) -> tuple | None:
        """The row of the settings of the Project, or `None` when it has none."""
        return self.conn.execute(self.ROW, (self.lab,)).fetchone()

    def test_every_member_reads_the_days_in_browser_and_cli_sessions(self):
        """Reading retention needs membership, not the Owner/Admin right to change it."""
        self.service.set_days(self.caller("owner"), self.lab, 7)
        for name in MEMBERS:
            for kind in ("browser", "cli"):
                with self.subTest(caller=name, session=kind):
                    self.assertEqual(self.service.days(self.caller(name, kind), self.lab), 7)

    def test_an_owner_and_an_admin_set_and_clear_the_days(self):
        """The days of the Project are set and cleared. Each change is recorded
        once: the actor, the session, the Project and the days after and before."""
        self.assertIsNone(self.store.retention_days(self.lab))
        callers = [self.caller("owner"), self.caller("admin")]
        for who, days in zip(callers, (7, None), strict=True):
            self.service.set_days(who, self.lab, days)
            self.assertEqual(self.store.retention_days(self.lab), days)
        [first, second, *more] = self.events(self.EVENT)
        self.assertEqual(more, [])
        # A row holds no null value: the word "default" stands for the days of
        # the deployment.
        for row, who, days, was in (
            (first, callers[0], 7, "default"),
            (second, callers[1], "default", 7),
        ):
            self.assertEqual(
                (row[1], row[3], row[4], row[5], row[6], row[7], row[9]),
                (
                    "succeeded",
                    who.user_id,
                    who.session_id,
                    self.lab,
                    "project",
                    None,
                    {"retention_days": days, "was": was},
                ),
            )

    def test_a_member_does_not_change_the_days(self):
        """Only an Owner or an Admin changes the days. A member who is not one,
        a viewer, the maker of a file set and one who made a set as a member are
        refused, each call is recorded, and the days in place stay."""
        self.service.set_days(self.caller("owner"), self.lab, 7)
        for name in ("member", "viewer", "creator", "late_viewer"):
            with self.subTest(caller=name):
                who = self.caller(name)
                before = len(self.events(self.ACTION))
                with self.assertRaises(AccessDeniedError) as caught:
                    self.service.set_days(who, self.lab, 3)
                self.assertEqual(caught.exception.reason, "role")
                # The call of this caller wrote one row; those of the callers
                # before it stay where they were.
                [refused, *more] = self.events(self.ACTION)[before:]
                self.assertEqual(
                    (more, refused[1], refused[3], refused[4], refused[8]),
                    ([], "denied", who.user_id, who.session_id, "role"),
                )
        self.assertEqual(self.store.retention_days(self.lab), 7)
        # The Owner set the days before the loop: that change wrote one row.
        [changed, *more] = self.events(self.EVENT)
        self.assertEqual(
            (more, changed[3], changed[9]),
            ([], self.users["owner"], {"retention_days": 7, "was": "default"}),
        )

    def test_one_who_is_not_a_member_gets_no_project(self):
        """A former member and a User who never was one get the answer that
        there is no such Project. The refusal is recorded, and no row of the
        settings is made."""
        for name in ("former", "stranger"):
            with self.subTest(caller=name):
                who = self.caller(name)
                before = len(self.events(self.ACTION))
                with self.assertRaises(FileSetNotFoundError):
                    self.service.set_days(who, self.lab, 7)
                [refused, *more] = self.events(self.ACTION)[before:]
                self.assertEqual(
                    (more, refused[1], refused[3], refused[4], refused[8]),
                    ([], "denied", who.user_id, who.session_id, "not_a_member"),
                )
        self.assertIsNone(self.settings_row())
        self.assertEqual(self.events(self.EVENT), [])

    def test_the_days_are_changed_in_a_browser_session_only(self):
        """An Owner or an Admin in a CLI session is refused, although the
        session has both scopes; the days in place stay."""
        owner = self.caller("owner")
        self.service.set_days(owner, self.lab, 7)
        for name in ("owner", "admin"):
            with self.subTest(caller=name):
                who = self.caller(name, "cli")
                before = len(self.events(self.ACTION))
                with self.assertRaises(AccessDeniedError) as caught:
                    self.service.set_days(who, self.lab, 3)
                self.assertEqual(caught.exception.reason, "browser_only")
                [refused, *more] = self.events(self.ACTION)[before:]
                self.assertEqual(
                    (more, refused[1], refused[3], refused[4], refused[8]),
                    ([], "denied", who.user_id, who.session_id, "browser_only"),
                )
        self.assertEqual(self.store.retention_days(self.lab), 7)
        [changed, *more] = self.events(self.EVENT)
        self.assertEqual(
            (more, changed[3], changed[9]),
            ([], owner.user_id, {"retention_days": 7, "was": "default"}),
        )

    def test_the_days_go_from_1_to_90(self):
        """1 and 90 are set. A number outside them, a number that is not whole
        and a `bool`, which is a whole number to the store, change nothing and
        write no row."""
        who = self.caller("owner")
        for days in (1, 90):
            self.service.set_days(who, self.lab, days)
            self.assertEqual(self.store.retention_days(self.lab), days)
        before, rows = self.settings_row(), self.audit_rows()
        not_whole: Any = 7.0
        for days in (0, 91, -1, True, not_whole):
            with self.subTest(days=days), self.assertRaises(ValueError):
                self.service.set_days(who, self.lab, days)
        self.assertEqual((self.store.retention_days(self.lab), self.settings_row()), (90, before))
        self.assertEqual(self.audit_rows(), rows)

    def test_a_number_is_checked_after_the_right(self):
        """A caller without the right is refused for the right and never learns
        whether the number is valid. No row of the settings is made."""
        for name, got in (("member", "denied"), ("stranger", "not_found")):
            with self.subTest(caller=name):
                who = self.caller(name)
                before = len(self.events(self.ACTION))
                with self.assertRaises(
                    AccessDeniedError if got == "denied" else FileSetNotFoundError
                ):
                    self.service.set_days(who, self.lab, 0)
                [refused, *more] = self.events(self.ACTION)[before:]
                self.assertEqual(
                    (more, refused[1], refused[3], refused[4], refused[8]),
                    (
                        [],
                        "denied",
                        who.user_id,
                        who.session_id,
                        "role" if got == "denied" else "not_a_member",
                    ),
                )
        self.assertIsNone(self.settings_row())
        self.assertEqual(self.events(self.EVENT), [])

    def test_a_set_sealed_after_the_change_keeps_the_new_days_and_one_sealed_before_its_time(
        self,
    ):
        """A lower number does not move the time of a file set that is sealed.
        A file set sealed after the change ends as many days after its seal as
        the Project says then."""
        who = self.caller("creator")
        before = self.prepared("seal", self.users["creator"])
        self.assertEqual(self.service.seal(who, before, SEALED, limits=self.limits).state, "ready")
        sealed = self.store.get(before)
        assert sealed.sealed_at is not None and sealed.expires_at is not None
        self.assertEqual(
            sealed.expires_at, sealed.sealed_at + timedelta(days=self.limits.retention_days)
        )
        self.service.set_days(self.caller("owner"), self.lab, 7)
        self.assertEqual(self.store.get(before).expires_at, sealed.expires_at)
        after = self.prepared("seal", self.users["creator"])
        self.assertEqual(self.service.seal(who, after, SEALED, limits=self.limits).state, "ready")
        later = self.store.get(after)
        assert later.sealed_at is not None and later.expires_at is not None
        self.assertEqual(later.expires_at, later.sealed_at + timedelta(days=7))
        [first, second, *more] = self.events("file_set.sealed")
        self.assertEqual(
            (more, first[9]["retention_days"], second[9]["retention_days"]), ([], 30, 7)
        )

    def test_a_set_whose_mark_of_keeping_is_taken_away_gets_the_days_that_apply_then(self):
        """A file set that is kept has no time of expiry. When its mark is taken
        away, its time comes from the days that apply then, counted from its
        seal: a lower number of days makes it end sooner."""
        owner, admin = self.caller("owner"), self.caller("admin")
        self.service.set_days(owner, self.lab, 90)
        ident = self.prepared("seal", self.users["creator"])
        self.assertEqual(
            self.service.seal(self.caller("creator"), ident, SEALED, limits=self.limits).state,
            "ready",
        )
        sealed = self.store.get(ident)
        assert sealed.sealed_at is not None and sealed.expires_at is not None
        self.assertEqual(sealed.expires_at, sealed.sealed_at + timedelta(days=90))
        self.service.set_kept(owner, ident, True, limits=self.limits)
        self.assertIsNone(self.store.get(ident).expires_at)
        self.service.set_days(owner, self.lab, 7)
        self.assertIsNone(self.store.get(ident).expires_at)
        self.service.set_kept(admin, ident, False, limits=self.limits)
        found = self.store.get(ident)
        assert found.sealed_at is not None and found.expires_at is not None
        self.assertEqual(
            (found.kept, found.expires_at), (False, found.sealed_at + timedelta(days=7))
        )

    def test_the_same_days_again_change_nothing(self):
        """The same days again write no event and do not move the time of the
        row. The days of the deployment, asked for while the Project has no
        days of its own, make no row."""
        owner = self.caller("owner")
        self.service.set_days(owner, self.lab, None)
        self.assertIsNone(self.settings_row())
        self.assertEqual(self.events(self.EVENT), [])
        self.service.set_days(owner, self.lab, 7)
        before, rows = self.settings_row(), self.audit_rows()
        self.service.set_days(owner, self.lab, 7)
        self.assertEqual(self.settings_row(), before)
        self.assertEqual(self.audit_rows(), rows)
        admin = self.caller("admin")
        self.service.set_days(admin, self.lab, None)
        self.assertEqual(self.store.retention_days(self.lab), None)
        self.service.set_days(self.caller("owner"), self.lab, None)
        [first, second, *more] = self.events(self.EVENT)
        self.assertEqual(more, [])
        for row, who, days, was in ((first, owner, 7, "default"), (second, admin, "default", 7)):
            self.assertEqual(
                (row[1], row[3], row[9]),
                ("succeeded", who.user_id, {"retention_days": days, "was": was}),
            )
        self.assertEqual(self.audit_rows(), rows + 1)

    def test_the_days_are_not_set_on_a_deleted_project(self):
        """A Project that is deleted has nobody with a role: the Owner gets the
        answer that there is no such Project, and nothing is written."""
        self.projects.delete_project(self.lab, actor_user_id=self.owner)
        who = self.caller("owner")
        with self.assertRaises(FileSetNotFoundError):
            self.service.set_days(who, self.lab, 7)
        self.assertIsNone(self.settings_row())
        [refused, *more] = self.events(self.ACTION)
        self.assertEqual(
            (more, refused[1], refused[3], refused[8]),
            ([], "denied", who.user_id, "not_a_member"),
        )

    def test_the_role_read_after_the_lock_is_the_one_that_decides(self):
        """An Admin asks for the days while the change of their role to a member
        waits for the lock of the Project and is not committed. The role is read
        after that lock: the call is refused, and nothing changes."""
        admin = self.caller("admin")
        outcomes: list[str] = []

        def set_days(admin=admin, outcomes=outcomes) -> None:
            try:
                self.service.set_days(admin, self.lab, 7)
                outcomes.append("allowed")
            except AccessDeniedError as error:
                outcomes.append(f"denied: {error.reason}")
            except Exception as error:  # noqa: BLE001 - the fault of the thread is the result
                outcomes.append(f"error: {type(error).__name__}: {error}")

        with connect(self.url) as held:
            held.autocommit = False
            self.projects.set_role(self.lab, self.users["admin"], "member", conn=held)
            changer = threading.Thread(target=set_days)
            changer.start()
            self.wait_for_lock(held, changer, outcomes)
        self.assertEqual(self.outcome_in(changer, outcomes), "denied: role")
        self.assertIsNone(self.settings_row())
        self.assertEqual(self.events(self.EVENT), [])
        [refused, *more] = self.events(self.ACTION)
        self.assertEqual(
            (more, refused[1], refused[3], refused[8]),
            ([], "denied", self.users["admin"], "role"),
        )


class ListTests(_Base):
    def test_every_member_lists_the_sets_of_a_project_and_only_a_reader_sees_the_label(self):
        own = self.prepared("keep", self.users["creator"])
        late = self.prepared("keep", self.users["late_viewer"])
        for name in MEMBERS:
            with self.subTest(caller=name):
                listed = self.service.list(self.caller(name), self.lab)
                self.assertEqual([view.id for view in listed], [late, own], "newest first")
                managers = {"owner", "admin"}
                makers = {own: "creator", late: "late_viewer"}
                for view in listed:
                    # The label comes with `file_set.read`: an Owner, an Admin or
                    # the maker of that one set.
                    reader = name in managers or name == makers[view.id]
                    self.assertEqual(view.label, LABEL if reader else None)
                    row = self.store.get(view.id)
                    for field in ViewTests.PUBLIC:
                        expected = getattr(row, field)
                        if field == "manifest_sha256" and not reader:
                            expected = None
                        self.assertEqual(getattr(view, field), expected, field)
                self.assertEqual(
                    self.service.list(self.caller(name), self.lab, after=late)[0].id, own
                )
                self.assertEqual(self.service.list(self.caller(name), self.lab, after=own), [])
        for name in ("former", "stranger"):
            with self.subTest(caller=name), self.assertRaises(FileSetNotFoundError):
                self.service.list(self.caller(name), self.lab)
        [first, second, *more] = self.events("file_set.see")
        self.assertEqual(
            (more, first[1], first[8], second[1], second[8]),
            ([], "denied", "not_a_member", "denied", "not_a_member"),
        )
        jobs = Principal(self.users["creator"], "cli", frozenset({"jobs:run"}))
        with self.assertRaises(AccessDeniedError) as caught:
            self.service.list(jobs, self.lab)
        self.assertEqual(caught.exception.reason, "scope")
        reads = Principal(self.users["creator"], "cli", frozenset({"projects:read"}))
        self.assertEqual(len(self.service.list(reads, self.lab)), 2)
        # A file set of another Project is no place to start a page of this one.
        other = self.projects.create_project("other", created_by_user_id=self.owner).id
        foreign = self.store.create(other, self.owner, "inputs", limits=self.limits).id
        with self.assertRaises(FileSetNotFoundError):
            self.service.list(self.caller("creator"), self.lab, after=foreign)
        self.store.request_deletion(own)
        self.store.mark_deleted(own)
        self.assertEqual(
            [view.id for view in self.service.list(self.caller("member"), self.lab)], [late]
        )


class FileListTests(_Base):
    """The file list and the download links of a file set that is ready
    (`FileSetService.manifest_page` and `FileSetService.download_links`)."""

    def sealed(self, *pages: bytes) -> uuid.UUID:
        """A file set made through the service, whose pages are in the bucket and
        were accepted, and which the store seals."""
        who = self.caller("creator")
        ident = self.service.create(who, self.lab, "inputs", limits=self.limits).id
        for data in pages:
            self.service.put_page(who, ident, data, limits=self.limits)
        self.store.seal(
            ident,
            manifest.manifest_hash(manifest.page_hash(data) for data in pages),
            retention_days=30,
        )
        return ident

    def test_the_file_list_gives_the_records_of_a_page_with_their_places(self):
        """Each record holds the place of its file in the set, its path, its size
        and its SHA-256. One row of `file_set.listed` for each call, with the page
        and a count."""
        who = self.caller("creator")
        ident = self.sealed(page_of(0, "a.txt", "b.txt"), page_of(1, "c.txt"))
        records = self.service.manifest_page(who, ident, 0)
        self.assertEqual(
            [(record.place, record.path, record.size, record.sha256) for record in records],
            [
                (place, entry.path, entry.size, entry.sha256)
                for place, entry in enumerate((entry_of("a.txt"), entry_of("b.txt")))
            ],
        )
        [record] = self.service.manifest_page(who, ident, 1)
        self.assertEqual(
            (record.place, record.path, record.size, record.sha256),
            (2, "c.txt", len(body_of("c.txt")), entry_of("c.txt").sha256),
        )
        [first, second, *more] = self.events("file_set.listed")
        self.assertEqual(more, [])
        for row, page in ((first, 0), (second, 1)):
            self.assertEqual(
                row[:9],
                (
                    "file_set.listed",
                    "succeeded",
                    "controller",
                    self.users["creator"],
                    who.session_id,
                    self.lab,
                    "file_set",
                    str(ident),
                    None,
                ),
            )
            self.assertEqual(row[9], {"page": page, "files": 2 if page == 0 else 1})
            for hidden in ("a.txt", "c.txt", LABEL, "sets/"):
                self.assertNotIn(hidden, json.dumps(row[9]))

    def test_download_links_are_signed_for_each_file_of_a_page_and_mark_no_activity(self):
        """One link by record, which downloads the file. Asking for links moves no
        time of activity, and the event holds counts and no link."""
        who = self.caller("creator")
        ident = self.sealed(page_of(0, "a.txt", "b.txt"), page_of(1, "c.txt"))
        for place, path in enumerate(("a.txt", "b.txt", "c.txt")):
            self.bucket.put(f"sets/{ident}/files/{place:06d}", body_of(path))
        before = self.store.get(ident)
        time.sleep(0.002)
        links = self.service.download_links(who, ident, 0) + self.service.download_links(
            who, ident, 1
        )
        self.assertEqual(self.store.get(ident), before, "asking for links is not activity")
        self.assertEqual(
            [(link.place, link.path, link.size, link.sha256) for link in links],
            [
                (place, entry.path, entry.size, entry.sha256)
                for place, entry in enumerate(
                    (entry_of("a.txt"), entry_of("b.txt"), entry_of("c.txt"))
                )
            ],
        )
        self.assertTrue(all(link.headers == {} for link in links))
        for link in links:
            with urllib.request.urlopen(link.url, timeout=30) as answer:
                self.assertEqual(answer.read(), body_of(link.path))
        first, second, *more = self.events("file_set.links.issued")
        self.assertEqual(more, [])
        for row, page, count in ((first, 0, 2), (second, 1, 1)):
            self.assertEqual(
                (row[1], row[3], row[4], row[6], row[7], row[8]),
                ("succeeded", self.users["creator"], who.session_id, "file_set", str(ident), None),
            )
            self.assertEqual(
                row[9],
                {
                    "direction": "download",
                    "page": page,
                    "links": count,
                    "bytes": count * len(body_of()),
                },
            )
            for hidden in ("a.txt", LABEL, "X-Amz", "http://"):
                self.assertNotIn(hidden, json.dumps(row[9]))

    def test_no_download_links_for_a_set_that_is_not_ready(self):
        """Nothing is read from the bucket and no row is written: the bucket refuses
        every call in this test."""
        who = self.caller("creator")
        uploading = self.service.create(who, self.lab, "inputs", limits=self.limits).id
        deleting = self.sealed(PAGE)
        self.store.request_deletion(deleting)
        rows = self.audit_rows()
        self.bucket.refusal = 503
        for ident in (uploading, deleting):
            with self.assertRaisesRegex(
                FileSetStateError, "gives no file list and no download link"
            ):
                self.service.download_links(who, ident, 0)
        self.assertEqual(self.audit_rows(), rows)

    def test_a_page_with_no_record_is_answered_as_an_empty_list(self):
        ident = self.sealed(manifest.page([], 0))
        self.assertEqual(self.service.manifest_page(self.caller("creator"), ident, 0), [])
        [row] = self.events("file_set.listed")
        self.assertEqual(row[9], {"page": 0, "files": 0})

    def test_no_file_list_for_a_set_that_is_not_ready_or_for_a_page_not_accepted(self):
        """Nothing is read from the bucket and no row is written: the bucket
        refuses every call in this test."""
        who = self.caller("creator")
        uploading = self.service.create(who, self.lab, "inputs", limits=self.limits).id
        deleting = self.sealed(PAGE)
        self.store.request_deletion(deleting)
        ready = self.sealed(PAGE)
        rows = self.audit_rows()
        self.bucket.refusal = 503
        for ident, number, said in (
            (uploading, 0, "A file set that is uploading gives no file list"),
            (deleting, 0, "A file set that is deleting gives no file list"),
            (ready, 7, "Page 7 of the manifest was not accepted"),
        ):
            with self.subTest(said=said), self.assertRaisesRegex(FileSetStateError, said):
                self.service.manifest_page(who, ident, number)
        self.assertEqual(self.audit_rows(), rows)

    def test_one_without_the_right_gets_no_file_list_and_nothing_is_read(self):
        who = self.caller("creator")
        ready = self.sealed(PAGE)
        rows = self.audit_rows()
        self.bucket.refusal = 503
        self.assertEqual(self.outcome("listed", self.caller("viewer"), ready), "denied: role")
        self.assertEqual(self.outcome("listed", self.caller("member"), ready), "denied: role")
        self.assertEqual(self.outcome("listed", self.caller("former"), ready), "not_found")
        self.assertEqual(self.outcome("listed", self.caller("stranger"), ready), "not_found")
        self.bucket.refusal = None
        self.assertEqual(len(self.service.manifest_page(who, ready, 0)), 1)
        # Four refusals and one listing: one row each.
        self.assertEqual(self.audit_rows() - rows, 5)
        self.assertEqual(
            [row[8] for row in self.events("file_set.read")],
            ["role"] * 2 + ["not_a_member"] * 2,
        )
        [listed] = self.events("file_set.listed")
        self.assertEqual((listed[1], listed[9]), ("succeeded", {"page": 0, "files": 1}))

    def test_a_refused_file_list_leaks_no_name_manifest_or_page_hash(self):
        """The real role check answers before the page is read, with no name in its error."""
        ready = self.sealed(PAGE)
        page_sha256 = manifest.page_hash(PAGE)
        for name in ("member", "viewer"):
            with self.subTest(caller=name), self.assertRaises(AccessDeniedError) as caught:
                self.service.manifest_page(self.caller(name), ready, 0)
            text = str(caught.exception)
            for hidden in (LABEL, FILE, SEALED, page_sha256, str(ready)):
                self.assertNotIn(hidden, text)
            seen = self.service.get(self.caller(name), ready)
            self.assertIsNone(seen.label)
            self.assertIsNone(seen.manifest_sha256)
            self.assertFalse(seen.kept)
            self.assertIsNotNone(seen.expires_at)

    def test_a_set_of_artifacts_that_is_ready_is_read_by_the_same_right(self):
        """The User who made the set reads its file list, and an Admin of the
        Project; a member who is neither does not."""
        made = self.store.create(self.lab, self.users["owner"], "artifacts", limits=self.limits)
        self.objects.put_page(str(made.id), 0, PAGE)
        # A set of artifacts takes its pages while it is `collecting`.
        self.store.start_collection(made.id)
        self.store.accept_page(
            made.id,
            0,
            manifest.page_hash(PAGE),
            files=1,
            bytes=len(body_of()),
            size=len(PAGE),
            limits=self.limits,
        )
        self.store.seal(made.id, SEALED, retention_days=30)
        self.assertEqual(len(self.service.manifest_page(self.caller("owner"), made.id, 0)), 1)
        self.assertEqual(len(self.service.manifest_page(self.caller("admin"), made.id, 0)), 1)
        self.assertEqual(self.outcome("listed", self.caller("creator"), made.id), "denied: role")

    def test_a_page_in_the_bucket_that_is_not_the_page_accepted_gives_no_file_list(self):
        """The bytes read must hash to the hash of the row of the page. Another
        page is refused, with no row, and the Controller logs a warning with the
        ID of the set."""
        ready = self.sealed(PAGE)
        rows = self.audit_rows()
        sha256 = manifest.page_hash(PAGE)
        self.bucket._store(f"sets/{ready}/pages/0-{sha256}", b"other bytes")
        with (
            self.assertLogs("nest.file_objects", level="WARNING") as logged,
            self.assertRaises(FileSetFilesError) as caught,
        ):
            self.service.manifest_page(self.caller("creator"), ready, 0)
        self.assertEqual((caught.exception.reason, caught.exception.start_again), ("page", True))
        self.assertIn("delete the file set and start a new one", str(caught.exception))
        self.assertEqual(len(logged.records), 1)
        self.assertEqual(logged.records[0].getMessage().count(str(ready)), 1)
        for hidden in ("sets/", "nest-files-test", "http://"):
            self.assertNotIn(hidden, logged.records[0].getMessage())
        self.assertEqual(self.audit_rows(), rows)

    def test_no_transaction_is_open_while_the_store_holds_the_page_back(self):
        """While the stand-in holds back the page that the file list or the
        download links read, no transaction of the act is open: another connection
        sees none in `pg_stat_activity`. The event of each act is written after
        the read ended well."""
        who = self.caller("creator")
        ready = self.sealed(page_of(0, "a.txt", "b.txt"))
        self.bucket.put(f"sets/{ready}/files/000000", body_of("a.txt"))
        open_now = (
            "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
            "AND state IN ('idle in transaction', 'idle in transaction (aborted)') "
            "AND pid <> pg_backend_pid()"
        )
        acts = (
            ("the file list", "file_set.listed", lambda: self.service.manifest_page(who, ready, 0)),
            (
                "the download links",
                "file_set.links.issued",
                lambda: self.service.download_links(who, ready, 0),
            ),
        )
        for act, event, call in acts:
            with self.subTest(act=act):
                rows = self.audit_rows()
                held = _HeldAnswers(self.objects.bucket, "get")
                outcomes: list[str] = []

                def ask(call=call, outcomes=outcomes) -> None:
                    try:
                        call()
                        outcomes.append("answered")
                    except Exception as error:  # noqa: BLE001 - the fault of the thread is the result
                        outcomes.append(f"error: {type(error).__name__}: {error}")

                with mock.patch.object(self.objects, "bucket", held):
                    changer = threading.Thread(target=ask)
                    changer.start()
                    try:
                        self.assertTrue(held.asking.wait(30), "the store was not asked")
                        self.assertEqual(self.conn.execute(open_now).fetchone()[0], 0)
                        self.assertEqual(self.audit_rows(), rows, "nothing is written yet")
                    finally:
                        # An answer held back would keep the act waiting after a failed check.
                        held.go.set()
                        changer.join(timeout=120)
                self.assertEqual(outcomes, ["answered"])
                self.assertEqual(self.audit_rows(), rows + 1)
                [row] = self.events(event)
                self.assertEqual((row[1], row[9]["page"]), ("succeeded", 0))

    def test_the_last_decision_refuses_the_file_list_and_the_links_after_the_page_is_read(
        self,
    ):
        """With the read of the page held, the deletion is asked for, an Admin
        becomes a member, or the creator leaves the Project: the last transaction
        decides the state and the right again, and the caller gets the error,
        no file list and no link. No row of the act is written."""
        acts = (
            (
                "the file list",
                "file_set.listed",
                lambda who, ident: self.service.manifest_page(who, ident, 0),
            ),
            (
                "the download links",
                "file_set.links.issued",
                lambda who, ident: self.service.download_links(who, ident, 0),
            ),
        )
        changes = (
            ("the deletion is asked for", FileSetStateError),
            ("an Admin becomes a member", AccessDeniedError),
            ("the creator leaves the Project", FileSetNotFoundError),
        )
        for act, event, call in acts:
            for changed, error in changes:
                with self.subTest(act=act, changed=changed):
                    ready = self.sealed(page_of(0, "a.txt", "b.txt"))
                    who = self.caller("admin" if changed == changes[1][0] else "creator")
                    held = _HeldAnswers(self.objects.bucket, "get")
                    outcomes: list[str] = []

                    def ask(who=who, call=call, outcomes=outcomes, ready=ready) -> None:
                        try:
                            call(who, ready)
                            outcomes.append("answered")
                        except Exception as refused:  # noqa: BLE001 - the fault of the thread is the result
                            outcomes.append(type(refused).__name__)

                    with mock.patch.object(self.objects, "bucket", held):
                        changer = threading.Thread(target=ask)
                        changer.start()
                        try:
                            self.assertTrue(held.asking.wait(30), "the store was not asked")
                            if changed == changes[0][0]:
                                self.store.request_deletion(ready)
                            elif changed == changes[1][0]:
                                self.projects.set_role(self.lab, self.users["admin"], "member")
                            else:
                                self.projects.remove_member(self.lab, self.users["creator"])
                        finally:
                            # An answer held back would keep the act waiting after a refusal.
                            held.go.set()
                            changer.join(timeout=120)
                    self.assertEqual(outcomes, [error.__name__])
                    self.assertEqual(self.events(event), [])
                    state = "deleting" if changed == changes[0][0] else "ready"
                    self.assertEqual(self.store.get(ready).state, state)
                    # The roles are given back for the cases that follow.
                    self.projects.set_role(self.lab, self.users["admin"], "admin")
                    if changed == changes[-1][0]:
                        self.projects.add_member(self.lab, self.users["creator"], "member")


class _HeldAfterCheck:
    """The objects of a service, where a call that checked the files waits, after
    the check, until the test lets that call go on to its last transaction."""

    def __init__(self, real: FileSetObjects):
        self.real = real
        self.done = threading.Condition()
        self.checks = 0
        self.held: list[threading.Event] = []
        """The gate of each call that waits, in the order in which their checks
        ended."""

    def check(self, *args: Any) -> int:
        found = self.real.check(*args)
        with self.done:
            own = threading.Event()
            self.held.append(own)
            self.checks += 1
            self.done.notify_all()
        assert own.wait(60)
        return found

    def let_go(self, count: int) -> None:
        """Lets the `count`-th call that waits go on; `waiting(count)` was true."""
        self.held[count - 1].set()

    def waiting(self, count: int) -> bool:
        """Whether `count` checks ended and now wait, as the test asks; it waits
        for the last of them."""
        with self.done:
            return self.done.wait_for(lambda: self.checks >= count, timeout=30)

    def __getattr__(self, name: str):
        return getattr(self.real, name)


class _HeldBucket:
    """The bucket of a service, where the read of a page waits until the test
    lets it go."""

    def __init__(self, real: Any):
        self.real = real
        self.reading = threading.Event()
        self.go = threading.Event()

    def get(self, key: str) -> bytes:
        self.reading.set()
        assert self.go.wait(60)
        return self.real.get(key)

    def __getattr__(self, name: str):
        return getattr(self.real, name)


class SealTests(_Base):
    """The seal of a file set through the service, with the check of its files
    in the bucket (`FileSetService.seal`)."""

    def open_with(self, *paths: str) -> uuid.UUID:
        """A file set made through the service with one page, which lists `paths`.
        Its page is in the bucket; its files are not there until a test puts them."""
        who = self.caller("creator")
        ident = self.service.create(who, self.lab, "inputs", limits=self.limits).id
        self.service.put_page(who, ident, page_of(0, *paths), limits=self.limits)
        return ident

    @staticmethod
    def expected(*paths: str) -> str:
        """The hash of the manifest of one page that lists `paths`, as the SDK gives it."""
        return manifest.manifest_hash([manifest.page_hash(page_of(0, *paths))])

    def put_file(self, ident: uuid.UUID, place: int, path: str, body: bytes | None = None) -> None:
        self.bucket.put(f"sets/{ident}/files/{place:06d}", body_of(path) if body is None else body)

    def gate_taken(self, service: FileSetService) -> bool:
        """Whether a check of a seal runs in the gate of `service`."""
        objects = service.objects
        assert objects is not None, "the service has the file store on"
        return objects.gate.taken

    def held_service(self) -> tuple[FileSetService, _HeldBucket]:
        """A service whose bucket waits, on the read of a page, until the test lets
        it go; its gate is its own."""
        held = _HeldBucket(self.objects.bucket)
        return FileSetService(self.db, objects=FileSetObjects(held, gate=SealGate())), held

    def ask_to_seal(
        self,
        service: FileSetService,
        who: Principal,
        ident: uuid.UUID,
        expected: str,
        *,
        kept: bool = False,
    ) -> tuple[threading.Thread, list[str]]:
        """Asks `service` for the seal of `ident` on a thread of its own, kept
        when `kept` is true."""
        outcomes: list[str] = []

        def seal() -> None:
            try:
                service.seal(who, ident, expected, limits=self.limits, kept=kept)
                outcomes.append("sealed")
            except FileSetNotFoundError:
                outcomes.append("not_found")
            except Exception as error:  # noqa: BLE001 - the fault of the thread is the result
                outcomes.append(type(error).__name__)

        changer = threading.Thread(target=seal)
        changer.start()
        return changer, outcomes

    def let_go(self, held: _HeldBucket, changer: threading.Thread) -> None:
        held.go.set()
        changer.join(timeout=120)
        self.assertFalse(changer.is_alive(), "the seal did not end")

    def test_a_set_whose_files_are_in_the_bucket_becomes_ready(self):
        who = self.caller("creator")
        ident = self.open_with("a.txt", "b.txt")
        self.put_file(ident, 0, "a.txt")
        self.put_file(ident, 1, "b.txt")
        rows = self.audit_rows()
        sealed = self.service.seal(who, ident, self.expected("a.txt", "b.txt"), limits=self.limits)
        self.assertEqual(
            (sealed.id, sealed.state, sealed.files, sealed.pages, sealed.label),
            (ident, "ready", 2, 1, ""),
        )
        [row, *more] = self.events("file_set.sealed")
        self.assertEqual((more, self.audit_rows() - rows), ([], 1))
        self.assertEqual(
            row[:9],
            (
                "file_set.sealed",
                "succeeded",
                "controller",
                self.users["creator"],
                who.session_id,
                self.lab,
                "file_set",
                str(ident),
                None,
            ),
        )
        self.assertEqual(
            row[9],
            {
                "kept": False,
                "retention_days": 30,
                "kind": "inputs",
                "files": 2,
                "bytes": 2 * len(body_of()),
                "pages": 1,
                "manifest_bytes": len(page_of(0, "a.txt", "b.txt")),
            },
        )
        # The pages and the totals are those of the sealed set.
        self.assertEqual(self.store.get(ident).manifest_sha256, self.expected("a.txt", "b.txt"))

    def test_a_file_that_is_missing_refuses_the_seal(self):
        """The set stays `uploading` and no row is written. The error says how many
        files are wrong and at which place; `missing` gives the rest. The file
        that is missing can be sent again, and the seal is asked again."""
        who = self.caller("creator")
        ident = self.open_with("a.txt", "b.txt", "c.txt")
        self.put_file(ident, 1, "b.txt")
        self.put_file(ident, 2, "c.txt")
        before = self.store.get(ident)
        rows = self.audit_rows()
        with self.assertRaises(FileSetFilesError) as caught:
            self.service.seal(
                who, ident, self.expected("a.txt", "b.txt", "c.txt"), limits=self.limits
            )
        error = caught.exception
        self.assertEqual(
            (error.reason, error.count, error.places, error.start_again),
            ("missing", 1, (0,), False),
        )
        self.assertEqual(
            str(error),
            "1 file of the manifest is not in the file store: at place 0. Send it and ask "
            "for the seal again; the list of the files missing gives the rest.",
        )
        self.assertEqual(
            self.service.missing(who, ident, 0),
            [MissingFile(0, "a.txt", len(body_of("a.txt")), entry_of("a.txt").sha256)],
        )
        self.assertEqual(self.store.get(ident), before)
        self.assertEqual(self.audit_rows(), rows)
        self.put_file(ident, 0, "a.txt")
        self.assertEqual(
            self.service.seal(
                who, ident, self.expected("a.txt", "b.txt", "c.txt"), limits=self.limits
            ).state,
            "ready",
        )

    def test_a_file_of_another_size_says_to_start_a_new_set_and_is_named_before_the_missing(
        self,
    ):
        """A file of another size than its record cannot be sent again over a
        link, so the set cannot be sealed. The error is as for the two other
        cases in which sending again cannot help: it says to delete the set and
        to start a new one, and the Controller logs one warning with the ID of
        the set. With a file missing as well, the error is for the size, so
        that nobody sends a file to a set that cannot be sealed."""
        who = self.caller("creator")
        ident = self.open_with("a.txt", "b.txt")
        self.put_file(ident, 1, "b.txt", b"short")
        before = self.store.get(ident)
        rows = self.audit_rows()
        said = (
            "1 file in the file store has another size than its record: at place 1. "
            "Sending again does not help: delete the file set and start a new one."
        )
        for sent in (False, True):
            with self.subTest(file_missing_sent=sent):
                if sent:
                    self.put_file(ident, 0, "a.txt")
                with (
                    self.assertLogs("nest.file_objects", level="WARNING") as logged,
                    self.assertRaises(FileSetFilesError) as caught,
                ):
                    self.service.seal(
                        who, ident, self.expected("a.txt", "b.txt"), limits=self.limits
                    )
                error = caught.exception
                self.assertEqual(
                    (error.reason, error.count, error.places, error.start_again),
                    ("size", 1, (1,), True),
                )
                self.assertEqual(str(error), said)
                [line] = logged.records
                self.assertEqual(
                    line.getMessage(),
                    f"File set {ident}: the file store does not hold the manifest of the set; "
                    "the set is to be deleted and a new one started",
                )
                self.assertEqual(self.store.get(ident), before)
                self.assertEqual(self.audit_rows(), rows)

    def test_an_object_the_manifest_does_not_list_or_another_page_says_to_start_a_new_set(self):
        """Sending again cannot help in either case: the error says to delete the
        set and to start a new one, and the Controller logs one warning with the
        ID of the set and nothing else."""
        who = self.caller("creator")
        expected = self.expected("a.txt")
        extra = self.open_with("a.txt")
        other = self.open_with("a.txt")
        for ident in (extra, other):
            self.put_file(ident, 0, "a.txt")
        self.put_file(extra, 5, "a.txt")
        self.bucket._store(f"sets/{other}/pages/0-{manifest.page_hash(PAGE)}", b"other bytes")
        before = [self.store.get(ident) for ident in (extra, other)]
        rows = self.audit_rows()
        said = (
            "File set {}: the file store does not hold the manifest of the set; "
            "the set is to be deleted and a new one started"
        )
        for ident, reason, place in ((extra, "unknown", 5), (other, "page", 0)):
            with self.subTest(reason=reason):
                with (
                    self.assertLogs("nest.file_objects", level="WARNING") as logged,
                    self.assertRaises(FileSetFilesError) as caught,
                ):
                    self.service.seal(who, ident, expected, limits=self.limits)
                error = caught.exception
                self.assertEqual(
                    (error.reason, error.places, error.start_again), (reason, (place,), True)
                )
                self.assertIn("delete the file set and start a new one", str(error))
                [line] = logged.records
                self.assertEqual(line.getMessage(), said.format(ident))
        self.assertEqual([self.store.get(ident) for ident in (extra, other)], before)
        self.assertEqual(self.audit_rows(), rows)

    def test_what_the_seal_refuses_before_the_bucket_is_read(self):
        """A set with no page, a wrong hash, a set that takes no seal and a seal
        asked again with another hash or another mark are refused before the
        bucket is read. The bucket refuses every call in this test."""
        who = self.caller("creator")
        empty = self.service.create(who, self.lab, "inputs", limits=self.limits).id
        opened = self.open_with("a.txt")
        deleting = self.open_with("b.txt")
        self.store.request_deletion(deleting)
        sealed = self.open_with("c.txt")
        sealed_hash = self.expected("c.txt")
        self.store.seal(sealed, sealed_hash, retention_days=30)
        sets = (empty, opened, deleting, sealed)
        before = [self.store.get(ident) for ident in sets]
        rows = self.audit_rows()
        self.bucket.refusal = 503
        for ident, expected, error, said in (
            (empty, SEALED, FileSetStateError, "A file set with no page is not sealed"),
            (opened, self.expected("b.txt"), FileSetHashError, "is not the hash of the 1 pages"),
            (
                deleting,
                self.expected("b.txt"),
                FileSetStateError,
                "A file set that is deleting is not sealed",
            ),
            (sealed, self.expected("b.txt"), FileSetStateError, "is sealed already"),
        ):
            with self.subTest(said=said), self.assertRaisesRegex(error, said):
                self.service.seal(who, ident, expected, limits=self.limits)
        with self.assertRaisesRegex(FileSetStateError, "is sealed already"):
            self.service.seal(who, sealed, sealed_hash, limits=self.limits, kept=True)
        self.bucket.refusal = None
        self.assertEqual([self.store.get(ident) for ident in sets], before)
        self.assertEqual(self.audit_rows(), rows)
        self.assertFalse(self.gate_taken(self.service))

    def test_one_without_the_right_is_refused_before_the_bucket_is_read(self):
        """The right is read before the check, so one who knows only the ID of a
        set starts no check. The bucket refuses every call in this test."""
        ident = self.open_with("a.txt")
        rows = self.audit_rows()
        self.bucket.refusal = 503
        for name in ("viewer", "admin", "member"):
            self.assertEqual(self.outcome("seal", self.caller(name), ident), "denied: role")
        for name in ("former", "stranger"):
            self.assertEqual(self.outcome("seal", self.caller(name), ident), "not_found")
        self.assertEqual(self.store.get(ident).state, "uploading")
        self.assertEqual(
            [row[8] for row in self.events("file_set.seal")],
            ["role"] * 3 + ["not_a_member"] * 2,
        )
        self.assertEqual(self.audit_rows() - rows, 5)

    def test_a_bucket_that_refuses_gives_unavailable_and_changes_nothing(self):
        who = self.caller("creator")
        ident = self.open_with("a.txt")
        self.put_file(ident, 0, "a.txt")
        before = self.store.get(ident)
        rows = self.audit_rows()
        self.bucket.refusal = 503
        with self.assertRaises(FileSetStoreUnavailableError) as caught:
            self.service.seal(who, ident, self.expected("a.txt"), limits=self.limits)
        self.assertIn("HTTP 503", str(caught.exception))
        for hidden in ("nest-files-test", "sets/", "http://", "X-Amz"):
            self.assertNotIn(hidden, str(caught.exception))
        self.assertEqual((self.store.get(ident), self.audit_rows()), (before, rows))
        self.assertFalse(self.gate_taken(self.service))
        self.bucket.refusal = None
        sealed = self.service.seal(who, ident, self.expected("a.txt"), limits=self.limits)
        self.assertEqual(sealed.state, "ready")

    def test_a_set_with_no_file_is_sealed_ready(self):
        """One page with no record is a manifest: nothing may be in the bucket."""
        who = self.caller("creator")
        ident = self.open_with()
        expected = manifest.manifest_hash([manifest.page_hash(manifest.page([], 0))])
        sealed = self.service.seal(who, ident, expected, limits=self.limits)
        self.assertEqual((sealed.state, sealed.files), ("ready", 0))
        self.assertEqual(self.objects.listed(str(ident)), {})
        another = self.open_with()
        self.put_file(another, 0, "a.txt")
        with self.assertRaises(FileSetFilesError) as caught:
            self.service.seal(who, another, expected, limits=self.limits)
        self.assertEqual(caught.exception.reason, "unknown")

    def test_a_seal_asked_again_with_the_same_hash_and_mark_answers_the_sealed_set(self):
        """No second check and no second event: the bucket refuses every call after
        the first seal."""
        who = self.caller("creator")
        ident = self.open_with("a.txt")
        self.put_file(ident, 0, "a.txt")
        expected = self.expected("a.txt")
        sealed = self.service.seal(who, ident, expected, limits=self.limits)
        rows = self.audit_rows()
        self.bucket.refusal = 503
        self.assertEqual(self.service.seal(who, ident, expected, limits=self.limits), sealed)
        self.assertEqual(self.audit_rows(), rows)
        # A member who is not the maker, and one who is not a member, are refused
        # before the seal asked again is looked at.
        self.assertEqual(self.outcome("seal", self.caller("member"), ident), "denied: role")
        self.assertEqual(self.outcome("seal", self.caller("former"), ident), "not_found")
        self.assertEqual(self.outcome("seal", self.caller("stranger"), ident), "not_found")

    def test_two_seals_at_the_same_time_one_runs_and_the_other_tries_again_later(self):
        """A second seal finds the gate taken and gets "try again later" at once: no
        row, and its set stays `uploading`. Asked again, it succeeds."""
        who = self.caller("creator")
        service, held = self.held_service()
        first = self.open_with("a.txt")
        second = self.open_with("b.txt")
        self.put_file(first, 0, "a.txt")
        self.put_file(second, 0, "b.txt")
        rows = self.audit_rows()
        changer, outcomes = self.ask_to_seal(service, who, first, self.expected("a.txt"))
        self.assertTrue(held.reading.wait(30))
        with self.assertRaises(FileSetBusyError) as busy:
            service.seal(who, second, self.expected("b.txt"), limits=self.limits)
        self.assertIn("try again later", str(busy.exception))
        self.assertTrue(self.gate_taken(service))
        self.assertEqual((self.store.get(second).state, self.audit_rows()), ("uploading", rows))
        self.let_go(held, changer)
        self.assertEqual(outcomes, ["sealed"])
        self.assertEqual(self.store.get(first).state, "ready")
        sealed = service.seal(who, second, self.expected("b.txt"), limits=self.limits)
        self.assertEqual(sealed.state, "ready")
        self.assertEqual(self.audit_rows() - rows, 2)
        self.assertFalse(self.gate_taken(service))

    def test_a_deletion_asked_while_the_check_runs_refuses_the_seal(self):
        """The ruling asks for this test. The check holds no lock, so the maker can
        ask for the deletion meanwhile; the seal then finds the set no longer
        `uploading` under the locks and is refused, and its event is not written."""
        who = self.caller("creator")
        service, held = self.held_service()
        ident = self.open_with("a.txt")
        self.put_file(ident, 0, "a.txt")
        changer, outcomes = self.ask_to_seal(service, who, ident, self.expected("a.txt"))
        self.assertTrue(held.reading.wait(30))
        asked = service.request_deletion(who, ident)
        self.assertEqual(asked.state, "deleting")
        self.let_go(held, changer)
        self.assertEqual(outcomes, ["FileSetStateError"])
        self.assertEqual(self.store.get(ident).state, "deleting")
        self.assertEqual(self.events("file_set.sealed"), [])
        [row] = self.events("file_set.delete_requested")
        self.assertEqual(row[1], "succeeded")
        self.assertFalse(self.gate_taken(service))

    def test_a_maker_who_leaves_while_the_check_runs_is_refused_under_the_locks(self):
        """The right is decided again under the locks, after the check."""
        who = self.caller("creator")
        service, held = self.held_service()
        ident = self.open_with("a.txt")
        self.put_file(ident, 0, "a.txt")
        changer, outcomes = self.ask_to_seal(service, who, ident, self.expected("a.txt"))
        self.assertTrue(held.reading.wait(30))
        self.projects.remove_member(self.lab, self.users["creator"])
        self.let_go(held, changer)
        self.assertEqual(outcomes, ["not_found"])
        found = self.store.get(ident)
        self.assertEqual((found.state, found.sealed_at), ("uploading", None))
        self.assertEqual(self.events("file_set.sealed"), [])
        [refused, *more] = self.events("file_set.seal")
        self.assertEqual((more, refused[1], refused[8]), ([], "denied", "not_a_member"))

    def test_the_check_runs_on_the_thread_of_the_call_and_frees_the_manifest_before_the_seal(
        self,
    ):
        """The check runs on the thread that serves the call, under the gate. No
        entry of the parsed manifest is alive when the last transaction begins."""
        who = self.caller("creator")
        ident = self.open_with("a.txt", "b.txt")
        for place, path in enumerate(("a.txt", "b.txt")):
            self.put_file(ident, place, path)
        threads: list[int] = []
        entries: list[weakref.ReferenceType] = []
        alive: list[list | None] = []
        parsing = manifest.check_manifest
        sealing = self.service.store.seal

        def parsed(pages):
            threads.append(threading.get_ident())
            counted = parsing(pages)
            entries.extend(weakref.ref(entry) for entry in counted)
            return counted

        def sealed(*args, **kwargs):
            gc.collect()
            alive.append([held() for held in entries])
            return sealing(*args, **kwargs)

        with (
            mock.patch.object(manifest, "check_manifest", parsed),
            mock.patch.object(self.service.store, "seal", sealed),
        ):
            view = self.service.seal(
                who, ident, self.expected("a.txt", "b.txt"), limits=self.limits
            )
        self.assertEqual((view.state, threads), ("ready", [threading.get_ident()]))
        self.assertEqual(len(entries), 2)
        self.assertEqual(alive, [[None, None]])
        self.assertFalse(self.gate_taken(self.service))

    def test_a_maker_who_is_a_viewer_asking_to_keep_is_refused_before_the_bucket_is_read(self):
        """(a) The right to keep is decided in the first read, before the bucket
        is asked for anything: a maker who is a viewer now asks to seal their set
        kept, and is refused with `role`. The bucket fails on any call."""
        own = self.prepared("seal", self.users["late_viewer"])
        who = self.caller("late_viewer")
        before = self.store.get(own)
        rows = self.audit_rows()
        asked = _AskedBucket()
        with (
            mock.patch.object(self.objects, "bucket", asked),
            self.assertRaises(AccessDeniedError) as caught,
        ):
            self.service.seal(who, own, SEALED, limits=self.limits, kept=True)
        self.assertEqual((caught.exception.reason, asked.asked), ("role", []))
        [refused, *more] = [
            row for row in self.events("file_set.keep") if row[3] == self.users["late_viewer"]
        ]
        self.assertEqual((more, refused[1], refused[8]), ([], "denied", "role"))
        self.assertEqual(self.events("file_set.sealed"), [])
        self.assertEqual(self.store.get(own), before)
        self.assertEqual(self.audit_rows() - rows, 1)

    def test_a_maker_who_becomes_a_viewer_while_the_check_runs_is_refused_under_the_locks(self):
        """(b) The right to keep is decided again under the locks, after the
        check: the maker asks to seal their set kept, and is made a viewer while
        the check is held. The seal is refused there: the set is not sealed and
        is not kept."""
        who = self.caller("creator")
        service, held = self.held_service()
        ident = self.open_with("a.txt")
        self.put_file(ident, 0, "a.txt")
        changer, outcomes = self.ask_to_seal(service, who, ident, self.expected("a.txt"), kept=True)
        self.assertTrue(held.reading.wait(30))
        self.projects.set_role(self.lab, self.users["creator"], "viewer")
        self.let_go(held, changer)
        self.assertEqual(outcomes, ["AccessDeniedError"])
        found = self.store.get(ident)
        self.assertEqual((found.state, found.kept, found.sealed_at), ("uploading", False, None))
        self.assertEqual(self.events("file_set.sealed"), [])
        [refused, *more] = [
            row for row in self.events("file_set.keep") if row[3] == self.users["creator"]
        ]
        self.assertEqual((more, refused[1], refused[8]), ([], "denied", "role"))
        self.assertFalse(self.gate_taken(service))

    def test_a_seal_asked_again_while_the_first_ends_answers_the_sealed_set(self):
        """The first seal lets go of the gate before its last transaction. A seal
        asked again meanwhile reads the set `uploading`, passes the check and
        waits for the locks. Under the locks the set is `ready` with the same
        hash and the same mark of keeping: the seal asked again is answered as
        the sealed set, with no change and no event, so there is one
        `file_set.sealed` row. With another mark of keeping it is refused."""
        who = self.caller("creator")
        # A service with a gate of its own, on the bucket that holds nothing:
        # the hold of this test is after the check, not on the read of a page.
        service = FileSetService(
            self.db, objects=FileSetObjects(self.objects.bucket, gate=SealGate())
        )
        checked = service.objects
        assert checked is not None, "the service has the file store on"
        for asked, first_kept, again_kept, answered in (
            ("the same mark", False, False, (["sealed"], ["sealed"])),
            ("the same mark, kept", True, True, (["sealed"], ["sealed"])),
            ("another mark", True, False, (["sealed"], ["FileSetStateError"])),
        ):
            with self.subTest(asked=asked):
                ident = self.open_with("a.txt")
                self.put_file(ident, 0, "a.txt")
                expected = self.expected("a.txt")
                # A hold of its own for each subtest, so that its counts are its own.
                held = _HeldAfterCheck(checked)
                with mock.patch.object(service, "objects", held):
                    first, outcomes = self.ask_to_seal(
                        service, who, ident, expected, kept=first_kept
                    )
                    self.assertTrue(held.waiting(1), "the first seal was not checked")
                    self.assertTrue(first.is_alive())
                    again, others = self.ask_to_seal(service, who, ident, expected, kept=again_kept)
                    self.assertTrue(held.waiting(2), "the seal asked again was not checked")
                    self.assertTrue(again.is_alive())
                    # The first seal goes and ends before the one asked again
                    # goes: the first is the one that seals the set.
                    held.let_go(1)
                    first.join(timeout=120)
                    self.assertFalse(first.is_alive(), "the first seal did not end")
                    held.let_go(2)
                    again.join(timeout=120)
                    self.assertFalse(again.is_alive(), "the seal asked again did not end")
                    self.assertEqual((outcomes, others), answered)
                    sealed = self.store.get(ident)
                    self.assertEqual((sealed.state, sealed.kept), ("ready", first_kept))
                    [row, *more] = [
                        row for row in self.events("file_set.sealed") if row[7] == str(ident)
                    ]
                    self.assertEqual((more, row[9]["kept"]), ([], first_kept))
                    self.assertFalse(self.gate_taken(service))

    def test_a_page_accepted_while_the_check_runs_refuses_the_seal_under_the_locks(self):
        """The check holds no lock, so the maker can send another page meanwhile.
        Under the locks the store makes the hash of all the pages accepted, which
        is no longer the hash the sender expects: the seal is refused, the set
        stays `uploading`, and no event is written."""
        who = self.caller("creator")
        service, held = self.held_service()
        ident = self.open_with("a.txt", "b.txt")
        for place, path in enumerate(("a.txt", "b.txt")):
            self.put_file(ident, place, path)
        expected = self.expected("a.txt", "b.txt")
        changer, outcomes = self.ask_to_seal(service, who, ident, expected)
        self.assertTrue(held.reading.wait(30))
        accepted = self.service.put_page(who, ident, page_of(1, "c.txt"), limits=self.limits)
        self.assertEqual(accepted.state, "uploading")
        self.let_go(held, changer)
        self.assertEqual(outcomes, ["FileSetHashError"])
        found = self.store.get(ident)
        self.assertEqual(
            (found.state, found.sealed_at, found.manifest_sha256), ("uploading", None, None)
        )
        self.assertEqual(self.events("file_set.sealed"), [])


class UploadTests(_Base):
    """The pages of a manifest and the files of a set in the bucket."""

    def listed(self, ident: uuid.UUID) -> list[tuple[str, int]]:
        """Every object under the prefix of the file set, with its size."""
        return self.objects.bucket.list_objects(f"sets/{ident}/")

    def test_a_page_that_is_refused_reaches_neither_the_bucket_nor_the_database(self):
        """The cheap checks run before the bytes go to the bucket: the number
        due, the form, a file over 64 MiB and the limit of the Project."""
        who = self.caller("creator")
        made = self.service.create(who, self.lab, "inputs", limits=self.limits)
        before = self.store.get(made.id)
        rows = self.audit_rows()
        over = manifest.Entry(
            "big.bin",
            manifest.PART_BYTES + 1,
            digest(1),
            manifest.PART_BYTES,
            (digest(2), digest(3)),
        )
        tight = FileLimits(len(PAGE) + len(body_of()) - 1, 30)
        for name, data, limits, error, said in (
            (
                "another number",
                page_of(1, FILE),
                self.limits,
                FileSetStateError,
                "comes where page 0 is due",
            ),
            (
                "not in the exact form",
                manifest.page([], 0) + b" ",
                self.limits,
                manifest.InvalidManifest,
                "not in the exact form",
            ),
            (
                "a file over 64 MiB",
                manifest.page([entry_of(), over], 0),
                self.limits,
                FileSetTooLargeError,
                "larger files come later",
            ),
            ("over the limit of the Project", PAGE, tight, FileSetLimitError, "limit"),
        ):
            with self.subTest(page=name):
                with self.assertRaisesRegex(error, said):
                    self.service.put_page(who, made.id, data, limits=limits)
                self.assertEqual(self.listed(made.id), [])
                self.assertEqual(self.store.get(made.id), before)
        self.assertEqual(self.audit_rows(), rows)

    def test_a_page_is_written_to_the_bucket_and_its_row_is_accepted_after(self):
        who = self.caller("creator")
        made = self.service.create(who, self.lab, "inputs", limits=self.limits)
        rows = self.audit_rows()
        seen = self.service.put_page(who, made.id, PAGE, limits=self.limits)
        sha256 = manifest.page_hash(PAGE)
        self.assertEqual(self.listed(made.id), [(f"sets/{made.id}/pages/0-{sha256}", len(PAGE))])
        [page] = self.store.pages(made.id)
        self.assertEqual(
            (page.number, page.sha256, page.files, page.bytes, page.size),
            (0, sha256, 1, len(body_of()), len(PAGE)),
        )
        self.assertEqual(
            (seen.pages, seen.files, seen.bytes, seen.manifest_bytes),
            (1, 1, len(body_of()), len(PAGE)),
        )
        # The same bytes again: nothing is written to the bucket a second time,
        # and the page is refused as one that is not due.
        with self.assertRaisesRegex(FileSetStateError, "comes where page 1 is due"):
            self.service.put_page(who, made.id, PAGE, limits=self.limits)
        self.assertEqual(self.listed(made.id), [(f"sets/{made.id}/pages/0-{sha256}", len(PAGE))])
        self.assertEqual(len(self.store.pages(made.id)), 1)
        self.assertEqual(self.audit_rows(), rows, "a page accepted writes no row")

    def test_a_failure_of_the_bucket_changes_nothing_and_its_text_tells_no_key(self):
        """The bucket refuses or cannot be reached: the caller gets "unavailable,
        try again", its text holds no bucket name, key or link, nothing changes in
        the database and no row is written."""
        who = self.caller("creator")
        fresh = self.service.create(who, self.lab, "inputs", limits=self.limits)
        with_page = self.prepared("links", self.users["creator"])
        before = (self.store.get(fresh.id), self.store.get(with_page))
        rows = self.audit_rows()
        acts = (
            ("a page", lambda: self.service.put_page(who, fresh.id, PAGE, limits=self.limits)),
            ("upload links", lambda: self.service.upload_links(who, with_page, 0)),
            ("the files missing", lambda: self.service.missing(who, with_page, 0)),
        )
        for status in (503, 403):
            self.bucket.refusal = status
            for act, call in acts:
                with self.subTest(act=act, status=status):
                    with self.assertRaises(FileSetStoreUnavailableError) as caught:
                        call()
                    text = str(caught.exception)
                    self.assertIn(f"HTTP {status}", text)
                    for hidden in (
                        "nest-files-test",
                        "sets/",
                        "http://",
                        "X-Amz",
                        str(who.user_id),
                    ):
                        self.assertNotIn(hidden, text)
            # The bucket answers again: a listing is asked below.
            self.bucket.refusal = None
            self.assertEqual(self.listed(fresh.id), [])
            self.assertEqual((self.store.get(fresh.id), self.store.get(with_page)), before)
        self.assertEqual(self.audit_rows(), rows)
        self.bucket.refusal = None
        self.assertEqual(len(self.service.upload_links(who, with_page, 0)), 1)
        # Asking for upload links marks activity, so the rows are read again here:
        # only the acts with the file store off are compared with this reading.
        after_links = (self.store.get(fresh.id), self.store.get(with_page))
        # A Controller with the file store off gives no bucket to the service.
        off = FileSetService(self.db)
        for act, call in (
            ("a page", lambda: off.put_page(who, fresh.id, PAGE, limits=self.limits)),
            ("upload links", lambda: off.upload_links(who, with_page, 0)),
            ("the files missing", lambda: off.missing(who, with_page, 0)),
        ):
            with (
                self.subTest(act=act, off=True),
                self.assertRaisesRegex(
                    FileSetStoreUnavailableError, "no file store is set for this Controller"
                ),
            ):
                call()
        self.assertEqual((self.store.get(fresh.id), self.store.get(with_page)), after_links)

    def test_upload_links_mark_activity_and_asking_what_is_missing_does_not(self):
        """One link by record of the page, signed for its file. A file sent through
        its link is no longer missing; asking which files are missing moves no time."""
        who = self.caller("creator")
        made = self.prepared("links", self.users["creator"])
        before = self.store.get(made)
        time.sleep(0.002)
        [link] = self.service.upload_links(who, made, 0)
        touched = self.store.get(made)
        self.assertGreater(touched.last_activity_at, before.last_activity_at)
        for field in ("state", "files", "bytes", "pages", "manifest_bytes", "label", "sealed_at"):
            self.assertEqual(getattr(touched, field), getattr(before, field), field)
        self.assertEqual(
            (link.place, link.path, link.size, link.sha256),
            (0, FILE, len(body_of()), entry_of().sha256),
        )
        self.assertEqual(
            self.service.missing(who, made, 0),
            [MissingFile(0, FILE, len(body_of()), entry_of().sha256)],
        )
        self.assertEqual(self.store.get(made), touched, "asking is not activity")
        self.bucket.put(f"sets/{made}/files/000000", b"short")
        self.assertEqual(
            self.service.missing(who, made, 0),
            [MissingFile(0, FILE, len(body_of()), entry_of().sha256)],
            "a file of another size than its record is missing too",
        )
        # The link lets no object be replaced: the object of another size goes
        # first, and the store finds nothing at the place when the file arrives.
        self.objects.bucket.remove([f"sets/{made}/files/000000"])
        request = urllib.request.Request(
            link.url, data=body_of(), headers=link.headers, method="PUT"
        )
        with urllib.request.urlopen(request, timeout=30) as answer:
            self.assertEqual(answer.status, 200)
        self.assertEqual(self.service.missing(who, made, 0), [])
        self.assertEqual(self.store.get(made), touched)

    def test_what_is_missing_lists_the_range_of_its_page_only(self):
        """The store is asked for the keys from the first place of the page asked
        for, and the answer holds the places of that page only."""
        who = self.caller("creator")
        made = self.prepared("links", self.users["creator"])
        self.service.put_page(who, made, page_of(1, "b.txt", "c.txt"), limits=self.limits)
        self.bucket.put(f"sets/{made}/files/000002", body_of("c.txt"))
        self.bucket.put(f"sets/{made}/files/000003", b"an object no page lists yet")
        prefix = f"sets/{made}/files/"
        record = entry_of("b.txt")
        self.bucket.listings.clear()
        self.assertEqual(
            self.service.missing(who, made, 1),
            [MissingFile(1, record.path, record.size, record.sha256)],
        )
        self.assertEqual(self.bucket.listings, [(prefix, f"{prefix}000000")])
        self.bucket.listings.clear()
        self.assertEqual(
            self.service.missing(who, made, 0),
            [MissingFile(0, FILE, len(body_of()), entry_of().sha256)],
        )
        self.assertEqual(self.bucket.listings, [(prefix, "")])

    def test_the_time_of_activity_is_read_after_the_last_link_is_signed(self):
        """The time is that of the clock of the database when it is written, with
        the row of the set still locked, and not that of the start of the
        transaction: a signing that takes time ends after that start."""
        who = self.caller("creator")
        made = self.prepared("links", self.users["creator"])
        signed, signing = self.signing(delay=0.02)
        with signing:
            self.service.upload_links(who, made, 0)
        touched = self.store.get(made)
        self.assertEqual(len(signed), 1)
        self.assertGreaterEqual(touched.last_activity_at, signed[0])
        self.assertGreaterEqual(touched.updated_at, touched.last_activity_at)

    def test_no_upload_link_and_no_list_of_missing_files_for_a_set_that_is_not_uploading(self):
        who = self.caller("creator")
        ready = self.prepared("links", self.users["creator"])
        sealed = manifest.manifest_hash([manifest.page_hash(PAGE)])
        self.store.seal(ready, sealed, retention_days=30)
        before = self.store.get(ready)
        for act in (
            lambda: self.service.upload_links(who, ready, 0),
            lambda: self.service.missing(who, ready, 0),
        ):
            with self.assertRaisesRegex(FileSetStateError, "ready is given no upload link"):
                act()
        self.assertEqual(self.store.get(ready), before)
        self.assertEqual(self.objects.listed(str(ready)), {})
        # A page that was not accepted gives no link and no list.
        empty = self.prepared("see", self.users["creator"])
        rows = self.audit_rows()
        before_empty = self.store.get(empty)
        for act in (
            lambda: self.service.upload_links(who, empty, 0),
            lambda: self.service.missing(who, empty, 7),
        ):
            with self.assertRaisesRegex(FileSetStateError, "was not accepted"):
                act()
        self.assertEqual(self.store.get(empty), before_empty)
        self.assertEqual(self.audit_rows(), rows)

    def test_a_set_that_is_not_uploading_is_refused_before_the_store_is_asked(self):
        """A set that is `ready` and one that is `failed`: both acts refuse it
        in their first transaction, and the bucket is asked for nothing. The
        stand-in of the bucket fails the test on any call. The row of the set
        and the rows of the audit log do not change."""
        who = self.caller("creator")
        ready = self.prepared("listed", self.users["creator"])
        # A set of artifacts fails on its second page: the limit leaves room
        # for the first only.
        limits = FileLimits(self.store.held_bytes(self.lab) + 950, 30)
        failed = self.store.create(self.lab, self.users["creator"], "artifacts", limits=limits).id
        self.store.start_collection(failed)
        self.store.accept_page(failed, 0, digest(0), files=1, bytes=900, size=50, limits=limits)
        refused = self.store.accept_page(
            failed, 1, digest(1), files=1, bytes=80, size=1, limits=limits
        )
        self.assertEqual((refused.state, refused.failure), ("failed", "limit"))
        rows = self.audit_rows()
        acts = (
            ("the links of an upload", lambda ident: self.service.upload_links(who, ident, 0)),
            ("the files missing", lambda ident: self.service.missing(who, ident, 0)),
        )
        silent = _AskedBucket()
        with mock.patch.object(self.objects, "bucket", silent):
            for state, ident in (("ready", ready), ("failed", failed)):
                before = self.store.get(ident)
                for act, call in acts:
                    with (
                        self.subTest(state=state, act=act),
                        self.assertRaisesRegex(
                            FileSetStateError, f"A file set that is {state} is given no upload link"
                        ),
                    ):
                        call(ident)
                self.assertEqual(self.store.get(ident), before)
        self.assertEqual(silent.asked, [])
        self.assertEqual(self.audit_rows(), rows)

    def test_a_page_sent_again_after_its_bytes_were_written_is_accepted(self):
        """The bytes of a page reached the store, and its row was not accepted:
        the caller sends the page again. Nothing is written to the store twice,
        and the row of the page is accepted then."""
        who = self.caller("creator")
        made = self.service.create(who, self.lab, "inputs", limits=self.limits)
        assert self.objects.put_page(str(made.id), 0, PAGE) is True
        seen = self.service.put_page(who, made.id, PAGE, limits=self.limits)
        self.assertEqual((seen.pages, seen.files), (1, 1))
        sha256 = manifest.page_hash(PAGE)
        self.assertEqual(self.listed(made.id), [(f"sets/{made.id}/pages/0-{sha256}", len(PAGE))])
        self.assertEqual(len(self.store.pages(made.id)), 1)

    def test_no_transaction_is_open_while_the_store_holds_its_answer_back(self):
        """While the stand-in holds back the page that is read, or the listing of
        the objects, no transaction of the act is open: another connection sees
        none in `pg_stat_activity`."""
        who = self.caller("creator")
        made = self.prepared("links", self.users["creator"])
        open_now = (
            "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
            "AND state IN ('idle in transaction', 'idle in transaction (aborted)') "
            "AND pid <> pg_backend_pid()"
        )
        acts = (
            (
                "the links of an upload, reading the page",
                "get",
                lambda: self.service.upload_links(who, made, 0),
            ),
            (
                "the files missing, reading the page",
                "get",
                lambda: self.service.missing(who, made, 0),
            ),
            (
                "the files missing, listing the objects",
                "list_objects",
                lambda: self.service.missing(who, made, 0),
            ),
        )
        for act, held_back, call in acts:
            with self.subTest(act=act):
                held = _HeldAnswers(self.objects.bucket, held_back)
                outcomes: list[str] = []

                def ask(call=call, outcomes=outcomes) -> None:
                    try:
                        call()
                        outcomes.append("answered")
                    except Exception as error:  # noqa: BLE001 - the fault of the thread is the result
                        outcomes.append(f"error: {type(error).__name__}: {error}")

                with mock.patch.object(self.objects, "bucket", held):
                    changer = threading.Thread(target=ask)
                    changer.start()
                    try:
                        self.assertTrue(held.asking.wait(30), "the store was not asked")
                        opened = self.conn.execute(open_now).fetchone()[0]
                        self.assertEqual(opened, 0)
                    finally:
                        # An answer held back would keep the act waiting after a failed check.
                        held.go.set()
                        changer.join(timeout=120)
                self.assertEqual(outcomes, ["answered"])


class _HeldAnswers:
    """The bucket of a test, where one call waits until the test lets it go."""

    def __init__(self, real: FileBucketClient, held_back: str):
        self.real = real
        self.held_back = held_back
        self.asking = threading.Event()
        self.go = threading.Event()

    def get(self, key: str) -> bytes:
        return cast(bytes, self._held("get", key))

    def list_objects(self, prefix: str, **bounds: str | None) -> list[tuple[str, int]]:
        """The listing takes its two bounds as the client does and gives them on."""
        return cast(list[tuple[str, int]], self._held("list_objects", prefix, **bounds))

    def _held(self, call: str, argument: str, **bounds: str | None) -> object:
        if call == self.held_back:
            self.asking.set()
            assert self.go.wait(30)
        return getattr(self.real, call)(argument, **bounds)

    def __getattr__(self, name: str):
        return getattr(self.real, name)


class _AskedBucket:
    """The bucket of a test for an act that must not ask the store. Any call
    fails the test, and its name is kept in `asked`."""

    def __init__(self):
        self.asked: list[str] = []

    def __getattr__(self, name: str) -> Any:
        def asked(*args: Any, **options: Any) -> None:
            self.asked.append(name)
            raise AssertionError(f"the store was asked: {name}")

        return asked
