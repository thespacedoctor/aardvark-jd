#!/usr/bin/env python
# encoding: utf-8
"""
*Find the ID folders that are no longer on disk under the name the index records*

`survey` compares the index with the disk and changes neither. `adopt` uses
it to find the folders a user renamed in Finder. Each sync uses it to leave
the mirrored items of a missing folder as they are.

Names are compared with a listing of the parent folder. An existence check is
not enough: on a case-insensitive disk, the recorded path still opens after a
rename that changes only capitals.

Author
: David Young
"""

import os
import re
import unicodedata
from typing import Any, NamedTuple

from aardvark_jd import codes, db, folders

# AN ID CODE AT THE START OF A FOLDER NAME, INCLUDING THE OLDER `A.11.10` FORM.
# NO DIGIT MAY FOLLOW IT, SO `A11.100` AND `A11.10.2` DO NOT READ AS `A11.10`.
_LEADING_CODE_RE = re.compile(r"\s*([APR])\.?([0-9]{2})\.([0-9]{2})(?!\.?[0-9])", re.IGNORECASE)

# WHAT A USER MAY TYPE BETWEEN THE CODE AND THE TITLE, AS IN `A11.10 - Heart`.
_LEADING_SEPARATORS_RE = re.compile(r"\A[\s\-_.:\u2013\u2014]+")


class missing_parent(NamedTuple):
    """*an area, a category or a domain's root folder that cannot be listed, so nothing below it can be checked*"""

    entityType: str
    domain: str
    label: str
    folderPath: str
    problem: str

    def describe(self):
        """*one line that says which folder it is and what is wrong with it*"""
        name = folders.short_name(os.path.basename(self.folderPath.rstrip("/")))
        return f"the folder of {self.label}, '{name}', {self.problem}"


class disk_survey(NamedTuple):
    """
    *what `survey` found*

    - ``missingIds`` -- `{id_id as text: ids row}` for each ID whose recorded folder is missing from a parent that can be read
    - ``missingParents`` -- a list of `missing_parent`, the highest one only in each branch of the tree
    - ``leftAlone`` -- the `(entityType, entityKey)` of everything that a sync must not touch: each missing ID, and each missing parent with all that the index has below it
    - ``folderNames`` -- `{parent folder path: names of the folders in it}` for each parent of an ID that can be read
    - ``recordedPaths`` -- `(entityType, entityKey, folderPath)` for everything that the index has a folder for
    """

    missingIds: dict[str, Any]
    missingParents: list[missing_parent]
    leftAlone: frozenset[tuple[str, str]]
    folderNames: dict[str, frozenset[str]]
    recordedPaths: list[tuple[str, str, str]]


def nfc(name):
    """*a name in composed Unicode form, because a disk can store `é` as two characters*"""
    return unicodedata.normalize("NFC", name)


def code_in(folderName):
    """
    *the ID code a folder name starts with, in its standard form, or `None`*

    **Key Arguments:**

    - ``folderName`` -- the folder's name on disk, e.g. `"a11.10 Heart Clinic"`

    **Return:**

    - ``code`` -- the code, e.g. `"A11.10"`, or `None` if the name does not start with one
    """
    match = _LEADING_CODE_RE.match(folderName)
    return f"{match.group(1).upper()}{match.group(2)}.{match.group(3)}" if match else None


def title_in(folderName):
    """
    *the title a folder name holds: the name without its code, with spaces for underscores*

    Separators between the code and the title, such as the dash in
    `"A11.10 - Heart"`, are not part of the title. A name without a code
    keeps the ones it starts with.

    **Key Arguments:**

    - ``folderName`` -- the folder's name on disk, e.g. `"A11.10_Heart_Clinic"`

    **Return:**

    - ``title`` -- the title, with its capitals as typed, e.g. `"Heart Clinic"`. Empty if the name is only a code.
    """
    name = nfc(folderName)
    code = _LEADING_CODE_RE.match(name)
    if code:
        name = without_leading_separators(name[code.end():])
    return " ".join(name.replace("_", " ").split())


def without_leading_separators(text):
    """*a text without the spaces, dashes, underscores, dots and colons it starts with*"""
    return _LEADING_SEPARATORS_RE.sub("", text)


def survey(dbConn):
    """
    *compare every ID in the index with the folders on disk*

    **Key Arguments:**

    - ``dbConn`` -- an open SQLite connection

    **Return:**

    - ``found`` -- a `disk_survey`

    **Raises:**

    - ``ValueError`` -- if the system root itself cannot be read. Nothing can be said about any folder then, and a sync that stops here has changed nothing.

    **Usage:**

    ```python
    from aardvark_jd import hand_renames
    found = hand_renames.survey(dbConn)
    ```
    """
    missingIds = {}
    missingParents = []
    folderNames = {}

    def is_listed(entityType, domain, label, folderPath):
        names, problem = _list_folders(folderPath)
        if names is None:
            missingParents.append(missing_parent(entityType, domain, label, folderPath, problem))
            return False
        folderNames[folderPath.rstrip("/")] = names
        return True

    domainRoots = {domain: db.get_system_folder(dbConn, f"root.{domain}") for domain in codes.DOMAINS}
    for systemRoot in {
        os.path.dirname(row["folder_path"].rstrip("/")) for row in domainRoots.values() if row is not None
    }:
        _check_system_root(systemRoot)

    for domain, domainRoot in domainRoots.items():
        if domainRoot is not None:
            if not is_listed("system_folder", domain, f"`{domain}`", domainRoot["folder_path"]):
                continue
        for area in db.list_areas(dbConn, domain):
            areaCode = codes.format_area_code(domain, area["decade_start"], area["decade_end"])
            if not is_listed("area", domain, areaCode, area["folder_path"]):
                continue
            for category in db.list_categories(dbConn, domain, areaId=area["area_id"]):
                categoryCode = codes.format_category_code(domain, category["ac_number"])
                if not is_listed("category", domain, categoryCode, category["folder_path"]):
                    continue
                for idRow in db.list_ids(dbConn, domain, category["category_id"]):
                    siblingNames = folderNames.get(os.path.dirname(idRow["folder_path"].rstrip("/")), frozenset())
                    if recorded_name_on_disk(idRow["folder_path"], siblingNames) is None:
                        missingIds[str(idRow["id_id"])] = idRow

    recordedPaths = db.entity_rows_for_path_prefix(dbConn)
    leftAlone = {("id", idKey) for idKey in missingIds}
    leftAlone |= {
        (entityType, entityKey)
        for entityType, entityKey, folderPath in recordedPaths
        if any(_is_at_or_below(folderPath, parent.folderPath) for parent in missingParents)
    }
    return disk_survey(missingIds, missingParents, frozenset(leftAlone), folderNames, recordedPaths)


def recorded_name_on_disk(folderPath, siblingNames):
    """
    *the name a recorded folder has in the listing of its parent, or `None` if it is not there*

    Capitals have to match. The Unicode form may differ, as long as the disk
    opens the recorded path.

    **Key Arguments:**

    - ``folderPath`` -- the folder path that the index records
    - ``siblingNames`` -- the names of the folders in its parent folder

    **Return:**

    - ``name`` -- the name as the disk stores it, or `None`
    """
    recordedName = os.path.basename(folderPath.rstrip("/"))
    if recordedName in siblingNames:
        return recordedName
    sameName = next((name for name in siblingNames if nfc(name) == nfc(recordedName)), None)
    return sameName if sameName is not None and os.path.isdir(folderPath) else None


def sync_warnings(found, isMirrored=lambda entityType, domain: True):
    """
    *one line for each folder that made a sync leave something alone*

    An ID below a missing parent has no line of its own.

    **Key Arguments:**

    - ``found`` -- the `disk_survey` the sync ran with
    - ``isMirrored`` -- a callable taking `(entityType, domain)` that says whether the mirror holds anything of that kind. Default: it holds everything.

    **Return:**

    - ``warnings`` -- a list of messages
    """
    warnings = [
        f"{parent.describe()}, so it was left as it is here, with everything in it - "
        "put the folder back under that name, then run `aardvark craft_sync`"
        for parent in found.missingParents if isMirrored(parent.entityType, parent.domain)
    ]
    for idRow in found.missingIds.values():
        if isMirrored("id", idRow["domain"]):
            code = codes.format_id_code(idRow["domain"], idRow["ac_number"], idRow["item_number"])
            warnings.append(
                f"{code} was left as it is here, because its folder "
                f"'{folders.short_name(idRow['folder_name'])}' was renamed, moved or deleted by hand - "
                f"run `aardvark adopt {code}`"
            )
    return warnings


def _list_folders(folderPath):
    """*the names of the folders directly inside a folder and `None`, or `None` and what is wrong*"""
    try:
        with os.scandir(folderPath) as entries:
            return frozenset(entry.name for entry in entries if _is_folder(entry)), None
    except (FileNotFoundError, NotADirectoryError):
        return None, "is missing, or was renamed by hand"
    except OSError as error:
        return None, f"cannot be read ({error.strerror or type(error).__name__})"


def _is_folder(entry):
    """
    *is a directory entry a folder, or a link to one?*

    A link whose target cannot be reached counts too. The target may be on
    a disk that is offline, and the link itself is still in place.
    """
    try:
        return entry.is_dir() or (entry.is_symlink() and not os.path.exists(entry.path))
    except OSError:
        # A LINK THAT CANNOT BE FOLLOWED MUST NOT MAKE ITS WHOLE PARENT UNREADABLE
        return entry.is_symlink()


def _check_system_root(rootPath):
    """*raise a clear error if the system root cannot be listed, for example on a disk that is offline*"""
    names, problem = _list_folders(rootPath)
    if names is None:
        raise ValueError(f"the system root '{rootPath}' {problem}")


def _is_at_or_below(folderPath, parentPath):
    """*is a recorded path the parent's own path, or inside it?*"""
    parentPath = parentPath.rstrip("/")
    return folderPath.rstrip("/") == parentPath or folderPath.startswith(f"{parentPath}/")
