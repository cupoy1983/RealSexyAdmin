import { request } from "@utils";

export type OrderTab = "all" | "dropship" | "exception";

export interface ReceiverContact {
  sid: string;
  mobile_masked?: string | null;
  mobile_source?: "kuaimai" | "1688";
  mobile_error?: boolean;
}

export interface ProcessingOrder extends ReceiverContact {
  audit_reason?: string | null;
  id: string;
  sid: string;
  shop_name: string;
  store_platform?: string | null;
  platform: string | null;
  platform_order_no: string | null;
  erp_status: string | null;
  platform_status: string | null;
  is_cancelled: boolean | null;
  refund_status: string | null;
  fulfillment: string | null;
  dropship_paid?: boolean;
  dropship_unpaid?: boolean;
  paid_amount: string | null;
  shipping_amount: string | null;
  refund_amount: string | null;
  currency: string | null;
  paid_at: string | null;
  shipped_at: string | null;
  synced_at: string;
  tracking_no: string | null;
  logistics_company: string | null;
  region: string;
  exception_type: string | null;
  exception_reason: string | null;
  purchase_state: string | null;
  preflight_at: string | null;
  preflight_reason: string | null;
  purchase_method: string | null;
  buyer_order_no: string | null;
  has_source: boolean;
  has_linked_purchase: boolean;
  can_retry: boolean;
  notification_state?: string;
}

export interface ProcessingDetail {
  items: {
    id: string;
    source_detail_id: string;
    platform_detail_no: string | null;
    title: string | null;
    specification: string | null;
    product_code: string | null;
    sku_code: string | null;
    quantity: number;
    paid_amount: string | null;
    erp_status: string | null;
    refund_status: string | null;
    fulfillment: string;
    dropship_paid?: boolean;
  }[];
  refunds: {
    source_id: string;
    platform_refund_id: string | null;
    line_id: string | null;
    detail_id: string | null;
    platform_status: string | null;
    workorder_status: string | null;
    amount: string | null;
  }[];
}

export interface LinkedPurchase extends ReceiverContact {
  mobile_conflict?: boolean;
  aftersales_message?: string | null;
  aftersales_issue?: string | null;
  key: string;
  sid: string;
  km_purchase_code: string | null;
  buyer_order_no: string | null;
  method: string | null;
  erp_status: string | null;
  trade_status: string | null;
  cancel_state: string | null;
  booked_amount: string | null;
  payable_amount: string | null;
  goods_paid: string | null;
  shipping_paid: string | null;
  total_paid: string | null;
  paid_at: string | null;
  synced_at: string;
}

export interface PurchaseLine {
  line_key: string;
  sku_code: string | null;
  quantity: string;
  booked_amount: string | null;
  tracking_no: string | null;
  logistics_company: string | null;
}

export interface PurchaseDetails {
  aftersales_message?: string | null;
  aftersales_issue?: string | null;
  cases?: { source_id: string; refund_no: string | null; status: string; gap: string | null }[];
  resolutions?: { actor: number | null; time: string; note: string; issue: string }[];
  km_external_code: string | null;
  source_platform_order_no: string | null;
  items: PurchaseLine[];
  refund_sync_issue: boolean;
  purchase_refunds: {
    refund_no: string;
    status: string;
    applied_amount: string | null;
    applied_shipping: string | null;
    applied_total: string | null;
    refunded_amount: string | null;
    refunded_shipping: string | null;
    refunded_total: string | null;
  }[];
  sales_aftersales: {
    sales_refund_id: string;
    sales_refund_status: string | null;
    suggestion: string;
  }[];
}

export default {
  receiverMobile: (sid: string, purchaseKey: string | undefined, action: "view" | "copy") =>
    request<ApiResponse<string>>({
      url: "/ecommerce/order-processing/receiver-mobile", method: "post",
      data: { sid, purchase_key: purchaseKey, action },
    }),
  list: (params: Record<string, string | number>) =>
    request<ApiResponse<PageResult<ProcessingOrder>>>({
      url: "/ecommerce/order-processing/list", method: "get", params,
    }),
  options: () => request<ApiResponse<{
    shops: { value: string; label: string }[];
    platforms: string[];
  }>>({ url: "/ecommerce/order-processing/options", method: "get" }),
  lines: (sid: string) => request<ApiResponse<ProcessingDetail>>({
    url: `/ecommerce/order-processing/lines/${encodeURIComponent(sid)}`, method: "get",
  }),
  purchases: (params: { tab: string; keyword: string; page_no: number }) =>
    request<ApiResponse<PageResult<LinkedPurchase>>>({
      url: "/ecommerce/order-processing/purchases", method: "get", params,
    }),
  resolveIssue: (key: string, issue: string, note: string) => request<ApiResponse<null>>({
    url: `/ecommerce/order-processing/purchases/${encodeURIComponent(key)}/resolve`, method: "post", data: { issue, note },
  }),
  purchaseLines: (key: string) => request<ApiResponse<PurchaseDetails>>({
    url: `/ecommerce/order-processing/purchases/${encodeURIComponent(key)}/lines`, method: "get",
  }),
};
