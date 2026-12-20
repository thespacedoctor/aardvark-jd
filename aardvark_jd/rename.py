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

import os

from aardvark_jd import codes, db, folders, spell_check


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
        self._validate_title()
        details = spell_check.checked_title_details(
            self.title, self.settings, self.log, interactive=self.interactive,
        )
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

    def _validate_title(self):
        """
        *refuse a title that is empty or would change the folder's location*
        """
        if not self.title:
            raise ValueError("the new title is empty")
        if "/" in self.title:
            raise ValueError(f"the new title '{self.title}' contains '/', which a folder name cannot hold")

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
        oldFolderPath = idRow["folder_path"].rstrip("/")
        newFolderName = folders.id_folder_name(domain, idRow["ac_number"], idRow["item_number"], title)
        newFolderPath = f"{os.path.dirname(oldFolderPath)}/{newFolderName}"

        def update_row(folderName, folderPath):
            # THE MOVER CALLS THIS A SECOND TIME WITH THE OLD PATH TO UNDO A
            # FAILED RENAME, SO THE PATH SAYS WHICH TITLE BELONGS WITH IT.
            rowTitle = title if folderPath == newFolderPath else idRow["title"]
            db.update_id_name(self.dbConn, idRow["id_id"], folderName, folderPath, title=rowTitle)

        if newFolderPath == oldFolderPath:
            # THE MOVER RETURNS EARLY WHEN THE PATH IS UNCHANGED (E.G. ONLY
            # CAPITALS DIFFER), BUT THE INDEX STILL NEEDS THE NEW TITLE.
            update_row(newFolderName, newFolderPath)
            self.dbConn.commit()
            return newFolderPath

        try:
            folders.move_folder_and_reindex(self.dbConn, oldFolderPath, newFolderPath, update_row)
        except OSError as error:
            raise ValueError(f"could not rename '{oldFolderPath}': {error}") from error

        db.delete_dropbox_links_with_prefix(self.dbConn, oldFolderPath)
        self.dbConn.commit()
        return newFolderPath
