import { expect, it } from "vitest";
import { formatSelectionTime } from "./time";

it("将 UTC 时间明确转换为北京时间，跨日且不重复加八小时", () => {
  expect(formatSelectionTime("2026-11-24T04:10:00Z")).toBe("2026-11-24 12:10:00");
  expect(formatSelectionTime("2026-11-23T20:10:00+00:00")).toBe("2026-11-24 04:10:00");
  expect(formatSelectionTime("2026-11-24T12:10:00+08:00")).toBe("2026-11-24 12:10:00");
  expect(formatSelectionTime("2026-11-24 04:10:00")).toBe("2026-11-24 12:10:00");
  expect(formatSelectionTime(null)).toBe("—");
  expect(formatSelectionTime("invalid")).toBe("—");
});
