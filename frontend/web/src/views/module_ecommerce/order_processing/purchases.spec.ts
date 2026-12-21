import { flushPromises, mount } from "@vue/test-utils";
import ElementPlus, { ElMessageBox } from "element-plus";
import { expect, it, vi } from "vitest";
import API from "@/api/module_ecommerce/order_processing";
import Purchases from "./purchases.vue";

vi.mock("vue-router", () => ({ useRoute: () => ({ query: {} }) }));
vi.mock("@/api/module_ecommerce/order_processing", () => ({
  default: { purchases: vi.fn(), purchaseLines: vi.fn(), resolveIssue: vi.fn() },
}));

it("采购售后保留申请与实退差额，查看详情不会触发结案", async () => {
  const row = { key: "demo", sid: "sale", aftersales_issue: "差额待核实", aftersales_message: "差额待核实" };
  vi.mocked(API.purchases).mockResolvedValue({ data: { data: { items: [row], total: 1 } } } as never);
  vi.mocked(API.purchaseLines).mockResolvedValue({ data: { data: {
    ...row, items: [], purchase_refunds: [], sales_aftersales: [],
    cases: [{ source_id: "ticket", refund_no: "receipt", status: "refundsuccess", gap: "2.10" }],
  } } } as never);
  const page = mount(Purchases, { global: { plugins: [ElementPlus] } });
  try {
    await flushPromises();
    expect(page.text()).toContain("差额待核实");
    await page.findAll("button").find((btn) => btn.text().includes("查看详情"))!.trigger("click");
    await flushPromises();
    expect(page.text()).toContain("退款成功");
    expect(page.text()).toContain("2.10");
    expect(page.text()).toContain("记录人工结案");
    expect(API.resolveIssue).not.toHaveBeenCalled();
  } finally {
    page.unmount();
  }
});

it("取消结案不提交，确认后刷新列表和详情并显示结案说明", async () => {
  vi.clearAllMocks();
  const row = { key: "demo", sid: "sale", aftersales_issue: "采购涨价" };
  const details = { ...row, items: [], purchase_refunds: [], sales_aftersales: [], cases: [] };
  vi.mocked(API.purchases).mockResolvedValue({ data: { data: { items: [row], total: 1 } } } as never);
  vi.mocked(API.purchaseLines).mockResolvedValueOnce({ data: { data: details } } as never)
    .mockResolvedValue({ data: { data: {
      ...details, aftersales_issue: null, aftersales_message: "异常已人工结案",
      resolutions: [{ actor: 7, time: "2026-01-01T00:00:00Z", issue: row.aftersales_issue, note: "已核对货款" }],
    } } } as never);
  const prompt = vi.spyOn(ElMessageBox, "prompt").mockRejectedValueOnce("cancel")
    .mockResolvedValueOnce({ value: " 已核对货款 ", action: "confirm" } as never);
  const page = mount(Purchases, { global: { plugins: [ElementPlus] } });
  try {
    const click = async (name: string) => {
      await page.findAll("button").find(btn => btn.text().includes(name))!.trigger("click");
      await flushPromises();
    };
    await flushPromises();
    await click("查看详情");
    await click("记录人工结案");
    expect(API.resolveIssue).not.toHaveBeenCalled();
    await click("记录人工结案");
    expect(API.resolveIssue).toHaveBeenCalledWith(row.key, row.aftersales_issue, "已核对货款");
    expect(API.purchases).toHaveBeenCalledTimes(2);
    expect(API.purchaseLines).toHaveBeenCalledTimes(2);
    expect(page.text()).toContain("已核对货款");
    expect(page.text()).not.toContain("记录人工结案");
  } finally {
    prompt.mockRestore();
    page.unmount();
  }
});

it("退款申请含运费，只有退款成功才展示实退金额", async () => {
  const row = { key: "demo", sid: "sale" };
  const amounts = { applied_amount: "12.34", applied_shipping: "1.50", applied_total: "13.84",
    refunded_amount: "10.00", refunded_shipping: "0.00", refunded_total: "10.00" };
  const refunds = ["waitselleragree", "refundclose", "refundsuccess"].map((status) => ({
    ...amounts, status, refund_no: "demo-" + status,
  }));
  vi.mocked(API.purchases).mockResolvedValue({ data: { data: { items: [row], total: 1 } } } as never);
  vi.mocked(API.purchaseLines).mockResolvedValue({ data: { data: {
    items: [], sales_aftersales: [], cases: [], purchase_refunds: refunds,
  } } } as never);
  const page = mount(Purchases, { global: { plugins: [ElementPlus] } });
  try {
    await flushPromises();
    await page.findAll("button").find(btn => btn.text().includes("查看详情"))!.trigger("click");
    await flushPromises();
    expect(page.text()).toContain("申请退款（元）");
    expect(page.text()).toContain("实际退款（元）");
    const values = page.findAll("tr").filter(tr => tr.text().includes("demo-"))
      .map(tr => tr.findAll("td").slice(-6).map(td => td.text()));
    const pending = ["12.34", "1.50", "13.84", "—", "—", "—"];
    expect(values).toEqual([pending, pending, ["12.34", "1.50", "13.84", "10.00", "0.00", "10.00"]]);
  } finally {
    page.unmount();
  }
});
