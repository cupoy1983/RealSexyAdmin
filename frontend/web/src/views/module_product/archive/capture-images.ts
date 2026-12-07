import type { CaptureSku } from "@/api/module_product/capture";

/** 按原始规格及维度精确取图；缺图或多个不同候选图时留空，不用主图代替。 */
export function captureSpecImage(sku: CaptureSku | undefined, specKey: string): string | undefined {
  const parts = specKey
    .replace(/&gt;/g, ">")
    .split(/[>;]/)
    .map((part) => part.trim());
  const properties = sku?.properties ?? [];
  if (parts.length !== properties.length) return undefined;
  const images = new Set<string>();
  properties.forEach((property, index) => {
    for (const value of property.values ?? []) {
      if (
        ![value.name, value.label, value.vid].some(
          (name) => name != null && String(name).trim() === parts[index]
        )
      )
        continue;
      const image = value.imageUrl?.trim();
      if (image) images.add(image.startsWith("//") ? `https:${image}` : image);
    }
  });
  return images.size === 1 ? [...images][0] : undefined;
}
