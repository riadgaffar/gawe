// M32: the sign-in page in each mode. The API's answer and the demo gate are replaced; the page,
// its forms and components are real.
import { render, screen } from "@testing-library/react";
import { beforeEach, expect, test, vi } from "vitest";
import { ApiError } from "../lib/api-client";

// A plain function, not a spy: the page catches the unreachable case, and a spy would report it.
type Listed = { name: string; display_name: string; signout_url?: string | null };
type Answer = () => Promise<Listed[] | null>;
let answer: Answer = async () => null;
vi.mock("@/lib/session", () => ({ authClient: () => ({ providers: () => answer() }) }));
vi.mock("@/lib/demo", () => ({ demoGate: async () => null }));
vi.mock("@/app/actions", () => ({ beginSignIn: vi.fn(), login: vi.fn() }));

const { default: LoginPage } = await import("../app/login/page");
const { default: RefusedPage } = await import("../app/login/refused/page");

async function page(params: Record<string, string> = {}) {
  render(await LoginPage({ searchParams: Promise.resolve(params) }));
}

function answers(list: Listed[] | null) {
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

test("after sign-out the page names the provider and links to its own sign-out", async () => {
  answers([
    { name: "acme", display_name: "Acme", signout_url: "https://idp.example.test/logout?client_id=ui" },
  ]);
  await page({ signed_out: "1" });
  expect(screen.getByText("You are signed out of GAWE.")).toBeVisible();
  expect(screen.getByText(/may still be signed in to/)).toHaveTextContent("Acme");
  const link = screen.getByRole("link", { name: "Sign out of Acme" });
  expect(link).toHaveAttribute("href", "https://idp.example.test/logout?client_id=ui");
  // The sign-in buttons are still there for signing in again.
  expect(screen.getByRole("button", { name: "Sign in with Acme" })).toBeInTheDocument();
});

test("a provider without a sign-out page is named, with no link", async () => {
  answers([{ name: "acme", display_name: "Acme" }]);
  await page({ signed_out: "1" });
  expect(screen.getByText(/use Acme's own sign-out/)).toBeVisible();
  expect(screen.queryByRole("link", { name: /Sign out of/ })).not.toBeInTheDocument();
});

test("the provider note shows only after sign-out or a refusal", async () => {
  answers([{ name: "acme", display_name: "Acme", signout_url: "https://idp.example.test/logout" }]);
  await page();
  expect(screen.queryByText(/may still be signed in to/)).not.toBeInTheDocument();
});

test("an ended session and a refused sign-in are explained", async () => {
  answers([{ name: "acme", display_name: "Acme" }]);
  await page({ error: "signed_out" });
  expect(screen.getByText(/Your session ended/)).toBeVisible();
});

test("a refused sign-in links to the provider's sign-out, since its session is still open", async () => {
  answers([{ name: "acme", display_name: "Acme", signout_url: "https://idp.example.test/logout?client_id=ui" }]);
  await page({ error: "refused" });
  expect(screen.getByText(/can't sign in to GAWE/)).toBeVisible();
  expect(screen.getByRole("link", { name: "Sign out of Acme" })).toHaveAttribute(
    "href",
    "https://idp.example.test/logout?client_id=ui",
  );
});

test("after the provider signed a refused person out, the page says so and offers no sign-out", async () => {
  answers([{ name: "acme", display_name: "Acme", signout_url: "https://idp.example.test/logout" }]);
  render(await RefusedPage());
  expect(screen.getByText(/can't sign in to GAWE/)).toHaveTextContent(/signed out of the sign-in provider/);
  expect(screen.queryByRole("link", { name: /Sign out of/ })).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Sign in with Acme" })).toBeInTheDocument();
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
