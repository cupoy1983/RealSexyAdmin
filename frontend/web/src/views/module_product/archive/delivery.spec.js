import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { shallowMount } from "@vue/test-utils";
import { computed, reactive, ref } from "vue";
import ElementPlus from "element-plus";

vi.mock("./CaptureSessionDialog.vue", () => ({ default: { render: () => null } }));
vi.mock("./MappingDialog.vue", () => ({ default: { render: () => null } }));
vi.mock("./DianxiaomiWorkflowDialog.vue", () => ({ default: { render: () => null } }));
vi.mock("./components/DeliveryImportDialog.vue", () => ({ default: { render: () => null } }));
vi.mock("@/api/module_product/archive", () => ({
  default: {
    updateItem: vi.fn().mockResolvedValue({}),
    saveDelivery: vi.fn().mockResolvedValue({}),
    getSyncStatus: vi.fn().mockResolvedValue({ data: { data: { stale: false } } }),
    listItems: vi.fn().mockResolvedValue({ data: { data: { items: [], total: 0 } } }),
  },
}));
import ArchiveAPI from "@/api/module_product/archive";
import Archive from "./index.vue";

describe("商品档案编辑的本地与快麦请求", () => {
  let wrapper;
  beforeEach(() => {
    vi.clearAllMocks();
    vi.stubGlobal("ref", ref);
    vi.stubGlobal("reactive", reactive);
    vi.stubGlobal("computed", computed);
    vi.stubGlobal("onMounted", () => {});
    wrapper = shallowMount(Archive, {
      global: {
        plugins: [ElementPlus],
        directives: { hasPerm: {} },
        config: { warnHandler: () => {} },
      },
    });
    wrapper.vm.$.setupState.handleEdit({
      id: 1,
      title: "验证夹具",
      skus: [
        { id: 2, sku_outer_id: "FIXTURE-01", properties_name: "默认", delivery_mode: "unset" },
      ],
    });
  });
  afterEach(() => {
    wrapper?.unmount();
    vi.unstubAllGlobals();
  });
  it("只改发货方式时只保存本地", async () => {
    const state = wrapper.vm.$.setupState;
    state.deliveryModes[2] = "dropship";
    await state.submitEdit();
    expect(ArchiveAPI.saveDelivery).toHaveBeenCalledWith([
      { sku_code: "FIXTURE-01", delivery_mode: "dropship" },
    ]);
    expect(ArchiveAPI.updateItem).not.toHaveBeenCalled();
  });
  it("同时改商品名称时保留原快麦保存，且不向其传本地字段", async () => {
    const state = wrapper.vm.$.setupState;
    state.editForm.title = "修改名称";
    state.deliveryModes[2] = "self";
    await state.submitEdit();
    expect(ArchiveAPI.updateItem).toHaveBeenCalledOnce();
    expect(JSON.stringify(ArchiveAPI.updateItem.mock.calls[0])).not.toContain("delivery_mode");
    expect(ArchiveAPI.saveDelivery).toHaveBeenCalledOnce();
  });
});
