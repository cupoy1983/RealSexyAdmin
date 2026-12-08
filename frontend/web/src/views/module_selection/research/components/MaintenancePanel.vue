<template>
  <ElCard v-loading="loading">
    <ElAlert
      title="只维护采集计划里已选定的类目；这里不会启用发现新商品的采集计划。取消勾选后不再派发新任务，已经执行中的任务保留结果。"
      :closable="false"
      type="info"
    />
    <ElForm label-width="150px" style="margin-top: 16px" @submit.prevent="save">
      <ElFormItem label="商品库动态维护"><ElSwitch v-model="form.enabled" /></ElFormItem>
      <ElFormItem label="维护类目">
        <ElSelect
          v-model="form.category_ids"
          multiple
          style="width: 100%"
          placeholder="从已经选定的类目中选择"
        >
          <ElOption
            v-for="category in selectedCategories"
            :key="category.id"
            :label="category.name"
            :value="category.id"
          />
        </ElSelect>
        <ElText v-if="!selectedCategories.length" type="warning"
          >请先到“采集计划”选定类目并保存；可以保持发现采集停用。</ElText
        >
      </ElFormItem>
      <ElFormItem label="重点竞品"
        ><ElInputNumber v-model="days.focus" :min="1" :max="30" />
        <span style="margin-left: 8px">天更新一次</span></ElFormItem
      >
      <ElFormItem label="候选商品"
        ><ElInputNumber v-model="days.candidate" :min="1" :max="30" />
        <span style="margin-left: 8px">天更新一次</span></ElFormItem
      >
      <ElFormItem label="普通商品"
        ><ElInputNumber v-model="days.ordinary" :min="1" :max="30" />
        <span style="margin-left: 8px">天更新一次</span></ElFormItem
      >
      <ElFormItem label="自动补采上限"
        ><ElInputNumber v-model="form.max_retries" :min="0" :max="5" />
        <span style="margin-left: 8px">次，验证码或拒绝访问先转人工处理</span></ElFormItem
      >
      <ElFormItem
        ><ElButton type="primary" native-type="submit" :loading="saving">保存维护配置</ElButton
        ><ElButton @click="load">刷新状态</ElButton></ElFormItem
      >
    </ElForm>
    <ElSpace wrap>
      <ElTag>重点 {{ form.counts?.focus ?? 0 }} 件</ElTag
      ><ElTag>候选 {{ form.counts?.candidate ?? 0 }} 件</ElTag
      ><ElTag>普通 {{ form.counts?.ordinary ?? 0 }} 件</ElTag>
      <ElTag type="warning">等待补采 {{ form.retry_waiting ?? 0 }} 件</ElTag
      ><ElTag type="danger">待人工处理 {{ form.paused ?? 0 }} 件</ElTag>
    </ElSpace>
    <p>
      在商品列表选择“重点／候选／普通”确定维护级别。数据更新时间只统计完整详情成功的时间，失败尝试不会把旧数据标成新数据。
    </p>
  </ElCard>
</template>

<script setup lang="ts">
import { onMounted, reactive, ref } from "vue";
import { ElMessage } from "element-plus";
import ProductsAPI, { type MaintenancePolicy } from "@/api/module_selection/products";
const emit = defineEmits<{ saved: [] }>();
const loading = ref(false),
  saving = ref(false);
const form = reactive<MaintenancePolicy>({
  revision: 0,
  enabled: false,
  category_ids: [],
  focus_hours: 24,
  candidate_hours: 168,
  ordinary_hours: 720,
  max_retries: 3,
});
const selectedCategories = ref<{ id: number; name: string }[]>([]);
const days = reactive({ focus: 1, candidate: 7, ordinary: 30 });
function apply(data: MaintenancePolicy) {
  Object.assign(form, data);
  selectedCategories.value = data.selected_categories ?? [];
  days.focus = data.focus_hours / 24;
  days.candidate = data.candidate_hours / 24;
  days.ordinary = data.ordinary_hours / 24;
}
async function load() {
  loading.value = true;
  try {
    apply((await ProductsAPI.maintenance()).data.data);
  } finally {
    loading.value = false;
  }
}
async function save() {
  if (form.enabled && !form.category_ids.length) {
    ElMessage.warning("请先勾选维护类目");
    return;
  }
  if (!(days.focus <= days.candidate && days.candidate <= days.ordinary)) {
    ElMessage.warning("重点更新间隔不能长于候选，候选不能长于普通商品");
    return;
  }
  saving.value = true;
  try {
    apply(
      (
        await ProductsAPI.saveMaintenance({
          ...form,
          focus_hours: days.focus * 24,
          candidate_hours: days.candidate * 24,
          ordinary_hours: days.ordinary * 24,
        })
      ).data.data
    );
    ElMessage.success("商品维护配置已保存");
    emit("saved");
  } finally {
    saving.value = false;
  }
}
onMounted(load);
</script>
