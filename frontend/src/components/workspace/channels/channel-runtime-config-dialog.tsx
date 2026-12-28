"use client";

import {
  KeyRoundIcon,
  LoaderCircleIcon,
  QrCodeIcon,
  ShieldCheckIcon,
} from "lucide-react";
import {
  type CSSProperties,
  type FormEvent,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";

import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import {
  channelProviderName,
  providerUsesFeishuQr,
  providerUsesWechatQr,
} from "@/core/channels/provider-state";
import type {
  ChannelProvider,
  ChannelRuntimeConfigValues,
} from "@/core/channels/types";
import { useI18n } from "@/core/i18n/hooks";
import { cn } from "@/lib/utils";

import { ChannelProviderIcon } from "./channel-provider-icon";
import {
  FeishuQRCompletion,
  FeishuQRSetup,
  type FeishuQRResult,
} from "./feishu-qr-setup";
import {
  WechatQRCompletion,
  type PendingWechatBinding,
} from "./wechat-qr-completion";
import { WechatQRLogin } from "./wechat-qr-login";

type ChannelRuntimeConfigDialogProps = {
  onConfigured?: (provider: ChannelProvider) => void;
  /** Link an account with a `/connect` code after a scan could not. */
  onBind?: (provider: ChannelProvider) => void;
  provider: ChannelProvider | null;
  open: boolean;
  submitting: boolean;
  initialStep?: "setup" | "binding" | "edit";
  onOpenChange: (open: boolean) => void;
  onSubmit: (
    provider: ChannelProvider,
    values: ChannelRuntimeConfigValues,
  ) => void | Promise<ChannelProvider | void>;
};

type SecretInputStyle = CSSProperties & { WebkitTextSecurity?: "disc" };
const SECRET_INPUT_STYLE: SecretInputStyle = { WebkitTextSecurity: "disc" };

export function ChannelRuntimeConfigDialog({
  provider,
  open,
  submitting,
  onOpenChange,
  onSubmit,
  onConfigured,
  onBind,
  initialStep = "setup",
}: ChannelRuntimeConfigDialogProps) {
  const { t } = useI18n();
  const submissionGeneration = useRef(0);
  const [step, setStep] = useState<"setup" | null>(null);
  const [configuredProvider, setConfiguredProvider] =
    useState<ChannelProvider | null>(null);
  const [pendingBinding, setPendingBinding] =
    useState<PendingWechatBinding | null>(null);
  const [method, setMethod] = useState<"qr" | "token" | null>(null);
  const [feishuResult, setFeishuResult] = useState<FeishuQRResult | null>(null);
  useEffect(() => {
    submissionGeneration.current += 1;
    setStep(null);
    setMethod(null);
    setConfiguredProvider(null);
    setPendingBinding(null);
    setFeishuResult(null);
    return () => {
      submissionGeneration.current += 1;
    };
  }, [open, provider?.provider, initialStep]);
  const [values, setValues] = useState<ChannelRuntimeConfigValues>({});
  const fields = useMemo(
    () => provider?.credential_fields ?? [],
    [provider?.credential_fields],
  );
  const credentialValues = useMemo<ChannelRuntimeConfigValues>(
    () => provider?.credential_values ?? {},
    [provider?.credential_values],
  );

  useEffect(() => {
    if (!open || !provider) {
      setValues({});
      return;
    }
    setValues(
      Object.fromEntries(
        fields.map((field) => [field.name, credentialValues[field.name] ?? ""]),
      ) as ChannelRuntimeConfigValues,
    );
  }, [credentialValues, fields, open, provider]);

  if (!provider) return null;
  const isEditing = provider.configured;
  const hasWechatQR = providerUsesWechatQr(provider) && !!onConfigured;
  const hasFeishuQR = providerUsesFeishuQr(provider) && !!onConfigured;
  const hasQR = hasWechatQR || hasFeishuQR;
  const qrText = hasFeishuQR ? t.channels.feishuQr : t.channels.wechatQr;
  const selectedMethod = method ?? (isEditing ? "token" : "qr");
  const completionProvider =
    configuredProvider ??
    (step === null && initialStep === "binding" && provider.configured
      ? provider
      : null);
  const completed = hasFeishuQR ? feishuResult !== null : !!completionProvider;
  const showQR = hasQR && !completed && selectedMethod === "qr";
  const handleOpenChange = (nextOpen: boolean) => {
    if (!nextOpen) submissionGeneration.current += 1;
    onOpenChange(nextOpen);
  };
  const handleConfigured = (updated: ChannelProvider) => {
    if (initialStep === "edit") {
      onConfigured?.(updated);
    } else {
      setConfiguredProvider(updated);
    }
  };
  const handleSubmit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (showQR || completed) return;
    const generation = submissionGeneration.current;
    const submission = onSubmit(provider, values);
    if (hasWechatQR && submission) {
      void submission.then((updated) => {
        if (updated && submissionGeneration.current === generation)
          handleConfigured(updated);
      });
    }
  };

  const credentialInputs = (
    <div className="space-y-4">
      {fields.map((field) => {
        const inputId = `channel-${provider.provider}-${field.name}`;
        const isSecretField = field.type === "password";
        return (
          <div key={field.name} className="space-y-2">
            <label
              htmlFor={inputId}
              className="text-sm leading-none font-medium"
            >
              {field.label}
            </label>
            <Input
              id={inputId}
              type="text"
              value={values[field.name] ?? ""}
              required={field.required}
              autoComplete="off"
              autoCorrect="off"
              autoCapitalize="none"
              spellCheck={false}
              className={cn(hasQR && "h-11 rounded-lg")}
              placeholder={
                hasWechatQR ? t.channels.wechatQr.tokenPlaceholder : undefined
              }
              data-1p-ignore={isSecretField ? "true" : undefined}
              data-bwignore={isSecretField ? "true" : undefined}
              data-form-type={isSecretField ? "other" : undefined}
              data-lpignore={isSecretField ? "true" : undefined}
              style={isSecretField ? SECRET_INPUT_STYLE : undefined}
              onChange={(event) => {
                setValues((current) => ({
                  ...current,
                  [field.name]: event.target.value,
                }));
              }}
            />
          </div>
        );
      })}
    </div>
  );

  return (
    <Dialog open={open} onOpenChange={handleOpenChange}>
      <DialogContent
        className={cn(
          hasQR &&
            "max-h-[calc(100dvh-2rem)] overflow-y-auto rounded-2xl sm:max-w-[440px]",
        )}
      >
        <form
          onSubmit={handleSubmit}
          className={cn("space-y-4", hasQR && "space-y-5")}
        >
          <div className={cn(hasQR && "flex items-center gap-3 pr-4")}>
            {hasQR ? (
              <div
                className={cn(
                  "flex size-11 shrink-0 items-center justify-center rounded-xl",
                  hasWechatQR ? "bg-emerald-500/10" : "bg-secondary",
                )}
              >
                <ChannelProviderIcon
                  provider={provider.provider}
                  className="size-7"
                />
              </div>
            ) : null}
            <DialogHeader className={cn(hasQR && "gap-1 text-left")}>
              <DialogTitle>
                {isEditing && !completed
                  ? t.channels.setupEditTitle(channelProviderName(provider, t))
                  : t.channels.setupTitle(channelProviderName(provider, t))}
              </DialogTitle>
              <DialogDescription
                className={cn(hasQR && "text-xs leading-relaxed")}
              >
                {hasQR ? qrText.description : t.channels.setupDescription}
              </DialogDescription>
            </DialogHeader>
          </div>

          {hasWechatQR && completionProvider ? (
            open && (
              <WechatQRCompletion
                provider={completionProvider}
                fromRuntimeSetup={configuredProvider !== null}
                onDone={() => onConfigured?.(completionProvider)}
                bindingToResume={pendingBinding}
                onRestart={(binding) => {
                  setPendingBinding(binding);
                  setStep("setup");
                  setMethod("qr");
                  setConfiguredProvider(null);
                }}
              />
            )
          ) : hasFeishuQR && feishuResult ? (
            <FeishuQRCompletion
              result={feishuResult}
              onDone={() => onConfigured?.(feishuResult.provider)}
              onBind={(updated) => onBind?.(updated)}
            />
          ) : hasQR ? (
            <Tabs
              value={selectedMethod}
              onValueChange={(value) => {
                if (value === "qr" || value === "token") setMethod(value);
              }}
              className="gap-0"
            >
              <TabsList
                aria-label={qrText.methodLabel}
                className="grid w-full grid-cols-2"
              >
                <TabsTrigger value="qr" disabled={submitting}>
                  <QrCodeIcon />
                  {qrText.login}
                </TabsTrigger>
                <TabsTrigger value="token" disabled={submitting}>
                  <KeyRoundIcon />
                  {qrText.manual}
                </TabsTrigger>
              </TabsList>
              <TabsContent value="qr" className="pt-5">
                {!showQR || !open ? null : hasFeishuQR ? (
                  <FeishuQRSetup
                    replacesApp={isEditing}
                    onConfirmed={setFeishuResult}
                  />
                ) : (
                  <WechatQRLogin onConfigured={handleConfigured} />
                )}
              </TabsContent>
              <TabsContent value="token" className="pt-5">
                <div className="flex min-h-[328px] flex-col justify-center gap-6 pb-5">
                  <div className="space-y-2">
                    <h3 className="text-sm font-medium">{qrText.tokenTitle}</h3>
                    <p className="text-muted-foreground text-sm leading-relaxed">
                      {qrText.tokenDescription}
                    </p>
                  </div>
                  {credentialInputs}
                  <p className="text-muted-foreground text-xs leading-relaxed">
                    {qrText.tokenHint}
                  </p>
                </div>
              </TabsContent>
            </Tabs>
          ) : (
            credentialInputs
          )}

          {hasQR ? (
            <p className="text-muted-foreground flex items-center justify-center gap-1.5 text-xs">
              <ShieldCheckIcon className="size-3.5" />
              {qrText.privacy}
            </p>
          ) : null}
          {!completed && (
            <DialogFooter className={cn(hasQR && "border-t pt-4")}>
              <Button
                type="button"
                variant="outline"
                disabled={submitting}
                onClick={() => handleOpenChange(false)}
              >
                {t.common.cancel}
              </Button>
              {!showQR ? (
                <Button type="submit" disabled={submitting}>
                  {submitting ? (
                    <LoaderCircleIcon className="animate-spin" />
                  ) : null}
                  {isEditing
                    ? t.channels.saveChanges
                    : t.channels.saveAndConnect}
                </Button>
              ) : null}
            </DialogFooter>
          )}
        </form>
      </DialogContent>
    </Dialog>
  );
}
