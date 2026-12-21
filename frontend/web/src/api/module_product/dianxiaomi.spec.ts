import { expect, it, vi } from "vitest";
import { request } from "@utils";
import DianxiaomiAPI from "./dianxiaomi";

vi.mock("@utils", () => ({ request: vi.fn() }));

it("店小秘采集只提交批次接口接受的字段，保留所选规格", async () => {
  const key = "00000000-0000-4000-8000-000000000001";
  const selections = [{ id: 1, from_pool: true, sku_codes: ["A", "B", "C", "D", "E", "F"] }];
  await DianxiaomiAPI.enqueue([], [2], key, [1], selections);
  expect(request).toHaveBeenCalledWith(expect.objectContaining({
    url: "/product/dianxiaomi/workflow/jobs",
    method: "post",
    data: { source_ids: [], pool_ids: [1], store_ids: [2], request_key: key, sku_selections: selections },
  }));
});
