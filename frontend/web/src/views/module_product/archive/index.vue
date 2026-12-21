<!-- 商品档案：左商品分类树（来自快麦）+ 右商品表（手动按根同步，编辑/停用/新增写回快麦） -->
<template>
  <div class="fa-full-height" style="display: flex; flex-direction: row; gap: 12px">
    <ElCard class="fa-table-card" style="flex: 0 0 280px; width: 280px; min-height: 0">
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
              <ElTag
                v-if="data.is_leaf && data.code_prefix"
                size="small"
                type="success"
                style="margin-left: 4px"
              >
                {{ data.code_prefix }}
              </ElTag>
              <ElButton
                v-if="data.is_leaf && !data.is_inferred"
                v-hasPerm="['module_product:archive:update']"
                link
                type="primary"
                size="small"
                style="margin-left: 4px"
                @click.stop="openPrefixDialog(data)"
              >
                前缀
              </ElButton>
            </span>
          </template>
        </ElTree>
      </div>
    </ElCard>

    <ElCard class="fa-table-card" style="flex: 1; min-width: 0; min-height: 0">
      <div style="display: flex; gap: 8px; align-items: center; margin-bottom: 12px">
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

        <div style="display: flex; gap: 8px; align-items: center; margin-left: auto">
          <ElButton
            v-hasPerm="['module_product:archive:update']"
            @click="deliveryImportVisible = true"
            >Excel 更新发货方式</ElButton
          >
          <ElButton v-hasPerm="['module_product:capture:session']" @click="captureVisible = true">
            1688 采集
          </ElButton>
          <ElButton v-hasPerm="['module_product:mapping:query']" @click="mappingVisible = true"
            >1688 映射</ElButton
          >
          <ElButton
            v-hasPerm="['module_product:dianxiaomi:claim']"
            @click="dianxiaomiWorkflowVisible = true"
          >
            店小秘采集池
          </ElButton>
          <ElButton
            v-hasPerm="['module_product:archive:create']"
            type="primary"
            @click="openCreateDialog"
          >
            新增
          </ElButton>
        </div>
      </div>

      <div style="display: flex; flex: 1; min-height: 0">
        <ElTable
          ref="tableRef"
          :data="data"
          v-loading="loading"
          border
          stripe
          height="100%"
          row-key="id"
          @row-click="handleRowClick"
        >
          <ElTableColumn type="expand">
            <template #default="{ row }">
              <div style="padding: 4px 24px; background: var(--el-fill-color-lighter)">
                <div
                  style="margin-bottom: 6px; font-size: 13px; color: var(--el-text-color-secondary)"
                >
                  规格明细（共 {{ row.skus?.length ?? 0 }} 项）
                </div>
                <ElTable :data="row.skus ?? []" size="small" border>
                  <ElTableColumn label="规格图" width="90">
                    <template #default="{ row: sku }">
                      <ElImage
                        v-if="hasArchiveImage(sku.sku_pic_path)"
                        :src="sku.sku_pic_path"
                        referrerpolicy="no-referrer"
                        fit="cover"
                        style="width: 56px; height: 56px; cursor: zoom-in; border-radius: 4px"
                        @click.stop="openSkuPic(sku.sku_pic_path)"
                      />
                      <span v-else style="color: var(--el-text-color-secondary)">—</span>
                    </template>
                  </ElTableColumn>
                  <ElTableColumn prop="sku_outer_id" label="规格商家编码" min-width="150" />
                  <ElTableColumn prop="properties_name" label="规格名" min-width="120" />
                  <ElTableColumn label="发货方式" width="100"
                    ><template #default="{ row: sku }">{{
                      deliveryLabels[sku.delivery_mode as DeliveryMode] ?? "未设置"
                    }}</template></ElTableColumn
                  >
                  <ElTableColumn prop="purchase_price" label="成本价" width="100" />
                  <ElTableColumn prop="active_status" label="状态" width="80">
                    <template #default="{ row: sku }">{{
                      sku.active_status ? "启用" : "停用"
                    }}</template>
                  </ElTableColumn>
                </ElTable>
              </div>
            </template>
          </ElTableColumn>
          <ElTableColumn label="主图" width="80" align="center">
            <template #default="{ row }">
              <ElImage
                v-if="hasArchiveImage(row.pic_path)"
                :src="row.pic_path"
                referrerpolicy="no-referrer"
                fit="contain"
                style="width: 48px; height: 48px; vertical-align: middle; cursor: zoom-in"
                @click.stop="openSkuPic(row.pic_path, '商品主图')"
              />
              <span v-else style="color: var(--el-text-color-secondary)">无主图</span>
            </template>
          </ElTableColumn>
          <ElTableColumn prop="outer_id" label="商家编码" min-width="150" show-overflow-tooltip />
          <ElTableColumn prop="title" label="商品名称" min-width="180" show-overflow-tooltip />
          <ElTableColumn label="档案来源" width="114">
            <template #default="{ row }">
              {{ row.archive_origin === "dropship" ? "代发建档" : row.archive_origin === "kuaimai" ? "快麦同步" : row.archive_origin === "manual" ? "手工建档" : "—" }}
            </template>
          </ElTableColumn>
          <ElTableColumn prop="purchase_price" label="成本价" width="100" />
          <ElTableColumn label="操作" width="160" fixed="right" align="center">
            <template #default="{ row }">
              <div style="display: flex; gap: 10px; align-items: center; justify-content: center">
                <ElButton
                  v-hasPerm="['module_product:archive:update']"
                  link
                  type="primary"
                  @click.stop="handleEdit(row)"
                >
                  编辑
                </ElButton>
                <ElButton
                  v-hasPerm="['module_product:archive:delete']"
                  link
                  type="danger"
                  @click.stop="handleDelete(row)"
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

    <ElDialog
      v-model="editVisible"
      title="编辑商品"
      width="min(96vw, 960px)"
      :close-on-click-modal="false"
      :close-on-press-escape="!submitLoading"
      :show-close="!submitLoading"
    >
      <ElAlert
        v-if="realLeafCount > 1"
        type="warning"
        :closable="false"
        show-icon
        title="该商品在快麦挂了多个末级类目，请到快麦 ERP 手动调整到唯一目录后再同步"
        style="margin-bottom: 12px"
      />
      <ElForm :model="editForm" label-width="100px" :disabled="submitLoading">
        <ElFormItem label="商品名称">
          <ElInput v-model="editForm.title" maxlength="128" />
        </ElFormItem>
        <ElFormItem label="成本价">
          <ElInputNumber v-model="editForm.purchase_price" :min="0" :precision="2" />
        </ElFormItem>
        <ElFormItem label="重量(Kg)">
          <ElInputNumber
            v-model="editForm.weight"
            :min="0"
            :precision="3"
            placeholder="可留空，如 0.05"
          />
        </ElFormItem>
        <ElFormItem label="保质期(天)">
          <ElInputNumber
            v-model="editForm.period_cast"
            :min="0"
            :precision="0"
            placeholder="可留空"
          />
        </ElFormItem>
        <ElDivider content-position="left">规格</ElDivider>
        <ElAlert
          title="发货方式仅保存本地；名称、成本等其他改动仍写回快麦。未设置的规格不会自动采购。"
          type="info"
          :closable="false"
        />
        <div v-if="editSkus.length" class="sku-edit-toolbar">
          <ElButton :disabled="submitLoading" @click="addEditSku">新增规格</ElButton>
        </div>
        <div v-for="sku in editSkus" :key="sku.key" class="sku-row">
          <span class="sku-code">{{ sku.code || "同步时自动编号" }}</span>
          <ElSelect v-if="sku.id !== undefined" v-model="deliveryModes[sku.id]" :disabled="!sku.code || submitLoading" style="min-width: 110px" aria-label="发货方式">
            <ElOption
              v-for="(label, value) in deliveryLabels"
              :key="value"
              :label="label"
              :value="value"
            />
          </ElSelect>
          <ElInput v-model="sku.properties_name" placeholder="规格名" />
          <ElInputNumber
            v-model="sku.purchase_price"
            :min="0"
            :precision="2"
            controls-position="right"
            placeholder="成本价"
          />
          <ElInputNumber
            v-model="sku.weight"
            :min="0"
            :precision="3"
            controls-position="right"
            placeholder="重量Kg"
          />
          <div class="sku-image-editor">
            <ElImage
              v-if="hasArchiveImage(sku.imageUrl || sku.previousImage)"
              class="sku-edit-thumb"
              :src="sku.imageUrl || sku.previousImage"
              referrerpolicy="no-referrer"
              fit="contain"
              @click="openSkuPic(sku.imageUrl || sku.previousImage)"
            />
            <span v-else class="sku-edit-thumb sku-edit-empty">无图</span>
            <div class="sku-image-controls">
              <ElInput v-model="sku.imageUrl" placeholder="粘贴 HTTPS 图片链接" />
              <ElUpload
                :show-file-list="false"
                accept=".jpg,.jpeg,.png,.webp"
                :http-request="(options) => uploadEditSkuImage(sku, options.file)"
                :disabled="sku.uploading || submitLoading"
              >
                <ElButton link type="primary" :loading="sku.uploading">上传图片</ElButton>
              </ElUpload>
            </div>
          </div>
          <ElButton v-if="sku.id === undefined" link type="danger" :disabled="sku.uploading || submitLoading"
            @click="editSkus = editSkus.filter((row) => row.key !== sku.key)">移除</ElButton>
        </div>
      </ElForm>
      <template #footer>
        <ElButton :disabled="submitLoading" @click="editVisible = false">取消</ElButton>
        <ElButton type="primary" :loading="submitLoading" :disabled="editSkus.some((sku) => sku.uploading)" @click="submitEdit"
          >同步</ElButton
        >
      </template>
    </ElDialog>

    <ElDialog
      v-model="prefixVisible"
      title="设置商家编码前缀"
      width="440px"
      :close-on-click-modal="false"
    >
      <ElForm label-width="100px">
        <ElFormItem label="末级类目">
          <span>{{ prefixCatName }}</span>
        </ElFormItem>
        <ElFormItem label="编码前缀">
          <ElInput v-model="prefixForm.code_prefix" maxlength="32" placeholder="如 SM-ZCS" />
        </ElFormItem>
      </ElForm>
      <div class="hint">
        新建商品时主商家编码 = 前缀 + 3 位序号（001 起，取库里该前缀已用最大 +1）， 规格编码 =
        主编码 + 两位序号（如 SM-ZCS001-01）。前缀默认由系统按该末级类目下存量商品编码自动推断，
        留空可清空（同步后会自动补回）；无存量商品或多前缀冲突的类目需手工设置。
      </div>
      <template #footer>
        <ElButton @click="prefixVisible = false">取消</ElButton>
        <ElButton type="primary" :loading="prefixLoading" @click="submitPrefix">保存</ElButton>
      </template>
    </ElDialog>

    <ElDialog
      v-model="createVisible"
      title="新增商品（发布到快麦 ERP）"
      width="720px"
      :close-on-click-modal="false"
    >
      <ElForm :model="createForm" label-width="110px">
        <ElFormItem label="末级类目" required>
          <ElSelect
            v-model="createForm.seller_cat_cid"
            filterable
            placeholder="请选择末级类目"
            style="width: 100%"
          >
            <ElOption
              v-for="cat in leafCats"
              :key="cat.cid"
              :label="`${cat.path}（前缀：${cat.code_prefix || '未配置'}）`"
              :value="cat.cid"
            />
          </ElSelect>
        </ElFormItem>
        <ElFormItem label="商品名称" required>
          <ElInput
            v-model="createForm.title"
            maxlength="128"
            placeholder="手工填写，将作为快麦商品名称"
          />
        </ElFormItem>
        <ElFormItem label="成本价">
          <ElInputNumber
            v-model="createForm.purchase_price"
            :min="0"
            :precision="2"
            placeholder="可留空"
          />
        </ElFormItem>
        <ElFormItem label="重量(Kg)">
          <ElInputNumber
            v-model="createForm.weight"
            :min="0"
            :precision="3"
            placeholder="可留空，如 0.05"
          />
        </ElFormItem>
        <ElFormItem label="保质期(天)">
          <ElInputNumber
            v-model="createForm.period_cast"
            :min="0"
            :precision="0"
            placeholder="可留空"
          />
        </ElFormItem>
        <ElDivider content-position="left">规格（至少一条）</ElDivider>
        <div class="hint" style="margin-bottom: 10px">
          主商家编码与规格编码由系统按所选末级类目的前缀自动生成（规格编码形如 SM-ZCS001-01）。
          规格名必填，成本价与重量可选、可留空。确定后直接发布到快麦并写入本地副本。
        </div>
        <div v-for="(sku, index) in createForm.skus" :key="index" class="create-sku-row">
          <ElTag size="small" type="info">-{{ skuSuffix(index) }}</ElTag>
          <ElInput v-model="sku.properties_name" maxlength="256" placeholder="规格名（必填）" />
          <ElInputNumber
            v-model="sku.purchase_price"
            :min="0"
            :precision="2"
            controls-position="right"
            placeholder="成本价"
          />
          <ElInputNumber
            v-model="sku.weight"
            :min="0"
            :precision="3"
            controls-position="right"
            placeholder="重量Kg"
          />
          <ElButton
            link
            type="danger"
            :disabled="createForm.skus.length <= 1"
            @click="removeSku(index)"
          >
            移除
          </ElButton>
        </div>
        <ElButton size="small" @click="addSku">+ 添加规格</ElButton>
      </ElForm>
      <template #footer>
        <ElButton @click="createVisible = false">取消</ElButton>
        <ElButton type="primary" :loading="createLoading" @click="submitCreate"
          >确定并发布到快麦</ElButton
        >
      </template>
    </ElDialog>

    <!-- 平台采集会话：登录按钮 / 状态提示 / 检查流程（ADR-0046 决策 14） -->
    <MappingDialog v-model="mappingVisible" />
    <DianxiaomiWorkflowDialog v-model="dianxiaomiWorkflowVisible" />
    <DeliveryImportDialog v-model="deliveryImportVisible" @saved="loadData" />
    <CaptureSessionDialog
      v-model="captureVisible"
      :leaf-cats="leafCats"
      @published="handleCapturePublished"
    />

    <!-- 规格图预览：ElDialog 默认 teleport 到 body，带关闭按钮、点遮罩可关，不受表格层叠影响 -->
    <ElDialog
      v-model="picVisible"
      :title="picTitle"
      width="min(90vw, 900px)"
      top="6vh"
      align-center
      append-to-body
    >
      <div style="display: flex; align-items: center; justify-content: center; min-height: 200px">
        <ElImage
          :src="picUrl"
          referrerpolicy="no-referrer"
          fit="contain"
          style="max-width: 100%; max-height: 78vh"
        />
      </div>
    </ElDialog>
  </div>
</template>

<script setup lang="ts">
import DeliveryImportDialog from "./components/DeliveryImportDialog.vue";
import ArchiveAPI, {
  type ArchiveItem,
  type ArchiveQuery,
  type ArchiveSku,
  type ArchiveUpdateForm,
  type ItemCreateForm,
  type RootCat,
  type SellerCatNode,
  type SkuCreateItem,
  type SkuPatch,
  type DeliveryMode,
} from "@/api/module_product/archive";
import { ElMessage, ElMessageBox, type TableInstance } from "element-plus";
import CaptureSessionDialog from "./CaptureSessionDialog.vue";
import MappingDialog from "./MappingDialog.vue";
import DianxiaomiWorkflowDialog from "./DianxiaomiWorkflowDialog.vue";

const mappingVisible = ref(false);
const dianxiaomiWorkflowVisible = ref(false);
const deliveryImportVisible = ref(false);
const deliveryLabels: Record<DeliveryMode, string> = {
  unset: "未设置",
  self: "自发",
  dropship: "代发",
};
const deliveryModes = ref<Record<number, DeliveryMode>>({});
let originalDelivery: Record<number, DeliveryMode> = {};

defineOptions({
  name: "ProductArchive",
  inheritAttrs: false,
});

interface LeafCat {
  cid: number;
  path: string;
  code_prefix: string;
}

const rootCats = ref<RootCat[]>([]);
const catTree = ref<SellerCatNode[]>([]);
const selectedRootCid = ref<number | undefined>(undefined);
const expandedRoots = ref<number[]>([]);
const syncLoading = ref(false);
const selectedCatCid = ref<number | undefined>(undefined);
const selectedCatName = ref<string>("");

const tableRef = ref<TableInstance>();
const picVisible = ref(false);
const picUrl = ref("");
const picTitle = ref("");
const data = ref<ArchiveItem[]>([]);
const total = ref(0);
const loading = ref(false);
const query = reactive<ArchiveQuery>({ page_no: 1, page_size: 10 });
const searchForm = reactive({
  title: "" as string | undefined,
  outer_id: "" as string | undefined,
});

const editVisible = ref(false);
const submitLoading = ref(false);
const editForm = ref<ArchiveUpdateForm>({});
const editingId = ref<number | undefined>(undefined);
const editingCatPaths = ref<string[]>([]);
// 真末级类目数（商品A24）：快麦把一条路径的根/父/叶逐级返回，不能按路径条数判断多目录。
const realLeafCount = ref(0);
interface EditSkuRow {
  id?: number;
  key: number;
  code?: string;
  properties_name?: string;
  purchase_price?: number;
  weight?: number;
  previousImage?: string;
  imageUrl: string;
  uploading?: boolean;
}

const editSkus = ref<EditSkuRow[]>([]);
let nextEditSkuKey = 0;
let originalSkus = new Map<number, ArchiveSku>();
let originalItemEdit: ArchiveUpdateForm = {};
let editSyncId: string | undefined;

const prefixVisible = ref(false);
const prefixLoading = ref(false);
const prefixForm = reactive({ cid: 0, code_prefix: "" });
const prefixCatName = ref("");

const createVisible = ref(false);
const createLoading = ref(false);
const captureVisible = ref(false);
function emptySku(): SkuCreateItem {
  return { properties_name: "", purchase_price: undefined, weight: undefined };
}
const createForm = reactive<ItemCreateForm>({
  seller_cat_cid: undefined,
  title: "",
  purchase_price: undefined,
  weight: undefined,
  period_cast: undefined,
  skus: [emptySku()],
});

// 新增表单只列末级类目：天然满足「不能选父类目」，label 带完整路径与前缀状态。
const leafCats = computed<LeafCat[]>(() => {
  const out: LeafCat[] = [];
  const walk = (nodes: SellerCatNode[], parents: string[]) => {
    for (const node of nodes ?? []) {
      const parts = [...parents, node.name ?? ""];
      if (node.is_leaf && !node.is_inferred && node.cid != null) {
        out.push({
          cid: node.cid,
          path: parts.filter(Boolean).join(" / "),
          code_prefix: node.code_prefix ?? "",
        });
      }
      walk(node.children ?? [], parts);
    }
  };
  walk(catTree.value, []);
  return out;
});

/**
 * 商品A54：一级根类目优先用本地副本（同步过的根都在这儿），
 * 不再每次打开页面都打快麦实时接口；只有本地为空（从未同步过）才回退拉一次。
 */
async function loadRootCats() {
  try {
    const res = await ArchiveAPI.listRootCats();
    rootCats.value = res.data.data ?? [];
  } catch {
    rootCats.value = [];
  }
  if (!rootCats.value.length) {
    try {
      const remote = await ArchiveAPI.listRemoteRootCats();
      rootCats.value = remote.data.data ?? [];
      if (!rootCats.value.length) {
        ElMessage.warning("快麦未返回可同步的一级根类目");
      }
    } catch {
      rootCats.value = [];
      ElMessage.error("拉取快麦一级类目失败，请稍后重试");
    }
  }
  // 只有一个维护根时默认选中，省得用户每次都要在下拉里点一下
  if (!selectedRootCid.value && rootCats.value.length) {
    const preferred =
      rootCats.value.find((item) => (item.name ?? "").includes("成人用品")) ?? rootCats.value[0];
    selectedRootCid.value = preferred?.cid;
  }
}

const AUTO_SYNC_DATE_KEY = "product_archive_auto_sync_date";

function todayKey(): string {
  const now = new Date();
  const month = String(now.getMonth() + 1).padStart(2, "0");
  const day = String(now.getDate()).padStart(2, "0");
  return `${now.getFullYear()}-${month}-${day}`;
}

/**
 * 商品A54：每天第一次打开页面自动同步一次（本期只维护「成人用品」根，商品A53）。
 * 当天已跑过（不论成败）不再重复，避免刷新页面反复打快麦。
 */
async function autoSyncIfStale() {
  const today = todayKey();
  try {
    if (localStorage.getItem(AUTO_SYNC_DATE_KEY) === today) return;
  } catch {
    return;
  }
  let stale: boolean;
  try {
    stale = Boolean((await ArchiveAPI.getSyncStatus()).data.data?.stale);
  } catch {
    return; // 状态查不到就不自动同步，留给用户手动点
  }
  if (!stale) return;
  const target =
    rootCats.value.find((item) => (item.name ?? "").includes("成人用品")) ?? rootCats.value[0];
  const rootCid = target?.cid;
  if (!rootCid) return; // 本地没有根，等用户在同步下拉里手动选
  try {
    localStorage.setItem(AUTO_SYNC_DATE_KEY, today);
  } catch {
    /* 存不进就只在本次会话生效 */
  }
  syncLoading.value = true;
  try {
    const res = await ArchiveAPI.manualSync(rootCid);
    ElMessage.success(`已自动同步：${res.data.data?.item_count ?? 0} 个商品`);
    if (res.data.data?.message) ElMessage.warning(res.data.data.message);
    selectedRootCid.value = rootCid;
    selectedCatCid.value = undefined;
    selectedCatName.value = "";
    query.page_no = 1;
    await Promise.all([loadRootCats(), loadTree(), loadData()]);
  } catch {
    /* 失败提示由请求层统一弹出，当天不再自动重试 */
  } finally {
    syncLoading.value = false;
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
  } catch {
    // 请求层已显示错误；在事件调用处收口，保留已有列表，避免全局组件异常通知。
  } finally {
    loading.value = false;
  }
}

// 点左侧类目：右侧只显示该类目下商品（关联表挂了整条路径，点父类目含子类目商品）
function handleCatClick(node: SellerCatNode) {
  if (!node.cid) return;
  selectedCatCid.value = node.cid;
  selectedCatName.value = node.name ?? "";
  query.page_no = 1;
  void loadData();
}

function clearCatFilter() {
  selectedCatCid.value = undefined;
  selectedCatName.value = "";
  query.page_no = 1;
  void loadData();
}

/**
 * 1688 采集发布成功后：把列表定位到刚发布的那一条。
 * 切到该商品所属末级类目、把「商家编码」填成它的编码、回到第 1 页，再展开它的规格行。
 */
async function handleCapturePublished(payload: { outer_id: string; seller_cat_cid?: number }) {
  if (payload.seller_cat_cid) {
    selectedCatCid.value = payload.seller_cat_cid;
    selectedCatName.value =
      leafCats.value.find((c) => c.cid === payload.seller_cat_cid)?.path ?? "";
  }
  searchForm.title = undefined;
  searchForm.outer_id = payload.outer_id;
  query.page_no = 1;
  await loadData();
  const row = data.value.find((item) => item.outer_id === payload.outer_id);
  if (row) tableRef.value?.toggleRowExpansion(row, true);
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
    if (res.data.data?.message) ElMessage.warning(res.data.data.message);
    // 同步重建了本地副本：清除旧类目筛选、回到第 1 页，确保立刻看到新数据。
    selectedCatCid.value = undefined;
    selectedCatName.value = "";
    query.page_no = 1;
    await Promise.all([loadRootCats(), loadTree(), loadData()]);
  } catch {
    // 请求层显示后端的具体同步失败原因，不重复弹全局组件异常。
  } finally {
    syncLoading.value = false;
  }
}

function openPrefixDialog(node: SellerCatNode) {
  prefixForm.cid = node.cid ?? 0;
  prefixForm.code_prefix = node.code_prefix ?? "";
  prefixCatName.value = node.name ?? "";
  prefixVisible.value = true;
}

async function submitPrefix() {
  if (!prefixForm.cid) return;
  prefixLoading.value = true;
  try {
    await ArchiveAPI.setCatPrefix(prefixForm.cid, prefixForm.code_prefix.trim());
    prefixVisible.value = false;
    await loadTree();
  } finally {
    prefixLoading.value = false;
  }
}

function openCreateDialog() {
  createForm.seller_cat_cid =
    leafCats.value.find((c) => c.cid === selectedCatCid.value)?.cid ?? undefined;
  createForm.title = "";
  createForm.purchase_price = undefined;
  createForm.weight = undefined;
  createForm.period_cast = undefined;
  createForm.skus = [emptySku()];
  createVisible.value = true;
}

function skuSuffix(index: number): string {
  return String(index + 1).padStart(2, "0");
}

function addSku() {
  createForm.skus.push(emptySku());
}

function removeSku(index: number) {
  if (createForm.skus.length > 1) createForm.skus.splice(index, 1);
}

async function submitCreate() {
  if (!createForm.seller_cat_cid) {
    ElMessage.warning("请选择末级类目");
    return;
  }
  if (!createForm.title.trim()) {
    ElMessage.warning("请填写商品名称");
    return;
  }
  if (createForm.skus.some((s) => !s.properties_name.trim())) {
    ElMessage.warning("每条规格都要填规格名");
    return;
  }
  createLoading.value = true;
  try {
    const res = await ArchiveAPI.createItem({
      seller_cat_cid: createForm.seller_cat_cid,
      title: createForm.title.trim(),
      purchase_price: createForm.purchase_price,
      weight: createForm.weight,
      period_cast: createForm.period_cast,
      skus: createForm.skus.map((s) => ({
        properties_name: s.properties_name.trim(),
        purchase_price: s.purchase_price,
        weight: s.weight,
      })),
    });
    ElMessage.success(`新增成功，商家编码 ${res.data.data?.outer_id ?? ""}`);
    createVisible.value = false;
    query.page_no = 1;
    await loadData();
  } finally {
    createLoading.value = false;
  }
}

/** 点击商品行任意位置展开/收起 SKU（编辑/删除按钮已 .stop 阻止冒泡）。 */
function handleRowClick(row: ArchiveItem) {
  tableRef.value?.toggleRowExpansion(row);
}

/** 复用独立预览弹窗，避免图片被表格层叠遮挡。 */
function hasArchiveImage(url?: string) {
  return (
    !!url &&
    /^(https?:\/\/|\/\/)/i.test(url) &&
    !/\/resources\/css\/build\/images\/no_pic\.png(?:[?#]|$)/i.test(url)
  );
}

function openSkuPic(url?: string, title = "规格图") {
  if (!url) return;
  picUrl.value = url;
  picTitle.value = title;
  picVisible.value = true;
}

/**
 * 真末级类目数（商品A24）：快麦 sellerCats[] 把一条路径的根/父/叶逐级各返回一条，
 * 按条数会把单末级误报成多目录。这里解析每条 fullName 路径为名字链，
 * 「被其他路径以它开头且更长」的是祖先，不算末级；剩下的去重即真末级数。
 */
function countRealLeafCats(paths: string[]): number {
  const chains = (paths ?? [])
    .map((raw) => {
      try {
        const parsed: unknown = JSON.parse(raw);
        return Array.isArray(parsed) ? parsed.map(String) : [String(parsed)];
      } catch {
        return [raw];
      }
    })
    .filter((c) => c.length > 0);
  const leaves = chains.filter(
    (chain) =>
      !chains.some((other) => other.length > chain.length && chain.every((n, i) => n === other[i]))
  );
  return new Set(leaves.map((c) => c.join("/"))).size;
}

function handleEdit(row: ArchiveItem) {
  if (!row.id) return;
  void warnIfStale();
  editingId.value = row.id;
  editingCatPaths.value = row.cat_paths ?? [];
  realLeafCount.value = countRealLeafCats(row.cat_paths ?? []);
  editSyncId = undefined;
  originalSkus = new Map((row.skus ?? []).filter((sku) => sku.id != null).map((sku) => [sku.id!, sku]));
  editSkus.value = Array.from(originalSkus, ([id, sku]) => ({
    id,
    key: ++nextEditSkuKey,
    code: sku.sku_outer_id,
    properties_name: sku.properties_name,
    purchase_price: sku.purchase_price,
    weight: sku.weight,
    previousImage: sku.sku_pic_path,
    imageUrl: "",
  }));
  deliveryModes.value = Object.fromEntries(Array.from(originalSkus, ([id, sku]) => [id, sku.delivery_mode ?? "unset"]));
  editForm.value = {
    title: row.title,
    purchase_price: row.purchase_price,
    weight: row.weight,
    period_cast: row.period_cast,
  };
  originalItemEdit = { ...editForm.value };
  originalDelivery = { ...deliveryModes.value };
  editVisible.value = true;
}

function addEditSku() {
  editSkus.value.push({ key: ++nextEditSkuKey, imageUrl: "" });
}

async function uploadEditSkuImage(sku: EditSkuRow, file: File) {
  sku.uploading = true;
  try {
    const response = await ArchiveAPI.uploadSkuImage(file);
    const image = response.data.data;
    if (!image?.url) throw new Error("上传接口未返回图片链接");
    sku.imageUrl = window.location.protocol === "https:"
      ? new URL(image.path, window.location.origin).href
      : image.url;
  } finally {
    sku.uploading = false;
  }
}

async function submitEdit() {
  const id = editingId.value;
  if (!id) return;
  const patches: SkuPatch[] = [];
  const additions: SkuCreateItem[] = [];
  for (const sku of editSkus.value) {
    const name = sku.properties_name?.trim();
    const image = sku.imageUrl.trim();
    if (!name) {
      ElMessage.warning("请填写规格名");
      return;
    }
    if (image && !/^https:\/\//i.test(image)) {
      ElMessage.warning("规格图需要快麦可访问的公网 HTTPS 地址，本机上传地址仅可预览");
      return;
    }
    if (sku.id === undefined) {
      additions.push({ properties_name: name, purchase_price: sku.purchase_price, weight: sku.weight, sku_pic_path: image || undefined });
      continue;
    }
    const original = originalSkus.get(sku.id);
    const patch: SkuPatch = { id: sku.id };
    if (name !== original?.properties_name) patch.properties_name = name;
    if (sku.purchase_price !== original?.purchase_price) patch.purchase_price = sku.purchase_price;
    if (sku.weight !== original?.weight) patch.weight = sku.weight;
    if (image && image !== original?.sku_pic_path) patch.sku_pic_path = image;
    if (Object.keys(patch).length > 1) patches.push(patch);
  }
  const body: ArchiveUpdateForm = { skus: patches, new_skus: additions };
  for (const key of ["purchase_price", "weight", "period_cast"] as const) {
    if (editForm.value[key] !== originalItemEdit[key]) body[key] = editForm.value[key];
  }
  if (editForm.value.title !== originalItemEdit.title) body.title = editForm.value.title;
  if (additions.length || patches.some((row) => row.sku_pic_path)) {
    editSyncId ??= crypto.randomUUID();
    body.sku_sync_id = editSyncId;
  }
  submitLoading.value = true;
  try {
    const localRows = Object.entries(deliveryModes.value)
      .filter(([key, mode]) => mode !== originalDelivery[Number(key)])
      .map(([key, delivery_mode]) => {
        const sku_code = originalSkus.get(Number(key))?.sku_outer_id;
        if (!sku_code) throw new Error("缺少规格编码，无法保存发货方式");
        return { sku_code, delivery_mode };
      });
    if (localRows.length) {
      await ArchiveAPI.saveDelivery(localRows);
      originalDelivery = { ...deliveryModes.value };
    }
    const remoteChanged = patches.length || additions.length || Object.keys(body).length > 2;
    if (remoteChanged) await ArchiveAPI.updateItem(id, body);
    if (!remoteChanged && !localRows.length) ElMessage.info("没有需要保存的修改");
    editVisible.value = false;
    await loadData();
  } finally {
    submitLoading.value = false;
  }
}

/**
 * 商品A52：同步是手工低频动作（每天点一次），编辑前提醒一次，不阻断编辑。
 * 查询失败按「不知道」处理，不弹提示、不拦操作。
 */
async function warnIfStale() {
  try {
    const data = (await ArchiveAPI.getSyncStatus()).data.data;
    if (!data?.stale) return;
    const text = data.last_success_at
      ? `商品数据已 ${Math.round(data.hours_since ?? 0)} 小时未同步，建议先点「同步」再编辑`
      : "还没有同步过快麦商品数据，建议先点「同步」再编辑";
    ElMessage.warning(text);
  } catch {
    /* 同步状态查不到不影响编辑 */
  }
}

async function handleDelete(row: ArchiveItem) {
  if (!row.id) return;
  try {
    await ElMessageBox.confirm(
      "快麦仍有该商品时，将停用商品及其规格。确认商品已从快麦删除时，将清理 OA 档案及残留的 1688 映射。确认继续？",
      "删除确认",
      { type: "warning", confirmButtonText: "确认删除", cancelButtonText: "取消" }
    );
  } catch {
    return; // 商品A44：用户取消，静默返回，不往控制台丢 unhandled rejection
  }
  try {
    await ArchiveAPI.deactivateItem(row.id);
    await loadData();
  } catch {
    // 请求层已显示快麦判存或停用失败原因。
  }
}

onMounted(async () => {
  await Promise.all([loadRootCats(), loadTree(), loadData()]);
  void autoSyncIfStale();
});
</script>

<style scoped>
.tree-node {
  display: flex;
  align-items: center;
}

.sku-row {
  display: grid;
  grid-template-columns: minmax(86px, 0.75fr) 110px minmax(110px, 1fr) 112px 112px minmax(174px, 1.4fr) 38px;
  gap: 10px;
  align-items: center;
  padding: 8px 0;
  border-bottom: 1px solid var(--el-border-color-lighter);
}
.sku-row :deep(.el-input-number) {
  width: 100%;
}
.sku-edit-toolbar {
  display: flex;
  justify-content: flex-end;
}
.sku-image-editor {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}
.sku-image-controls {
  display: grid;
  min-width: 0;
  flex: 1;
}
.sku-edit-thumb {
  display: grid;
  place-items: center;
  flex: 0 0 44px;
  width: 44px;
  height: 44px;
  cursor: zoom-in;
}
.sku-edit-empty {
  background: var(--el-fill-color-light);
  color: var(--el-text-color-secondary);
  font-size: 12px;
  cursor: default;
}
@media (max-width: 780px) {
  .sku-row {
    grid-template-columns: minmax(84px, 1fr) minmax(112px, 2fr);
  }
}

.sku-code {
  font-size: 12px;
  word-break: break-all;
}

.hint {
  font-size: 12px;
  line-height: 1.6;
  color: var(--el-text-color-secondary);
}

.create-sku-row {
  display: grid;
  grid-template-columns: 44px 1fr 130px 130px 56px;
  gap: 8px;
  align-items: center;
  margin-bottom: 8px;
}
</style>
