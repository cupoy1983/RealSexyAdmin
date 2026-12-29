import { request } from "@utils";
import type { SellerCatNode } from "./archive";

const path = "/product/library";

export interface LibraryCategory {
  code: string;
  name: string;
  path: { id: number; name: string }[];
}

export interface LibraryProduct {
  id: number;
  code: string;
  title: string;
  source_url: string;
  category_code: string;
  image: string | null;
  variant_count: number;
  linked: boolean;
  code_sync_status: "not_linked" | "pending" | "failed" | "synced";
  code_sync_error: string | null;
  category_abnormal: boolean;
  category_reviewed: boolean;
  category_review_reason: string | null;
  category_review_resolution: string | null;
}

export interface CategoryReviewResult {
  status: "reviewed" | "abnormal" | "unresolved" | "skipped";
  reason: string;
}

export interface LibraryVariant {
  new_code?: string;
  code: string;
  name: string;
  cost: number | null;
  weight: number | null;
  image: string | null;
}

export interface LibraryDetail {
  code: string;
  new_code?: string;
  category_code: string;
  title: string;
  variants: LibraryVariant[];
}

const LibraryAPI = {
  categories() {
    return request<ApiResponse<LibraryCategory[]>>({ url: `${path}/categories`, method: "get" });
  },
  list(params: { keyword: string; category_id?: number; page: number; page_size: number; abnormal_only?: boolean }) {
    return request<ApiResponse<{ items: LibraryProduct[]; total: number }>>({
      url: `${path}/products`,
      method: "get",
      params,
    });
  },
  detail(id: number) {
    return request<ApiResponse<LibraryDetail>>({ url: `${path}/products/${id}`, method: "get" });
  },
  edit(id: number, data: LibraryDetail) {
    return request<ApiResponse<Pick<LibraryProduct, "code" | "code_sync_status">>>({
      url: `${path}/products/${id}`,
      method: "put",
      data,
    });
  },
  reviewCategory(id: number) {
    return request<ApiResponse<CategoryReviewResult>>({
      url: `${path}/products/${id}/category-review`,
      method: "post",
      timeout: 160000,
    });
  },
  confirmCategory(id: number) {
    return request<ApiResponse<void>>({ url: `${path}/products/${id}/category-review/confirm`, method: "post" });
  },
  backfillCategoryReviews(after: number) {
    return request<ApiResponse<{ marked: number; next_after: number | null }>>({
      url: `${path}/category-review/backfill`,
      method: "post",
      params: { after },
    });
  },
  syncCodes(id: number) {
    return request<ApiResponse<Pick<LibraryProduct, "code_sync_status" | "code_sync_error">>>({
      url: `${path}/products/${id}/sync-codes`,
      method: "post",
      timeout: 180000,
    });
  },
  remove(id: number) {
    return request<ApiResponse<void>>({ url: `${path}/products/${id}`, method: "delete" });
  },
  transferCategories() {
    return request<ApiResponse<SellerCatNode[]>>({
      url: `${path}/transfer/categories`,
      method: "get",
    });
  },
  transfer(id: number, data: { seller_cat_cid: number; sku_codes: string[] }) {
    return request<
      ApiResponse<{
        outer_id?: string;
        sku_outer_ids?: string[];
        mapping_message?: string;
        mapping_state?: string;
      }>
    >({ url: `${path}/products/${id}/transfer`, method: "post", data, timeout: 180000 });
  },
};

export default LibraryAPI;
