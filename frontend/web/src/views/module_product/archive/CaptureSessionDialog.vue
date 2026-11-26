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
        {{ status?.hint ?? "正在读取 1688 登录状态…" }}
      </ElAlert>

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
        <ElDescriptionsItem label="检查结果">{{ freshText }}</ElDescriptionsItem>
        <ElDescriptionsItem label="原因码" :span="2">{{
          status?.reason ?? "—"
        }}</ElDescriptionsItem>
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
        1688 登录状态只保存在 Collector 的专用 noVNC 浏览器里，本系统不保存账号密码或 Cookie。
        状态不正常时点「登录 1688」或「处理验证」，由本人通过一次性的 HTTPS 远程窗口完成；
        状态不正常时不允许采集，正常后才放行。
      </div>
    </div>

    <template #footer>
      <ElButton @click="close(false)">关闭</ElButton>
      <ElButton :loading="busy" :disabled="!scope" @click="handleCheck(false)">检查会话</ElButton>
      <ElButton link :disabled="!scope || busy" @click="handleCheck(true)">强制实际检查</ElButton>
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
import { ElMessage, ElMessageBox } from "element-plus";
import { computed, onBeforeUnmount, ref, watch } from "vue";

defineOptions({ name: "CaptureSessionDialog" });

const props = defineProps<{ modelValue: boolean }>();
const emit = defineEmits<{ (e: "update:modelValue", value: boolean): void }>();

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

const savedText = computed(() => {
  if (status.value?.saved === true) return "是";
  if (status.value?.saved === false) return "否";
  return "未知";
});

const freshText = computed(() => {
  if (status.value?.fresh) return "缓存新鲜（60 秒内复用，点检查秒回）";
  return status.value?.checked_at ? "缓存已过期（再检查会实际访问 1688，约 20 秒）" : "尚未检查";
});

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
  const res = await CaptureSessionAPI.status(scope.value);
  status.value = res.data.data ?? null;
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
  loading.value = true;
  errorText.value = "";
  status.value = null;
  scope.value = null;
  try {
    const res = await CaptureSessionAPI.capabilities();
    const caps: CaptureCapabilities = res.data.data ?? {};
    const platform = caps.platforms?.[0];
    if (!platform) {
      status.value = unknownStatus("采集服务不可用，稍后重试，不直接判为掉线", caps.message ?? "");
      errorText.value = caps.message ?? "";
      return;
    }
    const remembered = localStorage.getItem(SESSION_NAME_KEY) ?? "";
    // 旧的 default 名不再作为候选，也不自动沿用
    const preferred =
      remembered && remembered !== "default" && SESSION_NAME_RE.test(remembered)
        ? remembered
        : caps.session_name || FALLBACK_SESSION_NAME;
    sessionNameOptions.value = Array.from(
      new Set([caps.session_name || FALLBACK_SESSION_NAME, preferred].filter(Boolean))
    );
    sessionName.value = preferred;
    scope.value = { platform, session_name: preferred };
    await loadStatus();
  } catch {
    status.value = unknownStatus("采集服务连接异常，稍后重试，不直接判为掉线");
  } finally {
    loading.value = false;
  }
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
 * 缓存过期或用户点「强制实际检查」时，collector 才真的启动浏览器访问 1688（约 20 秒）。
 */
async function handleCheck(force: boolean) {
  if (!scope.value) return;
  busy.value = true;
  errorText.value = "";
  if (force) ElMessage.info("正在实际访问 1688 检查登录态，约 20 秒…");
  else if (status.value?.fresh === false && status.value?.checked_at) {
    // 缓存超过 60 秒，collector 会重新实际访问；先说清楚要等多久，别让人以为卡住
    ElMessage.info("缓存已过期，正在实际检查 1688，约 20 秒…");
  }
  try {
    const res = await CaptureSessionAPI.check(scope.value, force);
    const data = res.data.data;
    const operationId = data?.operation_id;
    if (operationId) {
      await pollOperation(operationId);
    } else if (data?.result) {
      status.value = data.result; // cached=true：直接用缓存结果，不再多打一次状态
      return;
    }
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
