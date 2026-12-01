/**
 * GAWE (M31): every change to a contract, by anyone and through any channel, moves its revision.
 * The revision is always the old one plus one, whatever the update tried to set, so a change
 * that restores earlier content still moves it, and nobody can set it back. GAWE binds each
 * approval to the revision it was given and refuses the write if it moved.
 */
trigger GaweContractRevision on Contract (before insert, before update) {
    for (Contract c : Trigger.new) {
        if (Trigger.isInsert) {
            c.Gawe_Revision__c = 1;
        } else {
            Decimal before = Trigger.oldMap.get(c.Id).Gawe_Revision__c;
            c.Gawe_Revision__c = (before == null ? 0 : before) + 1;
        }
    }
}
