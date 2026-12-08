import { request } from "@utils";

const CATEGORY_API_PATH = "/selection/category";

export interface CategoryForm {
  code: string;
  name: string;
  parent_id: number | null;
  sort_order: number;
  status: 0 | 1;
  search_keyword: string | null;
  search_keywords?: string[];
  source: string;
  external_id: string | null;
}

export interface CategoryNode extends Omit<CategoryForm, "parent_id"> {
  id: number;
  parent_code: string | null;
  path_names: string[];
  selectable: boolean;
  children: CategoryNode[];
}

export interface ImportPreview {
  preview_hash: string;
  created: number;
  updated: number;
  rows: {
    code: string;
    name: string;
    action: string;
    path_names: string[];
    status: 0 | 1;
    search_keyword: string | null;
    search_keywords?: string[];
    source: string;
    external_id: string | null;
  }[];
}

const CategoryAPI = {
  tree() {
    return request<ApiResponse<CategoryNode[]>>({ url: `${CATEGORY_API_PATH}/tree` });
  },
  create(data: CategoryForm) {
    const { search_keyword, search_keywords, ...fields } = data;
    return request<ApiResponse<{ id: number; code: string }>>({
      url: `${CATEGORY_API_PATH}/create`,
      method: "post",
      data: {
        ...fields,
        search_keywords: search_keywords ?? (search_keyword ? [search_keyword] : []),
      },
    });
  },
  update(id: number, form: CategoryForm) {
    const data = {
      name: form.name,
      parent_id: form.parent_id,
      sort_order: form.sort_order,
      status: form.status,
      search_keywords: categoryKeywords(form),
      source: form.source,
      external_id: form.external_id,
    };
    return request<ApiResponse>({ url: `${CATEGORY_API_PATH}/update/${id}`, method: "put", data });
  },
  remove(id: number) {
    return request<ApiResponse>({ url: `${CATEGORY_API_PATH}/delete/${id}`, method: "delete" });
  },
  preview(csv_text: string) {
    return request<ApiResponse<ImportPreview>>({
      url: `${CATEGORY_API_PATH}/import/preview`,
      method: "post",
      data: { csv_text },
    });
  },
  apply(csv_text: string, preview_hash: string) {
    return request<ApiResponse>({
      url: `${CATEGORY_API_PATH}/import/apply`,
      method: "post",
      data: { csv_text, preview_hash },
    });
  },
  template() {
    return request<Blob>({ url: `${CATEGORY_API_PATH}/template`, responseType: "blob" });
  },
};

export function flattenCategories(nodes: CategoryNode[]): CategoryNode[] {
  return nodes.flatMap((node) => [node, ...flattenCategories(node.children)]);
}

export function categoryOptions(nodes: CategoryNode[], selectableOnly = false): object[] {
  return nodes.map((node) => ({
    ...node,
    label: node.path_names.join(" / "),
    disabled: selectableOnly && !node.selectable,
    children: categoryOptions(node.children, selectableOnly),
  }));
}

export default CategoryAPI;

export function categoryKeywords(node: {
  search_keyword: string | null;
  search_keywords?: string[];
}): string[] {
  return node.search_keywords ?? (node.search_keyword ? [node.search_keyword] : []);
}
