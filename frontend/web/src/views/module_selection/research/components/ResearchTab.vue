<template>
  <div class="fa-full-height">
    <FaSearchBar
      v-model="search"
      :items="searchItems"
      :is-expand="false"
      @search="searchTasks"
      @reset="resetSearch"
    />
    <ElCard class="fa-table-card selection-table-card" style="margin-top: 12px">
      <ElSpace class="selection-toolbar" wrap>
        <ElButton
          v-hasPerm="['module_selection:research:access']"
          type="primary"
          @click="openCreate"
        >
          新建类目研究
        </ElButton>
        <ElButton :loading="loading" @click="load">刷新</ElButton>
        <ElButton @click="emit('manageCategories')">管理类目</ElButton>
        <ElText type="info">Amazon 美国站 · 团队共享 · 独立采集端执行</ElText>
      </ElSpace>
      <ElTable
        v-loading="loading"
        :data="rows"
        class="selection-data-table"
        height="100%"
        style="margin-top: 12px"
      >
        <ElTableColumn prop="id" label="任务 ID" width="90" />
        <ElTableColumn label="来源" width="90">
          <template #default="{ row }">{{
            row.origin === "tracking"
              ? "竞品跟踪"
              : row.origin === "maintenance"
                ? "商品维护"
                : row.origin === "automatic"
                  ? "自动计划"
                  : "手动创建"
          }}</template>
        </ElTableColumn>
        <ElTableColumn label="研究类目（创建时）" min-width="240">
          <template #default="{ row }">{{
            categoryLabel(row.category_path, row.direction)
          }}</template>
        </ElTableColumn>
        <ElTableColumn label="搜索关键词" min-width="180">
          <template #default="{ row }">{{ row.request.keyword }}</template>
        </ElTableColumn>
        <ElTableColumn label="状态" width="120">
          <template #default="{ row }">{{ statusLabel(row.status) }}</template>
        </ElTableColumn>
        <ElTableColumn prop="owner_id" label="负责人 ID" width="110" />
        <ElTableColumn label="创建时间（北京时间）" width="210">
          <template #default="{ row }">{{ formatSelectionTime(row.created_time) }}</template>
        </ElTableColumn>
        <ElTableColumn label="操作" width="230" fixed="right">
          <template #default="{ row }">
            <ElButton link type="primary" @click="openDetail(row.id)">查看批次</ElButton>
            <ElButton
              v-if="canRetry(row as ResearchTask)"
              link
              type="primary"
              :disabled="busy"
              @click="transition(row.id, 'retry')"
              >重试</ElButton
            >
            <ElButton
              v-if="['queued', 'running'].includes(row.status)"
              link
              type="warning"
              :disabled="busy"
              @click="transition(row.id, 'cancel')"
              >取消</ElButton
            >
          </template>
        </ElTableColumn>
      </ElTable>
      <FaPagination
        v-model:page="page"
        v-model:limit="limit"
        class="selection-pagination"
        :total="total"
        @pagination="load"
      />
    </ElCard>

    <ElDialog
      v-model="createVisible"
      title="新建类目研究"
      width="560px"
      :close-on-click-modal="false"
    >
      <ElForm
        ref="formRef"
        :model="form"
        :rules="rules"
        label-width="110px"
        @submit.prevent="submit"
      >
        <ElFormItem label="研究类目" prop="category_id">
          <ElTreeSelect
            v-model="form.category_id"
            :data="categoryTreeOptions"
            :props="{ label: 'label', children: 'children', disabled: 'disabled' }"
            node-key="id"
            check-strictly
            filterable
            clearable
            :render-after-expand="false"
            placeholder="选择大类或子类"
            style="width: 100%"
          />
        </ElFormItem>
        <ElAlert
          v-if="!categories.length"
          title="请先到类目管理建立或导入类目，再创建研究任务。"
          type="info"
          :closable="false"
        />
        <ElFormItem
          label="搜索关键词"
          prop="keyword"
          :required="!defaultKeyword"
          :error="keywordError"
        >
          <ElInput
            v-model="form.keyword"
            maxlength="160"
            :placeholder="
              defaultKeyword
                ? `留空使用默认关键词：${defaultKeyword}`
                : '必填：请输入本次搜索关键词'
            "
          />
          <ElText v-if="form.category_id && !defaultKeyword" type="info">
            该类目尚无默认关键词；本次任务创建成功后，会将填写的关键词保存为默认值。
          </ElText>
          <ElSpace v-if="defaultKeywords.length > 1" wrap style="margin-top: 8px">
            <ElText type="info">选用一条默认关键词：</ElText>
            <ElButton
              v-for="word in defaultKeywords"
              :key="word"
              size="small"
              @click="form.keyword = word"
              >{{ word }}</ElButton
            >
          </ElSpace>
        </ElFormItem>
        <ElFormItem label="目标市场"><ElText>Amazon 美国站（英文、美元）</ElText></ElFormItem>
        <ElFormItem label="美国配送邮编" prop="postal_code"
          ><ElInput v-model="form.postal_code" maxlength="5"
        /></ElFormItem>
        <ElFormItem label="最多搜索页数"
          ><ElInputNumber v-model="form.max_pages" :min="1" :max="3"
        /></ElFormItem>
        <ElFormItem label="最多商品数"
          ><ElInputNumber v-model="form.max_products" :min="1" :max="20"
        /></ElFormItem>
        <ElFormItem label="访问间隔／秒"
          ><ElInputNumber v-model="form.interval_seconds" :min="5" :max="60" />
          <ElText type="info">采集端主动导航至少间隔 5 秒；填写更长时间时按填写值执行。</ElText>
        </ElFormItem>
      </ElForm>
      <template #footer>
        <ElButton @click="createVisible = false">关闭</ElButton>
        <ElButton type="primary" :loading="busy" @click="submit">创建并等待采集</ElButton>
      </template>
    </ElDialog>

    <ElDrawer v-model="detailVisible" title="研究任务与商品观测" size="90%">
      <div v-loading="detailLoading">
        <template v-if="detail">
          <ElDescriptions :column="3" border>
            <ElDescriptionsItem label="任务 ID">{{ detail.id }}</ElDescriptionsItem>
            <ElDescriptionsItem label="创建时类目">{{
              categoryLabel(detail.category_path, detail.direction)
            }}</ElDescriptionsItem>
            <ElDescriptionsItem label="关键词">{{ detail.request.keyword }}</ElDescriptionsItem>
            <ElDescriptionsItem label="状态">{{ statusLabel(detail.status) }}</ElDescriptionsItem>
            <ElDescriptionsItem label="目标市场">Amazon 美国站</ElDescriptionsItem>
            <ElDescriptionsItem label="配送邮编">{{
              detail.request.postal_code
            }}</ElDescriptionsItem>
            <ElDescriptionsItem label="负责人 ID">{{ detail.owner_id }}</ElDescriptionsItem>
          </ElDescriptions>
          <ElAlert
            v-if="!detail.category_id"
            title="这是未关联类目的历史任务。原文和观测继续保留；再次研究时请选择类目新建任务。"
            type="info"
            :closable="false"
          />
          <ElAlert
            v-if="['tracking', 'maintenance'].includes(detail.origin)"
            title="这是竞品跟踪任务。恢复采集请在商品与竞品跟踪页检查并保存配置；若任务租约已过期，先取消该任务再恢复。"
            type="info"
            :closable="false"
          />
          <ElSpace wrap style="margin: 12px 0">
            <ElButton @click="openDetail(detail.id)">刷新批次</ElButton>
            <ElButton
              v-if="canRetry(detail)"
              type="warning"
              :loading="busy"
              @click="transition(detail.id, 'retry')"
              >{{ detail.status === "running" ? "租约已过期，人工重试" : "重新发起采集" }}</ElButton
            >
            <ElButton
              v-if="detail.origin === 'automatic' && detail.status !== 'completed'"
              @click="emit('openPlan')"
              >查看采集计划</ElButton
            >
          </ElSpace>
          <ElAlert
            v-if="detail.status === 'queued'"
            type="info"
            :closable="false"
            title="任务已在队列中。执行端领取后会生成新批次，新批次需要人工验证时会显示接管入口。"
          />
          <AssistancePanel
            v-if="detailVisible"
            :key="`${detail.id}:${detail.runs?.[0]?.id ?? 0}:${showBatchProgress}`"
            :task-id="detail.id"
            :run-id="detail.runs?.[0]?.id"
            :active="showBatchProgress"
          />
          <ElAlert
            title="近期购买提示与排名属于平台展示信号，不代表精确成交销量。缺失字段表示本次未取得证据。"
            type="info"
            :closable="false"
          />
          <ElEmpty
            v-if="!detail.runs?.length"
            description="等待独立采集端领取任务，可稍后刷新查看"
          />
          <ElCollapse v-model="expandedRuns" style="margin-top: 12px">
            <ElCollapseItem
              v-for="run in detail.runs"
              :key="run.id"
              :name="run.id"
              :title="`批次 ${run.id} · ${statusLabel(run.status)}`"
            >
              <TimeoutDiagnostic
                v-if="run.status !== 'running' && run.dispatch_state &&
                  run.result?.issues?.some(issue => issue.code === 'navigation_timeout')"
                :task-id="detail.id"
                :run-id="run.id"
              />
              <ElAlert
                v-if="run.status !== 'running' && run.result?.assistance_requested && !run.result?.assistance_resolved"
                type="info"
                :closable="false"
                title="此批次已结束，原接管会话已关闭。请在上方查看任务状态和可用的恢复操作。"
              />
              <ElText
                >执行账号 ID：{{ run.worker_id }}；租约截止（北京时间）：{{
                  formatSelectionTime(run.lease_until)
                }}</ElText
              >
              <template v-if="run.result">
                <ElText>
                  商品 {{ run.result.products.length }} 个；详情完成
                  {{
                    run.result.products.filter((product) => product.detail_status === "completed")
                      .length
                  }}
                  个； 异常 {{ run.result.issues.length }} 项； 人工处理：{{
                    run.result.assistance_requested
                      ? run.result.assistance_resolved
                        ? "已处理并复核"
                        : "曾请求，未解决"
                      : "未请求"
                  }}
                </ElText>
                <p>
                  采集时间（北京时间）：{{ formatSelectionTime(run.result.started_at) }} ～
                  {{ formatSelectionTime(run.result.finished_at) }}；配送确认：{{
                    run.result.delivery_verified ? "已确认" : "未确认"
                  }}
                  {{ run.result.delivery_text }}
                </p>
                <ElAlert
                  v-for="(issue, index) in run.result.issues"
                  :key="index"
                  type="warning"
                  :closable="false"
                  :title="`${issue.stage} / ${issue.code}：${issue.message}${issue.asin ? `（${issue.asin}）` : ''}`"
                  :description="
                    issue.diagnostic_ref
                      ? `异常现场已保存，诊断编号：${issue.diagnostic_ref}`
                      : undefined
                  "
                  style="margin-bottom: 8px"
                />
                <ElTable :data="run.result.products" border>
                  <ElTableColumn label="数据来源" width="140">
                    <template #default="{ row }">{{
                      row.data_source === "amazon" || !row.data_source
                        ? "Amazon 页面"
                        : row.data_source
                    }}</template>
                  </ElTableColumn>
                  <ElTableColumn label="商品" min-width="250">
                    <template #default="{ row }">
                      <ElLink
                        :href="`https://www.amazon.com/dp/${row.asin}`"
                        target="_blank"
                        rel="noopener noreferrer"
                        >{{ row.title || row.asin }}</ElLink
                      >
                      <div>
                        <ElText type="info">{{ row.asin }}</ElText>
                      </div>
                    </template>
                  </ElTableColumn>
                  <ElTableColumn label="价格" width="120"
                    ><template #default="{ row }">{{
                      row.price === null ? "未取得" : `${row.currency ?? ""} ${row.price}`
                    }}</template></ElTableColumn
                  >
                  <ElTableColumn label="评分／评论数" width="150"
                    ><template #default="{ row }"
                      >{{ row.rating ?? "未取得" }} ／ {{ row.review_count ?? "未取得" }}</template
                    ></ElTableColumn
                  >
                  <ElTableColumn prop="recent_purchase_raw" label="近期购买原文" min-width="160" />
                  <ElTableColumn prop="rank_raw" label="排名原文" min-width="200" />
                  <ElTableColumn label="详情采集" width="120"
                    ><template #default="{ row }">{{
                      detailStatusLabel(row.detail_status)
                    }}</template></ElTableColumn
                  >
                  <ElTableColumn label="质量提示" min-width="180">
                    <template #default="{ row }">{{
                      qualityLabel(row.quality_flags, row.missing_fields)
                    }}</template>
                  </ElTableColumn>
                  >
                  <ElTableColumn label="缺失字段" min-width="180"
                    ><template #default="{ row }">{{
                      row.missing_fields.join("、") || "无"
                    }}</template></ElTableColumn
                  >
                  <ElTableColumn label="观测时间（北京时间）" width="210">
                    <template #default="{ row }">{{
                      formatSelectionTime(row.observed_at)
                    }}</template>
                  </ElTableColumn>
                </ElTable>
              </template>
              <ElEmpty
                v-else
                :description="
                  run.lease_expired
                    ? run.dispatch_state
                      ? '执行端租约已过期，等待独立采集端恢复'
                      : '执行端租约已过期，可人工重试'
                    : '本批次尚未回传结果'
                "
              />
            </ElCollapseItem>
          </ElCollapse>
        </template>
      </div>
    </ElDrawer>
  </div>
</template>

<script setup lang="ts">
import AssistancePanel from "./AssistancePanel.vue";
import TimeoutDiagnostic from "./TimeoutDiagnostic.vue";
import { formatSelectionTime } from "../time";
import { ElForm, ElFormItem, type FormInstance, type FormRules } from "element-plus";
import type { SearchFormItem } from "@/components/forms/fa-search-bar/index.vue";
import ResearchAPI, { type ResearchForm, type ResearchTask } from "@/api/module_selection/research";
import CategoryAPI, {
  categoryOptions,
  categoryKeywords,
  flattenCategories,
  type CategoryNode,
} from "@/api/module_selection/category";

defineOptions({ name: "SelectionResearchTab", inheritAttrs: false });
const emit = defineEmits<{ manageCategories: []; openPlan: [] }>();
const categories = ref<CategoryNode[]>([]);
const defaultKeywords = computed(() => {
  const node = flattenCategories(categories.value).find(
    (node) => node.id === form.value.category_id
  );
  return node ? categoryKeywords(node) : [];
});
const defaultKeyword = computed(() => defaultKeywords.value[0] ?? "");
const categoryTreeOptions = computed(() => categoryOptions(categories.value, true));
const categoryLabel = (path: ResearchTask["category_path"], direction: string) =>
  path?.map((node) => node.name).join(" / ") || `${direction}（未关联类目）`;

const labels: Record<string, string> = {
  queued: "等待采集",
  running: "采集中",
  completed: "已完成",
  partial: "部分完成",
  blocked: "访问受阻",
  failed: "执行失败",
  cancelled: "已取消",
  expired: "租约过期",
};
const statusLabel = (status: string) => labels[status] ?? status;
function canRetry(task: ResearchTask) {
  if (!task.category_id || ["tracking", "maintenance"].includes(task.origin)) return false;
  if (task.status === "running") {
    const run = task.runs?.[0];
    return Boolean(run?.lease_expired && !run.dispatch_state);
  }
  return !["queued", "completed"].includes(task.status);
}
const detailStatuses: Record<string, string> = {
  not_requested: "尚未采集",
  completed: "已完成",
  failed: "采集失败",
  blocked: "访问受阻",
};
const detailStatusLabel = (status: string) => detailStatuses[status] ?? status;
const qualityLabel = (flags: string[] | undefined, missing: string[]) => {
  const values = flags ?? (missing.length ? ["missing_fields"] : []);
  const names: Record<string, string> = {
    missing_fields: "部分字段缺失",
    detail_failed: "详情采集失败",
    detail_blocked: "详情访问受阻",
  };
  return values.length ? values.map((flag) => names[flag] ?? flag).join("、") : "未发现采集异常";
};
const search = ref<{ keyword?: string; status?: string; category_id?: number }>({});
const searchItems = computed<SearchFormItem[]>(() => [
  { key: "keyword", label: "研究方向", type: "input", placeholder: "搜索类目或子方向", span: 8 },
  {
    key: "category_id",
    label: "关联类目",
    type: "select",
    span: 8,
    props: {
      clearable: true,
      filterable: true,
      options: flattenCategories(categories.value).map((node) => ({
        value: node.id,
        label: node.path_names.join(" / "),
      })),
    },
  },
  {
    key: "status",
    label: "任务状态",
    type: "select",
    span: 8,
    props: {
      clearable: true,
      options: Object.entries(labels)
        .filter(([value]) => value !== "expired")
        .map(([value, label]) => ({ value, label })),
    },
  },
]);
const rows = ref<ResearchTask[]>([]);
const page = ref(1);
const limit = ref(10);
const total = ref(0);
const loading = ref(false);
const busy = ref(false);
const createVisible = ref(false);
const detailVisible = ref(false);
const detailLoading = ref(false);
const detail = ref<ResearchTask>();
const showBatchProgress = computed(() => {
  const run = detail.value?.runs?.[0];
  return detail.value?.status === "running" && Boolean(run && (run.dispatch_state || !run.lease_expired));
});
const expandedRuns = ref<number[]>([]);
const formRef = ref<FormInstance>();
const emptyForm = (): ResearchForm => ({
  category_id: undefined,
  keyword: "",
  platform: "amazon",
  country: "US",
  postal_code: "10001",
  max_pages: 2,
  max_products: 5,
  interval_seconds: 5,
});
const form = ref<ResearchForm>(emptyForm());
const keywordError = ref("");
const missingKeywordMessage = "请填写搜索关键词，任务创建成功后将保存为该类目的默认值";
const hasEffectiveKeyword = computed(() => !!(form.value.keyword.trim() || defaultKeyword.value));
const rules: FormRules<ResearchForm> = {
  category_id: [{ required: true, message: "请选择已建立的类目", trigger: "change" }],
  keyword: [
    {
      validator: (_rule, value, callback) => {
        if (!hasEffectiveKeyword.value) {
          callback(new Error(missingKeywordMessage));
        } else callback();
      },
      trigger: ["blur", "change"],
    },
  ],
  postal_code: [
    { required: true, pattern: /^\d{5}$/, message: "请填写五位美国邮编", trigger: "blur" },
  ],
};
watch(
  () => form.value.category_id,
  (id) => {
    form.value.keyword =
      flattenCategories(categories.value).find((node) => node.id === id)?.search_keyword ?? "";
    keywordError.value = "";
    formRef.value?.clearValidate("keyword");
  }
);
watch(
  () => form.value.keyword,
  () => {
    if (hasEffectiveKeyword.value) keywordError.value = "";
  }
);
async function loadCategories() {
  categories.value = (await CategoryAPI.tree()).data.data;
}
async function openCreate() {
  await loadCategories();
  form.value = emptyForm();
  formRef.value?.clearValidate();
  createVisible.value = true;
}

async function load() {
  loading.value = true;
  try {
    const response = await ResearchAPI.list({
      page_no: page.value,
      page_size: limit.value,
      ...search.value,
    });
    rows.value = response.data.data.items;
    total.value = response.data.data.total;
  } finally {
    loading.value = false;
  }
}
function searchTasks() {
  page.value = 1;
  return load();
}
function resetSearch() {
  search.value = {};
  return searchTasks();
}
async function submit() {
  if (busy.value) return;
  keywordError.value = hasEffectiveKeyword.value ? "" : missingKeywordMessage;
  if (keywordError.value || !(await formRef.value?.validate().catch(() => false))) return;
  busy.value = true;
  try {
    await ResearchAPI.create(form.value);
    createVisible.value = false;
    form.value = emptyForm();
    await Promise.all([searchTasks(), loadCategories()]);
  } catch {
    // 请求层已显示业务／网络错误；本地消费拒绝，避免再次进入 Vue 组件异常处理。
  } finally {
    busy.value = false;
  }
}
let detailRequest = 0;
async function openDetail(id: number) {
  const requestId = ++detailRequest;
  if (detail.value?.id !== id) detail.value = undefined;
  detailVisible.value = true;
  detailLoading.value = true;
  try {
    const response = await ResearchAPI.detail(id);
    if (requestId !== detailRequest || !detailVisible.value) return;
    detail.value = response.data.data;
    expandedRuns.value = detail.value.runs?.[0] ? [detail.value.runs[0].id] : [];
  } finally {
    if (requestId === detailRequest) detailLoading.value = false;
  }
}
async function transition(id: number, action: "retry" | "cancel") {
  if (busy.value) return;
  const confirmed = await ElMessageBox.confirm(
    action === "retry"
      ? "重新排队会建立新的执行批次，已有观测继续保留。是否继续？"
      : "取消后停止接收本次执行的结果，已有历史批次继续保留。是否继续？",
    "确认操作"
  ).catch(() => false);
  if (!confirmed) return;
  busy.value = true;
  try {
    await ResearchAPI.transition(id, action);
    await load();
    if (detailVisible.value && detail.value?.id === id) await openDetail(id);
  } finally {
    busy.value = false;
  }
}
watch(
  () => [detailVisible.value, detail.value?.id, detail.value?.status] as const,
  ([visible, id, status], _previous, onCleanup) => {
    if (!visible || !id || (status !== "queued" && status !== "running")) return;
    const taskId = id;
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout>;
    async function refreshDetail() {
      try {
        if (!detailLoading.value) {
          const requestId = detailRequest;
          const { data } = await ResearchAPI.detail(taskId);
          if (!cancelled && requestId === detailRequest) {
            const latestRun = data.data.runs?.[0]?.id;
            if (latestRun && latestRun !== detail.value?.runs?.[0]?.id)
              expandedRuns.value = [latestRun];
            detail.value = data.data;
          }
        }
      } catch {
        // Keep the entry available during transient request errors.
      } finally {
        if (!cancelled) timer = setTimeout(refreshDetail, 4000);
      }
    }
    timer = setTimeout(refreshDetail, 4000);
    onCleanup(() => {
      cancelled = true;
      clearTimeout(timer);
    });
  }
);
onMounted(() => Promise.all([load(), loadCategories()]));
</script>
