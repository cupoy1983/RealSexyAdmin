<template>
  <div class="app-container library-layout">
    <ElCard shadow="never">
      <template #header>
        <div class="category-heading">
          <strong>采集类目</strong>
          <ElButton link type="primary" @click="chooseCategory()">全部</ElButton>
        </div>
      </template>
      <ElTree
        ref="categoryTree"
        :data="tree"
        :props="{ label: 'name' }"
        node-key="id"
        highlight-current
        :expand-on-click-node="false"
        empty-text="暂无类目"
        @node-click="chooseCategory"
      />
    </ElCard>

    <ElCard shadow="never" class="products">
      <ElTabs v-model="activeTab" @tab-change="changeTab">
        <ElTabPane label="全部商品" name="products" />
        <ElTabPane label="异常信息" name="exceptions" />
      </ElTabs>
      <div class="filters">
        <ElInput
          v-model="keyword"
          clearable
          placeholder="商品名称、库内编码或 1688 商品 ID"
          @keyup.enter="search"
          @clear="search"
        />
        <ElButton @click="search">查询</ElButton>
        <ElButton @click="loadProducts">刷新</ElButton>
        <ElButton
          v-hasPerm="['module_product:library:update']"
          :disabled="!reviewSelection.length || !!reviewProgress || !mayReviewSelected"
          @click="reviewCategories(reviewSelection)"
        >
          AI 复核类目
        </ElButton>
        <ElButton
          v-if="activeTab === 'exceptions'"
          v-hasPerm="['module_product:library:update']"
          :loading="backfilling"
          @click="backfillCategories"
        >
          补标历史异常
        </ElButton>
      </div>
      <div v-if="reviewProgress" class="category-review-progress" role="status">
        已复核 {{ reviewProgress.done }} / {{ reviewProgress.total }} 件
      </div>
      <ElTable
        ref="productTable"
        v-loading="loading"
        :data="products"
        row-key="id"
        border
        @row-click="toggleProduct"
        @expand-change="handleExpand"
        @selection-change="setReviewSelection"
      >
        <ElTableColumn v-hasPerm="['module_product:library:update']" type="selection" width="48" />
        <ElTableColumn type="expand">
          <template #default="{ row }">
            <div v-loading="skuDetails.get(row.id)?.loading ?? false" class="sku-details">
              <div v-if="row.category_review_reason" class="category-review-reason">
                类目备注 · {{ row.category_review_reason }}
              </div>
              <div v-if="row.category_review_resolution" class="category-review-reason">
                上次处理 · {{ row.category_review_resolution }}
              </div>
              <div class="sku-heading">规格明细（共 {{ row.variant_count }} 项）</div>
              <div v-if="skuDetails.get(row.id)?.failed">
                <ElButton link type="primary" @click.stop="loadSkuDetails(row.id)">重试</ElButton>
              </div>
              <ElTable v-else :data="skuDetails.get(row.id)?.variants ?? []" size="small" border>
                <ElTableColumn label="规格图" width="72" align="center">
                  <template #default="{ row: sku }">
                    <button
                      v-if="sku.image"
                      type="button"
                      class="preview-button"
                      :aria-label="`查看规格图 ${sku.name}`"
                      @click.stop="openImagePreview(sku.image)"
                    >
                      <img
                        :src="sku.image"
                        referrerpolicy="no-referrer"
                        class="product-image"
                        alt=""
                      />
                    </button>
                    <span v-else>—</span>
                  </template>
                </ElTableColumn>
                <ElTableColumn prop="code" label="库内 SKU" min-width="160" show-overflow-tooltip />
                <ElTableColumn prop="name" label="规格名" min-width="130" show-overflow-tooltip />
                <ElTableColumn prop="cost" label="原始采集价" width="100">
                  <template #default="{ row: sku }">{{ sku.cost ?? "—" }}</template>
                </ElTableColumn>
                <ElTableColumn prop="weight" label="重量（kg）" width="105">
                  <template #default="{ row: sku }">{{ sku.weight ?? "—" }}</template>
                </ElTableColumn>
              </ElTable>
            </div>
          </template>
        </ElTableColumn>
        <ElTableColumn label="主图" width="68" align="center">
          <template #default="{ row }">
            <button
              v-if="row.image"
              type="button"
              class="preview-button"
              :aria-label="`查看商品主图 ${row.title}`"
              @click.stop="openImagePreview(row.image, '商品主图')"
            >
              <img :src="row.image" referrerpolicy="no-referrer" class="product-image" alt="" />
            </button>
            <span v-else>—</span>
          </template>
        </ElTableColumn>
        <ElTableColumn prop="code" label="库内编码" min-width="155" show-overflow-tooltip />
        <ElTableColumn prop="title" label="商品名称" min-width="185" show-overflow-tooltip />
        <ElTableColumn label="类目" min-width="130" show-overflow-tooltip>
          <template #default="{ row }">
            {{ categoryNames.get(row.category_code) || row.category_code }}
            <ElTag v-if="row.category_abnormal" size="small" type="warning">待核对</ElTag>
          </template>
        </ElTableColumn>
        <ElTableColumn v-if="activeTab === 'exceptions'" label="异常备注" min-width="190">
          <template #default="{ row }">
            <div class="category-review-reason">{{ row.category_review_reason }}</div>
          </template>
        </ElTableColumn>
        <ElTableColumn prop="variant_count" label="规格数" width="75" align="center" />
        <ElTableColumn label="来源" width="80" align="center">
          <template #default="{ row }">
            <ElLink :href="row.source_url" target="_blank" rel="noopener noreferrer" @click.stop>
              1688
            </ElLink>
          </template>
        </ElTableColumn>
        <ElTableColumn label="快麦编码同步" min-width="180">
          <template #default="{ row }">
            <template
              v-if="row.code_sync_status === 'pending' || row.code_sync_status === 'failed'"
            >
              <ElTag :type="row.code_sync_status === 'failed' ? 'danger' : 'warning'">
                {{ row.code_sync_status === "failed" ? "同步失败" : "待同步" }}，已暂停自动采购
              </ElTag>
              <div v-if="row.code_sync_error">{{ row.code_sync_error }}</div>
              <ElButton
                v-hasPerm="['module_product:archive:update']"
                link
                type="primary"
                :loading="syncing.has(row.id)"
                @click.stop="syncCodes(row.id)"
              >
                {{ row.code_sync_status === "failed" ? "重试同步" : "同步至快麦" }}
              </ElButton>
            </template>
            <span v-else>{{ row.code_sync_status === "synced" ? "已同步" : "未关联" }}</span>
          </template>
        </ElTableColumn>
        <ElTableColumn label="操作" min-width="170">
          <template #default="{ row }">
            <ElButton
              v-hasPerm="['module_product:library:update']"
              link
              type="primary"
              @click.stop="open(row.id, 'edit')"
            >
              编辑
            </ElButton>
            <ElButton
              v-if="row.category_abnormal"
              v-hasPerm="['module_product:library:update']"
              link
              type="primary"
              :disabled="confirmingCategory"
              @click.stop="confirmCategory(row as LibraryProduct)"
            >
              原类目正确
            </ElButton>
            <ElButton
              v-else-if="!row.category_reviewed"
              v-hasPerm="['module_product:library:update']"
              link
              type="primary"
              :disabled="!!reviewProgress"
              @click.stop="reviewCategories([row as LibraryProduct])"
            >
              复核类目
            </ElButton>
            <ElButton
              v-hasPerm="['module_product:library:delete']"
              link
              type="danger"
              @click.stop="remove(row.id, row.title)"
            >
              删除
            </ElButton>
            <ElTag v-if="row.linked" size="small" type="success">已关联快麦</ElTag>
            <span v-else v-hasPerm="['module_product:archive:create']">
              <ElButton
                v-hasPerm="['module_product:library:transfer']"
                link
                type="primary"
                @click.stop="open(row.id, 'transfer')"
              >
                转入快麦
              </ElButton>
            </span>
          </template>
        </ElTableColumn>
      </ElTable>
      <ElPagination
        v-model:current-page="page"
        v-model:page-size="pageSize"
        :page-sizes="[20, 50, 100]"
        :total="total"
        layout="total, sizes, prev, pager, next"
        class="pagination"
        @current-change="loadProducts"
        @size-change="search"
      />
    </ElCard>

    <ElDialog
      v-model="visible"
      :title="mode === 'edit' ? '编辑产品' : '转入快麦'"
      width="min(850px, 95vw)"
      :close-on-click-modal="false"
      :show-close="!saving"
      :close-on-press-escape="!saving"
    >
      <ElForm v-if="draft" label-width="90px">
        <ElFormItem v-if="mode === 'edit'" label="商品编码">
          <ElInput v-model="draft.new_code" maxlength="64" />
          <ElText type="info"
            >旧编码永久保留。已关联商品改码后需同步至快麦，核验前暂停自动采购。</ElText
          >
        </ElFormItem>
        <ElFormItem label="商品名称">
          <ElInput v-if="mode === 'edit'" v-model="draft.title" maxlength="256" />
          <span v-else>{{ draft.title }}</span>
        </ElFormItem>
        <ElFormItem v-if="mode === 'edit'" label="采集类目" required>
          <ElSelect
            v-model="draft.category_code"
            filterable
            :disabled="saving"
            placeholder="请选择采集末级类目"
          >
            <ElOption
              v-for="cat in categories"
              :key="cat.code"
              :label="cat.name"
              :value="cat.code"
            />
          </ElSelect>
          <ElText v-if="draft.category_code !== originalCategory" type="warning">
            换类目会自动取号，手填的新编码优先。
          </ElText>
        </ElFormItem>
        <ElFormItem v-if="mode === 'transfer'" label="快麦类目" required>
          <ElSelect v-model="sellerCat" filterable placeholder="请选择快麦末级类目">
            <ElOption
              v-for="cat in sellerCats"
              :key="cat.cid"
              :label="cat.label"
              :value="cat.cid"
            />
          </ElSelect>
        </ElFormItem>
        <ElTable :data="draft.variants" row-key="code" max-height="440" border>
          <ElTableColumn v-if="mode === 'transfer'" label="保留" width="65" align="center">
            <template #default="{ row }">
              <ElCheckbox
                :model-value="selectedCodes.includes(row.code)"
                :aria-label="`保留 ${row.name}`"
                @change="toggleSku(row.code)"
              />
            </template>
          </ElTableColumn>
          <ElTableColumn label="规格图" width="72" align="center">
            <template #default="{ row }">
              <button
                v-if="row.image"
                type="button"
                class="preview-button"
                :aria-label="`查看规格图 ${row.name}`"
                @click.stop="openImagePreview(row.image)"
              >
                <img :src="row.image" referrerpolicy="no-referrer" class="product-image" alt="" />
              </button>
              <span v-else>—</span>
            </template>
          </ElTableColumn>
          <ElTableColumn label="规格编码" min-width="200">
            <template #default="{ row }">
              <ElInput v-if="mode === 'edit'" v-model="row.new_code" maxlength="50" />
              <span v-else>{{ row.code }}</span>
            </template>
          </ElTableColumn>
          <ElTableColumn label="规格名" min-width="130">
            <template #default="{ row }">
              <ElInput v-if="mode === 'edit'" v-model="row.name" maxlength="256" />
              <span v-else>{{ row.name }}</span>
            </template>
          </ElTableColumn>
          <ElTableColumn label="原始采集价" min-width="105">
            <template #default="{ row }">
              <span>{{ row.cost ?? "—" }}</span>
            </template>
          </ElTableColumn>
          <ElTableColumn label="重量（kg）" min-width="105">
            <template #default="{ row }">
              <ElInputNumber
                v-if="mode === 'edit'"
                v-model="row.weight"
                :min="0"
                :controls="false"
              />
              <span v-else>{{ row.weight ?? "—" }}</span>
            </template>
          </ElTableColumn>
        </ElTable>
        <p v-if="mode === 'transfer'" class="selection-help">
          已选 {{ selectedCodes.length }} /
          {{ draft.variants.length }} 个规格，快麦沿用产品库商品和规格编码。 一次最多转入 100
          个规格。
        </p>
      </ElForm>
      <template #footer>
        <ElButton :disabled="saving" @click="visible = false">取消</ElButton>
        <ElButton
          type="primary"
          :loading="saving"
          :disabled="
            mode === 'transfer' &&
            (sellerCat === undefined || !selectedCodes.length || selectedCodes.length > 100)
          "
          @click="save"
        >
          {{ mode === "edit" ? "保存" : "确认转入快麦" }}
        </ElButton>
      </template>
    </ElDialog>

    <ElDialog
      v-model="imagePreviewVisible"
      :title="previewImageTitle"
      width="min(90vw, 900px)"
      align-center
      append-to-body
    >
      <div class="image-preview">
        <ElImage :src="previewImageUrl" referrerpolicy="no-referrer" fit="contain" />
      </div>
    </ElDialog>
  </div>
</template>

<script setup lang="ts">
import type { SellerCatNode } from "@/api/module_product/archive";
import LibraryAPI, {
  type LibraryCategory,
  type LibraryDetail,
  type LibraryProduct,
  type LibraryVariant,
  type CategoryReviewResult,
} from "@/api/module_product/library";
import type { ElTree, TableInstance } from "element-plus";

defineOptions({ name: "ProductLibrary" });

interface CategoryNode {
  id: number;
  name: string;
  children: CategoryNode[];
}

const categories = ref<LibraryCategory[]>([]);
const categoryNames = computed(() => new Map(categories.value.map((cat) => [cat.code, cat.name])));
const tree = computed(() => {
  const roots: CategoryNode[] = [];
  for (const category of categories.value) {
    let children = roots;
    for (const part of category.path) {
      let node = children.find((item) => item.id === part.id);
      if (!node) {
        node = { ...part, children: [] };
        children.push(node);
      }
      children = node.children;
    }
  }
  return roots;
});

const categoryTree = ref<InstanceType<typeof ElTree>>();
const productTable = ref<TableInstance>();
const skuDetails = reactive(
  new Map<
    number,
    {
      variants: LibraryVariant[];
      loading: boolean;
      failed: boolean;
    }
  >()
);
const categoryId = ref<number>();
const keyword = ref("");
const products = ref<LibraryProduct[]>([]);
const total = ref(0);
const page = ref(1);
const pageSize = ref(20);
const loading = ref(false);
const activeTab = ref<"products" | "exceptions">("products");
const reviewSelection = ref<LibraryProduct[]>([]);
const mayReviewSelected = computed(() => reviewSelection.value.some((row) => !row.category_reviewed));
const reviewProgress = ref<{ done: number; total: number }>();
const confirmingCategory = ref(false);
const backfilling = ref(false);
let listRequest = 0;
let dialogRequest = 0;

async function loadProducts() {
  const requestId = ++listRequest;
  loading.value = true;
  try {
    const { data } = await LibraryAPI.list({
      keyword: keyword.value.trim(),
      category_id: categoryId.value,
      page: page.value,
      page_size: pageSize.value,
      abnormal_only: activeTab.value === "exceptions",
    });
    if (requestId !== listRequest) return;
    products.value = data.data?.items ?? [];
    total.value = data.data?.total ?? 0;
    const visibleIds = new Set(products.value.map((product) => product.id));
    for (const id of skuDetails.keys()) {
      if (!visibleIds.has(id)) skuDetails.delete(id);
    }
  } catch {
    // HTTP interceptor displays the request error.
  } finally {
    if (requestId === listRequest) loading.value = false;
  }
}

function changeTab() {
  categoryId.value = undefined;
  categoryTree.value?.setCurrentKey(null);
  productTable.value?.clearSelection();
  search();
}

function setReviewSelection(rows: LibraryProduct[]) {
  reviewSelection.value = rows;
}

async function reviewCategories(rows: LibraryProduct[]) {
  if (reviewProgress.value) return;
  const eligible = rows.filter((row) => !row.category_reviewed);
  if (!eligible.length) return;
  reviewProgress.value = { done: 0, total: eligible.length };
  const reports: CategoryReviewResult[] = [];
  try {
    for (let offset = 0; offset < eligible.length; offset += 3) {
      await Promise.all(eligible.slice(offset, offset + 3).map(async (row) => {
        try {
          reports.push((await LibraryAPI.reviewCategory(row.id)).data.data);
        } catch {
          reports.push({ status: "unresolved", reason: "类目复核请求失败" });
        } finally {
          if (reviewProgress.value) reviewProgress.value.done++;
        }
      }));
    }
    const count = (status: CategoryReviewResult["status"]) =>
      reports.filter((report) => report.status === status).length;
    const [firstReport] = reports;
    if (firstReport && reports.length === 1) {
      ElMessage[firstReport.status === "reviewed" ? "success" : "warning"](firstReport.reason);
    } else {
      ElMessage.info(
        `类目正常 ${count("reviewed")} 件，待人工处理 ${count("abnormal")} 件，未完成 ${count("unresolved")} 件，跳过 ${rows.length - eligible.length + count("skipped")} 件`
      );
    }
  } finally {
    reviewProgress.value = undefined;
    await loadProducts();
  }
}

async function confirmCategory(row: LibraryProduct) {
  if (confirmingCategory.value) return;
  confirmingCategory.value = true;
  try {
    await ElMessageBox.confirm(
      `确认 ${row.code} 的原类目正确，并从「异常信息」移出？`,
      "确认类目"
    );
    await LibraryAPI.confirmCategory(row.id);
    ElMessage.success("已确认原类目正确");
    await loadProducts();
  } catch {
    // The HTTP interceptor displays request errors.
  } finally {
    confirmingCategory.value = false;
  }
}

async function backfillCategories() {
  if (backfilling.value) return;
  backfilling.value = true;
  let marked = 0;
  try {
    let after = 0;
    for (;;) {
      const { data } = await LibraryAPI.backfillCategoryReviews(after);
      marked += data.data.marked;
      const next = data.data.next_after;
      if (next === null) break;
      if (next <= after) throw new Error("类目异常历史分页异常");
      after = next;
    }
    ElMessage.success(`历史核对完成，补标 ${marked} 件`);
  } catch {
    ElMessage.warning(`历史核对未完成，已补标 ${marked} 件，可再次运行`);
  } finally {
    backfilling.value = false;
    await loadProducts();
  }
}

function search() {
  page.value = 1;
  void loadProducts();
}

function chooseCategory(node?: CategoryNode) {
  categoryId.value = node?.id;
  if (!node) categoryTree.value?.setCurrentKey(null);
  search();
}

function toggleProduct(row: LibraryProduct) {
  productTable.value?.toggleRowExpansion(row);
}

function handleExpand(row: LibraryProduct, expanded: LibraryProduct[] | boolean) {
  const isOpen = Array.isArray(expanded) ? expanded.some((item) => item.id === row.id) : expanded;
  if (isOpen) void loadSkuDetails(row.id);
}

async function loadSkuDetails(id: number) {
  if (skuDetails.get(id)?.loading) return;
  const pending = reactive({
    variants: skuDetails.get(id)?.variants ?? [],
    loading: true,
    failed: false,
  });
  skuDetails.set(id, pending);
  try {
    const { data } = await LibraryAPI.detail(id);
    pending.variants = data.data?.variants ?? [];
  } catch {
    pending.failed = true;
  } finally {
    pending.loading = false;
  }
}

const visible = ref(false);
const imagePreviewVisible = ref(false);
const previewImageUrl = ref("");
const previewImageTitle = ref("");

function openImagePreview(url: string, title = "规格图") {
  previewImageUrl.value = url;
  previewImageTitle.value = title;
  imagePreviewVisible.value = true;
}

const saving = ref(false);
const mode = ref<"edit" | "transfer">("edit");
const activeId = ref<number>();
const draft = ref<LibraryDetail>();
const originalCategory = ref("");
const sellerCat = ref<number>();
const sellerCats = ref<{ cid: number; label: string }[]>([]);
const selectedCodes = ref<string[]>([]);

function leafCategories(
  nodes: SellerCatNode[],
  parents: string[] = []
): { cid: number; label: string }[] {
  return nodes.flatMap((node) => {
    const names = [...parents, node.name ?? ""];
    if (node.children?.length) return leafCategories(node.children, names);
    if (node.is_inferred || node.is_leaf === false || node.cid === undefined) return [];
    return [{ cid: node.cid, label: node.full_name_path || names.join(" / ") }];
  });
}

function toggleSku(code: string) {
  selectedCodes.value = selectedCodes.value.includes(code)
    ? selectedCodes.value.filter((selected) => selected !== code)
    : [...selectedCodes.value, code];
}

async function open(id: number, action: "edit" | "transfer") {
  const requestId = ++dialogRequest;
  try {
    const [detail, cats] = await Promise.all([
      LibraryAPI.detail(id),
      action === "transfer" ? LibraryAPI.transferCategories() : undefined,
    ]);
    if (requestId !== dialogRequest || !detail.data.data) return;
    activeId.value = id;
    mode.value = action;
    draft.value = detail.data.data;
    draft.value.new_code = draft.value.code;
    draft.value.variants.forEach((sku) => {
      sku.new_code = sku.code;
    });
    originalCategory.value = draft.value.category_code;
    sellerCats.value = leafCategories(cats?.data.data ?? []);
    sellerCat.value = undefined;
    selectedCodes.value = draft.value.variants.map((sku) => sku.code);
    visible.value = true;
  } catch {
    // HTTP interceptor displays the request error.
  }
}

const syncing = reactive(new Set<number>());
async function syncCodes(id: number) {
  if (syncing.has(id)) return;
  syncing.add(id);
  try {
    const { data } = await LibraryAPI.syncCodes(id);
    if (data.data.code_sync_status === "synced") ElMessage.success("快麦编码已核验");
    else ElMessage.warning(data.data.code_sync_error || "编码尚未同步");
  } finally {
    syncing.delete(id);
    await loadProducts();
  }
}

async function save() {
  if (saving.value || activeId.value === undefined || !draft.value) return;
  if (
    mode.value === "edit" &&
    (!draft.value.title.trim() || draft.value.variants.some((sku) => !sku.name.trim()))
  ) {
    ElMessage.warning("请填写商品名称和规格名称");
    return;
  }
  saving.value = true;
  try {
    if (mode.value === "edit") {
      const changed = draft.value.category_code !== originalCategory.value;
      const { data } = await LibraryAPI.edit(activeId.value, {
        ...draft.value,
        variants: draft.value.variants.map((sku) => ({
          ...sku,
          weight: sku.weight ?? null,
        })),
      });
      if (skuDetails.delete(activeId.value)) void loadSkuDetails(activeId.value);
      if (data.data.code_sync_status === "pending") {
        ElMessage.warning("已保存，请在列表同步至快麦。核验前暂停自动采购。");
      } else
        ElMessage.success(changed ? `类目已修改，新库内编码 ${data.data.code}` : "产品资料已保存");
    } else {
      if (
        sellerCat.value === undefined ||
        !selectedCodes.value.length ||
        selectedCodes.value.length > 100
      )
        return;
      const { data } = await LibraryAPI.transfer(activeId.value, {
        seller_cat_cid: sellerCat.value,
        sku_codes: selectedCodes.value,
      });
      if (data.data?.sku_outer_ids) {
        ElMessage.success(`已转入快麦，正式编码 ${data.data.outer_id}`);
      } else {
        ElMessage.warning(data.data?.mapping_message || "请在商品档案核对转入结果");
      }
    }
    visible.value = false;
    await loadProducts();
  } catch {
    // Keep the form open for corrections or retry.
  } finally {
    saving.value = false;
  }
}

async function remove(id: number, title: string) {
  try {
    await ElMessageBox.confirm(`从产品库删除「${title}」？`, "删除产品", {
      type: "warning",
      confirmButtonText: "删除",
      cancelButtonText: "取消",
    });
    await LibraryAPI.remove(id);
    ElMessage.success("已从产品库删除");
    if (products.value.length === 1 && page.value > 1) page.value -= 1;
    await loadProducts();
  } catch {
    // Ignore confirmation cancellation. The interceptor displays request errors.
  }
}

onMounted(() => {
  void loadProducts();
  void LibraryAPI.categories()
    .then(({ data }) => {
      categories.value = data.data ?? [];
    })
    .catch(() => {});
});
</script>

<style scoped>
.library-layout {
  display: grid;
  grid-template-columns: 260px minmax(0, 1fr);
  align-items: start;
  gap: 16px;
}

.category-heading,
.filters {
  display: flex;
  align-items: center;
  gap: 12px;
}

.category-heading {
  justify-content: space-between;
}

.filters {
  margin-bottom: 16px;
  flex-wrap: wrap;
}

.category-review-progress {
  margin-bottom: 12px;
}

.category-review-reason {
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

.filters .el-input {
  max-width: 360px;
}

.filters .el-button + .el-button {
  margin-left: 0;
}

.product-image {
  width: 42px;
  height: 42px;
  object-fit: contain;
  vertical-align: middle;
}

.sku-details {
  min-height: 75px;
  padding: 8px 24px 12px;
  background: var(--el-fill-color-lighter);
}

.sku-heading {
  margin-bottom: 6px;
  color: var(--el-text-color-secondary);
  font-size: 13px;
}

.preview-button {
  padding: 0;
  border: 0;
  border-radius: 4px;
  background: transparent;
  cursor: zoom-in;
}

.image-preview {
  display: flex;
  align-items: center;
  justify-content: center;
  min-height: 200px;
}

.image-preview .el-image {
  max-width: 100%;
  max-height: 78vh;
}

.products .el-tag {
  margin-left: 10px;
}

.pagination {
  justify-content: flex-end;
  margin-top: 16px;
}

.el-input-number {
  width: 100%;
}

.selection-help {
  margin-top: 12px;
  color: var(--el-text-color-secondary);
}

@media (max-width: 950px) {
  .library-layout {
    grid-template-columns: 1fr;
  }
}
</style>
