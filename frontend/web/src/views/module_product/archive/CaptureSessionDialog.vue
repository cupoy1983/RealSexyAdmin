<!-- 平台采集会话弹框：登录按钮 / 五态提示 / 实际检查流程（ADR-0046 决策 14，设计文档 7.4） -->
<template>
  <ElDialog
    :model-value="modelValue"
    title="1688 采集会话"
    width="min(680px, 94vw)"
    :close-on-click-modal="false"
    append-to-body
    @update:model-value="close"
  >
    <div v-loading="loading">
      <ElAlert
        :type="alertType"
        :title="alertType === 'success' ? '已登录' : (status?.label ?? '暂时无法判断')"
        :description="alertType === 'success' ? '' : (status?.hint ?? '正在读取 1688 登录状态…')"
        :style="alertType === 'success' ? { '--el-alert-title-font-size': '16px' } : undefined"
        :closable="false"
        show-icon
        style="margin-bottom: 12px"
      />

      <ElForm label-width="76px" size="small" style="margin-bottom: 8px">
        <ElFormItem label="会话名">
          <ElSelect
            v-model="sessionName"
            filterable
            allow-create
            default-first-option
            :disabled="busy"
            placeholder="选择或输入会话名"
            style="width: 100%"
            @change="applySessionName"
          >
            <ElOption v-for="name in sessionNameOptions" :key="name" :label="name" :value="name" />
          </ElSelect>
          <div class="hint" style="margin-top: 4px; line-height: 1.6">
            会话名决定登录态存在 collector 的哪个文件，换名字就是另一个会话、不会串用；
            登录前请确认，已保存过的会话名会提示是否覆盖。
          </div>
        </ElFormItem>
      </ElForm>

      <ElDescriptions :column="2" size="small" border>
        <ElDescriptionsItem label="平台 / 账号">
          {{ scope?.platform ?? "1688" }} / {{ scope?.session_name ?? "—" }}
        </ElDescriptionsItem>
        <ElDescriptionsItem label="最近检查">{{ checkedAtText }}</ElDescriptionsItem>
        <ElDescriptionsItem label="已保存登录态">{{ savedText }}</ElDescriptionsItem>
        <ElDescriptionsItem label="原因码">{{ status?.reason ?? "—" }}</ElDescriptionsItem>
      </ElDescriptions>

      <div v-if="errorText" class="hint" style="margin-top: 10px; color: var(--el-color-danger)">
        {{ errorText }}
      </div>

      <template v-if="status?.can_capture">
        <ElForm label-width="76px" size="small" style="margin-top: 12px">
          <ElFormItem label="1688 链接">
            <ElInput
              v-model="jobUrl"
              :disabled="jobBusy"
              placeholder="https://detail.1688.com/offer/123456.html"
              clearable
            />
          </ElFormItem>
          <ElFormItem>
            <ElButton
              type="primary"
              :loading="jobBusy"
              :disabled="!jobUrl.trim()"
              @click="handleSubmitJob(false)"
            >
              开始采集
            </ElButton>
            <ElButton
              v-if="job?.replayed && cacheHold > 0"
              type="warning"
              :disabled="jobBusy"
              @click="handleRefresh"
            >
              重新采集（{{ cacheHold }}）
            </ElButton>
            <span class="hint" style="margin-left: 8px"
              >单条采集；采完在下面确认信息后发布到快麦。</span
            >
          </ElFormItem>
        </ElForm>

        <div v-if="jobBusy && jobResult" class="hint" style="color: var(--el-color-warning)">
          正在重新采集，下面先保留上次结果，新结果回来后会替换。
        </div>

        <div v-if="jobError" class="hint" style="color: var(--el-color-danger)">{{ jobError }}</div>

        <ElDescriptions v-if="job" :column="2" size="small" border style="margin-top: 4px">
          <ElDescriptionsItem label="任务状态">{{ jobStateText }}</ElDescriptionsItem>
          <ElDescriptionsItem label="任务 ID">{{ job.job_id.slice(0, 8) }}…</ElDescriptionsItem>
          <ElDescriptionsItem label="来源会话">{{ job.session_name || "—" }}</ElDescriptionsItem>
          <template v-if="jobResult">
            <ElDescriptionsItem label="图片"
              >{{ jobResult.images?.length ?? 0 }} 张</ElDescriptionsItem
            >
            <ElDescriptionsItem label="价格档"
              >{{ jobResult.price_tiers?.length ?? 0 }} 档</ElDescriptionsItem
            >
            <ElDescriptionsItem label="规格"
              >{{ jobResult.sku?.variants?.length ?? 0 }} 条</ElDescriptionsItem
            >
            <ElDescriptionsItem label="缺失字段">
              {{ jobResult.missing_fields?.join("、") || "无" }}
            </ElDescriptionsItem>
          </template>
        </ElDescriptions>

        <template v-if="jobResult">
          <ElDivider content-position="left">保存采集产品</ElDivider>
          <ElForm label-width="115px" size="small">
            <template v-if="canClaimToDianxiaomi">
              <ElFormItem>
                <ElCheckbox
                  v-model="alsoClaim"
                  :disabled="saveOptionsLocked"
                  @change="loadClaimShops"
                >
                  同时认领到店小秘采集箱
                </ElCheckbox>
              </ElFormItem>
              <ElFormItem v-if="alsoClaim" label="店小秘店铺">
                <span v-if="shopsBusy">正在读取店铺…</span>
                <span v-else-if="!claimShops.length">暂无可选店铺</span>
                <ElCheckboxGroup
                  v-else
                  v-model="claimShopIds"
                  :disabled="saveOptionsLocked"
                  class="claim-shop-options"
                >
                  <ElCheckbox v-for="shop in claimShops" :key="shop.id" :value="shop.id">
                    {{ shop.name }}
                  </ElCheckbox>
                </ElCheckboxGroup>
              </ElFormItem>
              <ElFormItem v-if="alsoClaim && canClaimToPending">
                <ElCheckbox v-model="claimToPending" :disabled="saveOptionsLocked">
                  保存到速卖通待发布
                </ElCheckbox>
              </ElFormItem>
            </template>
            <ElFormItem v-if="canPublishToKuaimai" label="保存位置">
              <ElRadioGroup v-model="saveDestination" :disabled="saveOptionsLocked">
                <ElRadio value="kuaimai">发布到快麦</ElRadio>
                <ElRadio value="pool">采集产品库</ElRadio>
              </ElRadioGroup>
            </ElFormItem>
            <ElFormItem v-if="saveDestination === 'pool'" label="亚马逊类目">
              <ElSelect
                v-model="poolCategory"
                filterable
                :disabled="saveOptionsLocked"
                placeholder="选择采集产品库类目"
                @visible-change="loadPoolCategories"
              >
                <ElOption
                  v-for="cat in poolCategories"
                  :key="cat.code"
                  :label="cat.name"
                  :value="cat.code"
                />
              </ElSelect>
            </ElFormItem>
          </ElForm>
          <div v-if="pendingClaim?.toPending && !pendingClaim.skuCodes" v-loading="claimBusy">
            <p>确认这次刊登的 SKU，同批店铺共用这份清单。</p>
            <ElScrollbar max-height="230px">
              <ElCheckboxGroup v-model="claimSkuCodes">
                <div v-for="sku in claimVariants" :key="sku.sku_code">
                  <ElCheckbox :value="sku.sku_code" :disabled="!sku.stock">
                    {{ sku.sku_code }} · {{ sku.name }} · 库存 {{ sku.stock ?? "未知" }}
                  </ElCheckbox>
                </div>
              </ElCheckboxGroup>
            </ElScrollbar>
            <ElEmpty v-if="!claimBusy && !claimVariants.length" description="暂无可选规格" />
          </div>
          <ElDivider v-if="saveDestination === 'kuaimai'" content-position="left">发布到快麦</ElDivider>
          <ElForm v-if="saveDestination === 'kuaimai'" label-width="76px" size="small">
            <ElFormItem label="自动映射">
              <ElSwitch v-model="autoMapping" :disabled="publishBusy" />
              <span style="margin-left: 8px"
                >自动建立快麦 1688 映射（关闭不影响商品发布及来源关联）</span
              >
            </ElFormItem>
            <ElFormItem label="末级类目" required>
              <ElSelect
                v-model="publishForm.seller_cat_cid"
                filterable
                placeholder="请选择末级类目"
                style="width: 100%"
              >
                <ElOption
                  v-for="cat in leafCats"
                  :key="cat.cid"
                  :label="`${cat.path}（前缀：${cat.code_prefix || '未配置'}）`"
                  :value="cat.cid"
                />
              </ElSelect>
            </ElFormItem>
            <ElFormItem label="商品名称">
              <ElInput v-model="publishForm.title" maxlength="128" />
            </ElFormItem>
            <ElFormItem label="成本价">
              <ElInputNumber v-model="publishForm.purchase_price" :min="0" :precision="2" />
            </ElFormItem>
            <ElFormItem label="重量(Kg)">
              <ElInputNumber v-model="publishForm.weight" :min="0" :precision="3" />
            </ElFormItem>
          </ElForm>

          <ElTable :data="publishSkus" size="small" border>
            <ElTableColumn label="规格图" width="78" align="center">
              <template #default="{ row }">
                <ElImage
                  v-if="row.sku_pic_path"
                  :src="row.sku_pic_path"
                  referrerpolicy="no-referrer"
                  fit="contain"
                  style="width: 42px; height: 42px"
                />
                <span v-else>—</span>
              </template>
            </ElTableColumn>
            <ElTableColumn label="规格名" min-width="120">
              <template #default="{ row }">
                <ElInput
                  v-if="saveDestination === 'kuaimai'"
                  v-model="row.properties_name"
                  :disabled="saveOptionsLocked"
                  size="small"
                />
                <span v-else>{{ row.source_spec_name }}</span>
              </template>
            </ElTableColumn>
            <ElTableColumn v-if="saveDestination === 'kuaimai'" label="成本价" width="130">
              <template #default="{ row }">
                <ElInputNumber
                  v-model="row.purchase_price"
                  :min="0"
                  :precision="2"
                  size="small"
                  controls-position="right"
                  style="width: 100%"
                />
              </template>
            </ElTableColumn>
            <ElTableColumn v-if="saveDestination === 'kuaimai'" label="重量Kg" width="120">
              <template #default="{ row }">
                <ElInputNumber
                  v-model="row.weight"
                  :min="0"
                  :precision="3"
                  size="small"
                  controls-position="right"
                  style="width: 100%"
                />
              </template>
            </ElTableColumn>
            <ElTableColumn
              label="操作"
              width="68"
              fixed="right"
              align="center"
              class-name="capture-sku-actions"
            >
              <template #default="{ $index }">
                <ElButton link type="danger" :disabled="saveOptionsLocked" @click="removeSku($index)">
                  删除
                </ElButton>
              </template>
            </ElTableColumn>
          </ElTable>
        </template>
      </template>
    </div>

    <template #footer>
      <div style="display: flex; gap: 8px; align-items: center">
        <ElButton
          v-if="actionLabel"
          type="warning"
          plain
          :loading="busy"
          :disabled="!scope"
          @click="status?.action === 'retry' ? handleCheck(false) : handleLogin()"
        >
          {{ actionLabel }}
        </ElButton>
        <ElButton @click="close(false)">关闭</ElButton>
        <ElButton
          v-if="jobResult && saveDestination === 'pool'"
          type="primary"
          :loading="poolBusy"
          :disabled="saveOptionsLocked"
          @click="handleSavePool"
        >
          {{ poolSaved ? `已保存 ${poolSaved}` : "保存到采集产品库" }}
        </ElButton>
        <ElButton
          v-if="pendingClaim"
          :loading="claimBusy"
          :disabled="pendingClaim.toPending && !pendingClaim.skuCodes && claimVariants.length > 0 &&
            (!claimSkuCodes.length || claimSkuCodes.length > 100)"
          @click="confirmClaim"
        >
          {{ pendingClaim.toPending && !pendingClaim.skuCodes
            ? (claimVariants.length ? "确认 SKU 并加入工作流" : "重新读取刊登规格")
            : "重试店小秘入队" }}
        </ElButton>
        <ElButton
          v-if="jobResult && saveDestination === 'kuaimai' && canPublishToKuaimai"
          type="primary"
          :loading="publishBusy"
          :disabled="saveOptionsLocked"
          style="margin-left: auto"
          @click="handlePublish"
        >
          发布到快麦
        </ElButton>
      </div>
    </template>
  </ElDialog>
</template>

<script setup lang="ts">
import ArchiveAPI, { type ItemCreateForm } from "@/api/module_product/archive";
import DianxiaomiAPI, { type AliexpressListing, type ClaimOptions } from "@/api/module_product/dianxiaomi";
import { captureSpecImage } from "./capture-images";
import CaptureSessionAPI, {
  type CaptureCapabilities,
  type CaptureJob,
  type CaptureJobResult,
  type CaptureSessionOperation,
  type CaptureSessionScope,
  type CaptureSessionStatus,
  type CurrentProductResult,
} from "@/api/module_product/capture";
import { ElMessage, ElMessageBox } from "element-plus";
import { computed, onBeforeUnmount, reactive, ref, watch } from "vue";
import { checkPerm } from "@/utils/checkPerm";

defineOptions({ name: "CaptureSessionDialog" });

interface LeafCat {
  cid: number;
  path: string;
  code_prefix: string;
}

const props = defineProps<{ modelValue: boolean; leafCats?: LeafCat[] }>();
const emit = defineEmits<{
  (e: "update:modelValue", value: boolean): void;
  (e: "published", payload: { outer_id: string; seller_cat_cid?: number }): void;
}>();

const SESSION_NAME_KEY = "product_capture_session_name";
const SESSION_NAME_RE = /^[a-zA-Z0-9_\u3400-\u4dbf\u4e00-\u9fff-]{1,48}$/;
const FALLBACK_SESSION_NAME = "default-1688";

const loading = ref(false);
const busy = ref(false);
const status = ref<CaptureSessionStatus | null>(null);
const scope = ref<CaptureSessionScope | null>(null);
const sessionName = ref("");
const sessionNameOptions = ref<string[]>([]);
const errorText = ref("");
const jobUrl = ref("");
const jobBusy = ref(false);
const job = ref<CaptureJob | null>(null);
const jobResult = ref<CaptureJobResult | null>(null);
// 当前屏幕上这份结果对应的链接：只有换了链接才清空结果，同链接（含重新采集）一律保留旧结果到新结果回来
const resultUrl = ref("");
// 每个链接最近一次的采集任务（含重新采集产生的新任务）：再点「开始采集」直接显示这一份，
// 不走固定幂等键，避免又把第一次的旧结果拉回来。落 localStorage，刷新页面也还记得。
// handoff 第 1 条：结果按链接共享、不按会话分组；同时记住采集时的会话名，
// 切换账号后仍展示这份结果，但「来源会话」显示的是实际采集的那个账号。
interface LatestJobRecord {
  job_id: string;
  session_name?: string;
}

const LATEST_JOB_KEY = "product_capture_latest_jobs";
const latestJobByUrl = new Map<string, LatestJobRecord>(
  Object.entries(readLatestJobs()).map(([url, value]) => [
    url,
    typeof value === "string" ? { job_id: value } : value,
  ])
);

function readLatestJobs(): Record<string, string | LatestJobRecord> {
  try {
    const raw = localStorage.getItem(LATEST_JOB_KEY);
    return raw ? (JSON.parse(raw) as Record<string, string | LatestJobRecord>) : {};
  } catch {
    return {};
  }
}

function forgetLatestJob(url: string) {
  latestJobByUrl.delete(url);
  try {
    const all = readLatestJobs();
    delete all[url];
    localStorage.setItem(LATEST_JOB_KEY, JSON.stringify(all));
  } catch {
    /* 存不进就算了，内存里已经删掉 */
  }
}

function rememberLatestJob(url: string, jobId: string, sessionName?: string) {
  const record: LatestJobRecord = { job_id: jobId, session_name: sessionName };
  latestJobByUrl.set(url, record);
  try {
    const all = readLatestJobs();
    all[url] = record;
    const keys = Object.keys(all);
    // 只留最近 100 个链接，别让 localStorage 无限长
    for (const key of keys.slice(0, Math.max(0, keys.length - 100))) delete all[key];
    localStorage.setItem(LATEST_JOB_KEY, JSON.stringify(all));
  } catch {
    /* 存不下就只记在内存里，不影响本次会话 */
  }
}
const jobError = ref("");
// Collector 是否提供 current_product：false 时普通采集直接提示版本不满足，不偷偷新建任务
const currentProductLookup = ref<boolean | null>(null);
const publishBusy = ref(false);
const poolBusy = ref(false);
const poolCategory = ref("");
const poolCategories = ref<{ code: string; name: string }[]>([]);
const poolSaved = ref("");
const canPublishToKuaimai = computed(() => checkPerm("module_product:archive:create"));
const canClaimToDianxiaomi = computed(() => checkPerm("module_product:dianxiaomi:claim"));
const saveDestination = ref<"kuaimai" | "pool">("pool");
const alsoClaim = ref(false);
const claimShopIds = ref<number[]>([]);
const claimShops = ref<ClaimOptions["shops"]>([]);
const shopsBusy = ref(false);
const claimBusy = ref(false);
const claimToPending = ref(false);
const claimVariants = ref<AliexpressListing["variants"]>([]);
const claimSkuCodes = ref<string[]>([]);
const pendingClaim = ref<{
  id: number;
  pool: boolean;
  storeIds: number[];
  key: string;
  toPending: boolean;
  skuCodes?: string[];
}>();
const canClaimToPending = computed(() =>
  claimShopIds.value.length > 0 &&
  claimShopIds.value.every((id) => claimShops.value.some((shop) => shop.id === id && shop.platform === "aliexpress_full"))
);
watch(canClaimToPending, (enabled) => {
  if (!enabled) claimToPending.value = false;
});
const autoMapping = ref(true);
const published = ref(false);
const saveOptionsLocked = computed(
  () => publishBusy.value || poolBusy.value || published.value || !!poolSaved.value || !!pendingClaim.value
);
const publishForm = reactive<{
  seller_cat_cid?: number;
  title: string;
  purchase_price?: number;
  weight?: number;
}>({ seller_cat_cid: undefined, title: "", purchase_price: undefined, weight: undefined });
const publishSkus = ref<
  {
    properties_name: string;
    source_sku_id: string;
    source_spec_name: string;
    sku_pic_path?: string;
    purchase_price?: number;
    weight?: number;
  }[]
>([]);
// 复用上次结果时的 3 秒宽限期：倒计时结束才认定「采集完成」，期间点「重新采集」立刻重采
const CACHE_HOLD_SECONDS = 3;
const cacheHold = ref(0);
let holdTimer: ReturnType<typeof setInterval> | null = null;
let pollToken = 0;
// 提交序号：新一轮提交开始时自增，旧一轮的收尾不再清 busy 标记、也不再用旧结果覆盖新任务
let submitSeq = 0;
// handoff 第 4 条：在 noVNC 里人工保存登录后回到本页会触发 window.focus，
// 只读刷新一次会话状态；防抖 800ms，避免切窗口频繁打接口。
let focusHandler: (() => void) | null = null;
let focusTimer: ReturnType<typeof setTimeout> | null = null;

const alertType = computed<"success" | "warning" | "info" | "error">(() => {
  switch (status.value?.display) {
    case "valid":
      return "success";
    case "unknown":
      return "info";
    case "verification_required":
    case "login_required":
    case "not_logged_in":
      return "warning";
    default:
      return "info";
  }
});

const checkedAtText = computed(() => {
  if (!status.value?.checked_at) return "尚未检查";
  const time = new Date(status.value.checked_at * 1000).toLocaleString();
  // 缓存时长由 collector 决定（valid 12 小时、其它 60 秒），前端不写死秒数
  return status.value.fresh ? `${time}（缓存有效，点检查秒回）` : `${time}（缓存已过期）`;
});

const savedText = computed(() => {
  if (status.value?.saved === true) return "是";
  if (status.value?.saved === false) return "否";
  return "未知";
});

const JOB_STATE_TEXT: Record<string, string> = {
  queued: "排队中",
  running: "采集中",
  succeeded: "采集完成",
  failed: "采集失败",
  needs_login: "需要登录",
  needs_verification: "需要验证",
};
const jobStateText = computed(() => {
  // 复用上次结果：宽限期内先不宣布「采集完成」（倒计时只在按钮上，不在这一格重复）
  if (cacheHold.value > 0 && job.value?.state === "succeeded") {
    return "复用上次结果";
  }
  return JOB_STATE_TEXT[job.value?.state ?? ""] ?? (job.value?.state || "—");
});

/** 重量统一成 Kg：采集侧可能是 g，也可能是 kg。 */
function toKg(value: unknown, unit: unknown): number | undefined {
  const num = Number(value);
  if (!Number.isFinite(num) || num <= 0) return undefined;
  const normalized = String(unit ?? "kg").toLowerCase();
  const kg = normalized === "g" ? num / 1000 : num;
  return Number(kg.toFixed(3));
}

/** 把采集结果填进发布表单：有阶梯价取最高档，无阶梯价按每个 SKU 自己的价。 */
function fillPublish(result: CaptureJobResult) {
  const tierPrices = (result.price_tiers ?? [])
    .map((tier) => Number(tier.price))
    .filter((price) => Number.isFinite(price) && price > 0);
  const maxTier = tierPrices.length ? Math.max(...tierPrices) : undefined;
  const variants = result.sku?.variants ?? [];
  const rows = variants.map((variant) => {
    const price = Number(variant.price);
    return {
      properties_name: variant.spec_key || "默认",
      source_sku_id: String(variant.source_sku_id || ""),
      source_spec_name: variant.spec_key || "默认",
      sku_pic_path: captureSpecImage(result.sku, variant.spec_key || ""),
      purchase_price: maxTier ?? (Number.isFinite(price) && price > 0 ? price : undefined),
      weight: toKg(variant.weight_raw, variant.weight_unit),
    };
  });
  if (!rows.length) {
    rows.push({
      properties_name: "默认",
      source_sku_id: "",
      source_spec_name: "默认",
      sku_pic_path: undefined,
      purchase_price: maxTier,
      weight: undefined,
    });
  }
  const skuPrices = rows
    .map((row) => row.purchase_price)
    .filter((price): price is number => typeof price === "number");
  publishForm.title = result.title ?? "";
  publishForm.purchase_price = maxTier ?? (skuPrices.length ? Math.max(...skuPrices) : undefined);
  publishForm.weight = toKg(result.weight_raw, result.weight_unit);
  publishSkus.value = rows;
}

const actionLabel = computed(() => {
  const labels: Record<string, string> = {
    login: "点击登录 1688",
    verify: "点击处理验证",
    relogin: "点击重新登录 1688",
    retry: "重新检查",
  };
  return status.value?.action ? (labels[status.value.action] ?? "") : "";
});

function unknownStatus(hint: string, message = ""): CaptureSessionStatus {
  return {
    platform: scope.value?.platform ?? "1688",
    session_name: scope.value?.session_name ?? sessionName.value ?? FALLBACK_SESSION_NAME,
    state: "unknown",
    display: "unknown",
    label: "暂时无法判断",
    action: "retry",
    hint,
    can_capture: false,
    degraded: true,
    saved: null,
    message,
  };
}

async function loadStatus() {
  if (!scope.value) return;
  // 记录发请求时的会话名：请求途中用户换了会话，旧响应回来不能覆盖新会话的状态
  //（handoff 第 3／4 条：不把旧账号的登录状态显示成新账号的）
  const expected = scope.value.session_name;
  const res = await CaptureSessionAPI.status(scope.value);
  if (scope.value?.session_name !== expected) return;
  const data = res.data.data;
  // 后端归一化后一定带 label；缺它就说明拿到的是原始结构或空数据，不要覆盖当前状态，
  // 否则弹框会掉回「暂时无法判断／正在读取」的默认文案。
  if (data?.label) {
    status.value = data;
  } else if (!status.value) {
    status.value = unknownStatus("状态数据为空，请重新打开弹框或稍后重试");
  }
}

/** 人工保存登录后回到页面自动刷新一次会话状态（只读，不打开浏览器、不轮询）。 */
function attachFocusRefresh() {
  detachFocusRefresh();
  focusHandler = () => {
    if (focusTimer) clearTimeout(focusTimer);
    focusTimer = setTimeout(() => {
      focusTimer = null;
      void loadStatus().catch(() => undefined);
    }, 800);
  };
  window.addEventListener("focus", focusHandler);
}

function detachFocusRefresh() {
  if (focusHandler) window.removeEventListener("focus", focusHandler);
  if (focusTimer) {
    clearTimeout(focusTimer);
    focusTimer = null;
  }
  focusHandler = null;
}

/** 会话名是用户显式选的：换名字就换一个会话，重新查它的状态，不沿用上一个的结果。 */
async function applySessionName() {
  const name = sessionName.value.trim();
  if (!SESSION_NAME_RE.test(name)) {
    ElMessage.warning("会话名只能用中文、字母、数字、下划线或连字符，1–48 位");
    sessionName.value = scope.value?.session_name ?? "";
    return;
  }
  if (!scope.value) return;
  scope.value = { ...scope.value, session_name: name };
  localStorage.setItem(SESSION_NAME_KEY, name);
  if (!sessionNameOptions.value.includes(name)) sessionNameOptions.value.push(name);
  sessionName.value = name;
  loading.value = true;
  errorText.value = "";
  status.value = null;
  try {
    await loadStatus();
  } catch {
    status.value = unknownStatus("查询该会话状态失败，稍后重试");
  } finally {
    loading.value = false;
  }
}

async function init() {
  saveDestination.value = canPublishToKuaimai.value ? "kuaimai" : "pool";
  alsoClaim.value = false;
  claimToPending.value = false;
  claimVariants.value = [];
  claimSkuCodes.value = [];
  claimShopIds.value = [];
  poolCategory.value = "";
  poolSaved.value = "";
  pendingClaim.value = undefined;
  autoMapping.value = true;
  published.value = false;
  loading.value = true;
  stopCacheHold();
  errorText.value = "";
  status.value = null;
  job.value = null;
  jobResult.value = null;
  resultUrl.value = "";
  jobError.value = "";
  publishSkus.value = [];
  publishForm.title = "";
  publishForm.purchase_price = undefined;
  publishForm.weight = undefined;
  publishForm.seller_cat_cid = undefined;
  const remembered = localStorage.getItem(SESSION_NAME_KEY) ?? "";
  // 旧的 default 名不再作为候选，也不自动沿用
  const preferred =
    remembered && remembered !== "default" && SESSION_NAME_RE.test(remembered)
      ? remembered
      : FALLBACK_SESSION_NAME;
  // 先用本地记住的名字查状态，不等 capabilities——避免接口慢时弹框一直停在「正在读取」
  sessionName.value = preferred;
  sessionNameOptions.value = [preferred];
  scope.value = { platform: "1688", session_name: preferred };
  try {
    await loadStatus();
  } catch {
    status.value = unknownStatus("采集服务连接异常，稍后重试，不直接判为掉线");
  } finally {
    loading.value = false;
  }
  void refreshCapabilities(preferred);
  attachFocusRefresh();
  // 打开弹框只读状态、不触发检查；实际访问 1688 只在两处发生：采集回报需要登录/验证、或点动作按钮重试。
}

/** capabilities 只用来补平台与默认会话名，失败不影响已经显示出来的状态。 */
async function refreshCapabilities(current: string) {
  try {
    const res = await CaptureSessionAPI.capabilities();
    const caps: CaptureCapabilities = res.data.data ?? {};
    const name = caps.session_name || FALLBACK_SESSION_NAME;
    sessionNameOptions.value = Array.from(new Set([name, current].filter(Boolean)));
    currentProductLookup.value = caps.current_product_lookup ?? null;
    if (caps.degraded) errorText.value = caps.message || "采集服务不可用，稍后重试，不直接判为掉线";
  } catch {
    errorText.value = "采集能力读取失败，会话状态仍可单独查询";
  }
}

const OFFER_URL_RE =
  /^https?:\/\/(?:detail|m)\.1688\.com\/offer\/([1-9][0-9]{0,19})\.html(?:[?#].*)?$/i;

/** 和 collector 的 scope 保持一致：同一个商品的不同参数链接视为同一份结果。 */
function canonicalUrl(raw: string): string {
  const text = raw.trim();
  const matched = OFFER_URL_RE.exec(text);
  return matched ? `https://detail.1688.com/offer/${matched[1]}.html` : text;
}

/** 轮询操作进度；检查与登录共用，最长约 90 秒（后端检查上限 75 秒）。关闭弹框即中断。 */
async function pollOperation(id: string): Promise<CaptureSessionOperation | null> {
  const token = ++pollToken;
  for (let i = 0; i < 90; i += 1) {
    await new Promise((resolve) => setTimeout(resolve, 1000));
    if (token !== pollToken) return null;
    let op: CaptureSessionOperation | undefined;
    try {
      op = (await CaptureSessionAPI.operation(id)).data.data;
    } catch {
      continue;
    }
    if (!op) continue;
    if (op.state === "completed") return op;
    if (op.state === "failed") {
      const reasons: Record<string, string> = {
        timeout: "操作超时，请稍后重试",
        operation_failed: "采集服务执行失败，请稍后重试",
        process_interrupted: "采集服务中断，请稍后重试",
        window_busy: "Collector 正在处理其他会话，请稍后再试",
        queue_full: "采集服务排队已满，请稍后再试",
      };
      ElMessage.warning(reasons[op.reason ?? ""] ?? "操作失败，请稍后重试");
      return null;
    }
  }
  ElMessage.warning("操作超时，请稍后重试");
  return null;
}

/**
 * 检查会话：默认先走 60 秒缓存（fresh 时毫秒级返回）；
 * 缓存过期、或采集回报需要登录/验证时，collector 才真的启动浏览器访问 1688（约 20 秒）。
 * 日常界面不再提供「强制实际检查」按钮，sessions/check 接口保留给运维排查直接调用。
 * silent=true 用于打开弹框时的自动检查，不弹提示。
 */
async function handleCheck(force: boolean, silent = false) {
  if (!scope.value) return;
  busy.value = true;
  errorText.value = "";
  if (!silent) {
    if (force) ElMessage.info("正在实际访问 1688 检查登录态，约 20 秒…");
    else if (status.value?.fresh === false && status.value?.checked_at) {
      // 缓存超过 60 秒，collector 会重新实际访问；先说清楚要等多久，别让人以为卡住
      ElMessage.info("缓存已过期，正在实际检查 1688，约 20 秒…");
    }
  }
  try {
    const res = await CaptureSessionAPI.check(scope.value, force);
    const operationId = res.data.data?.operation_id;
    if (operationId) await pollOperation(operationId);
    // 不管缓存命中还是实际操作，都重新拉一次归一化后的状态：
    // check 返回的 result 是 collector 原始结构（只有 state/reason），缺 label/display/hint，
    // 直接赋给 status 会让弹框掉回「正在读取」的默认文案。
    await loadStatus();
  } catch {
    errorText.value = "会话检查失败，请稍后重试；网络异常不判为掉线";
  } finally {
    busy.value = false;
  }
}

/** 一次点击完成：先开空白页占住用户手势 → 申请 access → 轮询 → 领一次性入口 → 跳 noVNC。 */
async function handleLogin() {
  if (!scope.value) return;
  // 已保存过登录态的会话名，再登录会覆盖它；先让用户确认，再开窗口。
  if (status.value?.saved === true) {
    try {
      await ElMessageBox.confirm(
        `会话「${scope.value.session_name}」已保存过 1688 登录态，继续登录会覆盖它。确定要用这个会话名登录？`,
        "确认覆盖会话",
        { type: "warning", confirmButtonText: "继续登录", cancelButtonText: "换个会话名" }
      );
    } catch {
      return;
    }
  }
  const win = window.open("", "_blank");
  busy.value = true;
  errorText.value = "";
  try {
    const res = await CaptureSessionAPI.access(scope.value);
    const operationId = res.data.data?.operation_id;
    if (!operationId) {
      win?.close();
      ElMessage.warning("未创建接管操作：请检查 collector 是否已配置可达的 noVNC 入口");
      return;
    }
    const op = await pollOperation(operationId);
    if (!op) {
      win?.close();
      return;
    }
    const entry = await CaptureSessionAPI.claimEntry(operationId);
    const url = entry.data.data?.url;
    const localHttp = /^http:\/\/(127\.0\.0\.1|localhost|\[::1\])(:\d+)?\//.test(url ?? "");
    if (!url || (!url.startsWith("https://") && !localHttp)) {
      win?.close();
      throw new Error("接管入口不是 HTTPS 或回环链接");
    }
    if (win) {
      win.location.href = url;
    } else {
      ElMessage.warning("浏览器拦截了新窗口，请允许弹窗后重试");
    }
    await loadStatus();
  } catch {
    win?.close(); // 结果不确定就重新申请 access，不重复消费旧入口
    ElMessage.error("登录入口打开失败，请重试");
  } finally {
    busy.value = false;
  }
}

/** 取任务结果并填表；任务已被换掉（用户点了重新采集）就丢弃，别让旧结果盖住新任务。 */
/** 取结果并填表，成功返回 true。任务已被换掉（用户点了重新采集）就丢弃并返回 false。 */
async function tryFetchJobResult(id: string): Promise<boolean> {
  try {
    const data = (await CaptureSessionAPI.jobResult(id)).data.data ?? null;
    if (job.value?.job_id !== id) return false;
    jobResult.value = data;
    if (data) fillPublish(data);
    return Boolean(data);
  } catch {
    if (job.value?.job_id !== id) return false;
    // 旧任务结果被后面的采集覆盖（410 result_superseded）或读取失败：
    // 按商品读 current 拿最新结果，不新建采集（handoff 第 2 条）。
    return await loadCurrentFallback(id);
  }
}

/** 旧任务结果已被覆盖时，按「平台 + 链接」读当前结果；读不到就返回 false 交给上层提示。 */
async function loadCurrentFallback(id: string): Promise<boolean> {
  const url = canonicalUrl(jobUrl.value);
  if (!url) return false;
  try {
    const data = (
      await CaptureSessionAPI.currentProduct({
        platform: scope.value?.platform ?? "1688",
        url,
      })
    ).data.data;
    if (!data?.available || !data.result) return false;
    jobResult.value = data.result;
    fillPublish(data.result);
    if (data.job?.job_id && data.job.job_id !== id) {
      job.value = data.job;
      rememberLatestJob(url, data.job.job_id, data.job.session_name);
    }
    return true;
  } catch {
    return false;
  }
}

async function fetchJobResult(id: string) {
  const ok = await tryFetchJobResult(id);
  if (!ok && job.value?.job_id === id) {
    jobError.value = "采集已完成，但结果读取失败，请稍后重试";
  }
}

/** 轮询采集任务；采集比检查慢，2 秒一次、最长约 5 分钟。关闭弹框即中断。 */
async function pollJob(id: string) {
  const token = ++pollToken;
  for (let i = 0; i < 150; i += 1) {
    await new Promise((resolve) => setTimeout(resolve, 2000));
    if (token !== pollToken) return;
    try {
      job.value = (await CaptureSessionAPI.jobStatus(id)).data.data ?? job.value;
    } catch {
      continue;
    }
    if (!job.value) continue;
    if (job.value.state === "succeeded") {
      await fetchJobResult(id);
      return;
    }
    if (["failed", "needs_login", "needs_verification"].includes(job.value.state)) return;
  }
  jobError.value = "采集超时（超过 5 分钟），请稍后重试";
}

/**
 * handoff 第 1／2 条：普通读取优先复用已有成功结果。
 * 返回 true 表示已处理（已展示结果或已给出提示），调用方不再提交采集；
 * 返回 false 表示确认「没有结果」，可以走新采集。
 */
async function loadCurrentProduct(url: string, seq: number): Promise<boolean> {
  if (currentProductLookup.value === false) {
    errorText.value = "采集服务版本不满足：不支持查询当前商品结果，请先升级 Collector 后再试";
    if (seq === submitSeq) jobBusy.value = false;
    return true;
  }
  let data: CurrentProductResult | undefined;
  try {
    data = (
      await CaptureSessionAPI.currentProduct({
        platform: scope.value?.platform ?? "1688",
        url,
      })
    ).data.data;
  } catch {
    // 网络／鉴权失败不能被当成「没有结果」，否则会偷偷新建采集
    if (seq === submitSeq) {
      jobError.value = "查询已有商品结果失败，请稍后重试；不会因此新建采集任务";
      jobBusy.value = false;
    }
    return true;
  }
  if (seq !== submitSeq) return true;
  if (!data?.supported) {
    errorText.value =
      data?.message || "采集服务版本不满足：不支持查询当前商品结果，请先升级 Collector";
    jobBusy.value = false;
    return true;
  }
  if (!data.available || !data.result) return false; // 确认没有结果，交给新采集

  const meta = data.job ?? null;
  job.value = meta ?? {
    job_id: "",
    platform: scope.value?.platform ?? "1688",
    url,
    session_name: "",
    state: "succeeded",
    replayed: true,
  };
  jobResult.value = data.result;
  fillPublish(data.result);
  resultUrl.value = url;
  if (meta?.job_id) rememberLatestJob(url, meta.job_id, meta.session_name);
  jobBusy.value = false;
  startCacheHold();
  return true;
}

async function handleSubmitJob(refresh = false) {
  if (!scope.value || !jobUrl.value.trim()) return;
  const url = canonicalUrl(jobUrl.value);
  const seq = ++submitSeq;
  stopCacheHold();
  jobBusy.value = true;
  jobError.value = "";
  // 只有换了链接才清空；同链接（含重新采集）旧结果一律留在屏幕上，等新结果回来替换，
  // 否则一点按钮上一次的内容就「一瞬间就没了」。
  if (url !== resultUrl.value) {
    poolSaved.value = "";
    poolCategory.value = "";
    pendingClaim.value = undefined;
    job.value = null;
    jobResult.value = null;
    publishSkus.value = [];
    resultUrl.value = "";
  }
  try {
    published.value = false;
    // 普通「开始采集」先按商品读已有成功结果，不创建任务；重新采集（refresh）直接跳过，
    // 必须产生新一轮实际采集（handoff 第 2 条）。
    if (!refresh) {
      const handled = await loadCurrentProduct(url, seq);
      if (seq !== submitSeq) return;
      if (handled) return;
    }
    // current 没有结果时的本地兜底：复用这个链接最近一次任务，避免固定幂等键把旧结果拉回来。
    const known = refresh ? undefined : latestJobByUrl.get(url);
    if (known) {
      // 本地记住的任务必然是采成功过的：直接取结果，一次请求搞定，
      // 不再先查任务状态（多一跳，用户感知就是「变慢了」）；也不压 3 秒宽限期。
      // 会话名取记录里的值：切换账号后仍展示这份结果，但来源显示实际采集时的账号。
      job.value = {
        job_id: known.job_id,
        platform: scope.value.platform,
        url,
        session_name: known.session_name || scope.value.session_name,
        state: "succeeded",
        replayed: true,
      };
      const got = await tryFetchJobResult(known.job_id);
      if (seq !== submitSeq) return;
      if (got) {
        resultUrl.value = url;
        jobBusy.value = false;
        startCacheHold();
        return;
      }
      job.value = null; // 任务已过期：清掉记录，退回正常提交
      forgetLatestJob(url);
    }
    const res = await CaptureSessionAPI.submitJob({
      url,
      session_name: scope.value.session_name,
      refresh,
    });
    if (seq !== submitSeq) return;
    job.value = res.data.data ?? null;
    // 命中幂等键＝结果已经在 collector 上：不再走 2 秒轮询，直接取结果并立刻放开按钮，
    // 否则「重新采集」在整段倒计时里都是 disabled（点了没反应）。
    if (!refresh && job.value?.replayed) {
      const id = job.value.job_id;
      const done = job.value.state === "succeeded";
      if (done) jobBusy.value = false;
      if (done) {
        await fetchJobResult(id);
        if (!jobResult.value) {
          // Collector 覆盖模式（save_mode 默认 overwrite）：这条旧任务的结果已被后面的采集替换掉，
          // 再点「开始采集」也拿不回来，只能重新采一次。
          jobError.value = "这条链接的旧结果已被后面的采集替换掉了，点「重新采集」重新抓一次。";
          forgetLatestJob(url);
        }
      } else if (id) await pollJob(id);
      // handoff 第 3 条：幂等重放回来的任务如果已经是 needs_login／needs_verification，
      // 同样要按该任务实际会话读一次状态，不能因为走 replayed 分支就跳过。
      if (
        seq === submitSeq &&
        ["needs_login", "needs_verification"].includes(job.value?.state ?? "")
      ) {
        await loadStatus();
        if (seq === submitSeq && status.value?.can_capture) {
          errorText.value =
            "采集返回需要登录或验证，但会话状态仍显示有效；请稍后重新采集，或让运维核对 Collector 的会话健康记录目录。";
        }
      }
      // 结果已上屏才开始倒计时：这 3 秒是留给用户看清上次结果、决定要不要重采的
      if (seq === submitSeq && job.value?.replayed && job.value.state === "succeeded") {
        resultUrl.value = url;
        if (id) rememberLatestJob(url, id, job.value.session_name);
        jobBusy.value = false;
        startCacheHold();
      }
      return;
    }
    if (job.value?.job_id) await pollJob(job.value.job_id);
    // 采集明确回报需要登录／验证：Collector 已在任务结束前把异常写进会话健康记录，
    // 这里只要 session_status 刷新一次就能读到 login_required／verification_required，
    // 按返回的 state／reason 显示人工入口。**不调 force=true、不打开浏览器、不花 20 秒**。
    // 网络错误保持 network_error，不解释成掉线。
    if (
      seq === submitSeq &&
      ["needs_login", "needs_verification"].includes(job.value?.state ?? "")
    ) {
      await loadStatus();
      if (seq === submitSeq && status.value?.can_capture) {
        // Collector 侧健康记录没落地时的兜底：如实提示，不伪造会话状态
        errorText.value =
          "采集返回需要登录或验证，但会话状态仍显示有效；请稍后重新采集，或让运维核对 Collector 的会话健康记录目录。";
      }
      return;
    }
    if (seq === submitSeq && jobResult.value) {
      resultUrl.value = url;
      if (job.value?.job_id) rememberLatestJob(url, job.value.job_id, job.value.session_name);
    }
  } catch {
    if (seq !== submitSeq) return;
    jobError.value = "提交采集失败，请确认登录有效，链接是 1688 商品详情页";
  } finally {
    if (seq === submitSeq) jobBusy.value = false;
  }
}

/** 3-2-1 宽限期：只倒计时、不提交任何任务；到 0 才把状态落成「采集完成」。 */
function stopCacheHold() {
  if (holdTimer) {
    clearInterval(holdTimer);
    holdTimer = null;
  }
  cacheHold.value = 0;
}

function startCacheHold() {
  stopCacheHold();
  cacheHold.value = CACHE_HOLD_SECONDS;
  holdTimer = setInterval(() => {
    if (cacheHold.value <= 1) {
      stopCacheHold();
      return;
    }
    cacheHold.value -= 1;
  }, 1000);
}

/** 点「重新采集」：宽限期内、宽限期后都一样立即重采，不等倒计时走完。 */
function handleRefresh() {
  if (jobBusy.value) return;
  stopCacheHold();
  void handleSubmitJob(true);
}

/** 不要的规格直接从列表删掉：不提交、界面上也不再显示；删多了重新采集一次即可恢复。 */
function removeSku(index: number) {
  if (saveOptionsLocked.value) return;
  if (publishSkus.value.length <= 1) {
    ElMessage.warning("至少保留一条规格");
    return;
  }
  publishSkus.value.splice(index, 1);
}

async function loadPoolCategories(open: boolean) {
  if (!open || poolCategories.value.length) return;
  try {
    poolCategories.value = (await CaptureSessionAPI.poolCategories()).data.data;
  } catch {
    // 请求层显示类目服务的错误。
  }
}

async function loadClaimShops() {
  if (!alsoClaim.value) {
    claimShopIds.value = [];
    return;
  }
  if (shopsBusy.value) return;
  shopsBusy.value = true;
  try {
    const options = (await DianxiaomiAPI.shops()).data.data;
    claimShops.value = options.shops;
    const available = new Set(claimShops.value.map((shop) => shop.id));
    claimShopIds.value = claimShopIds.value.filter((id) => available.has(id));
    if (options.shop_state === "needs_login") ElMessage.warning("请先在店小秘采集池登录");
  } catch {
    claimShops.value = [];
  } finally {
    shopsBusy.value = false;
  }
}

function canSaveWithClaim() {
  if (pendingClaim.value) return false;
  if (alsoClaim.value && canClaimToDianxiaomi.value && (shopsBusy.value || !claimShopIds.value.length)) {
    ElMessage.warning("请选择店小秘目标店铺");
    return false;
  }
  return true;
}

async function submitClaim() {
  const pending = pendingClaim.value;
  if (!pending || claimBusy.value) return;
  claimBusy.value = true;
  try {
    await DianxiaomiAPI.enqueue(
      pending.pool ? [] : [pending.id],
      pending.storeIds,
      pending.key,
      pending.pool ? [pending.id] : [],
      pending.toPending,
      pending.skuCodes ? [{ id: pending.id, from_pool: pending.pool, sku_codes: pending.skuCodes }] : undefined
    );
    pendingClaim.value = undefined;
    ElMessage.success("已加入店小秘工作流");
  } catch {
    ElMessage.warning("商品已保存，店小秘入队待确认，可点击重试");
  } finally {
    claimBusy.value = false;
  }
}

async function loadClaimVariants() {
  const pending = pendingClaim.value;
  if (!pending?.toPending || claimBusy.value) return;
  claimBusy.value = true;
  try {
    const variants = (await DianxiaomiAPI.listingVariants(pending.id, pending.pool)).data.data;
    if (pendingClaim.value !== pending) return;
    claimVariants.value = variants;
    claimSkuCodes.value = variants.filter((sku) => sku.stock).map((sku) => sku.sku_code);
  } catch {
    claimVariants.value = [];
    claimSkuCodes.value = [];
  } finally {
    claimBusy.value = false;
  }
}

async function confirmClaim() {
  const pending = pendingClaim.value;
  if (!pending || claimBusy.value) return;
  if (pending.toPending && !pending.skuCodes) {
    if (!claimVariants.value.length) {
      await loadClaimVariants();
      return;
    }
    if (!claimSkuCodes.value.length || claimSkuCodes.value.length > 100) return;
    pending.skuCodes = [...claimSkuCodes.value];
  }
  await submitClaim();
}

async function startClaim(id: number | undefined, pool: boolean) {
  if (!alsoClaim.value || !canClaimToDianxiaomi.value) return;
  if (!id) {
    ElMessage.warning("未能确定唯一的商品来源，请先核对快麦档案");
    return;
  }
  const toPending = claimToPending.value && canClaimToPending.value;
  claimVariants.value = [];
  claimSkuCodes.value = [];
  pendingClaim.value = { id, pool, storeIds: [...claimShopIds.value], key: crypto.randomUUID(), toPending };
  if (toPending) await loadClaimVariants();
  else await submitClaim();
}

async function handleSavePool() {
  if (saveDestination.value !== "pool" || saveOptionsLocked.value || !canSaveWithClaim()) return;
  const retainedSkus = publishSkus.value.map(({ source_sku_id, source_spec_name }) => ({
    source_sku_id,
    source_spec_name,
  }));
  if (!retainedSkus.length) {
    ElMessage.warning("至少保留一条规格");
    return;
  }
  poolBusy.value = true;
  try {
    const { id, code, from_pool, reused } = (
      await CaptureSessionAPI.saveToPool({
        url: resultUrl.value || jobUrl.value,
        category_code: poolCategory.value || undefined,
        task_id: job.value?.job_id || undefined,
        retained_skus: retainedSkus,
      })
    ).data.data;
    poolSaved.value = code;
    if (reused) ElMessage.info(`已复用现有商品及规格，编码 ${code}`);
    else ElMessage.success(from_pool ? `已保存到采集产品库，编码 ${code}` : `已复用快麦编码 ${code}`);
    await startClaim(id, from_pool);
  } catch {
    // 请求层显示保存失败原因。
  } finally {
    poolBusy.value = false;
  }
}

/** 采集结果人工确认后，一次调商品档案的新增接口发布到快麦（不落草稿表）。 */
async function handlePublish() {
  if (saveDestination.value !== "kuaimai" || !canPublishToKuaimai.value || saveOptionsLocked.value || !canSaveWithClaim()) return;
  const kept = publishSkus.value;
  if (!publishForm.seller_cat_cid) {
    ElMessage.warning("请选择末级类目");
    return;
  }
  if (!publishForm.title.trim()) {
    ElMessage.warning("请填写商品名称");
    return;
  }
  if (!kept.length) {
    ElMessage.warning("至少保留一条规格，删多了就把链接重新采集一次");
    return;
  }
  if (kept.some((row) => !row.properties_name.trim())) {
    ElMessage.warning("每条规格都要填规格名");
    return;
  }
  publishBusy.value = true;
  try {
    const form: ItemCreateForm = {
      source_url: resultUrl.value || jobUrl.value,
      auto_mapping: autoMapping.value,
      seller_cat_cid: publishForm.seller_cat_cid,
      title: publishForm.title.trim(),
      purchase_price: publishForm.purchase_price,
      weight: publishForm.weight,
      pic_path: jobResult.value?.images?.[0],
      skus: kept.map((row) => ({
        source_sku_id: row.source_sku_id,
        source_spec_name: row.source_spec_name,
        sku_pic_path: row.sku_pic_path,
        properties_name: row.properties_name.trim(),
        purchase_price: row.purchase_price,
        weight: row.weight,
      })),
    };
    const res = await ArchiveAPI.createItem(form);
    const outerId = res.data.data?.outer_id ?? "";
    published.value = true;
    const mappingState = res.data.data?.mapping_state;
    if (mappingState === "exists" || mappingState === "linked" || mappingState === "multiple") {
      const message = res.data.data?.mapping_message || "已有来源或映射，请到商品档案查看";
      jobError.value = message;
      ElMessage.warning(message);
      if (outerId) emit("published", { outer_id: outerId });
      await startClaim(res.data.data?.source_id, false);
      return;
    }
    ElMessage.success(`已发布到快麦，商家编码 ${outerId}`);
    if (res.data.data?.mapping_message) {
      const message = res.data.data.mapping_message;
      if (mappingState === "failed" || mappingState === "multiple" || mappingState === "partial") {
        jobError.value = message.includes("商品已创建")
          ? message
          : `商品已创建，请勿重复发布。${message}`;
        ElMessage.warning(message);
      } else ElMessage.info(message);
    }
    // 把刚发布的编码与类目抛给档案页：页面据此定位到这一条并展开它的规格
    emit("published", { outer_id: outerId, seller_cat_cid: publishForm.seller_cat_cid });
    await startClaim(res.data.data?.source_id, false);
    if (!jobError.value && !pendingClaim.value) close(false);
  } catch {
    // 失败提示由请求层统一弹出（后端 msg 更具体），这里不再重复弹一条
  } finally {
    publishBusy.value = false;
  }
}

function close(value: boolean) {
  stopCacheHold();
  detachFocusRefresh();
  emit("update:modelValue", value);
}

watch(
  () => props.modelValue,
  (value) => {
    if (value) void init();
    else {
      pollToken += 1;
      detachFocusRefresh();
    }
  },
  { immediate: true }
);

onBeforeUnmount(() => {
  stopCacheHold();
  detachFocusRefresh();
  pollToken += 1;
});
</script>

<style scoped>
:deep(.capture-sku-actions .cell) {
  padding-inline: 6px;
  white-space: nowrap;
  text-overflow: clip;
}

.claim-shop-options {
  display: flex;
  flex-wrap: wrap;
  gap: 4px 20px;
}

.claim-shop-options :deep(.el-checkbox) {
  margin-right: 0;
}
</style>
