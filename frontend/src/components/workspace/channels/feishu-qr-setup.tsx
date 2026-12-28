"use client";

import { useQueryClient } from "@tanstack/react-query";
import {
  CheckIcon,
  CircleAlertIcon,
  LoaderCircleIcon,
  RefreshCwIcon,
} from "lucide-react";
import { QRCodeSVG } from "qrcode.react";
import { useEffect, useRef, useState } from "react";

import { Button } from "@/components/ui/button";
import {
  cancelFeishuQRSetup,
  pollFeishuQRSetup,
  startFeishuQRSetup,
} from "@/core/channels/api";
import { providerCanConnect } from "@/core/channels/provider-state";
import type {
  ChannelProvider,
  FeishuQRBinding,
  FeishuQRSetupSession,
} from "@/core/channels/types";
import { useI18n } from "@/core/i18n/hooks";

export type FeishuQRResult = {
  provider: ChannelProvider;
  binding: FeishuQRBinding;
};

/** Show a code that creates a Feishu or Lark app and links whoever scans it. */
export function FeishuQRSetup({
  replacesApp,
  onConfirmed,
}: {
  replacesApp: boolean;
  onConfirmed: (result: FeishuQRResult) => void;
}) {
  const { t } = useI18n();
  const text = t.channels.feishuQr;
  const queryClient = useQueryClient();
  const [attempt, setAttempt] = useState(0);
  const [session, setSession] = useState<FeishuQRSetupSession | null>(null);
  const [error, setError] = useState<string | null>(null);
  const onConfirmedRef = useRef(onConfirmed);
  useEffect(() => {
    onConfirmedRef.current = onConfirmed;
  }, [onConfirmed]);

  useEffect(() => {
    let stopped = false;
    let activeId: string | undefined;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const controller = new AbortController();
    setSession(null);
    setError(null);

    const cancel = (id: string) => {
      void cancelFeishuQRSetup(id).catch(() => undefined);
    };
    const fail = (reason: unknown) => {
      if (!stopped) setError(reason instanceof Error ? reason.message : "");
    };
    const receive = (result: FeishuQRSetupSession) => {
      setSession(result);
      if (result.status === "pending") {
        // The server also reports expiry, so one timer covers both.
        timer = setTimeout(
          () => void poll(result.id),
          Math.max(1, result.poll_interval) * 1000,
        );
        return;
      }
      activeId = undefined;
      if (result.status === "confirmed" && result.provider) {
        void queryClient.invalidateQueries({ queryKey: ["channelProviders"] });
        void queryClient.invalidateQueries({
          queryKey: ["channelConnections"],
        });
        onConfirmedRef.current({
          provider: result.provider,
          binding: result.binding ?? "manual",
        });
      }
    };
    const poll = async (id: string) => {
      try {
        const result = await pollFeishuQRSetup(id, controller.signal);
        if (!stopped) receive(result);
      } catch (reason) {
        fail(reason);
      }
    };

    // Defer one tick so Strict Mode's setup/cleanup probe cannot start a
    // second server session and invalidate the code the user is scanning.
    const startTimer = setTimeout(() => {
      // Let a pending start finish, so that its session can still be cancelled
      // when the dialog closes before the server returned an ID.
      startFeishuQRSetup()
        .then((result) => {
          if (stopped) {
            cancel(result.id);
            return;
          }
          activeId = result.id;
          receive(result);
        })
        .catch(fail);
    }, 0);

    return () => {
      stopped = true;
      controller.abort();
      clearTimeout(timer);
      clearTimeout(startTimer);
      if (activeId) cancel(activeId);
    };
  }, [attempt, queryClient]);

  const expired = session?.status === "expired";
  const ended = expired || session?.status === "failed" || error !== null;
  const title = ended
    ? expired
      ? text.expiredTitle
      : text.failedTitle
    : session
      ? text.waiting
      : text.loading;
  const description =
    (error === "" ? null : error) ??
    (session?.error ? text[session.error] : null) ??
    (expired ? text.expired : ended ? text.failed : text.scan);

  return (
    <div className="flex min-h-[328px] flex-col items-center gap-4">
      {/* Scanners need dark modules on white, in both themes. */}
      <div className="flex size-[232px] shrink-0 items-center justify-center overflow-hidden rounded-lg border bg-white p-3 shadow-xs">
        {ended ? (
          <div className="flex flex-col items-center gap-4 text-neutral-600">
            <CircleAlertIcon className="size-8" aria-hidden="true" />
            <Button
              type="button"
              variant="outline"
              className="bg-white text-neutral-900"
              onClick={() => setAttempt((value) => value + 1)}
            >
              <RefreshCwIcon />
              {text.retry}
            </Button>
          </div>
        ) : session ? (
          <QRCodeSVG
            value={session.qrcode_content}
            size={208}
            marginSize={4}
            level="M"
            title={text.imageTitle}
          />
        ) : (
          <LoaderCircleIcon
            className="size-6 animate-spin text-neutral-400"
            aria-hidden="true"
          />
        )}
      </div>
      <div
        role="status"
        aria-live="polite"
        className="w-full space-y-1.5 text-center"
      >
        <p className="text-sm font-medium">{title}</p>
        <p className="text-muted-foreground mx-auto max-w-[320px] text-sm leading-relaxed break-words">
          {description}
        </p>
      </div>
      {replacesApp && !ended && (
        <p className="text-muted-foreground text-center text-sm leading-relaxed">
          {text.replaceHint}
        </p>
      )}
    </div>
  );
}

/** The app is saved; say whether the account that scanned it is linked too. */
export function FeishuQRCompletion({
  result: { provider, binding },
  onDone,
  onBind,
}: {
  result: FeishuQRResult;
  onDone: () => void;
  onBind: (provider: ChannelProvider) => void;
}) {
  const { t } = useI18n();
  const text = t.channels.feishuQr;
  const linked = binding === "connected" || binding === "not_required";
  const canBind = binding === "manual" && providerCanConnect(provider);
  return (
    <div className="flex min-h-[328px] flex-col gap-5">
      <div
        role="status"
        className="flex flex-1 flex-col items-center justify-center gap-3 text-center"
      >
        <div className="bg-secondary rounded-full p-4">
          {linked ? (
            <CheckIcon className="size-8" aria-hidden="true" />
          ) : (
            <CircleAlertIcon className="size-8" aria-hidden="true" />
          )}
        </div>
        <p className="font-medium">
          {linked ? text.connectedTitle : text.savedTitle}
        </p>
        <p className="text-muted-foreground text-sm leading-relaxed">
          {text.binding[binding]}
        </p>
      </div>
      {canBind && (
        <Button type="button" onClick={() => onBind(provider)}>
          {text.bind}
        </Button>
      )}
      <Button
        type="button"
        variant={canBind ? "outline" : "default"}
        onClick={onDone}
      >
        {canBind ? t.common.close : text.done}
      </Button>
    </div>
  );
}
