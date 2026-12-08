<template>
  <ElCard v-if="frame" style="margin: 12px 0">
    <ElAlert :title="frame.message" type="warning" :closable="false" />
    <p>
      在图片中完成验证，并点击图片内的确认按钮；出现正常商品页面后，点击下方“验证完成，继续采集”。等待截止时间：{{
        formatSelectionTime(new Date(frame.deadline * 1000).toISOString())
      }}。
    </p>
    <img
      :src="`data:image/jpeg;base64,${frame.image}`"
      alt="当前采集验证页面，点击图片操作"
      :style="{ maxWidth: '100%', width: `${frame.width}px`, cursor: busy ? 'wait' : 'crosshair' }"
      @click="clickPage"
    />
    <ElSpace wrap style="margin-top: 12px">
      <ElButton type="primary" :disabled="busy" @click="send('resume')"
        >验证完成，继续采集</ElButton
      >
      <ElButton :disabled="busy" @click="refreshPicture">刷新画面</ElButton>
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
      <ElButton type="warning" :disabled="busy" @click="send('stop')">结束本批并保留结果</ElButton>
    </ElSpace>
    <p v-if="notice">{{ notice }}</p>
  </ElCard>
  <ElSpace v-else wrap>
    <ElText type="info">{{ notice || "当前没有等待人工处理的页面，正在自动检查。" }}</ElText>
    <ElButton :disabled="busy" @click="refreshPicture">刷新画面</ElButton>
  </ElSpace>
</template>

<script setup lang="ts">
import { onMounted, onUnmounted, ref } from "vue";
import ResearchAPI, {
  type AssistanceFrame,
  type AssistanceCommand,
} from "@/api/module_selection/research";
import { formatSelectionTime } from "../time";

const props = defineProps<{ taskId: number; runId: number }>();
const frame = ref<AssistanceFrame | null>(null);
const text = ref("");
const busy = ref(false);
const notice = ref("");
const showKeyboard = ref(false);
let timer: ReturnType<typeof setTimeout> | undefined;
let stopped = false;

async function refreshPicture() {
  if (timer) clearTimeout(timer);
  stopped = false;
  notice.value = "";
  await refresh();
}

async function refresh() {
  if (stopped) return;
  try {
    const response = await ResearchAPI.assistance(props.taskId, props.runId);
    if (!stopped) frame.value = response.data.data.secret;
  } catch {
    frame.value = null;
    notice.value = "页面暂不可用或批次已结束，请刷新批次查看状态。";
    stopped = true;
  } finally {
    if (!stopped) timer = setTimeout(refresh, 2000);
  }
}

async function send(action: AssistanceCommand["action"], coordinates?: { x: number; y: number }) {
  if (!frame.value || busy.value) return;
  busy.value = true;
  notice.value = "";
  try {
    await ResearchAPI.control(props.taskId, props.runId, {
      action,
      frame_id: frame.value.frame_id,
      ...coordinates,
      ...(action === "text" ? { secret: text.value } : {}),
    });
    text.value = "";
    notice.value = "操作已发送，请等待采集页面刷新。";
  } catch {
    notice.value =
      "操作未被接受。请点“刷新画面”，等新画面出现后再操作；若接管已到期，请等待任务恢复。";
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
  clearTimeout(timer);
  frame.value = null;
  text.value = "";
});
</script>
