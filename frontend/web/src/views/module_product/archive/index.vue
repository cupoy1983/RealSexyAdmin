<!-- 商品档案：左商品分类树（来自快麦）+ 右商品表（手动按根同步，编辑/停用写回快麦） -->
<template>
  <div class="fa-full-height" style="display: flex; flex-direction: row; gap: 12px">
    <ElCard class="fa-table-card" style="width: 280px; flex: 0 0 280px; min-height: 0">
      <template #header>
        <div style="display: flex; align-items: center; justify-content: space-between">
          <span>商品类目</span>
          <ElButton
            v-hasPerm="['module_product:archive:sync']"
            size="small"
            type="primary"
            plain
            :loading="syncLoading"
            @click="handleSync"
          >
            同步
          </ElButton>
        </div>
      </template>

      <ElSelect
        v-model="selectedRootCid"
        placeholder="请选择根类目"
        clearable
        style="flex: 0 0 auto; width: 100%; margin-bottom: 8px"
      >
        <ElOption
          v-for="root in rootCats"
          :key="root.cid"
          :label="root.name"
          :value="root.cid ?? 0"
        />
      </ElSelect>

      <div style="flex: 1; min-height: 0; overflow-y: auto">
      <ElTree
        :data="catTree"
        node-key="cid"
        :props="{ label: 'name', children: 'children' }"
        :expand-on-click-node="true"
        :default-expanded-keys="expandedRoots"
        :current-node-key="selectedCatCid"
        highlight-current
        empty-text="尚未同步类目，请先选择根类目并点击同步"
        @node-click="handleCatClick"
      >
          <template #default="{ data }">
            <span class="tree-node">
              <span>{{ data.name }}</span>
              <ElTag v-if="data.is_inferred" size="small" type="info" class="ml-1">补链</ElTag>
            </span>
          </template>
        </ElTree>
      </div>
    </ElCard>

    <ElCard class="fa-table-card" style="flex: 1; min-width: 0; min-height: 0">
      <div style="display: flex; align-items: center; gap: 8px; margin-bottom: 12px">
        <ElInput
          v-model="searchForm.title"
          placeholder="商品名称"
          clearable
          style="width: 180px"
          @keyup.enter="handleSearch"
        />
        <ElInput
          v-model="searchForm.outer_id"
          placeholder="商家编码"
          clearable
          style="width: 180px"
          @keyup.enter="handleSearch"
        />
        <ElButton @click="handleSearch">查询</ElButton>
        <ElButton @click="handleReset">重置</ElButton>
        <ElButton :loading="loading" @click="loadData">刷新</ElButton>
        <ElTag v-if="selectedCatCid" closable type="info" @close="clearCatFilter">
          类目：{{ selectedCatName }}（点标签×清除）
        </ElTag>

        <div style="margin-left: auto; display: flex; align-items: center; gap: 8px">
          <ElTooltip content="主商家编码前缀与自增规则尚未给出（ADR-0046 决策 7），本期不实现新增；请在快麦 ERP 新建后同步">
            <span>
              <ElButton v-hasPerm="['module_product:archive:create']" type="primary" disabled>新增</ElButton>
            </span>
          </ElTooltip>
        </div>
      </div>

      <div style="flex: 1; min-height: 0; display: flex">
        <ElTable :data="data" v-loading="loading" border stripe height="100%" row-key="id">
        <ElTableColumn type="expand">
          <template #default="{ row }">
            <div style="padding: 4px 24px; background: var(--el-fill-color-lighter)">
              <div style="font-size: 13px; margin-bottom: 6px; color: var(--el-text-color-secondary)">
                规格明细（共 {{ row.skus?.length ?? 0 }} 项）
              </div>
              <ElTable :data="row.skus ?? []" size="small" border>
                <ElTableColumn prop="sku_outer_id" label="规格商家编码" min-width="150" />
                <ElTableColumn prop="properties_name" label="规格名" min-width="120" />
                <ElTableColumn prop="price_output" label="销售价" width="100" />
                <ElTableColumn prop="purchase_price" label="成本价" width="100" />
                <ElTableColumn prop="active_status" label="状态" width="80">
                  <template #default="{ row: sku }">{{ sku.active_status ? '启用' : '停用' }}</template>
                </ElTableColumn>
                <ElTableColumn prop="sku_pic_path" label="规格图" min-width="160" show-overflow-tooltip />
              </ElTable>
            </div>
          </template>
        </ElTableColumn>
        <ElTableColumn prop="outer_id" label="商家编码" min-width="150" show-overflow-tooltip />
        <ElTableColumn prop="title" label="商品名称" min-width="180" show-overflow-tooltip />
        <ElTableColumn prop="price_output" label="销售价" width="100" />
        <ElTableColumn prop="purchase_price" label="成本价" width="100" />
        <ElTableColumn prop="pub_state" label="写回状态" width="100">
          <template #default="{ row }">
            <ElTag :type="stateTagType(row.pub_state)" size="small">{{ stateLabel(row.pub_state) }}</ElTag>
          </template>
        </ElTableColumn>
        <ElTableColumn prop="root_cid" label="根类目" width="100" />
        <ElTableColumn prop="last_writeback_at" label="最近写回" width="168" show-overflow-tooltip />
        <ElTableColumn label="操作" width="140" fixed="right" align="center">
          <template #default="{ row }">
            <div style="display: flex; align-items: center; justify-content: center; gap: 10px">
              <ElButton
                v-hasPerm="['module_product:archive:update']"
                link
                type="primary"
                @click="handleEdit(row)"
              >
                编辑
              </ElButton>
              <ElButton
                v-hasPerm="['module_product:archive:delete']"
                link
                type="danger"
                @click="handleDelete(row)"
              >
                删除
              </ElButton>
            </div>
          </template>
        </ElTableColumn>
        </ElTable>
      </div>

      <div style="flex: 0 0 auto">
        <FaPagination
          v-model:page="query.page_no"
          v-model:limit="query.page_size"
          :total="total"
          @pagination="loadData"
        />
      </div>
    </ElCard>

    <ElDialog v-model="editVisible" title="编辑商品" width="680px" :close-on-click-modal="false">
      <ElForm :model="editForm" label-width="100px">
        <ElFormItem label="商品名称">
          <ElInput v-model="editForm.title" maxlength="128" />
        </ElFormItem>
        <ElFormItem label="销售价">
          <ElInputNumber v-model="editForm.price_output" :min="0" :precision="2" />
        </ElFormItem>
        <ElFormItem label="成本价">
          <ElInputNumber v-model="editForm.purchase_price" :min="0" :precision="2" />
        </ElFormItem>
        <ElFormItem label="主图">
          <ElInput v-model="editForm.pic_path" />
        </ElFormItem>
        <ElDivider content-position="left">规格（写回时必须整体提交）</ElDivider>
        <div v-for="sku in editForm.skus" :key="sku.id" class="sku-row">
          <span class="sku-code">{{ skuCode(sku.id) }}</span>
          <ElInputNumber v-model="sku.price_output" :min="0" :precision="2" controls-position="right" />
          <ElInputNumber v-model="sku.purchase_price" :min="0" :precision="2" controls-position="right" />
          <ElInput v-model="sku.sku_pic_path" placeholder="规格图URL" />
        </div>
      </ElForm>
      <template #footer>
        <ElButton @click="editVisible = false">取消</ElButton>
        <ElButton type="primary" :loading="submitLoading" @click="submitEdit">保存并写回快麦</ElButton>
      </template>
    </ElDialog>
  </div>
</template>

<script setup lang="ts">
import ArchiveAPI, {
  type ArchiveItem,
  type ArchiveQuery,
  type ArchiveUpdateForm,
  type RootCat,
  type SellerCatNode,
} from "@/api/module_product/archive";
import { ElMessage, ElMessageBox } from "element-plus";

defineOptions({
  name: "ProductArchive",
  inheritAttrs: false,
});

const rootCats = ref<RootCat[]>([]);
const catTree = ref<SellerCatNode[]>([]);
const selectedRootCid = ref<number | undefined>(undefined);
const expandedRoots = ref<number[]>([]);
const syncLoading = ref(false);
const selectedCatCid = ref<number | undefined>(undefined);
const selectedCatName = ref<string>("");

const data = ref<ArchiveItem[]>([]);
const total = ref(0);
const loading = ref(false);
const query = reactive<ArchiveQuery>({ page_no: 1, page_size: 10 });
const searchForm = reactive({ title: "" as string | undefined, outer_id: "" as string | undefined });

const editVisible = ref(false);
const submitLoading = ref(false);
const editForm = ref<ArchiveUpdateForm>({});
const editingId = ref<number | undefined>(undefined);
const skuCodeMap = ref<Record<number, string>>({});

function stateLabel(state?: string): string {
  const map: Record<string, string> = {
    idle: "空闲",
    pending: "待提交",
    committed: "已提交",
    success: "成功",
    failed: "失败",
  };
  return map[state ?? ""] ?? state ?? "—";
}

function stateTagType(state?: string): "info" | "warning" | "success" | "danger" {
  if (state === "failed") return "danger";
  if (state === "success") return "success";
  if (state === "pending" || state === "committed") return "warning";
  return "info";
}

async function loadRootCats() {
  try {
    const res = await ArchiveAPI.listRemoteRootCats();
    rootCats.value = res.data.data ?? [];
    if (!rootCats.value.length) {
      ElMessage.warning("快麦未返回可同步的一级根类目");
    }
  } catch {
    rootCats.value = [];
    ElMessage.error("拉取快麦一级类目失败，请稍后重试");
  }
}

async function loadTree() {
  const res = await ArchiveAPI.listCatTree();
  catTree.value = res.data.data ?? [];
  expandedRoots.value = catTree.value.map((n) => n.cid ?? 0).filter((v) => v !== 0);
}

async function loadData() {
  loading.value = true;
  try {
    const res = await ArchiveAPI.listItems({
      ...query,
      title: searchForm.title || undefined,
      outer_id: searchForm.outer_id || undefined,
      seller_cat_cid: selectedCatCid.value,
    });
    data.value = res.data.data?.items ?? [];
    total.value = res.data.data?.total ?? 0;
  } finally {
    loading.value = false;
  }
}

// 点左侧类目：右侧只显示该类目下商品（关联表挂了整条路径，点父类目含子类目商品）
function handleCatClick(data: SellerCatNode) {
  if (!data.cid) return;
  selectedCatCid.value = data.cid;
  selectedCatName.value = data.name ?? "";
  query.page_no = 1;
  void loadData();
}

function clearCatFilter() {
  selectedCatCid.value = undefined;
  selectedCatName.value = "";
  query.page_no = 1;
  void loadData();
}

function handleSearch() {
  query.page_no = 1;
  void loadData();
}

function handleReset() {
  searchForm.title = undefined;
  searchForm.outer_id = undefined;
  clearCatFilter();
}

async function handleSync() {
  if (!selectedRootCid.value) {
    ElMessage.warning("请先选择要同步的根类目");
    return;
  }
  syncLoading.value = true;
  try {
    const res = await ArchiveAPI.manualSync(selectedRootCid.value);
    ElMessage.success(`同步完成：${res.data.data?.item_count ?? 0} 个商品`);
    // 同步重建了本地副本：清除旧类目筛选、回到第 1 页，确保立刻看到新数据。
    selectedCatCid.value = undefined;
    selectedCatName.value = "";
    query.page_no = 1;
    await Promise.all([loadRootCats(), loadTree(), loadData()]);
  } finally {
    syncLoading.value = false;
  }
}

function handleEdit(row: ArchiveItem) {
  if (!row.id) return;
  editingId.value = row.id;
  skuCodeMap.value = {};
  const skus = (row.skus ?? []).filter((s) => s.id != null).map((s) => {
    skuCodeMap.value[s.id!] = s.sku_outer_id ?? "";
    return {
      id: s.id!,
      price_output: s.price_output,
      purchase_price: s.purchase_price,
      sku_pic_path: s.sku_pic_path,
    };
  });
  editForm.value = {
    title: row.title,
    price_output: row.price_output,
    purchase_price: row.purchase_price,
    pic_path: row.pic_path ?? undefined,
    extend_pics: row.extend_pics ?? [],
    skus,
  };
  editVisible.value = true;
}

function skuCode(id: number): string {
  return skuCodeMap.value[id] ?? `#${id}`;
}

async function submitEdit() {
  const id = editingId.value;
  if (!id) return;
  submitLoading.value = true;
  try {
    await ArchiveAPI.updateItem(id, editForm.value);
    editVisible.value = false;
    await loadData();
  } finally {
    submitLoading.value = false;
  }
}

async function handleDelete(row: ArchiveItem) {
  if (!row.id) return;
  await ElMessageBox.confirm(
    "快麦无删除接口，本操作将停用该商品，且会影响下面所有规格的状态。确认继续？",
    "停用确认",
    { type: "warning", confirmButtonText: "确认停用", cancelButtonText: "取消" },
  );
  await ArchiveAPI.deactivateItem(row.id);
  await loadData();
}

onMounted(async () => {
  await Promise.all([loadRootCats(), loadTree(), loadData()]);
});
</script>

<style scoped>
.tree-node {
  display: flex;
  align-items: center;
}
.sku-row {
  display: grid;
  grid-template-columns: 140px 130px 130px 1fr;
  gap: 8px;
  align-items: center;
  margin-bottom: 8px;
}
.sku-code {
  font-size: 12px;
  word-break: break-all;
}
</style>
