import { useMemo, useState, type CSSProperties } from "react";
import type { OfficeBotSnapshot, OfficeBotState, OfficeDelegationItem } from "../api/types";
import { useI18n, type MessageKey } from "../state/i18n";
import { OfficeCharacter } from "./OfficeCharacter";

export type OfficeFilterMode = "all" | "working" | "slacking" | "attention";

interface FloorSlot {
  x: number;
  y: number;
}

// 12 spacious fixed workstations (4 columns x 3 rows) — workers stay at their desks even when slacking or resting
const WORKSTATION_SLOTS: readonly FloorSlot[] = [
  { x: 108, y: 172 },
  { x: 290, y: 172 },
  { x: 472, y: 172 },
  { x: 654, y: 172 },
  { x: 108, y: 354 },
  { x: 290, y: 354 },
  { x: 472, y: 354 },
  { x: 654, y: 354 },
  { x: 108, y: 536 },
  { x: 290, y: 536 },
  { x: 472, y: 536 },
  { x: 654, y: 536 },
];

const STATE_BADGE_KEYS: Record<OfficeBotState, MessageKey> = {
  working: "office.badge.working",
  evolving: "office.badge.evolving",
  queued: "office.badge.queued",
  needs_boss: "office.badge.needs_boss",
  slacking: "office.badge.slacking",
  sleeping: "office.badge.sleeping",
  error: "office.badge.error",
  archived: "office.badge.archived",
};

const STATE_PILL_KEYS: Record<OfficeBotState, MessageKey> = {
  working: "office.pill.working",
  queued: "office.pill.queued",
  evolving: "office.pill.evolving",
  needs_boss: "office.pill.needs_boss",
  slacking: "office.pill.slacking",
  sleeping: "office.pill.sleeping",
  error: "office.pill.error",
  archived: "office.pill.archived",
};

interface DeskTheme {
  bayFill: string;
  bayOpacity: number;
  bayStroke: string;
  bayDash: string | undefined;
  bayStrokeWidth: number;
  deskStroke: string;
  bezelStroke: string;
  screenFill: string;
  ledFill: string;
  ledStroke: string;
  glow: boolean;
  glowColor: "work" | "cyan" | "amber" | "violet" | "error";
  barTop: string;
  barBottom: string;
  stampText: string | null;
  stampBg: string;
  stampFg: string;
  isWorkingBay: boolean;
}

function getDeskTheme(bot: OfficeBotSnapshot | undefined): DeskTheme {
  if (!bot) {
    return {
      bayFill: "none",
      bayOpacity: 0,
      bayStroke: "none",
      bayDash: undefined,
      bayStrokeWidth: 0,
      deskStroke: "#264066",
      bezelStroke: "#334155",
      screenFill: "#0b1324",
      ledFill: "#1e293b",
      ledStroke: "#334155",
      glow: false,
      glowColor: "cyan",
      barTop: "#334155",
      barBottom: "#1e293b",
      stampText: null,
      stampBg: "#0f172a",
      stampFg: "#64748b",
      isWorkingBay: false,
    };
  }
  if (bot.state === "working" || bot.state === "queued") {
    return {
      bayFill: "#10b981",
      bayOpacity: 0.11,
      bayStroke: "#10b981",
      bayDash: undefined,
      bayStrokeWidth: 1.8,
      deskStroke: "#10b981",
      bezelStroke: "#34d399",
      screenFill: "#031510",
      ledFill: "#10b981",
      ledStroke: "#a7f3d0",
      glow: true,
      glowColor: "work",
      barTop: "#34d399",
      barBottom: "#38bdf8",
      stampText: bot.state === "queued" ? "QUEUE" : "RUN",
      stampBg: "#065f46",
      stampFg: "#6ee7b7",
      isWorkingBay: true,
    };
  }
  if (bot.state === "evolving") {
    return {
      bayFill: "#8b5cf6",
      bayOpacity: 0.13,
      bayStroke: "#a855f7",
      bayDash: undefined,
      bayStrokeWidth: 1.8,
      deskStroke: "#a855f7",
      bezelStroke: "#c084fc",
      screenFill: "#120a2e",
      ledFill: "#a855f7",
      ledStroke: "#e9d5ff",
      glow: true,
      glowColor: "violet",
      barTop: "#c084fc",
      barBottom: "#38bdf8",
      stampText: "EVO",
      stampBg: "#4c1d95",
      stampFg: "#ddd6fe",
      isWorkingBay: false,
    };
  }
  if (bot.state === "needs_boss") {
    return {
      bayFill: "#f59e0b",
      bayOpacity: 0.14,
      bayStroke: "#f59e0b",
      bayDash: undefined,
      bayStrokeWidth: 1.8,
      deskStroke: "#f59e0b",
      bezelStroke: "#fbbf24",
      screenFill: "#1f1404",
      ledFill: "#f59e0b",
      ledStroke: "#fde68a",
      glow: true,
      glowColor: "amber",
      barTop: "#fbbf24",
      barBottom: "#f59e0b",
      stampText: "REQ",
      stampBg: "#78350f",
      stampFg: "#fde68a",
      isWorkingBay: false,
    };
  }
  if (bot.state === "error" || bot.health?.status === "sick") {
    return {
      bayFill: "#ef4444",
      bayOpacity: 0.14,
      bayStroke: "#ef4444",
      bayDash: undefined,
      bayStrokeWidth: 1.8,
      deskStroke: "#ef4444",
      bezelStroke: "#f87171",
      screenFill: "#24080c",
      ledFill: "#ef4444",
      ledStroke: "#fecaca",
      glow: true,
      glowColor: "error",
      barTop: "#f87171",
      barBottom: "#ef4444",
      stampText: bot.health?.status === "sick" ? "SICK" : "ERR",
      stampBg: "#7f1d1d",
      stampFg: "#fecaca",
      isWorkingBay: false,
    };
  }
  if (bot.health?.status === "healing") {
    return {
      bayFill: "#8b5cf6",
      bayOpacity: 0.13,
      bayStroke: "#a855f7",
      bayDash: undefined,
      bayStrokeWidth: 1.6,
      deskStroke: "#a855f7",
      bezelStroke: "#c084fc",
      screenFill: "#120a2e",
      ledFill: "#a855f7",
      ledStroke: "#e9d5ff",
      glow: true,
      glowColor: "violet",
      barTop: "#c084fc",
      barBottom: "#38bdf8",
      stampText: "HEAL",
      stampBg: "#4c1d95",
      stampFg: "#ddd6fe",
      isWorkingBay: false,
    };
  }
  if (bot.state === "sleeping") {
    return {
      bayFill: "#312e81",
      bayOpacity: 0.18,
      bayStroke: "#6366f1",
      bayDash: "3 4",
      bayStrokeWidth: 1.3,
      deskStroke: "#4f46e5",
      bezelStroke: "#4f46e5",
      screenFill: "#090b22",
      ledFill: "#6366f1",
      ledStroke: "#a5b4fc",
      glow: false,
      glowColor: "violet",
      barTop: "#4f46e5",
      barBottom: "#312e81",
      stampText: "ZZZ",
      stampBg: "#1e1b4b",
      stampFg: "#a5b4fc",
      isWorkingBay: false,
    };
  }
  // slacking at desk: calm dashed slate bay & dimmed idle screen + coffee indicator
  return {
    bayFill: "#0f172a",
    bayOpacity: 0.45,
    bayStroke: "#475569",
    bayDash: "4 4",
    bayStrokeWidth: 1.3,
    deskStroke: "#334155",
    bezelStroke: "#38bdf8",
    screenFill: "#081221",
    ledFill: "#38bdf8",
    ledStroke: "#7dd3fc",
    glow: false,
    glowColor: "cyan",
    barTop: "#334155",
    barBottom: "#1e293b",
    stampText: "IDLE",
    stampBg: "#1e293b",
    stampFg: "#7dd3fc",
    isWorkingBay: false,
  };
}

function matchesFilter(bot: OfficeBotSnapshot, filterMode: OfficeFilterMode): boolean {
  if (filterMode === "working") {
    return bot.state === "working" || bot.state === "evolving" || bot.state === "queued";
  }
  if (filterMode === "slacking") {
    return bot.state === "slacking" || bot.state === "sleeping";
  }
  if (filterMode === "attention") {
    return bot.state === "needs_boss" || bot.state === "error";
  }
  return true;
}

interface PlacedBot {
  bot: OfficeBotSnapshot;
  slot: FloorSlot;
  deskIndex: number;
  dimmed: boolean;
}

interface OfficeFloorPlanProps {
  bots: OfficeBotSnapshot[];
  delegations: OfficeDelegationItem[];
  selectedBotId: string | null;
  filterMode: OfficeFilterMode;
  showArchived: boolean;
  motionPaused: boolean;
  generatedAt: number;
  onSelectBot: (botId: string) => void;
}

export function OfficeFloorPlan({
  bots,
  delegations,
  selectedBotId,
  filterMode,
  showArchived,
  generatedAt,
  onSelectBot,
}: OfficeFloorPlanProps) {
  const { t } = useI18n();
  const [hoveredBotId, setHoveredBotId] = useState<string | null>(null);

  const activeBots = useMemo(() => bots.filter((b) => b.state !== "archived"), [bots]);
  const archivedBots = useMemo(() => bots.filter((b) => b.state === "archived"), [bots]);

  const { placedBots, botByDeskIndex, alertCount, positionsByBot } = useMemo(() => {
    const placements: PlacedBot[] = [];
    const byDesk = new Map<number, OfficeBotSnapshot>();
    const posMap = new Map<string, FloorSlot>();

    // Keep workers pinned deterministically to fixed desks (coordinator/primary first, then by bot_id)
    const ordered = [...activeBots].sort((a, b) => {
      if (a.bot_id === "dafeiyu" && b.bot_id !== "dafeiyu") return -1;
      if (b.bot_id === "dafeiyu" && a.bot_id !== "dafeiyu") return 1;
      if (a.ui_profile.primary !== b.ui_profile.primary) return a.ui_profile.primary ? -1 : 1;
      return a.bot_id.localeCompare(b.bot_id);
    });

    let alerts = 0;
    ordered.forEach((bot, idx) => {
      const slotIdx = idx % WORKSTATION_SLOTS.length;
      const base = WORKSTATION_SLOTS[slotIdx];
      const overflow = Math.floor(idx / WORKSTATION_SLOTS.length);
      const slot: FloorSlot =
        overflow > 0
          ? { x: base.x + (overflow % 2 === 0 ? -16 : 16), y: base.y + 14 }
          : base;
      if (!byDesk.has(slotIdx)) byDesk.set(slotIdx, bot);
      if (bot.state === "needs_boss" || bot.state === "error" || bot.state === "evolving") {
        alerts += 1;
      }
      placements.push({
        bot,
        slot,
        deskIndex: slotIdx,
        dimmed: !matchesFilter(bot, filterMode),
      });
      posMap.set(bot.bot_id, slot);
    });

    // Stable DOM order by bot_id so React keeps the exact <button> node across refreshes
    placements.sort((a, b) => a.bot.bot_id.localeCompare(b.bot.bot_id));

    return {
      placedBots: placements,
      botByDeskIndex: byDesk,
      alertCount: alerts,
      positionsByBot: posMap,
    };
  }, [activeBots, filterMode]);

  // Show animated handoff beam for active or very recent delegations
  const visibleDelegations = useMemo(
    () =>
      delegations
        .filter((d) => {
          const isActive = d.status === "queued" || d.status === "running";
          const isVeryRecent = generatedAt - d.updated_at <= 120;
          return (isActive || isVeryRecent) && positionsByBot.has(d.from_bot_id) && positionsByBot.has(d.to_bot_id);
        })
        .slice(0, 3),
    [delegations, generatedAt, positionsByBot],
  );

  return (
    <div className="office-floorplan-wrap">
      <div className="office-scene-stage" role="group" aria-label="数字员工实时办公室平面图">
        {/* Layer 1: Architectural 2.5D Illustrated Office Floor Plan */}
        <svg
          className="office-scene-svg"
          viewBox="0 0 1000 625"
          preserveAspectRatio="xMidYMid meet"
          aria-hidden="true"
        >
          <defs>
            <pattern id="techFloorGrid" width="28" height="28" patternUnits="userSpaceOnUse">
              <rect width="28" height="28" fill="#0c1526" />
              <path d="M 28 0 L 0 0 0 28" fill="none" stroke="#14233b" strokeWidth="1" />
              <circle cx="0" cy="0" r="1" fill="#1e3a5f" />
            </pattern>
            <linearGradient id="holoWindowGrad" x1="0" y1="0" x2="0" y2="1">
              <stop offset="0%" stopColor="#38bdf8" stopOpacity="0.18" />
              <stop offset="100%" stopColor="#38bdf8" stopOpacity="0" />
            </linearGradient>
            <radialGradient id="monitorGlowGrad" cx="50%" cy="50%" r="50%">
              <stop offset="0%" stopColor="#38bdf8" stopOpacity="0.3" />
              <stop offset="100%" stopColor="#38bdf8" stopOpacity="0" />
            </radialGradient>
            <radialGradient id="workGlowGrad" cx="50%" cy="50%" r="50%">
              <stop offset="0%" stopColor="#10b981" stopOpacity="0.38" />
              <stop offset="100%" stopColor="#10b981" stopOpacity="0" />
            </radialGradient>
            <radialGradient id="amberGlowGrad" cx="50%" cy="50%" r="50%">
              <stop offset="0%" stopColor="#f59e0b" stopOpacity="0.34" />
              <stop offset="100%" stopColor="#f59e0b" stopOpacity="0" />
            </radialGradient>
            <radialGradient id="violetGlowGrad" cx="50%" cy="50%" r="50%">
              <stop offset="0%" stopColor="#a855f7" stopOpacity="0.34" />
              <stop offset="100%" stopColor="#a855f7" stopOpacity="0" />
            </radialGradient>
            <radialGradient id="errorGlowGrad" cx="50%" cy="50%" r="50%">
              <stop offset="0%" stopColor="#ef4444" stopOpacity="0.36" />
              <stop offset="100%" stopColor="#ef4444" stopOpacity="0" />
            </radialGradient>
          </defs>

          {/* Outer building floor slab */}
          <rect x="0" y="0" width="1000" height="625" rx="20" fill="#070d19" stroke="#1d3557" strokeWidth="2" />
          {/* Corner blueprint reticle accents */}
          <path d="M 10 24 V 10 H 24 M 976 10 H 990 V 24 M 10 601 V 615 H 24 M 976 615 H 990 V 601" fill="none" stroke="#38bdf8" strokeOpacity="0.45" strokeWidth="1.5" />

          {/* ── ZONE 1: 全员工位区 (Open High-Tech Workstation Hall, x=16..758, y=16..609) ── */}
          <rect x="16" y="16" width="742" height="593" rx="12" fill="url(#techFloorGrid)" stroke="#1e3a5f" strokeWidth="2.5" />
          {/* North panoramic holographic glass windows */}
          <rect x="70" y="12" width="160" height="8" rx="3" fill="#0ea5e9" fillOpacity="0.55" stroke="#38bdf8" strokeWidth="1.1" />
          <rect x="305" y="12" width="160" height="8" rx="3" fill="#0ea5e9" fillOpacity="0.55" stroke="#38bdf8" strokeWidth="1.1" />
          <rect x="540" y="12" width="160" height="8" rx="3" fill="#0ea5e9" fillOpacity="0.55" stroke="#38bdf8" strokeWidth="1.1" />
          <polygon points="75,21 225,21 245,96 55,96" fill="url(#holoWindowGrad)" />
          <polygon points="310,21 460,21 480,96 290,96" fill="url(#holoWindowGrad)" />
          <polygon points="545,21 695,21 715,96 525,96" fill="url(#holoWindowGrad)" />

          {/* Subtle holographic aisle lines between the 3 desk rows */}
          <line x1="42" y1="242" x2="732" y2="242" stroke="#1e3a5f" strokeDasharray="6 6" strokeWidth="1.2" />
          <line x1="42" y1="424" x2="732" y2="424" stroke="#1e3a5f" strokeDasharray="6 6" strokeWidth="1.2" />

          {/* 12 Fixed Workstations — workers never leave their desks */}
          {WORKSTATION_SLOTS.map((slot, idx) => {
            const deskX = slot.x - 46;
            const deskY = slot.y - 62;
            const seatedBot = botByDeskIndex.get(idx);
            const theme = getDeskTheme(seatedBot);
            const isOccupied = Boolean(seatedBot);
            const glowUrl =
              theme.glowColor === "work"
                ? "url(#workGlowGrad)"
                : theme.glowColor === "amber"
                  ? "url(#amberGlowGrad)"
                  : theme.glowColor === "violet"
                    ? "url(#violetGlowGrad)"
                    : theme.glowColor === "error"
                      ? "url(#errorGlowGrad)"
                      : "url(#monitorGlowGrad)";
            return (
              <g key={`desk-${idx}`}>
                {/* Status-coded workstation bay pod */}
                {isOccupied ? (
                  <rect
                    className={theme.isWorkingBay ? "office-desk-work-ring" : undefined}
                    x={slot.x - 66}
                    y={slot.y - 72}
                    width="132"
                    height="136"
                    rx="14"
                    fill={theme.bayFill}
                    fillOpacity={theme.bayOpacity}
                    stroke={theme.bayStroke}
                    strokeDasharray={theme.bayDash}
                    strokeWidth={theme.bayStrokeWidth}
                  />
                ) : null}
                {/* Active monitor radial halo */}
                {theme.glow ? (
                  <ellipse cx={slot.x} cy={deskY + 18} rx="58" ry="30" fill={glowUrl} />
                ) : null}
                {/* Desk shadow & titanium tabletop */}
                <rect x={deskX + 2} y={deskY + 3} width="92" height="36" rx="7" fill="#020617" fillOpacity="0.55" />
                <rect x={deskX} y={deskY} width="92" height="34" rx="7" fill="#152238" stroke={theme.deskStroke} strokeWidth="1.5" />
                {/* Curved Ultrawide Monitor + stand */}
                <rect x={slot.x - 21} y={deskY + 4} width="42" height="17" rx="3" fill={theme.screenFill} stroke={theme.bezelStroke} strokeWidth="1.5" />
                {isOccupied ? (
                  seatedBot?.state === "slacking" ? (
                    /* Idle screensaver wave + desk mug visual when slacking */
                    <>
                      <path
                        d={`M ${slot.x - 13} ${deskY + 13} Q ${slot.x - 5} ${deskY + 9}, ${slot.x + 2} ${deskY + 13} T ${slot.x + 13} ${deskY + 12}`}
                        fill="none"
                        stroke="#38bdf8"
                        strokeOpacity="0.65"
                        strokeWidth="1.4"
                        strokeLinecap="round"
                      />
                      <circle cx={deskX + 76} cy={deskY + 17} r="4.5" fill="#78350f" stroke="#fbbf24" strokeWidth="1.2" />
                    </>
                  ) : seatedBot?.state === "sleeping" ? (
                    /* Sleep screensaver bar */
                    <line x1={slot.x - 9} y1={deskY + 12.5} x2={slot.x + 9} y2={deskY + 12.5} stroke="#6366f1" strokeWidth="1.4" strokeDasharray="3 3" strokeLinecap="round" />
                  ) : (
                    /* Active coding/processing monitor lines */
                    <>
                      <line x1={slot.x - 14} y1={deskY + 9.5} x2={slot.x + 12} y2={deskY + 9.5} stroke={theme.barTop} strokeWidth="1.7" strokeLinecap="round" />
                      <line x1={slot.x - 14} y1={deskY + 14.5} x2={slot.x + 6} y2={deskY + 14.5} stroke={theme.barBottom} strokeWidth="1.7" strokeLinecap="round" />
                    </>
                  )
                ) : (
                  <line x1={slot.x - 10} y1={deskY + 12.5} x2={slot.x + 10} y2={deskY + 12.5} stroke="#334155" strokeWidth="1.2" strokeLinecap="round" />
                )}
                {/* Desk LED status dot + illuminated pad */}
                <circle cx={deskX + 12} cy={deskY + 14} r="4" fill={theme.ledFill} stroke={theme.ledStroke} strokeWidth="1.1" />
                {seatedBot?.state !== "slacking" ? (
                  <rect x={deskX + 70} y={deskY + 10} width="12" height="14" rx="2" fill="#0f1b30" stroke="#264066" strokeWidth="1" />
                ) : null}
                {/* Top-right bay corner mode stamp */}
                {theme.stampText ? (
                  <g>
                    <rect x={slot.x + 28} y={slot.y - 69} width="35" height="13" rx="4" fill={theme.stampBg} stroke={theme.bayStroke} strokeWidth="0.9" />
                    <text x={slot.x + 45.5} y={slot.y - 60} textAnchor="middle" fontSize="7.2" fontWeight="700" fontFamily="monospace" fill={theme.stampFg}>
                      {theme.stampText}
                    </text>
                  </g>
                ) : null}
                {/* Empty ergonomic mesh chair silhouette when workstation has no assigned worker */}
                {!isOccupied ? (
                  <g opacity="0.65">
                    <rect x={slot.x - 14} y={slot.y - 16} width="28" height="22" rx="8" fill="#1e293b" stroke="#334155" strokeWidth="1.4" />
                    <rect x={slot.x - 11} y={slot.y - 22} width="22" height="7" rx="3" fill="#334155" />
                  </g>
                ) : null}
              </g>
            );
          })}

          {/* Corner Biophilic Planters */}
          <g transform="translate(38, 62)">
            <circle cx="0" cy="0" r="13" fill="#10b981" fillOpacity="0.18" />
            <circle cx="-4" cy="-4" r="5.5" fill="#10b981" />
            <circle cx="5" cy="-3" r="6" fill="#059669" />
            <circle cx="0" cy="4" r="5.5" fill="#047857" />
          </g>
          <g transform="translate(734, 582)">
            <circle cx="0" cy="0" r="13" fill="#10b981" fillOpacity="0.18" />
            <circle cx="-4" cy="-4" r="5.5" fill="#10b981" />
            <circle cx="5" cy="-3" r="6" fill="#059669" />
            <circle cx="0" cy="4" r="5.5" fill="#047857" />
          </g>

          {/* ── ZONE 2A: 蟹老板总控台 (Executive Command Deck, x=772..984, y=16..298) ── */}
          <rect x="772" y="16" width="212" height="282" rx="12" fill="#101726" stroke="#1e3a5f" strokeWidth="2.5" />
          <rect x="790" y="64" width="176" height="214" rx="10" fill="#f59e0b" fillOpacity="0.07" stroke="#f59e0b" strokeOpacity="0.55" strokeDasharray="5 4" strokeWidth="1.4" />
          {/* Crab Boss Mini Mascot & Executive Desk */}
          <circle cx="878" cy="96" r="14" fill="#ef4444" stroke="#fca5a5" strokeWidth="1.5" />
          <circle cx="872" cy="93" r="2.3" fill="#ffffff" />
          <circle cx="884" cy="93" r="2.3" fill="#ffffff" />
          <circle cx="872" cy="93" r="1" fill="#0f172a" />
          <circle cx="884" cy="93" r="1" fill="#0f172a" />
          <rect x="812" y="114" width="132" height="46" rx="8" fill="#2e180c" stroke="#f59e0b" strokeWidth="1.8" />
          <rect x="838" y="124" width="80" height="18" rx="4" fill="#451a03" stroke="#fbbf24" strokeWidth="1.2" />
          <text x="878" y="136.5" textAnchor="middle" fontSize="10" fontWeight="800" fill="#fde68a">蟹老板总控台</text>
          {/* Executive KPI Holo Monitor */}
          <rect x="812" y="182" width="132" height="72" rx="8" fill="#050a14" stroke="#38bdf8" strokeOpacity="0.45" strokeWidth="1.4" />
          <line x1="826" y1="202" x2="906" y2="202" stroke="#38bdf8" strokeWidth="2" strokeLinecap="round" />
          <line x1="826" y1="216" x2="926" y2="216" stroke="#34d399" strokeWidth="2" strokeLinecap="round" />
          <line x1="826" y1="230" x2="884" y2="230" stroke="#fbbf24" strokeWidth="2" strokeLinecap="round" />

          {/* ── ZONE 2B: EVOLVE 算力机房与总线监控 (x=772..984, y=312..609) ── */}
          <rect x="772" y="312" width="212" height="297" rx="12" fill="#0a1424" stroke="#1e3a5f" strokeWidth="2.5" />
          {/* Dual Server Racks */}
          <rect x="794" y="340" width="168" height="42" rx="6" fill="#0f1b30" stroke="#0284c7" strokeWidth="1.6" />
          <circle cx="814" cy="361" r="3.5" fill="#22c55e" />
          <circle cx="828" cy="361" r="3.5" fill="#38bdf8" />
          <circle cx="842" cy="361" r="3.5" fill="#f59e0b" />
          <rect x="866" y="351" width="80" height="20" rx="4" fill="#050a14" stroke="#38bdf8" strokeWidth="1.1" />
          <text x="906" y="364" textAnchor="middle" fontSize="9" fill="#7dd3fc" fontFamily="monospace">EVOLVE LAB</text>

          <rect x="794" y="402" width="168" height="42" rx="6" fill="#0f1b30" stroke="#264066" strokeWidth="1.5" />
          <circle cx="814" cy="423" r="3.5" fill="#10b981" />
          <circle cx="828" cy="423" r="3.5" fill="#10b981" />
          <circle cx="842" cy="423" r="3.5" fill="#38bdf8" />
          <rect x="866" y="413" width="80" height="20" rx="4" fill="#050a14" stroke="#34d399" strokeOpacity="0.6" strokeWidth="1" />
          <text x="906" y="426" textAnchor="middle" fontSize="8.5" fill="#6ee7b7" fontFamily="monospace">0-TOKEN BUS</text>

          <rect x="794" y="466" width="168" height="118" rx="8" fill="#050a14" stroke="#1e3a5f" strokeWidth="1.4" />
          <line x1="812" y1="490" x2="918" y2="490" stroke="#38bdf8" strokeOpacity="0.7" strokeWidth="1.8" strokeLinecap="round" />
          <line x1="812" y1="508" x2="942" y2="508" stroke="#6ee7b7" strokeOpacity="0.65" strokeWidth="1.8" strokeLinecap="round" />
          <line x1="812" y1="526" x2="892" y2="526" stroke="#818cf8" strokeOpacity="0.65" strokeWidth="1.8" strokeLinecap="round" />
          <text x="878" y="564" textAnchor="middle" fontSize="9" fill="#64748b" fontFamily="monospace">ALL HANDS AT DESK</text>

          {/* ── Live Delegation Handoff Beams ── */}
          {visibleDelegations.map((dlg) => {
            const from = positionsByBot.get(dlg.from_bot_id);
            const to = positionsByBot.get(dlg.to_bot_id);
            if (!from || !to) return null;
            const mx = (from.x + to.x) / 2;
            const my = Math.min(from.y, to.y) - 42;
            const dPath = `M ${from.x} ${from.y} Q ${mx} ${my} ${to.x} ${to.y}`;
            return (
              <g key={dlg.delegation_id}>
                <path
                  className="office-delegation-beam"
                  d={dPath}
                  fill="none"
                  stroke="#38bdf8"
                  strokeWidth="3"
                  strokeDasharray="7 5"
                  strokeLinecap="round"
                />
                <circle cx={mx} cy={(from.y + to.y) / 2 - 20} r="10" fill="#0284c7" stroke="#7dd3fc" strokeWidth="1.5" />
                <text x={mx} y={(from.y + to.y) / 2 - 17} textAnchor="middle" fontSize="9" fontWeight="700" fill="#ffffff">
                  单
                </text>
              </g>
            );
          })}
        </svg>

        {/* Layer 2: Semantic Room Landmarks & Signs */}
        <div className="office-room-landmarks">
          <section className="office-room-sign office-room-sign--work" aria-label={t("office.room.workAria")}>
            <span className="office-room-title">{t("office.room.work")}</span>
            <span className="badge">{activeBots.length}</span>
          </section>
          <section className="office-room-sign office-room-sign--alert" aria-label={t("office.room.alertAria")}>
            <span className="office-room-title">{t("office.room.alert")}</span>
            <span className="badge">{alertCount}</span>
          </section>
        </div>

        {/* Layer 3: Fixed-Desk Digital Workers (Work, Slack, or Nap strictly at their desks) */}
        <div className="office-actors-layer">
          {placedBots.map(({ bot, slot, dimmed }) => {
            const isSelected = selectedBotId === bot.bot_id;
            const isHovered = hoveredBotId === bot.bot_id;
            const showBubble =
              isSelected ||
              isHovered ||
              bot.state === "working" ||
              bot.state === "evolving" ||
              bot.state === "needs_boss";
            const edgeAlign =
              slot.x < 160
                ? "left"
                : slot.x > 580
                  ? "right"
                  : "center";

            return (
              <button
                key={bot.bot_id}
                type="button"
                className={`office-actor office-actor--${bot.state}${isSelected ? " is-selected" : ""}${
                  dimmed ? " is-dimmed" : ""
                }`}
                style={
                  {
                    "--x": (slot.x / 10).toFixed(2),
                    "--y": (slot.y / 10).toFixed(2),
                  } as CSSProperties
                }
                aria-pressed={isSelected}
                aria-label={`${bot.name} (${t(STATE_BADGE_KEYS[bot.state])}): ${bot.activity_label}`}
                onClick={() => onSelectBot(bot.bot_id)}
                onMouseEnter={() => setHoveredBotId(bot.bot_id)}
                onMouseLeave={() => setHoveredBotId((prev) => (prev === bot.bot_id ? null : prev))}
              >
                {showBubble ? (
                  <span className={`office-actor-bubble office-actor-bubble--${edgeAlign}`} title={bot.speech_bubble}>
                    <span className="office-actor-bubble-text">{bot.speech_bubble}</span>
                  </span>
                ) : null}

                <span className="office-actor-sprite">
                  <OfficeCharacter
                    botId={bot.bot_id}
                    name={bot.name}
                    color={bot.ui_profile.color}
                    state={bot.state}
                    size={56}
                  />
                </span>

                <span className={`office-actor-plate office-actor-plate--${bot.state}`}>
                  {bot.ui_profile.primary ? (
                    <span className="office-actor-star" aria-label={t("sidebar.primaryAssistant")}>
                      ★
                    </span>
                  ) : null}
                  <span className="office-actor-name">{bot.name}</span>
                </span>
                <span
                  className={`office-actor-state-pill office-actor-state-pill--${
                    bot.health?.status === "sick"
                      ? "sick"
                      : bot.health?.status === "healing" && bot.state !== "working" && bot.state !== "queued"
                        ? "healing"
                        : bot.state
                  }`}
                >
                  {bot.health?.status === "sick"
                    ? t("office.pill.sick")
                    : bot.health?.status === "healing" && bot.state !== "working" && bot.state !== "queued"
                      ? t("office.pill.healing")
                      : t(STATE_PILL_KEYS[bot.state])}
                </span>
              </button>
            );
          })}
        </div>
      </div>

      {showArchived && archivedBots.length > 0 ? (
        <section className="office-zone office-zone--archived" aria-label={t("office.room.archivedAria")}>
          <header className="office-zone-head">
            <div className="office-zone-title">
              <h2>{t("office.room.archived")}</h2>
              <span className="badge">{archivedBots.length}</span>
            </div>
          </header>
          <div className="office-archived-strip">
            {archivedBots.map((bot) => (
              <button
                key={bot.bot_id}
                type="button"
                className={`office-chip${selectedBotId === bot.bot_id ? " active" : ""}`}
                onClick={() => onSelectBot(bot.bot_id)}
              >
                {bot.name} (@{bot.bot_id})
              </button>
            ))}
          </div>
        </section>
      ) : null}
    </div>
  );
}
