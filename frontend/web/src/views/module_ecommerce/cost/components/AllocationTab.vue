<!-- 分摊结果：按月份/店铺查看每店每月间接成本；「重摊本月」手工触发覆盖式重摊（幂等，cost:allocate） -->
<template>
  <div class="fa-full-height">
    <FaSearchBar
      v-show="showSearchBar"
      ref="searchBarRef"
      v-model="searchForm"
      :items="searchItems"
      :rules="searchBarRules"
      :is-expand="false"
      :show-expand="true"
      :show-reset="true"
      :show-search="true"
      :disabled-search="false"
      :default-expanded="false"
      @search="handleSearchBarSearch"
      @reset="onResetSearch"
    />

    <ElCard class="fa-table-card" :style="{ 'margin-top': showSearchBar ? '12px' : '0' }">
      <FaTableHeader
        v-model:columns="columnChecks"
        v-model:showSearchBar="showSearchBar"
        :loading="loading"
        @refresh="refreshData"
      >
        <template #left>
          <FaTableHeaderLeft :remove-ids="[]">
            <ElButton
              v-hasPerm="['module_ecommerce:cost:allocate']"
              type="primary"
              plain
              :disabled="!searchForm.cost_month"
              :loading="reallocating"
              @click="handleReallocate"
            >
              重摊本月
            </ElButton>
          </FaTableHeaderLeft>
        </template>
      </FaTableHeader>

      <FaTable
        ref="faTableRef"
        :loading="loading"
        :data="data"
        :columns="columns"
        :pagination="pagination"
        @pagination:size-change="handleSizeChange"
        @pagination:current-change="handleCurrentChange"
      />
    </ElCard>
  </div>
</template>

<script setup lang="ts">
import CostAPI, { type CostAllocationTable } from "@/api/module_ecommerce/cost";
import StoreAPI from "@/api/module_ecommerce/store";
import type { SearchFormItem } from "@/components/forms/fa-search-bar/index.vue";
import type FaSearchBar from "@/components/forms/fa-search-bar/index.vue";
import FaTableHeader from "@/components/tables/fa-table-header/index.vue";
import { resolveStatusColumns } from "@utils";

defineOptions({
  name: "EcommerceAllocationTab",
  inheritAttrs: false,
});

const storeNameMap = ref<Record<number, string>>({});
const storeOptions = ref<{ label: string; value: number }[]>([]);

async function loadStores() {
  // 框架分页参数 page_size 上限 100（app/core/base_schema.py PaginationQueryParam）
  const res = await StoreAPI.listStore({ page_no: 1, page_size: 100 });
  const stores = res.data.data?.items ?? [];
  storeNameMap.value = Object.fromEntries(
    stores.filter((s) => s.id != null).map((s) => [s.id!, s.store_name ?? ""])
  );
  storeOptions.value = stores
    .filter((s) => s.id != null)
    .map((s) => ({ label: s.store_name ?? "", value: s.id! }));
}

onMounted(loadStores);

type AllocationSearchForm = { cost_month?: string; store_id?: number };

const searchForm = ref<AllocationSearchForm>({ cost_month: undefined, store_id: undefined });
const showSearchBar = ref(true);
const searchBarRef = ref<InstanceType<typeof FaSearchBar> | null>(null);
const searchBarRules: Record<string, unknown> = {};

function disableFutureMonth(d: Date): boolean {
  const now = new Date();
  return d.getFullYear() * 12 + d.getMonth() > now.getFullYear() * 12 + now.getMonth();
}

const searchItems = computed<SearchFormItem[]>(() => [
  {
    label: "归属月",
    key: "cost_month",
    type: "date",
    props: { type: "month", placeholder: "选择月份", disabledDate: disableFutureMonth },
    span: 6,
  },
  {
    label: "店铺",
    key: "store_id",
    type: "select",
    props: {
      placeholder: "请选择店铺",
      options: storeOptions.value,
      clearable: true,
      filterable: true,
    },
    span: 6,
  },
]);

const faTableRef = ref<unknown>(null);

const {
  columns,
  columnChecks,
  data,
  loading,
  pagination,
  getData,
  replaceSearchParams,
  resetSearchParams,
  handleSizeChange,
  handleCurrentChange,
  refreshData,
} = useTable({
  core: {
    apiFn: CostAPI.listAllocation,
    apiParams: { page_no: 1, page_size: 10 },
    columnsFactory: resolveStatusColumns<CostAllocationTable>(() => [
      { type: "globalIndex", width: 56, label: "序号" },
      { prop: "cost_month", label: "归属月", width: 100 },
      {
        prop: "store_id",
        label: "店铺",
        minWidth: 160,
        showOverflowTooltip: true,
        formatter: (row: CostAllocationTable) =>
          storeNameMap.value[row.store_id ?? -1] ?? `店${row.store_id}`,
      },
      { prop: "allocated_amount", label: "分摊金额", width: 130, align: "right" },
      { prop: "cost_detail_id", label: "成本明细ID", width: 120 },
      {
        prop: "created_time",
        label: "创建时间",
        width: 168,
        sortable: true,
        showOverflowTooltip: true,
      },
    ]),
  },
});

async function handleSearchBarSearch(params: AllocationSearchForm) {
  await searchBarRef.value?.validate?.();
  replaceSearchParams({ cost_month: params.cost_month, store_id: params.store_id });
  await getData();
}

async function onResetSearch() {
  searchForm.value = { cost_month: undefined, store_id: undefined };
  await resetSearchParams();
}

const reallocating = ref(false);

async function handleReallocate() {
  const month = searchForm.value.cost_month;
  if (!month) return;
  try {
    await confirmAction(`确定覆盖式重摊 ${month} 的全部间接成本吗？（幂等，可重复执行）`);
    reallocating.value = true;
    await CostAPI.reallocate(month);
    ElMessage.success(`${month} 重摊完成`);
    await refreshData();
  } catch {
    // 用户取消
  } finally {
    reallocating.value = false;
  }
}
</script>
