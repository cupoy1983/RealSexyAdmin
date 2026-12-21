<template>
  <div class="app-container order-processing">
    <ElCard shadow="never">
      <ElTabs v-model="tab" @tab-change="search">
        <ElTabPane label="全部订单" name="all" />
        <ElTabPane label="代发订单" name="dropship" />
        <ElTabPane label="异常订单" name="exception" />
      </ElTabs>
      <ElForm inline @submit.prevent="search">
        <ElFormItem label="店铺">
          <ElSelect v-model="filters.shop_id" filterable clearable placeholder="全部店铺" class="select">
            <ElOption v-for="shop in shops" :key="shop.value" v-bind="shop" />
          </ElSelect>
        </ElFormItem>
        <ElFormItem label="平台">
          <ElSelect v-model="filters.platform" clearable placeholder="全部平台" class="select">
            <ElOption v-for="platform in platforms" :key="platform" :value="platform" :label="platformNames.get(platform.toLowerCase()) ?? '未识别平台'" />
          </ElSelect>
        </ElFormItem>
        <ElFormItem label="系统单号/平台单号"><ElInput v-model.trim="filters.order_no" clearable maxlength="128" placeholder="快麦或平台单号" /></ElFormItem>
        <ElFormItem label="商品"><ElInput v-model.trim="filters.product" clearable maxlength="128" placeholder="商品名称、商品或规格编码" /></ElFormItem>
        <ElFormItem label="付款日期">
          <ElDatePicker v-model="paid" type="daterange" value-format="YYYY-MM-DD" start-placeholder="开始日期" end-placeholder="结束日期" />
        </ElFormItem>
        <template v-if="more">
          <ElFormItem label="发货日期">
            <ElDatePicker v-model="shipped" type="daterange" value-format="YYYY-MM-DD" start-placeholder="开始日期" end-placeholder="结束日期" />
          </ElFormItem>
          <ElFormItem v-for="field in selectFilters" :key="field.key" :label="field.label">
            <ElSelect v-model="filters[field.key]" clearable filterable :allow-create="field.allowCreate" class="select">
              <ElOption v-for="(label, value) in field.options" :key="value" :label="label" :value="value" />
            </ElSelect>
          </ElFormItem>
          <ElFormItem label="采购单号"><ElInput v-model.trim="filters.purchase_no" clearable maxlength="128" placeholder="快麦或 1688 采购单号" /></ElFormItem>
          <ElFormItem label="运单号"><ElInput v-model.trim="filters.tracking_no" clearable maxlength="128" /></ElFormItem>
        </template>
        <ElFormItem>
          <ElButton native-type="submit" type="primary">查询</ElButton>
          <ElButton @click="reset">重置</ElButton>
          <ElButton link type="primary" @click="more = !more">{{ more ? "收起筛选" : "更多筛选" }}</ElButton>
        </ElFormItem>
      </ElForm>

      <div class="toolbar">
        <ElButton v-hasPerm="['module_order:sync']" :loading="syncing" @click="sync">从快麦同步</ElButton>
        <ElButton @click="$router.push('/ecommerce/dropship-purchases')">采购管理</ElButton>
      </div>
      <ElTable
        v-loading="loading" :data="items" row-key="id" :expand-row-keys="expanded" empty-text="暂无符合条件的订单"
        @expand-change="expand"
      >
        <ElTableColumn type="expand">
          <template #default="{ row }">
            <div class="order-details" v-loading="Boolean(detailLoading[row.id])">
              <ElAlert v-if="detailFailed[row.id]" title="子订单读取失败，请重新加载" type="error" :closable="false" />
              <ElButton v-if="detailFailed[row.id]" link type="primary" @click="fetchDetails(row.id, row.sid)">重新加载</ElButton>
              <template v-if="details[row.id]">
                <ElTable
                  :data="details[row.id]?.items ?? []" row-key="id" size="small" empty-text="暂无子订单明细"
                  :span-method="(cell) => freightSpan(cell, details[row.id]?.items.length ?? 0)"
                >
                  <ElTableColumn prop="title" label="商品" min-width="160" show-overflow-tooltip />
                  <ElTableColumn prop="specification" label="规格" min-width="130" show-overflow-tooltip />
                  <ElTableColumn prop="sku_code" label="规格编码" min-width="120" show-overflow-tooltip />
                  <ElTableColumn prop="quantity" label="数量" width="70" />
                  <ElTableColumn prop="paid_amount" label="商品实付" width="115" align="right" />
                  <ElTableColumn prop="shipping_amount" label="运费（整单）" width="115" align="right">
                    <template #default>{{ row.shipping_amount ?? "—" }}</template>
                  </ElTableColumn>
                  <ElTableColumn label="发货方式" width="90">
                    <template #default="{ row: child }">{{ child.dropship_paid ? "代发" : child.fulfillment === "self" ? "自发" : "—" }}</template>
                  </ElTableColumn>
                  <ElTableColumn label="退款状态" min-width="120">
                    <template #default="{ row: child }">{{ labelOf(refundNames, child.refund_status) }}</template>
                  </ElTableColumn>
                </ElTable>
                <div class="order-amounts">
                  <span v-if="!details[row.id]?.items.length">整单运费 {{ row.shipping_amount ?? "—" }}</span>
                  <span>整单实付（含运费） {{ row.paid_amount ?? "—" }}</span>
                  <span v-if="row.currency">{{ row.currency === "CNY" ? "元" : row.currency }}</span>
                </div>
                <div v-if="details[row.id]?.refunds.length" class="refund-section">
                  <strong>销售退款</strong>
                  <ElTable :data="details[row.id]?.refunds ?? []" size="small">
                    <ElTableColumn prop="source_id" label="快麦售后单号" min-width="160" />
                    <ElTableColumn prop="platform_refund_id" label="平台退款单号" min-width="160" />
                    <ElTableColumn label="关联商品" min-width="160">
                      <template #default="{ row: refund }">
                        {{ refundItemLabel(row.id, refund.detail_id) }}
                      </template>
                    </ElTableColumn>
                    <ElTableColumn label="工单状态" min-width="100">
                      <template #default="{ row: refund }">{{ labelOf(workorderNames, refund.workorder_status) }}</template>
                    </ElTableColumn>
                    <ElTableColumn prop="amount" label="平台实退" min-width="100" align="right" />
                  </ElTable>
                </div>
              </template>
            </div>
          </template>
        </ElTableColumn>
        <ElTableColumn label="系统单号/平台单号" min-width="185">
          <template #default="{ row }"><span>{{ row.sid }}</span><small>{{ row.platform_order_no || "—" }}</small></template>
        </ElTableColumn>
        <ElTableColumn label="店铺" min-width="125" show-overflow-tooltip>
          <template #default="{ row }">{{ row.shop_name }}<small v-if="row.store_platform">{{ row.store_platform }}</small></template>
        </ElTableColumn>
        <ElTableColumn label="交易状态" min-width="110">
          <template #default="{ row }">
            {{ row.is_cancelled ? "已作废" : labelOf(tradeNames, row.erp_status || row.platform_status) }}
            <small v-if="row.audit_reason && row.exception_type !== 'audit_issue'">审单 · {{ row.audit_reason }}</small>
            <small v-if="row.refund_status">{{ labelOf(refundNames, row.refund_status) }}</small>
          </template>
        </ElTableColumn>
        <ElTableColumn label="实付／退款" min-width="115" align="right">
          <template #default="{ row }">{{ row.paid_amount ?? "—" }} {{ row.currency ?? "" }}<small>退款 {{ row.refund_amount ?? "—" }}</small></template>
        </ElTableColumn>
        <ElTableColumn label="发货及采购" min-width="145">
          <template #default="{ row }">
            <ElTag v-if="row.dropship_paid" size="small" effect="plain" type="info">代发</ElTag>
            <small v-if="purchaseListLabel(row as ProcessingOrder)">{{ purchaseListLabel(row as ProcessingOrder) }}</small>
            <small v-if="row.buyer_order_no">{{ row.buyer_order_no }}</small>
          </template>
        </ElTableColumn>
        <ElTableColumn label="物流及地区" min-width="160" show-overflow-tooltip>
          <template #default="{ row }">
            {{ [row.logistics_company, row.tracking_no].filter(Boolean).join(" ") || "—" }}
            <small>{{ row.region }}</small>
          </template>
        </ElTableColumn>
        <ElTableColumn label="收件手机号" min-width="192">
          <template #default="{ row }">
            <ReceiverMobile :row="row as ProcessingOrder" />
          </template>
        </ElTableColumn>
        <ElTableColumn label="付款／发货" min-width="151">
          <template #default="{ row }">{{ displayTime(row.paid_at) }}<small>{{ displayTime(row.shipped_at) }}</small></template>
        </ElTableColumn>
        <ElTableColumn label="最近同步" min-width="151">
          <template #header><span title="这笔销售订单最近一次从快麦同步到本系统的时间">最近同步</span></template>
          <template #default="{ row }">{{ displayTime(row.synced_at) }}</template>
        </ElTableColumn>
        <ElTableColumn label="异常原因" min-width="155" show-overflow-tooltip>
          <template #default="{ row }">
            <template v-if="row.exception_type || row.purchase_state === 'paused'">
              <ElTag type="warning" effect="plain">异常</ElTag>
              <small v-if="row.exception_reason">{{ row.exception_reason }}</small>
            </template>
            <span v-else>—</span>
            <ElTag v-if="['blocked','failed'].includes(row.notification_state)" type="danger">群通知未送达</ElTag>
          </template>
        </ElTableColumn>
        <ElTableColumn label="操作" min-width="165">
          <template #default="{ row }">
            <ElButton v-if="row.has_source" link type="primary" @click="showHistory(row.sid)">处理记录</ElButton>
            <ElButton v-if="row.has_linked_purchase" link type="primary" @click="$router.push({ path: '/ecommerce/dropship-purchases', query: { sid: row.sid } })">查看采购记录</ElButton>
            <ElButton v-if="row.can_retry" v-hasPerm="['module_order:sync']" link type="primary" @click="retry(row.sid)">重新处理</ElButton>
          </template>
        </ElTableColumn>
      </ElTable>
      <ElPagination
        v-model:current-page="page" v-model:page-size="size" :total="total" :page-sizes="[20, 50, 100]"
        class="pagination" layout="total, sizes, prev, pager, next" @current-change="load" @size-change="search"
      />
    </ElCard>
    <ElDialog v-model="historyVisible" title="采购与处理记录" width="min(940px, 94vw)">
      <div v-loading="historyLoading">
        <ElTable :data="history?.attempts ?? []" empty-text="暂无采购记录">
          <ElTableColumn prop="km_purchase_code" label="快麦采购单号" min-width="165" />
          <ElTableColumn label="1688 订单号" min-width="180">
            <template #default="{ row }">
              <span v-if="row.pending_receipt">{{ row.pending_receipt }}（待核实，请勿付款）</span>
              <span v-else>{{ row.platform_order_id || "—" }}</span>
            </template>
          </ElTableColumn>
          <ElTableColumn label="方式" width="95"><template #default="{ row }">{{ labelOf(methodNames, row.method) }}</template></ElTableColumn>
          <ElTableColumn label="采购状态" width="145"><template #default="{ row }">{{ labelOf(attemptNames, row.state) }}</template></ElTableColumn>
          <ElTableColumn label="时间" min-width="155"><template #default="{ row }">{{ displayTime(row.created_at) }}</template></ElTableColumn>
        </ElTable>
        <ElTable v-if="history?.commands?.length" :data="history.commands">
          <ElTableColumn prop="actor_id" label="群操作人编号" width="125" />
          <ElTableColumn label="钉钉指令" width="135"><template #default="{ row }">{{ row.action === "audit" ? "审核" : row.action === "fill" ? "回填采购单号" : "重新处理" }}</template></ElTableColumn>
          <ElTableColumn label="处理结果" min-width="200"><template #default="{ row }">{{ row.result || "待执行" }}{{ row.reply_pending ? "（待回复）" : "" }}</template></ElTableColumn>
          <ElTableColumn label="接收时间" width="180"><template #default="{ row }">{{ displayTime(row.received_at) }}</template></ElTableColumn>
        </ElTable>
        <ElTable :data="history?.actions ?? []" empty-text="暂无处理记录">
          <ElTableColumn prop="actor_id" label="操作人编号" width="115" />
          <ElTableColumn label="操作" min-width="110"><template #default="{ row }">{{ row.action === "fill_purchase" ? "回填采购单" : row.action === "retry" ? "重新处理" : row.action }}</template></ElTableColumn>
          <ElTableColumn label="处理后状态" min-width="120"><template #default="{ row }">{{ labelOf(purchaseNames, row.next_state) }}</template></ElTableColumn>
          <ElTableColumn label="时间" min-width="155"><template #default="{ row }">{{ displayTime(row.created_at) }}</template></ElTableColumn>
        </ElTable>
      </div>
    </ElDialog>
  </div>
</template>

<script setup lang="ts">
import ReceiverMobile from "./ReceiverMobile.vue";
import { ElMessage, ElMessageBox } from "element-plus";
import { onMounted, reactive, ref } from "vue";
import ProcessingAPI, { type OrderTab, type ProcessingDetail, type ProcessingOrder } from "@/api/module_ecommerce/order_processing";
import OrderAPI, { type OrderHistory } from "@/api/module_order";

defineOptions({ name: "EcommerceOrderProcessing", inheritAttrs: false });

const tab = ref<OrderTab>("all");
const items = ref<ProcessingOrder[]>([]);
const shops = ref<{ value: string; label: string }[]>([]);
const platforms = ref<string[]>([]);
const filters = reactive<Record<string, string>>({});
const paid = ref<[string, string] | null>(null);
const shipped = ref<[string, string] | null>(null);
const more = ref(false);
const page = ref(1);
const size = ref(20);
const total = ref(0);
const loading = ref(false);
const syncing = ref(false);
const expanded = ref<string[]>([]);
const details = ref<Record<string, ProcessingDetail>>({});
const detailLoading = ref<Record<string, boolean>>({});
const detailFailed = ref<Record<string, boolean>>({});
const history = ref<OrderHistory>();
const historyVisible = ref(false);
const historyLoading = ref(false);
let revision = 0;
let historyRevision = 0;

const platformNames = new Map(Object.entries({
  "1688": "阿里巴巴（1688）",
  jd: "京东",
  pdd: "拼多多",
  pddtemu: "拼多多跨境",
  shopee: "虾皮",
  smtqtg: "速卖通全托管",
  sys: "系统手工单",
  tb: "淘宝",
  tm: "天猫",
  wd: "微店",
}));
const tradeNames: Record<string, string> = {
  WAIT_BUYER_PAY: "待付款", WAIT_AUDIT: "待审核", WAIT_FINANCE_AUDIT: "待财审",
  WAIT_EXPRESS_PRINT: "待打印", WAIT_DELIVERY_PRINT: "待打印发货单", WAIT_SEND_GOODS: "待发货",
  SELLER_SEND_GOODS: "已发货", SELLER_CONSIGNED_PART: "部分发货", FINISHED: "已完成", CLOSED: "已关闭", CANCEL: "已作废",
};
const refundNames: Record<string, string> = {
  NO_REFUND: "无退款", IN_PROGRESS: "退款处理中", HAS_REFUNDED: "有退款成功",
  WAIT_SELLER_AGREE: "待商家同意", WAIT_BUYER_RETURN_GOODS: "待退货", WAIT_SELLER_CONFIRM_GOODS: "待确认收货",
  SUCCESS: "退款成功", CLOSED: "退款关闭",
};
const fulfillmentNames = { self: "自发", dropship: "代发", mixed: "自发与代发混合" };
const exceptionNames = { audit_issue: "审单异常", paused: "已暂停", reconciling: "采购结果待核对", mixed: "混合待拆", source_changed: "已购来源变化", purchase_issue: "采购售后异常" };
const purchaseNames = {
  paused: "异常暂停", self_fulfilled: "无需采购", excluded: "不进入采购",
  reconciling: "结果待核对", purchased: "已采购", intent: "已登记采购意图",
  draft_pending: "草稿待回查", draft_ready: "已关联草稿", draft_unknown: "草稿待人工核对",
  draft_not_sent: "草稿请求未发出", ali_sending: "代发提交中", ali_pending: "等待代发回执",
  aftersales: "售后处理中", refund_settled: "退款已结案", completed: "代发完成",
};
const workorderNames: Record<string, string> = { "2": "未解决", "9": "已解决", "10": "已作废", "11": "已合并", "12": "解决中" };
const attemptNames = {
  ...purchaseNames, intent: "交易待核对",
};
const methodNames = { system: "系统采购", manual: "人工采购" };
const selectFilters: { key: string; label: string; options: Record<string, string>; allowCreate?: boolean }[] = [
  { key: "trade_status", label: "交易状态", options: tradeNames, allowCreate: true },
  { key: "refund_status", label: "退款状态", options: refundNames, allowCreate: true },
  { key: "fulfillment", label: "发货方式", options: fulfillmentNames },
  { key: "purchase_status", label: "采购状态", options: purchaseNames },
  { key: "purchase_method", label: "采购方式", options: methodNames },
  { key: "exception_type", label: "异常类型", options: exceptionNames },
];

function labelOf(labels: Record<string, string>, value?: string | null) {
  return value ? labels[value] ?? value : "—";
}


function purchaseListLabel(row: ProcessingOrder) {
  const state = row.purchase_state;
  if (row.dropship_unpaid) return "1688 待付款";
  if (!state || ["pending", "excluded", "self_fulfilled", "paused", "draft_unknown", "draft_not_sent"].includes(state)) return "";
  if (row.exception_type === "reconciling") return "";
  if (["draft_pending", "draft_ready", "ali_sending", "ali_pending", "intent", "reconciling"].includes(state)) {
    return "采购处理中";
  }
  return labelOf(purchaseNames, state);
}

function refundItemLabel(orderId: string, detailId: string | null) {
  const item = details.value[orderId]?.items.find(({ id }) => id === detailId);
  return item ? item.sku_code || item.title || "已关联" : "待关联";
}

function freightSpan(
  { column, rowIndex }: { column: { property: string }; rowIndex: number },
  itemCount: number
): [number, number] | undefined {
  if (column.property === "shipping_amount") return rowIndex === 0 ? [itemCount, 1] : [0, 0];
}
const formatter = new Intl.DateTimeFormat("sv-SE", { timeZone: "Asia/Shanghai", dateStyle: "short", timeStyle: "short" });
function displayTime(value?: string | null) {
  if (!value) return "—";
  const parsed = new Date(/[zZ]|[+-]dd:dd$/.test(value) ? value : `${value}Z`);
  return Number.isNaN(parsed.getTime()) ? "—" : formatter.format(parsed);
}

async function load() {
  const current = ++revision;
  loading.value = true;
  const params: Record<string, string | number> = { tab: tab.value, page_no: page.value, page_size: size.value };
  for (const [key, value] of Object.entries(filters)) if (value) params[key] = value;
  if (paid.value) [params.paid_from, params.paid_to] = paid.value;
  if (shipped.value) [params.shipped_from, params.shipped_to] = shipped.value;
  try {
    const response = (await ProcessingAPI.list(params)).data.data;
    if (current !== revision) return;
    items.value = response?.items ?? [];
    total.value = response?.total ?? 0;
    expanded.value = [];
    details.value = {};
    detailFailed.value = {};
    detailLoading.value = {};
    const last = Math.max(1, Math.ceil(total.value / size.value));
    if (page.value > last) {
      page.value = last;
      await load();
    }
  } finally {
    if (current === revision) loading.value = false;
  }
}

function search() {
  page.value = 1;
  return load();
}
function reset() {
  for (const key of Object.keys(filters)) delete filters[key];
  paid.value = shipped.value = null;
  return search();
}

async function fetchDetails(id: string, sid: string) {
  if (details.value[id] || detailLoading.value[id]) return;
  const current = revision;
  detailLoading.value[id] = true;
  detailFailed.value[id] = false;
  try {
    const result = (await ProcessingAPI.lines(sid)).data.data;
    if (revision === current) details.value[id] = result ?? { items: [], refunds: [] };
  } catch {
    if (revision === current) detailFailed.value[id] = true;
  } finally {
    if (revision === current) detailLoading.value[id] = false;
  }
}
function expand(row: ProcessingOrder, expandedRows: ProcessingOrder[] | boolean) {
  if (typeof expandedRows === "boolean") return;
  expanded.value = expandedRows.map((item) => item.id);
  if (expanded.value.includes(row.id)) void fetchDetails(row.id, row.sid);
}
async function sync() {
  syncing.value = true;
  try {
    const result = (await OrderAPI.sync()).data.data;
    if (result?.skipped) {
      ElMessage.warning(result.skipped);
      return;
    }
    ElMessage.success(`已同步 ${result?.count ?? 0} 笔订单`);
    await load();
  } finally {
    syncing.value = false;
  }
}
async function showHistory(sid: string) {
  const current = ++historyRevision;
  historyLoading.value = true;
  history.value = undefined;
  historyVisible.value = true;
  try {
    const result = (await OrderAPI.history(sid)).data.data;
    if (current === historyRevision) history.value = result;
  } finally {
    if (current === historyRevision) historyLoading.value = false;
  }
}
async function retry(sid: string) {
  try {
    await ElMessageBox.confirm("将订单恢复为待处理，是否继续？", "重新处理");
  } catch {
    return;
  }
  await OrderAPI.retry(sid);
  await load();
}
onMounted(async () => {
  await Promise.all([load(), ProcessingAPI.options().then(({ data }) => {
    shops.value = data.data?.shops ?? [];
    platforms.value = data.data?.platforms ?? [];
  })]);
});
</script>

<style scoped>
.select { width: 145px; }
.toolbar { margin-bottom: 12px; }
.pagination { margin-top: 16px; justify-content: flex-end; }
.order-details { padding: 12px 18px; }
.order-amounts {
  display: flex;
  flex-wrap: wrap;
  justify-content: flex-end;
  gap: 4px 16px;
  margin-top: 8px;
  color: var(--el-text-color-secondary);
  font-size: var(--el-font-size-small);
}
.refund-section { margin-top: 16px; }
.refund-section strong { display: block; margin-bottom: 6px; }
small { display: block; color: var(--el-text-color-secondary); line-height: 1.6; }
</style>
