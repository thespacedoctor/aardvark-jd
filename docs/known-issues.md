# Known issues

Deferred defects and limitations that are understood but not yet fixed. Each entry
records what is wrong, why it was left, and what a fix needs.

## Craft sync repair has no cross-run convergence check

**Status:** open. Raised during the security review of the stale-document-ID repair
(branch `feature/craft-sync-id-repair`).

**What is wrong.** `craft_sync` repairs a stale document ID by creating a fresh
replacement document. One run replaces at most `_MAX_DOCUMENT_REPAIRS_PER_RUN`
(10) IDs before it aborts. The cap is per run: each sync builds a new `craft_sync`
instance and the counter resets. If the Craft connection is pointed at the wrong
space but still accepts writes (reads return 404, writes return 200), every run
re-repairs the same entities, creating 10 more empty documents and migrating 10
more `craft_links` rows into the wrong space. Over four runs: 10, 20, 30, 40
documents, with no convergence.

The repair path (`_is_blocks_404`) and `_delete_link_row_block` key only on a
structured 404. They do not apply the auth-first check that
`background_sync.classify_failure` now uses, so a 404 from a revoked or
misdirected connection is treated as ordinary drift.

**Why it was left.** The obvious brake — refuse to repair when the previous run
also failed — breaks legitimate multi-run recovery. If someone deletes 30 index
documents in Craft by hand, three runs of 10 repairs each is the intended
behaviour, and there is no clean sync in between to release the brake.

**What a fix needs.** Per-entity repair state, so a replacement that 404s again on
the next run can be distinguished from an entity that is simply next in a long
backlog. That is a schema change (a repair-generation column on `craft_links` or a
separate table) plus a migration. Telling "genuinely stale, keep going" from
"writes are not sticking, stop" is the core of it.

**Interim mitigation.** The abort is loud: it raises, records drift, and prints
`warning: craft sync failed` on every sync. A wrong-space connection surfaces
within one manual sync. The junk documents are empty and reversible.

## Remote error bodies are logged and persisted unsanitised

**Status:** open. Pre-existing; noted during the same review.

**What is wrong.** `CraftClient` builds its `CraftApiError` message from
`response.text` verbatim. `background_sync` logs that message and persists its
first 300 characters into `sync_drift.last_failure_reason` with no control-character
stripping. A gateway that echoes the request could persist a `Bearer` token to
disk. `cl_utils` prints some sync failures to stderr without the `_printable`
sanitiser that `_report_sync_outcome` uses, so control characters in a remote body
can reach a real terminal.

**What a fix needs.** Truncate and sanitise the failure reason at the boundary,
preferring the structured `method` / `path` / `statusCode` fields now on
`CraftApiError` over the raw body. Route every stderr sync-failure print through
`_printable`. Add a length cap to anything derived from `responseText`.

## A help or version flag typed into a CLI field is echoed as command output

**Status:** open. Raised during the security review of the Alfred mutating set
(branch `feature/alfred-mutating-slice-3`). The `--help-all` half was fixed in that
branch; `-h` / `--help` / `-v` / `--version` are still open.

**What is wrong.** The Alfred mutating flows pass a title, description or emoji
field to the CLI as a positional argument. If that text is exactly a help or
version flag, the CLI treats it as the flag:

- `--help-all` was caught by a bare `"--help-all" in argv` check before docopt ran,
  and printed the full help screen to stdout in front of the `--json` contract.
  **Fixed** by narrowing the check to `argv[:1] == ["--help-all"]`. A non-leading
  `--help-all` now falls through to docopt, which rejects it (the flag is in no
  usage pattern) with a non-zero exit and empty stdout.
- `-h`, `--help`, `-v` and `--version` are handled by docopt's own `extras()`,
  which runs before pattern matching and does `print(__doc__); sys.exit(0)` from
  **any** position. This is currently contained only because every Alfred call site
  passes `--json`, and `_json_requested` redirects set-up stdout to stderr for the
  whole run. Narrow that redirect, or add one non-`--json` Alfred invocation of a
  command that takes free text, and the help screen reaches stdout again - with a
  zero exit code, so Alfred's `[ -z "$result" ]` guard does not catch it.

Field text originates at the same user's keyboard, so nothing here crosses a trust
boundary; the impact is a broken screen, not disclosure. That is why it is a
medium, not a high.

**Why it was left.** The `--help-all` one-liner was safe and in scope. The full fix
touches the docopt usage lines and the six `*_create.sh` wrappers, which is a real
change rather than a one-liner, and it was raised mid-slice.

**What a fix needs.** A `--` separator in every affected usage line, so free-text
positionals cannot be read as flags. Verified against docopt 0.6.2:

1. `[--]` is optional and backwards compatible: terminal use without the separator
   still parses.
2. Every option must sit **before** the `--` in the usage line, e.g.
   `aardvark add_id [--json] [-w] [-s <pathToSettingsFile>] <category> [--] <title> <description>`.
   A token after `--` is always a positional, so `add_id A11 -- t d --json` treats
   `--json` as a third positional and fails.
3. The Alfred call sites must move `--json` (and `-t`, `-e`) before the `--` too:
   `"$aardvarkBinary" add_id --json "${category}" -- "${title}" "${description}"`.
   Six create scripts change.

Post-`--` tokens become `Argument`s before `extras()` runs, so this closes the
`-h` / `--version` path as well as `--help-all`.

**Interim mitigation.** Keep the `_json_requested` stdout redirect
(`cl_utils.py`) as-is - it is what holds the `-h` case shut - and do not add a
non-`--json` Alfred call site of a free-text command. A comment on that function
records the constraint.

## A renamed ID's Todoist link to Craft is one sync behind

**Status:** open. Raised while building `aardvark rename` (DY-2804).

**What is wrong.** Craft cannot rename a folder, so a renamed ID gets a new Craft
folder with a new link. Todoist syncs before Craft, so the project description
written in that sync still links to the old Craft folder, which the Craft sync then
deletes. The link is dead until the next sync. A new project has the same delay: its
description gains a Craft link only on the second sync.

**Why it was left.** The order `gdrive -> todoist -> craft` is fixed, because the
Craft link row needs the Todoist link.

**What a fix needs.** A second pass over the Todoist descriptions when a Craft sync
has changed an ID's folder.

## A killed Craft sync can leave an empty folder that blocks a rename

**Status:** open. Raised during the review of `aardvark rename` (DY-2804).

**What is wrong.** To rename an area, category, ID or system folder in Craft, the sync creates a folder with the new
name and then records it in `craft_links`. If the process stops between those two
steps, the new folder exists but nothing records that aardvark made it. The next sync
sees a name that is already taken. It leaves both folders as they are and prints a
warning, on every sync, until you act. No content is lost: everything is still in the
old folder.

**Why it was left.** Aardvark cannot tell its own empty folder from one that you made.
A name that is already taken must leave both items untouched, so the sync does not
adopt the folder.

**What to do.** Open the folder with the new name in Craft. If it is empty, delete it
by hand and run `aardvark craft_sync`.

**What a fix needs.** A record of the intended rename, written before the folder is
created, so that the next sync can recognize the folder as its own.

## A Craft folder move has a short gap between the check and the delete

**Status:** open. Raised during the review of the Craft folder moves (DY-2807).

**What is wrong.** Craft deletes a folder even if it is not empty, and puts its contents in the parent folder. Aardvark lists the old folder, finds it empty, and then deletes it. A note that you add between those two steps ends up in the parent folder. It is not lost.

**Why it was left.** The Craft API has no call that deletes a folder only if it is empty.

## A Craft folder can be taken for the original by its name

**Status:** open. Raised during the review of the Craft folder moves (DY-2807).

**What is wrong.** Craft gives a new folder a different ID after its app syncs it. If the recorded ID no longer exists, the sync looks for the recorded name in the same place and the same space. If the original was deleted, and exactly one other folder there has the same name, the sync uses that folder. A later rename moves its contents too.

**Why it was left.** Without the match by name, a folder that only has a new ID would look deleted, and its contents would be left behind. The sync does not match by name if two or more folders there have the name.

## Going back to an older aardvark clears the Craft links of IDs

**Status:** open. Raised during the review of the Craft folder moves (DY-2807).

**What is wrong.** An older aardvark does not know the newer schema version of the index, so it runs all its migrations again. One of them deletes the Craft links of every ID. The next sync finds the folders again by name.

**What a fix needs.** A check that stops an older aardvark when the index has a newer schema version.

## A refused Todoist description update ends the whole Todoist sync

**Status:** open. Raised during the review of `aardvark rename` (DY-2804). If Todoist answers `403` to a description update that does not follow a refused rename, the sync stops there and the projects after it are not synced.

## Drive quota and disabled-API errors are labeled `auth`

**Status:** open. Raised during the review of `aardvark rename` (DY-2804). `background_sync.classify_failure` reads a `403` in a message as `auth`, so a used-up daily quota or a Drive API that is turned off is also recorded as `auth`, although connecting again does not help.
