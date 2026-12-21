import * as THREE from "three";

// Stress mode: the FEA surface mesh of one simulate() load case, drawn in the
// deformed pose (true scale) with a per-vertex heatmap. The model's own leaves
// are hidden meanwhile; the overlay sits in the simulated part's frame.
export interface StressData {
  vertices: number[][];
  triangles: number[][];
  displacement: number[][];
  values: number[]; // the field to color by (strain or MPa)
  max: number; // top of the color scale (values above clamp to the top color)
  excluded?: number[]; // vertices left out of the reported peak: drawn grey
}

// Blue → cyan → green → yellow → red, the same stops as the legend gradient.
export const STRESS_STOPS: [number, string][] = [
  [0.0, "#2c5bd6"],
  [0.25, "#21b8d6"],
  [0.5, "#3fb950"],
  [0.75, "#ffd222"],
  [1.0, "#f85149"],
];

const STOP_COLORS = STRESS_STOPS.map(([t, hex]) => [t, new THREE.Color(hex)] as const);
const EXCLUDED = new THREE.Color("#8b8f98");

export function stressColor(t: number, out = new THREE.Color()): THREE.Color {
  const x = Math.min(Math.max(t, 0), 1);
  for (let i = 1; i < STOP_COLORS.length; i++) {
    const [t1, c1] = STOP_COLORS[i];
    if (x <= t1) {
      const [t0, c0] = STOP_COLORS[i - 1];
      return out.copy(c0).lerp(c1, (x - t0) / (t1 - t0));
    }
  }
  return out.copy(STOP_COLORS[STOP_COLORS.length - 1][1]);
}

export class StressOverlay {
  private group = new THREE.Group();
  private mesh: THREE.Mesh | null = null;
  private edges: THREE.LineSegments | null = null;

  constructor(scene: THREE.Scene) {
    this.group.renderOrder = 2;
    scene.add(this.group);
  }

  get active(): boolean {
    return this.mesh !== null;
  }

  set(data: StressData): THREE.Box3 {
    this.clear();
    const n = data.vertices.length;
    const pos = new Float32Array(n * 3);
    const col = new Float32Array(n * 3);
    const excluded = new Set(data.excluded ?? []);
    const c = new THREE.Color();
    const max = data.max > 0 ? data.max : 1;
    for (let i = 0; i < n; i++) {
      const v = data.vertices[i];
      const d = data.displacement[i] ?? [0, 0, 0];
      pos[3 * i] = v[0] + d[0];
      pos[3 * i + 1] = v[1] + d[1];
      pos[3 * i + 2] = v[2] + d[2];
      if (excluded.has(i)) c.copy(EXCLUDED);
      else stressColor(data.values[i] / max, c);
      col[3 * i] = c.r;
      col[3 * i + 1] = c.g;
      col[3 * i + 2] = c.b;
    }
    const idx = new Uint32Array(data.triangles.length * 3);
    data.triangles.forEach((t, k) => idx.set(t, 3 * k));
    const geom = new THREE.BufferGeometry();
    geom.setAttribute("position", new THREE.BufferAttribute(pos, 3));
    geom.setAttribute("color", new THREE.BufferAttribute(col, 3));
    geom.setIndex(new THREE.BufferAttribute(idx, 1));
    geom.computeVertexNormals();
    geom.computeBoundingBox();
    const mat = new THREE.MeshLambertMaterial({
      vertexColors: true,
      side: THREE.DoubleSide,
    });
    this.mesh = new THREE.Mesh(geom, mat);
    this.group.add(this.mesh);
    this.edges = new THREE.LineSegments(
      new THREE.EdgesGeometry(geom, 30),
      new THREE.LineBasicMaterial({
        color: 0x111111,
        transparent: true,
        opacity: 0.5,
      }),
    );
    this.group.add(this.edges);
    return geom.boundingBox ?? new THREE.Box3();
  }

  clear(): void {
    for (const o of [this.mesh, this.edges]) {
      if (!o) continue;
      this.group.remove(o);
      o.geometry.dispose();
      (o.material as THREE.Material).dispose();
    }
    this.mesh = null;
    this.edges = null;
  }

  dispose(): void {
    this.clear();
    this.group.removeFromParent();
  }
}
