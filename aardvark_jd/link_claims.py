#!/usr/bin/env python
# encoding: utf-8
"""
*Say whether a mirrored item already belongs to another aardvark entity*

A sync falls back to matching by name when an entity has no usable link. The
item it finds can be linked to another entity, for example after a folder was
given the first entity's name by hand. If both entities kept that item, each
sync would rename it for one and then back for the other.

Only a link that its own sync would still follow counts. A link is stale, and
does not count, if its entity is no longer in the index, or if the item is no
longer in the place where that entity's sync looks for it.

Author
: David Young
"""

import os

from aardvark_jd import db

# THE LINK TABLE, AND ITS ITEM ID COLUMN, FOR EACH MIRROR.
_LINK_TABLES = {
    "craft": ("craft_links", "craft_folder_id"),
    "gdrive": ("gdrive_links", "gdrive_folder_id"),
    "todoist": ("todoist_links", "todoist_project_id"),
}


def is_claimed_by_another(dbConn, mirror, itemId, entityType, entityKey):
    """
    *is an item, found by name in an entity's own place, linked to another live entity there?*

    **Key Arguments:**

    - ``dbConn`` -- an open SQLite connection
    - ``mirror`` -- `"craft"`, `"gdrive"` or `"todoist"`
    - ``itemId`` -- the id of the folder or project that was found by name
    - ``entityType`` -- the link type of the entity that wants the item
    - ``entityKey`` -- the link key of the entity that wants the item

    **Return:**

    - ``isClaimed`` -- `True` if another entity's sync would also use the item

    **Usage:**

    ```python
    from aardvark_jd import link_claims
    isClaimed = link_claims.is_claimed_by_another(dbConn, "gdrive", folderId, "id", "12")
    ```
    """
    tableName, idColumn = _LINK_TABLES[mirror]
    entity = _indexed_entity(entityType, entityKey)
    claimants = {
        _indexed_entity(row["entity_type"], row["entity_key"])
        for row in dbConn.execute(
            f"SELECT entity_type, entity_key FROM {tableName} WHERE {idColumn} = ?", (itemId,),
        )
    } - {entity}
    if mirror == "craft":
        # CRAFT FOLLOWS ONLY THE LINKS OF IDS. EVERYTHING ELSE IS MATCHED BY NAME.
        claimants = {claimant for claimant in claimants if claimant[0] == "id"}
    if not claimants:
        return False

    folderPaths = {
        (rowType, rowKey): folderPath for rowType, rowKey, folderPath in db.entity_rows_for_path_prefix(dbConn)
    }
    place = _place(mirror, entity, folderPaths)
    return place is not None and any(_place(mirror, claimant, folderPaths) == place for claimant in claimants)


def _indexed_entity(linkType, linkKey):
    """*the `(entityType, entityKey)` in the index that a link row belongs to*"""
    if linkType == "container":
        return "system_folder", linkKey
    # `id:previous` AND `id:index` BELONG TO THE ID ITSELF
    return linkType.split(":")[0], linkKey


def _place(mirror, entity, folderPaths):
    """
    *a value that two entities share if a mirror keeps them in the same parent*

    The mirrors nest as the folders on disk do, so this is the parent folder's
    path. The one exception is Todoist, which holds every project ID in one
    flat list.

    **Return:**

    - ``place`` -- the shared value, or `None` if the entity is not in the index
    """
    if entity not in folderPaths:
        return None
    if mirror == "todoist" and entity[0] == "id":
        return "id"
    return os.path.dirname(folderPaths[entity].rstrip("/"))
