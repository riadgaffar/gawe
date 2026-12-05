// M32: the run page's live stream when the session ends. EventSource and the router are
// replaced; the component is real.
import { act, render } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

const refresh = vi.fn();
vi.mock("next/navigation", () => ({ useRouter: () => ({ refresh }) }));

class FakeSource {
  static CLOSED = 2;
  static last: FakeSource;
  readyState = 1;
  closed = false;
  listeners: Record<string, ((event: MessageEvent<string>) => void)[]> = {};
  constructor(readonly url: string) {
    FakeSource.last = this;
  }
  addEventListener(name: string, fn: (event: MessageEvent<string>) => void) {
    (this.listeners[name] ??= []).push(fn);
  }
  close() {
    this.closed = true;
    this.readyState = FakeSource.CLOSED;
  }
  emit(name: string, data = "") {
    for (const fn of this.listeners[name] ?? []) fn(new MessageEvent(name, { data }));
  }
}

const assign = vi.fn();
const original = window.location;

beforeEach(() => {
  vi.useFakeTimers();
  vi.stubGlobal("EventSource", FakeSource);
  Object.defineProperty(window, "location", { value: { ...original, assign }, configurable: true });
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
  Object.defineProperty(window, "location", { value: original, configurable: true });
});

const { LiveRefresh } = await import("../app/runs/[id]/LiveRefresh");

test("a signed_out end sends the person to sign in", () => {
  render(<LiveRefresh runId="r1" finished={false} />);
  act(() => FakeSource.last.emit("end", '{"status": "signed_out"}'));
  expect(FakeSource.last.closed).toBe(true);
  expect(assign).toHaveBeenCalledWith("/login?error=signed_out");
  act(() => vi.runAllTimers());
  expect(refresh).not.toHaveBeenCalled();
});

test("an audit event refreshes the page, so a decision shows without a reload", () => {
  // M34 (D7a): approval.decided and approval.closed reach the page as plain audit events.
  render(<LiveRefresh runId="r1" finished={false} />);
  act(() => FakeSource.last.emit("audit", '{"seq": 9, "type": "approval.decided"}'));
  act(() => vi.runAllTimers());
  expect(refresh).toHaveBeenCalledTimes(1);
  expect(FakeSource.last.closed).toBe(false);
});

test("a run's own end refreshes the page as before", () => {
  render(<LiveRefresh runId="r1" finished={false} />);
  act(() => FakeSource.last.emit("end", '{"status": "completed"}'));
  act(() => vi.runAllTimers());
  expect(refresh).toHaveBeenCalledTimes(1);
  expect(assign).not.toHaveBeenCalled();
});

test("a stream the browser gave up on (a 401 at reconnect) refreshes the page", () => {
  render(<LiveRefresh runId="r1" finished={false} />);
  act(() => FakeSource.last.emit("error")); // still reconnecting: nothing yet
  act(() => vi.runAllTimers());
  expect(refresh).not.toHaveBeenCalled();
  FakeSource.last.readyState = FakeSource.CLOSED;
  act(() => FakeSource.last.emit("error"));
  act(() => vi.runAllTimers());
  expect(refresh).toHaveBeenCalledTimes(1); // the page then sends an ended session to sign in
});
