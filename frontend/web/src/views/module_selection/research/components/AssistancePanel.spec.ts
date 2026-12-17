import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import { defineComponent } from "vue";
import AssistancePanel from "./AssistancePanel.vue";

const api = vi.hoisted(() => ({
  assistance: vi.fn(),
  diagnostic: vi.fn(),
  control: vi.fn(),
  desktop: vi.fn(),
  desktopSocket: vi.fn(),
}));
const connections = vi.hoisted(() => [] as EventTarget[]);
const sendKey = vi.hoisted(() => vi.fn());
vi.mock("@/api/module_selection/research", () => ({ default: api }));
vi.mock("@novnc/novnc", () => ({
  default: class extends EventTarget {
    sendKey = sendKey;
    constructor() {
      super();
      connections.push(this);
    }
    disconnect() {
      this.dispatchEvent(new Event("disconnect"));
    }
  },
}));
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
        ElAlert: defineComponent({ props: ["title"], template: "<div>{{ title }}</div>" }),
        ElButton: Button,
        ElInput: true,
      },
    },
  });
}
beforeEach(() => {
  vi.useFakeTimers();
  vi.clearAllMocks();
  connections.length = 0;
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
  it("重连后隐藏旧连接提示并保留邮编验证提示", async () => {
    api.assistance.mockResolvedValue({
      data: { data: { secret: { state: "desktop", message: "检查邮编 10001", desktop_failed: true } } },
    });
    api.desktop.mockResolvedValue({
      data: { data: { secret: { window: "local-fixture", ticket: "local-ticket" } } },
    });
    api.desktopSocket.mockReturnValue("wss://fixture.invalid");
    const wrapper = open();
    try {
      await flushPromises();
      expect(wrapper.text()).toContain("连接失败");
      await wrapper.findAll("button").find((button) => button.text() === "打开实时接管")!.trigger("click");
      await vi.dynamicImportSettled();
      await flushPromises();
      connections[0]!.dispatchEvent(new Event("connect"));
      await wrapper.vm.$nextTick();
      expect(wrapper.text()).not.toContain("连接失败");
      expect(wrapper.text()).toContain("检查邮编 10001");
    } finally {
      wrapper.unmount();
    }
  });

  it("远程画面握手无响应时显示连接状态，超时后可重新接管同一批次", async () => {
    api.assistance.mockResolvedValue({
      data: { data: { secret: { state: "desktop", message: "等待验证" } } },
    });
    api.desktop.mockResolvedValue({
      data: { data: { secret: { window: "local-fixture", ticket: "local-ticket" } } },
    });
    api.desktopSocket.mockReturnValue("wss://fixture.invalid");
    const wrapper = open();
    await flushPromises();
    const button = (label: string) =>
      wrapper.findAll("button").find((item) => item.text() === label)!;
    try {
      await button("打开实时接管").trigger("click");
      await vi.dynamicImportSettled();
      await flushPromises();
      expect(wrapper.text()).toContain("正在连接 Collector 的浏览器");
      expect(button("验证完成，继续采集").attributes("disabled")).toBeDefined();
      await vi.advanceTimersByTimeAsync(85000);
      expect(wrapper.text()).toContain("连接超时");
      await button("打开实时接管").trigger("click");
      await flushPromises();
      expect(api.desktop.mock.calls).toEqual([[1, 2], [1, 2]]);
    } finally {
      wrapper.unmount();
    }
  });

  it("导航超时展示归档现场，人工可打开原批次排查", async () => {
    api.assistance.mockResolvedValue({
      data: { data: { secret: {
        state: "retry_waiting",
        retry_reason: "navigation_timeout",
        network_reopen: true,
        failure_stage: "browser",
        diagnostic_ref: "task-1/run-2/fixture",
        message: "采集中断，本批次等待自动重试。",
      } } },
    });
    api.diagnostic.mockResolvedValue({ data: { data: { secret: {
      image: "cG5n", reference: "task-1/run-2/fixture",
    } } } });
    api.desktop.mockResolvedValue({ data: { data: { secret: { window: "fixture", ticket: "fixture" } } } });
    api.desktopSocket.mockReturnValue("wss://fixture.invalid");
    const wrapper = open();
    try {
      await flushPromises();
      const button = (label: string) => wrapper.findAll("button").find((item) => item.text() === label)!;
      expect(wrapper.text()).toContain("浏览器初始导航");
      expect(wrapper.text()).toContain("task-1/run-2/fixture");
      await button("查看超时现场").trigger("click");
      await flushPromises();
      expect(wrapper.get("img").attributes("src")).toBe("data:image/png;base64,cG5n");
      await button("打开实时排查").trigger("click");
      await vi.dynamicImportSettled();
      await flushPromises();
      expect(api.desktop).toHaveBeenCalledWith(1, 2);
      expect(button("验证完成，继续采集").attributes("disabled")).toBeDefined();
    } finally {
      wrapper.unmount();
    }
  });

  it("展示等待重试的时间，同时不要求人工确认", async () => {
    api.assistance.mockResolvedValue({
      data: { data: { secret: {
        state: "retry_waiting",
        resume_at: Math.floor(Date.now() / 1000) + 300,
        message: "采集中断，本批次等待自动重试。",
      } } },
    });
    const wrapper = open();
    await flushPromises();
    expect(wrapper.text()).toContain("可重试");
    expect(wrapper.findAll("button")).toHaveLength(0);
    wrapper.unmount();
  });

  it("断开实时窗口后仍能接回同一批次，并只在操作员确认时提交复核", async () => {
    api.assistance.mockResolvedValue({
      data: { data: { secret: { state: "desktop", message: "等待验证" } } },
    });
    api.desktop.mockResolvedValue({
      data: { data: { secret: { window: "local-fixture", ticket: "local-ticket" } } },
    });
    api.desktopSocket.mockReturnValue("wss://fixture.invalid");
    const wrapper = open();
    await flushPromises();
    const button = (label: string) =>
      wrapper.findAll("button").find((item) => item.text() === label)!;
    await button("打开实时接管").trigger("click");
    await vi.dynamicImportSettled();
    await flushPromises();
    connections[0]!.dispatchEvent(new Event("connect"));
    connections[0]!.dispatchEvent(new Event("disconnect"));
    await wrapper.vm.$nextTick();
    await button("打开实时接管").trigger("click");
    await flushPromises();
    connections[1]!.dispatchEvent(new Event("connect"));
    await wrapper.vm.$nextTick();
    expect(api.desktop.mock.calls).toEqual([
      [1, 2],
      [1, 2],
    ]);
    expect(api.control).not.toHaveBeenCalled();
    const resumeButton = button("验证完成，继续采集");
    const desktop = wrapper.get('[aria-label="实时验证浏览器"]');
    expect(resumeButton.element.compareDocumentPosition(desktop.element)).toBe(
      Node.DOCUMENT_POSITION_FOLLOWING,
    );
    await button("清除浏览数据设置").trigger("click");
    expect(sendKey.mock.calls).toEqual([
      [0xffe3, "ControlLeft", true],
      [0xffe1, "ShiftLeft", true],
      [0xffff, "Delete"],
      [0xffe1, "ShiftLeft", false],
      [0xffe3, "ControlLeft", false],
    ]);
    expect(api.control).not.toHaveBeenCalled();
    api.control.mockResolvedValueOnce({ data: { data: { check_id: "first" } } });
    await resumeButton.trigger("click");
    await flushPromises();
    expect(api.control).toHaveBeenCalledWith(1, 2, { action: "resume" });
    expect(resumeButton.attributes("disabled")).toBeDefined();
    expect(wrapper.text()).toContain("正在复核采集页面和配送邮编");
    expect(wrapper.text()).not.toContain("验证已通过");
    api.assistance.mockResolvedValueOnce({
      data: {
        data: {
          secret: {
            state: "desktop",
            message: "等待验证",
            verification_check: { id: "first", state: "pending" },
          },
        },
      },
    });
    await vi.advanceTimersByTimeAsync(2000);
    await resumeButton.trigger("click");
    expect(api.control).toHaveBeenCalledTimes(1);
    api.assistance.mockResolvedValueOnce({
      data: {
        data: {
          secret: {
            state: "desktop",
            message: "请打开商品详情页",
            verification_check: { id: "first", state: "rejected" },
          },
        },
      },
    });
    await vi.advanceTimersByTimeAsync(2000);
    expect(resumeButton.attributes("disabled")).toBeUndefined();
    expect(wrapper.text()).toContain("复核未通过。 请打开商品详情页");
    expect(wrapper.find('[aria-label="实时验证浏览器"]').exists()).toBe(true);
    api.control.mockResolvedValueOnce({ data: { data: { check_id: "second" } } });
    await resumeButton.trigger("click");
    await flushPromises();
    expect(resumeButton.attributes("disabled")).toBeDefined();
    api.assistance.mockResolvedValueOnce({
      data: { data: { secret: { state: "cooldown", resume_at: 1800000000 } } },
    });
    api.assistance.mockResolvedValueOnce({ data: { data: { secret: null } } });
    await vi.advanceTimersByTimeAsync(2000);
    expect(wrapper.text()).toContain("自动继续同一批次");
    expect(wrapper.text()).not.toContain("打开实时接管");
    expect(wrapper.find('[aria-label="实时验证浏览器"]').exists()).toBe(false);
    await vi.advanceTimersByTimeAsync(2000);
    expect(wrapper.text()).not.toContain("人工验证");
    await vi.advanceTimersByTimeAsync(2000);
    expect(button("打开实时接管").exists()).toBe(true);
    wrapper.unmount();
  });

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

  it("原浏览器退出后释放旧连接并直接显示重新接管入口", async () => {
    api.assistance.mockResolvedValue({
      data: { data: { secret: { state: "desktop", message: "等待验证" } } },
    });
    api.desktop.mockResolvedValue({
      data: { data: { secret: { window: "local-fixture", ticket: "local-ticket" } } },
    });
    api.desktopSocket.mockReturnValue("wss://fixture.invalid");
    const wrapper = open();
    await flushPromises();
    const button = (label: string) => wrapper.findAll("button").find((item) => item.text() === label);
    await button("打开实时接管")!.trigger("click");
    await vi.dynamicImportSettled();
    await flushPromises();
    connections[0]!.dispatchEvent(new Event("connect"));
    await wrapper.vm.$nextTick();
    expect(button("关闭接管窗口")).toBeDefined();

    api.assistance.mockResolvedValue({
      data: { data: { secret: { state: "desktop", reopen_required: true, message: "原浏览器已退出" } } },
    });
    await vi.advanceTimersByTimeAsync(2000);
    expect(button("关闭接管窗口")).toBeUndefined();
    expect(button("重新打开实时接管")).toBeDefined();
    expect(button("验证完成，继续采集")!.attributes("disabled")).toBeDefined();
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
