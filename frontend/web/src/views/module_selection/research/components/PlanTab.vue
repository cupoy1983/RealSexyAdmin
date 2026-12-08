<template>
  <ElCard v-loading="loading" class="selection-plan">
    <template #header>
      <ElSpace wrap>
        <span>Amazon 美国站每日采集计划</span>
        <ElTag>{{ stateLabel }}</ElTag>
        <ElButton :loading="loading" @click="load">刷新配置及进度</ElButton>
      </ElSpace>
    </template>
    <ElAlert
      title="手动任务优先，空闲时仅在勾选类目中自动采集。当前小批次完成后切换任务；手动与自动共用每日去重目标。"
      type="info"
      :closable="false"
    />
    <ElAlert
      v-if="progress?.paused_reason"
      :title="progress.paused_reason"
      type="warning"
      :closable="false"
      class="selection-plan-gap"
    />
    <ElDescriptions v-if="progress" :column="3" border class="selection-plan-gap">
      <ElDescriptionsItem label="统计日"
        >{{ progress.business_day }}（北京时间）</ElDescriptionsItem
      >
      <ElDescriptionsItem label="当日去重商品"
        >{{ progress.unique_products }} / {{ progress.daily_target }}</ElDescriptionsItem
      >
      <ElDescriptionsItem label="剩余缺口">{{ progress.remaining }}</ElDescriptionsItem>
      <ElDescriptionsItem label="原始观测">{{ progress.raw_observations }}</ElDescriptionsItem>
      <ElDescriptionsItem label="重复观测">{{ progress.duplicates }}</ElDescriptionsItem>
      <ElDescriptionsItem label="当前自动任务">{{
        progress.active_task_id ?? "无"
      }}</ElDescriptionsItem>
    </ElDescriptions>
    <ElForm label-width="140px" class="selection-plan-gap" @submit.prevent="save">
      <ElFormItem label="自动采集">
        <ElSwitch v-model="form.enabled" active-text="启用" inactive-text="停用" />
      </ElFormItem>
      <ElFormItem label="每日去重目标">
        <ElInputNumber v-model="form.daily_target" :min="1" :max="1000" />
      </ElFormItem>
      <ElFormItem label="参与自动的类目" required>
        <ElTreeSelect
          v-model="form.category_ids"
          :data="treeOptions"
          :props="{ label: 'label', children: 'children', disabled: 'disabled' }"
          node-key="id"
          multiple
          show-checkbox
          check-strictly
          filterable
          clearable
          collapse-tags
          collapse-tags-tooltip
          placeholder="请勾选，默认不自动选择任何类目"
          class="selection-plan-categories"
        />
      </ElFormItem>
      <ElFormItem>
        <span
          >只采集勾选的末级类目，父类目仅用于展开。停用、已删除或缺少默认关键词的类目不会自动执行。</span
        >
      </ElFormItem>
      <ElFormItem>
        <ElButton
          type="primary"
          native-type="submit"
          :loading="saving"
          :disabled="loading || !progress"
        >
          {{ progress?.paused_reason && form.enabled ? "保存并恢复自动采集" : "保存计划" }}
        </ElButton>
        <ElButton @click="$emit('manage-categories')">维护类目及默认关键词</ElButton>
      </ElFormItem>
    </ElForm>
    <ElTable
      v-if="progress?.subplans?.length"
      :data="progress.subplans"
      row-key="id"
      class="selection-plan-gap"
    >
      <ElTableColumn prop="name" label="已保存的参与类目" min-width="250" />
      <ElTableColumn prop="keyword" label="执行子计划关键词" min-width="200" />
      <ElTableColumn label="当日续采状态" min-width="200">
        <template #default="{ row }">
          {{
            row.reason ||
            (row.exhausted
              ? "当天可采结果已读完"
              : `${states[row.state]}，第 ${row.next_page} 页续采`)
          }}
        </template>
      </ElTableColumn>
      <ElTableColumn prop="active_task_id" label="当前任务 ID" width="120" />
    </ElTable>
    <p class="selection-plan-gap">
      执行端和后台在线时才会领取任务；笔记本休眠或开发隧道中断时暂停领取。达到目标或所选类目当天读完后自动停止补量，手动任务仍可执行。
    </p>
  </ElCard>
</template>

<script setup lang="ts">
import PlanAPI, { type CollectionPlan, type CollectionPlanForm } from "@/api/module_selection/plan";
import CategoryAPI, { categoryKeywords, type CategoryNode } from "@/api/module_selection/category";

defineEmits<{ "manage-categories": [] }>();
const loading = ref(false);
const saving = ref(false);
const progress = ref<CollectionPlan>();
const categories = ref<CategoryNode[]>([]);
const form = ref<CollectionPlanForm>({
  revision: 0,
  enabled: false,
  daily_target: 1000,
  category_ids: [],
});
const states: Record<string, string> = {
  disabled: "已停用",
  paused: "需要人工检查",
  running: "自动批次执行中",
  waiting: "等待空闲执行端领取",
  target_reached: "当日目标已达到",
  exhausted: "所选类目当天已读完或不可用",
};
const stateLabel = computed(() => states[progress.value?.state ?? "disabled"]);
function options(nodes: CategoryNode[]): object[] {
  return nodes.map((node) => ({
    id: node.id,
    label: node.children.length
      ? `${node.name}（父类目）`
      : !node.selectable
        ? `${node.name}（已停用）`
        : !categoryKeywords(node).length
          ? `${node.name}（待填写关键词）`
          : node.name,
    disabled: !!node.children.length || !node.selectable || !categoryKeywords(node).length,
    children: options(node.children),
  }));
}
const treeOptions = computed(() => options(categories.value));
function apply(data: CollectionPlan) {
  progress.value = data;
  form.value = {
    revision: data.revision,
    enabled: data.enabled,
    daily_target: data.daily_target,
    category_ids: [...data.category_ids],
  };
}
async function load() {
  if (loading.value || saving.value) return;
  loading.value = true;
  try {
    const [planResponse, categoryResponse] = await Promise.all([
      PlanAPI.detail(),
      CategoryAPI.tree(),
    ]);
    categories.value = categoryResponse.data.data;
    apply(planResponse.data.data);
  } catch {
    // 请求层统一提示错误；保留未保存的表单内容。
  } finally {
    loading.value = false;
  }
}
async function save() {
  if (loading.value || saving.value || !progress.value) return;
  if (form.value.enabled && !form.value.category_ids.length) {
    ElMessage.warning("请先勾选参与自动采集的类目");
    return;
  }
  saving.value = true;
  try {
    apply((await PlanAPI.save(form.value)).data.data);
    ElMessage.success("采集计划已保存");
  } catch {
    // 请求层统一提示错误，包括并发修改冲突。
  } finally {
    saving.value = false;
  }
}
onMounted(load);
</script>

<style scoped>
.selection-plan-gap {
  margin-top: 16px;
}

.selection-plan-categories {
  width: 100%;
  max-width: 680px;
}
</style>
