<template>
  <div class="app-container">
    <ElCard shadow="never">
      <ElTabs v-model="tab" @tab-change="search">
        <ElTabPane label="全部采购" name="all" />
        <ElTabPane label="待付款" name="unpaid" />
        <ElTabPane label="采购异常" name="exception" />
      </ElTabs>
      <ElForm inline @submit.prevent="search">
        <ElFormItem label="单号">
          <ElInput v-model.trim="keyword" clearable placeholder="销售单、快麦采购单或 1688 单号" style="width: 290px" />
        </ElFormItem>
        <ElFormItem><ElButton native-type="submit" type="primary">查询</ElButton><ElButton @click="load">刷新</ElButton></ElFormItem>
      </ElForm>
      <ElTable v-loading="loading" :data="items" row-key="key" empty-text="暂无关联采购">
        <ElTableColumn prop="sid" label="快麦销售单号" min-width="155" />
        <ElTableColumn prop="km_purchase_code" label="快麦采购单号" min-width="150" />
        <ElTableColumn prop="buyer_order_no" label="1688 订单号" min-width="155" />
        <ElTableColumn label="收件手机号" min-width="192">
          <template #default="{ row }">
            <ReceiverMobile :row="row as LinkedPurchase" :purchase-key="row.key" />
          </template>
        </ElTableColumn>
        <ElTableColumn label="采购状态" width="125">
          <template #default="{ row }">{{ cancelNames[row.cancel_state] ?? tradeNames[row.trade_status] ?? (erpNames[row.erp_status] || row.trade_status || row.erp_status || "—") }}</template>
        </ElTableColumn>
        <ElTableColumn label="售后处理" min-width="210">
          <template #default="{ row }"><ElText :type="row.aftersales_issue ? 'danger' : undefined">{{ row.aftersales_message ?? "—" }}</ElText></template>
        </ElTableColumn>
        <ElTableColumn label="建单金额" width="105" align="right"><template #default="{ row }">{{ row.booked_amount ?? "—" }}</template></ElTableColumn>
        <ElTableColumn label="1688 应付" width="105" align="right"><template #default="{ row }">{{ row.payable_amount ?? "—" }}</template></ElTableColumn>
        <ElTableColumn label="商品实付" width="105" align="right"><template #default="{ row }">{{ row.goods_paid ?? "—" }}</template></ElTableColumn>
        <ElTableColumn label="实付运费" width="105" align="right"><template #default="{ row }">{{ row.shipping_paid ?? "—" }}</template></ElTableColumn>
        <ElTableColumn label="实付总额" width="105" align="right"><template #default="{ row }">{{ row.total_paid ?? "—" }}</template></ElTableColumn>
        <ElTableColumn label="操作" width="112">
          <template #default="{ row }"><ElButton type="primary" link @click="showLines(row.key)">查看详情</ElButton></template>
        </ElTableColumn>
      </ElTable>
      <ElPagination v-model:current-page="page" :total="total" :page-size="20" layout="total, prev, pager, next" @current-change="load" />
    </ElCard>
    <ElDialog v-model="detailVisible" title="采购详情" width="min(1020px, 94vw)">
      <ElDescriptions v-if="details?.km_external_code || details?.source_platform_order_no" :column="2">
        <ElDescriptionsItem label="快麦采购外部编号">{{ details?.km_external_code ?? "—" }}</ElDescriptionsItem>
        <ElDescriptionsItem label="快麦返回的来源平台单号">{{ details?.source_platform_order_no ?? "—" }}</ElDescriptionsItem>
      </ElDescriptions>
      <ElTable v-loading="detailLoading" :data="details?.items ?? []" empty-text="暂无快麦采购明细">
        <ElTableColumn prop="sku_code" label="规格编码" min-width="125" />
        <ElTableColumn prop="quantity" label="数量" width="100" />
        <ElTableColumn prop="booked_amount" label="采购金额" width="120" />
        <ElTableColumn prop="logistics_company" label="物流公司" min-width="130" />
        <ElTableColumn prop="tracking_no" label="运单号" min-width="140" />
      </ElTable>
      <ElAlert v-if="details?.refund_sync_issue" class="mt-4" title="1688 采购退款待核对" type="warning" :closable="false" />
      <ElAlert v-if="details?.aftersales_message" class="mt-4" :title="details.aftersales_message"
        :type="details.aftersales_issue ? 'warning' : 'info'" :closable="false" />
      <ElButton v-if="details?.aftersales_issue" class="mt-2" @click="resolveIssue">记录人工结案</ElButton>
      <p v-for="item in details?.resolutions" :key="item.time">
        {{ new Date(item.time).toLocaleString() }} · {{ item.actor == null ? "系统" : `操作人 ${item.actor}` }} · {{ item.issue }} · {{ item.note }}
      </p>
      <ElTable v-if="details?.cases?.length" :data="details.cases" class="mt-4">
        <ElTableColumn prop="source_id" label="快麦售后工单" />
        <ElTableColumn prop="refund_no" label="采购退款单号" />
        <ElTableColumn label="处理状态"><template #default="{ row }">{{ refundNames[row.status] ?? row.status }}</template></ElTableColumn>
        <ElTableColumn prop="gap" label="退款差额（元）" />
      </ElTable>
      <ElTable v-if="details?.purchase_refunds.length" :data="details.purchase_refunds" class="mt-4">
        <ElTableColumn prop="refund_no" label="1688 采购退款单号" min-width="165" />
        <ElTableColumn label="采购退款状态" min-width="140">
          <template #default="{ row }">{{ refundNames[row.status] ?? row.status }}</template>
        </ElTableColumn>
        <ElTableColumn v-for="group in refundGroups" :key="group.key" :label="group.label" align="center">
          <ElTableColumn v-for="part in refundParts" :key="part.key" :label="part.label" min-width="100" align="right">
            <template #default="{ row }">
              {{ group.key === "refunded" && row.status !== "refundsuccess" ? "—" : (row[group.key + "_" + part.key] ?? "—") }}
            </template>
          </ElTableColumn>
        </ElTableColumn>
      </ElTable>
      <ElTable v-if="details?.sales_aftersales.length" :data="details.sales_aftersales" class="mt-4">
        <ElTableColumn prop="sales_refund_id" label="销售退款单号" min-width="145" />
        <ElTableColumn prop="sales_refund_status" label="销售退款状态" min-width="140" />
        <ElTableColumn prop="suggestion" label="采购售后建议" min-width="270" />
      </ElTable>
    </ElDialog>
  </div>
</template>

<script setup lang="ts">
import ReceiverMobile from "./ReceiverMobile.vue";
import { onMounted, ref } from "vue";
import { ElMessageBox } from "element-plus";
import { useRoute } from "vue-router";
import API, { type LinkedPurchase, type PurchaseDetails } from "@/api/module_ecommerce/order_processing";

defineOptions({ name: "EcommerceDropshipPurchases" });
const tab = ref("all");
const route = useRoute();
const keyword = ref(typeof route.query.sid === "string" ? route.query.sid : "");
const page = ref(1);
const total = ref(0);
const loading = ref(false);
const items = ref<LinkedPurchase[]>([]);
const details = ref<PurchaseDetails>();
const selected = ref("");
const detailVisible = ref(false);
const detailLoading = ref(false);
let revision = 0;
const tradeNames: Record<string, string> = {
  waitbuyerpay: "待付款", waitsellersend: "待发货", waitbuyerreceive: "已发货", success: "已完成", cancel: "已关闭",
};
const erpNames: Record<string, string> = {
  WAIT_VERIFY: "草稿", VERIFYING: "待审核", GOODS_NOT_ARRIVED: "未到货", GOODS_PART_ARRIVED: "部分到货",
  FINISHED: "快麦已完成", GOODS_CLOSED: "快麦已关闭",
};
const refundGroups = [
  { key: "applied", label: "申请退款（元）" },
  { key: "refunded", label: "实际退款（元）" },
] as const;
const refundParts = [
  { key: "amount", label: "货款" },
  { key: "shipping", label: "运费" },
  { key: "total", label: "合计" },
] as const;
const refundNames: Record<string, string> = {
  reserved: "结果待核实", submitted: "已提交", sellerrefuse: "卖家拒绝",
  waitselleragree: "待卖家同意", waitbuyermodify: "待买家修改", waitbuyersend: "待买家退货",
  waitsellerreceive: "待卖家收货", refundsuccess: "退款成功", refundclose: "退款关闭",
};
const cancelNames: Record<string, string> = {
  reserved: "取消待核对", submitted: "取消待确认", needs_review: "取消需人工核对",
  confirmed: "已取消", closed_other: "关单原因待核对",
};

async function load() {
  const version = ++revision;
  loading.value = true;
  try {
    const result = (await API.purchases({ tab: tab.value, keyword: keyword.value, page_no: page.value })).data.data;
    if (version !== revision) return;
    items.value = result?.items ?? [];
    total.value = result?.total ?? 0;
  } finally {
    if (version === revision) loading.value = false;
  }
}
function search() {
  page.value = 1;
  return load();
}
async function showLines(key: string) {
  selected.value = key;
  details.value = undefined;
  detailVisible.value = true;
  detailLoading.value = true;
  try {
    const result = (await API.purchaseLines(key)).data.data;
    if (selected.value === key) details.value = result ?? undefined;
  } finally {
    if (selected.value === key) detailLoading.value = false;
  }
}
async function resolveIssue() {
  const key = selected.value;
  const issue = details.value?.aftersales_issue;
  if (!issue) return;
  const result = await ElMessageBox.prompt("仅关闭本次异常，保留实际交易及退款差额。请填写处理说明。", "人工结案", {
    inputValidator: (text) => !!text?.trim() && text.trim().length <= 256 || "请填写 1 至 256 字的说明",
  }).catch(() => null);
  if (!result || selected.value !== key) return;
  await API.resolveIssue(key, issue, result.value.trim());
  await load();
  if (selected.value === key && detailVisible.value) await showLines(key);
}
onMounted(load);
</script>
