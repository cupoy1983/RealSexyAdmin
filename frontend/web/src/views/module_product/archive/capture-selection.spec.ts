import { expect, it } from "vitest";
import { retainedRows } from "./capture-selection";

it("未勾选保留剩余行，勾选时按原顺序保存，删除最后一个勾选项后恢复全保留", () => {
  const rows = ["A", "B", "C", "D"].map((name) => ({ name, checked: false }));
  const kept = () => retainedRows(rows).map((row) => row.name);
  expect(kept()).toEqual(["A", "B", "C", "D"]);
  rows.splice(1, 1);
  expect(kept()).toEqual(["A", "C", "D"]);
  rows[2]!.checked = true;
  rows[0]!.checked = true;
  rows[0]!.name = "edited";
  expect(kept()).toEqual(["edited", "D"]);
  rows.splice(0, 1);
  expect(kept()).toEqual(["D"]);
  rows.pop();
  expect(kept()).toEqual(["C"]);
  expect(retainedRows([])).toEqual([]);
});
