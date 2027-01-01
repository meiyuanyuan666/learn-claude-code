"use client";

import {
  MechanismFlow,
  type MechanismEdge,
  type MechanismNode,
  type MechanismStep,
} from "@/components/visualizations/shared/mechanism-flow";

const NODES: MechanismNode[] = [
  { id: "call", label: "Workflow\nCall", x: 95, y: 70, kind: "start" },
  { id: "validate", label: "Validate Meta\n+ Permission", x: 265, y: 70 },
  { id: "launch", label: "Launch runId\n+ Task", x: 445, y: 70 },
  { id: "script", label: "Script Owns\nOrchestration", x: 615, y: 70 },
  { id: "agents", label: "Pipeline /\nParallel Agents", x: 615, y: 185 },
  { id: "journal", label: "Journal\nCheckpoint", x: 445, y: 185, kind: "store" },
  { id: "result", label: "Final Result", x: 265, y: 185 },
  { id: "mainloop", label: "Back to\nMain Loop", x: 95, y: 185, kind: "end" },
];

const EDGES: MechanismEdge[] = [
  { id: "e1", from: "call", to: "validate" },
  { id: "e2", from: "validate", to: "launch" },
  { id: "e3", from: "launch", to: "script" },
  { id: "e4", from: "script", to: "agents", label: "stages" },
  { id: "e5", from: "agents", to: "journal", label: "checkpoint" },
  { id: "e6", from: "journal", to: "result" },
  { id: "e7", from: "result", to: "mainloop" },
  { id: "e8", from: "journal", to: "launch", label: "resume replay" },
];

const STEPS: MechanismStep[] = [
  {
    title: "One Tool Call Starts the Run",
    description:
      "The model names a saved workflow and its args. The host resolves trusted metadata and script code, then applies the s03 permission gate.",
    focus: ["call", "validate", "e1"],
  },
  {
    title: "Launch Is a Task, Not a Result",
    description:
      "Before script work starts, the runtime records a runId and task envelope and emits launch lifecycle events while the tool call stays open.",
    focus: ["validate", "launch", "e3"],
  },
  {
    title: "The Script Owns the Shape",
    description:
      "phase(), pipeline(), and parallel() keep the orchestration in code. Each item advances through its stages independently, with no model turn choosing what happens next.",
    focus: ["script", "agents", "e4"],
  },
  {
    title: "The Journal Makes Resume Deterministic",
    description:
      "Every completed agent call is checkpointed under a semantic key, so a resumed run replays cached results even when parallel calls finish in a different order.",
    focus: ["agents", "journal", "e5", "e8"],
  },
  {
    title: "One Result Returns to the Main Loop",
    description:
      "The run writes its output, emits task_notification, and returns a single JSON-safe tool result that the main loop appends to messages[].",
    focus: ["journal", "result", "mainloop", "e7"],
  },
];

export default function WorkflowRuntimeVisualization({ title }: { title?: string }) {
  return (
    <MechanismFlow
      title={title}
      fallbackTitle="Workflow Runtime"
      nodes={NODES}
      edges={EDGES}
      steps={STEPS}
      viewBox="0 0 720 235"
      footer={["phase()", "pipeline()", "parallel()", "journal", "resume"]}
    />
  );
}
