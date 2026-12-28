import { afterEach, beforeEach, describe, expect, it, rs } from "@rstest/core";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
} from "@testing-library/react";
import { StrictMode } from "react";

rs.mock("@/core/channels/api", () => ({
  startFeishuQRSetup: rs.fn(),
  pollFeishuQRSetup: rs.fn(),
  cancelFeishuQRSetup: rs.fn(),
}));

import { ChannelRuntimeConfigDialog } from "@/components/workspace/channels/channel-runtime-config-dialog";
import {
  cancelFeishuQRSetup,
  pollFeishuQRSetup,
  startFeishuQRSetup,
} from "@/core/channels/api";
import type {
  ChannelProvider,
  FeishuQRSetupSession,
} from "@/core/channels/types";
import { I18nProvider } from "@/core/i18n/context";

const session: FeishuQRSetupSession = {
  id: "session-1",
  status: "pending",
  qrcode_content: "https://open.feishu.cn/page/launcher?user_code=AB",
  expires_in: 600,
  poll_interval: 5,
  provider: null,
  binding: null,
  error: null,
};
const provider: ChannelProvider = {
  provider: "feishu",
  display_name: "Feishu",
  enabled: true,
  configured: false,
  connectable: false,
  personal_binding_enabled: true,
  auth_mode: "binding_code",
  setup_mode: "feishu_qr",
  connection_status: "not_connected",
  credential_fields: [
    { name: "app_id", label: "App ID", type: "text", required: true },
    {
      name: "app_secret",
      label: "App secret",
      type: "password",
      required: true,
    },
  ],
};
const saved: ChannelProvider = {
  ...provider,
  configured: true,
  connectable: true,
};

function mount(target = provider) {
  const handlers = {
    onConfigured: rs.fn(),
    onBind: rs.fn(),
    onSubmit: rs.fn(),
  };
  const view = render(
    <StrictMode>
      <QueryClientProvider client={new QueryClient()}>
        <I18nProvider initialLocale="en-US">
          <ChannelRuntimeConfigDialog
            provider={target}
            open
            submitting={false}
            initialStep={target.configured ? "edit" : "setup"}
            onOpenChange={rs.fn()}
            {...handlers}
          />
        </I18nProvider>
      </QueryClientProvider>
    </StrictMode>,
  );
  return { ...view, ...handlers };
}

const advance = (ms: number) =>
  act(async () => {
    await rs.advanceTimersByTimeAsync(ms);
  });

beforeEach(() => {
  rs.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
  rs.mocked(startFeishuQRSetup).mockResolvedValue(session);
  rs.mocked(pollFeishuQRSetup).mockResolvedValue(session);
  rs.mocked(cancelFeishuQRSetup).mockResolvedValue(undefined);
});
afterEach(() => {
  cleanup();
  rs.useRealTimers();
  rs.resetAllMocks();
});

describe("Feishu QR setup", () => {
  it("polls at the pace the server reports and then confirms the link", async () => {
    const { onConfigured, onBind } = mount();
    await advance(0);
    expect(startFeishuQRSetup).toHaveBeenCalledTimes(1);
    expect(screen.getByTitle("Feishu setup QR code")).toBeTruthy();

    rs.mocked(pollFeishuQRSetup).mockResolvedValueOnce({
      ...session,
      poll_interval: 10,
      error: "network",
    });
    await advance(4999);
    expect(pollFeishuQRSetup).not.toHaveBeenCalled();
    await advance(1);
    expect(screen.getByText(/temporarily unreachable/)).toBeTruthy();

    rs.mocked(pollFeishuQRSetup).mockResolvedValueOnce({
      ...session,
      status: "confirmed",
      provider: saved,
      binding: "connected",
    });
    await advance(9999);
    expect(pollFeishuQRSetup).toHaveBeenCalledTimes(1);
    await advance(1);
    expect(screen.getByText("Feishu is connected")).toBeTruthy();
    expect(
      screen.queryByRole("button", { name: "Link with a command" }),
    ).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Done" }));
    expect(onConfigured).toHaveBeenCalledWith(saved);
    expect(onBind).not.toHaveBeenCalled();
    // A finished session has nothing left to cancel.
    expect(cancelFeishuQRSetup).not.toHaveBeenCalled();
  });

  it("offers the binding command when the account was not linked", async () => {
    const { onBind } = mount();
    rs.mocked(pollFeishuQRSetup).mockResolvedValue({
      ...session,
      status: "confirmed",
      provider: saved,
      binding: "manual",
    });
    await advance(5000);
    fireEvent.click(
      screen.getByRole("button", { name: "Link with a command" }),
    );
    expect(onBind).toHaveBeenCalledWith(saved);
  });

  it("reports an account that belongs to another user without offering a takeover", async () => {
    mount();
    rs.mocked(pollFeishuQRSetup).mockResolvedValue({
      ...session,
      status: "confirmed",
      provider: saved,
      binding: "conflict",
    });
    await advance(5000);
    expect(
      screen.getByText(/already linked to another DeerFlow user/),
    ).toBeTruthy();
    expect(
      screen.queryByRole("button", { name: "Link with a command" }),
    ).toBeNull();
  });

  it.each([
    ["expired", null, /has expired/],
    ["failed", "denied", /declined in Feishu/],
  ] as const)(
    "stops polling after %s and starts again on request",
    async (status, error, message) => {
      mount();
      rs.mocked(pollFeishuQRSetup).mockResolvedValue({
        ...session,
        status,
        error,
      });
      await advance(5000);
      expect(screen.getByText(message)).toBeTruthy();
      await advance(60_000);
      expect(pollFeishuQRSetup).toHaveBeenCalledTimes(1);
      fireEvent.click(screen.getByRole("button", { name: "Refresh QR code" }));
      await advance(0);
      expect(startFeishuQRSetup).toHaveBeenCalledTimes(2);
      expect(screen.getByTitle("Feishu setup QR code")).toBeTruthy();
    },
  );

  it("shows why the server refused and keeps manual setup available", async () => {
    rs.mocked(startFeishuQRSetup).mockRejectedValue(
      new Error("Feishu QR setup requires a single Gateway worker."),
    );
    const { onSubmit } = mount();
    await advance(0);
    expect(screen.getByText(/single Gateway worker/)).toBeTruthy();
    fireEvent.mouseDown(
      screen.getByRole("tab", { name: "Use app credentials" }),
    );
    fireEvent.change(screen.getByLabelText("App ID"), {
      target: { value: "cli_manual" },
    });
    fireEvent.change(screen.getByLabelText("App secret"), {
      target: { value: "secret" },
    });
    fireEvent.submit(screen.getByLabelText("App ID").closest("form")!);
    expect(onSubmit).toHaveBeenCalledWith(provider, {
      app_id: "cli_manual",
      app_secret: "secret",
    });
  });

  it("cancels the session when the dialog closes, even before it started", async () => {
    let resolve!: (value: FeishuQRSetupSession) => void;
    rs.mocked(startFeishuQRSetup).mockReturnValueOnce(
      new Promise((done) => {
        resolve = done;
      }),
    );
    const early = mount();
    await advance(0);
    early.unmount();
    await act(async () => resolve(session));
    expect(cancelFeishuQRSetup).toHaveBeenCalledTimes(1);

    const late = mount();
    await advance(0);
    late.unmount();
    expect(cancelFeishuQRSetup).toHaveBeenCalledTimes(2);
    await advance(60_000);
    expect(pollFeishuQRSetup).not.toHaveBeenCalled();
  });

  it("edits credentials by default and warns before a scan replaces the bot", async () => {
    mount(saved);
    await advance(0);
    expect(startFeishuQRSetup).not.toHaveBeenCalled();
    fireEvent.mouseDown(screen.getByRole("tab", { name: "Scan QR code" }));
    await advance(0);
    expect(screen.getByText(/must link again/)).toBeTruthy();
  });

  it("keeps the plain form for a Gateway without scan setup", async () => {
    mount({ ...provider, setup_mode: undefined });
    await advance(0);
    expect(screen.queryByRole("tab")).toBeNull();
    expect(screen.getByLabelText("App ID")).toBeTruthy();
    expect(startFeishuQRSetup).not.toHaveBeenCalled();
  });
});
