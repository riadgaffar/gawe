/**
 * GAWE (M31): what kind of org this is, for GAWE's "never production" check.
 *
 * GET /services/apexrest/gawe/v1/org
 *   -> {"organization_type": "...", "is_sandbox": true|false, "organization_id": "00D..."}
 *
 * GAWE's integration user can't read the Organization record itself (its license doesn't
 * support that object), and giving it "View Setup and Configuration" would be far wider than
 * this. The endpoint runs in system mode and returns these three fields only. GAWE refuses to
 * work with an org that isn't a Developer Edition or a sandbox. The org's id (M37) binds a
 * recorded probe run to this org: GAWE stores only its hash, and a proof from another org
 * declares nothing here.
 */
@RestResource(urlMapping='/gawe/v1/org')
global without sharing class GaweOrgEndpoint {

    @HttpGet
    global static void get() {
        Organization org = [SELECT Id, OrganizationType, IsSandbox FROM Organization LIMIT 1];
        RestResponse res = RestContext.response;
        res.statusCode = 200;
        res.addHeader('Content-Type', 'application/json');
        res.responseBody = Blob.valueOf(JSON.serialize(new Map<String, Object>{
            'organization_type' => org.OrganizationType,
            'is_sandbox' => org.IsSandbox,
            'organization_id' => org.Id
        }));
    }
}
