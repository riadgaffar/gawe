import type { PeopleChange } from "@/lib/api-types";
import type { People } from "@/lib/people";
import { personLabel } from "@/lib/person-label";
import { cardHeadline, roleRows } from "@/lib/people-view";

/** M33: what a people approval changes, before the decision: the person (with the email or id
 * beside any name), their roles before and after, and who proposed it. */
export function PeopleChangeCard({ change, people }: { change: PeopleChange; people: People }) {
  const rows = roleRows(change);
  return (
    <section className="stack" aria-label="People change">
      <p className="notice wait">{cardHeadline(change)}</p>
      {rows.length > 0 && (
        <table>
          <thead>
            <tr>
              <th>Role</th>
              <th>Before</th>
              <th>After</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((row) => {
              const changed = row.before !== row.after;
              return (
                <tr key={row.role} className={changed ? "changed" : undefined}>
                  <th scope="row">
                    {row.role}
                    {changed ? (row.after ? " (added)" : " (removed)") : ""}
                  </th>
                  <td>{row.before ? "yes" : "no"}</td>
                  <td>{row.after ? "yes" : "no"}</td>
                </tr>
              );
            })}
          </tbody>
        </table>
      )}
      <p className="muted">
        Proposed by {change.proposed_by ? personLabel(change.proposed_by, people, "line").text : "(unknown)"}.
        If the person changes before this applies, it is refused and nothing changes.
      </p>
    </section>
  );
}
