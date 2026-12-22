#!/usr/bin/env python
# encoding: utf-8
"""
*Mirror the aardvark index into Todoist as nested projects, with a cross-link back to Craft/Finder/Dropbox*

Todoist has no notion of "Workspaces" on a personal (non-Business) plan,
so the whole mirror lives under one top-level project named after the
aardvark system itself (`settings["system"]["name"]`). Only two of the
five PARA roots are mirrored, each shaped differently:

- `03 AREAS` mirrors areas and their categories, nested two deep. There
  is no ID level in Todoist - individual reference items under an area
  stay in Craft/the filesystem only.
- `02 PROJECTS` mirrors every project ID as a flat child directly under
  it - the intervening project areas/categories are not mirrored, since
  a project ID is the actionable unit and Todoist's own nesting is
  better spent on the project's own sections/tasks than on Johnny
  Decimal structure it doesn't need.

`01 INBOX`, `04 RESOURCES`, `09 ARCHIVE` and every `00-09_system`
scaffolding folder are never mirrored - none of them represent
actionable work.

Each mirrored project's description carries a Finder/Dropbox/Craft link
row back to its sibling objects (see `doc_links.todoist_description_markdown`),
and the reverse link (Todoist -> Craft) is written by `craft_sync`, which
is why `todoist_sync` must run *before* `craft_sync` on every mutating
command - see `cl_utils._maybe_sync_todoist`.

Author
: David Young
"""

from aardvark_jd import db, doc_links, dropbox_client, folders, hand_renames, http_retry, link_claims
from aardvark_jd.dropbox_client import DropboxClient
from aardvark_jd.todoist_client import TodoistApiError, TodoistClient

_AREAS_ROOT_KEY = "root.areas"
_PROJECTS_ROOT_KEY = "root.projects"

# THE `todoist_links` TYPE FOR THE THREE PROJECTS THAT HOLD THE MIRROR RATHER
# THAN MIRROR AN ENTITY: THE SYSTEM ROOT, `03 AREAS` AND `02 PROJECTS`.
_CONTAINER_TYPE = "container"


class todoist_sync(object):
    """
    *idempotently mirror the current aardvark index into a connected Todoist account*

    Every project created is recorded in the new `todoist_links` table
    keyed by aardvark entity, mirroring `craft_links` - re-running only
    creates what's missing and otherwise refreshes an entity's
    description when it's changed. A linked project is found by its stored
    id and renamed in place when its name has changed, so it keeps its
    tasks. A project with no usable link is resolved by `(parentId, name)`.
    Both are checked against a single `list_projects()` call at the start
    of each sync.

    **Key Arguments:**

    - ``log`` -- logger
    - ``dbConn`` -- an open SQLite connection
    - ``settings`` -- the aardvark settings dict; must have `todoist.enabled: true` and `todoist.api_token` set

    **Usage:**

    ```python
    from aardvark_jd.todoist_sync import todoist_sync
    summary = todoist_sync(log=log, dbConn=dbConn, settings=settings).get()
    ```
    """

    def __init__(self, log, dbConn, settings, budget=None, announce=None):
        self.log = log
        self.dbConn = dbConn

        todoistSettings = (settings or {}).get("todoist") or {}
        if not todoistSettings.get("enabled"):
            raise ValueError("todoist is not connected - run `aardvark connect_todoist <apiToken>` first")
        apiToken = todoistSettings.get("api_token")
        if not apiToken:
            raise ValueError("no todoist api_token configured - run `aardvark connect_todoist <apiToken>` first")

        # ONE BACKOFF BUDGET FOR THE WHOLE RUN (SEE `http_retry.RunBudget`),
        # SHARED WITH THE OTHER MIRRORS WHEN THE CALLER PASSES ONE IN.
        self.retryBudget = budget or http_retry.RunBudget()
        self.client = TodoistClient(
            apiToken=apiToken, budget=self.retryBudget, announce=announce,
        )
        self.systemName = (settings.get("system") or {}).get("name") or "aardvark"
        self.projectsCreated = 0
        self.descriptionsUpdated = 0
        self.projectIndex = {}
        # THE SAME PROJECTS KEYED BY ID, AS `{projectId: (parentId, name)}`.
        self.projectPlaces = {}
        # ONE MESSAGE PER PROJECT THAT COULD NOT BE GIVEN ITS NEW NAME.
        self.warnings = []
        # PROJECTS THAT TODOIST SAID THIS ACCOUNT MAY NOT EDIT.
        self.readOnlyIds = set()
        # WHAT HAS NO FOLDER ON DISK UNDER ITS RECORDED NAME. SEE `hand_renames`.
        self.leftAlone = frozenset()

        self.rootPath = (settings.get("system") or {}).get("root_path")
        self.dropboxClient = None
        self.dropboxRoot = None
        dropboxSettings = (settings or {}).get("dropbox") or {}
        if dropboxSettings.get("enabled") and self.rootPath:
            self.dropboxClient = DropboxClient(
                appKey=dropboxSettings.get("app_key"),
                appSecret=dropboxSettings.get("app_secret"),
                refreshToken=dropboxSettings.get("refresh_token"),
            )
            self.dropboxRoot = dropbox_client.find_containing_root(
                self.rootPath, dropbox_client.local_dropbox_roots(),
            )

    def get(self):
        """
        *sync the areas and projects domains into Todoist, under one system-named root project*

        **Return:**

        - ``summary`` -- a dict of the counts `projects_created` and `descriptions_updated`, and a list of `warnings`
        """
        self.log.debug("starting the ``get`` method")

        found = hand_renames.survey(self.dbConn)
        self.leftAlone = found.leftAlone
        self._load_project_index()
        rootId = self._ensure_project(_CONTAINER_TYPE, "workspace", None, self.systemName)

        areasParentId = self._ensure_project(
            _CONTAINER_TYPE, _AREAS_ROOT_KEY, rootId, self._domain_root_name(_AREAS_ROOT_KEY),
        )
        self._sync_areas_domain(areasParentId)

        projectsParentId = self._ensure_project(
            _CONTAINER_TYPE, _PROJECTS_ROOT_KEY, rootId, self._domain_root_name(_PROJECTS_ROOT_KEY),
        )
        self._sync_projects_domain(projectsParentId)

        self.log.debug("completed the ``get`` method")
        return {
            "projects_created": self.projectsCreated,
            "descriptions_updated": self.descriptionsUpdated,
            "warnings": [*hand_renames.sync_warnings(found, isMirrored=self._is_mirrored), *self.warnings],
        }

    def refresh_descriptions(self):
        """
        *rewrite every out-of-date description, without creating, renaming or moving any project*

        Craft syncs after Todoist and can give an entity a new link, so
        `background_sync.run_mirrors` calls this once Craft has finished.
        Call it on the instance whose `get()` has just run: that instance
        knows which projects Todoist refuses to let this account edit.
        An entity with no Todoist project is skipped.
        """
        for entityType, entityKey, folderPath in db.entity_rows_for_path_prefix(self.dbConn):
            link = db.get_todoist_link(self.dbConn, entityType, entityKey)
            if link and link["todoist_project_id"]:
                self._sync_entity(entityType, entityKey, link["todoist_project_id"], folderPath)

    def _domain_root_name(self, systemFolderKey):
        """
        *the display name for a PARA root folder, mirroring `craft_sync`'s own root-folder naming*

        **Key Arguments:**

        - ``systemFolderKey`` -- the root folder's `system_folders.folder_key`, e.g. `"root.areas"`

        **Return:**

        - ``name`` -- the display name, e.g. `"03 AREAS🧭"`
        """
        systemFolder = db.get_system_folder(self.dbConn, systemFolderKey)
        return folders.display_name(systemFolder["folder_name"])

    @staticmethod
    def _is_mirrored(entityType, domain):
        """*does Todoist hold this kind of entity, or anything inside it?*"""
        return domain == "projects" or (domain == "areas" and entityType != "id")

    def _sync_areas_domain(self, areasParentId):
        """
        *mirror the `areas` domain's areas and categories, nested two deep, under `03 AREAS`*

        **Key Arguments:**

        - ``areasParentId`` -- the `03 AREAS` Todoist project's id
        """
        for area in db.list_areas(self.dbConn, "areas"):
            areaName = folders.display_name(area["folder_name"])
            areaProjectId = self._ensure_project("area", str(area["area_id"]), areasParentId, areaName)
            if areaProjectId is None:
                continue
            self._sync_entity("area", str(area["area_id"]), areaProjectId, area["folder_path"])

            for category in db.list_categories(self.dbConn, "areas", areaId=area["area_id"]):
                categoryName = folders.display_name(category["folder_name"])
                categoryProjectId = self._ensure_project(
                    "category", str(category["category_id"]), areaProjectId, categoryName,
                )
                self._sync_entity("category", str(category["category_id"]), categoryProjectId, category["folder_path"])

    def _sync_projects_domain(self, projectsParentId):
        """
        *mirror the `projects` domain's IDs as a flat list directly under `02 PROJECTS`*

        Project areas and categories exist only to number and template
        IDs on the filesystem - they carry no independent Todoist
        project of their own, so this walks straight to `db.list_ids`
        without mirroring the levels above it.

        **Key Arguments:**

        - ``projectsParentId`` -- the `02 PROJECTS` Todoist project's id
        """
        for area in db.list_areas(self.dbConn, "projects"):
            for category in db.list_categories(self.dbConn, "projects", areaId=area["area_id"]):
                for idRow in db.list_ids(self.dbConn, "projects", category["category_id"]):
                    idName = folders.display_name(idRow["folder_name"])
                    idProjectId = self._ensure_project("id", str(idRow["id_id"]), projectsParentId, idName)
                    self._sync_entity("id", str(idRow["id_id"]), idProjectId, idRow["folder_path"])

    # ------------------------------------------------------------------ #
    # idempotent create-or-reuse helpers, backed by `todoist_links`
    # ------------------------------------------------------------------ #

    def _load_project_index(self):
        """
        *index every project already in the Todoist account by `(parentId, name)`, and by id*

        Matching on the live account keeps a sync self-healing: a project
        deleted or moved by hand is recreated, and `todoist_links` is never
        the sole source of truth for "does this project already exist". An
        archived or deleted project counts as gone.
        """
        self.projectIndex = {}
        self.projectPlaces = {}
        for project in self.client.list_projects():
            if project.get("is_archived") or project.get("is_deleted"):
                continue
            self._index_project(project["id"], project.get("parent_id"), project["name"])

    def _index_project(self, projectId, parentId, name):
        """*record one project, by place and by id*"""
        self.projectIndex[(parentId, name)] = projectId
        self.projectPlaces[projectId] = (parentId, name)

    def _ensure_project(self, entityType, entityKey, parentId, name):
        """
        *find the entity's Todoist project and give it this name, otherwise create it*

        The project recorded in `todoist_links` is used while it is still
        under `parentId`, and renamed in place if its name differs. One
        deleted or moved in Todoist falls back to matching by name, which
        skips a project that belongs to another entity.

        A created or adopted project is linked at once. The description
        update that follows can fail, and a project with no link would be
        duplicated if its entity were renamed before the next sync.

        Nothing is done for an entity in `leftAlone`.

        **Key Arguments:**

        - ``entityType`` -- the entity's `todoist_links` type
        - ``entityKey`` -- the entity's `todoist_links` key
        - ``parentId`` -- the parent project's id, or `None` for a top-level project
        - ``name`` -- the project's name, mirroring its on-disk folder name

        **Return:**

        - ``projectId`` -- the linked, adopted or newly-created project's id, or `None` for an entity left alone that has never been synced
        """
        link = db.get_todoist_link(self.dbConn, entityType, entityKey)
        linkedId = link["todoist_project_id"] if link else None
        if (entityType, entityKey) in self.leftAlone:
            return linkedId
        if linkedId in self.projectPlaces:
            currentParentId, currentName = self.projectPlaces[linkedId]
            if currentParentId == parentId:
                if currentName != name:
                    self._rename_project(linkedId, name)
                return linkedId

        projectId = self._find_by_name(entityType, entityKey, parentId, name)
        if projectId is None:
            projectId = self.client.create_project(name, parentId=parentId)
            self._index_project(projectId, parentId, name)
            self.projectsCreated += 1
        # THE STORED DESCRIPTION WAS WRITTEN TO ANOTHER PROJECT. LEFT IN PLACE,
        # IT WOULD MAKE `_sync_entity` SKIP WRITING IT TO THIS ONE.
        db.upsert_todoist_link(
            self.dbConn, entityType, entityKey,
            todoistProjectId=projectId, todoistUrl=self.client.project_url(projectId), clearDescription=True,
        )
        return projectId

    def _find_by_name(self, entityType, entityKey, parentId, name):
        """*the id of a project with this place and name that no other entity is linked to, or `None`*"""
        for projectId, place in self.projectPlaces.items():
            if place == (parentId, name) and not link_claims.is_claimed_by_another(
                self.dbConn, "todoist", projectId, entityType, entityKey,
            ):
                return projectId
        return None

    def _rename_project(self, projectId, name):
        """
        *rename a linked project in place, or leave it alone and record a warning*

        Two projects are never merged: if another project already has the
        new name, neither is touched and the link stays on the original.
        An error that is not about this one project ends the sync.

        **Key Arguments:**

        - ``projectId`` -- the linked project's id
        - ``name`` -- the name it should have
        """
        parentId, currentName = self.projectPlaces[projectId]
        notRenamed = f"'{folders.short_name(currentName)}' was not renamed to '{folders.short_name(name)}'"
        if (parentId, name) in self.projectIndex:
            self.warnings.append(
                f"{notRenamed}, because another project there has that name - "
                "rename or move one of them, then run `aardvark craft_sync`"
            )
            return
        try:
            self.client.rename_project(projectId, name)
        except TodoistApiError as error:
            if error.statusCode == 403:
                # A DEAD TOKEN ANSWERS 401. A 403 IS A PROJECT THAT IS READ-ONLY HERE,
                # OR A LOGIN THAT MAY NOT EDIT ANYTHING. THE ANSWER DOES NOT SAY WHICH.
                self.readOnlyIds.add(projectId)
                self.warnings.append(
                    f"{notRenamed}, and its description was not updated, because Todoist refused the change. "
                    "Either you cannot edit this project, or aardvark's Todoist login has no edit rights - "
                    "ask the project's owner for edit access, or run `aardvark connect_todoist <apiToken>` "
                    f"with a token that can edit: {http_retry.shorten(error)}"
                )
                return
            if not http_retry.is_item_error(error):
                raise
            self.warnings.append(
                f"{notRenamed} - run `aardvark craft_sync` to try again: {http_retry.shorten(error)}"
            )
            return
        if self.projectIndex.get((parentId, currentName)) == projectId:
            del self.projectIndex[(parentId, currentName)]
        self._index_project(projectId, parentId, name)

    def _sync_entity(self, entityType, entityKey, projectId, folderPath):
        """
        *(re)write a mirrored entity's Finder/Dropbox/Craft description, skipping the API round-trip when nothing changed*

        **Key Arguments:**

        - ``entityType`` -- `'area'`, `'category'` or `'id'`
        - ``entityKey`` -- the entity's `area_id`/`category_id`/`id_id`, cast to text
        - ``projectId`` -- the entity's Todoist project id
        - ``folderPath`` -- the entity's own absolute folder path
        """
        if (entityType, entityKey) in self.leftAlone:
            # THE RECORDED PATH IS OUT OF DATE, SO A LINK TO IT WOULD BE DEAD.
            return
        if projectId in self.readOnlyIds:
            # THE RENAME WAS JUST REFUSED, AND THIS WOULD BE TOO, ENDING THE SYNC.
            # THE STORED DESCRIPTION IS UNCHANGED, SO THE NEXT SYNC TRIES AGAIN.
            return
        hookmarkUrl = doc_links.hookmark_url(folderPath)
        dropboxUrl = dropbox_client.url_for_path(
            self.dbConn, self.dropboxClient, self.dropboxRoot, folderPath, self.log,
        )
        craftLink = db.get_craft_link(self.dbConn, entityType, entityKey)
        craftUrl = craftLink["craft_url"] if craftLink else None
        gdriveLink = db.get_gdrive_link(self.dbConn, entityType, entityKey)
        gdriveUrl = gdriveLink["gdrive_url"] if gdriveLink else None
        description = doc_links.todoist_description_markdown(
            hookmarkUrl, dropboxUrl, craftUrl, driveUrl=gdriveUrl,
        )

        existing = db.get_todoist_link(self.dbConn, entityType, entityKey)
        todoistUrl = self.client.project_url(projectId)
        if existing and existing["todoist_project_id"] == projectId and existing["description"] == description:
            return

        if description:
            self.client.update_project_description(projectId, description)
            self.descriptionsUpdated += 1

        db.upsert_todoist_link(
            self.dbConn, entityType, entityKey,
            todoistProjectId=projectId, todoistUrl=todoistUrl, description=description,
        )
