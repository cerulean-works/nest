"""The calls on file sets of the protocol (#527, parts 4b-1a and 4b-1b), served as the
Controller serves them.

The tests need a PostgreSQL server and run in CI. Each call goes to a real gRPC server
of the test, which serves the real `ExecutionService` with session authentication, the
real `FileSetService` on the database and the stand-in of the bucket on the loopback
address, behind the guard of the Controller; no real store, bucket or cluster is
reached. Each test reads what the caller gets and what the row of the audit log
says: the event, the outcome, where the call came from, the actor, the Project and
the resource.
"""

import json
import logging
import os
import secrets
import tempfile
import unittest.mock
import urllib.request
from concurrent import futures
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest import mock

import grpc
import psycopg
from file_store_standin import FileStore
from postgres_fixture import PostgresTestCase, connect
from psycopg.pq import TransactionStatus
from test_file_set_access import (
    FILE,
    LABEL,
    PAGE,
    SEALED,
    _AskedBucket,
    body_of,
    digest,
    entry_of,
    page_of,
)

import nest
from nest import client, file_set_calls, file_set_rpc, file_transfer, manifest
from nest.audit import AuditLog
from nest.authz import AllowedProjects, ExecutionAccess, FileSetService, Principal
from nest.config import DEFAULT_GRPC_MAX_MESSAGE_BYTES, load_database_config
from nest.controller import ExecutionService
from nest.db import (
    Database,
    FileLimits,
    FileSetStore,
    IdentityStore,
    Page,
    ProjectStore,
    SessionStore,
    hash_token,
    upgrade,
)
from nest.errors import ERROR_KIND_METADATA
from nest.file_objects import FileSetObjects
from nest.file_set_calls import FileLink
from nest.file_set_rpc import (
    COUNT_METADATA,
    FAILED_MESSAGE,
    PLACES_METADATA,
    START_AGAIN_METADATA,
    FileSetRpc,
)
from nest.files import FileBucketClient
from nest.proto import execution_pb2, execution_pb2_grpc
from nest.rpc_guard import RpcGuard, RpcPolicy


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
        self.folder = tempfile.TemporaryDirectory()
        """The folder a send of the SDK reads in a test."""
        self.addCleanup(self.folder.cleanup)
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
        # The service the calls reach is kept: a test stands in for one of its acts.
        self.service = FileSetService(self.db, objects=self.objects)
        self.stub = self.serve(FileSetRpc(self.service, self.limits))
        self.token_maker = self.token(self.maker)

    def serve(self, file_sets) -> execution_pb2_grpc.ExecutionServiceStub:
        """A server of the test on a port of its own, with `file_sets` as its calls on
        file sets, with session authentication. Answers a stub that reaches it."""
        controller = ExecutionService(
            access=ExecutionAccess(self.db, AllowedProjects([str(self.lab)])),
            file_sets=file_sets,
        )
        server = grpc.server(
            futures.ThreadPoolExecutor(max_workers=4), interceptors=[RpcGuard(RpcPolicy())]
        )
        execution_pb2_grpc.add_ExecutionServiceServicer_to_server(controller, server)
        port = server.add_insecure_port("127.0.0.1:0")
        # The SDK of a test reaches this server: it reads the port.
        self.port = port
        server.start()
        self.addCleanup(server.stop, None)
        channel = grpc.insecure_channel(f"127.0.0.1:{port}")
        self.addCleanup(channel.close)
        return execution_pb2_grpc.ExecutionServiceStub(channel)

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

    def call(self, name: str, request, *, token: str | None = None, request_id: str | None = None):
        """Calls `name` on the server as the User of `token`, or as the maker of the
        file sets, with `request_id` as the ID of its request when one is given, and
        answers what the caller got."""
        metadata = self.metadata(token or self.token_maker)
        if request_id is not None:
            metadata.append(("x-nest-request-id", request_id))
        return getattr(self.stub, name)(request, timeout=30, metadata=metadata)

    def refused(
        self, name: str, request, *, token: str | None = None, request_id: str | None = None
    ) -> grpc.Call:
        """The call refused: its status, its details and its trailing metadata."""
        with self.assertRaises(grpc.RpcError) as caught:
            self.call(name, request, token=token, request_id=request_id)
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


class _SeesTheRow(logging.Handler):
    """A listener on the logger of the audit. When a line is written it reads, from
    a connection of its own, how many rows of the event can be read by then."""

    def __init__(self, conn):
        super().__init__()
        self.conn = conn
        self.rows_when_logged: list[int] = []

    def emit(self, record):
        if record.getMessage().startswith("Audit "):
            [found] = self.conn.execute(
                "SELECT count(*) FROM security_audit_events WHERE event = 'file_set.links.issued'"
            ).fetchone()
            self.rows_when_logged.append(found)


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
        # The row says where the call came from, with the ID of its request and the
        # address of the client.
        [row, *more] = self.events("file_set.created")
        self.assertEqual(more, [])
        self.assertEqual(
            row[:9],
            (
                "file_set.created",
                "succeeded",
                "grpc",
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
        token = self.token(self.member)
        before = len(self.events())
        request = execution_pb2.GetFileSetRequest(file_set_id=made.file_set_id)
        self.assertEqual(self.call("GetFileSet", request), made)
        # A member who is not the maker sees the same file set, without its label.
        answer = self.call("GetFileSet", request, token=token)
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
                "grpc",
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

    def test_a_page_half_sent_is_taken_up_with_a_link_for_each_file_and_a_412(self):
        """A page of two files is half sent: the store has the first, and the
        service lists the second alone as missing while the links answer names
        both, as the service does. The folder is then sent by `nest.send_files`
        with the ID of that set, against the real service. Another sender puts
        the second file in the store after the service said it was missing, so
        the one upload the SDK makes is answered 412 and counts as sent: the
        store is not changed by it. The first file is not sent again, and the
        set is sealed."""
        ident = self.create().file_set_id
        other = "b.txt"
        data = page_of(0, FILE, other)
        for path in (FILE, other):
            (Path(self.folder.name) / path).write_bytes(body_of(path))
        self.call(
            "PutFileSetPage", execution_pb2.PutFileSetPageRequest(file_set_id=ident, data=data)
        )
        self.bucket.put(f"sets/{ident}/files/000000", body_of())

        asked = execution_pb2.GetFileSetMissingFilesRequest(file_set_id=ident, number=0)
        self.assertEqual(
            [record.place for record in self.call("GetFileSetMissingFiles", asked).files], [1]
        )
        asked = execution_pb2.GetFileSetUploadLinksRequest(file_set_id=ident)
        links = [FileLink._read(link) for link in self.call("GetFileSetUploadLinks", asked).links]
        self.assertEqual([link.place for link in links], [0, 1])
        listings = len(self.events())

        real = file_set_calls.missing

        def late(act, ident, number):
            answer = real(act, ident, number)
            # Another sender puts the second file in the store after the
            # service said it was missing.
            self.bucket.put(f"sets/{ident}/files/000001", body_of(other))
            return answer

        with self.sdk_of(self.maker), mock.patch.object(file_set_calls, "missing", late):
            sent = nest.send_files(Path(self.folder.name), file_set_id=ident)

        self.assertEqual((sent.file_set_id, sent.state, sent.files), (ident, "ready", 2))
        # For the send, the links of one call were issued and the seal was asked
        # once; the other rows are those of its reads.
        self.assertEqual(
            [
                row[0]
                for row in self.events()[listings:]
                # The session of `sdk_of` writes its own row.
                if row[0] not in ("session.created", "file_set.see", "file_set.read")
            ],
            ["file_set.links.issued", "file_set.sealed"],
        )
        # No object was changed by an upload: the store holds the two the test
        # put, whole.
        self.assertEqual(self.objects.listed(ident), {0: len(body_of()), 1: len(body_of(other))})

    def test_a_set_that_is_ready_answers_the_pages_of_its_folder_and_no_file_missing(self):
        """A folder is sent and its file set is sealed. When the folder is sent
        again with the ID of that set, the calls the SDK makes are answered as the
        service answers them for a set that is `ready`: the pages are those of the
        folder, so the comparison of the SDK passes; the call for the missing files
        is refused, as the service answers it for a set that is not uploading; and
        the seal, asked again, answers the set as it stands. The SDK asks for
        neither, as the test after this one says."""
        ident = self.create().file_set_id
        data = page_of(0, FILE)
        files = tempfile.TemporaryDirectory()
        self.addCleanup(files.cleanup)
        (Path(files.name) / FILE).write_bytes(body_of())
        self.call(
            "PutFileSetPage", execution_pb2.PutFileSetPageRequest(file_set_id=ident, data=data)
        )
        self.bucket.put(f"sets/{ident}/files/000000", body_of())
        asked = execution_pb2.SealFileSetRequest(file_set_id=ident, manifest_sha256=SEALED)
        sealed = self.call("SealFileSet", asked)
        self.assertEqual(sealed.state, "ready")
        before = len(self.events())

        found = self.call("GetFileSet", execution_pb2.GetFileSetRequest(file_set_id=ident))
        pages = self.call(
            "GetFileSetPages", execution_pb2.GetFileSetPagesRequest(file_set_id=ident)
        ).page_sha256
        refused = self.refused(
            "GetFileSetMissingFiles", execution_pb2.GetFileSetMissingFilesRequest(file_set_id=ident)
        )
        again = self.call("SealFileSet", asked)

        self.assertEqual(found.state, "ready")
        self.assertEqual(list(pages), [manifest.page_hash(data)])
        file_transfer.compare_pages(file_transfer.walk(Path(files.name)).pages, list(pages))
        # The service lists no missing file for a set that is not uploading.
        self.assertEqual(refused.code(), grpc.StatusCode.FAILED_PRECONDITION)
        self.assertEqual(
            refused.details(),
            "A file set that is ready is given no upload link and lists no missing file",
        )
        self.assertEqual(
            (again.state, again.file_set_id, again.created_at), ("ready", ident, sealed.created_at)
        )
        # A seal asked again on a set that is ready makes no second event.
        self.assertEqual(len(self.events()), before)

    def test_the_sdk_answers_a_ready_set_as_it_was_read_when_its_folder_is_sent_again(self):
        """A file set is made `ready` by the calls. `nest.send_files` then runs with
        the ID of that set and the folder it was sealed from, against the real
        service: the set is answered as it was read. After its pages were read the
        SDK makes no call that changes the set: no page is put, no link is issued,
        no file is sent and the seal is not asked, as the audit log says."""
        ident = self.create().file_set_id
        (Path(self.folder.name) / FILE).write_bytes(body_of())
        self.call(
            "PutFileSetPage",
            execution_pb2.PutFileSetPageRequest(file_set_id=ident, data=page_of(0, FILE)),
        )
        self.bucket.put(f"sets/{ident}/files/000000", body_of())
        sealed = self.call(
            "SealFileSet",
            execution_pb2.SealFileSetRequest(file_set_id=ident, manifest_sha256=SEALED),
        )
        before = len(self.events())
        sealed_rows = len(self.events("file_set.sealed"))

        with self.sdk_of(self.maker):
            sent = nest.send_files(Path(self.folder.name), file_set_id=ident)

        self.assertEqual((sent.file_set_id, sent.state), (ident, "ready"))
        self.assertEqual(sent.created_at, datetime.fromisoformat(sealed.created_at))
        # Every row written by the send is that of a read.
        self.assertLessEqual(
            {row[0] for row in self.events()[before:]},
            {"session.created", "file_set.see", "file_set.read"},
        )
        self.assertEqual(self.events("file_set.sealed")[sealed_rows:], [])
        self.assertEqual(self.events("file_set.links.issued"), [])
        self.assertEqual(self.objects.listed(ident), {0: len(body_of())})

    @contextmanager
    def sdk_of(self, user_id):
        """The environment of the SDK for a send to the server of the test, signed
        in as `user_id`: the address of that server, the Project of the test and a
        session of the User whose token the real service accepts."""
        token = self.token(user_id)
        session = SimpleNamespace(access_token=token, user_id=user_id)
        environ = {key: value for key, value in os.environ.items() if not key.startswith("NEST_")}
        with tempfile.TemporaryDirectory() as home:
            environ.update(
                HOME=home,
                XDG_CONFIG_HOME=home,
                NEST_CONTROLLER_ADDRESS=f"127.0.0.1:{self.port}",
                NEST_PROJECT_ID=str(self.lab),
            )
            with (
                mock.patch.dict(os.environ, environ, clear=True),
                mock.patch.object(client, "_session", lambda config, *, interactive: session),
            ):
                yield

    def test_seal_file_set_answers_the_sealed_set_and_records_the_seal(self):
        ident = self.create().file_set_id
        self.send_page(ident)
        self.bucket.put(f"sets/{ident}/files/000000", body_of())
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
                "grpc",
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

    def test_an_allowed_act_and_a_refused_act_over_grpc_say_where_each_call_came_from(self):
        """The row of an allowed act and the row of a refusal have the same fields over
        gRPC: the interface, the address of the client and the ID of the request."""
        ident = self.create().file_set_id
        self.send_page(ident)
        allowed, refused = secrets.token_hex(16), secrets.token_hex(16)
        self.call(
            "GetFileSetUploadLinks",
            execution_pb2.GetFileSetUploadLinksRequest(file_set_id=ident),
            request_id=allowed,
        )
        self.refused(
            "CreateFileSet",
            execution_pb2.CreateFileSetRequest(kind="inputs"),
            token=self.token(self.stranger),
            request_id=refused,
        )
        for event, request_id in (("file_set.links.issued", allowed), ("file_set.create", refused)):
            with self.subTest(event=event):
                [row] = self.conn.execute(
                    "SELECT interface, request_id, details->>'client_address' "
                    "FROM security_audit_events WHERE event = %s",
                    (event,),
                ).fetchall()
                self.assertEqual(tuple(row), ("grpc", request_id, "127.0.0.1"))

    def test_a_row_that_cannot_be_written_rolls_the_act_back_and_leaves_no_line(self):
        """An act whose row cannot be written is not made: nothing stays, and the
        logger of the audit tells of nothing."""
        self.conn.execute(
            "ALTER TABLE security_audit_events ADD CONSTRAINT refuses_a_making "
            "CHECK (event <> 'file_set.created')"
        )
        self.addCleanup(
            self.conn.execute, "ALTER TABLE security_audit_events DROP CONSTRAINT refuses_a_making"
        )
        with self.assertNoLogs("nest.audit", logging.INFO):
            error = self.refused("CreateFileSet", execution_pb2.CreateFileSetRequest(kind="inputs"))
        self.assertEqual(error.code(), grpc.StatusCode.UNAVAILABLE)
        self.assertEqual(
            (self.events("file_set.created"), list(self.store.list(self.lab))), ([], [])
        )

    def test_the_line_of_an_allowed_act_is_written_after_its_commit_and_holds_no_link(self):
        """The line on `nest.audit` is written once the row can be read by another
        connection, which is after the commit. It names counts, the client and the
        request: no link, no key and no file name."""
        ident = self.create().file_set_id
        self.send_page(ident)
        request_id = secrets.token_hex(16)
        listener = _SeesTheRow(self.conn)
        with self.assertLogs("nest.audit", logging.INFO) as logs:
            logging.getLogger("nest.audit").addHandler(listener)
            self.call(
                "GetFileSetUploadLinks",
                execution_pb2.GetFileSetUploadLinksRequest(file_set_id=ident),
                request_id=request_id,
            )
        [line] = logs.records
        self.assertEqual(listener.rows_when_logged, [1])
        text = line.getMessage()
        record = json.loads(text.removeprefix("Audit "))
        self.assertEqual(
            (record["interface"], record["request_id"], record["details"]),
            (
                "grpc",
                request_id,
                {
                    "client_address": "127.0.0.1",
                    "direction": "upload",
                    "page": 0,
                    "links": 1,
                    "bytes": len(body_of()),
                },
            ),
        )
        for hidden in (FILE, "http", "Amz", "secret", "Signature"):
            self.assertNotIn(hidden, text)

    def test_the_row_of_an_allowed_act_is_sealed_once_the_act_has_ended(self):
        """An allowed act writes the lines of its events and then seals, as every
        allowed act must: when the act has ended, its row has its place on the
        chain, no row of the audit log is left unsealed, and the chain verifies."""
        ident = self.create().file_set_id
        self.send_page(ident)
        self.call(
            "GetFileSetUploadLinks", execution_pb2.GetFileSetUploadLinksRequest(file_set_id=ident)
        )

        [row] = self.conn.execute(
            "SELECT chain_seq FROM security_audit_events WHERE event = 'file_set.links.issued'"
        ).fetchall()
        self.assertIsNotNone(row[0])
        status = AuditLog(self.db).verify()
        self.assertEqual((status.intact, status.first_broken), (True, None))
        self.assertEqual(status.unsealed, 0)

    def test_an_act_whose_commit_fails_leaves_no_row_and_logs_no_line(self):
        """The line is written after the commit. A commit that fails leaves neither the
        row nor its line; the call made after it commits, and writes both."""
        ident = self.create().file_set_id
        self.send_page(ident)
        self.conn.execute(
            "CREATE FUNCTION test_refuse_commit() RETURNS trigger LANGUAGE plpgsql AS "
            "$$ BEGIN RAISE EXCEPTION 'commit refused by a test'; END $$"
        )
        self.addCleanup(self.conn.execute, "DROP FUNCTION test_refuse_commit()")
        self.conn.execute(
            "CREATE CONSTRAINT TRIGGER test_refuse_commit AFTER INSERT "
            "ON security_audit_events DEFERRABLE INITIALLY DEFERRED FOR EACH ROW "
            "EXECUTE FUNCTION test_refuse_commit()"
        )
        self.addCleanup(
            self.conn.execute, "DROP TRIGGER IF EXISTS test_refuse_commit ON security_audit_events"
        )
        request = execution_pb2.GetFileSetUploadLinksRequest(file_set_id=ident)
        with self.assertNoLogs("nest.audit", logging.INFO):
            error = self.refused("GetFileSetUploadLinks", request)
        self.assertEqual(error.code(), grpc.StatusCode.UNAVAILABLE)
        self.assertEqual(self.events("file_set.links.issued"), [])

        self.conn.execute("DROP TRIGGER test_refuse_commit ON security_audit_events")
        listener = _SeesTheRow(self.conn)
        with self.assertLogs("nest.audit", logging.INFO) as logs:
            logging.getLogger("nest.audit").addHandler(listener)
            self.call("GetFileSetUploadLinks", request)
        [line] = logs.records
        self.assertIn("file_set.links.issued", line.getMessage())
        self.assertEqual(listener.rows_when_logged, [1])

    def test_an_act_that_raises_after_its_record_logs_no_line_and_changes_nothing(self):
        """An error after the row of an act was written, in its transaction, rolls the
        row and the change back with it: no line, no row and no change stay. The call
        made after it makes the change and writes its line."""
        ident = self.create().file_set_id
        self.send_page(ident)
        self.bucket.put(f"sets/{ident}/files/000000", body_of())
        request = execution_pb2.SealFileSetRequest(file_set_id=ident, manifest_sha256=SEALED)
        record = FileSetService._record

        def late(service, *args, **kwargs):
            record(service, *args, **kwargs)
            raise RuntimeError("the act failed after its row was written")

        with (
            unittest.mock.patch.object(FileSetService, "_record", late),
            self.assertNoLogs("nest.audit", logging.INFO),
        ):
            error = self.refused("SealFileSet", request)
        self.assertEqual(
            (error.code(), error.details()),
            (grpc.StatusCode.INTERNAL, FAILED_MESSAGE),
        )
        self.assertEqual(
            (self.events("file_set.sealed"), self.store.get(ident).state), ([], "uploading")
        )
        with self.assertLogs("nest.audit", logging.INFO) as logs:
            sealed = self.call("SealFileSet", request)
        self.assertEqual(sealed.state, "ready")
        self.assertEqual(
            [
                json.loads(line.getMessage().removeprefix("Audit "))["event"]
                for line in logs.records
            ],
            ["file_set.sealed"],
        )
        self.assertEqual(len(self.events("file_set.sealed")), 1)

    def test_a_caught_error_of_a_later_statement_ends_the_act_and_logs_no_line(self):
        """A statement of the act fails after its row was written and the block catches
        its error. The commit at the end of the block would be a rollback that says
        nothing. The helper of the transaction sees that it is in error and raises:
        the call ends as one of a database that is unavailable, nothing stays and no
        line is written. The call made after it makes the change and writes its line."""
        request = execution_pb2.CreateFileSetRequest(kind="inputs")
        record = FileSetService._record

        def catching(service, *args, **kwargs):
            event = record(service, *args, **kwargs)
            try:
                args[0].execute("SELECT * FROM a_table_a_test_made_up")
            except psycopg.errors.UndefinedTable:
                pass
            return event

        with (
            unittest.mock.patch.object(FileSetService, "_record", catching),
            self.assertNoLogs("nest.audit", logging.INFO),
        ):
            error = self.refused("CreateFileSet", request)
        self.assertEqual(error.code(), grpc.StatusCode.UNAVAILABLE)
        self.assertEqual(
            (self.events("file_set.created"), list(self.store.list(self.lab))), ([], [])
        )
        with self.assertLogs("nest.audit", logging.INFO) as logs:
            self.call("CreateFileSet", request)
        self.assertEqual(len(self.events("file_set.created")), 1)
        self.assertIn("file_set.created", logs.records[0].getMessage())

    def test_an_act_whose_connection_is_lost_in_its_block_leaves_no_row_and_no_line(
        self,
    ):
        """The server ends the connection of the act after its row was written, and
        the block catches the error of the statement that asked for it. The driver
        then knows no status of the transaction: it commits nothing and raises
        nothing. The helper of the transaction sees that the transaction is not
        open and raises: the call ends as one of a database that is unavailable,
        nothing stays and no line is written. The call made after it uses another
        connection, makes the change and writes its line."""
        request = execution_pb2.CreateFileSetRequest(kind="inputs")
        record = FileSetService._record

        def lost(service, *args, **kwargs):
            event = record(service, *args, **kwargs)
            for _ in range(2):
                try:
                    # The server ends the connection this statement runs on. The
                    # statement after it finds the connection gone.
                    args[0].execute("SELECT pg_terminate_backend(pg_backend_pid())")
                except psycopg.Error:
                    pass
            self.assertIs(args[0].connection.info.transaction_status, TransactionStatus.UNKNOWN)
            return event

        with (
            unittest.mock.patch.object(FileSetService, "_record", lost),
            self.assertNoLogs("nest.audit", logging.INFO),
        ):
            error = self.refused("CreateFileSet", request)
        self.assertEqual(error.code(), grpc.StatusCode.UNAVAILABLE)
        self.assertEqual(
            (self.events("file_set.created"), list(self.store.list(self.lab))), ([], [])
        )
        with self.assertLogs("nest.audit", logging.INFO) as logs:
            self.call("CreateFileSet", request)
        self.assertEqual(len(self.events("file_set.created")), 1)
        self.assertIn("file_set.created", logs.records[0].getMessage())

    def test_an_act_rolled_back_by_hand_after_its_record_leaves_no_row_and_no_line(self):
        """The transaction of the act is rolled back by hand after its row was written,
        and the block ends without an error. The connection is idle then: the driver
        commits nothing and raises nothing. The helper of the transaction sees that
        the transaction is not open and raises: the call ends as one of a database
        that is unavailable, nothing stays and no line is written. The call made
        after it makes the change and writes its line."""
        request = execution_pb2.CreateFileSetRequest(kind="inputs")
        record = FileSetService._record

        def rolled_back(service, *args, **kwargs):
            event = record(service, *args, **kwargs)
            args[0].connection.rollback()
            self.assertIs(args[0].connection.info.transaction_status, TransactionStatus.IDLE)
            return event

        with (
            unittest.mock.patch.object(FileSetService, "_record", rolled_back),
            self.assertNoLogs("nest.audit", logging.INFO),
        ):
            error = self.refused("CreateFileSet", request)
        self.assertEqual(error.code(), grpc.StatusCode.UNAVAILABLE)
        self.assertEqual(
            (self.events("file_set.created"), list(self.store.list(self.lab))), ([], [])
        )
        with self.assertLogs("nest.audit", logging.INFO) as logs:
            self.call("CreateFileSet", request)
        self.assertEqual(len(self.events("file_set.created")), 1)
        self.assertIn("file_set.created", logs.records[0].getMessage())


class SevenCallsTests(_Base):
    """The seven calls of part 4b-1b: `ListFileSets`, `GetFileSetPages`,
    `GetFileSetFiles`, `GetFileSetDownloadLinks`, `SetFileSetKept`,
    `GetProjectFileDays` and `DeleteFileSet`."""

    def sealed(self, *paths_of_pages: tuple[str, ...]) -> str:
        """A file set of inputs with a label, made by the maker through the calls: one
        page of the manifest for each tuple of paths, each file in the store, sealed
        and not kept. Answers the ID of the set."""
        ident = self.create().file_set_id
        pages = [page_of(number, *paths) for number, paths in enumerate(paths_of_pages)]
        place = 0
        for data in pages:
            self.call(
                "PutFileSetPage", execution_pb2.PutFileSetPageRequest(file_set_id=ident, data=data)
            )
            for entry in manifest.read_page(data)[0]:
                self.bucket.put(manifest.object_key(ident, place), body_of(entry.path))
                place += 1
        whole = manifest.manifest_hash(manifest.page_hash(data) for data in pages)
        self.call(
            "SealFileSet",
            execution_pb2.SealFileSetRequest(file_set_id=ident, manifest_sha256=whole),
        )
        return ident

    def test_list_answers_the_sets_newest_first_with_the_label_for_one_who_may_read_it(self):
        older = self.sealed((FILE,))
        newer = self.sealed(("a.txt", "b.txt"), ("c.txt",))
        token = self.token(self.member)
        before = len(self.events())
        answer = self.call("ListFileSets", execution_pb2.ListFileSetsRequest())
        self.assertEqual([found.file_set_id for found in answer.file_sets], [newer, older])
        for found in answer.file_sets:
            stored = self.store.get(found.file_set_id)
            self.assertEqual(
                (found.project_id, found.kind, found.state, found.label),
                (str(self.lab), "inputs", "ready", LABEL),
            )
            self.assertEqual(
                (
                    found.files,
                    found.bytes,
                    found.pages,
                    found.manifest_bytes,
                    found.created_at,
                ),
                (
                    stored.files,
                    stored.bytes,
                    stored.pages,
                    stored.manifest_bytes,
                    stored.created_at.isoformat(),
                ),
            )
        # A listing of the sets shows no file name and writes no row.
        self.assertEqual(len(self.events()), before)
        # A viewer who is not the maker lists the same sets, without their labels.
        self.projects.set_role(self.lab, self.member, "viewer")
        seen = self.call("ListFileSets", execution_pb2.ListFileSetsRequest(), token=token)
        self.assertEqual([found.file_set_id for found in seen.file_sets], [newer, older])
        self.assertFalse(any(found.HasField("label") for found in seen.file_sets))
        self.assertEqual(len(self.events()), before)

    def test_list_answers_the_first_page_with_a_pool_of_one_connection(self):
        """The first review of #573: the bytes the Project holds were read on a
        second connection while the act held one, so a database with a pool of
        one connection ended the first page in `UNAVAILABLE`. The service of
        this server has a pool of one connection, and the first page is
        answered with the bytes held."""
        one = Database(
            load_database_config(
                {"NEST_DATABASE_URL": self.url, "NEST_DATABASE_POOL_MAX_SIZE": "1"}
            )
        )
        one.open()
        self.addCleanup(one.close)
        ident = self.sealed((FILE,))
        stub = self.serve(FileSetRpc(FileSetService(one, objects=self.objects), self.limits))
        request = execution_pb2.ListFileSetsRequest()

        page = stub.ListFileSets(request, timeout=30, metadata=self.metadata(self.token_maker))

        self.assertEqual([found.file_set_id for found in page.file_sets], [ident])
        self.assertGreater(page.held_bytes, 0)

    def test_list_names_the_set_to_start_from_only_when_the_page_is_full(self):
        """The page is made small here, so that a page holds two sets: the constant
        apart, a page holds `LIST_ROWS` sets. A page that is not full is the last."""
        made = [self.create().file_set_id for _ in range(5)]
        self.assertEqual(file_set_rpc.LIST_ROWS, 100)
        pages, after = [], ""
        with mock.patch.object(file_set_rpc, "LIST_ROWS", 2):
            while True:
                page = self.call("ListFileSets", execution_pb2.ListFileSetsRequest(after=after))
                pages.append(page)
                if not page.HasField("next_after"):
                    break
                after = page.next_after
        self.assertEqual(
            [[found.file_set_id for found in page.file_sets] for page in pages],
            [made[4:2:-1], made[2:0:-1], [made[0]]],
        )
        self.assertEqual([page.next_after for page in pages[:2]], [made[3], made[1]])
        self.assertEqual(len({found.file_set_id for page in pages for found in page.file_sets}), 5)

    def test_list_answers_what_the_project_holds_with_its_first_page_only(self):
        self.sealed(("a.txt", "b.txt"), ("c.txt",))
        # The files and the pages of the manifest of every set that is not deleted.
        files = sum(len(body_of(path)) for path in ("a.txt", "b.txt", "c.txt"))
        held = files + len(page_of(0, "a.txt", "b.txt")) + len(page_of(1, "c.txt"))
        first = self.call("ListFileSets", execution_pb2.ListFileSetsRequest())
        self.assertEqual((first.held_bytes, len(first.file_sets)), (held, 1))
        rest = self.call(
            "ListFileSets", execution_pb2.ListFileSetsRequest(after=first.file_sets[0].file_set_id)
        )
        self.assertEqual((len(rest.file_sets), rest.HasField("held_bytes")), (0, False))

    def test_list_answers_no_set_for_one_who_is_not_a_member_and_records_the_refusal(self):
        self.sealed((FILE,))
        error = self.refused(
            "ListFileSets", execution_pb2.ListFileSetsRequest(), token=self.token(self.stranger)
        )
        self.assertEqual(error.code(), grpc.StatusCode.NOT_FOUND)
        self.assertEqual(dict(error.trailing_metadata() or ()), {ERROR_KIND_METADATA: "not_found"})
        # The refusal is recorded under the right to see a file set; it names no
        # resource, so the caller learns that there is no such Project.
        [row, *more] = self.events("file_set.see")
        self.assertEqual(more, [])
        self.assertEqual(
            row[:9],
            (
                "file_set.see",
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

    def test_pages_answers_the_hash_of_each_page_and_writes_no_row(self):
        """The answer holds the hash of each page in the order of its number: its place
        in the answer is its number, and no total is sent. The pages of a manifest show
        no name, so the call writes no row."""
        ident = self.sealed((FILE,), ("b.txt",), ("c.txt",))
        token = self.token(self.member)
        before = len(self.events())
        request = execution_pb2.GetFileSetPagesRequest(file_set_id=ident)
        answer = self.call("GetFileSetPages", request)
        pages = (page_of(0, FILE), page_of(1, "b.txt"), page_of(2, "c.txt"))
        self.assertEqual(list(answer.page_sha256), [manifest.page_hash(data) for data in pages])
        self.assertEqual(len(self.events()), before)
        # A member who is not the maker may not read the names: the refusal is recorded.
        self.projects.set_role(self.lab, self.member, "viewer")
        error = self.refused("GetFileSetPages", request, token=token)
        self.assertEqual(error.code(), grpc.StatusCode.PERMISSION_DENIED)
        self.assertEqual(dict(error.trailing_metadata() or ()), {ERROR_KIND_METADATA: "role"})
        [row, *more] = self.events()[before:]
        self.assertEqual(more, [])
        self.assertEqual(
            row[:9],
            (
                "file_set.read",
                "denied",
                "grpc",
                self.member,
                self.session_ids[self.member],
                self.lab,
                None,
                None,
                "role",
            ),
        )

    def test_pages_answers_no_more_than_set_pages_under_the_bound_of_a_message(self):
        """The store is made to answer one page more than a manifest holds: the answer
        is cut at `SET_PAGES`. The call has no trailer, and none is read."""
        ident = self.sealed((FILE,))
        more = [
            Page(number, digest(number), 1, len(body_of()), 1, datetime(2026, 12, 1, tzinfo=UTC))
            for number in range(manifest.SET_PAGES + 1)
        ]
        with mock.patch.object(self.service.store, "pages", return_value=more):
            answer = self.call(
                "GetFileSetPages", execution_pb2.GetFileSetPagesRequest(file_set_id=ident)
            )
        self.assertEqual(
            list(answer.page_sha256), [digest(number) for number in range(manifest.SET_PAGES)]
        )
        self.assertLess(answer.ByteSize(), DEFAULT_GRPC_MAX_MESSAGE_BYTES)

    def test_files_answers_the_records_of_each_page_and_records_one_row_by_call(self):
        ident = self.sealed(("a.txt", "b.txt"), ("c.txt",))
        before = len(self.events())
        self.assertEqual(self.events("file_set.listed"), [])
        first = self.call(
            "GetFileSetFiles", execution_pb2.GetFileSetFilesRequest(file_set_id=ident)
        )
        self.assertEqual(
            [(found.place, found.path, found.size, found.sha256) for found in first.files],
            [
                (place, entry.path, entry.size, entry.sha256)
                for place, entry in enumerate((entry_of("a.txt"), entry_of("b.txt")))
            ],
        )
        self.assertEqual(first.next_number, 1)
        # The last page is answered with no number of a page after it.
        last = self.call(
            "GetFileSetFiles",
            execution_pb2.GetFileSetFilesRequest(file_set_id=ident, number=first.next_number),
        )
        entry = entry_of("c.txt")
        self.assertEqual(
            [(found.place, found.path, found.size, found.sha256) for found in last.files],
            [(2, entry.path, entry.size, entry.sha256)],
        )
        self.assertFalse(last.HasField("next_number"))
        # One row by call, with the page and a count: no path is written.
        [first_row, last_row, *more] = self.events("file_set.listed")
        self.assertEqual(more, [])
        for row, page, files in ((first_row, 0, 2), (last_row, 1, 1)):
            self.assertEqual(
                row[:9],
                (
                    "file_set.listed",
                    "succeeded",
                    "grpc",
                    self.maker,
                    self.session_ids[self.maker],
                    self.lab,
                    "file_set",
                    ident,
                    None,
                ),
            )
            self.assertEqual(row[9], {"page": page, "files": files, "client_address": "127.0.0.1"})
        self.assertEqual(len(self.events()), before + 2)
        for path in ("a.txt", "b.txt", "c.txt", LABEL):
            self.assertNotIn(path, json.dumps([first_row[9], last_row[9]]))

    def test_files_answers_no_more_than_page_files(self):
        """The answer is made small here, so that it holds two records: the constant
        apart, an answer holds `PAGE_FILES` records, as many as a page of the manifest."""
        ident = self.sealed(("a.txt", "b.txt", "c.txt"))
        self.assertEqual(file_set_rpc.PAGE_FILES, 1_000)
        with mock.patch.object(file_set_rpc, "PAGE_FILES", 2):
            answer = self.call(
                "GetFileSetFiles", execution_pb2.GetFileSetFilesRequest(file_set_id=ident)
            )
        self.assertEqual([found.path for found in answer.files], ["a.txt", "b.txt"])
        self.assertFalse(answer.HasField("next_number"))

    def test_download_links_answers_one_link_by_file_and_records_the_links(self):
        ident = self.sealed(("a.txt", "b.txt"), ("c.txt",))
        before = len(self.events())
        answer = self.call(
            "GetFileSetDownloadLinks",
            execution_pb2.GetFileSetDownloadLinksRequest(file_set_id=ident),
        )
        self.assertEqual(
            [(link.place, link.path, link.size, link.sha256) for link in answer.links],
            [
                (place, entry.path, entry.size, entry.sha256)
                for place, entry in enumerate((entry_of("a.txt"), entry_of("b.txt")))
            ],
        )
        self.assertFalse(answer.HasField("next_after"))
        # Each link is signed for its own file: it downloads the bytes of that file.
        for link in answer.links:
            with urllib.request.urlopen(link.url, timeout=30) as got:
                self.assertEqual(got.read(), body_of(link.path))
        [row, *more] = self.events()[before:]
        self.assertEqual(more, [])
        self.assertEqual(
            row[:9],
            (
                "file_set.links.issued",
                "succeeded",
                "grpc",
                self.maker,
                self.session_ids[self.maker],
                self.lab,
                "file_set",
                ident,
                None,
            ),
        )
        # Counts only: no link, no key and no path is written.
        self.assertEqual(
            row[9],
            {
                "client_address": "127.0.0.1",
                "direction": "download",
                "page": 0,
                "links": 2,
                "bytes": 2 * len(body_of()),
            },
        )

    def test_the_line_of_the_download_links_is_written_once_nothing_of_a_link_is_in_it(self):
        ident = self.sealed(("a.txt", "b.txt"))
        listener = _SeesTheRow(self.conn)
        with self.assertLogs("nest.audit", logging.INFO) as logs:
            logging.getLogger("nest.audit").addHandler(listener)
            self.call(
                "GetFileSetDownloadLinks",
                execution_pb2.GetFileSetDownloadLinksRequest(file_set_id=ident),
            )
        [line] = logs.records
        self.assertEqual(listener.rows_when_logged, [1])
        text = line.getMessage()
        [row] = self.events("file_set.links.issued")
        self.assertEqual(json.loads(text.removeprefix("Audit "))["details"], row[9])
        for hidden in ("a.txt", "b.txt", "http", "Amz", "secret", "Signature", "sets/"):
            self.assertNotIn(hidden, text)

    def test_download_links_refuses_a_set_that_is_not_ready_before_the_store_is_asked(self):
        uploading = self.create().file_set_id
        deleting = self.sealed((FILE,))
        self.store.request_deletion(deleting)
        before = len(self.events())
        for ident in (uploading, deleting):
            with (
                self.subTest(ident=ident),
                mock.patch.object(self.objects, "bucket", _AskedBucket()),
            ):
                error = self.refused(
                    "GetFileSetDownloadLinks",
                    execution_pb2.GetFileSetDownloadLinksRequest(file_set_id=ident),
                )
            self.assertEqual(error.code(), grpc.StatusCode.FAILED_PRECONDITION)
            self.assertEqual(dict(error.trailing_metadata() or ()), {ERROR_KIND_METADATA: "state"})
            self.assertIn("gives no file list and no download link", error.details())
        # A refusal that comes before the store is read changes nothing and writes no row.
        self.assertEqual(self.events()[before:], [])
        self.assertEqual(self.store.get(uploading).state, "uploading")

    def test_kept_is_changed_by_the_maker_and_by_an_owner_who_is_not_the_maker(self):
        ident = self.sealed((FILE,))
        token = self.token(self.member)
        before = len(self.events())
        request = execution_pb2.SetFileSetKeptRequest(file_set_id=ident, kept=True)
        kept = self.call("SetFileSetKept", request)
        self.assertEqual((kept.state, kept.label), ("ready", LABEL))
        # A set that is kept has no time at which it expires.
        stored = self.store.get(ident)
        self.assertEqual((stored.kept, stored.expires_at), (True, None))
        # The ownership moves to a member who is not the maker: the maker becomes an
        # Admin. The new Owner marks the set no longer kept.
        self.projects.transfer_ownership(
            self.lab, actor_user_id=self.maker, new_owner_user_id=self.member
        )
        loose = self.call(
            "SetFileSetKept",
            execution_pb2.SetFileSetKeptRequest(file_set_id=ident),
            token=token,
        )
        self.assertEqual((loose.state, loose.label), ("ready", LABEL))
        stored = self.store.get(ident)
        self.assertEqual(stored.kept, False)
        assert stored.sealed_at is not None and stored.expires_at is not None
        self.assertEqual(
            stored.expires_at, stored.sealed_at + timedelta(days=self.limits.retention_days)
        )
        # One row by change, each with the mark after it.
        [kept_row, loose_row, *more] = self.events("file_set.keep_changed")
        self.assertEqual(more, [])
        for row, who, mark in ((kept_row, self.maker, True), (loose_row, self.member, False)):
            self.assertEqual(
                row[:9],
                (
                    "file_set.keep_changed",
                    "succeeded",
                    "grpc",
                    who,
                    self.session_ids[who],
                    self.lab,
                    "file_set",
                    ident,
                    None,
                ),
            )
            self.assertEqual(row[9], {"client_address": "127.0.0.1", "kept": mark})
        self.assertEqual(len(self.events()), before + 2)

    def test_kept_is_refused_for_a_viewer_who_is_not_the_maker_and_the_set_stays(self):
        ident = self.sealed((FILE,))
        self.projects.set_role(self.lab, self.member, "viewer")
        unchanged = self.store.get(ident)
        token = self.token(self.member)
        before = len(self.events())
        error = self.refused(
            "SetFileSetKept",
            execution_pb2.SetFileSetKeptRequest(file_set_id=ident, kept=True),
            token=token,
        )
        self.assertEqual(error.code(), grpc.StatusCode.PERMISSION_DENIED)
        self.assertEqual(dict(error.trailing_metadata() or ()), {ERROR_KIND_METADATA: "role"})
        [row, *more] = self.events()[before:]
        self.assertEqual(more, [])
        self.assertEqual(
            row[:9],
            (
                "file_set.keep",
                "denied",
                "grpc",
                self.member,
                self.session_ids[self.member],
                self.lab,
                None,
                None,
                "role",
            ),
        )
        self.assertEqual(self.store.get(ident), unchanged)

    def kept_mark_ends_the_act(self, stand_in) -> None:
        """Runs the act of the kept mark with `stand_in` in place of its record. The
        act ends with an error, the mark and the rows stay as they were and no line
        is written. The call made after it changes the mark and writes its line."""
        ident = self.sealed((FILE,))
        request = execution_pb2.SetFileSetKeptRequest(file_set_id=ident, kept=True)
        before = len(self.events())
        with (
            unittest.mock.patch.object(FileSetService, "_record", stand_in),
            self.assertNoLogs("nest.audit", logging.INFO),
        ):
            error = self.refused("SetFileSetKept", request)
        self.assertEqual(error.code(), grpc.StatusCode.UNAVAILABLE)
        self.assertEqual((self.store.get(ident).kept, len(self.events())), (False, before))
        with self.assertLogs("nest.audit", logging.INFO) as logs:
            self.call("SetFileSetKept", request)
        self.assertIs(self.store.get(ident).kept, True)
        [row, *more] = self.events()[before:]
        self.assertEqual((row[0], more), ("file_set.keep_changed", []))
        self.assertEqual(len(logs.records), 1)
        self.assertIn("file_set.keep_changed", logs.records[0].getMessage())

    def test_a_kept_mark_whose_later_statement_fails_leaves_no_row_and_no_line(self):
        """The act of the kept mark: a statement fails after its row was written and the
        block catches its error. The helper of the transaction sees that the
        transaction is in error and raises: the call ends as one of a database that
        is unavailable, the mark stays as it was and no line is written. The call
        made after it changes the mark and writes its line."""
        record = FileSetService._record

        def catching(service, *args, **kwargs):
            event = record(service, *args, **kwargs)
            try:
                args[0].execute("SELECT * FROM a_table_a_test_made_up")
            except psycopg.errors.UndefinedTable:
                pass
            return event

        self.kept_mark_ends_the_act(catching)

    def test_a_kept_mark_whose_connection_is_lost_in_its_block_leaves_no_row_and_no_line(
        self,
    ):
        """The act of the kept mark: the server ends the connection of the act after
        its row was written, and the block catches the error of the statement that
        asked for it. The driver then knows no status of the transaction: it commits
        nothing and raises nothing. The helper of the transaction sees that the
        transaction is not open and raises: the call ends as one of a database that
        is unavailable, the mark stays as it was and no line is written."""
        record = FileSetService._record

        def lost(service, *args, **kwargs):
            event = record(service, *args, **kwargs)
            for _ in range(2):
                try:
                    # The server ends the connection this statement runs on. The
                    # statement after it finds the connection gone.
                    args[0].execute("SELECT pg_terminate_backend(pg_backend_pid())")
                except psycopg.Error:
                    pass
            self.assertIs(args[0].connection.info.transaction_status, TransactionStatus.UNKNOWN)
            return event

        self.kept_mark_ends_the_act(lost)

    def test_a_kept_mark_rolled_back_by_hand_after_its_record_leaves_no_row_and_no_line(
        self,
    ):
        """The act of the kept mark: the transaction is rolled back by hand after its
        row was written, and the block ends without an error. The connection is idle
        then: the driver commits nothing and raises nothing. The helper of the
        transaction sees that the transaction is not open and raises: the call ends
        as one of a database that is unavailable, the mark stays as it was and no
        line is written."""
        record = FileSetService._record

        def rolled_back(service, *args, **kwargs):
            event = record(service, *args, **kwargs)
            args[0].connection.rollback()
            self.assertIs(args[0].connection.info.transaction_status, TransactionStatus.IDLE)
            return event

        self.kept_mark_ends_the_act(rolled_back)

    def test_the_row_of_an_allowed_act_of_the_seven_is_sealed_once_the_act_has_ended(self):
        """An allowed act of the seven calls writes the line of its event and then
        seals, as every allowed act must: when the act has ended, its row has its
        place on the chain, no row of the audit log is left unsealed, and the chain
        verifies."""
        ident = self.sealed((FILE,))
        self.call(
            "SetFileSetKept", execution_pb2.SetFileSetKeptRequest(file_set_id=ident, kept=True)
        )

        [row] = self.conn.execute(
            "SELECT chain_seq FROM security_audit_events WHERE event = 'file_set.keep_changed'"
        ).fetchall()
        self.assertIsNotNone(row[0])
        status = AuditLog(self.db).verify()
        self.assertEqual((status.intact, status.first_broken), (True, None))
        self.assertEqual(status.unsealed, 0)

    def test_a_page_of_the_file_list_is_recorded_and_its_row_is_sealed(self):
        """The first review of #573: `GetFileSetFiles` writes the row of
        `file_set.listed`, one line for it and then its seal, as every allowed
        act must: the row has its place on the chain, no row of the audit log
        is left unsealed and the chain verifies. When the act no longer writes
        its line, no line is there; when it no longer seals its row, the row
        is left without its place."""
        ident = self.sealed((FILE,))
        before = len(self.events())
        request = execution_pb2.GetFileSetFilesRequest(file_set_id=ident, number=0)

        with self.assertLogs("nest.audit", logging.INFO) as logs:
            answer = self.call("GetFileSetFiles", request)

        self.assertEqual([found.path for found in answer.files], [FILE])
        # One line is written for the row, and then the row is sealed.
        self.assertEqual(len(logs.records), 1)
        self.assertIn("file_set.listed", logs.records[0].getMessage())
        [row, *more] = self.events("file_set.listed")
        self.assertEqual((more, len(self.events())), ([], before + 1))
        self.assertEqual((row[9]["page"], row[9]["files"]), (0, 1))
        status = AuditLog(self.db).verify()
        self.assertEqual((status.intact, status.first_broken), (True, None))
        self.assertEqual(status.unsealed, 0)
        [listed] = self.conn.execute(
            "SELECT chain_seq FROM security_audit_events WHERE event = 'file_set.listed'"
        ).fetchall()
        self.assertIsNotNone(listed[0])

    def test_days_are_read_by_a_cli_session_that_has_the_scope_of_jobs_only(self):
        """The first review of #573: the days are read under `project.read`, which
        a CLI session with `jobs:run` alone may do. The same session may not see
        the file sets of the Project: that right asks for `projects:read`."""
        session = self.identities.create_session(
            self.maker,
            kind="cli",
            token_hash=hash_token(secrets.token_urlsafe()),
            expires_at=datetime.now(UTC) + timedelta(hours=1),
            scope="jobs:run",
        )
        token = secrets.token_urlsafe(32)
        self.sessions.issue_access_token(session.id, token_hash=hash_token(token), ttl_seconds=600)
        before = len(self.events())

        answer = self.call(
            "GetProjectFileDays", execution_pb2.GetProjectFileDaysRequest(), token=token
        )
        self.assertEqual((answer.retention_days, answer.own), (self.limits.retention_days, False))
        self.assertEqual(len(self.events()), before)
        error = self.refused("ListFileSets", execution_pb2.ListFileSetsRequest(), token=token)
        self.assertEqual(error.code(), grpc.StatusCode.PERMISSION_DENIED)
        self.assertEqual(dict(error.trailing_metadata() or ()), {ERROR_KIND_METADATA: "scope"})

    def test_a_kept_mark_asked_for_again_changes_nothing_and_writes_no_row(self):
        """The ruling quoted by the first review of #573: a call that does not
        change the mark changes nothing. The second call with `kept: true`
        answers the set as the first did: its row is the same, with no time of
        expiry, and no row is written."""
        ident = self.sealed((FILE,))
        request = execution_pb2.SetFileSetKeptRequest(file_set_id=ident, kept=True)
        before = len(self.events())
        with self.assertLogs("nest.audit", logging.INFO) as logs:
            first = self.call("SetFileSetKept", request)
            row = self.store.get(ident)
        self.assertIn("file_set.keep_changed", logs.records[0].getMessage())
        self.assertEqual((row.kept, row.expires_at), (True, None))
        with self.assertNoLogs("nest.audit", logging.INFO):
            again = self.call("SetFileSetKept", request)
        self.assertEqual(again, first)
        self.assertEqual(self.store.get(ident), row)
        self.assertEqual([event[0] for event in self.events()[before:]], ["file_set.keep_changed"])

    def test_a_set_not_kept_keeps_its_time_of_expiry_when_the_project_lowers_its_days(self):
        """A file set that is not kept expires at the time set when it was sealed,
        from the days that applied then. After the Project lowers its days, a
        call with `kept: false` does not change the mark: the time of expiry
        stays and no row is written."""
        ident = self.sealed((FILE,))
        row = self.store.get(ident)
        assert row.sealed_at is not None and row.expires_at is not None
        self.assertEqual(row.expires_at, row.sealed_at + timedelta(days=self.limits.retention_days))
        self.service.set_days(Principal(self.maker, "browser"), self.lab, 7)
        before = len(self.events())
        with self.assertNoLogs("nest.audit", logging.INFO):
            self.call("SetFileSetKept", execution_pb2.SetFileSetKeptRequest(file_set_id=ident))
        self.assertEqual(self.store.get(ident), row)
        self.assertEqual(len(self.events()), before)

    def test_days_answers_the_days_of_the_deployment_until_the_project_sets_its_own(self):
        """The days of a Project are changed by the act of the service `set_days`, in a
        browser session: no call of the protocol changes them."""
        self.assertIsNone(self.store.retention_days(self.lab))
        before = len(self.events())
        request = execution_pb2.GetProjectFileDaysRequest()
        answer = self.call("GetProjectFileDays", request)
        self.assertEqual((answer.retention_days, answer.own), (self.limits.retention_days, False))
        self.service.set_days(Principal(self.maker, "browser"), self.lab, 7)
        changed = len(self.events())
        self.assertEqual(
            self.events("project.file_settings.updated")[0][9],
            {"retention_days": 7, "was": "default"},
        )
        answer = self.call("GetProjectFileDays", request)
        self.assertEqual((answer.retention_days, answer.own), (7, True))
        # Reading the days writes no row: the one row since the first read is the change.
        self.assertEqual(len(self.events()), changed)
        self.assertEqual(len(self.events()) - before, 1)

    def test_days_answers_no_project_for_one_who_is_not_a_member_and_records_the_refusal(self):
        error = self.refused(
            "GetProjectFileDays",
            execution_pb2.GetProjectFileDaysRequest(),
            token=self.token(self.stranger),
        )
        self.assertEqual(error.code(), grpc.StatusCode.NOT_FOUND)
        self.assertEqual(dict(error.trailing_metadata() or ()), {ERROR_KIND_METADATA: "not_found"})
        [row, *more] = self.events("project.read")
        self.assertEqual(more, [])
        self.assertEqual(
            row[:9],
            (
                "project.read",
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

    def totals(self) -> dict:
        """What a row of the audit says a set of one file holds."""
        return {
            "kind": "inputs",
            "files": 1,
            "bytes": len(body_of()),
            "pages": 1,
            "manifest_bytes": len(PAGE),
        }

    def test_delete_asks_for_the_deletion_and_records_it(self):
        ident = self.sealed((FILE,))
        before = len(self.events())
        answer = self.call("DeleteFileSet", execution_pb2.DeleteFileSetRequest(file_set_id=ident))
        self.assertEqual((answer.state, answer.label, answer.files), ("deleting", LABEL, 1))
        # The names stay until the names are removed with the deletion or after it.
        self.assertEqual(
            (self.store.get(ident).label, self.store.get(ident).names_removed_at), (LABEL, None)
        )
        [row, *more] = self.events("file_set.delete_requested")
        self.assertEqual(more, [])
        self.assertEqual(
            row[:9],
            (
                "file_set.delete_requested",
                "succeeded",
                "grpc",
                self.maker,
                self.session_ids[self.maker],
                self.lab,
                "file_set",
                ident,
                None,
            ),
        )
        self.assertEqual(
            row[9],
            {
                "client_address": "127.0.0.1",
                "from_state": "ready",
                "remove_names": False,
                **self.totals(),
            },
        )
        self.assertEqual(len(self.events()), before + 1)

    def deleting_or_deleted(self, state: str) -> str:
        """A file set sealed and asked for deletion, or marked deleted when `state` is
        `deleted`. Its names are still there."""
        ident = self.sealed((FILE,))
        self.store.request_deletion(ident)
        if state == "deleted":
            self.store.mark_deleted(ident)
        self.assertEqual(self.store.get(ident).state, state)
        return ident

    def names_row(self, state: str) -> dict:
        """What the details of the one row of `file_set.names_removed` hold."""
        return {"client_address": "127.0.0.1", "state": state, **self.totals()}

    def test_delete_asked_again_on_a_deleting_set_answers_the_set_and_writes_no_row(self):
        """The Commander ruled: "The set is answered, and nothing is written, since nothing
        changed." The row of the set does not change either."""
        ident = self.deleting_or_deleted("deleting")
        before, row = len(self.events()), self.store.get(ident)

        again = self.call("DeleteFileSet", execution_pb2.DeleteFileSetRequest(file_set_id=ident))

        self.assertEqual((again.state, again.label, again.files), ("deleting", LABEL, 1))
        self.assertEqual(self.store.get(ident), row)
        self.assertEqual(len(self.events()), before)

    def test_delete_on_a_deleted_set_is_refused_and_writes_no_row_of_an_allowed_act(self):
        """A set that is `deleted` is not deleted again, as before."""
        ident = self.deleting_or_deleted("deleted")
        before, row = len(self.events()), self.store.get(ident)

        error = self.refused("DeleteFileSet", execution_pb2.DeleteFileSetRequest(file_set_id=ident))

        self.assertEqual(error.code(), grpc.StatusCode.FAILED_PRECONDITION)
        self.assertEqual(dict(error.trailing_metadata() or ()), {ERROR_KIND_METADATA: "state"})
        self.assertEqual(self.store.get(ident), row)
        self.assertEqual(len(self.events()), before)

    def test_delete_with_the_names_on_a_deleting_or_a_deleted_set_removes_them_alone(self):
        """With `remove_names`, on a set that is `deleting` or `deleted` whose names are
        still there, the names are removed, and one row `file_set.names_removed` is written
        alone."""
        for state in ("deleting", "deleted"):
            with self.subTest(state=state):
                ident = self.deleting_or_deleted(state)
                before = len(self.events())

                answer = self.call(
                    "DeleteFileSet",
                    execution_pb2.DeleteFileSetRequest(file_set_id=ident, remove_names=True),
                )

                self.assertEqual((answer.state, answer.label, answer.files), (state, "", 1))
                stored = self.store.get(ident)
                self.assertEqual((stored.label, stored.names_removed_at is not None), ("", True))
                [names, *more] = self.events()[before:]
                self.assertEqual(more, [])
                self.assertEqual(
                    names[:9],
                    (
                        "file_set.names_removed",
                        "succeeded",
                        "grpc",
                        self.maker,
                        self.session_ids[self.maker],
                        self.lab,
                        "file_set",
                        ident,
                        None,
                    ),
                )
                self.assertEqual(names[9], self.names_row(state))
                self.assertEqual(len(self.events()), before + 1)

    def test_delete_with_the_names_on_a_set_whose_names_are_gone_answers_a_deleting_set_and_refuses_a_deleted_one(
        self,
    ):
        """With `remove_names`, on a set whose names are gone: a set that is
        `deleting` is answered, and one that is `deleted` is refused with
        `FAILED_PRECONDITION` and the kind `state`. Nothing is written in either
        case, and the row of the set does not change."""
        for state, refused in (("deleting", False), ("deleted", True)):
            with self.subTest(state=state):
                ident = self.deleting_or_deleted(state)
                self.store.request_deletion(ident, remove_names=True)
                before, row = len(self.events()), self.store.get(ident)
                request = execution_pb2.DeleteFileSetRequest(file_set_id=ident, remove_names=True)

                if refused:
                    error = self.refused("DeleteFileSet", request)
                    self.assertEqual(error.code(), grpc.StatusCode.FAILED_PRECONDITION)
                    self.assertEqual(
                        dict(error.trailing_metadata() or ()), {ERROR_KIND_METADATA: "state"}
                    )
                else:
                    answer = self.call("DeleteFileSet", request)
                    self.assertEqual((answer.state, answer.label), (state, ""))

                self.assertEqual(self.store.get(ident), row)
                self.assertEqual(len(self.events()), before)

    def test_delete_is_refused_for_one_who_may_not_ask_before_the_state_is_looked_at(self):
        """The Commander ruled: "The right is checked first in every case." A viewer who
        is not the maker is refused on a set that is `deleting` and on one that is
        `deleted`, with and without the names; the names stay and no row of an
        allowed act is written."""
        self.projects.set_role(self.lab, self.member, "viewer")
        token = self.token(self.member)
        for state in ("deleting", "deleted"):
            ident = self.deleting_or_deleted(state)
            before, row = len(self.events()), self.store.get(ident)
            for names in (False, True):
                with self.subTest(state=state, remove_names=names):
                    request = execution_pb2.DeleteFileSetRequest(
                        file_set_id=ident, remove_names=names
                    )

                    error = self.refused("DeleteFileSet", request, token=token)

                    self.assertEqual(error.code(), grpc.StatusCode.PERMISSION_DENIED)
                    self.assertEqual(
                        dict(error.trailing_metadata() or ()), {ERROR_KIND_METADATA: "role"}
                    )
            self.assertEqual(self.store.get(ident), row)
            self.assertEqual(
                (row.state, row.label, row.names_removed_at is None), (state, LABEL, True)
            )
            # One row by refusal, under the right that was refused, and no other.
            rows = self.events()[before:]
            self.assertEqual([row[0] for row in rows], ["file_set.delete", "file_set.names.remove"])
            for refused in rows:
                self.assertEqual(
                    (refused[1], refused[3], refused[8]),
                    ("denied", self.member, "role"),
                )

    def test_delete_with_the_names_removes_the_names_of_a_set_asked_for_deletion(self):
        ident = self.sealed((FILE,))
        self.store.request_deletion(ident)
        before = len(self.events())
        request = execution_pb2.DeleteFileSetRequest(file_set_id=ident, remove_names=True)
        answer = self.call("DeleteFileSet", request)
        # The names are gone: the label is empty and the totals stay.
        self.assertEqual((answer.state, answer.label, answer.files), ("deleting", "", 1))
        stored = self.store.get(ident)
        self.assertEqual((stored.label, stored.names_removed_at is not None), ("", True))
        [row, *more] = self.events("file_set.names_removed")
        self.assertEqual(more, [])
        self.assertEqual(
            row[:8],
            (
                "file_set.names_removed",
                "succeeded",
                "grpc",
                self.maker,
                self.session_ids[self.maker],
                self.lab,
                "file_set",
                ident,
            ),
        )
        self.assertEqual(
            row[9], {"client_address": "127.0.0.1", "state": "deleting", **self.totals()}
        )
        # Asked again with the names, the set is answered as it stands and no row is written.
        again = self.call("DeleteFileSet", request)
        self.assertEqual((again.state, again.label), ("deleting", ""))
        self.assertEqual(len(self.events()), before + 1)

    def test_delete_with_the_names_on_a_ready_set_asks_once_for_the_deletion_with_the_names(self):
        """The names of a set that is not asked for deletion are not removed by
        themselves: the store refuses, and the deletion is asked with the names."""
        ident = self.sealed((FILE,))
        before = len(self.events())
        with mock.patch.object(
            self.service, "request_deletion", wraps=self.service.request_deletion
        ) as asked:
            answer = self.call(
                "DeleteFileSet",
                execution_pb2.DeleteFileSetRequest(file_set_id=ident, remove_names=True),
            )
        self.assertEqual((answer.state, answer.label), ("deleting", ""))
        self.assertEqual((asked.call_count, asked.call_args.kwargs), (1, {"remove_names": True}))
        [asked_row, names_row, *more] = self.events()[before:]
        self.assertEqual(more, [])
        self.assertEqual(asked_row[0], "file_set.delete_requested")
        self.assertEqual(
            asked_row[9],
            {
                "client_address": "127.0.0.1",
                "from_state": "ready",
                "remove_names": True,
                **self.totals(),
            },
        )
        self.assertEqual(names_row[0], "file_set.names_removed")
        self.assertEqual(
            names_row[9], {"client_address": "127.0.0.1", "state": "deleting", **self.totals()}
        )

    def test_delete_is_refused_for_a_viewer_who_is_not_the_maker_and_the_set_stays(self):
        ident = self.sealed((FILE,))
        self.projects.set_role(self.lab, self.member, "viewer")
        unchanged = self.store.get(ident)
        token = self.token(self.member)
        before = len(self.events())
        for names in (False, True):
            request = execution_pb2.DeleteFileSetRequest(file_set_id=ident, remove_names=names)
            error = self.refused("DeleteFileSet", request, token=token)
            self.assertEqual(error.code(), grpc.StatusCode.PERMISSION_DENIED)
            self.assertEqual(dict(error.trailing_metadata() or ()), {ERROR_KIND_METADATA: "role"})
        # One row by refusal, each under the right that was refused.
        rows = self.events()[before:]
        self.assertEqual([row[0] for row in rows], ["file_set.delete", "file_set.names.remove"])
        for row in rows:
            self.assertEqual(
                row[:9],
                (
                    row[0],
                    "denied",
                    "grpc",
                    self.member,
                    self.session_ids[self.member],
                    self.lab,
                    None,
                    None,
                    "role",
                ),
            )
        self.assertEqual(self.store.get(ident), unchanged)
