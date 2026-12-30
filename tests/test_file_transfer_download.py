"""The answers of the stand-in of the service that a download asks (#527, PR 4b-2c):
the files of a page and the links to download them, on a file set made ready
by a send over the stand-in of the store. The answers are served by the real
calls of the Controller (`nest.file_set_rpc.FileSetRpc`)."""

import urllib.request

import pytest
from test_file_transfer_store import (  # noqa: F401 (fixtures)
    IDENT,
    SET,
    folder,
    served,
    store,
)

import nest
from nest import file_set_calls, file_transfer
from nest.errors import FileSetBusyError, FileSetNotFoundError, FileSetStateError
from nest.file_set_calls import FileLink, FileRecord, _Act
from nest.proto import execution_pb2


def test_the_stand_in_answers_the_files_and_the_download_links_of_a_ready_set(
    served,  # noqa: F811
    tmp_path,
):
    """After a send, the stand-in answers as the service does for the same
    records: each record of the page with its place, path, size and SHA-256,
    and no page after the last; one link for each record, with no header and
    no page after. The pages are read before the answer of the files, as in
    the service. The store answers the bytes of the file to the link."""
    where = folder(tmp_path, ("a.bin", b"faces"), ("b/c.txt", b"of the test"))
    walked = file_transfer.walk(where)

    sent = nest.send_files(where)

    with _Act() as act:
        records, after = file_set_calls.files(act, sent.file_set_id, 0)
        links, next_after = file_set_calls.download_links(act, sent.file_set_id, 0)
    listed = [
        (place, entry.path, entry.size, entry.sha256) for place, entry in enumerate(walked.entries)
    ]
    assert [tuple(record.as_dict().values()) for record in records] == listed
    assert after is None
    assert [(link.place, link.path, link.size, link.sha256, link.headers) for link in links] == [
        row + ({},) for row in listed
    ]
    assert next_after is None
    assert [name for name, _, _ in served.service.calls][-3:] == [
        "pages",
        "manifest_page",
        "download_links",
    ]
    with urllib.request.urlopen(links[0].url) as answer:
        assert answer.read() == b"faces"


ANOTHER = "00000000-0000-4000-8000-000000000009"
"""The ID of a file set the stand-in of the service does not keep."""


@pytest.mark.parametrize(
    "state, number, ident, refused, text",
    [
        (
            "uploading",
            0,
            IDENT,
            FileSetStateError,
            "A file set that is uploading gives no file list and no download link",
        ),
        ("ready", 1, IDENT, FileSetStateError, "Page 1 of the manifest was not accepted"),
        ("ready", 0, ANOTHER, FileSetNotFoundError, "No file set with that ID"),
    ],
)
def test_the_stand_in_refuses_the_files_and_the_links_as_the_service_does(
    served,  # noqa: F811
    tmp_path,
    state,
    number,
    ident,
    refused,
    text,
):
    """The refusals of the service, with its words: a set that is not ready, a
    page the set has not, and a set that is not there. Both calls end so.
    """
    (tmp_path / "a.bin").write_bytes(b"faces")
    nest.send_files(tmp_path)
    served.service.state = state

    with _Act() as act:
        for call in (file_set_calls.files, file_set_calls.download_links):
            with pytest.raises(refused, match=text):
                call(act, ident, number)


class OnTheWire(_Act):
    """An `_Act` that answers a call that asks for links with the links of the test,
    as the wire carries them. Nothing leaves the test."""

    def __init__(self, links):
        self.links = links

    def send(self, name, request, **kwargs):
        del name, kwargs
        return execution_pb2.FileSetLinks(
            links=[
                execution_pb2.FileLink(
                    place=link.place,
                    path=link.path,
                    size=link.size,
                    sha256=link.sha256,
                    url=link.url,
                    headers=link.headers,
                )
                for link in self.links
                if link.place >= request.after
            ]
        )


@pytest.mark.parametrize(
    "call, words",
    [
        (file_set_calls.upload_links, "stored no file of page 0 in 3 rounds in a row"),
        (file_set_calls.download_links, "gave no byte of a file of page 0 in 3 rounds in a row"),
    ],
)
def test_the_error_after_three_empty_rounds_has_the_words_of_the_way(
    tmp_path, monkeypatch, call, words
):
    """Three rounds in a row store no file, or give no byte, and count no refusal:
    the pass over the page ends with `FileSetBusyError`. Its words follow the call
    that asks for the links: a send says the store stored no file; a download
    says it gave no byte. Both name the page and the count of rounds."""
    where = folder(tmp_path, ("a.bin", b"faces"))
    walked = file_transfer.walk(where)
    link = FileLink(0, "a.bin", 5, walked.entries[0].sha256, "https://store.invalid/l", {})
    absent = (FileRecord(0, "a.bin", 5, walked.entries[0].sha256),)
    ticks = [0.0]

    def later():
        """A clock that steps past the time a refusal counts in: no refusal
        counts then."""
        ticks[0] += file_set_calls.LINK_COUNTED_SECONDS + 1.0
        return ticks[0]

    def refused(link, stopped):
        del link, stopped
        raise FileSetBusyError("The store is busy.")

    monkeypatch.setattr(file_set_calls, "_now", later)
    with pytest.raises(FileSetBusyError, match=words) as failed:
        file_set_calls._files_sent(
            OnTheWire([link]), SET, 0, absent, refused, 1, walked.entries, ask=call
        )

    said = str(failed.value)
    assert "and no refusal of a link counted" in said
    assert "the store refuses them. Ask again later." in said
    assert ("stored no file" in said) is (call is file_set_calls.upload_links)
    assert ("gave no byte" in said) is (call is file_set_calls.download_links)
