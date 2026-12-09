<!-- 成本明细：录入总额+期数 → 后端分期落库；性质由字典定，归属控件随性质切换（分摊→自营负责人 / 固定→店铺） -->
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
      include-audit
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
          <FaTableHeaderLeft
            :remove-ids="selectedIds"
            :perm-create="['module_ecommerce:cost:create']"
            :perm-delete="['module_ecommerce:cost:delete']"
            :delete-loading="batchDeleting"
            :create-loading="createLoading"
            @add="handleAdd"
            @delete="handleBatchDelete"
          />
        </template>
      </FaTableHeader>

      <FaTable
        ref="faTableRef"
        :loading="loading"
        :data="data"
        :columns="columns"
        :pagination="pagination"
        @selection-change="onTableSelectionChange"
        @pagination:size-change="handleSizeChange"
        @pagination:current-change="handleCurrentChange"
      />
    </ElCard>

    <FaDialog
      v-model="dialogVisible.visible"
      :title="dialogVisible.title"
      width="640px"
      dialog-class="crud-embed-dialog"
      modal-class="crud-embed-dialog"
      :form-mode="dialogVisible.type"
      :confirm-loading="submitLoading"
      @cancel="handleCloseDialog"
      @close="handleCloseDialog"
      @confirm="handleSubmit()"
    >
      <template v-if="dialogVisible.type === 'detail'">
        <FaDescriptions :column="2" :data="detailFormData" :items="detailItems" max-height="70vh">
          <template #cost_type="{ row }">
            {{ costTypeLabel((row as CostDetailTable).cost_type) }}
          </template>
        </FaDescriptions>
      </template>
      <template v-else>
        <FaForm
          scrollbar
          max-height="70vh"
          :key="formRenderKey"
          ref="dataFormRef"
          v-model="formData"
          :items="dialogFormItems"
          :rules="rules"
          label-suffix=":"
          :label-width="110"
          label-position="right"
          :span="24"
          :gutter="16"
          :show-reset="false"
          :show-submit="false"
          class="crud-dialog-art-form"
        />
      </template>
    </FaDialog>
  </div>
</template>

<script setup lang="ts">
import CostAPI, {
  COST_DICT_APPORTION,
  COST_DICT_FIXED,
  COST_TYPE_OTHER,
  type CostDetailForm,
  type CostDetailTable,
} from "@/api/module_ecommerce/cost";
import StoreAPI, { TagAPI } from "@/api/module_ecommerce/store";
import { useDictStore } from "@stores";
import type { SearchFormItem } from "@/components/forms/fa-search-bar/index.vue";
import type FaSearchBar from "@/components/forms/fa-search-bar/index.vue";
import type { FormItem } from "@/components/forms/fa-form/index.vue";
import FaForm from "@/components/forms/fa-form/index.vue";
import FaTableHeader from "@/components/tables/fa-table-header/index.vue";
import type { FormItemRule } from "element-plus";
import { renderTableOperationCell, resolveStatusColumns, type TableOperationAction } from "@utils";

defineOptions({
  name: "EcommerceCostDetailTab",
  inheritAttrs: false,
});

const dictStore = useDictStore();

const NATURE_OPTIONS = [
  { label: "分摊", value: "apportion" },
  { label: "店铺固定", value: "fixed" },
] as const;

// ─── 字典 / 归属下拉 ───
const apportionDict = computed(() => dictStore.getDictArray(COST_DICT_APPORTION));
const fixedDict = computed(() => dictStore.getDictArray(COST_DICT_FIXED));

const costTypeOptions = computed(() => [
  ...apportionDict.value.map((d) => ({ label: `〔分摊〕${d.dict_label}`, value: d.dict_value })),
  ...fixedDict.value.map((d) => ({ label: `〔固定〕${d.dict_label}`, value: d.dict_value })),
]);

function natureOf(value?: string): "apportion" | "fixed" | undefined {
  if (!value) return undefined;
  if (apportionDict.value.some((d) => d.dict_value === value)) return "apportion";
  if (fixedDict.value.some((d) => d.dict_value === value)) return "fixed";
  return undefined;
}

function costTypeLabel(value?: string): string {
  if (!value) return "—";
  const hit = [...apportionDict.value, ...fixedDict.value].find((d) => d.dict_value === value);
  return hit?.dict_label ?? value;
}

const selfTagOptions = ref<{ label: string; value: number }[]>([]);
const storeOptions = ref<{ label: string; value: number }[]>([]);
const tagNameMap = ref<Record<number, string>>({});
const storeNameMap = ref<Record<number, string>>({});

async function loadOwnershipOptions() {
  // 框架分页参数 page_size 上限 100（app/core/base_schema.py PaginationQueryParam），下拉取全量最多只能一次拿 100 条
  const [tagRes, storeRes] = await Promise.all([
    TagAPI.listTag({ page_no: 1, page_size: 100 }),
    StoreAPI.listStore({ page_no: 1, page_size: 100 }),
  ]);
  const tags = tagRes.data.data?.items ?? [];
  const stores = storeRes.data.data?.items ?? [];
  tagNameMap.value = Object.fromEntries(
    tags.filter((t) => t.id != null).map((t) => [t.id!, t.tag_name ?? ""])
  );
  storeNameMap.value = Object.fromEntries(
    stores.filter((s) => s.id != null).map((s) => [s.id!, s.store_name ?? ""])
  );
  // 分摊只能归集到自营负责人（含系统「自营」归集 tag）；代发不可选
  selfTagOptions.value = tags
    .filter((t) => t.id != null && (t as { business_type?: string }).business_type === "自营")
    .map((t) => ({ label: t.tag_name ?? "", value: t.id! }));
  storeOptions.value = stores
    .filter((s) => s.id != null)
    .map((s) => ({ label: s.store_name ?? "", value: s.id! }));
}

onMounted(async () => {
  await dictStore.getDict([COST_DICT_APPORTION, COST_DICT_FIXED]);
  await loadOwnershipOptions();
});

// ─── 搜索 ───
type CostSearchForm = {
  cost_month?: string;
  nature?: string;
  cost_type?: string;
  created_id?: number;
  updated_id?: number;
  created_time?: string[];
  updated_time?: string[];
};

const searchForm = ref<CostSearchForm>({
  cost_month: undefined,
  nature: undefined,
  cost_type: undefined,
  created_id: undefined,
  updated_id: undefined,
  created_time: undefined,
  updated_time: undefined,
});

const showSearchBar = ref(true);
const searchBarRef = ref<InstanceType<typeof FaSearchBar> | null>(null);
const searchBarRules: Record<string, unknown> = {};

// 搜索栏的成本类型跟随「性质」：选了分摊/固定就只列对应字典项，未选则全列（带 〔分摊〕/〔固定〕 前缀区分）
const searchCostTypeOptions = computed(() => {
  const nature = searchForm.value.nature;
  if (nature === "apportion") {
    return apportionDict.value.map((d) => ({ label: d.dict_label, value: d.dict_value }));
  }
  if (nature === "fixed") {
    return fixedDict.value.map((d) => ({ label: d.dict_label, value: d.dict_value }));
  }
  return costTypeOptions.value;
});

// 切换性质后，若已选成本类型不属于该性质就清掉，避免带着矛盾的筛选条件查询
watch(
  () => searchForm.value.nature,
  () => {
    const ct = searchForm.value.cost_type;
    if (ct && !searchCostTypeOptions.value.some((o) => o.value === ct)) {
      searchForm.value.cost_type = undefined;
    }
  }
);

const searchItems = computed<SearchFormItem[]>(() => [
  {
    label: "归属月",
    key: "cost_month",
    type: "date",
    props: { type: "month", placeholder: "选择归属月", clearable: true, class: "w-full" },
    span: 6,
  },
  {
    label: "性质",
    key: "nature",
    type: "select",
    props: { placeholder: "请选择性质", options: NATURE_OPTIONS, clearable: true },
    span: 6,
  },
  {
    label: "成本类型",
    key: "cost_type",
    type: "select",
    props: {
      placeholder: "请选择成本类型",
      options: searchCostTypeOptions.value,
      clearable: true,
      filterable: true,
    },
    span: 6,
  },
]);

const faTableRef = ref<{ elTableRef?: { clearSelection: () => void } } | null>(null);
const { selectedRows, selectedIds, batchDeleting, onTableSelectionChange } =
  useTableSelection<CostDetailTable>();
const createLoading = ref(false);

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
  refreshCreate,
  refreshUpdate,
  refreshRemove,
} = useTable({
  core: {
    apiFn: CostAPI.listCost,
    apiParams: { page_no: 1, page_size: 10 },
    columnsFactory: resolveStatusColumns<CostDetailTable>(() => [
      { type: "selection", width: 48, fixed: "left" },
      { type: "globalIndex", width: 56, label: "序号" },
      { prop: "cost_month", label: "归属月", width: 100 },
      {
        prop: "cost_type",
        label: "成本类型",
        minWidth: 120,
        showOverflowTooltip: true,
        formatter: (row: CostDetailTable) => costTypeLabel(row.cost_type),
      },
      {
        prop: "nature",
        label: "性质",
        width: 100,
        status: {
          apportion: { type: "warning", text: "分摊" },
          fixed: { type: "success", text: "店铺固定" },
        },
      },
      { prop: "amount", label: "本期金额", width: 110, align: "right" },
      {
        prop: "period_index",
        label: "期序",
        width: 90,
        formatter: (row: CostDetailTable) => `${row.period_index ?? "—"}/${row.periods ?? "—"}`,
      },
      { prop: "total_amount", label: "总额", width: 110, align: "right" },
      {
        prop: "store_id",
        label: "归属",
        minWidth: 140,
        showOverflowTooltip: true,
        formatter: (row: CostDetailTable) =>
          row.nature === "fixed"
            ? (storeNameMap.value[row.store_id ?? -1] ?? `店${row.store_id}`)
            : (tagNameMap.value[row.tag_id ?? -1] ?? `tag${row.tag_id}`),
      },
      { prop: "remark", label: "备注", minWidth: 140, showOverflowTooltip: true },
      {
        prop: "operation",
        label: "操作",
        width: 180,
        fixed: "right",
        align: "center",
        formatter: (row: CostDetailTable) => formatOperationCell(row),
      },
    ]),
  },
});

function buildReplaceParams(p: CostSearchForm): Record<string, unknown> {
  return {
    cost_month: p.cost_month,
    nature: p.nature,
    cost_type: p.cost_type,
    created_id: p.created_id,
    updated_id: p.updated_id,
    created_time:
      Array.isArray(p.created_time) && p.created_time.length === 2 ? p.created_time : undefined,
    updated_time:
      Array.isArray(p.updated_time) && p.updated_time.length === 2 ? p.updated_time : undefined,
  };
}

async function handleSearchBarSearch(params: CostSearchForm) {
  await searchBarRef.value?.validate?.();
  replaceSearchParams(buildReplaceParams(params));
  await getData();
}

async function onResetSearch() {
  searchForm.value = {
    cost_month: undefined,
    nature: undefined,
    cost_type: undefined,
    created_id: undefined,
    updated_id: undefined,
    created_time: undefined,
    updated_time: undefined,
  };
  await resetSearchParams();
}

// ─── 详情 ───
const detailFormData = ref<CostDetailTable>({});
const detailItems: import("@/components/display/fa-descriptions/index.vue").DescriptionsItem[] = [
  { label: "归属月", prop: "cost_month" },
  { label: "成本类型", prop: "cost_type", slot: "cost_type" },
  {
    label: "性质",
    prop: "nature",
    tag: {
      map: {
        apportion: { type: "warning", text: "分摊" },
        fixed: { type: "success", text: "店铺固定" },
      },
    },
  },
  { label: "本期金额", prop: "amount" },
  { label: "期序", prop: "period_index" },
  { label: "总期数", prop: "periods" },
  { label: "总额", prop: "total_amount" },
  { label: "来源", prop: "source" },
  { label: "备注", prop: "remark", span: 2 },
  { label: "创建时间", prop: "created_time" },
  { label: "更新时间", prop: "updated_time" },
];

// ─── 录入表单 ───
const formData = ref<CostDetailForm>({
  id: undefined,
  amount: undefined,
  periods: 1,
  cost_month: undefined,
  cost_type: undefined,
  store_id: undefined,
  tag_id: undefined,
  remark: undefined,
});

const initialFormData: CostDetailForm = {
  id: undefined,
  amount: undefined,
  periods: 1,
  cost_month: undefined,
  cost_type: undefined,
  store_id: undefined,
  tag_id: undefined,
  remark: undefined,
};

const { dialogVisible } = useCrudDialog();

const currentNature = computed(() => natureOf(formData.value.cost_type));

// 切换成本类型时定性质并清掉另一侧归属，避免分摊类带着 store_id（或反之）提交被后端拒
watch(
  () => formData.value.cost_type,
  (val, old) => {
    if (val === old) return;
    const nature = natureOf(val);
    if (nature === "apportion") formData.value.store_id = undefined;
    else if (nature === "fixed") formData.value.tag_id = undefined;
    else {
      formData.value.store_id = undefined;
      formData.value.tag_id = undefined;
    }
  }
);

// 月份只许选到当月（后端 validate_month 权威，这里只是护栏）
function disableFutureMonth(d: Date): boolean {
  const now = new Date();
  return d.getFullYear() * 12 + d.getMonth() > now.getFullYear() * 12 + now.getMonth();
}

const rules = computed<Record<string, FormItemRule[]>>(() => ({
  cost_type: [{ required: true, message: "请选择成本类型", trigger: "change" }],
  amount: [{ required: true, message: "请输入金额", trigger: "blur" }],
  periods: [{ required: true, message: "请输入期数", trigger: "blur" }],
  cost_month: [{ required: true, message: "请选择归属月", trigger: "change" }],
  tag_id:
    currentNature.value === "apportion"
      ? [{ required: true, message: "分摊类必须选择自营负责人", trigger: "change" }]
      : [],
  store_id:
    currentNature.value === "fixed"
      ? [{ required: true, message: "固定类必须选择一家店铺", trigger: "change" }]
      : [],
  remark:
    formData.value.cost_type === COST_TYPE_OTHER
      ? [{ required: true, message: "选「其他」时备注必填", trigger: "blur" }]
      : [],
}));

const dataFormRef = ref<InstanceType<typeof FaForm> | null>(null);
const formRenderKey = ref(0);

const { submitLoading, handleCloseDialog, handleOpenDialog, handleSubmit } =
  useCrudForm<CostDetailForm>({
    formData,
    initialFormData,
    dialogVisible,
    dataFormRef,
    formRenderKey,
    detailApi: CostAPI.detailCost,
    createApi: CostAPI.createCost,
    updateApi: CostAPI.updateCost,
    titles: { create: "录入成本", update: "修改成本", detail: "成本明细详情" },
    detailFormData,
    onCreateSuccess: async () => {
      await refreshCreate();
    },
    onUpdateSuccess: async () => {
      await refreshUpdate();
    },
  });

async function handleAdd() {
  createLoading.value = true;
  try {
    await loadOwnershipOptions();
    await handleOpenDialog("create");
  } finally {
    createLoading.value = false;
  }
}

async function openEditDialog(id: number) {
  await loadOwnershipOptions();
  await handleOpenDialog("update", id);
}

const dialogFormItems = computed<FormItem[]>(() => [
  {
    label: "成本类型",
    key: "cost_type",
    type: "select",
    span: 24,
    props: {
      placeholder: "请选择成本类型",
      options: costTypeOptions.value,
      filterable: true,
      class: "w-full",
    },
  },
  {
    label: "总额",
    key: "amount",
    type: "number",
    span: 12,
    props: {
      precision: 2,
      min: 0.01,
      step: 1,
      controlsPosition: "right",
      class: "w-full",
      placeholder: "正数，最多 2 位小数",
    },
  },
  {
    label: "期数",
    key: "periods",
    type: "number",
    span: 12,
    props: { precision: 0, min: 1, step: 1, controlsPosition: "right", class: "w-full" },
  },
  {
    label: "起始归属月",
    key: "cost_month",
    type: "date",
    span: 12,
    props: {
      type: "month",
      placeholder: "选择月份",
      disabledDate: disableFutureMonth,
      class: "w-full",
    },
  },
  {
    label: "自营负责人",
    key: "tag_id",
    type: "select",
    span: 12,
    hidden: currentNature.value !== "apportion",
    props: {
      placeholder: "分摊归集到自营负责人",
      options: selfTagOptions.value,
      filterable: true,
      clearable: true,
      class: "w-full",
    },
  },
  {
    label: "归属店铺",
    key: "store_id",
    type: "select",
    span: 12,
    hidden: currentNature.value !== "fixed",
    props: {
      placeholder: "固定成本归属一家店",
      options: storeOptions.value,
      filterable: true,
      clearable: true,
      class: "w-full",
    },
  },
  {
    label: "备注",
    key: "remark",
    type: "input",
    span: 24,
    props: {
      type: "textarea",
      rows: 3,
      maxlength: 255,
      showWordLimit: true,
      placeholder: formData.value.cost_type === COST_TYPE_OTHER ? "选「其他」时必填" : "请输入备注",
    },
  },
]);

function buildRowActions(row: CostDetailTable): TableOperationAction[] {
  return [
    {
      key: "detail",
      label: "详情",
      artType: "view",
      perm: "module_ecommerce:cost:detail",
      run: () => {
        if (row.id != null) void handleOpenDialog("detail", row.id);
      },
    },
    {
      key: "edit",
      label: "编辑",
      artType: "edit",
      icon: "ri:edit-2-line",
      perm: "module_ecommerce:cost:update",
      run: () => {
        if (row.id != null) void openEditDialog(row.id);
      },
    },
    {
      key: "delete",
      label: "删除",
      artType: "delete",
      icon: "ri:delete-bin-4-line",
      perm: "module_ecommerce:cost:delete",
      run: () => {
        if (row.id != null) deleteRow(row.id);
      },
    },
  ];
}

function formatOperationCell(row: CostDetailTable) {
  return renderTableOperationCell(buildRowActions(row), {
    wrapperClass: "inline-flex flex-wrap items-center justify-end gap-1 cost-table-actions",
  });
}

async function deleteRow(id: number) {
  try {
    await confirmDelete("确定删除这条成本明细吗？整组分期会一并删除并重摊受影响月份。");
    await CostAPI.deleteCost([id]);
    faTableRef.value?.elTableRef?.clearSelection();
    await refreshRemove();
  } catch {
    // 用户取消
  }
}

async function handleBatchDelete() {
  const ids = selectedIds.value;
  if (ids.length === 0) return;
  try {
    await confirmBatchDelete(
      ids.length,
      selectedRows.value.map((r) => `${r.cost_month ?? ""} ${costTypeLabel(r.cost_type)}`)
    );
    batchDeleting.value = true;
    await CostAPI.deleteCost(ids);
    faTableRef.value?.elTableRef?.clearSelection();
    await refreshRemove();
  } catch {
    // 用户取消
  } finally {
    batchDeleting.value = false;
  }
}
</script>
