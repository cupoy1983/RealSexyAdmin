import { expect, it, vi } from "vitest";
// 保留实际 HTTP 拦截器与 Axios 转换，只隔离登录、国际化及工具聚合入口的副作用。
vi.mock("@/locales", () => ({ $t: (value: string) => value }));
vi.mock("@/utils/auth", () => ({ Auth: { getAccessToken: () => "" }, redirectToLogin: vi.fn() }));
vi.mock("@/api/module_system/auth", () => ({ default: {} }));
vi.mock("@utils", async () => ({ request: (await import("@/utils/http")).request }));
import ArchiveAPI from "@/api/module_product/archive";
import { request } from "@/utils/http";

it("Excel 文件经过实际 Axios 请求转换后仍是 FormData", async () => {
  const previous = request.defaults.adapter;
  let sent: unknown;
  request.defaults.adapter = async (config) => {
    sent = config.data;
    return {
      config,
      status: 200,
      statusText: "OK",
      headers: {},
      data: { code: 0, success: true, data: { valid: false, rows: [], count: 0 }, msg: "" },
    };
  };
  try {
    await ArchiveAPI.previewDelivery(new File(["fixture"], "fixture.xlsx"));
    expect(sent).toBeInstanceOf(FormData);
    expect((sent as FormData).get("file")).toBeInstanceOf(File);
  } finally {
    request.defaults.adapter = previous;
  }
});
