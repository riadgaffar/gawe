/**
 * GAWE (M37 D8): every change to a contract's files moves its revision. Salesforce runs these
 * on every deploy; the connector probe `document_bound` then checks the same in the org with
 * GAWE's own credential and a guarded write.
 */
@IsTest
private class GaweDocumentRevisionsTest {

    @TestSetup
    static void contracts() {
        Account a = new Account(Name = 'GAWE test customers');
        insert a;
        insert new List<Contract>{
            new Contract(AccountId = a.Id, Status = 'Draft', Gawe_Contract_Id__c = 'C-1001'),
            new Contract(AccountId = a.Id, Status = 'Draft', Gawe_Contract_Id__c = 'C-1002')
        };
    }

    static Contract contract(String gaweId) {
        return [SELECT Id, Gawe_Revision__c FROM Contract WHERE Gawe_Contract_Id__c = :gaweId];
    }

    static Integer revision(String gaweId) {
        return contract(gaweId).Gawe_Revision__c.intValue();
    }

    static Id attach(String gaweId, String body) {
        ContentVersion v = new ContentVersion(Title = 'Agreement', PathOnClient = 'agreement.txt',
            VersionData = Blob.valueOf(body), FirstPublishLocationId = contract(gaweId).Id);
        insert v;
        return [SELECT ContentDocumentId FROM ContentVersion WHERE Id = :v.Id].ContentDocumentId;
    }

    @IsTest
    static void attachingAFileMovesTheRevision() {
        Integer before = revision('C-1001');
        attach('C-1001', 'first');
        System.assert(revision('C-1001') > before, 'attaching a file must move the revision');
    }

    @IsTest
    static void aNewVersionMovesEveryLinkedContract() {
        Id doc = attach('C-1001', 'first');
        insert new ContentDocumentLink(ContentDocumentId = doc,
            LinkedEntityId = contract('C-1002').Id, ShareType = 'V');
        Integer one = revision('C-1001'), two = revision('C-1002');
        Test.startTest();
        insert new ContentVersion(ContentDocumentId = doc, PathOnClient = 'agreement.txt',
            VersionData = Blob.valueOf('second'));
        Test.stopTest();
        System.assertEquals(one + 1, revision('C-1001'), 'a new version moves it once');
        System.assertEquals(two + 1, revision('C-1002'), 'every linked contract moves');
    }

    @IsTest
    static void linkingAndUnlinkingMoveTheRevision() {
        Id doc = attach('C-1001', 'first');
        Integer before = revision('C-1002');
        ContentDocumentLink link = new ContentDocumentLink(ContentDocumentId = doc,
            LinkedEntityId = contract('C-1002').Id, ShareType = 'V');
        insert link;
        System.assertEquals(before + 1, revision('C-1002'), 'a link added moves it');
        delete link;
        System.assertEquals(before + 2, revision('C-1002'), 'a link removed moves it');
    }

    @IsTest
    static void deletingAFileMovesTheRevision() {
        Id doc = attach('C-1001', 'first');
        Integer before = revision('C-1001');
        delete new ContentDocument(Id = doc);
        System.assert(revision('C-1001') > before, 'deleting a linked file must move it');
    }

    @IsTest
    static void namingTheFileMovesTheRevision() {
        Id doc = attach('C-1001', 'first');
        Contract c = contract('C-1001');
        Integer before = c.Gawe_Revision__c.intValue();
        c.Gawe_Document_Id__c = doc;
        update c;
        System.assertEquals(before + 1, revision('C-1001'), 'the named file is part of it');
    }

    /** Many contracts in one link insert, one new version and one delete: each moves once. */
    @IsTest
    static void bulkChangesMoveEveryContractOnce() {
        Account a = [SELECT Id FROM Account LIMIT 1];
        List<Contract> many = new List<Contract>();
        for (Integer i = 0; i < 150; i++) {
            many.add(new Contract(AccountId = a.Id, Status = 'Draft',
                Gawe_Contract_Id__c = 'B-' + String.valueOf(i)));
        }
        insert many;
        Map<Id, Decimal> start = revisions(many);
        Id doc = attach('C-1001', 'shared');
        List<ContentDocumentLink> links = new List<ContentDocumentLink>();
        for (Contract c : many) {
            links.add(new ContentDocumentLink(ContentDocumentId = doc, LinkedEntityId = c.Id,
                ShareType = 'V'));
        }
        Test.startTest();
        insert links;
        Map<Id, Decimal> linked = revisions(many);
        insert new ContentVersion(ContentDocumentId = doc, PathOnClient = 'agreement.txt',
            VersionData = Blob.valueOf('second'));
        Map<Id, Decimal> versioned = revisions(many);
        delete new ContentDocument(Id = doc);
        Map<Id, Decimal> deleted = revisions(many);
        Test.stopTest();
        for (Contract c : many) {
            System.assertEquals(start.get(c.Id) + 1, linked.get(c.Id), 'one link, one move');
            System.assertEquals(linked.get(c.Id) + 1, versioned.get(c.Id), 'new version moves');
            System.assertEquals(versioned.get(c.Id) + 1, deleted.get(c.Id), 'delete moves');
        }
    }

    /** Many files attached to many contracts in one insert. */
    @IsTest
    static void bulkAttachMovesEveryContract() {
        Contract one = contract('C-1001'), two = contract('C-1002');
        List<ContentVersion> versions = new List<ContentVersion>();
        for (Integer i = 0; i < 100; i++) {
            versions.add(new ContentVersion(Title = 'File ' + i, PathOnClient = 'f.txt',
                VersionData = Blob.valueOf('x' + i),
                FirstPublishLocationId = Math.mod(i, 2) == 0 ? one.Id : two.Id));
        }
        insert versions;
        System.assert(revision('C-1001') > one.Gawe_Revision__c.intValue(), 'C-1001 moved');
        System.assert(revision('C-1002') > two.Gawe_Revision__c.intValue(), 'C-1002 moved');
    }

    static Map<Id, Decimal> revisions(List<Contract> contracts) {
        Map<Id, Decimal> result = new Map<Id, Decimal>();
        for (Contract c : [SELECT Id, Gawe_Revision__c FROM Contract WHERE Id IN :contracts]) {
            result.put(c.Id, c.Gawe_Revision__c);
        }
        return result;
    }

    /** If the revision can't move, the file change doesn't happen. */
    @IsTest
    static void aFailedRevisionUpdateRollsBackTheNewVersion() {
        Id doc = attach('C-1001', 'first');
        Integer before = revision('C-1001');
        GaweDocumentRevisions.failForTest = true;
        Boolean refused = false;
        try {
            insert new ContentVersion(ContentDocumentId = doc, PathOnClient = 'agreement.txt',
                VersionData = Blob.valueOf('second'));
        } catch (Exception e) {
            refused = true;
        }
        GaweDocumentRevisions.failForTest = false;
        System.assert(refused, 'the new version must fail with the revision update');
        System.assertEquals(1, [SELECT COUNT() FROM ContentVersion WHERE ContentDocumentId = :doc],
            'the new version was rolled back');
        System.assertEquals(before, revision('C-1001'), 'nothing moved');
    }

    @IsTest
    static void aFailedRevisionUpdateRollsBackTheLink() {
        Id doc = attach('C-1001', 'first');
        Id other = contract('C-1002').Id;
        GaweDocumentRevisions.failForTest = true;
        Boolean refused = false;
        try {
            insert new ContentDocumentLink(ContentDocumentId = doc, LinkedEntityId = other,
                ShareType = 'V');
        } catch (Exception e) {
            refused = true;
        }
        GaweDocumentRevisions.failForTest = false;
        System.assert(refused, 'the link must fail with the revision update');
        System.assertEquals(0, [SELECT COUNT() FROM ContentDocumentLink
            WHERE ContentDocumentId = :doc AND LinkedEntityId = :other], 'no link was added');
    }

    @IsTest
    static void aFailedRevisionUpdateRollsBackTheDelete() {
        Id doc = attach('C-1001', 'first');
        GaweDocumentRevisions.failForTest = true;
        Boolean refused = false;
        try {
            delete new ContentDocument(Id = doc);
        } catch (Exception e) {
            refused = true;
        }
        GaweDocumentRevisions.failForTest = false;
        System.assert(refused, 'the delete must fail with the revision update');
        System.assertEquals(1, [SELECT COUNT() FROM ContentDocument WHERE Id = :doc],
            'the file is still there');
    }

    @IsTest
    static void filesOnOtherRecordsAreIgnored() {
        Account a = [SELECT Id FROM Account LIMIT 1];
        Integer before = revision('C-1001');
        insert new ContentVersion(Title = 'Other', PathOnClient = 'other.txt',
            VersionData = Blob.valueOf('x'), FirstPublishLocationId = a.Id);
        System.assertEquals(before, revision('C-1001'), 'a file on an account moves nothing');
        System.assertEquals(false, GaweDocumentRevisions.isContract(a.Id));
    }
}
