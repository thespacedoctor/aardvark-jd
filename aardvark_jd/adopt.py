#!/usr/bin/env python
# encoding: utf-8
"""
*Bring the index in line with ID folders that were renamed outside aardvark*

An ID is adopted only when it is clear which folder is its own: the recorded
folder is missing, and one folder beside it starts with the ID's code. Every
other case is reported, and changes neither the disk nor the index.

The mirrors are not touched here. The sync that follows gives them the new
title, as it does after `rename`.

Author
: David Young
"""

import os
import sys
from typing import Any, NamedTuple

try:
    import readline
except ImportError:
    # NOT EVERY PYTHON IS BUILT WITH IT. THE PROMPT THEN SHOWS THE TITLE IN BRACKETS.
    readline = None

from aardvark_jd import codes, db, folders, hand_renames, refs
from aardvark_jd.rename import rename

# THE MOST FOLDER NAMES THAT ONE MESSAGE SUGGESTS.
_MAX_SUGGESTIONS = 3


class adopted_id(NamedTuple):
    """*one ID that now matches its folder*"""

    code: str
    idKey: str
    folderPath: str


class not_adopted(ValueError):
    """
    *an ID, or the parent of several, that was left as it is because the case is not clear*

    **Key Arguments:**

    - ``code`` -- the ID's code, or the parent's
    - ``kind`` -- `code_changed`, `duplicate`, `link`, `missing`, `parent_missing`, `invalid_title`, `name_taken`, `skipped` or `not_renamed`
    - ``message`` -- what is wrong and what to do about it
    - ``folderNames`` -- the folders on disk that the message is about. Default *()*.
    """

    def __init__(self, code, kind, message, folderNames=()):
        super().__init__(f"{code} was not adopted: {message}")
        self.code = code
        self.kind = kind
        self.folderNames = list(folderNames)


class _Candidate(NamedTuple):
    """*a missing ID and the one folder that carries its code*"""

    code: str
    idRow: Any
    folderName: str


class adopt(object):
    """
    *adopt one ID whose folder was renamed by hand, or every one that is found*

    **Key Arguments:**

    - ``log`` -- logger
    - ``dbConn`` -- an open SQLite connection
    - ``ref`` -- the ID's reference, e.g. `"A11.10"`. Default `None`, which scans every ID, projects included.
    - ``interactive`` -- may this ask for the title? Default `None`, meaning "ask if stdin is a terminal". `--json` passes `False`.

    **Usage:**

    ```python
    from aardvark_jd.adopt import adopt
    adopted, notAdopted, warnings = adopt(log=log, dbConn=dbConn, ref="A11.10").get()
    ```
    """

    def __init__(self, log, dbConn, ref=None, interactive=None):
        self.log = log
        self.dbConn = dbConn
        self.ref = ref
        self.interactive = sys.stdin.isatty() if interactive is None else interactive
        self.found = None
        self.namesInPlace = {}

    def get(self):
        """
        *adopt every clear case, and collect the rest*

        Every title is settled before the first folder is touched, so
        stopping at a prompt changes nothing.

        **Return:**

        - ``adopted`` -- a list of `adopted_id`
        - ``notAdopted`` -- a list of `not_adopted`, always empty when a ref was given
        - ``warnings`` -- a message for each extra folder that has the code of an ID whose recorded folder is in place

        **Raises:**

        - ``ValueError`` -- if the ref is not a user-created ID, or if that one ID could not be adopted
        """
        self.log.debug("starting the ``get`` method")

        if self.ref:
            idRows = [refs.resolve_user_id(self.dbConn, self.ref, "adopt")[1]]
        else:
            idRows = [
                idRow for domain in codes.DOMAINS for category in db.list_categories(self.dbConn, domain)
                for idRow in db.list_ids(self.dbConn, domain, category["category_id"])
            ]
        self.found = hand_renames.survey(self.dbConn)
        self.namesInPlace = self._names_in_place()

        titled, notAdopted = self._attempt_each(idRows, self._settle)
        adopted, refused = self._attempt_each(titled, lambda pair: self._apply(*pair))
        notAdopted = [*self._parent_problems(idRows), *notAdopted, *refused]
        if self.ref and notAdopted:
            raise notAdopted[0]

        self.log.debug("completed the ``get`` method")
        return adopted, notAdopted, self._extra_folder_warnings(idRows)

    @staticmethod
    def _attempt_each(items, attempt):
        """*run `attempt` on each item, returning its results that are not `None`, and the refusals it raised*"""
        results, refusals = [], []
        for item in items:
            try:
                result = attempt(item)
            except not_adopted as refusal:
                refusals.append(refusal)
            else:
                if result is not None:
                    results.append(result)
        return results, refusals

    def _settle(self, idRow):
        """
        *decide which folder and title an ID should have*

        **Key Arguments:**

        - ``idRow`` -- the ID's `ids` row

        **Return:**

        - ``candidate``, ``title`` -- a `_Candidate` and its new title, or `None` if the recorded folder is not known to be missing
        """
        if str(idRow["id_id"]) not in self.found.missingIds:
            return None
        candidate = self._find_folder(idRow)
        return candidate, self._choose_title(candidate)

    def _find_folder(self, idRow):
        """
        *the one folder that carries a missing ID's code*

        **Key Arguments:**

        - ``idRow`` -- the ID's `ids` row

        **Return:**

        - ``candidate`` -- a `_Candidate`

        **Raises:**

        - ``not_adopted`` -- if there is no such folder, more than one, a link, or one that seems to belong to another ID
        """
        code = _code_of(idRow)
        matches = self._folders_with_code(idRow)
        if len(matches) > 1:
            raise not_adopted(
                code, "duplicate",
                f"{len(matches)} folders in '{_parent_name(idRow)}' have this code, {_quoted(matches)} - "
                f"keep the code on one of them only, then run `aardvark adopt {code}`",
                matches,
            )
        if not matches:
            raise self._explain_no_match(idRow)

        if os.path.islink(f"{_parent_path(idRow)}/{matches[0]}"):
            raise not_adopted(
                code, "link",
                f"{_quoted(matches)} is a link, and `adopt` renames real folders only - "
                f"put the folder itself there, then run `aardvark adopt {code}`",
                matches,
            )
        self._check_owner(idRow, matches[0])
        return _Candidate(code, idRow, matches[0])

    def _check_owner(self, idRow, folderName):
        """
        *refuse a folder that carries a missing ID's code but may be the folder of another missing ID*

        A new title alone does not say which ID a folder belongs to. If a
        missing ID beside this one has no folder with its own code, the user
        may have typed the wrong code on that ID's folder. A scan does not
        guess. With a ref, the user has named the ID, and a neighbor that
        was deleted for good must not block it.

        **Key Arguments:**

        - ``idRow`` -- the missing ID's `ids` row
        - ``folderName`` -- the one folder that carries its code

        **Raises:**

        - ``not_adopted`` -- if the folder may be another ID's
        """
        code = _code_of(idRow)
        slug = _comparable_slug(hand_renames.title_in(folderName))
        if slug == _slug_of(idRow):
            return
        otherRows = [
            otherRow for otherRow in self.found.missingIds.values()
            if otherRow["id_id"] != idRow["id_id"] and _parent_path(otherRow) == _parent_path(idRow)
        ]
        for otherRow in otherRows:
            if _slug_of(otherRow) == slug:
                raise not_adopted(
                    code, "code_changed",
                    f"the folder {_quoted([folderName])} has the title of {_code_of(otherRow)} "
                    f"'{folders.short_name(otherRow['title'])}', whose own folder is missing - "
                    "give each folder the code of its own ID, then run `aardvark adopt`",
                    [folderName],
                )
        lostRow = next((otherRow for otherRow in otherRows if not self._folders_with_code(otherRow)), None)
        if lostRow is not None and not self.ref:
            raise not_adopted(
                code, "code_changed",
                f"the folder {_quoted([folderName])} has a new title, and no folder has the code of "
                f"{_code_of(lostRow)} '{folders.short_name(lostRow['title'])}', so it may be that ID's folder "
                f"with the wrong code - if it does belong to {code}, run `aardvark adopt {code}`",
                [folderName],
            )

    def _names_in_place(self):
        """*`{parent folder path: names}` of every recorded folder that a sync would not leave alone*"""
        namesInPlace = {}
        for entityType, entityKey, folderPath in self.found.recordedPaths:
            if (entityType, entityKey) not in self.found.leftAlone:
                parentPath, name = os.path.split(folderPath.rstrip("/"))
                namesInPlace.setdefault(parentPath, set()).add(hand_renames.nfc(name))
        return namesInPlace

    def _explain_no_match(self, idRow):
        """*the `not_adopted` for an ID whose code is on no folder: a changed code if one has its title, else a missing folder*"""
        code = _code_of(idRow)
        recordedNames = self.namesInPlace.get(_parent_path(idRow), set())
        unknownNames = sorted(
            name for name in self._sibling_names(idRow)
            if hand_renames.nfc(name) not in recordedNames and not name.startswith(".")
        )
        lookalikes = [
            name for name in unknownNames
            if _comparable_slug(hand_renames.title_in(name)) == _slug_of(idRow)
        ]
        restore = f"put the code {code} back at the start of its name, then run `aardvark adopt {code}`"
        if lookalikes:
            conflicts = "".join(self._describe_owner(name) for name in lookalikes)
            return not_adopted(
                code, "code_changed",
                f"its code was changed or removed, and its folder is now {_quoted(lookalikes)}{conflicts} - {restore}",
                lookalikes,
            )
        suggestion = ""
        if unknownNames:
            more = " or another one" if len(unknownNames) > _MAX_SUGGESTIONS else ""
            suggestion = f". If its folder is now {_quoted(unknownNames[:_MAX_SUGGESTIONS], ' or ')}{more}, {restore}"
        return not_adopted(
            code, "missing",
            f"no folder in '{_parent_name(idRow)}' has this code, and its folder "
            f"'{folders.short_name(idRow['folder_name'])}' is missing. The index still has the ID{suggestion}",
            unknownNames,
        )

    def _describe_owner(self, folderName):
        """*a clause that says who owns the code on a folder, or nothing if the code is free or absent*"""
        code = hand_renames.code_in(folderName)
        if code is None:
            return ""
        domain, acNumber, itemNumber = codes.split_id_ref(code)
        if itemNumber < folders.MIN_ITEM_NUMBER:
            return f". The code {code} is reserved"
        owner = db.get_id(self.dbConn, domain, acNumber, itemNumber)
        return f". The code {code} belongs to '{folders.short_name(owner['title'])}'" if owner else ""

    def _choose_title(self, candidate):
        """
        *the title an adopted ID gets: the one in its folder name, unless the user edits it*

        **Key Arguments:**

        - ``candidate`` -- a `_Candidate`

        **Return:**

        - ``title`` -- a title that is fit for a folder name
        """
        idRow = candidate.idRow
        title = hand_renames.title_in(candidate.folderName)
        storedTitle = idRow["title"] if _comparable_slug(title) == _slug_of(idRow) else None
        title = storedTitle or title

        while True:
            chosenTitle = title
            if self.interactive:
                try:
                    chosenTitle = _edit_title(candidate.code, title)
                except EOFError:
                    raise not_adopted(
                        candidate.code, "skipped", "no title was given", [candidate.folderName],
                    ) from None
                # THE PROMPT SHOWS A CLEANED TITLE, SO ACCEPTING IT MUST NOT CHANGE THE STORED ONE
                if storedTitle and chosenTitle == folders.printable_line(storedTitle):
                    chosenTitle = storedTitle
            try:
                rename.validate_title(idRow["domain"], idRow, chosenTitle)
            except ValueError as error:
                if self.interactive:
                    print(f"error: {error}", file=sys.stderr)
                    title, storedTitle = chosenTitle, None
                    continue
                raise not_adopted(
                    candidate.code, "invalid_title",
                    f"its folder {_quoted([candidate.folderName])} does not give a usable title ({error}) - "
                    f"rename the folder, then run `aardvark adopt {candidate.code}`",
                    [candidate.folderName],
                ) from error
            return chosenTitle

    def _apply(self, candidate, title):
        """
        *point the index at the folder's standard name, and give the folder that name*

        The index is written first. If the process stops before the folder
        is renamed, the recorded folder is missing again, and the folder on
        disk still has the title as the user typed it. So `adopt` can be
        run again. A title that was edited at the prompt is lost then,
        because only the index had it, and the next run suggests the one in
        the folder name.

        The cached Dropbox links of the old path go in the same
        transaction. If the rename fails, they are not put back: the next
        sync makes them again.

        **Key Arguments:**

        - ``candidate`` -- a `_Candidate`
        - ``title`` -- the ID's new title

        **Return:**

        - ``adopted`` -- an `adopted_id`
        """
        idRow = candidate.idRow
        recordedPath = idRow["folder_path"].rstrip("/")
        actualPath = f"{_parent_path(idRow)}/{candidate.folderName}"
        newName = folders.id_folder_name(idRow["domain"], idRow["ac_number"], idRow["item_number"], title)
        newPath = f"{_parent_path(idRow)}/{newName}"
        if not _is_free_for(actualPath, newPath):
            raise not_adopted(
                candidate.code, "name_taken",
                f"its folder {_quoted([candidate.folderName])} would become '{folders.short_name(newName)}', "
                "but there is already an item with that name - rename or move one of them, "
                f"then run `aardvark adopt {candidate.code}`",
                [candidate.folderName, newName],
            )

        def point_index_at_new_name(_name=None, _path=None):
            db.update_id_name(self.dbConn, idRow["id_id"], newName, newPath, title=title)
            db.rewrite_folder_path_prefix(self.dbConn, recordedPath, newPath)
            if newPath != recordedPath:
                db.delete_dropbox_links_with_prefix(self.dbConn, recordedPath)

        def restore_index():
            db.update_id_name(
                self.dbConn, idRow["id_id"], idRow["folder_name"], idRow["folder_path"], title=idRow["title"],
            )
            db.rewrite_folder_path_prefix(self.dbConn, newPath, recordedPath)

        try:
            if actualPath == newPath:
                try:
                    point_index_at_new_name()
                except Exception:
                    self.dbConn.rollback()
                    raise
            else:
                folders.move_folder_and_reindex(
                    self.dbConn, actualPath, newPath,
                    updateRows=point_index_at_new_name, restoreRows=restore_index,
                )
        except (OSError, ValueError) as error:
            raise not_adopted(
                candidate.code, "not_renamed",
                f"could not rename its folder {_quoted([candidate.folderName])}: "
                f"{folders.printable_line(str(error))}",
                [candidate.folderName],
            ) from error

        self.dbConn.commit()
        return adopted_id(candidate.code, str(idRow["id_id"]), newPath)

    def _parent_problems(self, idRows):
        """*a `not_adopted` for each missing parent, or with a ref only for the one above that ID*"""
        return [
            not_adopted(
                parent.label.strip("`"), "parent_missing",
                f"{parent.describe()}, so nothing in it could be checked. `adopt` takes IDs only - "
                "put the folder back under that name, then run `aardvark adopt`",
            )
            for parent in self.found.missingParents
            if not self.ref or idRows[0]["folder_path"].startswith(f"{parent.folderPath.rstrip('/')}/")
        ]

    def _extra_folder_warnings(self, idRows):
        """*a message for each ID that is in place but shares its code with another folder*"""
        warnings = []
        for idRow in idRows:
            if ("id", str(idRow["id_id"])) in self.found.leftAlone:
                continue
            recordedName = hand_renames.recorded_name_on_disk(idRow["folder_path"], self._sibling_names(idRow))
            extraNames = [name for name in self._folders_with_code(idRow) if name != recordedName]
            if extraNames:
                warnings.append(
                    f"{_code_of(idRow)} keeps its folder {_quoted([recordedName])}, but "
                    f"{_quoted(extraNames)} in the same place {'has' if len(extraNames) == 1 else 'have'} the same code"
                )
        return warnings

    def _sibling_names(self, idRow):
        """*the names of the folders that are now in the folder where the index says the ID is*"""
        return self.found.folderNames.get(_parent_path(idRow), frozenset())

    def _folders_with_code(self, idRow):
        """*the folders beside an ID's recorded folder whose names start with the ID's code, sorted*"""
        return sorted(
            name for name in self._sibling_names(idRow)
            if hand_renames.code_in(name) == _code_of(idRow)
        )


def _edit_title(code, title):
    """
    *ask for an ID's title, with the suggested one ready to edit*

    **Key Arguments:**

    - ``code`` -- the ID's code
    - ``title`` -- the title to suggest

    **Return:**

    - ``title`` -- the reply, or the suggested title if the reply is empty. The suggestion is on one line, without control characters.
    """
    title = folders.printable_line(title)
    if readline is None:
        return input(f"Title for {code} [{title}]: ").strip() or title
    readline.set_startup_hook(lambda: readline.insert_text(title))
    try:
        return input(f"Title for {code} (press Enter to accept): ").strip() or title
    finally:
        readline.set_startup_hook(None)


def _is_free_for(actualPath, newPath):
    """*is a name unused, or used only by the folder that is to get it, as on a case-insensitive disk?*"""
    try:
        return os.path.samestat(os.lstat(newPath), os.lstat(actualPath))
    except FileNotFoundError:
        # THE FOLDER MOVER REPORTS IT IF `actualPath` IS THE ONE THAT IS GONE
        return True
    except OSError:
        return False


def _code_of(idRow):
    """*an `ids` row's Johnny Decimal code*"""
    return codes.format_id_code(idRow["domain"], idRow["ac_number"], idRow["item_number"])


def _slug_of(idRow):
    """*an `ids` row's title in the form that `_comparable_slug` gives*"""
    return _comparable_slug(hand_renames.nfc(idRow["title"]))


def _comparable_slug(title):
    """
    *a title as a folder name has it, without separators at the start*

    `title_in` drops the separators after a code, so a stored title such
    as `"-20 freezer"` has to lose its own before the two are compared.
    """
    slug = folders.slugify(title)
    return hand_renames.without_leading_separators(slug) or slug


def _parent_path(idRow):
    """*the folder that an ID's recorded folder is in*"""
    return os.path.dirname(idRow["folder_path"].rstrip("/"))


def _parent_name(idRow):
    """*the name of the folder that an ID's recorded folder is in, for a message*"""
    return folders.short_name(os.path.basename(_parent_path(idRow)))


def _quoted(names, separator=" and "):
    """*folder names in quotes, made safe to print*"""
    return separator.join(f"'{folders.short_name(name)}'" for name in names)
