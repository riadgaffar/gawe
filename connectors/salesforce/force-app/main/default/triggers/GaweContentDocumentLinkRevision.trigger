/**
 * GAWE (M37 D8): linking a file to a contract, or unlinking it, moves that contract's revision.
 * See GaweDocumentRevisions.
 */
trigger GaweContentDocumentLinkRevision on ContentDocumentLink (after insert, after delete) {
    GaweDocumentRevisions.bump(GaweDocumentRevisions.contractsOf(
        Trigger.isDelete ? Trigger.old : Trigger.new));
}
