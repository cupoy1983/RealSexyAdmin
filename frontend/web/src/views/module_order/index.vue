<template>
  <div>
    <ElCard>
      <ElAlert
        title="启用后台自动代发和店铺开关后，定时任务可生成快麦草稿并向 1688 下单。付款由人工处理。"
        type="info"
        :closable="false"
      />
      <ElForm label-width="160px" class="config-form">
        <ElFormItem label="自动下单总开关"
          ><ElSwitch
            v-model="config.auto_purchase_enabled"
            :disabled="!canConfig"
            active-text="开启"
            inactive-text="关闭"
        /></ElFormItem>
        <ElFormItem label="首次处理付款起始时间">
          <ElDatePicker
            v-model="paymentStart"
            type="datetime"
            value-format="YYYY-MM-DD HH:mm:ss"
            placeholder="北京时间，必须明确填写"
            :disabled="!canConfig"
          />
        </ElFormItem>
        <ElFormItem
          ><ElButton
            v-hasPerm="['module_order:config']"
            type="primary"
            :loading="saving"
            @click="save"
            >保存配置</ElButton
          ></ElFormItem
        >
      </ElForm>
      <p>单店开关在「店铺信息」中维护，默认关闭。自动下单时段：北京时间 {{ config.purchase_window_start ?? "09:00" }}–{{ config.purchase_window_end ?? "17:30" }}。</p>
      <p>
        最近同步：{{ displayTime(config.synced_at) }}；本轮同步 {{ config.last_count ?? 0 }} 条。
      </p>
      <ElButton :loading="loading" @click="load">刷新</ElButton>
    </ElCard>
    <ElCard class="orders">
      <ElTable :data="rows" v-loading="loading" border>
        <ElTableColumn type="expand"
          ><template #default="{ row }"
            ><ElTable :data="row.lines"
              ><ElTableColumn prop="id" label="明细 ID" /><ElTableColumn label="规格编码"
                ><template #default="{ row: line }">{{
                  line.sysOuterId || line.outerId || "未匹配"
                }}</template></ElTableColumn
              ><ElTableColumn prop="num" label="数量" /><ElTableColumn
                prop="refundStatus"
                label="退款状态" /></ElTable></template
        ></ElTableColumn>
        <ElTableColumn prop="sid" label="快麦系统订单号" min-width="160" />
        <ElTableColumn prop="shop_id" label="快麦店铺 ID" width="140" />
        <ElTableColumn prop="source_status" label="来源状态" min-width="160" />
        <ElTableColumn label="处理状态" width="110"
          ><template #default="{ row }">{{
            labels[row.state] || row.state
          }}</template></ElTableColumn
        >
        <ElTableColumn prop="reason" label="处理原因" min-width="260" />
        <ElTableColumn label="异常通知" min-width="230"
          ><template #default="{ row }"
            ><ElTag
              v-if="row.notification"
              :type="row.notification.state === 'sent' ? 'success' : 'danger'"
              >{{ row.notification.reason }}</ElTag
            ><span v-else>尚未通知</span></template
          ></ElTableColumn
        >
        <ElTableColumn prop="purchase_block" label="自动下单门禁" min-width="250" />
        <ElTableColumn label="采购校验" min-width="220"
          ><template #default="{ row }">{{
            row.validation?.reason ?? "尚未校验"
          }}</template></ElTableColumn
        >
        <ElTableColumn label="最近校验时间" min-width="175"
          ><template #default="{ row }">{{
            row.checked_at ? displayTime(row.checked_at) : "尚未校验"
          }}</template></ElTableColumn
        >
        <ElTableColumn label="操作" width="220" fixed="right"
          ><template #default="{ row }">
            <ElButton
              v-hasPerm="['module_order:sync']"
              link
              type="warning"
              :disabled="row.state !== 'paused' || !!retrying"
              :loading="retrying === row.sid"
              @click="retry(row.sid)"
              >重新处理</ElButton
            >
            <ElButton link type="primary" @click="history(row.sid)">处理记录</ElButton>
          </template></ElTableColumn
        >
      </ElTable>
      <ElPagination
        v-model:current-page="page"
        :page-size="20"
        :total="total"
        layout="total, prev, pager, next"
        @current-change="load"
      />
    </ElCard>
    <ElDialog v-model="historyVisible" title="采购与处理记录" width="900px">
      <p>重新处理只恢复待处理，下一轮仍须核对最新来源、映射、报价与门禁，不立即下单。</p>
      <ElTable :data="historyResult?.attempts ?? []" border empty-text="尚无采购执行记录">
        <ElTableColumn prop="out_order_id" label="外部单号" />
        <ElTableColumn prop="km_purchase_code" label="快麦采购单号" />
        <ElTableColumn label="1688 订单号" min-width="180">
          <template #default="{ row }">
            <span v-if="row.pending_receipt">{{ row.pending_receipt }}（待核实，请勿付款）</span>
            <span v-else>{{ row.platform_order_id || "—" }}</span>
          </template>
        </ElTableColumn>
        <ElTableColumn label="下单方式"
          ><template #default="{ row }">{{
            row.method === "system" ? "系统" : "人工"
          }}</template></ElTableColumn
        >
        <ElTableColumn label="采购状态">
          <template #default="{ row }">{{ labels[row.state] || row.state }}</template>
        </ElTableColumn>
      </ElTable>
      <ElTable :data="historyResult?.actions ?? []" border empty-text="尚无人工处理记录">
        <ElTableColumn prop="actor_id" label="系统账号 ID" /><ElTableColumn label="操作"
          ><template #default="{ row }">{{
            row.action === "fill_purchase" ? "回填采购单号" : "重新处理"
          }}</template></ElTableColumn
        >
        <ElTableColumn prop="previous_state" label="原状态" /><ElTableColumn
          prop="next_state"
          label="新状态"
        />
        <ElTableColumn label="操作时间"
          ><template #default="{ row }">{{ displayTime(row.created_at) }}</template></ElTableColumn
        >
      </ElTable>
    </ElDialog>
  </div>
</template>
<script setup lang="ts">
import { computed, onMounted, ref } from "vue";
import { ElMessage } from "element-plus";
import OrderAPI, {
  type OrderConfig,
  type SourceOrder,
  type OrderHistory,
} from "@/api/module_order";
import { useAuth } from "@/hooks/core/useAuth";

const { hasAuth } = useAuth();
const canConfig = computed(() => hasAuth("module_order:config"));
const retrying = ref("");
const historyVisible = ref(false);
const historyResult = ref<OrderHistory>();
async function retry(sid: string) {
  retrying.value = sid;
  try {
    await OrderAPI.retry(sid);
    ElMessage.success("已恢复待处理，等待下一轮重新核对；尚未下单");
    await load();
  } finally {
    retrying.value = "";
  }
}
async function history(sid: string) {
  historyResult.value = (await OrderAPI.history(sid)).data.data;
  historyVisible.value = true;
}
const config = ref<OrderConfig>({ auto_purchase_enabled: false, payment_start: null });
const paymentStart = ref<string>();
const rows = ref<SourceOrder[]>([]);
const page = ref(1),
  total = ref(0),
  loading = ref(false),
  saving = ref(false);
const labels: Record<string, string> = {
  pending: "待采购校验",
  paused: "暂停待处理",
  excluded: "不在范围",
  self_fulfilled: "自发",
  reconciling: "采购待核对",
  purchased: "已采购",
  draft_pending: "草稿待回查",
  draft_ready: "已关联草稿",
  draft_unknown: "草稿待人工核对",
  ali_sending: "代发提交中",
  ali_pending: "等待代发回执",
  intent: "交易待核对",
};
function displayTime(value?: string | null) {
  if (!value) return "尚未同步";
  return new Date(value.endsWith("Z") ? value : value + "Z").toLocaleString("zh-CN", {
    timeZone: "Asia/Shanghai",
    hour12: false,
  });
}
async function load() {
  loading.value = true;
  try {
    const response = await OrderAPI.list(page.value);
    rows.value = response.data.data.items ?? [];
    total.value = response.data.data.total ?? 0;
  } finally {
    loading.value = false;
  }
}
async function loadConfig() {
  config.value = (await OrderAPI.config()).data.data;
  const value = config.value.payment_start;
  paymentStart.value = value
    ? new Intl.DateTimeFormat("sv-SE", {
        timeZone: "Asia/Shanghai",
        year: "numeric",
        month: "2-digit",
        day: "2-digit",
        hour: "2-digit",
        minute: "2-digit",
        second: "2-digit",
        hour12: false,
      }).format(new Date(value.endsWith("Z") ? value : value + "Z"))
    : undefined;
}
async function save() {
  saving.value = true;
  try {
    await OrderAPI.saveConfig({
      auto_purchase_enabled: config.value.auto_purchase_enabled,
      payment_start: paymentStart.value ? paymentStart.value.replace(" ", "T") + "+08:00" : null,
    });
    await loadConfig();
    await load();
  } finally {
    saving.value = false;
  }
}
onMounted(async () => {
  await loadConfig();
  await load();
});
</script>
<style scoped>
.config-form {
  margin-top: 16px;
}

.orders {
  margin-top: 16px;
}
</style>
