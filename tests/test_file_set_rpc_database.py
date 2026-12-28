"""The six calls on file sets of the protocol (#527, part 4b), served as the Controller
serves them.

The tests need a PostgreSQL server and run in CI. Each call goes to a real gRPC server
of the test, which serves the real `ExecutionService` with session authentication, the
real `FileSetService` on the database and the stand-in of the bucket on the loopback
address; no real store, bucket or cluster is reached. Each test reads what the caller
gets and what the row of the audit log says: the event, the outcome, the actor, the
Project and the resource.
"""

import json
import secrets
import urllib.request
from concurrent import futures
from datetime import UTC, datetime, timedelta
from typing import cast

import grpc
from file_store_standin import FileStore
from postgres_fixture import PostgresTestCase, connect
from test_file_set_access import FILE, LABEL, PAGE, SEALED, body_of, entry_of

from nest import manifest
from nest.authz import AllowedProjects, ExecutionAccess, FileSetService
from nest.config import load_database_config
from nest.controller import ExecutionService
from nest.db import (
    Database,
    FileLimits,
    FileSetStore,
    IdentityStore,
    ProjectStore,
    SessionStore,
    hash_token,
    upgrade,
)
from nest.errors import ERROR_KIND_METADATA
from nest.file_objects import FileSetObjects
from nest.file_set_rpc import (
    COUNT_METADATA,
    PLACES_METADATA,
    START_AGAIN_METADATA,
    FileSetRpc,
)
from nest.files import FileBucketClient
from nest.proto import execution_pb2, execution_pb2_grpc


class _Base(PostgresTestCase):
    """The server of the test for the file sets of one Project. The User who makes the
    file sets, a second member and a stranger each call from a CLI session."""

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
        self.identities = IdentityStore(self.db)
        self.maker, self.member, self.stranger = (
            self.identities.create_user(display_name=name).id for name in ("maker", "member", "out")
        )
        self.projects = ProjectStore(self.db)
        self.lab = self.projects.create_project("lab", created_by_user_id=self.maker).id
        self.projects.add_member(self.lab, self.member, "member")
        self.sessions = SessionStore(self.db)
        self.store = FileSetStore(self.db)
        self.session_ids: dict = {}
        self._serve()

    def _serve(self):
        """The stand-in of the bucket, the real service on the database, and the server
        of the test with session authentication."""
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
        self.limits = FileLimits(1_000_000, 30)
        controller = ExecutionService(
            access=ExecutionAccess(self.db, AllowedProjects([str(self.lab)])),
            file_sets=FileSetRpc(FileSetService(self.db, objects=self.objects), self.limits),
        )
        server = grpc.server(futures.ThreadPoolExecutor(max_workers=4))
        execution_pb2_grpc.add_ExecutionServiceServicer_to_server(controller, server)
        port = server.add_insecure_port("127.0.0.1:0")
        server.start()
        self.addCleanup(server.stop, None)
        channel = grpc.insecure_channel(f"127.0.0.1:{port}")
        self.addCleanup(channel.close)
        self.stub = execution_pb2_grpc.ExecutionServiceStub(channel)
        self.token_maker = self.token(self.maker)

    def token(self, user_id) -> str:
        """A token of a new CLI session of `user_id`, which has both scopes: `jobs:run`
        for the acts on a file set and `projects:read` to see one. The ID of the session
        is kept: a row of the audit log names it."""
        session = self.identities.create_session(
            user_id,
            kind="cli",
            token_hash=hash_token(secrets.token_urlsafe()),
            expires_at=datetime.now(UTC) + timedelta(hours=1),
            scope="jobs:run projects:read",
        )
        token = secrets.token_urlsafe(32)
        self.sessions.issue_access_token(session.id, token_hash=hash_token(token), ttl_seconds=600)
        self.session_ids[user_id] = session.id
        return token

    def call(self, name: str, request, *, token: str | None = None):
        """Calls `name` on the server as the User of `token`, or as the maker of the
        file sets, and answers what the caller got."""
        return getattr(self.stub, name)(
            request, timeout=30, metadata=self.metadata(token or self.token_maker)
        )

    def refused(self, name: str, request, *, token: str | None = None) -> grpc.Call:
        """The call refused: its status, its details and its trailing metadata."""
        with self.assertRaises(grpc.RpcError) as caught:
            self.call(name, request, token=token)
        return cast(grpc.Call, caught.exception)

    def metadata(self, token: str) -> list[tuple[str, str]]:
        return [("authorization", f"Bearer {token}"), ("x-nest-project-id", str(self.lab))]

    def events(self, event: str | None = None) -> list[tuple]:
        """The rows of the audit log, oldest first: the event, the outcome, the
        interface, the actor, the session, the Project, the type and the ID of the
        resource, the reason, then the details."""
        where, params = (" WHERE event = %s", (event,)) if event else ("", ())
        return self.conn.execute(
            "SELECT event, outcome, interface, actor_user_id, session_id, project_id, "
            "resource_type, resource_id, reason, details FROM security_audit_events"
            + where
            + " ORDER BY id",
            params,
        ).fetchall()

    def create(self):
        """The maker makes a file set of inputs with a label through the call."""
        request = execution_pb2.CreateFileSetRequest(kind="inputs", label=LABEL)
        return self.call("CreateFileSet", request)

    def send_page(self, ident: str) -> None:
        """The maker sends the first page of the manifest through the call."""
        self.call(
            "PutFileSetPage", execution_pb2.PutFileSetPageRequest(file_set_id=ident, data=PAGE)
        )


class CallsTests(_Base):
    def test_create_answers_the_file_set_made_and_records_its_making(self):
        answer = self.create()
        self.assertEqual(
            (answer.project_id, answer.kind, answer.state, answer.label),
            (str(self.lab), "inputs", "uploading", LABEL),
        )
        self.assertEqual(
            (answer.files, answer.bytes, answer.pages, answer.manifest_bytes), (0, 0, 0, 0)
        )
        stored = self.store.get(answer.file_set_id)
        self.assertEqual(
            (stored.created_by_user_id, answer.created_at),
            (self.maker, stored.created_at.isoformat()),
        )
        # The act is recorded in its own transaction: the row says `database`.
        [row, *more] = self.events("file_set.created")
        self.assertEqual(more, [])
        self.assertEqual(
            row[:9],
            (
                "file_set.created",
                "succeeded",
                "database",
                self.maker,
                self.session_ids[self.maker],
                self.lab,
                "file_set",
                answer.file_set_id,
                None,
            ),
        )
        self.assertEqual(row[9]["kind"], "inputs")
        self.assertNotIn(LABEL, json.dumps(row[9]))

    def test_create_for_one_who_is_not_a_member_makes_nothing_and_records_the_refusal(self):
        error = self.refused(
            "CreateFileSet",
            execution_pb2.CreateFileSetRequest(kind="inputs"),
            token=self.token(self.stranger),
        )
        self.assertEqual(error.code(), grpc.StatusCode.NOT_FOUND)
        self.assertEqual(dict(error.trailing_metadata() or ()), {ERROR_KIND_METADATA: "not_found"})
        [row, *more] = self.events("file_set.create")
        self.assertEqual(more, [])
        # The refusal is written from the call: its row says `grpc`, names the actor
        # and the Project, and no resource.
        self.assertEqual(
            row[:9],
            (
                "file_set.create",
                "denied",
                "grpc",
                self.stranger,
                self.session_ids[self.stranger],
                self.lab,
                None,
                None,
                "not_a_member",
            ),
        )
        self.assertEqual(self.events("file_set.created"), [])

    def test_get_answers_a_file_set_as_its_caller_may_see_it_and_records_nothing(self):
        made = self.create()
        before = len(self.events())
        request = execution_pb2.GetFileSetRequest(file_set_id=made.file_set_id)
        self.assertEqual(self.call("GetFileSet", request), made)
        # A member who is not the maker sees the same file set, without its label.
        answer = self.call("GetFileSet", request, token=self.token(self.member))
        unlabeled = execution_pb2.FileSet()
        unlabeled.CopyFrom(made)
        unlabeled.ClearField("label")
        self.assertEqual(answer, unlabeled)
        self.assertEqual(len(self.events()), before)

    def test_put_file_set_page_answers_the_set_with_its_page_and_records_nothing(self):
        ident = self.create().file_set_id
        before = len(self.events())
        request = execution_pb2.PutFileSetPageRequest(file_set_id=ident, data=PAGE)
        answer = self.call("PutFileSetPage", request)
        self.assertEqual(
            (answer.file_set_id, answer.state, answer.files, answer.pages),
            (ident, "uploading", 1, 1),
        )
        self.assertEqual(
            (answer.bytes, answer.manifest_bytes, answer.label), (len(body_of()), len(PAGE), LABEL)
        )
        self.assertEqual(len(self.events()), before)
        # The page is in the bucket as the store took its hash; no file is there yet.
        self.assertEqual(self.objects.page(ident, 0, manifest.page_hash(PAGE)), PAGE)
        self.assertEqual(self.objects.listed(ident), {})
        self.assertEqual(self.store.get(ident).state, "uploading")

    def test_get_file_set_upload_links_answers_the_links_of_a_page_and_records_them(self):
        ident = self.create().file_set_id
        self.send_page(ident)
        before = len(self.events())
        request = execution_pb2.GetFileSetUploadLinksRequest(file_set_id=ident, number=0)
        answer = self.call("GetFileSetUploadLinks", request)
        [link, *more] = answer.links
        self.assertEqual(more, [])
        self.assertEqual(
            (link.place, link.path, link.size, link.sha256),
            (0, FILE, len(body_of()), entry_of().sha256),
        )
        self.assertTrue(link.url and link.headers)
        self.assertFalse(answer.HasField("next_after"))
        [row, *more] = self.events()[before:]
        self.assertEqual(more, [])
        self.assertEqual(
            row[:9],
            (
                "file_set.links.issued",
                "succeeded",
                "database",
                self.maker,
                self.session_ids[self.maker],
                self.lab,
                "file_set",
                ident,
                None,
            ),
        )
        # Counts only: no link and no path is written.
        self.assertEqual(
            {key: row[9][key] for key in ("direction", "page", "links", "bytes")},
            {"direction": "upload", "page": 0, "links": 1, "bytes": len(body_of())},
        )
        self.assertNotIn(FILE, json.dumps(row[9]))

    def test_get_file_set_missing_files_answers_the_files_not_sent_and_records_nothing(self):
        ident = self.create().file_set_id
        self.send_page(ident)
        before = len(self.events())
        request = execution_pb2.GetFileSetMissingFilesRequest(file_set_id=ident, number=0)
        answer = self.call("GetFileSetMissingFiles", request)
        [record, *more] = answer.files
        self.assertEqual(more, [])
        self.assertEqual(
            (record.place, record.path, record.size, record.sha256),
            (0, FILE, len(body_of()), entry_of().sha256),
        )
        self.assertEqual(len(self.events()), before)
        # The file sent by its link is then in the store with the size of its record:
        # the answer names no file. Asking for the link is the one act recorded.
        links = self.call(
            "GetFileSetUploadLinks", execution_pb2.GetFileSetUploadLinksRequest(file_set_id=ident)
        )
        sent = urllib.request.Request(
            links.links[0].url, data=body_of(), headers=dict(links.links[0].headers), method="PUT"
        )
        with urllib.request.urlopen(sent, timeout=30) as got:
            self.assertEqual(got.status, 200)
        self.assertEqual(self.objects.listed(ident), {0: len(body_of())})
        self.assertEqual(len(self.call("GetFileSetMissingFiles", request).files), 0)
        self.assertEqual([row[0] for row in self.events()[before:]], ["file_set.links.issued"])

    def test_seal_file_set_answers_the_sealed_set_and_records_the_seal(self):
        ident = self.create().file_set_id
        self.send_page(ident)
        self.bucket.put(f"sets/{ident}/files/0", body_of())
        before = len(self.events())
        request = execution_pb2.SealFileSetRequest(
            file_set_id=ident, manifest_sha256=SEALED, kept=True
        )
        answer = self.call("SealFileSet", request)
        self.assertEqual(
            (answer.file_set_id, answer.state, answer.files, answer.pages),
            (ident, "ready", 1, 1),
        )
        self.assertEqual(
            (answer.bytes, answer.manifest_bytes, answer.label), (len(body_of()), len(PAGE), LABEL)
        )
        self.assertEqual((self.store.get(ident).state, self.store.get(ident).kept), ("ready", True))
        [row, *more] = self.events()[before:]
        self.assertEqual(more, [])
        self.assertEqual(
            row[:9],
            (
                "file_set.sealed",
                "succeeded",
                "database",
                self.maker,
                self.session_ids[self.maker],
                self.lab,
                "file_set",
                ident,
                None,
            ),
        )
        self.assertEqual(
            {key: row[9][key] for key in ("kept", "retention_days")},
            {"kept": True, "retention_days": 30},
        )
        self.assertNotIn(FILE, json.dumps(row[9]))
        # The same seal asked again answers the sealed set and writes no second event.
        self.assertEqual(self.call("SealFileSet", request), answer)
        self.assertEqual(len(self.events()), before + 1)

    def test_a_seal_whose_file_is_not_in_the_store_names_it_in_the_trailers(self):
        ident = self.create().file_set_id
        self.send_page(ident)
        before = len(self.events())
        request = execution_pb2.SealFileSetRequest(file_set_id=ident, manifest_sha256=SEALED)
        error = self.refused("SealFileSet", request)
        self.assertEqual(error.code(), grpc.StatusCode.FAILED_PRECONDITION)
        trailers = dict(error.trailing_metadata() or ())
        self.assertEqual(
            {
                key: trailers.get(key)
                for key in (
                    ERROR_KIND_METADATA,
                    PLACES_METADATA,
                    COUNT_METADATA,
                    START_AGAIN_METADATA,
                )
            },
            {
                ERROR_KIND_METADATA: "missing",
                PLACES_METADATA: "0",
                COUNT_METADATA: "1",
                START_AGAIN_METADATA: "false",
            },
        )
        # A seal that was refused changes nothing and writes no row.
        self.assertEqual(self.events()[before:], [])
        self.assertEqual(self.store.get(ident).state, "uploading")
