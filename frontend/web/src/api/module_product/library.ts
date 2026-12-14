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
}

export interface LibraryVariant {
  code: string;
  name: string;
  cost: number | null;
  weight: number | null;
  image: string | null;
}

export interface LibraryDetail {
  category_code: string;
  title: string;
  variants: LibraryVariant[];
}

const LibraryAPI = {
  categories() {
    return request<ApiResponse<LibraryCategory[]>>({ url: `${path}/categories`, method: "get" });
  },
  list(params: { keyword: string; category_id?: number; page: number; page_size: number }) {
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
    return request<ApiResponse<{ code: string }>>({ url: `${path}/products/${id}`, method: "put", data });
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
