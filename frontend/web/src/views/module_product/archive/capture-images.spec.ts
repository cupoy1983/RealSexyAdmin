import { describe, expect, it } from "vitest";
import { captureSpecImage } from "./capture-images";

describe("采集规格图片", () => {
  const sku = {
    properties: [
      {
        name: "颜色",
        values: [
          { name: "红色", vid: "1", imageUrl: "https://img.example/red.jpg" },
          { name: "蓝色", vid: "2", imageUrl: "//img.example/blue.jpg" },
        ],
      },
      { name: "尺寸", values: [{ name: "大", vid: "3" }] },
    ],
  };

  it("按原始属性精确选图，不受发布规格改名影响", () => {
    expect(captureSpecImage(sku, "红色&gt;大")).toBe("https://img.example/red.jpg");
    expect(captureSpecImage(sku, "蓝色;大")).toBe("https://img.example/blue.jpg");
    expect(captureSpecImage(sku, "1>3")).toBe("https://img.example/red.jpg");
  });

  it("支持采集器返回的 label 属性", () => {
    expect(
      captureSpecImage(
        { properties: [{ values: [{ label: "红色", imageUrl: "https://img.example/red.jpg" }] }] },
        "红色"
      )
    ).toBe("https://img.example/red.jpg");
  });

  it("缺图、不匹配和维度不齐时留空", () => {
    expect(captureSpecImage(undefined, "红色")).toBeUndefined();
    expect(captureSpecImage(sku, "未知>大")).toBeUndefined();
    expect(captureSpecImage(sku, "红色")).toBeUndefined();
    expect(
      captureSpecImage({ properties: [{ values: [{ name: "无图" }] }] }, "无图")
    ).toBeUndefined();
  });

  it("多个不同候选图时不猜图", () => {
    expect(
      captureSpecImage(
        {
          properties: [
            {
              values: [
                { name: "红色", imageUrl: "https://img.example/a.jpg" },
                { name: "红色", imageUrl: "https://img.example/b.jpg" },
              ],
            },
          ],
        },
        "红色"
      )
    ).toBeUndefined();
  });
});
