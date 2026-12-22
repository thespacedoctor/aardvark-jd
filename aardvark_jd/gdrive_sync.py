#!/usr/bin/env python
# encoding: utf-8
"""
*Mirror the aardvark folder tree into Google Drive - folders only, no documents*

Drive is the plain-folder mirror: somewhere to drop files that belongs to
the same Johnny Decimal structure as everything else, without trying to be
a second Craft. Nothing writes a document, an index or a link row *into*
Drive; the Drive URL instead travels outwards, onto the Craft link row and
the Todoist project description (see `doc_links`).

Three deliberate narrowings versus the Craft mirror:

- The whole system lands inside one folder at the Drive root, named after
  the aardvark system.
- `00_INDEX` is not mirrored. It holds `aardvark.db`, which has no business
  being synced into Drive by a tool that is not managing its concurrency.
- Of each system folder's ten reserved `00`-`09` subfolders, only
  `01_inbox`, `04_templates` and `09_archive` are created. The other seven
  are documents or scratch space that only make sense in Craft or on disk.

A folder already linked to an entity is found by its stored id and renamed in
place when the entity's name has changed, so it keeps its contents, its
sharing and its URL. Only when that folder is gone, or has been moved out of
its parent, does matching by name apply.

Adoption is the whole point of `_children`: every unlinked folder is matched
against what is already in Drive by `(parent, name)` before anything is created, so
a re-run repairs and re-keys rather than duplicating, and a folder the user
made by hand is taken over rather than shadowed. That is also why the full
`drive` scope is the default - see `connect_gdrive`.

Author
: David Young
"""

from aardvark_jd import codes, db, folders, hand_renames, http_retry, link_claims
from aardvark_jd.gdrive_client import GDriveApiError, GDriveClient

# `root.index` IS DELIBERATELY ABSENT - IT HOLDS `aardvark.db`.
_GDRIVE_ROOT_FOLDER_KEYS = (
    "root.inbox", "root.projects", "root.areas", "root.resources", "root.archive",
)

# THE ONLY RESERVED `00`-`09` SUBFOLDERS WORTH HAVING IN DRIVE.
_GDRIVE_RESERVED_BASENAMES = ("01_inbox", "04_templates", "09_archive")

_DOMAIN_ROOT_KEY = {
    "projects": "root.projects",
    "areas": "root.areas",
    "resources": "root.resources",
}


class gdrive_sync(object):
    """
    *mirror the aardvark folder tree into Google Drive*

    **Key Arguments:**

    - ``log`` -- logger
    - ``dbConn`` -- an open SQLite connection to the active system's index
    - ``settings`` -- the aardvark settings dict

    **Usage:**

    ```python
    from aardvark_jd.gdrive_sync import gdrive_sync
    summary = gdrive_sync(log=log, dbConn=dbConn, settings=settings).get()
    ```
    """

    def __init__(self, log, dbConn, settings, budget=None, announce=None):
        self.log = log
        self.dbConn = dbConn
        self.settings = settings or {}
        self.foldersCreated = 0
        self.linkRowsWritten = 0
        # INDEX OF WHAT IS ALREADY IN DRIVE, KEYED BY PARENT ID. FILLED
        # LEVEL-BY-LEVEL BY `_prefetch_existing_tree` at the start of a run
        # (one `files.list` per tree level via an OR-ed `q`), then read by
        # `_children`; any parent the prefetch missed falls back to a
        # single-parent listing on demand.
        self.childIndex = {}
        # THE SAME LISTINGS KEYED THE OTHER WAY, `{parentId: {folderId: (name,
        # url)}}`, SO A LINKED FOLDER CAN BE FOUND UNDER WHATEVER NAME IT HAS.
        self.childNames = {}
        # ONE MESSAGE PER FOLDER THAT COULD NOT BE GIVEN ITS NEW NAME.
        self.warnings = []
        # WHAT HAS NO FOLDER ON DISK UNDER ITS RECORDED NAME. SEE `hand_renames`.
        self.leftAlone = frozenset()

        gdriveSettings = self.settings.get("gdrive") or {}
        if not gdriveSettings.get("enabled"):
            raise ValueError(
                "google drive is not connected - run `aardvark connect_gdrive <clientId> <clientSecret>` first"
            )
        for key in ("client_id", "client_secret", "refresh_token"):
            if not gdriveSettings.get(key):
                raise ValueError(
                    f"google drive settings are incomplete (missing `gdrive.{key}`) - "
                    "re-run `aardvark connect_gdrive <clientId> <clientSecret>`"
                )
        # ONE BACKOFF BUDGET FOR THE WHOLE RUN (SEE `http_retry.RunBudget`),
        # SHARED WITH THE OTHER MIRRORS WHEN THE CALLER PASSES ONE IN.
        self.retryBudget = budget or http_retry.RunBudget()
        self.client = GDriveClient(
            clientId=gdriveSettings["client_id"],
            clientSecret=gdriveSettings["client_secret"],
            refreshToken=gdriveSettings["refresh_token"],
            budget=self.retryBudget,
            announce=announce,
        )

    def get(self):
        """
        *run the mirror, creating whatever is missing and adopting whatever is not*

        **Return:**

        - ``summary`` -- a dict with keys `folders_created`, `link_rows_written` and `warnings`
        """
        self.log.debug("starting the ``get`` method")

        found = hand_renames.survey(self.dbConn)
        self.leftAlone = found.leftAlone
        workspaceId = self._ensure_workspace_root()
        self._prefetch_existing_tree(workspaceId)
        rootFolderIds = self._ensure_root_folders(workspaceId)

        for domain in codes.DOMAINS:
            domainRootId = rootFolderIds.get(_DOMAIN_ROOT_KEY[domain])
            if domainRootId:
                self._sync_domain(domain, domainRootId)

        summary = {
            "folders_created": self.foldersCreated,
            "link_rows_written": self.linkRowsWritten,
            "warnings": [*hand_renames.sync_warnings(found), *self.warnings],
        }

        self.log.debug("completed the ``get`` method")
        return summary

    def _ensure_workspace_root(self):
        """
        *adopt or create the single Drive folder that holds the whole aardvark system*

        **Return:**

        - ``folderId`` -- the workspace folder's Drive id
        """
        systemName = (self.settings.get("system") or {}).get("name") or "aardvark"
        folderId, _url = self._ensure_folder("workspace", "root", systemName, "root")
        return folderId

    def _ensure_root_folders(self, workspaceId):
        """
        *mirror the five PARA root folders inside the workspace folder*

        **Key Arguments:**

        - ``workspaceId`` -- the workspace folder's Drive id

        **Return:**

        - ``rootFolderIds`` -- a dict mapping folder key -> Drive folder id
        """
        rootFolderIds = {}
        for folderKey in _GDRIVE_ROOT_FOLDER_KEYS:
            systemFolder = db.get_system_folder(self.dbConn, folderKey)
            if not systemFolder:
                continue
            name = folders.display_name(systemFolder["folder_name"])
            folderId, _url = self._ensure_folder("system_folder", folderKey, name, workspaceId)
            rootFolderIds[folderKey] = folderId
        return rootFolderIds

    def _sync_domain(self, domain, domainRootId):
        """
        *mirror one domain's areas, categories and IDs, plus their reserved scaffolding*

        **Key Arguments:**

        - ``domain`` -- `projects`, `areas` or `resources`
        - ``domainRootId`` -- the domain's root Drive folder id
        """
        for area in db.list_areas(self.dbConn, domain):
            areaName = folders.display_name(area["folder_name"])
            areaFolderId, _url = self._ensure_folder(
                "area", str(area["area_id"]), areaName, domainRootId,
            )

            for category in db.list_categories(self.dbConn, domain, areaId=area["area_id"]):
                categoryName = folders.display_name(category["folder_name"])
                categoryFolderId, _url = self._ensure_folder(
                    "category", str(category["category_id"]), categoryName, areaFolderId,
                )

                for idRow in db.list_ids(self.dbConn, domain, category["category_id"]):
                    idName = folders.display_name(idRow["folder_name"])
                    self._ensure_folder("id", str(idRow["id_id"]), idName, categoryFolderId)

                # A CATEGORY'S TEN RESERVED IDS SIT DIRECTLY INSIDE IT, ALONGSIDE
                # ITS USER-CREATED IDS - IT HAS NO SYSTEM FOLDER OF ITS OWN.
                self._sync_reserved_subfolders(
                    f"{domain}.{category['ac_number']}", categoryFolderId,
                )

            self._sync_system_folder(
                f"{domain}.{area['decade_start']}.system",
                f"{domain}.{area['decade_start']}",
                areaFolderId,
            )

        self._sync_system_folder(f"{domain}.system", f"{domain}.system", domainRootId)

    def _sync_system_folder(self, systemFolderKey, reservedKeyPrefix, parentId):
        """
        *mirror a `00_09_system` folder and its three retained reserved subfolders*

        **Key Arguments:**

        - ``systemFolderKey`` -- the system folder's key in `system_folders`
        - ``reservedKeyPrefix`` -- the key prefix its reserved subfolders share
        - ``parentId`` -- the containing Drive folder's id
        """
        systemFolder = db.get_system_folder(self.dbConn, systemFolderKey)
        if not systemFolder:
            return
        name = folders.display_name(systemFolder["folder_name"])
        folderId, _url = self._ensure_folder("system_folder", systemFolderKey, name, parentId)
        self._sync_reserved_subfolders(reservedKeyPrefix, folderId)

    def _sync_reserved_subfolders(self, keyPrefix, containingId):
        """
        *mirror only the inbox, templates and archive members of a reserved `00`-`09` set*

        **Key Arguments:**

        - ``keyPrefix`` -- the key prefix the reserved subfolders share, e.g. `"areas.11"`
        - ``containingId`` -- the containing Drive folder's id
        """
        for baseName in _GDRIVE_RESERVED_BASENAMES:
            folderKey = f"{keyPrefix}.{baseName}"
            systemFolder = db.get_system_folder(self.dbConn, folderKey)
            if not systemFolder:
                continue
            name = folders.display_name(systemFolder["folder_name"])
            self._ensure_folder("system_folder", folderKey, name, containingId)

    def _prefetch_existing_tree(self, rootId):
        """
        *populate `childIndex` for the whole existing subtree under `rootId`, one query per level*

        A breadth-first walk of what Drive already holds: list every child
        of the current level in a single OR-ed `files.list`, record them,
        then descend to those children as the next level, until a level has
        no children. This replaces the old one-`files.list`-per-interior-
        folder walk (which scaled with the shape of the tree) with one per
        depth - the 163-folder aardvark subtree drops from ~45 calls to ~5.

        **Key Arguments:**

        - ``rootId`` -- the Drive folder to prefetch beneath (the workspace root)
        """
        seen = {rootId}
        level = [rootId]
        while level:
            childrenByParent = self.client.list_child_folders_multi(level)
            nextLevel = []
            for parentId in level:
                children = childrenByParent.get(parentId, [])
                # AN EMPTY DICT STILL COUNTS AS "PREFETCHED" - `_children` MUST
                # NOT FALL BACK TO A PER-PARENT CALL FOR A CHILDLESS FOLDER.
                self._index_children(parentId, children)
                for child in children:
                    # A HAND-MESSED TREE CAN FILE ONE FOLDER UNDER TWO PARENTS;
                    # WALK ITS SUBTREE ONCE, NOT ONCE PER PARENT.
                    if child["id"] not in seen:
                        seen.add(child["id"])
                        nextLevel.append(child["id"])
            level = nextLevel

    def _children(self, parentId):
        """
        *the folders already inside a Drive folder, as a `{name: (id, url)}` index*

        Served from the whole-tree prefetch where possible; a parent the
        prefetch did not reach is listed once, on demand, and cached.

        **Key Arguments:**

        - ``parentId`` -- the parent folder's Drive id

        **Return:**

        - ``children`` -- a dict mapping child folder name -> `(id, url)`
        """
        if parentId not in self.childIndex:
            self._index_children(parentId, self.client.list_child_folders(parentId))
        return self.childIndex[parentId]

    def _index_children(self, parentId, children):
        """
        *record a Drive folder's children, by name and by id*

        **Key Arguments:**

        - ``parentId`` -- the parent folder's Drive id
        - ``children`` -- the child folder dicts, carrying `id`, `name` and `webViewLink`
        """
        self.childIndex.setdefault(parentId, {})
        self.childNames.setdefault(parentId, {})
        for child in children:
            url = child.get("webViewLink") or GDriveClient.folder_url(child["id"])
            self._index_child(parentId, child["id"], child["name"], url)

    def _index_child(self, parentId, folderId, name, url):
        """*record one child folder, by name and by id*"""
        self.childIndex[parentId][name] = (folderId, url)
        self.childNames[parentId][folderId] = (name, url)

    def _ensure_folder(self, entityType, entityKey, name, parentId):
        """
        *find the entity's Drive folder and give it this name, or create it, and record the link*

        The folder recorded in `gdrive_links` is used while it is still
        inside `parentId`, and renamed in place if its name differs. A
        folder deleted or moved in Drive falls back to matching on the live
        listing, which keeps each sync self-healing: one the user made by
        hand is adopted rather than shadowed by a duplicate. A folder that
        belongs to another entity is not adopted.

        Nothing is done for an entity in `leftAlone`, or inside a parent that
        has no Drive folder.

        **Key Arguments:**

        - ``entityType`` -- the entity's type, e.g. `"area"`
        - ``entityKey`` -- the entity's key, unique within its type
        - ``name`` -- the folder's name in Drive
        - ``parentId`` -- the containing Drive folder's id

        **Return:**

        - ``folderId``, ``url`` -- the folder's Drive id and web URL, both `None` for an entity left alone that has never been synced
        """
        link = db.get_gdrive_link(self.dbConn, entityType, entityKey)
        if parentId is None or (entityType, entityKey) in self.leftAlone:
            return (link["gdrive_folder_id"], link["gdrive_url"]) if link else (None, None)
        self._children(parentId)
        linkedId = link["gdrive_folder_id"] if link else None
        if linkedId in self.childNames[parentId]:
            folderId = linkedId
            currentName, url = self.childNames[parentId][folderId]
            if currentName != name:
                self._rename_folder(parentId, folderId, name)
        elif adoptableId := self._find_by_name(entityType, entityKey, parentId, name):
            folderId, url = adoptableId, self.childNames[parentId][adoptableId][1]
        else:
            folderId, url = self.client.create_folder(name, parentId=parentId)
            self._index_child(parentId, folderId, name, url)
            # A FOLDER WE JUST CREATED HAS NO CHILDREN - RECORD THAT, SO
            # `_children` SERVES IT FROM THE INDEX RATHER THAN FALLING BACK
            # TO A PER-PARENT LISTING THE PREFETCH COULD NOT HAVE COVERED.
            self._index_children(folderId, [])
            self.foldersCreated += 1

        db.upsert_gdrive_link(
            self.dbConn, entityType, entityKey, gdriveFolderId=folderId, gdriveUrl=url,
        )
        self.linkRowsWritten += 1
        return folderId, url

    def _find_by_name(self, entityType, entityKey, parentId, name):
        """*the id of a folder in this parent with this name that no other entity is linked to, or `None`*"""
        for folderId, (childName, _url) in self.childNames[parentId].items():
            if childName == name and not link_claims.is_claimed_by_another(
                self.dbConn, "gdrive", folderId, entityType, entityKey,
            ):
                return folderId
        return None

    def _rename_folder(self, parentId, folderId, name):
        """
        *rename a linked folder in place, or leave it alone and record a warning*

        Two folders are never merged: if another folder already has the new
        name, neither is touched and the link stays on the original. An
        error that is not about this one folder ends the sync.

        **Key Arguments:**

        - ``parentId`` -- the containing Drive folder's id
        - ``folderId`` -- the linked folder's Drive id
        - ``name`` -- the name it should have
        """
        currentName, url = self.childNames[parentId][folderId]
        notRenamed = f"'{folders.short_name(currentName)}' was not renamed to '{folders.short_name(name)}'"
        if name in self.childIndex[parentId]:
            self.warnings.append(
                f"{notRenamed}, because another folder there has that name - "
                "rename or move one of them, then run `aardvark craft_sync`"
            )
            return
        try:
            self.client.rename_folder(folderId, name)
        except GDriveApiError as error:
            if not (error.isItemRefusal or http_retry.is_item_error(error)):
                raise
            self.warnings.append(
                f"{notRenamed} - run `aardvark craft_sync` to try again: {http_retry.shorten(error)}"
            )
            return
        if self.childIndex[parentId].get(currentName) == (folderId, url):
            del self.childIndex[parentId][currentName]
        self._index_child(parentId, folderId, name, url)
