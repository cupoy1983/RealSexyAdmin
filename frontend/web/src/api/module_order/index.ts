import { request } from "@utils";

export interface OrderConfig {
  business_configured?: boolean;
  system_configured?: boolean;
  business_group?: string;
  overdue_minutes?: number;
  notification_enabled?: boolean;
  stream_enabled?: boolean;
  health?: Record<string, { failures: number; alarm: boolean; checked: string }>;
  pending_alerts?: number;
  auto_purchase_enabled: boolean;
  payment_start: string | null;
  purchase_window_start?: string | null;
  purchase_window_end?: string | null;
  cli_expires_at?: string | null;
  supplier_message?: string | null;
  synced_at?: string | null;
  last_count?: number;
}
export interface SourceOrder {
  notification?: { state: string; reason: string; attempts: number } | null;
  validation?: ProcurementCheck | null;
  checked_at?: string | null;
  sid: string;
  shop_id: string;
  source_status: string;
  state: string;
  reason: string;
  purchase_block?: string;
  paid_at?: string;
  synced_at: string;
  lines: {
    id: string;
    sysOuterId?: string;
    outerId?: string;
    num: number;
    refundStatus?: string;
  }[];
}
export interface ProcurementCheck {
  ok: boolean;
  code: string;
  reason: string;
  cost_total?: string;
  lines: {
    sku_code: string;
    offer_id: string;
    spec_id: string;
    quantity: string;
    cost_price: string;
  }[];
}
export interface OrderHistory {
  commands?: { actor_id: number; action: string; result?: string; received_at: string; reply_pending: boolean }[];
  attempts: {
    id: string;
    out_order_id: string;
    platform_order_id?: string;
    km_purchase_code?: string | null;
    pending_receipt?: string | null;
    method: string;
    state: string;
    created_at: string;
    updated_at: string;
  }[];
  actions: {
    actor_id: number;
    action: string;
    previous_state: string;
    next_state: string;
    created_at: string;
  }[];
}
export interface AuditSettings {
  enabled: boolean;
  start: string;
  end: string;
  delay_minutes: number;
  keywords: string[];
  submit_audit: boolean;
  hold_message: boolean;
  rules: { platform: string; channel_tag: string; min_g: number; max_g: number; template_name: string }[];
}
export default {
  auditTemplates: () => request<ApiResponse<Record<string, string[]>>>({
    url: "/order/audit-templates", method: "get",
  }),
  auditSettings: () => request<ApiResponse<{
    settings: AuditSettings;
  }>>({ url: "/order/audit-settings", method: "get" }),
  saveAudit: (data: AuditSettings) => request<ApiResponse>({
    url: "/order/audit-settings", method: "put", data,
  }),
  retry: (sid: string) =>
    request<ApiResponse>({ url: `/order/retry/${encodeURIComponent(sid)}`, method: "post" }),
  history: (sid: string) =>
    request<ApiResponse<OrderHistory>>({
      url: `/order/history/${encodeURIComponent(sid)}`,
      method: "get",
    }),
  config: () => request<ApiResponse<OrderConfig>>({ url: "/order/config", method: "get" }),
  polling: () => request<ApiResponse<{ seconds: number | null }>>({
    url: "/order/polling", method: "get",
  }),
  savePolling: (seconds: number | null) => request<ApiResponse>({
    url: "/order/polling", method: "put", data: { seconds },
  }),
  saveConfig: (data: OrderConfig) =>
    request<ApiResponse>({
      url: "/order/config",
      method: "put",
      data: {
        auto_purchase_enabled: data.auto_purchase_enabled,
        payment_start: data.payment_start,
        purchase_window_start: data.purchase_window_start,
        purchase_window_end: data.purchase_window_end,
        cli_expires_at: data.cli_expires_at,
        supplier_message: data.supplier_message,
      },
    }),
  list: (page_no: number) =>
    request<ApiResponse<PageResult<SourceOrder>>>({
      url: "/order/list",
      method: "get",
      params: { page_no, page_size: 20 },
    }),
  sync: () =>
    request<ApiResponse<{ count: number; skipped?: string }>>({
      url: "/order/sync",
      method: "post",
      timeout: 320000,
    }),
};
