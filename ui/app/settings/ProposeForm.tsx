"use client";
import Link from "next/link";
import { useActionState } from "react";
import { proposeSettings, type ActionState } from "@/app/actions";
import { Notice } from "@/components/Notice";
import { SubmitButton } from "@/components/SubmitButton";
import type { SettingField } from "@/lib/settings-view";

export function ProposeForm({
  fields,
  initial,
}: {
  fields: SettingField[];
  initial: Record<string, string | string[]>;
}) {
  const [state, action] = useActionState<ActionState, FormData>(proposeSettings, null);
  return (
    <form action={action} className="card stack" aria-label="Propose new settings">
      <h2>Propose a change</h2>
      <p className="muted">
        Every setting is sent; change the ones you mean to. Before a security approver decides, GAWE
        re-checks the last 7 days of decisions under your values and shows them what would change.
      </p>
      {fields.map((field) => {
        const value = initial[field.name];
        if (field.kind === "choices") {
          const chosen = Array.isArray(value) ? value : [];
          return (
            <fieldset key={field.name}>
              <legend>{field.label}</legend>
              {field.choices.map((choice) => (
                <label key={choice} className="row">
                  <input type="checkbox" name={field.name} value={choice} defaultChecked={chosen.includes(choice)} />
                  {choice}
                </label>
              ))}
            </fieldset>
          );
        }
        if (field.kind === "list") {
          return (
            <label key={field.name}>
              {field.label} <span className="muted">(one per line)</span>
              <textarea name={field.name} rows={3} defaultValue={String(value ?? "")} />
            </label>
          );
        }
        if (field.kind === "number") {
          return (
            <label key={field.name}>
              {field.label}
              <input
                name={field.name}
                type="number"
                min={field.minimum ?? undefined}
                step="any"
                defaultValue={String(value ?? "")}
              />
            </label>
          );
        }
        return (
          <label key={field.name}>
            {field.label} <span className="muted">(JSON)</span>
            <textarea name={field.name} rows={2} defaultValue={String(value ?? "")} />
          </label>
        );
      })}
      <Notice state={state} />
      {state?.problems && state.problems.length > 0 && (
        <ul aria-label="Problems">
          {state.problems.map((p) => <li key={p}>{p}</li>)}
        </ul>
      )}
      {state?.link && <p><Link href={state.link}>Open the settings run</Link></p>}
      <div className="row">
        <SubmitButton formNoValidate>Propose</SubmitButton>
      </div>
    </form>
  );
}
