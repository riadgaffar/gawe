/**
 * GAWE (M37 D8): a new version of a file moves the revision of every contract it's linked to.
 * See GaweDocumentRevisions.
 */
trigger GaweContentVersionRevision on ContentVersion (after insert) {
    Set<Id> documents = new Set<Id>();
    for (ContentVersion v : Trigger.new) {
        documents.add(v.ContentDocumentId);
    }
    GaweDocumentRevisions.bump(GaweDocumentRevisions.contractsLinkedTo(documents));
}
