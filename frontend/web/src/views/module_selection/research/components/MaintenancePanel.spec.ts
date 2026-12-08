import { beforeEach, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { defineComponent } from "vue";
import MaintenancePanel from "./MaintenancePanel.vue";

const request = vi.hoisted(() => vi.fn());
const warning = vi.hoisted(() => vi.fn());
vi.mock("@utils", () => ({ request }));
vi.mock("element-plus", () => ({ ElMessage: { warning, success: vi.fn() } }));
const Container = defineComponent({ template: "<div><slot /></div>" });
const Form = defineComponent({
  emits: ["submit"],
  template: "<form @submit.prevent=\"$emit('submit', $event)\"><slot /></form>",
});
const NumberField = defineComponent({
  props: ["modelValue"],
  emits: ["update:modelValue"],
  template:
    '<input :value="modelValue" @input="$emit(\'update:modelValue\', Number($event.target.value))" />',
});
const Selection = defineComponent({
  props: ["modelValue"],
  emits: ["update:modelValue"],
  template: "<div><slot /></div>",
});
const SwitchField = defineComponent({ ...Selection, name: "SwitchField" });
const Button = defineComponent({
  props: ["nativeType"],
  template: "<button :type=\"nativeType || 'button'\"><slot /></button>",
});
beforeEach(() => {
  vi.clearAllMocks();
  request.mockImplementation(({ method, data }) =>
    Promise.resolve({
      data: {
        data: {
          revision: 0,
          enabled: true,
          category_ids: [1],
          focus_hours: 24,
          candidate_hours: 168,
          ordinary_hours: 720,
          max_retries: 3,
          selected_categories: [{ id: 1, name: "Selected class" }],
          ...(method === "put" ? { ...data, revision: 1 } : {}),
        },
      },
    })
  );
});
function render() {
  return mount(MaintenancePanel, {
    global: {
      directives: { loading: () => {} },
      stubs: {
        ElCard: Container,
        ElAlert: true,
        ElSpace: Container,
        ElText: Container,
        ElTag: Container,
        ElForm: Form,
        ElFormItem: Container,
        ElInputNumber: NumberField,
        ElSelect: Selection,
        ElOption: true,
        ElSwitch: SwitchField,
        ElButton: Button,
      },
    },
  });
}
it("将页面天数转换为小时，并只提交已选维护类目与配置字段", async () => {
  const wrapper = render();
  await flushPromises();
  expect(wrapper.findAll("input").map((node) => node.element.value)).toEqual(["1", "7", "30", "3"]);
  await wrapper.findAll("input")[0]!.setValue("2");
  await wrapper.find("form").trigger("submit");
  await flushPromises();
  expect(request.mock.calls.find(([call]) => call.method === "put")?.[0].data).toEqual({
    revision: 0,
    enabled: true,
    category_ids: [1],
    focus_hours: 48,
    candidate_hours: 168,
    ordinary_hours: 720,
    max_retries: 3,
  });
  wrapper.unmount();
});
it("启用维护但没有选择类目时不发出保存请求", async () => {
  const wrapper = render();
  await flushPromises();
  wrapper.findComponent(Selection).vm.$emit("update:modelValue", []);
  await wrapper.find("form").trigger("submit");
  await flushPromises();
  expect(warning).toHaveBeenCalled();
  expect(request.mock.calls.some(([call]) => call.method === "put")).toBe(false);
  wrapper.unmount();
});
