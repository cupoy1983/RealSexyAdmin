<template>
  <div class="app-container">
    <el-card shadow="never">
      <template #header>
        <div class="bar">
          <strong>类目映射</strong>
          <el-select
            v-model="platform"
            aria-label="目标平台"
            style="width: 178px"
            :disabled="busy || visible || syncing"
            @change="load"
          >
            <el-option v-for="(label, key) in platforms" :key="key" :label="label" :value="key" />
          </el-select>
          <template v-if="platform === 'aliexpress_full'">
            <el-button
              v-hasPerm="[permission]"
              :disabled="busy"
              :loading="syncing"
              @click="syncCatalog"
              >{{ syncing ? "同步中 · " + syncedCount + " 个节点" : "同步平台类目" }}</el-button
            >
            <span>{{ tree.paths.size }} 个末级类目</span>
          </template>
          <el-button :disabled="busy || !filtered.length" @click="exportSheet"
            >导出 Excel</el-button
          >
          <el-button
            v-hasPerm="[permission]"
            :disabled="busy || !rows.length"
            @click="file?.click()"
            >导入 Excel</el-button
          >
          <input ref="file" hidden type="file" accept=".xlsx" @change="importSheet" />
        </div>
      </template>
      <div class="bar">
        <el-input
          v-model="keyword"
          clearable
          style="width: 340px"
          placeholder="搜索类目、编码、平台路径或 ID"
        />
        <el-checkbox v-model="missing">只显示未配置类目</el-checkbox>
        <span>共 {{ filtered.length }} 项</span>
        <el-button :loading="busy" @click="load">刷新</el-button>
      </div>
      <p>
        {{
          platform === "coupang"
            ? "Coupang 目前仅维护类目映射，尚未开放刊登。"
            : "未配置或停用时使用店小秘推荐分类。"
        }}导出当前筛选结果，填写后可批量导入。
      </p>
      <el-table
        v-loading="busy"
        :data="filtered"
        row-key="code"
        height="calc(100vh - 340px)"
        border
      >
        <el-table-column prop="name" label="产品库类目" min-width="210" />
        <el-table-column prop="code" label="类目编码" min-width="145" />
        <el-table-column :label="platformName + '分类'" min-width="260">
          <template #default="{ row }"
            ><div v-for="target in targets(row as Row)" :key="target.leaf_id">
              {{ target.path || "—" }} {{ target.leaf_id ? "(" + target.leaf_id + ")" : "" }}
            </div></template
          >
        </el-table-column>
        <el-table-column label="状态" width="100">
          <template #default="{ row }">
            <el-tag :type="row.enabled ? 'success' : 'info'">{{
              !row.path ? "未配置" : row.enabled ? "启用" : "停用"
            }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column label="操作" width="88" fixed="right">
          <template #default="{ row }">
            <el-button v-hasPerm="[permission]" link type="primary" @click="edit(row as Row)"
              >编辑</el-button
            >
          </template>
        </el-table-column>
      </el-table>
    </el-card>
    <el-dialog v-model="visible" :title="'编辑类目映射 · ' + platformName" width="650px">
      <el-form label-width="130px">
        <el-form-item label="产品库类目">{{ current.name }}</el-form-item>
        <template v-if="platform === 'aliexpress_full'">
          <el-form-item label="平台分类" required>
            <el-cascader
              v-if="visible"
              :key="selectedIds.join(',')"
              :options="tree.roots"
              :props="{ emitPath: false }"
              placeholder="逐级添加一个类目"
              @change="appendLeaf"
            />
            <el-select-v2
              v-if="visible"
              v-model="selectedIds"
              style="width: 100%"
              multiple
              filterable
              clearable
              :options="leafOptions"
              placeholder="搜索分类路径或 ID，可多选"
            />
            <small>多个候选时，AI 根据商品标题和规格从中选择一项。</small>
          </el-form-item>
          <el-form-item label="末级类目 ID">
            <el-input
              :model-value="selectedIds.join(', ')"
              readonly
              placeholder="选择分类后自动填写"
            />
          </el-form-item>
          <el-form-item label="中文分类路径">
            <div v-for="id in selectedIds" :key="id" style="width: 100%">
              {{ tree.paths.get(id) || "无效类目，请重新选择" }}（{{ id }}）
            </div>
          </el-form-item>
        </template>
        <template v-else>
          <el-form-item label="平台分类" required>
            <el-input
              v-model.trim="current.path"
              maxlength="512"
              placeholder="完整中文路径，用 > 分隔各级类目"
            />
          </el-form-item>
          <el-form-item label="末级类目 ID"
            ><el-input v-model.trim="current.leaf_id" maxlength="64" placeholder="可选"
          /></el-form-item>
        </template>
        <el-form-item label="启用"><el-switch v-model="current.enabled" /></el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="visible = false">取消</el-button>
        <el-button type="primary" :loading="busy" @click="submit">保存</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, shallowRef } from "vue";
import { ElMessage, ElMessageBox } from "element-plus";
import { request } from "@utils";

defineOptions({ name: "ProductCategoryMapping" });
const platforms = { aliexpress_full: "速卖通全托管", coupang: "Coupang" } as const;
const platform = ref<keyof typeof platforms>("aliexpress_full");
const platformName = computed(() => platforms[platform.value]);
type Row = {
  code: string;
  name: string;
  path?: string;
  leaf_id?: string;
  choices?: { path: string; leaf_id: string }[];
  enabled?: boolean;
};
const permission = "module_product:category_mapping:update";
const url = "/product/dianxiaomi/workflow/category-mappings";
const rows = ref<Row[]>([]),
  current = ref<Row>({ code: "", name: "" });
type Catalog = Record<string, [string, string, boolean]>;
type Option = { label: string; value: string; children?: Option[]; disabled?: boolean };
const catalogUrl = "/product/dianxiaomi/workflow/category-catalog";
const nodes = shallowRef<Catalog>({});
const syncing = ref(false);
const syncedCount = ref(0);
let disposed = false;
onUnmounted(() => {
  disposed = true;
});
const tree = computed(() => {
  const byId = new Map<string, Option>();
  const roots: Option[] = [];
  const paths = new Map<string, string>();
  const ids = new Map<string, string>();
  const entries = Object.entries(nodes.value);
  for (const [id, [, label]] of entries) byId.set(id, { value: id, label });
  for (const [id, [parent, label, leaf]] of entries) {
    const option = byId.get(id)!;
    if (parent === "0") roots.push(option);
    else {
      const ancestor = byId.get(parent)!;
      (ancestor.children ??= []).push(option);
    }
    if (leaf) {
      const names = [label];
      let currentId = parent;
      while (currentId !== "0") {
        const node = nodes.value[currentId]!;
        names.unshift(node[1]);
        currentId = node[0];
      }
      const path = names.join(" > ");
      paths.set(id, path);
      ids.set(path, ids.has(path) ? "" : id);
    }
  }
  for (const [id, path] of paths) {
    const option = byId.get(id)!;
    if (!ids.get(path)) option.label += " (" + id + ")";
  }
  for (const [id, option] of byId)
    if (!nodes.value[id]?.[2] && !option.children) option.disabled = true;
  return { roots, paths, ids };
});
const selectedIds = ref<string[]>([]);
function appendLeaf(id: unknown) {
  if (typeof id === "string" && !selectedIds.value.includes(id)) selectedIds.value.push(id);
}
const leafOptions = computed(() =>
  Array.from(tree.value.paths, ([value, path]) => ({
    value,
    label: path + " (" + value + ")",
  }))
);
function targets(row: Row): Row[] {
  return row.choices?.length ? row.choices.map((item) => ({ ...row, ...item })) : [row];
}
async function loadCatalog() {
  const result = await request<ApiResponse<{ nodes: Catalog }>>({ url: catalogUrl, method: "get" });
  nodes.value = result.data.data?.nodes ?? {};
}
async function syncCatalog() {
  if (syncing.value) return;
  syncing.value = true;
  syncedCount.value = 0;
  try {
    let start = true;
    while (!disposed) {
      const result = await request<ApiResponse<{ state: string; count: number; message?: string }>>(
        { url: catalogUrl + "/sync", method: "post", params: { start } }
      );
      const status = result.data.data;
      if (!status || status.state !== "running") {
        if (status?.state === "done") {
          await load();
          ElMessage.success("已同步 " + tree.value.paths.size + " 个末级类目");
        } else ElMessage.error(status?.message || "同步中断，请重新同步");
        return;
      }
      syncedCount.value = status.count;
      start = false;
      await new Promise((resolve) => setTimeout(resolve, 4000));
    }
  } finally {
    syncing.value = false;
  }
}
const keyword = ref(""),
  missing = ref(false),
  visible = ref(false),
  busy = ref(false);
const file = ref<HTMLInputElement>();
const filtered = computed(() =>
  rows.value.filter(
    (r) =>
      (!missing.value || !r.path) &&
      [r.code, r.name, ...targets(r).flatMap((t) => [t.path, t.leaf_id])]
        .join(" ")
        .toLowerCase()
        .includes(keyword.value.trim().toLowerCase())
  )
);
async function load() {
  busy.value = true;
  rows.value = [];
  try {
    if (platform.value === "aliexpress_full") await loadCatalog();
    rows.value =
      (
        await request<ApiResponse<Row[]>>({
          url,
          method: "get",
          params: { platform: platform.value },
        })
      ).data.data ?? [];
  } finally {
    busy.value = false;
  }
}
onMounted(load);
function edit(row: Row) {
  current.value = { enabled: true, ...row };
  if (platform.value === "aliexpress_full" && !row.leaf_id && row.path)
    current.value.leaf_id = tree.value.ids.get(row.path);
  selectedIds.value = targets(current.value)
    .map((t) => t.leaf_id || "")
    .filter(Boolean);
  visible.value = true;
}
function rule(row: Row) {
  const path = row.path?.split(/[>＞]/).map((x) => x.trim()) ?? [];
  if (platform.value === "aliexpress_full") {
    const id = row.leaf_id || tree.value.ids.get(path.join(" > "));
    const canonical = id && tree.value.paths.get(id);
    if (!id || !canonical) throw Error(row.code + " 请选择有效的末级类目或输入 ID");
    return {
      platform: platform.value,
      code: row.code,
      path: canonical,
      leaf_id: id,
      enabled: !!row.enabled,
    };
  }
  if (path.length < 2 || path.some((x) => !x)) throw Error(row.code + " 请填写完整分类路径");
  return {
    platform: platform.value,
    code: row.code,
    path: path.join(" > "),
    leaf_id: row.leaf_id || "",
    enabled: !!row.enabled,
  };
}
async function save(data: ReturnType<typeof rule>[]) {
  busy.value = true;
  try {
    await request({ url, method: "put", data });
    visible.value = false;
    ElMessage.success("已保存 " + data.length + " 项映射");
    await load();
  } finally {
    busy.value = false;
  }
}
function submit() {
  try {
    if (platform.value === "aliexpress_full") {
      if (!selectedIds.value.length) throw Error("请选择至少一个末级类目");
      return save(selectedIds.value.map((leaf_id) => rule({ ...current.value, leaf_id })));
    }
    return save([rule(current.value)]);
  } catch (e) {
    ElMessage.error(String(e));
  }
}
const headers = computed(() => [
  "类目编码",
  "产品库类目",
  platform.value === "aliexpress_full"
    ? "速卖通完整中文路径（用 > 分隔）"
    : "Coupang 完整路径（用 > 分隔）",
  "末级类目 ID",
  "启用（是/否）",
]);
async function exportSheet() {
  const name = platformName.value;
  const columns = headers.value;
  const exportRows = filtered.value.flatMap(targets);
  const { Workbook } = await import("exceljs");
  const book = new Workbook(),
    sheet = book.addWorksheet(name);
  sheet.addRow(columns);
  for (const r of exportRows) {
    sheet.addRow([
      r.code,
      r.name,
      r.path || "",
      r.leaf_id || "",
      r.enabled === false ? "否" : "是",
    ]);
  }
  sheet.columns.forEach((col, i) => {
    col.width = [26, 44, 64, 22, 16][i];
    col.alignment = { wrapText: true };
  });
  sheet.getColumn(4).numFmt = "@";
  sheet.getRow(1).font = { bold: true };
  const a = document.createElement("a");
  a.href = URL.createObjectURL(new Blob([await book.xlsx.writeBuffer()]));
  a.download = name + "类目映射.xlsx";
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 1000);
}
async function importSheet() {
  const el = file.value,
    input = el?.files?.[0];
  if (!el || !input) return;
  el.value = "";
  busy.value = true;
  try {
    if (input.size > 5 * 1024 * 1024) throw Error("文件超过 5 MB");
    const { Workbook } = await import("exceljs");
    const book = new Workbook();
    await book.xlsx.load(await input.arrayBuffer());
    const sheet = book.worksheets[0];
    if (
      !sheet ||
      sheet.name !== platformName.value ||
      sheet.columnCount !== headers.value.length ||
      headers.value.some((h, i) => sheet.getRow(1).getCell(i + 1).text !== h)
    )
      throw Error("请使用当前平台导出的模板：" + platformName.value);
    const data: ReturnType<typeof rule>[] = [];
    const seen = new Set<string>();
    sheet.eachRow((r, i) => {
      if (i === 1) return;
      const [code = "", name = "", path = "", leaf_id = "", flag = ""] = headers.value.map((_, j) =>
        r.getCell(j + 1).text.trim()
      );
      if (!path && !leaf_id) return;
      const item = rule({ code, name, path, leaf_id, enabled: flag === "是" });
      const key = JSON.stringify([code, item.leaf_id]);
      if (
        seen.has(key) ||
        !rows.value.some((x) => x.code === code && x.name === name) ||
        !["是", "否"].includes(flag)
      )
        throw Error("第 " + i + " 行类目重复、名称不符或启用值错误");
      seen.add(key);
      data.push(item);
    });
    if (!data.length) throw Error("没有已填写的映射");
    await ElMessageBox.confirm(
      platformName.value +
        " 将写入 " +
        data.length +
        " 条映射，并替换这些类目的原有类目映射。空白分类不会清除已有配置。",
      "确认导入"
    );
    await save(data);
  } catch (e) {
    if (e !== "cancel" && e !== "close") ElMessage.error(String(e));
  } finally {
    busy.value = false;
  }
}
</script>
<style scoped>
.bar {
  display: flex;
  align-items: center;
  gap: 12px;
  margin-bottom: 10px;
}
p {
  color: var(--el-text-color-secondary);
  font-size: 13px;
}
</style>
