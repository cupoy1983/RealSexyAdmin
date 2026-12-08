import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { computed, defineComponent, nextTick, onMounted, ref, watch } from "vue";
import { ElForm, ElFormItem } from "element-plus";
import ResearchTab from "./ResearchTab.vue";

const request = vi.hoisted(() => vi.fn());
vi.mock("@utils", () => ({ request }));

const Container = defineComponent({ template: "<div><slot /></div>" });
const Dialog = defineComponent({
  props: ["modelValue"],
  template: "<div v-if='modelValue'><slot /><slot name='footer' /></div>",
});
const Input = defineComponent({
  props: ["modelValue"],
  emits: ["update:modelValue"],
  template:
    "<input :value='modelValue' @input='$emit(\"update:modelValue\", $event.target.value)' />",
});
const TreeSelect = defineComponent({
  name: "ElTreeSelect",
  props: ["modelValue", "data"],
  emits: ["update:modelValue"],
  template: "<div />",
});
const Button = defineComponent({
  props: ["loading"],
  emits: ["click"],
  template: "<button :disabled='loading' @click='$emit(\"click\")'><slot /></button>",
});

function category(id: number, keyword: string | null) {
  return {
    id,
    code: `fixture_${id}`,
    name: `Fixture ${id}`,
    parent_code: null,
    path_names: [`Fixture ${id}`],
    sort_order: 0,
    status: 0,
    search_keyword: keyword,
    source: "manual",
    external_id: null,
    selectable: true,
    children: [],
  };
}

beforeEach(() => {
  vi.clearAllMocks();
  for (const [name, value] of Object.entries({ computed, nextTick, onMounted, ref, watch }))
    vi.stubGlobal(name, value);
  request.mockImplementation(({ url }) => {
    if (url.endsWith("/tree"))
      return Promise.resolve({
        data: { data: [category(1, null), category(2, "fixture default")] },
      });
    if (url.endsWith("/list")) return Promise.resolve({ data: { data: { items: [], total: 0 } } });
    if (url.endsWith("/create"))
      return Promise.reject(new Error("请填写搜索关键词，或先在所选类目中配置默认关键词"));
    throw new Error("Unexpected request");
  });
});
afterEach(() => vi.unstubAllGlobals());

async function openForm() {
  const errors = vi.fn();
  const wrapper = mount(ResearchTab, {
    global: {
      config: { errorHandler: errors },
      directives: { loading: {}, hasPerm: {} },
      components: { ElForm, ElFormItem },
      stubs: {
        FaSearchBar: true,
        ElCard: Container,
        ElSpace: Container,
        ElText: Container,
        ElButton: Button,
        ElTable: true,
        ElTableColumn: true,
        FaPagination: true,
        ElDialog: Dialog,
        ElTreeSelect: TreeSelect,
        ElInput: Input,
        ElInputNumber: true,
        ElAlert: true,
        ElDrawer: true,
        ElDescriptionsItem: true,
        ElDescriptions: true,
        ElEmpty: true,
        ElLink: true,
        ElCollapseItem: true,
        ElCollapse: true,
      },
    },
  });
  await flushPromises();
  await wrapper
    .findAll("button")
    .find((button) => button.text() === "新建类目研究")!
    .trigger("click");
  await flushPromises();
  return { wrapper, errors };
}

function createCalls() {
  return request.mock.calls.filter(([config]) => config.url.endsWith("/create"));
}

describe("类目研究关键词与业务错误", () => {
  it("一个类目的多条默认词可选第二条，只创建一个手动任务", async () => {
    const previous = request.getMockImplementation()!;
    request.mockImplementation((config) => {
      if (config.url.endsWith("/tree"))
        return Promise.resolve({
          data: {
            data: [
              {
                ...category(2, "first fixture"),
                search_keywords: ["first fixture", "second fixture"],
              },
            ],
          },
        });
      if (config.url.endsWith("/create")) return Promise.resolve({ data: { data: {} } });
      return previous(config);
    });
    const { wrapper, errors } = await openForm();
    wrapper.findComponent(TreeSelect).vm.$emit("update:modelValue", 2);
    await flushPromises();
    await wrapper
      .findAll("button")
      .find((button) => button.text() === "second fixture")!
      .trigger("click");
    await wrapper
      .findAll("button")
      .find((button) => button.text() === "创建并等待采集")!
      .trigger("click");
    await flushPromises();
    expect(createCalls()).toHaveLength(1);
    expect(createCalls()[0]![0].data).toMatchObject({ category_id: 2, keyword: "second fixture" });
    expect(errors).not.toHaveBeenCalled();
    wrapper.unmount();
  });
  it.each(["", "   "])("没有类目默认词时在表单强制填写，空白输入不发请求：%j", async (keyword) => {
    const { wrapper, errors } = await openForm();
    wrapper.findComponent(TreeSelect).vm.$emit("update:modelValue", 1);
    await flushPromises();
    await wrapper.findAllComponents(Input)[0]!.find("input").setValue(keyword);
    await wrapper
      .findAll("button")
      .find((button) => button.text() === "创建并等待采集")!
      .trigger("click");
    await flushPromises();
    expect(createCalls()).toHaveLength(0);
    await vi.waitFor(() => expect(wrapper.text()).toContain("请填写搜索关键词"));
    expect(errors).not.toHaveBeenCalled();
    wrapper.unmount();
  });

  it("服务端拒绝时保留输入，不冒泡为组件异常，仍可修改后重试", async () => {
    const { wrapper, errors } = await openForm();
    wrapper.findComponent(TreeSelect).vm.$emit("update:modelValue", 1);
    await flushPromises();
    await wrapper.findAllComponents(Input)[0]!.find("input").setValue("fixture keyword");
    await wrapper
      .findAll("button")
      .find((button) => button.text() === "创建并等待采集")!
      .trigger("click");
    await flushPromises();
    expect(createCalls()).toHaveLength(1);
    expect(errors).not.toHaveBeenCalled();
    expect(wrapper.findAllComponents(Input)[0]!.props("modelValue")).toBe("fixture keyword");
    expect(
      wrapper
        .findAll("button")
        .find((button) => button.text() === "创建并等待采集")!
        .attributes("disabled")
    ).toBeUndefined();
    const previous = request.getMockImplementation()!;
    request.mockImplementation((config) =>
      config.url.endsWith("/create") ? Promise.resolve({ data: { data: {} } }) : previous(config)
    );
    await wrapper.findAllComponents(Input)[0]!.find("input").setValue("corrected keyword");
    await wrapper
      .findAll("button")
      .find((button) => button.text() === "创建并等待采集")!
      .trigger("click");
    await flushPromises();
    expect(createCalls()).toHaveLength(2);
    expect(createCalls()[1]![0].data.keyword).toBe("corrected keyword");
    expect(errors).not.toHaveBeenCalled();
    wrapper.unmount();
  });

  it("已有默认关键词时允许留空，由后台使用默认值", async () => {
    const { wrapper, errors } = await openForm();
    const previous = request.getMockImplementation()!;
    request.mockImplementation((config) =>
      config.url.endsWith("/create") ? Promise.resolve({ data: { data: {} } }) : previous(config)
    );
    wrapper.findComponent(TreeSelect).vm.$emit("update:modelValue", 2);
    await flushPromises();
    expect(wrapper.findAllComponents(Input)[0]!.props("modelValue")).toBe("fixture default");
    await wrapper.findAllComponents(Input)[0]!.find("input").setValue("");
    await wrapper
      .findAll("button")
      .find((button) => button.text() === "创建并等待采集")!
      .trigger("click");
    await flushPromises();
    expect(createCalls()).toHaveLength(1);
    expect(createCalls()[0]![0].data).not.toHaveProperty("keyword");
    expect(errors).not.toHaveBeenCalled();
    wrapper.unmount();
  });
});
