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
prints those same counts after the set and its pages were read, before the
first page or file is sent. Nothing says "resuming" before the set was read.
The result is written to standard output only after the set is sealed. Progress
lines are not printed.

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
how many were already present. After an error or Ctrl+C, run the same command
again to read only the files still missing.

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

## JSON, errors and links

Add `--json` to any of these commands. Standard output then holds one JSON
value and nothing else; diagnostics remain on standard error. Upload,
download and show produce a file-set object. Download adds `files_written`
and `files_already_present`. List produces an object with `file_sets`,
`next_after` and `held_bytes`; `next_after` is the cursor for the next page,
or `null`, and `held_bytes` is `null` after the first page. Times are ISO
8601 text. Metadata an older Controller does not report is `null`. An absent
manifest hash is `null` in JSON as well, whether names are not readable or the
set is not sealed.

Exit status is 0 on success, 1 for a refusal, 2 for wrong use or an invalid
value, 3 when the Controller cannot be reached, and 130 after Ctrl+C.
Signed file-store links are never printed in results, diagnostics or errors.
