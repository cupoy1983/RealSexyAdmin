import { request, type ExtendedRequestConfig } from "@utils";

const ARCHIVE_API_PATH = "/product/archive";

export interface SellerCatNode {
  cid?: number;
  parent_cid?: number;
  name?: string;
  level?: number;
  full_name_path?: string;
  root_cid?: number;
  is_inferred?: boolean;
  code_prefix?: string;
  is_leaf?: boolean;
  children?: SellerCatNode[];
}

export interface RootCat {
  cid?: number;
  name?: string;
  child_count?: number;
}

export interface SyncResult {
  batch_id?: string;
  root_cid?: number;
  root_name?: string;
  status?: string;
  item_count?: number;
  cat_count?: number;
  message?: string;
}

export interface ArchiveSku extends BaseType {
  delivery_mode?: DeliveryMode;
  sys_sku_id?: number;
  sku_outer_id?: string;
  properties_name?: string;
  sku_pic_path?: string;
  price_output?: number;
  purchase_price?: number;
  weight?: number;
  active_status?: number;
  ordinal?: number;
}

export type DeliveryMode = "unset" | "self" | "dropship";
export interface DeliveryRow {
  sku_code: string;
  delivery_mode: DeliveryMode;
}
export interface DeliveryPreview {
  rows: (DeliveryRow & { row: number; error: string })[];
  valid: boolean;
  count: number;
}

export interface ArchiveItem extends BaseType {
  archive_origin?: "kuaimai" | "manual" | "dropship" | null;
  sys_item_id?: number;
  outer_id?: string;
  title?: string;
  pic_path?: string;
  extend_pics?: string[];
  price_output?: number;
  purchase_price?: number;
  weight?: number;
  period_cast?: number;
  active_status?: number;
  cat_id?: number;
  seller_cats_snapshot?: unknown[];
  root_cid?: number;
  sync_batch_id?: string;
  km_created?: number;
  km_modified?: number;
  pub_state?: string;
  last_writeback_at?: string;
  status?: number;
  skus?: ArchiveSku[];
  cat_paths?: string[];
}

export interface ArchiveQuery extends PageQuery {
  title?: string;
  outer_id?: string;
  root_cid?: number;
  seller_cat_cid?: number;
  pub_state?: string;
  status?: number;
}

export interface SkuPatch {
  id: number;
  properties_name?: string;
  price_output?: number;
  purchase_price?: number;
  weight?: number;
  sku_pic_path?: string;
  active_status?: number;
}

export interface ArchiveUpdateForm {
  title?: string;
  price_output?: number;
  purchase_price?: number;
  weight?: number;
  period_cast?: number;
  pic_path?: string;
  extend_pics?: string[];
  skus?: SkuPatch[];
  new_skus?: SkuCreateItem[];
  sku_sync_id?: string;
}

export interface SkuCreateItem {
  source_sku_id?: string;
  source_spec_name?: string;
  properties_name: string;
  purchase_price?: number;
  weight?: number;
  sku_pic_path?: string;
}

export interface ItemCreateForm {
  source_url?: string;
  source_title?: string;
  auto_mapping?: boolean;
  seller_cat_cid?: number;
  title: string;
  purchase_price?: number;
  weight?: number;
  period_cast?: number;
  pic_path?: string;
  skus: SkuCreateItem[];
}

export interface SyncStatus {
  last_success_at?: string | null;
  hours_since?: number | null;
  stale?: boolean;
}

const ArchiveAPI = {
  saveDelivery(rows: DeliveryRow[]) {
    return request<ApiResponse<{ updated: number }>>({
      url: `${ARCHIVE_API_PATH}/delivery`,
      method: "put",
      data: { rows },
    });
  },
  previewDelivery(file: File) {
    const body = new FormData();
    body.append("file", file);
    return request<ApiResponse<DeliveryPreview>>({
      url: `${ARCHIVE_API_PATH}/delivery-preview`,
      method: "post",
      headers: { "Content-Type": undefined },
      data: body,
    });
  },
  deliveryTemplate() {
    return request<Blob>({
      url: `${ARCHIVE_API_PATH}/delivery-template`,
      method: "get",
      responseType: "blob",
    });
  },
  getSyncStatus() {
    return request<ApiResponse<SyncStatus>>({
      url: `${ARCHIVE_API_PATH}/sync-status`,
      method: "get",
    });
  },

  listRemoteRootCats() {
    return request<ApiResponse<RootCat[]>>({
      url: `${ARCHIVE_API_PATH}/remote-root-cats`,
      method: "get",
    });
  },

  listRootCats() {
    return request<ApiResponse<RootCat[]>>({
      url: `${ARCHIVE_API_PATH}/root-cats`,
      method: "get",
    });
  },

  listCatTree() {
    return request<ApiResponse<SellerCatNode[]>>({
      url: `${ARCHIVE_API_PATH}/cat-tree`,
      method: "get",
    });
  },

  listItems(query: ArchiveQuery) {
    return request<ApiResponse<PageResult<ArchiveItem>>>({
      url: `${ARCHIVE_API_PATH}/list`,
      method: "get",
      params: query,
    });
  },

  manualSync(root_cid: number) {
    // 页面自己会提示「同步完成：N 个商品」，关掉请求层的自动成功提示，否则一次两条
    const config: ExtendedRequestConfig = {
      url: `${ARCHIVE_API_PATH}/manual-sync`,
      method: "post",
      data: { root_cid },
      timeout: 180000,
      showSuccessMessage: false,
    };
    return request<ApiResponse<SyncResult>>(config);
  },

  updateItem(id: number, body: ArchiveUpdateForm) {
    return request<ApiResponse>({
      url: `${ARCHIVE_API_PATH}/update/${id}`,
      method: "put",
      data: body,
      timeout: 60000,
    });
  },

  uploadSkuImage(file: File) {
    const data = new FormData();
    data.append("file", file);
    return request<ApiResponse<{ url: string; path: string }>>({
      url: `${ARCHIVE_API_PATH}/sku-image`,
      method: "post",
      data,
      headers: { "Content-Type": "multipart/form-data" },
      timeout: 60000,
    });
  },

  deactivateItem(id: number) {
    return request<ApiResponse>({
      url: `${ARCHIVE_API_PATH}/delete/${id}`,
      method: "delete",
    });
  },

  setCatPrefix(cid: number, code_prefix: string) {
    return request<ApiResponse<{ cid: number; code_prefix: string }>>({
      url: `${ARCHIVE_API_PATH}/cat-prefix`,
      method: "put",
      data: { cid, code_prefix },
    });
  },

  createItem(body: ItemCreateForm) {
    // 调用方自己提示（带商家编码），关掉请求层的自动成功提示，否则一次两条
    const config: ExtendedRequestConfig = {
      url: `${ARCHIVE_API_PATH}/create`,
      method: "post",
      data: body,
      showSuccessMessage: false,
      timeout: body.source_url ? 600000 : 60000,
    };
    return request<ApiResponse<ItemCreateResult>>(config);
  },
};

export interface ItemCreateResult {
  source_id?: number;
  mapping_state?: string;
  mapping_message?: string;
  id: number;
  sys_item_id: number;
  outer_id: string;
  title: string;
  sku_outer_ids: string[];
}

export default ArchiveAPI;
