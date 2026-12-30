# File sets: the manifest, paths and hashes

File transfer sends a folder as a **file set**. This page describes the format
that both sides share: how a file is cut into parts, which paths are allowed,
what a page of the manifest looks like, how the hashes are made and where the
parts and the pages live in the file store. The manifest is made by the SDK on
the sender's machine and checked by the Controller, which reads pages and never
hashes a file itself.

Nothing here changes how you call `nest`. File transfer is off by default
(`NEST_FILES_BACKEND=none`) and is not complete yet.

## Parts of a file

A file is sent in parts. The SDK works the parts out from the size of the file
alone; the Controller works them out again from the size in the record and
refuses a record that differs.

| Size of the file | Parts |
| --- | --- |
| 0 to 64 MiB (67,108,864 bytes) | One part, sent in one request. The record has no list of parts. |
| Larger, up to 625 GiB | Parts of 64 MiB. The last part is what is left, from 1 byte to 64 MiB. |
| Larger, up to the largest file | The part grows to the least whole number of MiB that keeps at most 10,000 parts. |
| Over 10,000 × 5 GiB (about 48.8 TiB) | Refused by the SDK before a byte is read. |

Some sizes, as numbers:

| Size | Parts | Size of every part but the last |
| --- | --- | --- |
| 0 bytes | 1 | 0 |
| 64 MiB exactly | 1 | 64 MiB |
| 64 MiB and 1 byte | 2 | 64 MiB (the last part is 1 byte) |
| 10 GiB | 160 | 64 MiB |
| 500 GB | 7,451 | 64 MiB |
| 625 GiB | 10,000 | 64 MiB |
| 625 GiB and 1 byte | 9,847 | 65 MiB |
| 1 TiB | 9,987 | 105 MiB |
| 10,000 × 5 GiB | 10,000 | 5 GiB |

These numbers follow what the stores take. Amazon S3 takes from 5 MiB to 5 GiB
in a part, with no minimum for the last part, at most 10,000 parts and an object
of at most 48.8 TiB ([Amazon S3 multipart upload limits](https://docs.aws.amazon.com/AmazonS3/latest/userguide/qfacts.html)).
Cloudflare R2 takes an object of at most 5 TiB in at most 10,000 parts
([Cloudflare R2 limits](https://developers.cloudflare.com/r2/platform/limits/)).
No part but the last is under 64 MiB, so the least size of a part that Amazon S3
has, 5 MiB, never binds here.

A file is never split by lines or by meaning: every part is a run of bytes, and
the cut depends on the size of the file only.

**What the Controller takes today.** A file of one part, of at most 64 MiB: the
number is `nest.file_objects.LARGEST_FILE_BYTES`. The Controller refuses a page that
lists a file of more than one part, and the error says that larger files come later.

## Paths

A path in the manifest is relative to the root of the file set. For inputs, the
root is the directory the user names; for artifacts, it is the run's `outputs/`
directory. `/` separates names, also on Windows. The text of a path is kept as
it is.

A path is refused when it is:

- empty, or starts with `/`;
- written with a backslash;
- empty between two `/`, or holds `.` or `..` as a name;
- holding a control character, U+0000 to U+001F or U+007F to U+009F;
- not UTF-8 text;
- over 1,024 bytes in UTF-8, or holding a name over 255 bytes.

Two names that differ by case only are both allowed, and so is a name that
starts with a dot. A download writes such names only into a folder that tells
them apart: before the first file is written, it tries two of them once in each
folder that holds two such paths, and where one of those folders does not tell
them apart, as on most folders of macOS and Windows, the download ends with
`FileTransferError` and nothing is written. A path with a name in the form of a temporary file of the set itself
(`.nest-<ID>-<place>-<random>.part`) is refused by a download before anything is
written.

A path may not repeat in a file set, and two paths may not be the same text
after Unicode normalization. A path may not be both a file and a directory: `a`
and `a/b` cannot be in one file set. The last rule holds for paths that are the
same after normalization as well, however each of the two is spelled. These
rules hold over the whole manifest, not page by page, as two paths that break a
rule need not sit next to each other or on the same page.

The SDK checks the paths of all pages before it sends the first one, so the
whole file set is refused before any page is sent.

Files are listed in the order of their paths as UTF-8 bytes.

## Links, empty directories and special files

The format has no way to write a symbolic link, so the Controller refuses one.

- **Inputs:** the SDK refuses the whole folder before it sends anything and
  names the first link it finds.
- **Artifacts:** a link is skipped and reported, and the rest of the folder is sent.

A directory that is a link is not walked. An empty directory is not sent; the
SDK says how many it left out, and that is not an error. A socket, a named pipe
or a device is skipped and reported.

Version 1 of the format holds no rights of a file: not the permission bits, and
not whether a file may be run. A script in the inputs is started through its
interpreter, for example `bash run.sh`.

## A page of the manifest

A page is JSON in UTF-8 with no space outside strings. Keys come in the order
of their names, letters are written as they are and numbers are plain whole
numbers. Every page holds `"version":1` as its last key, as the keys are in the
order of their names. A manifest has at least one page. A page with no
record is allowed only as the only page of its manifest.

This page holds one small file and one file of two parts (hashes shortened):

```json
{"files":[{"path":"data/notes.txt","sha256":"7e8113…","size":14},{"part_size":67108864,"parts":["3b6a07…","6e340b…"],"path":"data/weights.bin","sha256":"919909…","size":67108865}],"page":0,"version":1}
```

A record holds `path`, `sha256` and `size`. A file of more than one part also
holds `part_size`, the size of every part but the last, and `parts`, the hash of
each part in order. The keys are named here in the order they are written.

The Controller reads a page again after parsing it and refuses what is not in
this exact form: a space outside strings, a key out of order, a letter written
as an escape, a key given twice, a key that is missing or not allowed, a number
that is not a plain whole number such as `1.0` or `1e3`, or another `version`.
It also refuses a record with `part_size` or `parts` for a file of one part,
and a page nested more deeply than its reader reads.

### Limits of a file set

| Limit | Value |
| --- | --- |
| Records on one page | 1,000 |
| Bytes on one page | 1 MiB; a record is never split, and may take a page alone |
| Files in one file set | 100,000 |
| Pages in one manifest | 1,000 |
| All pages of one manifest together | 128 MiB |

The largest record, that of a file of 10,000 parts, is about 670,000 bytes, so a
page always holds at least one record.

## Hashes

Every hash is SHA-256, written as 64 lowercase hex letters. A record holds no
name of an algorithm.

- The **hash of a file** is the SHA-256 of all its bytes. It does not depend on
  where the file was cut into parts.
- The **hash of a part** is the SHA-256 of the bytes of that part.
- The **hash of a page** is the SHA-256 of the bytes of the page as it was sent.
- The **hash of a manifest** is the SHA-256 over the raw 32 bytes of each page
  hash, one after another, not over their hex text.

The SDK computes the hash of the file and the hashes of its parts in one pass
over the file, and refuses a file that changes while it is read. It stops reading
as soon as it reads more bytes than the size it read first, and after the last
byte it compares the size and the modification time of the file with what it
read first. The change time of the file is compared too. It is only a guard
against a file that changes by accident, such as a rewrite that puts the old
modification time back. An empty file is a file, with the hash of no bytes.

An entry describes the file as it was opened. A file put under the same path
during the read is not seen by these checks: the bytes of a file are sent from
the same open file, or the path is looked at again before anything is sent.

The change time was measured on Linux, where reading a file moves its access time
and not its change time. No promise is made for macOS or for Windows.

The Controller never computes the hash of a file. It checks a page against the
form above and takes the hashes of the files from it. A part is sent with its
hash, and Amazon S3 compares that hash with the bytes it received
([Checking object integrity for data uploads in Amazon S3](https://docs.aws.amazon.com/AmazonS3/latest/userguide/checking-object-integrity.html)).

## Keys in the file store

Every file set has an ID. Its parts and its pages live under that ID:

```text
sets/<ID>/files/<place>     a file, one object sent in its parts
sets/<ID>/pages/<number>-<sha256>    a page of the manifest, with the SHA-256 of its bytes
```

The place of a file counts through the whole file set and starts at 0, and so
does the number of a page. The place in the key of a file is written with six
digits (`000123`), so that the order of the keys in the store is the order of
the places: the Controller asks the store for the keys from the first place of
one page and reads them to the last place of that page. The listing refuses a
key under `files/` that is not a place written this way. A file set has at most
100,000 files, so no place is 1,000,000 or over and six digits are enough.

The key of a page holds the SHA-256 of its bytes, so that a page written to the
store whose row was never accepted does not stand in the way of a page with
other bytes and the same number. The order of the entries in the manifest is
the order of these places. A file set has at most 100,000 files and 1,000
pages, so no place is 100,000 or over for a file, or 1,000 or over for a page.

## What the Controller keeps

PostgreSQL keeps what a run and what the sweep need about a file set, and never
a path of a user's files: the pages of the manifest, which hold the paths, are
in the file store (see *Keys in the file store* above); migration `0057` adds
the tables (see *0057: File sets* in the database docs).

For each file set the Controller keeps the Project it belongs to, whether it
holds the inputs of runs or the artifacts of one run, its state, the User who
made it, and its totals: how many files, how many bytes, how many pages and how
many bytes the pages take. For each page it accepted it keeps the number of the
page, its hash, how many files and bytes the page lists, and the size of the
page. When the sender seals the set, the Controller makes the hash of the
manifest from the hashes of the pages it accepted, and refuses the seal when
that is not the hash the sender expects; the set then stays open. A set with no
page is not sealed.

Before the set becomes `ready`, the Controller also checks the files in the
file store against the manifest. It reads every page from the file store, and
each must hash to the page it accepted. It checks the pages as one manifest,
and then the objects of the set: every file of the manifest must be in the
file store with the size of its record, and no other object may be there. A
check that fails changes nothing: the set stays open, and the error says what
is wrong, how many files it concerns and the first of them by their place in
the set. A file that is missing is sent again, and the seal is asked again.
A file that is in the file store with another size than its record, a page
in the file store that is not the page the Controller accepted or that is no
longer there, an object the manifest does not list, an object of the set
under a key that is not a place of six digits, or a rule of the manifest that
is broken only when its pages are read together, cannot be corrected by
sending again: the error says to delete the file set and to start a new one,
and the Controller logs a warning with the ID of the set. The rules that hold
over the pages together are the order of the paths from one page to the next,
a path in two pages, two paths that are the same after Unicode normalization, a
path that is both a file and a folder, a page that stands where another is
due, a page with no record among other pages, and the limits on the number of
files, of pages and of bytes. Each of these faults is named before the files
that are missing, so that nobody sends a file to a set that cannot be sealed.
A page sent to the Controller is checked alone, as before. One check runs in a
Controller at a time.

With the time of the seal the Controller stores the hash; after that neither
the pages nor the totals change. A seal asked again with the same hash and
the same mark of keeping answers the sealed set.

The files of the pages count towards the limit of a Project as well as the
bytes of the files they list: both are added to the totals when a page is
accepted.

A page reaches the file store before PostgreSQL accepts it. The Controller first
checks that the caller may send the page and that the page is the next one and
fits the limits, without the file store. It writes the bytes of the page to the
file store, with the SHA-256 of the bytes in the key, outside any transaction.
Then it accepts the page in a transaction that checks the right again. A page
that is refused is written nowhere. When the transaction that accepts a page
does not commit, its bytes stay in the file store under the prefix of the set.

A User can give a set a label of at most 200 characters. The label is a name,
like the paths in the pages. "Remove names" deletes the label and the pages of
the manifest; the totals, the hash of the manifest and the audit events stay.
