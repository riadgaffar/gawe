import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { StartRunForm } from "../app/runs/StartRunForm";
import { SourceDocument } from "../components/SourceDocument";
import { startRun } from "../app/actions";
import { requireSession } from "../lib/session";
import { REF, RUN } from "./document-fixtures";

vi.mock("@/app/actions", () => ({ startRun: vi.fn(), logout: vi.fn(), cancelRun: vi.fn(), resumeRun: vi.fn(), requestUndo: vi.fn() }));
vi.mock("@/lib/session", () => ({ requireSession: vi.fn() }));
vi.mock("next/navigation", () => ({ useRouter: () => ({ refresh: vi.fn() }), notFound: vi.fn() }));

beforeEach(() => {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue({ ok: true, json: async () => [] }));
  vi.mocked(startRun).mockResolvedValue(null);
});
afterEach(() => vi.unstubAllGlobals());

test("a sourced contract has only an id field and submits no document", async () => {
  const user = userEvent.setup();
  const { container } = render(<StartRunForm profiles={["contract_review"]} inputModes={{ contract_review: "source" }} />);
  await user.type(screen.getByLabelText(/Objective/), "Review C-1001");
  await user.type(screen.getByLabelText(/Contract id/), "C-1001");
  expect(container.querySelector('[name="document"]')).toBeNull();
  expect(container.querySelector('[type="file"]')).toBeNull();
  await user.click(screen.getByRole("button", { name: "Start run" }));
  await waitFor(() => expect(startRun).toHaveBeenCalled());
  const form = vi.mocked(startRun).mock.calls.at(-1)![1];
  expect(form.get("source_id")).toBe("C-1001");
  expect(form.has("document")).toBe(false);
  expect(form.has("file")).toBe(false);
});

test("upload mode keeps text and file inputs; ticket mode hides them", async () => {
  const { container, rerender } = render(<StartRunForm profiles={["contract_review"]} inputModes={{ contract_review: "upload" }} />);
  expect(container.querySelector('[name="document"]')).not.toBeNull();
  expect(container.querySelector('[type="file"]')).not.toBeNull();
  expect(container.querySelector('[name="source_id"]')).toBeNull();
  rerender(<StartRunForm key="ticket" profiles={["it_access"]} inputModes={{ it_access: "source" }} />);
  expect(screen.getByLabelText(/Ticket id/)).toBeVisible();
  expect(container.querySelector('[type="file"]')).toBeNull();
});

test("switching profile removes old input values", async () => {
  const user = userEvent.setup();
  const { container } = render(<StartRunForm profiles={["contract_review", "it_access"]} inputModes={{ contract_review: "upload", it_access: "source" }} />);
  await user.type(screen.getByLabelText("Document (text or Markdown)"), "PRIVATE_OLD_TEXT");
  await user.clear(screen.getByLabelText("Profile"));
  await user.type(screen.getByLabelText("Profile"), "it_access");
  expect(container.querySelector('[name="document"]')).toBeNull();
  expect(screen.getByLabelText(/Ticket id/)).toHaveValue("");
  expect(container.textContent).not.toContain("PRIVATE_OLD_TEXT");
});

test("a source sample selects its id without fetching its text", async () => {
  const user = userEvent.setup();
  const fetcher = vi.fn().mockResolvedValue({ ok: true, json: async () => [{ file: "C-1001.md", profile: "contract_review", objective: "Review", title: "Sample C-1001", source_id: "C-1001" }] });
  vi.stubGlobal("fetch", fetcher);
  render(<StartRunForm profiles={["contract_review"]} inputModes={{ contract_review: "source" }} />);
  await screen.findByRole("option", { name: "Sample C-1001" });
  await user.selectOptions(screen.getByLabelText("Use a synthetic sample"), "C-1001.md");
  expect(screen.getByLabelText(/Contract id/)).toHaveValue("C-1001");
  expect(fetcher).toHaveBeenCalledTimes(1);
});

test("the source card shows reference and marks, never extra text or filenames", () => {
  const { container, rerender } = render(<SourceDocument reference={{ ...REF, text: "PRIVATE_TEXT", file_name: "PRIVATE_NAME" } as typeof REF} />);
  expect(screen.getByRole("region", { name: "Source document" })).toBeVisible();
  for (const value of ["doc-1", "v2", REF.sha256, "1,234 bytes"]) expect(screen.getByText(value)).toBeVisible();
  expect(screen.getByText(/12 characters.*approximate/)).toBeVisible();
  expect(screen.getByText(/Tracked changes were present/)).toBeVisible();
  expect(container.innerHTML).not.toContain("PRIVATE");
  rerender(<SourceDocument reference={{ ...REF, hidden_exact: true, hidden_chars: 0, tracked_changes: false }} />);
  expect(screen.queryByText(/approximate/)).toBeNull();
  expect(screen.queryByText(/Tracked changes/)).toBeNull();
  rerender(<SourceDocument reference={null} />);
  expect(container).toBeEmptyDOMElement();
});

test("the actual run page shows contract identity and the document card", async () => {
  vi.mocked(requireSession).mockResolvedValue({ client: { getRun: vi.fn().mockResolvedValue({ ...RUN, document: "PRIVATE_BODY" }), people: vi.fn().mockResolvedValue([]) }, me: { user_id: "alice", roles: [] } } as never);
  const { default: RunPage } = await import("../app/runs/[id]/page");
  const { container } = render(await RunPage({ params: Promise.resolve({ id: "r1" }) }));
  expect(screen.getByText(/contract C-1001/)).toBeVisible();
  expect(screen.queryByText(/ticket C-1001/)).toBeNull();
  expect(screen.getByRole("region", { name: "Source document" })).toBeVisible();
  expect(container.innerHTML).not.toContain("PRIVATE_BODY");
});

test("the actual Runs page passes server input mode to the start form", async () => {
  vi.mocked(requireSession).mockResolvedValue({ client: { listRuns: vi.fn().mockResolvedValue([]), profiles: vi.fn().mockResolvedValue(["contract_review"]), profileInputs: vi.fn().mockResolvedValue({ contract_review: "source" }), people: vi.fn().mockResolvedValue([]) }, me: { user_id: "alice", roles: [] } } as never);
  const { default: RunsPage } = await import("../app/runs/page");
  const { container } = render(await RunsPage());
  expect(screen.getByLabelText(/Contract id/)).toBeVisible();
  expect(container.querySelector('[type="file"]')).toBeNull();
});

test("an old API can use the upload form, but an input-metadata outage is not guessed away", async () => {
  const { ApiError } = await import("../lib/api-client");
  const metadata = vi.fn().mockRejectedValue(new ApiError(404, "not_found", "old API"));
  vi.mocked(requireSession).mockResolvedValue({ client: { listRuns: vi.fn().mockResolvedValue([]), profiles: vi.fn().mockResolvedValue(["contract_review"]), profileInputs: metadata, people: vi.fn().mockResolvedValue([]) }, me: { user_id: "alice", roles: [] } } as never);
  const { default: RunsPage } = await import("../app/runs/page");
  render(await RunsPage());
  expect(screen.getByLabelText("Document (text or Markdown)")).toBeVisible();
  metadata.mockRejectedValue(new ApiError(0, "unreachable", "API unavailable"));
  await expect(RunsPage()).rejects.toThrow("API unavailable");
});
