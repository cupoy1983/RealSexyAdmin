<template>
  <ElDialog v-model="visible" title="店小秘采集池" width="clamp(min(800px, 94vw), 50vw, 94vw)">
    <ElAlert
      :type="sessionNotice.type"
      :title="sessionNotice.title"
      :description="sessionNotice.description"
      :style="
        sessionNotice.type === 'success' ? { '--el-alert-title-font-size': '16px' } : undefined
      "
      :closable="false"
      show-icon
    />
    <ElSpace class="session-actions">
      <ElButton
        v-hasPerm="['module_product:dianxiaomi:shop_manage']"
        :type="sessionNotice.type === 'warning' ? 'warning' : 'default'"
        :plain="sessionNotice.type === 'warning'"
        :loading="loginBusy"
        @click="openLogin"
      >
        {{
          session?.display === "valid" || session?.display === "login_required"
            ? "重新登录店小秘"
            : "登录店小秘"
        }}
      </ElButton>
      <ElButton
        v-if="session?.display === 'unknown' || sessionError"
        :loading="sessionLoading"
        @click="loadSession"
      >
        刷新登录状态
      </ElButton>
    </ElSpace>
    <ElForm label-width="104px" @submit.prevent="loadOptions(1)">
      <ElFormItem label="查找采集商品">
        <div class="source-search">
          <ElInput v-model="keyword" placeholder="输入标题或 1688 offerId" clearable />
          <ElButton native-type="submit" :loading="loading" :disabled="submitting">查找</ElButton>
        </div>
      </ElFormItem>
      <ElFormItem label="目标店铺">
        <span v-if="loading && !options.shops.length">正在读取店铺…</span>
        <div v-else class="claim-shop-groups">
          <span v-if="!options.shops.some((shop) => !shop.disabled)">
            请在店铺管理为速卖通全托管店铺启用店小秘采集
          </span>
          <div v-for="group in shopGroups" :key="group.platform">
            <div class="claim-shop-platform">
              {{ group.label }}
              <span v-if="!group.available">（待发布开发中）</span>
              <ElButton
                v-if="group.selected"
                link
                :disabled="loading || submitting"
                @click="selectShop(group.platform)"
              >取消选择</ElButton>
            </div>
            <ElRadioGroup
              :model-value="group.selected"
              :disabled="loading || submitting"
              :aria-label="group.label + '店铺'"
              class="claim-shop-options"
              @change="(id) => selectShop(group.platform, Number(id))"
            >
              <ElRadio v-for="shop in group.shops" :key="shop.id" :value="shop.id" :disabled="shop.disabled">
                {{ shop.name }}
              </ElRadio>
            </ElRadioGroup>
          </div>
        </div>
      </ElFormItem>
    </ElForm>
    <div v-if="storeIds.length" class="selected-stores">
      {{ storeIds.length > 1 ? "仅显示所选店铺均未采集的商品" : "仅显示该店铺未采集的商品" }}
    </div>
    <ElTable
      v-loading="loading"
      class="source-table"
      :data="options.sources"
      :row-key="(row) => `${row.from_pool ? 'pool' : 'archive'}:${row.id}`"
      max-height="255"
      @selection-change="selectSources"
    >
      <ElTableColumn type="selection" width="50" align="center" />
      <ElTableColumn label="主图" width="68" align="center">
        <template #default="{ row }">
          <ElImage v-if="row.image" :src="row.image" class="source-image" fit="contain" lazy referrerpolicy="no-referrer" alt="" />
        </template>
      </ElTableColumn>
      <ElTableColumn label="标题" min-width="200" header-align="center">
        <template #default="{ row }">
          <a
            v-if="row.title && offerId(row.source_url)"
            :href="offerUrl(row.source_url)"
            class="source-title-link"
            target="_blank"
            rel="noopener noreferrer"
          >
            {{ row.title }}
          </a>
          <span v-else>{{ row.title || "—" }}</span>
        </template>
      </ElTableColumn>
      <ElTableColumn label="商家编码" min-width="135" header-align="center">
        <template #default="{ row }">{{ merchantCode(row.code, !!row.from_pool) }}</template>
      </ElTableColumn>
      <ElTableColumn label="1688 offerId" width="135" align="center">
        <template #default="{ row }">
          <ElLink v-if="offerId(row.source_url)" :href="offerUrl(row.source_url)" target="_blank" rel="noopener noreferrer">
            {{ offerId(row.source_url) }}
          </ElLink>
          <span v-else>—</span>
        </template>
      </ElTableColumn>
      <ElTableColumn label="操作" width="180" align="center">
        <template #default="{ row }">
          <div class="listing-sku-actions">
            <span v-if="preparingSkus.has(skuKey({ id: row.id, from_pool: row.from_pool }))">资料生成中…</span>
            <template v-else>
              <ElButton
                link
                :aria-expanded="expandedSkuKey === skuKey({ id: row.id, from_pool: row.from_pool })"
                @click="toggleListingSkus(row.id, !!row.from_pool)"
              >
                {{ expandedSkuKey === skuKey({ id: row.id, from_pool: row.from_pool }) ? "收起规格" : "规格选择" }}
              </ElButton>
              <span v-if="selectedSkuCount(row.id, !!row.from_pool)">
                已选 {{ selectedSkuCount(row.id, !!row.from_pool) }} 个
              </span>
            </template>
          </div>
        </template>
      </ElTableColumn>
    </ElTable>
    <ElPagination
      class="source-pagination"
      size="small"
      background
      :disabled="loading || submitting"
      :current-page="sourcePage"
      :page-size="pageSize"
      :total="sourceTotal"
      :page-sizes="[10, 20, 30]"
      layout="total, sizes, prev, pager, next, jumper"
      @size-change="changePageSize"
      @current-change="loadOptions"
    />
    <div v-if="skuProduct" v-loading="variantsLoading" class="sku-selection-panel">
      <ListingPowerSelect v-model="powerDraft" />
      <ElScrollbar max-height="230px" class="sku-selection-list">
        <ElCheckboxGroup v-model="checkedSkus" @change="skuDraftChanged = true">
          <div v-for="sku in skuOptions" :key="sku.sku_code">
            <ElCheckbox :value="sku.sku_code" :disabled="(sku.stock ?? 0) <= 0" class="sku-checkbox">
              <span class="sku-choice">
                <ElImage v-if="sku.image" :src="sku.image" class="source-image" fit="contain" lazy referrerpolicy="no-referrer" alt="" />
                <span>{{ displaySkuCode(sku.sku_code) }} · {{ sku.name }} · 库存 {{ sku.stock ?? "未知" }}</span>
              </span>
            </ElCheckbox>
          </div>
        </ElCheckboxGroup>
        <ElEmpty v-if="!variantsLoading && !skuOptions.length" description="没有可选规格" />
      </ElScrollbar>
      <ElSpace>
        <ElButton
          v-if="skuDraftChanged || powerDraft !== powerChoices[skuKey(skuProduct)]"
          :disabled="!checkedSkus.length || checkedSkus.length > 100 || variantsLoading"
          @click="saveSkuSelection()"
        >
          应用规格设置
        </ElButton>
        <ElButton
          :disabled="!checkedSkus.length || checkedSkus.length > 100 || variantsLoading || preparingSkus.has(skuKey(skuProduct))"
          @click="saveSkuSelection(true)"
        >
          生成刊登资料
        </ElButton>
        <ElButton @click="closeSkuSelection">取消</ElButton>
      </ElSpace>
    </div>
    <ElDescriptions v-if="listing" :title="`刊登资料 · ${listingSourceCode}`" :column="1" border>
      <ElDescriptionsItem v-if="Object.keys(listing.validation_issues ?? {}).length" label="资料校验异常">
        <div v-for="(reason, field) in listing.validation_issues" :key="field">
          {{ field }} · {{ reason }}
        </div>
      </ElDescriptionsItem>
      <ElDescriptionsItem label="英文标题">{{ listing.title || "未生成" }}</ElDescriptionsItem>
      <ElDescriptionsItem label="英文详情">{{ listing.description || "未生成" }}</ElDescriptionsItem>
      <ElDescriptionsItem label="规格与供货价">
        <div v-for="sku in listing.variants" :key="sku.sku_code">
          {{ displaySkuCode(sku.sku_code) }} · {{ sku.name || "未生成英文规格名" }} · {{ sku.supply_price_cny ?? "缺少成本" }}
          <span v-if="sku.supply_price_cny !== null"> 元</span>
          <span v-if="sku.stock === null"> · 库存未知</span>
          <span v-else-if="sku.stock === 0"> · 缺货，跳过刊登</span>
          <span v-else> · 库存 {{ sku.stock }}</span>
          · {{ formatPackage(sku.package) }}
        </div>
      </ElDescriptionsItem>
      <ElDescriptionsItem label="AI 筛图">
        <div v-for="image in listing.images" :key="image.number">
          <ElImage
            v-if="image.translated_jpeg"
            :src="`data:image/jpeg;base64,${image.translated_jpeg}`"
            :preview-src-list="[`data:image/jpeg;base64,${image.translated_jpeg}`, image.url]"
            preview-teleported
            class="source-image"
            fit="contain"
            :alt="`图片 ${image.number} 英文版`"
          />
          <a :href="image.url" target="_blank" rel="noopener noreferrer">原图 {{ image.number }}</a>
          · {{ image.usable ? "可用" : "待核对" }} · {{ image.reason }}
        </div>
        <span v-if="!listing.images.length">缺少可检查的图片</span>
      </ElDescriptionsItem>
    </ElDescriptions>

    <div v-if="storeIds.length" role="status" class="selected-stores">
      本次提交 {{ storeIds.length }} 家店铺：{{ selectedShopNames.join("、") }}
    </div>
    <div v-if="sourceIds.length || poolIds.length" class="selected-stores">
      勾选的商品默认采集全部有库存的 SKU。手动筛选过的商品按所选 SKU 采集。
    </div>
    <ElSpace wrap class="workflow-actions">
      <ElSwitch
        :model-value="queue?.enabled ?? false"
        :disabled="!queue || switching"
        :loading="switching"
        active-text="执行开关"
        @change="changeSwitch"
      />
      <ElButton
        type="primary"
        :loading="submitting"
        :disabled="(!sourceIds.length && !poolIds.length) || !storeIds.length || loading || variantsLoading"
        @click="submit()"
      >
        采集
      </ElButton>
      <ElButton :loading="queueLoading" @click="loadQueue">刷新</ElButton>
    </ElSpace>
    <ElAlert v-if="queueError" :title="queueError" type="warning" :closable="false" />
    <ElTable
      class="batch-table"
      :data="queue?.jobs ?? []"
      row-key="job_id"
      :row-class-name="batchRowClass"
      @row-click="toggleBatchRow"
      :expand-row-keys="expandedJobId ? [expandedJobId] : []"
      :max-height="expandedJobId ? 520 : 220"
      empty-text="暂无工作流批次"
    >
      <ElTableColumn type="expand" width="1" class-name="batch-expander">
        <template #default="{ row: batch }">
          <div v-if="batch.job_id === expandedJobId" class="batch-detail">
            <ElTable v-loading="resultsLoading" :data="results">
              <ElTableColumn label="主图" width="56" align="center">
                <template #default="{ row }">
                  <ElImage v-if="row.image" :src="row.image" class="source-image" fit="contain" lazy referrerpolicy="no-referrer" alt="" />
                </template>
              </ElTableColumn>
              <ElTableColumn label="1688 offerId" width="122" align="center">
                <template #default="{ row }">
                  <ElLink v-if="offerId(row.source_url)" :href="offerUrl(row.source_url)" target="_blank" rel="noopener noreferrer">
                    {{ offerId(row.source_url) }}
                  </ElLink>
                  <span v-else>—</span>
                </template>
              </ElTableColumn>
              <ElTableColumn label="平台" align="center" width="76">
                <template #default="{ row }">{{ shopPlatforms.find(p => p.platform === row.shop.platform)?.label ?? row.shop.platform }}</template>
              </ElTableColumn>
              <ElTableColumn label="平台类目" align="center" width="84">
                <template #default="{ row }">{{ row.category || "未获取" }}</template>
              </ElTableColumn>
              <ElTableColumn prop="shop.shop_id" label="店小秘店铺" width="94" align="center" />
              <ElTableColumn label="处理结果" width="96" align="center">
                <template #default="{ row }">{{ resultLabels[row.state] ?? row.state }}</template>
              </ElTableColumn>
              <ElTableColumn label="未填写项与原因" min-width="188" header-align="center">
                <template #default="{ row }">
                  <div v-for="(issue, index) in visibleIssues(row as ClaimItem)" :key="index" class="batch-issue">
                    {{ [issue.sku, issue.field, issueReason(issue.message)].filter(Boolean).join(" · ") }}
                  </div>
                </template>
              </ElTableColumn>
              <ElTableColumn v-if="batch.can_delete" label="操作" width="84" align="center" header-align="center">
                <template #default="{ row }">
                  <ElButton link type="danger" :disabled="!!deletingId || switching || queueLoading"
                    @click.stop="deleteVerified(batch.job_id, row as ClaimItem)">删除</ElButton>
                </template>
              </ElTableColumn>
            </ElTable>
          </div>
        </template>
      </ElTableColumn>
      <ElTableColumn label="批次" min-width="108" align="center">
        <template #default="{ row }"><span :title="row.job_id">{{ row.job_id.slice(0, 8) }}</span></template>
      </ElTableColumn>
      <ElTableColumn label="商品数" min-width="84" align="center">
        <template #default="{ row }">{{ row.source_urls.length }}</template>
      </ElTableColumn>
      <ElTableColumn label="店铺数" min-width="84" align="center">
        <template #default="{ row }">{{ row.shops.length }}</template>
      </ElTableColumn>
      <ElTableColumn label="目标" min-width="94" align="center">
        <template #default="{ row }">{{ row.to_pending ? "待发布" : "采集箱" }}</template>
      </ElTableColumn>
      <ElTableColumn label="状态" width="194" align="center">
        <template #default="{ row }">{{ row.progress ?? jobLabels[row.state] ?? row.state }}</template>
      </ElTableColumn>
      <ElTableColumn label="操作" min-width="112" align="center">
        <template #default="{ row }">
          <ElButton v-if="row.state === 'succeeded'" link :aria-expanded="expandedJobId === row.job_id" @click.stop="toggleResults(row.job_id)">
            {{ expandedJobId === row.job_id ? "收起结果" : "查看结果" }}
          </ElButton>
          <ElButton
            v-if="row.can_delete"
            link type="danger"
            :loading="deletingId === row.job_id"
            :disabled="!!deletingId || switching || queueLoading"
            @click.stop="deleteVerified(row.job_id)"
          >删除批次</ElButton>
        </template>
      </ElTableColumn>
    </ElTable>
  </ElDialog>
</template>

<script setup lang="ts">
import ListingPowerSelect from "./ListingPowerSelect.vue";
import { computed, onBeforeUnmount, ref, watch } from "vue";
import { ElMessage, ElMessageBox } from "element-plus";
import type { CaptureSessionStatus } from "@/api/module_product/capture";
import DianxiaomiAPI, {
  type AliexpressListing,
  type ClaimItem,
  type ClaimOptions,
  type ClaimJob,
  type ClaimQueue,
} from "@/api/module_product/dianxiaomi";

const visible = defineModel<boolean>({ required: true });
const keyword = ref("");
const sourcePage = ref(1);
const pageSize = ref(20);
const sourceTotal = ref(0);
let optionsRequest = 0;
const options = ref<ClaimOptions>({ sources: [], shops: [] });
const sourceIds = ref<number[]>([]);
const poolIds = ref<number[]>([]);
const storeIds = ref<number[]>([]);
const selectedShopNames = computed(() =>
  options.value.shops.filter((shop) => storeIds.value.includes(shop.id)).map((shop) => shop.name)
);
type ShopPlatform = ClaimOptions["shops"][number]["platform"];
const shopPlatforms = [
  { platform: "aliexpress_full", label: "速卖通全托管" },
  { platform: "coupang", label: "Coupang" },
] as const satisfies ReadonlyArray<{ platform: ShopPlatform; label: string }>;
const shopGroups = computed(() => {
  const selectedIds = new Set(storeIds.value);
  return shopPlatforms.map((group) => {
    const shops = options.value.shops.filter((shop) => shop.platform === group.platform);
    const selected = shops.find((shop) => selectedIds.has(shop.id))?.id;
    return { ...group, shops, selected, available: shops.some((shop) => !shop.disabled) };
  }).filter((group) => group.shops.length > 0 || group.platform === "coupang");
});
const loading = ref(false);
const preparingSkus = ref(new Set<string>());
let previewRequest = 0;
const listing = ref<AliexpressListing>();
const listingSourceCode = ref("");
type ClaimSource = ClaimOptions["sources"][number];
const skuProduct = ref<ClaimSource>();
const expandedSkuKey = computed(() => skuProduct.value && skuKey(skuProduct.value));
const skuOptions = ref<AliexpressListing["variants"]>([]);
const powerDraft = ref<string>();
const powerChoices = ref<Record<string, string | undefined>>({});
const checkedSkus = ref<string[]>([]);
const skuDraftChanged = ref(false);
const skuSelections = ref<Record<string, string[]>>({});
const variantsLoading = ref(false);
let skuRequest = 0;
const submitting = ref(false);
const switching = ref(false);
const queueLoading = ref(false);
const deletingId = ref("");
const loginBusy = ref(false);
const session = ref<CaptureSessionStatus>();
const sessionLoading = ref(false);
const sessionError = ref(false);
const sessionNotice = computed(() => {
  const notes = {
    valid: {
      type: "success",
      title: "已登录",
      description: "",
    },
    not_logged_in: {
      type: "warning",
      title: "尚未登录",
      description: "请登录店小秘，然后在登录窗口点击「校验并保存」。",
    },
    login_required: {
      type: "warning",
      title: "登录已失效",
      description: "请重新登录店小秘并校验保存。",
    },
    verification_required: {
      type: "warning",
      title: "需要验证",
      description: "请打开店小秘登录窗口，完成验证并校验保存。",
    },
    unknown: {
      type: "info",
      title: "暂时无法判断",
      description: "暂时无法读取店小秘会话，请刷新登录状态。",
    },
  } as const;
  if (session.value) return notes[session.value.display];
  if (sessionError.value) return notes.unknown;
  return { type: "info", title: "正在检查登录状态", description: "正在读取店小秘会话。" } as const;
});
const queue = ref<ClaimQueue>();
const queueError = ref("");
const results = ref<ClaimItem[]>([]);
const expandedJobId = ref<string>();
const resultsLoading = ref(false);
let resultRequest = 0;
const jobLabels: Record<string, string> = {
  queued: "排队中",
  running: "执行中",
  succeeded: "已处理",
  failed: "执行失败",
  needs_login: "待登录",
  needs_verification: "需人工验证",
};
const resultLabels: Record<string, string> = {
  existing: "已有认领记录",
  claimed: "已认领",
  failed: "失败",
  check_required: "历史记录未确认",
  pending: "已保存到待发布",
  pending_existing: "已有待发布记录",
  online_existing: "已存在，已跳过",
  missing_fields: "待补资料",
};
let retryKey: { signature: string; id: string } | undefined;
let refreshTimer: ReturnType<typeof setInterval> | undefined;
let loginTab: Window | undefined;

async function loadSession() {
  if (!visible.value || sessionLoading.value) return;
  sessionLoading.value = true;
  try {
    const next = (await DianxiaomiAPI.session()).data.data;
    session.value = next;
    sessionError.value = false;
    if (next.display === "valid") loginTab = undefined;
  } catch {
    session.value = undefined;
    sessionError.value = true;
  } finally {
    sessionLoading.value = false;
  }
}

function skuKey(row: { id: number; from_pool?: boolean }) {
  return `${row.from_pool ? "pool" : "archive"}:${row.id}`;
}

function selectedSkuCount(id: number, fromPool: boolean) {
  return skuSelections.value[skuKey({ id, from_pool: fromPool })]?.length ?? 0;
}

function closeSkuSelection() {
  ++skuRequest;
  variantsLoading.value = false;
  skuProduct.value = undefined;
  skuDraftChanged.value = false;
}

function rememberOpenSelection() {
  if (skuProduct.value && !variantsLoading.value) {
    const key = skuKey(skuProduct.value);
    powerChoices.value[key] = powerDraft.value;
    if (skuDraftChanged.value) {
      if (checkedSkus.value.length === skuOptions.value.filter((sku) => (sku.stock ?? 0) > 0).length) {
        delete skuSelections.value[key];
      } else {
        skuSelections.value[key] = [...checkedSkus.value];
      }
    }
  }
}

async function toggleListingSkus(id: number, fromPool: boolean) {
  rememberOpenSelection();
  if (expandedSkuKey.value === skuKey({ id, from_pool: fromPool })) {
    closeSkuSelection();
    return;
  }
  const row = options.value.sources.find((source) => source.id === id && !!source.from_pool === fromPool);
  if (!row) return;
  const request = ++skuRequest;
  variantsLoading.value = true;
  skuProduct.value = row;
  skuDraftChanged.value = false;
  powerDraft.value = powerChoices.value[skuKey(row)];
  listing.value = undefined;
  skuOptions.value = [];
  checkedSkus.value = [];
  try {
    const result = (await DianxiaomiAPI.listingVariants(row.id, !!row.from_pool)).data.data;
    if (skuRequest !== request) return;
    skuOptions.value = result;
    const prior = skuSelections.value[skuKey(row)];
    checkedSkus.value = result.filter((sku) => (sku.stock ?? 0) > 0 && (!prior || prior.includes(sku.sku_code))).map((sku) => sku.sku_code);
  } catch {
    if (skuRequest === request) closeSkuSelection();
  } finally {
    if (skuRequest === request) variantsLoading.value = false;
  }
}

async function saveSkuSelection(preview = false) {
  const row = skuProduct.value;
  if (!row || !checkedSkus.value.length || checkedSkus.value.length > 100 || variantsLoading.value) return;
  const key = skuKey(row);
  if (preview && preparingSkus.value.has(key)) return;
  const codes = [...checkedSkus.value];
  rememberOpenSelection();
  closeSkuSelection();
  if (!preview) return;
  const request = ++previewRequest;
  const selection = skuSelections.value[key];
  preparingSkus.value.add(key);
  listing.value = undefined;
  listingSourceCode.value = merchantCode(row.code, !!row.from_pool);
  try {
    const data = (await DianxiaomiAPI.prepareAliexpress(row.id, !!row.from_pool, codes)).data.data;
    if (request === previewRequest && skuSelections.value[key] === selection) listing.value = data;
  } catch {
    // 请求层显示资料生成失败原因。
  } finally {
    preparingSkus.value.delete(key);
  }
}

function visibleIssues(row: ClaimItem) {
  return (row.issues ?? []).filter(
    (issue) =>
      issue.field !== "包装尺寸" ||
      issue.message !== "来源未提供长宽高，草稿使用 999×999×999 占位，发布前须核实替换"
  );
}

function issueReason(message?: string | null) {
  if (message === "刊登 AI 已返回结果，但资料格式未通过校验，请重新生成") {
    return "OA 校验 AI 返回资料时未通过，旧版未记录具体字段。";
  }
  return message || "该记录未提供具体原因";
}

function formatPackage(info: AliexpressListing["variants"][number]["package"]) {
  const size = [info.length_cm, info.width_cm, info.height_cm].map((value) => value ?? "缺");
  return `${info.weight_kg ? `${info.weight_kg} kg` : "缺少包装重量"} / ${size.join(" × ")} cm`;
}

function selectSources(rows: ClaimOptions["sources"]) {
  sourceIds.value = rows.filter((row) => !row.from_pool).map((row) => row.id);
  poolIds.value = rows.filter((row) => row.from_pool).map((row) => row.id);
}

function merchantCode(code: string, fromPool: boolean) {
  return fromPool ? code.replace(/^collect-(.+)-(\d{4,})$/, "COLLECT-$1$2") : code;
}

function displaySkuCode(code: string) {
  return code.replace(/^collect-(.+)-(\d{4,})(-\d{2,})$/, "COLLECT-$1$2$3");
}

function offerId(url: string) {
  return url.match(/\/offer\/(\d+)\.html(?:[?#]|$)/i)?.[1];
}

function offerUrl(url: string) {
  return `https://detail.1688.com/offer/${offerId(url)}.html`;
}

function selectShop(platform: ShopPlatform, id?: number) {
  const remaining = options.value.shops.filter((shop) =>
    shop.platform !== platform && storeIds.value.includes(shop.id)
  ).map((shop) => shop.id);
  storeIds.value = id === undefined ? remaining : [...remaining, id];
  void loadOptions(1);
}

function changePageSize(size: number) {
  pageSize.value = size;
  void loadOptions(1);
}

async function loadOptions(page = 1) {
  if (!visible.value) return;
  const request = ++optionsRequest;
  loading.value = true;
  rememberOpenSelection();
  closeSkuSelection();
  selectSources([]);
  options.value.sources = [];
  try {
    const { data } = await DianxiaomiAPI.options(keyword.value.trim(), [...storeIds.value], page, pageSize.value);
    if (request !== optionsRequest) return;
    options.value = data.data;
    sourcePage.value = data.data.page;
    sourceTotal.value = data.data.total;
  } catch {
    if (request !== optionsRequest) return;
    sourceTotal.value = 0;
    sourcePage.value = 1;
  } finally {
    if (request === optionsRequest) loading.value = false;
  }
}

async function deleteVerified(id: string, item?: ClaimItem) {
  if (deletingId.value) return;
  try {
    await ElMessageBox.confirm(
      `确认删除${item ? offerId(item.source_url) + " · " + item.shop.shop_id : "整批 " + id.slice(0, 8)}？核实全部所选项均不存在后，清除本机记录和对应去重限制。不会删除店小秘商品。`,
      item ? "删除单项" : "删除批次",
      { confirmButtonText: "删除", cancelButtonText: "取消", type: "warning" }
    );
  } catch {
    return;
  }
  if (deletingId.value || !queue.value?.jobs.some(job => job.job_id === id && job.can_delete)) return;
  deletingId.value = id;
  try {
    queue.value = (await DianxiaomiAPI.deleteVerified(id, item)).data.data;
    if (expandedJobId.value === id) {
      ++resultRequest;
      resultsLoading.value = false;
      expandedJobId.value = undefined;
      results.value = [];
      if (item && queue.value.jobs.some(job => job.job_id === id)) await toggleResults(id);
    }
    ElMessage.success(item ? "已删除单项" : "已删除批次");
    if (storeIds.value.length) await loadOptions(sourcePage.value);
  } catch {
    // HTTP 拦截器已提示核实失败，避免同一错误再次进入 Vue 全局异常处理。
    return;
  } finally {
    deletingId.value = "";
    await loadQueue();
  }
}

async function loadQueue() {
  if (queueLoading.value || switching.value || deletingId.value) return;
  queueLoading.value = true;
  try {
    queue.value = (await DianxiaomiAPI.queue()).data.data;
    queueError.value = "";
  } catch {
    queue.value = undefined;
    queueError.value = "无法读取 Collector 队列，请确认店小秘执行服务已启用后刷新。";
  } finally {
    queueLoading.value = false;
  }
}

async function submit() {
  const sourceCount = sourceIds.value.length + poolIds.value.length;
  if (submitting.value || !sourceCount || !storeIds.value.length) return;
  if (sourceCount > 30 || storeIds.value.length > 10) {
    ElMessage.warning("每批最多 30 件商品、10 家店铺，请分批加入");
    return;
  }
  if (variantsLoading.value) return;
  rememberOpenSelection();
  const sources = [...sourceIds.value];
  const pools = [...poolIds.value];
  const stores = [...storeIds.value];
  const choices = skuSelections.value;
  const rows = [
    ...sources.map((id) => ({ id, from_pool: false })),
    ...pools.map((id) => ({ id, from_pool: true })),
  ];
  const signature = JSON.stringify([sources, pools, stores, rows.map((row) => [choices[skuKey(row)], powerChoices.value[skuKey(row)]])]);
  submitting.value = true;
  try {
    const selections = [];
    for (let i = 0; i < rows.length; i += 4) {
      const group = await Promise.all(rows.slice(i, i + 4).map(async (row) => {
        const prior = choices[skuKey(row)];
        if (prior) return { ...row, sku_codes: prior };
        const { data } = await DianxiaomiAPI.listingVariants(row.id, row.from_pool);
        const codes = data.data.filter((sku) => (sku.stock ?? 0) > 0).map((sku) => sku.sku_code);
        return { ...row, sku_codes: codes };
      }));
      if (choices !== skuSelections.value) return;
      for (const row of group) {
        const key = skuKey(row);
        const label = options.value.sources.find((source) => skuKey(source) === key)?.code || key;
        if (!row.sku_codes.length || row.sku_codes.length > 100) {
          ElMessage.warning(row.sku_codes.length
            ? `${label} 超过 100 个可售规格，请筛选后再加入`
            : `${label} 未选中有库存的规格，请检查库存或规格选择`);
          return;
        }
        selections.push({ ...row, power_supply: powerChoices.value[key] });
      }
    }
    rememberOpenSelection();
    if (variantsLoading.value || signature !== JSON.stringify([
      sourceIds.value, poolIds.value, storeIds.value, rows.map((row) => [choices[skuKey(row)], powerChoices.value[skuKey(row)]]),
    ])) {
      ElMessage.warning("选择已变化，请重新采集");
      return;
    }
    const requestSignature = JSON.stringify([sources, pools, stores, selections]);
    if (retryKey?.signature !== requestSignature) {
      retryKey = { signature: requestSignature, id: crypto.randomUUID() };
    }
    const { data: { data: result } } = await DianxiaomiAPI.enqueue(
      sources, stores, retryKey.id, pools, selections
    );
    retryKey = undefined;
    if (result.submitted) {
      if (choices === skuSelections.value) await loadOptions(sourcePage.value);
      ElMessage.success(`店小秘任务已入队，共 ${result.submitted} 个批次，首批 ${result.job_id?.slice(0, 8)}`);
    }
    if (result.skipped.length) {
      ElMessage.info(`已跳过 ${result.skipped.length} 项，${result.skipped.slice(0, 3).join("；")}`);
    }
    await loadQueue();
  } catch {
    // 相同选择重试时复用请求标识，防止超时后重复排队。
  } finally {
    submitting.value = false;
  }
}

async function changeSwitch(enabled: boolean | string | number) {
  if (typeof enabled !== "boolean" || switching.value || queueLoading.value) return;
  switching.value = true;
  try {
    queue.value = (await DianxiaomiAPI.switch(enabled)).data.data;
  } catch {
    queue.value = undefined;
  } finally {
    switching.value = false;
  }
}

function batchRowClass({ row }: { row: ClaimJob }) {
  return row.state === "succeeded" ? "batch-result-row" : "";
}

function toggleBatchRow(row: ClaimJob) {
  if (row.state === "succeeded") void toggleResults(row.job_id);
}

async function toggleResults(id: string) {
  const request = ++resultRequest;
  const isOpen = expandedJobId.value === id;
  expandedJobId.value = isOpen ? undefined : id;
  results.value = [];
  resultsLoading.value = !isOpen;
  if (isOpen) return;
  try {
    const data = (await DianxiaomiAPI.result(id)).data.data.items;
    if (resultRequest === request) results.value = data;
  } catch {
    if (resultRequest === request) expandedJobId.value = undefined;
  } finally {
    if (resultRequest === request) resultsLoading.value = false;
  }
}

async function openLogin() {
  const tab = window.open("", "_blank");
  if (!tab) {
    ElMessage.warning("请允许浏览器打开新的登录窗口");
    return;
  }
  tab.opener = null;
  loginBusy.value = true;
  try {
    const { operation_id: id } = (await DianxiaomiAPI.login()).data.data;
    const deadline = Date.now() + 80_000;
    while (Date.now() < deadline && !tab.closed) {
      const { state, reason } = (await DianxiaomiAPI.loginProgress(id)).data.data;
      if (state === "completed") {
        const { url } = (await DianxiaomiAPI.loginEntry(id)).data.data;
        if (
          !/^https:\/\//.test(url) &&
          !/^http:\/\/(127\.0\.0\.1|localhost|\[::1\])(:\d+)?\//.test(url)
        )
          throw new Error();
        tab.location.href = url;
        loginTab = tab;
        return;
      }
      if (["failed", "expired", "cancelled"].includes(state)) {
        const messages: Record<string, string> = {
          browser_start_failed: "Collector 浏览器启动失败，请联系管理员检查运行环境。",
          network_failed: "Collector 无法打开店小秘登录页，请检查 Collector 的网络连接。",
          timeout: "Collector 打开店小秘登录页超时，请稍后重试。",
          window_busy: "Collector 正在处理另一个登录会话，请稍后重试。",
        };
        ElMessage.warning(
          messages[reason ?? ""] ?? "Collector 登录申请未完成，请重新打开登录窗口。"
        );
        tab.close();
        return;
      }
      await new Promise((resolve) => setTimeout(resolve, 1000));
    }
    if (!tab.closed) ElMessage.warning("等待 Collector 登录入口超时，请稍后重试。");
    tab.close();
  } catch {
    tab.close();
    ElMessage.warning("无法打开店小秘登录入口");
  } finally {
    loginBusy.value = false;
  }
}

function stopRefresh() {
  if (refreshTimer) clearInterval(refreshTimer);
  refreshTimer = undefined;
}

watch(visible, (open) => {
  stopRefresh();
  window.removeEventListener("focus", loadSession);
  listing.value = undefined;
  if (!open) {
    ++optionsRequest;
    sourcePage.value = 1;
    sourceTotal.value = 0;
    storeIds.value = [];
    ++previewRequest;
    ++resultRequest;
    expandedJobId.value = undefined;
    resultsLoading.value = false;
    results.value = [];
    closeSkuSelection();
    skuSelections.value = {};
    powerChoices.value = {};
    return;
  }
  void loadSession();
  void loadOptions();
  void loadQueue();
  window.addEventListener("focus", loadSession);
  refreshTimer = setInterval(() => {
    if (loginTab) {
      void loadSession();
      if (loginTab.closed) loginTab = undefined;
    }
    if (queue.value?.jobs.some((job) => ["preparing", "queued", "running"].includes(job.state)))
      void loadQueue();
  }, 5000);
});
onBeforeUnmount(() => {
  stopRefresh();
  window.removeEventListener("focus", loadSession);
});
</script>

<style scoped>
.batch-table :deep(.batch-result-row) {
  cursor: pointer;
}

.batch-table :deep(.batch-expander .cell) {
  display: none;
}

.batch-table :deep(.el-table__expanded-cell) {
  padding: 0;
}

.batch-detail {
  padding-inline-end: 8px;
  overflow-wrap: anywhere;
}

.batch-issue {
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

.workflow-actions,
.session-actions {
  margin: 12px 0;
}

.source-search {
  display: flex;
  align-items: center;
  gap: 8px;
  width: min(100%, 360px);
}

.source-table,
.listing-sku-actions :deep(.el-button) {
  font-size: 13px;
}

.selected-stores {
  margin-block: 8px;
  overflow-wrap: anywhere;
}

.claim-shop-groups {
  display: grid;
  gap: 8px;
  min-width: 0;
}

.claim-shop-platform {
  font-weight: 600;
}

.claim-shop-options {
  display: flex;
  flex-wrap: wrap;
  gap: 4px 20px;
  padding-inline-start: 22px;
}

.source-pagination {
  margin-top: 12px;
  justify-content: flex-end;
  flex-wrap: wrap;
}

.claim-shop-options :deep(.el-radio) {
  margin-right: 0;
}

.listing-sku-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: center;
  gap: 2px 8px;
}

.sku-selection-panel {
  padding-block: 6px;
}

.sku-selection-list {
  /* Match the image edge after the 50px selection column. */
  margin-inline-start: 64px;
  margin-block-end: 6px;
}

.sku-choice {
  display: flex;
  align-items: center;
  gap: 8px;
}

.sku-checkbox {
  min-height: 44px;
  height: auto;
  white-space: normal;
}

.source-image {
  flex: none;
  width: 40px;
  height: 40px;
  vertical-align: middle;
}

.source-title-link {
  color: var(--el-color-primary);
  overflow-wrap: anywhere;
}

.source-title-link:hover {
  text-decoration: underline;
}
</style>
