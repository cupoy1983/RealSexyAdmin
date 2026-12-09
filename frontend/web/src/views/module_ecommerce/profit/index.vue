<template>
  <div>
    <ElCard>
      <template #header>店铺利润 · 钉钉审批</template>
      <ElDatePicker v-model="month" type="month" value-format="YYYY-MM" placeholder="选择归属月" />
      <ElButton type="primary" :loading="loading" :disabled="!month" @click="load">查询</ElButton>
      <ElAlert
        v-if="report"
        class="mt-3"
        type="info"
        :closable="false"
        :title="`${report.month} · 已通过审批 ${report.approval_count} 条 · 明细异常 ${report.malformed_approval_count} 条`"
      />
      <ElTable v-if="report" v-loading="loading" :data="rows">
        <ElTableColumn prop="label" label="科目" fixed min-width="165" />
        <ElTableColumn prop="total" label="审批合计（元）" min-width="145" />
        <ElTableColumn prop="pending" label="待归属／分摊（元）" min-width="160" />
        <ElTableColumn
          v-for="store in report.stores"
          :key="store.store_id"
          :label="store.store_name"
          min-width="140"
        >
          <template #default="{ row }">{{ store.amounts[row.key] ?? '—' }}</template>
        </ElTableColumn>
      </ElTable>
    </ElCard>
    <ElCard v-if="allocation" class="mt-3">
      <template #header>{{ allocation.month }} 店铺利润 · 成本与费用</template>
      <ElTable :data="allocation.cost_matrix.rows" row-key="key">
        <ElTableColumn prop="label" label="科目" fixed min-width="180" />
        <ElTableColumn label="已归属合计（元）" width="155">
          <template #default="{ row }">{{ row.total ?? "—" }}</template>
        </ElTableColumn>
        <ElTableColumn label="待分摊（元）" width="135">
          <template #default="{ row }">{{ Number(row.pending) === 0 ? "—" : row.pending }}</template>
        </ElTableColumn>
        <ElTableColumn
          v-for="store in allocation.stores"
          :key="store.store_id"
          :label="store.store_name"
          min-width="140"
        >
          <template #default="{ row }">{{ row.amounts[store.store_id] ?? "—" }}</template>
        </ElTableColumn>
      </ElTable>
    </ElCard>
    <ElCard v-if="allocation" class="mt-3">
      <template #header>{{ allocation.month }} 收入确认与费用分摊</template>
      <ElAlert v-if="allocation.blockers.length" :title="allocation.blockers.join('；')" type="warning" :closable="false" />
      <ElCheckbox v-model="confirmed" :disabled="allocation.blockers.length > 0 || allocation.calculated">
        我已核对订单和钉钉收入齐备，本月无其它收入、平台收入或待扣减的刷单金额
      </ElCheckbox>
      <ElButton
        type="primary"
        :loading="calculating"
        :disabled="!confirmed || allocation.blockers.length > 0 || allocation.calculated"
        @click="calculate"
      >确认收入并分摊</ElButton>
      <div>待分摊仓库费用合计 {{ allocation.warehouse_total }} 元</div>
      <ElTable :data="allocation.stores" row-key="store_id">
        <ElTableColumn prop="store_name" label="店铺" min-width="165" />
        <ElTableColumn prop="order_revenue" label="系统收入" width="135" />
        <ElTableColumn prop="dingtalk_revenue" label="钉钉收入" width="135" />
        <ElTableColumn prop="actual_revenue" label="已确认交易额" width="145" />
        <ElTableColumn prop="warehouse_share" label="仓库费用分摊" width="145" />
        <ElTableColumn prop="cost_share" label="成本录入费用分摊" width="155" />
      </ElTable>
    </ElCard>
  </div>
</template>

<script setup lang="ts">
import { request } from "@utils";

defineOptions({ name: "EcommerceProfit" });

interface ApprovalProfitMonth {
  month: string;
  approval_count: number;
  malformed_approval_count: number;
  totals: Record<string, string>;
  pending: Record<string, string>;
  stores: { store_id: number; store_name: string; amounts: Record<string, string> }[];
}

const labels: Record<string, string> = {
  dingtalk_revenue: "钉钉收入",
  dingtalk_direct_cost: "钉钉直接成本",
  platform_fee: "平台费用",
  freight: "钉钉运费",
  warehouse_fee: "仓库费用（待分摊）",
  principal_pending_reconciliation: "销量权重本金（待核对）",
  unclassified_expense: "支出（待归科）",
};

const month = ref(new Intl.DateTimeFormat("en-CA", { timeZone: "Asia/Shanghai", year: "numeric", month: "2-digit" }).format(new Date()));
const loading = ref(false);
const calculating = ref(false);
const confirmed = ref(false);
interface AllocationReport {
  month: string;
  blockers: string[];
  warehouse_total: string;
  calculated: boolean;
  cost_matrix: { rows: { key: string; label: string; total: string | null; pending: string; amounts: Record<number, string> }[] };
  stores: { store_id: number; store_name: string; order_revenue: string | null; dingtalk_revenue: string; actual_revenue: string | null; warehouse_share: string | null; cost_share: string | null }[];
}
const allocation = ref<AllocationReport>();

async function calculate() {
  if (!allocation.value || !confirmed.value) return;
  const activeMonth = allocation.value.month;
  calculating.value = true;
  try {
    const response = await request<ApiResponse<AllocationReport>>({
      url: "/ecommerce/profit/revenue-allocation",
      method: "post",
      data: { month: activeMonth, confirmed: true },
    });
    if (allocation.value?.month === activeMonth) allocation.value = response.data.data;
  } finally {
    calculating.value = false;
  }
}
const report = ref<ApprovalProfitMonth>();
const rows = computed(() =>
  Object.entries(labels).map(([key, label]) => ({
    key,
    label,
    total: report.value?.totals[key] ?? "—",
    pending: report.value?.pending[key] ?? "—",
  }))
);

async function load() {
  if (!month.value) return;
  loading.value = true;
  report.value = undefined;
  allocation.value = undefined;
  confirmed.value = false;
  try {
    const response = await request<ApiResponse<ApprovalProfitMonth>>({
      url: "/ecommerce/profit/approval-month",
      method: "get",
      params: { month: month.value },
    });
    report.value = response.data.data;
    const preview = await request<ApiResponse<AllocationReport>>({
      url: "/ecommerce/profit/revenue-allocation",
      method: "get",
      params: { month: report.value.month },
    });
    allocation.value = preview.data.data;
  } finally {
    loading.value = false;
  }
}
onMounted(load);
</script>
