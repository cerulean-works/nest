# Client execution

Most callers should use [the wrapper's `.remote()` method](remote#wrapped-functions). This lower-level
function serializes a trusted call, reads optional environment files, invokes the
Controller, and decodes the worker's result.

The Controller address is resolved for each call. See
[Environment variables and defaults](../configuration) for connection settings
and deadlines, and [Handle remote errors](../remote-errors) for recovery examples.

[[autodoc]] client.execute_remote

A blocking call's execution ID is logged once the Controller admits it, carried
by the exceptions it raises as `execution_id`, and returned by
`last_execution_id()`; see
[Follow a blocking call by its execution ID](../remote-errors#follow-a-blocking-call-by-its-execution-id).

[[autodoc]] client.last_execution_id

While it waits, a blocking call reports its progress on stderr, as
`NEST_PROGRESS` chooses (see [Environment variables and defaults](../configuration#client)):

[[autodoc]] progress.Progress

For direct gRPC calls, such as `SubmitJob`, pass the same session and Project
metadata that `.remote()` sends:

```python
from nest.client import session_metadata

stub.SubmitJob(request, timeout=30, metadata=session_metadata())
```

[[autodoc]] client.build_request

[[autodoc]] client.discover_source

[[autodoc]] client.ProjectConflictError

## Usage limits

[Read the limits and current use](../admission-limits#read-the-limits-and-current-use)
explains the values.

[[autodoc]] usage.project_limits

[[autodoc]] usage.ProjectLimits

[[autodoc]] usage.Limit

[[autodoc]] usage.ResourceUsage

## File sets

File transfer sends a folder as a **file set**; [File sets: the manifest,
paths and hashes](../file-manifest) says what a file set holds. Three calls of
the SDK read the file sets of your Project. Each needs a session of a User and
names the Project in its call: `NEST_PROJECT_ID`, else the Project selected as
[Choose the Project your calls run in](../project-selection) says. Each call
opens a connection for itself and closes it.

```python
import nest

days = nest.project_file_days()
page = nest.file_sets()
if page.next_after is not None:
    page = nest.file_sets(after=page.next_after)
if page.file_sets:
    found = nest.file_set(page.file_sets[0].file_set_id)
```

In a session of the command line, `nest.file_set()` and `nest.file_sets()` need
`projects:read`; `nest.project_file_days()` takes `jobs:run` or `projects:read`.
Every member of the Project may read.

The listing of the Projects names only those you may run in, so it names none
for a viewer. A viewer sets `NEST_PROJECT_ID` to the Project they read.

Each of the three calls waits 30 seconds for one call to the Controller, or
the seconds of `NEST_RPC_TIMEOUT` when those are fewer. Then it raises
`RpcTimeoutError`. A read submits nothing, so it is safe to make it again.

[[autodoc]] file_set_calls.file_set

[[autodoc]] file_set_calls.file_sets

[[autodoc]] file_set_calls.project_file_days

`nest.file_sets()` answers a page of at most 100 file sets, newest first. A
page that is full names its last file set in `next_after`, to ask for the page
after it; the last page answers `None` there. `held_bytes` is what the file sets
of the Project hold together, pages of manifests included; it comes with the
first page alone and is `None` on the others.

[[autodoc]] file_set_calls.FileSet

[[autodoc]] file_set_calls.FileSetPage

[[autodoc]] file_set_calls.ProjectFileDays

`FileRecord` and `FileLink` describe one file of a file set by its place in
the set. A `FileLink` also holds the link to the file in the file store and
the headers signed with it. It has no `as_dict()`, and `repr()` leaves the link
and the headers out: a link is a key to your files, so it is written nowhere.

[[autodoc]] file_set_calls.FileRecord

[[autodoc]] file_set_calls.FileLink

### Send a folder

`nest.send_files(directory)` sends a folder of your machine as a file set of
inputs of your Project and answers the `FileSet` in the state `ready`. A
Member, an Owner or an Admin of the Project may send one, and a Viewer may
not ([File sets](../projects#file-sets)). The call needs a session of a User
and names the Project in its call as the three calls above do; it opens one
connection for the whole send and closes it at its end.

```python
import nest

sent = nest.send_files(
    "data", label="faces of the test", jobs=4, exclude=(".git", "*/.git", ".env")
)
print(sent.file_set_id, sent.files)
```

`label` is the name of a new file set. It is not given with `file_set_id`: a
file set that is taken up again has its name, and the send ends with
`ValueError` before any call.

[[autodoc]] file_set_calls.send_files

The folder is opened once, before the walk, as you give it: a link on the way
of its path is followed at that opening, and what the path leads to then is
the folder that is sent. A folder that is missing, that is a file or whose
path is a loop of links ends the send with `ValueError`, which names the
folder as you gave it; an empty name ends it the same way. A folder that
cannot be read ends it with `InvalidManifestError`. A link inside the folder
is never followed; it ends the send with `InvalidManifestError` before any
call is made:

> The path .venv/bin/python is a symbolic link, which is not sent.

An error names the folder as you gave it, and a file by its path in the
folder. A control character in that name, as a line break, is written as an
escape, so that the error stays one line:

> The folder a\x0ab holds no file to send.

The same holds for a file that is not a regular file, for a file or a folder
that cannot be read, for a file over 64 MiB and for a file that changed while
it was hashed; [Errors made on your machine](errors#errors-made-on-your-machine)
says what each class means.

**A folder changed during the send.** Each folder is listed through a handle
of the folder above it, and each file is opened through a handle of its
folder, both to hash it and to send it. A folder that is changed into a link,
or into a file, before or after the walk lists it leads nowhere: the walk
ends with `InvalidManifestError` that names the folder in your folder and
nothing of the place the link points to:

> The folder data is a symbolic link, which is not sent.

The folder you give is opened once, before the walk, and stays open until the
send ends: a folder above it that is moved, or changed into a link, during the
send changes nothing of what is sent. What was under the folder at its
opening is sent, whatever happens to the path by which you gave it.

On a system where a folder cannot be used through a handle, as on Windows,
each folder is listed by its path and each file is opened by its path. There,
nobody else should be able to change the folder during a send.

**A file changed just before the send.** Some file systems keep the times of a
file in whole seconds, so a rewrite of the same size inside the second of the
last change cannot be told from the file that was looked at first. The SDK
therefore waits until a file is two seconds old before it reads it the first
time: at most three seconds for one file, and no wait for an older file. A
file that is still too new then ends the send with `InvalidManifestError`, as
a file that changed while it was hashed does. The wait does not close every
case: a write made through a memory mapping moves no time of the file, and a
write from another NFS client can be hidden by the attributes this machine
has cached. For both, the SHA-256 that the link of each file is signed for is
the second line of defence: the file store refuses an upload with other bytes.

**What is left out.** Every regular file under the folder is sent, also a file
whose name starts with a dot, such as `.env`. `exclude=` takes patterns on the
whole path of a file, from the folder given, with `/` between its names; `*`
also matches `/`. A file is left out when its path matches a pattern, or when
the path of a folder of its path does. So `.git` leaves out `.git` at the top
of the folder alone, and `*/.git` leaves out a `.git` in a folder below it. A
folder that is left out is not opened, so one that cannot be read does not
stop the send:

```python
nest.send_files("data", exclude=(".git", "*/.git"))
```

To leave out every file and folder whose name starts with a dot, give both
patterns:

```python
nest.send_files("data", exclude=(".*", "*/.*"))
```

A pattern that matches no file ends the send before any call, with
`ValueError`:

> The pattern "*.pyc" of exclude matches no file in the folder.

When `exclude` takes every file of the folder, no call is made either:

> exclude took every file of the folder data, so there is no file to send.

**The line once the file set is made.** After the folder was walked and its
pages made, the SDK makes the file set and then writes one line to stderr:
how many files are sent and their bytes together, the ID of the file set, and
how a send that ends before the seal is taken up again. The line comes before
any page or file is sent:

```text
nest: sending 12 files (4.1 MiB) as the file set 5f0c1c9e-7b0e-4c3e-9a6a-2d4f6b8e0a12. A send that ends before the seal is taken up again with file_set_id="5f0c1c9e-7b0e-4c3e-9a6a-2d4f6b8e0a12".
```

When some files have a name, or are in a folder, that starts with a dot, the
line says how many between the two sentences. For a non-ready resume, the
first sentence instead says that the whole folder has those files and bytes:
they are not necessarily the files sent again, because accepted pages and
files already in the store are not sent again.

```text
nest: sending 12 files (4.1 MiB) as the file set 5f0c1c9e-7b0e-4c3e-9a6a-2d4f6b8e0a12. 3 of them have a name, or are in a folder, that starts with a dot; exclude= leaves them out. A send that ends before the seal is taken up again with file_set_id="5f0c1c9e-7b0e-4c3e-9a6a-2d4f6b8e0a12".
```

An error that ends the send after the file set was made, or after its ID was
given to `file_set_id`, has the ID of the set as `file_set_id` and names it in
its last sentence:

```python
try:
    nest.send_files("data")
except nest.errors.FileTransferError as error:
    print(error.file_set_id)
```

**How the send goes.** The SDK makes a file set, puts the pages of the
manifest in it one by one, asks each page which of its files the file store
has not got and, for a page with a file missing, asks for its links. The
Controller gives a link for every file of the page; the SDK sends only the
files the store has not got. Should the store answer 412 for a file, it has
that file already and the file counts as sent. The files go through their
links, at most `jobs` at a time (from 1
to 16, 4 by default), and then the set is sealed. Its calls are paced as
[The rate of the calls](#the-rate-of-the-calls) says. At every step before the
seal the set stays in the state `uploading` and keeps what was accepted; the
SDK never asks for its deletion by itself.

**A file that changed.** Each file is read a second time as it is sent, and
what is sent must be the file of its record: a file that changed after the
walk ends the send with `FileChangedError`, and the seal is not asked:

> The file data/faces.bin changed while the folder was sent. Send the folder as
> a new file set.

When a file ends the send with an error, or you press Ctrl+C while the files
are sent, the files being sent stop at their next block and the files of
that round that have not started are not sent, so nothing half sent is left
in the file store. A send that takes the file set up again sends them then.
The SDK waits for an answer of the file store in single waits: each single
wait on the connection, to send bytes of a file or to read an answer, ends
after 30 seconds. The whole wait for one try of a file has no limit: a store
that keeps sending single bytes, each within those 30 seconds, keeps that try
waiting, with no fixed maximum. A file gets at most three tries, as the
paragraph on a file tried again below says. With a store that is silent,
whether after a file was sent or after one that failed, the send normally ends
within about 95 seconds: three waits of 30 seconds and two pauses of about 1
and 4 seconds between them. When you press Ctrl+C the send normally ends within
about 30 seconds, as the wait between two tries ends at once; a second Ctrl+C
does not make a single wait shorter.
Ctrl+C ends the send with `KeyboardInterrupt`. The SDK then writes one line
to stderr, which names the file set and says how to take the send up again:

> nest: the send of the file set 5f0c1c9e-7b0e-4c3e-9a6a-2d4f6b8e0a12 stopped
> before the seal. Take it up again with
> file_set_id="5f0c1c9e-7b0e-4c3e-9a6a-2d4f6b8e0a12".

**A link the file store refused.** The file store may refuse the link of a
file, as a link runs out. The file then gets a new link in a new round and is
sent again, three links in all. The SDK uses every link of one answer before
it asks for the next, from the first file that waits on. The pass over the
answers of a round ends after the first answer after which a file was
refused, whether that refusal counts or not: the files that still wait get
new links in a new round. A refusal counts towards the three only when the
request began less than 30 seconds after the link was given. A file that
waited longer in the queue may hold a link that ran out meanwhile: that
refusal is not counted, and after the first such refusal no more file of that
round starts. When the third refusal that counts is refused too, the send ends
with `FileSetBusyError` and the seal is not asked:

> The link of the file data/faces.bin (place 4) was refused 3 times by the
> file store; ask again later.

Three rounds in a row that store no file and count no refusal end the send
the same way:

> The file store stored no file of page 0 in 3 rounds in a row, and no
> refusal of a link counted: the links run out before their files are sent, or
> the store refuses them. Ask again later.

The store may refuse a link before it reads a large file, and close the
connection while the file is still being sent. The SDK reads that answer as
well, and the file gets a new link like any other whose link was refused.

When the store answers a status to a file that does not say to ask again,
the send ends at once with `FileTransferError`:

> The file data/faces.bin (place 4) could not be sent: the file store answered
> HTTP 400.

An answer that the file was taken (`2xx`) counts only when the whole file was
sent before. The store may answer before it read the whole body of a large
file, and close the connection or hold it open without reading on. The SDK
reads that answer after the body broke off, and it never counts as one that
took the file: the try ends as one whose store could not be reached, and the
file is tried again. When the third try ends that way too, the send ends with
`FileTransferError`:

> The file data/faces.bin (place 4) could not be sent: the file store could not
> be reached. It was tried 3 times.

An answer of 401, 403, 412 or of another error is read after the body broke
off too, and the send then goes on as that answer says: a refused link gets a
new one in a new round, a status that says to ask again is tried again, and
another status ends the send. A file small enough to be
handed over in its whole before the store answered cannot be told from one the
store took: the seal of the file set then finds the file missing. A store that
answers a refusal and then neither
reads on nor closes the connection is answered as one that refused: the SDK
reads that answer once its call ran out of time.

**A file tried again.** A send and a download alike try a file again when the
next try may mend its try: through the same link and from the start of the
file, three tries in all, with a pause of about 1 second before the second try
and one of about 4 seconds before the third. A try is made again when the file
store could not be reached, the wait ran out of time (also while the two made
a TLS connection), the connection broke in the middle, or the store answered
429, 500, 502, 503 or 504. A refused link (401 or 403) waits for a new link in
a new round, and nothing else is tried again: another status, a certificate of
the store that does not check out, a link that no request can be made for, or a
file of a send that cannot be read ends the call with the error of that one
try. When the third try fails too, the call ends with the error of that try,
which says that the file was tried 3 times; nothing is printed for a try that
failed, and Ctrl+C, or an error of another file, ends the wait between two
tries at once.

The SDK compares each link the Controller gives with the file of the folder
at its place, as the walk found it: the path, the size and the SHA-256. A
link that differs ends the send with `FileTransferError` before a file is
opened for it:

> The link of the file ../outside.bin (place 0) is not the link of the file at
> that place in the folder as it was walked; nothing was sent through it.

**A file set taken up again.** A send that ends before the seal, by an error
or by a lost connection, leaves its file set in the state `uploading` with the
pages it accepted and the files it received. To go on, give the ID of the set
and send the folder again:

```python
sent = nest.send_files("data", file_set_id=file_set_id)
```

For a set that is not ready, the early line comes after the set and its pages
were read and before another page or file is sent. Its file and byte counts
describe the whole folder, not necessarily the files sent again.

The folder is walked again, and the pages made are compared with those the
Controller accepted. When they differ, nothing is sent and the send ends with
`FileChangedError`:

> The folder is not the one of page 1 that the file set accepted:
> data/faces.bin is the first file of that page in the folder as it is now.
> Send the folder again as a new file set.

The same comparison is made during every send: after the answer to a page
was lost, the SDK reads the pages the Controller accepted and compares them
with the folder before anything more is sent. The file set may then hold a
page of another sender, one that is not of this folder. The send ends with
the same error, which also fits that case:

> The folder is not the one of page 0 that the file set accepted:
> data/faces.bin is the first file of that page in the folder as it is now.
> Send the folder again as a new file set.

When they agree, only the pages the set did not accept and the files it has
not got are sent, then the seal is asked. A set that is `ready` is answered as
it stands when every page of the folder is one the set accepted, as many pages
as it accepted and no page more: no page is put, no file is sent and the seal
is not asked. Any other folder ends the send with `FileChangedError`.

**A fault found at the seal.** The seal checks that the file store holds the
pages and the files of the set. When it does not, the send ends with
`FileSetFilesError` and the seal is asked once. The error names what is wrong,
and its `start_again` says whether a send of the folder again can help:

- `False`: a file of the manifest is missing from the store. Send the folder
  again with `file_set_id`: only the files the set has not got are sent, and
  the seal is asked again.

  > 1 file of the manifest is not in the file store: at place 1. Send it and
  > ask for the seal again; the list of the files missing gives the rest.

- `True`: the store does not hold the manifest of the set, as when a page is
  not the one that was accepted or the manifest breaks a rule over its pages.
  Sending again does not help: delete the file set and start a new one.

  > The manifest of the file set breaks a rule over its pages: its pages are
  > together larger than a file set takes. Sending again does not help: delete
  > the file set and start a new one.

The errors of the arguments end a send before any call. A `label`, a
`file_set_id`, a `jobs` or an `exclude` of a wrong type is `TypeError`; a
field over its bound, a folder that holds no file and a pattern that matches
no file are `ValueError`.

### Download a file set

`nest.download_files(file_set_id, directory)` reads every file of a file set
that is `ready` into the folder `directory` of your machine, each one under
its path in the set, and answers the `FileSet` as it was read before the
download. The maker of the file set, an Owner or an Admin of the Project may
download it, and a Member who did not make it and a Viewer may not ([File
sets](../projects#file-sets)). The call needs a session of a User and names
the Project in its call as the calls above do; it opens one connection for
the whole download and closes it at its end.

```python
import nest

got = nest.download_files(file_set_id, "data", jobs=4)
```

[[autodoc]] file_set_calls.download_files

A call does this, in this order:

1. `file_set_id`, `directory` and `jobs` are checked: the types, that the ID
   is a UUID, that `jobs` is in its bounds and that `directory` is not an
   empty text. Nothing is asked before that.
2. The file set is read, then the list of its files is read and checked before
   anything is written. Every page of the list is built again from its
   records, and its hash is compared with the one the Controller accepted;
   the pages are then checked as one manifest. A list that is not that
   manifest ends the download with `FileTransferError` and nothing is
   written.

   A file in parts cannot be downloaded yet. The download ends with
   `FileTransferError` before anything is written:

   > The files of the file set, as the Controller lists them, are not those of
   > the manifest that it accepted: the file big.bin is in parts, and a file
   > in parts cannot be downloaded yet. Nothing was written.

   On Windows, before the first folder of the download is made, every path
   is checked against the names Windows allows. A path with a part that has
   a character Windows refuses (`<`, `>`, `:`, `"`, `\`, `|`, `?` or `*`), a
   control character, a name Windows keeps for a device (`CON`, `NUL`,
   `COM1`…), or a dot or a space at its end ends the download with
   `FileTransferError`, which names the path and the part. On Linux and
   macOS such names are allowed. On every system, a path with a name in the
   form of a temporary file of the set itself ends the download the same
   way, before anything is written: the sweep of a later call would take a
   file under that name out.

3. The folder is opened. Where it is not there, it is made, with the folders
   above it.
4. The folders of the paths of the set are made, and each of them is swept
   once, before the first file is read: the temporary files of this file set
   that an earlier call left there and that are more than one day old are
   taken out. Every name is looked at: a name the system cannot hold ends
   the download with `FileTransferError`, which names the first such path.
   Two paths of the set that differ by case only, in the name of a file or
   in that of a folder of its way, are refused with `FileTransferError` only
   where the folder cannot tell them apart; the error names the two paths
   that differ. Each folder that holds two such paths is asked itself, in
   the folder of the file or of the folder of its way, before any file of
   the set is written: that one folder tells them apart says nothing of
   another. Two paths that differ only as `casefold()` folds them, as
   `straße` and `strasse`, are refused where the folder does not tell them
   apart, and may then be refused where it does.
5. The files that are there already are found. A file that is there and is
   the same file, with the size and the SHA-256 of the set, is kept and
   counts as done. A link (also one that points nowhere), a junction, a
   folder or another file in its place, or a file where the set has a
   folder, ends the download with `FileExistsError` or `NotADirectoryError`;
   the path in the folder is on the error. Nothing of yours is replaced or
   deleted. Where no folder can be opened, as on Windows, a link or a
   junction is refused by its path, before it is followed: at a file of the
   set and at every folder of the way.
6. The room free in the folder is compared with the bytes of the files still
   to download, where the system says how much is free. When less is free
   than they need, the download ends with `FileTransferError`, which names
   the folder and both numbers. A quota that gives you less room than that
   number says is not seen by this check; a write or a close of a file that
   then fails for want of space, on a full device or over a full quota, ends
   the download with `FileTransferError` in the same way.
7. Each page of the set is asked for its links to download, in the order of
   the pages, and each file is read through its link, at most `jobs` at a
   time. Each link is compared with the list of the files by its place,
   before it is used. The file store is asked to send the file as it is,
   with no compression. At most the size of the file is written, and its
   SHA-256 is made while it is. Each link must be an `http` or `https` link:
   any other ends the download with `FileTransferError` before a request is
   made, and no error of a download keeps the link of a file or its text.

   A file is written under a temporary name in the folder of its path, of
   the form `.nest-<ID of the set>-<place>-<random>.part`, and given its
   real name only when it is whole. Where the system cannot make a second
   name for a file, the real name is looked at first and the temporary file
   is renamed: a file that appears under the real name between the two is
   replaced there. A file is not forced to the disk before it is given its
   real name: after a power cut a file may be shorter than its size, and the
   next call then refuses it as another file.

   A call removes only the temporary files of its own file set that are more
   than one day old. A temporary file of another set, of another form, or a
   link or a folder with such a name is left as it is.

**Another program in the folder.** Do not let another program change the
files in the folder during a download, as this is not guarded against. Two
downloads of the same file set into one folder stay supported.

**A download taken up again.** A download that ends before its end, by an
error, by a lost connection or by Ctrl+C, leaves the files that are whole in
the folder. Call `nest.download_files()` again with the same ID and the same
folder: each file that is there and is the same is kept, and only the others
are read. After Ctrl+C one line on stderr says so:

```text
nest: the download of the file set <ID> stopped before it ended. Take it up again with nest.download_files("<ID>", the same folder): the files that are whole are kept.
```

**Rights.** A new file is made with no right to be run and with the rights
that the umask of your user leaves of those you may have; a folder that is
made gets the same. Nothing is changed on a file that is kept.

**The errors of a download.** The errors of the arguments end a download
before any call: a `file_set_id`, a `directory` or a `jobs` of a wrong type
is `TypeError`; a `file_set_id` that is no UUID, a `directory` that is an
empty text or a `jobs` out of its bounds is `ValueError`. Every
error after that carries the ID of the file set as `file_set_id`, as does
`ValueError` when the folder is not one and cannot be made. The errors of
the Controller are those of [the next section](#the-rate-of-the-calls).
`FileSetBusyError` also ends a download when the file store refused the link
of a file three times, as it ends a send.

**A file tried again.** A file of a download is tried again as
[*A file tried again*](#send-a-folder) under *Send a folder* says: three tries
in all, each one written to a new temporary file. A download also tries again
when the answer came shorter than the size of the file, or could not be read
to its end.

`FileTransferError` ends one when the file store answered a status that does
not give the file and does not say to ask again, sent a file of another
SHA-256 or with more bytes than its size, or when the folder has no space left
for a file; it ends one after the third try that could not be reached, that
ran out of time, or that the store answered with a status that says to ask
again.

## Errors, the rate of calls and the seal on file sets

A call on a file set that the Controller refuses raises one of the classes
under `FileSetError`; [File sets](errors#file-sets) says what each means. The
text is the message of the Controller as it was sent, which comes through only
when its answer names a kind the Controller sends on a call on file sets. A
field over its bound, such as an ID that is no UUID or a page number under 0,
raises `ValueError` and sends nothing.

### The rate of the calls

A sender makes hundreds of calls on file sets, so the SDK paces its calls: it
sends 20 at once, then 20 more at once every 5 seconds, which is 4 calls a
second on average. So it stays under the limit of the Controller by default
(300 calls a minute, in a burst of 30). An operator who lowers that limit
meets the next point.

The rate is one for the process. Calls made from several threads take their
place in the same count, and so does the listing of Projects that each call
makes first when `NEST_PROJECT_ID` is not set. A call takes its place before it
waits for it, so a thread that wakes late sends outside its place; the
Controller then refuses it for its rate when it is over the limit, and the SDK
asks again.

The Controller refuses a call over that limit before anything was run, with
`RESOURCE_EXHAUSTED`. The SDK then waits and sends the same call again; nothing
can be done twice.

- With the kind `rate_limited`, the SDK waits as it does before a poll is sent
  again: 2 seconds, doubled each time, at most 60 seconds, and never less than
  the `retry-after` the Controller sends. It sends the same call again at
  most 8 times in a row. A `retry-after` over 300 seconds is not waited out: the
  refusal is raised at once.
- With no kind, the SDK waits 2, 4 and 8 seconds and sends the same call
  again at most 3 times.

The four calls that change something, which make a file set, put a page of
its manifest, mark it kept or not kept, and ask for its deletion, are sent
again only after a refusal with the kind `rate_limited`. Such a call refused
with no kind is not sent again: the Controller may have run it, and a file set
made twice is two file sets.

Each count is for one call. A refusal of a call that was answered, or whose
refusal was raised, before counts for nothing, in the thread that made it and
in any other.

Then the call raises `ControllerRefusalError`. A call that ended in any other
way is not sent again by the SDK. A read that comes to its deadline raises
`RpcTimeoutError`, and its text names the call that did not answer.

When a call that changes something ends in any other way, because its answer
was lost, it came to its deadline, or a refusal came that does not say whether
anything ran, the SDK raises `FileSetUnknownError`. The SDK writes that text
itself. It names the change, and a read to look with first when the SDK has one;
it says that the answer of that read is no proof of what the call did. It asks
for no call to be made again, and holds nothing of the call that ended. When
gRPC reports that no connection was made, nothing was sent, and the SDK raises
`ConnectionError` instead.

### The seal

A seal checks the files of the set in the file store against the manifest, and
it can be asked again safely: the same seal, with the same hash, answers the
sealed set. One call of a seal has a deadline of 300 seconds. After a lost
answer, a deadline or a busy gate (the Controller checks one seal at a time),
the SDK waits 2 seconds, then 4, 8 and 16, then 30 seconds each time, and asks
for the same seal again, for at most 20 minutes in all. Those 20 minutes hold
every wait and every call: a wait for a place in the rate and each wait after a
refusal is cut to what is left of them, and each call is given what is left
when it is sent when that is less than 300 seconds. No call is sent, and none
ends, after the 20 minutes.

When the 20 minutes are over and the seal still got no answer, the call raises
`FileSetStateError` with this text, where `{file_set_id}` is the ID of the set:

> The seal of the file set {file_set_id} got no answer in 20 minutes, so the
> set may still be sealed. Read it with `nest.file_set('{file_set_id}')`: its
> state is `ready` when it is sealed. To go on from what was sent, run
> `nest files upload DIR --resume {file_set_id}`.

The reading of the pages of a manifest, `GetFileSetPages`, writes no row in
the audit log when it is allowed, as its answer holds no name of a file.
`GetProjectFileDays`, the call under `nest.project_file_days()`, takes
`jobs:run` or `projects:read` in a session of the command line.

### What is not there yet

A folder is sent from end to end by `nest.send_files()`, and a file set
that is `ready` is read back by `nest.download_files()`.
[File sets on the command line](../files-cli) documents the corresponding
`nest files upload`, `download`, `list`, `show`, `files`, `keep`, `delete` and
`days` commands. Changing retention days is not there yet.
[File sets](../projects#file-sets) on the page of Projects says who may do
what with one.

## Source packaging

Remote calls send the caller's local source project; see
[Send your local source code](../source-packaging).

[[autodoc]] source.discover

[[autodoc]] source.package

[[autodoc]] source.SourceRoot

[[autodoc]] source.SourcePackage

[[autodoc]] source.local_packages

[[autodoc]] source.local_import_roots

[[autodoc]] source.unsent_local_packages

[[autodoc]] source.SourcePackagingError

[[autodoc]] client.session_metadata

[[autodoc]] client.call_metadata

[[autodoc]] client.channel_options

## Controller features

Before a call that sets `nodes` or `time`, which a Controller older than Nest
v0.1.0a5 would drop without an error, the SDK checks that the Controller honors
them with `GetCapabilities`. A call with default values makes no extra request.

[[autodoc]] client.ControllerFeatures

[[autodoc]] client.required_features

## Partition selection

When `@nest.remote` names no partition, each call chooses one as described in
[Select a Slurm partition](../partitions#where-the-partition-comes-from):
`NEST_PARTITION`, else the choice `nest partitions use` saved for the Controller's
Platform, else the Platform's default (nothing sent).

[[autodoc]] partition_selection.resolve_partition

[[autodoc]] partition_selection.PartitionChoice

[[autodoc]] partition_selection.PartitionStore

[[autodoc]] partition_selection.PartitionKey

[[autodoc]] partition_selection.partition_key

[[autodoc]] client.choose_partition

## GPU type selection

When `@nest.remote` names no `gpu_type`, each call chooses one as described in
[Explicit GPU types](../gpu-types#where-the-gpu-type-comes-from): `NEST_GPU_TYPE`,
else the choice `nest gpu-types use` saved for the Controller's Platform, else
none (untyped GPUs, nothing sent). A type is sent only to a Controller that lists
`gpu_type/v1`.

[[autodoc]] gpu_type_selection.resolve_gpu_type_choice

[[autodoc]] gpu_type_selection.GpuTypeChoice

[[autodoc]] gpu_type_selection.GpuTypeStore

[[autodoc]] client.choose_gpu_type

## Project selection

When `NEST_PROJECT_ID` is unset, each call chooses its Project as described in
[Choose the Project your calls run in](../project-selection).

[[autodoc]] project_selection.select_project

[[autodoc]] project_selection.list_eligible

[[autodoc]] project_selection.forget_refused

[[autodoc]] project_selection.ProjectChoice

[[autodoc]] project_selection.EligibleProject

[[autodoc]] project_selection.PreferenceStore

[[autodoc]] project_selection.PreferenceKey

[[autodoc]] project_selection.preference_key

[[autodoc]] project_selection.is_interactive
