<template>
  <ElCard style="margin: 12px 0">
    <template #header>{{ status?.state === "desktop" ? "等待人工验证" : "人工验证" }}</template>
    <template v-if="status?.state === 'desktop'">
      <ElAlert :title="status.message" type="warning" :closable="false" />
      <p>每次接管最多开放 10 分钟。窗口断开后，可以重新打开同一浏览器。</p>
      <div
        v-show="desktopOpen"
        ref="desktopTarget"
        style="width: 100%; height: min(70vh, 720px)"
      ></div>
      <ElSpace wrap style="margin-top: 12px">
        <ElButton v-if="!desktopOpen" :loading="opening" @click="openDesktop"
          >打开实时接管</ElButton
        >
        <ElButton v-else @click="closeDesktop">关闭接管窗口</ElButton>
        <ElButton type="primary" :disabled="busy || !desktopConnected" @click="send('resume')">
          验证完成，继续采集
        </ElButton>
      </ElSpace>
    </template>
    <template v-else-if="frame">
      <ElAlert :title="frame.message" type="warning" :closable="false" />
      <p>
        在图片中完成验证，并点击图片内的确认按钮；出现正常商品页面后，点击下方“验证完成，继续采集”。等待截止时间：{{
          formatSelectionTime(new Date(frame.deadline * 1000).toISOString())
        }}。
      </p>
      <img
        :src="`data:image/jpeg;base64,${frame.image}`"
        alt="当前采集验证页面，点击图片操作"
        :style="{
          maxWidth: '100%',
          width: `${frame.width}px`,
          cursor: busy ? 'wait' : 'crosshair',
        }"
        @click="clickPage"
      />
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
    </template>
    <ElSpace v-else wrap>
      <ElText type="info">{{ statusText }}</ElText>
      <ElButton v-if="active" :disabled="busy" @click="refreshPicture">刷新画面</ElButton>
      <ElButton v-if="canReload" :disabled="busy" @click="send('reload')"
        >刷新 Amazon 页面</ElButton
      >
    </ElSpace>
    <p v-if="notice">{{ notice }}</p>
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

const props = withDefaults(
  defineProps<{
    taskId: number;
    runId?: number;
    active?: boolean;
    expired?: boolean;
  }>(),
  { active: true, expired: false }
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
const statusText = computed(() => {
  if (props.expired) return "原验证窗口已失效，请查看批次状态。";
  if (status.value?.state === "closed") return status.value.message;
  if (!props.active || !props.runId) return "当前没有待处理的人工验证。";
  if (status.value?.state === "cooldown" && status.value.resume_at) {
    const remaining = Math.max(0, Math.ceil(status.value.resume_at - nowSeconds.value));
    const until = formatSelectionTime(new Date(status.value.resume_at * 1000).toISOString());
    return remaining
      ? `验证已通过，冷却剩余 ${Math.floor(remaining / 60)} 分 ${remaining % 60} 秒，预计 ${until} 自动继续同一批次。`
      : "冷却已结束，正在确认租约并自动继续同一批次。";
  }
  return status.value?.message || "当前没有等待人工处理的页面，正在自动检查。";
});
const text = ref("");
const busy = ref(false);
const notice = ref("");
const showKeyboard = ref(false);
const desktopTarget = ref<HTMLElement>();
const desktopOpen = ref(false);
const desktopConnected = ref(false);
const opening = ref(false);
let desktop: RFB | undefined;
let timer: ReturnType<typeof setTimeout> | undefined;
let stopped = false;
let fetching = false;

function closeDesktop() {
  const connection = desktop;
  desktop = undefined;
  desktopOpen.value = false;
  desktopConnected.value = false;
  connection?.disconnect();
}

async function openDesktop() {
  if (!props.runId || !desktopTarget.value || opening.value || desktop) return;
  opening.value = true;
  notice.value = "";
  try {
    const { default: RemoteFrame } = await import("@novnc/novnc");
    const response = await ResearchAPI.desktop(props.taskId, props.runId);
    const { window, ticket } = response.data.data.secret;
    if (stopped || !desktopTarget.value || status.value?.state !== "desktop") return;
    const socket = ResearchAPI.desktopSocket(props.taskId, props.runId, window);
    const connection = new RemoteFrame(desktopTarget.value, socket, { wsProtocols: [ticket] });
    desktop = connection;
    desktopOpen.value = true;
    connection.scaleViewport = true;
    connection.addEventListener("connect", () => {
      if (desktop === connection) desktopConnected.value = true;
    });
    connection.addEventListener("disconnect", () => {
      if (desktop !== connection) return;
      desktop = undefined;
      desktopOpen.value = false;
      desktopConnected.value = false;
      notice.value = "接管已断开。批次仍在等待时，可以重新打开原浏览器。";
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
  nowSeconds.value = Date.now() / 1000;
  try {
    const response = await ResearchAPI.assistance(props.taskId, props.runId);
    if (!stopped) {
      const latest = response.data.data.secret;
      if (
        status.value?.state === "desktop" &&
        (latest?.state !== "desktop" || latest.message !== status.value.message)
      ) {
        notice.value = "";
      }
      status.value = latest;
      if (status.value?.state !== "desktop") closeDesktop();
    }
  } catch {
    status.value = null;
    notice.value = "暂时无法取得验证状态，正在重试。";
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
    (!liveResume && (action === "reload" ? !canReload.value : !frame.value))
  )
    return;
  busy.value = true;
  notice.value = "";
  try {
    await ResearchAPI.control(props.taskId, props.runId, {
      action,
      ...(action === "reload" ? {} : { frame_id: frame.value?.frame_id }),
      ...coordinates,
      ...(action === "text" ? { secret: text.value } : {}),
    });
    text.value = "";
    notice.value = liveResume
      ? "正在复核商品详情页和配送邮编。"
      : "操作已发送，请等待采集页面刷新。";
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
