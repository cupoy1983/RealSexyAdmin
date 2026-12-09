import { request, type ExtendedRequestConfig } from "@utils";

const COST_API_PATH = "/ecommerce/cost";

// 性质用两个字典类型编码（与后端 cost/model.py 常量一致）；字典走管理界面录 + seed 副本。
export const COST_DICT_APPORTION = "ecommerce_cost_type_apportion";
export const COST_DICT_FIXED = "ecommerce_cost_type_fixed";
export const COST_TYPE_OTHER = "other";

export interface CostDetailPageQuery extends PageQuery, UserByQueryParams {
  cost_month?: string;
  nature?: string;
  cost_type?: string;
  store_id?: number;
  tag_id?: number;
  installment_group?: string;
}

export interface CostDetailTable extends BaseType {
  installment_group?: string;
  cost_month?: string;
  period_index?: number;
  periods?: number;
  total_amount?: number;
  amount?: number;
  cost_type?: string;
  nature?: string;
  store_id?: number;
  tag_id?: number;
  source?: string;
  remark?: string;
}

export interface CostDetailForm extends BaseFormType {
  amount?: number;
  periods?: number;
  cost_month?: string;
  cost_type?: string;
  store_id?: number;
  tag_id?: number;
  remark?: string;
}

export interface CostAllocationPageQuery extends PageQuery, UserByQueryParams {
  cost_month?: string;
  store_id?: number;
  cost_detail_id?: number;
}

export interface CostAllocationTable extends BaseType {
  cost_month?: string;
  cost_detail_id?: number;
  store_id?: number;
  allocated_amount?: number;
}

const CostAPI = {
  listCost(query: CostDetailPageQuery) {
    return request<ApiResponse<PageResult<CostDetailTable>>>({
      url: `${COST_API_PATH}/list`,
      method: "get",
      params: query,
    });
  },

  detailCost(id: number) {
    return request<ApiResponse<CostDetailTable>>({
      url: `${COST_API_PATH}/detail/${id}`,
      method: "get",
    });
  },

  createCost(body: CostDetailForm) {
    return request<ApiResponse>({
      url: `${COST_API_PATH}/create`,
      method: "post",
      data: body,
    });
  },

  updateCost(id: number, body: CostDetailForm) {
    return request<ApiResponse>({
      url: `${COST_API_PATH}/update/${id}`,
      method: "put",
      data: body,
    });
  },

  deleteCost(body: number[]) {
    return request<ApiResponse>({
      url: `${COST_API_PATH}/delete`,
      method: "delete",
      data: body,
    });
  },

  listAllocation(query: CostAllocationPageQuery) {
    return request<ApiResponse<PageResult<CostAllocationTable>>>({
      url: `${COST_API_PATH}/allocation/list`,
      method: "get",
      params: query,
    });
  },

  // 手工重摊某月（幂等）：页面自己弹提示，关掉拦截器默认 toast
  reallocate(month: string) {
    const config: ExtendedRequestConfig = {
      url: `${COST_API_PATH}/allocate/${month}`,
      method: "post",
      showSuccessMessage: false,
    };
    return request<ApiResponse>(config);
  },
};

export default CostAPI;
