import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { defineComponent } from "vue";
import AssistancePanel from "./AssistancePanel.vue";

const api = vi.hoisted(() => ({ assistance: vi.fn(), control: vi.fn() }));
vi.mock("@/api/module_selection/research", () => ({ default: api }));
const Container = defineComponent({ template: "<div><slot /></div>" });
const Button = defineComponent({
  props: ["disabled"],
  emits: ["click"],
  template: '<button :disabled="disabled" @click="$emit(\'click\')"><slot /></button>',
});
function open() {
  return mount(AssistancePanel, {
    props: { taskId: 1, runId: 2 },
    global: {
      stubs: {
        ElCard: Container,
        ElSpace: Container,
        ElText: Container,
        ElAlert: true,
        ElButton: Button,
        ElInput: true,
      },
    },
  });
}
beforeEach(() => {
  vi.useFakeTimers();
  vi.clearAllMocks();
  api.assistance.mockResolvedValue({
    data: {
      data: {
        secret: {
          state: "waiting",
          frame_id: "a".repeat(32),
          image: "fixture",
          width: 100,
          height: 100,
          deadline: 1800000000,
          message: "Fixture verification",
        },
      },
    },
  });
  api.control.mockResolvedValue({ data: { data: null } });
});
afterEach(() => vi.useRealTimers());

describe("采集端人工接管", () => {
  it("展示页面但不自动点击或继续，只有人工按继续才发送命令", async () => {
    const wrapper = open();
    await flushPromises();
    expect(wrapper.find("img").exists()).toBe(true);
    expect(api.control).not.toHaveBeenCalled();
    await wrapper
      .findAll("button")
      .find((button) => button.text() === "验证完成，继续采集")!
      .trigger("click");
    await flushPromises();
    expect(api.control).toHaveBeenCalledWith(1, 2, { action: "resume", frame_id: "a".repeat(32) });
    wrapper.unmount();
  });

  it("图片缩放后仍使用采集浏览器的原始坐标", async () => {
    const wrapper = open();
    await flushPromises();
    const image = wrapper.find("img");
    vi.spyOn(image.element, "getBoundingClientRect").mockReturnValue(new DOMRect(10, 20, 50, 50));
    await image.trigger("click", { clientX: 35, clientY: 45 });
    await flushPromises();
    expect(api.control).toHaveBeenCalledWith(1, 2, {
      action: "click",
      frame_id: "a".repeat(32),
      x: 50,
      y: 50,
    });
    wrapper.unmount();
  });

  it("关闭面板后停止获取截图", async () => {
    const wrapper = open();
    await flushPromises();
    wrapper.unmount();
    await vi.advanceTimersByTimeAsync(6000);
    expect(api.assistance).toHaveBeenCalledTimes(1);
  });

  it("临时读取失败时清除旧截图并继续轮询", async () => {
    const wrapper = open();
    await flushPromises();
    api.assistance.mockRejectedValueOnce(new Error("expired"));
    await vi.advanceTimersByTimeAsync(2000);
    await flushPromises();
    expect(wrapper.find("img").exists()).toBe(false);
    expect(wrapper.text()).toContain("正在重试");
    await vi.advanceTimersByTimeAsync(2000);
    expect(api.assistance).toHaveBeenCalledTimes(3);
    expect(wrapper.find("img").exists()).toBe(true);
    wrapper.unmount();
  });

  it("截图失败时仍能手动刷新原页面，冷却期间只显示继续时间", async () => {
    api.assistance.mockResolvedValueOnce({
      data: {
        data: {
          secret: {
            state: "frame_unavailable",
            message: "画面暂不可用",
            reload_supported: true,
          },
        },
      },
    });
    const wrapper = open();
    await flushPromises();
    expect(wrapper.find("img").exists()).toBe(false);
    await wrapper
      .findAll("button")
      .find((button) => button.text() === "刷新 Amazon 页面")!
      .trigger("click");
    expect(api.control).toHaveBeenCalledWith(1, 2, { action: "reload" });
    api.assistance.mockResolvedValueOnce({
      data: { data: { secret: { state: "cooldown", resume_at: 1800000000 } } },
    });
    await vi.advanceTimersByTimeAsync(2000);
    expect(wrapper.text()).toContain("自动继续同一批次");
    expect(wrapper.text()).not.toContain("刷新 Amazon 页面");
    wrapper.unmount();
  });
});
