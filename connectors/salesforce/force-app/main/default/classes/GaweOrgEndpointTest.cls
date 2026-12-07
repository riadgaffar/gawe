/** GAWE (M31, M37): the org endpoint says what the org is and which one, and nothing else. */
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
        System.assertEquals(UserInfo.getOrganizationId(), reply.get('organization_id'));
        System.assertEquals(
            new Set<String>{ 'organization_type', 'is_sandbox', 'organization_id' }, reply.keySet());
    }
}
