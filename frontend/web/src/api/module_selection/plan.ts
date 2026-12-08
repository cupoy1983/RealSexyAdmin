import { request } from "@utils";

export interface CollectionPlanForm {
  revision: number;
  enabled: boolean;
  daily_target: number;
  category_ids: number[];
}

export interface CollectionPlan extends CollectionPlanForm {
  business_day: string;
  timezone: string;
  unique_products: number;
  raw_observations: number;
  duplicates: number;
  remaining: number;
  state: string;
  paused_reason: string | null;
  active_task_id: number | null;
  subplans: {
    id: string;
    category_id: number;
    name: string;
    keyword: string;
    state: string;
    reason: string | null;
    exhausted: boolean;
    next_page: number;
    active_task_id: number | null;
  }[];
  categories: {
    id: number;
    name: string;
    reason: string | null;
    exhausted: boolean;
    next_page: number;
  }[];
}

const PlanAPI = {
  detail() {
    return request<ApiResponse<CollectionPlan>>({ url: "/selection/research-task/plan" });
  },
  save(data: CollectionPlanForm) {
    return request<ApiResponse<CollectionPlan>>({
      url: "/selection/research-task/plan",
      method: "put",
      data,
    });
  },
};

export default PlanAPI;
