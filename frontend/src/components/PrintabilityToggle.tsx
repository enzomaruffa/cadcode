import { useStore } from "../lib/store";
import { SimulationPlayback } from "./SimulationPlayback";
import { StressLegend } from "./StressLegend";

export function PrintabilityToggle() {
  const viewMode = useStore((s) => s.viewMode);
  const setViewMode = useStore((s) => s.setViewMode);
  const printStats = useStore((s) => s.printStats);
  const physical = useStore((s) => s.physical);
  const buildAxis = useStore((s) => s.buildAxis);
  const setBuildAxis = useStore((s) => s.setBuildAxis);
  const presentation = useStore((s) => s.presentation);
  const togglePresentation = useStore((s) => s.togglePresentation);
  // The diagnostic modes run through the single-buffer kernel; they don't apply
  // to a project file (rendered by the project runner). Disable them there.
  const isProjectFile = useStore((s) => !!s.docs.find((d) => d.id === s.activeDocId)?.origin);
  const hasSweeps = useStore((s) => s.motionSweeps.length > 0);
  const hasFea = useStore((s) => s.feaResults.length > 0);
  const diagTitle = isProjectFile
    ? "Not available for project files yet — open a standalone part to use this"
    : undefined;

  return (
    <div className="viewmode">
      <div className="viewmode-toggle">
        <button className={viewMode === "technical" ? "on" : ""} onClick={() => setViewMode("technical")}>
          technical
        </button>
        <button
          className={viewMode === "highlight" ? "on" : ""}
          onClick={() => setViewMode("highlight")}
          disabled={isProjectFile}
          title={diagTitle}
        >
          highlight
        </button>
        <button
          className={viewMode === "printability" ? "on" : ""}
          onClick={() => setViewMode("printability")}
          disabled={isProjectFile}
          title={diagTitle}
        >
          printability
        </button>
        <button
          className={viewMode === "physical" ? "on" : ""}
          onClick={() => setViewMode("physical")}
          disabled={isProjectFile}
          title={diagTitle}
        >
          physical
        </button>
        <button
          className={viewMode === "motion" ? "on" : ""}
          onClick={() => setViewMode("motion")}
          disabled={isProjectFile && !hasSweeps}
          title={
            isProjectFile && !hasSweeps
              ? "Add a require_motion(...) spec to this scene to scrub its sweep here"
              : undefined
          }
        >
          motion
        </button>
        <button
          className={viewMode === "stress" ? "on" : ""}
          onClick={() => setViewMode("stress")}
          disabled={!hasFea}
          title={
            hasFea
              ? "Stress/strain heatmap of this file's simulate(...) load cases"
              : "Add a simulate(...) load case to see its stress here"
          }
        >
          stress
        </button>
        <button
          className={presentation ? "on" : ""}
          onClick={togglePresentation}
          title="Pretty render — PBR lighting, ambient occlusion & soft shadows (vs. flat technical shading)"
        >
          ✨ pretty
        </button>
      </div>
      {viewMode === "highlight" && (
        <div className="viewmode-legend">
          <span style={{ color: "#ffd23f" }}>●</span> faces from the cursor's line · click a face to jump to its code
        </div>
      )}
      {viewMode === "printability" && (
        <div className="viewmode-legend">
          <div className="legend-build">
            build&nbsp;
            {(["Z", "X", "Y"] as const).map((a) => (
              <button key={a} className={buildAxis === a ? "on" : ""} onClick={() => setBuildAxis(a)}>
                {a}↑
              </button>
            ))}
          </div>
          <div className="legend-row">
            <span className="swatch" style={{ background: "#3fb950" }} /> ok
          </div>
          <div className="legend-row">
            <span className="swatch" style={{ background: "#ffd222" }} /> ≤{printStats?.limit ?? 45}° overhang
          </div>
          <div className="legend-row">
            <span className="swatch" style={{ background: "#f85149" }} /> needs support
          </div>
          {printStats && (
            <div className="legend-stats">
              {printStats.needs_support}/{printStats.faces} faces need support · build {printStats.build_axis}↑
            </div>
          )}
        </div>
      )}
      {viewMode === "physical" && physical && (
        <div className="viewmode-legend physical-readout">
          <div className="readout-row">
            <span>mass</span>
            <b>{physical.mass_g.toFixed(1)} g</b>
          </div>
          <div className="readout-row">
            <span>volume</span>
            <b>{physical.volume_cm3.toFixed(2)} cm³</b>
          </div>
          <div className="readout-row">
            <span>material</span>
            <b>{physical.material_name}</b>
          </div>
          <div className="readout-row">
            <span>cost</span>
            <b>${physical.cost.toFixed(2)}</b>
          </div>
          <div className="readout-row">
            <span>filament</span>
            <b>{physical.filament_len_mm != null ? `${(physical.filament_len_mm / 1000).toFixed(2)} m` : "—"}</b>
          </div>
          <div className="readout-row">
            <span>print time</span>
            <b>~{formatMinutes(physical.print_time_min)}</b>
          </div>
          <div className="readout-row">
            <span>stability</span>
            <b style={{ color: physical.stable ? "#3fb950" : "#f85149" }}>
              {physical.tip_angle == null
                ? "unstable"
                : physical.stable
                  ? `tips @ ${physical.tip_angle.toFixed(0)}°`
                  : "tips over"}
            </b>
          </div>
          <div className="readout-row">
            <span>floats</span>
            <b>{physical.floats ? "yes" : "no"}</b>
          </div>
          <div className="legend-stats">
            COM ({physical.com.map((v) => v.toFixed(1)).join(", ")}) · time is an estimate
          </div>
        </div>
      )}
      {viewMode === "motion" && <SimulationPlayback />}
      {viewMode === "stress" && <StressLegend />}
    </div>
  );
}

function formatMinutes(min: number): string {
  if (min < 60) return `${Math.round(min)} min`;
  const h = Math.floor(min / 60);
  const m = Math.round(min % 60);
  return `${h}h ${m}m`;
}
