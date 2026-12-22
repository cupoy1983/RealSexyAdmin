<template>
  <ElDialog v-model="visible" title="处理商品" width="min(1150px, 94vw)" append-to-body destroy-on-close>
    <ElTabs v-model="state" @tab-change="reset">
      <ElTabPane name="ready" label="待处理" />
      <ElTabPane name="stored" label="已入库" />
      <ElTabPane name="ignored" label="已忽略" />
    </ElTabs>
    <ElSpace wrap>
      <ElSelect v-model="batch" clearable placeholder="全部批次" style="width: 170px" @change="reset">
        <ElOption v-for="id in batches" :key="id" :value="id" :label="id.slice(0, 8)" />
      </ElSelect>
      <ElInput v-model="keyword" clearable placeholder="商品名称或 1688 ID" @keyup.enter="reset" />
      <ElButton @click="reset">查找</ElButton>
    </ElSpace>
    <ElSpace wrap style="margin-block: 10px">
      <ElButton @click="selectPage">全选当前页</ElButton>
      <ElButton :loading="busy" @click="selectResults">全选筛选结果</ElButton>
      <ElButton @click="selected = {}">清空选择</ElButton>
      <ElText>已选 {{ Object.keys(selected).length }} 件</ElText>
      <template v-if="state === 'ready'">
        <ElSelect v-model="category" filterable placeholder="末级采集类目" style="width: 220px">
          <ElOption v-for="option in categories" :key="option.code" :label="option.name" :value="option.code" />
        </ElSelect>
        <ElButton :disabled="!category || !hasSelection" :loading="busy" @click="apply({ category_code: category })">设置类目</ElButton>
        <ElButton :disabled="!hasSelection" :loading="busy" @click="apply(undefined, 'classify')">AI 识别类目</ElButton>
        <ElButton :disabled="!hasSelection" :loading="busy" @click="apply(undefined, 'ignore')">忽略</ElButton>
        <ElButton type="primary" :disabled="!hasSelection" :loading="busy" @click="preflight()">批量入库</ElButton>
      </template>
      <ElButton v-if="state === 'ignored'" :disabled="!hasSelection" :loading="busy" @click="apply(undefined, 'restore')">恢复</ElButton>
    </ElSpace>
    <ElTable
      v-loading="loading"
      class="review-products"
      :data="rows"
      row-key="id"
      :expand-row-keys="expandedId === undefined ? [] : [String(expandedId)]"
      @row-click="toggleDetails"
      @expand-change="changeExpanded"
    >
      <ElTableColumn type="expand" width="42">
        <template #default="{ row }">
          <div v-loading="detailLoading" class="review-details" @click.stop>
            <ElText v-if="state !== 'ready' && draft?.id === row.id">1688 来源资料</ElText>
            <ElForm v-if="draft && draft.id === row.id" :disabled="state !== 'ready' || busy" label-width="95px">
              <ElFormItem label="商品名称"><ElInput v-model="draft.title" maxlength="256" /></ElFormItem>
              <ElFormItem label="采集类目">
                <ElSelect v-model="draft.category_code" clearable filterable>
                  <ElOption v-for="option in categories" :key="option.code" :label="option.name" :value="option.code" />
                </ElSelect>
              </ElFormItem>
              <ElTable :data="draft.skus">
                <ElTableColumn v-if="state === 'ready'" label="保留" width="58">
                  <template #default="{ row }"><ElCheckbox v-model="row.checked" :disabled="row.unavailable || row.removed" /></template>
                </ElTableColumn>
                <ElTableColumn label="规格图" width="72">
                  <template #default="{ row }"><ElImage v-if="row.image" :src="row.image" style="width: 44px; height: 44px" fit="contain" referrerpolicy="no-referrer" /></template>
                </ElTableColumn>
                <ElTableColumn label="规格" min-width="180">
                  <template #default="{ row }">
                    <ElInput v-model="row.name" maxlength="256" :disabled="row.removed" />
                    <ElText v-if="row.unavailable" type="danger">[无货]</ElText>
                  </template>
                </ElTableColumn>
                <ElTableColumn label="成本价" width="150">
                  <template #default="{ row }"><ElInputNumber v-model="row.price" :min="0.01" :precision="2" /></template>
                </ElTableColumn>
                <ElTableColumn label="重量（kg）" width="150">
                  <template #default="{ row }"><ElInputNumber v-model="row.weight" :min="0" :precision="4" /></template>
                </ElTableColumn>
                <ElTableColumn v-if="state === 'ready'" label="操作" width="80">
                  <template #default="{ row }">
                    <ElButton link @click="row.removed = !row.removed; row.checked = false">{{ row.removed ? "恢复" : "移除" }}</ElButton>
                  </template>
                </ElTableColumn>
              </ElTable>
            </ElForm>
            <ElSpace v-if="state === 'ready' && draft && draft.id === row.id" class="review-actions">
              <ElButton :loading="busy" @click="saveDraft(false)">保存修改</ElButton>
              <ElButton type="primary" :loading="busy" @click="saveDraft(true)">保存到产品库</ElButton>
            </ElSpace>
            <ElEmpty v-if="!detailLoading && draft?.id !== row.id" :description="detailError || '暂无采集资料'" :image-size="48" />
          </div>
        </template>
      </ElTableColumn>
      <ElTableColumn width="46">
        <template #default="{ row }">
          <ElCheckbox @click.stop :model-value="row.id in selected" @change="choose({ id: row.id, version: row.version }, $event === true)" />
        </template>
      </ElTableColumn>
      <ElTableColumn label="主图" width="74">
        <template #default="{ row }"><ElImage v-if="row.image" :src="row.image" style="width: 48px; height: 48px" fit="contain" referrerpolicy="no-referrer" /></template>
      </ElTableColumn>
      <ElTableColumn label="商品">
        <template #default="{ row }"><ElLink @click.stop :href="row.url" target="_blank" rel="noopener noreferrer">{{ row.title || row.url }}</ElLink></template>
      </ElTableColumn>
      <ElTableColumn label="类目">
        <template #default="{ row }">
          {{ row.category_code ? categoryNames.get(row.category_code) || "类目不可用" : "—" }}
        </template>
      </ElTableColumn>
      <ElTableColumn prop="sku_count" label="规格数" width="80" />
      <ElTableColumn prop="price" label="价格" width="80" />
      <ElTableColumn prop="weight" label="重量" width="80" />
      <ElTableColumn prop="reason" label="结果" />
      <ElTableColumn label="操作" width="100">
        <template #default="{ row }">
          <ElButton v-if="state === 'ready'" link type="danger" :disabled="busy" @click.stop="ignoreRow({ id: row.id, version: row.version })">忽略</ElButton>
          <RouterLink v-if="state === 'stored'" @click.stop :to="{ name: 'ProductLibrary' }">产品库</RouterLink>
        </template>
      </ElTableColumn>
    </ElTable>
    <ElPagination v-model:current-page="page" :total="total" :page-size="20" @current-change="load" />
    <ElTable v-if="imports.length" :data="imports" size="small">
      <ElTableColumn label="入库任务"><template #default="{ row }">{{ row.id.slice(0, 8) }}</template></ElTableColumn>
      <ElTableColumn prop="total" label="商品数" />
      <ElTableColumn prop="succeeded" label="成功" />
      <ElTableColumn prop="failed" label="失败" />
      <ElTableColumn prop="skipped" label="跳过" />
      <ElTableColumn prop="remaining" label="剩余" />
    </ElTable>
    <ElDialog v-model="confirming" title="入库预检" width="min(720px, 90vw)" append-to-body>
      <p>可入库 {{ checked?.ready.length ?? 0 }} 件，异常 {{ checked?.failed.length ?? 0 }} 件。</p>
      <ElTable :data="checked?.failed ?? []">
        <ElTableColumn prop="url" label="商品来源" />
        <ElTableColumn prop="reason" label="异常原因" />
      </ElTable>
      <template #footer>
        <ElButton @click="confirming = false">关闭</ElButton>
        <ElButton type="primary" :loading="busy" :disabled="!checked?.ready.length" @click="submitImport">
          确认入库 {{ checked?.ready.length ?? 0 }} 件
        </ElButton>
      </template>
    </ElDialog>
  </ElDialog>
</template>

<script setup lang="ts">
import { computed, onUnmounted, ref, watch } from "vue";
import { ElMessage } from "element-plus";
import { request } from "@utils";
import { captureSpecImage } from "./capture-images";
import type { CaptureJobResult } from "@/api/module_product/capture";

const visible = defineModel<boolean>({ required: true });
const props = defineProps<{ batchId: string; batches: string[] }>();
const base = "/product/capture/session";
type Selection = { id: number; version: number };
type Row = Selection & { url: string; title?: string; category_code?: string; image?: string; sku_count?: number; weight?: string; price?: string; reason?: string };
type Edit = { name?: string; price?: number; weight?: number | null; excluded?: boolean };
type Patch = { title?: string; category_code?: string | null; sku_edits?: Record<string, Edit> };
type Review = Selection & { patch: Patch; result: CaptureJobResult };
type DraftSku = {
  key: string; name: string; sourceName: string; image?: string;
  unavailable: boolean; checked: boolean; removed: boolean;
  price?: number; sourcePrice?: number; weight?: number; sourceWeight?: number;
};
type Check = { ready: Array<Selection & { source_job_id: string }>; failed: { url: string; reason: string }[] };
type ImportTask = { id: string; total: number; succeeded: number; failed: number; skipped: number; remaining: number };
const rows = ref<Row[]>([]);
const selected = ref<Record<number, Selection>>({});
const hasSelection = computed(() => Object.keys(selected.value).length > 0);
const state = ref("ready");
const batch = ref("");
const keyword = ref("");
const page = ref(1);
const total = ref(0);
const loading = ref(false);
const busy = ref(false);
const category = ref("");
const categories = ref<{ code: string; name: string }[]>([]);
const imports = ref<ImportTask[]>([]);
const categoryNames = computed(() => new Map(categories.value.map((item) => [item.code, item.name])));
const expandedId = ref<number>();
const detailLoading = ref(false);
const detailError = ref("");
let detailRequest = 0;
const draft = ref<(Selection & { title: string; sourceTitle: string; category_code: string; skus: DraftSku[] })>();
const checked = ref<Check>();
const confirming = ref(false);
let importKey = "";
let refreshTimer: ReturnType<typeof setInterval> | undefined;

async function call<T>(path: string, data?: object) {
  const result = await request<{ data: T }>({ url: base + path, method: data ? "post" : "get", data });
  return result.data.data;
}

function query(next: number, size: number) {
  return { state: state.value, batch_id: batch.value || null, keyword: keyword.value.trim(), page: next, size };
}

async function load() {
  closeDetails();
  loading.value = true;
  try {
    const result = await call<{ rows: Row[]; total: number }>("/batch/reviews", query(page.value, 20));
    rows.value = result.rows;
    total.value = result.total;
  } finally {
    loading.value = false;
  }
}

async function reset() {
  selected.value = {};
  page.value = 1;
  await load();
}

function choose(row: Selection, on: boolean) {
  if (on) selected.value[row.id] = { id: row.id, version: row.version };
  else delete selected.value[row.id];
}

function selectPage() {
  for (const row of rows.value) choose(row, true);
}

async function selectResults() {
  busy.value = true;
  try {
    const filter = query(1, 500);
    for (let next = 1; ; next++) {
      const result = await call<{ rows: Row[]; total: number }>("/batch/reviews", { ...filter, page: next });
      for (const row of result.rows) choose(row, true);
      if (next * 500 >= result.total) break;
    }
  } finally {
    busy.value = false;
  }
}

function groups(items: Selection[]) {
  const output: Selection[][] = [];
  for (let index = 0; index < items.length; index += 500) output.push(items.slice(index, index + 500));
  return output;
}

async function apply(patch?: Patch, action?: string) {
  busy.value = true;
  let succeeded = 0;
  let skipped = 0;
  let failed = 0;
  try {
    for (const items of groups(Object.values(selected.value))) {
      const result = await call<{ succeeded: number; skipped: number; failed: { reason: string }[] }>("/batch/review/edit", { items, patch, action });
      succeeded += result.succeeded;
      skipped += result.skipped;
      failed += result.failed.length;
      if (result.failed[0]) ElMessage.warning(result.failed[0].reason);
    }
    ElMessage.info(`成功 ${succeeded} 件，跳过 ${skipped} 件，失败 ${failed} 件`);
    await reset();
  } finally {
    busy.value = false;
  }
}

function closeDetails() {
  detailRequest++;
  expandedId.value = undefined;
  draft.value = undefined;
  detailError.value = "";
  detailLoading.value = false;
}

function toggleDetails(row: { id: number }, _column: unknown, event: MouseEvent) {
  if ((event.target as Element | null)?.closest(".el-table__expand-icon, button, a, label, input")) return;
  if (expandedId.value === row.id) closeDetails();
  else void openDetails(row.id);
}

function changeExpanded(row: { id: number }, expandedRows: { id: number }[] | boolean) {
  const expanded = Array.isArray(expandedRows) ? expandedRows.some((item) => item.id === row.id) : expandedRows;
  if (expanded) {
    if (expandedId.value !== row.id) void openDetails(row.id);
  } else if (expandedId.value === row.id) closeDetails();
}

async function ignoreRow(row: { id: number; version: number }) {
  busy.value = true;
  try {
    const result = await call<{ succeeded: number; failed: { reason: string }[] }>("/batch/review/edit", {
      items: [{ id: row.id, version: row.version }], action: "ignore",
    });
    if (result.succeeded) {
      delete selected.value[row.id];
      if (rows.value.length === 1 && page.value > 1) page.value--;
      ElMessage.success("已忽略，可在「已忽略」中恢复");
      await load();
    } else {
      ElMessage.warning(result.failed[0]?.reason || "忽略失败");
    }
  } finally {
    busy.value = false;
  }
}

async function openDetails(id: number) {
  closeDetails();
  expandedId.value = id;
  detailLoading.value = true;
  const current = detailRequest;
  let row: Review;
  try {
    row = await call<Review>(`/batch/review/${id}`);
  } catch {
    if (current === detailRequest) detailError.value = "读取采集资料失败";
    return;
  } finally {
    if (current === detailRequest) detailLoading.value = false;
  }
  if (current !== detailRequest) return;
  const result = row.result;
  if (!result) return;
  const variants = result.sku?.variants?.length ? result.sku.variants : [{ available_quantity_raw: result.available_quantity_raw }];
  draft.value = {
    id, version: row.version, title: row.patch.title || result.title || "", sourceTitle: result.title || "", category_code: row.patch.category_code || "",
    skus: variants.map((variant) => {
      const name = variant.spec_key || "默认";
      const key = variant.source_sku_id ? `id:${variant.source_sku_id}` : `name:${name}`;
      const edit = row.patch.sku_edits?.[key];
      const rawPrice = Number(variant.price || Math.max(0, ...(result.price_tiers ?? []).map((tier) => Number(tier.price) || 0)));
      const rawWeight = Number(variant.weight_raw) / (variant.weight_unit === "g" ? 1000 : 1);
      return {
        key, name: edit?.name ?? name, sourceName: name, image: captureSpecImage(result.sku, name),
        checked: false, removed: Boolean(edit?.excluded),
        unavailable: !(Number(variant.available_quantity_raw) > 0),
        price: edit?.price ?? (rawPrice > 0 ? rawPrice : undefined),
        sourcePrice: rawPrice > 0 ? rawPrice : undefined,
        weight: edit && "weight" in edit ? edit.weight ?? undefined : (rawWeight > 0 ? rawWeight : undefined),
        sourceWeight: rawWeight > 0 ? rawWeight : undefined,
      };
    }),
  };
}

async function saveDraft(store: boolean) {
  if (state.value !== "ready" || !draft.value) return;
  const { id, version, title, sourceTitle, category_code, skus } = draft.value;
  const checkedRows = skus.some((row) => row.checked && !row.removed);
  const sku_edits = Object.fromEntries(skus.map((row) => [row.key, {
    name: row.name.trim() === row.sourceName ? undefined : row.name.trim(),
    price: row.price === row.sourcePrice ? undefined : row.price,
    weight: row.weight === row.sourceWeight ? undefined : row.weight ?? null,
    excluded: row.removed || (checkedRows && !row.checked),
  }]));
  busy.value = true;
  try {
    const updated = await call<{ succeeded: number; failed: { reason: string }[] }>("/batch/review/edit", {
      items: [{ id, version }], patch: { title: title.trim() === sourceTitle ? null : title.trim(), category_code: category_code || null, sku_edits },
    });
    if (!updated.succeeded) {
      ElMessage.warning(updated.failed[0]?.reason || "无法暂存修改");
      return;
    }
    closeDetails();
    if (id in selected.value) selected.value[id] = { id, version: version + 1 };
    if (store) await preflight([{ id, version: version + 1 }]);
    else await load();
  } finally {
    busy.value = false;
  }
}

async function preflight(items: Selection[] = Object.values(selected.value)) {
  busy.value = true;
  const result: Check = { ready: [], failed: [] };
  try {
    for (const group of groups(items)) {
      const check = await call<Check>("/batch/import/preflight", { items: group });
      result.ready.push(...check.ready);
      result.failed.push(...check.failed);
    }
    checked.value = result;
    importKey = crypto.randomUUID();
    confirming.value = true;
  } finally {
    busy.value = false;
  }
}

async function submitImport() {
  if (!checked.value?.ready.length) return;
  busy.value = true;
  try {
    const chunks = groups(checked.value.ready);
    for (const [index, items] of chunks.entries()) {
      const importId = index === 0 ? importKey : importKey.slice(0, -4) + index.toString(16).padStart(4, "0");
      await call("/batch/import", { items, import_id: importId });
    }
    confirming.value = false;
    await reset();
    await readImports();
  } finally {
    busy.value = false;
  }
}

async function readImports() {
  const wasRunning = imports.value.some((task) => task.remaining);
  imports.value = await call("/batch/imports");
  if (wasRunning && !imports.value.some((task) => task.remaining)) await load();
}

watch(visible, async (open) => {
  clearInterval(refreshTimer);
  if (!open) {
    closeDetails();
    return;
  }
  batch.value = props.batchId;
  state.value = "ready";
  categories.value = await call("/pool/categories");
  await Promise.all([reset(), readImports()]);
  if (visible.value) refreshTimer = setInterval(() => void readImports().catch(() => undefined), 5000);
});
onUnmounted(() => clearInterval(refreshTimer));
</script>


<style scoped>
.review-products :deep(.el-table__row) {
  cursor: pointer;
}

.review-details {
  min-height: 64px;
  padding: 14px 18px;
}

.review-actions {
  margin-top: 12px;
}
</style>
