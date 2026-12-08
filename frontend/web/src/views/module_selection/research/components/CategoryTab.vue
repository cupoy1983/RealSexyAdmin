<template>
  <div class="fa-full-height">
    <FaSearchBar
      v-model="search"
      :items="searchItems"
      :is-expand="false"
      @search="applySearch"
      @reset="resetSearch"
    />
    <ElCard class="fa-table-card selection-table-card" style="margin-top: 12px">
      <ElSpace class="selection-toolbar" wrap>
        <ElButton type="primary" @click="openCreate(null)">新增根类目</ElButton>
        <ElButton @click="importVisible = true">导入类目 CSV</ElButton>
        <ElButton @click="downloadTemplate">下载模板</ElButton>
        <ElButton :loading="loading" @click="load">刷新</ElButton>
      </ElSpace>
      <ElAlert
        title="可维护大类及子类。停用上级后，其下级均不可用于新建研究；已有研究的历史类目路径继续保留。"
        type="info"
        :closable="false"
        style="margin-top: 12px"
      />
      <ElTable
        v-loading="loading"
        :data="displayTree"
        class="selection-data-table"
        height="100%"
        row-key="id"
        default-expand-all
        style="margin-top: 12px"
      >
        <ElTableColumn prop="name" label="类目名称" min-width="220" />
        <ElTableColumn prop="code" label="类目编码" min-width="150" />
        <ElTableColumn label="状态" width="130"
          ><template #default="{ row }">{{
            row.status === 1 ? "已停用" : row.selectable ? "已启用" : "上级停用"
          }}</template></ElTableColumn
        >
        <ElTableColumn label="美国站默认关键词" min-width="240">
          <template #default="{ row }">{{
            row.search_keywords?.join("；") || row.search_keyword || "未配置"
          }}</template>
        </ElTableColumn>
        <ElTableColumn prop="source" label="来源" width="120" />
        <ElTableColumn prop="external_id" label="来源类目编号" min-width="150" />
        <ElTableColumn prop="sort_order" label="排序" width="80" />
        <ElTableColumn label="操作" width="260" fixed="right">
          <template #default="{ row }">
            <ElButton link type="primary" @click="openCreate(row.id)">新增子类</ElButton>
            <ElButton link type="primary" @click="openEdit(row.id)">编辑</ElButton>
            <ElButton link type="warning" :disabled="busy" @click="toggle(row.id)">{{
              row.status === 0 ? "停用" : "启用"
            }}</ElButton>
            <ElButton link type="danger" :disabled="busy" @click="remove(row.id)">删除</ElButton>
          </template>
        </ElTableColumn>
      </ElTable>
    </ElCard>

    <ElDialog
      v-model="editVisible"
      :title="editingId ? '编辑类目' : '新增类目'"
      width="620px"
      :close-on-click-modal="false"
    >
      <ElForm
        ref="formRef"
        :model="form"
        :rules="rules"
        label-width="140px"
        @submit.prevent="submit"
      >
        <ElFormItem label="类目编码" prop="code"
          ><ElInput
            v-model="form.code"
            :disabled="!!editingId"
            maxlength="64"
            placeholder="英文、数字、下划线或短横线，建立后保持固定"
        /></ElFormItem>
        <ElFormItem label="类目名称" prop="name"
          ><ElInput v-model="form.name" maxlength="64"
        /></ElFormItem>
        <ElFormItem label="上级类目">
          <ElTreeSelect
            v-model="form.parent_id"
            :data="parentOptions"
            :props="{ label: 'label', children: 'children', disabled: 'disabled' }"
            node-key="id"
            check-strictly
            clearable
            filterable
            :render-after-expand="false"
            placeholder="留空表示根类目"
            style="width: 100%"
          />
        </ElFormItem>
        <ElFormItem label="美国站默认关键词">
          <ElSelect
            v-model="form.search_keywords"
            multiple
            filterable
            allow-create
            default-first-option
            :reserve-keyword="false"
            :multiple-limit="20"
            placeholder="输入一条英文关键词后按回车，再输入下一条"
            style="width: 100%"
          >
            <ElOption
              v-for="word in form.search_keywords"
              :key="word"
              :label="word"
              :value="word"
            />
          </ElSelect>
          <ElText type="info"
            >一个类目可配置多条词，执行时拆成独立子计划；不会新增类目节点。</ElText
          >
        </ElFormItem>
        <ElFormItem label="来源" prop="source"
          ><ElInput v-model="form.source" maxlength="32" placeholder="manual、amazon 等来源标识"
        /></ElFormItem>
        <ElFormItem label="来源类目编号"
          ><ElInput v-model="form.external_id" maxlength="128"
        /></ElFormItem>
        <ElFormItem label="排序"
          ><ElInputNumber v-model="form.sort_order" :min="0" :max="9999"
        /></ElFormItem>
        <ElFormItem label="状态"
          ><ElRadioGroup v-model="form.status"
            ><ElRadio :value="0">启用</ElRadio><ElRadio :value="1">停用</ElRadio></ElRadioGroup
          ></ElFormItem
        >
      </ElForm>
      <template #footer
        ><ElButton @click="editVisible = false">关闭</ElButton
        ><ElButton type="primary" :loading="busy" @click="submit">保存</ElButton></template
      >
    </ElDialog>

    <ElDialog v-model="importVisible" title="导入类目" width="85%" :close-on-click-modal="false">
      <ElAlert
        title="导入只新增或更新文件中的类目，不删除未列出的类目。相同编码表示更新；列存在但留空的父级表示根类目。请先预览，再确认写入。"
        type="info"
        :closable="false"
      />
      <ElUpload
        :auto-upload="false"
        :show-file-list="false"
        accept=".csv"
        :on-change="readCsv"
        style="margin: 12px 0"
        ><ElButton>选择 UTF-8 CSV 文件</ElButton></ElUpload
      >
      <ElInput
        v-model="csvText"
        type="textarea"
        :rows="6"
        placeholder="也可粘贴模板格式的 CSV 内容；最多 2000 行类目"
      />
      <template v-if="preview">
        <p>预计新增 {{ preview.created }} 条，更新 {{ preview.updated }} 条。</p>
        <ElTable :data="preview.rows" max-height="380" border>
          <ElTableColumn label="动作" width="90"
            ><template #default="{ row }">{{
              row.action === "create" ? "新增" : "更新"
            }}</template></ElTableColumn
          >
          <ElTableColumn prop="code" label="编码" min-width="130" />
          <ElTableColumn label="导入后类目路径" min-width="240"
            ><template #default="{ row }">{{ row.path_names.join(" / ") }}</template></ElTableColumn
          >
          <ElTableColumn label="状态" width="90"
            ><template #default="{ row }">{{
              row.status === 0 ? "启用" : "停用"
            }}</template></ElTableColumn
          >
          <ElTableColumn label="默认关键词" min-width="220">
            <template #default="{ row }">{{
              row.search_keywords?.join("；") || row.search_keyword || "未配置"
            }}</template>
          </ElTableColumn>
          <ElTableColumn prop="source" label="来源" width="100" />
          <ElTableColumn prop="external_id" label="来源编号" min-width="130" />
        </ElTable>
      </template>
      <template #footer
        ><ElButton @click="importVisible = false">关闭</ElButton
        ><ElButton :loading="busy" @click="previewImport">预览</ElButton
        ><ElButton type="primary" :disabled="!preview" :loading="busy" @click="applyImport"
          >确认导入</ElButton
        ></template
      >
    </ElDialog>
  </div>
</template>

<script setup lang="ts">
import type { FormInstance, FormRules, UploadFile } from "element-plus";
import type { SearchFormItem } from "@/components/forms/fa-search-bar/index.vue";
import CategoryAPI, {
  flattenCategories,
  categoryKeywords,
  type CategoryForm,
  type CategoryNode,
  type ImportPreview,
} from "@/api/module_selection/category";

defineOptions({ name: "SelectionCategoryTab", inheritAttrs: false });
const tree = ref<CategoryNode[]>([]);
const search = ref({ keyword: "" });
const appliedKeyword = ref("");
const searchItems: SearchFormItem[] = [
  { key: "keyword", label: "类目", type: "input", placeholder: "搜索名称或编码", span: 8 },
];
const loading = ref(false);
const busy = ref(false);
const editVisible = ref(false);
const importVisible = ref(false);
const editingId = ref<number | null>(null);
const formRef = ref<FormInstance>();
const emptyForm = (parent_id: number | null): CategoryForm => ({
  code: "",
  name: "",
  parent_id,
  sort_order: 0,
  status: 0,
  search_keyword: null,
  search_keywords: [],
  source: "manual",
  external_id: null,
});
const form = ref<CategoryForm>(emptyForm(null));
const rules: FormRules<CategoryForm> = {
  code: [
    {
      required: true,
      pattern: /^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/,
      message: "请填写有效的固定类目编码",
      trigger: "blur",
    },
  ],
  name: [{ required: true, whitespace: true, message: "请填写类目名称", trigger: "blur" }],
  source: [
    {
      required: true,
      pattern: /^[a-z][a-z0-9_-]*$/,
      message: "来源使用小写英文、数字、下划线或短横线",
      trigger: "blur",
    },
  ],
};
const displayTree = computed(() => {
  const keyword = appliedKeyword.value.toLowerCase();
  function filter(nodes: CategoryNode[]): CategoryNode[] {
    return nodes.flatMap((node) => {
      if (!keyword || `${node.name} ${node.code}`.toLowerCase().includes(keyword)) return [node];
      const children = filter(node.children);
      return children.length ? [{ ...node, children }] : [];
    });
  }
  return filter(tree.value);
});
const parentOptions = computed(() => {
  const excluded = new Set<number>();
  const current = flattenCategories(tree.value).find((node) => node.id === editingId.value);
  if (current) flattenCategories([current]).forEach((node) => excluded.add(node.id));
  function options(nodes: CategoryNode[]): object[] {
    return nodes.map((node) => ({
      ...node,
      label: node.path_names.join(" / "),
      disabled: excluded.has(node.id),
      children: options(node.children),
    }));
  }
  return options(tree.value);
});
const csvText = ref("");
const preview = ref<ImportPreview>();
watch(csvText, () => {
  preview.value = undefined;
});

async function load() {
  loading.value = true;
  try {
    tree.value = (await CategoryAPI.tree()).data.data;
  } finally {
    loading.value = false;
  }
}
function applySearch() {
  appliedKeyword.value = search.value.keyword.trim();
}
function resetSearch() {
  search.value.keyword = "";
  applySearch();
}
function openCreate(parent: number | null) {
  editingId.value = null;
  form.value = emptyForm(parent);
  formRef.value?.clearValidate();
  editVisible.value = true;
}
function formFor(node: CategoryNode): CategoryForm {
  const parent = flattenCategories(tree.value).find((item) => item.code === node.parent_code);
  return {
    code: node.code,
    name: node.name,
    parent_id: parent?.id ?? null,
    status: node.status,
    sort_order: node.sort_order,
    search_keyword: node.search_keyword,
    search_keywords: [...categoryKeywords(node)],
    source: node.source,
    external_id: node.external_id,
  };
}
function openEdit(id: number) {
  const node = flattenCategories(tree.value).find((item) => item.id === id);
  if (!node) return;
  editingId.value = node.id;
  form.value = formFor(node);
  formRef.value?.clearValidate();
  editVisible.value = true;
}
async function submit() {
  if (busy.value || !(await formRef.value?.validate().catch(() => false))) return;
  busy.value = true;
  try {
    if (editingId.value) await CategoryAPI.update(editingId.value, form.value);
    else await CategoryAPI.create(form.value);
    editVisible.value = false;
    await load();
  } finally {
    busy.value = false;
  }
}
async function toggle(id: number) {
  const node = flattenCategories(tree.value).find((item) => item.id === id);
  if (!node) return;
  if (busy.value) return;
  const confirmed = await ElMessageBox.confirm(
    node.status === 0
      ? "停用后，该类目及其下级不能用于新建研究。是否继续？"
      : "是否启用此类目？上级如仍停用，该类目仍不能用于新建研究。",
    "确认状态"
  ).catch(() => false);
  if (!confirmed) return;
  busy.value = true;
  try {
    await CategoryAPI.update(node.id, { ...formFor(node), status: node.status === 0 ? 1 : 0 });
    await load();
  } finally {
    busy.value = false;
  }
}
async function remove(id: number) {
  if (busy.value) return;
  const confirmed = await ElMessageBox.confirm(
    "仅能删除没有子类目且没有任务引用的类目。是否继续？",
    "删除类目"
  ).catch(() => false);
  if (!confirmed) return;
  busy.value = true;
  try {
    await CategoryAPI.remove(id);
    await load();
  } finally {
    busy.value = false;
  }
}
async function readCsv(file: UploadFile) {
  preview.value = undefined;
  if (!file.raw) return;
  if (file.raw.size > 2_000_000) {
    ElMessage.error("CSV 文件不能超过 2 MB");
    return;
  }
  csvText.value = await file.raw.text();
}
async function previewImport() {
  if (busy.value) return;
  preview.value = undefined;
  busy.value = true;
  try {
    preview.value = (await CategoryAPI.preview(csvText.value)).data.data;
  } finally {
    busy.value = false;
  }
}
async function applyImport() {
  if (busy.value || !preview.value) return;
  busy.value = true;
  try {
    await CategoryAPI.apply(csvText.value, preview.value.preview_hash);
    importVisible.value = false;
    preview.value = undefined;
    await load();
  } catch (error) {
    preview.value = undefined;
    throw error;
  } finally {
    busy.value = false;
  }
}
async function downloadTemplate() {
  const response = await CategoryAPI.template();
  const url = URL.createObjectURL(response.data);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = "selection-categories.csv";
  anchor.click();
  URL.revokeObjectURL(url);
}
onMounted(load);
</script>
