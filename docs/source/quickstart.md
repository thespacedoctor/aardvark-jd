# Quickstart

## Initialising a system

Create a new PARA + Johnny Decimal system by giving it a name and a parent folder to live in:

```bash
aardvark init "My Life" ~/
```

This creates the full folder tree (`00_INDEX`, `01_INBOX`, `02_PROJECTS`, `03_AREAS`, `04_RESOURCES`, `09_ARCHIVE`) under `~/My Life`, an `aardvark.db` SQLite index inside `00_INDEX`, and records the system as active in your user settings file at `~/.config/aardvark/aardvark.yaml`. Every non-ID folder is suffixed with an emoji; the static system folders carry a fixed emoji each.

## Shell completion

Enable tab completion for `aardvark`/`av`, its commands, and Johnny Decimal references, plus a working `aardvark cd`/`av cd`, by evaluating the generated script from your shell's startup file:

```bash
eval "$(aardvark shell_init zsh)"    # ~/.zshrc
eval "$(aardvark shell_init bash)"   # ~/.bashrc
```

With this loaded, `aardvark add_category A<TAB>` lists existing areas, `aardvark archive <TAB>` lists archivable references, and `aardvark <TAB>` lists the commands themselves. `aardvark --help-all` also lists every command, including the setup/connection commands that the default `--help` screen hides to keep the everyday ones easy to find.

`aardvark cd <target>`/`av cd <target>` moves the shell straight into a domain's, area's, category's or ID's folder - `aardvark cd A11.10<TAB>` completes the same references `fd` does. A plain subprocess cannot change its parent shell's working directory, which is why `shell_init` - not `completion` - is the recommended install line: it wraps `aardvark`/`av` in a shell function that does the `cd` for you and still emits the same completion script underneath. `aardvark completion zsh|bash` remains available on its own for the `~/.zsh/completions/_aardvark` fpath-cache route, but that route does not include the `cd` wrapper.

## Folder emoji

Areas, categories and projects get an emoji suggested from their title, then their description, by an offline keyword search of the `emoji` package's data. It is deliberately thin - it has no entry for "doctor" or "finance", so those land on the generic 📁 - and it makes no network call.

In an interactive session the suggestion is the prompt default; press Enter to take it or type the emoji you want:

```bash
aardvark add_area A "Health" "Doctors, dentists, prescriptions"
# Suggested emoji for 'Health': 🏥
# Press Enter to accept, or type a replacement emoji:
```

In a non-interactive session the offline pick is used as-is. Either way, pass `--emoji` to set it outright and skip the prompt:

```bash
aardvark add_area A "Taxes" "Self assessment and receipts" --emoji 🧾
```

If the pick is wrong, `set_emoji` changes it later.

### Changing an emoji later

`set_emoji` retargets something that already exists, renaming the folder and repointing the index at it in one step:

```bash
aardvark set_emoji A10-19 🏥        # an area
aardvark set_emoji A11 🩺           # a category
aardvark set_emoji P11 🌐           # a project category
aardvark set_emoji root.areas 🧭    # a static system folder
```

Renaming a folder moves everything nested inside it, so the paths recorded for those descendants are rewritten at the same time - nothing is left pointing at the old location.

In Craft, which cannot rename a folder, the next sync makes a new folder and moves everything into it, including nested folders. It then deletes the old folder, but only after it has listed that folder again and found it empty. Links to the old Craft folder stop working. Links to the folders and documents inside it do not change. If the sync cannot finish the move, it warns you and keeps the original folder: see [If a mirror cannot use the new name](#if-a-mirror-cannot-use-the-new-name).

Craft allows about 100 requests in a short window, and each folder that changes name needs up to 8 of them, plus a few for its index documents. If `repair_emoji` renames many folders, the Craft sync can take several of these windows. If it stops part-way, run `aardvark craft_sync` to continue.

### Fixing duplicate Craft folders from earlier emoji changes

Earlier versions did not move the contents. After `set_emoji` or `repair_emoji` changed a name, the sync made a new set of empty folders in Craft and left your notes in the old ones. Aardvark does not find or fix these duplicates. To fix one by hand in Craft:

1. Find the two folders that have the same code, such as `A11`, but a different emoji. The folder with the current emoji is the one that aardvark uses.
2. Open the old folder, and move your own notes and folders into the folder with the current emoji. Do the same inside each nested folder, such as `A11.10`: move what is in the old copy into the new copy with the same name.
3. Do not move an old nested folder if the new folder already has one with the same name. Move its contents instead, or you get two folders with one name.
4. The index documents that aardvark wrote, such as `A11.00 index` and the document named after each ID, can still be in the old folders. Move these too. Aardvark finds them by their link, so they keep working.
5. Check that the old folder and every folder inside it are empty, then delete the old folder.
6. Run `aardvark craft_sync`.

If you created your system before v0.2.0, its static system folders were named by the old keyword search and most will be sitting on 📁. Reset them all at once:

```bash
aardvark repair_emoji
```

## Growing the Johnny Decimal index

`02_PROJECTS`, `03_AREAS` and `04_RESOURCES` are all Johnny Decimal systems, named by their domain letter: `P`, `A` and `R`. Every reference you pass on the command-line carries that letter, so nothing has to say which system it means - `A11` is a category under Areas, `P11` the same number under Projects.

Add an area, then a category within it, then IDs within that category - each level auto-numbers itself:

```bash
aardvark add_area A "Health" "Everything related to my physical and mental health"
aardvark add_category A10-19 "Doctors" "Doctors, specialists and appointments"
aardvark add_id A11 "Cardiologist" "Dr Smith, cardiology follow-ups"
```

Area and category folders are named `<X><AC>_<title><emoji>` - domain letter, lowercase, spaces
turned into underscores, e.g. `A10_19_health🏥` and `A11_doctors🩺`. ID folders drop the emoji:
`A11.10_cardiologist`.

Every area and category also gets reserved scaffolding alongside it: an area gets its own
`<X><D0>_system⚙️` folder (occupying the reserved `X0` category slot), and a category gets ten
reserved system IDs, `.00` through `.09` (`A11.00_index🗂️`, `A11.01_inbox📥`, ... `A11.09_archive🗄️`)
- the same names/emoji as the domain-level `00_09_system` folder's own subfolders. Because `.00`-`.09`
are reserved, the first ID you create in a category is `.10`, not `.01`.

If you created your system before this scaffolding existed, or before folder names carried the
domain letter, bring it up to date in one pass:

```bash
aardvark repair_emoji
```

This renames any area/category/ID folder whose on-disk name doesn't match its stored title/emoji,
and backfills any missing reserved scaffolding - safe to run repeatedly.

## Starting a new project

A project is a Johnny Decimal ID in the `projects` domain, so it needs an existing project category to live in - add an area and category first, the same way as for `areas`/`resources`:

```bash
aardvark add_area P "Launches" "Things I'm shipping"
aardvark add_category P10-19 "Website" "The site rebuild"
aardvark add_project P11 "Relaunch"
```

Lists any zip templates found in category `P11`'s own `P11.04_templates/` folder plus "New blank project" (`README.md`, `input/`, `output/`) as the default, and creates the chosen project inside category `P11` as `P11.10_Relaunch`, with no emoji - matching every other Johnny Decimal ID. Templates are scoped to their own category - drop a zip into `P11.04_templates/` and it's only offered for projects created under `P11`. Pass `-t <templateName>` to skip the picker (`aardvark add_project P11 "Relaunch" -t website`), or `-t blank` to force the blank scaffold non-interactively.

## Searching the index

A plain term does a keyword search. Each result is the entity's Johnny Decimal code, its emoji, its title, and its
folder path:

```bash
aardvark fd doctors
```

```
A11 🩺 Doctors  /Users/you/My Life/03_AREAS🧭/A10_19_health🏥/A11_doctors🩺
A10-19 🏥 Health  /Users/you/My Life/03_AREAS🧭/A10_19_health🏥
```

Areas and categories own an emoji, so they show one; IDs never do.

Run `fd` with no argument to print the whole index as a tree, reserved `.00`-`.09` system IDs excluded:

```bash
aardvark fd
```

```
A areas
└── A10-19 🏥 Health
    └── A11 🩺 Doctors
        └── A11.10 Cardiologist

R resources

P projects
```

The three domain headings are always listed, empty or not.

Pass a Johnny Decimal reference instead of a term to jump straight to that branch - `A` or `A10-19` prints the subtree
for that area, `A11` the subtree for that category, and `A11.10` the single matching entry, the same line `fd
cardio` would have printed for it. A reference-shaped term that doesn't actually resolve falls back to an ordinary
keyword search, so `fd A11` never errors just because you meant the letter "A" followed by "11".

## Opening a folder interactively

`open` with no path launches an arrow-key picker: use the up/down arrows to move, Enter to descend into a domain,
area or category (or open the highlighted level directly), `q`/Esc to cancel. It starts pre-selected on wherever the
current directory resolves to, so if you're already inside a mirrored folder, `open` then Enter-Enter reproduces
today's "open the current directory" behaviour in two keystrokes:

```bash
cd ~/aardvark/03_AREAS/A11_doctors/A11.10_cardiologist
aardvark open
```

Passing a path explicitly (`aardvark open <path>`) skips the picker entirely, as before.

## Connecting to craft.do

Aardvark can mirror its folder tree into a [craft.do](https://craft.do) space, so the same PARA + Johnny Decimal index is browsable there too. Craft spaces can't be created via API, so the mirror lives inside your existing space as top-level folders rather than as separate spaces: `01_INBOX`, `02_PROJECTS`, `03_AREAS`, `04_RESOURCES` and `09_ARCHIVE` become top-level Craft folders, and areas, categories and IDs all nest as folders below them - an ID's folder carries a single `00 Index` document inside it. Every folder holds a `00 Index` document listing the level directly below it, one level deep, with each child's code and title linking straight to its Craft folder or document.

Create an API Connection from inside your Craft space (Connections tab in the sidebar) and copy both values it shows you - the connection's unique API URL and its token, then connect them:

```bash
aardvark connect_craft <your-api-url> <your-api-token>
```

The API URL is unique to that one connection (there's no shared global endpoint), so it has to come from Craft itself rather than being something aardvark can guess. This saves both values to your settings file and runs the first full mirror. From then on, `add_area`, `add_category`, `add_id`, `set_emoji`, `rename` and `add_project` all push their changes to Craft automatically - if a push fails, the command still succeeds locally and prints a warning rather than aborting, since the filesystem and SQLite index are always the source of truth.

To backfill an existing system, or repair drift after a failed auto-push:

```bash
aardvark craft_sync
```

Inbox and Archive are mirrored as empty top-level folders only - they aren't tracked as structured entries in the SQLite index today, so there's nothing to list inside them yet.

## Connecting to Todoist

Aardvark can also mirror into Todoist, for the actionable side reference material in Craft doesn't cover. Since a personal Todoist plan has no Workspaces, everything lives under one top-level project named after your aardvark system, with `03 AREAS` and `02 PROJECTS` nested inside it: `03 AREAS` mirrors areas and their categories, two deep, while `02 PROJECTS` mirrors every project ID as a flat list directly underneath it, skipping the project areas/categories above it. `01 INBOX`, `04 RESOURCES`, `09 ARCHIVE` and every `00-09` system folder are never mirrored.

Grab a personal API token from Todoist (Settings -> Integrations -> Developer), then connect it:

```bash
aardvark connect_todoist <your-api-token>
```

This validates the token, saves it to your settings file, and runs the first full mirror. From then on, every mutating command pushes to Todoist automatically, always before it pushes to Craft, so each mirrored project's Craft link is already in place by the time Craft's own link row is written. To backfill or repair drift on demand:

```bash
aardvark todoist_sync
```

Each mirrored project's description carries a Finder/Dropbox/Craft link row back to its sibling objects, matching the Finder/Dropbox/Todoist row Craft documents carry.

## Connecting to Google Drive

Aardvark can also mirror its folder structure - folders only, no documents - into Google Drive. Create an OAuth
client of type **Desktop app** in a Google Cloud project (APIs & Services -> Credentials), then connect it:

```bash
aardvark connect_gdrive <your-client-id> <your-client-secret>
```

This opens a browser for you to sign in and grant access (the full `drive` scope, so aardvark can also see and adopt
folders you've already created by hand - expect a one-off "unverified app" warning for a personal OAuth client
unless you've verified it with Google), captures the authorisation code over a local loopback listener, stores a
refresh token in your settings file, and runs the first full mirror.

At your Drive root, aardvark creates one folder named after your aardvark system, and inside it mirrors
`01_INBOX`, `02_PROJECTS`, `03_AREAS`, `04_RESOURCES` and `09_ARCHIVE`, with areas/categories/IDs nested under each
domain exactly as they are on disk - `00_INDEX` is deliberately excluded, since it holds `aardvark.db`, which has no
business leaving your machine. Every system folder only carries its three commonly used reserved subfolders -
`P01_inbox📥`, `P04_templates📐`, `P09_archive🗄️` (rendered per domain) - the other reserved slots aren't
mirrored. No documents are written, only folders.

To backfill or repair drift on demand:

```bash
aardvark gdrive_sync
```

If a folder already exists at the right place and name in Drive, aardvark adopts its existing folder ID instead of
creating a duplicate - this also means a corrupted or reset local database can be repaired by re-running the sync
rather than by re-creating everything from scratch.

## Opening a folder in Craft, Todoist and Google Drive

Once connected, `open` resolves a filesystem path back to whichever of the Craft folder/document, Todoist project and
Google Drive folder mirror it, and opens every one that's synced:

```bash
cd ~/aardvark/03_AREAS/A11_doctors/A11.10_cardiologist
aardvark open
```

It defaults to the current directory, or takes a path directly: `aardvark open <path>`. Every command is also available under the shorter `av` alias - `av open` does the same thing.

## Adding Dropbox links

If your aardvark system root sits inside a Dropbox-synced folder, every document `craft_sync` writes to (and every project `todoist_sync` writes to) also gets a Dropbox share link alongside its Finder link. Create an app in the [Dropbox App Console](https://www.dropbox.com/developers/apps) (with the `sharing.write`, `sharing.read` and `files.metadata.read` scopes), then connect it:

```bash
aardvark connect_dropbox <your-app-key> <your-app-secret>
```

This opens a browser to authorise the app, prompts you to paste back the code Dropbox shows you, and stores a long-lived refresh token in your settings file - Dropbox access tokens themselves only last 4 hours, so aardvark re-exchanges the refresh token on every sync rather than needing you to reconnect. `craft_sync` mints each folder's share link once and caches it, so re-running doesn't re-request one that already exists.

## Renaming an ID or project

`rename <ref> <title>` changes the title of one ID. A project is an ID too, so the same command renames it:

```bash
aardvark rename A11.10 "Heart clinic"
```

```
A11.10  /Users/you/My Life/03_AREAS🧭/A10_19_health🏥/A11_doctors🩺/A11.10_heart_clinic
```

The command renames the folder and updates the index. The code (`A11.10`) and the description do not change. The new title is spell-checked in the same way as in `add_id`.

`rename` refuses areas, categories and the reserved `.00` to `.09` IDs. It also refuses a title that is empty, contains `/` or a control character such as a line break, or makes a folder name longer than 255 bytes. A refused command changes nothing.

The mirrors follow in the background, or before the command ends if you pass `--wait`:

- **Google Drive and Todoist:** the existing folder or project gets the new name. It keeps its contents and its link.
- **Craft:** the Craft API cannot rename a folder. The sync makes a new folder, moves every document and subfolder into it, and changes the title of the index document. It deletes the old folder only after it has listed that folder again and found it empty. Links to the old Craft folder stop working, but links to the documents inside it do not change.
- **Dropbox:** aardvark forgets the saved share links for the old path, and the next sync asks for new ones.

Links that you have already shared from Dropbox probably keep working, but this is not confirmed. The Dropbox Help Center does not say what happens to a share link when you rename its folder. Answers in the [Dropbox Community](https://community.dropbox.com/en/discussion/327043/renaming-folders-does-this-break-the-link-in-the-content-thats-in-the-folder) say that the link survives. Test an important link after you rename its folder.

### If a mirror cannot use the new name

Sometimes another folder or project already has the new name. The sync then leaves both items as they are, and the ID stays linked to the original one. It never merges or deletes them. Each later command prints a warning that names the item:

```
warning: gdrive: 'A11.10 cardiologist' was not renamed to 'A11.10 heart clinic', because another folder there has that name - rename or move one of them, then run `aardvark craft_sync`
```

Rename or move the other item in that service, then run `aardvark craft_sync`. In Craft, the other folder can be an empty one that an interrupted sync left behind. If it is empty, you can delete it by hand.

Craft has a second form of this problem. If two folders in the same place have the same name, aardvark sometimes cannot tell which one is its own. It then leaves both folders alone, does not sync anything inside them, and warns you. Rename or move the folder that is not aardvark's, then run `aardvark craft_sync`.

You get a different warning if an old Craft folder could not be emptied, or if Google Drive or Todoist refused the new name. In that case, run `aardvark craft_sync` to try again. The next background sync also tries again. Until a Craft move is finished, the item stays linked to its old folder, and some of its contents can already be in the new one. Nothing is lost or copied.

Three warnings need a different action from you:

- **Todoist refused the change:** either you cannot edit that project, or the Todoist login that aardvark uses has no edit rights. Ask the owner of the project for edit access, or run `aardvark connect_todoist <apiToken>` with a token that can edit.
- **Craft refused the title of the index document:** the contents still move to the new folder. Change the title of the document by hand in Craft, or give the ID another title with `aardvark rename`.
- **Craft refused to delete an empty old folder:** the move is finished. Delete the old folder by hand in Craft.

If more than one item has a problem, the warning gives the number of items and the message for the first one. An expired token, a rate limit, or a service that is down is not a problem with one item. It ends the sync for that service, and the warning says that the last sync failed.

### Limits of a move in Craft

- **A note added at the last moment can end up one level higher.** Aardvark deletes an old folder immediately after it finds the folder empty. If you add a note to that folder between the two steps, Craft puts the note in the parent folder. The note is not lost.
- **A folder with the old name can be taken for the original.** Aardvark finds a folder by its Craft ID. If that ID no longer exists, it looks for one folder with the recorded name in the same place, because Craft can give a new folder a different ID. If you deleted the original and made another folder with exactly that name, aardvark uses your folder.
- **Going back to an older version of aardvark clears the links between IDs and Craft.** The next sync finds the Craft folders again by name.
## Adopting folders that you renamed by hand

If you rename an ID folder in Finder, the index still has the old name. Commands such as `cd`, `rename` and `archive` then fail for that ID. `adopt` brings the index in line with the folder:

```bash
aardvark adopt A11.10
```

```
A11.10  /Users/you/My Life/03_AREAS🧭/A10_19_health🏥/A11_doctors🩺/A11.10_heart_clinic
```

Without a reference, `aardvark adopt` looks for every renamed ID folder, projects included. It adopts the clear cases and lists the others.

An ID is a clear case when its old folder name is gone, and one folder in the same place starts with its code. For each one, `adopt` does this:

1. It takes the title from the folder name. `A11.10 Heart Clinic` and `A11.10 - Heart Clinic` both give the title `Heart Clinic`. If only capitals, spaces, underscores or the separator after the code changed, the ID keeps the title it had. A dot or dash at the start of a new title is dropped too, so `A11.10 .NET notes` gives `NET notes`.
2. It shows you the title. Press Enter to accept it, or edit it first. There is no prompt with `--json`, or when no terminal is connected. The title is not spell-checked.
3. It gives the folder its standard name, for example `A11.10_heart_clinic`, and updates the index.
4. It starts a sync, so that the mirrors get the new title in the same way as after `rename`. Pass `--wait` to wait for the sync.

### Folders that `adopt` leaves alone

In these cases `adopt` changes nothing, tells you what it found, and exits with code 1:

| What `adopt` finds | What to do |
| --- | --- |
| The code was changed or removed | Put the code back at the start of the folder name. The message says so if the new code belongs to another ID. |
| The folder has a new title, and another ID in the same place has no folder with its code. The folder may be the one of that other ID, with the wrong code. | If the folder does belong to the ID whose code it has, run `aardvark adopt` with that code, for example `aardvark adopt A11.11`. If not, correct the code. |
| Two or more folders have the code | Keep the code on one of them only. |
| The folder with the code is a link | Put the folder itself there. A link that aardvark already has in its index keeps working. |
| No folder has the code | Put the folder back. The ID stays in the index. |
| The folder of an area or category was renamed or cannot be read | Put that folder back under its old name. `adopt` reports it once, and not every ID in it. |
| Another item already has the standard name | Rename or move one of them. |
| The folder name has no title that aardvark can use | Rename the folder. |

Then run `aardvark adopt` again. If the recorded folder is still there and a second folder has the same code, `adopt` keeps the recorded one and prints a warning. The exit code is then 0.

### What a sync does before you adopt

A sync never adopts a folder. It leaves the items of that ID in Craft, Google Drive and Todoist as they are, and records a warning:

```
warning: craft: A11.10 was left as it is here, because its folder 'A11.10_cardiologist' was renamed, moved or deleted by hand - run `aardvark adopt A11.10`
```

If the folder of an area or category is missing, the sync leaves everything in it as it is, and gives one warning for that folder.

## Archiving an area, category or project

`archive <ref>` retires an area, category or project ID - and everything nested inside it - freeing its Johnny
Decimal number for reuse:

```bash
aardvark archive A11.10
```

This moves the folder on disk to the nearest `09_archive` folder above it (an ID moves into its own category's
`AC.09_archive🗄️`; a category into its area's `A0.09_archive🗄️`; an area into the domain's root
`09_ARCHIVE🗄️`), does the same move in Google Drive if connected, flags the entry archived in the database -
removing it from the index and freeing its number for the next `add_area`/`add_category`/`add_id`/`add_project`
- and archives (not deletes) its mirrored Todoist project. The archived folder name carries a date suffix so that,
once a number is reused, the old and new occupants never collide inside the same archive folder.

Craft's API can neither move nor delete a folder or document, so archiving there is necessarily best-effort: aardvark
drops a warning block into the folder's index document and prints a note that you'll need to delete the Craft folder
by hand. If a sync had not finished moving that folder to a new name, the note names both folders: check both before you
delete them. There is no `unarchive` in this version - `archive` moves real folders and asks for confirmation before it
does (skip the prompt with `-y`/`--yes`).

## Command-Line Usage

:::{include} usage.md
:::
