/**
 * GAWE (M37 D8): deleting a file moves the revision of every contract it was linked to. Before
 * delete, while the links still exist. See GaweDocumentRevisions.
 */
trigger GaweContentDocumentRevision on ContentDocument (before delete) {
    GaweDocumentRevisions.bump(GaweDocumentRevisions.contractsLinkedTo(Trigger.oldMap.keySet()));
}
