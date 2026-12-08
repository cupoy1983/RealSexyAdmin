import { request } from "@utils";

const SESSION_API_PATH = "/selection/platform-session";

export const getPlatformSessionCapabilities = () =>
  request<
    ApiResponse<{
      collectors: { collector_id: string; platforms: string[] }[];
      cache_seconds: number;
      protocol_version: number;
    }>
  >({
    url: `${SESSION_API_PATH}/capabilities`,
    method: "get",
  });

export interface PlatformSessionScope {
  collector_id: string;
  platform: string;
  account: string;
}

export type PlatformSessionState =
  | "unknown"
  | "not_logged_in"
  | "valid"
  | "login_required"
  | "verification_required"
  | "network_error";

export interface PlatformSessionStatus extends PlatformSessionScope {
  state: PlatformSessionState;
  last_known_state: PlatformSessionState;
  checked_at: number | null;
  reason: string;
  fresh: boolean;
  online: boolean;
  generation: number;
  pending_operation: string | null;
}

export interface PlatformSessionOperation extends PlatformSessionScope {
  operation_id: string;
  kind: "check" | "access";
  state: "queued" | "leased" | "completed" | "expired";
  result_state?: PlatformSessionState;
  reason?: string;
  secret?: { url: string };
}

export const getPlatformSession = (params: PlatformSessionScope) =>
  request<ApiResponse<PlatformSessionStatus>>({ url: SESSION_API_PATH, method: "get", params });

export const checkPlatformSession = (data: PlatformSessionScope & { force?: boolean }) =>
  request<ApiResponse<{ cached: boolean; operation_id: string | null; shared?: boolean }>>({
    url: `${SESSION_API_PATH}/check`,
    method: "post",
    data,
  });

export const openPlatformSession = (data: PlatformSessionScope) =>
  request<ApiResponse<{ operation_id: string }>>({
    url: `${SESSION_API_PATH}/access`,
    method: "post",
    data,
  });

export const getPlatformSessionOperation = (id: string) =>
  request<ApiResponse<PlatformSessionOperation>>({
    url: `${SESSION_API_PATH}/operation/${encodeURIComponent(id)}`,
    method: "get",
  });

export const claimPlatformSessionEntry = (id: string) =>
  request<ApiResponse<PlatformSessionOperation>>({
    url: `${SESSION_API_PATH}/operation/${encodeURIComponent(id)}/entry`,
    method: "post",
  });
