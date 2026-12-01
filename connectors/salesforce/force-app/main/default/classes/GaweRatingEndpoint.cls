/**
 * GAWE (M31): the one way GAWE writes or restores a contract's rating.
 *
 * POST /services/apexrest/gawe/v1/rating
 * {"key": "...", "action": "set" | "restore", "contract_id": "C-1001",
 *  "contract_version": "3", "rating": {"risk_level": "low", "summary": "..."} | null}
 *
 * In one transaction:
 * - a key already used returns its first operation (200, "duplicate"); nothing changes;
 * - the contract is locked; missing is 404 "contract_not_found"; a revision other than
 *   contract_version is 409 "record_changed", and nothing is written;
 * - otherwise the rating is set (or removed), the trigger moves the revision, and the
 *   operation is recorded under the key (200, "accepted").
 * Two requests with one key at the same moment: the second insert hits the unique key, rolls
 * back, and returns the first operation.
 *
 * It runs in system mode and without sharing, so GAWE's integration user needs no edit right on
 * Contract and no ownership of the record: this endpoint is the only write it can make, and it
 * can change only a contract's GAWE rating.
 */
@RestResource(urlMapping='/gawe/v1/rating')
global without sharing class GaweRatingEndpoint {

    @HttpPost
    global static void post() {
        RestResponse res = RestContext.response;
        Map<String, Object> reply;
        Integer status;
        try {
            Map<String, Object> body =
                (Map<String, Object>) JSON.deserializeUntyped(RestContext.request.requestBody.toString());
            Result r = handle(body);
            status = r.status;
            reply = r.body;
        } catch (BadRequestException e) {
            status = 400;
            reply = new Map<String, Object>{ 'error' => e.getMessage() };
        } catch (JSONException e) {
            status = 400;
            reply = new Map<String, Object>{ 'error' => 'bad_request' };
        }
        res.statusCode = status;
        res.addHeader('Content-Type', 'application/json');
        res.responseBody = Blob.valueOf(JSON.serialize(reply));
    }

    public class BadRequestException extends Exception {}

    public class Result {
        public Integer status;
        public Map<String, Object> body;
        Result(Integer status, Map<String, Object> body) {
            this.status = status;
            this.body = body;
        }
    }

    private static String text(Map<String, Object> body, String name) {
        Object value = body.get(name);
        if (!(value instanceof String) || String.isBlank((String) value)) {
            throw new BadRequestException('missing_' + name);
        }
        return (String) value;
    }

    private static Map<String, Object> existing(String key) {
        List<Gawe_Rating_Operation__c> found = [
            SELECT Gawe_Record__c FROM Gawe_Rating_Operation__c WHERE Gawe_Key__c = :key LIMIT 1
        ];
        if (found.isEmpty()) {
            return null;
        }
        return (Map<String, Object>) JSON.deserializeUntyped(found[0].Gawe_Record__c);
    }

    public static Result handle(Map<String, Object> body) {
        String key = text(body, 'key');
        String action = text(body, 'action');
        String contractId = text(body, 'contract_id');
        String bound = text(body, 'contract_version');
        if (action != 'set' && action != 'restore') {
            throw new BadRequestException('bad_action');
        }
        Map<String, Object> rating = null;
        if (body.get('rating') != null) {
            rating = (Map<String, Object>) body.get('rating');
            if (!(rating.get('risk_level') instanceof String) || !(rating.get('summary') instanceof String)) {
                throw new BadRequestException('bad_rating');
            }
        }

        Map<String, Object> first = existing(key);
        if (first != null) {
            return new Result(200, new Map<String, Object>{ 'status' => 'duplicate', 'operation' => first });
        }

        List<Contract> rows = [
            SELECT Id, Gawe_Revision__c FROM Contract WHERE Gawe_Contract_Id__c = :contractId LIMIT 2 FOR UPDATE
        ];
        if (rows.isEmpty()) {
            return new Result(404, new Map<String, Object>{ 'error' => 'contract_not_found' });
        }
        if (rows.size() > 1) {
            return new Result(409, new Map<String, Object>{ 'error' => 'contract_ambiguous' });
        }
        Contract c = rows[0];
        String revision = String.valueOf(c.Gawe_Revision__c == null ? 0 : c.Gawe_Revision__c.intValue());
        if (revision != bound) {
            return new Result(409, new Map<String, Object>{ 'error' => 'record_changed', 'revision' => revision });
        }

        Savepoint sp = Database.setSavepoint();
        c.Gawe_Risk_Level__c = rating == null ? null : (String) rating.get('risk_level');
        c.Gawe_Risk_Summary__c = rating == null ? null : (String) rating.get('summary');
        update c;
        Contract after = [SELECT Gawe_Revision__c FROM Contract WHERE Id = :c.Id];
        String resultVersion = String.valueOf(after.Gawe_Revision__c.intValue());

        Map<String, Object> record = new Map<String, Object>{
            'contract_id' => contractId,
            'record' => new Map<String, Object>{ 'contract_version' => bound },
            'operation_key' => key,
            'result_version' => resultVersion
        };
        if (action == 'set') {
            record.put('risk_level', rating == null ? null : rating.get('risk_level'));
            record.put('summary', rating == null ? null : rating.get('summary'));
            record.put('assessment_id', 'as-' + key.left(12));
        } else {
            record.put('restored', rating);
            record.put('restore_id', 'rs-' + key.left(12));
        }
        try {
            insert new Gawe_Rating_Operation__c(
                Gawe_Key__c = key,
                Gawe_Contract_Id__c = contractId,
                Gawe_Record__c = JSON.serialize(record),
                Gawe_Result_Version__c = resultVersion
            );
        } catch (DmlException e) {
            if (e.getDmlType(0) == StatusCode.DUPLICATE_VALUE) {
                Database.rollback(sp);
                return new Result(200, new Map<String, Object>{ 'status' => 'duplicate', 'operation' => existing(key) });
            }
            throw e;
        }
        return new Result(200, new Map<String, Object>{ 'status' => 'accepted', 'operation' => record });
    }
}
