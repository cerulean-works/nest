"""The answers of the stand-in of the service that a download asks (#527, PR 4b-2c):
the files of a page and the links to download them, on a file set made ready
by a send over the stand-in of the store. The answers are served by the real
calls of the Controller (`nest.file_set_rpc.FileSetRpc`)."""

import urllib.request

import pytest
from test_file_transfer_store import IDENT, folder, served, store  # noqa: F401 (fixtures)

import nest
from nest import file_set_calls, file_transfer
from nest.errors import FileSetNotFoundError, FileSetStateError
from nest.file_set_calls import _Act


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
