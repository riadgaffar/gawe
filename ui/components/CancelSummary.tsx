import type { CancelView } from "@/lib/api-types";
import { cancelModel } from "@/lib/cancel-view";

/** M39: a cancel's outcome and what it stopped or left for each step. */
export function CancelSummary({ cancel }: { cancel: CancelView | null | undefined }) {
  const model = cancelModel(cancel);
  if (!model) return null;
  return (
    <section data-testid="cancel-summary">
      <p className="notice wait">{model.summary}</p>
      <table>
        <thead><tr><th>Step</th><th>After the cancel</th></tr></thead>
        <tbody>
          {model.steps.map((s) => (
            <tr key={s.stepId} data-state={s.state}><td>{s.stepId}</td><td>{s.label}</td></tr>
          ))}
        </tbody>
      </table>
    </section>
  );
}
