/**
 * GAWE (M37 D8): a change to a contract's files moves the contract's revision.
 *
 * GAWE reads a contract's file before a run and checks, when preparing a write, that the
 * contract still points at the same file and version. A change after that check must make the
 * guarded write refuse, so every change to the files counts as a change to the contract:
 * - a new version of a file (ContentVersion, after insert);
 * - a file linked or unlinked (ContentDocumentLink, after insert and after delete);
 * - a file deleted (ContentDocument, before delete, while its links still exist).
 * Changing Gawe_Document_Id__c is a Contract update, which GaweContractRevision already counts.
 *
 * Each affected Contract is updated with no field changes; GaweContractRevision makes that
 * "old plus one". Without sharing, so a change by someone who can't edit the contract still
 * moves it. If the update fails (a validation rule, a locked record), the file change fails with
 * it: a file change that can't move the revision doesn't happen.
 */
public without sharing class GaweDocumentRevisions {

    public class RevisionException extends Exception {}

    /** Tests only: make the next revision update fail, to prove the file change rolls back. */
    @TestVisible
    private static Boolean failForTest = false;

    /** Contracts linked to any of these files. */
    public static Set<Id> contractsLinkedTo(Set<Id> documentIds) {
        Set<Id> contracts = new Set<Id>();
        if (documentIds.isEmpty()) {
            return contracts;
        }
        for (ContentDocumentLink link : [
                SELECT LinkedEntityId FROM ContentDocumentLink
                WHERE ContentDocumentId IN :documentIds]) {
            if (isContract(link.LinkedEntityId)) {
                contracts.add(link.LinkedEntityId);
            }
        }
        return contracts;
    }

    /** The contracts these links point at. */
    public static Set<Id> contractsOf(List<ContentDocumentLink> links) {
        Set<Id> contracts = new Set<Id>();
        for (ContentDocumentLink link : links) {
            if (isContract(link.LinkedEntityId)) {
                contracts.add(link.LinkedEntityId);
            }
        }
        return contracts;
    }

    public static Boolean isContract(Id recordId) {
        return recordId != null && recordId.getSObjectType() == Contract.SObjectType;
    }

    /** Moves each contract's revision once, through GaweContractRevision. */
    public static void bump(Set<Id> contractIds) {
        if (contractIds.isEmpty()) {
            return;
        }
        List<Contract> touched = new List<Contract>();
        for (Id contractId : contractIds) {
            touched.add(new Contract(Id = contractId));
        }
        if (failForTest) {
            throw new RevisionException('GAWE test: the contract revision update failed');
        }
        update touched;
    }
}
