#!/usr/bin/env python
# encoding: utf-8
"""
*Change the title of an existing Johnny Decimal ID, renaming its folder to match*

Only the title changes: the code and the description stay as they are. The
mirrors are not touched here. The sync that follows finds each mirrored item
by its stored id and renames it - see `gdrive_sync`, `todoist_sync` and
`craft_rename`.

Author
: David Young
"""

import collections
import os
import unicodedata

from aardvark_jd import codes, db, folders, spell_check


# THE LONGEST SINGLE FOLDER NAME macOS AND LINUX FILESYSTEMS STORE, IN BYTES.
_MAX_FOLDER_NAME_BYTES = 255

# CONTROL CHARACTERS, INVISIBLE FORMATTING (E.G. TEXT-DIRECTION OVERRIDES),
# LONE SURROGATES, AND LINE AND PARAGRAPH SEPARATORS.
_UNPRINTABLE_CATEGORIES = ("Cc", "Cf", "Cs", "Zl", "Zp")

# THE ZERO-WIDTH NON-JOINER AND JOINER ARE `Cf`, BUT SOME SCRIPTS AND MANY
# EMOJI (👩‍⚕️) ARE SPELLED WITH THEM.
_ALLOWED_JOINERS = ("\u200c", "\u200d")

# EVERYTHING ABOUT AN ID THAT A RENAME CHANGES IN ITS INDEX ROW.
_RowState = collections.namedtuple("_RowState", ["title", "folderName", "folderPath"])


class rename(object):
    """
    *retitle one Johnny Decimal ID, projects included*

    **Key Arguments:**

    - ``log`` -- logger
    - ``dbConn`` -- an open SQLite connection
    - ``ref`` -- the ID's reference, e.g. `"A11.10"`
    - ``title`` -- the new title
    - ``settings`` -- the aardvark settings dict. Default `None`.
    - ``interactive`` -- may the spell-check prompt? Default `None`, meaning "ask if stdin is a terminal". `--json` passes `False`.

    **Usage:**

    ```python
    from aardvark_jd.rename import rename
    code, folderPath, details = rename(
        log=log, dbConn=dbConn, ref="A11.10", title="Heart clinic"
    ).get()
    ```
    """

    def __init__(self, log, dbConn, ref, title, settings=None, interactive=None):
        self.log = log
        self.dbConn = dbConn
        self.ref = (ref or "").strip().upper()
        self.title = (title or "").strip()
        self.settings = settings
        self.interactive = interactive

    def get(self):
        """
        *rename the ID's folder and update its index row*

        **Return:**

        - ``code`` -- the ID's Johnny Decimal code, unchanged by the rename
        - ``folderPath`` -- the ID folder's new absolute path
        - ``details`` -- what the JSON contract reports about the spell-check: `corrections` applied and `suggestions` still outstanding

        **Raises:**

        - ``ValueError`` -- if the ref is not a renameable ID, the title is invalid, or the folder cannot be renamed
        """
        self.log.debug("starting the ``get`` method")

        # EVERYTHING THAT CAN BE REFUSED IS REFUSED BEFORE ANY WRITE.
        domain, idRow = self._resolve_id()
        self._validate_title(domain, idRow, self.title)
        details = spell_check.checked_title_details(
            self.title, self.settings, self.log, interactive=self.interactive,
        )
        self._validate_title(domain, idRow, details["title"])
        folderPath = self._apply_title(domain, idRow, details["title"])
        code = codes.format_id_code(domain, idRow["ac_number"], idRow["item_number"])

        self.log.debug("completed the ``get`` method")
        return code, folderPath, {
            "corrections": details["corrections"],
            "suggestions": details["suggestions"],
        }

    def _resolve_id(self):
        """
        *find the index row to rename, refusing anything that is not a user-created ID*

        **Return:**

        - ``domain``, ``idRow`` -- the ID's domain and its `ids` row
        """
        if not codes.is_id_ref(self.ref):
            raise ValueError(
                f"cannot rename '{self.ref}' - `rename` takes IDs only, projects included (e.g. \"A11.10\")"
            )
        domain, acNumber, itemNumber = codes.split_id_ref(self.ref)
        if itemNumber < folders.MIN_ITEM_NUMBER:
            raise ValueError(f"cannot rename '{self.ref}' - `.00` to `.09` are reserved system IDs")
        idRow = db.get_id(self.dbConn, domain, acNumber, itemNumber)
        if idRow is None:
            raise ValueError(f"no ID '{self.ref}' in the index")
        return domain, idRow

    def _validate_title(self, domain, idRow, title):
        """
        *refuse a title that cannot be part of a folder name*

        Run on the title as typed, and again on the one the spell-check
        returns, since a correction can change it.

        **Key Arguments:**

        - ``domain`` -- the ID's domain
        - ``idRow`` -- the ID's `ids` row
        - ``title`` -- the title to check
        """
        if not title.strip():
            raise ValueError("the new title is empty")
        if "/" in title:
            raise ValueError(f"the new title {title!r} contains '/', which a folder name cannot hold")
        if any(
            unicodedata.category(character) in _UNPRINTABLE_CATEGORIES and character not in _ALLOWED_JOINERS
            for character in title
        ):
            # `ascii` SO THE MESSAGE SHOWS THE CHARACTER INSTEAD OF EMITTING IT.
            raise ValueError(f"the new title {ascii(title)} contains a control or other non-printable character")
        nameBytes = len(self._folder_name(domain, idRow, title).encode("utf-8"))
        if nameBytes > _MAX_FOLDER_NAME_BYTES:
            raise ValueError(
                f"the new title is too long - its folder name would be {nameBytes} bytes, "
                f"and the limit is {_MAX_FOLDER_NAME_BYTES}"
            )

    @staticmethod
    def _folder_name(domain, idRow, title):
        """*the on-disk name the ID's folder gets with this title*"""
        return folders.id_folder_name(domain, idRow["ac_number"], idRow["item_number"], title)

    def _apply_title(self, domain, idRow, title):
        """
        *write the title to the index and rename the folder, or leave both as they were*

        **Key Arguments:**

        - ``domain`` -- the ID's domain
        - ``idRow`` -- the ID's `ids` row
        - ``title`` -- the spell-checked title

        **Return:**

        - ``folderPath`` -- the ID folder's new absolute path
        """
        oldState = _RowState(idRow["title"], idRow["folder_name"], idRow["folder_path"])
        oldFolderPath = oldState.folderPath.rstrip("/")
        newFolderName = self._folder_name(domain, idRow, title)
        newState = _RowState(title, newFolderName, f"{os.path.dirname(oldFolderPath)}/{newFolderName}")

        def write(state):
            db.update_id_name(
                self.dbConn, idRow["id_id"], state.folderName, state.folderPath, title=state.title,
            )

        if newState.folderPath == oldFolderPath:
            # THE MOVER RETURNS EARLY WHEN THE PATH IS UNCHANGED (E.G. ONLY
            # CAPITALS DIFFER), BUT THE INDEX STILL NEEDS THE NEW TITLE.
            write(newState)
            self.dbConn.commit()
            return newState.folderPath

        try:
            folders.move_folder_and_reindex(
                self.dbConn, oldFolderPath, newState.folderPath,
                updateRows=lambda _name, _path: write(newState),
                restoreRows=lambda: write(oldState),
            )
        except OSError as error:
            raise ValueError(f"could not rename '{oldFolderPath}': {error}") from error

        db.delete_dropbox_links_with_prefix(self.dbConn, oldFolderPath)
        self.dbConn.commit()
        return newState.folderPath
