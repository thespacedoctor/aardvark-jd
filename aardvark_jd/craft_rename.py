#!/usr/bin/env python
# encoding: utf-8
"""
*Carry an ID's Craft folder over to a new name, without losing what is in it*

Craft's API cannot rename a folder. So a renamed ID gets a new folder, the
old folder's documents and subfolders are moved into it, and the old folder
is deleted once it has been listed again and found empty.

A live test on 2026-12-20 showed that `PUT /documents/move` and
`PUT /folders/move` keep ids, contents and nested subfolders, and that a
document is retitled by a `PUT /blocks` on its own id. It also showed that
`DELETE /folders` **accepts a folder that is not empty** and spills its
contents into the parent folder, so the emptiness check here is the only
thing that protects them.

The move can be interrupted at any point. The old folder is therefore
recorded in `craft_links` under the type `id:previous`, in the same commit
that points the ID at its new folder, and every later sync carries on from
there until the old folder is gone.

Author
: David Young
"""

from urllib.parse import parse_qs, urlsplit

from aardvark_jd import db, folders, http_retry, link_claims
from aardvark_jd.craft_client import CraftApiError


# AN UNFINISHED MOVE IS PICKED UP BY THE NEXT SYNC, UNLIKE A NAME THAT IS TAKEN.
_TRY_AGAIN = "run `aardvark craft_sync` to try again"


class craft_rename(object):
    """
    *find an ID's linked Craft folder, moving its contents to a new folder if its name has changed*

    **Key Arguments:**

    - ``log`` -- logger
    - ``dbConn`` -- an open SQLite connection
    - ``client`` -- an open `CraftClient`
    - ``folderIndex`` -- `{(parentFolderId, name): folderId}` for the live space. Kept up to date here.
    - ``folderPlaces`` -- `{folderId: (parentFolderId, name)}` for the live space. Kept up to date here.

    **Usage:**

    ```python
    from aardvark_jd.craft_rename import craft_rename
    renamer = craft_rename(
        log=log, dbConn=dbConn, client=client, folderIndex=folderIndex, folderPlaces=folderPlaces
    )
    folderId = renamer.linked_folder("12", "A11.10 heart clinic", categoryFolderId)
    ```
    """

    def __init__(self, log, dbConn, client, folderIndex, folderPlaces):
        self.log = log
        self.dbConn = dbConn
        self.client = client
        self.folderIndex = folderIndex
        self.folderPlaces = folderPlaces
        self.foldersCreated = 0
        self.warnings = []

    def linked_folder(self, idKey, name, parentFolderId):
        """
        *the Craft folder an ID is linked to, under its new name wherever that is possible*

        **Key Arguments:**

        - ``idKey`` -- the ID's `id_id`, cast to text
        - ``name`` -- the name the folder should have
        - ``parentFolderId`` -- the category's Craft folder id

        **Return:**

        - ``folderId`` -- the folder's id, or `None` if the ID has no linked folder in `parentFolderId` and needs the ordinary match-by-name-or-create
        """
        isMoveFinished = self._finish_move(idKey, parentFolderId)
        link = db.get_craft_link(self.dbConn, "id", idKey)
        folderId = self._find_linked(link, parentFolderId)
        if folderId is None:
            return None
        currentName = self.folderPlaces[folderId][1]
        # ONLY ONE OLD FOLDER IS TRACKED PER ID, SO A SECOND RENAME WAITS FOR
        # THE FIRST MOVE. `_finish_move` HAS ALREADY RECORDED WHY IT DID NOT END.
        if currentName == name or not isMoveFinished:
            return folderId

        if (parentFolderId, name) in self.folderIndex:
            # THIS CAN BE OUR OWN FOLDER, IF A SYNC WAS KILLED BETWEEN CREATING
            # IT AND RECORDING IT. NOTHING PROVES THAT, SO IT IS NEVER ADOPTED.
            self.warnings.append(
                f"'{folders.short_name(currentName)}' was not renamed to '{folders.short_name(name)}', "
                "because another folder there has that name - "
                "rename or move one of them, then run `aardvark craft_sync`. If the other folder is empty, "
                "it may have been left by an interrupted sync, and you can delete it by hand"
            )
            return folderId

        newFolderId = self.client.create_folder(name, parentFolderId=parentFolderId)
        self.foldersCreated += 1
        self.folderIndex[(parentFolderId, name)] = newFolderId
        self.folderPlaces[newFolderId] = (parentFolderId, name)
        db.start_craft_folder_move(
            self.dbConn, idKey,
            oldFolderId=folderId, oldUrl=self.client.folder_deep_link(folderId, currentName),
            newFolderId=newFolderId, newUrl=self.client.folder_deep_link(newFolderId, name),
        )
        self._finish_move(idKey, parentFolderId)
        return newFolderId

    def _find_linked(self, link, parentFolderId):
        """
        *the live folder a `craft_links` row describes, if it is still inside its category*

        Craft gives a folder a different permanent id once the app first
        syncs it, so a stored id can be stale while the folder is still
        there. The name recorded in the row's deep link finds it then,
        unless the folder with that name belongs to another ID.

        **Key Arguments:**

        - ``link`` -- the `craft_links` row, or `None`
        - ``parentFolderId`` -- the category's Craft folder id

        **Return:**

        - ``folderId`` -- the live folder's id, or `None` if it was deleted or moved elsewhere
        """
        if link is None:
            return None
        folderId = link["craft_folder_id"]
        if folderId in self.folderPlaces:
            return folderId if self.folderPlaces[folderId][0] == parentFolderId else None
        recordedNames = parse_qs(urlsplit(link["craft_url"] or "").query).get("title") or [None]
        return self.find_by_name(link["entity_key"], parentFolderId, recordedNames[0])

    def find_by_name(self, idKey, parentFolderId, name):
        """
        *the folder with this place and name, unless it is linked to another ID*

        A folder shared by two IDs would have its contents moved into the
        new folder of one of them, and would then be deleted.

        **Key Arguments:**

        - ``idKey`` -- the ID's `id_id`, cast to text
        - ``parentFolderId`` -- the category's Craft folder id
        - ``name`` -- the folder name to look for

        **Return:**

        - ``folderId`` -- the folder's id, or `None`
        """
        folderId = self.folderIndex.get((parentFolderId, name))
        if folderId is None or link_claims.is_claimed_by_another(self.dbConn, "craft", folderId, "id", idKey):
            return None
        return folderId

    def _finish_move(self, idKey, parentFolderId):
        """
        *empty an ID's old folder into its current one, and delete the old folder once it is empty*

        A refusal of this one move becomes a warning. An expired token, a
        rate limit or an outage ends the sync instead. Either way the
        `id:previous` row stays, so the next sync carries on from there.

        A refused title for the index document is only a warning: the move
        goes on. The title is asked for again by each sync until the move is
        finished, and after that only by another rename.

        **Key Arguments:**

        - ``idKey`` -- the ID's `id_id`, cast to text
        - ``parentFolderId`` -- the category's Craft folder id

        **Return:**

        - ``isFinished`` -- `True` if no old folder is left to deal with
        """
        previousLink = db.get_craft_link(self.dbConn, "id:previous", idKey)
        if previousLink is None:
            return True
        oldFolderId = self._find_linked(previousLink, parentFolderId)
        newFolderId = self._find_linked(db.get_craft_link(self.dbConn, "id", idKey), parentFolderId)
        if newFolderId is None:
            # THE NEW FOLDER WAS DELETED OR MOVED BY HAND PART-WAY. IT IS
            # REPLACED BY NAME IN THIS SYNC, AND THE MOVE RESUMES IN THE NEXT.
            self.warnings.append(
                f"the contents of the old folder '{self._name_of(oldFolderId)}' are still to be moved - {_TRY_AGAIN}"
            )
            return False

        # ONLY A TITLE IS AT STAKE HERE, SO A REFUSAL MUST NOT HOLD UP THE MOVE. A
        # LATER RENAME WAITS FOR THE MOVE, AND IS THE WAY OUT OF A REFUSED TITLE.
        try:
            self._retitle_index_document(idKey, self.folderPlaces[newFolderId][1])
        except CraftApiError as error:
            self._raise_unless_refused(error)
            self.warnings.append(
                f"the index document of '{self._name_of(newFolderId)}' did not get its new title, because Craft "
                "refused it - change the document's title by hand in Craft, or run `aardvark rename` to give "
                f"the ID another title: {http_retry.shorten(error)}"
            )

        try:
            if oldFolderId is not None and oldFolderId != newFolderId:
                self._move_contents(oldFolderId, newFolderId)
                if not self._is_empty(oldFolderId):
                    self.warnings.append(
                        f"the old folder '{self._name_of(oldFolderId)}' was kept, because it could not be "
                        f"confirmed empty - {_TRY_AGAIN}"
                    )
                    return False
                self.client.delete_folder(oldFolderId)
                self._forget_folder(oldFolderId)
        except CraftApiError as error:
            self._raise_unless_refused(error)
            self.warnings.append(
                f"the old folder '{self._name_of(oldFolderId)}' was kept, because its contents "
                f"could not all be moved - {_TRY_AGAIN}: {http_retry.shorten(error)}"
            )
            return False

        db.finish_craft_folder_move(self.dbConn, idKey)
        return True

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

        **Key Arguments:**

        - ``oldFolderId`` -- the folder to empty
        - ``newFolderId`` -- the folder to fill
        """
        documentIds = [document["id"] for document in self.client.folder_documents(oldFolderId)]
        if documentIds:
            self.client.move_documents(documentIds, newFolderId)
        subfolderIds = [folder["id"] for folder in (self._live_folder(oldFolderId) or {}).get("folders") or []]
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
        folder = self._live_folder(folderId)
        if folder is None or folder.get("folders") or folder.get("documentCount") != 0:
            return False
        return not self.client.folder_documents(folderId)

    def _live_folder(self, folderId):
        """*one folder's entry in a fresh listing of the whole space, or `None`*"""
        pending = list(self.client.list_folders())
        while pending:
            folder = pending.pop()
            if folder["id"] == folderId:
                return folder
            pending.extend(folder.get("folders") or [])
        return None

    def _name_of(self, folderId):
        """*a folder's current name, for a message*"""
        return folders.short_name(self.folderPlaces[folderId][1]) if folderId in self.folderPlaces else "(deleted)"

    def _forget_folder(self, folderId):
        """*drop a deleted folder from the live-space indexes*"""
        place = self.folderPlaces.pop(folderId)
        if self.folderIndex.get(place) == folderId:
            del self.folderIndex[place]
