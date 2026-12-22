import { flushPromises, mount } from "@vue/test-utils";
import ElementPlus from "element-plus";
import { expect, it, vi } from "vitest";
import api from "@/api/module_ecommerce/order_processing";
import ReceiverMobile from "./ReceiverMobile.vue";

vi.mock("@/api/module_ecommerce/order_processing", () => ({ default: { receiverMobile: vi.fn() } }));

it("限时展示，复制重新请求，切换订单后丢弃旧响应", async () => {
  vi.useFakeTimers();
  const row = { sid: "sale", mobile_masked: "130****0000" };
  const value = "13" + "0".repeat(9);
  const response = { data: { data: value } };
  const writeText = vi.fn();
  vi.stubGlobal("navigator", { clipboard: { writeText } });
  const wrapper = mount(ReceiverMobile, {
    props: { row, purchaseKey: "purchase" },
    global: { plugins: [ElementPlus], directives: { hasPerm: () => {} } },
  });
  try {
    const request = vi.mocked(api.receiverMobile);
    request.mockResolvedValue(response as Awaited<ReturnType<typeof api.receiverMobile>>);
    const view = () => wrapper.get('[aria-label="查看手机号"]').trigger("click");
    expect(wrapper.text()).toContain(row.mobile_masked);
    expect(request).not.toHaveBeenCalled();
    await view();
    await flushPromises();
    expect(wrapper.text()).toContain(value);
    await vi.advanceTimersByTimeAsync(30000);
    expect(wrapper.text()).not.toContain(value);
    await wrapper.get('[aria-label="复制手机号"]').trigger("click");
    await flushPromises();
    expect(request).toHaveBeenLastCalledWith("sale", "purchase", "copy");
    expect(writeText).toHaveBeenCalledWith(value);
    expect(wrapper.text()).not.toContain(value);
    let finish!: () => void;
    request.mockImplementationOnce(() => new Promise(resolve => {
      finish = () => resolve(response as Awaited<ReturnType<typeof api.receiverMobile>>);
    }));
    await view();
    await wrapper.setProps({ row: { ...row, sid: "other" } });
    finish();
    await flushPromises();
    expect(wrapper.text()).not.toContain(value);
  } finally {
    wrapper.unmount();
    vi.unstubAllGlobals();
    vi.useRealTimers();
  }
});
