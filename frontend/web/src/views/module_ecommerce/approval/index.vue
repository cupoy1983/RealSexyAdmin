<template>
  <ElCard>
    <template #header>钉钉审批</template>
    <ElSpace wrap class="mb-3">
      <ElSelect v-model="templateName" clearable placeholder="审批模板" style="width: 170px" @change="search">
        <ElOption v-for="name in templates" :key="name" :label="name" :value="name" />
      </ElSelect>
      <ElSelect v-model="status" clearable placeholder="审批状态" style="width: 145px" @change="search">
        <ElOption label="待审批" value="pending" />
        <ElOption label="已通过" value="approved" />
      </ElSelect>
      <ElDatePicker v-model="month" type="month" value-format="YYYY-MM" placeholder="归属月" @change="search" />
      <ElButton :loading="loading" @click="load">刷新</ElButton>
    </ElSpace>
    <ElTable v-loading="loading" :data="rows" row-key="row_key" empty-text="暂无符合条件的审批">
      <ElTableColumn label="审批编号" min-width="165">
        <template #default="{ row }">{{ row.approval_number ?? "—" }}</template>
      </ElTableColumn>
      <ElTableColumn label="类型" width="95">
        <template #default="{ row }">
          <ElTag v-if="row.activity" class="activity-tag">活动</ElTag>
          <ElTag v-else-if="row.template_name === &quot;公司采购申请&quot;" class="freight-tag">运费</ElTag>
          <ElTag v-else :type="types[row.template_name]?.color">{{ types[row.template_name]?.label }}</ElTag>
        </template>
      </ElTableColumn>
      <ElTableColumn prop="amount" label="金额（元）" width="135" />
      <ElTableColumn label="店铺名" min-width="160">
        <template #default="{ row }">{{ row.store_name || "—" }}</template>
      </ElTableColumn>
      <ElTableColumn prop="category" label="收款原因／支出类型／用款种类／采购类型" min-width="250" />
      <ElTableColumn prop="finished_at" label="完成时间" min-width="175" />
      <ElTableColumn prop="remark" label="备注" min-width="180" show-overflow-tooltip />
    </ElTable>
    <ElPagination
      v-model:current-page="page"
      class="mt-3"
      :page-size="20"
      :total="total"
      layout="total, prev, pager, next"
      @current-change="load"
    />
  </ElCard>
</template>

<script setup lang="ts">
import { request } from "@utils";

defineOptions({ name: "EcommerceApproval" });

interface Approval {
  row_key: string;
  activity?: boolean;
  instance_id: string;
  template_name: string;
  approval_number: string | null;
  amount: string | null;
  store_name: string | null;
  category: string | null;
  remark: string | null;
  finished_at: string | null;
}

const types: Record<string, { label: string; color: "danger" | "success" | "warning" }> = {
  "收款记账凭证": { label: "收入", color: "danger" },
  "成人用款申请": { label: "支出", color: "success" },
  "仓库费用申请": { label: "仓库", color: "warning" },
};
const templates = [...Object.keys(types), "公司采购申请"];
const rows = ref<Approval[]>([]);
const total = ref(0);
const page = ref(1);
const templateName = ref("");
const status = ref("");
const month = ref("");
const loading = ref(false);
let requestVersion = 0;

async function load() {
  const version = ++requestVersion;
  loading.value = true;
  try {
    const response = await request<ApiResponse<{ items: Approval[]; total: number }>>({
      url: "/ecommerce/approval/list",
      method: "get",
      params: {
        page: page.value,
        template_name: templateName.value || undefined,
        approved: status.value ? status.value === "approved" : undefined,
        month: month.value || undefined,
      },
    });
    if (version === requestVersion) {
      rows.value = response.data.data.items;
      total.value = response.data.data.total;
    }
  } finally {
    if (version === requestVersion) loading.value = false;
  }
}

function search() {
  page.value = 1;
  void load();
}

onMounted(load);
</script>

<style scoped>
.freight-tag {
  --el-tag-text-color: #fff;
  --el-tag-bg-color: #54575d;
  --el-tag-border-color: #73767a;
}

.activity-tag {
  --el-tag-text-color: #8b43ca;
  --el-tag-bg-color: color-mix(in srgb, #9b59d0 14%, transparent);
  --el-tag-border-color: color-mix(in srgb, #9b59d0 40%, transparent);
}
</style>
