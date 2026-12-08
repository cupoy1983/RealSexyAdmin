<template>
  <ElCard v-loading="loading">
    <ElAlert
      title="按商品与配送邮编展示最新观测。研究类目和关键词表示发现来源；缺失字段不代表零。价格为 USD，时间为北京时间。"
      type="info"
      :closable="false"
    />
    <ElTabs v-model="mode" @tab-change="refresh">
      <ElTabPane label="商品筛选与比较" name="products">
        <ElForm inline @submit.prevent="search">
          <ElFormItem label="商品"
            ><ElInput v-model="filters.text" placeholder="标题或 ASIN" clearable
          /></ElFormItem>
          <ElFormItem label="研究类目"
            ><ElTreeSelect
              v-model="filters.category_id"
              :data="categoryOptions"
              check-strictly
              clearable
              filterable
          /></ElFormItem>
          <ElFormItem label="来源关键词"
            ><ElInput v-model="filters.keyword" clearable
          /></ElFormItem>
          <ElFormItem label="配送邮编"
            ><ElInput v-model="filters.postal_code" maxlength="5" clearable
          /></ElFormItem>
          <ElFormItem label="价格下限"
            ><ElInputNumber v-model="filters.price_min" :min="0" :precision="2"
          /></ElFormItem>
          <ElFormItem label="价格上限"
            ><ElInputNumber v-model="filters.price_max" :min="0" :precision="2"
          /></ElFormItem>
          <ElFormItem label="最低评分"
            ><ElInputNumber v-model="filters.rating_min" :min="0" :max="5" :step="0.5"
          /></ElFormItem>
          <ElFormItem label="评论数下限"
            ><ElInputNumber v-model="filters.reviews_min" :min="0"
          /></ElFormItem>
          <ElFormItem label="评论数上限"
            ><ElInputNumber v-model="filters.reviews_max" :min="0"
          /></ElFormItem>
          <ElFormItem label="跟踪"
            ><ElSelect v-model="filters.watching" clearable style="width: 120px"
              ><ElOption label="已启用" :value="true" /><ElOption
                label="未启用"
                :value="false" /></ElSelect
          ></ElFormItem>
          <ElFormItem label="维护级别"
            ><ElSelect v-model="filters.tier" clearable style="width: 140px"
              ><ElOption label="重点竞品" value="focus" /><ElOption
                label="候选商品"
                value="candidate" /><ElOption label="普通商品" value="ordinary" /></ElSelect
          ></ElFormItem>
          <ElFormItem
            ><ElButton native-type="submit" type="primary">查询</ElButton
            ><ElButton @click="reset">重置</ElButton></ElFormItem
          >
        </ElForm>
        <ElSpace wrap
          ><ElButton
            :disabled="selected.length < 2 || selected.length > 10"
            @click="comparison = [...selected]"
            >比较所选（{{ selected.length }}／10）</ElButton
          ><ElButton @click="openWatch()">新增竞品跟踪</ElButton
          ><ElButton @click="refresh">刷新</ElButton></ElSpace
        >
        <ElTable
          :key="tableVersion"
          :data="items"
          row-key="id"
          @selection-change="selected = $event"
        >
          <ElTableColumn type="selection" width="45" />
          <ElTableColumn label="商品" min-width="360">
            <template #default="{ row }"
              ><ProductIdentity :asin="row.asin" :title="row.title" :image-url="row.image_url"
            /></template>
          </ElTableColumn>
          <ElTableColumn prop="postal_code" label="配送邮编" width="100" />
          <ElTableColumn label="价格（USD）" width="120"
            ><template #default="{ row }">{{ row.price ?? "缺失" }}</template></ElTableColumn
          >
          <ElTableColumn label="评分" width="80"
            ><template #default="{ row }">{{ row.rating ?? "缺失" }}</template></ElTableColumn
          >
          <ElTableColumn label="评论数" width="100"
            ><template #default="{ row }">{{ row.review_count ?? "缺失" }}</template></ElTableColumn
          >
          <ElTableColumn label="数据更新时间／维护状态" min-width="240"
            ><template #default="{ row }"><MaintenanceStatus :status="row.maintenance" /></template
          ></ElTableColumn>
          <ElTableColumn label="维护级别" width="150"
            ><template #default="{ row }"
              ><ElSelect
                :model-value="row.maintenance?.tier || row.watch?.tier || 'ordinary'"
                :disabled="!row.maintenance?.in_scope || !!changingAsin"
                @change="setTier(row as ProductSnapshot, $event)"
                ><ElOption label="重点竞品" value="focus" /><ElOption
                  label="候选商品"
                  value="candidate" /><ElOption
                  label="普通商品"
                  value="ordinary" /></ElSelect></template
          ></ElTableColumn>
          <ElTableColumn label="详情状态" width="130"
            ><template #default="{ row }">{{
              detailLabels[row.detail_status] || row.detail_status
            }}</template></ElTableColumn
          >
          <ElTableColumn label="操作" width="160" fixed="right"
            ><template #default="{ row }"
              ><ElButton link type="primary" @click="openHistory(row as ProductSnapshot)"
                >历史</ElButton
              ><ElButton link type="primary" @click="openWatch(row as ProductSnapshot)"
                >跟踪</ElButton
              ><ElButton
                v-if="row.maintenance?.in_scope && row.maintenance?.state === 'paused'"
                link
                type="warning"
                :disabled="!!changingAsin"
                @click="setTier(row as ProductSnapshot, row.maintenance.tier, true)"
                >检查后补采</ElButton
              ></template
            ></ElTableColumn
          >
        </ElTable>
        <ElPagination
          v-model:current-page="filters.page_no"
          :page-size="filters.page_size"
          :total="total"
          layout="total, prev, pager, next"
          @current-change="loadProducts"
        />
      </ElTabPane>
      <ElTabPane label="竞品跟踪清单" name="watches">
        <ElAlert
          title="把重点商品加入清单，按设定周期自动复采，对照价格、类目排名和评论数的变化。点击图片可放大，点击 ASIN 可查看 Amazon 商品页。"
          type="info"
          :closable="false"
          style="margin-bottom: 12px"
        />
        <ElSpace
          ><ElButton @click="openWatch()">新增竞品跟踪</ElButton
          ><ElButton @click="refresh">刷新</ElButton></ElSpace
        >
        <ElTable
          :data="watches.filter((row) => !row.managed && (!row.tier || row.tier === 'focus'))"
        >
          <ElTableColumn label="跟踪商品" min-width="360"
            ><template #default="{ row }"
              ><ProductIdentity
                :asin="row.asin"
                :title="row.product?.title"
                :image-url="row.product?.image_url" /></template></ElTableColumn
          ><ElTableColumn prop="postal_code" label="配送邮编" />
          <ElTableColumn label="最新价格（USD）" width="140"
            ><template #default="{ row }">{{
              row.product?.price ?? "暂无数据"
            }}</template></ElTableColumn
          >
          <ElTableColumn label="评论数" width="100"
            ><template #default="{ row }">{{
              row.product?.review_count ?? "暂无数据"
            }}</template></ElTableColumn
          >
          <ElTableColumn label="BSR／排名类目" min-width="190"
            ><template #default="{ row }">{{
              row.product ? rankText(row.product) : "暂无数据"
            }}</template></ElTableColumn
          >
          <ElTableColumn label="最近采集" width="180"
            ><template #default="{ row }">{{
              row.product ? formatSelectionTime(row.product.observed_at) : "等待首次采集"
            }}</template></ElTableColumn
          >
          <ElTableColumn label="数据更新时间／维护状态" min-width="240"
            ><template #default="{ row }"><MaintenanceStatus :status="row.maintenance" /></template
          ></ElTableColumn>
          <ElTableColumn prop="interval_hours" label="复采周期（小时）" width="140" />
          <ElTableColumn label="状态"
            ><template #default="{ row }">{{
              !row.enabled
                ? "已停用"
                : row.paused_reason
                  ? "异常暂停"
                  : row.active_task_id
                    ? "正在采集"
                    : "等待下次采集"
            }}</template></ElTableColumn
          >
          <ElTableColumn label="下次到期"
            ><template #default="{ row }">{{
              formatSelectionTime(row.next_due)
            }}</template></ElTableColumn
          >
          <ElTableColumn prop="active_task_id" label="当前任务" />
          <ElTableColumn prop="paused_reason" label="暂停原因" min-width="200" />
          <ElTableColumn label="操作"
            ><template #default="{ row }"
              ><ElButton link @click="editWatch(row as ProductWatch)">编辑／启停</ElButton
              ><ElButton link @click="openHistory(row as ProductSnapshot)">历史</ElButton></template
            ></ElTableColumn
          >
        </ElTable>
      </ElTabPane>
      <ElTabPane label="动态维护设置" name="maintenance"
        ><MaintenancePanel v-if="mode === 'maintenance'"
      /></ElTabPane>
    </ElTabs>
  </ElCard>
  <ElDialog
    :model-value="comparison.length > 0"
    title="商品并列比较（所选观测快照）"
    width="90%"
    @close="comparison = []"
  >
    <ElTable :data="comparison"
      ><ElTableColumn label="商品" min-width="340"
        ><template #default="{ row }"
          ><ProductIdentity
            :asin="row.asin"
            :title="row.title"
            :image-url="row.image_url" /></template></ElTableColumn
      ><ElTableColumn prop="postal_code" label="邮编" /><ElTableColumn label="价格 USD"
        ><template #default="{ row }">{{ row.price ?? "缺失" }}</template></ElTableColumn
      ><ElTableColumn label="评分"
        ><template #default="{ row }">{{ row.rating ?? "缺失" }}</template></ElTableColumn
      ><ElTableColumn label="评论数"
        ><template #default="{ row }">{{ row.review_count ?? "缺失" }}</template></ElTableColumn
      ><ElTableColumn label="BSR／排名类目" min-width="200"
        ><template #default="{ row }">{{
          rankText(row as ProductSnapshot)
        }}</template></ElTableColumn
      ><ElTableColumn label="观测时间" width="180"
        ><template #default="{ row }">{{
          formatSelectionTime(row.observed_at)
        }}</template></ElTableColumn
      ></ElTable
    >
  </ElDialog>
  <ElDialog v-model="historyVisible" :title="`${historyTarget?.asin ?? ''} 历史观测`" width="90%">
    <ProductIdentity
      v-if="historyTarget"
      :asin="historyTarget.asin"
      :title="historyItems[0]?.title"
      :image-url="historyItems[0]?.image_url"
    />
    <ElAlert
      title="每条为独立观测；不同排名类目不可直接比较。缺失不补零，评论数变化不等于销量。"
      :closable="false"
    />
    <ElTable v-loading="historyLoading" :data="historyItems"
      ><ElTableColumn label="观测时间" width="180"
        ><template #default="{ row }">{{
          formatSelectionTime(row.observed_at)
        }}</template></ElTableColumn
      ><ElTableColumn prop="postal_code" label="邮编" /><ElTableColumn label="价格 USD"
        ><template #default="{ row }">{{ row.price ?? "缺失" }}</template></ElTableColumn
      ><ElTableColumn label="评论数"
        ><template #default="{ row }">{{ row.review_count ?? "缺失" }}</template></ElTableColumn
      ><ElTableColumn label="BSR／排名类目" min-width="240"
        ><template #default="{ row }">{{
          rankText(row as ProductSnapshot)
        }}</template></ElTableColumn
      ><ElTableColumn prop="data_source" label="来源" /><ElTableColumn
        prop="detail_status"
        label="详情状态" /><ElTableColumn prop="run_id" label="批次"
    /></ElTable>
    <ElPagination
      v-model:current-page="historyPage"
      :page-size="20"
      :total="historyTotal"
      layout="total, prev, pager, next"
      @current-change="loadHistory"
    />
  </ElDialog>
  <ElDialog v-model="watchVisible" title="竞品跟踪设置" width="520px">
    <ElForm label-width="110px" @submit.prevent="saveWatch">
      <ElFormItem label="ASIN"
        ><ElInput v-model="watchForm.asin" :disabled="watchForm.revision > 0" maxlength="10"
      /></ElFormItem>
      <ElFormItem label="配送邮编"
        ><ElInput v-model="watchForm.postal_code" :disabled="watchForm.revision > 0" maxlength="5"
      /></ElFormItem>
      <ElFormItem label="研究类目"
        ><ElTreeSelect
          v-model="watchForm.category_id"
          :data="categoryOptions"
          check-strictly
          filterable
      /></ElFormItem>
      <ElFormItem label="周期（小时）"
        ><ElInputNumber v-model="watchForm.interval_hours" :min="1" :max="720"
      /></ElFormItem>
      <ElFormItem label="启用跟踪"><ElSwitch v-model="watchForm.enabled" /></ElFormItem>
      <ElAlert
        title="保存后在执行器空闲时派发；停用不打断正在执行的任务。异常暂停后，检查原因并保存可恢复跟踪。"
        :closable="false"
      />
      <ElFormItem
        ><ElButton native-type="submit" type="primary" :loading="saving">保存</ElButton></ElFormItem
      >
    </ElForm>
  </ElDialog>
</template>
<script setup lang="ts">
import MaintenancePanel from "./MaintenancePanel.vue";
import MaintenanceStatus from "./MaintenanceStatus.vue";
import ProductIdentity from "./ProductIdentity.vue";
import { computed, onMounted, reactive, ref } from "vue";
import { ElMessage } from "element-plus";
import ProductsAPI, {
  type ProductFilters,
  type ProductSnapshot,
  type ProductWatch,
  type MaintenanceTier,
} from "@/api/module_selection/products";
import CategoryAPI, { type CategoryNode } from "@/api/module_selection/category";
import { formatSelectionTime } from "../time";
const loading = ref(false),
  saving = ref(false),
  mode = ref("products");
const changingAsin = ref("");
const detailLabels: Record<string, string> = {
  completed: "详情采集完成",
  failed: "详情采集失败",
  blocked: "等待人工处理",
  not_requested: "尚未采集详情",
};
async function setTier(row: ProductSnapshot, tier: MaintenanceTier, retryNow = false) {
  if (!row.category_id) {
    ElMessage.warning("请先确认商品所属的选定类目");
    return;
  }
  changingAsin.value = row.asin;
  try {
    await ProductsAPI.setTier({
      asin: row.asin,
      postal_code: row.postal_code,
      category_id: row.watch?.category_id || row.category_id,
      tier,
      revision: row.watch?.revision || 0,
      retry_now: retryNow,
    });
    ElMessage.success(retryNow ? "已安排受控补采" : "维护级别已保存");
    await loadProducts();
  } finally {
    changingAsin.value = "";
  }
}
const categories = ref<CategoryNode[]>([]);
interface CategoryOption {
  value: number;
  label: string;
  disabled: boolean;
  children: CategoryOption[];
}
function options(nodes: CategoryNode[]): CategoryOption[] {
  return nodes.map((n) => ({
    value: n.id,
    label: n.name,
    disabled: !n.selectable,
    children: options(n.children),
  }));
}
const categoryOptions = computed(() => options(categories.value));
const filters = reactive<ProductFilters>({ page_no: 1, page_size: 20, postal_code: "10001" });
const items = ref<ProductSnapshot[]>([]),
  selected = ref<ProductSnapshot[]>([]),
  comparison = ref<ProductSnapshot[]>([]);
const total = ref(0),
  tableVersion = ref(0),
  watches = ref<ProductWatch[]>([]);
let loadVersion = 0;
async function loadProducts() {
  const version = ++loadVersion;
  loading.value = true;
  try {
    const { data } = await ProductsAPI.list({
      ...filters,
      postal_code: filters.postal_code || undefined,
    });
    if (version !== loadVersion) return;
    items.value = data.data.items;
    total.value = data.data.total;
    selected.value = [];
    tableVersion.value++;
  } finally {
    if (version === loadVersion) loading.value = false;
  }
}
async function refresh() {
  if (mode.value === "products") await loadProducts();
  else if (mode.value === "watches") {
    const { data } = await ProductsAPI.watches();
    watches.value = data.data;
  }
}
function search() {
  filters.page_no = 1;
  void loadProducts();
}
function reset() {
  for (const key of Object.keys(filters)) delete filters[key as keyof ProductFilters];
  Object.assign(filters, { page_no: 1, page_size: 20, postal_code: "10001" });
  search();
}
function rankText(row: ProductSnapshot) {
  return row.ranks.map((r) => `#${r.rank} ${r.category}`).join("；") || row.rank_raw || "缺失";
}
const historyVisible = ref(false),
  historyLoading = ref(false),
  historyItems = ref<ProductSnapshot[]>([]);
const historyPage = ref(1),
  historyTotal = ref(0),
  historyTarget = ref<{ asin: string; postal_code: string }>();
let historyVersion = 0;
function openHistory(row: { asin: string; postal_code: string }) {
  historyTarget.value = row;
  historyPage.value = 1;
  historyItems.value = [];
  historyVisible.value = true;
  void loadHistory();
}
async function loadHistory() {
  if (!historyTarget.value) return;
  const version = ++historyVersion;
  historyLoading.value = true;
  try {
    const { data } = await ProductsAPI.history(
      historyTarget.value.asin,
      historyTarget.value.postal_code,
      historyPage.value
    );
    if (version !== historyVersion) return;
    historyItems.value = data.data.items;
    historyTotal.value = data.data.total;
  } finally {
    if (version === historyVersion) historyLoading.value = false;
  }
}
const watchVisible = ref(false);
const watchForm = reactive<ProductWatch>({
  asin: "",
  postal_code: "10001",
  category_id: 0,
  enabled: false,
  interval_hours: 24,
  revision: 0,
});
function editWatch(row: ProductWatch) {
  Object.assign(watchForm, row);
  watchVisible.value = true;
}
async function openWatch(row?: ProductSnapshot) {
  if (row) {
    const { data } = await ProductsAPI.watches();
    const existing = data.data.find(
      (w) => w.asin === row.asin && w.postal_code === row.postal_code
    );
    if (existing) {
      editWatch(existing);
      return;
    }
  }
  Object.assign(watchForm, {
    asin: row?.asin ?? "",
    postal_code: row?.postal_code ?? "10001",
    category_id: row?.category_id ?? 0,
    enabled: false,
    interval_hours: 24,
    revision: 0,
  });
  watchVisible.value = true;
}
async function saveWatch() {
  if (
    !/^[A-Z0-9]{10}$/.test(watchForm.asin) ||
    !/^\d{5}$/.test(watchForm.postal_code) ||
    !watchForm.category_id
  ) {
    ElMessage.warning("请填写有效 ASIN、邮编并选择类目");
    return;
  }
  saving.value = true;
  try {
    await ProductsAPI.saveWatch({ ...watchForm });
    watchVisible.value = false;
    ElMessage.success("跟踪配置已保存");
    await refresh();
  } finally {
    saving.value = false;
  }
}
onMounted(async () => {
  const { data } = await CategoryAPI.tree();
  categories.value = data.data;
  await loadProducts();
});
</script>
