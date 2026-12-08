import { beforeEach, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { defineComponent } from "vue";
import ProductTab from "./ProductTab.vue";

const request = vi.hoisted(() => vi.fn());
vi.mock("@utils", () => ({ request }));
vi.mock("element-plus", () => ({ ElMessage: { warning: vi.fn(), success: vi.fn() } }));
const Container = defineComponent({ template: "<div><slot /><slot name='header' /></div>" });
const Button = defineComponent({
  props: ["disabled", "nativeType"],
  template: "<button :disabled='disabled' :type='nativeType || \"button\"'><slot /></button>",
});
const Form = defineComponent({
  emits: ["submit"],
  template: "<form @submit.prevent='$emit(\"submit\", $event)'><slot /></form>",
});
const Field = defineComponent({
  props: ["modelValue"],
  emits: ["update:modelValue"],
  template: "<div />",
});
const InputField = defineComponent({ ...Field, name: "InputField" });
const TreeField = defineComponent({ ...Field, name: "TreeField" });
const SwitchField = defineComponent({ ...Field, name: "SwitchField" });
const Table = defineComponent({
  props: ["data"],
  emits: ["selection-change"],
  template: "<div />",
});
const Pagination = defineComponent({ emits: ["current-change"], template: "<div />" });
beforeEach(() => {
  vi.clearAllMocks();
  request.mockImplementation(({ url, method, data }) =>
    Promise.resolve({
      data: {
        data: url.endsWith("/tree")
          ? [{ id: 1, name: "Fixture", selectable: true, children: [] }]
          : method === "put"
            ? { ...data, revision: 1 }
            : url.endsWith("/watches")
              ? []
              : { items: [], total: 0 },
      },
    })
  );
});
function render() {
  return mount(ProductTab, {
    global: {
      directives: { loading: () => {} },
      stubs: {
        ElCard: Container,
        ElAlert: true,
        ElTabs: Container,
        ElTabPane: Container,
        ElForm: Form,
        ElFormItem: Container,
        ElInput: InputField,
        ElInputNumber: Field,
        ElTreeSelect: TreeField,
        ElSelect: Field,
        ElOption: true,
        ElSwitch: SwitchField,
        ElSpace: Container,
        ElButton: Button,
        ElTable: Table,
        ElTableColumn: true,
        ElPagination: Pagination,
        ElDialog: Container,
      },
    },
  });
}
it("查询保留配送条件，刷新后清除比较选择，防止比较旧页商品", async () => {
  const wrapper = render();
  await flushPromises();
  expect(
    request.mock.calls.find(([call]) => call.url.endsWith("/products"))?.[0].params.postal_code
  ).toBe("10001");
  const compare = () =>
    wrapper.findAll("button").find((button) => button.text().startsWith("比较所选"))!;
  expect(compare().attributes("disabled")).toBeDefined();
  wrapper
    .findAllComponents(Table)[0]!
    .vm.$emit("selection-change", [{ asin: "A000000001" }, { asin: "A000000002" }]);
  await flushPromises();
  expect(compare().attributes("disabled")).toBeUndefined();
  await wrapper
    .findAll("button")
    .find((button) => button.text() === "刷新")!
    .trigger("click");
  await flushPromises();
  expect(compare().attributes("disabled")).toBeDefined();
  wrapper.unmount();
});
it("新增跟踪默认停用，只有明确启用并保存后才提交", async () => {
  const wrapper = render();
  await flushPromises();
  await wrapper
    .findAll("button")
    .find((button) => button.text() === "新增竞品跟踪")!
    .trigger("click");
  const inputs = wrapper.findAllComponents(InputField);
  const toggle = wrapper.findComponent(SwitchField);
  expect(toggle.props("modelValue")).toBe(false);
  inputs.at(-2)!.vm.$emit("update:modelValue", "A000000001");
  inputs.at(-1)!.vm.$emit("update:modelValue", "10001");
  wrapper.findAllComponents(TreeField).at(-1)!.vm.$emit("update:modelValue", 1);
  toggle.vm.$emit("update:modelValue", true);
  expect(request.mock.calls.filter(([call]) => call.method === "put")).toHaveLength(0);
  await wrapper.findAll("form").at(-1)!.trigger("submit");
  await flushPromises();
  expect(request.mock.calls.find(([call]) => call.method === "put")?.[0].data).toEqual({
    asin: "A000000001",
    postal_code: "10001",
    category_id: 1,
    enabled: true,
    interval_hours: 24,
    revision: 0,
  });
  wrapper.unmount();
});
