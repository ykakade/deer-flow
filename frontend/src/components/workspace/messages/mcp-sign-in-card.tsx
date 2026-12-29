"use client";

import { useMutation, useQuery } from "@tanstack/react-query";
import { CheckCircle2Icon, KeyRoundIcon, Loader2Icon } from "lucide-react";
import { useSearchParams } from "next/navigation";
import { useCallback, useEffect, useId, useRef, useState } from "react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { useAuth } from "@/core/auth/AuthProvider";
import { useI18n } from "@/core/i18n/hooks";
import {
  buildMCPSignInResponse,
  clearMCPSignInResult,
  readMCPSignInResult,
  type MCPSignInOptionId,
} from "@/core/mcp/sign-in";
import {
  changeMCPUserConnection,
  loadMCPUserConnections,
  mcpUserConnectionsQueryKey,
} from "@/core/mcp/user-oauth";
import type {
  HumanInputRequest,
  HumanInputResponse,
} from "@/core/messages/human-input";

import type { HumanInputSubmitResult } from "./human-input-card";

/**
 * The card for a `human_input_request` with source `mcp_sign_in`.
 *
 * The connection state comes from the Gateway, so a reload or another tab shows
 * the same result. Returning from the identity provider answers the request
 * once; in every other case the user chooses Continue.
 */
export function MCPSignInCard({
  request,
  disabled = false,
  pending = false,
  answeredResponse = null,
  threadId,
  onSubmit,
}: {
  request: HumanInputRequest;
  disabled?: boolean;
  pending?: boolean;
  answeredResponse?: HumanInputResponse | null;
  threadId?: string;
  onSubmit?: (
    response: HumanInputResponse,
  ) => HumanInputSubmitResult | Promise<HumanInputSubmitResult>;
}) {
  const { t } = useI18n();
  const copy = t.capabilities.mcpConnections;
  const labels = copy.signIn;
  const titleId = useId();
  const { user } = useAuth();
  const params = useSearchParams();
  const serverKey = request.server_key ?? "";
  const answered = Boolean(answeredResponse);
  const readOnly = !onSubmit;
  const closed = disabled || pending || answered || readOnly;

  const connections = useQuery({
    queryKey: mcpUserConnectionsQueryKey(user?.id ?? ""),
    queryFn: ({ signal }) => loadMCPUserConnections(signal),
    enabled: Boolean(user) && !answered && !readOnly,
    retry: false,
    // The user can sign in from another tab or from Capability Center.
    refetchOnWindowFocus: "always",
  });
  const connection = connections.data?.find(
    (item) => item.server_key === serverKey,
  );
  const status = connection?.status;
  const connected = status === "connected";
  const canConnect =
    status === "disconnected" || status === "reconnect_required";

  const connect = useMutation({
    mutationFn: () => changeMCPUserConnection(serverKey, "connect", threadId),
    retry: false,
    onSuccess: (authorizationUrl) => {
      if (authorizationUrl) window.location.assign(authorizationUrl);
    },
  });

  const [submitting, setSubmitting] = useState(false);
  const submittingRef = useRef(false);
  const answer = useCallback(
    async (id: MCPSignInOptionId) => {
      if (closed || submittingRef.current || !onSubmit) return;
      submittingRef.current = true;
      setSubmitting(true);
      try {
        await onSubmit(buildMCPSignInResponse(request, id));
      } finally {
        submittingRef.current = false;
        setSubmitting(false);
      }
    },
    [closed, onSubmit, request],
  );

  const result = readMCPSignInResult(params, serverKey);
  useEffect(() => {
    if (result !== "connected" || !connected || closed) return;
    // Clear first: the list is virtualized and can remount this card.
    clearMCPSignInResult();
    void answer("connected");
  }, [answer, closed, connected, result]);

  const failed = connect.isError || (result === "failed" && !connected);
  const busy = pending || submitting;
  const note = connections.isError
    ? copy.loadFailed
    : failed
      ? labels.failed
      : connected
        ? copy.status.connected
        : canConnect
          ? labels.instructions
          : connections.isSuccess
            ? copy.status.unavailable
            : t.common.loading;
  const answeredLabel = answeredResponse
    ? answeredResponse.response_kind !== "option"
      ? t.humanInput.answeredValue(answeredResponse.value)
      : answeredResponse.option_id === "skip"
        ? labels.answeredSkip
        : copy.status.connected
    : null;
  const statusLabel = answered
    ? t.humanInput.answered
    : busy
      ? t.humanInput.pending
      : readOnly
        ? t.humanInput.readOnly
        : null;

  return (
    <section
      aria-labelledby={titleId}
      className="border-border bg-card/70 text-card-foreground rounded-lg border p-4 shadow-xs"
      data-testid="mcp-sign-in-card"
    >
      <div className="flex items-start gap-3">
        <div className="bg-primary/10 text-primary mt-0.5 flex size-8 shrink-0 items-center justify-center rounded-md">
          <KeyRoundIcon className="size-4" />
        </div>
        <div className="min-w-0 flex-1 space-y-3">
          <div className="flex flex-wrap items-start justify-between gap-2">
            <h2
              className="min-w-0 text-sm leading-5 font-medium [overflow-wrap:anywhere]"
              id={titleId}
            >
              {labels.title(connection?.display_name ?? serverKey)}
            </h2>
            {statusLabel ? (
              <Badge
                className="h-6 gap-1.5 rounded-md px-2"
                variant={answered ? "outline" : "secondary"}
              >
                {answered ? (
                  <CheckCircle2Icon className="size-3" />
                ) : busy ? (
                  <Loader2Icon className="size-3 animate-spin" />
                ) : null}
                {statusLabel}
              </Badge>
            ) : null}
          </div>
          {answeredLabel ? (
            <p className="text-muted-foreground text-sm">{answeredLabel}</p>
          ) : readOnly ? null : (
            <>
              <p
                className={
                  failed || connections.isError
                    ? "text-destructive text-sm"
                    : "text-muted-foreground text-sm"
                }
                role={failed || connections.isError ? "alert" : "status"}
              >
                {note}
              </p>
              <div className="flex flex-wrap items-center justify-end gap-2">
                <Button
                  disabled={closed || submitting || connect.isPending}
                  type="button"
                  variant="ghost"
                  onClick={() => void answer("skip")}
                >
                  {labels.notNow}
                </Button>
                {connected ? (
                  <Button
                    disabled={closed || submitting}
                    type="button"
                    onClick={() => void answer("connected")}
                  >
                    {labels.continue}
                  </Button>
                ) : connections.isError ? (
                  <Button
                    disabled={closed || connections.isFetching}
                    type="button"
                    onClick={() => void connections.refetch()}
                  >
                    {labels.retry}
                  </Button>
                ) : canConnect ? (
                  <Button
                    // Stay disabled after success, while the browser navigates.
                    disabled={
                      closed ||
                      submitting ||
                      connect.isPending ||
                      connect.isSuccess
                    }
                    type="button"
                    onClick={() => connect.mutate()}
                  >
                    {connect.isPending ? (
                      <Loader2Icon className="size-4 animate-spin" />
                    ) : null}
                    {failed
                      ? labels.retry
                      : status === "reconnect_required"
                        ? copy.reconnect
                        : t.capabilities.connect}
                  </Button>
                ) : null}
              </div>
            </>
          )}
        </div>
      </div>
    </section>
  );
}
