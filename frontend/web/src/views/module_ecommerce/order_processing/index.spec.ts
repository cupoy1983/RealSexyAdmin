import { flushPromises, mount } from "@vue/test-utils";
import ElementPlus, { ElMessage } from "element-plus";
import { expect, it, vi } from "vitest";
import ProcessingAPI from "@/api/module_ecommerce/order_processing";
import OrderAPI from "@/api/module_order";
import Page from "./index.vue";
import Settings from "./settings.vue";

vi.mock("@/api/module_ecommerce/order_processing", () => ({
  default: { list: vi.fn(), options: vi.fn(), lines: vi.fn() },
}));
vi.mock("@/api/module_order", () => ({
  default: { config: vi.fn(), polling: vi.fn(), auditSettings: vi.fn(), saveAudit: vi.fn(), saveConfig: vi.fn(), sync: vi.fn(), retry: vi.fn(), history: vi.fn() },
}));

it("列表展示业务进度并从店铺档案显示平台，保留独立的订单来源", async () => {
  const rows = [
    { id: "1", sid: "draft", platform: "sys", store_platform: "速卖通全托管", purchase_state: "draft_ready" },
    { id: "2", sid: "self", platform: "WD", store_platform: "微店", fulfillment: "self", purchase_state: "self_fulfilled" },
    { id: "3", sid: "paused", platform: "sys", store_platform: "TEMU", purchase_state: "paused", exception_reason: "缺少映射" },
  ];
  vi.mocked(ProcessingAPI.options).mockResolvedValue({ data: { data: { shops: [], platforms: [] } } } as never);
  vi.mocked(ProcessingAPI.list).mockResolvedValue({ data: { data: { total: rows.length, items: rows } } } as never);
  const page = mount(Page, { global: { plugins: [ElementPlus], directives: { hasPerm: () => {} } } });
  try {
    await flushPromises();
    expect(page.text()).toContain("采购处理中");
    expect(page.text()).not.toContain("已关联草稿");
    expect(page.text()).not.toContain("无需采购");
    expect(page.text()).toContain("速卖通全托管");
    expect(page.text()).toContain("微店");
    expect(page.text()).toContain("TEMU");
    expect(page.findAll("td small").some((item) => item.text() === "系统单")).toBe(false);
    expect(page.findAll(".el-tag").some((tag) => tag.text() === "异常")).toBe(true);
    expect(page.text()).toContain("缺少映射");
  } finally {
    page.unmount();
  }
});

it("平台下拉显示中文，按原始来源代码筛选", async () => {
  vi.mocked(ProcessingAPI.options).mockResolvedValue({ data: { data: { shops: [], platforms: [
    "1688", "jd", "pdd", "pddtemu", "shopee", "smtqtg", "sys", "tb", "future",
  ] } } } as never);
  vi.mocked(ProcessingAPI.list).mockResolvedValue({ data: { data: { total: 0, items: [] } } } as never);
  const page = mount(Page, { attachTo: document.body, global: { plugins: [ElementPlus], directives: { hasPerm: () => {} } } });
  try {
    await flushPromises();
    const platform = page.findAll(".el-form-item").find((item) => item.find("label").text() === "平台")!;
    expect(platform.text()).toContain("全部平台");
    await platform.get(".el-select__wrapper").trigger("click");
    await flushPromises();
    const listId = platform.get('[role="combobox"]').attributes("aria-controls")!;
    const options = [...document.getElementById(listId)!.querySelectorAll<HTMLElement>(".el-select-dropdown__item")];
    expect(options.map((item) => item.textContent?.trim())).toEqual([
      "阿里巴巴（1688）", "京东", "拼多多", "拼多多跨境", "虾皮", "速卖通全托管", "系统手工单", "淘宝", "未识别平台",
    ]);
    options.find((item) => item.textContent?.trim() === "速卖通全托管")!.click();
    await page.findAll("button").find((button) => button.text() === "查询")!.trigger("click");
    await flushPromises();
    expect(ProcessingAPI.list).toHaveBeenLastCalledWith(expect.objectContaining({ platform: "smtqtg" }));
  } finally {
    page.unmount();
  }
});

it("两端退款已结案时仍展示快麦工单的原始进度", async () => {
  const row = { id: "101", sid: "settled", fulfillment: "dropship", purchase_state: "refund_settled" };
  vi.mocked(ProcessingAPI.options).mockResolvedValue({ data: { data: { shops: [], platforms: [] } } } as never);
  vi.mocked(ProcessingAPI.list).mockResolvedValue({ data: { data: { total: 2, items: [row, {
    id: "102", sid: "pending-order", fulfillment: "dropship", purchase_state: "pending",
  }] } } } as never);
  vi.mocked(ProcessingAPI.lines).mockResolvedValue({ data: { data: {
    items: [], refunds: [{ source_id: "ticket", workorder_status: "2" }],
  } } } as never);
  const page = mount(Page, { global: { plugins: [ElementPlus], directives: { hasPerm: () => {} } } });
  try {
    await flushPromises();
    expect(page.text()).not.toContain("待采购");
    expect(page.findAll("td small").some((node) => node.text() === "pending")).toBe(false);
    expect(page.text()).toContain("退款已结案");
    await page.get(".el-table__expand-icon").trigger("click");
    await flushPromises();
    expect(page.text()).toContain("未解决");
  } finally {
    page.unmount();
  }
});

it("展开主单时读取子订单和退款，切换标签和筛选只查询本地数据", async () => {
  const row = {
    id: "100", sid: "demo-order", has_source: true, shop_name: "示例店铺", platform: "tb", fulfillment: "mixed",
    has_linked_purchase: true, buyer_order_no: "demo-buy", dropship_unpaid: true, dropship_paid: false,
    paid_amount: "25.5000", shipping_amount: "2.0000", currency: "CNY", refund_amount: "7.0000",
    erp_status: "WAIT_AUDIT", exception_type: "mixed",
    notification_state: "failed", exception_reason: "自发与代发混合，需先拆单", synced_at: "2026-12-15T01:00:00+00:00",
  };
  vi.mocked(ProcessingAPI.options).mockResolvedValue({ data: { data: { shops: [], platforms: [] } } } as never);
  vi.mocked(ProcessingAPI.list).mockResolvedValue({ data: { data: { total: 1, items: [row] } } } as never);
  vi.mocked(ProcessingAPI.lines).mockResolvedValue({ data: { data: {
    items: [
      { id: "81", source_detail_id: "demo-child", platform_detail_no: "demo-platform-child",
        title: "示例商品", sku_code: "DEMO-SKU", quantity: 2, paid_amount: "20.5000" },
      { id: "82", title: "第二件商品", sku_code: "DEMO-OTHER", quantity: 1, paid_amount: "3.0000" },
    ],
    refunds: [{ source_id: "demo-refund", detail_id: "81", amount: "7.0000" }],
  } } } as never);
  const page = mount(Page, { global: { plugins: [ElementPlus], directives: { hasPerm: () => {} } } });
  try {
    await flushPromises();
    expect(page.text()).toContain("demo-order");
    expect(page.text()).toContain("系统单号/平台单号");
    expect(page.text()).not.toContain("试运行");
    expect(page.text()).not.toContain("匹配已有采购");
    expect(page.findAll("button").some((button) => button.text() === "回填采购单号")).toBe(false);
    expect(page.text()).not.toContain("待采购");
    expect(page.text()).toContain("查看采购记录");
    expect(page.text()).toContain("1688 待付款");
    expect(page.findAll(".el-tag").filter((tag) => tag.text() === "代发")).toHaveLength(0);
    expect(page.text()).toContain("自发与代发混合，需先拆单");
    expect(page.text()).toContain("群通知未送达");
    await page.get(".el-table__expand-icon").trigger("click");
    await flushPromises();
    expect(ProcessingAPI.lines).toHaveBeenCalledWith("demo-order");
    expect(page.text()).toContain("示例商品");
    expect(page.get(".order-details").text()).toContain("商品实付");
    expect(page.get(".order-details").text()).toContain("20.5000");
    expect(page.get(".order-details").text()).toContain("运费（整单）");
    expect(page.findAll('.order-details td[rowspan="2"]').map((cell) => cell.text())).toEqual(["2.0000"]);
    expect(page.get(".order-amounts").text()).toContain("整单实付（含运费） 25.5000");
    expect(page.text()).not.toContain("demo-child");
    expect(page.text()).not.toContain("demo-platform-child");
    expect(page.text()).toContain("demo-refund");
    vi.mocked(OrderAPI.history).mockResolvedValue({ data: { data: {
      commands: [{ action: "retry", actor_id: 7, result: "已排队，尚未下单", reply_pending: true }],
      actions: [], attempts: [{ state: "intent", method: "system", pending_receipt: "demo-receipt", km_purchase_code: "demo-draft" }],
    } } } as never);
    await page.findAll("button").find((button) => button.text() === "处理记录")!.trigger("click");
    await flushPromises();
    expect(page.text()).toContain("demo-draft");
    expect(page.text()).toContain("demo-receipt（待核实，请勿付款）");
    expect(page.text()).toContain("交易待核对");
    expect(page.text()).toContain("已排队，尚未下单（待回复）");
    await page.findAll('[role="tab"]').find((tab) => tab.text() === "异常订单")!.trigger("click");
    await flushPromises();
    expect(ProcessingAPI.list).toHaveBeenLastCalledWith(expect.objectContaining({ tab: "exception", page_no: 1 }));
    expect(OrderAPI.sync).not.toHaveBeenCalled();
  } finally {
    page.unmount();
  }
});

it("查询重新加载列表，手动同步过频时展示冷却提示", async () => {
  const warning = vi.spyOn(ElMessage, "warning").mockImplementation(() => ({ close: vi.fn() }));
  const cooldown = "请求频繁，请等待一分钟后重试！";
  vi.mocked(ProcessingAPI.options).mockResolvedValue({ data: { data: { shops: [], platforms: [] } } } as never);
  vi.mocked(ProcessingAPI.list).mockResolvedValue({ data: { data: { total: 0, items: [] } } } as never);
  vi.mocked(OrderAPI.sync).mockResolvedValue({ data: { data: { count: 0, skipped: cooldown } } } as never);
  const page = mount(Page, { global: { plugins: [ElementPlus], directives: { hasPerm: () => {} } } });
  try {
    await flushPromises();
    const buttons = page.findAll("button");
    expect(buttons.some((button) => button.text() === "刷新")).toBe(false);
    const initial = vi.mocked(ProcessingAPI.list).mock.calls.length;
    await page.get("form").trigger("submit");
    await flushPromises();
    expect(ProcessingAPI.list).toHaveBeenCalledTimes(initial + 1);
    await buttons.find((button) => button.text() === "从快麦同步")!.trigger("click");
    await flushPromises();
    expect(warning).toHaveBeenCalledWith(cooldown);
    expect(ProcessingAPI.list).toHaveBeenCalledTimes(initial + 1);
  } finally {
    page.unmount();
    warning.mockRestore();
  }
});


it("代发和审单在同一设置页独立保存，共用一份轮询设置", async () => {
  const settings = { enabled: false, start: "09:00", end: "17:30", delay_minutes: 10, keywords: [], submit_audit: true, hold_message: true, rules: [] };
  vi.mocked(OrderAPI.config).mockResolvedValue({ data: { data: { auto_purchase_enabled: true } } } as never);
  vi.mocked(OrderAPI.polling).mockResolvedValue({ data: { data: { seconds: 30 } } } as never);
  vi.mocked(OrderAPI.auditSettings).mockResolvedValue({ data: { data: { settings } } } as never);
  const page = mount(Settings, { global: { plugins: [ElementPlus] } });
  try {
    await flushPromises();
    const tabs = page.findAll('[role="tab"]');
    expect(tabs.map(t => t.text())).toEqual(["自动代发设置", "自动审单设置"]);
    await tabs[1]!.trigger("click");
    await flushPromises();
    expect(page.text().match(/自定义轮询间隔/g)).toHaveLength(1);
    await page.findAll("form").find(form => form.text().includes("保存审单设置"))!.trigger("submit");
    await flushPromises();
    expect(OrderAPI.saveAudit).toHaveBeenCalledWith(settings);
    expect(OrderAPI.saveConfig).not.toHaveBeenCalled();
  } finally {
    page.unmount();
  }
});
