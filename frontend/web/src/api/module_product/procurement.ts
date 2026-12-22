import { request } from "@utils";

export interface ProcurementTarget {
  key: string;
  label: string;
  offer_id: string;
  spec_id: string;
}
export interface LocalProcurementRow {
  product_id: number;
  product_code: string;
  source_id: string;
  sku_code: string;
  spec_name: string;
  cost_price: string | null;
  delivery_mode: "unset" | "self" | "dropship";
  procurement?: { target_key: string; offer_id: string; spec_id: string };
}
export default {
  rows: (page: number) =>
    request<ApiResponse<LocalProcurementRow[]>>({
      url: "/product/mapping/1688/local-skus",
      method: "get",
      params: { page },
    }),
  targets: (offer_id: string) =>
    request<ApiResponse<ProcurementTarget[]>>({
      url: "/product/mapping/1688/local-targets",
      method: "get",
      params: { offer_id },
    }),
  save: (data: {
    product_id: number;
    sku_code: string;
    delivery_mode: string;
    cost_price: number | null;
    target_key: string | null;
  }) => request<ApiResponse>({ url: "/product/mapping/1688/local-skus", method: "put", data }),
};
