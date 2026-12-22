<template>
  <ElDialog
    v-model="visible"
    title="Excel 批量更新发货方式"
    width="780px"
    :close-on-click-modal="false"
  >
    <ElAlert
      title="仅更新本地发货方式，不修改快麦。两列：规格编码、发货方式（未设置／自发／代发）。最多 2000 条。"
      type="info"
      :closable="false"
    />
    <div class="import-actions">
      <ElButton @click="downloadTemplate">下载模板</ElButton>
      <input ref="fileInput" type="file" accept=".xlsx" :disabled="busy" @change="selectFile" />
    </div>
    <template v-if="preview">
      <ElAlert
        :type="preview.valid ? 'success' : 'error'"
        :closable="false"
        :title="
          preview.valid
            ? `共 ${preview.count} 条，校验通过。确认后保存。`
            : '存在错误，本批不会保存，请修改文件后重新选择。'
        "
      />
      <ElTable :data="preview.rows" max-height="360" border>
        <ElTableColumn prop="row" label="行号" width="70" />
        <ElTableColumn prop="sku_code" label="规格编码" />
        <ElTableColumn label="发货方式" width="100"
          ><template #default="{ row }">{{
            labels[row.delivery_mode as DeliveryMode]
          }}</template></ElTableColumn
        >
        <ElTableColumn prop="error" label="校验结果"
          ><template #default="{ row }">{{ row.error || "通过" }}</template></ElTableColumn
        >
      </ElTable>
    </template>
    <template #footer>
      <ElButton :disabled="busy" @click="visible = false">取消</ElButton>
      <ElButton type="primary" :loading="busy" :disabled="!preview?.valid" @click="save"
        >确认保存（仅本地）</ElButton
      >
    </template>
  </ElDialog>
</template>

<script setup lang="ts">
import { ref, watch } from "vue";
import ArchiveAPI, { type DeliveryMode, type DeliveryPreview } from "@/api/module_product/archive";

defineOptions({ name: "ProductDeliveryImportDialog", inheritAttrs: false });
const visible = defineModel<boolean>({ default: false });
const emit = defineEmits<{ saved: [] }>();
const preview = ref<DeliveryPreview>();
const busy = ref(false);
const fileInput = ref<HTMLInputElement>();
const labels: Record<DeliveryMode, string> = { unset: "未设置", self: "自发", dropship: "代发" };
watch(visible, () => {
  preview.value = undefined;
  if (fileInput.value) fileInput.value.value = "";
});

async function selectFile(event: Event) {
  preview.value = undefined;
  const file = (event.target as HTMLInputElement).files?.[0];
  if (!file) return;
  busy.value = true;
  try {
    preview.value = (await ArchiveAPI.previewDelivery(file)).data.data;
  } finally {
    busy.value = false;
  }
}
async function downloadTemplate() {
  const response = await ArchiveAPI.deliveryTemplate();
  const url = URL.createObjectURL(response.data);
  const link = document.createElement("a");
  link.href = url;
  link.download = "规格发货方式.xlsx";
  link.click();
  URL.revokeObjectURL(url);
}
async function save() {
  if (!preview.value?.valid) return;
  busy.value = true;
  try {
    await ArchiveAPI.saveDelivery(
      preview.value.rows.map(({ sku_code, delivery_mode }) => ({ sku_code, delivery_mode }))
    );
    visible.value = false;
    emit("saved");
  } catch (error) {
    preview.value = undefined;
    if (fileInput.value) fileInput.value.value = "";
    throw error;
  } finally {
    busy.value = false;
  }
}
</script>

<style scoped>
.import-actions {
  display: flex;
  gap: 12px;
  align-items: center;
  margin: 16px 0;
}
</style>
