"use client";

import {
  MechanismFlow,
  type MechanismEdge,
  type MechanismNode,
  type MechanismStep,
} from "@/components/visualizations/shared/mechanism-flow";

const NODES: MechanismNode[] = [
  { id: "stop", label: "Model Wants\nto Stop", x: 110, y: 70, kind: "start" },
  { id: "gate", label: "Goal Gate\nAfter Turn", x: 280, y: 70 },
  { id: "active", label: "Active\nGoal?", x: 450, y: 70, kind: "decision" },
  { id: "normal", label: "Return\nNormally", x: 610, y: 70, kind: "end" },
  { id: "evaluator", label: "Evaluator Reads\nConversation", x: 450, y: 180 },
  { id: "verdict", label: "Goal\nMet?", x: 610, y: 180, kind: "decision" },
  { id: "achieved", label: "Goal Cleared\nAchieved", x: 610, y: 290, kind: "end" },
  { id: "block", label: "Append Reason\nSame Loop", x: 450, y: 290 },
  { id: "limit", label: "Return Control\nGoal Active", x: 280, y: 290, kind: "end" },
];

const EDGES: MechanismEdge[] = [
  { id: "e1", from: "stop", to: "gate" },
  { id: "e2", from: "gate", to: "active" },
  { id: "e3", from: "active", to: "normal", label: "no" },
  { id: "e4", from: "active", to: "evaluator", label: "yes" },
  { id: "e5", from: "evaluator", to: "verdict" },
  { id: "e6", from: "verdict", to: "achieved", label: "ok" },
  { id: "e7", from: "verdict", to: "block", label: "not yet" },
  { id: "e8", from: "block", to: "gate", label: "next turn" },
  { id: "e9", from: "block", to: "limit", label: "cap" },
];

const STEPS: MechanismStep[] = [
  {
    title: "A Turn Wants to Stop",
    description:
      "No tool_use normally ends a turn. With an active goal, the host evaluates the completion condition at that existing turn boundary instead of trusting the model claim.",
    focus: ["stop", "gate", "active", "e2"],
  },
  {
    title: "The Host Owns the Gate",
    description:
      "GoalController runs inside AgentSession before the session returns. Background work still running defers the check and keeps the goal active rather than blocking it.",
    focus: ["gate", "active"],
  },
  {
    title: "The Evaluator Reads Only the Conversation",
    description:
      "A separate tool-free evaluator receives the active condition and the transcript, including tool results. It reruns nothing, so a completion check cannot become a second worker.",
    focus: ["evaluator", "verdict", "e4", "e5"],
  },
  {
    title: "Unmet Work Re-enters the Same Loop",
    description:
      "When the goal is not satisfied, the evaluator reason is appended to messages[] and the same agent loop takes the next turn. No queue sits in between.",
    focus: ["verdict", "block", "e7", "e8"],
  },
  {
    title: "Limits Return Control, Not Completion",
    description:
      "The Stop-hook block cap or a global turn limit hands control back to the user while leaving the goal active. Only success or impossibility clears it.",
    focus: ["block", "limit", "achieved", "e6", "e9"],
  },
];

export default function GoalLoopVisualization({ title }: { title?: string }) {
  return (
    <MechanismFlow
      title={title}
      fallbackTitle="Goal Loop"
      nodes={NODES}
      edges={EDGES}
      steps={STEPS}
      viewBox="0 0 720 345"
      footer={["/goal", "GoalController", "Stop hook", "evaluator", "messages[]"]}
    />
  );
}
