# File sets on the command line

`nest files` sends a folder to your Project, reads a file set back, and
inspects the sets of the Project. It uses the same Controller, Project and
Nest session as the SDK. See [Sign in from the command line](cli-login) and
[Choose the Project your calls run in](project-selection).

## Send and take up a folder

```console
nest files upload DIR [--label L] [--resume ID] [--jobs N] \
    [--exclude PATTERN]...
```

The command walks `DIR`, sends the regular files under it, and seals a new
file set. `--label` names a new set; it cannot be combined with `--resume`.
`--jobs` is from 1 to 16 and defaults to 4.

Repeat `--exclude` for every pattern to leave out. A pattern matches the whole
path of a file or of a folder in its path, and `*` also matches `/`. For
example:

```console
nest files upload data --exclude .env --exclude .git --exclude '*.tmp'
```

For a new set, the ID and the file, byte and dot-name counts are written to
standard error before the first file is sent. A resume with no accepted page
prints the ID and counts after the set and its pages were read, before the
first page or file is sent. On that resume line the counts describe the whole
folder, not necessarily the files that will be sent again. Nothing says
"resuming" before the set was read. The result is written to standard output
only after the set is sealed. Progress lines are not printed.

If an upload ends before its seal, take it up again with the same folder,
the same patterns in the same order, and the ID:

```console
nest files upload data --resume ID --exclude .env --exclude .git \
    --exclude '*.tmp'
```

Only pages the Controller did not accept and files the store does not have
are sent again. Repeat the same folder and every original exclude: only
already accepted pages are compared. Before the first accepted page there is
no accepted selection to compare, so a manual `--resume ID` that omits the
original excludes can select and send additional files. Files on later pages
are not compared, so without the same patterns they can be sent too. For
printable folder and pattern names, the continuation is a complete command on
its own standard-error line, with the same jobs, JSON choice and every
`--exclude` in order. Shell quoting preserves each argument; `--` separates the
folder from options. If a folder or pattern cannot be shown exactly, including
when it contains non-UTF-8 bytes/surrogates or control characters, no command
is printed: the diagnostic says in words what to repeat instead.

## Download a file set

```console
nest files download ID DIR [--jobs N]
```

`DIR` is made if it does not exist. A file already there is kept only when
its size and SHA-256 are those of the set; anything else in its place is an
error and is not replaced. The result says how many files were written and
how many were already present. After Ctrl+C or a transient failure, the
command says how to take the download up again; whole files are kept and only
files still missing are read. This includes an unreachable store, a broken or
short answer, a read/Controller timeout, a refused link, an unavailable file
store, and a full local disk or quota (after room is made), whether space runs
out while a subfolder or the temporary file is created, while the temporary
file is written or closed, or while it is given its final name. A permanent
refusal, a certificate that does not verify, or another permanent error gets
no retry command.

## List and inspect file sets

```console
nest files list [--page CURSOR]
nest files show ID
```

One list page contains at most 100 sets, newest first. When another page
exists, the last text line gives its `--page` option. Repeat the command with
that option and every other option unchanged. `show` and each listed set
report its state, file and byte counts, manifest SHA-256, kept mark and
expiry. An unsealed set in `uploading` or `collecting` says `not sealed yet`,
whether it has a label or not. In every other state, including `ready`,
`deleting` and `deleted`, a missing hash says `not reported or not allowed to
read names`: an older Controller may not report it, or the caller may lack the
name-read right. Label presence does not determine which reason applies. Kept
and expiry remain visible to every member. A set without
an expiry has `-`; a Controller that predates the kept field is reported as
`unknown`. Labels are shown with control characters
escaped, so a name from another member cannot write control sequences to
your terminal.

## List the files of one set

```console
nest files files ID [--page N]
```

This reads one numeric manifest page, starting at page 0. Each text row gives
the file's place, size, SHA-256 and path. When another page exists, the last
line says to repeat the command with `--page N` and every other option
unchanged. A negative page or an ID that is not a UUID is refused locally,
before any Controller request. A member without the name-read right gets the
same refusal as for other protected names: no path, manifest, label or name is
shown.

Text escapes every path that cannot be shown exactly, including control
characters and non-UTF-8/surrogate names, so a name cannot write control
sequences to the terminal. JSON retains the actual path string.

## Keep, delete, and retention

```console
nest files keep ID [--off]
nest files delete ID [--remove-names] [--yes]
nest files days
```

`keep` marks a ready set so that it does not expire; `--off` lets it expire
under the retention that applies then. That period counts from when the set
was sealed, not from `--off`, so an old set can expire immediately. `days`
reports the days an unkept set stays and whether the Project set that number
or the deployment default applies. Every member may read it.

Deletion is irreversible. Inspect the set's state and metadata with
`nest files show ID` before deleting it. Without `--yes`, both standard input
and standard error must be terminals. The prompt is written to standard error.
Where supported, input already waiting is discarded before the question; only
a trimmed, case-insensitive `y` or `yes` on a line ended with Enter proceeds.
Any other answer, an empty answer, or EOF (including `y` without Enter)
cancels with status 1 and makes no Controller request. On a nonterminal or
closed standard input, omitting `--yes` is wrong use (status 2), again with no
request; `--yes` skips the prompt. Ctrl+C at the prompt exits 130 with no
request. Once the `keep` or `delete` call has begun, Ctrl+C still exits 130,
but warns that the mark or deletion may have been carried out and names
`nest files show ID` for inspection. The ID is checked locally before a prompt
or request. `--remove-names` asks for the label and file names to go with the
deletion. Neither `keep` nor `delete` has a `--json` option.

## JSON, errors and links

Upload, download, list, show, files and days take `--json`; keep and delete do
not. Standard output then holds one JSON value and nothing else; diagnostics
remain on standard error. Upload, download and show produce a file-set object.
Download adds `files_written` and `files_already_present`. List produces an
object with `file_sets`, `next_after` and `held_bytes`; `next_after` is the
cursor for the next page, or `null`, and `held_bytes` is `null` after the first
page. Files produces `files` and the numeric `next_page`, which is `null` on
the last page. Days produces `retention_days` and `own`. Times are ISO 8601
text. Metadata an older Controller does not report is `null`. An absent
manifest hash is `null` in JSON as well, whether names are not readable or the
set is not sealed.

Exit status is 0 on success, 1 for a refusal, 2 for wrong use or an invalid
value, 3 when the Controller cannot be reached, and 130 after Ctrl+C.
Signed file-store links are never printed in results, diagnostics or errors.
