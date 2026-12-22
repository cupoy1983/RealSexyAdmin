<template>
  <ElDialog
    :model-value="modelValue"
    title="1688 映射管理"
    width="96vw"
    append-to-body
    @update:model-value="emit('update:modelValue', $event)"
  >
    <div style="display: flex; gap: 8px; align-items: center; margin-bottom: 12px">
      <ElButton @click="localVisible = true">本地采集规格映射</ElButton>
      <ElInput
        v-model="filters.product_id"
        placeholder="1688 商品 ID"
        clearable
        style="width: 180px"
        @keyup.enter="search"
      />
      <ElInput
        v-model="filters.keyword"
        placeholder="商家编码、商品名称、规格"
        clearable
        style="width: 230px"
        @keyup.enter="search"
      />
      <ElSelect v-model="filters.mapped" placeholder="全部映射状态" clearable style="width: 150px"
        ><ElOption label="已映射" value="mapped" /><ElOption label="未映射" value="unmapped"
      /></ElSelect>
      <ElButton :disabled="busy" @click="search">查询</ElButton>
      <ElButton
        v-hasPerm="['module_product:archive:sync']"
        :loading="syncing"
        :disabled="writing"
        @click="sync(true)"
        >同步快麦映射</ElButton
      >
      <span
        >最近同步：{{
          state?.last_success_at ? new Date(state.last_success_at).toLocaleString() : "尚未同步"
        }}</span
      >
    </div>
    <ElAlert
      v-if="error || state?.last_error"
      :title="error || state?.last_error || ''"
      type="warning"
      :closable="false"
      style="margin-bottom: 10px"
    />
    <ElTable
      class="mapping-table"
      :data="rows"
      v-loading="loading || syncing"
      border
      max-height="65vh"
      row-key="id"
      empty-text="暂无记录，可先同步快麦映射"
    >
      <ElTableColumn header-align="center" align="center" label="平台商品地址" min-width="160"
        ><template #default="{ row }"
          ><a :href="row.source_url" target="_blank" rel="noopener noreferrer">{{
            row.product_id
          }}</a></template
        ></ElTableColumn
      >
      <ElTableColumn
        header-align="center"
        label="平台主图"
        width="84"
        class-name="mapping-image-cell"
        ><template #default="{ row }"
          ><ElImage
            v-if="row.main_image"
            :src="row.main_image"
            :preview-src-list="[row.main_image]"
            preview-teleported
            referrerpolicy="no-referrer"
            style="display: block; width: 52px; height: 52px; margin: 0 auto"
            fit="cover" /></template
      ></ElTableColumn>
      <ElTableColumn
        header-align="center"
        label="规格图片"
        width="84"
        class-name="mapping-image-cell"
        ><template #default="{ row }"
          ><ElImage
            v-if="row.spec_image"
            :src="row.spec_image"
            :preview-src-list="[row.spec_image]"
            preview-teleported
            referrerpolicy="no-referrer"
            style="display: block; width: 52px; height: 52px; margin: 0 auto"
            fit="cover" /></template
      ></ElTableColumn>
      <ElTableColumn
        header-align="center"
        prop="spec_name"
        label="平台规格名称"
        min-width="170"
        show-overflow-tooltip
      />
      <ElTableColumn
        header-align="center"
        prop="unit_price"
        label="单价"
        width="80"
        align="center"
      />
      <ElTableColumn
        header-align="center"
        prop="agreement_price"
        label="协议单价"
        width="90"
        align="center"
      />
      <ElTableColumn header-align="center" prop="merchant_code" label="商家编码" min-width="155" />
      <ElTableColumn
        header-align="center"
        prop="title"
        label="商品名称"
        min-width="180"
        show-overflow-tooltip
      />
      <ElTableColumn
        header-align="center"
        prop="properties_name"
        label="规格名称"
        min-width="140"
        show-overflow-tooltip
      />
      <ElTableColumn header-align="center" label="映射状态" width="110" align="center"
        ><template #default="{ row }"
          ><ElTag
            :type="row.pending ? 'warning' : row.mapped ? 'success' : 'info'"
            :title="row.pending ? '结果待确认，请同步' : ''"
            >{{ row.pending ? "待确认" : row.mapped ? "已映射" : "未映射" }}</ElTag
          >
          <div v-if="row.target_count > 1" style="color: var(--el-color-warning)">
            同来源关联 {{ row.target_count }} 个 ERP 商品
          </div></template
        ></ElTableColumn
      >
      <ElTableColumn header-align="center" label="操作" width="160" fixed="right"
        ><template #default="{ row }"
          ><div style="display: inline-flex; align-items: center; white-space: nowrap">
            <ElButton
              v-hasPerm="['module_product:archive:update']"
              link
              type="primary"
              :disabled="busy || row.pending"
              @click="openAdd(row.id)"
              >{{ row.mapped ? "更换目标" : "映射" }}</ElButton
            ><ElButton
              v-if="row.mapped"
              v-hasPerm="['module_product:archive:update']"
              link
              type="danger"
              :disabled="busy || row.pending"
              @click="unbind(row.id)"
              >解绑</ElButton
            >
          </div></template
        ></ElTableColumn
      >
    </ElTable>
    <ElPagination
      v-model:current-page="pageNo"
      :page-size="20"
      :total="total"
      layout="total, prev, pager, next"
      style="margin-top: 12px"
      @current-change="load"
    />
    <template #footer><ElButton @click="emit('update:modelValue', false)">关闭</ElButton></template>
    <LocalProcurementDialog v-model="localVisible" />
    <ElDialog
      v-model="addVisible"
      :title="selected?.mapped ? '更换映射目标' : '添加映射'"
      width="600px"
      append-to-body
      :close-on-click-modal="false"
    >
      <p>1688 商品 {{ selected?.product_id }} · {{ selected?.spec_name }}</p>
      <ElAlert
        v-if="selected?.mapped"
        :title="`当前目标：${selected.merchant_code}。确认更换后将直接覆盖原映射。`"
        type="warning"
        :closable="false"
      />
      <ElSelect
        v-model="skuCode"
        filterable
        remote
        :remote-method="targets"
        :loading="targetLoading"
        placeholder="搜索本地规格商家编码或商品名称"
        no-data-text="暂无未映射的可用目标"
        style="width: 100%; margin-top: 16px"
        ><ElOption
          v-for="target in options"
          :key="target.code"
          :value="target.code"
          :label="target.label"
      /></ElSelect>
      <template #footer
        ><ElButton :disabled="writing" @click="addVisible = false">取消</ElButton
        ><ElButton type="primary" :loading="writing" :disabled="!skuCode" @click="add"
          >保存到快麦</ElButton
        ></template
      >
    </ElDialog>
  </ElDialog>
</template>
<script setup lang="ts">
import { computed, ref, watch } from "vue";
import LocalProcurementDialog from "./components/LocalProcurementDialog.vue";
const localVisible = ref(false);
import { ElMessage, ElMessageBox } from "element-plus";
import MappingAPI, { type MappingRow, type MappingStatus } from "@/api/module_product/mapping";
const props = defineProps<{ modelValue: boolean }>();
const emit = defineEmits<{ "update:modelValue": [value: boolean] }>();
const rows = ref<MappingRow[]>([]);
const state = ref<MappingStatus>();
const filters = ref({ product_id: "", keyword: "", mapped: "" });
const pageNo = ref(1);
const total = ref(0);
const loading = ref(false);
const syncing = ref(false);
const writing = ref(false);
const busy = computed(() => loading.value || syncing.value || writing.value);
const error = ref("");
const addVisible = ref(false);
const selected = ref<MappingRow>();
const skuCode = ref("");
const options = ref<{ code: string; label: string }[]>([]);
const targetLoading = ref(false);
let targetGeneration = 0;
let loadGeneration = 0;
async function load() {
  const generation = ++loadGeneration;
  loading.value = true;
  try {
    const result = await MappingAPI.list({
      ...filters.value,
      page_no: pageNo.value,
      page_size: 20,
    });
    if (generation === loadGeneration) {
      rows.value = result.data.data.items;
      total.value = result.data.data.total;
    }
  } catch {
    if (generation === loadGeneration) error.value = "读取映射失败，请重试。";
  } finally {
    if (generation === loadGeneration) loading.value = false;
  }
}
async function search() {
  pageNo.value = 1;
  await load();
}
async function sync(force: boolean) {
  syncing.value = true;
  error.value = "";
  try {
    state.value = (await MappingAPI.sync(force)).data.data;
  } catch {
    error.value = "同步未完成，保留上次完整数据；请检查快麦授权或网络后重试。";
  } finally {
    syncing.value = false;
    await load();
  }
}
async function targets(keyword: string) {
  const generation = ++targetGeneration;
  targetLoading.value = true;
  try {
    const result = await MappingAPI.targets(keyword);
    if (generation === targetGeneration) options.value = result.data.data;
  } catch {
    if (generation === targetGeneration) options.value = [];
  } finally {
    if (generation === targetGeneration) targetLoading.value = false;
  }
}
function openAdd(id: string) {
  const row = rows.value.find((entry) => entry.id === id);
  if (!row) return;
  selected.value = row;
  skuCode.value = "";
  options.value = [];
  addVisible.value = true;
  void targets("");
}
async function add() {
  if (!selected.value || !skuCode.value || writing.value) return;
  writing.value = true;
  try {
    const row = selected.value;
    const targetCode = skuCode.value;
    if (row.mapped) {
      try {
        await ElMessageBox.confirm(
          `将 1688 商品 ${row.product_id}「${row.spec_name}」的目标从 ${row.merchant_code} 更换为 ${targetCode}？确认后将覆盖原映射。`,
          "确认更换映射目标",
          { type: "warning", confirmButtonText: "确认更换", cancelButtonText: "取消" }
        );
      } catch {
        return;
      }
    }
    const result = await MappingAPI.bind(row.id, targetCode, row.mapped, row.merchant_code);
    ElMessage.success(result.data.data.message);
    addVisible.value = false;
  } catch {
    /* 请求层展示业务错误。 */
  } finally {
    writing.value = false;
    await load();
  }
}
async function unbind(id: string) {
  const row = rows.value.find((entry) => entry.id === id);
  if (!row) return;
  try {
    await ElMessageBox.confirm(
      `解除 ${row.product_id}「${row.spec_name}」与 ${row.merchant_code} 的映射？`,
      "解绑映射",
      { type: "warning" }
    );
  } catch {
    return;
  }
  writing.value = true;
  try {
    const result = await MappingAPI.unbind(row.id);
    ElMessage.success(result.data.data.message);
  } catch {
    /* 请求层展示业务错误。 */
  } finally {
    writing.value = false;
    await load();
  }
}
watch(
  () => props.modelValue,
  async (visible) => {
    if (!visible) {
      loadGeneration += 1;
      loading.value = false;
      addVisible.value = false;
      return;
    }
    error.value = "";
    try {
      state.value = (await MappingAPI.status()).data.data;
      await load();
    } catch {
      error.value = "读取同步状态失败，请重试。";
    }
  }
);
</script>

<style scoped>
.mapping-table :deep(.el-table__body td.el-table__cell) {
  padding: 4px 0 !important;
}

.mapping-table :deep(.mapping-image-cell .cell) {
  padding-right: 6px;
  padding-left: 6px;
}
</style>
