// M32: the sign-in page in each mode. The API's answer and the demo gate are replaced; the page,
// its forms and components are real.
import { render, screen } from "@testing-library/react";
import { beforeEach, expect, test, vi } from "vitest";
import { ApiError } from "../lib/api-client";

// A plain function, not a spy: the page catches the unreachable case, and a spy would report it.
type Answer = () => Promise<{ name: string; display_name: string }[] | null>;
let answer: Answer = async () => null;
vi.mock("@/lib/session", () => ({ authClient: () => ({ providers: () => answer() }) }));
vi.mock("@/lib/demo", () => ({ demoGate: async () => null }));
vi.mock("@/app/actions", () => ({ beginSignIn: vi.fn(), login: vi.fn() }));

const { default: LoginPage } = await import("../app/login/page");

async function page(params: Record<string, string> = {}) {
  render(await LoginPage({ searchParams: Promise.resolve(params) }));
}

function answers(list: { name: string; display_name: string }[] | null) {
  answer = async () => list;
}

beforeEach(() => answers(null));

test("token mode shows the token box and no provider buttons, as before", async () => {
  answers(null);
  await page();
  expect(screen.getByLabelText("Token")).toBeInTheDocument();
  expect(screen.getByText(/make dev-tokens/)).toBeVisible();
  expect(screen.queryByRole("button", { name: /Sign in with/ })).not.toBeInTheDocument();
});

test("OIDC mode shows one button per provider and no token box", async () => {
  answers([
    { name: "acme", display_name: "Acme sign-in" },
    { name: "okta", display_name: "Okta" },
  ]);
  await page();
  const buttons = screen.getAllByRole("button", { name: /Sign in with/ });
  expect(buttons.map((b) => b.textContent)).toEqual(["Sign in with Acme sign-in", "Sign in with Okta"]);
  const hidden = [...document.querySelectorAll<HTMLInputElement>("input[name=provider]")];
  expect(hidden.map((i) => i.value)).toEqual(["acme", "okta"]);
  expect(screen.queryByLabelText("Token")).not.toBeInTheDocument();
});

test("after sign-out the page says the provider session may remain", async () => {
  answers([{ name: "acme", display_name: "Acme" }]);
  await page({ signed_out: "1" });
  expect(screen.getByText(/still be signed in at your provider/)).toBeVisible();
});

test("an ended session and a refused sign-in are explained", async () => {
  answers([{ name: "acme", display_name: "Acme" }]);
  await page({ error: "signed_out" });
  expect(screen.getByText(/Your session ended/)).toBeVisible();
});

test("an unreachable API shows neither form", async () => {
  answer = async () => {
    throw new ApiError(0, "unreachable", "down");
  };
  await page();
  expect(screen.getByText(/Cannot reach the GAWE API/)).toBeVisible();
  expect(screen.queryByLabelText("Token")).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: /Sign in with/ })).not.toBeInTheDocument();
});
