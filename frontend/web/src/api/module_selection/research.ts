import { request, type ExtendedRequestConfig } from "@utils";

const RESEARCH_API_PATH = "/selection/research-task";

export interface CollectionRequest {
  keyword: string;
  postal_code: string;
  max_pages: number;
  max_products: number;
  interval_seconds: number;
  target_asins?: string[];
}

export interface ResearchForm extends CollectionRequest {
  category_id: number | undefined;
  platform: "amazon";
  country: "US";
}

export interface MarketObservation {
  product_id?: string;
  data_source?: string;
  parser_version?: string;
  quality_flags?: string[];
  raw_fields?: Record<string, string | string[] | null>;
  field_sources?: Record<string, "search" | "detail">;
  metrics?: {
    kind: string;
    raw: string;
    source: string;
    value: string | null;
    basis: string;
    period_start: string | null;
    period_end: string | null;
  }[];
  asin: string;
  title: string;
  image_url?: string | null;
  price: string | null;
  currency: string | null;
  rating: number | null;
  review_count: number | null;
  recent_purchase_raw: string | null;
  rank_raw: string | null;
  observed_at: string;
  detail_status: string;
  missing_fields: string[];
}

export interface CollectionResult {
  assistance_requested?: boolean;
  assistance_resolved?: boolean;
  protocol_version?: number;
  data_source?: string;
  engine?: string;
  status: string;
  started_at: string;
  finished_at: string;
  delivery_verified: boolean;
  delivery_text: string | null;
  products: MarketObservation[];
  issues: {
    stage: string;
    code: string;
    message: string;
    asin?: string | null;
    diagnostic_ref?: string | null;
  }[];
}

export interface ResearchRun {
  id: number;
  status: string;
  dispatch_state?: string | null;
  worker_id: number;
  lease_expired: boolean;
  lease_until: string;
  result: CollectionResult | null;
}

export interface ResearchTask {
  id: number;
  direction: string;
  category_id: number | null;
  category_path: { id: number; code: string; name: string }[] | null;
  platform: string;
  country: string;
  status: string;
  owner_id: number;
  origin: "manual" | "automatic" | "tracking" | "maintenance";
  created_time: string;
  request: CollectionRequest;
  runs?: ResearchRun[];
}

export interface BatchDiagnostic {
  reference: string;
  stage?: string;
  captured_at?: string;
  image?: string | null;
}

export interface AssistanceFrame {
  frame_id: string;
  image: string;
  width: number;
  height: number;
  deadline: number;
  message: string;
  code: string;
}

export type AssistanceStatus =
  | (AssistanceFrame & { state: "waiting"; reload_supported?: boolean })
  | {
      state: "preparing" | "frame_unavailable" | "desktop" | "cooldown" | "closed" | "collecting" | "retry_waiting";
      deadline?: number;
      resume_at?: number;
      reopen_required?: boolean;
      desktop_failed?: boolean;
      code?: string;
      retry_reason?: string | null;
      failure_stage?: string | null;
      diagnostic_ref?: string | null;
      network_reopen?: boolean;
      verification_check?: { id: string; state: "pending" | "rejected" } | null;
      reload_supported?: boolean;
      message: string;
    };

export interface AssistanceCommand {
  action: "click" | "text" | "enter" | "backspace" | "tab" | "resume" | "stop" | "reload";
  frame_id?: string;
  x?: number;
  y?: number;
  secret?: string;
}

const ResearchAPI = {
  list(params: {
    page_no: number;
    page_size: number;
    keyword?: string;
    status?: string;
    category_id?: number;
  }) {
    return request<ApiResponse<PageResult<ResearchTask>>>({
      url: `${RESEARCH_API_PATH}/list`,
      params,
    });
  },
  create(data: ResearchForm) {
    const { keyword, ...fields } = data;
    return request<ApiResponse<ResearchTask>>({
      url: `${RESEARCH_API_PATH}/create`,
      method: "post",
      data: { ...fields, ...(keyword.trim() ? { keyword: keyword.trim() } : {}) },
    });
  },
  detail(id: number) {
    return request<ApiResponse<ResearchTask>>({ url: `${RESEARCH_API_PATH}/detail/${id}` });
  },
  assistance(taskId: number, runId: number) {
    return request<ApiResponse<{ secret: AssistanceStatus | null }>>({
      url: `${RESEARCH_API_PATH}/${taskId}/runs/${runId}/assistance`,
    });
  },
  diagnostic(taskId: number, runId: number) {
    return request<ApiResponse<{ secret: BatchDiagnostic | null }>>({
      url: RESEARCH_API_PATH + "/" + taskId + "/runs/" + runId + "/assistance/diagnostic",
    });
  },
  control(taskId: number, runId: number, data: AssistanceCommand) {
    const config: ExtendedRequestConfig = {
      url: `${RESEARCH_API_PATH}/${taskId}/runs/${runId}/assistance`,
      method: "post",
      data,
      showSuccessMessage: data.action !== "resume",
    };
    return request<ApiResponse<{ check_id?: string } | null>>(config);
  },
  desktop(taskId: number, runId: number) {
    return request<ApiResponse<{ secret: { window: string; ticket: string } }>>({
      url: `${RESEARCH_API_PATH}/${taskId}/runs/${runId}/assistance/desktop`,
      method: "post",
    });
  },
  desktopSocket(taskId: number, runId: number, window: string) {
    const base = new URL(import.meta.env.VITE_APP_BASE_API || "/api/v1", location.origin);
    base.protocol = base.protocol === "https:" ? "wss:" : "ws:";
    base.pathname = `${base.pathname.replace(/\/$/, "")}${RESEARCH_API_PATH}/${taskId}/runs/${runId}/assistance/desktop/${window}/viewer`;
    return base.toString();
  },
  transition(id: number, action: "retry" | "cancel") {
    return request<ApiResponse<ResearchTask>>({
      url: `${RESEARCH_API_PATH}/${action}/${id}`,
      method: "post",
    });
  },
};

export default ResearchAPI;
