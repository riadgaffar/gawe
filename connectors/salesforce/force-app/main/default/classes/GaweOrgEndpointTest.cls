/** GAWE (M31): the org endpoint says what the org is, and nothing else. */
@IsTest
private class GaweOrgEndpointTest {
    @IsTest
    static void itReportsTheOrgsTypeAndWhetherItIsASandbox() {
        RestContext.request = new RestRequest();
        RestContext.response = new RestResponse();
        GaweOrgEndpoint.get();
        System.assertEquals(200, RestContext.response.statusCode);
        Map<String, Object> reply =
            (Map<String, Object>) JSON.deserializeUntyped(RestContext.response.responseBody.toString());
        Organization org = [SELECT OrganizationType, IsSandbox FROM Organization LIMIT 1];
        System.assertEquals(org.OrganizationType, reply.get('organization_type'));
        System.assertEquals(org.IsSandbox, reply.get('is_sandbox'));
        System.assertEquals(new Set<String>{ 'organization_type', 'is_sandbox' }, reply.keySet());
    }
}
