import { beforeEach, expect, test, vi } from "vitest";
import { ApiError } from "../lib/api-client";
import { requireSession } from "../lib/session";
import { startRun } from "../app/actions";

vi.mock("@/lib/session", () => ({ requireSession: vi.fn() }));
vi.mock("next/navigation", () => ({ redirect: vi.fn() }));
vi.mock("next/cache", () => ({ revalidatePath: vi.fn() }));
const call = vi.fn();
beforeEach(() => {
  call.mockReset();
  vi.mocked(requireSession).mockResolvedValue({ client: { startRun: call } } as never);
});
function form() {
  const f = new FormData();
  f.set("objective", "Review"); f.set("profile", "contract_review"); f.set("source_id", "C-1001");
  return f;
}
test("a source start sends the id and no document", async () => {
  call.mockResolvedValue({ run_id: "r1" });
  await startRun(null, form());
  expect(call).toHaveBeenCalledWith({ objective: "Review", profile: "contract_review", source_id: "C-1001", document: undefined });
});
test("a refusal becomes a fixed message instead of backend prose", async () => {
  call.mockRejectedValue(new ApiError(422, "bad_request", "source record unavailable: document_ambiguous"));
  expect((await startRun(null, form()))?.error).toMatch(/Several files.*Choose/);
  call.mockRejectedValue(new ApiError(422, "bad_request", "source record unavailable: PRIVATE_FILE"));
  expect((await startRun(null, form()))?.error).not.toContain("PRIVATE_FILE");
});
test("busy starts get a fixed retry message", async () => {
  call.mockRejectedValue(new ApiError(429, "too_many_requests", "documents are being read; try again shortly"));
  expect((await startRun(null, form()))?.error).toMatch(/Try again in a few seconds/);
});
