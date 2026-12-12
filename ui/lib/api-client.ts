// Typed client for the GAWE API. Used only on the server (pages, server actions, route
// handlers): the token comes from the httpOnly cookie and never reaches browser JavaScript.
import type {
  ApprovalView,
  AuditEventView,
  AuditVerificationView,
  DecisionInput,
  HandoffInput,
  HandoffView,
  MeView,
  MemberView,
  PeopleChangeInput,
  PeopleChangeView,
  PeopleProposalView,
  PersonView,
  ProfileInputs,
  ProposalView,
  ReviewItemView,
  SettingsView,
  RunView,
  StartRunInput,
  Verdict,
  UndoView,
} from "./api-types";

export type ErrorDetail = { field?: string; problem?: string; loc?: string[]; msg?: string };

export class ApiError extends Error {
  readonly status: number;
  readonly code: string;
  // Where and why a request was refused (a settings proposal's failing fields); never values.
  readonly details: ErrorDetail[];
  // A refused sign-in only: the provider's sign-out address for that person, when it opted in.
  readonly signoutUrl: string | null;
  constructor(
    status: number,
    code: string,
    message: string,
    details: ErrorDetail[] = [],
    signoutUrl: string | null = null,
  ) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
    this.details = details;
    this.signoutUrl = signoutUrl;
  }
}

export type FetchLike = (url: string, init?: RequestInit) => Promise<Response>;

export type Client = ReturnType<typeof createClient>;

export function createClient(options: { baseUrl: string; token: string; fetchImpl?: FetchLike }) {
  const base = options.baseUrl.replace(/\/+$/, "");
  const doFetch: FetchLike = options.fetchImpl ?? ((url, init) => fetch(url, init));

  async function call<T>(method: string, path: string, body?: unknown): Promise<T> {
    let response: Response;
    try {
      response = await doFetch(base + path, {
        method,
        cache: "no-store",
        headers: {
          Authorization: `Bearer ${options.token}`,
          ...(body === undefined ? {} : { "Content-Type": "application/json" }),
        },
        body: body === undefined ? undefined : JSON.stringify(body),
      });
    } catch {
      throw new ApiError(0, "unreachable", "Cannot reach the GAWE API. Is `make api` running?");
    }
    if (!response.ok) throw await toError(response);
    return (await response.json()) as T;
  }

  const enc = encodeURIComponent;
  return {
    me: () => call<MeView>("GET", "/v1/me"),
    // M36: at most 100 ids a call; lib/people.ts splits longer lists.
    people: (ids: string[]) =>
      call<PersonView[]>("GET", `/v1/people?${ids.map((id) => `id=${enc(id)}`).join("&")}`),
    profiles: () => call<string[]>("GET", "/v1/profiles"),
    profileInputs: () => call<ProfileInputs>("GET", "/v1/profile-inputs"),
    listRuns: (limit = 50) => call<RunView[]>("GET", `/v1/runs?limit=${limit}`),
    getRun: (id: string) => call<RunView>("GET", `/v1/runs/${enc(id)}`),
    undoView: (runId: string, stepId: string) =>
      call<UndoView>("GET", `/v1/runs/${enc(runId)}/steps/${enc(stepId)}/undo`),
    requestUndo: (runId: string, stepId: string) =>
      call<RunView>("POST", `/v1/runs/${enc(runId)}/steps/${enc(stepId)}/undo`, {}),
    startRun: (input: StartRunInput) => call<RunView>("POST", "/v1/runs", input),
    cancelRun: (id: string) => call<RunView>("POST", `/v1/runs/${enc(id)}/cancel`, {}),
    resumeRun: (id: string) => call<RunView>("POST", `/v1/runs/${enc(id)}/resume`, {}),
    audit: (id: string) => call<AuditEventView[]>("GET", `/v1/runs/${enc(id)}/audit`),
    verifyAudit: (id: string) =>
      call<AuditVerificationView>("GET", `/v1/runs/${enc(id)}/audit/verify`),
    inbox: () => call<ApprovalView[]>("GET", "/v1/approvals"),
    decide: (approvalId: string, input: DecisionInput) =>
      call<ApprovalView>("POST", `/v1/approvals/${enc(approvalId)}/decision`, input),
    handoffs: () => call<HandoffView[]>("GET", "/v1/handoffs"),
    markHandoff: (runId: string, stepId: string, input: HandoffInput) =>
      call<HandoffView>("POST", `/v1/handoffs/${enc(runId)}/${enc(stepId)}`, input),
    reviewItems: () => call<ReviewItemView[]>("GET", "/v1/review-items"),
    reviewVerdict: (itemId: string, verdict: Verdict) =>
      call<ReviewItemView>("POST", `/v1/review-items/${enc(itemId)}/verdict`, { verdict }),
    settings: () => call<SettingsView>("GET", "/v1/settings"),
    proposeSettings: (app: string, settings: Record<string, unknown>) =>
      call<ProposalView>("POST", "/v1/settings/proposals", { app, settings }),
    proposal: (version: number) =>
      call<ProposalView>("GET", `/v1/settings/proposals/${enc(String(version))}`),
    // M33: people in OIDC mode. In token mode every one of these answers 404 people_need_oidc.
    members: () => call<MemberView[]>("GET", "/v1/people/members"),
    peopleChanges: (limit = 50) =>
      call<PeopleChangeView[]>("GET", `/v1/people/changes?limit=${limit}`),
    proposePeople: (input: PeopleChangeInput) =>
      call<PeopleProposalView>("POST", "/v1/people/changes", input),
  };
}

/** M32: the sign-in calls, which need no token (signOut sends the one it ends). */
export type SignInStart = { authorization_url: string; state: string; expires_at: string };
export type ProviderView = { name: string; display_name: string; signout_url?: string | null };
export type SignInFinish = { session_token: string; expires_at: string };

export function createAuthClient(options: { baseUrl: string; fetchImpl?: FetchLike }) {
  const base = options.baseUrl.replace(/\/+$/, "");
  const doFetch: FetchLike = options.fetchImpl ?? ((url, init) => fetch(url, init));

  async function send(method: string, path: string, body?: unknown, token?: string): Promise<Response> {
    try {
      return await doFetch(base + path, {
        method,
        cache: "no-store",
        headers: {
          ...(token ? { Authorization: `Bearer ${token}` } : {}),
          ...(body === undefined ? {} : { "Content-Type": "application/json" }),
        },
        body: body === undefined ? undefined : JSON.stringify(body),
      });
    } catch {
      throw new ApiError(0, "unreachable", "Cannot reach the GAWE API. Is `make api` running?");
    }
  }

  async function json<T>(method: string, path: string, body?: unknown): Promise<T> {
    const response = await send(method, path, body);
    if (!response.ok) throw await toError(response);
    return (await response.json()) as T;
  }

  return {
    /** The providers to sign in with, or null when the API runs in token mode (404). */
    providers: async (): Promise<ProviderView[] | null> => {
      const response = await send("GET", "/v1/auth/providers");
      if (response.status === 404) return null;
      if (!response.ok) throw await toError(response);
      return (await response.json()) as ProviderView[];
    },
    start: (provider: string) => json<SignInStart>("POST", "/v1/auth/oidc/start", { provider }),
    finish: (input: { provider: string; code: string; state: string; iss?: string }) =>
      json<SignInFinish>("POST", "/v1/auth/oidc/finish", input),
    /** Ends the GAWE session behind `token`. Token mode has no such route; that's fine. */
    signOut: async (token: string): Promise<void> => {
      const response = await send("POST", "/v1/auth/signout", undefined, token);
      if (!response.ok && response.status !== 404) throw await toError(response);
    },
  };
}

async function toError(response: Response): Promise<ApiError> {
  let code = "error";
  let message = `The API answered ${response.status}.`;
  let details: ErrorDetail[] = [];
  let signoutUrl: string | null = null;
  try {
    const data = (await response.json()) as {
      error?: { code?: string; message?: string; details?: ErrorDetail[]; signout_url?: unknown };
    };
    if (data.error?.code) code = data.error.code;
    if (data.error?.message) message = data.error.message;
    if (Array.isArray(data.error?.details)) details = data.error.details;
    if (typeof data.error?.signout_url === "string") signoutUrl = data.error.signout_url;
  } catch {
    // not JSON: keep the generic message
  }
  return new ApiError(response.status, code, message, details, signoutUrl);
}
