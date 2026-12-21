import { STRESS_STOPS } from "@cadcode/viewer";
import { useStore } from "../lib/store";
import { stressScaleMax } from "../lib/stress";

const fmt = (v: number | null | undefined, digits = 1) => (v == null ? "—" : v.toFixed(digits));
const pct = (v: number | null | undefined) => (v == null ? "—" : `${(v * 100).toFixed(2)}%`);

// Stress mode readout: which simulate() load case, which field, the color scale
// and the numbers a require() would check.
export function StressLegend() {
  const results = useStore((s) => s.feaResults);
  const active = useStore((s) => s.activeFea);
  const field = useStore((s) => s.feaField);
  const setActive = useStore((s) => s.setActiveFea);
  const setField = useStore((s) => s.setFeaField);
  const r = results[Math.min(active, results.length - 1)];
  if (!r) return null;
  const max = stressScaleMax(r, field);
  const gradient = `linear-gradient(to right, ${STRESS_STOPS.map(([t, c]) => `${c} ${t * 100}%`).join(", ")})`;
  const sfColor =
    r.safety_factor == null
      ? undefined
      : r.safety_factor >= 2
        ? "#3fb950"
        : r.safety_factor >= 1
          ? "#ffd222"
          : "#f85149";

  return (
    <div className="viewmode-legend physical-readout">
      {results.length > 1 && (
        <select className="stress-case" value={active} onChange={(e) => setActive(Number(e.target.value))}>
          {results.map((x, i) => (
            <option key={i} value={i}>
              {x.label}
            </option>
          ))}
        </select>
      )}
      {results.length === 1 && <div className="legend-stats">{r.label}</div>}
      {!r.ok ? (
        <div className="legend-stats" style={{ color: "#f85149" }}>
          {r.error}
        </div>
      ) : (
        <>
          <div className="legend-build">
            {(["strain", "von_mises"] as const).map((f) => (
              <button key={f} className={field === f ? "on" : ""} onClick={() => setField(f)}>
                {f === "strain" ? "strain" : "stress"}
              </button>
            ))}
          </div>
          <div className="stress-scale" style={{ background: gradient }} />
          <div className="readout-row">
            <span>0</span>
            <span>scale top {field === "strain" ? pct(max) : `${fmt(max)} MPa`}</span>
          </div>
          <div className="readout-row">
            <span>force</span>
            <b>{fmt(r.reaction_force, 2)} N</b>
          </div>
          <div className="readout-row">
            <span>peak strain</span>
            <b>{pct(r.max_strain_derated)}</b>
          </div>
          <div className="readout-row">
            <span>peak stress</span>
            <b>{fmt(r.max_von_mises)} MPa</b>
          </div>
          <div className="readout-row">
            <span>safety</span>
            <b style={{ color: sfColor }}>
              {fmt(r.safety_factor, 2)} ({r.governing === "Z" ? "across layers" : "in layer"})
            </b>
          </div>
          <div className="readout-row">
            <span>max move</span>
            <b>{fmt(r.max_displacement, 3)} mm</b>
          </div>
          <div className="legend-stats">
            {r.material} · {r.n_tets} tets · {r.cached ? "cached" : `${r.elapsed_s.toFixed(1)} s`} · grey = clamped or
            pushed, left out of the peak · shape at true scale
          </div>
        </>
      )}
    </div>
  );
}
