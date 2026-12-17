<template>
  <ElCard v-if="showPanel" style="margin: 12px 0">
    <template #header>{{ statusHeading }}</template>
    <p v-if="notice" role="status">{{ notice }}</p>
    <TimeoutDiagnostic
      v-if="runId && status && status.state !== 'waiting' && status.retry_reason === 'navigation_timeout'"
      :task-id="taskId"
      :run-id="runId"
      :reference="status.diagnostic_ref"
      :stage="status.failure_stage"
    />
    <template v-if="status?.state === 'desktop' || canInvestigate">
      <ElAlert
        :title="
          checking
            ? '正在复核采集页面和配送邮编，请稍候。'
            : status?.state === 'desktop' && status.verification_check?.state === 'rejected'
              ? `复核未通过。 ${status.message}`
              : statusText
        "
        :type="checking ? 'info' : 'warning'"
        :closable="false"
      />
      <p v-if="status?.state === 'desktop' && status.desktop_failed && !desktopOpen" role="status">
        实时接管连接失败，请重新打开窗口。原批次仍在等待验证。
      </p>
      <p>
        {{ canInvestigate || (status?.state === 'desktop' && status.code === 'navigation_timeout')
          ? "在 Collector 浏览器里检查原 Amazon 页面。能正常打开后点继续，系统会复核原页面和配送邮编。"
          : "完成 Amazon 验证后点继续。系统会回到原采集页面并复核配送邮编和页面内容。" }}
      </p>
      <p>每次接管最多开放 10 分钟。窗口断开后，可以重新打开同一浏览器。</p>
      <ElSpace wrap style="margin-top: 12px">
        <ElButton v-if="!desktopOpen" type="primary" :loading="opening" @click="openDesktop"
          >{{ canInvestigate ? "打开实时排查" : status?.state === 'desktop' && status.reopen_required ? "重新打开实时接管" : "打开实时接管" }}</ElButton
        >
        <ElButton v-else @click="closeDesktop">关闭接管窗口</ElButton>
        <ElButton
          type="primary"
          :loading="checking"
          :disabled="busy || checking || !desktopConnected"
          @click="send('resume')"
        >
          验证完成，继续采集
        </ElButton>
        <ElButton v-if="desktopConnected" :disabled="busy" @click="openBrowserData">
          清除浏览数据设置
        </ElButton>
      </ElSpace>
      <p v-if="desktopOpen && !desktopConnected" role="status">
        正在连接 Collector 的浏览器，请稍候。
      </p>
      <div
        v-show="desktopOpen"
        :style="{ visibility: desktopConnected ? 'visible' : 'hidden' }"
        ref="desktopTarget"
        role="region"
        aria-label="实时验证浏览器"
        style="width: 100%; height: min(70vh, 720px); margin-top: 12px"
      ></div>
    </template>
    <template v-else-if="frame">
      <ElAlert :title="frame.message" type="warning" :closable="false" />
      <p>
        在图片中完成验证，并点击图片内的确认按钮；出现正常商品页面后，点击上方“验证完成，继续采集”。等待截止时间：{{
          formatSelectionTime(new Date(frame.deadline * 1000).toISOString())
        }}。
      </p>
      <ElSpace wrap style="margin-top: 12px">
        <ElButton type="primary" :disabled="busy" @click="send('resume')"
          >验证完成，继续采集</ElButton
        >
        <ElButton :disabled="busy" @click="refreshPicture">刷新画面</ElButton>
        <ElButton v-if="canReload" :disabled="busy" @click="send('reload')"
          >刷新 Amazon 页面</ElButton
        >
        <ElButton link @click="showKeyboard = !showKeyboard">{{
          showKeyboard ? "收起更多操作" : "更多操作／输入文字"
        }}</ElButton>
      </ElSpace>
      <ElSpace v-if="showKeyboard" wrap style="margin-top: 12px">
        <ElInput
          v-model="text"
          placeholder="需要输入时，先点击页面中的验证码输入框"
          maxlength="256"
        />
        <ElButton :disabled="busy || !text" @click="send('text')">输入验证码</ElButton>
        <ElButton :disabled="busy" @click="send('enter')">回车</ElButton>
        <ElButton :disabled="busy" @click="send('backspace')">退格</ElButton>
        <ElButton :disabled="busy" @click="send('tab')">切换输入框</ElButton>
        <ElButton type="warning" :disabled="busy" @click="send('stop')"
          >结束本批并保留结果</ElButton
        >
      </ElSpace>
      <img
        :src="`data:image/jpeg;base64,${frame.image}`"
        alt="当前采集验证页面，点击图片操作"
        :style="{
          maxWidth: '100%',
          width: `${frame.width}px`,
          cursor: busy ? 'wait' : 'crosshair',
          marginTop: '12px',
        }"
        @click="clickPage"
      />
    </template>
    <ElSpace v-else wrap>
      <ElText type="info">{{ statusText }}</ElText>
      <ElButton v-if="status?.state === 'frame_unavailable'" :disabled="busy" @click="refreshPicture">
        刷新画面
      </ElButton>
      <ElButton v-if="canReload" :disabled="busy" @click="send('reload')"
        >刷新 Amazon 页面</ElButton
      >
    </ElSpace>
  </ElCard>
</template>

<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from "vue";
import type RFB from "@novnc/novnc";
import ResearchAPI, {
  type AssistanceStatus,
  type AssistanceCommand,
} from "@/api/module_selection/research";
import { formatSelectionTime } from "../time";
import TimeoutDiagnostic from "./TimeoutDiagnostic.vue";

const props = withDefaults(
  defineProps<{
    taskId: number;
    runId?: number;
    active?: boolean;
  }>(),
  { active: true }
);
const status = ref<AssistanceStatus | null>(null);
const nowSeconds = ref(Date.now() / 1000);
const frame = computed(() => (status.value?.state === "waiting" ? status.value : null));
const canReload = computed(
  () =>
    props.active &&
    status.value?.reload_supported === true &&
    (status.value.state === "waiting" || status.value.state === "frame_unavailable")
);
const canInvestigate = computed(() =>
  status.value?.state === "retry_waiting" && status.value.network_reopen === true
);
const statusHeading = computed(() => {
  if (status.value?.state === "cooldown") return "等待恢复采集";
  if (status.value?.state === "retry_waiting") return "等待自动重试";
  if (status.value?.state === "collecting") return "采集进度";
  return "人工验证";
});
const statusText = computed(() => {
  if (status.value?.state === "retry_waiting" && status.value.resume_at &&
      status.value.resume_at > nowSeconds.value) {
    const until = formatSelectionTime(new Date(status.value.resume_at * 1000).toISOString());
    return `${status.value.message} 最早 ${until} 可重试。`;
  }
  if (status.value?.state === "cooldown" && status.value.resume_at) {
    const remaining = Math.max(0, Math.ceil(status.value.resume_at - nowSeconds.value));
    const until = formatSelectionTime(new Date(status.value.resume_at * 1000).toISOString());
    return remaining
      ? `验证已通过，冷却剩余 ${Math.floor(remaining / 60)} 分 ${remaining % 60} 秒，预计 ${until} 自动继续同一批次。`
      : "冷却已结束，正在确认租约并自动继续同一批次。";
  }
  return status.value?.message;
});
const text = ref("");
const busy = ref(false);
const checkId = ref<string>();
const checking = computed(() => {
  if (status.value?.state !== "desktop") return false;
  const check = status.value.verification_check;
  return check?.state === "pending" || Boolean(checkId.value && check?.id !== checkId.value);
});
const notice = ref("");
const refreshFailureNotice = "暂时无法取得验证状态，正在重试。";
const showPanel = computed(() =>
  props.active && Boolean(notice.value || (status.value && status.value.state !== "closed"))
);
const showKeyboard = ref(false);
const desktopTarget = ref<HTMLElement>();
const desktopOpen = ref(false);
const desktopConnected = ref(false);
const opening = ref(false);
let desktop: RFB | undefined;
let desktopConnectTimer: ReturnType<typeof setTimeout> | undefined;
let timer: ReturnType<typeof setTimeout> | undefined;
let stopped = false;
let fetching = false;

function closeDesktop() {
  clearTimeout(desktopConnectTimer);
  const connection = desktop;
  desktop = undefined;
  desktopOpen.value = false;
  desktopConnected.value = false;
  connection?.disconnect();
}

function openBrowserData() {
  const connection = desktop;
  if (!connection || !desktopConnected.value || busy.value) return;
  // Send Ctrl+Shift+Delete to remote Chromium so the local browser stays on the task.
  connection.sendKey(0xffe3, "ControlLeft", true);
  connection.sendKey(0xffe1, "ShiftLeft", true);
  connection.sendKey(0xffff, "Delete");
  connection.sendKey(0xffe1, "ShiftLeft", false);
  connection.sendKey(0xffe3, "ControlLeft", false);
}

async function openDesktop() {
  if (!props.runId || !desktopTarget.value || opening.value || desktop) return;
  opening.value = true;
  notice.value = "";
  try {
    const { default: RemoteFrame } = await import("@novnc/novnc");
    const response = await ResearchAPI.desktop(props.taskId, props.runId);
    const { window, ticket } = response.data.data.secret;
    if (stopped || !desktopTarget.value || !status.value ||
        (status.value.state !== "desktop" && !canInvestigate.value)) return;
    if (status.value.state === "retry_waiting") {
      status.value = { ...status.value, state: "desktop", code: "navigation_timeout", message: "正在打开本批次的采集页面。" };
    }
    const socket = ResearchAPI.desktopSocket(props.taskId, props.runId, window);
    const connection = new RemoteFrame(desktopTarget.value, socket, { wsProtocols: [ticket] });
    desktop = connection;
    desktopOpen.value = true;
    connection.scaleViewport = true;
    desktopConnectTimer = setTimeout(() => {
      if (desktop !== connection || desktopConnected.value) return;
      closeDesktop();
      notice.value = "实时接管连接超时。批次仍在等待，请重新打开接管窗口。";
    }, 85_000);
    connection.addEventListener("connect", () => {
      if (desktop !== connection) return;
      clearTimeout(desktopConnectTimer);
      notice.value = "";
      desktopConnected.value = true;
    });
    connection.addEventListener("disconnect", () => {
      if (desktop !== connection) return;
      clearTimeout(desktopConnectTimer);
      desktop = undefined;
      desktopOpen.value = false;
      desktopConnected.value = false;
      notice.value = "实时接管连接已断开。批次仍在等待时，可以重新打开原浏览器。";
    });
  } catch {
    notice.value = "暂时无法打开接管窗口，请稍后重试。";
  } finally {
    opening.value = false;
  }
}

async function refreshPicture() {
  if (timer) clearTimeout(timer);
  notice.value = "";
  await refresh();
}

async function refresh() {
  if (stopped || fetching || !props.active || !props.runId) return;
  fetching = true;
  const submittedCheck = checkId.value;
  nowSeconds.value = Date.now() / 1000;
  try {
    const response = await ResearchAPI.assistance(props.taskId, props.runId);
    if (!stopped) {
      const latest = response.data.data.secret;
      const needsNewDesktop =
        latest?.state === "desktop" &&
        latest.reopen_required &&
        !(status.value?.state === "desktop" && status.value.reopen_required);
      if (
        notice.value === refreshFailureNotice ||
        !latest || latest.state === "closed" || latest.state === "cooldown" ||
        latest.message !== status.value?.message
      ) {
        notice.value = "";
      }
      status.value = latest;
      if (
        latest?.state !== "desktop" ||
        latest.verification_check?.id === checkId.value ||
        (submittedCheck === checkId.value && latest.verification_check !== undefined)
      ) {
        checkId.value = undefined;
      }
      if (status.value?.state !== "desktop" || needsNewDesktop) closeDesktop();
    }
  } catch {
    if (status.value?.state !== "desktop" && status.value?.state !== "cooldown") status.value = null;
    notice.value = refreshFailureNotice;
  } finally {
    fetching = false;
    if (!stopped) timer = setTimeout(refresh, 2000);
  }
}

async function send(action: AssistanceCommand["action"], coordinates?: { x: number; y: number }) {
  const liveResume =
    status.value?.state === "desktop" && action === "resume" && desktopConnected.value;
  if (
    !props.runId ||
    busy.value ||
    (liveResume && checking.value) ||
    (!liveResume && (action === "reload" ? !canReload.value : !frame.value))
  )
    return;
  busy.value = true;
  notice.value = liveResume ? "正在提交复核请求。" : "";
  try {
    const response = await ResearchAPI.control(props.taskId, props.runId, {
      action,
      ...(action === "reload" ? {} : { frame_id: frame.value?.frame_id }),
      ...coordinates,
      ...(action === "text" ? { secret: text.value } : {}),
    });
    if (liveResume && status.value?.state === "desktop") {
      const id = response.data.data?.check_id;
      if (id !== status.value.verification_check?.id) checkId.value = id;
    }
    text.value = "";
    notice.value = liveResume ? "" : "操作已发送，请等待采集页面刷新。";
  } catch {
    notice.value = liveResume
      ? "复核请求未被接受，请检查接管是否还连接，再重试。"
      : "操作未被接受。请点“刷新画面”，等新画面出现后再操作；若接管已到期，请等待任务恢复。";
  } finally {
    busy.value = false;
  }
}

function clickPage(event: MouseEvent) {
  if (!frame.value) return;
  const rect = (event.currentTarget as HTMLImageElement).getBoundingClientRect();
  if (rect.width <= 0 || rect.height <= 0) return;
  void send("click", {
    x: Math.min(
      frame.value.width - 1,
      Math.max(0, Math.floor(((event.clientX - rect.left) / rect.width) * frame.value.width))
    ),
    y: Math.min(
      frame.value.height - 1,
      Math.max(0, Math.floor(((event.clientY - rect.top) / rect.height) * frame.value.height))
    ),
  });
}

onMounted(refresh);
onUnmounted(() => {
  stopped = true;
  closeDesktop();
  clearTimeout(timer);
  status.value = null;
  text.value = "";
});
</script>
