import {
  createHumanInputOptionResponse,
  createHumanInputTextResponse,
  type HumanInputRequest,
  type HumanInputResponse,
} from "@/core/messages/human-input";

/** `human_input_request.source` emitted by `request_mcp_sign_in`. */
export const MCP_SIGN_IN_SOURCE = "mcp_sign_in";

export type MCPSignInOptionId = "connected" | "skip";

/** Answer texts the backend sends with its options, used if one is missing. */
const FALLBACK_ANSWERS: Record<MCPSignInOptionId, string> = {
  connected: "I signed in. Continue with my request.",
  skip: "Not now. Continue without this server.",
};

export function buildMCPSignInResponse(
  request: HumanInputRequest,
  id: MCPSignInOptionId,
): HumanInputResponse {
  const option = request.options?.find((candidate) => candidate.id === id);
  return option
    ? createHumanInputOptionResponse(request, option)
    : createHumanInputTextResponse(request, FALLBACK_ANSWERS[id]);
}

const RESULT_PARAM = "mcp_oauth";
const SERVER_PARAM = "mcp_server";

/** The sign-in result that the Gateway callback put in the conversation URL. */
export function readMCPSignInResult(
  params: Pick<URLSearchParams, "get">,
  serverKey: string,
): "connected" | "failed" | null {
  const result = params.get(RESULT_PARAM);
  return params.get(SERVER_PARAM) === serverKey &&
    (result === "connected" || result === "failed")
    ? result
    : null;
}

/** Drop the result, so a reload or a remount cannot act on it again. */
export function clearMCPSignInResult() {
  const url = new URL(window.location.href);
  url.searchParams.delete(RESULT_PARAM);
  url.searchParams.delete(SERVER_PARAM);
  window.history.replaceState(window.history.state, "", url);
}
