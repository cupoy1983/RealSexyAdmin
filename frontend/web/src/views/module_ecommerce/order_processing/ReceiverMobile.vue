<template>
  <div v-if="row.mobile_masked" class="receiver-mobile">
    <span>{{ visible || row.mobile_masked }}</span>
    <span v-hasPerm="['module_order:mobile']" class="mobile-actions">
      <ElButton link type="primary" :disabled="busy" :icon="visible ? Hide : View"
        :aria-label="visible ? '隐藏手机号' : '查看手机号'" :title="visible ? '隐藏手机号' : '查看手机号（30 秒）'"
        @click.stop="visible ? reset() : access('view')" />
      <ElButton link type="primary" :disabled="busy" :icon="CopyDocument"
        aria-label="复制手机号" title="复制手机号" @click.stop="access('copy')" />
    </span>
    <small>{{ row.mobile_source === "kuaimai" ? "快麦" : "1688" }}<template v-if="visible"> · 30 秒后隐藏</template></small>
    <ElText v-if="row.mobile_conflict" type="danger" size="small">与销售单号码不一致</ElText>
  </div>
  <span v-else>{{ row.mobile_error ? "号码暂不可用" : "—" }}</span>
</template>

<script setup lang="ts">
import { CopyDocument, Hide, View } from "@element-plus/icons-vue";
import { ElMessage } from "element-plus";
import { onBeforeUnmount, onDeactivated, onMounted, ref, watch } from "vue";
import api, { type ReceiverContact } from "@/api/module_ecommerce/order_processing";

const props = defineProps<{ row: ReceiverContact & { mobile_conflict?: boolean }; purchaseKey?: string }>();
const visible = ref("");
const busy = ref(false);
let generation = 0;
let timeout: ReturnType<typeof setTimeout> | undefined;

function reset() {
  generation++;
  clearTimeout(timeout);
  visible.value = "";
  busy.value = false;
}

async function access(action: "view" | "copy") {
  if (busy.value) return;
  reset();
  const request = generation;
  busy.value = true;
  try {
    const mobile = (await api.receiverMobile(props.row.sid, props.purchaseKey, action)).data.data;
    if (generation !== request || !mobile) return;
    if (action === "copy") {
      try {
        await navigator.clipboard.writeText(mobile);
        ElMessage.success("已复制收件手机号");
      } catch {
        ElMessage.error("剪贴板不可用，请点击查看后手动复制");
      }
    } else {
      visible.value = mobile;
      timeout = setTimeout(reset, 30000);
    }
  } catch {
    resetIfCurrent(request);
  } finally {
    if (generation === request) busy.value = false;
  }
}

function resetIfCurrent(request: number) {
  if (request === generation) reset();
}

watch(() => [props.row, props.row.sid, props.purchaseKey], reset, { flush: "sync" });
onMounted(() => {
  document.addEventListener("visibilitychange", reset);
  window.addEventListener("pagehide", reset);
});
onDeactivated(reset);
onBeforeUnmount(() => {
  reset();
  document.removeEventListener("visibilitychange", reset);
  window.removeEventListener("pagehide", reset);
});
</script>

<style scoped>
.receiver-mobile { font-variant-numeric: tabular-nums; white-space: nowrap; }
.mobile-actions { margin-left: 6px; }
.mobile-actions .el-button + .el-button { margin-left: 5px; }
small { display: block; color: var(--el-text-color-secondary); }
</style>
