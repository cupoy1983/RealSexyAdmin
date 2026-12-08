<template>
  <div v-if="status">
    <ElTag :type="status.freshness === 'fresh' ? 'success' : 'warning'">{{
      freshnessLabels[status.freshness]
    }}</ElTag>
    <div>
      {{ status.last_success_at ? formatSelectionTime(status.last_success_at) : "尚未完整采集" }}
    </div>
    <small :title="status.last_error || ''"
      >{{ stateLabels[status.state] || status.state
      }}<template v-if="status.retry_count">
        · 连续失败 {{ status.retry_count }} 次</template
      ></small
    >
    <div v-if="status.next_due">
      <small>下次：{{ formatSelectionTime(status.next_due) }}</small>
    </div>
    <div v-if="status.last_attempt_at">
      <small>尝试：{{ formatSelectionTime(status.last_attempt_at) }}</small>
    </div>
  </div>
  <span v-else>尚未安排维护</span>
</template>
<script setup lang="ts">
import type { MaintenanceStatus } from "@/api/module_selection/products";
import { formatSelectionTime } from "../time";
defineProps<{ status?: MaintenanceStatus }>();
const freshnessLabels = { fresh: "数据有效期内", stale: "数据待更新", unavailable: "详情待补全" };
const stateLabels: Record<string, string> = {
  out_of_scope: "维护范围外",
  unmanaged: "尚未启用维护",
  disabled: "已停用",
  paused: "待人工处理",
  running: "正在采集",
  retry_waiting: "等待补采",
  scheduled: "等待定期更新",
};
</script>
