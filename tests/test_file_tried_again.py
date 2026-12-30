"""A file that is tried again by the worker that has it (#527, PR 4b-2d).

Today one lost connection ends a whole transfer. Here the store stand-in makes
answers for requests through a link ([`FileStore.then`]), and the pause between
two tries of a file takes no time: [`Pauses`] stands in for the wait. Each row
of the ruling has a test: what is tried again, three times in all through the
same link and from the start of the file, with pauses of about a second and
then about four; and what is never tried again, which makes exactly one
request.
"""

import email.message
import errno
import http.client
import os
import socket
import ssl
import threading
import time
import urllib.error
import urllib.request
from threading import Event

import pytest
from file_transfer_service_standin import client_of
from test_file_transfer_download import OnTheWire
from test_file_transfer_store import (  # noqa: F401 (fixtures)
    IDENT,
    SET,
    folder,
    served,
    store,
)
from test_file_transfer_store import link_for as upload_link

import nest
from nest import file_set_calls, file_transfer, manifest
from nest.errors import FileChangedError, FileTransferError
from nest.file_set_calls import FileLink, FileRecord

BODY = b"faces"
BIG = bytes(range(256)) * 8192
"""A file of two blocks, as the first block of its body is read by the store
before the rest."""
METHOD = {"send": "PUT", "download": "GET"}
ASK_AGAIN = [429, 500, 502, 503, 504]
"""The statuses with which the store says to ask for the file again."""


class Pauses:
    """Stands in for the wait between two tries of a file: it takes no time
    and notes how long each pause was asked to be. `during` is called in the
    pause, where a test makes another file fail. The pause ends when the round
    stopped meanwhile, as the real one does."""

    def __init__(self) -> None:
        self.lengths: list[float] = []
        self.during = None
        """What runs in the first pause of the test, or nothing."""

    def __call__(self, stopped: Event, seconds: float) -> bool:
        self.lengths.append(seconds)
        if self.during is not None:
            self.during()
        return stopped.is_set()


@pytest.fixture(autouse=True)
def pauses(monkeypatch) -> Pauses:
    """Every test here waits no second between two tries of a file."""
    pauses = Pauses()
    monkeypatch.setattr(file_set_calls, "_halt", pauses)
    monkeypatch.setattr(file_set_calls, "_sleep", lambda seconds: None)
    return pauses


@pytest.fixture
def ways(store, tmp_path):  # noqa: F811
    """Sends one file, of `BODY` bytes and the path `a.bin`, as a new file set
    when `way` is `send`; downloads a set made by a send before then into
    `out` when `way` is `download`. What `then` does is done before the
    call in that way, after the send of a download; the requests of that send
    are not counted."""

    def run(way: str, then=None):
        where = folder(tmp_path, ("a.bin", BODY))
        if way == "send":
            if then is not None:
                then()
            return nest.send_files(where)
        nest.send_files(where)
        store.link_requests.clear()
        store.answers.clear()
        if then is not None:
            then()
        return nest.download_files(IDENT, tmp_path / "out")

    return run


def failing(monkeypatch, asked: list[str], error: BaseException) -> list[str]:
    """The opener of the transfer answers no request: it notes each one by its
    method and raises `error`, as a store that cannot be reached, one that
    timed out or one whose certificate does not check out does. An error of
    the system and one of HTTP end a try; `ValueError` comes before a
    request is made."""

    class Failing(urllib.request.BaseHandler):
        handler_order = 100

        def http_open(self, request):
            asked.append(request.get_method())
            raise error

    monkeypatch.setattr(file_transfer, "_opener", lambda: urllib.request.build_opener(Failing()))
    return asked


def said_of(error: BaseException) -> str:
    """The text of `error` and of all it holds."""
    return str(error) + repr(vars(error))


ABOUT = [pytest.approx(1.0, abs=0.5), pytest.approx(4.0, abs=2.0)]
"""The two pauses between three tries: about a second, then about four, each
with a random part of at most its half."""


def private(error: BaseException, store) -> None:  # noqa: F811
    """The error holds neither the address of the store, nor a part of the
    query of a link, nor the text of the store's answer."""
    said = said_of(error)
    for part in (store.endpoint_url, "X-Amz-Algorithm", "MARKER"):
        assert part not in said


@pytest.mark.parametrize("way", ["send", "download"])
@pytest.mark.parametrize("status", ASK_AGAIN)
def test_a_status_that_says_to_ask_again_is_tried_three_times(
    store,  # noqa: F811
    served,  # noqa: F811
    tmp_path,
    ways,
    way,
    status,
    pauses,
    capsys,
):
    """The store answers 429, 500, 502, 503 or 504 to each request for the
    file. The worker that has the file tries again through the same link,
    three times in all, and then ends with the error of today, which says how
    many tries were made. Nothing is printed for a try that failed."""

    def made():
        assert file_transfer.AGAIN == frozenset(ASK_AGAIN)
        store.then(status=status, times=3)

    with pytest.raises(FileTransferError, match=f"answered HTTP {status}") as failed:
        ways(way, made)

    assert str(failed.value).count(" It was tried 3 times.") == 1
    private(failed.value, store)
    assert store.link_requests == [METHOD[way]] * 3
    assert pauses.lengths == ABOUT
    assert capsys.readouterr().err.count("\n") == 1


@pytest.mark.parametrize("way", ["send", "download"])
@pytest.mark.parametrize(
    "error, what",
    [
        (urllib.error.URLError(ConnectionRefusedError(111, "Connection refused")), "reached"),
        (TimeoutError("The read timed out"), "reached"),
        (http.client.IncompleteRead(b"fa"), "reached"),
    ],
    ids=["cannot be reached", "timed out", "broke off"],
)
def test_a_try_that_the_store_did_not_answer_is_tried_three_times(
    store,  # noqa: F811
    served,  # noqa: F811
    tmp_path,
    ways,
    way,
    monkeypatch,
    error,
    what,
    pauses,
):
    """The store cannot be reached, the request times out, or the connection
    breaks in the middle: each try ends that way and the file is tried three
    times in all, each time from its start, before the error of today ends
    it with how many tries were made."""
    asked: list[str] = []

    def unanswerable():
        failing(monkeypatch, asked, error)

    with pytest.raises(FileTransferError, match=f"store could not be {what}") as failed:
        ways(way, unanswerable)

    assert " It was tried 3 times." in str(failed.value)
    private(failed.value, store)
    assert asked == [METHOD[way]] * 3
    assert pauses.lengths == ABOUT


def held(store) -> list[bytes]:  # noqa: F811
    """The bodies the store holds for the files of the set."""
    return [
        version["body"]
        for version in store.versions
        if version["key"].startswith(f"sets/{IDENT}/files/")
    ]


@pytest.mark.parametrize("way", ["send", "download"])
def test_a_file_that_the_store_takes_on_the_second_try_is_sent_once(
    store,  # noqa: F811
    served,  # noqa: F811
    tmp_path,
    ways,
    way,
    pauses,
):
    """The store answers 503 to the first request and takes the file on the
    second. The file is stored once, after one pause of about a second."""

    def busy_once():
        store.then(status=503)

    assert ways(way, busy_once).state == "ready"

    assert store.link_requests == [METHOD[way]] * 2
    assert held(store) == [BODY]
    assert pauses.lengths == ABOUT[:1]


def test_a_send_whose_answer_was_lost_counts_as_sent_when_the_store_has_the_file(
    store,  # noqa: F811
    served,  # noqa: F811
    tmp_path,
    ways,
    pauses,
):
    """The store took the file on the first try but answered 503, as when its
    answer of 200 was lost. The next try is answered 412: the store has the
    file, and it counts as sent, as before."""

    def lost():
        store.then(status=503, keep=True)

    sent = ways("send", lost)

    assert sent.state == "ready"
    assert store.link_requests == ["PUT", "PUT"]
    assert held(store) == [BODY]
    assert pauses.lengths == ABOUT[:1]


def test_a_download_that_is_shorter_than_the_size_of_the_file_is_tried_again(
    store,  # noqa: F811
    served,  # noqa: F811
    tmp_path,
    ways,
    pauses,
    monkeypatch,
):
    """The store answers the first request with the first bytes of the file
    only. The download is tried again from its start: a new temporary file is
    made, and none of the first try is left in the folder before. The file
    that comes whole is kept under its real name."""
    out = tmp_path / "out"
    seen, real = [], file_transfer._receive_file

    def fresh(link, entries, root, ident, **kwargs):
        seen.append(sorted(p.name for p in out.rglob("*") if p.is_file()))
        return real(link, entries, root, ident, **kwargs)

    def short():
        store.then(short=2)
        monkeypatch.setattr(file_transfer, "_receive_file", fresh)

    sent = ways("download", short)

    assert (sent.state, (out / "a.bin").read_bytes()) == ("ready", BODY)
    assert seen == [[], []]
    assert [p.name for p in out.rglob("*") if p.is_file()] == ["a.bin"]
    assert store.link_requests == ["GET", "GET"]
    assert pauses.lengths == ABOUT[:1]


@pytest.mark.parametrize("status", [401, 403])
def test_a_refusal_of_the_link_on_the_last_try_that_began_late_does_not_count(
    store,  # noqa: F811
    served,  # noqa: F811
    tmp_path,
    monkeypatch,
    status,
    pauses,
):
    """Each request takes twenty seconds by the clock of the SDK. The store
    refuses the link in the first two rounds, and each refusal counts. In the
    third round it answers 503 twice and then refuses the link once more: the
    first two tries of that round began soon after its link was given, and
    the last began forty seconds after it. The link may have run out
    meanwhile, so that refusal does not count towards the three. The file
    gets a new link in a fourth round, and that link sends it."""
    where = folder(tmp_path, ("a.bin", BODY))
    ticks = [1000.0]
    monkeypatch.setattr(file_set_calls, "_now", lambda: ticks[0])
    real = file_transfer._send_file

    def slow(link, path, **kwargs):
        """A request that takes twenty seconds, by the clock of the SDK."""
        ticks[0] += file_set_calls.LINK_COUNTED_SECONDS * 2 / 3
        return real(link, path, **kwargs)

    monkeypatch.setattr(file_transfer, "_send_file", slow)
    store.then(status=status, times=2)
    store.then(status=503, times=2)
    store.then(status=status)

    assert nest.send_files(where).state == "ready"

    assert store.link_requests == ["PUT"] * 6
    assert held(store) == [BODY]
    assert pauses.lengths == ABOUT
    assert [name for name, _ in served.requests].count("GetFileSetUploadLinks") == 4


def waiting_in_the_pause(monkeypatch) -> Event:
    """Stands in for the pause between two tries for a test that stops the
    round from the thread of the caller: the pause begins by setting the
    event, and ends when the round is told to stop, or after ten seconds
    when nothing tells it to."""
    paused = Event()

    def halt(stopped: Event, seconds: float) -> bool:
        paused.set()
        return stopped.wait(10.0)

    monkeypatch.setattr(file_set_calls, "_halt", halt)
    return paused


def stop_after_pause(monkeypatch) -> None:
    """Sets the stop from another thread as the pause result is evaluated."""

    def halt(stopped: Event, seconds: float):
        del seconds

        class Ended:
            def __bool__(self) -> bool:
                setter = threading.Thread(target=stopped.set)
                setter.start()
                setter.join(timeout=1.0)
                assert not setter.is_alive()
                return False

        return Ended()

    monkeypatch.setattr(file_set_calls, "_halt", halt)


def test_ctrl_c_during_a_pause_between_two_tries_ends_the_file_at_once(
    store,  # noqa: F811
    served,  # noqa: F811
    tmp_path,
    monkeypatch,
    capsys,
):
    """The store answers 503 to the first request. While the file waits
    before its second try, Ctrl+C comes to the thread of the caller: the
    pause ends at once, the file makes no second request and nothing of it
    is kept. The send ends with `KeyboardInterrupt` and its line that says
    how to take it up again."""
    where = folder(tmp_path, ("a.bin", BODY))
    paused = waiting_in_the_pause(monkeypatch)
    real = file_set_calls.as_completed

    def interrupted(futures, *args, **kwargs):
        if paused.wait(10.0):
            raise KeyboardInterrupt
        return real(futures, *args, **kwargs)

    monkeypatch.setattr(file_set_calls, "as_completed", interrupted)
    store.then(status=503)

    with pytest.raises(KeyboardInterrupt):
        nest.send_files(where)

    assert store.link_requests == ["PUT"]
    assert held(store) == []
    assert capsys.readouterr().err.endswith(
        f"nest: the send of the file set {IDENT} stopped before the seal. "
        f'Take it up again with file_set_id="{IDENT}".\n'
    )


def test_another_file_that_fails_during_a_pause_ends_the_pause_at_once(
    store,  # noqa: F811
    served,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    """Two files are sent at once. The store answers 503 to `z.bin`, which
    then waits before its second try. In that wait `x.bin` fails. The pause
    ends at once: `z.bin` makes no second request, the error of `x.bin`
    ends the send, and nothing of either file is kept."""
    where = folder(tmp_path, ("x.bin", BODY), ("z.bin", b"other"))
    paused = waiting_in_the_pause(monkeypatch)
    real = file_transfer._send_file

    def failing(link, path, **kwargs):
        if link.path == "x.bin":
            assert paused.wait(10.0)
            raise FileTransferError("The file x.bin could not be sent.", "x.bin", 0)
        return real(link, path, **kwargs)

    monkeypatch.setattr(file_transfer, "_send_file", failing)
    store.then(status=503)

    with pytest.raises(FileTransferError, match="x.bin"):
        nest.send_files(where)

    assert store.link_requests == ["PUT"]
    assert held(store) == []


@pytest.mark.parametrize("way", ["send", "download"])
def test_a_try_does_not_start_when_the_round_stops_after_the_pause(
    store,  # noqa: F811
    tmp_path,
    monkeypatch,
    way,
):
    """The pause has ended, but another thread stops the round before the
    next try records its start. Neither a send nor a download asks again."""
    where = folder(tmp_path, ("a.bin", BODY))
    walked = file_transfer.walk(where)
    if way == "send":
        link, done = upload_link(store, BODY), where
    else:
        key = manifest.object_key(SET, 0)
        store.put(key, BODY)
        url = client_of(store).download_link(key)
        link = FileLink(0, "a.bin", len(BODY), walked.entries[0].sha256, url, {})
        out = tmp_path / "out"
        out.mkdir()
        done = _taking(out, walked.entries)
    stop_after_pause(monkeypatch)
    store.then(status=503)

    left = file_set_calls._sent((link,), done, 1, {}, walked.entries, {0: 1000.0})

    assert left == (link,)
    assert store.link_requests == [METHOD[way]]


@pytest.mark.parametrize("way", ["send", "download"])
def test_a_closed_start_gate_does_not_stop_a_retry_after_its_pause(
    store,  # noqa: F811
    tmp_path,
    monkeypatch,
    way,
):
    """A late refusal of another file closes the gate during this file's pause.
    The file already began, so its second try is made; only new files are gated."""
    where = folder(tmp_path, ("a.bin", BODY))
    walked = file_transfer.walk(where)
    if way == "send":
        link, done = upload_link(store, BODY), where
    else:
        key = manifest.object_key(SET, 0)
        store.put(key, BODY)
        url = client_of(store).download_link(key)
        link = FileLink(0, "a.bin", len(BODY), walked.entries[0].sha256, url, {})
        out = tmp_path / "out"
        out.mkdir()
        done = _taking(out, walked.entries)
    events = []
    real_event = file_set_calls.Event
    monkeypatch.setattr(file_set_calls, "Event", lambda: events.append(real_event()) or events[-1])

    def halt(stopped, seconds):
        del stopped, seconds
        events[1].set()  # no_start: the second Event made by _sent
        return False

    monkeypatch.setattr(file_set_calls, "_halt", halt)
    store.then(status=503)

    left = file_set_calls._sent((link,), done, 1, {}, walked.entries, {0: 1000.0})

    assert left == ()
    assert store.link_requests == [METHOD[way]] * 2


@pytest.mark.parametrize("way", ["send", "download"])
@pytest.mark.parametrize("status", [401, 403])
def test_a_refused_link_keeps_its_way_and_the_file_waits_for_a_new_link(
    store,  # noqa: F811
    served,  # noqa: F811
    tmp_path,
    ways,
    way,
    status,
    pauses,
):
    """The store answers 401 or 403, as to a link that ran out. The link is
    not tried again: the file waits for a new link in a new round, which
    sends it, as before."""

    def refused():
        store.then(status=status)

    assert ways(way, refused).state == "ready"

    assert store.link_requests == [METHOD[way]] * 2
    assert pauses.lengths == []


@pytest.mark.parametrize("way", ["send", "download"])
@pytest.mark.parametrize("status", [400, 404, 501])
def test_a_status_that_says_nothing_about_trying_again_ends_the_file(
    store,  # noqa: F811
    served,  # noqa: F811
    tmp_path,
    ways,
    way,
    status,
    pauses,
):
    """The store answers a status that is neither 401 or 403 nor one that
    says to ask again. The file is not tried again: one request is made, and
    the error of today ends it."""

    def answered():
        store.then(status=status)

    with pytest.raises(FileTransferError, match=f"answered HTTP {status}") as failed:
        ways(way, answered)

    assert "tried" not in str(failed.value)
    assert store.link_requests == [METHOD[way]]
    assert pauses.lengths == []
    private(failed.value, store)


def swapped(store, body: bytes) -> None:  # noqa: F811
    """Puts `body` in the place of the file the store holds for the set."""
    for version in store.versions:
        if version["key"].startswith(f"sets/{IDENT}/files/"):
            version["body"] = body


@pytest.mark.parametrize(
    "body, what",
    [(b"other", "another SHA-256"), (BODY + b"s", "more bytes than the size")],
    ids=["another file", "more bytes"],
)
def test_a_download_whose_bytes_are_not_those_of_the_file_makes_one_request(
    store,  # noqa: F811
    served,  # noqa: F811
    tmp_path,
    ways,
    body,
    what,
    pauses,
):
    """The store sends bytes of another SHA-256 than the file, or more bytes
    than its size. The file is not tried again: one request is made, nothing
    is kept in the folder, and the error of today ends the download."""

    def another():
        swapped(store, body)

    with pytest.raises(FileTransferError, match=what) as failed:
        ways("download", another)

    assert store.link_requests == ["GET"]
    assert pauses.lengths == []
    private(failed.value, store)
    assert [p.name for p in (tmp_path / "out").rglob("*") if p.is_file()] == []


def nothing_left(tmp_path) -> None:
    """No file is left in the folder of a download."""
    out = tmp_path / "out"
    assert [p.name for p in out.rglob("*") if p.is_file()] == []


def changed_as_sent(monkeypatch, where) -> None:
    """Changes the file `a.bin` of `where` while it is sent: from the side of
    the body, after the first block of it was handed over. The last block is
    held back until the end of the file is read again, so the change comes
    before the store can get any of it. A change made by the stand-in after
    it read the first part of the body comes at no fixed point: the bytes of
    a file of two blocks fit into the sockets before the stand-in reads
    them, and the whole file was sent at times before the change."""
    real, handed = file_transfer._Body.read, [0]

    def reading(body, size=-1):
        got = real(body, size)
        handed[0] += len(got)
        if handed[0] >= len(BIG) // 2:
            (where / "a.bin").write_bytes(b"other")
        return got

    monkeypatch.setattr(file_transfer._Body, "read", reading)


def test_a_file_that_changes_while_it_is_sent_makes_one_request(
    store,  # noqa: F811
    served,  # noqa: F811
    tmp_path,
    monkeypatch,
    pauses,
):
    """A file of two blocks changes after its first block went to the
    store. The store gets no last block of it, and the file is not tried
    again: one request is made, and the error of today ends the send."""
    where = folder(tmp_path, ("a.bin", BIG))
    changed_as_sent(monkeypatch, where)

    with pytest.raises(FileChangedError, match="a.bin changed while the folder was sent"):
        nest.send_files(where)

    noted_by = time.monotonic() + 5.0
    while not store.link_requests and time.monotonic() < noted_by:
        time.sleep(0.01)
    assert store.link_requests == ["PUT"]
    assert held(store) == []
    assert pauses.lengths == []


@pytest.mark.parametrize(
    "error, ended, what",
    [
        (OSError(errno.ENOSPC, "No space left"), FileTransferError, "no space left"),
        (PermissionError(errno.EACCES, "Permission denied"), PermissionError, "denied"),
    ],
    ids=["no room", "the folder of the user"],
)
def test_a_file_that_cannot_be_written_makes_one_request(
    store,  # noqa: F811
    served,  # noqa: F811
    tmp_path,
    ways,
    monkeypatch,
    error,
    ended,
    what,
    pauses,
):
    """The folder of the download has no room, or its file cannot be written
    for another reason of the folder of the user. The file is not tried
    again: one request is made, no file is left, and the error of today
    ends the download."""

    def not_written(out, block: bytes) -> None:
        raise error

    def locked():
        monkeypatch.setattr(file_transfer, "_write", not_written)

    with pytest.raises(ended, match=what):
        ways("download", locked)

    assert store.link_requests == ["GET"]
    assert pauses.lengths == []
    nothing_left(tmp_path)


def _taking(where, entries):
    """What is done on one file in a download into a folder opened for it."""
    return file_set_calls._taking(file_transfer.open_root(where), entries, SET)


@pytest.mark.parametrize("way", ["send", "download"])
@pytest.mark.parametrize(
    "error",
    [
        ssl.SSLCertVerificationError(1, "[SSL: CERTIFICATE_VERIFY_FAILED] self-signed certificate"),
        urllib.error.URLError(
            ssl.SSLCertVerificationError(1, "[SSL: CERTIFICATE_VERIFY_FAILED] self-signed")
        ),
    ],
    ids=["of itself", "in the error of urllib"],
)
def test_a_certificate_that_does_not_check_out_makes_one_request(
    store,  # noqa: F811
    served,  # noqa: F811
    tmp_path,
    ways,
    way,
    monkeypatch,
    error,
    pauses,
):
    """The store presents a certificate that does not check out. The next
    try would end the same way, so the file is not tried again: one request
    is made, and the error of today ends the file."""
    asked: list[str] = []

    def untrusted():
        failing(monkeypatch, asked, error)

    with pytest.raises(FileTransferError, match="store could not be"):
        ways(way, untrusted)

    assert asked == [METHOD[way]]
    assert pauses.lengths == []


def test_a_pause_is_about_its_length_with_a_random_part_of_at_most_its_half():
    """Before the second try the pause is about a second, and before the
    third about four; each is lengthened or shortened by a random part of
    at most its half, so that files that waited together do not ask again
    all at once."""
    for number, about in ((2, 1.0), (3, 4.0)):
        lengths = [file_set_calls._pause(number) for _ in range(100)]

        assert all(about / 2 <= length < about * 3 / 2 for length in lengths)
        assert len(set(lengths)) > 1


def unrequestable(monkeypatch) -> list[str]:
    """An opener that notes each request it is asked to make and makes none:
    a link that comes this far was not refused before the request."""
    asked: list[str] = []
    real = file_transfer._opener

    class Refusing(urllib.request.BaseHandler):
        handler_order = 100

        def http_open(self, request):
            asked.append(request.get_method())
            raise AssertionError("a request was made")

        https_open = http_open

    def noting():
        # A new opener each time: the one of the module is kept and shared.
        opener = real.__wrapped__()
        opener.add_handler(Refusing())
        return opener

    monkeypatch.setattr(file_transfer, "_opener", noting)
    return asked


REFUSED_LINK = "its link is one that no request can be made for, so no request was made."


@pytest.mark.parametrize(
    "call", [file_set_calls.upload_links, file_set_calls.download_links], ids=["send", "download"]
)
@pytest.mark.parametrize(
    "url",
    [
        "of/the/test",
        "ftp://of.the.test/of/the/link",
        "http:///of/the/link",
        "http://of.the.test:port/of/the/link",
        "http://[::1",
        "http://of.the.test/of the/link",
        "http://of.the test/of/the/link",
        "http://of.the.test/of\x1fthe/link",
        "http://of.the\x1ftest/of/the/link",
        "http://of.the\x7ftest/of/the/link",
    ],
    ids=[
        "no scheme",
        "another scheme",
        "no host",
        "a port that is no number",
        "not cut",
        "a space in the path",
        "a space in the host",
        "a control character in the path",
        "a control character in the host",
        "DEL in the host",
    ],
)
def test_a_link_that_no_request_can_be_made_for_ends_the_file(
    store,  # noqa: F811
    tmp_path,
    monkeypatch,
    pauses,
    call,
    url,
):
    """A link that no request can be made for, in a send and in a download,
    ends the file before any request is made: the link is looked at first.
    `FileTransferError` names the file and says that no request was made.
    Nothing of the link is on the error, the file is not tried again, and
    neither the opener nor the store is asked for anything; no name is
    looked up. Before, some of these links were tried again three times, as
    one the store could not be reached, and another was asked for."""
    where = folder(tmp_path, ("a.bin", BODY))
    walked = file_transfer.walk(where)
    sha = walked.entries[0].sha256
    link = FileLink(0, "a.bin", len(BODY), sha, url, {})
    absent = (FileRecord(0, "a.bin", len(BODY), sha),)
    asked = unrequestable(monkeypatch)

    def looking(*given, **named):
        del given, named
        raise AssertionError("a name was looked up")

    monkeypatch.setattr(socket, "getaddrinfo", looking)
    done = where if call is file_set_calls.upload_links else _taking(where, walked.entries)

    with pytest.raises(FileTransferError) as refused:
        file_set_calls._files_sent(
            OnTheWire([link]), SET, 0, absent, done, 1, walked.entries, ask=call
        )

    said = (
        f"The file a.bin (place 0) could not be sent: {REFUSED_LINK}"
        if call is file_set_calls.upload_links
        else f"The file a.bin (at place 0) could not be received: {REFUSED_LINK}"
    )
    assert str(refused.value) == said
    assert (refused.value.path, refused.value.place) == ("a.bin", 0)
    assert url not in str(refused.value) + repr(vars(refused.value))
    assert asked == [] and store.link_requests == []
    assert pauses.lengths == []


def test_a_link_that_http_client_refuses_before_it_sends_anything_ends_the_file(
    store,  # noqa: F811
    tmp_path,
    monkeypatch,
    pauses,
):
    """A link of a send whose path holds a control character is one that
    `http.client` refuses before it sends anything; the SDK refuses it
    before that, in its look at the link. The send ends with the error of
    a link refused before any request; nothing is looked up on the network,
    the store is asked for nothing and the file is not tried again.
    Before, the link was tried again three times."""
    where = folder(tmp_path, ("a.bin", BODY))
    walked = file_transfer.walk(where)
    sha = walked.entries[0].sha256
    link = FileLink(0, "a.bin", len(BODY), sha, "http://of.the.test/of\x00the/link", {})
    absent = (FileRecord(0, "a.bin", len(BODY), sha),)

    def looking(*given, **named):
        del given, named
        raise AssertionError("a request was made")

    monkeypatch.setattr(socket, "getaddrinfo", looking)

    with pytest.raises(FileTransferError) as refused:
        file_set_calls._files_sent(
            OnTheWire([link]),
            SET,
            0,
            absent,
            where,
            1,
            walked.entries,
            ask=file_set_calls.upload_links,
        )

    assert str(refused.value) == f"The file a.bin (place 0) could not be sent: {REFUSED_LINK}"
    assert "the/link" not in str(refused.value) + repr(vars(refused.value))
    assert store.link_requests == [] and pauses.lengths == []


@pytest.mark.parametrize(
    "call", [file_set_calls.upload_links, file_set_calls.download_links], ids=["send", "download"]
)
@pytest.mark.parametrize(
    "url",
    ["http://a%20b/", "http://127.0.0.1%3A12x/", "http://of.the.test/of/é"],
    ids=["a decoded space in the host", "a decoded bad port", "a non-ASCII path"],
)
def test_a_link_refused_after_the_first_look_makes_no_request(
    store,  # noqa: F811
    tmp_path,
    monkeypatch,
    pauses,
    call,
    url,
):
    """A bad host appears only after percent decoding, or a path cannot be
    encoded. `urllib` or `http.client` refuses before any request: both calls
    say so, without trying again or looking up a name."""
    where = folder(tmp_path, ("a.bin", BODY))
    walked = file_transfer.walk(where)
    sha = walked.entries[0].sha256
    link = FileLink(0, "a.bin", len(BODY), sha, url, {})
    absent = (FileRecord(0, "a.bin", len(BODY), sha),)

    def looking(*given, **named):
        del given, named
        raise AssertionError("a name was looked up")

    monkeypatch.setattr(socket, "getaddrinfo", looking)
    done = where if call is file_set_calls.upload_links else _taking(where, walked.entries)
    with pytest.raises(FileTransferError) as refused:
        file_set_calls._files_sent(
            OnTheWire([link]), SET, 0, absent, done, 1, walked.entries, ask=call
        )

    assert REFUSED_LINK in str(refused.value)
    assert url not in said_of(refused.value)
    assert store.link_requests == [] and pauses.lengths == []


def unstatable(monkeypatch) -> None:
    """Stands in for `fstat` of a file of a send: it fails with `EIO` for
    the file of the send alone, as a disk of the user's does; every other
    call is made as it is."""
    real_opened, real_fstat = file_transfer._opened, os.fstat
    handles: list[int] = []

    def opening(root, path):
        source, before = real_opened(root, path)
        handles.append(source.fileno())
        return source, before

    def failing(handle: int):
        if handle in handles:
            raise OSError(errno.EIO, os.strerror(errno.EIO))
        return real_fstat(handle)

    monkeypatch.setattr(file_transfer, "_opened", opening)
    monkeypatch.setattr(os, "fstat", failing)


def unreadable(monkeypatch, failing: int, number: int = errno.EIO) -> list[int]:
    """Stands in for the opening of a file of a send: the read number
    `failing` of the open file fails with the error of the system `number`,
    as a disk of the user's does. Answers the number of reads made so far."""
    real, reads = file_transfer._opened, []

    class Reading:
        """The open file, whose `read` fails once."""

        def __init__(self, source):
            self._source = source

        def read(self, size=-1):
            reads.append(1)
            if len(reads) == failing:
                raise OSError(number, os.strerror(number))
            return self._source.read(size)

        def fileno(self):
            return self._source.fileno()

        def __enter__(self):
            return self

        def __exit__(self, *given):
            self._source.close()

    def opening(root, path):
        source, before = real(root, path)
        return Reading(source), before

    monkeypatch.setattr(file_transfer, "_opened", opening)
    return reads


@pytest.mark.parametrize(
    ("body, failing, number"),
    [
        (BODY, 1, errno.EIO),
        (BIG, 3, errno.ESTALE),
        (BODY, 1, errno.EACCES),
    ],
    ids=["at its first block", "after a block went to the store", "without the right to read"],
)
def test_a_file_that_cannot_be_read_ends_the_send_after_one_try(
    store,  # noqa: F811
    served,  # noqa: F811
    tmp_path,
    monkeypatch,
    pauses,
    capsys,
    body,
    failing,
    number,
):
    """A file of a send that cannot be read, as one on a disk that failed
    or whose right to read was taken. The send ends with `FileTransferError`
    that names the file and does not say that the store could not be
    reached. At most one request is made: the file is not tried again, and
    the send does not wait the time limit of one call for an answer of the
    store. When a block went to the store before the read failed, the store
    keeps no part of the file. Nothing is printed for the try. Before, the
    error came back as one of the store, the send waited that time limit,
    and the file was tried three times."""
    where = folder(tmp_path, ("a.bin", body))
    unreadable(monkeypatch, failing, number)
    began = time.monotonic()

    with pytest.raises(FileTransferError) as failed:
        nest.send_files(where)

    assert time.monotonic() - began < file_transfer.SEND_SECONDS
    assert str(failed.value) == (
        f"The file a.bin (place 0) could not be sent: the file could not be read "
        f"({os.strerror(number)}). The ID of the file set is {IDENT}."
    )
    assert (failed.value.path, failed.value.place) == ("a.bin", 0)
    assert len(store.link_requests) <= 1
    assert held(store) == []
    assert pauses.lengths == []
    assert capsys.readouterr().err.count("\n") == 1


def test_a_file_whose_fstat_fails_ends_the_send_after_one_try(
    store,  # noqa: F811
    served,  # noqa: F811
    tmp_path,
    monkeypatch,
    pauses,
    capsys,
):
    """A file of a send that can be read but not looked at with `fstat`,
    as one on a disk of the user that failed. The send ends as one of a
    file that cannot be read: `FileTransferError` names the file, at most
    one request is made, the file is not tried again and the send does not
    wait the time limit of one call for an answer of the store. Nothing is
    printed for the try. Before, the error said that the store could not be
    reached, and the send waited that time limit."""
    where = folder(tmp_path, ("a.bin", BIG))
    unstatable(monkeypatch)
    began = time.monotonic()

    with pytest.raises(FileTransferError) as failed:
        nest.send_files(where)

    assert time.monotonic() - began < file_transfer.SEND_SECONDS
    assert str(failed.value) == (
        "The file a.bin (place 0) could not be sent: the file could not be read "
        f"(Input/output error). The ID of the file set is {IDENT}."
    )
    assert (failed.value.path, failed.value.place) == ("a.bin", 0)
    assert len(store.link_requests) <= 1
    assert held(store) == []
    assert pauses.lengths == []
    assert capsys.readouterr().err.count("\n") == 1


def test_no_other_file_starts_after_the_last_try_of_a_file_failed(
    store,  # noqa: F811
    served,  # noqa: F811
    tmp_path,
    pauses,
    capsys,
):
    """The store answers 503 to each of the three tries of the first file
    of a send with one worker. No other file starts before the thread of
    the caller has the error of that file: three requests are made in all,
    and the store keeps nothing. Before, the worker raised the error
    without stopping the round, and the next file started."""
    where = folder(tmp_path, ("a.bin", BODY), ("b.bin", b"of the second file"))
    store.then(status=503, times=3)

    with pytest.raises(FileTransferError, match=" HTTP 503. It was tried 3 times.") as failed:
        nest.send_files(where, jobs=1)

    assert failed.value.path == "a.bin"
    assert store.link_requests == ["PUT"] * 3
    assert held(store) == []
    assert pauses.lengths == ABOUT
    assert capsys.readouterr().err.count("\n") == 1


@pytest.fixture
def listener():
    """A listener the test starts on `127.0.0.1`, on a port the system
    gives: it takes every connection and says nothing on it, as a store does
    that does not answer a TLS handshake. Answers the port and a list with
    one entry for each connection taken. The connections and the listener
    are closed at the end of the test."""
    held: list[socket.socket] = []
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(8)
    server.settimeout(0.05)
    done = Event()

    def serving() -> None:
        while not done.is_set():
            try:
                connection, _ = server.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            held.append(connection)

    thread = threading.Thread(target=serving, daemon=True)
    thread.start()
    yield server.getsockname()[1], held
    done.set()
    server.close()
    thread.join(10.0)
    assert not thread.is_alive()
    for connection in held:
        connection.close()


@pytest.mark.parametrize(
    "call", [file_set_calls.upload_links, file_set_calls.download_links], ids=["send", "download"]
)
def test_a_tls_handshake_that_times_out_is_tried_again(
    store,  # noqa: F811
    tmp_path,
    monkeypatch,
    pauses,
    listener,
    call,
):
    """The store takes the connection and says nothing, so the TLS
    handshake times out, in a send and in a download. The time-out is tried
    again, as the same time-out is over HTTP: three times in all, with
    pauses of about a second and then about four, and the error of the last
    try ends the file. Nothing is said of a link that no request can be
    made for. Before, the socket was closed after the time-out of the
    handshake, and the file was not tried again."""
    port, taken = listener
    where = folder(tmp_path, ("a.bin", BODY))
    walked = file_transfer.walk(where)
    sha = walked.entries[0].sha256
    link = FileLink(0, "a.bin", len(BODY), sha, f"https://127.0.0.1:{port}/of/the/link", {})
    absent = (FileRecord(0, "a.bin", len(BODY), sha),)
    done = where if call is file_set_calls.upload_links else _taking(where, walked.entries)
    monkeypatch.setattr(file_transfer, "SEND_SECONDS", 0.5)

    with pytest.raises(FileTransferError, match="could not be (sent|received)") as failed:
        file_set_calls._files_sent(
            OnTheWire([link]), SET, 0, absent, done, 1, walked.entries, ask=call
        )

    assert str(failed.value).count(" It was tried 3 times.") == 1
    assert "could not be reached" in str(failed.value)
    assert (failed.value.path, failed.value.place) == ("a.bin", 0)
    assert "127.0.0.1" not in str(failed.value) + repr(vars(failed.value))
    assert len(taken) == 3
    assert store.link_requests == []
    assert pauses.lengths == ABOUT


@pytest.mark.parametrize("way", ["send", "download"])
def test_no_other_file_starts_while_the_caller_does_not_have_the_error_yet(
    store,  # noqa: F811
    served,  # noqa: F811
    tmp_path,
    monkeypatch,
    way,
    pauses,
):
    """Two files and one worker. The store answers 503 to each of the three
    tries of the first file. The thread of the caller is held from the
    moment the worker raised the error of that file until every other file
    of the round is done or five seconds passed: no other file starts
    meanwhile, as the worker stopped the round before it raised. Three
    requests are made in all, and the store keeps nothing. Before, the next
    file started while the thread of the caller did not have the error
    yet."""
    where = folder(tmp_path, ("a.bin", BODY), ("b.bin", b"of the second file"))
    out = tmp_path / "out"
    name = "_send_file" if way == "send" else "_receive_file"
    real, started = getattr(file_transfer, name), []

    def counting(link, *given, **named):
        started.append(link.path)
        return real(link, *given, **named)

    monkeypatch.setattr(file_transfer, name, counting)
    completed, waited = file_set_calls.as_completed, Event()

    def holding(futures, *given, **named):
        for future in completed(futures, *given, **named):
            if future.exception() is not None and not waited.is_set():
                waited.set()
                until = time.monotonic() + 5.0
                others = [other for other in futures if other is not future]
                while not all(other.done() for other in others) and time.monotonic() < until:
                    time.sleep(0.01)
            yield future

    monkeypatch.setattr(file_set_calls, "as_completed", holding)
    if way == "download":
        nest.send_files(where)
        store.link_requests.clear()
        pauses.lengths.clear()
    store.then(status=503, times=3)

    with pytest.raises(FileTransferError, match=" HTTP 503. It was tried 3 times.") as failed:
        if way == "send":
            nest.send_files(where, jobs=1)
        else:
            nest.download_files(IDENT, out, jobs=1)

    assert waited.is_set() and failed.value.path == "a.bin"
    assert started == ["a.bin"] * 3
    assert store.link_requests == [METHOD[way]] * 3
    assert pauses.lengths == ABOUT
    if way == "download":
        # The files of the set are those of the send that made it, each once.
        # The store keeps them in the order they came, and that send takes
        # the two at once, so the order is not fixed.
        assert sorted(held(store)) == sorted([BODY, b"of the second file"])
        nothing_left(tmp_path)
    else:
        assert held(store) == []


def test_a_second_try_opens_the_file_again(
    store,  # noqa: F811
    served,  # noqa: F811
    tmp_path,
    monkeypatch,
    pauses,
):
    """The store answers 503 to the first two requests and takes the file
    on the third. Each try opens the file of the send again and reads it
    from its start: the file is opened three times."""
    where = folder(tmp_path, ("a.bin", BODY))
    real, opened = file_transfer._opened, []

    def opening(root, path):
        opened.append(path)
        return real(root, path)

    monkeypatch.setattr(file_transfer, "_opened", opening)
    store.then(status=503, times=2)

    assert nest.send_files(where).state == "ready"

    assert opened == ["a.bin"] * 3
    assert store.link_requests == ["PUT"] * 3
    assert held(store) == [BODY]
    assert pauses.lengths == ABOUT


def breaking(monkeypatch, error: OSError, asked: list[str]) -> None:
    """An opener whose answer holds the first bytes of the file and breaks
    off then, with `error`: a connection that was reset or timed out while
    its answer was read. Each request gets a new answer, and each one is
    noted by its method."""
    first = len(BODY) // 2

    class Broken:
        """The answer of the store that breaks off while it is read."""

        code = status = 200
        msg = "Answered"

        def __init__(self):
            self._left = BODY[:first]

        def info(self):
            return email.message.Message()

        def read(self, size=-1):
            if not self._left:
                raise error
            got, self._left = self._left[:size], b""
            return got

        def close(self):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *given):
            return False

    class Opening(urllib.request.BaseHandler):
        handler_order = 100

        def http_open(self, request):
            asked.append(request.get_method())
            return Broken()

    monkeypatch.setattr(file_transfer, "_opener", lambda: urllib.request.build_opener(Opening()))


@pytest.mark.parametrize(
    "error",
    [
        ConnectionResetError(errno.ECONNRESET, "Connection reset by peer"),
        TimeoutError("The read timed out"),
    ],
    ids=["reset", "timed out"],
)
def test_a_download_whose_answer_breaks_off_while_it_is_read_is_tried_again(
    tmp_path, monkeypatch, pauses, error
):
    """The store answers with the first bytes of the file, and the
    connection is reset or times out while the answer is read. The file is
    tried again from its start, three times in all, and the error of the last
    try ends the download. Nothing is left in the folder of the download."""
    where = folder(tmp_path, ("a.bin", BODY))
    walked = file_transfer.walk(where)
    sha = walked.entries[0].sha256
    link = FileLink(0, "a.bin", len(BODY), sha, "http://of.the.test/of/the/link", {})
    absent = (FileRecord(0, "a.bin", len(BODY), sha),)
    asked: list[str] = []
    breaking(monkeypatch, error, asked)

    with pytest.raises(
        FileTransferError, match="answer of the file store could not be read"
    ) as failed:
        file_set_calls._files_sent(
            OnTheWire([link]),
            SET,
            0,
            absent,
            _taking(tmp_path, walked.entries),
            1,
            walked.entries,
            ask=file_set_calls.download_links,
        )

    assert str(failed.value).count(" It was tried 3 times.") == 1
    assert asked == ["GET"] * 3
    assert pauses.lengths == ABOUT
    assert [p.name for p in tmp_path.rglob("*") if p.is_file()] == ["a.bin"]


@pytest.mark.parametrize("way", ["send", "download"])
def test_the_error_after_the_last_try_is_the_one_of_the_last_try(
    store,  # noqa: F811
    served,  # noqa: F811
    tmp_path,
    ways,
    way,
    pauses,
):
    """The store answers 503 to the first two requests and 500 to the
    third. The error after the last try is the one of that try, with the
    status it got; the one of the first try is not raised."""
    answered: list = []

    def answering():
        store.then(status=503, times=2)
        store.then(status=500)
        answered.append(1)

    with pytest.raises(FileTransferError, match=" HTTP 500. It was tried 3 times.") as failed:
        ways(way, answering)

    assert answered == [1] and "503" not in str(failed.value)
    assert store.link_requests == [METHOD[way]] * 3
    assert pauses.lengths == ABOUT


def test_the_real_pause_between_two_tries_waits_and_ends_at_once_when_stopped(monkeypatch):
    """The pause between two tries of the SDK itself, with no stand-in: it
    waits about the time given, and it ends at once when the round is told
    to stop meanwhile."""
    monkeypatch.undo()
    halt, stopped = file_set_calls._halt, Event()

    began = time.monotonic()
    assert not halt(stopped, 0.05)
    assert 0.04 <= time.monotonic() - began < 5.0

    stopped.set()
    began = time.monotonic()
    assert halt(stopped, 30.0)
    assert time.monotonic() - began < 1.0

    stopped = Event()
    timer = threading.Timer(0.05, stopped.set)
    began = time.monotonic()
    timer.start()
    try:
        assert halt(stopped, 30.0)
        assert time.monotonic() - began < 5.0
    finally:
        timer.join(timeout=1.0)


def test_send_files_documents_a_file_not_read_and_a_link_not_sent():
    """The two `FileTransferError` cases of one try are in the public docstring."""
    documented = nest.send_files.__doc__
    assert documented is not None
    documented = " ".join(documented.split())
    assert "a file could not be read during its send" in documented
    assert "its link is one that no request can be made for" in documented


def test_download_files_documents_a_link_not_sent():
    """The matching public download docstring names the unrequestable-link case."""
    documented = nest.download_files.__doc__
    assert documented is not None
    assert "a link is one that no request can be made for" in " ".join(documented.split())
