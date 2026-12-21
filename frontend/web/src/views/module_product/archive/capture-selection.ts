/** 只从当前仍在表中的行取值，删除最后一条勾选项时自动恢复全保留。 */
export function retainedRows<T extends { checked: boolean }>(rows: T[]): T[] {
  const selected = rows.filter((row) => row.checked);
  return selected.length ? selected : rows;
}
