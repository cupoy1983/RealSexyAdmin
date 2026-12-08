import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { computed, defineComponent, onMounted, ref } from "vue";
import PlanTab from "./PlanTab.vue";

const request = vi.hoisted(() => vi.fn());
vi.mock("@utils", () => ({ request }));
const Container = defineComponent({ template: "<div><slot /><slot name='header' /></div>" });
const Form = defineComponent({
  emits: ["submit"],
  template: "<form @submit.prevent='$emit(\"submit\", $event)'><slot /></form>",
});
const TreeSelect = defineComponent({
  props: { modelValue: Array, checkStrictly: Boolean, data: Array },
  emits: ["update:modelValue"],
  template: "<div />",
});
const Switch = defineComponent({
  props: ["modelValue"],
  emits: ["update:modelValue"],
  template: "<div />",
});
const saved = {
  revision: 0,
  enabled: false,
  daily_target: 1000,
  category_ids: [],
  business_day: "2026-11-24",
  timezone: "Asia/Shanghai",
  unique_products: 20,
  raw_observations: 21,
  duplicates: 1,
  remaining: 980,
  state: "disabled",
  paused_reason: null,
  active_task_id: null,
  categories: [],
};

beforeEach(() => {
  vi.clearAllMocks();
  for (const [name, value] of Object.entries({ computed, onMounted, ref }))
    vi.stubGlobal(name, value);
  vi.stubGlobal("ElMessage", { warning: vi.fn(), success: vi.fn() });
  request.mockImplementation(({ url, method, data }) => {
    if (url.endsWith("/tree"))
      return Promise.resolve({
        data: {
          data: [
            { id: 1, name: "Fixture", selectable: true, search_keyword: "fixture", children: [] },
            {
              id: 2,
              name: "Parent fixture",
              selectable: true,
              search_keyword: "parent fixture",
              children: [
                {
                  id: 3,
                  name: "Child fixture",
                  selectable: true,
                  search_keyword: "child fixture",
                  children: [],
                },
              ],
            },
          ],
        },
      });
    return Promise.resolve({
      data: { data: method === "put" ? { ...saved, ...data, revision: 1 } : { ...saved } },
    });
  });
});
afterEach(() => vi.unstubAllGlobals());

function render() {
  return mount(PlanTab, {
    global: {
      directives: { loading: () => {} },
      stubs: {
        ElCard: Container,
        ElSpace: Container,
        ElTag: Container,
        ElDescriptions: Container,
        ElDescriptionsItem: Container,
        ElFormItem: Container,
        ElForm: Form,
        ElTreeSelect: TreeSelect,
        ElSwitch: Switch,
        ElButton: Container,
        ElAlert: true,
        ElInputNumber: true,
        ElTable: true,
        ElTableColumn: true,
      },
    },
  });
}

it("不自动选类目或启用，人工勾选后才保存精确节点及版本", async () => {
  const wrapper = render();
  await flushPromises();
  const tree = wrapper.findComponent(TreeSelect);
  expect(tree.props("modelValue")).toEqual([]);
  expect(tree.props("checkStrictly")).toBe(true);
  expect(tree.props("data")).toEqual(
    expect.arrayContaining([
      expect.objectContaining({ id: 2, label: "Parent fixture（父类目）", disabled: true }),
    ])
  );
  expect(request.mock.calls.filter(([call]) => call.method === "put")).toHaveLength(0);
  tree.vm.$emit("update:modelValue", [1]);
  wrapper.findComponent(Switch).vm.$emit("update:modelValue", true);
  await wrapper.find("form").trigger("submit");
  await flushPromises();
  const put = request.mock.calls.find(([call]) => call.method === "put")?.[0];
  expect(put.data).toEqual({ revision: 0, enabled: true, daily_target: 1000, category_ids: [1] });
  wrapper.unmount();
});

it("未选类目时阻止启用提交，避免误启用全部类目", async () => {
  const wrapper = render();
  await flushPromises();
  wrapper.findComponent(Switch).vm.$emit("update:modelValue", true);
  await wrapper.find("form").trigger("submit");
  await flushPromises();
  expect(request.mock.calls.filter(([call]) => call.method === "put")).toHaveLength(0);
  expect(ElMessage.warning).toHaveBeenCalledWith("请先勾选参与自动采集的类目");
  wrapper.unmount();
});
