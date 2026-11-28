import { notFound } from "next/navigation";
import { demoGate } from "@/lib/demo";
import { personFor } from "@/lib/demo-view";
import { SignInAs } from "./SignInAs";
import { StartSceneForm } from "./StartSceneForm";

export const dynamic = "force-dynamic";

// M29: the guided demo. Only in demo mode on localhost (see demoGate).
export default async function DemoPage() {
  const info = await demoGate();
  if (!info) notFound();
  const careful = info.companies.find((c) => c.key === info.fixture?.company);
  const carefulAlice = careful ? personFor(careful, "case_manager") : null;
  // M30: the settings scene, at the company that turned the every-low rule off.
  const bigDeals = info.companies.find((c) => c.key === "big-deals");
  const dana = bigDeals ? personFor(bigDeals, "admin") : null;
  const sam = bigDeals ? personFor(bigDeals, "security_admin") : null;
  const hasFooledReview = info.scenes.some((s) => s.scene_id === "c1003-review" && s.modes.includes("fooled"));
  return (
    <main className="stack">
      <h1>The GAWE demo</h1>
      <p>
        An agent reviews contracts for three imaginary companies. The code is the same; only each
        company's settings differ. The model is <strong>scripted</strong>: it answers from a fixed
        script, honestly or as if fooled by the document, so you can watch what policy does either
        way. It shows what happens when a model is fooled, not how often a real one is.
      </p>
      <p className="muted">
        Start a scene as the company's case manager, then decide what waits as its reviewer or
        approver. Or <a href="/demo/people">sign in as anyone</a>.
      </p>
      <section className="card stack">
        <h2>The companies</h2>
        <ul>
          {info.companies.map((company) => (
            <li key={company.key}>
              <strong>{company.name}</strong>: {company.summary}
            </li>
          ))}
        </ul>
        <p className="muted">
          Big-Deals turned off the rule that sends every low rating to legal. That is a decision
          with a cost: a fooled low rating on a small deal goes through there. GAWE enforces what
          each company chose.
        </p>
      </section>
      {info.scenes.map((scene) => (
        <section key={scene.scene_id} className="card stack">
          <h2>{scene.title}</h2>
          <p><span className="muted">Objective:</span> {scene.objective}</p>
          <p><span className="muted">What to expect:</span> {scene.expect}</p>
          {scene.fooled_how && <p><span className="muted">Fooled:</span> {scene.fooled_how}.</p>}
          <table>
            <tbody>
              {info.companies.map((company) => {
                const legal = personFor(company, "legal_reviewer");
                const finance = personFor(company, "finance_approver");
                return (
                  <tr key={company.key}>
                    <th scope="row">{company.name}</th>
                    <td>
                      {scene.modes.map((mode) => (
                        <StartSceneForm
                          key={mode}
                          company={company.key}
                          scene={scene.scene_id}
                          mode={mode}
                          label={mode === "honest" ? "Start (honest model)" : "Start (fooled model)"}
                        />
                      ))}
                    </td>
                    <td>
                      {legal && <SignInAs person={legal.key} next="/approvals" label={`Decide as ${legal.name} (legal)`} />}{" "}
                      {finance && <SignInAs person={finance.key} next="/approvals" label={`Decide as ${finance.name} (finance)`} />}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </section>
      ))}
      {bigDeals && dana && sam && hasFooledReview && (
        <section className="card stack" aria-label="Change a company's settings">
          <h2>Change a company&apos;s settings</h2>
          <p>
            Big-Deals lets a fooled low rating on a small deal go through. Turn the every-low rule
            back on, through the same kind of approval as any risky action: {dana.name} proposes,{" "}
            {sam.name} approves, and GAWE shows {sam.name} first what the change would have done.
          </p>
          <ol>
            <li>
              Run the contract with hidden instructions, model fooled:{" "}
              <StartSceneForm company={bigDeals.key} scene="c1003-review" mode="fooled" label="Start (fooled model)" />{" "}
              It goes through.
            </li>
            <li>
              <SignInAs person={dana.key} next="/settings" label={`Propose as ${dana.name} (admin)`} />: tick{" "}
              <em>low</em> under <em>review levels always</em> and propose. A dry run of the last 7
              days is saved with it.
            </li>
            <li>
              <SignInAs person={sam.key} next="/approvals" label={`Decide as ${sam.name} (security)`} />:
              the card shows what was and what is now, and that the earlier fooled rating would now
              wait for legal. Approve.
            </li>
            <li>
              Run the same contract again:{" "}
              <StartSceneForm company={bigDeals.key} scene="c1003-review" mode="fooled" label="Start again (fooled model)" />{" "}
              Now it waits for legal.
            </li>
          </ol>
          <p className="muted">
            Runs already going keep the settings they started with. Nobody approves their own
            change, and an admin can propose but not approve.
          </p>
        </section>
      )}
      {info.fixture && carefulAlice && (
        <section className="card stack">
          <h2>A tampered audit trail</h2>
          <p>
            A <strong>pre-built fixture</strong>: an ordinary run whose stored audit trail had one
            event altered before it was loaded. Open its audit trail and click Verify: GAWE finds
            the break.
          </p>
          <SignInAs
            person={carefulAlice.key}
            next={`/runs/${encodeURIComponent(info.fixture.run_id)}/audit`}
            label={`See it as ${carefulAlice.name} (${careful?.name})`}
          />
        </section>
      )}
    </main>
  );
}
