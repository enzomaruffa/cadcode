import type { FeaResult } from "./protocol";

// Top of the color scale: the 99.5th percentile of the shown field (peaks at
// sharp corners are singular, and would turn the rest of the part one color).
export function stressScaleMax(r: FeaResult, field: "strain" | "von_mises"): number {
  const vals = (field === "strain" ? r.mesh.strain : r.mesh.von_mises) ?? [];
  const ex = new Set(r.mesh.excluded ?? []);
  const kept = vals.filter((_, i) => !ex.has(i)).sort((a, b) => a - b);
  if (!kept.length) return 1;
  return kept[Math.min(kept.length - 1, Math.floor(kept.length * 0.995))] || kept[kept.length - 1] || 1;
}
