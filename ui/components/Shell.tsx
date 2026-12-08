import Link from "next/link";
import { logout } from "@/app/actions";
import type { MeView } from "@/lib/api-types";
import { personLabel } from "@/lib/person-label";
import { canReadPeople } from "@/lib/people-view";
import { canReadSettings } from "@/lib/settings-view";

export function Shell({ me, children }: { me: MeView; children: React.ReactNode }) {
  // M36: the signed-in person by name, with their email and id on hover.
  const self = new Map([
    [me.user_id, { user_id: me.user_id, kind: "person" as const, name: me.name ?? null, email: me.email ?? null }],
  ]);
  const label = personLabel(me.user_id, self, "table");
  return (
    <>
      <header className="nav">
        <strong>GAWE</strong>
        <Link href="/runs">Runs</Link>
        <Link href="/approvals">Approvals</Link>
        <Link href="/review">Review</Link>
        {canReadSettings(me.roles) && <Link href="/settings">Settings</Link>}
        {canReadPeople(me.roles) && <Link href="/people">People</Link>}
        <span className="spacer" />
        <span className="muted">
          <span title={label.title}>{label.text}</span> · {me.roles.join(", ") || "no roles"}
        </span>
        <form action={logout}>
          <button type="submit" className="link">Sign out</button>
        </form>
      </header>
      <main>{children}</main>
    </>
  );
}
