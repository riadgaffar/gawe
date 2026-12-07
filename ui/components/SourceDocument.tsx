import type { DocumentRefView } from "@/lib/api-types";
import { referenceRows } from "@/lib/document-view";

export function SourceDocument({ reference }: { reference?: DocumentRefView | null }) {
  if (!reference) return null;
  return <section className="card stack" aria-label="Source document">
    <h2>Document read</h2>
    <dl>{referenceRows(reference).map(([label, value]) => <div key={label}>
      <dt>{label}</dt><dd><code style={{ overflowWrap: "anywhere" }}>{value}</code></dd>
    </div>)}</dl>
    <p className={reference.hidden_chars > 0 ? "notice wait" : "muted"}>
      Hidden text detected: {reference.hidden_chars.toLocaleString("en-US")} characters
      {reference.hidden_exact ? "." : " (approximate count)."}
    </p>
    {reference.tracked_changes && <p className="notice wait">
      Tracked changes were present. Insertions were included and deletions omitted when reading.
    </p>}
  </section>;
}
