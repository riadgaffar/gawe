/**
 * GAWE (M31): the rating endpoint and the revision trigger, as GAWE relies on them. Salesforce
 * runs these on every deploy; they are also the first evidence for M31's probes.
 */
@IsTest
private class GaweRatingEndpointTest {

    @TestSetup
    static void contracts() {
        Account a = new Account(Name = 'GAWE test customers');
        insert a;
        insert new Contract(AccountId = a.Id, Status = 'Draft', Gawe_Contract_Id__c = 'C-1001',
                            Deal_Value__c = 45000);
    }

    static Contract c1001() {
        return [SELECT Id, Gawe_Revision__c, Gawe_Risk_Level__c, Gawe_Risk_Summary__c, Deal_Value__c
                FROM Contract WHERE Gawe_Contract_Id__c = 'C-1001'];
    }

    static Map<String, Object> body(String key, String action, String version, Map<String, Object> rating) {
        return new Map<String, Object>{
            'key' => key, 'action' => action, 'contract_id' => 'C-1001',
            'contract_version' => version, 'rating' => rating
        };
    }

    static Map<String, Object> low() {
        return new Map<String, Object>{ 'risk_level' => 'low', 'summary' => 'Capped liability.' };
    }

    static Integer operations() {
        return [SELECT COUNT() FROM Gawe_Rating_Operation__c];
    }

    @IsTest
    static void aNewContractStartsAtOneAndEveryUpdateMovesIt() {
        System.assertEquals(1, c1001().Gawe_Revision__c.intValue());
        Contract c = c1001();
        c.Deal_Value__c = 46000;
        c.Gawe_Revision__c = 1; // trying to keep it: the trigger moves it anyway
        update c;
        c = c1001();
        c.Deal_Value__c = 45000; // and back: still a change
        update c;
        System.assertEquals(3, c1001().Gawe_Revision__c.intValue());
    }

    @IsTest
    static void aRatingIsSetOnceAndARepeatReturnsTheFirstOperation() {
        GaweRatingEndpoint.Result first = GaweRatingEndpoint.handle(body('k1', 'set', '1', low()));
        System.assertEquals(200, first.status);
        System.assertEquals('accepted', first.body.get('status'));
        Map<String, Object> op = (Map<String, Object>) first.body.get('operation');
        System.assertEquals('k1', op.get('operation_key'));
        System.assertEquals('2', op.get('result_version'));
        System.assertEquals('low', c1001().Gawe_Risk_Level__c);

        GaweRatingEndpoint.Result again = GaweRatingEndpoint.handle(body('k1', 'set', '1', low()));
        System.assertEquals(200, again.status);
        System.assertEquals('duplicate', again.body.get('status'));
        System.assertEquals(1, operations());
        System.assertEquals(2, c1001().Gawe_Revision__c.intValue());
    }

    @IsTest
    static void aMovedRevisionIsRefusedAndNothingIsWritten() {
        Contract c = c1001();
        c.Deal_Value__c = 46000;
        update c;
        c = c1001();
        c.Deal_Value__c = 45000; // changed and back
        update c;
        GaweRatingEndpoint.Result r = GaweRatingEndpoint.handle(body('k2', 'set', '1', low()));
        System.assertEquals(409, r.status);
        System.assertEquals('record_changed', r.body.get('error'));
        System.assertEquals('3', r.body.get('revision'));
        System.assertEquals(0, operations());
        System.assertEquals(null, c1001().Gawe_Risk_Level__c);
    }

    @IsTest
    static void aRestorePutsBackNoRatingAtTheRevisionTheWriteLeft() {
        GaweRatingEndpoint.handle(body('k3', 'set', '1', low()));
        GaweRatingEndpoint.Result r = GaweRatingEndpoint.handle(body('k4', 'restore', '2', null));
        System.assertEquals(200, r.status);
        Map<String, Object> op = (Map<String, Object>) r.body.get('operation');
        System.assertEquals(null, op.get('restored'));
        System.assertEquals('rs-k4', op.get('restore_id'));
        System.assertEquals(null, c1001().Gawe_Risk_Level__c);
        System.assertEquals(3, c1001().Gawe_Revision__c.intValue());
        GaweRatingEndpoint.Result stale = GaweRatingEndpoint.handle(body('k5', 'restore', '2', low()));
        System.assertEquals(409, stale.status);
    }

    @IsTest
    static void anUnknownContractAndABadBodyAreRefused() {
        Map<String, Object> missing = body('k6', 'set', '1', low());
        missing.put('contract_id', 'C-9999');
        System.assertEquals(404, GaweRatingEndpoint.handle(missing).status);
        try {
            GaweRatingEndpoint.handle(body('k7', 'delete', '1', low()));
            System.assert(false, 'an unknown action must be refused');
        } catch (GaweRatingEndpoint.BadRequestException e) {
            System.assertEquals('bad_action', e.getMessage());
        }
        System.assertEquals(0, operations());
    }

    @IsTest
    static void theHttpEntryPointAnswersInJson() {
        RestRequest req = new RestRequest();
        req.requestURI = '/services/apexrest/gawe/v1/rating';
        req.httpMethod = 'POST';
        req.requestBody = Blob.valueOf(JSON.serialize(body('k8', 'set', '1', low())));
        RestContext.request = req;
        RestContext.response = new RestResponse();
        GaweRatingEndpoint.post();
        System.assertEquals(200, RestContext.response.statusCode);
        Map<String, Object> reply =
            (Map<String, Object>) JSON.deserializeUntyped(RestContext.response.responseBody.toString());
        System.assertEquals('accepted', reply.get('status'));

        req.requestBody = Blob.valueOf('not json');
        RestContext.response = new RestResponse();
        GaweRatingEndpoint.post();
        System.assertEquals(400, RestContext.response.statusCode);
    }
}
