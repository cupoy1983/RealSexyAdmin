<template>
  <div v-if="settingsOnly">
    <ElForm label-width="160px">
      <ElFormItem v-for="field in settingFields" :key="field.key" :label="field.label">
        <ElInputNumber v-model="settings[field.key]" :min="field.min" :max="field.max" />
      </ElFormItem>
      <ElButton type="primary" @click="saveSettings">保存设置</ElButton>
    </ElForm>
  </div>
  <div v-else>
    <ElRadioGroup v-model="mode" @change="clear">
      <ElRadioButton value="links">多链接采集</ElRadioButton>
      <ElRadioButton value="shop">整店采集</ElRadioButton>
    </ElRadioGroup>
    <ElInput
      v-if="mode === 'links'"
      v-model="links"
      type="textarea"
      :rows="5"
      placeholder="每行一个 1688 商品链接"
    />
    <ElInput v-else v-model="shopUrl" placeholder="1688 店铺首页链接" />
    <ElButton v-if="mode === 'links'" :loading="busy" @click="preview">解析链接</ElButton>
    <ElButton v-else :loading="busy" :disabled="!canCapture" @click="discover">获取商品链接</ElButton>
    <p v-if="message">{{ message }}</p>
    <ElSpace v-if="mode === 'shop' && candidates.length" wrap>
      <ElInput v-model="includeText" placeholder="标题包含" clearable />
      <ElInput v-model="excludeText" placeholder="标题排除" clearable />
      <ElInputNumber v-model="minPrice" :min="0" placeholder="最低价" />
      <ElInputNumber v-model="maxPrice" :min="0" placeholder="最高价" />
      <ElSelect v-if="shopCategories.length" v-model="shopCategory" clearable placeholder="店铺分类" style="width: 150px">
        <ElOption v-for="name in shopCategories" :key="name" :value="name" :label="name" />
      </ElSelect>
      <ElSelect v-model="candidateState" clearable placeholder="采集状态" style="width: 140px">
        <ElOption value="new" label="未采集" />
        <ElOption value="reuse" label="可复用" />
      </ElSelect>
    </ElSpace>
    <ElButton v-if="filteredCandidates.length" @click="selectFiltered">全选筛选结果</ElButton>
    <ElButton v-if="selection.length" @click="removeSelected">移除所选</ElButton>
    <ElTable v-if="candidates.length" ref="candidateTable" :data="visibleCandidates" row-key="url" @selection-change="selection = $event">
      <ElTableColumn type="selection" reserve-selection />
      <ElTableColumn v-if="mode === 'shop'" label="主图" width="72">
        <template #default="{ row }"><ElImage v-if="row.image" :src="row.image" style="width: 44px; height: 44px" fit="contain" referrerpolicy="no-referrer" /></template>
      </ElTableColumn>
      <ElTableColumn prop="title" label="商品标题" />
      <ElTableColumn prop="url" label="商品链接" />
      <ElTableColumn v-if="mode === 'shop'" prop="price" label="价格" width="80" />
      <ElTableColumn label="状态" width="88"><template #default="{ row }">{{ row.state === "reuse" ? "可复用" : "未采集" }}</template></ElTableColumn>
      <ElTableColumn label="操作" width="90">
        <template #default="{ row }">
          <ElButton link type="danger" @click="remove(row.url)">移除</ElButton>
        </template>
      </ElTableColumn>
    </ElTable>
    <ElPagination v-if="candidates.length" v-model:current-page="page" :page-size="20" :total="filteredCandidates.length" />
    <ElButton v-if="candidates.length" type="primary" :disabled="!canCapture" :loading="busy" @click="enqueue">
      提交采集
    </ElButton>
    <ElDivider content-position="left">采集队列</ElDivider>
    <ElButton @click="refresh">刷新</ElButton>
    <ElButton @click="openReview('')">全部待处理商品</ElButton>
    <ElButton @click="control(overview.settings.enabled ? 'disable' : 'enable')">
      {{ overview.settings.enabled ? "暂停执行" : "开启执行" }}
    </ElButton>
    <ElTable :data="overview.batches">
      <ElTableColumn label="批次" width="100"><template #default="{ row }">{{ row.id.slice(0, 8) }}</template></ElTableColumn>
      <ElTableColumn prop="total" label="商品" width="65" />
      <ElTableColumn prop="queued" label="排队" width="65" />
      <ElTableColumn prop="running" label="执行" width="65" />
      <ElTableColumn prop="succeeded" label="成功" width="65" />
      <ElTableColumn prop="failed" label="失败" width="65" />
      <ElTableColumn label="操作">
        <template #default="{ row }">
          <ElButton link @click="readBatch(row.id, 1)">明细</ElButton>
          <ElButton v-if="row.succeeded" link @click="openReview(row.id)">处理商品</ElButton>
          <ElButton v-if="row.state !== 'cancelled' && row.queued" link @click="control(row.state === 'enabled' ? 'pause' : 'resume', row.id)">
            {{ row.state === "enabled" ? "暂停" : "恢复" }}
          </ElButton>
          <ElButton v-if="row.queued" link @click="control('cancel', row.id)">取消</ElButton>
          <ElButton v-if="row.failed && row.state !== 'cancelled'" link @click="control('retry', row.id)">重试失败</ElButton>
          <ElButton v-if="!row.queued && !row.running" link type="danger" @click="removeBatch(row.id)">删除批次</ElButton>
        </template>
      </ElTableColumn>
    </ElTable>
    <ElTable v-if="batchId" :data="details.rows">
      <ElTableColumn prop="url" label="商品" />
      <ElTableColumn label="状态" width="82"><template #default="{ row }">{{ stateText[row.state] ?? row.state }}</template></ElTableColumn>
      <ElTableColumn prop="reason" label="原因" />
      <ElTableColumn label="操作" width="86">
        <template #default="{ row }">
          <ElButton v-if="row.state === 'failed'" link @click="control('retry', batchId, row.id)">重试</ElButton>
        </template>
      </ElTableColumn>
    </ElTable>
    <ElPagination v-if="batchId" :total="details.total" :page-size="20" :current-page="detailPage" @current-change="readBatch(batchId, $event)" />
    <CaptureBatchReview v-model="reviewVisible" :batch-id="reviewBatch" :batches="overview.batches.map((b) => b.id)" />
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from "vue";
import { ElMessage, ElMessageBox } from "element-plus";
import { request } from "@utils";
import CaptureBatchReview from "./CaptureBatchReview.vue";

const props = defineProps<{ sessionName: string; canCapture: boolean; settingsOnly: boolean }>();
type Candidate = { url: string; title?: string; image?: string; price?: number | null; state?: string; category?: string };
type Preview = { urls: string[]; invalid_lines: number[]; excluded: number; duplicates: number; states: Record<string, string> };

const reviewVisible = ref(false);
const reviewBatch = ref("");
function openReview(id: string) {
  reviewBatch.value = id;
  reviewVisible.value = true;
}

const root = "/product/capture/session/batch";
type Settings = { detail_interval: number; shop_interval: number; retry_interval: number; retries: number };
type Batch = { id: string; total: number; queued: number; running: number; succeeded: number; failed: number; state: string };
type BatchItem = { id: number; url: string; state: string; reason?: string };
const settings = ref<Settings>({ detail_interval: 30, shop_interval: 10, retry_interval: 60, retries: 2 });
const settingFields = [
  { key: "detail_interval", label: "商品间隔（秒）", min: 1, max: 3600 },
  { key: "shop_interval", label: "店铺翻页间隔（秒）", min: 1, max: 3600 },
  { key: "retry_interval", label: "重试间隔（秒）", min: 1, max: 86400 },
  { key: "retries", label: "自动重试次数", min: 0, max: 10 },
] as const;
const overview = ref<{ batches: Batch[]; settings: Settings & { enabled: boolean } }>({
  batches: [], settings: { ...settings.value, enabled: true },
});
const details = ref<{ rows: BatchItem[]; total: number }>({ rows: [], total: 0 });
const batchId = ref("");
const detailPage = ref(1);
const stateText: Record<string, string> = {
  queued: "排队", running: "采集中", ready: "待处理", failed: "失败",
  ignored: "已忽略", cancelled: "已取消", importing: "入库中", stored: "已入库",
};
const discoveryId = ref("");
let timer: ReturnType<typeof setInterval>;
let refreshPending = false;
let enqueueKey = "";

async function call<T>(path: string, data?: object): Promise<T> {
  const result = await request<{ data: T }>({
    url: root + path, method: data === undefined ? "get" : "post", data,
  });
  return result.data.data;
}

async function saveSettings() {
  await call("/settings", settings.value);
  ElMessage.success("已保存采集设置");
}

async function readBatch(id: string, next: number) {
  batchId.value = id;
  detailPage.value = next;
  details.value = await call("/items", { batch_id: id, page: next });
}

async function refresh() {
  if (refreshPending) return;
  refreshPending = true;
  try {
    overview.value = await call("");
    if (batchId.value) await readBatch(batchId.value, detailPage.value);
    if (discoveryId.value) await readDiscovery();
  } finally {
    refreshPending = false;
  }
}

async function control(action: string, id?: string, itemId?: number) {
  overview.value = await call("/control", { action, batch_id: id, item_id: itemId });
  if (batchId.value) await readBatch(batchId.value, detailPage.value);
}

async function removeBatch(id: string) {
  const confirmed = await ElMessageBox.confirm("删除这条批次记录？已有本地采集资料会保留。").then(() => true, () => false);
  if (!confirmed) return;
  if (batchId.value === id) batchId.value = "";
  await control("delete", id);
}

async function discover() {
  busy.value = true;
  clear();
  try {
    const job = await call<{ job_id: string }>("/discover", {
      url: shopUrl.value, session_name: props.sessionName, request_id: crypto.randomUUID(),
    });
    discoveryId.value = job.job_id;
    sessionStorage.setItem("capture-shop-discovery", job.job_id);
    message.value = "正在后台获取店铺商品链接";
  } finally {
    busy.value = false;
  }
}

async function readDiscovery() {
  const id = discoveryId.value;
  const job = await call<{
    state: string;
    error_code?: string;
    progress?: { pages: number; products: number };
    result?: { products: Candidate[]; complete: boolean; displayed_total?: number | null };
  }>(`/discover/${id}`);
  if (job.state === "running" || job.state === "queued") {
    if (job.progress) message.value = `已读取 ${job.progress.pages} 页，找到 ${job.progress.products} 件商品`;
    return;
  }
  if (job.result) {
    const filtered = await call<Preview>("/preview", { links: job.result.products.map((p) => p.url).join("\n") });
    const allowed = new Set(filtered.urls);
    candidates.value = job.result.products.filter((p) => allowed.has(p.url)).map((p) => ({ ...p, state: filtered.states[p.url] }));
    const { products, complete, displayed_total } = job.result;
    const totalText = displayed_total == null ? "" : `，店铺显示 ${displayed_total} 件`;
    message.value = `已找到 ${products.length} 件${totalText}，可选 ${candidates.value.length} 件` +
      (complete ? "" : "。店铺清单尚未确认完整");
  } else {
    message.value = `店铺链接获取失败（${job.error_code ?? job.state}）`;
  }
  discoveryId.value = "";
  sessionStorage.removeItem("capture-shop-discovery");
}

async function enqueue() {
  busy.value = true;
  enqueueKey ||= crypto.randomUUID();
  try {
    const result = await call<{ batches: string[]; skipped: number }>("", {
      links: (selection.value.length ? selection.value : filteredCandidates.value).map((row) => row.url), session_name: props.sessionName,
      source: mode.value, request_id: enqueueKey,
    });
    clear();
    message.value = `已提交 ${result.batches.length} 个批次，跳过 ${result.skipped} 件`;
    await refresh();
  } finally {
    busy.value = false;
  }
}

onMounted(async () => {
  discoveryId.value = sessionStorage.getItem("capture-shop-discovery") ?? "";
  if (discoveryId.value) mode.value = "shop";
  await refresh().catch(() => undefined);
  settings.value = { ...overview.value.settings };
  timer = setInterval(() => {
    if (discoveryId.value || overview.value.batches.some((b) => b.running || b.queued)) {
      void refresh().catch(() => undefined);
    }
  }, 5000);
});
onUnmounted(() => clearInterval(timer));

const mode = ref("links");
const links = ref("");
const shopUrl = ref("");
const busy = ref(false);
const message = ref("");
const page = ref(1);
const candidates = ref<Candidate[]>([]);
const selection = ref<Candidate[]>([]);
const includeText = ref("");
const excludeText = ref("");
const minPrice = ref<number>();
const maxPrice = ref<number>();
const candidateState = ref("");
const shopCategory = ref("");
const shopCategories = computed(() => [...new Set(candidates.value.flatMap((row) => row.category ? [row.category] : []))]);
const candidateTable = ref<{ toggleRowSelection(row: Candidate, on: boolean): void; clearSelection(): void }>();
const filteredCandidates = computed(() => candidates.value.filter((row) => {
  if (mode.value !== "shop") return true;
  const title = row.title ?? "";
  return (!includeText.value || title.includes(includeText.value)) &&
    (!excludeText.value || !title.includes(excludeText.value)) &&
    (minPrice.value === undefined || (row.price != null && row.price >= minPrice.value)) &&
    (maxPrice.value === undefined || (row.price != null && row.price <= maxPrice.value)) &&
    (!candidateState.value || row.state === candidateState.value) &&
    (!shopCategory.value || row.category === shopCategory.value);
}));
const visibleCandidates = computed(() => filteredCandidates.value.slice((page.value - 1)*20,page.value*20));
watch([includeText,excludeText,minPrice,maxPrice,candidateState,shopCategory], () => {
  page.value = 1;
  candidateTable.value?.clearSelection();
});

function selectFiltered() {
  for (const row of filteredCandidates.value) candidateTable.value?.toggleRowSelection(row,true);
}

function clear() {
  enqueueKey = "";
  candidates.value = [];
  selection.value = [];
  message.value = "";
  page.value = 1;
}

async function preview() {
  busy.value = true;
  clear();
  try {
    const { data } = await request<{ data: Preview }>({
      method: "post", url: "/product/capture/session/batch/preview", data: { links: links.value },
    });
    const result = data.data;
    candidates.value = result.urls.map((url) => ({ url, state: result.states[url] }));
    message.value = `可选 ${result.urls.length} 件，重复 ${result.duplicates} 条，已过滤 ${result.excluded} 件`;
    if (result.invalid_lines.length) message.value += `，无效行 ${result.invalid_lines.join("、")}`;
  } finally {
    busy.value = false;
  }
}

function remove(url: string) {
  enqueueKey = "";
  candidates.value = candidates.value.filter((row) => row.url !== url);
  selection.value = selection.value.filter((row) => row.url !== url);
  page.value = Math.min(page.value, Math.max(1, Math.ceil(candidates.value.length / 20)));
}

function removeSelected() {
  enqueueKey = "";
  const selected = new Set(selection.value.map((row) => row.url));
  candidates.value = candidates.value.filter((row) => !selected.has(row.url));
  selection.value = [];
  page.value = 1;
}
</script>
