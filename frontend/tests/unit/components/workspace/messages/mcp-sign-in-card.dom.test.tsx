import { afterEach, beforeEach, describe, expect, it, rs } from "@rstest/core";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import type { ComponentProps } from "react";

const mocks = rs.hoisted(() => ({ fetch: rs.fn(), search: "" }));

rs.mock("@/core/api/fetcher", () => ({ fetch: mocks.fetch }));
rs.mock("@/core/auth/AuthProvider", () => ({
  useAuth: () => ({ user: { id: "alice" } }),
}));
rs.mock("next/navigation", () => ({
  useSearchParams: () => new URLSearchParams(mocks.search),
}));

import { MCPSignInCard } from "@/components/workspace/messages/mcp-sign-in-card";
import { I18nContext } from "@/core/i18n/context";
import { enUS } from "@/core/i18n/locales/en-US";
import {
  parseHumanInputRequest,
  type HumanInputResponse,
} from "@/core/messages/human-input";

// The payload that McpSignInMiddleware emits.
const request = parseHumanInputRequest({
  version: 1,
  kind: "human_input_request",
  source: "mcp_sign_in",
  request_id: "mcp-sign-in:call-1:abc",
  tool_call_id: "call-1",
  server_key: "logs",
  title: "Sign-in required",
  question: "Sign in to logs to continue",
  input_mode: "single_choice",
  options: [
    { id: "connected", label: "Continue", value: "I signed in." },
    { id: "skip", label: "Not now", value: "Not now." },
  ],
})!;

let status = "disconnected";
let connectStatus = 200;

function card(props: Partial<ComponentProps<typeof MCPSignInCard>> = {}) {
  return (
    <QueryClientProvider client={new QueryClient()}>
      <I18nContext.Provider
        value={{ locale: "en-US", setLocale: () => undefined, t: enUS }}
      >
        <MCPSignInCard request={request} threadId="thread-1" {...props} />
      </I18nContext.Provider>
    </QueryClientProvider>
  );
}

const submitMock = () =>
  rs.fn(async (_response: HumanInputResponse): Promise<boolean> => true);

beforeEach(() => {
  status = "disconnected";
  connectStatus = 200;
  mocks.search = "";
  mocks.fetch.mockReset();
  mocks.fetch.mockImplementation(async (url: string) =>
    url.endsWith("/connect")
      ? Response.json(
          { authorization_url: "https://login.example/authorize" },
          { status: connectStatus },
        )
      : Response.json({
          connections: [
            { server_key: "logs", display_name: "Log tools", status },
          ],
        }),
  );
});

afterEach(() => {
  cleanup();
  rs.restoreAllMocks();
  window.history.replaceState(null, "", "/");
});

describe("MCPSignInCard", () => {
  it("starts sign-in with this conversation as the return target", async () => {
    const assign = rs
      .spyOn(window.location, "assign")
      .mockImplementation(() => undefined);
    const onSubmit = submitMock();
    render(card({ onSubmit }));

    fireEvent.click(await screen.findByRole("button", { name: "Connect" }));
    await waitFor(() =>
      expect(assign).toHaveBeenCalledWith("https://login.example/authorize"),
    );
    const [url, init] = mocks.fetch.mock.calls.at(-1)!;
    expect(url).toContain("/api/mcp/user-oauth/logs/connect");
    expect(JSON.parse(init.body)).toEqual({ thread_id: "thread-1" });
    expect(onSubmit).not.toHaveBeenCalled();
  });

  it("resumes once after a successful return and clears the result", async () => {
    status = "connected";
    mocks.search = "mcp_oauth=connected&mcp_server=logs";
    window.history.replaceState(null, "", `/chat?keep=1&${mocks.search}`);
    const onSubmit = submitMock();
    const { rerender } = render(card({ disabled: true, onSubmit }));
    await screen.findByRole("button", { name: "Continue" });
    // The thread is still loading, so the request cannot be answered yet.
    expect(onSubmit).not.toHaveBeenCalled();

    rerender(card({ onSubmit }));
    await waitFor(() => expect(onSubmit).toHaveBeenCalledTimes(1));
    expect(onSubmit.mock.calls[0]![0]).toMatchObject({
      source: "mcp_sign_in",
      request_id: request.request_id,
      option_id: "connected",
    });
    expect(window.location.search).toBe("?keep=1");
  });

  it.each([
    ["another server", "mcp_oauth=connected&mcp_server=other", "connected"],
    ["no result", "", "connected"],
    ["an unsaved grant", "mcp_oauth=connected&mcp_server=logs", "disconnected"],
  ])("does not resume by itself for %s", async (_name, search, state) => {
    status = state;
    mocks.search = search;
    const onSubmit = submitMock();
    render(card({ onSubmit }));
    await screen.findByRole("button", {
      name: state === "connected" ? "Continue" : "Connect",
    });
    expect(onSubmit).not.toHaveBeenCalled();
  });

  it("lets the user continue after connecting in another tab", async () => {
    status = "connected";
    const onSubmit = submitMock();
    render(card({ onSubmit }));
    const button = await screen.findByRole("button", { name: "Continue" });
    await act(async () => {
      fireEvent.click(button);
    });
    expect(onSubmit.mock.calls[0]![0]).toMatchObject({
      option_id: "connected",
    });
  });

  it("keeps the card open with a retry after a failed sign-in", async () => {
    mocks.search = "mcp_oauth=failed&mcp_server=logs";
    const onSubmit = submitMock();
    render(card({ onSubmit }));
    await screen.findByRole("button", { name: "Retry" });
    expect(screen.getByRole("alert").textContent).toBe(
      enUS.capabilities.mcpConnections.signIn.failed,
    );
    expect(onSubmit).not.toHaveBeenCalled();
  });

  it("reports a connect request that the Gateway rejects", async () => {
    connectStatus = 502;
    render(card({ onSubmit: submitMock() }));
    fireEvent.click(await screen.findByRole("button", { name: "Connect" }));
    expect((await screen.findByRole("alert")).textContent).toBe(
      enUS.capabilities.mcpConnections.signIn.failed,
    );
    expect(screen.getByRole("button", { name: "Retry" })).not.toBeNull();
  });

  it("offers only Not now when the server cannot be connected", async () => {
    status = "unavailable";
    const onSubmit = submitMock();
    render(card({ onSubmit }));
    await screen.findByText(
      enUS.capabilities.mcpConnections.status.unavailable,
    );
    expect(screen.getAllByRole("button")).toHaveLength(1);
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Not now" }));
    });
    expect(onSubmit.mock.calls[0]![0]).toMatchObject({ option_id: "skip" });
  });

  it("shows no controls and loads nothing once answered or read-only", () => {
    const { rerender } = render(
      card({
        onSubmit: submitMock(),
        answeredResponse: {
          version: 1,
          kind: "human_input_response",
          source: "mcp_sign_in",
          request_id: request.request_id,
          response_kind: "option",
          option_id: "skip",
          value: "Not now.",
        },
      }),
    );
    expect(
      screen.getByText(enUS.capabilities.mcpConnections.signIn.answeredSkip),
    ).not.toBeNull();
    rerender(card());
    expect(screen.queryByRole("button")).toBeNull();
    expect(mocks.fetch).not.toHaveBeenCalled();
  });
});
