"""The manifest of a file set (#527, part 2): the fixed examples, the cut of a file,
the rules of paths, the form of a page, hashing and the keys. The files are made in a
temporary directory; no store standing in for one, no network. A stand-in is used
only for the reading of a file and for the reader of a page."""

import hashlib
import os
import threading
import tracemalloc
from types import SimpleNamespace
from typing import cast

import pytest
from fine_timestamps import fine_directory

from nest import archive, manifest

MIB = 1024 * 1024
PART = 64 * MIB
ZERO = "0" * 64
ONE = hashlib.sha256(b"a").hexdigest()

# The fixed examples. Their bytes and hashes were computed once (2026-12-28) by a
# scratch script that imported hashlib and json only, not nest.manifest:
# - the bytes of each file were hashed with hashlib.sha256;
# - the file of two parts is 64 MiB of zero bytes and one more zero byte: its
#   first part is the hash of 64 MiB of zeros, its second the hash of one zero byte;
# - each record was written with json.dumps(ensure_ascii=False, sort_keys=True,
#   separators=(",", ":")), keys in the order of their names, and each page is its
#   records between {"files":[ and ],"page":<number>,"version":1} ;
# - a page hash is hashlib.sha256 of the page's bytes; the manifest hash is
#   hashlib.sha256 over the 32 raw bytes of the three page hashes, one after another.
NOTES_SHA = "7e8113385cec2a4eed88374a6a916f888bb8fcccb1761ba9cf843da2caa3838a"
STUDY_SHA = "18a1ce4ea1a89e3a4aef729b4ec6bd8f9bed61ba63674448f78257e3ce08585b"
ZEROS_SHA = "3b6a07d0d404fab4e23b6d34bc6696a6a312dd92821332385e5af7c01c421351"
ONE_ZERO_SHA = "6e340b9cffb37a989ca544e6bb780a2c78901d3fb33738768511a30617afa01d"
WEIGHTS_SHA = "91990977345985aaf03af1358f4f989d7eaf985b58529efb72f613c588f6599a"
PAGE_NOTES = (
    b'{"files":[{"path":"data/notes.txt","sha256":"7e8113385cec2a4eed88374a6a916f888bb8fcccb17'
    b'61ba9cf843da2caa3838a","size":14}],"page":0,"version":1}'
)
PAGE_WEIGHTS = (
    b'{"files":[{"part_size":67108864,"parts":["3b6a07d0d404fab4e23b6d34bc6696a6a312dd92821332'
    b'385e5af7c01c421351","6e340b9cffb37a989ca544e6bb780a2c78901d3fb33738768511a30617afa01d"],'
    b'"path":"data/weights.bin","sha256":"91990977345985aaf03af1358f4f989d7eaf985b58529efb72f6'
    b'13c588f6599a","size":67108865}],"page":1,"version":1}'
)
PAGE_STUDY = (
    b'{"files":[{"path":"\xc3\xa9tude/cas.txt","sha256":"18a1ce4ea1a89e3a4aef729b4ec6bd8f9bed6'
    b'1ba63674448f78257e3ce08585b","size":14}],"page":2,"version":1}'
)
PAGE_ALL = (
    b'{"files":[{"path":"data/notes.txt","sha256":"7e8113385cec2a4eed88374a6a916f888bb8fcccb17'
    b'61ba9cf843da2caa3838a","size":14},{"part_size":67108864,"parts":["3b6a07d0d404fab4e23b6d'
    b'34bc6696a6a312dd92821332385e5af7c01c421351","6e340b9cffb37a989ca544e6bb780a2c78901d3fb33'
    b'738768511a30617afa01d"],"path":"data/weights.bin","sha256":"91990977345985aaf03af1358f4f'
    b'989d7eaf985b58529efb72f613c588f6599a","size":67108865},{"path":"\xc3\xa9tude/cas.txt","s'
    b'ha256":"18a1ce4ea1a89e3a4aef729b4ec6bd8f9bed61ba63674448f78257e3ce08585b","size":14}],"p'
    b'age":0,"version":1}'
)

PAGE_HASHES = (
    "086d30a37f26ebfebfcfbb2fb42602411f198fdaccd9256bd1f64c470daa0fd8",
    "2eb672fe9962ea667d2e37c57c534f6cc746b217926cf25eb2283fbc08bce905",
    "a66679d2d37bb20f7b6d8198cf71aeb15aa0878516059f67359a21e2f991c40a",
)
MANIFEST_SHA = "7b48b1b640dd33851d5af129cf242fac09d2232773fc62cc7c0855d156e15a67"
ALL_SHA = "7b4d257e3db0200775ddf19384f28f9861771bcd8194d062e825f25cb1510891"


def example_entries():
    return [
        manifest.Entry("data/notes.txt", 14, NOTES_SHA),
        manifest.Entry("data/weights.bin", PART + 1, WEIGHTS_SHA, PART, (ZEROS_SHA, ONE_ZERO_SHA)),
        manifest.Entry("étude/cas.txt", 14, STUDY_SHA),
    ]


def entry(path, size=10, whole=ZERO):
    return manifest.Entry(path, size, whole)


def test_the_fixed_examples_keep_their_bytes():
    notes, weights, study = example_entries()
    assert manifest.page([notes], 0) == PAGE_NOTES
    assert manifest.page([weights], 1) == PAGE_WEIGHTS
    assert manifest.page([study], 2) == PAGE_STUDY
    # The three records fit on one page, so pages() gives one page holding all three.
    assert list(manifest.pages(example_entries())) == [PAGE_ALL]
    assert manifest.page_hash(PAGE_ALL) == ALL_SHA


def test_the_fixed_examples_read_back_to_the_same_entries():
    assert manifest.check_page(PAGE_NOTES) == [example_entries()[0]]
    assert manifest.check_page(PAGE_WEIGHTS) == [example_entries()[1]]
    assert manifest.check_page(PAGE_STUDY) == [example_entries()[2]]
    assert manifest.check_manifest([PAGE_NOTES, PAGE_WEIGHTS, PAGE_STUDY]) == example_entries()
    assert manifest.check_page(PAGE_ALL) == example_entries()


def test_the_fixed_examples_keep_their_hashes():
    hashes = [manifest.page_hash(data) for data in (PAGE_NOTES, PAGE_WEIGHTS, PAGE_STUDY)]
    assert hashes == list(PAGE_HASHES)
    assert manifest.manifest_hash(hashes) == MANIFEST_SHA
    # The same hash over the raw 32 bytes, not over the hex text.
    raw = b"".join(bytes.fromhex(text) for text in PAGE_HASHES)
    assert hashlib.sha256(raw).hexdigest() == MANIFEST_SHA


def test_the_manifest_hash_is_not_a_hash_of_the_hex_text():
    joined = "".join(PAGE_HASHES).encode()
    assert hashlib.sha256(joined).hexdigest() != MANIFEST_SHA
    with pytest.raises(ValueError, match="64 lowercase hex"):
        manifest.manifest_hash(["0" * 63])
    with pytest.raises(ValueError, match="64 lowercase hex"):
        manifest.manifest_hash([ZEROS_SHA.upper()])


@pytest.mark.parametrize(
    ("size", "parts", "part_size"),
    [
        (0, 1, 0),
        (1, 1, 1),
        (PART, 1, PART),
        (PART + 1, 2, PART),
        (10 * 1024**3, 160, PART),
        (625 * 1024**3, 10_000, PART),
        (625 * 1024**3 + 1, 9_847, 65 * MIB),
        (2**40, 9_987, 105 * MIB),
        (manifest.MAX_FILE_BYTES, 10_000, 5 * 1024**3),
    ],
)
def test_the_cut_follows_the_size_of_the_file(size, parts, part_size):
    assert manifest.cut(size) == (parts, part_size)
    assert (parts - 1) * part_size <= size <= parts * part_size
    assert part_size <= manifest.MAX_PART_BYTES


def test_the_cut_refuses_what_no_store_takes():
    for size in (manifest.MAX_FILE_BYTES + 1, manifest.MAX_FILE_BYTES * 2, -1, -PART):
        with pytest.raises(ValueError, match="negative" if size < 0 else "No file over"):
            manifest.cut(size)
    assert manifest.MAX_FILE_BYTES == 10_000 * 5 * 1024**3


@pytest.mark.parametrize(
    "path",
    [
        "",
        "/etc/passwd",
        "data\\weights.bin",
        "data//weights.bin",
        "./run.sh",
        "data/./weights.bin",
        "..",
        "data/../weights.bin",
        "data/..",
        "data/weights\x1f.bin",
        "data/weights\x7f.bin",
        "data/weights\x80.bin",
        "data/weights\x9f.bin",
        "x" * 256,
        "data/" + "x" * 256,
        "x" * 1025,
        "é" * 513,
        "data/\ud800.bin",
    ],
)
def test_a_path_that_is_refused(path):
    with pytest.raises(ValueError):
        manifest.check_path(path)


@pytest.mark.parametrize(
    "path",
    [
        "run.sh",
        ".hidden/config.yaml",
        "A.txt",
        "a.txt",
        "名前/ファイル.txt",
        "données/étude.txt",
        "data/weights\xa0bin",
        "x" * 255,
        "data/" + "x" * 254,
        "/".join(["x" * 204] * 5),
        "/".join(["é" * 102] * 5),
    ],
)
def test_a_path_that_is_allowed(path):
    assert manifest.check_path(path) == path


def test_two_names_that_differ_by_case_only_are_both_allowed():
    pages = list(manifest.pages([entry("A.txt"), entry("a.txt")]))
    assert [found.path for found in manifest.check_manifest(pages)] == ["A.txt", "a.txt"]


def test_pages_refuse_what_the_rules_between_paths_refuse():
    for paths, words in [
        (["a", "a"], "twice"),
        (["b", "a"], "comes before"),
        (["a", "a-b", "a/b"], "file and also a folder"),
        (["cafe\u0301", "caf\u00e9"], "twice after Unicode normalization"),
    ]:
        with pytest.raises(manifest.ManifestRefused, match=words):
            list(manifest.pages(entry(path) for path in paths))


def test_the_checks_between_paths_hold_across_pages():
    # a, a-b and a/b: a is a file and also a folder; a-b sorts between the two.
    first = manifest.page([entry("a"), entry("a-b")], 0)
    second = manifest.page([entry("a/b")], 1)
    with pytest.raises(manifest.InvalidManifest, match="file and also a folder"):
        manifest.check_manifest([first, second])
    same = manifest.page([entry("a")], 1)
    with pytest.raises(manifest.InvalidManifest, match="twice"):
        manifest.check_manifest([manifest.page([entry("a")], 0), same])
    spelled = manifest.page([entry("cafe\u0301")], 0)
    plain = manifest.page([entry("caf\u00e9")], 1)
    with pytest.raises(manifest.InvalidManifest, match="twice after Unicode normalization"):
        manifest.check_manifest([spelled, plain])
    back = manifest.page([entry("a")], 1)
    with pytest.raises(manifest.InvalidManifest, match="comes before"):
        manifest.check_manifest([manifest.page([entry("b")], 0), back])


def test_a_page_that_does_not_come_at_its_number_is_refused():
    late = manifest.page([entry("b")], 1)
    with pytest.raises(manifest.InvalidManifest, match="comes where page 0 is due"):
        manifest.check_manifest([late])
    twice = manifest.page([entry("a")], 0)
    with pytest.raises(manifest.InvalidManifest, match="comes where page 1 is due"):
        manifest.check_manifest([twice, twice])
    with pytest.raises(manifest.InvalidManifest, match="number outside 0 to 999"):
        manifest.check_page(manifest.page([], 1000))
    with pytest.raises(manifest.InvalidManifest, match="number outside 0 to 999"):
        manifest.check_page(manifest.page([], -1))


def test_a_file_set_of_more_than_100_000_files_is_refused():
    def entries():
        for number in range(100_001):
            yield entry(f"f/{number:06d}")

    with pytest.raises(manifest.ManifestRefused, match="more than 100000 files"):
        list(manifest.pages(entries()))
    # 101 pages of 1,000 records each, each made by page(), the form the sender writes.
    many = [
        manifest.page([entry(f"f/{number:06d}-{place:04d}") for place in range(1000)], number)
        for number in range(101)
    ]
    assert len(many) == 101
    with pytest.raises(manifest.InvalidManifest, match="more than 100000 files"):
        manifest.check_manifest(many)
    with pytest.raises(manifest.InvalidManifest, match="more than 1000 pages"):
        manifest.check_manifest([manifest.page([], number) for number in range(1001)])


def test_pages_that_are_over_128_mib_together_are_refused():
    # No real file set of that size is made. Every record holds the 10,000 parts of
    # a file at the largest size, about 671,000 bytes, so pages() puts one record on
    # each page; 201 such pages come to about 135 MB. The sender refuses at the
    # page that takes the total over 128 MiB; the Controller refuses the same pages.
    parts = (ZERO,) * 10_000

    def biggest(number):
        return manifest.Entry(f"w/{number:04d}", manifest.MAX_FILE_BYTES, ZERO, 5 * 1024**3, parts)

    made = [manifest.page([biggest(number)], number) for number in range(201)]
    assert len(made[0]) < manifest.PAGE_BYTES
    assert sum(len(data) for data in made) > manifest.SET_MANIFEST_BYTES
    with pytest.raises(manifest.ManifestRefused, match="over 134217728 bytes"):
        list(manifest.pages(biggest(number) for number in range(201)))
    with pytest.raises(manifest.InvalidManifest, match="over 134217728 bytes together"):
        manifest.check_manifest(made)
    # Without the pages that take the total over 128 MiB, the same pages are read.
    total, under = 0, []
    for data in made:
        if total + len(data) > manifest.SET_MANIFEST_BYTES:
            break
        total += len(data)
        under.append(data)
    assert len(under) == 200
    assert len(manifest.check_manifest(under)) == 200
    # The total is checked before a page is read: a page that is not a page at all
    # takes the total over the limit and is refused for the total, not for its form.
    over = under + [b" " * manifest.PAGE_BYTES]
    assert sum(len(data) for data in over) > manifest.SET_MANIFEST_BYTES
    with pytest.raises(manifest.InvalidManifest, match="over 134217728 bytes together"):
        manifest.check_manifest(over)


GOOD = manifest.page([entry("a")], 0)
RECORD = b'{"path":"a","sha256":"' + ZERO.encode() + b'","size":10}'


def test_a_page_is_read_back():
    assert manifest.check_page(GOOD) == [entry("a")]
    assert manifest.check_manifest([GOOD]) == [entry("a")]


def test_the_number_of_a_page_is_read_with_its_records():
    seventh = manifest.page([entry("a")], 7)
    assert manifest.read_page(seventh) == ([entry("a")], 7)
    with pytest.raises(manifest.InvalidManifest):
        manifest.read_page(b"not a page")


@pytest.mark.parametrize(
    ("data", "word"),
    [
        (b'{"files":[' + RECORD + b'],"page": 0,"version":1}', "exact form"),
        (b'{"files":[' + RECORD + b'],"page":0, "version":1}', "exact form"),
        (b'{"files":[],"page":0,"files":[' + RECORD + b'],"page":0,"version":1}', "twice"),
        (b'{"extra":1,"files":[' + RECORD + b'],"page":0,"version":1}', "missing or not allowed"),
        (b'{"files":[' + RECORD + b'],"page":0}', "missing or not allowed"),
        (b'{"page":0,"files":[' + RECORD + b'],"version":1}', "exact form"),
        (GOOD.replace(b'"size":10', b'"size":1.0'), "plain whole number"),
        (GOOD.replace(b'"size":10', b'"size":1e3'), "plain whole number"),
        (GOOD.replace(b'"size":10', b'"size":-1'), "number of bytes"),
        (GOOD.replace(b'"size":10', b'"size":true'), "number of bytes"),
        (GOOD.replace(b'"path":"a"', b'"path":"\\u0061"'), "exact form"),
        (GOOD[:-1] + b"2}", "version 1"),
        (GOOD.replace(b'"version":1}', b'"version":"1"}'), "version 1"),
        (b'{"files":[1],"page":0,"version":1}', "not an object"),
        (b"{]", "Expecting"),
        (b"\xff" + GOOD, "utf-8"),
        (GOOD + b"\n", "exact form"),
        (b" " * (manifest.PAGE_BYTES + 1), "over 1048576 bytes"),
        (manifest.page([entry("a")] * 1001, 0), "more than 1000 records"),
        (manifest.page([entry("a"), entry("a")], 0), "twice"),
        (manifest.page([entry("b"), entry("a")], 0), "comes before"),
    ],
    ids=[
        "a space outside strings",
        "a space before a key",
        "a key given twice",
        "an unknown key",
        "a missing key",
        "a key out of order",
        "1.0",
        "1e3",
        "-1",
        "true for a size",
        "a letter written as an escape",
        "another version",
        "the version as text",
        "a record that is not an object",
        "not JSON",
        "not UTF-8",
        "a line break at the end",
        "a page over 1 MiB",
        "more than 1,000 records",
        "the same path twice on a page",
        "paths out of order on a page",
    ],
)
def test_a_page_that_is_not_in_the_exact_form_is_refused(data, word):
    with pytest.raises(manifest.InvalidManifest, match=word):
        manifest.check_page(data)
    with pytest.raises(manifest.InvalidManifest, match=word):
        manifest.check_manifest([data])


@pytest.mark.parametrize(
    ("size", "word"),
    [
        (manifest.PART_BYTES + 1, "no list of parts"),
        (manifest.PART_BYTES * 3 + 5, "no list of parts"),
    ],
)
def test_a_file_over_one_part_with_no_list_of_parts_is_refused(size, word):
    with pytest.raises(manifest.InvalidManifest, match=word):
        manifest.check_page(manifest.page([entry("a", size)], 0))


def test_a_record_whose_parts_do_not_follow_its_size_is_refused():
    size = manifest.PART_BYTES + 1
    part, parts = manifest.PART_BYTES, (ZERO, ZERO)
    cases = [
        (manifest.Entry("a", size, ZERO, part + manifest.MiB, parts), "part size"),
        (manifest.Entry("a", size, ZERO, part, (ZERO,)), "number of parts"),
        (manifest.Entry("a", size, ZERO, part, parts + (ZERO,)), "number of parts"),
        (manifest.Entry("a", size, ZERO, part, (ZERO, ZERO[:-1])), "64 lowercase"),
    ]
    for record, word in cases:
        with pytest.raises(manifest.InvalidManifest, match=word):
            manifest.check_page(manifest.page([record], 0))


def test_a_hash_that_is_not_64_lowercase_hex_letters_is_refused():
    letters = ZEROS_SHA
    for whole in (letters[:-1], letters + "0", letters.upper(), letters.replace("a", "g", 1)):
        with pytest.raises(manifest.InvalidManifest, match="64 lowercase"):
            manifest.check_page(manifest.page([entry("a", 10, whole)], 0))


def test_a_page_ends_at_1000_records_or_1_mib_and_a_record_is_never_split():
    small = [entry(f"f/{number:06d}", 10, ZERO) for number in range(1001)]
    made = list(manifest.pages(small))
    assert [len(manifest.check_page(data)) for data in made] == [1000, 1]

    # A record of 10,000 parts is about 673,000 bytes: two such records do not fit
    # on one page, small records fit beside one of them, and no record is split.
    def large(name):
        return manifest.Entry(name, manifest.MAX_FILE_BYTES, ZERO, 5 * 1024**3, (ZERO,) * 10_000)

    mixed = [
        entry("a.bin"),
        entry("b.txt"),
        entry("c.bin"),
        entry("d.txt"),
        large("weights-a.bin"),
        large("weights-b.bin"),
    ]
    made = list(manifest.pages(mixed))
    assert [len(manifest.check_page(data)) for data in made] == [5, 1]
    assert max(len(data) for data in made) < manifest.PAGE_BYTES
    assert manifest.check_manifest(made) == sorted(mixed, key=lambda record: record.path.encode())


def zeros(count):
    # The SHA-256 of `count` zero bytes, read in blocks of 1 MiB.
    whole = hashlib.sha256()
    block = bytes(MIB)
    for _ in range(count // MIB):
        whole.update(block)
    whole.update(bytes(count % MIB))
    return whole.hexdigest()


def sparse(path, size):
    # A sparse file of `size` zero bytes: the file system writes no block for them.
    with open(path, "wb") as handle:
        handle.truncate(size)
    return path


def test_hash_file_reads_a_small_file(tmp_path):
    data = b"Meet at noon.\n"
    path = tmp_path / "data" / "notes.txt"
    path.parent.mkdir()
    path.write_bytes(data)
    found = manifest.hash_file(path.parent.parent, "data/notes.txt")
    assert found == manifest.Entry("data/notes.txt", 14, hashlib.sha256(data).hexdigest())
    assert found.part_size is None and found.parts == ()


def test_hash_file_reads_an_empty_file(tmp_path):
    path = tmp_path / "empty"
    path.write_bytes(b"")
    found = manifest.hash_file(path.parent, "empty")
    assert found == manifest.Entry("empty", 0, hashlib.sha256(b"").hexdigest())


def test_hash_file_cuts_at_64_mib(tmp_path):
    found = manifest.hash_file(sparse(tmp_path / "one.part", PART).parent, "one.part")
    assert found == manifest.Entry("one.part", PART, zeros(PART))
    found = manifest.hash_file(sparse(tmp_path / "two.parts", PART + 1).parent, "two.parts")
    assert found == manifest.Entry(
        "two.parts", PART + 1, zeros(PART + 1), PART, (zeros(PART), zeros(1))
    )
    found = manifest.hash_file(sparse(tmp_path / "three.parts", 2 * PART + 7).parent, "three.parts")
    assert (found.part_size, found.parts) == (PART, (zeros(PART), zeros(PART), zeros(7)))


def test_hash_file_refuses_a_file_over_the_largest_size(tmp_path, monkeypatch):
    # No file of the largest size can be made on the file system here, so the
    # largest size is lowered to 1 MiB. The file is real, and so is its look.
    monkeypatch.setattr(manifest, "MAX_FILE_BYTES", MIB)
    with pytest.raises(manifest.ManifestRefused, match="No file over 1048576 bytes"):
        manifest.hash_file(sparse(tmp_path / "too.big", MIB + 1).parent, "too.big")
    assert manifest.hash_file(sparse(tmp_path / "fits", MIB).parent, "fits").size == MIB


def test_hash_file_refuses_a_link(tmp_path):
    (tmp_path / "inside.txt").write_bytes(b"inside")
    link = tmp_path / "link.txt"
    link.symlink_to(tmp_path / "inside.txt")
    with pytest.raises(manifest.ManifestRefused, match="symbolic link"):
        manifest.hash_file(link.parent, "link.txt")
    broken = tmp_path / "broken.txt"
    broken.symlink_to(tmp_path / "gone.txt")
    with pytest.raises(manifest.ManifestRefused, match="symbolic link"):
        manifest.hash_file(broken.parent, "broken.txt")
    assert manifest.hash_file((tmp_path / "inside.txt").parent, "inside.txt").size == 6


@pytest.mark.parametrize("by_handle", [True, False], ids=["by handle", "by path"])
def test_a_folder_of_the_path_that_is_a_link_or_a_file_is_refused_by_its_path(
    tmp_path, monkeypatch, by_handle
):
    """A folder of the path changed into a link to a folder outside, or into a
    file: the file of the same name in the folder outside is not opened. The
    error names the folder in the folder and nothing of the place the link
    points to. The same by path, for a system where a file cannot be opened
    through a handle of a folder."""
    monkeypatch.setattr(manifest, "BY_HANDLE", by_handle)
    root = tmp_path / "folder"
    (root / "data").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "notes.txt").write_bytes(b"outside")
    opened: list[str] = []
    real = os.open

    def opening(path, *args, **kwargs):
        opened.append(os.path.basename(os.fspath(path)))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", opening)
    (root / "notes.txt").write_bytes(b"notes")
    assert manifest.hash_file(root, "notes.txt").size == 5
    opened.clear()

    (root / "data").rmdir()
    (root / "data").symlink_to(outside, target_is_directory=True)
    with pytest.raises(
        manifest.ManifestRefused, match="^The folder data is a symbolic link"
    ) as refused:
        manifest.hash_file(root, "data/notes.txt")

    assert "outside" not in str(refused.value) and "notes.txt" not in opened

    (root / "data").unlink()
    (root / "data").write_bytes(b"now a file")
    opened.clear()
    if by_handle:
        with pytest.raises(manifest.ManifestRefused, match="^The path data is not a folder.$"):
            manifest.hash_file(root, "data/notes.txt")
    else:
        # By path the system says it, as before.
        with pytest.raises(NotADirectoryError):
            manifest.hash_file(root, "data/notes.txt")
    # By path the file is opened by its name; by handle the folder before it ends it.
    assert ("notes.txt" in opened) is (not by_handle)


def test_a_link_two_levels_under_the_root_is_refused_by_its_path_where_no_handle_can_be_used(
    tmp_path, monkeypatch
):
    """By path, each folder of the path is looked at for a link, not the first
    one only. A folder two levels under the root, with a folder under it, is
    changed into a link to a folder outside: it is refused by its path, and
    the link is not followed to the folder under it. The error names the
    folder in the folder and nothing of the place the link points to."""
    monkeypatch.setattr(manifest, "BY_HANDLE", False)
    root = tmp_path / "folder"
    (root / "data" / "more" / "leaf").mkdir(parents=True)
    outside = tmp_path / "outside"
    (outside / "leaf" / "notes.txt").parent.mkdir(parents=True)
    (outside / "leaf" / "notes.txt").write_bytes(b"outside")
    leaf = os.fspath(root / "data" / "more" / "leaf")
    assert manifest.open_folder(root, "data/more/leaf") == leaf
    looked: list[str] = []
    real = os.stat

    def stating(path, *args, **kwargs):
        looked.append(os.path.basename(os.fspath(path)))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", stating)
    (root / "data" / "more").rename(tmp_path / "moved")
    (root / "data" / "more").symlink_to(outside, target_is_directory=True)
    with pytest.raises(
        manifest.ManifestRefused, match="^The folder data/more is a symbolic link"
    ) as refused:
        manifest.open_folder(root, "data/more/leaf")

    assert "outside" not in str(refused.value)
    # The folder under the link is not looked for through the link.
    assert "leaf" not in looked and leaf not in looked
    with pytest.raises(manifest.ManifestRefused, match="^The folder data/more is a symbolic link"):
        manifest.hash_file(root, "data/more/leaf/notes.txt")
    # The folder above the link is still opened by its path.
    assert manifest.open_folder(root, "data") == os.fspath(root / "data")


@pytest.mark.parametrize("by_handle", [True, False], ids=["by handle", "by path"])
def test_a_folder_is_opened_through_a_handle_by_which_its_entries_are_listed(
    tmp_path, monkeypatch, by_handle
):
    """`open_folder` answers the handle of a folder under the root, through
    which its entries are listed. A link in the place of that folder, and a
    file, are refused by the path of the folder, and nothing of the place the
    link points to is named. The same by path, for a system where a folder
    cannot be opened through a handle."""
    monkeypatch.setattr(manifest, "BY_HANDLE", by_handle)
    root = tmp_path / "folder"
    (root / "data" / "more").mkdir(parents=True)
    (root / "data" / "more" / "notes.txt").write_bytes(b"notes")
    (root / "data" / "empty").mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "notes.txt").write_bytes(b"outside")

    for relative, names in [
        ("", ["data"]),
        ("data", ["empty", "more"]),
        ("data/more", ["notes.txt"]),
    ]:
        folder = manifest.open_folder(root, relative)
        assert isinstance(folder, int) is by_handle
        try:
            with os.scandir(folder) as found:
                assert sorted(entry.name for entry in found) == names
        finally:
            # By handle the answer is closed; by path it is the path of the folder.
            if isinstance(folder, int):
                os.close(folder)

    # The folder with no file in it is changed into a link, then into a file.
    more = root / "data" / "empty"
    more.rmdir()
    more.symlink_to(outside, target_is_directory=True)
    with pytest.raises(
        manifest.ManifestRefused, match="^The folder data/empty is a symbolic link"
    ) as refused:
        manifest.open_folder(root, "data/empty")
    assert "outside" not in str(refused.value)

    more.unlink()
    more.write_bytes(b"now a file")
    with pytest.raises(manifest.ManifestRefused, match="^The path data/empty is not a folder.$"):
        manifest.open_folder(root, "data/empty")

    with pytest.raises(manifest.ManifestRefused, match="^The folder data/none could not be read"):
        manifest.open_folder(root, "data/none")
    with pytest.raises(OSError, match="No such file"):
        manifest.open_folder(root.parent / "gone", "")


def test_hash_file_refuses_a_folder_and_a_path_that_is_refused(tmp_path):
    with pytest.raises(manifest.ManifestRefused, match="not a regular file"):
        manifest.hash_file(tmp_path.parent, tmp_path.name)
    path = tmp_path / "notes.txt"
    path.write_bytes(b"notes")
    with pytest.raises(manifest.ManifestRefused, match="empty name"):
        manifest.hash_file(path.parent, "data//notes.txt")
    with pytest.raises(FileNotFoundError):
        manifest.hash_file(tmp_path, "gone.txt")


def test_the_keys_of_a_file_set_pass_the_key_check():
    set_id = "00000000-0000-4000-8000-000000000000"
    """The place has a fixed width of six digits, so that the keys of the files
    of a set come in the order of their places."""
    assert manifest.object_key(set_id, 0) == f"sets/{set_id}/files/000000"
    assert manifest.object_key(set_id, 123) == f"sets/{set_id}/files/000123"
    assert manifest.object_key(set_id, 99_999) == f"sets/{set_id}/files/099999"
    keys = [manifest.object_key(set_id, place) for place in (0, 1, 12, 999, 99_999)]
    assert keys == sorted(keys)
    assert manifest.page_key(set_id, 0, ZERO) == f"sets/{set_id}/pages/0-{ZERO}"
    assert manifest.page_key(set_id, 999, ZERO) == f"sets/{set_id}/pages/999-{ZERO}"
    for key in (
        manifest.object_key(set_id, 0),
        manifest.object_key(set_id, 99_999),
        manifest.page_key(set_id, 999, ZERO),
    ):
        assert archive.check_key(key) == key


def test_the_key_of_a_page_holds_the_hash_of_64_lowercase_hex_letters_only():
    set_id = "00000000-0000-4000-8000-000000000000"
    # A value that is not text reaches the check untyped.
    for sha256 in ("A" * 64, "0" * 63, "0" * 65, "g" * 64, "", cast(str, None)):
        with pytest.raises(ValueError, match="64 lowercase hex letters"):
            manifest.page_key(set_id, 0, sha256)


def test_a_key_with_another_id_or_a_negative_place_is_refused():
    for set_id in (".hidden", "a/b", "", "with space"):
        with pytest.raises(ValueError):
            manifest.object_key(set_id, 0)
    # A number that is not a whole number reaches the check untyped.
    for number in (-1, True, cast(int, 1.0)):
        with pytest.raises(ValueError, match="whole number from 0"):
            manifest.page_key("abc", number, ZERO)
        with pytest.raises(ValueError, match="whole number from 0"):
            manifest.object_key("abc", number)


@pytest.mark.parametrize("shape", ["arrays", "objects"])
def test_a_page_nested_too_deeply_for_the_json_reader_is_refused(shape):
    # 100,000 levels, in 200,001 bytes or so, under 1 MiB. The reason is not
    # checked: the depth where the reader of Python stops with RecursionError
    # depends on the machine. On some, it reads the page to the end, and the
    # page is then refused for its keys. The readers answer InvalidManifest
    # either way, and never another error.
    open_bytes, close_bytes = (b"[", b"]") if shape == "arrays" else (b'{"a":', b"}")
    data = open_bytes * 100_000 + b"0" + close_bytes * 100_000
    assert len(data) < manifest.PAGE_BYTES
    for read in (manifest.check_page, lambda page: manifest.check_manifest([page])):
        with pytest.raises(manifest.InvalidManifest):
            read(data)


@pytest.mark.parametrize("shape", ["arrays", "objects"])
def test_a_page_nested_within_what_the_json_reader_reads_is_refused(shape):
    # 2,000 levels, which the reader of Python reads on every machine.
    open_bytes, close_bytes = (b"[", b"]") if shape == "arrays" else (b'{"a":', b"}")
    data = open_bytes * 2_000 + b"0" + close_bytes * 2_000
    for read in (manifest.check_page, lambda page: manifest.check_manifest([page])):
        with pytest.raises(manifest.InvalidManifest):
            read(data)


def test_the_error_of_the_json_reader_on_a_deep_page_is_refused(monkeypatch):
    # The branch that turns the RecursionError of the reader into InvalidManifest
    # is shown with a stand-in for the reader, as the depth where the reader of
    # Python stops depends on the machine. The page is of the right form, so the
    # refusal comes from the stand-in alone.
    data = manifest.page([manifest.Entry("a", 1, ONE)], 0)
    entry = manifest.Entry("a", 1, ONE)
    assert manifest.check_page(data) == [entry]
    assert manifest.check_manifest([data]) == [entry]

    def reader_that_stops(text, **options):
        raise RecursionError("The reader stopped.")

    monkeypatch.setattr(manifest, "json", SimpleNamespace(loads=reader_that_stops))
    for read in (manifest.check_page, lambda page: manifest.check_manifest([page])):
        with pytest.raises(manifest.InvalidManifest, match="nested"):
            read(data)


@pytest.mark.parametrize("size", [0, 1, manifest.PART_BYTES])
def test_a_file_of_one_part_with_a_list_of_parts_is_refused(size):
    # The format has one way to write a file of one part: no part_size and no parts,
    # even when both agree with the size of the file.
    assert manifest.cut(size) == (1, size)
    data = manifest.page([manifest.Entry("a", size, ZERO, size, (ZERO,))], 0)
    for read in (manifest.check_page, lambda page: manifest.check_manifest([page])):
        with pytest.raises(manifest.InvalidManifest, match="one part and has a list of parts"):
            read(data)


@pytest.fixture
def fine_path(tmp_path):
    """The change time must differ between two writes in the same second."""
    with fine_directory(tmp_path) as directory:
        yield directory


def test_hash_file_refuses_a_rewrite_of_the_first_part_during_the_read(fine_path, monkeypatch):
    # A stand-in for the reading of the file acts in the middle of the read, where
    # the test itself cannot: after the first block of 1 MiB was read, it writes
    # other bytes over the first MiB of the file and puts the old modification time
    # back. Nothing else is replaced: the file, its size, the opening and the two
    # looks at the file are the module's own.
    path = fine_path / "rewritten.bin"
    path.write_bytes(bytes(2 * MIB + 5))
    before = path.stat()
    real_fdopen = os.fdopen

    class Reading:
        def __init__(self, handle):
            self.handle = real_fdopen(handle, "rb")
            self.reads = 0

        def read(self, count):
            data = self.handle.read(count)
            self.reads += 1
            if self.reads == 1:
                with open(path, "r+b") as writer:
                    writer.write(b"x" * MIB)
                os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
            return data

        def fileno(self):
            return self.handle.fileno()

        def __enter__(self):
            self.handle.__enter__()
            return self

        def __exit__(self, *args):
            return self.handle.__exit__(*args)

    reading = Reading(os.open(path, os.O_RDONLY))

    def fdopen(handle, mode):
        os.close(handle)
        return reading

    monkeypatch.setattr(manifest.os, "fdopen", fdopen)
    assert path.read_bytes()[:MIB] == bytes(MIB)
    with pytest.raises(manifest.ManifestRefused, match="changed while it was read"):
        manifest.hash_file(path.parent, "rewritten.bin")
    assert reading.reads == 4  # two blocks of 1 MiB, 5 bytes, then the end of the file
    assert path.stat().st_mtime_ns == before.st_mtime_ns
    assert path.stat().st_ctime_ns != before.st_ctime_ns


def test_hash_file_stops_reading_when_the_file_grows_during_the_read(tmp_path, monkeypatch):
    # A stand-in for the reading of the file makes the file grow for real after the
    # first block was read, by bytes written to its end. The look at the file is
    # the module's own. The reading stops at the block that goes past the size
    # read first: a third read would fail the test.
    path = tmp_path / "growing.txt"
    path.write_bytes(b"ab")
    real_fdopen = os.fdopen
    reads = []

    class Growing:
        def __init__(self, handle):
            self.handle = real_fdopen(handle, "rb")

        def read(self, count):
            data = self.handle.read(count)
            reads.append(data)
            if len(reads) == 1:
                with open(path, "ab") as writer:
                    writer.write(b"cde")
            return data

        def fileno(self):
            return self.handle.fileno()

        def __enter__(self):
            self.handle.__enter__()
            return self

        def __exit__(self, *args):
            return self.handle.__exit__(*args)

    monkeypatch.setattr(manifest.os, "fdopen", lambda handle, mode: Growing(handle))
    with pytest.raises(manifest.ManifestRefused, match="changed while it was read"):
        manifest.hash_file(path.parent, "growing.txt")
    assert reads == [b"ab", b"cde"]
    assert path.read_bytes() == b"abcde"


NANOS = 1_000_000_000


class Clock:
    """A stand-in for the clock of the machine and for the wait of `hash_file`:
    a wait moves the clock on and is kept in `waits`."""

    def __init__(self, monkeypatch, start):
        self.at = start
        self.waits = []
        self.after_wait = None
        """Called at the end of each wait, as a write during the wait would be."""
        self.ticks = start
        """The clock that never steps; only a wait moves it."""
        monkeypatch.setattr(manifest, "_now", lambda: self.at)
        monkeypatch.setattr(manifest, "_tick", lambda: self.ticks)
        monkeypatch.setattr(manifest, "_sleep", self.sleep)

    def sleep(self, seconds):
        self.waits.append(seconds)
        self.at += round(seconds * NANOS)
        self.ticks += round(seconds * NANOS)
        if self.after_wait is not None:
            self.after_wait()


class WholeSeconds:
    """A stand-in for what `fstat` says of the two times of a file: both are the
    second in which the file was last changed, as some file systems keep them,
    with no fraction. `rewrite` moves them to the second of the clock."""

    def __init__(self, monkeypatch, changed):
        self.changed = changed
        real = os.fstat

        def fstat(handle):
            found = real(handle)
            return SimpleNamespace(
                st_mode=found.st_mode,
                st_size=found.st_size,
                st_mtime_ns=self.changed,
                st_ctime_ns=self.changed,
            )

        monkeypatch.setattr(manifest.os, "fstat", fstat)

    def rewrite(self, clock):
        self.changed = clock.at // NANOS * NANOS


real_fdopen = os.fdopen


class Reading:
    """A stand-in for the reading of the file: the clock is kept at each read,
    and `change` is called after the first block was read."""

    def __init__(self, handle, clock, change=None):
        self.handle = real_fdopen(handle, "rb")
        self.clock, self.change, self.reads_at = clock, change, []

    def read(self, count):
        self.reads_at.append(self.clock.at)
        data = self.handle.read(count)
        if len(self.reads_at) == 1 and self.change is not None:
            self.change()
        return data

    def fileno(self):
        return self.handle.fileno()

    def __enter__(self):
        self.handle.__enter__()
        return self

    def __exit__(self, *args):
        return self.handle.__exit__(*args)


def read_with(monkeypatch, clock, change=None):
    """From now on a file is read through `Reading`. The list of the readings
    made is answered: the first is the one `hash_file` made."""
    reading = []

    def fdopen(handle, mode):
        reading.append(Reading(handle, clock, change))
        return reading[-1]

    monkeypatch.setattr(manifest.os, "fdopen", fdopen)
    return reading


def test_a_rewrite_inside_the_second_of_a_change_is_seen_on_whole_second_times(
    tmp_path, monkeypatch
):
    # The file changed inside the fifth second and is looked at 0.4 s later, as a
    # folder sent right after it was written is. The same number of bytes is
    # written over the file in the middle of the read: with the two times in
    # whole seconds, that rewrite leaves the size and the times as they were.
    # The first look waits for the file to be two seconds old, so the rewrite
    # lands in another second and is seen.
    path = tmp_path / "rewritten.bin"
    data = b"first bytes"
    path.write_bytes(data)
    clock = Clock(monkeypatch, 5 * NANOS + 400_000_000)
    times = WholeSeconds(monkeypatch, changed=5 * NANOS)

    def rewrite():
        with open(path, "r+b") as writer:
            writer.write(b"x" * len(data))
        times.rewrite(clock)

    reading = read_with(monkeypatch, clock, rewrite)
    with pytest.raises(manifest.ManifestRefused, match="changed while it was read"):
        manifest.hash_file(path.parent, "rewritten.bin")
    assert clock.waits == [1.6]
    assert path.read_bytes() == b"x" * len(data)
    assert reading[0].reads_at == [7 * NANOS] * 2  # the bytes, then the end of the file


def test_no_byte_is_read_during_the_wait(tmp_path, monkeypatch):
    path = tmp_path / "fresh.txt"
    path.write_bytes(b"fresh")
    clock = Clock(monkeypatch, 5 * NANOS + 400_000_000)
    WholeSeconds(monkeypatch, changed=5 * NANOS)
    reading = read_with(monkeypatch, clock)

    assert (
        manifest.hash_file(path.parent, "fresh.txt").sha256 == hashlib.sha256(b"fresh").hexdigest()
    )

    assert clock.waits == [1.6]
    # The bytes, then the end of the file: both were asked for once the wait ended.
    assert reading[0].reads_at == [7 * NANOS, 7 * NANOS]


def test_a_file_two_seconds_old_is_not_waited_for_and_one_younger_is(tmp_path, monkeypatch):
    path = tmp_path / "old.txt"
    path.write_bytes(b"old")
    entry = manifest.Entry("old.txt", 3, hashlib.sha256(b"old").hexdigest())
    changed = 8 * NANOS

    clock = Clock(monkeypatch, changed + 2 * NANOS)
    WholeSeconds(monkeypatch, changed=changed)
    assert manifest.hash_file(path.parent, "old.txt") == entry
    assert clock.waits == []

    clock = Clock(monkeypatch, changed + 2 * NANOS - 1)
    WholeSeconds(monkeypatch, changed=changed)
    assert manifest.hash_file(path.parent, "old.txt") == entry
    assert clock.waits == [1e-9]


def test_a_wait_longer_than_three_seconds_ends_with_the_file_refused(tmp_path, monkeypatch):
    path = tmp_path / "still.bin"
    path.write_bytes(b"still")
    refused = "changed less than 2 seconds ago. Send it again later"

    # The change time of the file is an hour ahead of the clock: the wait would
    # stand for an hour, and none stands.
    clock = Clock(monkeypatch, 10 * NANOS)
    WholeSeconds(monkeypatch, changed=(10 + 3600) * NANOS)
    with pytest.raises(manifest.ManifestRefused, match=refused):
        manifest.hash_file(path.parent, "still.bin")
    assert clock.waits == []

    # The file is written again during its wait: the wait that follows would
    # stand past the bound. The first wait stood and is the only one.
    clock = Clock(monkeypatch, 5 * NANOS + 400_000_000)
    times = WholeSeconds(monkeypatch, changed=5 * NANOS)
    clock.after_wait = lambda: times.rewrite(clock)
    with pytest.raises(manifest.ManifestRefused, match=refused):
        manifest.hash_file(path.parent, "still.bin")
    assert clock.waits == [1.6]


def test_a_page_of_deep_paths_is_read_and_the_rule_of_a_file_and_its_folder_holds():
    # The page of the first review: 100 paths of 500 folders each. The Controller
    # reads it within the limits of the format. This test checks what is read,
    # not the memory; the next one holds a bound on the memory.
    data = manifest.page(
        [entry(f"{number:04d}/" + "a/" * 500 + "file") for number in range(100)], 1
    )
    assert len(data) < manifest.PAGE_BYTES
    found = manifest.check_manifest([manifest.page([entry("!first")], 0), data])
    assert len(found) == 101 and len(found[-1].parts) == 0
    # The rule of a file and its folder still holds with deep paths, on both sides:
    # `0000` is a file, and every deep path then has that file for its folder.
    deep = "0000/" + "a/" * 500 + "file"
    with pytest.raises(manifest.ManifestRefused, match="file and also a folder"):
        list(manifest.pages([entry("0000"), entry(deep)]))
    with pytest.raises(manifest.InvalidManifest, match="file and also a folder"):
        manifest.check_manifest([manifest.page([entry("0000")], 0), data])


def test_deep_paths_are_read_and_written_under_a_memory_bound():
    # The page of the second review: 900 paths of 1,024 bytes, each `NNNNNN/a/a/...`,
    # about 1 MB to a page; three pages. The code that kept every folder of every
    # path in a set took 339 MB of memory for one such page. The bound has room:
    # 50 MB for each page, for the Controller's reading and for the sender's writing.
    def deep(number):
        path = f"{number:06d}/" + "a/" * 508 + "a"
        assert len(path.encode()) == manifest.PATH_BYTES
        return entry(path)

    entries = [deep(number) for number in range(2_700)]
    made = [manifest.page(entries[sheet * 900 : (sheet + 1) * 900], sheet) for sheet in range(3)]
    assert all(manifest.PAGE_BYTES // 2 < len(data) <= manifest.PAGE_BYTES for data in made)
    bound = 50 * MIB * len(made)
    for work, count in (
        (lambda: manifest.check_manifest(made), 2_700),
        (lambda: list(manifest.pages(entries)), 3),
    ):
        tracemalloc.start()
        try:
            found = work()
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        assert len(found) == count
        assert peak < bound, peak


def test_a_manifest_with_no_page_is_refused():
    with pytest.raises(manifest.InvalidManifest, match="has no page"):
        manifest.check_manifest([])
    with pytest.raises(manifest.InvalidManifest, match="has no page"):
        manifest.check_manifest(iter(()))


def test_a_page_with_no_record_is_allowed_only_as_the_only_page():
    empty = manifest.page([], 0)
    # A file set with no file has one page with no record.
    assert list(manifest.pages([])) == [empty]
    assert manifest.check_manifest([empty]) == []
    later = manifest.page([entry("a")], 1)
    with pytest.raises(manifest.InvalidManifest, match="only as the only page"):
        manifest.check_manifest([empty, later])
    with pytest.raises(manifest.InvalidManifest, match="only as the only page"):
        manifest.check_manifest([manifest.page([entry("a")], 0), manifest.page([], 1)])
    with pytest.raises(manifest.InvalidManifest, match="only as the only page"):
        manifest.check_manifest([empty, manifest.page([], 1)])


@pytest.mark.parametrize(
    "data",
    [
        b'{"files":[],"page":0,"version":1}',
        b'{"files":[],"page":0,"version":1}'.decode(),
        None,
        bytearray(b"page"),
        memoryview(b"page"),
        7,
    ],
    ids=["bytes", "str", "None", "bytearray", "memoryview", "int"],
)
def test_a_page_that_is_not_bytes_is_refused(data):
    for read in (manifest.check_page, lambda page: manifest.check_manifest([page])):
        if type(data) is bytes:
            assert read(data) == []
        else:
            with pytest.raises(manifest.InvalidManifest, match="bytes and nothing else"):
                read(data)


def test_a_key_refuses_a_place_past_the_last_one_of_the_format():
    set_id = "00000000-0000-4000-8000-000000000000"
    assert manifest.object_key(set_id, manifest.SET_FILES - 1) == (f"sets/{set_id}/files/099999")
    assert manifest.page_key(set_id, manifest.SET_PAGES - 1, ZERO) == (
        f"sets/{set_id}/pages/999-{ZERO}"
    )
    for make, last in (
        (manifest.object_key, manifest.SET_FILES),
        (lambda ident, number: manifest.page_key(ident, number, ZERO), manifest.SET_PAGES),
    ):
        for number in (10**30, last, last + 1):
            with pytest.raises(ValueError, match="past the last one"):
                make(set_id, number)


NFD = "cafe\u0301"
NFC = "caf\u00e9"


@pytest.mark.parametrize(("file", "folder"), [(NFD, NFC), (NFC, NFD), (NFD, NFD), (NFC, NFC)])
def test_a_file_and_a_folder_with_one_name_in_two_spellings_are_refused(file, folder):
    # Both orders are tried, in the order of bytes: the file before the folder's
    # child, and the child before the file, as the decomposed name sorts before
    # the composed one.
    paths = sorted([entry(file), entry(f"{folder}/x")], key=lambda record: record.path.encode())
    assert paths[0].path.encode() < paths[1].path.encode()
    with pytest.raises(manifest.ManifestRefused, match="file and also a folder"):
        list(manifest.pages(paths))
    one = manifest.page(paths, 0)
    for read in (manifest.check_page, lambda made: manifest.check_manifest([made])):
        with pytest.raises(manifest.InvalidManifest, match="file and also a folder"):
            read(one)
    two = [manifest.page(paths[:1], 0), manifest.page(paths[1:], 1)]
    with pytest.raises(manifest.InvalidManifest, match="file and also a folder"):
        manifest.check_manifest(two)


def test_two_paths_that_differ_only_after_normalization_are_refused_under_two_spellings():
    # The folder's child spelled in the decomposed way comes first in the order
    # of bytes, then the same child spelled in the composed way.
    paths = [entry(f"{NFD}/x"), entry(f"{NFC}/x")]
    assert paths[0].path.encode() < paths[1].path.encode()
    with pytest.raises(manifest.ManifestRefused, match="twice after Unicode normalization"):
        list(manifest.pages(paths))
    one = manifest.page(paths, 0)
    for read in (manifest.check_page, lambda made: manifest.check_manifest([made])):
        with pytest.raises(manifest.InvalidManifest, match="twice after Unicode normalization"):
            read(one)
    two = [manifest.page(paths[:1], 0), manifest.page(paths[1:], 1)]
    with pytest.raises(manifest.InvalidManifest, match="twice after Unicode normalization"):
        manifest.check_manifest(two)


def test_the_bound_of_the_wait_holds_when_the_clock_steps_back(tmp_path, monkeypatch):
    """During the first wait the clock of the machine steps back one hour, and
    the file is written again. The wait that follows would stand for an hour
    on that clock: it is cut by the bound, which is counted on a clock that
    does not step. On the clock of the machine the wait that follows is but
    two seconds long, too short for a bound counted on it to cut: a bound
    counted there would let the wait stand for the hour."""
    path = tmp_path / "still.bin"
    path.write_bytes(b"still")
    refused = "changed less than 2 seconds ago. Send it again later"
    clock = Clock(monkeypatch, 5 * NANOS + 1_600_000_000)
    times = WholeSeconds(monkeypatch, changed=5 * NANOS)

    def during_wait():
        times.rewrite(clock)
        clock.at -= 3600 * NANOS

    clock.after_wait = during_wait

    with pytest.raises(manifest.ManifestRefused, match=refused):
        manifest.hash_file(path.parent, "still.bin")

    assert clock.waits == [0.4]


def test_a_name_that_is_no_utf_8_text_or_holds_a_line_break_is_named_in_an_escaped_form():
    """A name that is not UTF-8 text, or that holds a line break, is named in
    an error as an escape, so that the error stays one line and names the path."""
    with pytest.raises(ValueError) as refused:
        manifest.check_path("a\udcffb")

    assert str(refused.value) == "The path a\\udcffb is not UTF-8 text."

    with pytest.raises(ValueError) as refused:
        manifest.check_path("a\nb")

    assert str(refused.value) == "The path a\\x0ab has a control character in it."
    assert manifest.shown("data/_faces.txt") == "data/_faces.txt"


def test_a_fifo_is_refused_at_once_without_waiting(tmp_path):
    """A FIFO put in the place of a regular file: `hash_file` opens it without
    waiting and refuses it as not regular. The open ends within five seconds
    when it does not wait; one that waits holds the thread past that bound."""
    pipe = tmp_path / "pipe"
    os.mkfifo(pipe)
    outcome = []

    def hash_it():
        try:
            manifest.hash_file(pipe.parent, "pipe")
        except manifest.ManifestRefused as refused:
            outcome.append(str(refused))

    worker = threading.Thread(target=hash_it, daemon=True)
    worker.start()
    worker.join(timeout=5.0)

    assert not worker.is_alive(), "the open of the FIFO waited"
    assert outcome == ["The path pipe is not a regular file."]


def test_a_fifo_is_refused_before_the_sdk_waits_for_a_new_file(tmp_path, monkeypatch):
    """A FIFO made just now is refused as not a regular file before the SDK
    waits for a file that changed less than two seconds ago: the wait is never
    reached."""
    pipe = tmp_path / "pipe"
    os.mkfifo(pipe)
    waits = []
    monkeypatch.setattr(manifest, "_settle", lambda handle, told: waits.append(told))

    with pytest.raises(manifest.ManifestRefused) as refused:
        manifest.hash_file(pipe.parent, "pipe")

    assert str(refused.value) == "The path pipe is not a regular file."
    assert waits == []


def test_a_file_written_again_during_the_wait_is_hashed_as_it_is_after_it(tmp_path, monkeypatch):
    """The file is written again, with another size, while `hash_file` waits
    for it: the size and the SHA-256 of the entry are those of the file as it
    is after the wait, and the file is not refused as one that changed while
    it was read."""
    where = tmp_path / "a.bin"
    where.write_bytes(b"faces")

    def settle(handle, told):
        where.write_bytes(b"other faces")

    monkeypatch.setattr(manifest, "_settle", settle)

    assert manifest.hash_file(tmp_path, "a.bin") == manifest.Entry(
        "a.bin", 11, hashlib.sha256(b"other faces").hexdigest()
    )
