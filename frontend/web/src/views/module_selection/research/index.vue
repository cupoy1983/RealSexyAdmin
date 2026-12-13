<template>
  <div class="fa-full-height selection-page">
    <ElTabs v-model="activeTab" class="fa-tabs-fill">
      <ElTabPane label="类目研究" name="research">
        <ResearchTab
          v-if="activeTab === 'research'"
          @manage-categories="activeTab = 'category'"
          @open-plan="activeTab = 'plan'"
        />
      </ElTabPane>
      <ElTabPane label="类目管理" name="category">
        <CategoryTab v-if="activeTab === 'category'" />
      </ElTabPane>
      <ElTabPane label="采集计划" name="plan">
        <PlanTab v-if="activeTab === 'plan'" @manage-categories="activeTab = 'category'" />
      </ElTabPane>
      <ElTabPane label="商品与竞品跟踪" name="products">
        <ProductTab v-if="activeTab === 'products'" />
      </ElTabPane>
    </ElTabs>
  </div>
</template>

<script setup lang="ts">
import ProductTab from "./components/ProductTab.vue";
import ResearchTab from "./components/ResearchTab.vue";
import CategoryTab from "./components/CategoryTab.vue";
import PlanTab from "./components/PlanTab.vue";

defineOptions({ name: "SelectionResearch", inheritAttrs: false });
const activeTab = ref("research");
</script>

<style lang="scss" scoped>
.selection-page {
  :deep(.el-tabs__content > .el-tab-pane) {
    overflow: auto;
  }

  :deep(.selection-table-card) {
    min-height: 280px;

    > .el-card__body {
      flex: 1;
    }

    .selection-toolbar,
    .el-alert,
    .selection-pagination {
      flex-shrink: 0;
    }

    .selection-data-table {
      flex: 1;
      min-height: 120px;
    }

    .selection-pagination {
      height: auto;
      margin-top: 12px;
    }
  }
}
</style>
