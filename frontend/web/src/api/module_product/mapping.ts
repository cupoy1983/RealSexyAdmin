import { request, type ExtendedRequestConfig } from "@utils";

export interface MappingRow {
  id: string;
  product_id: string;
  source_url: string;
  main_image: string;
  spec_image: string;
  spec_name: string;
  unit_price?: number | null;
  merchant_code: string;
  title: string;
  properties_name: string;
  agreement_price?: number;
  mapped: boolean;
  target_count: number;
  pending: boolean;
}
export interface MappingStatus {
  ready: boolean;
  stale: boolean;
  last_success_at: string | null;
  row_count: number;
  last_error: string;
}

const path = "/product/mapping/1688";
export default {
  preflight(source: string) {
    const config: ExtendedRequestConfig = {
      url: `${path}/preflight`,
      method: "post",
      data: { source },
      timeout: 240000,
    };
    return request<
      ApiResponse<{
        state: "exists" | "linked" | "multiple" | "new";
        outer_id?: string;
        message?: string;
      }>
    >(config);
  },
  status() {
    return request<ApiResponse<MappingStatus>>({ url: `${path}/status`, method: "get" });
  },
  list(params: {
    product_id: string;
    keyword: string;
    mapped: string;
    page_no: number;
    page_size: number;
  }) {
    return request<ApiResponse<{ items: MappingRow[]; total: number }>>({
      url: `${path}/list`,
      method: "get",
      params,
    });
  },
  sync(force = false) {
    return request<ApiResponse<MappingStatus>>({
      url: `${path}/sync`,
      method: "post",
      data: { force },
      timeout: 190000,
    });
  },
  targets(keyword: string) {
    return request<ApiResponse<{ code: string; label: string }[]>>({
      url: `${path}/targets`,
      method: "get",
      params: { keyword },
    });
  },
  bind(record_id: string, sku_code: string, replace_confirmed = false, expected_code = "") {
    return request<ApiResponse<{ message: string }>>({
      url: `${path}/bind`,
      method: "post",
      data: { record_id, sku_code, replace_confirmed, expected_code },
      timeout: 180000,
    });
  },
  unbind(record_id: string) {
    return request<ApiResponse<{ message: string }>>({
      url: `${path}/unbind`,
      method: "post",
      data: { record_id },
      timeout: 180000,
    });
  },
};
