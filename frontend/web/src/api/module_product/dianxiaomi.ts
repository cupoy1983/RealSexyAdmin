import { request } from "@utils";
import type { CaptureSessionStatus } from "@/api/module_product/capture";
import type { ExtendedRequestConfig } from "@/utils/http";

type ClaimPlatform = "aliexpress_full" | "coupang";

export interface ClaimOptions {
  sources: { id: number; title: string; code: string; source_url: string; from_pool?: boolean }[];
  shops: { id: number; name: string; platform: ClaimPlatform }[];
  shop_state?: "ready" | "needs_login" | "unavailable";
  unavailable_platforms?: ClaimPlatform[];
}

export interface ClaimJob {
  job_id: string;
  state: string;
  error_code?: string;
  source_urls: string[];
  shops: { platform: ClaimPlatform; name: string }[];
  to_pending?: boolean;
}

export interface ClaimQueue {
  enabled: boolean;
  jobs: ClaimJob[];
}

export interface ClaimItem {
  source_url: string;
  shop: { shop_id: string; platform: ClaimPlatform };
  record_id?: string;
  state: string;
  issues?: { field: string; sku?: string | null; message?: string | null }[];
}

export interface AliexpressListing {
  title: string;
  description: string;
  variants: {
    sku_code: string;
    name: string;
    supply_price_cny: string | null;
    stock: number | null;
    image?: string | null;
    package: Record<string, string>;
  }[];
  images: { url: string; number: number; usable: boolean; reason: string; translated_jpeg?: string }[];
}

const workflow = "/product/dianxiaomi/workflow";

export interface ListingSkuSelection {
  id: number;
  from_pool: boolean;
  sku_codes: string[];
}

export default {
  session() {
    const config: ExtendedRequestConfig = {
      url: `${workflow}/session`,
      method: "get",
      showErrorMessage: false,
    };
    return request<ApiResponse<CaptureSessionStatus>>(config);
  },
  options(keyword: string) {
    return request<ApiResponse<ClaimOptions>>({
      url: `${workflow}/options`,
      method: "get",
      timeout: 35000,
      params: { keyword },
    });
  },
  shops() {
    return request<ApiResponse<Omit<ClaimOptions, "sources">>>({
      url: `${workflow}/shops`,
      method: "get",
      timeout: 35000,
    });
  },
  listingVariants(id: number, from_pool: boolean) {
    return request<ApiResponse<AliexpressListing["variants"]>>({
      url: `${workflow}/aliexpress/variants`,
      method: "get",
      params: { id, from_pool },
    });
  },
  prepareAliexpress(id: number, from_pool: boolean, sku_codes?: string[]) {
    return request<ApiResponse<AliexpressListing>>({
      url: `${workflow}/aliexpress/prepare`,
      method: "post",
      timeout: 60000,
      data: { id, from_pool, sku_codes },
    });
  },
  enqueue(
    source_ids: number[],
    store_ids: number[],
    request_key: string,
    pool_ids: number[] = [],
    to_pending = false,
    sku_selections?: ListingSkuSelection[]
  ) {
    return request<ApiResponse<ClaimJob>>({
      url: `${workflow}/jobs`,
      method: "post",
      data: { source_ids, pool_ids, store_ids, request_key, to_pending, sku_selections },
      timeout: to_pending ? 360000 : 35000,
    });
  },
  queue() {
    return request<ApiResponse<ClaimQueue>>({ url: `${workflow}/queue`, method: "get" });
  },
  switch(enabled: boolean) {
    return request<ApiResponse<ClaimQueue>>({
      url: `${workflow}/switch`,
      method: "post",
      data: { enabled },
    });
  },
  result(id: string) {
    return request<ApiResponse<{ items: ClaimItem[] }>>({
      url: `${workflow}/jobs/${id}/result`,
      method: "get",
    });
  },
  login() {
    return request<ApiResponse<{ operation_id: string }>>({
      url: `${workflow}/login`,
      method: "post",
    });
  },
  loginProgress(id: string) {
    return request<ApiResponse<{ state: string; reason?: string }>>({
      url: `${workflow}/login/${id}`,
      method: "get",
    });
  },
  loginEntry(id: string) {
    return request<ApiResponse<{ url: string }>>({
      url: `${workflow}/login/${id}/entry`,
      method: "post",
    });
  },
};
