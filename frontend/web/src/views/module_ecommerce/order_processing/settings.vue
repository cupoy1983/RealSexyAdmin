<template>
  <div class="app-container">
    <ElCard shadow="never">
      <ElTabs v-model="tab">
        <ElTabPane label="自动代发设置" name="dropship">
          <ElForm v-loading="loading" label-width="160px" class="settings-form" @submit.prevent="save">
            <ElFormItem label="自动代发总开关">
              <ElSwitch v-model="config.auto_purchase_enabled" />
              <span class="field-note">单店开关在「店铺管理」中维护。符合条件的订单自动创建 1688 待付款订单，付款由人工处理。</span>
            </ElFormItem>
            <ElFormItem label="付款起始时间">
              <ElDatePicker v-model="paymentStart" type="datetime" value-format="YYYY-MM-DD HH:mm:ss" placeholder="北京时间" />
            </ElFormItem>
            <ElFormItem label="采购时段">
              <ElTimePicker v-model="config.purchase_window_start" format="HH:mm" value-format="HH:mm" :clearable="false" />
              <span class="field-note">至</span>
              <ElTimePicker v-model="config.purchase_window_end" format="HH:mm" value-format="HH:mm" :clearable="false" />
              <span class="field-note">北京时间</span>
            </ElFormItem>
            <ElFormItem label="快麦 CLI 到期时间">
              <ElDatePicker v-model="cliExpiresAt" type="datetime" value-format="YYYY-MM-DD HH:mm:ss" placeholder="按快麦后台填写，北京时间" />
            </ElFormItem>
            <ElFormItem label="代发处理群">
              <ElInput v-model.trim="business" :placeholder="config.business_configured ? '已配置，留空保持不变' : '钉钉群 openConversationId'" />
            </ElFormItem>
            <ElFormItem label="系统异常群">
              <ElText :type="config.system_configured ? 'success' : 'warning'">
                AI 通知群
              </ElText>
            </ElFormItem>
            <ElFormItem label="待付款超时提醒">
              <ElInputNumber v-model="config.overdue_minutes" :min="1" :max="1440" :precision="0" />
              <span class="field-note">分钟，每 10 分钟汇总检查</span>
            </ElFormItem>
            <ElFormItem label="统一供应商留言">
              <ElInput v-model="config.supplier_message" type="textarea" :rows="3" />
            </ElFormItem>
            <ElFormItem>
              <ElButton native-type="submit" type="primary" :disabled="!loaded" :loading="saving">保存设置</ElButton>
            </ElFormItem>
          </ElForm>
          <ElDivider content-position="left">代发处理群指令</ElDivider>
          <p>在群内 @机器人 后发送，参数之间用空格分隔。仅已绑定且启用的账号可操作。</p>
          <p><code>重新处理 快麦系统订单号</code>　恢复待处理，下一轮重新校验。</p>
        </ElTabPane>
        <ElTabPane label="自动审单设置" name="audit">
          <ElForm v-loading="auditLoading" label-width="160px" @submit.prevent="saveAudit">
            <ElFormItem label="自动审单总开关">
              <ElSwitch v-model="audit.enabled" />
              <span class="field-note">在店铺管理开启单店自动审单后，处理自营店铺内已付款、待审核、整单自发的订单。</span>
            </ElFormItem>
            <ElFormItem label="匹配模板后自动审核">
              <ElSwitch v-model="audit.submit_audit" />
              <span class="field-note">关闭后只选择快递模板，订单留在快麦待审核。</span>
            </ElFormItem>
            <ElFormItem label="审单时段（北京时间）">
              <ElTimePicker v-model="audit.start" format="HH:mm" value-format="HH:mm" :clearable="false" />
              <span class="field-note">至　</span>
              <ElTimePicker v-model="audit.end" format="HH:mm" value-format="HH:mm" :clearable="false" />
            </ElFormItem>
            <ElFormItem label="付款后等待">
              <ElInputNumber v-model="audit.delay_minutes" :min="0" :max="1440" :precision="0" />
              <span class="field-note">分钟</span>
            </ElFormItem>
            <ElFormItem label="有买家留言转人工">
              <ElSwitch v-model="audit.hold_message" />
              <span class="field-note">确认留言后，在订单处理群 @机器人 发送「审核 系统单号」</span>
            </ElFormItem>
            <ElFormItem label="商家备注转人工">
              <ElSelect v-model="audit.keywords" multiple filterable allow-create default-first-option
                        placeholder="输入关键词后按回车，留空不拦截" style="max-width: 620px" />
            </ElFormItem>
            <ElFormItem label="订单异常群">订单处理群</ElFormItem>
            <ElFormItem label="系统异常群">AI 通知群</ElFormItem>
            <ElDivider content-position="left">快递模板匹配</ElDivider>
            <p>按快麦订单重量匹配，含下限、不含上限。缺货时通知人工采购。模板按发货仓库和名称唯一匹配。</p>
            <p>淘宝、天猫和普通 1688 订单选菜鸟，1688 分销订单另填渠道标签。</p>
            <ElTable :data="audit.rules" empty-text="暂无规则，未匹配规则的订单不会自动审核">
              <ElTableColumn label="平台" min-width="160">
                <template #default="{ row }">
                  <ElSelect v-model="row.platform" @change="row.channel_tag = ''; row.template_name = ''">
                    <ElOption v-for="(name, key) in platformNames" :key="key" :value="key" :label="name" />
                  </ElSelect>
                </template>
              </ElTableColumn>
              <ElTableColumn label="1688 分销标签" min-width="160">
                <template #default="{ row }"><ElInput v-if="row.platform === 'cainiao'" v-model.trim="row.channel_tag" maxlength="64" placeholder="普通订单留空" /><span v-else>—</span></template>
              </ElTableColumn>
              <ElTableColumn label="下限（克）" min-width="135">
                <template #default="{ row }"><ElInputNumber v-model="row.min_g" :min="0" :precision="0" :controls="false" style="width: 100%" /></template>
              </ElTableColumn>
              <ElTableColumn label="上限（克）" min-width="135">
                <template #default="{ row }"><ElInputNumber v-model="row.max_g" :min="1" :precision="0" :controls="false" style="width: 100%" /></template>
              </ElTableColumn>
              <ElTableColumn label="快麦面单模板名称" min-width="245">
                <template #default="{ row }"><ElSelect v-model="row.template_name" filterable allow-create default-first-option
                  placeholder="选择或输入完整模板名称" :loading="loadingNames" @visible-change="loadNames">
                  <ElOption v-for="name in names[row.platform]" :key="name" :label="name" :value="name" />
                </ElSelect></template>
              </ElTableColumn>
              <ElTableColumn label="操作" width="80">
                <template #default="{ $index }"><ElButton link type="danger" @click="audit.rules.splice($index, 1)">删除</ElButton></template>
              </ElTableColumn>
            </ElTable>
            <div class="mt-4">
              <ElButton @click="addRule">新增规则</ElButton>
              <ElButton type="primary" native-type="submit" :loading="auditSaving" :disabled="!auditLoaded">保存审单设置</ElButton>
            </div>
          </ElForm>
        </ElTabPane>
      </ElTabs>
      <ElDivider content-position="left">共用轮询设置</ElDivider>
      <ElForm v-if="pollLoaded" label-width="160px" class="settings-form" @submit.prevent="savePolling">
        <ElFormItem label="自定义轮询间隔">
          <ElSwitch v-model="pollEnabled" />
          <ElInputNumber v-if="pollEnabled" v-model="pollSeconds" :min="30" :max="3600" :precision="0" :step="30" />
          <span v-if="pollEnabled" class="field-note">秒</span>
          <ElButton native-type="submit" class="ml-3" :loading="pollSaving"
            :disabled="pollEnabled && pollSeconds == null">应用轮询设置</ElButton>
        </ElFormItem>
      </ElForm>
      <ElDivider content-position="left">钉钉与同步状态</ElDivider>
      <p>通知开关{{ config.notification_enabled ? "已开启" : "已关闭" }}，群指令开关{{ config.stream_enabled ? "已开启" : "已关闭" }}，待发系统提醒 {{ config.pending_alerts ?? 0 }} 条</p>
      <p v-for="(status, name) in config.health" :key="name">
        {{ name }} · {{ beijingDate(status.checked) }}
        <ElText :type="status.failures ? 'danger' : 'success'">{{ status.failures ? '连续失败 ' + status.failures + ' 次' : '最近一次成功' }}</ElText>
      </p>
    </ElCard>
  </div>
</template>

<script setup lang="ts">
import { ElMessage, ElMessageBox } from "element-plus";
import { onMounted, ref } from "vue";
import OrderAPI, { type OrderConfig, type AuditSettings } from "@/api/module_order";

defineOptions({ name: "EcommerceDropshipSettings" });
const tab = ref("dropship");
const audit = ref<AuditSettings>({ enabled: false, start: "09:00", end: "17:30", delay_minutes: 10,
  keywords: [], submit_audit: true, hold_message: true, rules: [] });
const names = ref<Record<string, string[]>>({});
const loadingNames = ref(false);
async function loadNames(open: boolean) {
  if (!open || loadingNames.value || Object.keys(names.value).length) return;
  loadingNames.value = true;
  try {
    names.value = (await OrderAPI.auditTemplates()).data.data ?? {};
  } finally {
    loadingNames.value = false;
  }
}
const auditLoaded = ref(false);
const auditLoading = ref(false);
const auditSaving = ref(false);
const platformNames = { cainiao: "菜鸟", pdd: "拼多多", douyin: "抖音", jd: "京东" };
function addRule() {
  audit.value.rules.push({ platform: "pdd", channel_tag: "", min_g: 0, max_g: 1000, template_name: "" });
}
async function loadAudit() {
  auditLoading.value = true;
  try {
    const data = (await OrderAPI.auditSettings()).data.data;
    if (!data) return;
    audit.value = data.settings;
    auditLoaded.value = true;
  } finally {
    auditLoading.value = false;
  }
}
async function saveAudit() {
  if (!auditLoaded.value || auditSaving.value) return;
  const data = audit.value;
  if (data.enabled && !data.rules.length) {
    ElMessage.warning("请先配置快递模板");
    return;
  }
  if (data.rules.some(r => r.min_g == null || r.max_g == null || r.max_g <= r.min_g || !r.template_name?.trim())) {
    ElMessage.warning("请检查重量区间和模板名称");
    return;
  }
  auditSaving.value = true;
  try {
    if (data.enabled) {
      const confirmed = await ElMessageBox.confirm(
        data.submit_audit
          ? "保存后，系统会为符合条件的订单选好模板并提交快麦审核。确认保存？"
          : "保存后，系统会为符合条件的订单选择快递模板，订单仍在快麦待审核。确认保存？",
        "自动审单", { type: "warning" },
      ).then(() => true, () => false);
      if (!confirmed) return;
    }
    await OrderAPI.saveAudit(data);
    ElMessage.success("自动审单设置已保存");
    await loadAudit();
  } finally {
    auditSaving.value = false;
  }
}
const config = ref<OrderConfig>({
  auto_purchase_enabled: false, payment_start: null,
  purchase_window_start: "09:00", purchase_window_end: "17:30", supplier_message: "",
});
const business = ref("");
const paymentStart = ref<string | null>(null);
const cliExpiresAt = ref<string | null>(null);
const loading = ref(false);
const loaded = ref(false);
const saving = ref(false);
const pollLoaded = ref(false);
const pollEnabled = ref(false);
const pollSeconds = ref<number | undefined>(30);
const pollSaving = ref(false);
const formatter = new Intl.DateTimeFormat("sv-SE", {
  timeZone: "Asia/Shanghai", year: "numeric", month: "2-digit", day: "2-digit",
  hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
});

function beijingDate(value?: string | null) {
  return value ? formatter.format(new Date(/(?:Z|[+-]\d\d:\d\d)$/.test(value) ? value : value + "Z")) : null;
}
function toDateTime(value: string | null) {
  return value ? value.replace(" ", "T") + "+08:00" : null;
}
async function load() {
  loading.value = true;
  try {
    const result = (await OrderAPI.config()).data.data;
    if (!result) return;
    config.value = { ...result, supplier_message: result.supplier_message ?? "" };
    paymentStart.value = beijingDate(result.payment_start);
    cliExpiresAt.value = beijingDate(result.cli_expires_at);
    loaded.value = true;
  } finally {
    loading.value = false;
  }
}
async function save() {
  if (!loaded.value || saving.value) return;
  saving.value = true;
  try {
    await OrderAPI.saveConfig({
      auto_purchase_enabled: config.value.auto_purchase_enabled, payment_start: toDateTime(paymentStart.value),
      purchase_window_start: config.value.purchase_window_start, purchase_window_end: config.value.purchase_window_end,
      cli_expires_at: toDateTime(cliExpiresAt.value), overdue_minutes: config.value.overdue_minutes,
      business_group: business.value || undefined,
      supplier_message: config.value.supplier_message?.trim() || null,
    });
    business.value = "";
    ElMessage.success("代发设置已保存");
    await load();
  } finally {
    saving.value = false;
  }
}
async function loadPolling() {
  const result = (await OrderAPI.polling()).data.data;
  if (!result) return;
  pollLoaded.value = true;
  pollEnabled.value = result.seconds != null;
  pollSeconds.value = result.seconds ?? 30;
}
async function savePolling() {
  if (pollSaving.value || (pollEnabled.value && pollSeconds.value == null)) return;
  pollSaving.value = true;
  try {
    await OrderAPI.savePolling(pollEnabled.value ? pollSeconds.value! : null);
    await loadPolling();
    ElMessage.success("轮询间隔已保存");
  } finally {
    pollSaving.value = false;
  }
}
onMounted(() => Promise.all([load(), loadPolling(), loadAudit()]));
</script>

<style scoped>
.settings-form { max-width: 780px; }
.field-note { margin-inline: 10px; color: var(--el-text-color-secondary); }
</style>
