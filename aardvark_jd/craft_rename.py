#!/usr/bin/env python
# encoding: utf-8
"""
*Carry a mirrored entity's Craft folder over to a new name, without losing what is in it*

Craft's API cannot rename a folder. So when the name of an area, category, ID
or system folder changes, it gets a new folder, the old folder's documents and
subfolders are moved into it, and the old folder is deleted once it has been
listed again and found empty.

A live test on 2026-12-20 showed that `PUT /documents/move` and
`PUT /folders/move` keep ids, contents and nested subfolders, and that a
document is retitled by a `PUT /blocks` on its own id. It also showed that
`DELETE /folders` **accepts a folder that is not empty** and spills its
contents into the parent folder, so the emptiness check here is the only
thing that protects them.

The move can be interrupted at any point. The entity's link therefore stays
on the old folder until that folder is confirmed empty, and the new folder is
recorded beside it in `craft_links` under the type `<entityType>:next`. Every
later sync carries on from those two rows until the move is finished.

Until then the entity has two folders, and what belongs below it can be in
either. A folder in one of them is in its right place: it is neither copied
nor moved on its own.

Craft also re-keys a new folder once its app has synced it, so an id on record
can be stale. The name on record finds the folder then, but only in the same
space, and only if exactly one folder there has it. If two do, nothing says
which one is ours, and `folder_unclear` leaves the entity out of this run.

Author
: David Young
"""

import collections

from aardvark_jd import db, doc_links, folders, http_retry, link_claims
from aardvark_jd.craft_client import CraftApiError


# AN UNFINISHED MOVE IS PICKED UP BY THE NEXT SYNC, UNLIKE A NAME THAT IS TAKEN.
_TRY_AGAIN = "run `aardvark craft_sync` to try again"


class folder_unclear(Exception):
    """*it cannot be said which live folder is an entity's own, so this run must leave it and its links alone*"""


class craft_rename(object):
    """
    *find an entity's linked Craft folder, moving its contents to a new folder if its name has changed*

    **Key Arguments:**

    - ``log`` -- logger
    - ``dbConn`` -- an open SQLite connection
    - ``client`` -- an open `CraftClient`

    The live space is listed on construction, into two indexes that are kept
    up to date from then on: ``folderIndex``, `{(parentFolderId, name): [folderId, ...]}`,
    and ``folderPlaces``, `{folderId: (parentFolderId, name)}`.

    **Usage:**

    ```python
    from aardvark_jd.craft_rename import craft_rename
    renamer = craft_rename(log=log, dbConn=dbConn, client=client)
    folderId = renamer.linked_folder("id", "12", "A11.10 heart clinic", categoryFolderId)
    ```
    """

    def __init__(self, log, dbConn, client):
        self.log = log
        self.dbConn = dbConn
        self.client = client
        self.folderIndex = {}
        self.folderPlaces = {}
        # EACH FOLDER AS THE LATEST LISTING GAVE IT
        self.liveFolders = {}
        # BOTH FOLDERS OF EVERY MOVE THIS RUN COULD NOT FINISH, EACH POINTING AT THE OTHER.
        self.otherHalves = {}
        self.foldersCreated = 0
        self.warnings = []
        self._list_live_folders()

    def linked_folder(self, entityType, entityKey, name, parentFolderId):
        """
        *the Craft folder an entity is linked to, under its new name wherever that is possible*

        **Key Arguments:**

        - ``entityType`` -- the entity's `craft_links` type, e.g. `"category"`
        - ``entityKey`` -- the entity's `craft_links` key
        - ``name`` -- the name the folder should have
        - ``parentFolderId`` -- the parent's Craft folder id, or `None` for a top-level folder

        **Return:**

        - ``folderId`` -- the folder's id, or `None` if the entity has no linked folder in `parentFolderId` and needs the ordinary match-by-name-or-create

        **Raises:**

        - ``folder_unclear`` -- if the entity must be left out of this run
        """
        folderId = self._find_linked(entityType, entityKey, entityType, parentFolderId)
        nextFolderId = self._find_linked(f"{entityType}:next", entityKey, entityType, parentFolderId)
        if nextFolderId in (None, folderId):
            if db.get_craft_link(self.dbConn, f"{entityType}:next", entityKey) is not None:
                # THE NEW FOLDER WAS DELETED OR MOVED AWAY BY HAND. FORGET IT, SO THAT
                # A FOLDER THAT LATER GETS ITS NAME IS NEVER TAKEN FOR IT.
                db.cancel_craft_folder_move(self.dbConn, entityType, entityKey)
        else:
            # ONLY ONE MOVE IS TRACKED PER ENTITY, SO A SECOND RENAME WAITS FOR THE FIRST
            folderId, isFinished = self._move(entityType, entityKey, folderId, nextFolderId)
            if not isFinished:
                return folderId
        if folderId is None:
            return None

        # THE FOLDER'S OWN PARENT, WHICH IS THE OTHER HALF OF AN UNFINISHED MOVE IF
        # THE FOLDER ABOVE HAS NOT BEEN FULLY EMPTIED.
        actualParentId, currentName = self.folderPlaces[folderId]
        if currentName == name:
            return folderId

        if self._folders_named(parentFolderId, name):
            # THIS CAN BE OUR OWN FOLDER, IF A SYNC WAS KILLED BETWEEN CREATING
            # IT AND RECORDING IT. NOTHING PROVES THAT, SO IT IS NEVER ADOPTED.
            self.warnings.append(
                f"'{folders.short_name(currentName)}' was not renamed to '{folders.short_name(name)}', "
                "because another folder there has that name - "
                "rename or move one of them, then run `aardvark craft_sync`. If the other folder is empty, "
                "it may have been left by an interrupted sync, and you can delete it by hand"
            )
            return folderId

        newFolderId = self.create_folder(name, actualParentId)
        db.start_craft_folder_move(
            self.dbConn, entityType, entityKey,
            newFolderId=newFolderId, newUrl=self.client.folder_deep_link(newFolderId, name),
        )
        folderId, _isFinished = self._move(entityType, entityKey, folderId, newFolderId)
        return folderId

    def create_folder(self, name, parentFolderId):
        """
        *create a folder and add it to the live-space indexes*

        **Key Arguments:**

        - ``name`` -- the folder's name
        - ``parentFolderId`` -- the parent folder's id, or `None` for a top-level folder

        **Return:**

        - ``folderId`` -- the new folder's id
        """
        folderId = self.client.create_folder(name, parentFolderId=parentFolderId)
        self.foldersCreated += 1
        self.folderIndex[(parentFolderId, name)].append(folderId)
        self.folderPlaces[folderId] = (parentFolderId, name)
        return folderId

    def find_by_name(self, entityType, entityKey, parentFolderId, name):
        """
        *the folder with this place and name, unless it is linked to another entity*

        A folder shared by two entities would have its contents moved into
        the new folder of one of them, and would then be deleted.

        **Key Arguments:**

        - ``entityType`` -- the entity's `craft_links` type, e.g. `"category"`
        - ``entityKey`` -- the entity's `craft_links` key
        - ``parentFolderId`` -- the parent's Craft folder id, or `None` for a top-level folder
        - ``name`` -- the folder name to look for

        **Return:**

        - ``folderId`` -- the folder's id, or `None`

        **Raises:**

        - ``folder_unclear`` -- if two or more folders there have the name
        """
        folderId = self._only_folder(self._folders_named(parentFolderId, name), name)
        if folderId is None or link_claims.is_claimed_by_another(
            self.dbConn, "craft", folderId, entityType, entityKey,
        ):
            return None
        return folderId

    def _find_linked(self, linkType, entityKey, entityType, parentFolderId):
        """
        *the live folder a `craft_links` row describes, if it is still inside its parent*

        Craft gives a folder a different permanent id once the app first
        syncs it, so a stored id can be stale while the folder is still
        there. The name recorded in the row's deep link finds it then,
        unless the folder with that name belongs to another entity, or the
        link was made in another space.

        **Key Arguments:**

        - ``linkType`` -- the row's type: `entityType`, or `<entityType>:next`
        - ``entityKey`` -- the row's key
        - ``entityType`` -- the type of the entity the row belongs to
        - ``parentFolderId`` -- the parent's Craft folder id, or `None` for a top-level folder

        **Return:**

        - ``folderId`` -- the live folder's id, or `None` if it was deleted or moved elsewhere
        """
        link = db.get_craft_link(self.dbConn, linkType, entityKey)
        if link is None:
            return None
        folderId = link["craft_folder_id"]
        if folderId in self.folderPlaces:
            return folderId if self.folderPlaces[folderId][0] in self._halves(parentFolderId) else None
        recordedName, recordedSpaceId = doc_links.craft_folder_link_parts(link["craft_url"])
        if recordedSpaceId and self.client.space_id() not in (None, recordedSpaceId):
            return None
        return self.find_by_name(entityType, entityKey, parentFolderId, recordedName)

    def _halves(self, folderId):
        """*a folder, and the other folder of its move if this run could not finish it*"""
        return [folderId, self.otherHalves[folderId]] if folderId in self.otherHalves else [folderId]

    def _folders_named(self, parentFolderId, name):
        """*the ids of every folder with this place and name*"""
        return [
            folderId for parentId in self._halves(parentFolderId)
            for folderId in self.folderIndex.get((parentId, name), [])
        ]

    @staticmethod
    def _only_folder(folderIds, name):
        """*the one id in a list, or `None` if it is empty. Raises `folder_unclear` if there are more*"""
        if len(folderIds) > 1:
            raise folder_unclear(
                f"'{folders.short_name(name)}' was not synced, because {len(folderIds)} folders there have that "
                "name and aardvark cannot tell which one is its own - rename or move the others, then run "
                "`aardvark craft_sync`"
            )
        return folderIds[0] if folderIds else None

    def _move(self, entityType, entityKey, oldFolderId, newFolderId):
        """
        *empty an entity's old folder into its new one, and delete the old folder once it is empty*

        A refusal of this one move becomes a warning, and the entity stays
        linked to its old folder. An expired token, a rate limit or an outage
        ends the sync instead. Either way the `:next` row stays, so the next
        sync carries on from there.

        A refused title for an ID's index document is only a warning: the
        move goes on. The title is asked for again by each sync until the
        move is finished, and after that only by another rename.

        **Key Arguments:**

        - ``entityType`` -- the entity's `craft_links` type, e.g. `"category"`
        - ``entityKey`` -- the entity's `craft_links` key
        - ``oldFolderId`` -- the folder to empty, or `None` if it is already gone
        - ``newFolderId`` -- the folder to fill

        **Return:**

        - ``folderId`` -- the folder the entity is linked to now
        - ``isFinished`` -- `True` if that is the new folder
        """
        # ONLY A TITLE IS AT STAKE HERE, SO A REFUSAL MUST NOT HOLD UP THE MOVE. A
        # LATER RENAME WAITS FOR THE MOVE, AND IS THE WAY OUT OF A REFUSED TITLE.
        if entityType == "id":
            try:
                self._retitle_index_document(entityKey, self.folderPlaces[newFolderId][1])
            except CraftApiError as error:
                self._raise_unless_refused(error)
                self.warnings.append(
                    f"the index document of '{self._name_of(newFolderId)}' did not get its new title, because "
                    "Craft refused it - change the document's title by hand in Craft, or run `aardvark rename` "
                    f"to give the ID another title: {http_retry.shorten(error)}"
                )

        if oldFolderId is not None:
            oldName, newPlace = self._name_of(oldFolderId), self.folderPlaces[newFolderId]
            problem = self._empty_into(oldFolderId, newFolderId)
            newFolderId = self._relisted(newFolderId, newPlace)
            if oldFolderId not in self.folderPlaces:
                raise folder_unclear(
                    f"the old folder '{oldName}' disappeared from Craft while its contents were being moved - "
                    f"{_TRY_AGAIN}"
                )
            if problem:
                self.warnings.append(f"the old folder '{oldName}' was kept, because {problem}")
                self.otherHalves.update({oldFolderId: newFolderId, newFolderId: oldFolderId})
                return oldFolderId, False
            self._delete_emptied(oldFolderId)

        db.finish_craft_folder_move(
            self.dbConn, entityType, entityKey, newFolderId=newFolderId,
            newUrl=self.client.folder_deep_link(newFolderId, self.folderPlaces[newFolderId][1]),
        )
        return newFolderId, True

    def _empty_into(self, oldFolderId, newFolderId):
        """
        *move everything out of the old folder, then list the space again to see where everything is*

        The new listing is what keeps the rest of the run right. Every folder
        that was moved has a new parent in it, and a move that Craft refused
        may still have moved some of them.

        **Return:**

        - ``problem`` -- why the old folder must be kept, or `None` if it is confirmed empty
        """
        try:
            self._move_contents(oldFolderId, newFolderId)
            if self._is_empty(oldFolderId):
                return None
            return f"it could not be confirmed empty - {_TRY_AGAIN}"
        except CraftApiError as error:
            self._raise_unless_refused(error)
            # IF THIS LISTING FAILS TOO THE SYNC HAS TO END: WITHOUT IT, FOLDERS
            # THAT HAVE ALREADY MOVED WOULD LOOK MISSING, AND BE CREATED AGAIN.
            self._list_live_folders()
            return f"its contents could not all be moved - {_TRY_AGAIN}: {http_retry.shorten(error)}"

    def _relisted(self, folderId, place):
        """
        *a new folder's id in the latest listing, because Craft can re-key it while a sync runs*

        **Key Arguments:**

        - ``folderId`` -- the id the folder had when the move began
        - ``place`` -- its `(parentFolderId, name)` at that time

        **Return:**

        - ``folderId`` -- the id the folder is listed under now
        """
        if folderId in self.folderPlaces:
            return folderId
        listedId = self._only_folder(self.folderIndex.get(place, []), place[1])
        if listedId is None:
            # THE FOLDERS MOVED INTO IT CANNOT BE SEEN EITHER, AND WOULD BE CREATED
            # AGAIN. ENDING THE SYNC HERE LEAVES BOTH LINKS FOR THE NEXT ONE.
            raise CraftApiError("craft API GET /folders no longer lists the folder that is being filled")
        return listedId

    def _delete_emptied(self, folderId):
        """
        *delete a folder that has just been confirmed empty*

        **Key Arguments:**

        - ``folderId`` -- the empty folder's id
        """
        name = self._name_of(folderId)
        try:
            self.client.delete_folder(folderId)
        except CraftApiError as error:
            self._raise_unless_refused(error)
            if error.statusCode != 404:
                self.warnings.append(
                    f"the old folder '{name}' is empty, but Craft refused to delete it - "
                    f"delete it by hand in Craft: {http_retry.shorten(error)}"
                )
                return
        place = self.folderPlaces.pop(folderId, None)
        if folderId in self.folderIndex.get(place, []):
            self.folderIndex[place].remove(folderId)

    @staticmethod
    def _raise_unless_refused(error):
        """*re-raise an API error, unless it is about this one move only*"""
        # NO STATUS CODE MEANS AN ANSWER THAT COULD NOT BE READ, NOT A FAILED REQUEST
        if error.statusCode is not None and not http_retry.is_item_error(error):
            raise error

    def _retitle_index_document(self, idKey, title):
        """
        *give the ID's index document the folder's new name*

        A document Craft no longer knows is skipped: `craft_sync` replaces
        it, under the new title, when it next writes the link row.

        **Key Arguments:**

        - ``idKey`` -- the ID's `id_id`, cast to text
        - ``title`` -- the new title
        """
        link = db.get_craft_link(self.dbConn, "id:index", idKey)
        if link is None or not link["craft_document_id"]:
            return
        try:
            self.client.retitle_document(link["craft_document_id"], title)
        except CraftApiError as error:
            if error.statusCode != 404:
                raise
            self.log.warning("craft: index document %s was already gone", link["craft_document_id"])

    def _move_contents(self, oldFolderId, newFolderId):
        """
        *move every document and subfolder from one folder into another*

        What to move comes from the latest listing, which saves a call or two.
        It can be out of date: `_is_empty` lists the folder again, and finds
        whatever this missed.

        **Key Arguments:**

        - ``oldFolderId`` -- the folder to empty
        - ``newFolderId`` -- the folder to fill
        """
        oldFolder = self.liveFolders.get(oldFolderId) or {}
        if oldFolder.get("documentCount") != 0:
            documentIds = [document["id"] for document in self.client.folder_documents(oldFolderId)]
            if documentIds:
                self.client.move_documents(documentIds, newFolderId)
        subfolderIds = [folder["id"] for folder in oldFolder.get("folders") or []]
        if subfolderIds:
            self.client.move_folders(subfolderIds, newFolderId)

    def _is_empty(self, folderId):
        """
        *list a folder again and say whether nothing at all is left in it*

        Only a complete, successful answer counts. The `documentCount`
        that `GET /folders` gives for the folder has to be present and
        zero, and the separate document listing has to agree. A listing
        that fails raises rather than reading as "empty".

        In the live test of 2026-12-20, `GET /folders` returned
        `documentCount` on every test folder, nested ones included. It
        counted only the documents directly inside, and the old folder's
        went from 1 to 0 when its document was moved out.

        **Key Arguments:**

        - ``folderId`` -- the folder to check

        **Return:**

        - ``isEmpty`` -- `True` if the folder is listed and holds no document and no subfolder
        """
        self._list_live_folders()
        folder = self.liveFolders.get(folderId)
        if folder is None or folder.get("folders") or folder.get("documentCount") != 0:
            return False
        return not self.client.folder_documents(folderId)

    def _list_live_folders(self):
        """*list every folder in the space, and rebuild the live-space indexes from the answer*"""
        liveFolders, folderIndex, folderPlaces = {}, collections.defaultdict(list), {}

        def index_level(level, parentFolderId):
            for item in level:
                liveFolders[item["id"]] = item
                folderIndex[(parentFolderId, item["name"])].append(item["id"])
                folderPlaces[item["id"]] = (parentFolderId, item["name"])
                index_level(item.get("folders") or [], item["id"])

        index_level(self.client.list_folders(), None)
        self.liveFolders, self.folderIndex, self.folderPlaces = liveFolders, folderIndex, folderPlaces

    def _name_of(self, folderId):
        """*a folder's current name, for a message*"""
        return folders.short_name(self.folderPlaces[folderId][1]) if folderId in self.folderPlaces else "(deleted)"
