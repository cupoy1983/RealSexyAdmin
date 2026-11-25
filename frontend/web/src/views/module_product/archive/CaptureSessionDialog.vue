<!-- 平台采集会话弹框：登录按钮 / 五态提示 / 实际检查流程（ADR-0046 决策 14，设计文档 7.4） -->
<template>
  <ElDialog
    :model-value="modelValue"
    title="1688 采集会话"
    width="580px"
    :close-on-click-modal="false"
    append-to-body
    @update:model-value="close"
  >
    <div v-loading="loading">
      <ElAlert :type="alertType" :closable="false" show-icon style="margin-bottom: 12px">
        <template #title>{{ status?.label ?? "暂时无法判断" }}</template>
        {{ status?.hint ?? "正在读取采集执行端与会话状态…" }}
      </ElAlert>

      <ElDescriptions :column="2" size="small" border>
        <ElDescriptionsItem label="执行端">{{ scope?.collector_id ?? "—" }}</ElDescriptionsItem>
        <ElDescriptionsItem label="平台 / 账号">
          {{ scope?.platform ?? "1688" }} / {{ scope?.account ?? "—" }}
        </ElDescriptionsItem>
        <ElDescriptionsItem label="最近检查">{{ checkedAtText }}</ElDescriptionsItem>
        <ElDescriptionsItem label="执行端在线">
          {{ status?.online ? "是" : "否" }}
        </ElDescriptionsItem>
        <ElDescriptionsItem label="检查结果">
          {{ status?.fresh ? "缓存新鲜（60 秒内可复用）" : "需重新检查" }}
        </ElDescriptionsItem>
        <ElDescriptionsItem label="原因码">{{ status?.reason ?? "—" }}</ElDescriptionsItem>
      </ElDescriptions>

      <div v-if="errorText" class="hint" style="margin-top: 10px; color: var(--el-color-danger)">
        {{ errorText }}
      </div>

      <div
        v-if="status?.can_capture"
        class="hint"
        style="margin-top: 10px; color: var(--el-color-success)"
      >
        会话有效，可以进行采集。采集任务下发将在下一轮接入，本轮先完成登录、状态与检查流程。
      </div>

      <div class="hint" style="margin-top: 12px; line-height: 1.7">
        1688 登录状态只保存在 Collector，本系统不保存账号密码或 Cookie。 点「登录
        1688」后由本人通过一次性的 HTTPS 远程窗口完成登录或验证；
        状态不正常时不允许采集，正常后才放行。
      </div>
    </div>

    <template #footer>
      <ElButton @click="close(false)">关闭</ElButton>
      <ElButton :loading="busy" :disabled="!scope" @click="handleCheck">检查会话</ElButton>
      <ElButton
        v-if="actionLabel"
        type="warning"
        plain
        :loading="busy"
        :disabled="!scope"
        @click="status?.action === 'retry' ? handleCheck() : handleAccess()"
      >
        {{ actionLabel }}
      </ElButton>
      <ElButton v-if="readyOperation" type="primary" :loading="busy" @click="handleOpenEntry">
        打开登录窗口
      </ElButton>
    </template>
  </ElDialog>
</template>

<script setup lang="ts">
import CaptureSessionAPI, {
  type CaptureCapabilities,
  type CaptureSessionOperation,
  type CaptureSessionScope,
  type CaptureSessionStatus,
} from "@/api/module_product/capture";
import { ElMessage } from "element-plus";
import { computed, onBeforeUnmount, ref, watch } from "vue";

defineOptions({ name: "CaptureSessionDialog" });

const props = defineProps<{ modelValue: boolean }>();
const emit = defineEmits<{ (e: "update:modelValue", value: boolean): void }>();

const loading = ref(false);
const busy = ref(false);
const status = ref<CaptureSessionStatus | null>(null);
const scope = ref<CaptureSessionScope | null>(null);
const readyOperation = ref<string | null>(null);
const errorText = ref("");
let pollToken = 0;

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

const checkedAtText = computed(() =>
  status.value?.checked_at ? new Date(status.value.checked_at * 1000).toLocaleString() : "尚未检查"
);

const actionLabel = computed(() => {
  const labels: Record<string, string> = {
    login: "登录 1688",
    verify: "处理验证",
    relogin: "重新登录",
    retry: "重新检查",
  };
  return status.value?.action ? (labels[status.value.action] ?? "") : "";
});

function unknownStatus(hint: string): CaptureSessionStatus {
  return {
    collector_id: scope.value?.collector_id ?? "—",
    platform: "1688",
    account: scope.value?.account ?? "default",
    state: "unknown",
    display: "unknown",
    label: "暂时无法判断",
    action: "retry",
    hint,
    can_capture: false,
    degraded: true,
    online: false,
  };
}

async function loadStatus() {
  if (!scope.value) return;
  const res = await CaptureSessionAPI.status(scope.value);
  status.value = res.data.data ?? null;
}

async function init() {
  loading.value = true;
  errorText.value = "";
  readyOperation.value = null;
  status.value = null;
  scope.value = null;
  try {
    const res = await CaptureSessionAPI.capabilities();
    const caps: CaptureCapabilities = res.data.data ?? {};
    const first = caps.collectors?.[0];
    if (!first?.collector_id) {
      status.value = unknownStatus("采集执行端不在线，请稍后重试或联系运维检查 collector 服务");
      errorText.value = caps.degraded ? "会话服务连接异常，稍后重试，不直接判为掉线" : "";
      return;
    }
    scope.value = {
      collector_id: first.collector_id,
      platform: "1688",
      account: "default",
    };
    await loadStatus();
  } catch {
    status.value = unknownStatus("会话服务连接异常，稍后重试，不直接判为掉线");
  } finally {
    loading.value = false;
  }
}

/** 轮询操作进度；检查与登录共用，最长 3 分钟。关闭弹框即中断。 */
async function pollOperation(id: string, kind: "check" | "access") {
  const token = ++pollToken;
  for (let i = 0; i < 180; i += 1) {
    await new Promise((resolve) => setTimeout(resolve, 1000));
    if (token !== pollToken) return;
    let op: CaptureSessionOperation | undefined;
    try {
      op = (await CaptureSessionAPI.operation(id)).data.data;
    } catch {
      continue;
    }
    if (!op) continue;
    if (op.state === "completed") {
      if (kind === "access") readyOperation.value = id;
      return;
    }
    if (op.state === "expired") {
      ElMessage.warning("操作已过期，请重新发起");
      return;
    }
  }
  ElMessage.warning("操作超时（3 分钟），请稍后重试");
}

async function handleCheck() {
  if (!scope.value) return;
  busy.value = true;
  readyOperation.value = null;
  errorText.value = "";
  try {
    const res = await CaptureSessionAPI.check(scope.value, true);
    const operationId = res.data.data?.operation_id;
    if (operationId) await pollOperation(operationId, "check");
    await loadStatus();
  } catch {
    errorText.value = "会话检查失败，请稍后重试；网络异常不判为掉线";
  } finally {
    busy.value = false;
  }
}

async function handleAccess() {
  if (!scope.value) return;
  busy.value = true;
  readyOperation.value = null;
  errorText.value = "";
  try {
    const res = await CaptureSessionAPI.access(scope.value);
    const operationId = res.data.data?.operation_id;
    if (!operationId) {
      ElMessage.warning("未创建接管操作：请检查 collector 是否已配置可达的 HTTPS 浏览器入口");
      return;
    }
    await pollOperation(operationId, "access");
    await loadStatus();
  } catch {
    errorText.value = "登录入口申请失败，请稍后重试";
  } finally {
    busy.value = false;
  }
}

async function handleOpenEntry() {
  if (!readyOperation.value) return;
  // 浏览器弹窗拦截：在用户点击手势内先开空白页，拿到一次性入口后再跳转。
  const win = window.open("", "_blank");
  busy.value = true;
  try {
    const res = await CaptureSessionAPI.claimEntry(readyOperation.value);
    const url = res.data.data?.secret?.url;
    if (!url || !url.startsWith("https://")) {
      throw new Error("接管入口不是 HTTPS 链接");
    }
    if (win) {
      win.location.href = url;
    } else {
      ElMessage.warning("浏览器拦截了新窗口，请允许弹窗后重试");
    }
    readyOperation.value = null; // 一次性入口，领完即失效
    await loadStatus();
  } catch {
    win?.close();
    readyOperation.value = null; // 结果不确定就重新申请 access，不重复消费旧入口
    ElMessage.error("接管入口领取失败或无有效 HTTPS 地址，请重新申请登录");
  } finally {
    busy.value = false;
  }
}

function close(value: boolean) {
  emit("update:modelValue", value);
}

watch(
  () => props.modelValue,
  (value) => {
    if (value) void init();
    else pollToken += 1;
  },
  { immediate: true }
);

onBeforeUnmount(() => {
  pollToken += 1;
});
</script>
