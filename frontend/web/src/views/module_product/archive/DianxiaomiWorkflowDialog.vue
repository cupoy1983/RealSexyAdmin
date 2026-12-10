<template>
  <ElDialog v-model="visible" title="店小秘采集池" width="min(1040px, 96vw)">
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
    <ElForm label-width="104px" @submit.prevent="loadOptions">
      <ElFormItem label="查找采集商品">
        <ElInput v-model="keyword" placeholder="输入商品名称或 1688 商品 ID" clearable />
        <ElButton native-type="submit" :loading="loading">查询</ElButton>
      </ElFormItem>
      <ElFormItem label="目标店铺">
        <ElSelect
          v-model="storeIds"
          multiple
          filterable
          :loading="loading"
          placeholder="选择已匹配的店铺"
          no-data-text="暂无已匹配的店铺"
        >
          <ElOption
            v-for="shop in options.shops"
            :key="shop.id"
            :value="shop.id"
            :label="shop.name"
          />
        </ElSelect>
        <span v-if="options.shop_state === 'unavailable'">暂时无法核对店铺，请重试。</span>
        <span v-else-if="options.unavailable_platforms?.length">部分平台店铺暂时无法核对。</span>
      </ElFormItem>
    </ElForm>
    <ElTable
      v-loading="loading"
      :data="options.sources"
      :row-key="(row) => `${row.from_pool ? 'pool' : 'archive'}:${row.id}`"
      max-height="255"
      @selection-change="selectSources"
    >
      <ElTableColumn type="selection" width="50" />
      <ElTableColumn prop="title" label="已采集商品" min-width="150" />
      <ElTableColumn prop="code" label="商家编码" width="145" />
      <ElTableColumn prop="source_url" label="1688 来源" min-width="240" />
      <ElTableColumn label="速卖通" width="140">
        <template #default="{ row }">
          <ElButton link :disabled="preparing || variantsLoading" @click="selectListingSkus(row.id, !!row.from_pool)"
            >选择刊登规格</ElButton
          >
          <span v-if="selectedSkuCount(row.id, !!row.from_pool)">
            已选 {{ selectedSkuCount(row.id, !!row.from_pool) }} 个
          </span>
        </template>
      </ElTableColumn>
    </ElTable>
    <div v-if="skuProduct" v-loading="variantsLoading">
      <p>{{ skuProduct.title }}</p>
      <ElScrollbar max-height="230px">
        <ElCheckboxGroup v-model="checkedSkus">
          <div v-for="sku in skuOptions" :key="sku.sku_code">
            <ElCheckbox :value="sku.sku_code" :disabled="!sku.stock">
              {{ sku.sku_code }} · {{ sku.name }} · 库存 {{ sku.stock ?? "未知" }}
            </ElCheckbox>
          </div>
        </ElCheckboxGroup>
        <ElEmpty v-if="!variantsLoading && !skuOptions.length" description="没有可选规格" />
      </ElScrollbar>
      <ElSpace>
        <ElButton :disabled="!checkedSkus.length || checkedSkus.length > 100 || variantsLoading" @click="saveSkuSelection()">
          确认 SKU
        </ElButton>
        <ElButton :disabled="!checkedSkus.length || checkedSkus.length > 100 || variantsLoading" @click="saveSkuSelection(true)">
          确认并生成刊登资料
        </ElButton>
        <ElButton :disabled="variantsLoading" @click="skuProduct = undefined">取消</ElButton>
      </ElSpace>
    </div>
    <ElDescriptions v-if="listing" :column="1" border>
      <ElDescriptionsItem label="英文标题">{{ listing.title }}</ElDescriptionsItem>
      <ElDescriptionsItem label="英文详情">{{ listing.description }}</ElDescriptionsItem>
      <ElDescriptionsItem label="规格与供货价">
        <div v-for="sku in listing.variants" :key="sku.sku_code">
          {{ sku.sku_code }} · {{ sku.name }} · {{ sku.supply_price_cny ?? "缺少成本" }}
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

    <ElSpace wrap class="workflow-actions">
      <ElCheckbox v-model="toPending" :disabled="!canSavePending || submitting">
        保存到速卖通待发布
      </ElCheckbox>
      <ElButton
        type="primary"
        :loading="submitting"
        :disabled="(!sourceIds.length && !poolIds.length) || !storeIds.length || loading"
        @click="submit"
      >
        加入工作流
      </ElButton>
      <ElSwitch
        :model-value="queue?.enabled ?? false"
        :disabled="!queue || switching"
        :loading="switching"
        active-text="执行开关"
        @change="changeSwitch"
      />
      <ElButton :loading="queueLoading" @click="loadQueue">刷新队列</ElButton>
    </ElSpace>
    <ElAlert v-if="queueError" :title="queueError" type="warning" :closable="false" />
    <ElTable :data="queue?.jobs ?? []" max-height="220" empty-text="暂无工作流批次">
      <ElTableColumn label="批次" min-width="140">
        <template #default="{ row }">{{ row.job_id.slice(0, 8) }}</template>
      </ElTableColumn>
      <ElTableColumn label="商品数" width="85">
        <template #default="{ row }">{{ row.source_urls.length }}</template>
      </ElTableColumn>
      <ElTableColumn label="店铺数" width="85">
        <template #default="{ row }">{{ row.shops.length }}</template>
      </ElTableColumn>
      <ElTableColumn label="目标" width="100">
        <template #default="{ row }">{{ row.to_pending ? "待发布" : "采集箱" }}</template>
      </ElTableColumn>
      <ElTableColumn label="状态" min-width="115">
        <template #default="{ row }">{{ jobLabels[row.state] ?? row.state }}</template>
      </ElTableColumn>
      <ElTableColumn label="操作" width="105">
        <template #default="{ row }">
          <ElButton v-if="row.state === 'succeeded'" link @click="loadResults(row.job_id)"
            >查看结果</ElButton
          >
        </template>
      </ElTableColumn>
    </ElTable>
    <ElTable v-if="results.length" :data="results" max-height="220">
      <ElTableColumn prop="source_url" label="1688 来源" min-width="225" />
      <ElTableColumn prop="shop.shop_id" label="店小秘店铺" min-width="150" />
      <ElTableColumn label="处理结果" min-width="110">
        <template #default="{ row }">{{ resultLabels[row.state] ?? row.state }}</template>
      </ElTableColumn>
      <ElTableColumn label="缺项" min-width="200">
        <template #default="{ row }">
          <div v-for="(issue, index) in row.issues ?? []" :key="index">
            {{ [issue.sku, issue.field, issue.message].filter(Boolean).join(" · ") }}
          </div>
        </template>
      </ElTableColumn>
    </ElTable>
  </ElDialog>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from "vue";
import { ElMessage, ElMessageBox } from "element-plus";
import type { CaptureSessionStatus } from "@/api/module_product/capture";
import DianxiaomiAPI, {
  type AliexpressListing,
  type ClaimItem,
  type ClaimOptions,
  type ClaimQueue,
} from "@/api/module_product/dianxiaomi";

const visible = defineModel<boolean>({ required: true });
const keyword = ref("");
const options = ref<ClaimOptions>({ sources: [], shops: [] });
const sourceIds = ref<number[]>([]);
const poolIds = ref<number[]>([]);
const storeIds = ref<number[]>([]);
const toPending = ref(false);
const canSavePending = computed(
  () =>
    storeIds.value.length > 0 &&
    storeIds.value.every((id) =>
      options.value.shops.some((shop) => shop.id === id && shop.platform === "aliexpress_full")
    )
);
watch(canSavePending, (enabled) => {
  if (!enabled) toPending.value = false;
});
const loading = ref(false);
const preparing = ref(false);
const listing = ref<AliexpressListing>();
type ClaimSource = ClaimOptions["sources"][number];
const skuProduct = ref<ClaimSource>();
const skuOptions = ref<AliexpressListing["variants"]>([]);
const checkedSkus = ref<string[]>([]);
const skuSelections = ref<Record<string, string[]>>({});
const variantsLoading = ref(false);
const submitting = ref(false);
const switching = ref(false);
const queueLoading = ref(false);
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
  check_required: "待回查",
  pending: "已回查待发布",
  pending_existing: "已有待发布记录",
  missing_fields: "待补资料",
};
let retryKey: { signature: string; id: string } | undefined;
let refreshTimer: ReturnType<typeof setInterval> | undefined;
let loginTab: Window | undefined;

async function loadSession() {
  if (!visible.value || sessionLoading.value) return;
  sessionLoading.value = true;
  const wasReady = session.value?.display === "valid";
  const wasChecked = !!session.value || sessionError.value;
  try {
    const next = (await DianxiaomiAPI.session()).data.data;
    session.value = next;
    sessionError.value = false;
    if (next.display === "valid") loginTab = undefined;
    if (visible.value && wasChecked && !wasReady && next.display === "valid") {
      await loadOptions();
    }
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

async function selectListingSkus(id: number, fromPool: boolean) {
  const row = options.value.sources.find((source) => source.id === id && !!source.from_pool === fromPool);
  if (!row) return;
  variantsLoading.value = true;
  skuProduct.value = row;
  listing.value = undefined;
  skuOptions.value = [];
  checkedSkus.value = [];
  try {
    const result = (await DianxiaomiAPI.listingVariants(row.id, !!row.from_pool)).data.data;
    if (!visible.value || !skuProduct.value || skuKey(skuProduct.value) !== skuKey(row)) return;
    skuOptions.value = result;
    const prior = skuSelections.value[skuKey(row)];
    checkedSkus.value = result.filter((sku) => sku.stock && (!prior || prior.includes(sku.sku_code))).map((sku) => sku.sku_code);
  } catch {
    skuProduct.value = undefined;
  } finally {
    variantsLoading.value = false;
  }
}

async function saveSkuSelection(preview = false) {
  const row = skuProduct.value;
  if (!row || !checkedSkus.value.length || checkedSkus.value.length > 100 || variantsLoading.value) return;
  const codes = [...checkedSkus.value];
  skuSelections.value[skuKey(row)] = codes;
  skuProduct.value = undefined;
  if (!preview) return;
  preparing.value = true;
  listing.value = undefined;
  try {
    listing.value = (await DianxiaomiAPI.prepareAliexpress(row.id, !!row.from_pool, codes)).data.data;
  } catch {
    // 请求层显示资料生成失败原因。
  } finally {
    preparing.value = false;
  }
}

function formatPackage(info: AliexpressListing["variants"][number]["package"]) {
  const size = [info.length_cm, info.width_cm, info.height_cm].map((value) => value ?? "缺");
  return `${info.weight_kg ? `${info.weight_kg} kg` : "缺少包装重量"} / ${size.join(" × ")} cm`;
}

function selectSources(rows: ClaimOptions["sources"]) {
  sourceIds.value = rows.filter((row) => !row.from_pool).map((row) => row.id);
  poolIds.value = rows.filter((row) => row.from_pool).map((row) => row.id);
}

async function loadOptions() {
  loading.value = true;
  try {
    options.value = (await DianxiaomiAPI.options(keyword.value.trim())).data.data;
    const available = new Set(options.value.shops.map((shop) => shop.id));
    storeIds.value = storeIds.value.filter((id) => available.has(id));
  } catch {
    options.value = { sources: [], shops: [] };
    sourceIds.value = [];
    poolIds.value = [];
  } finally {
    loading.value = false;
  }
}

async function loadQueue() {
  if (queueLoading.value || switching.value) return;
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
  const selections = toPending.value ? [
    ...sourceIds.value.map((id) => ({ id, from_pool: false })),
    ...poolIds.value.map((id) => ({ id, from_pool: true })),
  ].map((row) => ({ ...row, sku_codes: skuSelections.value[skuKey(row)] ?? [] })) : undefined;
  if (selections?.some((row) => !row.sku_codes.length)) {
    ElMessage.warning("请先确认每件商品的刊登 SKU");
    return;
  }
  const signature = JSON.stringify([
    sourceIds.value,
    poolIds.value,
    storeIds.value,
    toPending.value,
    selections,
  ]);
  if (retryKey?.signature !== signature) retryKey = { signature, id: crypto.randomUUID() };
  submitting.value = true;
  try {
    await DianxiaomiAPI.enqueue(
      sourceIds.value,
      storeIds.value,
      retryKey.id,
      poolIds.value,
      toPending.value,
      selections
    );
    retryKey = undefined;
    ElMessage.success("已加入店小秘工作流");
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

async function loadResults(id: string) {
  results.value = [];
  try {
    results.value = (await DianxiaomiAPI.result(id)).data.data.items;
  } catch {
    // 请求层提示错误。
  }
}

async function openLogin() {
  try {
    await ElMessageBox.confirm("登录成功后会更新 Collector 的店小秘会话。", "登录店小秘", {
      type: "info",
    });
  } catch {
    return;
  }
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
    skuProduct.value = undefined;
    skuSelections.value = {};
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
    if (queue.value?.jobs.some((job) => ["queued", "running"].includes(job.state)))
      void loadQueue();
  }, 5000);
});
onBeforeUnmount(() => {
  stopRefresh();
  window.removeEventListener("focus", loadSession);
});
</script>

<style scoped>
.workflow-actions,
.session-actions {
  margin: 12px 0;
}
</style>
