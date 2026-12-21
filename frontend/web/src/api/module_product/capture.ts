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
  /** Collector 是否提供 current_product（false／缺省表示版本不满足） */
  current_product_lookup?: boolean;
  degraded?: boolean;
  message?: string;
}

/** 当前商品结果：普通读取用，不创建任务；没有结果时 available=false。 */
export interface CurrentProductResult {
  available: boolean;
  supported: boolean;
  job?: CaptureJob | null;
  result?: CaptureJobResult | null;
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
  /** Collector 新版会话健康记录：已知异常时置 true，普通查询不因 fresh=false 重开浏览器 */
  requires_attention?: boolean | null;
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
  result?: CaptureJobResult;
}

export interface CapturePriceTier {
  min_quantity?: number;
  price?: string | number;
  source?: string;
}

export interface CaptureSkuPropertyValue {
  name?: string;
  label?: string;
  vid?: string | number;
  imageUrl?: string;
}

export interface CaptureSkuProperty {
  name?: string;
  values?: CaptureSkuPropertyValue[];
}

export interface CaptureSkuVariant {
  source_sku_id?: string;
  spec_key?: string;
  price?: string | number | null;
  weight_raw?: string | number | null;
  weight_unit?: string | null;
  available_quantity_raw?: string | number | null;
}

export interface CaptureSku {
  properties?: CaptureSkuProperty[];
  variants?: CaptureSkuVariant[];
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
  price_type?: string;
  price_range?: { min?: string | number; max?: string | number } | null;
  price_tiers?: CapturePriceTier[];
  sku?: CaptureSku;
  available_quantity_raw?: string | number | null;
  weight_raw?: string | number | null;
  weight_unit?: string | null;
  missing_fields?: string[];
  warnings?: string[];
  field_sources?: Record<string, unknown>;
}

const CaptureSessionAPI = {
  capabilities() {
    return request<ApiResponse<CaptureCapabilities>>({
      url: `${SESSION_API_PATH}/capabilities`,
      method: "get",
      timeout: 8000,
    });
  },

  status(scope: CaptureSessionScope) {
    return request<ApiResponse<CaptureSessionStatus>>({
      url: SESSION_API_PATH,
      method: "get",
      timeout: 8000,
      params: scope,
    });
  },

  check(scope: CaptureSessionScope, force = true) {
    return request<ApiResponse<CheckResult>>({
      url: `${SESSION_API_PATH}/check`,
      method: "post",
      timeout: 8000,
      data: { ...scope, force },
    });
  },

  access(scope: CaptureSessionScope) {
    return request<ApiResponse<{ operation_id: string; cached?: boolean }>>({
      url: `${SESSION_API_PATH}/access`,
      method: "post",
      timeout: 8000,
      data: scope,
    });
  },

  operation(id: string) {
    return request<ApiResponse<CaptureSessionOperation>>({
      url: `${SESSION_API_PATH}/operation/${encodeURIComponent(id)}`,
      method: "get",
      timeout: 8000,
    });
  },

  claimEntry(id: string) {
    return request<ApiResponse<CaptureEntry>>({
      url: `${SESSION_API_PATH}/operation/${encodeURIComponent(id)}/entry`,
      method: "post",
      timeout: 8000,
    });
  },

  submitJob(data: { url: string; session_name: string; refresh?: boolean; request_id?: string }) {
    return request<ApiResponse<CaptureJob>>({
      url: `${SESSION_API_PATH}/job/start`,
      method: "post",
      timeout: 20000,
      data,
    });
  },

  /** 普通读取：优先复用已有成功结果，不传会话名、不创建任务。 */
  currentProduct(data: { platform: string; url: string }) {
    return request<ApiResponse<CurrentProductResult>>({
      url: `${SESSION_API_PATH}/current-product`,
      method: "post",
      timeout: 15000,
      data,
    });
  },

  jobStatus(id: string) {
    return request<ApiResponse<CaptureJob>>({
      url: `${SESSION_API_PATH}/job/${encodeURIComponent(id)}`,
      method: "get",
      params: { include_result: true },
      timeout: 8000,
    });
  },

  jobResult(id: string) {
    return request<ApiResponse<CaptureJobResult>>({
      url: `${SESSION_API_PATH}/job/${encodeURIComponent(id)}/result`,
      method: "get",
      timeout: 8000,
    });
  },
  poolCategories() {
    return request<ApiResponse<{ code: string; name: string }[]>>({
      url: `${SESSION_API_PATH}/pool/categories`,
      method: "get",
    });
  },
  saveToPool(data: {
    url: string;
    category_code?: string;
    task_id?: string;
    title?: string;
    retained_skus?: { source_sku_id: string; source_spec_name: string; name?: string; weight?: number | null }[];
  }) {
    return request<ApiResponse<{ id: number; code: string; from_pool: boolean; reused?: boolean }>>({
      url: `${SESSION_API_PATH}/pool/products`,
      method: "post",
      data,
      timeout: 20000,
    });
  },
};

export default CaptureSessionAPI;
