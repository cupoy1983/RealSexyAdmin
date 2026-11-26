import { request } from "@utils";

const SESSION_API_PATH = "/product/capture/session";

export interface CaptureSessionScope {
  platform: string;
  session_name: string;
}

export interface CaptureCapabilities {
  platforms?: string[];
  session_name?: string;
  protocol_version?: number;
  degraded?: boolean;
  message?: string;
}

/** 后端已把 Collector 的六态收敛成 UI 五态，前端只渲染，不自行判定登录。 */
export interface CaptureSessionStatus extends CaptureSessionScope {
  state: string;
  display: "not_logged_in" | "valid" | "verification_required" | "login_required" | "unknown";
  label: string;
  action: "login" | "verify" | "relogin" | "retry" | null;
  hint: string;
  can_capture: boolean;
  reason?: string;
  checked_at?: number | null;
  last_known_state?: string;
  fresh?: boolean;
  saved?: boolean | null;
  degraded?: boolean;
  message?: string;
}

export interface CaptureSessionOperation {
  operation_id: string;
  kind?: "check" | "access";
  state: "running" | "completed" | "failed";
  result?: CaptureSessionStatus;
  reason?: string;
}

export interface CheckResult {
  cached?: boolean;
  operation_id?: string | null;
  result?: CaptureSessionStatus;
}

export interface CaptureEntry {
  url: string;
  expires_at?: number;
}

/** 采集任务：collector 侧状态机，终态是 succeeded／failed／needs_login／needs_verification。 */
export interface CaptureJob {
  job_id: string;
  platform: string;
  url: string;
  session_name: string;
  state: "queued" | "running" | "succeeded" | "failed" | "needs_login" | "needs_verification";
  created_at?: number;
  updated_at?: number;
  error_code?: string | null;
  diagnostic_id?: string | null;
  result_ready?: boolean;
  replayed?: boolean;
}

export interface CaptureJobResult {
  result_version?: number;
  platform?: string;
  source_id?: string;
  url?: string;
  collected_at?: number;
  title?: string;
  images?: string[];
  currency?: string;
  price_tiers?: unknown[];
  sku?: unknown[];
  weight_raw?: string;
  missing_fields?: string[];
  warnings?: string[];
  field_sources?: Record<string, unknown>;
}

const CaptureSessionAPI = {
  capabilities() {
    return request<ApiResponse<CaptureCapabilities>>({
      url: `${SESSION_API_PATH}/capabilities`,
      method: "get",
    });
  },

  status(scope: CaptureSessionScope) {
    return request<ApiResponse<CaptureSessionStatus>>({
      url: SESSION_API_PATH,
      method: "get",
      params: scope,
    });
  },

  check(scope: CaptureSessionScope, force = true) {
    return request<ApiResponse<CheckResult>>({
      url: `${SESSION_API_PATH}/check`,
      method: "post",
      data: { ...scope, force },
    });
  },

  access(scope: CaptureSessionScope) {
    return request<ApiResponse<{ operation_id: string; cached?: boolean }>>({
      url: `${SESSION_API_PATH}/access`,
      method: "post",
      data: scope,
    });
  },

  operation(id: string) {
    return request<ApiResponse<CaptureSessionOperation>>({
      url: `${SESSION_API_PATH}/operation/${encodeURIComponent(id)}`,
      method: "get",
    });
  },

  claimEntry(id: string) {
    return request<ApiResponse<CaptureEntry>>({
      url: `${SESSION_API_PATH}/operation/${encodeURIComponent(id)}/entry`,
      method: "post",
    });
  },

  submitJob(data: { url: string; session_name: string }) {
    return request<ApiResponse<CaptureJob>>({
      url: `${SESSION_API_PATH}/job`,
      method: "post",
      data,
    });
  },

  jobStatus(id: string) {
    return request<ApiResponse<CaptureJob>>({
      url: `${SESSION_API_PATH}/job/${encodeURIComponent(id)}`,
      method: "get",
    });
  },

  jobResult(id: string) {
    return request<ApiResponse<CaptureJobResult>>({
      url: `${SESSION_API_PATH}/job/${encodeURIComponent(id)}/result`,
      method: "get",
    });
  },
};

export default CaptureSessionAPI;
