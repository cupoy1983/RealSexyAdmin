import { request } from "@utils";
import type { MarketObservation } from "./research";

const BASE = "/selection/research-task";
export interface ProductWatch {
  id?: number;
  asin: string;
  postal_code: string;
  category_id: number;
  interval_hours: number;
  enabled: boolean;
  revision: number;
  next_due?: string;
  paused_reason?: string | null;
  active_task_id?: number | null;
  product?: ProductSnapshot | null;
  tier?: MaintenanceTier;
  managed?: boolean;
  maintenance?: MaintenanceStatus;
}
export type MaintenanceTier = "focus" | "candidate" | "ordinary";
export interface MaintenanceStatus {
  tier: MaintenanceTier;
  in_scope: boolean;
  state: string;
  interval_hours: number;
  last_success_at: string | null;
  last_attempt_at: string | null;
  next_due: string | null;
  retry_count: number;
  last_error: string | null;
  freshness: "fresh" | "stale" | "unavailable";
}
export interface MaintenancePolicy {
  revision: number;
  enabled: boolean;
  category_ids: number[];
  focus_hours: number;
  candidate_hours: number;
  ordinary_hours: number;
  max_retries: number;
  selected_categories?: { id: number; name: string }[];
  effective_category_ids?: number[];
  counts?: Record<string, number>;
  paused?: number;
  retry_waiting?: number;
}
export interface ProductSnapshot extends MarketObservation {
  id: number;
  run_id: number;
  url: string;
  postal_code: string;
  category_id: number | null;
  keyword: string;
  ranks: { rank: number; category: string }[];
  watch: ProductWatch | null;
  maintenance?: MaintenanceStatus;
}
export interface ProductFilters {
  page_no: number;
  page_size: number;
  text?: string;
  category_id?: number;
  keyword?: string;
  postal_code?: string;
  price_min?: number;
  price_max?: number;
  rating_min?: number;
  reviews_min?: number;
  reviews_max?: number;
  watching?: boolean;
  tier?: MaintenanceTier;
}
export default {
  maintenance() {
    return request<ApiResponse<MaintenancePolicy>>({ url: `${BASE}/maintenance` });
  },
  saveMaintenance(data: MaintenancePolicy) {
    const {
      revision,
      enabled,
      category_ids,
      focus_hours,
      candidate_hours,
      ordinary_hours,
      max_retries,
    } = data;
    return request<ApiResponse<MaintenancePolicy>>({
      url: `${BASE}/maintenance`,
      method: "put",
      data: {
        revision,
        enabled,
        category_ids,
        focus_hours,
        candidate_hours,
        ordinary_hours,
        max_retries,
      },
    });
  },
  setTier(data: {
    asin: string;
    postal_code: string;
    category_id: number;
    tier: MaintenanceTier;
    revision: number;
    retry_now?: boolean;
  }) {
    return request<ApiResponse<MaintenanceStatus>>({
      url: `${BASE}/maintenance/product`,
      method: "put",
      data,
    });
  },
  list(params: ProductFilters) {
    return request<ApiResponse<PageResult<ProductSnapshot>>>({ url: `${BASE}/products`, params });
  },
  history(asin: string, postal_code: string, page_no = 1) {
    return request<ApiResponse<PageResult<ProductSnapshot>>>({
      url: `${BASE}/products/${asin}/history`,
      params: { postal_code, page_no, page_size: 20 },
    });
  },
  watches() {
    return request<ApiResponse<ProductWatch[]>>({ url: `${BASE}/watches` });
  },
  saveWatch(data: ProductWatch) {
    const { asin, postal_code, category_id, interval_hours, enabled, revision } = data;
    return request<ApiResponse<ProductWatch>>({
      url: `${BASE}/watches`,
      method: "put",
      data: { asin, postal_code, category_id, interval_hours, enabled, revision },
    });
  },
};
