<template>
  <div>
    <p>失败阶段 {{ (scene?.stage || stage) === "browser" ? "浏览器初始导航" : scene?.stage || stage || "页面导航" }}</p>
    <p v-if="scene?.reference || reference">最近一次有效诊断编号 {{ scene?.reference || reference }}</p>
    <ElButton :loading="loading" @click="inspect">查看超时现场</ElButton>
    <p v-if="message" role="status">{{ message }}</p>
    <img v-if="scene?.image" :src="'data:image/png;base64,' + scene.image"
      alt="选品批次导航超时现场" style="display: block; max-width: 100%; margin-top: 8px" />
  </div>
</template>

<script setup lang="ts">
import { ref } from "vue";
import ResearchAPI, { type BatchDiagnostic } from "@/api/module_selection/research";

const props = defineProps<{
  taskId: number;
  runId: number;
  reference?: string | null;
  stage?: string | null;
}>();
const scene = ref<BatchDiagnostic | null>(null);
const message = ref("");
const loading = ref(false);

async function inspect() {
  loading.value = true;
  message.value = "";
  try {
    const response = await ResearchAPI.diagnostic(props.taskId, props.runId);
    scene.value = response.data.data.secret;
    if (!scene.value?.image) {
      message.value = scene.value ? "已找到诊断记录，当时没有捕获可用画面。" : "该批次没有可读取的超时现场，临时记录保存 24 小时。";
    }
  } catch {
    message.value = "暂时无法读取 Collector 的超时现场。";
  } finally {
    loading.value = false;
  }
}
</script>
