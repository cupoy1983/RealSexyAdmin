<template>
  <ElDialog v-model="visible" title="本地采集规格采购映射" width="94vw" append-to-body>
    <ElAlert
      title="复用采集池商品及规格编码，仅保存本地；未设置不能自动采购。只可选择已有可靠 specId 的来源规格，不猜规格或用 SKU ID 替代。"
      :closable="false"
      type="info"
    />
    <ElTable :data="rows" v-loading="loading" border class="local-skus">
      <ElTableColumn prop="product_code" label="商品编码" min-width="170" />
      <ElTableColumn prop="sku_code" label="规格编码" min-width="180" />
      <ElTableColumn prop="spec_name" label="规格" min-width="130" />
      <ElTableColumn prop="delivery_mode" label="发货方式"
        ><template #default="{ row }">{{ labels[row.delivery_mode] }}</template></ElTableColumn
      >
      <ElTableColumn prop="cost_price" label="成本价（元）" />
      <ElTableColumn label="1688 目标规格" min-width="190"
        ><template #default="{ row }">{{
          row.procurement ? `${row.procurement.offer_id} / ${row.procurement.spec_id}` : "尚未绑定"
        }}</template></ElTableColumn
      >
      <ElTableColumn label="操作" width="100"
        ><template #default="{ row }"
          ><ElButton
            v-hasPerm="['module_product:archive:update']"
            link
            type="primary"
            @click="edit(row.product_id, row.sku_code)"
            >编辑</ElButton
          ></template
        ></ElTableColumn
      >
    </ElTable>
    <ElSpace class="paging"
      ><ElButton
        :disabled="page === 1"
        @click="
          page--;
          load();
        "
        >上一页</ElButton
      ><span>第 {{ page }} 页</span
      ><ElButton
        :disabled="rows.length === 0"
        @click="
          page++;
          load();
        "
        >下一页</ElButton
      ></ElSpace
    >
    <ElDialog
      v-model="editing"
      title="编辑本地规格采购设置"
      width="680px"
      append-to-body
      :close-on-click-modal="false"
    >
      <ElForm label-width="130px">
        <ElFormItem label="规格编码">{{ selected?.sku_code }}</ElFormItem>
        <ElFormItem label="发货方式"
          ><ElSelect v-model="mode"
            ><ElOption
              v-for="(label, value) in labels"
              :key="value"
              :label="label"
              :value="value" /></ElSelect
        ></ElFormItem>
        <ElFormItem label="规格成本价（元）"
          ><ElInputNumber v-model="cost" :min="0" :precision="8" :controls="false"
        /></ElFormItem>
        <ElFormItem label="1688 商品 ID"
          ><ElInput
            v-model="offerId"
            @input="
              options = [];
              targetKey = undefined;
            "
          /><ElButton :loading="targetLoading" @click="targets"
            >读取已有来源规格</ElButton
          ></ElFormItem
        >
        <ElFormItem label="采购来源规格"
          ><ElSelect
            v-model="targetKey"
            clearable
            filterable
            class="target-select"
            placeholder="选择已采集或已同步的可靠规格"
            ><ElOption
              v-for="target in options"
              :key="target.key"
              :value="target.key"
              :label="`${target.label} / ${target.spec_id}`" /></ElSelect
        ></ElFormItem>
        <ElAlert v-if="targetMessage" :title="targetMessage" type="warning" :closable="false" />
        <p>清空来源规格会解除本地采购映射；缺成本或缺映射时，订单校验会暂停。</p>
      </ElForm>
      <template #footer
        ><ElButton :disabled="saving" @click="editing = false">取消</ElButton
        ><ElButton type="primary" :loading="saving" @click="save">保存到本地</ElButton></template
      >
    </ElDialog>
  </ElDialog>
</template>
<script setup lang="ts">
import { ref, watch } from "vue";
import API, {
  type LocalProcurementRow,
  type ProcurementTarget,
} from "@/api/module_product/procurement";
const visible = defineModel<boolean>({ default: false });
const rows = ref<LocalProcurementRow[]>([]),
  page = ref(1),
  loading = ref(false),
  editing = ref(false),
  saving = ref(false),
  targetLoading = ref(false);
const selected = ref<LocalProcurementRow>();
const mode = ref<LocalProcurementRow["delivery_mode"]>("unset"),
  cost = ref<number | null>(null),
  offerId = ref(""),
  targetKey = ref<string>();
const options = ref<ProcurementTarget[]>([]),
  targetMessage = ref("");
const labels: Record<string, string> = { unset: "未设置", self: "自发", dropship: "代发" };
watch(visible, async (value) => {
  if (value) {
    page.value = 1;
    await load();
  }
});
async function load() {
  loading.value = true;
  try {
    rows.value = (await API.rows(page.value)).data.data;
  } finally {
    loading.value = false;
  }
}
async function targets() {
  options.value = [];
  targetMessage.value = "";
  targetLoading.value = true;
  try {
    options.value = (await API.targets(offerId.value)).data.data;
    if (!options.value.length)
      targetMessage.value =
        "尚无可靠 specId，请先同步快麦映射或补采集来源规格，不能只填写来源 SKU ID。";
  } finally {
    targetLoading.value = false;
  }
}
async function edit(productId: number, skuCode: string) {
  const row = rows.value.find((item) => item.product_id === productId && item.sku_code === skuCode);
  if (!row) return;
  selected.value = row;
  mode.value = row.delivery_mode;
  cost.value = row.cost_price === null ? null : Number(row.cost_price);
  offerId.value = row.procurement?.offer_id ?? row.source_id;
  targetKey.value = row.procurement?.target_key;
  editing.value = true;
  await targets();
}
async function save() {
  if (!selected.value) return;
  saving.value = true;
  try {
    await API.save({
      product_id: selected.value.product_id,
      sku_code: selected.value.sku_code,
      delivery_mode: mode.value,
      cost_price: cost.value ?? null,
      target_key: targetKey.value ?? null,
    });
    editing.value = false;
    await load();
  } finally {
    saving.value = false;
  }
}
</script>
<style scoped>
.local-skus {
  margin-top: 16px;
}

.paging {
  margin-top: 12px;
}

.target-select {
  width: 100%;
}
</style>
