<!-- 电商成本录入：明细（分期落库）/ 分摊结果，两个子域合并进同一个二级菜单（2026-11-21 AW 轮） -->
<template>
  <div class="fa-full-height">
    <ElTabs v-model="activeTab" class="fa-tabs-fill">
      <ElTabPane label="成本明细" name="detail">
        <CostDetailTab v-if="activeTab === 'detail'" />
      </ElTabPane>
      <ElTabPane label="分摊结果" name="allocation">
        <AllocationTab v-if="activeTab === 'allocation'" />
      </ElTabPane>
    </ElTabs>
  </div>
</template>

<script setup lang="ts">
import CostDetailTab from "./components/CostDetailTab.vue";
import AllocationTab from "./components/AllocationTab.vue";

defineOptions({
  name: "EcommerceCost",
  inheritAttrs: false,
});

const activeTab = ref<"detail" | "allocation">("detail");
</script>
